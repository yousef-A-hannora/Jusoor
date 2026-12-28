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
    reasons      JSONB,                          -- breakdown and reasons, each with its quote and link
    scored_at    TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (ticket_id, company_id)
);
-- 'matched': found by the identifier, below the leads that get a score. Set again here for databases made before it.
ALTER TABLE app.ticket_leads DROP CONSTRAINT IF EXISTS ticket_leads_state_check;
ALTER TABLE app.ticket_leads ADD CONSTRAINT ticket_leads_state_check
    CHECK (state IN ('matched', 'to_score', 'scored', 'failed'));

CREATE TABLE IF NOT EXISTS app.lead_feedback (
    lead_id     BIGINT NOT NULL REFERENCES app.ticket_leads (lead_id),
    outcome     TEXT NOT NULL CHECK (outcome IN
                ('contacted', 'replied', 'meeting', 'quote', 'deal', 'not_interested')),
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
