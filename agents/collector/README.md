# Jusoor data harness

Reusable tools + rules for collecting B2B company data (EG, SA, AE, KW) with agents.
Web pages are fetched through the **Scrapling MCP server**; bulk datasets through DuckDB / Overpass.
The full Arabic explanation is in `../docs/jusoor_harness_ar.html`.

## Setup (once)
```bash
git clone --depth 1 https://github.com/D4Vinci/Scrapling.git vendor/Scrapling
docker build -t jusoor/scrapling:0.5.3 vendor/Scrapling      # Scrapling + MCP + browsers
docker build -t jusoor/harness:1.0 agents/collector              # + DuckDB, PyArrow, PyYAML
```
Keys (optional) go in `agents/collector/.env` (`KEY=value` per line, never commit it).

## Use
```bash
./jusoor.sh list                       # sources and what each one needs
./jusoor.sh inspect "<url>"            # fetch via Scrapling MCP, snapshot + page map
./jusoor.sh html <sha> --css "div.card"
./jusoor.sh test <sha> "<url>" --rules '{"item_selector": "...", "fields": {...}}'
./jusoor.sh run wamda_news --max-pages 3
./jusoor.sh verify wamda_news          # anti-hallucination check against saved pages
./jusoor.sh stats wamda_news
./jusoor.sh budget                     # 5000 MB hard limit (JUSOOR_BUDGET_MB)
```
Windows PowerShell: `.\jusoor.ps1 <same arguments>`.
Warehouse: `docker run --rm -v "$PWD:/work" --entrypoint python jusoor/harness:1.0 warehouse/build.py`

## MCP
`../.mcp.json` registers two servers for Claude Code (or any MCP client):
- `scrapling`: the original Scrapling MCP server (17 tools)
- `jusoor`: this harness as tools (list_sources, show_source, inspect_url, show_html, test_extract, test_detail,
  save_rules, run_source, verify_source, read_rejected, field_coverage, source_health, source_stats, budget,
  warehouse_sql); it runs from the local `.venv` and calls Scrapling MCP inside.
Other agents (Devin, Antigravity, Codex ...): `AGENTS.md` (MCP settings, or the same tools from the shell with
`python -m harness.cli tool <name> --args '<json>'`).

## Open-model version (any model, no Claude needed)
The same scraper / reviewer roles, driven by any chat model through an OpenAI-compatible API
(`harness/llm.py`, standard library only). Default: **Qwen/Qwen4-35B-A3B on Hugging Face Inference Providers**
using `HF_TOKEN`. Settings go in `.env`:
```
LLM_BASE_URL=https://router.huggingface.co/v1     # or Ollama: http://host.docker.internal:11434/v1
LLM_API_KEY=                                       # empty = HF_TOKEN; Ollama: any text
LLM_MODEL=Qwen/Qwen4-35B-A3B                       # add :provider to pick a host, e.g. :featherless-ai
LLM_REVIEWER_MODEL=                                # optional bigger model for the reviewer
LLM_TOOL_MODE=auto                                 # auto | native | json (json = for models without tool calling)
AGENT_MAX_STEPS=40   AGENT_MAX_PAGES=5
```
```bash
./jusoor.sh agent ping
./jusoor.sh agent scraper  --source listed_dfm
./jusoor.sh agent reviewer --source listed_dfm
./jusoor.sh agent pipeline --source listed_dfm              # scraper -> code checks -> reviewer
./jusoor.sh agent scraper  --source new_site --note "list of member companies at https://..."
./jusoor.sh agent analyst  --note "how many companies per country have a website?"
```
What changes against the Claude version (small open models follow rules less reliably, so the rules are in code):
- Tool allow-list per role (`harness/agent_tools.py`): the reviewer cannot collect or save rules.
- `run_source` is capped at `AGENT_MAX_PAGES`; honest mode, robots.txt, block detection and the budget stay in `harness/tools.py`.
- The agent never edits `sources.yaml`: `save_rules` writes `sources.agent.yaml`, an overlay you review (web sources only, http(s) URLs only).
- Every number in the model's final report is checked against the tool outputs of that run; numbers no tool returned are listed in `check.unsupported_numbers`.
- After a scraper run the harness itself runs `verify_source` + `source_stats` and puts the real numbers next to the report.
- Full transcript per run: `data/reports/agent_<role>_<source>_<time>.jsonl`.
- Prompts: `agents/RULES.md` + `agents/scraper_open.md`, `reviewer_open.md`, `analyst_open.md`.
Offline test (fake model, no credits): `docker run --rm -v "$PWD:/work" --entrypoint python jusoor/harness:1.0 -m tests.test_agent`

## Team data submissions (CSV / JSON / SQL)
Teammates send files; one command checks and cleans them into the company contract
(`schema/company_record.schema.json`), and the warehouse merges them into the company tables
(`gold` / `silver` / `bronze` `.companies`, target schema `schema/companies.sql`). Full instructions: `docs/data_submission_guide.md`.
```
.\jusoor.ps1 ingest --file data\inbox\sara__clinics.csv --team sara --source clinics --dry-run
.\jusoor.ps1 ingest --file data\inbox\sara__clinics.csv --team sara --source clinics
```
Tests (temp folder, real data untouched): `PYTHONPATH=. ../../.venv/Scripts/python.exe -m tests.test_ingest`

