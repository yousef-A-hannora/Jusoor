# Agent 6: 24/7 Buying-Signal Collector & Hardened `SIGNAL_CHECK` (Plan)

> **Status:** Phases 0, 1, 2, and 3 built & verified (offline + live Postgres rolled-back integration tests green). Grounded in the current Jusoor architecture (`shared/service.py`, `shared/mq.py`, `shared/llm.py`, `shared/db/sql/signals.sql`, `agents/scorer/live_search.py`, `agents/scorer/service.py`, `agents/enricher/planner.py`, `deploy/docker-compose.yml`) and empirical findings from the 20-company Food & Beverage trial ([`data/trials/fb_buying_signals_trial/trial_report.md`](../../data/trials/fb_buying_signals_trial/trial_report.md)).

## In one sentence

`signal-collector` runs 24/7 beside the collector, enricher, and embedder to continuously gather **tenders, jobs, news, exchange disclosures, OEM announcements, trade shows, and regulatory events**, verify every candidate through a pinned and hardened **`SIGNAL_CHECK`**, and store proven events in `analytics.fact_signal` so the need scorer reads timing signals in milliseconds instead of searching inline during a client's ticket.

---

## Why move signal collection out of the scorer

Today, [`agents/scorer/service.py`](../scorer/service.py) runs inline SearXNG search (`search_company_signals`) only for the first `SIGNAL_LEADS=20` leads of a ticket, capped at 2 queries per company. That leaves three bottlenecks:

1. **Cold database & zero Hot (75+) leads:** `analytics.fact_signal` starts nearly empty, so most companies score `0/30` on timing and cannot pass the Warm band (`<= 70`).
2. **Slow & coupled ticket execution:** Inline web search competes with client scoring latency and shares one `search` pacing limit with discovery.
3. **Weak recall for tenders, jobs, and regulation:** General web/news search misses structured procurement portals, job boards, and regulator bulletins.

Moving signal gathering to a dedicated background worker makes every client ticket fast and turns buying-signal coverage into a compounding asset across all clients.

```mermaid
flowchart TB
    subgraph SRC["External Public Sources"]
        direction LR
        T["Tenders<br/>Etimad · etenders.gov.eg · CAPT"]
        J["Jobs<br/>/careers JSON-LD · Public Boards"]
        N["News · Exchanges · OEMs<br/>Tadawul · EGX · Trade Press"]
        R["Exhibitions & Regulation<br/>Gulfood · SFDA · NFSA · EDA"]
        S["Company Sites & SearXNG<br/>(Track B fallback)"]
    end

    subgraph BG["Background Workers (24/7)"]
        direction LR
        SC["signal-collector × N<br/>Track A (feeds) + Track B (companies)"]
        CK["Pinned SIGNAL_CHECK<br/>3-stage gate (EN + AR)"]
        EX["Existing: collector · enricher · embedder"]
    end

    subgraph PG["PostgreSQL"]
        direction LR
        DB[("core.companies<br/>gold · silver · bronze")]
        FS[("analytics.fact_signal<br/>analytics.signal_checks<br/>analytics.signal_feed_state")]
        Q[["work.jobs & work.limits"]]
    end

    subgraph CL["Client Ticket (fast path)"]
        direction LR
        SR["scorer × N<br/>reads fact_signal in ms"]
    end

    T & J & N & R & S --> SC
    SC --> CK
    CK -- "verified events only" --> FS
    SC <--> Q
    SC -- "reverse match / priority" --> DB
    FS --> SR
    EX --> DB
```

---

## Empirical lessons from the 20-company F&B trial

Every design choice below is anchored in measured outcomes from our 20-company Egypt & Saudi Arabia trial (20/20 passed, 56 verified signals, 94 unique URLs audited in [`verification_report.json`](../../data/trials/fb_buying_signals_trial/verification_report.json)):

