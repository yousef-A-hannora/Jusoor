# Agent 5 (Need Scorer) — Team Handoff

> **Branch:** `Scorer` (`origin/Scorer` base commit `5b961c3`)  
> **Scope:** `agents/scorer/` + `tests/test_scorer.py` + `api/routes.py` & `workflow/run_workflow.py` integration (`pyproject.toml`, `uv.lock`, `.env.example`, and `agents/collector/sources.yaml` untouched)  
> **Database:** **PostgreSQL-only** (no DuckDB dependency or references)  
> **Runtime:** `uv` + locked `Python 3.14.7` (`uv.lock`)

---

## 1. Executive Summary

Agent 5 (**Need Scorer**) is implemented, reviewed, optimized, and validated end-to-end with an **intrinsic Glass-Box Explainable AI (XAI)** architecture aligned with [`agents/scorer/PLAN.md`](PLAN.md).

Every lead that passes the eligibility gate receives:
- A deterministic, additive **`need_score` (0–100)** and band (**`hot`** ≥ 75, **`warm`** 50–74, **`later`** < 50).
- A readable **`breakdown`** (`product_fit`, `timing`, `size`, `reachability`, `confidence`, `negative`).
- A full **`xai`** audit object: atomic per-signal and per-flag Shapley-baseline deltas, cap-proportional scaling, top positive/negative drivers, contrastive rank note, feasible counterfactuals, missing evidence, and `dropped_unverified_claims`.
- Plain-language **`why_now`**, **`pitch_angle`**, **`risks`**, PII-sanitized company-only **`contact`**, and URL-backed **`reasons`** in English or Arabic.
- Dual-mode execution: **batched concurrent LLM mode** (OpenRouter via `AsyncOpenAI` when `OPENROUTER_API_KEY` is set) and **deterministic offline mode** across 10 MENA B2B verticals.

---

## 2. Glass-Box XAI Architecture & Guarantees

Unlike post-hoc LLM explanations, the LLM **never invents the final score**. Python computes every score deterministically from verified inputs:

1. **Cap-Exact Additive Model & Atomic Feature Attribution:**
   - `product_fit` (0–35): `direct_offering_match` (20) + `segment_alignment` (10) + `geography_fit` (5)
   - `timing` (0–30): atomic per-signal contributions (`timing.expansion`, `timing.tender`, `timing.new_product`, `timing.hiring`, `timing.regulation`, `timing.funding`, `timing.trade_show`, `timing.ads`, `timing.listed_company`, `timing.news`) with diminishing repeats and exponential recency decay (half-life = **12 months**, floor = `0.15`, undated = `0.60`)
   - `size` (0–15): lead headcount / export / product / certification proxies vs client scale tier (`enterprise` / `mid_market` / `sme`)
   - `reachability` (0–10): verified E.164/8–15-digit company phone (4) + non-freemail company email (4) + official website (2)
   - `confidence` (0–10): independent verified source domains (5) + field completeness & Agent 4 `identity_confidence` (5)
   - `negative` (−40 to 0): atomic per-flag contributions (`negative.competitor` −40, `negative.inactive` −40, `negative.in_house` −30, `negative.non_b2b` −25, `negative.reseller_only` −15, `negative.incumbent_risk` −3)
   - **Proportional Cap Scaling:** Whenever raw sub-contributions in any dimension exceed its cap (e.g. multiple fresh timing signals > 30, or combined negative flags < −40), sub-contributions scale proportionally so `sum(c.points) == sum(breakdown) == raw_score` holds exactly.
2. **Exact Shapley-Baseline Attribution:** For every feature, `shap_delta = points - baseline_points`, asserted on every evaluation to satisfy `sum(shap_delta) == raw_score - base_score`.
3. **Hard Faithfulness Gate & `evidence_id` Deduplication:** Any reason missing a valid `http(s)` URL present in the lead's `EvidenceRegistry` is **programmatically dropped** and counted in `xai.dropped_unverified_claims`. Duplicate claims citing the same `evidence_id` are deduplicated automatically, ordered by decision urgency.
4. **Hardened Company-Only PII & Contact Sanitizer:**
   - Accepts dotted/hyphenated B2B role addresses (`customer.service@`, `export.sales@`, `tech-support@`) while rejecting freemail domains and personal `first.last@` / `first_last@` mailboxes.
   - Rejects placeholder phones (`"N/A"`, `"00000000"`, short strings) and normalizes national numbers to E.164 (`+20`, `+966`, `+971`, `+965`, `+973`, `+974`, `+968`, `+962`).
   - Scrubs raw emails and phone numbers from all evidence claims, LLM `why_now`, `pitch_angle`, and `risks`, while preserving ISO dates (`2026 (2026-10-15)`) and Wikidata Q-IDs (`Q135478610`).
