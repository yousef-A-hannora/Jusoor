-- The quality check of gold companies (agents/checker), done before a company is embedded.
CREATE TABLE IF NOT EXISTS core.quality_checks (
    company_id  INTEGER PRIMARY KEY REFERENCES core.companies (company_id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,               -- agents/checker/reviewer.py VERSION
    text_hash   TEXT NOT NULL,                  -- check again when a checked field changes
    result      TEXT NOT NULL CHECK (result IN ('ok', 'cured', 'failed')),      -- failed: a field was cleared, now silver
    checked_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Every value that was changed, with the old one: nothing is lost, and the same wrong value is refused next time.
CREATE TABLE IF NOT EXISTS core.quality_changes (
    change_id   BIGSERIAL PRIMARY KEY,
    company_id  INTEGER NOT NULL REFERENCES core.companies (company_id) ON DELETE CASCADE,
    field       TEXT NOT NULL,
    action      TEXT NOT NULL CHECK (action IN ('cured', 'cleared')),
    old_value   TEXT NOT NULL,
    new_value   TEXT,
    rule        TEXT NOT NULL,
    reason      TEXT NOT NULL,
    model       TEXT,                           -- NULL: decided by a fixed rule
    changed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS quality_changes_company ON core.quality_changes (company_id);
