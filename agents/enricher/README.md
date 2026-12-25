# Agent 4 — Enricher

The Enricher fills missing fields on Silver and Bronze company records using public web sources, and only writes values it can trace back to a source page. It runs on its own schedule, separate from the client workflow, and promotes records up the data tiers (`bronze → silver → gold`) as it fills their gaps.

> [!NOTE]
> Code controls discovery, rate limits, evidence checks and database writes. The LLM handles candidate selection, extraction from collected evidence and evaluation grading. The queue worker, Bronze sampler, evaluation and Gold benchmark use the [adaptive workflow](#adaptive-workflow) by default.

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
- [Measured results](#measured-results)
- [Known limitations](#known-limitations)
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

**Tier rules** (same as the collector, in `tools/normalize.py`):

| Tier | Rule |
|---|---|
| Gold | contact (`phone` or `email`) + `industry` + `description` |
| Silver | contact + `industry` |
| Bronze | anything else |

## How it works

The fixed-order baseline follows the steps below. See [Adaptive workflow](#adaptive-workflow) for the default.

```mermaid
flowchart TD
    IN["EnrichmentJob<br/>name, country, city, known fields"] --> S1{"Website in<br/>the record?"}
    S1 -- Yes --> F1["Fetch site<br/>structured extraction"]
    S1 -- No --> S2["SearXNG search<br/>(full country name)"]
    S2 --> B["Sort hits into 3 buckets"]
    B --> BA["A · Official site candidates"]
    B --> BB["B · Directory / map snippets<br/>(evidence only)"]
    B --> BC["C · Facebook candidates"]
    BA --> F1
    F1 --> V{"Identity check<br/>+ expired-domain check"}
    V -- Pass --> M["Merge verified site contacts first"]
    V -- Fail --> M
    BB --> M
    M --> FB{"Need more evidence for promotion?"}
    BC --> FB
    FB -- Yes --> SOC["Facebook lookup within remaining search budget"]
    SOC --> CC["Check country and verify linked sites"]
    CC --> SN["One extraction over numbered sources if needed"]
    FB -- No --> SN
    SN --> OUT["Validate evidence, compute tier and write"]
```

### Step by step

1. **Use the known website first.** If the record has a `website` or `domain`, fetch it directly with no search queries.
2. **Search.** Otherwise, run two SearXNG queries using the full country name (for example `"Mail Garden" UAE`, not `AE`; the two-letter codes return unrelated results such as webmail pages).
3. **Sort results into three buckets.**
   - **A — official site candidates:** pass the relevance filter and are not a directory, social network or search engine.
   - **B — evidence snippets:** directories, maps and listings that mention the company. Used for phone, address and description, but **never** written as `website` or `domain`.
   - **C — Facebook candidates:** kept even when the script differs (Arabic name, Latin page title), so the LLM judge can match transliterations such as `طبلة و ارجيلة` and `Tabla.Argileh`.
4. **Follow bilingual aliases.** If a snippet pairs a Latin name with the Arabic one (for example `Tabla w Argileh طبلة وارجيلة`), run one more query with the Latin alias.
5. **Fetch and verify the official site.** Read structured data and up to two unique about/contact pages with the default page budget. If JSON-LD and `tel:` provide no phone, the fetcher also checks `wa.me/<number>` and `api.whatsapp.com/send?phone=<number>` links for an international number. A known website needs a content signal such as the name, city, phone or industry in addition to its domain. Unexpected scripts in company content can flag an expired or repurposed domain.
6. **Rank contacts.** Keep verified site contacts first. Scan all relevant search snippets for contacts, including non-Facebook results from social searches. Only the first five general snippets enter the extraction prompt. Rank candidates by local government domain, number of distinct source groups and city match. Withhold tied values. One spare query can target phone and WhatsApp terms or a missing email. Contacts found only by this extra query need a local government source or two source groups. A page that passed identity checks but lacked ownership evidence can corroborate a contact without becoming the official website.
7. **Facebook fallback.** General, alias and social queries share one limit per lead, including cache hits. Reuse strong candidates and judge ambiguous matches at most once. Skip social lookup for optional gaps alone. With a contact already available, use existing evidence for classification when a site has at least 200 characters or two snippets have at least 80 characters each.
8. **Reverse chaining.** The default Facebook HTTP fetch reads structured contacts and links labeled “Website” or “Official website,” including their Arabic equivalents. It unwraps Facebook link redirects when reading those links. Check the country and identity of a new site discovered through Facebook before using its structured data.
9. **Consolidated extraction.** Share 3,600 characters across numbered sources. Request missing non-site fields at most once per company. Verify each quote against the cited source and require literal contact evidence.
10. **Finish.** Compute the new tier and status (`enriched`, `partial`, `ambiguous`, `not_found`) and hand the result to the writer.

## Tools

Each tool has one job, its own limits, and no database access.

| Tool | File | Job | Safeguards |
|---|---|---|---|
| `SearxngSearchTool` | `tools/search.py` | Web search through the project's self-hosted SearXNG | SQLite query cache, pause between queries, stops after 3 consecutive failures |
| `PoliteFetcher` | `tools/fetcher.py` | Fetch pages and extract structured company data | Checks `robots.txt`, per-domain delay, size and time limits, treats login and 401/403/429 as blocked, forces UTF-8 when the server omits a charset |
| `FacebookLookupTool` | `tools/social.py` | Find and read public Facebook business pages | Skips posts, groups, reels and similar paths; stops on login walls; separate circuit breaker; optional Scrapling `StealthyFetcher` for JavaScript-rendered pages |
| Identity | `identity.py` | Decide whether a page belongs to the company | Two-key rule; Arabic-aware relevance filter; LLM judge receives all known fields |
| `LLMFieldExtractor` | `extractor.py` | Extract missing fields from fetched text | Compact prompt; phone, email and website must appear verbatim in the text; snippet check for prose fields |
| Normalizer | `tools/normalize.py` | Clean values and compute tiers | E.164 phones, Arabic-Indic digits, generic company mailboxes only, no free-mail addresses |
| Writers | `tools/writer.py` | Persist results | Dry-run, JSONL staging, or PostgreSQL with fill-empty-only updates |

> [!IMPORTANT]
> The Enricher never bypasses a login, CAPTCHA, paywall or block. A blocked page is recorded in `notes` and skipped.

## Data quality safeguards

These rules were added after reviewing real Bronze results. Each one fixes a failure that was observed.

| Problem seen | Safeguard |
|---|---|
| Directory pages saved as the company website (`yello.ae`, `magicpin.com`, `yandex.com/maps`) | `DIRECTORY_HOSTS` and `DIRECTORY_PATH_RE` (`/directory/`, `/lei/`, `/maps/org/`, `/record/`, `/advertisements/`) block them from `website`/`domain`; their snippets still count as evidence |
| Expired domain now hosting unrelated content (`dokhala.com` serving a Vietnamese blog) | Known websites must show a content match; foreign-script pages are rejected and noted as `website_mismatch` |
| Facebook page of a same-name business abroad (a US shop matched to a Riyadh record) | Skip social results whose phone country code contradicts the record's country |
| Registration numbers parsed as phone numbers (`REGISTERED AS: 12401448`) | Text and snippet phones need a dial prefix (`+`, `00`, `0`) or a phone label |
| Garbled Arabic text from sites that omit the charset | Fetcher defaults to UTF-8 |
| Unrelated search results (games, Q&A sites) | `is_hit_relevant()` compares normalized tokens, folding Arabic `ال`/`لل` prefixes and hamza forms |
| Spelling variants (`Essawy` / `Esawy`) | Extra query with repeated letters collapsed; phone and domain queries do not depend on spelling |
| English DB names whose Facebook page is in Arabic (`Linaa Style` / `لينا ستايل`) | Zero-token EN→AR transliteration adds an Arabic query (e.g. `لينا ستايل الاسكندرية فيسبوك`) and keeps top 5 candidates for the LLM judge |
| Long names with separators (`مهرجان الدوخلة \| Al Dokhalah Festival`) | Text after `\|`, `–`, `—` is removed before building queries |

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

An accepted Facebook page or a successful snippet extraction raises the score to at least 0.72.

**`FieldEvidence.confidence`** — how much to trust one field value.

| Method | Score |
|---|---|
| `structured` (JSON-LD, `tel:`, `mailto:`, WhatsApp links) | 0.88 |
| `social` (regex on Facebook text) | 0.82 |
| `search_snippets` (regex on snippets) | 0.80 |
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
| `LEADS_DB_PATH` | `data/jusoor_levels.duckdb` | DuckDB snapshot used by `eval-snapshot` and `enrich_sample` |
| `JUSOOR_SEARXNG_URL` | `http://127.0.0.1:8888` | SearXNG endpoint |
| `SEARCH_PAUSE_SECONDS` | `1.5` | Minimum gap between search queries |
| `MAX_QUERIES_PER_LEAD` | `12` | Maximum searches per company across all stages, including aliases, Facebook and cache hits. Set to zero to disable search. |
| `ENRICHER_ADAPTIVE` | `true` | Set to `false` to use the fixed-order baseline. |
| `ENRICHER_CACHE_TTL_SECONDS` | `86400` | Lifetime of extraction and Facebook judge results. Set to zero to bypass this cache. |
| `REQUEST_TIMEOUT` | `15` | HTTP timeout in seconds |
| `MAX_RESPONSE_BYTES` | `1500000` | Maximum website response size in bytes |
| `SITE_DELAY_SECONDS` | `2.0` | Minimum gap between requests to the same site |
| `MAX_PAGES_PER_SITE` | `3` | Home page plus about/contact pages |
| `USE_STEALTHY_SOCIAL` | `false` | Use Scrapling `StealthyFetcher` for Facebook pages |
| `SOCIAL_ENABLED` | `true` | Turn the Facebook step on or off |
| `SOCIAL_CIRCUIT_THRESHOLD` | `3` | Failures before Facebook lookups pause |
| `SOCIAL_COOLDOWN_SECONDS` | `300` | Pause length after the circuit opens |
| `SOVEREIGNEG_API_KEY` | empty | First priority for extraction, Facebook judging and evaluation. Set in local `.env` and restart the worker. |
| `SOVEREIGNEG_MODEL` | `SovereignEG/Qwen4-35B-A3B` | Uses the [SovereignEG endpoint](https://sovereigneg.com/docs/langchain) independently of `ENRICHER_BASE_URL` and `ENRICHER_MODEL`. |
| `OPENROUTER_API_KEY` | empty | Second priority |
| `GROQ_API_KEY` | empty | Third priority |
| `ENRICHER_BASE_URL` | provider default | Override the API base URL |
| `ENRICHER_MODEL` | `openrouter/free` | Model name for OpenRouter or Groq. When using Groq, set this explicitly to a Groq model ID. |
| `WORKER_CONCURRENCY` | `2` | Maximum active company jobs per queue worker process. Set to 1 for sequential execution. |
| `WORKER_POLL_SECONDS` | `2.0` | Wait time when the queue is empty |
| `MAX_ATTEMPTS` | `3` | Retries before a job is marked `failed` |
| `OUTPUT_DIR` | `data/enricher` | Caches, reports and samples |

> [!TIP]
The sample report includes per-record and aggregate `llm_usage` counts for judge and extraction requests, prompt and completion tokens, missing usage, errors and quota skips. A 429 pauses both stages for the numeric Retry-After interval or five minutes by default. Dry runs keep deterministic results with an `llm_rate_limited` note. The worker defers unfinished non-Gold jobs and unstarted jobs in its batch without consuming another attempt. The cooldown applies to a single pipeline process. The separate Gold description evaluator has its own client.

### Adaptive search budget

The fixed-order baseline chooses follow-up searches from the fields still missing. It tries two initial website candidates, then rechecks brand-matching links from official-site, contact, social and follow-up searches until a site passes verification. Each company gets up to six distinct candidate URL attempts. Blocked domains are skipped. The result notes record fetch errors and failed identity checks. Facebook gets up to two searches so other fields can use the remaining allowance.

After social lookup, records with evidence can use a known domain or phone to narrow a search, try Arabic and English contact terms, or seek more context for classification and location. Follow-ups stop when the relevant fields are complete, the query options run out, two consecutive follow-ups yield no useful leads, or the configured ceiling is reached. The same contact corroboration rules apply throughout. An explicit `MAX_QUERIES_PER_LEAD=4` still caps the run at four.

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
| `py -m agents.enricher.gold_benchmark --out data/enricher/gold_run` | Run resumable masked Gold enrichment and grading. Use `--fixed-order` for the baseline. | No |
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
      "notes": []                                // site_blocked, website_mismatch, social_skipped: ...
    }
  ]
}
```

## Writing to the database

`PostgresWriter` (`tools/writer.py`) applies three rules in one transaction:

1. **Fill SQL `NULL` fields.** Each column is updated with `COALESCE(existing, new)`, which preserves every non-NULL value, including empty strings.
2. **Record the source.** The writer inserts the first filled field's URL in `analytics.company_sources` with `source = 'agent4_enrichment'`. Repeated inserts for the same run and company are deduplicated.
3. **Keep disagreements for review.** When a found value differs from an existing one, it goes to `enrich.conflicts` instead of the company row.

`data_level` is recalculated in the same `UPDATE`, so a record moves between the `gold`, `silver` and `bronze` views as soon as the transaction commits.

> [!CAUTION]
> Keep the original DuckDB handoff file read-only. Write enrichment results to PostgreSQL, a copy of the DuckDB file, or the JSONL staging writer, so you can always compare against the untouched snapshot or roll back a bad batch.

## Evaluation

New Gold snapshots require a nonblank name, industry, description and at least one contact. When evaluating older snapshots, the report flags records missing required Gold fields with `reference_incomplete` and includes them in the totals for reproducibility.

### Adaptive workflow

The adaptive planner picks one action at a time and reassesses the company's missing fields and collected evidence after each action. To run it on the first ten frozen Gold records, use a fresh output directory.

```powershell
py -m agents.enricher.gold_benchmark --adaptive --limit 10 --out data/enricher/adaptive_gold_run
py -m agents.enricher.gold_report data/enricher/adaptive_gold_run
```

Each company has a separate context. A single snippet can guide discovery. To fill a snippet-only contact, the same value must appear in at least two source groups. Subdomains typically count once, using a heuristic for regional suffixes. Different sites may still syndicate data. The planner generally prefers a verified site, then an accepted Facebook page, then corroborated snippets. Corroboration can put a phone from a site or social page ahead of a competing number seen on a single page. Secondary numbers on a page need corroboration, and equally supported conflicts are recorded and withheld.

The planner ranks website candidates by known domain, social link, independently observed email domain and brand match. It checks identity after redirects. These checks can miss legitimate domains with unrelated brand names. It reuses strong Facebook candidates and avoids broadening a query when useful evidence already exists.

The planner can check a candidate phone with a reverse search, search for an official website and discover contacts through Facebook. Aliases, general queries, reverse contact searches and Facebook share the query allowance.

The first LLM extraction requests missing city, address, industry and description fields. When a contact is available and industry or description is still missing, the planner allows one follow-up using newly collected site or social pages with at least 100 characters of fresh evidence.

Each numeric checkpoint includes an `action_trace` with the action, reason, target, fields added and URLs behind the discovery hints.

For stage diagnostics, run `py -m agents.enricher.gold_diagnostics <run> --out <report.json>`. The report checks whether reference matches appeared in saved search results, whether matching evidence reached an accepted page, and whether a reference site failed to load. New benchmark runs save fetch evidence alongside the result checkpoints. Older runs without fetch evidence provide search-level diagnostics. A missing cache match means the reference was not observed in the recorded snippets. Semantic misses require review of the evidence and reference labels.

### Masked Gold cost benchmark

The following commands run Bronze-hard enrichment on the frozen sample, grade industry and description separately from enrichment, then produce `summary.json` and a per-company `audit.csv`. The first command uses live services and may incur charges. The second reads local results only.

```powershell
py -m agents.enricher eval-snapshot --size 100
py -m agents.enricher.gold_benchmark --out data/enricher/gold_run
py -m agents.enricher.gold_report data/enricher/gold_run
```

Both benchmark modes require `SOVEREIGNEG_API_KEY` and `SOVEREIGNEG_MODEL=SovereignEG/Qwen4-35B-A3B` (the default model). Use `--snapshot` for a different frozen sample. Use a fresh output directory to measure a new revision, since a matching manifest lets the benchmark skip existing checkpoints even after code changes. Each directory contains reference data, its own search cache and per-company checkpoints. Treat it as sensitive contact data. The benchmark disables evidence caching, strips company keys and source URLs, retains city and address, and requests only fields present in the reference. It runs the configured worker count with one shared provider session.

A verified Silver promotion requires a normalized phone or email match and a matching industry. Gold also requires a matching description. The same model grades industry and description for semantic equivalence after enrichment. This measures agreement with the snapshot. Alternative contacts may be valid. Field precision uses graded predictions as the denominator. Recall uses all masked values. Rows failing the original Gold criteria are excluded from accuracy and promotion counts, while their tokens remain in the cost numerator.

The cost estimate uses the [SovereignEG Qwen4-35B-A3B price list](https://sovereigneg.com/models/SovereignEG%2FQwen4-35B-A3B) recorded on 2026-12-24. Check the rates in `gold_report.py` before future runs. Costs exclude infrastructure, allowances and any charges missing from provider usage. Enrichment includes the social candidate judge. Separate evaluation calls appear under grading.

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

## Measured results

> [!WARNING]
> These are historical development runs. The hold-out and random Bronze samples are small. The masked Gold cost benchmark measures agreement with the frozen snapshot under the verification rules above.

**Masked Gold cost benchmark**

The saved 100-record run had 99 eligible references. The enricher promoted 79 of those records, and 19 met the verified Gold criteria. That gives a verified yield of 19.2% across eligible records and a promotion precision of 24.1% across predicted promotions.

**Gold hold-out evaluation**

| Mode | Fill rate | Match rate | Promoted | Median time / company |
|---|---|---|---|---|
| `silver`, no SearXNG or Facebook | 40% | 40% | 40% | 2.1 s |
| `silver`, with SearXNG and Facebook | 100% | 90% (LLM judge) | 100% | 9.0 s |
| `bronze-hard`, with directory filter and token savings | 90.6% | 45.3% overall (description 70%, email 80%) | 90% | 9.9 s |

**Random Bronze records (real data, nothing hidden)**

| Run | Fields filled | Promoted |
|---|---|---|
| Fresh batch, seed 576700 (LLM active for first 7 records) | 31 / 52 (59.6%) | 6 / 10 (5 Gold, 1 Silver) |
| Fresh batch, seed 453005 | 19 / 54 (35.2%) | 4 / 10 to Gold |
| Seed 348597 after precision guards | 13 / 43 (30.2%) | 3 / 10 to Gold, all checked by hand |
| Seed 276021 (deterministic only — Groq 100 RPD cap hit) | 3 / 32 (9.4%) | 2 / 7 (1 Gold, 1 Silver) |

Earlier runs on the same seed reached a higher fill rate (65%), but manual review found wrong values in that run: a directory saved as a website, a registration number read as a phone, and a foreign business with the same name. The precision guards removed those at the cost of fill rate. Fewer, correct fields were preferred.

## Known limitations

- **Directory list is maintained by hand.** New aggregators appear in results and need to be added to `DIRECTORY_HOSTS`.
- **Sparse records stay hard.** Records with only a generic name and a country (for example `Mail Garden`, AE) often end as `ambiguous`.
- **LLM JSON mode can fail.** Some providers return `400 Failed to validate JSON`. The result includes an `llm_error` note and the failed step is skipped.
- **Facebook access varies.** Some pages show a login wall; those are skipped, never bypassed.
- **PostgreSQL mode is less tested than dry-run.** Most testing used DuckDB snapshots and dry-run writers. Run `run-once` on a small queue and inspect `enrich.conflicts` before running continuously.
- **One source URL per provenance row.** `PostgresWriter` records the first field's source URL in `analytics.company_sources`; per-field URLs are kept in the result object and JSONL output.

## Project layout

```text
agents/enricher/
├── __main__.py         CLI: eval-snapshot, eval, init, seed, run-once, run, stats
├── config.py           Settings from .env
├── pipeline.py         Step order, buckets, directory filter, chaining, safeguards
├── adaptive.py         Default enrichment pipeline
├── planner.py          Adaptive action selection and follow-up extraction gate
├── context.py          Adaptive observations, contact corroboration and conflicts
├── identity.py         Relevance filter, two-key identity check, LLM judge
├── extractor.py        Compact prompts, LLM extraction, verbatim checks
├── queue.py            PostgreSQL enrich.jobs queue (FOR UPDATE SKIP LOCKED)
├── worker.py           Continuous loop with retries and clean shutdown
├── eval.py             Gold hold-out benchmark and LLM description judge
├── gold_benchmark.py   Resumable masked Gold enrichment and grading
├── gold_report.py      Offline summary and per-company audit
├── enrich_sample.py    Random Bronze sampler with JSON report
├── PLAN.md             Original design and build notes
└── tools/
    ├── search.py       SearXNG wrapper and query cache
    ├── fetcher.py      Polite fetcher and structured extraction
    ├── social.py       Facebook lookup and circuit breaker
    ├── normalize.py    Cleaning, regex contacts, tier rules
    └── writer.py       Dry-run, JSONL and PostgreSQL writers

shared/schemas/enrichment_schemas.py   Job, evidence, result and report models
tests/test_enricher.py                 Unit and integration tests
```

## Testing

The enricher stores verified field responses and selected candidate IDs in `evidence.sqlite` under the configured output directory. Treat this file as contact data. Entries depend on the provider, model, prompt and ordered evidence. The extractor rechecks cached quotes against their sources. Expired entries are ignored immediately and pruned periodically on writes. Reported `extract_cache_hits` and `judge_cache_hits` in `llm_usage` count avoided calls. Disable this cache for cold provider benchmarks. Search results use a separate cache.

Search and website fetching use separate HTTP connection pools. The connection reuse test runs a temporary loopback server and requires local network access.

```powershell
py -m pytest tests/test_enricher.py tests/test_enricher_profile.py tests/test_enricher_budget.py tests/test_enricher_worker.py tests/test_enricher_adaptive.py tests/test_enricher_gold_report.py -v --durations=10
```

The suite runs offline with fake search, fetch and social tools. It covers normalization, identity checks, structured extraction and verbatim gates, the circuit breaker, the Facebook fast path and judge, progressive chaining, the evidence pool, and masked Gold scoring. One test reads the DuckDB snapshot if it is present and skips otherwise.

The profiling tests use temporary DuckDB tables and controlled timings. Pytest durations measure test runtime. To measure live enrichment, run this dry run before a change, then repeat with a different output filename. It calls external services and can incur API costs.

```powershell
py -m agents.enricher.enrich_sample --limit 50 --seed 42 --out data/enricher/baseline.json
```

Keep the database and provider settings fixed and verify the company IDs match. Compare median and nearest-rank p95 seconds, fill rate and promotions across repeated runs. For fewer than 20 records, p95 equals the maximum. Under `summary.timing.by_stage`, compare call counts and exclusive milliseconds per call (`mean_ms`). Nested fetch time belongs to the fetch stage. Check masked Gold match rates on the same snapshot to catch accuracy regressions.
