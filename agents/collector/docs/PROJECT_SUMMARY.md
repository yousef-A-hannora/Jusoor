# Jusoor: project summary

*Numbers from the warehouse build of 13 Dec 2026 (`warehouse/jusoor.duckdb`).*

## 1. What Jusoor is

Jusoor is a B2B lead platform for Egypt, Saudi Arabia, the UAE and Kuwait. A customer describes its business, and
Jusoor returns a ranked list of companies that are likely to buy from it, with contact details and the reasons.

It is built as a chain of five agents:

| # | Agent | Job | Status |
|---|---|---|---|
| 1 | Data collector | Collects company data from open datasets, directories and news into one warehouse | **Done** (1,265,065 companies) |
| 2 | Business profiler | Turns the customer's business into a profile (domain, offerings, buyer segments, geography, size) | **Done** |
| 3 | Initial lead suggester | Picks a short list of leads from gold, silver and bronze that fit the profile, and lists each lead's missing fields | In progress (team), spec: `../../identifier/PLAN.md` |
| 4 | Lead enricher | Searches the web to fill the missing fields (website, contacts, description...), with evidence | Vision: `../../enricher/PLAN.md` |
| 5 | Need scorer | Looks for signs each lead needs the customer's offering now, and ranks leads by a need score | Vision: `../../scorer/PLAN.md` |

## 2. The data collector (agent 1)

The data harness (`agents/collector/`) has three ways to collect data:

- **Bulk loaders** (Python modules) for open datasets and APIs: map places, legal registers, Wikidata.
- **Web sources** read page by page through the Scrapling MCP server, with rules in `sources.yaml`.
- **Dynamic sources**: an AI agent (Claude Haiku, or an open model) inspects a new directory site, writes the crawl
  rules, runs a small trial and reports field coverage. A person approves before full runs. If the site changes later,
  the source is marked `needs_repair` and stops until it is fixed and approved again.

Collection rules, enforced in code: company data plus published decision makers (`agents/RULES.md` rule 1), no other employees or personal emails;
robots.txt respected; at least 2 seconds between requests to one site; no bypassing blocks, CAPTCHAs, logins or
paywalls; no keys in code.

Flow: `raw` (as collected) → `clean` (one schema, phones in E.164, websites to domains, personal emails dropped) →
merge of the same company across sources → `gold` / `silver` / `bronze` → `analytics` views. 316 records were
rejected (name missing or too short/long).

## 3. The sources

### Collected (in the warehouse)

| Source | Type | Site / dataset | Raw rows | Companies in warehouse* | Gives us |
|---|---|---|---:|---:|---|
| Foursquare OS Places | open dataset | huggingface.co/datasets/foursquare/fsq-os-places | 1,056,124 | 545,557 | name, category, phone, website, location |
| Overture Maps Places | open dataset | overturemaps.org (AWS S3 release) | 637,180 | 520,559 | name, category, phone, website, location |
| OpenStreetMap | open API | Overpass API (overpass-api.de) | 80,351 | 62,049 | name, type, phone, website, location, description |
| Yello Egypt | directory (scraped) | egyptyello.com | 72,859 | 72,634 | name, address, phone, founded year, tagline, map position |
| Yello UAE | directory (scraped) | yello.ae | 70,952 | 70,120 | same as above |
| Yello Kuwait | directory (scraped) | kuwaityello.com | 31,724 | 31,168 | same as above |
| GLEIF | official register (API) | api.gleif.org | 16,596 | 16,576 | legal name, legal form, registration number |
| Wikidata | open knowledge base | wikidata.org (SPARQL) | 6,708 | 6,240 | industry, website, founded, employees, listing |
| Team TERBO | team file | internal submission | 5,703 | 5,701 | companies with description, contacts |
| Company websites | scraped | the companies' own sites | 217 | – | proof of existence, what they sell, public email |

*A company found in several sources counts once in the total, so this column adds up to more than 1,265,065.

### Signals (buying activity, `analytics.fact_signal`, 8,217 rows)

| Source | Site | Signals |
|---|---|---|
| Team TERBO signals | internal | mobile apps (5,167), hiring at funded startups (695), exhibition spend (532), directory listings, Meta ads, trade events, licences, government tenders, Gulf hiring |
| Zawya news | zawya.com/en/business | news, funding, expansion, partnership, acquisition (109 articles) |
| Wamda news | wamda.com | startup funding news (9 articles) |
| Gulfood exhibitors | Gulfood pavilion pages | trade show presence (63 exhibitors) |
| Dubai Financial Market | dfm.ae listed equities | listed (large) companies (66) |

### Collected but kept out, on trial, or not reachable

