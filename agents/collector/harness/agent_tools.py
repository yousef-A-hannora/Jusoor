"""
The harness tools as the open-model agent sees them: JSON schemas + safe executors.

Small open models follow rules less reliably than large ones, so the rules
that matter are enforced HERE, in code, not only in the prompt:
  - each role gets an allow-list of tools (the reviewer cannot collect or edit)
  - run_source is capped at AGENT_MAX_PAGES pages / URLs per call
  - save_rules (harness/sources.py, shared by every agent) writes only to sources.agent.yaml
    (never sources.yaml), only the allowed keys, only http(s) URLs, only web sources, and
    resets approval: a person approves full runs
  - honest mode, robots.txt, block detection and the 1000 MB budget are already
    enforced inside harness.tools / scrapling_mcp (no tool takes a bypass option)
  - tool results are cut to AGENT_TOOL_RESULT_CHARS so a small context is not flooded
"""

import json


from harness import calllog
from harness import config
from harness import tools


def spec(name, description, properties=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or []}}}


STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}

TOOL_SPECS = {
    "list_sources": spec("list_sources", "List all sources (id, kind, group, ready, missing keys)."),
    "show_source": spec("show_source", "Show the full sources.yaml entry of one source (urls, pagination, extract rules).",
                        {"source_id": STR}, ["source_id"]),
    "inspect_url": spec("inspect_url",
                        "Fetch ONE page through the Scrapling MCP server (honest mode, robots.txt checked). "
                        "Saves a snapshot and returns status, blocked, snapshot id, page outline and text preview.",
                        {"url": STR}, ["url"]),
    "show_html": spec("show_html",
                      "Show the REAL HTML of a saved snapshot, optionally only the parts matching a CSS selector. "
                      "Write selectors only from what this returns.",
                      {"snapshot": STR, "css": STR,
                       "snapshot_source": {"type": "string", "description": "'_probe' (default) or a source id"}},
                      ["snapshot"]),
    "test_extract": spec("test_extract",
                         "Try extract rules on a saved snapshot (no web request). rules_json example: "
                         "{\"mode\":\"selectors\",\"item_selector\":\"div.card\",\"fields\":{\"company_name\":\"h3::text\","
                         "\"link\":{\"css\":\"a::attr(href)\",\"absolute\":true}},\"required\":[\"company_name\"]}",
                         {"snapshot": STR, "url": STR, "rules_json": STR, "source_id": STR,
                          "snapshot_source": STR},
                         ["snapshot", "url"]),
    "save_rules": spec("save_rules",
                       "The only way to change a source: saves urls / pagination / extract / detail rules into "
                       "sources.agent.yaml (sources.yaml is never changed; a person approves full runs). For a new "
                       "source also give title and signal. contract='company': every field must be a company contract field.",
                       {"source_id": STR,
                        "extract_json": {"type": "string", "description": "the list-page extract rules as JSON"},
                        "urls_json": {"type": "string", "description": "JSON list of start URLs (optional for an existing source)"},
                        "pagination_json": {"type": "string", "description": "JSON pagination object (optional)"},
                        "detail_json": {"type": "string", "description": "company-page rules: {\"link_field\" (or \"url_template\": \"https://site/data/{source_record_id}\"): ..., "
                                        "\"fields\": {name: css}, \"max_per_page\": N} (optional)"},
                        "contract": {"type": "string", "description": "'company' for a company directory"},
                        "dedupe_key": STR, "title": STR, "signal": STR, "country": STR,
                        "fetch": {"type": "string", "description": "'http' (default) or 'browser' for JavaScript pages"},
                        "timeout": {"type": "integer", "description": "seconds to wait for one page of this site (5-60, default 30); lower it for a site that often hangs"}},
                       ["source_id", "extract_json"]),
    "test_detail": spec("test_detail", "Try company-page rules (JSON {field: css}) on a saved company page (no web request).",
                        {"snapshot": STR, "url": STR, "fields_json": STR, "snapshot_source": STR},
                        ["snapshot", "url", "fields_json"]),
    "field_coverage": spec("field_coverage", "How full each company field is, with hints (saved page + nearby HTML) "
                           "where a missing field may be.", {"source_id": STR}, ["source_id"]),
    "source_health": spec("source_health", "Last run vs the baseline saved at approval; needs_repair when the site changed.",
                          {"source_id": STR}, ["source_id"]),
    "run_source": spec("run_source", "Collect a source (web pages via Scrapling MCP). Capped at a few pages per call.",
                       {"source_id": STR, "max_pages": INT, "max_urls": INT, "start_page": INT}, ["source_id"]),
    "verify_source": spec("verify_source",
                          "Anti-hallucination check: keep only records whose values are found in their saved page.",
                          {"source_id": STR}, ["source_id"]),
    "source_stats": spec("source_stats", "Record count, size, filled fields and a sample of a source.",
                         {"source_id": STR}, ["source_id"]),
    "read_rejected": spec("read_rejected", "Show the first records verify rejected for a source, with the reason.",
                          {"source_id": STR, "limit": INT}, ["source_id"]),
    "budget": spec("budget", "How much of the data budget (default 1000 MB) is used."),
    "warehouse_sql": spec("warehouse_sql", "Read-only SQL (SELECT/WITH/DESCRIBE) on the DuckDB warehouse.",
                          {"query": STR}, ["query"]),
}

