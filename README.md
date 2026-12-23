# Jusoor (جسور)

<!-- branch scope: start -->
## This branch: agent 4, Enricher

> You are on the `Enricher` branch. Work here on **agent 4 only**: `agents/enricher/`.

**Job.** Runs independently in the background to enrich Silver and Bronze company records in the shared database from the web and public Facebook pages — only with values it can prove.

**In scope**

- Pulls Silver/Bronze jobs directly from the PostgreSQL queue (`enrich.jobs`), decoupled from the client request workflow.
- Finds official websites (SearXNG) and public Facebook pages (Scrapling `StealthyFetcher`) with forward/reverse progressive chaining.
- Fills website, domain, description, industry, company phone, email, city and address, each with its URL and snippet.
- Writes proven fields back using `COALESCE` (fill empty only), logs provenance to `analytics.company_sources`, routes disagreements to `enrich.conflicts`, and promotes records `bronze → silver → gold`.

**Out of scope**

- Choose or rank leads (agents 3 and 5).
- Sit inline in the synchronous client workflow (it upgrades the database continuously instead).
- Guess: an unclear match is returned as "ambiguous".
- Use a paid search API or bypass a block.

| Takes | Gives |
|---|---|
| Silver / Bronze records from `core.companies` (via `enrich.jobs`) or DuckDB read-only eval snapshots | Verified field updates, provenance rows, conflict logs, and promoted Gold/Silver records in `core.companies` |

**Files of this agent**

| File | What it is |
|---|---|
| [`agents/enricher/PLAN.md`](agents/enricher/PLAN.md) | architecture, implementation layout, CLI quick reference, and benchmark results |
| [`agents/enricher/`](agents/enricher) | v1 implementation (`pipeline.py`, `identity.py`, `extractor.py`, `tools/*`, `queue.py`, `worker.py`, `eval.py`, `enrich_sample.py`) |

**Shared files it uses** (other agents depend on them: agree with the team before changing one)

| File | Why |
|---|---|
| [`shared/schemas/enrichment_schemas.py`](shared/schemas/enrichment_schemas.py) | Pydantic contracts for jobs, field evidence, results, and eval reports |
| [`agents/collector/schema/collector_pg.sql`](agents/collector/schema/collector_pg.sql) | shared `core.companies` and `analytics.company_sources` schema |
| [`agents/collector/deploy/searxng/settings.yml`](agents/collector/deploy/searxng/settings.yml) | the SearXNG engines |

**Status.** Built (v1) as an independent agent. Verified with Gold hold-out `eval` (`silver` and `bronze-hard`) and random Bronze sampling.

**Check your work**

```powershell
py -m pytest tests/test_enricher.py -v
py -m agents.enricher eval --mode silver --limit 10
py -m agents.enricher eval --mode bronze-hard --limit 10
```

**Merging to `main`.** Open a pull request with your agent's changes, and leave this section out: `main` keeps the
general README.

The rest of this README describes the whole project.
<!-- branch scope: end -->

---

**Jusoor finds B2B buyers for a business in Egypt, Saudi Arabia, the UAE and Kuwait.**

A company tells Jusoor what it does: by its website, a short description, or a row in a CSV. Jusoor works out who would
buy from it, finds those companies in its own database of more than 1.27 million businesses, and returns a list of leads
with contact details, the reason each lead fits, and the link every piece of data came from.

Five agents work in a chain. Each one does one job and hands a structured result to the next.

```mermaid
flowchart LR
    subgraph DataPlane["Data plane (runs 24/7)"]
        W["Open data, directories,<br/>company websites"] --> A1["1 · Collector<br/>builds the company database"]
        A1 --> DB[("Companies<br/>gold · silver · bronze")]
        DB <-->|"enrich.jobs + COALESCE updates"| A4["4 · Enricher (independent)<br/>promotes bronze → silver → gold"]
    end
    subgraph ClientFlow["Client workflow (on-demand)"]
        C["Client: website,<br/>CSV or text"] --> A2["2 · Profiler<br/>who is the client?"]
        A2 -- CompanyProfile --> A3["3 · Identifier<br/>who could buy?"]
        DB --> A3
        A3 -- "leads" --> A5["5 · Need scorer<br/>who needs it now?"]
        A5 --> R["Ranked leads<br/>for the client"]
    end
    A3 -. "too few leads: new sites to crawl" .-> A1
```

| # | Agent | Question it answers | Status | Code |
|---|---|---|---|---|
| 1 | Collector | Which companies exist, and what do we know about them? | Built, runs 24/7 | [`agents/collector/`](agents/collector) |
| 2 | Profiler | Who is the client, what does it sell, to whom? | Built | [`agents/profiler/`](agents/profiler) |
| 3 | Identifier | Which companies could buy from the client? | Built | [`agents/identifier/`](agents/identifier) |
| 4 | Enricher | Independent 24/7 agent: fill gaps in Silver/Bronze records with proof | Built (v1) | [`agents/enricher/`](agents/enricher) · [plan](agents/enricher/PLAN.md) |
| 5 | Need scorer | Which leads need the client's offering now, and why? | Designed | [spec](agents/scorer/PLAN.md) |

