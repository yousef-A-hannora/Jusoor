# Jusoor: how to submit company data

Every file, from every teammate, goes through **one pipeline** into **one table** (`companies`).
You send a file; the owner of the warehouse runs one command; the file is checked, cleaned and merged
with everything else. This page tells you what to send and how.

```
your file (CSV / JSON / SQL)
   -> harness/ingest.py   checks + cleans every row, rejects bad rows with a reason
   -> data/raw/team_<you>/<source>.jsonl
   -> warehouse/build.py  merges with all other sources, removes duplicates
   -> gold / silver / bronze .companies   the final tables, one data level per company (schema/companies.sql)
```

## 1. What to send

**One row = one company or one business branch.** Use the column names below. The template
`schema/companies_template.csv` has them all, with two example rows (delete those).

| Column | Required | What to put | Example |
|---|---|---|---|
| `company_name` | **yes** | Trading or legal name, Arabic or English | `Nile Tech Solutions` |
| `country` | **yes** | `EG`, `SA`, `AE`, `KW`, `BH`, `QA`, `OM`, `JO` or `MENA` (country names are accepted too) | `EG` |
| `source_record_id` | recommended | Your own id for the row. Keep it the same when you re-send, so updates replace old rows | `CRM-1042` |
| `city` | | City as written | `Cairo` |
| `address` | | Street address | `12 Tahrir St, Dokki` |
| `lat`, `lon` | | Map position, decimal degrees | `30.04`, `31.23` |
| `industry` | | Sector / activity | `Software` |
| `cr_or_700_number` | | Saudi CR or 700 number, 10 digits (SA only) | `1010123456` |
| `trade_license_no` | | UAE DED / Kuwait MOCI licence | `123456` |
| `website` | | The company's own site | `https://niletech.com.eg` |
| `email` | | A **company** mailbox (info@, sales@) | `info@niletech.com.eg` |
| `phone` | | Company phone, any format | `02 2345 6789` |
| `company_stage` | | One of: `pre_seed`, `seed`, `series_a`, `series_b`, `series_c_plus`, `growth`, `public`, `sme`, `enterprise`, `government`, `non_profit` | `sme` |
| `head_count` | | A number or a band (`1-10` ... `5001+`) | `45` |
| `description` | | One or two sentences about the business | |
| `source_url` | | Where the row came from (page, dataset, export name) | |
| `collected_at` | | When you collected it, ISO date-time | `2026-12-13T08:00:00Z` |

You don't have to fill every column. **Leave a cell empty when you don't know**: never write
`N/A`, `-`, `0` or `unknown`.

## 2. Rules (a row breaking them is cleaned or rejected)

1. **Company data only in these files.** No person names, personal emails or personal mobiles: decision makers are
   collected from the companies' own sites (`agents/RULES.md` rule 1), not from submissions. Don't send columns
   like contact person, owner name, employee list or LinkedIn profiles of people. Columns that are
   not in the table above are **dropped and never stored**.