| Finding from the trial | Measured evidence | Design implication |
| --- | --- | --- |
| **General web search has a zero-yield gap on high-value types** | `expansion` (25 / 44.6%), `news` (11 / 19.6%), `new_product` (7 / 12.5%), `trade_show` (7 / 12.5%), `listed_company` (4 / 7.1%), `ads` (1 / 1.8%), `funding` (1 / 1.8%) — while **`hiring`, `tender`, `regulation`, and `negative` returned `0 / 56`** | Dedicated source connectors for **tenders, jobs, and regulation** are mandatory; do not rely on generic news queries alone. |
| **First-party company newsrooms are rich and cheap** | **21 / 56 (37.5%)** of verified signals came directly from official company websites / press rooms (`edita.com.eg`, `sadafco.com`, `tanmiah.com`, `almarai.com`, `savola.com`, `armagroupeg.com`, `sakrgroup.net`, `pastaregina.com`, `deemah.com`, `nada.com.sa`) | Crawl a company's own `/news`, `/press`, `/careers`, and `sitemap.xml` directly **before** spending SearXNG quota. |
| **OEM & equipment supplier press gives early capex lead time** | Tetra Pak (`alrabie`), JBT Marel (`almarai`), and Bühler (`arabianmills` via `world-grain.com`) announced multi-million equipment contracts months ahead of commissioning | Maintain a curated watchlist of B2B **OEM/machinery supplier** press rooms per vertical. |
| **Bilingual (AR + EN) queries unlock mid-market factories** | Arabic trade press (e.g., `foodtodayeg.com`) revealed Covertina's 40,000 t/yr capacity target after its >EGP 1B acquisition before English equivalents covered it | Pair English and Arabic query templates, feeds, and **Arabic-aware quote folding** in `SIGNAL_CHECK`. |
| **Naive HTTP checks cause ~17% false rejections** | **16 / 94 (17.0%)** valid URLs failed Python stdlib `urllib` checks: **7 HTTP `403` WAF blocks** (`saudiexchange.sa`, `deemah.com`, `tetrapak.com`, `financialfilings.com`) + **9 TLS-chain/timeout errors** (`tanmiah.com`, `milafglobal.sa`, `covertina.com`, `alrabie.com`, `ncvc.gov.sa`) — all 16 confirmed real via `search_web` | Use `httpx` + `certifi`, classify `http_403` and `tls_error` separately from `http_404`, honor `meta.blocked_sites`, never bypass WAF/CAPTCHA, and route blocked URLs to search-snippet corroboration. |

---

## Two-track 24/7 collection architecture

The worker runs two complementary tracks sharing one verification gate (`SIGNAL_CHECK`) and one destination table (`analytics.fact_signal`).

### Track A — Feed-first / source-first ingestion (primary, zero SearXNG load)

Pull public structured feeds on fixed cadences and **reverse-match** discovered items back to `core.companies`. One feed fetch can emit signals for dozens of companies at once.

#### A1. Tenders (`tender`)

| Market | Priority sources | What to capture |
| --- | --- | --- |
| **SA** | Etimad public listings/announcements, MODON industrial zone contracts, Mubasher / Zawya tender disclosures | Reference number, title, sector, deadline, issuer/winner |
| **EG** | Public Procurement Portal (`etenders.gov.eg`), IDA / ministry industrial tenders, Al-Mal / Amwal Al Ghad | Tender title, authority, submission window, award news |
| **AE / KW** | Dubai / Abu Dhabi public procurement bulletins, Kuwait CAPT public tender announcements | Public tender notices and major awards |

- **Distinguish role clearly (`buyer`/`issuer` vs `winner`):**
  - *Issuer/Buyer:* active procurement need right now (highest direct match for suppliers of the tendered category).
  - *Award Winner:* large contract won → imminent upstream demand (materials, packaging, logistics, subcontractors, machinery).
- **Expiry handling:** Save the tender deadline in `expires_at` so stale tenders stop inflating timing scores once closed.

