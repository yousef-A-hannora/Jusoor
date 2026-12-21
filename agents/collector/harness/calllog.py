"""
Live log of every tool call an agent makes (MCP server, CLI `tool`, open-model loop):
data/reports/tool_calls.jsonl, one line per call: time, how the agent came in, tool, arguments, short result.
Watch it while an agent works:  python -m harness.calllog --follow
"""

import json
import os
import sys
import time

from harness import config
from harness import storage

PATH_NAME = "tool_calls.jsonl"
KEEP = ["error", "status", "blocked", "robots_allowed", "snapshot", "matches", "count", "saved", "approved",
        "pages_fetched", "records_extracted", "records_saved", "detail_pages_fetched", "details_skipped_limit",
        "checked", "verified", "rejected", "staged", "read", "records", "missing_no_rule", "refused", "note"]


def path():
    return os.path.join(config.REPORT_DIR, PATH_NAME)


def short(value, limit=300):
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "..."


def summary(result):
    if not isinstance(result, dict):
        return short(result)
    picked = {k: result[k] for k in KEEP if k in result}
    if "found" in result:
        picked["found"] = sorted(result["found"])
    if "fill" in result and isinstance(result["fill"], dict):
        picked["fill"] = {k: v for k, v in result["fill"].items() if v}
    if "first" in result and isinstance(result["first"], list):
        picked["first"] = result["first"][:1]
    if "health" in result and isinstance(result["health"], dict):
        picked["health"] = result["health"].get("status")
    return short(picked or result, 600)


def record(tool, args, result, via):
    """Append one call to the log and give the result back unchanged (JUSOOR_CALL_LOG=0 turns it off, for tests)."""
    if os.environ.get("JUSOOR_CALL_LOG", "1") == "0":
        return result
    try:
        args = {k: v for k, v in (args or {}).items() if v not in (None, "")}
        line = {"at": storage.now_utc(), "via": via, "tool": tool, "args": short(args, 400), "result": summary(result)}
        os.makedirs(config.REPORT_DIR, exist_ok=True)
        with open(path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass                                  # the log must never break a tool
    return result


def follow():
    """Print new calls as they happen (Ctrl+C to stop)."""
    p = path()
    offset = os.path.getsize(p) if os.path.exists(p) else 0
    while True:
        if os.path.exists(p) and os.path.getsize(p) > offset:
            with open(p, encoding="utf-8") as f:
                f.seek(offset)
                for line in f:
                    c = json.loads(line)
                    print(c["at"][11:19], c["via"], c["tool"], c["args"], "->", c["result"], flush=True)
                offset = f.tell()
        time.sleep(1)


if __name__ == "__main__":
    if "--follow" in sys.argv:
        follow()
