-- 046_halt_positions.sql: the positions a halt freezes (E34.4).
--
-- A reconcile mismatch stops new opens and freezes only the structures whose holdings are
-- in doubt. A frozen structure sends no exit until the owner clears the halt: a row counts
-- only while its halt is active, so nothing else can unfreeze it. Existing halts are not
-- changed.
CREATE TABLE IF NOT EXISTS halt_positions (
    halt_id       TEXT NOT NULL REFERENCES halts(id),
    structure_id  TEXT NOT NULL,             -- open_structures.id
    reason        TEXT NOT NULL,
    at            TEXT NOT NULL,             -- UTC ISO-8601
    run_id        TEXT,
    PRIMARY KEY (halt_id, structure_id)
);

CREATE TRIGGER IF NOT EXISTS halt_positions_no_update
BEFORE UPDATE ON halt_positions
BEGIN
    SELECT RAISE(ABORT, 'halt_positions: rows are never changed');
END;

CREATE TRIGGER IF NOT EXISTS halt_positions_no_delete
BEFORE DELETE ON halt_positions
BEGIN
    SELECT RAISE(ABORT, 'halt_positions: rows are never deleted');
END;
