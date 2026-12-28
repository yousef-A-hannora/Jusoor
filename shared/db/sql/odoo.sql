-- A client's own Odoo CRM (integrations/odoo): the connection, and which leads were sent to it.
CREATE TABLE IF NOT EXISTS app.odoo_connections (
    user_id     UUID PRIMARY KEY REFERENCES app.users (user_id) ON DELETE CASCADE,
    url         TEXT NOT NULL,
    database    TEXT NOT NULL,
    login       TEXT NOT NULL,
    secret      BYTEA NOT NULL,                  -- the API key, encrypted with CRM_SECRET_KEY
    version     INTEGER NOT NULL,
    auto_send   BOOLEAN NOT NULL DEFAULT false,  -- send every newly scored lead of at least min_score
    min_score   INTEGER NOT NULL DEFAULT 40 CHECK (min_score BETWEEN 0 AND 100),
    error       TEXT,                            -- the last problem, shown to the client
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    synced_at   TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS app.odoo_leads (
    lead_id     BIGINT PRIMARY KEY REFERENCES app.ticket_leads (lead_id) ON DELETE CASCADE,
    user_id     UUID NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    company_id  INTEGER NOT NULL,
    url         TEXT NOT NULL,                   -- which Odoo: another one starts from zero
    state       TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'sent', 'failed')),
    odoo_id     INTEGER,
    outcome     TEXT CHECK (outcome IN ('deal', 'not_interested')),
    error       TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS odoo_leads_user ON app.odoo_leads (user_id, state);
CREATE INDEX IF NOT EXISTS odoo_leads_company ON app.odoo_leads (user_id, company_id);

-- the job kind of this service, for databases made before it
ALTER TABLE work.jobs DROP CONSTRAINT IF EXISTS jobs_kind_check;
ALTER TABLE work.jobs ADD CONSTRAINT jobs_kind_check
    CHECK (kind IN ('profile', 'match', 'score', 'enrich', 'embed', 'follow_up', 'odoo_send',
                    'signal_feed', 'signal_company'));
