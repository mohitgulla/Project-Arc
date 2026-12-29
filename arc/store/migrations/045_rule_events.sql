-- 045_rule_events.sql: the trigger watcher's log (E31.2, D146).
--
-- One row per evaluation that changed a rule's state for one subject (an underlying or an
-- open structure) within a session, plus every would-be trigger. Log only: nothing reads
-- it to trade.
CREATE TABLE IF NOT EXISTS rule_events (
    id           TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,                -- the watcher process
    session      TEXT NOT NULL,                -- ET session date
    rule         TEXT NOT NULL,
    side         TEXT NOT NULL CHECK (side IN ('entry', 'exit')),
    probe        INTEGER NOT NULL CHECK (probe IN (0, 1)),  -- 1 = config/watcher.yaml probe
    subject      TEXT NOT NULL,                -- ticker or open_structures.id
    outcome      TEXT NOT NULL CHECK (outcome IN ('fire', 'no_fire', 'unknown')),
    held_by      TEXT,                         -- cooldown | max_fires_per_session
    unusable     TEXT NOT NULL,                -- JSON [[input, status], ...]
    triggered    INTEGER NOT NULL CHECK (triggered IN (0, 1)),
    wake         TEXT NOT NULL CHECK (wake IN ('bar', 'legs', 'silence')),
    data_at      TEXT,                         -- bar end, or the oldest leg quote
    received_at  TEXT,                         -- when that data reached us
    detected_at  TEXT NOT NULL,                -- when the rule was evaluated
    decision     TEXT                          -- arc.rules.evaluate.Decision; NULL on silence
);
CREATE INDEX IF NOT EXISTS rule_events_state ON rule_events (rule, subject, session);
CREATE INDEX IF NOT EXISTS rule_events_session ON rule_events (session, detected_at);