5. **Feasible Counterfactuals & Contrastive Ranking:**
   - Computes exact remaining dimension headroom to reach `WARM` / `HOT`, while suppressing misleading upgrade advice for disqualified leads (`competitor` or `inactive`).
   - Explains why each lead outranks the lead directly below it and which dimension drove the largest gap.
6. **Interpretable Weight Calibration:** Mean-centered L2-regularized logistic regression over client outcomes updates dimension caps and proportionally scales sub-weights (including `timing_weights`) while preserving `sum == 100.0`, reporting `Precision@10` and `NDCG@10`.
7. **Live Source URL Validation, Safe Repair & Golden Credits Fast-Track:**
   - `is_placeholder_url()`, `UrlCheckResult`, and `validate_urls_async()` (stdlib `urllib.request`) run when `validate_urls=True` / `--validate-urls` is passed: reject RFC 2606/local placeholder domains (`example.com`, `*.test`, `localhost`, etc.), repair redirects and `http://` → `https://` upgrades, fall back `404/410` subpages to verified homepages, preserve `401/403/429` as `bot_blocked` without bypassing, drop dead links (including clearing dead `contact.website`), and record `urls_checked / valid / repaired / bot_blocked / dropped` in `RunTelemetry`.
   - `GoldenCreditPolicy` & `CreditSummary` allow golden-tier/enriched leads to fast-track straight from Agent 3 into Agent 5 under an explicit credit budget (`allocated / used / remaining`).

---

## 3. Performance & Production Optimizations

- **Batched Concurrent LLM Execution (`llm_batch_size=8`, `max_concurrency=4`):** Evaluates leads in JSON batches under an `asyncio.Semaphore` (reducing OpenRouter API round-trips and repeated rubric token overhead by ~8–10x vs per-lead sequential calls, with automatic per-lead offline fallback).
- **Non-Blocking Thread-Safe PostgreSQL Hydration:** `PostgresSignalProvider` and `PostgresFeedbackStore` guard connection operations with `threading.Lock`, support `with ... as provider:` context managers, read both `published_date` and `published_text`, and execute off the asyncio event loop via `asyncio.to_thread`, automatically hydrating missing `lead.source_urls` from `analytics.company_sources`.
- **Non-Blocking Async SearXNG Search + Pre-Screen Shortlisting:** `LiveSignalSearcher.search_lead_async` paces SearXNG politely with an `asyncio.Lock` + `asyncio.sleep` + `asyncio.to_thread` (never freezing FastAPI/event loops), pre-folds timing keywords and country aliases (`Egypt`/`مصر` → `EG`, etc.), and pre-screens out competitors/non-B2B leads so only top `live_search_top_k` (default `25`) candidates query SearXNG.
- **Self-Exclusion & Deduplication:** Automatically skips leads matching the client's own name/domain (`client_self_match`) and duplicate `company_id` or `(domain, country)` entries (`duplicate_lead`).
- **10-Sector MENA B2B Rubric & Universal Competitor Logic:** Offline rubric covers Packaging, Wood/Pallets, Detergents/Hygiene, Electrical/Cables, Software/ERP, Metals/Steel, Printing/Paper, HVAC/Industrial Machinery, Logistics/Freight, and Raw Chemicals/Polymers in English & Arabic, with profile-driven competitor detection across all sectors.

---

## 4. Module Map

