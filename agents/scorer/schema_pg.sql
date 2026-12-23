-- PostgreSQL DDL proposal for Agent 5 (Need Scorer).
-- Aligned with `agents/collector/schema/collector_pg.sql` (`core.companies.company_key`).
-- Idempotent: safe to run once agreed with the collector owner.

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

-- Client feedback outcomes for interpretable weight calibration (Agent 5 Phase 4).
CREATE TABLE IF NOT EXISTS analytics.scorer_outcomes (
    outcome_id      BIGSERIAL PRIMARY KEY,
    company_key     TEXT NOT NULL,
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
