-- 001_engine.sql: the engine's store (E34.5, D201). 15 tables, one file per environment.
--
-- kind: 'shadow', 'paper' or 'live'. A paper file can hold shadow and paper rows, a live file
-- shadow and live rows (triggers *_kind_env). Rows that hang off an intent, order or position
-- repeat its kind and a composite foreign key keeps the two equal.
--
-- Append-only tables refuse UPDATE and DELETE. The others refuse DELETE and allow only the
-- columns named in their trigger to change.
--
-- Times are to_db() UTC text. Money is Decimal text. *_json is compact JSON.

PRAGMA application_id = 1095910213;  -- "ARCE", arc.store.migrate.ENGINE_APPLICATION_ID

CREATE TABLE store_identity (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    env         TEXT NOT NULL CHECK (env IN ('paper', 'live')),
    created_at  TEXT NOT NULL
) STRICT;

-- 1. strategies: one row per version. The hash never changes; the stage may.
CREATE TABLE strategies (
    strategy_id       TEXT NOT NULL,
    strategy_version  INTEGER NOT NULL CHECK (strategy_version >= 1),
    strategy_hash     TEXT NOT NULL UNIQUE,
    spec_json         TEXT NOT NULL,
    stage             TEXT NOT NULL CHECK (stage IN ('shadow', 'paper', 'live')),
    approved_by       TEXT,
    approved_at       TEXT,
    registered_at     TEXT NOT NULL,
    PRIMARY KEY (strategy_id, strategy_version),
    UNIQUE (strategy_id, strategy_version, strategy_hash),
    CHECK ((approved_by IS NULL) = (approved_at IS NULL)),
    CHECK (stage = 'shadow' OR approved_by IS NOT NULL)
) STRICT;

-- 2. daily_inputs: every reading of a daily value. A correction is a later row.
CREATE TABLE daily_inputs (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    symbol      TEXT NOT NULL,             -- '' when the input has none (Fed, CPI dates)
    value       REAL,
    value_date  TEXT,
    source      TEXT NOT NULL,
    data_at     TEXT NOT NULL,             -- what moment the value describes
    fetched_at  TEXT NOT NULL,             -- when we read it
    CHECK ((value IS NULL) <> (value_date IS NULL))
) STRICT;
CREATE INDEX daily_inputs_latest ON daily_inputs (name, symbol, fetched_at);

-- 3. rule_events: one row per check of one rule.
CREATE TABLE rule_events (
    id                INTEGER PRIMARY KEY,
    at                TEXT NOT NULL,       -- the minute that was evaluated
    strategy_id       TEXT NOT NULL,
    strategy_version  INTEGER NOT NULL,
    strategy_hash     TEXT NOT NULL,
    role              TEXT NOT NULL CHECK (role IN ('entry', 'exit', 'tracked')),
    rule              TEXT NOT NULL,
    position_id       TEXT REFERENCES positions (id),
    result            TEXT NOT NULL CHECK (result IN ('pass', 'fail', 'unknown')),
    reason            TEXT,
    value             REAL,
    threshold         REAL,
    distance          REAL,                -- signed; above zero = on the passing side
    changed           INTEGER NOT NULL CHECK (changed IN (0, 1)),
    only_blocker      INTEGER NOT NULL CHECK (only_blocker IN (0, 1)),
    inputs_json       TEXT NOT NULL,
    FOREIGN KEY (strategy_id, strategy_version, strategy_hash)
        REFERENCES strategies (strategy_id, strategy_version, strategy_hash),
    CHECK (result <> 'unknown' OR reason IS NOT NULL),
    CHECK ((role = 'exit') = (position_id IS NOT NULL)),
    CHECK (only_blocker = 0 OR (role = 'entry' AND result <> 'pass'))
) STRICT;
CREATE UNIQUE INDEX rule_events_once ON rule_events
    (strategy_id, strategy_version, rule, at, role, ifnull(position_id, ''));