| File | Responsibility |
|---|---|
| `agents/scorer/__init__.py` | Public exports |
| `agents/scorer/__main__.py` | CLI runner (`uv run python -m agents.scorer ...` with `--golden-only`, `--max-credits`, `--live-search`, `--validate-urls`, `--html`) |
| `agents/scorer/schemas.py` | Pydantic v2 models, `GoldenCreditPolicy`, `RunTelemetry` (incl. URL validation counters), `LeadScoreRequest.validate_urls`, and defensive adapters |
| `agents/scorer/weights.py` | Versioned `WeightProfile` (`v1.0-default`, threshold/cap invariant validator, JSON save/load) |
| `agents/scorer/evidence.py` | `EvidenceRegistry`, `is_placeholder_url`, `UrlCheckResult`, `validate_urls_async` (redirect/HTTPS/404-homepage repair), country normalizer, E.164 phone & role-email validator, recency decay, PII scrubber (preserves dates & Wikidata Q-IDs) |
| `agents/scorer/rubric.py` | `RubricBuilder`: `CompanyProfile` → `NeedRubric` (LLM + 10-sector AR/EN offline) |
| `agents/scorer/signals.py` | `SignalProvider` protocol, `InMemorySignalProvider`, thread-safe **`PostgresSignalProvider`** (`analytics.fact_signal` & `analytics.company_sources`) |
| `agents/scorer/schema_pg.sql` | Idempotent PostgreSQL DDL for `analytics.fact_signal` and `analytics.scorer_outcomes` (aligned with `agents/collector/schema/collector_pg.sql`) |
| `agents/scorer/live_search.py` | Sync & async `LiveSignalSearcher` for self-hosted SearXNG (stdlib, non-blocking pacing, caching, time budget, two-key identity rule) |
| `agents/scorer/prompts.py` | Single & batched JSON-only prompts (`RUBRIC_PROMPT`, `EVIDENCE_FIT_PROMPT`, `BATCH_EVIDENCE_FIT_PROMPT`, `NARRATIVE_PROMPT`, `BATCH_NARRATIVE_PROMPT`) |
| `agents/scorer/xai_engine.py` | Cap-exact additive scorer, atomic per-signal/per-flag Shapley deltas, Faithfulness Gate, feasible counterfactuals, contrastive rank notes |
| `agents/scorer/agent.py` | `NeedScorerAgent` orchestrator (eligibility/self/dup gate, Golden Credits, Postgres hydration, SearXNG shortlisting, optional live URL validation & repair, batched concurrent LLM + offline scoring) |
| `agents/scorer/eval.py` | Ranking quality (`Precision@k`, lift vs random, `NDCG@k`, band conversion), weekly evidence QA sampler & precision calculator, efficiency summary |
| `agents/scorer/report.py` | `render_markdown_report()` and standalone RTL/LTR XSS-safe `render_html_report()` XAI dashboard with Shapley waterfall bars, credits, telemetry & URL validation KPIs |
| `agents/scorer/feedback.py` | `FeedbackStore` (JSONL), thread-safe `PostgresFeedbackStore` (`analytics.scorer_outcomes`), and `WeightCalibrator` |
| `tests/test_scorer.py` | Offline unit, Golden Credits, eval, HTML, FastAPI route, workflow compile, and URL validation tests (`9`, `9b`, `9c`) + `--live` PostgreSQL & SearXNG integration suite |

---

## 5. How to Run & Verify

### Offline Deterministic Tests (no DB, no LLM, no network)
```powershell
uv run python -m tests.test_scorer
```

### Live PostgreSQL + SearXNG Integration Tests
```powershell
uv run --with "psycopg[binary]" python -m tests.test_scorer --live
```
*(Seeds temporary `test_live_scorer_*` rows including `published_date`-only signals and empty-URL leads, verifies automatic `analytics.company_sources` hydration, `PostgresSignalProvider`, `PostgresFeedbackStore`, and async SearXNG API, then cleans all tables back to `0` rows in `finally`.)*

### CLI Usage
```powershell
# Offline sample check
uv run python -m agents.scorer `
  --profile agents/profiler/samples/netpack_profile.json `
  --leads agents/identifier/samples/output_example.json `
  --offline

# Full run with Postgres signals, SearXNG live search, Golden Credits, live URL check & JSON/MD/HTML XAI reports
uv run --with "psycopg[binary]" python -m agents.scorer `
  --profile profile.json `
  --leads leads.json `
  --golden-only `
  --max-credits 50 `
  --live-search `
  --validate-urls `
  --output scored.json `
  --report report.md `
  --html report.html
```