#### A2. Jobs (`hiring`)

| Source tier | Sources | Notes |
| --- | --- | --- |
| **Tier 1 (preferred)** | Company's own `/careers` pages & schema.org `JobPosting` JSON-LD | Lowest legal/blocking risk, exact domain identity, fresh posting dates |
| **Tier 2** | Public job feeds where `robots.txt` permits (Wuzzuf, Bayt, Naukrigulf, Tanqeeb, BawabatJobs) | Strict pacing via `jobs:fetch` limit; respect `meta.blocked_sites` |

- **High-intent B2B role filter (EN + AR):** Keep roles that signal growth, capex, or active vendor evaluation; drop retail/consumer/driver churn.
  - *Keep:* `procurement`, `purchasing`, `supply chain`, `production manager`, `plant manager`, `factory`, `packaging engineer`, `process engineer`, `commissioning`, `maintenance engineer`, `quality assurance`, `SFDA`, `NFSA`, `regulatory affairs`, `export manager`, `مشتريات`, `سلاسل إمداد`, `مدير مصنع`, `مدير إنتاج`, `مهندس تغليف`, `مهندس صيانة`, `ضبط جودة`, `شؤون تنظيمية`, `تصدير`.
  - *Drop:* `cashier`, `barista`, `waiter`, `delivery driver`, `sales representative (store)`, `كاشير`, `سائق`, `مندوب مبيعات تجزئة`.
- **Hiring-burst aggregation:** Collapse multiple matching openings at the same company within 30 days into one concise signal (e.g., `"Hiring 5 industrial/procurement roles in Riyadh (plant manager, packaging engineer, ...)"`) rather than spamming `fact_signal` with 20 individual rows.
- **Strict PII rule:** Strip all recruiter names, personal phone numbers, personal emails, and LinkedIn profile URLs of employees before passing text to the LLM or saving to PostgreSQL.

#### A3. News, exchanges, OEM press, trade shows & regulation

- **Exchange disclosures & financial news (`expansion`, `funding`, `listed_company`, `news`):** RSS/Atom/sitemap watchers for Tadawul (`saudiexchange.sa`), EGX (`egx.com.eg`), Argaam, Mubasher, Zawya, EnterpriseAM, Daily News Egypt, Al-Mal, Amwal Al Ghad, SPA (`spa.gov.sa`), Arab News, Food Business MEA, and Arabic trade press (e.g., `foodtodayeg.com`).
- **OEM / equipment supplier press (`expansion`):** Curated newsrooms of industrial machinery and packaging suppliers (e.g., Tetra Pak, JBT Marel, Bühler, Sidel, GEA, Krones) — high-precision early capex signals.
- **Exhibition catalogues (`trade_show`):** Seasonal crawls of exhibitor lists for Gulfood, The Saudi Food Show, Saudi Food Manufacturing, Food Africa, Plastex, Big 5, and Arab Health (1–2 runs per event cycle).
- **Regulatory bulletins (`regulation`):** SFDA (SA), NFSA & EDA (EG) public notices covering recalls, new labeling/packaging compliance, registrations, and approvals.

---

### Track B — Company-first targeted lookup (demand-driven)

Mirrors [`agents/enricher/planner.py`](../enricher/planner.py) so client demand always comes first. Uses `work.jobs` with `kind = 'signal_company'`:

| Priority | Cohort | Recheck cadence |
| :---: | --- | --- |
| **1** | Top leads (`rank <= 50`) of active/watched client tickets (`watch_until > now()`) missing a recent check | `30 days` |
| **2** | Newly promoted B2B `gold.companies` (excluding consumer noise via `CONSUMER` regex in `agents/enricher/planner.py`) | Once on promotion |
| **3** | Rotating refresh of B2B `gold.companies` (active/previously signaled companies first, quiet ones slower) | `30d` active / `90d` quiet |

