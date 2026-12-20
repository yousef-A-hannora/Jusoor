"""
The agent tools. One function = one tool. The same functions are used by:
  - the MCP server  (harness/server.py)  -> Claude / any MCP client
  - the CLI         (harness/cli.py)     -> scripts, subagents, cron

Tools (in the order an agent normally uses them):
  list_sources      what sources exist, what they need, are they ready
  show_source       the full definition of one source (urls, pagination, extract, detail)
  inspect_url       fetch a page via Scrapling MCP, save it, return a short map
  show_html         the real HTML of a saved page (selectors are written only from this)
  test_extract      try list-page rules on a saved page (no new request)
  test_detail       try company-page rules on a saved page (no new request)
  save_rules        the only way an agent changes a source (sources.agent.yaml, needs a person's approval)
  run_source        collect a source (web via Scrapling MCP, or bulk/API)
  verify_source     reviewer: re-check every record against its saved pages
  read_rejected     the first rejected records, with the reason
  field_coverage    how full each company field is, with hints where a missing field may be on the page
  source_health     compare the last run with the approved baseline (needs_repair when it broke)
  source_stats      records, size and fields of a source
  budget            how much of the data budget is used
  warehouse_sql     read-only SQL on the DuckDB warehouse
Approving agent rules is NOT a tool: a person runs `python -m harness.cli approve <source>`.
"""

import importlib
import json
import os

import duckdb

from harness import config
from harness import extract
from harness import health
from harness import robots
from harness import runner
from harness import sources
from harness import storage
from harness import verify
from harness.scrapling_mcp import ScraplingClient

PROBE_SOURCE = "_probe"


# Source definitions and the one way agents change them (harness/sources.py)
from harness.sources import AGENT_KEYS, load_sources  # noqa: E402,F401  (kept here: older code imports them from tools)


def needs_ok(spec):
    missing = []
    for key in spec.get("needs_env", []):
        if getattr(config, key, "") == "":
            missing.append(key)
    for name in spec.get("needs_files", []):
        if not os.path.exists(os.path.join(config.INBOX_DIR, name)):
            missing.append("data/inbox/" + name)
    return missing


def list_sources():
    all_sources = load_sources()
    result = []
    for source_id in all_sources:
        spec = all_sources[source_id]
        missing = needs_ok(spec)
        result.append({
            "id": source_id,
            "title": spec.get("title", ""),
            "group": spec.get("group", ""),
            "kind": spec.get("kind", ""),
            "signal": spec.get("signal", ""),
            "ready": len(missing) == 0,
            "missing": missing,
        })
    return result


async def inspect_url(url, use_browser=False, preview_chars=2500):
    allowed = robots.allowed(url)
    if not allowed:
        return {"url": url, "robots_allowed": False, "note": "robots.txt disallows this URL; do not fetch it"}
    async with ScraplingClient() as client:
        page = await client.fetch(url, use_browser=use_browser)
    result = {
        "url": url,
        "robots_allowed": True,
        "status": page["status"],
        "blocked": page["blocked"],
        "via": page["via"],
        "error": page["error"],
    }
    if page["html"] == "":
        return result
    if page["blocked"]:
        result["title"] = extract.outline(page["html"], url, max_items=1)["title"]
        result["note"] = "blocked (status/challenge page). Do not try to bypass; report it."
        return result
    sha = storage.save_snapshot(PROBE_SOURCE, url, page["html"])
    result["snapshot"] = sha
    result["outline"] = extract.outline(page["html"], url)
    result["text_preview"] = extract.page_text(page["html"])[:preview_chars]
    return result


def test_extract(snapshot, url, rules=None, source_id=None, snapshot_source=PROBE_SOURCE, show=5):
    html = storage.read_snapshot(snapshot_source, snapshot)
    if html is None:
        return {"error": "snapshot not found: " + snapshot_source + "/" + snapshot}
    if rules is None:
        rules = load_sources()[source_id]["extract"]
    if isinstance(rules, str):
        rules = json.loads(rules)
    records = extract.extract(html, url, rules)
    return {"count": len(records), "first": records[:show]}


def show_snapshot_html(snapshot, css=None, snapshot_source=PROBE_SOURCE, max_chars=4000):
    """Raw HTML of part of a saved page, so selectors are written from what is really there."""
    from scrapling.parser import Selector
    html = storage.read_snapshot(snapshot_source, snapshot)
    if html is None:
        return {"error": "snapshot not found"}
    if css:
        matches = Selector(content=html).css(css)
        parts = []
        for match in matches[:3]:
            parts.append(str(match.html_content))
        return {"matches": len(matches), "html": "\n----\n".join(parts)[:max_chars]}
    return {"html": html[:max_chars]}


async def run_source(source_id, max_pages=None, max_urls=None, start_page=None, **options):
    all_sources = load_sources()
    if source_id not in all_sources:
        return {"error": "unknown source " + source_id}
    spec = all_sources[source_id]
    missing = needs_ok(spec)
    if missing:
        return {"source": source_id, "skipped": True, "missing": missing}

    if spec["kind"] == "web":
        return await runner.run_web_source(source_id, spec, max_pages=max_pages, max_urls=max_urls,
                                           start_page=start_page)

    module_name, function_name = spec["entry"].split(":")
    function = getattr(importlib.import_module(module_name), function_name)
    arguments = dict(spec.get("options", {}))
    for name in options:
        if options[name] is not None:
            arguments[name] = options[name]
    result = function(**arguments)
    if hasattr(result, "__await__"):
        result = await result
    return result


