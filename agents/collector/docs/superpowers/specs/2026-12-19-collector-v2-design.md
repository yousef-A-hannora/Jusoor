# Collector v2: always-on crawler on one VPS (design)

Date: 2026-12-19. Status: draft, waiting for approval.

## 1. Why

The warehouse has 1,265,065 companies (build of 13 Dec 2026). The priority now is **new companies**. The
collector should find new sources by itself, take as many fields as each source offers, and run all the time
on one small VPS (4 GB RAM, 2 vCPU), without a person starting each run.

Filling a company's missing fields from *other* sites is not the collector's job: that is agent 4 (lead enricher).

## 2. Goals, non-goals, anti-goals

Goals
- Discover new directories and standalone company sites per business category and country (EG, SA, AE, KW).
- From each source, extract every schema field the source has (list page + company page + structured data).
- Run many scrapers in parallel, their number set by free RAM, never crashing the VPS.
- Deduplicate and store each company in gold / silver / bronze by completeness, in PostgreSQL.
- Keep every existing harness rule (agents/RULES.md): honest mode, robots.txt, 2 s per site, no personal data,
  provenance on every record, `verify` before a source counts, a person approves full runs.

Non-goals
- Searching other sites to fill a company's missing fields (agent 4).
- Need signals and scoring (agent 5).
- Paid APIs: there is no budget for search APIs.

Anti-goals (a failure even if it "works")
- Getting past a block, CAPTCHA, login or Cloudflare challenge, or hiding who we are.
- Saving personal data.
- Records that cannot be traced back to a saved page.
- Running out of memory and killing PostgreSQL.

## 3. Constraints

- VPS: 4 GB RAM, 2 vCPU, Linux, Docker. Disk size not known yet (snapshots need a retention rule, see 5.7).
- A headless Chrome page uses about 300-500 MB and a lot of CPU; at most 2 can run at once on this machine.
- Politeness is per site (2 s, or the robots.txt crawl delay if longer). Parallel speed comes from crawling many
  sites at once, not from many workers on one site.
- The agent 3 team reads `gold/silver/bronze.companies` and `analytics.*`; those names and columns must keep working.

## 4. Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| A. Extend the current harness: same rules, extractors, Scrapling MCP; add PostgreSQL, a per-site queue, a memory-aware worker pool and a discovery stage | Reuses tested code and rules; fastest to working; Python async is enough for this load | **Chosen** (builder's call: no deadline was given, so the lower-risk path) |
| B. Rewrite as a new service on a crawling framework (Scrapy / Crawlee) | Mature scheduling, but the rules, verify, health and agent tools would have to be rebuilt and re-tested | Rejected |
| C. Keep DuckDB, workers write files, rebuild the warehouse in batches | No new database, but DuckDB has one writer and the full rebuild gets slower with every source | Rejected: the user chose PostgreSQL |

Workers are **per site, not per category**. The user's idea of "20 scrapers, one per category" is kept in the
discovery stage: categories drive the search queries. Once a site is found, its pages go into that site's queue,
and any free worker takes the next page from any site whose 2 s wait has passed. This gives the same coverage
of categories without workers waiting on the same site.

