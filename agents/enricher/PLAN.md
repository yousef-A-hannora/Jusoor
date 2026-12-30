# Agent 4: Lead Enricher (v1 implemented — independent background agent)

> **Changed on 2026-12-21, built:** the enricher is no longer a step between agents 3 and 5. It runs 24/7 beside the
> collector (`python -m agents.enricher.service`, any number of instances), picks its own companies
> ([`backlog.py`](backlog.py)) and turns silver and bronze into gold. Clients only get gold companies, so nobody waits for it.
>
> What this replaces below: the input is a company from the database, not agent 3's leads; there is no per-run time
> budget.
>
> **Two parts joined on 2026-12-28.** The engine below (search, identity, extraction) runs inside this service through
> [`engine.py`](engine.py): shared queue `work.jobs`, one pace per site, results staged for approval. The engine's own
> queue (`enrich.jobs`), worker and `PostgresWriter` are kept for its tests but not used, and its Facebook reader is off
> because it does not look at robots.txt. The rules on identity, evidence, conflicts and
> personal data are unchanged.

```
background:  1 Data collector + [4 Enricher]  ->  database (gold)
client:      2 Business profiler -> 3 Identifier (gold only) -> 5 Need scorer -> customer
```

> **Architecture change:** Agent 4 (Enricher) is an **independent, continuously running agent** decoupled from the synchronous client workflow. It pulls Silver/Bronze records directly from the database queue (`enrich.jobs`), enriches and verifies them from the web & public Facebook pages, and promotes them (`bronze → silver → gold`) inside `core.companies` with full provenance.

> **Status:** v1 implemented in [`agents/enricher/`](.) with deterministic pipeline, SearXNG search, polite HTTP + structured extraction, Scrapling (`StealthyFetcher`) Facebook fallback, bounded LLM extraction (Groq / OpenRouter), PostgreSQL queue (`enrich.*`), Gold hold-out `eval`, and random Bronze sampler. Unit tests: `py -m pytest tests/test_enricher.py -v` (8/8 passing).

## Implementation Layout

| Module | Role |
|---|---|
| `agents/enricher/__main__.py` | CLI: `eval-snapshot`, `eval`, `init`, `seed`, `run-once`, `run`, `stats` |
| `agents/enricher/config.py` | Settings from `.env` (PG DSN, DuckDB path, SearXNG URL, Groq/OpenRouter, pacing, circuit breaker) |
| `agents/enricher/pipeline.py` | Deterministic state machine with directory filtering and forward/reverse progressive chaining |
| `agents/enricher/identity.py` | Two-key identity check (`name`, `city`, `phone`, `domain`, `industry`, sparse `country` key) + LLM `judge()` |
| `agents/enricher/extractor.py` | Compact deduplicated prompt (`<= 2400` chars) + verbatim substring & Arabic-digit (`٠-٩`) verification |
| `agents/enricher/tools/search.py` | SearXNG EN/AR search wrapper with SQLite query cache, pacing, and circuit break |
| `agents/enricher/tools/fetcher.py` | Polite HTTP fetcher (`robots.txt`, per-domain delay) + JSON-LD / OpenGraph / `tel:` / `mailto:` parser |
| `agents/enricher/tools/social.py` | Isolated Facebook lookup (`site:facebook.com` domain/phone/folded queries, fast-path, `StealthyFetcher`, `CircuitBreaker`) |
| `agents/enricher/tools/normalize.py` | E.164 phone, domain/email cleaning, regex contact pre-extractor, `compute_data_level` |
| `agents/enricher/tools/writer.py` | `DryRunWriter`, `JsonlWriter`, and `PostgresWriter` (`COALESCE` fill-empty-only, provenance, `enrich.conflicts`) |
| `agents/enricher/queue.py` & `worker.py` | Continuous 24/7 PostgreSQL queue (`FOR UPDATE SKIP LOCKED`) with leases, retries, and graceful shutdown |
| `agents/enricher/eval.py` | Stratified Gold hold-out benchmark (`silver`, `bronze-website`, `bronze-hard`) with cached LLM-as-judge |
| `agents/enricher/enrich_sample.py` | Random Bronze dry-run sampler outputting a before/after JSON report |

## CLI Quick Reference

```powershell
# Freeze stratified Gold benchmark snapshot from DuckDB (read-only)
py -m agents.enricher eval-snapshot --size 100 --seed 42

# Dry-run Gold hold-out evaluation (with cached LLM-as-judge for description)
py -m agents.enricher eval --mode silver --limit 10
py -m agents.enricher eval --mode bronze-hard --limit 10

# Dry-run 10 random Bronze records to JSON
py -m agents.enricher.enrich_sample --limit 10 --out data/enricher/bronze_random_sample.json

# Continuous PostgreSQL mode (requires JUSOOR_PG_DSN in .env)
py -m agents.enricher init
py -m agents.enricher seed --tier silver --limit 100
py -m agents.enricher run-once --limit 5
py -m agents.enricher run
```

## Measured v1 Benchmark Results (`qwen/qwen3.8-27b` + SearXNG + Scrapling FB)

