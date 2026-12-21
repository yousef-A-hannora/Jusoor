# Collector v2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An always-on collector: discovery -> per-site queue -> memory-sized worker pool -> generic + rule extraction -> staging -> clean/dedup/level in PostgreSQL.

**Architecture:** New package `harness/collector/` on top of the existing harness (Scrapling MCP client, robots, rules, ingest cleaners). One Python process: a supervisor starts asyncio worker tasks; workers use sync psycopg connections through `asyncio.to_thread` (Windows: MCP stdio needs the Proactor loop, psycopg async does not work there). Politeness is enforced in PostgreSQL at claim time.

**Tech Stack:** Python 3.14, psycopg 3, psutil, lxml, Scrapling MCP (existing), PostgreSQL 17, SearXNG (docker), Common Crawl index API.

**Spec:** `docs/superpowers/specs/2026-12-19-collector-v2-design.md`

## Global Constraints

- Honest mode only: `config.USER_AGENT`, `impersonate=None`, `stealthy_headers=False`, `solve_cloudflare=False`.
- robots.txt checked before every page; at least `config.DELAY_SECONDS` (2.0) between requests to one site, or the robots crawl delay if longer.
- Blocked (401/403/429/503, challenge, CAPTCHA via `scrapling_mcp.looks_blocked`) = site status `blocked`, no retry with another identity.
- Company data only: emails through `ingest.clean_email` (free-mail dropped), descriptions through the `clean_desc` rule (no email/phone inside, 15-2000 chars).
- Every staged record keeps `_source`, `_url`, `_snapshot`, `_fetched_via`, `_collected_at`, `source_url`.
- Directories need a person's approval before full runs (`approved: true` in rules); agent rules not approved run `config.AGENT_MAX_PAGES` list pages only.
- Levels: gold = (phone or email) + industry + description; silver = (phone or email) + industry; bronze = rest.
- `company_key`: `d:<domain>|<country>` if domain else `n:<md5(normalized_name|country|city)>`.
- Memory reserve 1300 MB; supervisor tick 30 s; at most 2 browser workers; load average cap 1.8 x (cpu_count / 2).
- DSN from env `JUSOOR_PG_DSN`; SearXNG from `JUSOOR_SEARXNG_URL` (default `http://127.0.0.1:8888`).

## Review Focus

- SearXNG not running: discovery must skip it with a logged reason, not crash the run.
- A site whose robots.txt cannot be fetched: treat as `robots.allowed` does today (existing behaviour), never loop.
- Two workers claiming the same site at once: second claim must get another site or nothing (test in Task 2).
- A company page with JSON-LD that names a person (`@type: Person`): must not become a company record (test in Task 3).
- Memory dropping during a run: supervisor stops browser workers first (test in Task 5).

---

### Task 1: Schema, DB helpers, migration
**Files:** Create `schema/collector_pg.sql`, `harness/collector/__init__.py`, `harness/collector/db.py`, `harness/collector/migrate.py`
**Produces:** `db.connect(dsn=None) -> psycopg.Connection` (autocommit), `db.init_schema(conn)`, `migrate.from_duckdb(conn, duckdb_path) -> dict counts`.
- [ ] Tables per spec 5.2: `crawl.sites`, `crawl.frontier`, `staging.records`, `core.companies` (+`data_level`), views `gold|silver|bronze.companies`, `analytics.company_sources`, `analytics.level_changes`, `meta.rejected_companies`, `discovery.queries`, `discovery.candidates`, sequence `core.company_id_seq`.
- [ ] Migration copies `analytics.companies` and `analytics.company_sources` from DuckDB keeping `company_id`; sets the sequence above max id.
- [ ] Test (DB, skipped without `JUSOOR_TEST_PG_DSN`): init twice is idempotent.

### Task 2: Frontier (per-site queue + politeness)
**Files:** Create `harness/collector/frontier.py`
**Produces:** `add_site(conn, domain, kind, status, origin, country=None, category=None, source_id=None) -> int`, `enqueue(conn, site_id, url, kind, depth=0, meta=None) -> bool`, `claim(conn, browser: bool) -> dict | None`, `finish(conn, item_id, state, error=None)`, `block_site(conn, site_id, reason)`, `set_needs_browser(conn, site_id)`, `ready_count(conn, browser: bool) -> int`.
- [ ] Tests: claim twice on one site within delay -> second returns None; two sites -> two claims; blocked site never claimed; enqueue same url twice -> False.

### Task 3: Structured extraction + JS detection + directory detection
**Files:** Create `harness/collector/structured.py`, `harness/collector/fetcher.py`
**Produces:** `structured.extract_company(html, url) -> dict` (contract field names), `structured.contact_links(html, url) -> list[str]` (same host, max 2), `structured.looks_like_directory(html, url) -> bool`, `fetcher.needs_js(html) -> bool`, `async fetcher.fetch(client, url, browser) -> page`.
- [ ] Tests: JSON-LD LocalBusiness -> name/phone/email/address/description; `@type: Person` ignored; OpenGraph site name fallback; tel/mailto; ItemList of 10 orgs -> directory; empty React shell -> needs_js; full page -> not.

### Task 4: Clean, key, level, pipeline
**Files:** Create `harness/collector/clean.py`, `harness/collector/pipeline.py`
**Produces:** `clean.to_company(raw) -> (rec | None, reasons)`, `clean.company_key(rec) -> str`, `clean.data_level(rec) -> str`, `clean.readiness(rec) -> str`, `pipeline.process(conn, limit=2000) -> dict`.
- [ ] Tests: level rules; key rules; DB test: staged record inserted bronze, second record same domain adds phone+industry -> silver, `level_changes` row, `company_sources` two rows, `company_id` unchanged; reject goes to `meta.rejected_companies`.

### Task 5: Workers + supervisor
**Files:** Create `harness/collector/worker.py`, `harness/collector/supervisor.py`
**Produces:** `supervisor.plan(avail_mb, load, ready_http, ready_browser, n_http, n_browser, cost_http, cost_browser, cfg) -> (d_http, d_browser)`, `async supervisor.run(minutes, ...) -> dict`, `async worker.loop(...)`.
- [ ] Tests (pure): enough memory + ready sites -> +1; below reserve -> browser stopped first; no ready sites -> no new worker; load over cap -> no new worker.
- [ ] Worker kinds: `home` (company site: extract, directory check, enqueue contact pages), `contact` (merge into the same record), `list` (rules), `detail` (rules). Blocked -> `block_site`; empty/JS -> retry once with browser if allowed.

### Task 6: Discovery
**Files:** Create `harness/collector/discovery.py`, `harness/collector/categories.yaml`, `deploy/docker-compose.yml`, `deploy/searxng/settings.yml`
**Produces:** `discovery.build_queries(categories, countries) -> list[dict]`, `discovery.searxng(query) -> list[str] | None`, `discovery.commoncrawl(pattern, limit) -> list[str] | None`, `discovery.add_candidates(conn, urls, origin, country, category) -> int`, `discovery.seed_rule_sources(conn) -> int`, `discovery.country_of(host) -> str | None`.
- [ ] Tests: query building; host filter drops social/global sites; country from TLD.

### Task 7: CLI + status
**Files:** Create `harness/collector/__main__.py`
- [ ] `python -m harness.collector init | migrate | discover | run --minutes N | status`.
- [ ] Run all tests, then a 5-minute run, then `status`.