2. **No freemail.** gmail / hotmail / yahoo / outlook / university addresses are dropped (they can
   be a person's own mailbox).
3. **Websites are company sites.** Facebook, Instagram, Linktree, WhatsApp, Google Maps links are
   not websites and are dropped.
4. **Phones** are converted to `+<country code><number>`. A number that doesn't fit the country
   (wrong length, old 7-digit Kuwait numbers) is dropped; the row stays.
5. **Only data you're allowed to use:** public sources, your own work, or data the owner agreed to
   share. Don't send data taken by getting around a login, a paywall, a CAPTCHA or a block.
6. **UTF-8** text, so Arabic survives.

What happens to a row:

| Problem | Result |
|---|---|
| No company name, a placeholder name (`test`, `N/A`), or no/unknown country | **row rejected** (listed with the reason) |
| Bad phone, freemail, social website, bad CR, unknown stage, bad lat/lon | that **value dropped**, row kept, warning in the report |
| Same `source_record_id` twice in one file | last row kept |

## 3. File formats

| You have | Send |
|---|---|
| A spreadsheet (Excel, Google Sheets) | **Save as CSV UTF-8** (Excel is not read directly) |
| A CSV/TSV from any tool | as is: comma, semicolon, tab or `|` separators are detected |
| JSON | an array of objects, or `{"rows": [...]}` (also `data`, `records`, `results`, `items`). JSON Lines (`.jsonl`) is fine |
| A database | **SQLite / DuckDB file** (say which table), or export the table/query to CSV |
| A `.sql` dump | only SQLite-style dumps (`CREATE TABLE` + `INSERT`). For MySQL / PostgreSQL, export to CSV (below) |
| Parquet | as is |

Exporting from a SQL database to CSV, renaming columns to the contract at the same time:

```sql
-- PostgreSQL (psql)
\copy (SELECT id AS source_record_id, name AS company_name, 'EG' AS country, city, phone, website, email
       FROM businesses) TO 'export.csv' WITH CSV HEADER ENCODING 'UTF8'

-- MySQL
SELECT 'source_record_id','company_name','country','city','phone','website','email'
UNION ALL
SELECT id, name, 'EG', city, phone, website, email FROM businesses
INTO OUTFILE '/tmp/export.csv' CHARACTER SET utf8mb4 FIELDS TERMINATED BY ',' ENCLOSED BY '"' LINES TERMINATED BY '\n';

-- SQLite
.headers on
.mode csv
.output export.csv
SELECT id AS source_record_id, name AS company_name, 'EG' AS country, city, phone FROM businesses;
```

**Different column names?** Common ones are recognised automatically (`name`, `Business Name`,
`Tel`, `Web`, `Governorate`, `Sector`, `اسم الشركة`, `الهاتف` ...). For anything else, send a small
mapping file with your data, like `schema/mapping_example.yaml`:

```yaml
columns:            # contract field: your column
  company_name: "Business Name"
  phone: "Tel 1"
defaults:           # used when the file has no such column
  country: EG
```

## 4. How to hand it over

1. Name the file `<your_name>__<what_it_is>.<ext>`, e.g. `sara__cairo_clinics.csv`
   (lower case, letters/digits/underscore).
2. Put it, and the mapping file if you have one, in the team's shared drop folder, or send it to
   the warehouse owner. Add one line: where the data came from and when.
3. Re-sending the same `<what_it_is>` **replaces** your previous file of that name, so always send
   the full set, not only the new rows.

Optional: if you have the repo and Docker, check your file before sending. Nothing is stored:

```powershell
.\jusoor.ps1 ingest --file data\inbox\sara__cairo_clinics.csv --team sara --source cairo_clinics --dry-run
```

The report shows how many rows pass, the reject reasons, which columns were dropped, and how
full each field is.

## 5. For the warehouse owner

```powershell
# 1. check (nothing stored), read the report
.\jusoor.ps1 ingest --file data\inbox\sara__cairo_clinics.csv --team sara --source cairo_clinics --dry-run
# 2. store it (add --mapping data\inbox\sara_map.yaml or --table businesses when needed)
.\jusoor.ps1 ingest --file data\inbox\sara__cairo_clinics.csv --team sara --source cairo_clinics
# 3. rebuild the warehouse (picks up every data\raw\team_* folder)
$env:PYTHONPATH="."; ..\..\.venv\Scripts\python.exe warehouse\build.py
```

Buying signals (one row = one dated piece of evidence about a company, e.g. an app listing, a tender, a
job ad) go in with `--kind signals`. Each row's `company_id` / `company_ref` must be the
`source_record_id` of a row in the same team's company file, named with `--companies`:

```powershell
.\jusoor.ps1 ingest --kind signals --companies companies --file data\inbox\terbo\buying_signals.csv --team terbo --source buying_signals --mapping data\inbox\terbo\signals_map.yaml
```

Signal fields: `source_record_id`, `company_ref`, `company_name`, `country`, `signal_type` (snake_case),
`signal_title`, `signal_evidence`, `signal_date`, `source_name`, `upstream_record_id`, `source_url`,
`collected_at`. They land in `analytics.fact_signal` and fill `signal_count` in the company tables.

What ingest writes:

| File | Content |
|---|---|
| `data/raw/team_<team>/<source>.jsonl` | accepted rows, cleaned, in the contract shape |
| `data/reports/rejected_team_<team>_<source>.jsonl` | rejected rows with the reasons: send back to the teammate |
| `data/reports/ingest_team_<team>_<source>.json` | the report |
| `data/submissions/<team>/<source>/` | the original file as received |

After the rebuild, team rows are in `gold.companies`, `silver.companies` or `bronze.companies` depending on their data (all of them in the view `analytics.companies`, with lineage in `analytics.company_sources`),
merged with the scraped sources: same website, or same name + country + city = same company.
`outreach_readiness` is set there: **high** = contact + domain + location, **medium** = contact,
**seed** = the rest.

Files: contract `schema/company_record.schema.json`, target table `schema/companies.sql`,
template `schema/companies_template.csv`, code `harness/ingest.py`, tests `tests/test_ingest.py`.