-- 4. rule_minutes: the same checks counted per session.
CREATE TABLE rule_minutes (
    strategy_id       TEXT NOT NULL,
    strategy_version  INTEGER NOT NULL,
    strategy_hash     TEXT NOT NULL,
    session           TEXT NOT NULL,       -- ET date
    role              TEXT NOT NULL CHECK (role IN ('entry', 'exit', 'tracked')),
    rule              TEXT NOT NULL,
    passed            INTEGER NOT NULL CHECK (passed >= 0),
    failed            INTEGER NOT NULL CHECK (failed >= 0),
    unknown           INTEGER NOT NULL CHECK (unknown >= 0),
    only_blocker      INTEGER NOT NULL CHECK (only_blocker >= 0),
    PRIMARY KEY (strategy_id, strategy_version, session, role, rule),
    FOREIGN KEY (strategy_id, strategy_version, strategy_hash)
        REFERENCES strategies (strategy_id, strategy_version, strategy_hash)
) STRICT, WITHOUT ROWID;

-- 5. intents: one planned open per strategy, kind and entry window; any number of closes.
CREATE TABLE intents (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL CHECK (kind IN ('shadow', 'paper', 'live')),
    strategy_id       TEXT NOT NULL,
    strategy_version  INTEGER NOT NULL,
    strategy_hash     TEXT NOT NULL,
    action            TEXT NOT NULL CHECK (action IN ('open', 'close')),
    window            TEXT,                -- entry window key; opens only
    position_id       TEXT,                -- the position to reduce; closes only
    outcome           TEXT NOT NULL CHECK (outcome IN ('fired', 'blocked', 'skipped')),
    blockers_json     TEXT NOT NULL,
    reason            TEXT,                -- why skipped (missed, no quote) or why closing
    legs_json         TEXT NOT NULL,
    quotes_json       TEXT NOT NULL,
    qty               INTEGER CHECK (qty >= 1),
    created_at        TEXT NOT NULL,
    UNIQUE (id, kind),
    UNIQUE (id, kind, strategy_id, strategy_version, strategy_hash),
    FOREIGN KEY (strategy_id, strategy_version, strategy_hash)
        REFERENCES strategies (strategy_id, strategy_version, strategy_hash),
    FOREIGN KEY (position_id, kind, strategy_id, strategy_version, strategy_hash)
        REFERENCES positions (id, kind, strategy_id, strategy_version, strategy_hash),
    CHECK ((action = 'close') = (position_id IS NOT NULL)),
    CHECK ((action = 'open') = (window IS NOT NULL)),
    CHECK (outcome <> 'skipped' OR reason IS NOT NULL),
    CHECK (outcome = 'skipped' OR qty IS NOT NULL)
) STRICT;
CREATE UNIQUE INDEX intents_one_open_per_window ON intents
    (kind, strategy_id, strategy_version, window) WHERE action = 'open';
CREATE INDEX intents_time ON intents (kind, created_at);

-- 6. gate_decisions
CREATE TABLE gate_decisions (
    id               TEXT PRIMARY KEY,
    intent_id        TEXT NOT NULL,
    kind             TEXT NOT NULL,
    payload_hash     TEXT NOT NULL,
    passed           INTEGER NOT NULL CHECK (passed IN (0, 1)),
    violations_json  TEXT NOT NULL,
    token            TEXT,
    inputs_json      TEXT NOT NULL,
    at               TEXT NOT NULL,
    UNIQUE (id, intent_id, payload_hash),
    FOREIGN KEY (intent_id, kind) REFERENCES intents (id, kind),
    CHECK (passed = 1 OR token IS NULL),
    CHECK (kind <> 'shadow' OR token IS NULL)
) STRICT;
CREATE INDEX gate_decisions_intent ON gate_decisions (intent_id);
CREATE INDEX gate_decisions_time ON gate_decisions (kind, at);

-- 7. approvals: real orders only. A standing approval still writes one row per order.
CREATE TABLE approvals (
    id            TEXT PRIMARY KEY,
    intent_id     TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('paper', 'live')),
    payload_hash  TEXT NOT NULL,
    decision      TEXT NOT NULL CHECK (decision IN ('approved', 'rejected', 'expired')),
    approver      TEXT NOT NULL,
    via           TEXT NOT NULL CHECK (via IN ('button', 'standing', 'timeout')),
    at            TEXT NOT NULL,
    UNIQUE (id, intent_id, payload_hash),
    FOREIGN KEY (intent_id, kind) REFERENCES intents (id, kind)
) STRICT;
CREATE INDEX approvals_intent ON approvals (intent_id);
CREATE INDEX approvals_time ON approvals (kind, at);