Three databases for gold / silver / bronze were considered and replaced by **one PostgreSQL database with a
`data_level` column** (builder's call): a company changes level when it gains fields, and separate databases
would turn every change into a move between databases. The `gold`, `silver`, `bronze` schemas stay as views
with the same columns, so readers see no change.

## 5. Design

### 5.1 Processes (docker compose on the VPS)

| Container | Memory (target) | Job |
|---|---|---|
| `postgres` | 1 GB limit (`shared_buffers` 256 MB) | warehouse, queues, staging |
| `searxng` | 300 MB limit, localhost only, no Redis | search for discovery |
| `collector` | the rest | supervisor + workers + pipeline |
| OS + headroom | ~700 MB | plus 2 GB swap as a safety net, not a working area |

### 5.2 Database layout (PostgreSQL)

- `crawl.sites`: one row per site: domain, kind (`directory` / `company_site`), status (`candidate`, `trial`,
  `approved`, `blocked`, `needs_repair`, `rejected`), `next_allowed_at`, crawl delay, robots.txt cache, needs_browser flag.
- `crawl.frontier`: URLs to fetch: site, url, kind (`list` / `detail` / `home` / `contact`), depth, attempts, state.
  Workers take work with `SELECT ... FOR UPDATE SKIP LOCKED`, only from sites whose `next_allowed_at` has passed,
  and set `next_allowed_at = now() + delay` in the same transaction. This is what enforces 2 s per site across all workers.
- `crawl.snapshots`: page hash, url, fetched_at, via (`http` / `browser`), path to the compressed HTML on disk.
- `staging.records`: raw extracted records with provenance (`_source`, `_url`, `_snapshot`, `_fetched_via`, `_collected_at`).
- `core.companies`: one table, the 24 columns of `schema/warehouse_companies.sql` plus `data_level`.
- `gold.companies`, `silver.companies`, `bronze.companies`: views on `core.companies` filtered by level.
- `analytics.*`, `meta.*`: same names as today (`company_sources`, `fact_signal`, `level_changes`, `source_catalog`,
  `rejected_companies` ...).
- `discovery.queries`, `discovery.candidates`: search queries run, and domains found with their score and origin.

The 1,265,065 companies in DuckDB are loaded once into PostgreSQL (the hand-off zip already has a portable copy),
keeping `company_id` and `company_key`, so ids never change.

### 5.3 Fetching (honest mode, as today)

For each URL:
1. robots.txt check (cached per site). Disallowed: skip and record it.
2. HTTP fetch through Scrapling `make_request` with our own User-Agent (current `harness/scrapling_mcp.py`).
3. If blocked (401/403/429, CAPTCHA, challenge page; `looks_blocked`): stop the site, set status `blocked`,
   back off, report it. **No stealth, no retry with another identity.**
4. If not blocked but the page needs JavaScript (the expected content is missing: no cards / no fields, very small
   body, or a known JS-app shell), fetch it once with `browser_fetch_once` using our own User-Agent,
   `solve_cloudflare: false`. If the browser works, set the site's `needs_browser` flag so its next pages go
   straight to a browser worker.
5. Save the compressed snapshot, then extract.

### 5.4 Extraction: as many fields as the source has

In this order, a later step only fills a field that is still empty:
1. Structured data in the page: JSON-LD (`Organization`, `LocalBusiness` and subtypes), microdata, RDFa, OpenGraph.
2. Generic signals: `tel:` and `mailto:` links, `og:site_name`, `<address>`, map embeds (lat/lon), social links.
3. The site's own rules (`sources.yaml` / `save_rules`): list page cards, then the company page.
4. For a standalone company site: the home page plus at most two pages from the same site (contact, about), found by link text.

Then the existing filters run: personal emails and phones dropped (rule 1), `verify` checks each value is in the saved page.

### 5.5 Supervisor: workers sized by free memory

- Every 30 s, read `MemAvailable` (from `/proc/meminfo`) and the 1-minute load average.
- Keep a reserve of 1.3 GB for PostgreSQL, SearXNG and the OS.
- Worker costs are measured at start-up, not guessed (planning figures: HTTP worker ~60 MB, browser worker ~450 MB).
- Start one worker at a time while: free memory minus reserve is more than the next worker's cost, and there are more
  ready sites than workers, and load is below ~1.8 (2 vCPU).
- Browser workers: at most 2. Under memory pressure, stop browser workers first, then HTTP workers. A stopped
  worker finishes its current page first.
- HTTP workers are async tasks sharing Scrapling MCP clients (one MCP process per few workers, measured), not one
  process each; browser workers each hold one browser page.
- The user's "every 5 minutes" is replaced by 30 s (builder's call): one Chrome page can take 400 MB in seconds.

### 5.6 Discovery of new sources

