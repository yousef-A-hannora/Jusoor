-- The daily quality sample (agents/judge): another model reads a few results of an agent and says if they are right.
-- It only reports. Nothing reads these tables to change, delete or approve anything.
CREATE TABLE IF NOT EXISTS analytics.judge_runs (
    day      DATE NOT NULL,
    agent    TEXT NOT NULL,
    model    TEXT NOT NULL,
    judged   INTEGER NOT NULL,                  -- real results; right + wrong + unsure
    correct  INTEGER NOT NULL,
    wrong    INTEGER NOT NULL,
    unsure   INTEGER NOT NULL,
    planted  INTEGER NOT NULL,                  -- results we know are wrong, mixed in to test the judge itself
    caught   INTEGER NOT NULL,                  -- how many of them it called wrong
    status   TEXT NOT NULL CHECK (status IN ('ok', 'low', 'few', 'untrusted')),
    ran_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, agent)
);
CREATE TABLE IF NOT EXISTS analytics.judge_verdicts (
    day      DATE NOT NULL,
    agent    TEXT NOT NULL,
    item     TEXT NOT NULL,                     -- core.enrichments.enrichment_id, analytics.fact_signal.signal_id, or planted-N
    verdict  TEXT NOT NULL CHECK (verdict IN ('right', 'wrong', 'unsure')),
    reason   TEXT NOT NULL,
    shown    JSONB NOT NULL,                    -- what the judge read, so a person can check the judge
    PRIMARY KEY (day, agent, item),
    FOREIGN KEY (day, agent) REFERENCES analytics.judge_runs (day, agent) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS judge_verdicts_item ON analytics.judge_verdicts (agent, item);
