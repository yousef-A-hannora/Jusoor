"""
How good and how healthy a crawler source is. Used by any agent (MCP / CLI) and by the runner itself.

field_coverage(source)  how full each company field is in the records collected so far, and, for fields
                        that are mostly empty, HINTS: places in the saved pages that look like that field
                        (tel: / mailto: links, an "About" block, an address, a map position ...). The agent
                        then looks at that HTML (show_html) and adds a selector. Hints are pointers only:
                        a value still has to be read by a rule and found in its page by verification.

after_run(...)          called by the runner after every run: writes data/reports/run_<source>.json.
                        For approved agent rules it compares the run with the baseline saved at approval;
                        when the site changed (far fewer records per page, a field that was full is now
                        empty, many company pages failing), it writes data/reports/needs_repair_<source>.json
                        and the runner refuses full runs until the rules are fixed and approved again.

set_baseline(source)    called by `python -m harness.cli approve <source>`: the last run becomes the baseline.
"""

import json
import os
import re
from urllib.parse import urlparse

from harness import config
from harness import storage

FILL_IGNORE = {"source_url", "country"}       # added by the harness, not read from the page
MIN_FILL_FOR_BASELINE = 0.5                   # a field counts as "was full" from this fill rate up
MIN_PAGES_FOR_HEALTH = 1

HINTS = {
    "phone": [r'href="tel:[^"]{6,}"', r"(?:\+|00)\d[\d\s().-]{7,}\d"],
    "email": [r'href="mailto:[^"]+"', r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"],
    "description": [r'<meta[^>]+name="description"[^>]*>', r'<meta[^>]+property="og:description"[^>]*>',
                    r">\s*(?:About(?: us)?|Overview|Company profile|نبذة|من نحن|عن الشركة)\s*<"],
    "industry": [r">\s*(?:Categor(?:y|ies)|Industry|Sector|Business activity|التصنيف|النشاط|القطاع)\s*:?\s*<",
                 r'itemprop="(?:category|industry)"'],
    "address": [r'itemprop="(?:address|streetAddress)"', r">\s*(?:Address|Location|العنوان)\s*:?\s*<"],
    "website": [r'href="https?://[^"]+"[^>]*>\s*(?:Website|Visit website|الموقع)'],
    "lat": [r"data-lat(?:itude)?=\"[-0-9.]+\"", r"maps\?q=[-0-9.]+,[-0-9.]+", r"@[-0-9.]{4,},[-0-9.]{4,}"],
    "city": [r'itemprop="addressLocality"', r">\s*(?:City|المدينة)\s*:?\s*<"],
}
HINTS["lon"] = HINTS["lat"]


def report_path(kind, source_id):
    return os.path.join(config.REPORT_DIR, kind + "_" + source_id + ".json")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path, value):
    os.makedirs(config.REPORT_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=1)


def empty(value):
    return value in (None, "", [])


def fill_rates(records, fields=None):
    if not records:
        return {}
    if fields is None:
        fields = sorted({k for r in records for k in r if not k.startswith("_")})
    return {f: round(sum(1 for r in records if not empty(r.get(f))) / len(records), 3) for f in fields}


def metrics(summary, records):
    pages = summary.get("pages_fetched", 0)
    with_link = summary.get("detail_pages_fetched", 0)
    return {
        "pages_fetched": pages,
        "records_extracted": summary.get("records_extracted", 0),
        "records_saved": summary.get("records_saved", 0),
        # extracted (before dropping companies seen before): a re-run of known pages still counts
        "records_per_page": round(summary.get("records_extracted", 0) / pages, 2) if pages else 0,
        "detail_pages_fetched": with_link,
        "detail_error_rate": round(summary.get("detail_errors", 0) / with_link, 3) if with_link else 0,
        "blocked": len(summary.get("blocked", [])),
        "fill": fill_rates(records),
    }


def compare(base, now):
    """Problems of this run against the approved baseline (empty list = healthy)."""
    problems = []
    if now["blocked"]:
        problems.append("the site blocked us (we never bypass a block)")
    if now["pages_fetched"] < MIN_PAGES_FOR_HEALTH:
        return problems
    if base.get("records_per_page", 0) > 0 and now["records_per_page"] < 0.5 * base["records_per_page"]:
        problems.append("records per page fell from " + str(base["records_per_page"]) + " to " +
                        str(now["records_per_page"]) + ": the list page changed")
    if now["records_saved"] > 0:
        for field, was in (base.get("fill") or {}).items():
            if field in FILL_IGNORE or was < MIN_FILL_FOR_BASELINE:
                continue
            is_now = now["fill"].get(field, 0)
            if is_now < 0.5 * was:
                problems.append(field + " filled in " + str(round(is_now * 100)) + "% of records, was " +
                                str(round(was * 100)) + "%")
    if now["detail_pages_fetched"] >= 5 and now["detail_error_rate"] > 0.3 and base.get("detail_error_rate", 0) < 0.1:
        problems.append("company pages failing: " + str(round(now["detail_error_rate"] * 100)) + "%")
    return problems


def is_flagged(source_id):
    return os.path.exists(report_path("needs_repair", source_id))