Agents 1, 2 and 3 already run together as one workflow: [`workflow/run_workflow.py`](workflow/run_workflow.py).

---

## The idea

Small and mid-sized suppliers in the region sell mostly through personal networks. Finding new business customers
means guessing who might buy, then searching by hand for phone numbers and emails. Jusoor turns that into one step:
describe your business, get a list of companies to contact, each with the evidence behind it.

The data is the hard part, so Jusoor builds and maintains its own database instead of renting one. Every company is
graded by how complete it is, every record links back to its source, and every client run can make the database
better for the next client.

**Data levels**

| Level | Rule | Use |
|---|---|---|
| Gold | contact (phone or email) + industry + description | ready to contact |
| Silver | contact + industry | contactable, needs a description |
| Bronze | anything else that passed cleaning | needs enrichment first |

A company only moves up: when a later source adds the missing fields, it is promoted.

---

## The five agents

### 1. Collector: builds the company database

**Role.** Collects company data from open datasets, business directories and company websites, cleans it into one
schema, merges the same company across sources, and grades it gold, silver or bronze. It feeds agent 3.

**How it works**
- **Bulk sources:** open datasets and APIs (Overture Maps, Foursquare open places, OpenStreetMap, GLEIF, Wikidata) and
  business directories.
- **Discovery:** searches the web through a self-hosted SearXNG with a dictionary of about 22,000 trade keywords in
  Arabic and English ("مصنع بوليمر", "timber trader"...), across 30 categories and every main city of the four countries.
  When the keywords run out it widens the search and re-runs older queries, so it never stops.
- **Crawling:** a pool of workers that grows and shrinks with free memory reads each company's own website and pulls the
  structured data (schema.org, contact pages): name, phone, email, address, industry, description.
- **Cleaning:** phones to E.164, websites to domains, personal emails dropped, HTML cleaned; country from the local domain,
  the page, then the phone code (companies outside the four countries are dropped); industry from the page or from the
  search category when the site confirms it.
- **Honest crawling, enforced in code:** its own User-Agent, robots.txt respected, at least 2 seconds between requests to
  one site. A site that blocks it, or shows a CAPTCHA, is recorded in `meta.blocked_sites` and never bypassed.
- **Operator:** an LLM agent (Devin) reads every run report and repairs or sets up directory sources; a person approves
  any new source before it runs in full.
- **Storage:** PostgreSQL (`core.companies`, views `gold/silver/bronze.companies`, `analytics.company_sources` with the
  source URL of every record).

**Output.** About 1.27 million companies today (6,911 gold, 452,340 silver, 816,460 bronze), growing every hour.

More: [`agents/collector/README.md`](agents/collector/README.md), [`agents/collector/AGENTS.md`](agents/collector/AGENTS.md).

### 2. Profiler: understands the client

**Role.** Turns whatever the client gives (website, description, products) into a structured `CompanyProfile` that the
other agents can search with.

**How it works**
- Crawls up to 12 pages of the client's website with [Scrapling](https://github.com/D4Vinci/Scrapling), respecting
  robots.txt, refusing private addresses.
- Sends the pages and the client's own text to an LLM (OpenRouter) that fills the profile; the output is validated
  against a Pydantic schema.
- If a required field is still missing (name, domain, business model, offerings, geography), it asks the client and
  extracts again with the answers.
- Without an LLM key, the workflow uses an offline profiler: the collector's keyword dictionary finds the category and
  offerings, rules find the business model and countries, and a category map gives the likely buyers.

**Output.** `CompanyProfile`: `company_name`, `country`, `primary_domain`, `business_model` (manufacturer, distributor,
service_provider, software, contractor, trader, other), `offerings` with evidence, `stated_customers`,
`target_buyer_segments`, `geography_served`, `size_signals`, `confidence`, `gaps`.

### 3. Identifier: finds companies that could buy

**Role.** Matches the profile against the company database and returns a short list of leads across all three levels,
with the reason for each and the fields agent 4 must fill.

**How it works**
- Expands the profile into 5 to 8 downstream buyer industries and English + Arabic keywords (LLM, or the profile's own
  segments offline). A glass maker, for example, sells to mirror shops, food and beverage, automotive, furniture and
  construction.
- Searches gold, silver and bronze, ranking by keyword hits, home country first, then the target countries, then contact
  completeness.