## New businesses from the crawlers (insert pipeline)
Crawler sources with `gate: true` in `sources.yaml` (now `yello_ae`, `yello_eg`, `yello_kw`) reach the
warehouse only through the pipeline. Crawlers keep appending to `data/raw/`; nothing rewrites those files.
```
crawler -> data/raw/<source>/<day>.jsonl          (appended, never changed)
        -> pipeline stage                          (new complete lines only, byte watermark per file)
             1. verification: each value found again in its saved page (or required fields present)
             2. contract: a real name, country in scope, map point inside the country
           pass -> data/staged/<source>/<day>.jsonl     fail -> data/reports/rejected_stage_<source>.jsonl
        -> warehouse build                         (gated sources read from data/staged only)
             duplicates merged: same website (or name + country + city), then same name within ~300 m
             rows breaking a rule of schema/warehouse_companies.sql -> meta.rejected_companies (with the reason)
             every clean company is stored in exactly ONE data level (same columns in all three):
               gold.companies     contact (phone or email) + category + description
               silver.companies   contact (phone or email) + category
               bronze.companies   everything else that passed the rules
             a company whose data improves moves up a level (analytics.level_changes lists the moves)
             company_id from warehouse/company_ids.duckdb: stable across rebuilds and levels, never reused
             built into jusoor.duckdb.building; replaces jusoor.duckdb only if every step passed
```
```
python -m harness.pipeline run        # stage new crawler rows + rebuild (or: python -m harness.cli pipeline run)
python -m harness.pipeline stage      # stage only
python -m harness.pipeline status     # raw / staged / rejected / waiting per source
```
`run` prints the companies per level, how many are new (ids above the previous maximum), how many moved up
or down a level, and how many the schema refused. All companies with their level: the view `analytics.companies`.
Run it as often as you like while the crawlers work (about 1.5 min). New crawler: give it `gate: true`
and a mapping in `warehouse/build.py` (`build_clean`). `verify` on a gated source runs the stage instead
of rewriting raw files.
**Back up `warehouse/company_ids.duckdb`** with the data: it is the only file a rebuild cannot recreate
(without it every company gets a new id).
Tests: `PYTHONPATH=. ../../.venv/Scripts/python.exe -m tests.test_pipeline`

## Agent-built directory sources (any agent, Claude Code Haiku by default)
An agent looks at the first pages of a company directory and writes the crawl rules; code does the full crawl.
1. Ask an agent to follow `agents/site_setup.md` (Claude Code: "use jusoor-site-builder to set up <url> as source
   <id>"). It saves rules with `save_rules` into `sources.agent.yaml`: list page + company pages (`detail`),
   fields named after the company contract, `contract: company`. Unapproved rules run on trial pages only
   (5 list pages, 10 company pages each).
2. Check its report and the trial (`python -m harness.cli coverage <id>`), then approve:
   `python -m harness.cli approve <id>` (saves a health baseline). People only: this is not an agent tool.
3. Full runs are plain code (`python -m harness.cli run <id>`); `python -m harness.pipeline run` verifies each
   value on the list page or the company page, cleans it to the contract and loads the warehouse. Every record
   keeps `source_url` (the company page) in `analytics.company_sources`.
4. Each run is compared with the baseline. When the site changes (far fewer records per page, a full field gone
   empty, company pages failing, many rows rejected at stage) the source is marked `needs_repair`
   (`python -m harness.cli health <id>`) and full runs stop until an agent repairs the rules and a person approves.
Test: `PYTHONPATH=. ../../.venv/Scripts/python.exe -m tests.test_dynamic_source` (offline, fake site).

## Add a new source
Web page: add an entry to `sources.yaml` (urls, pagination, extract rules), no Python needed, or let an agent
build it (section above).
API / bulk file: add a function `run(**options) -> dict` in `harness/collectors/` and an entry with `kind: module`.

## Layout
```
harness/        config, scrapling_mcp (MCP client), runner, extract, verify, storage, robots, tools, cli, server,
                sources (source definitions, save_rules, approval), health (field coverage, baseline, needs_repair)
harness/collectors/  overture, osm, websites, keyed (PDL, Dubai Pulse, Wathq, Exa, Firecrawl), http_api
agents/         RULES.md, site_setup.md (playbook for any agent), scraper.md (Haiku role), reviewer.md (Opus role),
                *_open.md (open-model roles); AGENTS.md (start here, any agent)
harness/llm.py, agent.py, agent_tools.py   open-model agent (any OpenAI-compatible model)
tests/          test_agent.py (agent loop), test_dynamic_source.py (agent-built source end to end), test_pipeline.py, test_ingest.py
sources.yaml    source registry (people); sources.agent.yaml: rules saved by agents (save_rules)
warehouse/      build.py -> jusoor.duckdb (raw / clean / gold, silver, bronze levels / analytics / meta)
stats/          full_counts.py (size of each source without the data limit)
data/           raw/ snapshots/ inbox/ reports/
```