**Per-company execution order:**
1. **First-party site check (no search quota):** Probe known `website` for `/news`, `/press`, `/media`, `/careers`, and `sitemap.xml` via the collector's `fetcher.py` (`robots.txt` respected, 2s per-host delay).
2. **Targeted bilingual SearXNG fallback:** Only if step 1 finds no fresh high-intent signal (or company has no newsroom), run up to **2 focused queries** (1 EN + 1 AR) paced through `work.limits` (`search`):
   - EN: `"<company_name>" (expansion OR "new factory" OR "production line" OR tender OR RFQ OR hiring OR launch OR exhibition) <country>`
   - AR: `"<company_name_ar or name>" (توسع OR "مصنع جديد" OR "خط إنتاج" OR مناقصة OR استحواذ OR توظيف OR معرض OR إطلاق) <country_ar>`

---

## Entity resolution (reverse-matching Track A items to `core.companies`)

Track A feeds mention companies by name, ticker, or website. Resolve deterministically in Python **before** spending LLM tokens:

1. **Exact domain match (highest confidence):** Normalize extracted outbound/official URL host and match against `core.companies.domain` (or `company_key = 'd:<domain>|<CC>'`).
2. **Stock ticker / exchange code map:** Lightweight lookup table for listed EGX / Tadawul issuers (e.g., `2280 -> almarai.com`, `2270 -> sadafco.com`, `JUFO -> juhayna.com`).
3. **Normalized bilingual name + country/city:** Reuse `fold_text()` and `_GENERIC_NAME_WORDS` stripping from [`agents/scorer/live_search.py`](../scorer/live_search.py). Require exact normalized name or `>= 2` distinctive non-generic, non-geo tokens **plus** matching country (or city).
4. **Ambiguity policy:** Zero-guess rule — if a feed item matches 0 companies or >=2 ambiguous companies with equal score, drop it (or park in an unmatched debug log for inspection). Never attach a signal to the wrong company.

---

## Pinning & hardening `SIGNAL_CHECK`

Today `SIGNAL_CHECK_MODEL` in [`agents/scorer/live_search.py`](../scorer/live_search.py) defaults to `None`, falling back silently to `LEADS_MODEL` / `openrouter/free` (which rotates models, drops JSON formatting unpredictably, and risks drifting precision).

### 1. Explicit model pinning & isolated rate limit

Pin explicitly in `.env` and `deploy/docker-compose.yml`:

```env
SIGNAL_CHECK_MODEL=google/gemini-2.5-flash-lite         # primary: fast, cheap, strict JSON
SIGNAL_CHECK_FALLBACK_MODEL=openai/gpt-4.1-mini         # fallback only on API error / bad JSON
SIGNAL_CHECK_MIN_CONFIDENCE=0.70
SIGNAL_CHECK_BATCH_SIZE=8
SIGNALS_TRIAL=200                                       # trial cap before approval
JUSOOR_SIGNALS_APPROVED=0                               # set to 1 after human review
```

- Always use `temperature=0`, `response_format={"type": "json_object"}`, and record `verifier_model` on every saved row in `analytics.fact_signal` so regressions are traceable.
- Isolate pacing in a dedicated `work.limits` row (`llm:signal_check`), separate from `llm:scorer` and `llm:enricher`, so background signal bursts never starve live client tickets.

### 2. Three-stage verification gate

```text
Candidate item -> [Stage 1: Python Pre-Filter] -> [Stage 2: Batched SIGNAL_CHECK LLM] -> [Stage 3: Python Post-Gate] -> analytics.fact_signal
```

- **Stage 1 — Python pre-filter (free, drops junk before LLM):**
  - Canonicalize URL (resolve redirects, strip `utm_*`, `fbclid`, `gclid`); reject non-HTTP and social-stub hosts.
  - Deduplicate against `analytics.fact_signal` (`company_key, signal_type, evidence_url`).
  - Extract `article:published_time`, `datePublished`, or `JobPosting` JSON-LD dates.
  - Enforce hard age limits before LLM: max `24 months` for `expansion`/`news`/`new_product`/`trade_show`/`funding`/`regulation`; max `60–90 days` for `hiring`/`tender` (or active `expires_at >= today`).
  - Strip personal contact strings and boilerplate nav/footer text.

