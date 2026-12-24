-- 043_robinhood_order_intents.sql — one row per Robinhood order attempt (E29.4, D142).
--
-- Written by `arc.broker.robinhood.broker.RobinhoodBroker` BEFORE any place / review
-- call (intent-before-place idempotency), keyed by the attempt's client order id
-- (`arc2.<token>.s<k>`, sent to Robinhood as `ref_id`). Never deleted.
--
-- mode:  'shadow' (date lock or owner switch closed: review only, nothing placed)
--        'live'   (a real place_option_order was sent or is about to be).
-- state: intent    -> written, nothing sent yet
--        reviewed  -> review_option_order answered (review_json set)
--        shadow    -> shadow attempt recorded; no order exists
--        refused   -> refused before place (order_checks, multi-leg refusal, a tick)
--        placed    -> Robinhood answered the place (order_id or approval_id set)
--        ambiguous -> the place call failed with no answer: never re-sent
--        adopted   -> an ambiguous place matched one listed order / approval
--        unknown   -> no match: opens halted until reconcile / the owner resolves it
-- The account number is never stored (the pin lives in ~/.arc/live.env only).
CREATE TABLE IF NOT EXISTS robinhood_order_intents (
    ref_id         TEXT PRIMARY KEY,               -- the attempt's client order id
    mode           TEXT NOT NULL CHECK (mode IN ('shadow', 'live')),
    state          TEXT NOT NULL CHECK (state IN ('intent', 'reviewed', 'shadow', 'refused',
                                                   'placed', 'ambiguous', 'adopted', 'unknown')),
    request_json   TEXT NOT NULL,                  -- legs (OCC + UUID), qty, price, direction
    review_json    TEXT,                           -- the review_option_order answer
    order_id       TEXT,                           -- Robinhood order UUID once known
    approval_id    TEXT,                           -- Robinhood trade approval id (pending)
    detail         TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,                  -- ISO datetime (ET)
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS robinhood_order_intents_order
    ON robinhood_order_intents (order_id);
CREATE INDEX IF NOT EXISTS robinhood_order_intents_approval
    ON robinhood_order_intents (approval_id);
