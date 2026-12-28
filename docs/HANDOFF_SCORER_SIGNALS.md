# Jusoor — Branch Handoff & Architecture Summary (`scorer-signals`)

> **Branch:** `scorer-signals` (based on `origin/main` @ `345da05`)  
> **Scope:** 24/7 Buying-Signal Collector (Phases 0–3) + Business-Model & Odoo 2-Way CRM Enhancements (Waves 1–2) + Full-Repo Security/Reliability Audit (Waves 3A–3B) + Arabic RTL Localization.  
> **Status:** Verified green (`shared.db.setup`, `test_business_enhancements` 22/22, `test_agent_audit` 14/14, `test_scorer`, `eval_signal_check` P=1.0/R=1.0, `test_signal_collector`). Zero leaked secrets.

> **After the merge into `main`:** `main` already had an Odoo integration (`integrations/odoo/`, `api/odoo.py`), so the second one described
> below (`integrations/odoo.py`, its webhook, `ODOO_SECRET_KEY`, `ODOO_ALLOW_HTTP`) was left out; it is still on the `scorer-signals` branch.
> The country order and the opt-out filter of the enricher are in `agents/enricher/backlog.py`.

---

## 1. Architecture Overview (After All Updates)

```mermaid
flowchart LR
    SHIELD["Shield: PDPL OPT_OUT_FILTER | Per-Hop SSRF & IPv6 | Auth, Rate Limits & XSS"]
    ENTRY["Entry: /demo/preview (5/hr IP) & POST /tickets (FOR UPDATE 402, Country 403)"]
    PIPE["Core Pipeline: Profiler -> Matcher/Worker -> XAI Scorer (Fit/70 + Timing/30)"]
    DB[("PostgreSQL + pgvector")]
    BG["24/7 Engines: Collector | GCC Enricher & Checker (AE->KW->SA->EG) | Signal Collector"]
    CRM["Arabic RTL UI & Odoo 2-Way CRM (Encrypted XML-RPC, HMAC Webhook)"]

    SHIELD -.-> PIPE
    SHIELD -.-> BG
    SHIELD -.-> CRM
    ENTRY --> PIPE
    PIPE <--> DB
    BG --> DB
    PIPE --> CRM
    CRM -- "Won/Quote/Meeting/Lost -> Per-Client Calibration" --> PIPE
    CRM -. "Bounced/Wrong # -> Priority-1 Re-Check (skips Scorer)" .-> BG
```

---

## 2. What Changed (4 Delivery Tracks)

### A. 24/7 Buying-Signal Collector & Hardened `SIGNAL_CHECK` (Phases 0–3)
- **Strict verification (`shared/llm.py`, `agents/scorer/evidence.py`, `agents/scorer/live_search.py`):** NFKC/Arabic-Indic/Persian `fold_quote()`, whole-word quote verification, `google/gemini-2.5-flash-lite` + fallback `openai/gpt-4.1-mini`, strict finite confidence `>= 0.70`, CGNAT/private SSRF & redirect guards, PII scrubbing. Eval: **P=1.0, R=1.0, 0 quote/type violations**.
- **24/7 collector (`agents/signal_collector/`):** Connectors for `rss_news`, `company_site`, `jobs`, `tenders`, `exhibitions`, `regulation`, backed by `feeds.yaml`, `planner.py`, `matcher.py`, `verifier.py`, and KPI report CLI (`report.py`).
- **Auto-Hot refresh (`shared/tickets.py:refresh_leads_for_company()`, `agents/scorer/service.py`):** New high-intent signals re-score active watched leads automatically; scorer defaults to `SIGNAL_LEADS=0` when the 24/7 collector runs.

### B. Business-Model Enhancements & Odoo 2-Way CRM (Waves 1–2 — Critic 9.6 / 9.5)
- **GCC Priority (`agents/enricher/planner.py`):** Prioritizes `AE -> KW -> SA -> EG` high-ARPU markets first.
- **PDPL / Egypt 151 Opt-Out (`shared/db/sql/app.sql`, `shared/tickets.py`, `api/tickets.py`):** `meta.opt_out_companies`, authenticated `POST /compliance/opt-out` (RFC domain regex), case-insensitive & subdomain-safe `OPT_OUT_FILTER` across reads, counts, backfill, worker, collector, enricher, scorer, demo, and Odoo push.
- **Freshness Checker & Bounce-to-Demote (`agents/enricher/checker.py`, `shared/tickets.py`):** `bounced`/`wrong_number`/`closed_company` skip `scorer_outcomes` and enqueue priority-1 Gold re-verification; stale/suspicious Gold scanner uses `coalesce(e.last_try_at, c.last_seen_at)` without healthy-row starvation.
- **Competitor Watchlist (`shared/schemas/input_schemas.py`, `agents/scorer/agent.py`):** `excluded_domains`/`excluded_competitors` matched with word boundaries & normalized email/website domains *before* live search/LLM calls (`score=0`, `pitch_angle=""`, `counterfactuals=[]`).
- **Native 2-Way Odoo CRM (`integrations/odoo.py`, `api/tickets.py`, `web/candidates.html`):** Tables `app.odoo_connections` & `app.odoo_lead_links`; SSRF/IPv6-hardened XML-RPC (`15s` timeout); domain-separated `enc`/`mac` secret encryption; idempotent `[jusoor_lead:<id>]` push (preserves existing `stage_id`, commits each link outside network I/O); 64KB-capped HMAC webhook; endpoints `POST/GET /integrations/odoo`, `POST /tickets/{id}/push-odoo`, `POST /integrations/odoo/sync`, `POST /integrations/odoo/webhook/{user_id}`.
- **Hybrid SaaS Plans & Per-Client Calibration (`shared/plans.py`, `agents/scorer/feedback.py`):** `app.user_plans` (`free/starter/growth/scale/agency`), `FOR UPDATE` quota lock (`402`), strict country gating (`403`, unknown codes rejected), `GET /account/plan`, and `user_id` calibration on `analytics.scorer_outcomes` (global fallback `< 10` samples).
- **2-Min Live Demo + 5-Lead Teaser (`api/demo.py`, `api/main.py`):** Unauthenticated `POST /demo/preview` (`5/hr/IP` rate limit, rightmost `X-Forwarded-For` when `DEMO_TRUST_PROXY=1`, `ILIKE` wildcard escaping, top 3 full / 4–10 masked, XSS-escaped `teaser_html`).