- **Stage 2 — Batched pinned `SIGNAL_CHECK` LLM (5–10 candidates per call):**
  - Upgrade `SIGNAL_VERIFY_PROMPT` in [`agents/scorer/prompts.py`](../agents/scorer/prompts.py) to return per item:
    - `id`: integer matching input
    - `same_company`: boolean (strict identity match)
    - `is_event`: boolean (real timing event, not static description/about page)
    - `type`: exact `analytics.fact_signal` enum or `null`
    - `role`: `"buyer" | "winner" | "employer" | "issuer" | null`
    - `date`: `"YYYY-MM-DD" | "YYYY-MM" | null` (never guessed)
    - `evidence`: concise factual claim (`<= 300` chars)
    - `quote`: verbatim excerpt from the provided `title` or `text`
    - `confidence`: `0.0` to `1.0`

- **Stage 3 — Python post-gate (enforces truth, never trusts LLM blindly):**
  - **Arabic-aware `quoted()` check:** Upgrade [`shared/llm.py`](../../shared/llm.py)'s `quoted()` (currently lowercase whitespace normalization only) to fold Arabic alef forms (`أ إ آ -> ا`), `ة -> ه`, `ى -> ي`, diacritics/tashkeel, tatweel (`ـ`), and punctuation — preventing valid Arabic quotes from being falsely rejected while keeping hallucinated quotes strictly impossible.
  - Drop any item with `same_company != true`, `is_event != true`, invalid `type`, `confidence < SIGNAL_CHECK_MIN_CONFIDENCE`, future date (`> current_date`), or expired `expires_at`.
  - **Hardened HTTP fetcher (`httpx` + `certifi`):** Replace raw stdlib `urllib` checks with `httpx` + bundled `certifi` CA store, polite `User-Agent`, `robots.txt` check, and 2s per-host delay. Separate outcomes cleanly:
    - `ok` (`200`), `redirected` (`301/302 -> 200`)
    - `http_403` / `http_429` (WAF/rate limit — add to `meta.blocked_sites`, never bypass; allow search-snippet corroboration only)
    - `tls_error` / `timeout` (flag separately from dead links)
    - `http_404` / `http_410` (dead — reject)

### 3. Golden evaluation suite (`tests/eval_signal_check.py`)

