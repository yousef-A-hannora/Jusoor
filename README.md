# Jusoor (جسور)

**Jusoor finds B2B buyers for a business in Egypt, Saudi Arabia, the UAE and Kuwait.**

A company tells Jusoor what it does: by its website, a short description, or a row in a CSV. Jusoor works out who would
buy from it, finds those companies in its own database of more than 1.5 million businesses, and returns a list of leads
with contact details, the reason each lead fits, and the link every piece of data came from.

The system has two sides that meet in one PostgreSQL database:

- **The background side** works 24/7 and knows nothing about clients. The collector finds companies, the enricher
  completes the ones with missing data until they are gold, and the embedder prepares every gold company for search.
- **The client side** answers a client's ticket. The profiler, the identifier and the need scorer pass it to each other
  through a message queue, and use only gold companies, so the client never waits for missing data to be collected.

```mermaid
flowchart TB
    subgraph BG["Background, 24/7"]
        direction LR
        W["Open data, directories,<br/>company websites"] --> A1["1 · Collector"]
        A1 --> P["Pipeline<br/>clean, merge, grade"]
        A4["4 · Enricher × N<br/>completes silver and bronze"] -- "proven fields" --> P
        E["Embedder<br/>gold companies"]
    end
    subgraph PG["PostgreSQL"]
        direction LR
        DB[("Companies<br/>gold · silver · bronze")]
        Q[["Message queue<br/>work.jobs"]]
        T[("Users, profiles,<br/>tickets, leads")]
    end
    subgraph CL["Client's ticket"]
        direction LR
        API["API"] -- profile --> A2["2 · Profiler"]
        A2 -- match --> A3["3 · Identifier<br/>gold only"]
        A3 -- "score, one per lead" --> A5["5 · Need scorer × N"]
    end
    P --> DB
    DB -- "incomplete companies" --> A4
    P -- "embed: became gold" --> E
    DB -- gold --> A3
    A5 --> T
    T --> API
    CL <-. "every arrow between agents is a job here" .-> Q
```

| # | Agent | Question it answers | Runs as | Status | Code |
|---|---|---|---|---|---|
| 1 | Collector | Which companies exist, and what do we know about them? | `collector`, 24/7 | Built | [`agents/collector/`](agents/collector) |
| 4 | Enricher | What is missing about a company, and can we prove it from the web? | `enricher` × N, 24/7 | Built; starts as a trial a person approves | [`agents/enricher/`](agents/enricher) |
| 2 | Profiler | Who is the client, what does it sell, to whom? | `ticket-worker` | Built | [`agents/profiler/`](agents/profiler) |
| 3 | Identifier | Which gold companies could buy from the client? | `ticket-worker` | Built | [`agents/identifier/`](agents/identifier) |
| 5 | Need scorer | Which leads need the client's offering, and why? | `scorer` × N | Built; needs buying signals for the timing part | [`agents/scorer/`](agents/scorer) |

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
| Gold | contact (phone or email) + industry + description | the leads of every client |
| Silver | contact + industry | the enricher looks for a description |
| Bronze | anything else that passed cleaning | the enricher looks for what is missing |

A company only moves up: when a later source or the enricher adds the missing fields, it is promoted. Clients get gold
companies only.

---

## How a ticket works

1. The client opens a ticket (`POST /tickets`) and gets its ID at once. The API only saves it and puts a job in the queue.
2. The **profiler** builds the client's profile. If something is unclear the ticket becomes `needs_input` with questions,
   and goes on after `POST /tickets/{id}/answers`.
3. The **identifier** saves a search plan and the 20 best gold companies that fit, never one this client got before (in any
   search), and puts one `score` job per lead at once.
4. Any number of **scorers** take these jobs. Each lead goes to the client's open page the moment it is scored, over the
   WebSocket `/tickets/{id}/live` ([`api/live.py`](api/live.py)).
5. When all of them are scored the ticket is `done`. `POST /tickets/{id}/more` gives the next 20.