- Scores each candidate for product fit and location; with an LLM it also gives competitors and consumer shops a fit of 0.
- Fills a 50% gold / 25% silver / 25% bronze quota, borrowing from other levels when one runs short.

**Output.** `LeadMatchResponse`: leads with company data, `source_urls`, `explanation`, and `fields_for_agent3` (the
missing fields for enrichment).

**Planned: hybrid retrieval.** The keyword search (`LIKE`) is to become two searches merged with Reciprocal Rank
Fusion. The first is Postgres full-text search, with English and Arabic stemming and weighted by industry, then name,
then description. The second is an embedding search with an open multilingual model in pgvector, so that Arabic and
English terms with the same meaning match. Filtering and ranking stay as they are. Plan, order of work and how each step
is measured: [`agents/identifier/PLAN.md`](agents/identifier/PLAN.md#enhancement-hybrid-retrieval-full-text-search--embeddings).

### 4. Enricher: fills the gaps, with proof (designed)

**Role.** For each lead missing data, searches the web and returns every field it can prove: website, description,
industry, company phone and email, address, plus products and size when public.

**How it works**
- Finds the official website first, searching through the project's self-hosted **SearXNG** (no paid search API;
  several engines per query, JSON results; the same SearXNG the collector uses), with English and Arabic queries and
  the phone number as the strongest key. Queries are paced and cached so the engines do not suspend it.
- Accepts a result as the same company only when two of name, city, phone, domain and industry agree; otherwise marks
  it "ambiguous" instead of guessing.
- Extracts fields with an LLM that may only use the fetched text; every value carries its URL and snippet.
- Works within a time budget and returns unfinished leads as `partial`.
- Writes proven fields back to the database, so bronze becomes silver and silver becomes gold for the next client.

Spec: [`agents/enricher/PLAN.md`](agents/enricher/PLAN.md)

### 5. Need scorer: who needs it now (designed)

**Role.** Agent 3 answers "could this company buy?". Agent 5 answers "does it need it, and is now a good time?", and
ranks the final list.

**How it works**
- Translates the client's offerings into what a company that needs them looks like (a packaging maker looks for companies
  that fill liquids into bottles).
- Looks for evidence: product fit, growth (new factory, new line), new products, hiring, tenders, trade-show presence,
  regulation, size; and negative signs (makes it in-house, competitor, inactive).
- Gives a `need_score` from 0 to 100 with a readable breakdown, a "why now" line, a suggested pitch, and a link for
  every reason. Bands: hot (75+), warm (50 to 74), later.
- Learns from what the client reports back (contacted, meeting, deal, not interested) and re-weights the signals.

Spec: [`agents/scorer/PLAN.md`](agents/scorer/PLAN.md)

---

## The workflow today (agents 1 → 2 → 3)

[`workflow/run_workflow.py`](workflow/run_workflow.py) takes a client and runs it through the built agents:

1. **Profiler** reads the client's website, a CSV row, or a text description and builds the `CompanyProfile`.
2. **Identifier** matches it against the collector's live PostgreSQL database (the team's matcher, unchanged, through a
   small Postgres adapter).
3. **Collector** feedback: if a client gets fewer leads than requested, the workflow searches for more company sites in
   the buyer categories and queues them for the running collector.

It writes `workflow/output/<client>/profile.json`, `leads.json` and `summary.md` (ignored by git: company data).

| Sample client | Input | Profile found | Leads (gold / silver / bronze) |
|---|---|---|---|
| Elsewedy Electric | live website | Electrical Equipment, manufacturer, Egypt | 10 / 7 / 3 |
| Delta Pallets & Timber | [CSV](workflow/samples/clients.csv) | Wood & Timber, manufacturer, Egypt | 7 / 8 / 5 |
| Najd Food Packaging | [CSV](workflow/samples/clients.csv) | Plastics & Packaging, manufacturer, Saudi Arabia | 8 / 8 / 4 |
| Kuwaiti industrial detergents | [text](workflow/samples/client_description.txt) | Chemicals, manufacturer, Kuwait | 6 / 8 / 6 |

These runs used the offline profiler (no LLM key at the time). With `OPENROUTER_API_KEY` set, the workflow switches to
the LLM profiler and LLM lead scoring.

---

## Repository layout

One folder per agent. Agents do not import each other's internals: they exchange the schemas in `shared/schemas/`.