Before changing `SIGNAL_CHECK_MODEL`, prompt text, or thresholds, run a fixed benchmark of **60+ labeled EN + AR cases**:
- Positive fixtures drawn from our verified 20-company F&B trial (including Arabic items like Covertina's `foodtodayeg.com` report, OEM announcements, and exchange disclosures).
- Adversarial false-positive traps: homonym companies sharing words, static "About Us / capacity" pages, >24-month-old news, consumer/retail hiring, non-event mentions, and hallucinated quotes.

**Release gates:**
- Precision **`>= 95%`**
- Recall **`>= 85%`**
- Valid JSON parse rate **`>= 99.5%`**
- Quote-grounding violations **`= 0`**

---

## Database schema, module layout & Docker integration

### Additive SQL for `shared/db/sql/signals.sql`

Keep all changes backward-compatible and idempotent (safe to re-run via `python -m shared.db.setup`):

```sql
-- Optional provenance & quality columns on analytics.fact_signal
ALTER TABLE analytics.fact_signal
    ADD COLUMN IF NOT EXISTS quote          TEXT,
    ADD COLUMN IF NOT EXISTS confidence     REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    ADD COLUMN IF NOT EXISTS expires_at     DATE,
    ADD COLUMN IF NOT EXISTS verifier_model TEXT,
    ADD COLUMN IF NOT EXISTS source_kind    TEXT CHECK (source_kind IS NULL OR source_kind IN (
        'feed_news', 'feed_tender', 'feed_jobs', 'feed_regulation',
        'feed_exhibition', 'company_site', 'searxng', 'manual'
    ));

-- Track A feed cursors & health (one row per feed in feeds.yaml)
CREATE TABLE IF NOT EXISTS analytics.signal_feed_state (
    feed_name             TEXT PRIMARY KEY,
    kind                  TEXT NOT NULL,
    url                   TEXT NOT NULL,
    etag                  TEXT,
    last_modified         TEXT,
    last_cursor           TEXT,
    last_run_at           TIMESTAMPTZ,
    last_ok_at            TIMESTAMPTZ,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    last_error            TEXT,
    enabled               BOOLEAN NOT NULL DEFAULT true
);

-- Shared pacing limits (add to work.limits seed)
INSERT INTO work.limits (name, every, daily_max) VALUES
    ('llm:signal_check', interval '0.5 seconds', 10000),
    ('feed:fetch',       interval '1 second',    NULL),
    ('jobs:fetch',       interval '2 seconds',   2000),
    ('tenders:fetch',    interval '2 seconds',   2000)
ON CONFLICT (name) DO NOTHING;
```

### Proposed module layout (`agents/signal_collector/`)

```text
agents/signal_collector/
  PLAN.md                # this document
  __init__.py
  service.py             # shared.service.Service ("signal_feed", "signal_company")
  planner.py             # priority queue feeder (mirrors agents/enricher/planner.py)
  feeds.yaml             # declarative registry of feeds (country, kind, url, cadence, enabled)
  matcher.py             # deterministic reverse-matching to core.companies
  verifier.py            # pinned SIGNAL_CHECK + Arabic-aware quote check + httpx/certifi
  connectors/
    rss_news.py          # RSS/Atom/sitemap watcher for news, exchanges, OEMs
    company_site.py      # /news, /press, /careers, JobPosting JSON-LD, sitemap.xml
    jobs.py              # public job feeds + B2B role filter + burst aggregation + PII strip
    tenders.py           # Etimad, etenders.gov.eg, CAPT, trade tender notices
    exhibitions.py       # seasonal trade-show exhibitor catalogues
    regulation.py        # SFDA, NFSA, EDA public bulletins
```

**Service loop (`service.py`):** Uses [`shared/service.py`](../../shared/service.py) directly:
- `handlers = {"signal_feed": handle_feed, "signal_company": handle_company}`
- `every = [(300, planner.top_up), (900, schedule_due_feeds)]`
- Respects `SIGNALS_TRIAL=200` and `JUSOOR_SIGNALS_APPROVED=1` before running beyond the initial review sample.

### Docker Compose entry (`deploy/docker-compose.yml`)

```yaml
  signal-collector:
    <<: *service
    environment:
      <<: *env
      JUSOOR_SEARXNG_URL: http://searxng:8080
      SIGNAL_CHECK_MODEL: ${SIGNAL_CHECK_MODEL:-google/gemini-2.5-flash-lite}
      SIGNAL_CHECK_FALLBACK_MODEL: ${SIGNAL_CHECK_FALLBACK_MODEL:-openai/gpt-4.1-mini}
      SIGNALS_TRIAL: ${SIGNALS_TRIAL:-200}
      JUSOOR_SIGNALS_APPROVED: ${JUSOOR_SIGNALS_APPROVED:-0}
      SIGNAL_COLLECTOR_SLOTS: ${SIGNAL_COLLECTOR_SLOTS:-4}
    command: ["agents.signal_collector.service"]
```

### Decoupling `agents/scorer/service.py`

1. Read `analytics.fact_signal` directly (fast path, already implemented in `load_signals`).
2. Default inline search **off** (`SIGNAL_LEADS=0`) once `signal-collector` is live; optionally keep `SIGNAL_LIVE_FALLBACK=1` only for unchecked top leads of brand-new tickets.
3. When `signal-collector` saves a **new high-intent signal** (`expansion`, `new_product`, `hiring`, `tender`, `trade_show`, `regulation`, `funding`) for a company that belongs to an active watched ticket (`watch_until > now()`), enqueue a priority `score` refresh job in `work.jobs` in the same transaction.

---

## Phased rollout

| Phase | Scope | Exit gate |
| --- | --- | --- |
| **Phase 0 — Pin & harden `SIGNAL_CHECK`** *(Built & verified)* | Set `SIGNAL_CHECK_MODEL` + `SIGNAL_CHECK_FALLBACK_MODEL` + `llm:signal_check` limit; add Arabic-aware `quoted()` folding; switch verifier HTTP to `httpx2` + `certifi` with SSRF guard; build `tests/eval_signal_check.py` (60+ EN/AR cases). | Precision `>= 95%`, Recall `>= 85%`, JSON parse `>= 99.5%`, `0` ungrounded quotes. |
| **Phase 1 — 24/7 news, exchanges, OEMs & company sites** *(Built & verified)* | Ship `agents/signal_collector/` (`service.py`, `planner.py`, `matcher.py`, `verifier.py`, `feeds.yaml`, `rss_news.py`, `company_site.py`); add additive SQL in `signals.sql` and `signal-collector` service in `docker-compose.yml`. | Run **200-company trial** (`SIGNALS_TRIAL=200`); human audit `>= 92%` precision; set `JUSOOR_SIGNALS_APPROVED=1`. |
| **Phase 2 — Dedicated jobs, tenders & regulation** *(Built & verified)* | Ship `jobs.py` (first-party `JobPosting` + public boards + burst aggregation + PII strip), `tenders.py` (Etimad, `etenders.gov.eg`, CAPT, trade tenders), `exhibitions.py`, and `regulation.py` (SFDA, NFSA, EDA). | Measurable share of `hiring`, `tender`, and `regulation` signals entering `analytics.fact_signal`; `0` PII leaks in weekly audit. |
| **Phase 3 — Scorer decoupling & hot-lead refresh** *(Built & verified)* | Flip `SIGNAL_LEADS=0` in `docker-compose.yml` (`SIGNAL_LIVE_FALLBACK=0`); enqueue priority-4 `score` refresh (`shared/tickets.py:refresh_leads_for_company`) on watched tickets when fresh high-intent signals land; filter expired signals in `load_signals`; ship `agents/signal_collector/report.py` with KPI/audit/dry-run `WeightCalibrator`. | Ticket scoring p95 latency drops sharply; tickets start producing verified **Hot (75+)** leads. |

---

## KPIs & non-negotiable guardrails

### Metrics tracked weekly
- **Human precision audit:** sample 20 random signals/week (right company? real event? accurate date? accessible or corroborated link?) — target **`>= 92%`**.
- **Coverage:** `%` of active B2B `gold.companies` with `>= 1` signal from the last 12 months.
- **Hot-lead rate:** `%` of client tickets with at least one lead scoring `>= 75`.
- **Source yield & cost:** verified signals per feed/day, LLM tokens & cost per verified signal, and `consecutive_failures` per row in `analytics.signal_feed_state`.

### Compliance & safety rules (same as Agents 1 & 4)
- **Honest crawling:** own User-Agent, `robots.txt` respected, `>= 2s` between requests per host, shared `work.limits` pacing across instances.
- **No bypasses:** any `403`, CAPTCHA, or login gate is logged in `meta.blocked_sites` and never bypassed or scraped around.
- **No personal data:** company channels and anonymous industrial role counts only; zero recruiter names, personal phones, or personal emails.
- **No invented evidence:** every stored signal requires a real `https?://` `evidence_url` and a grounded verbatim `quote` verified in Python (with Arabic-aware folding).
