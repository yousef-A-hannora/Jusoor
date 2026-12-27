"""
Jusoor MCP server: exposes the harness tools to Claude or any MCP client.

Inside, every web fetch goes to the Scrapling MCP server (this server is
also an MCP client of Scrapling). Start (stdio):
    python -m harness.server
"""

from typing import Optional

from mcp.server import MCPServer

from harness import calllog
from harness import tools

INSTRUCTIONS = """Jusoor data harness (B2B leads in EG, SA, AE, KW). Full playbook: agents/site_setup.md.
New site: inspect_url -> show_html -> test_extract (list page) -> inspect_url + show_html + test_detail (one company
page) -> save_rules (contract: company) -> run_source (trial pages) -> verify_source -> field_coverage -> fix -> report.
Repair: source_health -> read_rejected -> show_html on the newest pages -> save_rules -> trial run again.
Rules: change sources only with save_rules (never edit files); a person approves full runs; company fields only (no
people in crawl rules: decision makers are collected by code, RULES.md rule 1); never bypass blocks or CAPTCHAs; respect robots.txt; write selectors only from HTML you
saw with show_html; report numbers from tool output, never from memory."""

server = MCPServer(name="jusoor", title="Jusoor data harness", instructions=INSTRUCTIONS, version="1.0")


@server.tool()
def list_sources() -> list:
    """List all sources with group, kind, signal type, and whether their keys/files are ready."""
    return calllog.record("list_sources", dict(locals()), tools.list_sources(), "mcp")


@server.tool()
async def inspect_url(url: str) -> dict:
    """Fetch a page through Scrapling MCP (stealthy browser), save a snapshot, return status, outline and text preview."""
    return calllog.record("inspect_url", dict(locals()), await tools.inspect_url(url), "mcp")


@server.tool()
def show_html(snapshot: str, css: Optional[str] = None, snapshot_source: str = "_probe") -> dict:
    """Show the real HTML of a saved snapshot (optionally only the parts matching a CSS selector)."""
    return calllog.record("show_html", dict(locals()), tools.show_snapshot_html(snapshot, css=css, snapshot_source=snapshot_source), "mcp")


@server.tool()
def test_extract(snapshot: str, url: str, rules_json: Optional[str] = None, source_id: Optional[str] = None,
                 snapshot_source: str = "_probe") -> dict:
    """Try extract rules (JSON) or a source's rules on a saved snapshot. Makes no web request."""
    return calllog.record("test_extract", dict(locals()), tools.test_extract(snapshot, url, rules=rules_json, source_id=source_id, snapshot_source=snapshot_source), "mcp")


@server.tool()
async def run_source(source_id: str, max_pages: Optional[int] = None, max_urls: Optional[int] = None,
                     start_page: Optional[int] = None) -> dict:
    """Collect a source (web via Scrapling MCP, or bulk/API). Returns a summary.
    start_page (1 = first): continue after the list pages already collected."""
    return calllog.record("run_source", dict(locals()), await tools.run_source(source_id, max_pages=max_pages, max_urls=max_urls,
                                                                              start_page=start_page), "mcp")


@server.tool()
def verify_source(source_id: str) -> dict:
    """Reviewer check: keep only records whose values are found in their saved page; reject the rest."""
    return calllog.record("verify_source", dict(locals()), tools.verify_source(source_id), "mcp")


@server.tool()
def source_stats(source_id: str) -> dict:
    """Record count, size and filled fields of a source."""
    return calllog.record("source_stats", dict(locals()), tools.source_stats(source_id), "mcp")


@server.tool()
def show_source(source_id: str) -> dict:
    """The full definition of one source (urls, pagination, extract and detail rules, approved, needs_repair)."""
    return calllog.record("show_source", dict(locals()), tools.show_source(source_id), "mcp")


@server.tool()
def test_detail(snapshot: str, url: str, fields_json: str, snapshot_source: str = "_probe") -> dict:
    """Try company-page rules (JSON {field: css}) on a saved company page. Makes no web request."""
    return calllog.record("test_detail", dict(locals()), tools.test_detail(snapshot, url, fields_json, snapshot_source=snapshot_source), "mcp")


@server.tool()
def save_rules(source_id: str, extract_json: str, urls_json: Optional[str] = None, pagination_json: Optional[str] = None,
               detail_json: Optional[str] = None, contract: Optional[str] = None, dedupe_key: Optional[str] = None,
               title: Optional[str] = None, signal: Optional[str] = None, country: Optional[str] = None,
               fetch: Optional[str] = None, timeout: Optional[int] = None) -> dict:
    """The only way to change a source: writes sources.agent.yaml (needs a person's approval for full runs).
    contract='company' makes every field a company contract field and sends rows through the pipeline gate.
    detail_json: {"link_field": "<list field with the company page URL>", "fields": {name: css}, "max_per_page": N};
    when the list has only an id and the site loads details by script: "url_template": "https://site/data/{source_record_id}"
    in place of link_field."""
    return calllog.record("save_rules", dict(locals()), tools.save_rules(source_id, extract_json, urls_json=urls_json, pagination_json=pagination_json,
                            detail_json=detail_json, contract=contract, dedupe_key=dedupe_key, title=title,
                            signal=signal, country=country, fetch=fetch, timeout=timeout), "mcp")


@server.tool()
def read_rejected(source_id: str, limit: int = 5) -> dict:
    """The first rejected records of a source, with the reason."""
    return calllog.record("read_rejected", dict(locals()), tools.read_rejected(source_id, limit), "mcp")


@server.tool()
def field_coverage(source_id: str) -> dict:
    """How full each company field is, and hints (saved page + nearby HTML) where a missing field may be."""
    return calllog.record("field_coverage", dict(locals()), tools.field_coverage(source_id), "mcp")


@server.tool()
def source_health(source_id: str) -> dict:
    """Is the source healthy? Last run vs the baseline saved at approval; needs_repair when the site changed."""
    return calllog.record("source_health", dict(locals()), tools.source_health(source_id), "mcp")


@server.tool()
def budget() -> dict:
    """How much of the data budget (default 1000 MB) is used."""
    return calllog.record("budget", dict(locals()), tools.budget(), "mcp")


@server.tool()
def warehouse_sql(query: str) -> dict:
    """Read-only SQL (SELECT/WITH/DESCRIBE) on the DuckDB warehouse."""
    return calllog.record("warehouse_sql", dict(locals()), tools.warehouse_sql(query), "mcp")


if __name__ == "__main__":
    server.run()
