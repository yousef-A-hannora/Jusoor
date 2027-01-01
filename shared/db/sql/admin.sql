-- Admin role on app.users and 24/7 background agent control plane (idempotent).

ALTER TABLE app.users
    ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS users_admin_idx ON app.users (user_id) WHERE is_admin = TRUE;

CREATE SCHEMA IF NOT EXISTS work;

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

INSERT INTO work.agent_control (control_id)
VALUES (1)
ON CONFLICT (control_id) DO NOTHING;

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

-- What is wrong with an agent that still runs, for the dashboard (shared/agent_report.py). The row goes when it is over.
CREATE TABLE IF NOT EXISTS work.agent_problems (
    agent_name  TEXT PRIMARY KEY,
    problem     TEXT NOT NULL,
    since       TIMESTAMPTZ NOT NULL DEFAULT now()
);