| Source | Status |
|---|---|
| Yellow Pages Egypt (yellowpages.com.eg) | 3,219 rows collected, **kept out** of the company tables |
| EgyDir (egydir.com) | 191 factories collected by the AI site agent; **trial**, waiting for a person's approval |
| Yello Saudi Arabia (saudiayp.com) | blocked (403), not bypassed |
| Dubai Pulse DED licences, Saudi open data, Kuwait MOCI | the sites don't answer from our network; loader ready for a manual download |
| People Data Labs free company dataset (22M+ companies, CC BY 4.0) | loader ready; download needs a sign-up form |
| Google Places, Wathq (Saudi CR), Exa / Firecrawl search, Wuzzuf, GulfTalent | connectors written, need API keys or not run yet |

## 4. The data

**1,265,065 companies** (plus 23 in Bahrain, Jordan, Oman and Qatar, all bronze):

| Country | Gold | Silver | Bronze | Total |
|---|---:|---:|---:|---:|
| Egypt | 79 | 238,880 | 195,000 | 433,959 |
| Saudi Arabia | 94 | 78,876 | 309,488 | 388,458 |
| UAE | 1,040 | 119,892 | 193,309 | 314,241 |
| Kuwait | 76 | 14,231 | 114,077 | 128,384 |

**Data levels:**

| Level | Rule | Companies |
|---|---|---:|
| Gold | contact (phone or email) + industry + description | 1,289 |
| Silver | contact + industry | 451,879 |
| Bronze | everything else that passed cleaning | 811,897 |

**Field completeness (all companies):** name 100%, coordinates 85.1%, city 82.8%, industry 82.6%, address 65.5%,
phone 47.7%, website 12.0%, email 6.7%, description 0.9%, Saudi CR number 0.5%, head count ≈0%, trade licence 0%.

**Outreach readiness:** high 137,558 (contact + website + location), medium 471,735 (contact only), seed 655,772
(no contact yet).

**Other facts:** 95.1% of companies come from one source only (59,411 from two, 2,817 from three or more); about 35%
of names are in Arabic; the industry column mixes four category systems (Overture, Foursquare, OSM, free text).
The detailed profile is in `lead_agent/data_profile_by_level.html`.

## 5. The schema

Database: DuckDB (`warehouse/jusoor.duckdb`), with a portable copy for PostgreSQL in the hand-off zip.

| Schema | Tables | What |
|---|---|---|
| `raw` | one table per source (`yello_eg`, `overture_places`, ...) | data exactly as collected |
| `clean` | `company_records`, `news`, `exhibitors`, `listed_companies`, `website_pages` | one shared format |
| `gold`, `silver`, `bronze` | `companies` | final companies, one level each, same columns and rules |
| `analytics` | `companies` (all levels + `data_level`), `company_sources`, `fact_signal`, `lead_view`, `dim_company`, `level_changes` | views and tables for the agents |
| `meta` | `source_catalog`, `rejected_companies` | source list with licences, rejected rows with the reason |

**`gold/silver/bronze.companies`** (24 columns, rules enforced by `schema/warehouse_companies.sql`):

| Column | Type | Rule / meaning |
|---|---|---|
| `company_id` | INTEGER, PK | stable id, never reused, kept when a company changes level |
| `company_key` | VARCHAR, unique | `d:<domain>|<country>` or `n:<hash of name, country, city>` |
| `normalized_name`, `company_name` | VARCHAR | name for matching / name as shown (2–300 characters) |
| `country` | VARCHAR | EG, SA, AE, KW (BH, QA, OM, JO allowed) |
| `city`, `address`, `lat`, `lon` | | location |
| `industry` | VARCHAR | category from the source |
| `cr_or_700_number`, `trade_license_no` | VARCHAR | Saudi CR (10 digits) / licence number |
| `domain`, `website` | VARCHAR | checked formats |
| `email`, `phone` | VARCHAR | company channels; phone in E.164 (`+20...`) |
| `company_stage`, `head_count` | VARCHAR | fixed value lists |
| `description` | VARCHAR | 15–2,000 characters, the company's own words, contacts removed |
| `outreach_readiness` | VARCHAR | high / medium / seed |
| `signal_count`, `source_count` | INTEGER | number of signals / sources |
| `first_seen_at`, `last_seen_at` | VARCHAR | ISO 8601 UTC |

**`analytics.company_sources`** (1,561,856 rows): `company_key`, `source`, `source_record_id`, `collected_at`,
`source_url`. Every company links back to the page or record it came from.

**`analytics.fact_signal`** (8,217 rows): `company_key`, `signal_type`, `country`, `evidence`, `evidence_url`,
`source`, `published_text`, `collected_at`.

## 6. Where things are

| What | Where |
|---|---|
| Harness code, sources, rules | `agents/collector/` (`AGENTS.md`, `sources.yaml`, `agents/RULES.md`) |
| Warehouse build | `agents/collector/warehouse/build.py` |
| Agent 3/4/5 documents, data profile | `agents/<agent>/PLAN.md`, `agents/collector/docs/lead_agent/` |
| Hand-off zip for the team (docs + database) | `jusoor_agent3_handoff_2026-12-18.zip` in the project root |
| Tests (no internet) | `python -m tests.test_dynamic_source`, `test_pipeline`, `test_ingest`, `test_agent` |
