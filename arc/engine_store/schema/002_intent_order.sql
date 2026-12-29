-- 002_intent_order.sql: what an order built from an intent needs (E34.7).

-- The rule checks behind the intent (rule_events ids), the limit prices it may use and when
-- it ends. A shadow intent may leave the last two out: it never becomes an order.
ALTER TABLE intents ADD COLUMN rule_events_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE intents ADD COLUMN band_json TEXT
    CHECK (kind = 'shadow' OR outcome <> 'fired' OR band_json IS NOT NULL);
ALTER TABLE intents ADD COLUMN expires_at TEXT
    CHECK (kind = 'shadow' OR outcome <> 'fired' OR expires_at IS NOT NULL);

-- An order is for its intent's quantity: that is what was signed.
CREATE TRIGGER orders_qty_of_intent BEFORE INSERT ON orders
WHEN NEW.qty <> (SELECT qty FROM intents WHERE id = NEW.intent_id)
BEGIN
    SELECT RAISE(ABORT, 'orders: the quantity is not the one of its intent');
END;

-- A close can only reduce its position. Orders that may still fill count in full: two closes
-- that are each small enough must not add up to a new position the other way. A filled close
-- counts through positions.qty, so its fill and that reduction belong in one transaction.
CREATE TRIGGER orders_close_only_reduces BEFORE INSERT ON orders
WHEN EXISTS (
    SELECT 1 FROM intents i JOIN positions p ON p.id = i.position_id
    WHERE i.id = NEW.intent_id AND NEW.qty + (
        SELECT ifnull(sum(o.qty), 0) FROM orders o JOIN intents c ON c.id = o.intent_id
        WHERE c.position_id = p.id AND o.state IN ('approved', 'submitted', 'partially_filled')
    ) > p.qty
)
BEGIN
    SELECT RAISE(ABORT, 'orders: this close and those still working exceed the position');
END;
