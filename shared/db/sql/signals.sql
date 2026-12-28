-- The need scorer's tables: buying signals it reads, and what clients report back about their leads.
-- python -m shared.db.setup creates them after the collector's schema; safe to repeat.

CREATE SCHEMA IF NOT EXISTS analytics;

-- Historical & live buying/timing signals linked to companies in `core.companies`.
CREATE TABLE IF NOT EXISTS analytics.fact_signal (
    signal_id       BIGSERIAL PRIMARY KEY,
    company_key     TEXT REFERENCES core.companies (company_key) ON DELETE CASCADE,
    signal_type     TEXT NOT NULL CHECK (signal_type IN (
        'expansion', 'new_product', 'hiring', 'tender', 'trade_show',
        'regulation', 'funding', 'ads', 'listed_company', 'news', 'negative'
    )),
    country         TEXT CHECK (country IS NULL OR country IN (
        'EG', 'SA', 'AE', 'KW', 'BH', 'QA', 'OM', 'JO', 'MENA'
    )),
    evidence        TEXT NOT NULL,
    evidence_url    TEXT NOT NULL CHECK (evidence_url ~ '^https?://\S+$'),
    source          TEXT NOT NULL,
    published_text  TEXT,
    published_date  DATE,
    collected_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS fact_signal_company_key_idx
    ON analytics.fact_signal (company_key)
    WHERE company_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS fact_signal_type_date_idx
    ON analytics.fact_signal (signal_type, published_date DESC);

-- the same event is saved once
CREATE UNIQUE INDEX IF NOT EXISTS fact_signal_once
    ON analytics.fact_signal (company_key, signal_type, evidence_url);

-- when we last searched for a company, also when nothing was found
CREATE TABLE IF NOT EXISTS analytics.signal_checks (
    company_key  TEXT PRIMARY KEY REFERENCES core.companies (company_key) ON DELETE CASCADE,
    found        INTEGER NOT NULL,
    checked_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Client feedback outcomes for interpretable weight calibration (Agent 5 Phase 4).
CREATE TABLE IF NOT EXISTS analytics.scorer_outcomes (
    outcome_id      BIGSERIAL PRIMARY KEY,
    company_key     TEXT NOT NULL,
    user_id         UUID,
    sector          TEXT NOT NULL DEFAULT 'general',
    outcome         TEXT NOT NULL CHECK (outcome IN (
        'contacted', 'replied', 'meeting', 'quote', 'deal', 'not_interested'
    )),
    reason          TEXT,
    feature_vector  JSONB NOT NULL DEFAULT '{}'::jsonb,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS scorer_outcomes_sector_idx
    ON analytics.scorer_outcomes (sector, recorded_at DESC);

CREATE INDEX IF NOT EXISTS scorer_outcomes_user_idx
    ON analytics.scorer_outcomes (user_id, sector, recorded_at DESC)
    WHERE user_id IS NOT NULL;

-- Phase 0: Provenance & quality columns for pinned SIGNAL_CHECK and dedicated 24/7 signal-collector.
ALTER TABLE analytics.fact_signal
    ADD COLUMN IF NOT EXISTS quote          TEXT,
    ADD COLUMN IF NOT EXISTS confidence     REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    ADD COLUMN IF NOT EXISTS expires_at     DATE,
    ADD COLUMN IF NOT EXISTS verifier_model TEXT,
    ADD COLUMN IF NOT EXISTS source_kind    TEXT CHECK (source_kind IS NULL OR source_kind IN (
        'feed_news', 'feed_tender', 'feed_jobs', 'feed_regulation',
        'feed_exhibition', 'company_site', 'searxng', 'manual'
    ));

-- Track A feed cursors & health (one row per feed in agents/signal_collector/feeds.yaml).
CREATE TABLE IF NOT EXISTS analytics.signal_feed_state (
    feed_name             TEXT PRIMARY KEY,
    kind                  TEXT NOT NULL,
    url                   TEXT NOT NULL,
    etag                  TEXT,
    last_modified         TEXT,
    last_cursor           TEXT,
    last_run_at           TIMESTAMPTZ,
    last_ok_at            TIMESTAMPTZ,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    last_error            TEXT,
    enabled               BOOLEAN NOT NULL DEFAULT true
);

-- Shared pacing limits for pinned SIGNAL_CHECK and 24/7 signal connectors.
DO $$
BEGIN
    IF to_regclass('work.limits') IS NOT NULL THEN
        INSERT INTO work.limits (name, every, daily_max) VALUES
            ('llm:signal_check', interval '0.5 seconds', 10000),
            ('feed:fetch',       interval '1 second',    NULL),
            ('jobs:fetch',       interval '2 seconds',   2000),
            ('tenders:fetch',    interval '2 seconds',   2000)
        ON CONFLICT (name) DO NOTHING;
    END IF;
END $$;

-- Phase 1: Idempotent migration ensuring work.jobs.kind allows 'signal_feed' and 'signal_company'.
DO $$
BEGIN
    IF to_regclass('work.jobs') IS NOT NULL THEN
        ALTER TABLE work.jobs DROP CONSTRAINT IF EXISTS jobs_kind_check;
        ALTER TABLE work.jobs ADD CONSTRAINT jobs_kind_check
            CHECK (kind IN (
                'profile', 'match', 'score', 'enrich', 'embed', 'follow_up', 'odoo_send',
                'signal_feed', 'signal_company'
            ));
    END IF;
END $$;

-- Phase 0/1 review: expiry index and feed-state sanity checks (idempotent).
CREATE INDEX IF NOT EXISTS fact_signal_expires_idx ON analytics.fact_signal (expires_at) WHERE expires_at IS NOT NULL;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'signal_feed_state_failures_check') THEN
        ALTER TABLE analytics.signal_feed_state ADD CONSTRAINT signal_feed_state_failures_check CHECK (consecutive_failures >= 0);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'signal_feed_state_kind_check') THEN
        ALTER TABLE analytics.signal_feed_state ADD CONSTRAINT signal_feed_state_kind_check CHECK (kind <> '');
    END IF;
END $$;
