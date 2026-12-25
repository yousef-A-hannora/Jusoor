# Agent 3: Initial Lead Suggester

> **Changed on 2026-12-21:** the identifier uses **gold companies only** and hands them straight to the need scorer. The
> enricher completes the other levels in the background. This replaces the parts below about using all three levels, quotas
> and the enrichment budget (`tiers=LeadMatcherAgent.ALL_TIERS` still does that). Its search plan is saved with the ticket,
> so companies that become gold later are compared with it. The vectors for the embedding search are made by
> `agents/embedder`; the search by meaning is in `search.py` (see the README for the model chosen).

Jusoor pipeline (before the change):

```
1 Data collector  ->  warehouse (gold / silver / bronze, 1,265,065 companies)
2 Business profiler  ->  customer profile JSON
3 Initial lead suggester  (this agent)
4 Lead enricher  ->  fills the missing fields of each lead
5 ... (scoring / outreach)
```

## Responsibility (one paragraph)

Agent 3 takes the customer profile from agent 2 and returns a **short, ranked list of companies that could buy
from that customer**, picked from all three data levels (gold, silver, bronze). For every lead it says **why it
fits** and **which fields are missing**, so agent 4 knows exactly what to collect. It has to balance two things:

- **Use all three levels.** Gold alone is tiny (1,289 companies, only 79 in Egypt). If agent 3 only picks gold,
  silver and bronze companies never get enriched and stay incomplete forever.
- **Keep agent 4's work small.** Every missing field costs agent 4 time, and the customer waits for it. Agent 3
  therefore caps both the number of leads and the total enrichment work (a time budget).

Agent 3 does **not** collect new data, contact anyone or change the warehouse. It only reads the database.

## Input

```jsonc
{
  "profile": { ... },             // agent 2's output, unchanged (example: samples/input_profile_example.json)
  "params": {
    "target_leads": 30,           // X: how many leads to return
    "level_quota": {"gold": 0.3, "silver": 0.5, "bronze": 0.2},   // share of X per level (sums to 1)
    "countries": ["EG"],          // optional; default = profile.country, then SA/AE/KW if too few
    "max_enrichment_seconds": 1800,   // time budget for agent 4 over all leads
    "exclude_company_keys": []    // optional: leads already given to this customer
  }
}
```

Fields of the profile that agent 3 uses:

| Profile field | Used for |
|---|---|
| `target_buyer_segments`, `stated_customers` | **What to search for** (the main input) |
| `country`, `geography_served` | Which countries to search, in order |
| `primary_domain`, `secondary_domains`, `offerings` | Excluding competitors (companies that sell the same thing) and explaining the fit |
| `business_model` | B2B manufacturer: drop pure retail/consumer places (cafes, salons, pharmacies, clinics) |
| `company_name` | Never suggest the customer itself |

## What it does (steps)

1. **Turn segments into search terms.** For each buyer segment, build English **and Arabic** keywords (about
   35% of names are Arabic) and the matching category codes. The `industry` column mixes four taxonomies
   (see data profile): Overture codes (`food_industry`), Foursquare paths (`A > B > C`), OSM tags
   (`craft=...`) and free text. An LLM step that maps each segment to codes of all four is the reliable way.
2. **Search each level separately**, in the chosen countries, on `industry`, `company_name` and `description`.
   Drop consumer places and the customer's competitors.