-- 8. orders: a shadow trade never has one.
CREATE TABLE orders (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL CHECK (kind IN ('paper', 'live')),
    strategy_id       TEXT NOT NULL,
    strategy_version  INTEGER NOT NULL,
    strategy_hash     TEXT NOT NULL,
    intent_id         TEXT NOT NULL,
    gate_decision_id  TEXT NOT NULL,
    approval_id       TEXT NOT NULL,
    payload_hash      TEXT NOT NULL,
    step              INTEGER NOT NULL CHECK (step >= 0),
    client_order_id   TEXT NOT NULL UNIQUE,
    broker_order_id   TEXT UNIQUE,
    limit_price       TEXT NOT NULL,
    qty               INTEGER NOT NULL CHECK (qty >= 1),
    state             TEXT NOT NULL CHECK (state IN ('approved', 'submitted',
                          'partially_filled', 'filled', 'cancelled', 'rejected', 'expired')),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (id, kind, intent_id),
    FOREIGN KEY (intent_id, kind, strategy_id, strategy_version, strategy_hash)
        REFERENCES intents (id, kind, strategy_id, strategy_version, strategy_hash),
    FOREIGN KEY (gate_decision_id, intent_id, payload_hash)
        REFERENCES gate_decisions (id, intent_id, payload_hash),
    FOREIGN KEY (approval_id, intent_id, payload_hash)
        REFERENCES approvals (id, intent_id, payload_hash)
) STRICT;
CREATE INDEX orders_state ON orders (kind, state);
CREATE INDEX orders_intent ON orders (intent_id);

CREATE TRIGGER orders_need_pass_and_approval BEFORE INSERT ON orders
WHEN NOT EXISTS (SELECT 1 FROM gate_decisions WHERE id = NEW.gate_decision_id AND passed = 1)
  OR NOT EXISTS (SELECT 1 FROM approvals WHERE id = NEW.approval_id AND decision = 'approved')
BEGIN
    SELECT RAISE(ABORT, 'orders: needs a passed gate decision and an approval');
END;

-- 9. order_events
CREATE TABLE order_events (
    id           INTEGER PRIMARY KEY,
    order_id     TEXT NOT NULL REFERENCES orders (id),
    from_state   TEXT NOT NULL,
    to_state     TEXT NOT NULL,
    actor        TEXT NOT NULL,
    detail_json  TEXT NOT NULL,
    at           TEXT NOT NULL,
    UNIQUE (order_id, to_state, at)
) STRICT;

-- 10. fills: one row per leg. A real fill has an order and the broker's reference. A shadow
-- fill has the quote and all three modelled prices; `price` is the strategy's own model.
CREATE TABLE fills (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('shadow', 'paper', 'live')),
    intent_id   TEXT NOT NULL,
    order_id    TEXT,
    broker_ref  TEXT UNIQUE,
    occ_symbol  TEXT NOT NULL,
    side        TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    qty         INTEGER NOT NULL CHECK (qty >= 1),
    price       TEXT NOT NULL,
    price_mid   TEXT,
    price_25    TEXT,
    price_50    TEXT,
    fee         TEXT NOT NULL,
    quote_json  TEXT,
    at          TEXT NOT NULL,
    FOREIGN KEY (intent_id, kind) REFERENCES intents (id, kind),
    FOREIGN KEY (order_id, kind, intent_id) REFERENCES orders (id, kind, intent_id),
    CHECK ((kind = 'shadow') = (order_id IS NULL)),
    CHECK ((kind = 'shadow') = (broker_ref IS NULL)),
    CHECK (kind <> 'shadow' OR (price_mid IS NOT NULL AND price_25 IS NOT NULL
                                AND price_50 IS NOT NULL AND quote_json IS NOT NULL))
) STRICT;
CREATE INDEX fills_time ON fills (kind, at);
CREATE INDEX fills_intent ON fills (intent_id);