Nothing is scored before a client asks for it. The quota counts leads ([`shared/plans.py`](shared/plans.py)): a new client has 200, once
(`free_leads`, a setting of the admin dashboard).

Ticket states: `queued` → `profiling` → (`needs_input`) → `matching` → `scoring` → `done`, or `failed` / `cancelled`.

## How the agents talk

The message queue is one table, `work.jobs`, in the same PostgreSQL ([`shared/mq.py`](shared/mq.py)). A message holds a
kind and an ID, never the data. There is no broker to run, and an agent saves its result and sends the next message in one
transaction, so one cannot happen without the other.

| Job | Put by | Done by | Result |
|---|---|---|---|
| `profile` | API | ticket-worker | profile, then `match`; or questions |
| `match` | profiler | ticket-worker | leads, then one `score` each |
| `score` | identifier | scorer × N | need score and reasons |
| `enrich` | enricher's planner | enricher × N | a record for the pipeline |
| `embed` | pipeline, when a company is gold | embedder | vector |

- **Many instances:** `FOR UPDATE SKIP LOCKED` gives each instance a different job. Start more to go faster.
- **A worker that dies** loses its job after 10 minutes and another one takes it. After 3 attempts the job is `failed`; one
  failed lead never keeps a ticket open.
- **Shared pace:** `work.limits` holds one speed limit (and a daily cap) per outside service for all instances together.

## The schema

| Schema | Holds | Created by |
|---|---|---|
| `core`, `analytics`, `staging`, `crawl`, `meta` | companies and their sources, crawling | [`agents/collector/schema/collector_pg.sql`](agents/collector/schema/collector_pg.sql) |
| `core.enrichments`, `core.enrichment_state` | every value the enricher found with its page and quote; what was tried and when to try again | same file |
| `work` | `jobs` (the queue), `limits` (shared pace) | same file |
| `app` | `users`, `sessions`, `profiles`, `tickets`, `ticket_leads`, `lead_feedback` | [`shared/db/sql/app.sql`](shared/db/sql/app.sql) |
| `core.company_embeddings` | one vector per gold company (needs pgvector) | [`shared/db/sql/embeddings.sql`](shared/db/sql/embeddings.sql) |

Only the collector's pipeline writes to `core.companies`. `python -m shared.db.setup` creates everything and is safe to repeat.
Design and reasons (Arabic): [`docs/system-design-v2-ar.html`](docs/system-design-v2-ar.html).

---

## The five agents

### 1. Collector: builds the company database

**Role.** Collects company data from open datasets, business directories and company websites, cleans it into one
schema, merges the same company across sources, and grades it gold, silver or bronze.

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

**Output.** About 1.28 million companies (7,512 gold, 452,383 silver, 817,083 bronze on 2026-12-21), growing every hour.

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

**Role.** Matches the profile against the gold companies and returns the ones that could buy, with the reason for each.

**How it works**
- Expands the profile into 5 to 8 downstream buyer industries and English + Arabic keywords (LLM, or the profile's own
  segments offline). A glass maker, for example, sells to mirror shops, food and beverage, automotive, furniture and
  construction.
- **Searches by meaning.** Each buyer type ("hotels", "مصانع أغذية") becomes a vector, and pgvector finds the nearest gold
  companies in the client's countries. Arabic and English meet in the same space. Code: [`search.py`](agents/identifier/search.py).
- Takes one company per buyer type in turn, so every type is represented, and drops those below a lowest similarity: a
  client can get fewer leads than asked for.
- When the embedding API does not answer it falls back to matching by words ([`matcher.py`](agents/identifier/matcher.py)).
  Leads added to a ticket later still use the words.
- In a ticket the LLM writes the search plan only; the need scorer judges the leads.

**Output.** The ticket's leads, each with the buyer type it fits and `fit_score` (the similarity, 0.3 to about 0.6).

**The embedding model** was chosen on our own data: 20 buyer queries (10 English, 10 Arabic) over 7,713 gold companies,
the first 10 results of each judged by Claude without seeing the model (524 judgments, [`benchmark/`](agents/embedder/benchmark)).