def verify_source(source_id):
    all_sources = load_sources()
    spec = all_sources.get(source_id, {})
    if spec.get("gate") and sources.trial_only(spec):
        # agent rules not approved yet: check the trial rows exactly like the stage does, but stage nothing
        from harness import pipeline
        return pipeline.stage_source(source_id, spec, dry_run=True)
    if spec.get("gate"):
        # gated crawler sources are checked row by row by harness/pipeline.py without rewriting
        # data/raw (rewriting it while the crawler appends would lose rows)
        from harness import pipeline
        return {"source": source_id, "note": "gated source: checked by the pipeline stage, raw files left as they are",
                "stage": pipeline.stage_source(source_id, spec)}
    return verify.verify_source(source_id, spec)


def source_stats(source_id):
    folder = os.path.join(config.RAW_DIR, source_id)
    size = storage.folder_size_bytes(folder) + storage.folder_size_bytes(os.path.join(config.SNAPSHOT_DIR, source_id))
    records = storage.read_records(source_id)
    fields = {}
    for record in records:
        for name in record:
            if not name.startswith("_"):
                if record[name] not in (None, "", []):
                    fields[name] = fields.get(name, 0) + 1
    parquet_rows = 0
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if name.endswith(".parquet"):
                path = os.path.join(folder, name).replace("\\", "/")
                parquet_rows = parquet_rows + duckdb.connect().execute(
                    "SELECT COUNT(*) FROM read_parquet('" + path + "')").fetchone()[0]
    return {
        "source": source_id,
        "jsonl_records": len(records),
        "parquet_rows": parquet_rows,
        "size_mb": round(size / 1024 / 1024, 2),
        "filled_fields": fields,
        "sample": records[:3],
    }


def budget():
    return storage.budget_status()


def warehouse_sql(query, limit=50):
    lowered = query.strip().lower()
    if not (lowered.startswith("select") or lowered.startswith("with") or lowered.startswith("describe") or lowered.startswith("show")):
        return {"error": "read-only: SELECT / WITH / DESCRIBE / SHOW only"}
    db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
    cursor = db.execute(query)
    columns = []
    for item in cursor.description:
        columns.append(item[0])
    rows = cursor.fetchmany(limit)
    result_rows = []
    for row in rows:
        values = []
        for value in row:
            if value is None:
                values.append(None)
            else:
                values.append(str(value))
        result_rows.append(values)
    db.close()
    return {"columns": columns, "rows": result_rows}


# ---- tools for building and repairing a source (any agent: MCP, CLI, open-model loop) ----

def show_source(source_id):
    all_sources = load_sources()
    if source_id not in all_sources:
        return {"error": "unknown source " + source_id}
    spec = dict(all_sources[source_id])
    if sources.is_agent_source(spec):
        spec["needs_repair"] = health.is_flagged(source_id)
    return spec


def save_rules(source_id, extract_json, urls_json=None, pagination_json=None, detail_json=None, contract=None,
               dedupe_key=None, title=None, signal=None, country=None, fetch=None, timeout=None):
    return sources.save_rules(source_id, extract_json, urls_json=urls_json, pagination_json=pagination_json,
                              detail_json=detail_json, contract=contract, dedupe_key=dedupe_key, title=title,
                              signal=signal, country=country, fetch=fetch, timeout=timeout)


def test_detail(snapshot, url, fields_json, snapshot_source=PROBE_SOURCE):
    """Try company-page rules ({name: css}) on a saved company page. Makes no web request."""
    html = storage.read_snapshot(snapshot_source, snapshot)
    if html is None:
        return {"error": "snapshot not found: " + snapshot_source + "/" + snapshot}
    fields = json.loads(fields_json) if isinstance(fields_json, str) else fields_json
    if not isinstance(fields, dict) or not fields:
        return {"error": "fields_json must be an object {name: css}"}
    found = extract.extract_detail(html, url, fields)
    return {"found": found, "empty_fields": [name for name in fields if name not in found]}


def read_rejected(source_id, limit=5):
    """First rejected records of a source with the reason (verify_source and the pipeline stage)."""
    out = {}
    for kind in ("rejected_", "rejected_stage_"):
        path = os.path.join(config.REPORT_DIR, kind + source_id + ".jsonl")
        if not os.path.exists(path):
            continue
        rows, total = [], 0
        with open(path, encoding="utf-8") as f:
            for line in f:
                total += 1
                if len(rows) < limit:
                    rows.append(json.loads(line))
        out[kind.rstrip("_")] = {"rejected": total, "first": rows}
    return out or {"rejected": 0, "note": "nothing rejected (or verify_source not run yet)"}


def field_coverage(source_id):
    return health.field_coverage(source_id)


def source_health(source_id):
    return health.source_health(source_id)


def approve(source_id):
    """A PERSON approves an agent's rules (CLI only, never an agent tool): full runs allowed, baseline saved."""
    spec = load_sources().get(source_id)
    if spec is None or not sources.is_agent_source(spec):
        return {"error": source_id + " has no agent rules in sources.agent.yaml"}
    baseline = health.set_baseline(source_id)          # needs a trial run; also clears needs_repair
    if "error" in baseline:
        return baseline
    result = sources.set_approved(source_id, True)
    result["baseline"] = baseline["metrics"]
    return result

