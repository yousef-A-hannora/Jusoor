-- Jusoor target schema: one row per company, built from every source (scrapers + team submissions).
-- SQLite flavour (as agreed). The warehouse builds the same table in DuckDB as gold.companies.
--
-- Rules
--   * Nobody writes to `companies` by hand. Teammates submit files; `python -m harness.ingest`
--     validates them into data/raw/team_<name>/; `warehouse/build.py` merges every source and
--     rebuilds this table. One pipeline, one shape.
--   * Company data only. No person names, personal emails or personal mobiles (see the guide).
--   * Every value in `companies` can be traced back to its source rows in `company_sources`.

CREATE TABLE companies (
    company_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    company_key         TEXT NOT NULL UNIQUE,   -- stable merge key: 'd:<domain>|<country>' or 'n:<md5(name|country|city)>'
    normalized_name     TEXT NOT NULL,          -- lower case, letters/digits only, single spaces
    company_name        TEXT NOT NULL,
    country             TEXT CHECK (country IN ('EG','SA','AE','KW','BH','QA','OM','JO','MENA')),
    city                TEXT,
    industry            TEXT,
    cr_or_700_number    TEXT CHECK (cr_or_700_number IS NULL OR (length(cr_or_700_number) = 10 AND cr_or_700_number NOT GLOB '*[^0-9]*')),
    trade_license_no    TEXT,                   -- UAE DED / Kuwait MOCI licence, as issued
    domain              TEXT,                   -- clean host, no scheme, no www., never a social site
    website             TEXT,                   -- https://<domain>[/path]
    email               TEXT,                   -- company mailbox only (info@, sales@ ...), never freemail
    phone               TEXT,                   -- E.164: +<country code><number>, digits only after '+'
    company_stage       TEXT CHECK (company_stage IS NULL OR company_stage IN
                            ('pre_seed','seed','series_a','series_b','series_c_plus','growth','public','sme','enterprise','government','non_profit')),
    head_count          TEXT CHECK (head_count IS NULL OR head_count IN
                            ('1-10','11-50','51-200','201-500','501-1000','1001-5000','5001+')),
    description         TEXT,
    address             TEXT,                   -- added: street address (location)
    lat                 REAL CHECK (lat IS NULL OR lat BETWEEN -90 AND 90),     -- added
    lon                 REAL CHECK (lon IS NULL OR lon BETWEEN -180 AND 180),   -- added
    outreach_readiness  TEXT NOT NULL DEFAULT 'seed' CHECK (outreach_readiness IN ('high','medium','seed')),
    signal_count        INTEGER NOT NULL DEFAULT 0,
    source_count        INTEGER NOT NULL DEFAULT 1, -- added: how many sources confirm the company
    first_seen_at       TEXT NOT NULL,          -- ISO 8601 UTC, earliest collected_at of any source row
    last_seen_at        TEXT NOT NULL           -- ISO 8601 UTC, latest collected_at of any source row
);

CREATE INDEX companies_country_city ON companies (country, city);
CREATE INDEX companies_domain ON companies (domain);
CREATE INDEX companies_norm_name ON companies (normalized_name, country);

-- Lineage: every source row that was merged into a company.
CREATE TABLE company_sources (
    company_key         TEXT NOT NULL REFERENCES companies (company_key),
    source              TEXT NOT NULL,          -- e.g. overture_places, yello_ae, team_sara
    source_record_id    TEXT NOT NULL,          -- the row's id in that source (or a hash when it has none)
    collected_at        TEXT,
    PRIMARY KEY (source, source_record_id)
);

-- How outreach_readiness is decided (same rule in warehouse/build.py):
--   high   = has a contact (phone or email) AND a domain AND a location (city, address or lat/lon)
--   medium = has a contact (phone or email)
--   seed   = everything else