-- 11. positions
CREATE TABLE positions (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL CHECK (kind IN ('shadow', 'paper', 'live')),
    strategy_id       TEXT NOT NULL,
    strategy_version  INTEGER NOT NULL,
    strategy_hash     TEXT NOT NULL,
    intent_id         TEXT NOT NULL UNIQUE,  -- the open that made it
    legs_json         TEXT NOT NULL,
    qty               INTEGER NOT NULL CHECK (qty >= 0),  -- still open
    entry_price       TEXT NOT NULL,         -- net per share; a credit is negative
    settlement        TEXT NOT NULL CHECK (settlement IN ('flat_by', 'cash_settle')),
    expiry            TEXT NOT NULL,
    opened_at         TEXT NOT NULL,
    closed_at         TEXT,
    exit_reason       TEXT,
    UNIQUE (id, kind),
    UNIQUE (id, kind, strategy_id, strategy_version, strategy_hash),
    FOREIGN KEY (intent_id, kind, strategy_id, strategy_version, strategy_hash)
        REFERENCES intents (id, kind, strategy_id, strategy_version, strategy_hash),
    CHECK ((closed_at IS NULL) = (qty > 0)),
    CHECK ((closed_at IS NULL) = (exit_reason IS NULL))
) STRICT;
CREATE INDEX positions_open ON positions (kind, closed_at);

-- 12. marks
CREATE TABLE marks (
    id           INTEGER PRIMARY KEY,
    position_id  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    at           TEXT NOT NULL,
    daily        INTEGER NOT NULL CHECK (daily IN (0, 1)),
    bid          TEXT NOT NULL,
    ask          TEXT NOT NULL,
    mid          TEXT NOT NULL,
    pnl          TEXT NOT NULL,
    underlying   TEXT,
    FOREIGN KEY (position_id, kind) REFERENCES positions (id, kind),
    UNIQUE (position_id, at, daily)
) STRICT;

-- 13. ledger: signed cash and contract moves. A balance is always a sum.
CREATE TABLE ledger (
    id                INTEGER PRIMARY KEY,
    kind              TEXT NOT NULL CHECK (kind IN ('shadow', 'paper', 'live')),
    strategy_id       TEXT NOT NULL,
    strategy_version  INTEGER NOT NULL,
    strategy_hash     TEXT NOT NULL,
    entry             TEXT NOT NULL CHECK (entry IN
                          ('deposit', 'trade', 'fee', 'settlement', 'adjustment')),
    cash              TEXT NOT NULL,
    occ_symbol        TEXT,
    contracts         INTEGER NOT NULL,
    position_id       TEXT,
    ref               TEXT NOT NULL,         -- what caused it; the same cause is booked once
    at                TEXT NOT NULL,
    UNIQUE (kind, ref),
    FOREIGN KEY (strategy_id, strategy_version, strategy_hash)
        REFERENCES strategies (strategy_id, strategy_version, strategy_hash),
    FOREIGN KEY (position_id, kind, strategy_id, strategy_version, strategy_hash)
        REFERENCES positions (id, kind, strategy_id, strategy_version, strategy_hash),
    CHECK (contracts = 0 OR occ_symbol IS NOT NULL)
) STRICT;
CREATE INDEX ledger_strategy ON ledger (kind, strategy_id, strategy_version);

-- 14. halts: the audit store's columns, so arc.store.repos.HaltRepo and
-- arc.gate.halt.HaltSwitch work on both. origin_id: the id in the audit store of a copied halt.
CREATE TABLE halts (
    id            TEXT PRIMARY KEY,
    at            TEXT NOT NULL,
    cleared_at    TEXT,
    reason        TEXT NOT NULL,
    actor         TEXT NOT NULL,
    run_id        TEXT,
    cleared_by    TEXT,
    kind          TEXT NOT NULL CHECK (kind IN ('manual', 'daily_loss')),
    session_date  TEXT,
    scope         TEXT NOT NULL CHECK (scope IN ('all', 'opens')),
    origin_id     TEXT UNIQUE,
    CHECK ((cleared_at IS NULL) = (cleared_by IS NULL))
) STRICT;
CREATE INDEX halts_active ON halts (cleared_at);

CREATE TRIGGER halts_only_clear BEFORE UPDATE ON halts
WHEN OLD.cleared_at IS NOT NULL OR NEW.cleared_at IS NULL
  OR NEW.id IS NOT OLD.id OR NEW.at IS NOT OLD.at OR NEW.reason IS NOT OLD.reason
  OR NEW.actor IS NOT OLD.actor OR NEW.run_id IS NOT OLD.run_id OR NEW.kind IS NOT OLD.kind
  OR NEW.session_date IS NOT OLD.session_date OR NEW.scope IS NOT OLD.scope
  OR NEW.origin_id IS NOT OLD.origin_id