| Eval Run | Fill Rate | Match Rate | Tier Promotion | Median Latency | Notes |
|---|---|---|---|---|---|
| `silver` (`n=10`, no SearXNG/FB) | 40.0% | 40.0% | 40.0% | 2.07s | Structured + LLM on known websites only |
| `silver` (`n=10`, with SearXNG + FB) | **100.0%** | **90.0%** | **100.0%** | 9.00s | FB recovered 4/4 missed records accurately |
| `bronze-hard` (`n=10`, after directory filter + token opts) | **90.6%** | 45.3% *(desc 70%, email 80%)* | **90.0%** | 9.90s | **0** Groq `429` retries (down from 8); strict `industry` compares OSM tags vs prose |
| Real random `bronze` (`n=10`, seed `633580`, **no LLM** — RPD cap) | 23.1% | — | 10.0% (1→gold) | 6.4s | Pure deterministic structured extraction |

---

## In one sentence

Agent 4 takes the leads from agent 3 that are missing data, searches the web for each one, and returns every field it
can **prove** (website, phone, email, address, industry, a real description and more), each with the page it came from,
within a time budget the customer can live with.

## Why it matters

- Agent 3 deliberately picks leads from all three levels. Most silver leads have no description (0% in silver) and most
  bronze leads have no industry or contact. Without agent 4 those leads can't be scored or contacted.
- Every field agent 4 proves is written back to the warehouse. A bronze company that gets its industry becomes silver; a
  silver company that gets a description becomes gold. **Each customer run makes the database better for the next
  customer.** This is the long-term value of the agent.

## Input

The output of agent 3, unchanged (see `agents/identifier/samples/output_example.json`). Per lead agent 4 uses:
`company_id`, `company_name`, `country`, `city`, `known` (fields it must not collect again), `missing_fields` (its work
list), `enrichment.hints` and `source_urls`. Plus the run's `max_enrichment_seconds`.

## How it works

1. **Plan per lead.** Read the missing fields and the hints. If the website is known, go to the website first (cheapest,
   most reliable). If not, the first job is to find the official website.
2. **Search with SearXNG.** Search through the project's own SearXNG (see "Tools" below), never by scraping a search
   engine's result pages directly. Queries in English **and Arabic**:
   `"<name>" <city>`, `"<name>" <country> official site`, `"<arabic name>" <المدينة>`, plus the phone number if known
   (a phone is the strongest key for the right company). Results from directories and social sites are kept as
   "listing" candidates; the official website is the first result whose domain matches the company (name, phone or
   email on the page).
3. **Identify the right company.** Many companies share a name ("Al Salam Trading" exists in every city). A result only
   counts as this company if at least two of these agree: name, city or address, phone, domain, industry. Agent 4 gives
   an `identity_confidence` (0 to 1) and stops at "ambiguous" instead of guessing.