### C. Full-Repo Security & Reliability Audit (Waves 3A–3B — Critic 9.6 / 9.6)
- **Fixed 12 P0 + 14 P1 + 3 P2 issues** across `profiler`, `identifier`, `embedder`, `ticket_worker`, `api`, `enricher`, `scorer`, and `collector`: per-hop SSRF redirect validation & IPv4-mapped IPv6 unwrap, auth + sanitized `503` on `POST /leads/match`, scrypt DoS rate limit (`30/900s`) + corrupt-hash guard, profiler `45s` timeout / fence strip / whitelisted `apply_answers()`, `math.isfinite()` fix for Python `NaN -> 1.0` clamping, `report.py` `_safe_href()` Stored XSS fix, real Gold re-verify in `enricher.py`, surgical JSONB `people.forget()`, public-suffix email rejection, `rubric` failed-task eviction, `60s` `Crawl-delay` cap, and `file://` block in `discovery.http_json()`.

### D. Full Arabic Localization (`RTL`)
- All 8 `web/` files localized to Arabic (`lang="ar" dir="rtl"`) with `dir="ltr"` on phones, emails, and links.
- Backend defaults to `DEFAULT_OUTPUT_LANGUAGE=ar` across Profiler (`prompts.py`, `extractor.py`, `agent.py`), Scorer service (`service.py`, `prompts.py`, `agent.py`), and `ticket_worker.py:by_meaning()`.
- `web/app.js` translates DB `industry` categories, `business_model` enums, and common FastAPI error messages.

---

## 3. Database Migration & New Environment Variables

Run once (idempotent & zero-lock safe for existing constraints):
```powershell
.\.venv\Scripts\python.exe -m shared.db.setup
```

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `COMPLIANCE_API_KEY` | *(unset -> bearer)* | Dedicated `X-Compliance-Key` for `POST /compliance/opt-out` |
| `ODOO_SECRET_KEY` | *(unset -> fallback)* | Master secret for encrypting Odoo API keys & webhook secrets |
| `ODOO_ALLOW_HTTP` | `0` | Set `1` only for local non-HTTPS Odoo dev |
| `DEMO_TRUST_PROXY` | `0` | Set `1` only behind a trusted reverse proxy (`X-Forwarded-For`) |
| `DEFAULT_OUTPUT_LANGUAGE` | `ar` | Default LLM/UI output language (`ar` or `en`) |
| `JUSOOR_AUTO_WORKERS` | `1` *(0 in Docker)* | `1` = `uvicorn` auto-starts `ticket_worker`, `scorer`, and `signal_collector` |

---

## 4. Run Locally & Verify

```powershell
# 1. Local run (single command: API auto-starts ticket_worker, scorer & signal_collector)
.\.venv\Scripts\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000

# Production (separate scalable containers; JUSOOR_AUTO_WORKERS=0 is set on api)
docker compose -f deploy/docker-compose.yml up -d

# 2. Verification suites (all exit 0)
.\.venv\Scripts\python.exe -m tests.test_business_enhancements   # 22/22 OK
.\.venv\Scripts\python.exe -m tests.test_agent_audit             # 14/14 OK
.\.venv\Scripts\python.exe -m tests.test_scorer                  # all checks passed
.\.venv\Scripts\python.exe -m tests.eval_signal_check            # P=1.0, R=1.0, 0 violations
.\.venv\Scripts\python.exe -m tests.test_signal_collector        # all checks passed (incl. live PG)
```

---

## 5. Production Handoff Notes
- **Before deploying:** Set strong random values for `ODOO_SECRET_KEY` and `COMPLIANCE_API_KEY` in production secrets, keep `ODOO_ALLOW_HTTP=0`, and enable `DEMO_TRUST_PROXY=1` only if behind Nginx/Caddy/Cloudflare.
- **Optional dependency:** `browserforge` is not installed in the local venv (`scrapling.fetchers` optional path for `tests.test_services`).
- **Existing tickets:** Tickets created before Arabic localization retain their stored English text; start a new ticket in `chat.html` for full Arabic output.
- **Push hygiene:** Do **not** commit `.vscode/` or `Jusoor-Investor-Business-Model.pdf` unless explicitly intended.