BEGIN
    SELECT RAISE(ABORT, 'halts: an active halt can only be cleared, once');
END;

-- 15. events: heartbeats, alerts, reconcile and expiry notes.
CREATE TABLE events (
    id         INTEGER PRIMARY KEY,
    at         TEXT NOT NULL,
    type       TEXT NOT NULL,
    severity   TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'failed')),
    message    TEXT NOT NULL,
    data_json  TEXT NOT NULL
) STRICT;
CREATE INDEX events_type ON events (type, at);

-- Which columns may change on the tables that are not append-only ---------------------------
CREATE TRIGGER strategies_only_stage BEFORE UPDATE ON strategies
WHEN NEW.strategy_id IS NOT OLD.strategy_id OR NEW.strategy_version IS NOT OLD.strategy_version
  OR NEW.strategy_hash IS NOT OLD.strategy_hash OR NEW.spec_json IS NOT OLD.spec_json
  OR NEW.registered_at IS NOT OLD.registered_at
BEGIN
    SELECT RAISE(ABORT, 'strategies: a version is frozen; only its stage may change');
END;

CREATE TRIGGER rule_minutes_only_count_up BEFORE UPDATE ON rule_minutes
WHEN NEW.strategy_id IS NOT OLD.strategy_id OR NEW.strategy_version IS NOT OLD.strategy_version
  OR NEW.strategy_hash IS NOT OLD.strategy_hash OR NEW.session IS NOT OLD.session
  OR NEW.role IS NOT OLD.role OR NEW.rule IS NOT OLD.rule
  OR NEW.passed < OLD.passed OR NEW.failed < OLD.failed OR NEW.unknown < OLD.unknown
  OR NEW.only_blocker < OLD.only_blocker
BEGIN
    SELECT RAISE(ABORT, 'rule_minutes: counts only go up');
END;

CREATE TRIGGER orders_only_progress BEFORE UPDATE ON orders
WHEN NEW.id IS NOT OLD.id OR NEW.kind IS NOT OLD.kind OR NEW.strategy_id IS NOT OLD.strategy_id
  OR NEW.strategy_version IS NOT OLD.strategy_version
  OR NEW.strategy_hash IS NOT OLD.strategy_hash OR NEW.intent_id IS NOT OLD.intent_id
  OR NEW.gate_decision_id IS NOT OLD.gate_decision_id OR NEW.approval_id IS NOT OLD.approval_id
  OR NEW.payload_hash IS NOT OLD.payload_hash OR NEW.step IS NOT OLD.step
  OR NEW.client_order_id IS NOT OLD.client_order_id OR NEW.limit_price IS NOT OLD.limit_price
  OR NEW.qty IS NOT OLD.qty OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.broker_order_id IS NOT NULL AND NEW.broker_order_id IS NOT OLD.broker_order_id)
BEGIN
    SELECT RAISE(ABORT, 'orders: only the state and a first broker id may change');
END;

CREATE TRIGGER positions_only_reduce BEFORE UPDATE ON positions
WHEN OLD.closed_at IS NOT NULL OR NEW.qty >= OLD.qty
  OR NEW.id IS NOT OLD.id OR NEW.kind IS NOT OLD.kind OR NEW.strategy_id IS NOT OLD.strategy_id
  OR NEW.strategy_version IS NOT OLD.strategy_version
  OR NEW.strategy_hash IS NOT OLD.strategy_hash OR NEW.intent_id IS NOT OLD.intent_id
  OR NEW.legs_json IS NOT OLD.legs_json OR NEW.entry_price IS NOT OLD.entry_price
  OR NEW.settlement IS NOT OLD.settlement OR NEW.expiry IS NOT OLD.expiry
  OR NEW.opened_at IS NOT OLD.opened_at
BEGIN
    SELECT RAISE(ABORT, 'positions: an open position can only get smaller');
END;

-- A row of the other environment is refused (the rest follow through their foreign keys) -----
CREATE TRIGGER intents_kind_env BEFORE INSERT ON intents
WHEN NEW.kind <> 'shadow' AND NEW.kind IS NOT (SELECT env FROM store_identity WHERE id = 1)
BEGIN SELECT RAISE(ABORT, 'intents: this kind belongs to the other environment'); END;
CREATE TRIGGER ledger_kind_env BEFORE INSERT ON ledger
WHEN NEW.kind <> 'shadow' AND NEW.kind IS NOT (SELECT env FROM store_identity WHERE id = 1)
BEGIN SELECT RAISE(ABORT, 'ledger: this kind belongs to the other environment'); END;