4. **Read the pages.** Official website first (home, about, products, contact), then trusted listings (business
   directories, chambers of commerce, exhibition catalogues, LinkedIn company page, Google Business profile through the
   search API's snippet). Same rules as the data collector: respect robots.txt, 2 s between requests to one site, no
   CAPTCHA or login bypass, no paywalls.
5. **Extract with evidence.** An LLM reads the fetched text and fills the fields; it may only use text it was given, and
   every value carries the URL and the exact snippet. Values are cleaned by the same code as the warehouse (phone to
   E.164, website to domain, free-mail and personal emails dropped).
6. **Write the description.** Two or three sentences in the company's own terms: what it makes or sells, for whom,
   where. Built from the company's own pages (preferred) or listings, with the source URLs. No marketing claims copied
   as facts ("the best in Egypt"), no invented numbers.
7. **Resolve conflicts.** If two sources disagree (two phone numbers), prefer the official website, then the most recent
   source; keep the other value as an alternative.
8. **Stop on budget.** Work on leads in agent 3's rank order, several leads in parallel (different sites), and stop when
   the time budget is used. A lead that is not finished is returned as `partial`, never held back.

## Tools

| Tool | What it does for agent 4 | Where |
|---|---|---|
| **SearXNG** (main search tool) | Web search with no paid API: one query goes to several engines (Brave, Bing, Yahoo today) and comes back as JSON. Self-hosted, already used by agent 1 for discovery. | `agents/collector/deploy/` (docker-compose), `http://127.0.0.1:8888/search?q=...&format=json` |
| Page fetcher | Reads the official site and listings honestly (own User-Agent, robots.txt, 2 s per site). | `agents/collector/harness/collector/fetcher.py` |
| Structured extractor | Pulls schema.org data (name, phone, email, address, industry) from a page before any LLM call. | `agents/collector/harness/collector/structured.py` |
| Cleaning | Phone to E.164, website to domain, personal emails dropped, country from domain / phone. | `agents/collector/harness/collector/clean.py` |
| LLM | Fills the fields the structured data did not give, only from the fetched text. | OpenRouter (or any OpenAI-compatible API) |

**How agent 4 uses SearXNG**

- **Call:** `GET /search?q=<query>&format=json` (optionally `&pageno=2`, `&language=ar`). Each result has `url`, `title`,
  `content` (snippet) and `engine`. The collector's helper `discovery.searxng_search(query, page, term=...)` already does
  this and filters results that do not mention the search term; agent 4 reuses it.
- **Snippets are evidence too:** a phone or address in a result snippet is a hint for the identity check, but a field is
  only "proven" when it is found on a fetched page.
- **Pacing:** SearXNG passes each query to real engines, and an engine that gets too many requests is suspended for a
  while (seen: Brave "too many requests"). Agent 4 sends at most one query every 1 to 2 seconds, stops after 3 to 4
  queries per lead, and caches every query and its results (same query for the same company is never sent twice).
- **Sharing with agent 1:** the collector also searches through the same SearXNG. Agent 4 runs during a client request
  and has priority; a simple shared limit (queries per minute) keeps the two from getting the engines suspended.
- **When SearXNG has no answer** (down, or every engine suspended): the lead is returned as `partial` with
  `"search unavailable"`, and the run goes on with leads whose website is already known. An official search API (Google
  Programmable Search, Bing, Brave) can be added later as a fallback when a key is available.
- **Engines:** set in `deploy/searxng/settings.yml` (`keep_only`). Engines that answer with a CAPTCHA or "access denied"
  are removed there, never bypassed.

## What it collects

| Priority | Field | Notes |
|---|---|---|
| 1 | website | unlocks everything else |
| 1 | description | needed by agent 5 to judge need |
| 1 | industry | mapped to the warehouse categories; moves bronze to silver |
| 2 | phone, email (of the company) | company channels only (info@, sales@, switchboard) |
| 2 | address, city | normalised city name |
| 3 (bonus) | products / services list, LinkedIn page, founded year, size range (from public company pages), certifications, export countries | very useful for agent 5 |

**Decision makers** (priority 2, for every lead without one): the owner, executives, directors and procurement staff the
company names on its own pages (team, about, contact, press). Name and title, plus the work email and phone published
there, each with the page URL and the snippet. Written to `core.decision_makers` with the checks in
`agents/collector/harness/collector/people.py`.

Never collected: other employees, free-mail or guessed emails, private details, LinkedIn pages of people. A listing
named after a person (a doctor, a sole trader) is enriched as a business only.

## Output

```jsonc
{
  "run": {"run_id": "...", "started_at": "...", "seconds_used": 1180, "budget_seconds": 1800},
  "summary": {"leads": 30, "enriched": 19, "partial": 7, "not_found": 2, "ambiguous": 2,
              "fields_filled": 61, "fields_still_missing": 23},
  "leads": [
    {
      "company_id": 123, "rank": 1, "status": "enriched",        // enriched | partial | not_found | ambiguous
      "identity_confidence": 0.92,
      "identity_evidence": ["phone on website matches warehouse phone", "address in same city"],
      "filled": {
        "website": {"value": "https://example.com", "source_url": "https://...", "snippet": "...", "confidence": 0.95},
        "description": {"value": "Makes ... for ... in ...", "source_urls": ["https://example.com/about"], "confidence": 0.85},
        "industry": {"value": "food_manufacturing", "source_url": "...", "confidence": 0.8}
      },
      "extra": {"products": ["..."], "linkedin_url": "https://www.linkedin.com/company/...", "founded": "1998"},
      "still_missing": ["email"],
      "seconds": 74,
      "pages_read": ["https://example.com/", "https://example.com/about"]
    }
  ]
}
```

The same filled values go to the warehouse as a new source (`agent4_enrichment`), through the normal pipeline checks.
They never overwrite a value silently: a proven value fills an empty field; a conflicting value is stored as a candidate
for review.

## How we measure it

- **Fill rate:** missing fields filled / missing fields received (target to set after the first runs).
- **Precision:** a person checks 20 random filled values per week; wrong company or wrong value counts as an error.
- **Seconds per lead and cost per lead** (SearXNG queries + LLM tokens; SearXNG itself costs nothing). This also gives
  agent 3 the real "seconds per missing field" it currently guesses (30 s).
- **Upgrades:** how many companies moved bronze to silver and silver to gold.

## Risks and how we handle them

| Risk | Answer |
|---|---|
| Wrong company with the same name | two-key identity rule, `identity_confidence`, "ambiguous" instead of a guess |
| Invented data (LLM) | extraction only from fetched text, snippet required for every value |
| Personal data | company channels and published decision makers only (`agents/collector/agents/RULES.md` rule 1); cleaning drops free-mail |
| Blocked or slow sites | per-site delay and timeout, no bypass; skip and mark `partial` |
| Search terms of service | search only through our SearXNG (or an official API), never scraping result pages ourselves |
| Search engines suspend SearXNG | paced queries, a cache, a limit shared with agent 1; `partial` instead of waiting |
| Customer waiting too long | time budget, parallel leads, partial results returned on time |

## Building it in steps

1. Website finder only (SearXNG + identity check), on 100 silver leads.
2. Description and industry from the website.
3. Contacts, address and the bonus fields; write back to the warehouse.
4. Parallel runs and the time budget; measure seconds per field and feed it to agent 3.