def read_flag(source_id):
    return read_json(report_path("needs_repair", source_id))


def flag(source_id, problems, where):
    value = {"source": source_id, "status": "needs_repair", "problems": problems, "found_by": where,
             "flagged_at": storage.now_utc(),
             "next": "an agent fixes the rules (save_rules) and tests them on trial pages; a person approves again"}
    write_json(report_path("needs_repair", source_id), value)
    return value


def clear_flag(source_id):
    path = report_path("needs_repair", source_id)
    if os.path.exists(path):
        os.remove(path)


def after_run(source_id, spec, summary, records):
    from harness import sources
    now = metrics(summary, records)
    run = {"source": source_id, "ran_at": storage.now_utc(), "trial": bool(summary.get("trial")), "metrics": now}
    write_json(report_path("run", source_id), run)
    if not sources.is_agent_source(spec):
        return {"status": "not checked (not an agent-built source)"}
    if sources.trial_only(spec):
        return {"status": "trial (rules not approved yet)", "metrics": now}
    base = read_json(report_path("health_baseline", source_id))
    if base is None:
        return {"status": "no baseline (approve the rules to save one)", "metrics": now}
    problems = compare(base["metrics"], now)
    if problems:
        flag(source_id, problems, "run")
        return {"status": "needs_repair", "problems": problems}
    return {"status": "ok"}


def after_stage(source_id, spec, report):
    """Pipeline stage: many rows of an approved agent source failing verification also means the site changed."""
    from harness import sources
    if not sources.is_agent_source(spec) or sources.trial_only(spec):
        return None
    read, rejected = report.get("read", 0), report.get("rejected", 0)
    if read >= 20 and rejected / read > 0.3:
        return flag(source_id, ["stage rejected " + str(rejected) + " of " + str(read) + " new rows"], "pipeline stage")
    return None


def set_baseline(source_id):
    run = read_json(report_path("run", source_id))
    if run is None or not run.get("metrics", {}).get("pages_fetched"):
        return {"error": "no run of " + source_id + " yet: run it on trial pages first (run_source)"}
    base = {"source": source_id, "saved_at": storage.now_utc(), "from_run": run["ran_at"], "metrics": run["metrics"]}
    write_json(report_path("health_baseline", source_id), base)
    clear_flag(source_id)
    return base


def source_health(source_id):
    return {"source": source_id,
            "status": "needs_repair" if is_flagged(source_id) else "ok",
            "flag": read_flag(source_id),
            "baseline": read_json(report_path("health_baseline", source_id)),
            "last_run": read_json(report_path("run", source_id))}


# ------------------------------------------------------------------ field coverage + hints

def snippet(html, match):
    start, end = max(0, match.start() - 60), min(len(html), match.end() + 60)
    return re.sub(r"\s+", " ", html[start:end])[:220]


def page_host(url):
    return urlparse(url or "").netloc.replace("www.", "")


def find_hints(html, url, fields):
    found = {}
    host = page_host(url)
    for field in fields:
        for pattern in HINTS.get(field, []):
            match = re.search(pattern, html, flags=re.IGNORECASE)
            if match is None:
                continue
            if field == "website" and host and host in match.group(0):
                continue                     # a link to the directory itself, not the company's site
            found[field] = snippet(html, match)
            break
    return found


def field_coverage(source_id, recent=500, sample_pages=5):
    from harness import sources
    spec = sources.load_sources().get(source_id, {})
    records = storage.read_records(source_id)[-recent:]
    if not records:
        return {"source": source_id, "records": 0, "note": "no records yet: run_source first"}
    contract = spec.get("contract") == "company"
    fields = sources.CONTRACT_FIELDS if contract else None
    fill = fill_rates(records, fields)
    missing = [f for f, rate in fill.items() if rate < 0.5 and f not in FILL_IGNORE and f in HINTS]
    hints = {}
    pages = []
    for r in records:
        for sha, url, kind in ((r.get("_detail_snapshot"), r.get("_detail_url"), "company page"),
                               (r.get("_snapshot"), r.get("_url"), "list page")):
            if sha and (sha, kind) not in [(p[0], p[2]) for p in pages]:
                pages.append((sha, url, kind))
    detail_pages = [p for p in pages if p[2] == "company page"][:sample_pages]
    list_pages = [p for p in pages if p[2] == "list page"][:max(1, sample_pages // 2)]
    for sha, url, kind in detail_pages + list_pages:
        html = storage.read_snapshot(source_id, sha)
        if html is None:
            continue
        for field, text in find_hints(html, url, [f for f in missing if f not in hints]).items():
            hints[field] = {"page": kind, "snapshot": sha, "snapshot_source": source_id, "url": url, "html_near": text}
    rules = set(sources.field_names(spec.get("extract"), spec.get("detail")))
    return {
        "source": source_id,
        "records": len(records),
        "fill": fill,
        "missing_no_rule": [f for f in missing if f not in rules],
        "missing_with_rule": [f for f in missing if f in rules],
        "hints": hints,
        "note": "hints are places in saved pages that look like a missing field. Look at them with show_html "
                "(snapshot + snapshot_source) and add a selector only if the value is really there. "
                "Never type a value in: every value must be read by a rule and found in its page.",
    }
