# Agent 4 — Enricher

The Enricher fills missing fields on Silver and Bronze company records using public web sources, and only writes values it can trace back to a source page. It runs on its own schedule, separate from the client workflow, and promotes records up the data tiers (`bronze → silver → gold`) as it fills their gaps.

> [!NOTE]
> Code controls discovery, rate limits, evidence checks and database writes. The LLM handles candidate selection, extraction from collected evidence and evaluation grading. The queue worker, Bronze sampler, evaluation and Gold benchmark use the [adaptive workflow](#adaptive-workflow).

---

## Contents

- [Where it fits](#where-it-fits)
- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Tools](#tools)
- [Data quality safeguards](#data-quality-safeguards)
- [Confidence scores](#confidence-scores)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Commands](#commands)
- [Output format](#output-format)
- [Writing to the database](#writing-to-the-database)
- [Evaluation](#evaluation)
- [Adaptive benchmark results](#adaptive-benchmark-results)
- [Project layout](#project-layout)
- [Testing](#testing)

---

## Where it fits

The Enricher is not a step in the client request chain. It works on the shared company database in the background, so every client request reads data that is already more complete.

```mermaid
flowchart LR
    subgraph DataPlane["Data plane (continuous)"]
        A1["1 · Collector"] --> DB[("core.companies<br/>gold · silver · bronze")]
        DB <-->|"enrich.jobs queue<br/>fill-empty-only writes"| A4["4 · Enricher"]
    end
    subgraph ClientFlow["Client workflow (on demand)"]
        A2["2 · Profiler"] --> A3["3 · Identifier"]
        DB --> A3
        A3 --> A5["5 · Need scorer"]
    end
```

## What it does

| Field | Sources it tries |
|---|---|
| `website`, `domain` | Official site found by search, or a link on the company's Facebook page. **Never** a directory or listing site. |
| `phone`, `email` | Official site structured data (`tel:`, `mailto:`, JSON-LD, WhatsApp links), Facebook page, search result snippets |
| `description`, `industry` | Official site metadata, then LLM extraction from fetched text, Facebook page, or snippets |
| `city`, `address` | Official site structured data, Facebook page, map and directory snippets |

**Tier rules** (same as the collector, in `rules/normalize.py`):

| Tier | Rule |
|---|---|
| Gold | contact (`phone` or `email`) + `industry` + `description` |
| Silver | contact + `industry` |
| Bronze | anything else |

## How it works

The adaptive planner chooses one action at a time. Each search, fetch, or extraction updates the company context before the planner makes its next decision.

```mermaid
flowchart TD
    IN["Bronze or Silver record"] --> CTX["Company context<br/>Known fields, gaps, evidence and budgets"]
    CTX --> PLAN{"Next eligible action?"}
    PLAN -->|Discover| SEARCH["Search via SearXNG"]
    PLAN -->|Follow a candidate| FETCH["Fetch a website or public Facebook page"]
    PLAN -->|Extract fields| EXTRACT["Extract from collected evidence with the LLM"]
    SEARCH --> CHECK["Check identity and evidence<br/>Record accepted fields and action outcome"]
    FETCH --> CHECK
    EXTRACT --> CHECK
    CHECK --> CTX
    PLAN -->|Stop| RESULT["Compute status and resulting tier"]
    RESULT --> OUT{"Run mode"}
    OUT -->|Evaluation or sampler| REPORT["Return results for the report"]
    OUT -->|Queue worker| WRITE["Write eligible fields and provenance to PostgreSQL"]
```

See [Adaptive workflow](#adaptive-workflow) for the search and extraction rules.

## Tools

Dedicated tools handle search, page retrieval, evidence extraction and persistence.

| Tool | File | Job | Safeguards |
|---|---|---|---|
| `SearxngSearchTool` | `integrations/search.py` | Web search through the project's self-hosted SearXNG | SQLite query cache, pause between queries, availability circuit breaker |
| `PoliteFetcher` | `integrations/fetcher.py` | Fetch pages and extract structured company data | Respects `robots.txt`, paces requests by domain, enforces size and time budgets, and defaults to UTF-8 |
| `FacebookLookupTool` | `integrations/social.py` | Find and read public Facebook business pages | Skips posts, groups, reels and similar paths; stops on login walls; separate circuit breaker; optional Scrapling `StealthyFetcher` for JavaScript-rendered pages |
| Identity | `rules/identity.py` | Decide whether a page belongs to the company | Two-key rule; Arabic-aware relevance filter; LLM judge receives all known fields |
| `LLMFieldExtractor` | `workflow/extractor.py` | Extract missing fields from fetched text | Compact prompt; phone, email and website must appear verbatim in the text; snippet check for prose fields |
| Normalizer | `rules/normalize.py` | Clean values and compute tiers | E.164 phones, Arabic-Indic digits, generic company mailboxes only, no free-mail addresses |
| Writers | `runtime/writer.py` | Persist results | Dry-run, JSONL staging, or PostgreSQL with fill-empty-only updates |

> [!IMPORTANT]
> The Enricher uses publicly accessible sources and records source availability in `notes`.

## Data quality safeguards

| Safeguard | How it works |
|---|---|
| Website ownership | Checks candidate domains against company identity and uses directory snippets as supporting evidence. |
| Contact validation | Uses dialing prefixes or phone labels to validate snippet contacts and checks social phone country codes against the company record. |
| Arabic and English discovery | Normalizes Arabic prefixes and hamza forms, checks spelling variants, and uses transliteration to find public business pages. |
| Page decoding | Defaults to UTF-8 when a page omits its character encoding. |

## Confidence scores

There are two scores. Both come from fixed rules, not from a trained model, so treat them as a ranking signal rather than a probability.

**`identity_confidence`** — how sure the agent is that it found the right company. `verify_identity()` counts agreeing signals among domain, name, city, phone, industry, and country (country only when the record has no city or phone).

| Agreeing signals | Accepted | Score |
|---|---|---|
| 3 or more | yes | 0.95 |
| 2 | yes | 0.82 |
| 1 (domain only) | yes | 0.70 |
| 1 (other) | no | 0.40 |
| 0 | no | 0.00 |

The workflow also requires an ownership hint and supporting identity signals before accepting a website. Social and snippet evidence alone leave the website identity score at zero.

**`FieldEvidence.confidence`** — how much to trust one field value.

| Method | Score |
|---|---|
| `structured` (JSON-LD, `tel:`, `mailto:`, WhatsApp links) | 0.88 |
| `social` (regex on Facebook text) | 0.88 |
| `search_snippets` (regex on snippets) | 0.72 |
| `search` (website/domain) | same as `identity_confidence` |
| LLM-extracted (`llm`, `social`, `search_snippets`) | value reported by the model, clamped to 0–1, default 0.75 |

## Quick start

Use Python 3.14 or newer and a SearXNG endpoint. The Docker Compose example below starts the collector's local SearXNG service. A SovereignEG, OpenRouter or Groq key enables the LLM steps.

```powershell
# 1. Dependencies (from the repository root, in an activated virtual environment)
python -m pip install -r requirements.txt requests

# 2. SearXNG (from agents/collector)
cd agents\collector
if (-not (Test-Path deploy\.env)) { Copy-Item deploy\.env.example deploy\.env }
# Set POSTGRES_PASSWORD and SEARXNG_SECRET in deploy\.env
docker compose -f deploy\docker-compose.yml --env-file deploy\.env up -d searxng
cd ..\..

# 3. Settings: add your keys to .env (never commit it)
#    SOVEREIGNEG_API_KEY=...   or   GROQ_API_KEY=...   or   OPENROUTER_API_KEY=...

# 4. Try it on 7 random Bronze records (read-only, nothing is written to the database)
python -m agents.enricher.enrich_sample
```

The sample command opens `data/jusoor_levels.duckdb` read-only and writes `data/enricher/bronze_random_sample.json` by default. Use `--duckdb` to select a different snapshot and `--out` to select a different report path. For the optional Facebook browser fetcher, run `scrapling install` and set `USE_STEALTHY_SOCIAL=true`.

## Configuration

Settings are read from the repository `.env` file (`agents/enricher/config.py`).

| Variable | Default | Purpose |
|---|---|---|
| `JUSOOR_PG_DSN` | empty | PostgreSQL connection for the queue and writer. Without it, only dry-run commands work. |
| `ENRICHER_DISABLE_WRITE_VERIFICATION` | `false` | When enabled, the PostgreSQL writer accepts extracted fields without the identity, contact, or description review gates and uses field completeness for tier promotion. Restart the worker after changing this setting. |
| `ENRICHER_PRIORITIZE_SILVER` | `false` | When enabled, the worker claims ready Silver jobs before ready Bronze jobs, regardless of their queue priority. It keeps the existing order within each tier. Restart the worker after changing this setting. |
| `LEADS_DB_PATH` | `data/jusoor_levels.duckdb` | DuckDB snapshot used by `eval-snapshot` and `enrich_sample` |
| `JUSOOR_SEARXNG_URL` | `http://127.0.0.1:8888` | SearXNG endpoint |
| `SEARCH_PAUSE_SECONDS` | `1.5` | Minimum gap between search queries |
| `MAX_QUERIES_PER_LEAD` | `12` | Maximum searches per company across all stages, including aliases, Facebook and cache hits. Set to zero to disable search. |
| `ENRICHER_CACHE_TTL_SECONDS` | `86400` | Lifetime of extraction and Facebook judge results. Set to zero to bypass this cache. |
| `REQUEST_TIMEOUT` | `15` | HTTP timeout in seconds |
| `MAX_RESPONSE_BYTES` | `1500000` | Maximum website response size in bytes |
| `SITE_DELAY_SECONDS` | `2.0` | Minimum gap between requests to the same site |
| `USE_SCRAPLING_WEBSITES` | `true` | Allow one Scrapling render per eligible company page after HTTP |
| `MAX_PAGES_PER_SITE` | `3` | Home page plus about/contact pages |
| `USE_STEALTHY_SOCIAL` | `false` | Use Scrapling `StealthyFetcher` for Facebook pages |
| `SOCIAL_ENABLED` | `true` | Turn the Facebook step on or off |
| `SOCIAL_CIRCUIT_THRESHOLD` | `3` | Facebook availability circuit threshold |
| `SOCIAL_COOLDOWN_SECONDS` | `300` | Pause length after the circuit opens |
| `SOVEREIGNEG_API_KEY` | empty | First priority for extraction, Facebook judging and evaluation. Set in local `.env` and restart the worker. |
| `SOVEREIGNEG_MODEL` | `SovereignEG/Qwen4-35B-A3B` | Uses the [SovereignEG endpoint](https://sovereigneg.com/docs/langchain) independently of `ENRICHER_BASE_URL` and `ENRICHER_MODEL`. |
| `OPENROUTER_API_KEY` | empty | Second priority |
| `GROQ_API_KEY` | empty | Third priority |
| `ENRICHER_BASE_URL` | provider default | Override the API base URL |
| `ENRICHER_MODEL` | `openrouter/free` | Model name for OpenRouter or Groq. When using Groq, set this explicitly to a Groq model ID. |
| `WORKER_CONCURRENCY` | `2` | Maximum active company jobs per queue worker process. Set to 1 for sequential execution. |
| `WORKER_POLL_SECONDS` | `2.0` | Wait time when the queue is empty |
| `MAX_ATTEMPTS` | `3` | Maximum attempts per job |
| `OUTPUT_DIR` | `data/enricher` | Caches, reports and samples |

> [!TIP]
The sample report tracks model calls and token usage per record and for the full run. The worker honors provider cooldowns and preserves job attempts when deferring work. The Gold description evaluator uses its own client.

### JavaScript company pages

Install the browser runtime with `scrapling install`. The worker, sampler and evaluation commands try HTTP first. A successful HTML page with a script and fewer than 180 characters of visible text can trigger one additional browser navigation. Contact evidence, contact links, login forms, detected challenges and robots exclusions suppress the attempt. The browser uses the same user agent and domain delay. It requests same-origin scripts and data, so sites that require third-party scripts may remain incomplete.

The browser retries the same page within the planner's page budget. It adds time and network requests but consumes no search queries. Rendered content goes through the existing extraction and identity checks. Look for `website_browser:rendered`, `website_browser:no_improvement` or `website_browser:error:<type>` in result notes. Failed attempts retain the HTTP page.

Set `USE_SCRAPLING_WEBSITES=false` for HTTP-only company pages. Facebook uses the separate `USE_STEALTHY_SOCIAL` setting.

### Adaptive search budget

The planner considers up to two candidate sites. Search and Facebook discovery share `MAX_QUERIES_PER_LEAD`. Facebook can use up to two queries from the remaining allowance. The planner stops when the requested fields are complete, a promotion needs no more discovery, or no eligible action remains.

### Queue worker concurrency

Both `run` and `run-once` use the configured thread limit. Each claim is limited to free slots. The continuous worker refills available slots and accepts `--batch-size` to cap each claim. For `run-once`, `--limit` caps the total number of jobs claimed across the run. A shutdown signal stops new claims and lets current jobs finish.

Different sites can load concurrently. Within one process, same-domain page fetches, Facebook page access, search pacing and provider calls each have their own shared controls. Only one provider request runs at a time. Website sessions and token counters are isolated per thread. Separate processes have independent limits. The sampler and `eval` run sequentially. `gold_benchmark` enriches records concurrently and grades them sequentially.

## Commands

| Command | What it does | Writes to DB |
|---|---|---|
| `py -m agents.enricher.enrich_sample` | Enrich 7 random Bronze records not sampled before (use `--limit N` to change), save a JSON report | No |
| `py -m agents.enricher.enrich_sample --seed 42` | Sample by seed with the seen-ID filter disabled | No |
| `py -m agents.enricher.enrich_sample --reset-seen` | Start a fresh random sample and replace the sampled-records history | No |
| `py -m agents.enricher eval-snapshot --size 100` | Freeze a Gold sample balanced across EG, SA, AE and KW | No |
| `py -m agents.enricher eval --mode silver --limit 10` | Hold-out evaluation (see [Evaluation](#evaluation)) | No |
| `py -m agents.enricher.gold_benchmark --out data/enricher/gold_run` | Run resumable masked Gold enrichment and grading. | No |
| `py -m agents.enricher.gold_report data/enricher/gold_run` | Generate a summary and audit CSV from local checkpoints | No |
| `py -m agents.enricher init` | Create the `enrich.*` tables | Schema only |
| `py -m agents.enricher seed --tier silver --limit 100` | Queue Silver or Bronze records | Queue only |
| `py -m agents.enricher run-once --limit 5` | Claim up to five jobs across the run | Yes |
| `py -m agents.enricher run` | Run continuously; stops cleanly on Ctrl+C | Yes |
| `py -m agents.enricher stats` | Queue counts and open conflicts | No |

## Output format

`enrich_sample` writes a report with a summary and one entry per company:

```jsonc
{
  "summary": { "seed": 453005, "total": 10, "promoted": 4, "to_gold": 4, "to_silver": 0,
               "total_missing_before": 54, "total_fields_filled": 19, "fill_rate": 0.352 },
  "items": [
    {
      "company_id": 23041,
      "company_name": "مكتبة بدر | Badr Stationery",
      "before": { "company_name": "...", "country": "EG" },
      "missing_before": ["website", "domain", "phone", "email", "description"],
      "status": "partial",                       // enriched | partial | ambiguous | not_found
      "level_change": "bronze -> gold",
      "identity_confidence": 0.72,
      "queries_used": ["..."],
      "pages_read": ["https://www.facebook.com/..."],
      "enriched_fields": {
        "phone": { "value": "+201006072268", "source_url": "https://www.facebook.com/...",
                   "snippet": "+201006072268", "confidence": 0.82, "method": "social" }
      },
      "still_missing": ["email"],
      "notes": []
    }
  ]
}
```

## Writing to the database

`PostgresWriter` (`runtime/writer.py`) applies three rules in one transaction:

1. **Fill SQL `NULL` fields.** Each column is updated with `COALESCE(existing, new)`, which preserves every non-NULL value, including empty strings.
2. **Record the source.** The writer inserts the first filled field's URL in `analytics.company_sources` with `source = 'agent4_enrichment'`. Repeated inserts for the same run and company are deduplicated.
3. **Keep disagreements for review.** When a found value differs from an existing one, it goes to `enrich.conflicts` instead of the company row.

For a Silver row, a missing description can also be saved without verified ownership when a fetched page matches the company name and city, has no identity conflict, and contains the candidate description verbatim after normalization. This path leaves the row Silver and only writes the description and its provenance.

With `ENRICHER_DISABLE_WRITE_VERIFICATION=true`, the worker still extracts from sources and records provenance. PostgreSQL still fills only SQL `NULL` fields. The writer logs `verification_disabled=True` for these writes.

`data_level` is recalculated in the same `UPDATE`, so a record moves between the `gold`, `silver` and `bronze` views as soon as the transaction commits.

Keep the source DuckDB snapshot read-only for reproducible comparisons. Use PostgreSQL, a working copy, or the JSONL staging writer for enrichment output.

## Evaluation

### Three-company website discovery test

Run from the repository root. The live command uses SearXNG, public websites and the configured provider, which may incur API charges. It bypasses search and evidence caches and never writes to PostgreSQL.

```powershell
python -m agents.enricher smoke
```

The test takes the first three eligible companies with distinct websites from `data/enricher/gold_100.json`. Keep this snapshot unchanged to repeat the same cases. If missing, create it with `python -m agents.enricher eval-snapshot`. Use `--snapshot PATH` for another frozen sample.

Each job starts at Bronze with only name, country and city as company facts. The website, domain, address, company key, source URLs, contacts, industry and description are withheld. The report compares normalized website domains and saves the masked inputs, action traces, sources, outcomes and field scores in `data/enricher/smoke/<UTC timestamp>/results.json`. Treat reports as contact data. Exit code 0 means all three websites matched. Exit code 1 means at least one missed, differed or encountered a search outage.

For offline replay, pass a previous Gold benchmark directory containing `query_cache.sqlite` and company evidence files. Replay uses exact recorded queries and URLs, reports gaps, and disables social and model calls. Incomplete recordings limit recovery.

```powershell
python -m agents.enricher smoke --replay data/enricher/live_mask10_1226/run2
```

For deterministic checks with synthetic companies and no saved data or services, run `python -m pytest -q tests/evaluation/test_gold_workflow.py`.

### Gold snapshots

New Gold snapshots require a nonblank name, industry, description and at least one contact. When evaluating older snapshots, the report flags records missing required Gold fields with `reference_incomplete` and includes them in the totals for reproducibility.

### Adaptive workflow

The adaptive planner picks one action at a time and reassesses the company's missing fields and collected evidence after each action. To run it on the first ten frozen Gold records, use a fresh output directory.

```powershell
py -m agents.enricher.gold_benchmark --limit 10 --out data/enricher/adaptive_gold_run
py -m agents.enricher.gold_report data/enricher/adaptive_gold_run
```

Each company has a separate context. A single snippet can guide discovery. To fill a snippet-only contact, the same value must appear in at least two source groups. Subdomains typically count once, using a heuristic for regional suffixes. Different sites may still syndicate data. The planner generally prefers a verified site, then an accepted Facebook page, then corroborated snippets. Corroboration can put a phone from a site or social page ahead of a competing number seen on a single page. Secondary numbers on a page need corroboration, and equally supported conflicts are recorded and withheld.

The planner ranks website candidates by known domain, social link, independently observed email domain and brand match. It checks identity after redirects. It reuses strong Facebook candidates and avoids broadening a query when useful evidence already exists.

The planner can check a candidate phone with a reverse search, search for an official website and discover contacts through Facebook. Aliases, general queries, reverse contact searches and Facebook share the query allowance.

The first LLM extraction requests missing city, address, industry and description fields. When a contact is available and industry or description is still missing, the planner allows one follow-up using newly collected site or social pages with at least 100 characters of fresh evidence.

Each numeric checkpoint includes an `action_trace` with the action, reason, target, fields added and URLs behind the discovery hints.

For stage diagnostics, run `py -m agents.enricher.gold_diagnostics <run> --out <report.json>` to trace reference matches through saved search results and page evidence.

### Masked Gold cost benchmark

Create a frozen sample, run adaptive Bronze-hard enrichment, then generate the local summary and audit report. The benchmark calls live services and may incur charges.

```powershell
py -m agents.enricher eval-snapshot --size 100
py -m agents.enricher.gold_benchmark --out data/enricher/gold_run
py -m agents.enricher.gold_report data/enricher/gold_run
```

The Gold benchmark requires `SOVEREIGNEG_API_KEY` and `SOVEREIGNEG_MODEL=SovereignEG/Qwen4-35B-A3B` (the default model). Use `--snapshot` for a different frozen sample. Use a fresh output directory to measure a new revision, since a matching manifest lets the benchmark skip existing checkpoints even after code changes. Each directory contains reference data, its own search cache and per-company checkpoints. Treat it as sensitive contact data. The benchmark disables evidence caching, strips company keys and source URLs, retains city and address, and requests only fields present in the reference. It runs the configured worker count with one shared provider session.

A verified Silver promotion requires a normalized phone or email match and a matching industry. Gold also requires a matching description. The same model grades industry and description for semantic equivalence after enrichment. This measures agreement with the snapshot. Alternative contacts may be valid. Field precision uses graded predictions as the denominator. Recall uses all masked values. Quality metrics use eligible Gold references. Cost totals cover all evaluated records.

The cost estimate uses the [SovereignEG Qwen4-35B-A3B price list](https://sovereigneg.com/models/SovereignEG%2FQwen4-35B-A3B) recorded on 2026-12-24. Check the rates in `evaluation/gold/report.py` before future runs. Costs exclude infrastructure, allowances and any charges missing from provider usage. Enrichment includes the social candidate judge. Separate evaluation calls appear under grading.

`eval` measures recovery on real Gold records by hiding fields and checking what comes back.

| Mode | Fields hidden | Simulates |
|---|---|---|
| `silver` | `description` | Silver record with a known website |
| `bronze-website` | `industry`, `phone`, `email`, `description` | Bronze record with a website |
| `bronze-hard` | `website`, `domain`, `industry`, `phone`, `email`, `description` | Bronze record with name, country and city only |

**No leakage:** hidden fields and source URLs are removed from the input, and the DuckDB file is opened read-only.

**Scoring:**

- `website`, `domain`: same normalized domain
- `phone`: same E.164 number
- `email`: same address, case-insensitive
- `industry` uses a case-insensitive exact match first. For different labels, the configured model checks taxonomy tags, translations and more specific subtypes. Without a verdict the evaluator uses exact matching. Each score records the grading method.
- `description`: LLM judge for meaning, with results cached in SQLite; falls back to word overlap when no key is set

Reports go to `data/enricher/eval/eval_<mode>.json` and `.md`.

## Adaptive benchmark results

The live evaluation ran the same 10 Gold references under both masking presets and a separate random batch of 10 actual Bronze records from the local DuckDB snapshot. Bronze-hard masked populated contact, website, domain, industry and description fields. Silver masked descriptions. The actual Bronze batch used its existing field gaps. All three runs used the adaptive planner and standard HTTP fetches with the optional browser fallback disabled. The source database was read-only.

| Cohort | Records | Fields filled | Reference matches | Records promoted | Median time per record |
|---|---:|---:|---:|---:|---:|
| Gold masked to Bronze | 10 | 32 of 47 (68.1%) | 22 of 47 (46.8%) | 5 | 13.87 s |
| Gold masked to Silver | 10 | 10 of 10 (100.0%) | 8 of 10 (80.0%) | 10 | 2.41 s |
| Actual Bronze | 10 | 12 of 56 (21.4%) | No held-out reference | 2 | 2.96 s |

Reference match rates use all masked field values as the denominator. The evaluator normalizes contact and site values and grades industry and description for semantic agreement. Promotion counts use the Enricher's completeness rules. The actual Bronze batch had two Gold promotions.

## Project layout

All commands use one [adaptive pipeline](workflow/adaptive.py). The [factory](factory.py) connects the search, fetch, social, extraction and writing tools. The worker and evaluation commands share that setup.

| Package | Responsibility |
|---|---|
| [workflow](workflow/) | Choose the next action, track evidence per company and extract missing fields |
| [rules](rules/) | Normalize values, check identity and ownership, and merge evidence |
| [integrations](integrations/) | Access SearXNG, websites, social pages and the model provider |
| [runtime](runtime/) | Claim jobs, run workers and write results |
| [evaluation](evaluation/) | Sample Bronze records, score masked Gold records and generate reports |
| [scripts](scripts/) | Prepare a disposable development database |

The root command modules delegate to these packages. Shared job and result types live in [enrichment_schemas.py](../../shared/schemas/enrichment_schemas.py).

### Migrating existing commands

Remove `ENRICHER_ADAPTIVE` from local settings. The worker ignores it. Omit both `--adaptive` and `--fixed-order` when running the Gold benchmark. Start a fresh output directory for runs previously made with the old workflow. Python callers can import `build_pipeline` from `agents.enricher.factory`.

## Testing

The enricher stores verified field responses and selected candidate IDs in `evidence.sqlite` under the configured output directory. Treat this file as contact data. Entries depend on the provider, model, prompt and ordered evidence. The extractor rechecks cached quotes against their sources. Expired entries are ignored immediately and pruned periodically on writes. Reported `extract_cache_hits` and `judge_cache_hits` in `llm_usage` count avoided calls. Disable this cache for cold provider benchmarks. Search results use a separate cache.

Search and website fetching use separate HTTP connection pools. The connection reuse test runs a temporary loopback server and requires local network access.

```powershell
py -m pytest tests/enricher tests/evaluation -v --durations=10
```

The suite runs offline with fake search, fetch and social tools. It covers normalization, identity checks, structured extraction and verbatim gates, the circuit breaker, the Facebook fast path and judge, progressive chaining, the evidence pool, and masked Gold scoring. One test reads the DuckDB snapshot if it is present and skips otherwise.

The profiling tests use temporary DuckDB tables and controlled timings. Pytest durations measure test runtime. To measure live enrichment, run this dry run before a change, then repeat with a different output filename. It calls external services and can incur API costs.

```powershell
py -m agents.enricher.enrich_sample --limit 50 --seed 42 --out data/enricher/baseline.json
```

Keep the database and provider settings fixed and verify the company IDs match. Compare median and nearest-rank p95 seconds, fill rate and promotions across repeated runs. For fewer than 20 records, p95 equals the maximum. Under `summary.timing.by_stage`, compare call counts and exclusive milliseconds per call (`mean_ms`). Nested fetch time belongs to the fetch stage. Check masked Gold match rates on the same snapshot to catch accuracy regressions.
