# Jusoor

Jusoor is a lead-generation multi-agent system:
- **Agent 1 (Company Profiler)** profiles a company from its website and/or description into a structured `CompanyProfile`.
- **Agent 2 (Lead Identification)** takes that `CompanyProfile` and returns matching B2B leads from the 3-tier DuckDB warehouse (`data/jusoor_levels.duckdb`) for downstream enrichment.

## Prerequisites & Requirements

- **Python 3.13 or newer** (project pins `3.14` in `.python-version`).
- **OpenRouter API key** (<https://openrouter.ai/keys>) for LLM extraction (Agent 1) and lead identification (Agent 2).
- **DuckDB warehouse file** placed at `data/jusoor_levels.duckdb` (`1,265,065` companies: `gold.companies`, `bronze.companies`, `silver.companies`, `analytics.company_sources`, `analytics.fact_signal`). *(Note: `data/` is gitignored, so share `jusoor_levels.duckdb` separately.)*
- **Internet access** to target websites (Agent 1) and `openrouter.ai`.

## Install & Configure

```bash
git clone https://github.com/yousef-A-hannora/Jusoor.git
cd Jusoor

# with uv (recommended)
uv venv
uv pip install -r requirements.txt

# or with plain pip
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` (`copy .env.example .env` on Windows) and set your `OPENROUTER_API_KEY`. Never commit `.env`.

```env
OPENROUTER_API_KEY=your_key_here
PROFILE_MODEL=openrouter/free
LEADS_MODEL=openrouter/free
LEADS_DB_PATH=data/jusoor_levels.duckdb
SCRAPLING_INTERNAL_REQUESTS=1
```

> **Important:** `SCRAPLING_INTERNAL_REQUESTS` must be `0` or `1` (setting any other value causes Scrapling to fail on startup). For faster, higher-accuracy LLM scoring in Agent 2, use a funded OpenRouter model in `LEADS_MODEL` (e.g., `google/gemini-3.8-flash`).

## Run the API

```bash
uvicorn src.main:app --reload --port 8000
```

Interactive docs: <http://localhost:8000/docs>

---

## Agent 1: Company Profiler Agent

Crawls the company's website with [Scrapling](https://github.com/D4Vinci/Scrapling), asks an LLM (via OpenRouter) to fill a structured `CompanyProfile`, and asks the user for any missing required fields.

### Endpoints

| Method and path | Purpose |
|---|---|
| `GET /` | Welcome message. |
| `GET /health/live` | Liveness check: `{"status": "process is up"}`. |
| `POST /input/{user_id}` | Profile a company. Returns a `CompanyProfileDraft` and saves `output/<company_name>.json`. |

A real run crawls up to 12 pages and calls the LLM (expect several seconds to a minute+). Example output: `output/Natpack.json`.

### Request fields (`POST /input/{user_id}`)

| Field | Type | Notes |
|---|---|---|
| `website_url` | string, optional | `https://` is added if missing. Only ports 80 and 443 are allowed. Private/internal addresses and credentials are refused. |
| `company_description` | string, optional | Free text. |
| `business_domain` | string, optional | For example `"Industrial packaging"`. |
| `products_services` | list of strings, optional | |

### Output (`CompanyProfile`)

Main fields: `company_name`, `country`, `languages`, `primary_domain`, `secondary_domains`, `business_model` (`manufacturer`, `distributor`, `service_provider`, `software`, `contractor`, `trader`, or `other`), `offerings` (`name`, `kind`, `description`, `category`, `evidence`), `stated_customers`, `target_buyer_segments`, `geography_served`, `size_signals`, `confidence`, and `gaps`.

A profile is complete only when `company_name`, `primary_domain`, `business_model`, `offerings`, and `geography_served` are all filled. If any are missing, the agent asks the user for them in the terminal.

---

## Agent 2: Lead Identification Agent

Takes Agent 1's `CompanyProfile` and matches it against `data/jusoor_levels.duckdb` (`gold`: 50%, `bronze`: 25%, `silver`: 25%) across diverse buyer categories and target countries.

### Endpoints

| Method and path | Purpose |
|---|---|
| `GET /leads/stats` | Returns company counts per tier (`golden`, `bronze`, `silver`). |
| `POST /leads/match` | Returns `total_leads` (`1`–`500`, default `100`) matching companies with explanations. |

### Request fields (`POST /leads/match`)

| Field | Type | Notes |
|---|---|---|
| `company_profile` | `CompanyProfile` | Output from Agent 1 (e.g. `output/Natpack.json`). `company_name` and `primary_domain` must be non-empty. |
| `total_leads` | integer, default `100` | Split 50% `golden` / 25% `bronze` / 25% `silver` (backfills from other tiers if a tier has fewer matches). |
| `use_llm` | boolean, default `true` | Uses `LEADS_MODEL` via OpenRouter (`false` runs offline keyword matching). |

### Output (`LeadMatchResponse`)

Returns `company_name`, `total_requested`, `total_returned`, `tier_breakdown`, and `leads`. Each item in `leads` is a structured company record (numeric score fields are omitted for downstream scoring):

- **Company & scraping info:** `id` (`company_key`), `company_name`, `tier`, `category`, `subcategories`, `country`, `location`, `description`, `email`, `phone`, `website`, `domain`, `address`, `company_size`, `buying_signals`, `source_urls` (any missing field is `null`).
- **Context & missing list:** `buying_signals_matched`, `explanation`, and `fields_for_agent3` (exact list of `null` fields to enrich).