| Model | Right in the first 10 | English | Arabic | nDCG@10 | Vector size |
|---|---|---|---|---|---|
| **EmbeddingGemma 300M** (used) | **82%** | 73% | 90% | 0.85 | 768 |
| multilingual-e5-large | 74% | 67% | 81% | 0.81 | 1024 |
| BGE-M3 | 70% | 58% | 81% | 0.77 | 1024 |
| plain word matching | 48% | 35% | 61% | 0.56 | |

The judgments were not checked by a person, and 20 queries are few: the lead of EmbeddingGemma is clear, the order of the other two is not. All
models fail on "food factories that need packaging" (they return packaging makers), so the search uses short buyer types.
Repeat it with `python -m agents.embedder.compare_models` (needs `numpy`). Another model needs its own `MIN_SIMILARITY` in
[`model.py`](agents/embedder/model.py) and its vector size in `embeddings.sql`.

### 4. Enricher: turns incomplete companies into gold

**Role.** Works 24/7 on the database, beside the collector, and not in a client's request. It completes companies until
they are gold, with proof for every value.

**How it works**
- **Order of work** ([`backlog.py`](agents/enricher/backlog.py)): first the industries and countries of clients who got
  fewer leads than they asked for; then bronze companies that only miss an industry; then silver and bronze B2B companies
  with a website. Restaurants, shops and clinics are left for later.
- **Reads the company's own website** (home, contact, team) with the collector's code: robots.txt, one shared pace per
  site, and a blocked site is left alone.
- **Checks it is the right company:** the page must show its name, phone or city, or the result is `ambiguous` and
  nothing is saved.
- **Proof:** structured data first; an LLM only for a missing industry or description, and its answer is refused when the
  quote it gives is not in the page. Every value is kept with its page and quote in `core.enrichments`.
- **One writer:** the record goes to the collector's pipeline with the company's ID, so a company that gets a website stays
  the same company. A website that already belongs to another company is kept as a conflict for a person.
- **Starts as a trial:** 200 companies, whose records wait in `staging.records`. After a person checks them and sets
  `JUSOOR_ENRICHER_APPROVED=1` it goes on with all.