Inputs:
- **SearXNG** (the user's choice): queries built from category × country × city, in Arabic and English
  ("دليل شركات مقاولات الرياض", "food factories directory Egypt" ...). Engines that accept metasearch (DuckDuckGo,
  Brave, Mojeek, Qwant, Wikipedia). If an engine blocks, SearXNG suspends it and we leave it suspended. A few
  seconds between queries; hundreds of queries a day.
- **Common Crawl index** (free): URLs on `.eg`, `.sa`, `.ae`, `.kw` with directory-like paths.
- **Outbound links** from the ~150k company websites already in the warehouse, ranked by how many companies link to them.
- **Fixed seed lists**: chambers of commerce, industrial bodies, exhibition exhibitor lists.

Each candidate domain is scored as a `directory` (many company-like cards, pagination) or a `company_site` (one company).
- `company_site`: extracted directly with the generic extractor (5.4), no rules needed.
- `directory`: the site agent (`agents/site_setup.md`, Haiku or an open model through `.env`) writes rules and runs a
  trial. **A person approves before any full run** (unchanged). Approved directories go into the frontier.

The category list (about 20, e.g. construction, food, healthcare, logistics ...) is a config file; the builder
proposes the first list from the industry values already in the warehouse.

### 5.7 Pipeline: staging to gold / silver / bronze

Runs every few minutes in one process (one writer):
1. Clean: port the DuckDB macros in `warehouse/build.py` to SQL / Python (E.164 phones, domains, personal email filter, name rules).
2. Rejects go to `meta.rejected_companies` with the reason.
3. Deduplicate: `company_key` as today (`d:<domain>|<country>`, else `n:<hash of name, country, city>`), plus the existing
   name + location merge (same normalized name, within ~300 m).
4. Merge with the existing company: keep `company_id`, fill empty fields, add a row to `analytics.company_sources`.
5. Level: gold = contact + industry + description; silver = contact + industry; bronze = the rest. A change of level
   is written to `analytics.level_changes`.

Snapshots: compressed; kept for N days (default 30), and always kept for pages that are the `source_url` of a record.
The data budget rule (rule 9) becomes a disk budget on the VPS.

### 5.8 Monitoring

`python -m harness.cli status` (and a small read-only page later): workers by type, free memory, pages per hour,
sites by status (blocked, needs_repair, waiting for approval), new companies per level per day.

### 5.9 Tests (no internet, as today)

Extend the existing tests: per-site politeness across several workers, blocked page stops the site, JS detection,
structured data extraction, supervisor decisions from fake memory readings, dedup and level changes on PostgreSQL
(test database in a temporary container or a throwaway schema).

## 6. Work plan (phases)

| # | Phase | Done when |
|---|---|---|
| 0 | VPS + docker compose (postgres, searxng, collector), swap, backups of the database | `docker compose up` runs all three |
| 1 | PostgreSQL schema + one-time load of the 1.27M companies; `gold/silver/bronze` views | agent 3 queries return the same counts as DuckDB |
| 2 | Per-site queue and politeness in PostgreSQL; fetcher (HTTP, JS fallback, stop on block) | test: 5 workers, one site, never < 2 s apart |
| 3 | Generic extractor (JSON-LD, microdata, OpenGraph, tel/mailto) + existing rules | coverage on 3 existing sources is equal or better |
| 4 | Supervisor (memory-aware pool) | test with fake memory; on the VPS stays above the reserve for 24 h |
| 5 | Incremental pipeline: clean, dedup, level, provenance | new records reach the right level with `source_url` |
| 6 | Discovery: SearXNG, Common Crawl, outbound links, seeds; scoring; hand-off to the site agent | first 50 candidates scored |
| 7 | Monitoring command | shows the numbers in 5.8 |
| 8 | 72-hour run on the VPS, then a report from tool output | report written |

Phases 2-3 and 6 can be built in parallel; phase 1 comes first.

## 7. Calls the builder made (check these)

- Approach A (extend the harness) instead of a rewrite.
- One database with `data_level` and views, instead of three databases.
- Memory check every 30 s instead of every 5 minutes; reserve 1.3 GB; at most 2 browser workers.
- Workers per site, categories used for discovery.
- Snapshot retention 30 days.
- Standalone company sites need no per-site approval: the generic extractor is code, reviewed and tested once, and
  reads at most 3 pages per site. Directories keep the per-site approval.

## 8. Requested and refused

| Request | Decision | Why |
|---|---|---|
| When a scraper is blocked, switch to stealth scraping (Chrome hiding who we are) | **Refused** | Getting past a block, CAPTCHA or Cloudflare challenge goes around a decision the site owner made. It is against the project rules (AGENTS.md, RULES.md rule 8) and is not built. JavaScript pages are still handled with an honest browser (5.3). |
| Edit the stealth rule in AGENTS.md to allow it | **Refused** | Same reason. Offered instead, not built yet: an exception only for sites that gave written permission, listed in a file with who agreed and when. Waiting for the user's decision. |

## 9. Open

- VPS disk size (sets snapshot retention).
- Deadline and the target that means "success" (not given; the plan does not depend on it, but the order of phases might).
- Whether to add the written-permission exception (section 8).