ROLE_TOOLS = {
    "scraper": ["list_sources", "show_source", "inspect_url", "show_html", "test_extract", "test_detail", "save_rules",
                "run_source", "verify_source", "source_stats", "read_rejected", "field_coverage", "source_health",
                "budget"],
    "reviewer": ["list_sources", "show_source", "inspect_url", "show_html", "test_extract", "test_detail",
                 "verify_source", "source_stats", "read_rejected", "field_coverage", "source_health", "budget"],
    "analyst": ["list_sources", "source_stats", "budget", "warehouse_sql"],
}


def tool_specs(role):
    return [TOOL_SPECS[name] for name in ROLE_TOOLS[role]]


def tools_as_text(role):
    """Tool list for models without native tool calling (json mode)."""
    lines = []
    for item in tool_specs(role):
        function = item["function"]
        props = function["parameters"]["properties"]
        required = function["parameters"]["required"]
        args = []
        for name in props:
            args.append(name + ("" if name in required else "?") + ": " + props[name].get("type", "string"))
        lines.append("- " + function["name"] + "(" + ", ".join(args) + "): " + function["description"])
    return "\n".join(lines)


# ---- executors ----

async def execute(name, arguments, role, max_pages_cap=None, via="open-model agent"):
    """Run one tool for the agent and log it (harness/calllog.py). Never raises: errors come back as {"error": ...}."""
    return calllog.record(name, arguments, await _execute(name, arguments, role, max_pages_cap), via)


async def _execute(name, arguments, role, max_pages_cap=None):
    if name not in ROLE_TOOLS[role]:
        return {"error": "tool '" + name + "' is not allowed for the " + role + " role. Allowed: " + ", ".join(ROLE_TOOLS[role])}
    cap = max_pages_cap or config.AGENT_MAX_PAGES
    a = dict(arguments or {})
    if "_unparsed" in a:
        return {"error": "arguments were not valid JSON: " + str(a["_unparsed"])[:300]}
    try:
        if name == "list_sources":
            return tools.list_sources()
        if name == "show_source":
            return tools.show_source(a["source_id"])
        if name == "inspect_url":
            return await tools.inspect_url(a["url"])
        if name == "show_html":
            return tools.show_snapshot_html(a["snapshot"], css=a.get("css") or None,
                                            snapshot_source=a.get("snapshot_source") or tools.PROBE_SOURCE)
        if name == "test_extract":
            return tools.test_extract(a["snapshot"], a["url"], rules=a.get("rules_json") or None,
                                      source_id=a.get("source_id") or None,
                                      snapshot_source=a.get("snapshot_source") or tools.PROBE_SOURCE)
        if name == "save_rules":
            return tools.save_rules(**{k: a.get(k) for k in ("source_id", "extract_json", "urls_json", "pagination_json",
                                                             "detail_json", "contract", "dedupe_key", "title", "signal",
                                                             "country", "fetch", "timeout")})
        if name == "test_detail":
            return tools.test_detail(a["snapshot"], a["url"], a["fields_json"],
                                     snapshot_source=a.get("snapshot_source") or tools.PROBE_SOURCE)
        if name == "field_coverage":
            return tools.field_coverage(a["source_id"])
        if name == "source_health":
            return tools.source_health(a["source_id"])
        if name == "run_source":
            pages = min(int(a.get("max_pages") or cap), cap)
            urls = min(int(a.get("max_urls") or cap), cap)
            result = await tools.run_source(a["source_id"], max_pages=pages, max_urls=urls, start_page=a.get("start_page"))
            if isinstance(result, dict):
                result["agent_cap"] = {"max_pages": pages, "max_urls": urls}
            return result
        if name == "verify_source":
            return tools.verify_source(a["source_id"])
        if name == "source_stats":
            return tools.source_stats(a["source_id"])
        if name == "read_rejected":
            return tools.read_rejected(a["source_id"], int(a.get("limit") or 5))
        if name == "budget":
            return tools.budget()
        if name == "warehouse_sql":
            return tools.warehouse_sql(a["query"])
    except KeyError as error:
        return {"error": "missing argument " + str(error)}
    except Exception as error:                     # report, never crash the loop
        return {"error": type(error).__name__ + ": " + str(error)[:500]}
    return {"error": "unknown tool " + name}


def to_text(result, limit=None):
    limit = limit or config.AGENT_TOOL_RESULT_CHARS
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > limit:
        text = text[:limit] + " ...[cut: " + str(len(text) - limit) + " more chars; ask for a narrower css or fewer rows]"
    return text
