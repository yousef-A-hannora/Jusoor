# Jusoor: Company Profiler Agent
 
Jusoor is a lead-generation multi-agent system. This repo holds **Agent 1, the company profiler**. You give it a company website URL and/or a typed description. It crawls the site with [Scrapling](https://github.com/D4Vinci/Scrapling), asks an LLM (through [OpenRouter](https://openrouter.ai)) to fill a structured `CompanyProfile`, and asks for any missing fields. The profile is the input for Agent 2 (lead identification).

## Requirements
 
- Python 3.13 or newer. The project pins 3.14 (`.python-version`), and 3.13 also worked when tested.
- An [OpenRouter API key](https://openrouter.ai/keys) (only needed for real runs, not for the offline tests below).
- Internet access to the target websites and to `openrouter.ai`.
 
## Install
 
```bash
git clone https://github.com/yousef-A-hannora/Jusoor.git
cd Jusoor
git checkout profiler
 
# with uv (recommended)
uv venv
uv pip install -r requirements.txt
 
# or with plain pip
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Configure
 
```bash
cp .env.example .env      # Windows: copy .env.example .env
```
 
Edit `.env` and set your key. Never commit `.env`; it is gitignored.

## Run the API
 
```bash
uvicorn src.main:app --reload --port 8000
```
 
Interactive docs: <http://localhost:8000/docs>

| Method and path | Purpose |
|---|---|
| `GET /` | Welcome message. |
| `GET /health/live` | Liveness check: `{"status": "process is up"}`. |
| `POST /input/{user_id}` | Profile a company. Returns a `CompanyProfileDraft` and saves `output/<company_name>.json`. |


A real run crawls up to 12 pages and calls the LLM, so expect it to take from several seconds to a minute or more. An example of a finished profile is in `output/Natpack.json`.
 
### Request fields
 
| Field | Type | Notes |
|---|---|---|
| `website_url` | string, optional | `https://` is added if missing. Only ports 80 and 443 are allowed. URLs with credentials and private or internal addresses are refused. |
| `company_description` | string, optional | Free text. |
| `business_domain` | string, optional | For example "Industrial packaging". |
| `products_services` | list of strings, optional | |
 
### The profile
 
The profile has these main fields: `company_name`, `country`, `languages`, `primary_domain`, `secondary_domains`, `business_model` (`manufacturer`, `distributor`, `service_provider`, `software`, `contractor`, `trader` or `other`), `offerings` (name, kind, description, category, evidence), `stated_customers`, `target_buyer_segments`, `geography_served`, `size_signals`, `confidence` and `gaps`.
 
A profile is complete only when `company_name`, `primary_domain`, `business_model`, `offerings` and `geography_served` are all filled. If any are missing, the agent asks the user for them.