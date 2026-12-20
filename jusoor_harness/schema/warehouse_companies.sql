-- The company tables of the DuckDB warehouse: the agreed company schema (schema/companies.sql), enforced.
-- One template for the three DATA LEVELS: warehouse/build.py creates gold.companies, silver.companies and
-- bronze.companies from this file ({level} is replaced), so all three have exactly the same columns and rules.
-- Every company is in exactly one level (LEVEL_RULES in warehouse/build.py):
--   gold    contact (phone or email) + category (industry) + description
--   silver  contact (phone or email) + category (industry)
--   bronze  everything else that passed the rules below
-- Rows are checked against the same rules before the insert; the ones that fail are listed in
-- meta.rejected_companies with the reason, and only clean rows are inserted. A row that still broke a rule
-- would stop the build, and the live warehouse would be left as it was.
-- company_id is stable: it comes from warehouse/company_ids.duckdb (never reused), and a company keeps it
-- when it moves to another level.

CREATE TABLE {level}.companies (
    company_id          INTEGER PRIMARY KEY,
    company_key         VARCHAR NOT NULL UNIQUE,     -- 'd:<domain>|<country>' or 'n:<md5 of name|country|city>'
    normalized_name     VARCHAR NOT NULL CHECK (length(normalized_name) > 0),
    company_name        VARCHAR NOT NULL CHECK (length(trim(company_name)) >= 2 AND length(company_name) <= 300),
    country             VARCHAR NOT NULL CHECK (country IN ('EG', 'SA', 'AE', 'KW', 'BH', 'QA', 'OM', 'JO', 'MENA')),
    city                VARCHAR,
    industry            VARCHAR,
    cr_or_700_number    VARCHAR CHECK (cr_or_700_number IS NULL OR (country = 'SA' AND regexp_full_match(cr_or_700_number, '[0-9]{10}'))),
    trade_license_no    VARCHAR,
    domain              VARCHAR CHECK (domain IS NULL OR regexp_full_match(domain, '[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}')),
    website             VARCHAR CHECK (website IS NULL OR regexp_full_match(website, 'https?://\S+')),
    email               VARCHAR CHECK (email IS NULL OR regexp_full_match(lower(email), '[^@\s]+@[a-z0-9.-]+\.[a-z]{2,}')),
    phone               VARCHAR CHECK (phone IS NULL OR regexp_full_match(phone, '\+[0-9]{8,15}')),
    company_stage       VARCHAR CHECK (company_stage IS NULL OR company_stage IN ('pre_seed', 'seed', 'series_a', 'series_b',
                            'series_c_plus', 'growth', 'public', 'sme', 'enterprise', 'government', 'non_profit')),
    head_count          VARCHAR CHECK (head_count IS NULL OR head_count IN ('1-10', '11-50', '51-200', '201-500', '501-1000',
                            '1001-5000', '5001+')),
    description         VARCHAR CHECK (description IS NULL OR length(description) BETWEEN 15 AND 2000),
                                                     -- the company's own words (team file, Yello tagline, OSM description);
                                                     -- no contact details: cleaned by clean_desc in warehouse/build.py
    address             VARCHAR,
    lat                 DOUBLE CHECK (lat IS NULL OR lat BETWEEN -90 AND 90),
    lon                 DOUBLE CHECK (lon IS NULL OR lon BETWEEN -180 AND 180),
    outreach_readiness  VARCHAR NOT NULL CHECK (outreach_readiness IN ('high', 'medium', 'seed')),
    signal_count        INTEGER NOT NULL DEFAULT 0 CHECK (signal_count >= 0),
    source_count        INTEGER NOT NULL CHECK (source_count >= 1),
    first_seen_at       VARCHAR NOT NULL,            -- ISO 8601 UTC, e.g. 2026-12-13T08:00:00Z
    last_seen_at        VARCHAR NOT NULL
);
