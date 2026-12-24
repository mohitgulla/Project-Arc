-- 044_robinhood_intent_placing.sql — intent state 'placing' (E29.4a, D142).
--
--        placing   -> place_option_order is being sent; committed right before the call.
--                     A row left here (the process died before the answer was stored)
--                     may have a real order: it is resolved by asking Robinhood, never
--                     reported as absent and never re-sent.
--
-- SQLite cannot alter a CHECK, so the table is rebuilt: same columns and rows as 043,
-- in one transaction (a crash mid-way leaves 043's table untouched). The other states
-- are documented in 043.
BEGIN IMMEDIATE;

CREATE TABLE robinhood_order_intents_new (
    ref_id         TEXT PRIMARY KEY,               -- the attempt's client order id
    mode           TEXT NOT NULL CHECK (mode IN ('shadow', 'live')),
    state          TEXT NOT NULL CHECK (state IN ('intent', 'reviewed', 'placing', 'shadow',
                                                   'refused', 'placed', 'ambiguous', 'adopted',
                                                   'unknown')),
    request_json   TEXT NOT NULL,                  -- legs (OCC + UUID), qty, price, direction
    review_json    TEXT,                           -- the review_option_order answer
    order_id       TEXT,                           -- Robinhood order UUID once known
    approval_id    TEXT,                           -- Robinhood trade approval id (pending)
    detail         TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,                  -- ISO datetime (ET)
    updated_at     TEXT NOT NULL
);

INSERT INTO robinhood_order_intents_new
    (ref_id, mode, state, request_json, review_json, order_id, approval_id, detail,
     created_at, updated_at)
SELECT ref_id, mode, state, request_json, review_json, order_id, approval_id, detail,
       created_at, updated_at
FROM robinhood_order_intents;

DROP TABLE robinhood_order_intents;
ALTER TABLE robinhood_order_intents_new RENAME TO robinhood_order_intents;

CREATE INDEX IF NOT EXISTS robinhood_order_intents_order
    ON robinhood_order_intents (order_id);
CREATE INDEX IF NOT EXISTS robinhood_order_intents_approval
    ON robinhood_order_intents (approval_id);

COMMIT;
