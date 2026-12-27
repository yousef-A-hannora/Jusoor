"""Finishes the Yello directories (AE, EG, KW) and puts the new companies in PostgreSQL while it works.

    agents\\collector\\scripts\\yello_loop.ps1      (sets the environment, then runs this file)

One crawler per site, one page at a time, JUSOOR_DELAY seconds apart, our own User-Agent (harness/collectors/yello.py).
Every IMPORT_MINUTES: pipeline stage (each value checked on its saved page), then harness.collector.directory_import.
A site that refuses us (401/403/429/503) is stopped and reported, never retried. A network failure is tried again later.
A crawl continues after the last finished page, so Ctrl+C and a later start lose nothing. Ends when all sites are done.
"""

import json
import os
import re
import subprocess
import sys
import time

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS = os.path.join(HARNESS, "stats", "yello_runs")
SOURCES = ["yello_ae", "yello_eg", "yello_kw"]
IMPORT_MINUTES = 10
RETRY_MINUTES = 15            # the longest wait; the first is 1 minute (short DNS drops of this computer), then 2, 4, 8
MAX_RETRIES = 20              # network failures in a row, without one new page
REFUSED = re.compile(r"\(status (401|403|429|503)\)")


def say(text):
    print(time.strftime("[%Y-%m-%dT%H:%M:%S] ") + text, flush=True)


def summary_of(path):
    """The JSON summary is the last thing the crawl prints (after the log lines)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    start = text.rfind("\n{\n")
    try:
        return json.loads(text[start:]) if start >= 0 else None
    except ValueError:
        return None


def verdict(summary):
    """done, refused or retry."""
    if summary is None:
        return "retry"
    if any(REFUSED.search(url) for url in summary.get("failed", [])):
        return "refused"
    # a page the site does not have (404) is not worth another try
    if summary.get("errors") or summary.get("blocked") or any("(status 404)" not in u for u in summary.get("failed", [])):
        return "retry"
    return "done"


def start(source):
    path = os.path.join(LOGS, source + time.strftime("_%Y%m%d_%H%M%S.log"))
    out = open(path, "w", encoding="utf-8")
    process = subprocess.Popen([sys.executable, "-m", "harness.cli", "run", source, "--opt", "stop_after_failures=3"],
                               cwd=HARNESS, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    say(source + ": crawl started")
    return {"process": process, "log": path, "out": out}


def import_new():
    for args in (["harness.cli", "pipeline", "stage"] + [a for s in SOURCES for a in ("--source", s)],
                 ["harness.collector.directory_import"]):
        done = subprocess.run([sys.executable, "-m"] + args, cwd=HARNESS, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
        if done.returncode:
            say("import step failed: " + (done.stderr.strip().splitlines() or ["?"])[-1][:200])
            return
    for line in done.stdout.splitlines():
        say(line)


def main():
    os.makedirs(LOGS, exist_ok=True)
    running, waiting, retries = {}, {s: 0 for s in SOURCES}, {s: 0 for s in SOURCES}
    next_import = time.time()
    try:
        while running or waiting:
            for source in [s for s, at in waiting.items() if time.time() >= at]:
                del waiting[source]
                running[source] = start(source)
            for source, job in list(running.items()):
                if job["process"].poll() is None:
                    continue
                del running[source]
                job["out"].close()
                summary = summary_of(job["log"]) or {}
                result, pages = verdict(summary or None), summary.get("pages_done", 0)
                say(f"{source}: crawl ended ({result}), {pages} pages, {summary.get('records_saved', 0)} new records")
                if result == "refused":
                    say(source + ": THE SITE REFUSED US. Stopped; a person looks at it. Not retried.")
                elif result == "retry":
                    retries[source] = 1 if pages else retries[source] + 1
                    if retries[source] > MAX_RETRIES:
                        say(source + ": too many failures without a new page, stopped")
                    else:
                        waiting[source] = time.time() + 60 * min(RETRY_MINUTES, 2 ** (retries[source] - 1))
            if time.time() >= next_import:
                import_new()
                next_import = time.time() + IMPORT_MINUTES * 60
            time.sleep(5)
        import_new()
        say("all Yello sites are finished")
    finally:
        for job in running.values():
            job["process"].terminate()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        say("stopped by a person; the next start continues from here")
