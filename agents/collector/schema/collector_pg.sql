-- Collector v2 on PostgreSQL.
-- Idempotent: safe to run on every start (harness/collector/db.py init_schema).

CREATE SCHEMA IF NOT EXISTS crawl;
CREATE SCHEMA IF NOT EXISTS staging;
CREATE SCHEMA IF NOT EXISTS core;
CREATE SCHEMA IF NOT EXISTS gold;
CREATE SCHEMA IF NOT EXISTS silver;
CREATE SCHEMA IF NOT EXISTS bronze;
CREATE SCHEMA IF NOT EXISTS analytics;
CREATE SCHEMA IF NOT EXISTS meta;
CREATE SCHEMA IF NOT EXISTS discovery;

-- One row per website. status: candidate (found, not crawled yet), active (crawling), directory_candidate
-- (a directory: needs agent rules + a person's approval), trial / approved (rule sources), blocked, done, rejected.
CREATE TABLE IF NOT EXISTS crawl.sites (
    site_id          SERIAL PRIMARY KEY,
    domain           TEXT NOT NULL UNIQUE,
    kind             TEXT NOT NULL CHECK (kind IN ('company_site', 'directory', 'unknown')),
    status           TEXT NOT NULL,
    origin           TEXT NOT NULL,                 -- searxng / commoncrawl / outlinks / seed / rules:<source_id>
    source_id        TEXT,                          -- rules in sources.yaml / sources.agent.yaml (directories)
    country          TEXT,
    category         TEXT,
    delay_seconds    REAL NOT NULL DEFAULT 2.0,     -- max(JUSOOR_DELAY, robots crawl-delay)
    needs_browser    BOOLEAN NOT NULL DEFAULT false,
    next_allowed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    pages_fetched    INTEGER NOT NULL DEFAULT 0,
    status_reason    TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sites_ready ON crawl.sites (status, needs_browser, next_allowed_at);
-- blocked sites (we never get around a block; they are kept as a list for people to look at)
ALTER TABLE crawl.sites ADD COLUMN IF NOT EXISTS block_kind  TEXT;   -- captcha_challenge / forbidden / rate_limited ...
ALTER TABLE crawl.sites ADD COLUMN IF NOT EXISTS http_status INTEGER;
ALTER TABLE crawl.sites ADD COLUMN IF NOT EXISTS blocked_url TEXT;
ALTER TABLE crawl.sites ADD COLUMN IF NOT EXISTS blocked_at  TIMESTAMPTZ;

-- URLs to fetch. kind: home / contact (company sites), list / detail (rule sources).
CREATE TABLE IF NOT EXISTS crawl.frontier (
    item_id      BIGSERIAL PRIMARY KEY,
    site_id      INTEGER NOT NULL REFERENCES crawl.sites (site_id),
    url          TEXT NOT NULL UNIQUE,
    kind         TEXT NOT NULL CHECK (kind IN ('home', 'contact', 'list', 'detail')),
    depth        INTEGER NOT NULL DEFAULT 0,
    meta         JSONB,
    state        TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'failed', 'skipped')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    error        TEXT,
    claimed_at   TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS frontier_queued ON crawl.frontier (site_id, item_id) WHERE state = 'queued';

-- Raw extracted records with provenance; the pipeline sets processed_at.
CREATE TABLE IF NOT EXISTS staging.records (
    record_id     BIGSERIAL PRIMARY KEY,
    source        TEXT NOT NULL,
    site_id       INTEGER,
    record        JSONB NOT NULL,
    collected_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at  TIMESTAMPTZ,
    result        TEXT
);
CREATE INDEX IF NOT EXISTS staging_todo ON staging.records (record_id) WHERE processed_at IS NULL;

CREATE SEQUENCE IF NOT EXISTS core.company_id_seq;

-- The company schema (schema/warehouse_companies.sql) in one table, plus data_level.
CREATE TABLE IF NOT EXISTS core.companies (
    company_id          INTEGER PRIMARY KEY DEFAULT nextval('core.company_id_seq'),
    company_key         TEXT NOT NULL UNIQUE,
    normalized_name     TEXT NOT NULL CHECK (length(normalized_name) > 0),
    company_name        TEXT NOT NULL CHECK (length(trim(company_name)) >= 2 AND length(company_name) <= 300),
    country             TEXT NOT NULL CHECK (country IN ('EG', 'SA', 'AE', 'KW', 'BH', 'QA', 'OM', 'JO', 'MENA')),
    city                TEXT,
    industry            TEXT,
    cr_or_700_number    TEXT CHECK (cr_or_700_number IS NULL OR (country = 'SA' AND cr_or_700_number ~ '^[0-9]{10}$')),
    trade_license_no    TEXT,
    domain              TEXT CHECK (domain IS NULL OR domain ~ '^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}$'),
    website             TEXT CHECK (website IS NULL OR website ~ '^https?://\S+$'),
    email               TEXT CHECK (email IS NULL OR lower(email) ~ '^[^@\s]+@[a-z0-9.-]+\.[a-z]{2,}$'),
    phone               TEXT CHECK (phone IS NULL OR phone ~ '^\+[0-9]{8,15}$'),
    company_stage       TEXT,
    head_count          TEXT,
    description         TEXT CHECK (description IS NULL OR length(description) BETWEEN 15 AND 2000),
    address             TEXT,
    lat                 DOUBLE PRECISION CHECK (lat IS NULL OR lat BETWEEN -90 AND 90),
    lon                 DOUBLE PRECISION CHECK (lon IS NULL OR lon BETWEEN -180 AND 180),
    outreach_readiness  TEXT NOT NULL CHECK (outreach_readiness IN ('high', 'medium', 'seed')),
    signal_count        INTEGER NOT NULL DEFAULT 0 CHECK (signal_count >= 0),
    source_count        INTEGER NOT NULL DEFAULT 1 CHECK (source_count >= 1),
    first_seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    data_level          TEXT NOT NULL CHECK (data_level IN ('gold', 'silver', 'bronze'))
);
CREATE INDEX IF NOT EXISTS companies_level ON core.companies (data_level, country);
CREATE INDEX IF NOT EXISTS companies_domain ON core.companies (domain) WHERE domain IS NOT NULL;

-- Same names as the DuckDB warehouse, so the agent 3 team reads the same tables.
-- where the industry came from: page (the company's own site / a directory) or search_category (the discovery
-- category, only when the company's name or description mentions one of its terms). NULL: older warehouse data.
ALTER TABLE core.companies ADD COLUMN IF NOT EXISTS industry_source TEXT;

CREATE OR REPLACE VIEW gold.companies AS SELECT * FROM core.companies WHERE data_level = 'gold';
CREATE OR REPLACE VIEW silver.companies AS SELECT * FROM core.companies WHERE data_level = 'silver';
CREATE OR REPLACE VIEW bronze.companies AS SELECT * FROM core.companies WHERE data_level = 'bronze';
CREATE OR REPLACE VIEW analytics.companies AS SELECT * FROM core.companies;


CREATE TABLE IF NOT EXISTS analytics.company_sources (
    company_key       TEXT NOT NULL,
    source            TEXT NOT NULL,
    source_record_id  TEXT NOT NULL,
    collected_at      TIMESTAMPTZ,
    source_url        TEXT,
    PRIMARY KEY (company_key, source, source_record_id)
);

-- Decision makers a company publishes itself (agents/RULES.md rule 1, harness/collector/people.py).
CREATE TABLE IF NOT EXISTS core.decision_makers (
    company_key    TEXT NOT NULL,
    name_key       TEXT NOT NULL,
    full_name      TEXT NOT NULL,
    job_title      TEXT NOT NULL,
    role_group     TEXT NOT NULL CHECK (role_group IN ('owner', 'executive', 'procurement', 'management')),
    email          TEXT,                          -- on the company's own domain only
    phone          TEXT CHECK (phone IS NULL OR phone ~ '^\+[0-9]{8,15}$'),
    profile_url    TEXT,                          -- a link the company published; never fetched
    source         TEXT NOT NULL,
    source_url     TEXT NOT NULL,
    first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_key, name_key)
);
-- People who asked to be removed: never stored again.
CREATE TABLE IF NOT EXISTS meta.people_optout (
    company_key   TEXT NOT NULL,
    name_key      TEXT NOT NULL,
    requested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_key, name_key)
);

CREATE TABLE IF NOT EXISTS analytics.level_changes (
    company_id   INTEGER NOT NULL,
    company_key  TEXT NOT NULL,
    from_level   TEXT,
    to_level     TEXT NOT NULL,
    changed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meta.rejected_companies (
    record_id    BIGINT,
    source       TEXT,
    company_name TEXT,
    country      TEXT,
    reason       TEXT NOT NULL,
    source_url   TEXT,
    rejected_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS discovery.queries (
    query_id     SERIAL PRIMARY KEY,
    engine       TEXT NOT NULL,
    query        TEXT NOT NULL,
    country      TEXT,
    category     TEXT,
    results      INTEGER,
    error        TEXT,
    ran_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (engine, query)
);

CREATE TABLE IF NOT EXISTS discovery.candidates (
    domain       TEXT PRIMARY KEY,
    first_url    TEXT NOT NULL,
    origin       TEXT NOT NULL,
    country      TEXT,
    category     TEXT,
    found_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Every site that blocked us: status 401/403/429/503, or a CAPTCHA / bot-check page. We never get around a block;
-- the list is kept for people to look at (ask the site for permission, find the company elsewhere ...).
-- Written by frontier.block_site; rows blocked before this table existed are copied from crawl.sites below.
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_views WHERE schemaname = 'meta' AND viewname = 'blocked_sites') THEN
        DROP VIEW meta.blocked_sites;          -- an earlier version of this list was a view
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS meta.blocked_sites (
    domain            TEXT PRIMARY KEY,
    site_id           INTEGER REFERENCES crawl.sites (site_id),
    website           TEXT NOT NULL,
    block_kind        TEXT NOT NULL,    -- captcha_challenge / forbidden / rate_limited / unavailable_or_challenge / login_required
    http_status       INTEGER,
    blocked_url       TEXT,             -- the page that answered with the block
    found_url         TEXT,             -- the link discovery found the site with (search result)
    origin            TEXT,             -- searxng / commoncrawl / rules:<source_id> ...
    site_kind         TEXT,             -- company_site / directory / unknown
    country           TEXT,
    category          TEXT,
    reason            TEXT,
    first_blocked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_blocked_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    times_blocked     INTEGER NOT NULL DEFAULT 1,
    review_status     TEXT NOT NULL DEFAULT 'new',   -- for people: new / permission_asked / allowed / ignore
    review_note       TEXT
);
CREATE INDEX IF NOT EXISTS blocked_sites_kind ON meta.blocked_sites (block_kind);

INSERT INTO meta.blocked_sites (domain, site_id, website, block_kind, http_status, blocked_url, found_url, origin,
                                site_kind, country, category, reason, first_blocked_at, last_blocked_at)
SELECT s.domain, s.site_id, 'https://' || s.domain,
       COALESCE(s.block_kind, CASE substring(s.status_reason FROM 'status ([0-9]+)')
           WHEN '401' THEN 'login_required' WHEN '403' THEN 'forbidden'
           WHEN '429' THEN 'rate_limited' WHEN '503' THEN 'unavailable_or_challenge'
           ELSE 'captcha_challenge' END),      -- other statuses: the page itself was a bot check (looks_blocked)
       COALESCE(s.http_status, substring(s.status_reason FROM 'status ([0-9]+)')::int),
       COALESCE(s.blocked_url, substring(s.status_reason FROM 'blocked at (\S+)')),
       c.first_url, s.origin, s.kind, s.country, s.category, s.status_reason,
       COALESCE(s.blocked_at, s.updated_at), COALESCE(s.blocked_at, s.updated_at)
FROM crawl.sites s
LEFT JOIN discovery.candidates c ON c.domain = s.domain
WHERE s.status = 'blocked'
ON CONFLICT (domain) DO NOTHING;

-- ---------------------------------------------------------------------------------------------------------------
-- Jusoor v2: the queue between the agents (shared/mq.py) and the enricher's evidence (agents/enricher).
-- They live here because the pipeline, the only writer of core.companies, also writes to them.
CREATE SCHEMA IF NOT EXISTS work;

CREATE TABLE IF NOT EXISTS work.jobs (
    job_id       BIGSERIAL PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN (
        'profile', 'match', 'score', 'enrich', 'embed', 'follow_up', 'odoo_send',
        'signal_feed', 'signal_company'
    )),
    key          TEXT NOT NULL,                  -- ticket_id, lead_id, company_id or feed_name: never the data itself
    priority     INTEGER NOT NULL DEFAULT 5,     -- lower first
    rank         INTEGER NOT NULL DEFAULT 0,     -- the best lead of every client before the second of any
    state        TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'failed')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    worker       TEXT,
    lease_until  TIMESTAMPTZ,                    -- a worker that dies loses the job when this passes
    run_after    TIMESTAMPTZ NOT NULL DEFAULT now(),
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_open ON work.jobs (kind, key) WHERE state IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS jobs_claim ON work.jobs (kind, priority, rank, job_id) WHERE state IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS work.limits (         -- one shared pace per outside service, for all instances together
    name       TEXT PRIMARY KEY,
    every      INTERVAL NOT NULL,                -- time between two calls
    next_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    daily_max  INTEGER,                          -- NULL: no daily cap
    used       INTEGER NOT NULL DEFAULT 0,
    day        DATE NOT NULL DEFAULT current_date
);
CREATE TABLE IF NOT EXISTS work.rate_hits (      -- tries that are limited per visitor or account (shared/rate_limit.py)
    key  TEXT NOT NULL,
    at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS rate_hits_key ON work.rate_hits (key, at);
INSERT INTO work.limits (name, every, daily_max) VALUES
    ('search',       interval '1.5 seconds', NULL),
    ('llm:scorer',   interval '0.2 seconds', NULL),
    ('llm:enricher', interval '1 second',    5000)
ON CONFLICT (name) DO NOTHING;                   -- change a pace with UPDATE; a restart keeps it

CREATE TABLE IF NOT EXISTS work.llm_spend (      -- shared/llm_gateway.py: what each agent used of the day's money
    day         DATE NOT NULL,                   -- UTC
    agent       TEXT NOT NULL,
    model       TEXT NOT NULL,
    calls       INTEGER NOT NULL,
    tokens_in   BIGINT NOT NULL,
    tokens_out  BIGINT NOT NULL,
    usd         NUMERIC(12, 6) NOT NULL,
    PRIMARY KEY (day, agent, model)
);

CREATE TABLE IF NOT EXISTS core.enrichments (    -- every value the enricher found, with its proof
    enrichment_id  BIGSERIAL PRIMARY KEY,
    company_id     INTEGER NOT NULL REFERENCES core.companies (company_id),
    field          TEXT NOT NULL,
    value          TEXT NOT NULL,
    source_url     TEXT NOT NULL,
    snippet        TEXT NOT NULL,
    confidence     REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    status         TEXT NOT NULL CHECK (status IN ('accepted', 'conflict')),   -- conflict: a person reviews it
    found_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, field, value, source_url)
);

CREATE TABLE IF NOT EXISTS core.enrichment_state (
    company_id   INTEGER PRIMARY KEY REFERENCES core.companies (company_id),
    result       TEXT NOT NULL CHECK (result IN ('enriched', 'partial', 'not_found', 'ambiguous', 'blocked')),
    last_try_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    next_try_at  TIMESTAMPTZ                     -- NULL: complete, no need to try again
);

-- Shared control plane for guiding and scaling the 24/7 background agents from the admin dashboard.
CREATE TABLE IF NOT EXISTS work.agent_control (
    control_id       INTEGER PRIMARY KEY DEFAULT 1 CHECK (control_id = 1),
    enabled          BOOLEAN NOT NULL DEFAULT TRUE,
    mode             TEXT NOT NULL DEFAULT 'database_enrichment'
                     CHECK (mode IN ('database_enrichment', 'country_enrichment', 'category_enrichment')),
    target_country   TEXT CHECK (target_country IS NULL OR target_country IN ('EG', 'SA', 'AE', 'KW')),
    target_category  TEXT,
    instances        JSONB NOT NULL DEFAULT '{"collector": "auto", "enricher": "auto", "signal_collector": "auto", "embedder": "auto"}'::jsonb,
    updated_by       UUID,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO work.agent_control (control_id) VALUES (1) ON CONFLICT (control_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS work.agent_instances (
    worker_id      TEXT PRIMARY KEY,
    agent_name     TEXT NOT NULL CHECK (agent_name IN ('collector', 'enricher', 'signal_collector', 'embedder')),
    host           TEXT,
    pid            INTEGER,
    managed        BOOLEAN NOT NULL DEFAULT FALSE,
    state          TEXT NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'paused', 'stopping')),
    started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_instances_active_idx
    ON work.agent_instances (agent_name, heartbeat_at DESC);