### Python API
```python
from agents.scorer import NeedScorerAgent, PostgresSignalProvider, render_markdown_report

with PostgresSignalProvider() as provider:  # reads JUSOOR_PG_DSN from .env
    agent = NeedScorerAgent(signal_provider=provider, llm_batch_size=8, max_concurrency=4)
    response = await agent.score(company_profile, leads, use_llm=True)
    markdown = render_markdown_report(response)
```

---

## 6. Verification Summary (2026-12-23)

| Check | Command / Target | Result |
|---|---|---|
| Environment sync | `uv sync --locked` | **Passed** — `Python 3.14.7`, 18 locked packages from `uv.lock` |
| Full offline + API + URL suite | `uv run --with fastapi --with httpx python -m tests.test_scorer` | **Passed** — all sections (`1`–`9c`, incl. Golden Credits, eval, HTML, FastAPI routes, workflow compile, URL validation/repair) exit `0` |
| CLI E2E smoke test | `python -m agents.scorer --golden-only --max-credits 5 --validate-urls --output --report --html` | **Passed** — JSON/MD/HTML written and redirect repaired (`domty.org/about` → `domty.org/about-us/`) |
| Live Postgres + SearXNG (`2026-12-21`) | `uv run --with "psycopg[binary]" python -m tests.test_scorer --live` | **Passed** (earlier run with Docker up; DB cleaned back to `0` rows; local Docker currently stopped) |
| Live OpenRouter LLM | `OPENROUTER_API_KEY` + `openrouter/free` | **Passed** (`RubricBuilder.build` `scale=enterprise`, `77` indicators) |
| Batched LLM & PII scrub | Mocked `AsyncOpenAI` (`llm_batch_size=2`) | **Passed** (3 batched calls vs 5 single calls; leaked emails/phones redacted; dates & Wikidata Q-IDs preserved; fake `ev_999` dropped) |
| Syntax & hygiene | `py_compile` (17 `.py` files) + secret & DuckDB scan | **Passed** — 0 real secrets, 0 DuckDB refs in `agents/scorer/*.py` |
| Branch scope | `git status -sb` | `agents/scorer/` (16 files), `tests/test_scorer.py`, `api/routes.py`, `workflow/run_workflow.py` |

---

## 7. Integration & Merge-to-Main Checklist (Action Items for Team)

- [ ] **Collector Owner:** Review and adopt [`agents/scorer/schema_pg.sql`](schema_pg.sql) (`analytics.fact_signal` and `analytics.scorer_outcomes`) in `agents/collector/schema/collector_pg.sql`, and populate `company_key` on ingested signals.
- [ ] **Dependencies (`pyproject.toml` / `uv.lock`):** Agree with the team on adding `psycopg[binary]` to `pyproject.toml` and updating `uv.lock` so `uv run` connects to live Postgres without `--with "psycopg[binary]"`.
- [ ] **Shared Schemas:** Decide whether to promote `ScorerResponse` / `ScoredLead` into `shared/schemas/` once Agent 4's enriched-lead schema is finalized.
- [x] **Workflow & API Integration:** Wired `NeedScorerAgent` into `workflow/run_workflow.py` (`--no-score`, `--golden-only`, `--max-credits`, `--live-search`, `--validate-urls` → writes `scored_leads.json`, `scored_report.md`, `scored_report.html`) and exposed `POST /leads/score` + `POST /leads/feedback` in `api/routes.py`.
- [ ] **Model Tuning:** Set a faster model in `SCORER_MODEL` inside `.env` for multi-lead production runs (batched LLM mode already cuts calls ~8x).
- [ ] **Real Feedback Calibration:** Log client outcomes (`contacted` / `replied` / `meeting` / `quote` / `deal` / `not_interested`) to `analytics.scorer_outcomes` and run `WeightCalibrator` per sector.
- [ ] **PR to `main`:** Open a PR from `Scorer` to `main` covering `agents/scorer/`, `tests/test_scorer.py`, `api/routes.py`, and `workflow/run_workflow.py` (leave out the branch-scope block at the top of root `README.md`).
