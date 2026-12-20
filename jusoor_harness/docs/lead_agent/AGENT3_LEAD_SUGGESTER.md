# Agent 3: Initial Lead Suggester

Jusoor pipeline:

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
  "profile": { ... },             // agent 2's output, unchanged (example: input_profile_example.json)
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
- Company data only. No personal names, personal emails or personal phones, even when a listing is named after
  a person.

A real example built from the warehouse is in `output_example.json` (Natpack, Egypt). It returned 6 of 10 leads,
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

## Open decisions (for the team)

1. Default `target_leads` and `level_quota` (the example uses 10 and 20/50/30%).
2. Seconds per missing field for agent 4: measure it once agent 4 runs; 30 s is a placeholder.
3. Should competitors (other packaging makers) be excluded, or returned as a separate list?
4. Search only the customer's country first, or all four countries at once?