-- Append-only -------------------------------------------------------------------------------
CREATE TRIGGER store_identity_no_update BEFORE UPDATE ON store_identity
BEGIN SELECT RAISE(ABORT, 'store_identity is written once'); END;
CREATE TRIGGER store_identity_no_delete BEFORE DELETE ON store_identity
BEGIN SELECT RAISE(ABORT, 'store_identity is written once'); END;
CREATE TRIGGER daily_inputs_no_update BEFORE UPDATE ON daily_inputs
BEGIN SELECT RAISE(ABORT, 'daily_inputs is append-only'); END;
CREATE TRIGGER daily_inputs_no_delete BEFORE DELETE ON daily_inputs
BEGIN SELECT RAISE(ABORT, 'daily_inputs is append-only'); END;
CREATE TRIGGER rule_events_no_update BEFORE UPDATE ON rule_events
BEGIN SELECT RAISE(ABORT, 'rule_events is append-only'); END;
CREATE TRIGGER rule_events_no_delete BEFORE DELETE ON rule_events
BEGIN SELECT RAISE(ABORT, 'rule_events is append-only'); END;
CREATE TRIGGER intents_no_update BEFORE UPDATE ON intents
BEGIN SELECT RAISE(ABORT, 'intents is append-only'); END;
CREATE TRIGGER intents_no_delete BEFORE DELETE ON intents
BEGIN SELECT RAISE(ABORT, 'intents is append-only'); END;
CREATE TRIGGER gate_decisions_no_update BEFORE UPDATE ON gate_decisions
BEGIN SELECT RAISE(ABORT, 'gate_decisions is append-only'); END;
CREATE TRIGGER gate_decisions_no_delete BEFORE DELETE ON gate_decisions
BEGIN SELECT RAISE(ABORT, 'gate_decisions is append-only'); END;
CREATE TRIGGER approvals_no_update BEFORE UPDATE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals is append-only'); END;
CREATE TRIGGER approvals_no_delete BEFORE DELETE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals is append-only'); END;
CREATE TRIGGER order_events_no_update BEFORE UPDATE ON order_events
BEGIN SELECT RAISE(ABORT, 'order_events is append-only'); END;
CREATE TRIGGER order_events_no_delete BEFORE DELETE ON order_events
BEGIN SELECT RAISE(ABORT, 'order_events is append-only'); END;
CREATE TRIGGER fills_no_update BEFORE UPDATE ON fills
BEGIN SELECT RAISE(ABORT, 'fills is append-only'); END;
CREATE TRIGGER fills_no_delete BEFORE DELETE ON fills
BEGIN SELECT RAISE(ABORT, 'fills is append-only'); END;
CREATE TRIGGER marks_no_update BEFORE UPDATE ON marks
BEGIN SELECT RAISE(ABORT, 'marks is append-only'); END;
CREATE TRIGGER marks_no_delete BEFORE DELETE ON marks
BEGIN SELECT RAISE(ABORT, 'marks is append-only'); END;
CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;
CREATE TRIGGER events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events is append-only'); END;

-- Never deleted -----------------------------------------------------------------------------
CREATE TRIGGER strategies_no_delete BEFORE DELETE ON strategies
BEGIN SELECT RAISE(ABORT, 'strategies rows are never deleted'); END;
CREATE TRIGGER rule_minutes_no_delete BEFORE DELETE ON rule_minutes
BEGIN SELECT RAISE(ABORT, 'rule_minutes rows are never deleted'); END;
CREATE TRIGGER orders_no_delete BEFORE DELETE ON orders
BEGIN SELECT RAISE(ABORT, 'orders rows are never deleted'); END;
CREATE TRIGGER positions_no_delete BEFORE DELETE ON positions
BEGIN SELECT RAISE(ABORT, 'positions rows are never deleted'); END;
CREATE TRIGGER halts_no_delete BEFORE DELETE ON halts
BEGIN SELECT RAISE(ABORT, 'halts rows are never deleted'); END;