3. **Check the shortlist.** Keyword search gives false positives: in the Natpack example, "cosmetic" found
   cosmetic dentists and a spa, and "أدوية" found a clinic. A quick LLM yes/no ("is this a manufacturer of
   X?") on the top candidates removes most of them.
4. **Score fit (0 to 1).** Placeholder formula used in the example, to be tuned:
   `0.4 x segment match (1 if the industry field confirms it, 0.5 if only the name/description does)`
   `+ 0.3 (any segment match) + 0.2 x same country as customer + 0.1 x share of contact fields known`.
5. **Fill the quota per level**, best score first. If a level has too few good candidates, give its free slots
   to the next level (gold -> silver -> bronze) and say so in `summary.shortfall`.
6. **Respect the enrichment budget.** `est_seconds` per lead = missing fields x seconds per field. Add leads in
   score order until `max_enrichment_seconds` is reached. Bronze leads cost more, so the budget naturally
   limits them.
7. **Write the output** with the reasons, the missing fields and the source URLs.

## Output

```jsonc
{
  "run": {"run_id": "...", "profile_company": "Natpack", "generated_at": "ISO time", "params": {...}},
  "summary": {
    "leads_returned": 30,
    "by_level": {"gold": 9, "silver": 15, "bronze": 6},
    "missing_fields_total": 52,
    "est_enrichment_seconds": 1560,
    "candidates_excluded": 14,
    "shortfall": null              // or a sentence: why fewer than target_leads, or why quotas moved
  },
  "leads": [
    {
      "rank": 1,
      "company_id": 123,           // stable id in the warehouse (never reused)
      "company_key": "d:example.com|EG",
      "level": "silver",
      "company_name": "...",
      "country": "EG", "city": "...", "industry": "...",
      "known": {"phone": "+20...", "website": "https://..."},   // fields agent 4 does not need to collect
      "missing_fields": ["email", "description"],               // the work list for agent 4
      "matched_segment": "Pharmaceutical manufacturers",
      "fit_score": 0.86,
      "fit_reasons": ["industry 'pharmaceutical research' matches segment", "same country (EG)"],
      "enrichment": {"fields": ["email", "description"], "est_seconds": 60,
                     "hints": ["website known: read its pages first"]},
      "source_urls": ["https://..."]    // where the warehouse got this company
    }
  ],
  "excluded": [ {"company_id": 456, "level": "silver", "reason": "industry 'spa' is a service, not a manufacturer"} ]
}
```

Rules for the output:
- `missing_fields` only lists fields agent 4 can collect: `phone`, `email`, `website`, `industry`,
  `description`, `address`. (`head_count`, `cr_or_700_number` and `trade_license_no` are almost empty everywhere;
  add them only if agent 4 gets a source for them.)
- Every company value comes from the warehouse; agent 3 never invents or "fixes" data. If a value looks wrong
  (example: a paint company whose industry is `party_and_event_planning`), it says so in `fit_reasons`, and
  agent 4 re-checks it.
- People appear only in `decision_makers`, read from `core.decision_makers` (`agents/collector/agents/RULES.md` rule 1)
  after scoring: they are never sent to the LLM and never put in another field.

A real example built from the warehouse is in `samples/output_example.json` (Natpack, Egypt). It returned 6 of 10 leads,
which shows why step 3 and the widening in step 5 matter.

## Where to read the data

One table per level, same columns: `gold.companies`, `silver.companies`, `bronze.companies`
(or `analytics.companies`, all three with a `data_level` column). Source links per company:
`analytics.company_sources` (`company_key`, `source`, `source_url`). Activity signals (hiring, tenders, ads):
`analytics.fact_signal`. The level rules:

| Level | Rule | Companies |
|---|---|---|
| gold | contact (phone or email) + industry + description | 1,289 |
| silver | contact + industry | 451,879 |
| bronze | everything else that passed cleaning | 811,897 |

Important: **level is not the same as "what is missing".** About 174,000 Yello directory companies are bronze only
because that source has no category; about 137,000 of them do have a phone or email. Always compute `missing_fields` per lead;
don't infer it from the level.

Example query (silver, Egypt, pharma):

```sql
SELECT company_id, company_key, company_name, city, industry, phone, email, website, description
FROM silver.companies
WHERE country = 'EG'
  AND (lower(industry) LIKE '%pharmaceut%' OR lower(company_name) LIKE '%pharmaceut%' OR company_name LIKE '%أدوية%')
  AND lower(industry) NOT SIMILAR TO '.*(pharmacy|clinic|hospital|store|shop).*'
LIMIT 50;
```

## Enhancement: hybrid retrieval (full-text search + embeddings)

Step 2 today is `LIKE '%word%'` on `industry`, `company_name` and `description` (`shared/db/duckdb_repository.py`). It
has three weaknesses: no relevance score (a company matching one word ranks like one matching five), no link between
Arabic and English ("منظفات" never finds "detergents"), and no meaning ("detergents" never finds "cleaning
chemicals"). The fix is to run **two searches side by side and merge them**, then keep the existing filter and ranking
steps (3 to 6) unchanged.

```
profile -> buyer segments + English/Arabic terms (step 1, unchanged)
              |
   +----------+-----------+
   | full-text search     | embedding search      both with the same hard filters inside the SQL:
   | top 200 per level    | top 200 per level     country, level, not the customer, not already given
   +----------+-----------+
              |
   merge with RRF, drop duplicates
              |
   steps 3 to 6 (unchanged): drop competitors / consumer places, LLM yes/no check, fit score, level quotas, budget
```

**Hard filters go inside both searches, not after them.** If the top 200 are taken first and filtered later, they can
all be in the wrong country or level and the result is empty.

### A. Full-text search (FTS), replacing `LIKE`

Checked on our Postgres 17.12: an `arabic` text-search configuration exists, and the `pg_trgm` extension is available
(not installed yet).

- **One search column** on `core.companies`, stored and indexed (GIN):
  ```sql
  ALTER TABLE core.companies ADD COLUMN search_tsv tsvector GENERATED ALWAYS AS (
      setweight(to_tsvector('english', coalesce(industry, '')), 'A') ||
      setweight(to_tsvector('arabic',  coalesce(industry, '')), 'A') ||
      setweight(to_tsvector('english', company_name), 'B') ||
      setweight(to_tsvector('arabic',  company_name), 'B') ||
      setweight(to_tsvector('english', coalesce(description, '')), 'C') ||
      setweight(to_tsvector('arabic',  coalesce(description, '')), 'C')) STORED;
  CREATE INDEX companies_search ON core.companies USING GIN (search_tsv);
  ```
  Weights: a match in `industry` counts more than in the name, and the name more than the description.
- **Query:** the step 1 terms joined with OR, ranked with `ts_rank_cd`:
  `WHERE search_tsv @@ to_tsquery(...) ORDER BY ts_rank_cd(search_tsv, query) DESC LIMIT 200`.
  Stemming makes "hotels" find "hotel" and "المنظفات" find "منظف".
- **Arabic prefixes:** the stemmer does not split a joined "و" ("and"): "والفنادق" stays one word. Step 1 adds both
  forms of each Arabic term (`فنادق | والفنادق`), or a small normalisation step strips "و" / "ال" before indexing.
- **Names with spelling variants** ("Al-Salam" / "Alsalam" / "El Salam"): `pg_trgm` similarity on `company_name`
  (`CREATE EXTENSION pg_trgm`, GIN index with `gin_trgm_ops`), used when the customer names a specific buyer.
- **Taxonomy codes** (`food_industry`, `craft=carpenter`, `A > B > C`): the English parser splits `_`, `=` and `>`
  into words, so a search for "food" also finds `food_industry`.
- Cost: no new service, about one index build (core.companies is 493 MB today); new rows are indexed automatically.

### B. Embedding search (meaning, Arabic and English together)

Two layers, cheapest first.

**B1. Industry embeddings (small, do first).** The `industry` column has only **3,608 distinct values** (four
taxonomies mixed). Embed each value once, and embed each buyer segment at query time; the nearest industry values
(cosine similarity above a threshold, top 20 to 50) become extra filters for FTS (`industry = ANY(...)`). This alone
maps "Hotels" to `hotel`, `Travel and Transportation > Lodging > Hotel`, `tourism=hotel` and `فنادق` without a
hand-made list. It takes seconds to build and covers the 1.06 million companies that have an industry.

**B2. Company embeddings (bigger).** One vector per company from `company_name + industry + description + city`,
stored in Postgres with **pgvector**:

- **Model:** an open multilingual embedding model that puts Arabic and English in the same space, for example
  `intfloat/multilingual-e5-small` (384 dimensions, fast on CPU) or `BAAI/bge-m3` (1024 dimensions, better, several
  times slower). Run locally with `sentence-transformers`: no API cost, no company data sent outside.
- **Storage:**
  ```sql
  CREATE EXTENSION vector;
  CREATE TABLE core.company_embeddings (
      company_id  INTEGER PRIMARY KEY REFERENCES core.companies (company_id) ON DELETE CASCADE,
      model       TEXT NOT NULL,             -- re-embed everything when the model changes
      text_hash   TEXT NOT NULL,             -- re-embed one company when its text changes
      embedding   halfvec(384) NOT NULL);
  CREATE INDEX company_embeddings_hnsw ON core.company_embeddings USING hnsw (embedding halfvec_cosine_ops);
  ```
  `halfvec` (16-bit) halves the size. Rough estimate for 1.07 million companies at 384 dimensions: under 1 GB of
  vectors plus the HNSW index; to be measured on the first build.
- **Docker:** pgvector is **not** installed in our image (`postgres:17`). Switch `deploy/docker-compose.yml` to
  `pgvector/pgvector:pg17` (same Postgres 17, same data volume, plus the extension).
- **Which companies:** first the 1,066,000 with an industry or a description. The 205,761 with a name only get a
  weak vector (the name alone); embed them last, or leave them to FTS until agent 4 enriches them. Average text per
  company is only about 50 characters, so embedding is fast; the first full run is a background job (hours on CPU,
  to be measured), then the collector embeds new and changed companies after each run (`text_hash`).
- **Query:** embed the buyer segment ("query: hotels and hospitals in Kuwait" for e5), then
  `ORDER BY embedding <=> :query LIMIT 200` with the same hard filters. With HNSW and filters, set
  `hnsw.iterative_scan = relaxed_order` (pgvector 0.8+) so a strict country filter still returns enough rows.

### C. Merging: Reciprocal Rank Fusion (RRF)

Each search returns a ranked list. A company's merged score is `sum(1 / (60 + rank))` over the lists it appears in
(60 is the usual constant). A company found by both searches rises to the top; one found by only one is kept. RRF uses
ranks, not raw scores, so the FTS rank and the cosine distance never need to be put on one scale. The merged score
becomes the "segment match" input of step 4, and `fit_reasons` say which search found the company
("keyword match in industry", "similar in meaning to 'hotels'").

### D. Without an LLM

When no LLM is available (today's offline workflow), step 3's yes/no check can be replaced by a small open
**cross-encoder reranker** (for example `BAAI/bge-reranker-v2-m3`, multilingual) on the top 50 merged candidates:
it reads "buyer segment + company text" together and scores the pair, more accurate than either search alone.

### E. What the LLM is asked (the search plan prompt)

**Today** (`agents/identifier/prompts.py`) the LLM works twice, and the search itself is fixed code:

1. `CATEGORY_EXPANSION_PROMPT`: input is the whole profile; output is
   `{"target_categories": [...], "buying_keywords": [...], "target_countries": [...]}`. The code splits every category
   and keyword into single words, keeps the first 30 (LLM words first), and turns each into
   `LIKE '%word%'` on `industry`, `company_name` and `description`, joined with OR.
2. `BATCH_SCORING_PROMPT`: 20 candidates at a time; output per candidate is `fit_score`, `location_score`,
   `buying_signals_matched` and `explanation` (0 for consumer places and direct competitors). Final score
   `0.68 x fit + 0.32 x location`.

Weaknesses seen in the 1,000-lead runs:

| Weakness | Example |
|---|---|
| The LLM does not know which values exist in the database, so it guesses names | it writes "Hotels & Resorts"; the data has `tourism=hotel` and `Travel and Transportation > Lodging > Hotel`, matched only by luck on "hotel" |
| Phrases are split into single words | "water treatment" becomes "water": a water park was a lead for a detergent maker |
| No exclusion terms: everything wrong is removed only after the search | pharmacies and textile shops fill the end of the list |
| Arabic is asked for but not checked, and joined forms are missing | "فنادق" but not "الفنادق" / "والفنادق" |
| Prompts still say "Agent 2" (the identifier) and "Agent 3" (the enricher) | old numbering; now 3 and 4 |

**New prompt: one search plan per customer.** The LLM gets the profile **and the real vocabulary**: the industry values
closest to the profile (top 200 of the 3,608, found with the B1 industry embeddings). It may pick industry values only
from that list, so every value it returns exists in the database. Output:

```jsonc
{
  "segments": [
    {
      "name": "Hotels",
      "why": "hotels buy cleaning chemicals in bulk for rooms, kitchens and laundry",
      "industry_values": ["tourism=hotel", "Travel and Transportation > Lodging > Hotel", "Hospitality & Catering"],
      "fts_terms_en": ["hotel", "resort", "hospitality"],          // phrases stay phrases: "water treatment"
      "fts_terms_ar": ["فندق", "فنادق", "الفنادق", "منتجع"],          // with the "ال" / "و" forms
      "semantic_query": "hotels and resorts that buy cleaning chemicals in bulk",
      "exclude_terms": ["water park", "travel agency"]
    }
  ],
  "competitor_terms": ["detergent manufacturer", "مصنع منظفات"],
  "countries": ["KW", "SA", "AE"]                                 // ISO codes, customer's country first
}
```

How each part is used:

| Field | Used in |
|---|---|
| `industry_values` | exact filter `industry = ANY(...)` (strongest evidence; step 4's "industry confirms it") |
| `fts_terms_en`, `fts_terms_ar` | full-text search (A), phrases as `phraseto_tsquery`, words joined with OR |
| `semantic_query` | embedded and used for the vector search (B2), one per segment |
| `exclude_terms`, `competitor_terms` | removed inside the SQL, before ranking, in both searches |
| `countries` | the hard country filter and the home-country ranking |
| `why` | shown in `fit_reasons`, so a person can see why a segment was chosen |

Rules for this prompt:
- 4 to 8 segments, each a type of **buyer**, never the customer's own industry.
- Each segment has at least 2 English and 2 Arabic terms; the code checks this and asks once more if not.
- `industry_values` only from the given list; the code drops any value not in it.
- Output is validated with a Pydantic model (like the profiler's), not parsed loosely.
- The plan is saved with the run (`search_plan.json`), so the same customer can be re-run and compared.

**Checking the candidates (scoring prompt, extended).** Same batches of 20, plus two fields per candidate:

```jsonc
{"id": "...", "fit_score": 0.0, "location_score": 0.9, "segment": "Hotels",
 "reject_reason": "water park: a leisure place, does not buy chemicals in bulk",   // null when it fits
 "explanation": "..."}
```

`segment` says which segment the lead belongs to (for the per-segment counts and quotas). `reject_reason` is kept per
run; the words that keep bringing rejected companies (for example "water", "park") are shown to the team as candidate
`exclude_terms` for the next run of the same customer. They are suggestions only, never added by the model itself.

**Without an LLM** the same `search_plan.json` shape is filled by code: segments from the profile's
`target_buyer_segments` and `stated_customers`, `industry_values` from the B1 nearest industries, terms from the
collector's English and Arabic keyword dictionary, `semantic_query` from the segment name. So FTS, embeddings and RRF
work the same way with or without a model.

### Order of work and how to measure it

1. **FTS + RRF-ready output** (no new service): search column, GIN index, `ts_rank_cd` ranking in place of `LIKE`.
2. **B1 industry embeddings** (3,608 values, minutes).
3. **Search plan prompt (E)**: new prompt with the industry vocabulary, Pydantic output, `search_plan.json`, the
   offline version of the plan, and the agent numbers in the prompts fixed.
4. **pgvector + B2 company embeddings** (image change, background embedding job, hook in the collector), then RRF.
5. **Reranker** for the offline mode.

Each step is measured on the same fixed set of customers (the four used in `tests/test_workflow.py`: Elsewedy, Delta
Pallets, Najd Food Packaging, the Kuwaiti detergent maker), with a person marking the top 20 leads as fit / not fit:

- **precision@20:** share of the top 20 marked fit (the main number);
- **precision at the end of the list:** the same check on leads 980 to 1,000 of a 1,000-lead run, where the current
  keyword search is weakest;
- **rejected share:** how many candidates the scoring step rejects (`reject_reason`); a good search plan lowers it;
- **recall of known buyers:** for each customer, a few buyers we know should appear (from `stated_customers`), and
  how many of them are in the top 50;
- **share of Arabic-named leads**, to see that Arabic companies are no longer missed;
- **query time** per customer (target: well under a second for retrieval).

A step is kept only if precision@20 goes up without a big loss in query time.

## Open decisions (for the team)

1. Default `target_leads` and `level_quota` (the example uses 10 and 20/50/30%).
2. Seconds per missing field for agent 4: measure it once agent 4 runs; 30 s is a placeholder.
3. Should competitors (other packaging makers) be excluded, or returned as a separate list?
4. Search only the customer's country first, or all four countries at once?
5. Embedding model: `multilingual-e5-small` (fast) or `bge-m3` (better, slower). Decide after B1 on the test customers.
6. Embed name-only companies now (weak vectors), or only after agent 4 enriches them?
7. Should rejected-term suggestions be reviewed per customer, or collected into one shared exclusion list?