```
Jusoor/
├── agents/
│   ├── collector/            1 · its own project (package `harness`), runs 24/7
│   │   ├── harness/collector/    discovery, workers, extraction, cleaning, pipeline
│   │   ├── harness/collectors/   one file per bulk source or API (Overture, OSM, Yello ...)
│   │   ├── agents/               written rules for the LLM operator (not code)
│   │   ├── deploy/               docker-compose: PostgreSQL + SearXNG
│   │   └── schema/ scripts/ docs/ tests/
│   ├── profiler/             2 · scraper, LLM extractor, offline extractor, PLAN.md
│   ├── identifier/           3 · matcher, prompts, samples, PLAN.md
│   ├── enricher/             4 · PLAN.md (designed)
│   └── scorer/               5 · PLAN.md (designed)
├── shared/
│   ├── schemas/              the contracts: CompanyProfile, LeadMatchResponse ...
│   ├── db/                   lead repositories: collector Postgres, DuckDB, SQLite
│   └── config.py             settings from .env
├── workflow/                 agents 1 → 2 → 3 in one run
│   ├── run_workflow.py       the order of the steps
│   ├── inputs.py             website / text / CSV
│   ├── feedback.py           too few leads: new sites for the collector
│   ├── report.py             summary.md
│   └── samples/
├── api/                      FastAPI: main.py, routes.py
├── tests/                    the agents together
├── .env.example
└── requirements.txt
```

**Where did my file go?**

| Before | Now |
|---|---|
| `jusoor_harness/` | `agents/collector/` |
| `src/agents/profiler/` | `agents/profiler/` |
| `src/agents/leads/` | `agents/identifier/` |
| `src/core/prompts/system_prompt.py`, `src/core/enums/KeywordsEnums.py` | `agents/profiler/prompts.py`, `agents/profiler/keywords.py` |
| `src/db/`, `src/schemas/`, `src/core/config.py`, `src/core/utils.py` | `shared/` |
| `src/api/routes.py`, `src/main.py` | `api/` |
| `jusoor_harness/docs/lead_agent/AGENT<n>_*.md` | `agents/<agent>/PLAN.md` |

---

## Getting started

**Requirements:** Python 3.13+, Docker (for the collector's PostgreSQL and SearXNG), an
[OpenRouter](https://openrouter.ai/keys) key for the LLM features (optional for the workflow).

```bash
git clone https://github.com/yousef-A-hannora/Jusoor.git
cd Jusoor
python -m venv .venv
.venv\Scripts\activate            # Linux / macOS: source .venv/bin/activate
pip install -r requirements.txt
pip install -r agents/collector/requirements.txt
cp .env.example .env              # fill in your own values; never commit .env
```

**Collector database** (agent 1):

```bash
cd agents/collector
cp deploy/.env.example deploy/.env      # set POSTGRES_PASSWORD and SEARXNG_SECRET
docker compose -f deploy/docker-compose.yml --env-file deploy/.env up -d
python -m harness.collector init        # create the schema
python -m harness.collector run --minutes 60
```

**Workflow** (agents 1 → 2 → 3), from the repository root with `JUSOOR_PG_DSN` set:

```bash
python -m workflow.run_workflow --website https://example.com
python -m workflow.run_workflow --csv workflow/samples/clients.csv
python -m workflow.run_workflow --text workflow/samples/client_description.txt --leads 1000
```

**API** (agents 2 and 3):

```bash
uvicorn api.main:app --reload --port 8000     # docs at http://localhost:8000/docs
```

| Method and path | Purpose |
|---|---|
| `GET /health/live` | liveness check |
| `POST /input/{user_id}` | profile a company (website, description, domain, products) |
| `GET /leads/stats` | companies per level |
| `POST /leads/match` | leads for a `CompanyProfile` (`total_leads`, `use_llm`) |

Environment variables: `OPENROUTER_API_KEY`, `PROFILE_MODEL`, `LEADS_MODEL`, `LEADS_DB_PATH`,
`SCRAPLING_INTERNAL_REQUESTS` (0 or 1), `JUSOOR_PG_DSN`. `LEADS_DB_PATH` is a `.duckdb` file, or the collector's
Postgres (`postgresql://...`) to give the API the same live data as the workflow. Keys live only in `.env`, which git ignores.

---

## Checks

```bash
# agents 1 + 2 + 3 together: profiler, identifier on the collector schema, collector feedback, workflow files
# (needs an EMPTY test database: it is wiped and rebuilt)
JUSOOR_TEST_PG_DSN=postgresql://jusoor:<password>@127.0.0.1:5434/jusoor_test python -m tests.test_workflow
# also the live collector database (read only) and a real website
python -m tests.test_workflow --live

# agent 1 alone, from agents/collector/
python -m tests.test_collector   # also: test_pipeline, test_dynamic_source, test_ingest, test_agent
```

No LLM is used in the checks, so the results are repeatable.

---

## Data rules

- Company data only: no names, personal phones or personal emails of employees or owners.
- Every record keeps the URL it came from.
- robots.txt respected, our own User-Agent, at least 2 seconds between requests to one site.
- No bypassing blocks, CAPTCHAs, logins or paywalls: a blocked site is recorded and left alone.
- A person approves every new data source before it runs in full.