**The engine** ([`adaptive.py`](agents/enricher/adaptive.py), joined to the service by [`engine.py`](agents/enricher/engine.py))
chooses one step at a time: search the web, open a page, or let the LLM read the evidence, and looks again at what is still
missing after each step. A page counts only when it proves it is about this company. Its reader of Facebook pages is off,
because it does not look at robots.txt. Benchmark on 20 gold companies with hidden fields: 42 of 57 fields filled, 30 the
same as the hidden value ([details](agents/enricher/README.md#adaptive-benchmark-results)).

Spec: [`agents/enricher/PLAN.md`](agents/enricher/PLAN.md)

### Checker: only good data becomes searchable

A company is gold when its fields are filled; that does not mean they are right. Before a gold company gets a vector,
[`agents/checker/`](agents/checker) reads it:

- **Fixed rules** find a phone that cannot exist, a template email, a page title instead of a name ("Home"), a city of another
  country, a description of another branch, an industry that contradicts the name.
- **An LLM** decides about what needs judgement. It may only use what the record says, and code checks every cure.
- A field that cannot be cured is cleared and the company becomes silver, without a vector. Old values stay in
  `core.quality_changes`. `python -m agents.checker.run --dry-run --report out.csv` shows what would change.

First run: 34,764 gold companies, 308 cured, 1,233 made silver.

### 5. Need scorer: who needs it now

**Role.** Agent 3 answers "could this company buy?". Agent 5 answers "does it need it?", and ranks the list.

**How it works**
- One job is one lead, so more instances finish a ticket sooner. Without the LLM, 3,126 leads took 41 seconds.
- `need_score` from 0 to 100 is the sum of product fit (35), timing (30), size (15), ways to contact (10) and how much is
  known (10), minus up to 40 for a competitor, a closed company or a consumer shop. Bands: hot (75+), warm (50 to 74), later.
- **Every point is explained:** Python computes the score, never the LLM. Each lead keeps its breakdown, a "why now" line,
  what to lead with, the risks and what would raise its score. A reason without a source link is dropped.
- Leads come 20 at a time (`lead_batch`, a setting of the admin dashboard), when a client asks, and every one is scored.
- The LLM reads every lead, two calls each (`SCORER_LLM_LEADS=0`: rules only).
- Client feedback (`POST /leads/{id}/feedback`) is kept with the breakdown in `analytics.scorer_outcomes`;
  [`feedback.py`](agents/scorer/feedback.py) can fit new weights from it.

**Limit today:** nothing fills the buying signals (`analytics.fact_signal`) yet, so timing is 0 for every company and a lead
cannot get more than 70: no lead is hot. The search for signals is ready ([`live_search.py`](agents/scorer/live_search.py))
but only the command line uses it.

Spec: [`agents/scorer/PLAN.md`](agents/scorer/PLAN.md)

---

## One client from the command line

[`workflow/run_workflow.py`](workflow/run_workflow.py) runs agents 2, 3 and 5 once, without
tickets or users. Useful to try a client or a change in the matcher:

1. **Profiler** reads the client's website, a CSV row, or a text description and builds the `CompanyProfile`.
2. **Identifier** matches it against the collector's live PostgreSQL database (gold companies, through a small
   Postgres adapter).
3. **Collector** feedback: if a client gets fewer leads than requested, the workflow searches for more company sites in
   the buyer categories and queues them for the running collector.

It writes `workflow/output/<client>/profile.json`, `leads.json`, `scored_leads.json`, a scored report and `summary.md` (ignored by git: company data).

| Sample client | Input | Profile found | Gold companies that fit (at most 1,000 asked) |
|---|---|---|---|
| Elsewedy Electric | live website | Electrical Equipment, manufacturer, Egypt | 897 |
| Delta Pallets & Timber | [CSV](workflow/samples/clients.csv) | Wood & Timber, manufacturer, Egypt | 290 |
| Najd Food Packaging | [CSV](workflow/samples/clients.csv) | Plastics & Packaging, manufacturer, Saudi Arabia | 175 |
| Kuwaiti industrial detergents | [text](workflow/samples/client_description.txt) | Chemicals, manufacturer, Kuwait | 495 |

Measured on 2026-12-21, before competitors are left out. These runs used the offline profiler and keyword matching (no LLM). With `OPENROUTER_API_KEY` set, the workflow switches to
the LLM profiler and LLM lead scoring.

---

## Leads in the client's own CRM

**Any CRM:** the button **Download CSV** on the page Final candidates gives the leads with a score of at least 30
([`integrations/csv_file.py`](integrations/csv_file.py)). Odoo's import recognises all its columns by itself.

### Odoo, connected

A client connects their Odoo once on the page **Odoo** of the website, with its address and an API key. Odoo 18 and before also
need the login; the database name is found, and asked for only when a server has several. Nothing is installed in Odoo. Code: [`integrations/odoo/`](integrations/odoo), service `python -m integrations.odoo.service`.

- **Sent:** each scored lead becomes an opportunity in the pipeline of the user whose key it is: company, phone, email, website,
  address, stars from the band, the tag "Jusoor", and notes with the score, the reasons and their sources.
- **Which ones:** one lead, or all of a ticket with a score of at least 30 (competitors and other kinds of company are below it),
  or every new lead by itself from a score the client chooses.
- **Never twice:** a lead is looked up by its reference before it is created, and a company found by two tickets is sent once.
- **Back to Jusoor:** won and lost are read every 15 minutes and kept as feedback for the scorer.
- **Safe:** the key is encrypted with `CRM_SECRET_KEY`; the address must be public https; redirects are refused; Odoo's paid lead
  enrichment is switched off for these leads, so they cost the client no credits.

Tested on real Odoo 18 and 19 servers with an ordinary salesperson's rights ([`tests/live_odoo.py`](tests/live_odoo.py)). Odoo 19 uses
its JSON-2 API; older versions JSON-RPC. Odoo Online opens its API only on some plans: check the client's plan first.

---

## Repository layout

One folder per agent. The agents exchange the schemas in `shared/schemas/` and the jobs in the queue. The enricher also
uses the collector's page reading and cleaning code, so both follow the same rules.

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
│   ├── identifier/           3 · search (meaning), matcher (words), prompts, PLAN.md
│   ├── enricher/             4 · service, planner, enricher, search (one function to fill in), PLAN.md
│   ├── embedder/             service: a vector per gold company; comparison of the models
│   └── scorer/               5 · service, agent, rules (rubric, xai_engine), PLAN.md
├── shared/
│   ├── schemas/              the contracts: CompanyProfile, LeadMatchResponse ...
│   ├── db/                   setup.py and sql/ (schema); lead repositories: Postgres, DuckDB, SQLite
│   ├── mq.py                 the message queue
│   ├── service.py            the loop every service runs
│   ├── tickets.py            tickets, leads, feedback
│   ├── llm.py                one JSON answer from the LLM
│   └── config.py             settings from .env
├── workflow/
│   ├── ticket_worker.py      service: profiler, identifier
│   ├── run_workflow.py       one client from the command line
│   ├── inputs.py             website / text / CSV
│   ├── feedback.py           too few leads: new sites for the collector
│   ├── report.py             summary.md
│   └── samples/
├── integrations/odoo/        leads to the client's Odoo, won and lost back
├── api/                      FastAPI: main.py, tickets.py, auth.py, routes.py
├── web/                      the website: plain HTML pages, one style.css, one app.js
├── run_local.py              website, API, ticket worker, scorer and embedder in one process
├── docker-compose.yml        the full project in one command
├── deploy/                   Dockerfile of the services; docker-compose for a server
├── tests/                    the agents and services together
├── .env.example
└── requirements.txt
```

---

## Getting started

### The full project, in one command

You need only [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Compose 2.24 or newer) and Git.

1. Get the code:

   ```bash
   git clone https://github.com/yousef-A-hannora/Jusoor.git
   cd Jusoor
   ```

2. Make your settings file and set `OPENROUTER_API_KEY` and `EMBED_API_KEY` in it. On SovereignEG one key does both:

   ```bash
   cp .env.example .env
   ```

3. Put the database file, shared inside the team, in the folder `data/` with the name `jusoor.dump`. It holds company contacts:
   never commit it. Without it everything starts, with an empty database.

4. Start ([`docker-compose.yml`](docker-compose.yml)). The first time builds the images and loads the database:

   ```bash
   docker compose up -d --build
   ```

5. Open http://localhost:8000 and create an account. The API docs are at http://localhost:8000/docs.

This runs the client's side: `postgres`, `web`, `ticket-worker` (profiler and identifier), `scorer`, `embedder` (with the checker)
and `odoo`.

**Optional Langfuse tracing.** Add `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and (if needed) `LANGFUSE_BASE_URL` to `.env`.
The wrapped OpenAI clients trace model calls from the API and worker services, including model, token usage, latency, errors,
prompts, and completions. Traces from a ticket's profile, match, and scoring steps share a Langfuse session based on its ticket ID;
enrichment and embedding jobs share a company-scoped session. Because prompts can contain customer or company data, configure this
only when your Langfuse project is approved to store that content. Set `LANGFUSE_TRACING_ENABLED=0` to disable tracing while retaining the credentials.
Restart the services after changing `.env`.

**The part that works 24/7** (`collector`, `enricher` and their web search) reads other people's websites and uses the LLM, so it
starts only when you ask for it. Let one computer of the team do this, not all:

```bash
docker compose --profile collect up -d --build
```

| Task | Command |
|---|---|
| What is running | `docker compose ps` |
| See what a service is doing | `docker compose logs -f ticket-worker scorer` |
| Use your edits in the Python code | `docker compose restart web ticket-worker scorer` (pages in `web/` need only a refresh) |
| Finish tickets sooner | `docker compose up -d --scale scorer=3` |
| Check the data | `docker compose exec postgres psql -U jusoor -d jusoor -c "select data_level, count(*) from core.companies group by 1"` |
| Stop only the 24/7 part | `docker compose stop collector enricher searxng` |
| Stop everything, keeping the data | `docker compose --profile collect down` |
| **Delete the local database** and load the file again | `docker compose --profile collect down -v`, then start again |

- **The database is empty, or has only 7,713 companies?** The file is loaded only when the database is new. Use the last row.
- **Odoo:** make `CRM_SECRET_KEY` once with `docker compose run --rm --no-deps web integrations.odoo.secret`, put it in `.env`, and start
  again.
- **A port is taken?** Set `DEV_WEB_PORT` (8000) or `DEV_PG_PORT` (5436) in `.env`.
- **Database address** for other tools: `postgresql://jusoor:jusoor@127.0.0.1:5436/jusoor`, only from your computer.
- **Without `EMBED_API_KEY`** the identifier matches by words, not by meaning.

To share a newer copy of the data (without users and tickets):

```bash
docker compose exec postgres sh -c "pg_dump -U jusoor -d jusoor -Fc -N app -N work --no-owner -f /tmp/jusoor.dump"
docker compose cp postgres:/tmp/jusoor.dump data/jusoor.dump
```

### Without Docker for the code, and the other services

Python 3.13+, Docker for PostgreSQL and SearXNG.

```bash
python -m venv .venv
.venv\Scripts\activate            # Linux / macOS: source .venv/bin/activate
pip install -r requirements.txt
pip install -r agents/collector/requirements.txt
docker compose up -d postgres     # and JUSOOR_PG_DSN=postgresql://jusoor:jusoor@127.0.0.1:5436/jusoor in .env
python -m shared.db.setup
python run_local.py               # http://localhost:8000
```

**On a server** (all services, own passwords; 4 GB of RAM or more):

```bash
cp deploy/.env.example deploy/.env      # set POSTGRES_PASSWORD, SEARXNG_SECRET, OPENROUTER_API_KEY
docker compose -f deploy/docker-compose.yml build
docker compose -f deploy/docker-compose.yml up -d
docker compose -f deploy/docker-compose.yml up -d --scale scorer=3 --scale enricher=2   # more instances
```

To keep a database made with `agents/collector/deploy`: stop that stack and its collector, make a backup, then set
`PG_VOLUME` in `deploy/.env` to its volume.

Do not start the enricher while a collector from an older copy of this repository writes to the same database: its
pipeline does not know the enricher's records and would add the companies a second time.

**One service at a time**, from the repository root with `JUSOOR_PG_DSN` set:

```bash
python -m shared.db.setup               # create or update the schema
python -m workflow.ticket_worker
python -m agents.scorer.service         # as many as needed
python -m agents.enricher.service
python -m agents.embedder.service
python -m integrations.odoo.service     # needs CRM_SECRET_KEY
```

**Collector database only** (agent 1):

```bash
cd agents/collector
cp deploy/.env.example deploy/.env      # set POSTGRES_PASSWORD and SEARXNG_SECRET
docker compose -f deploy/docker-compose.yml --env-file deploy/.env up -d
python -m harness.collector init        # create the schema
python -m harness.collector run --minutes 60
```

**One client from the command line**, from the repository root with `JUSOOR_PG_DSN` set:

```bash
python -m workflow.run_workflow --website https://example.com
python -m workflow.run_workflow --csv workflow/samples/clients.csv
python -m workflow.run_workflow --text workflow/samples/client_description.txt --leads 1000
```

**API**:

```bash
uvicorn api.main:app --reload --port 8000     # website at http://localhost:8000, API docs at /docs
```

**Website** (`web/`, served by the API): `index.html` (home), `login.html` (sign up and log in), `chat.html` (the
profiler), `profile.html` (business profile), `leads.html` (the identifier's matches), `candidates.html` (the scored
leads, best first, with the reasons).

| Method and path | Purpose |
|---|---|
| `POST /auth/register`, `POST /auth/login` | account; login returns a bearer token (14 days) |
| `POST /tickets` | open a ticket: `{"company": {"website_url": ..., "company_description": ...}}`; `{}` searches again with the saved profile |
| `POST /tickets/{id}/more` | the next 20 companies |
| `WebSocket /tickets/{id}/live` | every lead as soon as it is scored; the first message is `{"token": ...}` |
| `GET /tickets/{id}` | status, questions, profile, number of leads scored |
| `POST /tickets/{id}/answers` | answers to the profiler's questions |
| `GET /tickets/latest` | the newest ticket of this client |
| `GET /tickets/{id}/matches` | the identifier's companies before scoring, with counts per country and industry (`country`, `limit`, `offset`) |
| `GET /tickets/{id}/leads` | scored leads, best first (`limit`, `offset`) |
| `POST /tickets/{id}/cancel` | stop a ticket |
| `POST /leads/{id}/feedback` | contacted, replied, meeting, quote, deal, not_interested |
| `GET`, `PUT`, `PATCH`, `DELETE /odoo` | the client's Odoo connection (the API key is never returned) |
| `GET /tickets/{id}/leads.csv` | the good leads as a file for any CRM |
| `POST /odoo/leads` | send leads of a ticket to it: `{"ticket_id": ..., "lead_ids": [...]}`, without `lead_ids` all with a score of 30 or more |
| `GET /health/live`, `GET /leads/stats` | liveness; companies per level |

`POST /input/{user_id}` is gone: it stopped the server to ask questions in the terminal. A ticket does the same through the API.

**Settings:** [`.env.example`](.env.example) lists every environment variable with its default and what it does. Only the first part must
be filled in. Keys live only in `.env`, which git ignores.

---

## Checks

```bash
# the queue, tickets, scorer, enricher and embedder (an EMPTY test database, wiped; pgvector for the vectors)
JUSOOR_TEST_PG_DSN=postgresql://jusoor:<password>@127.0.0.1:5434/jusoor_test python -m tests.test_services
# agents 1 + 2 + 3 together: profiler, identifier on the collector schema, collector feedback, workflow files
# (needs an EMPTY test database: it is wiped and rebuilt)
JUSOOR_TEST_PG_DSN=postgresql://jusoor:<password>@127.0.0.1:5434/jusoor_test python -m tests.test_workflow
# also the live collector database (read only) and a real website
python -m tests.test_workflow --live

# the scorer and the mapping tables (no database)
python -m tests.test_scorer
python -m tests.test_mapping
python -m tests.test_env_example        # every setting the code reads is in .env.example
python -m tests.test_checker            # with JUSOOR_TEST_PG_DSN also the database part
python -m tests.test_odoo               # the same
python -m tests.test_enricher_engine    # needs JUSOOR_TEST_PG_DSN
python -m pytest -q tests/test_enricher.py tests/test_enricher_adaptive.py tests/test_enricher_budget.py tests/test_enricher_worker.py

# agent 1 alone, from agents/collector/
python -m tests.test_collector   # also: test_pipeline, test_dynamic_source, test_ingest, test_agent
```

No LLM is used in the checks, so the results are repeatable.

---

## Data rules

- Company data, plus decision makers (owners, executives, directors, procurement): name, title, work email and phone,
  only as the company itself publishes them, each with its source URL. No other employees, free-mail or guessed
  addresses, and no LinkedIn scraping. Anyone who asks is removed for good (`python -m harness.collector forget-person`).
- Every record keeps the URL it came from.
- robots.txt respected, our own User-Agent, at least 2 seconds between requests to one site.
- No bypassing blocks, CAPTCHAs, logins or paywalls: a blocked site is recorded and left alone.
- A person approves every new data source, and the enricher, before it runs in full.
