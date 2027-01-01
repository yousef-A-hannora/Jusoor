-- Clients, their profiles, tickets and results. Needs the collector's schema (core.companies, work.jobs) first:
-- python -m shared.db.setup creates everything in order and is safe to repeat.
CREATE SCHEMA IF NOT EXISTS app;

CREATE TABLE IF NOT EXISTS app.users (
    user_id        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email          TEXT NOT NULL UNIQUE CHECK (email = lower(email)),
    password_hash  TEXT NOT NULL,                -- scrypt, never the password
    name           TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app.sessions (
    token_hash  TEXT PRIMARY KEY,                -- SHA-256 of the token the client holds
    user_id     UUID NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    expires_at  TIMESTAMPTZ NOT NULL
);

-- Cross-process per-user throttles for ticket and LLM-costing API requests.
CREATE TABLE IF NOT EXISTS app.api_usage_limits (
    usage_id   BIGSERIAL PRIMARY KEY,
    user_id    UUID NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    endpoint   TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS api_usage_limits_lookup
    ON app.api_usage_limits (user_id, endpoint, created_at DESC);

CREATE TABLE IF NOT EXISTS app.profiles (        -- a new row for every version
    profile_id  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL REFERENCES app.users (user_id),
    version     INTEGER NOT NULL,
    profile     JSONB NOT NULL,                  -- shared/schemas/output_schemas.py CompanyProfile
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, version)
);

CREATE TABLE IF NOT EXISTS app.tickets (
    ticket_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       UUID NOT NULL REFERENCES app.users (user_id),
    profile_id    UUID REFERENCES app.profiles (profile_id),
    status        TEXT NOT NULL DEFAULT 'queued' CHECK (status IN
                  ('queued', 'profiling', 'needs_input', 'matching', 'scoring', 'done', 'failed', 'cancelled')),
    input         JSONB NOT NULL,                -- what the client sent: CompanyInput
    session       JSONB,                         -- profiler session, open questions and the client's answers
    search_plan   JSONB,                         -- segments, keywords, countries: used again by follow_up
    target_leads  INTEGER NOT NULL DEFAULT 100 CHECK (target_leads BETWEEN 1 AND 1000),
    error         TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    watch_until   TIMESTAMPTZ                    -- companies that become gold are added until then
);
CREATE INDEX IF NOT EXISTS tickets_user ON app.tickets (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS tickets_watch ON app.tickets (watch_until) WHERE watch_until IS NOT NULL;

CREATE TABLE IF NOT EXISTS app.ticket_leads (
    lead_id      BIGSERIAL PRIMARY KEY,
    ticket_id    UUID NOT NULL REFERENCES app.tickets (ticket_id),
    company_id   INTEGER NOT NULL REFERENCES core.companies (company_id),
    rank         INTEGER NOT NULL,               -- the identifier's order
    fit_score    REAL NOT NULL CHECK (fit_score BETWEEN 0 AND 1),
    explanation  TEXT,
    state        TEXT NOT NULL DEFAULT 'to_score',  -- its values: ticket_leads_state_check below
    first_batch  BOOLEAN NOT NULL,               -- false: became gold after the first result
    need_score   INTEGER CHECK (need_score BETWEEN 0 AND 100),
    band         TEXT CHECK (band IN ('hot', 'warm', 'later')),
    lead_tier    TEXT NOT NULL DEFAULT 'gold' CHECK (lead_tier IN ('gold', 'silver_plus')),
    estimated_scale TEXT CHECK (estimated_scale IS NULL OR estimated_scale IN ('micro_sme', 'sme', 'mid_enterprise')),
    promoted_from_silver BOOLEAN NOT NULL DEFAULT FALSE,
    reasons      JSONB,                          -- breakdown and reasons, each with its quote and link
    scored_at    TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (ticket_id, company_id)
);
-- 'matched': found by the identifier, below the leads that get a score. Set again here for databases made before it.
ALTER TABLE app.ticket_leads DROP CONSTRAINT IF EXISTS ticket_leads_state_check;
ALTER TABLE app.ticket_leads ADD CONSTRAINT ticket_leads_state_check
    CHECK (state IN ('matched', 'to_score', 'scored', 'failed'));

-- Idempotent column upgrades for existing databases created before Silver+ backfill
ALTER TABLE app.ticket_leads
    ADD COLUMN IF NOT EXISTS lead_tier TEXT NOT NULL DEFAULT 'gold'
        CHECK (lead_tier IN ('gold', 'silver_plus')),
    ADD COLUMN IF NOT EXISTS estimated_scale TEXT
        CHECK (estimated_scale IS NULL OR estimated_scale IN ('micro_sme', 'sme', 'mid_enterprise')),
    ADD COLUMN IF NOT EXISTS promoted_from_silver BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS app.lead_feedback (
    lead_id     BIGINT NOT NULL REFERENCES app.ticket_leads (lead_id),
    outcome     TEXT NOT NULL CHECK (outcome IN
                ('contacted', 'replied', 'meeting', 'quote', 'deal', 'not_interested',
                 'bounced', 'wrong_number', 'closed_company')),
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Idempotent CHECK upgrade for existing databases created before bounce-to-demote outcomes
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'lead_feedback_outcome_check'
          AND conrelid = 'app.lead_feedback'::regclass
          AND pg_get_constraintdef(oid) LIKE '%closed_company%'
    ) THEN
        IF EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conname = 'lead_feedback_outcome_check'
              AND conrelid = 'app.lead_feedback'::regclass
        ) THEN
            ALTER TABLE app.lead_feedback DROP CONSTRAINT lead_feedback_outcome_check;
        END IF;
        ALTER TABLE app.lead_feedback
            ADD CONSTRAINT lead_feedback_outcome_check CHECK (outcome IN
                ('contacted', 'replied', 'meeting', 'quote', 'deal', 'not_interested',
                 'bounced', 'wrong_number', 'closed_company'));
    END IF;
END $$;

-- PDPL / Egypt Law 151 automated opt-out & erasure registry
CREATE SCHEMA IF NOT EXISTS meta;

CREATE TABLE IF NOT EXISTS meta.opt_out_companies (
    domain        TEXT PRIMARY KEY,
    company_key   TEXT,
    reason        TEXT,
    requested_by  TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS opt_out_companies_key
    ON meta.opt_out_companies (company_key) WHERE company_key IS NOT NULL;

-- Wave 2: Hybrid SaaS plans, quotas & country gating
CREATE TABLE IF NOT EXISTS app.user_plans (
    user_id            UUID PRIMARY KEY REFERENCES app.users (user_id) ON DELETE CASCADE,
    plan_tier          TEXT NOT NULL DEFAULT 'starter'
                       CHECK (plan_tier IN ('free', 'starter', 'growth', 'scale', 'agency')),
    monthly_run_limit  INTEGER NOT NULL DEFAULT 15 CHECK (monthly_run_limit >= 0),
    overage_runs       INTEGER NOT NULL DEFAULT 0 CHECK (overage_runs >= 0),
    allowed_countries  TEXT[] NOT NULL DEFAULT ARRAY['AE', 'SA', 'EG', 'KW'],
    signals_addon      BOOLEAN NOT NULL DEFAULT FALSE,
    workspace_id       UUID,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Wave 2: Per-client calibration column on analytics.scorer_outcomes (idempotent)
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'analytics' AND table_name = 'scorer_outcomes'
    ) THEN
        ALTER TABLE analytics.scorer_outcomes ADD COLUMN IF NOT EXISTS user_id UUID;
        CREATE INDEX IF NOT EXISTS scorer_outcomes_user_idx
            ON analytics.scorer_outcomes (user_id, sector, recorded_at DESC)
            WHERE user_id IS NOT NULL;
    END IF;
END $$;

-- Leads in batches: a search gives 20 companies, "more" the next 20. No company is shown to a client twice.
ALTER TABLE app.ticket_leads ADD COLUMN IF NOT EXISTS batch INTEGER NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS ticket_leads_ticket ON app.ticket_leads (ticket_id, batch);
-- The quota counts leads, not searches (shared/plans.py). lead_limit NULL: what the plan gives.
ALTER TABLE app.user_plans
    ADD COLUMN IF NOT EXISTS lead_limit  INTEGER CHECK (lead_limit >= 0),
    ADD COLUMN IF NOT EXISTS extra_leads INTEGER NOT NULL DEFAULT 0 CHECK (extra_leads >= 0);

CREATE TABLE IF NOT EXISTS app.settings (        -- shared/settings.py; without a row: its default
    name        TEXT PRIMARY KEY,
    value       INTEGER NOT NULL,
    updated_by  UUID,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
