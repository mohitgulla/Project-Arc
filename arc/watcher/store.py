"""``rule_events``: the watcher's log of rule state changes (migration 045, E31.2)."""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic reads it at runtime
import json
import uuid
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from arc.rules.evaluate import Decision, HeldBy, Outcome  # noqa: TC001 - as below
from arc.rules.models import Side  # noqa: TC001 - pydantic reads it at runtime
from arc.utils.timestamps import from_db, to_db

if TYPE_CHECKING:
    import sqlite3

__all__ = ["RuleEvent", "RuleEventRepo", "Wake"]

Wake = Literal["bar", "legs", "silence"]


def _event_id() -> str:
    return f"re-{uuid.uuid4().hex[:16]}"


class RuleEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(default_factory=_event_id)
    run_id: str
    session: dt.date
    rule: str
    side: Side
    probe: bool
    subject: str
    outcome: Outcome
    held_by: HeldBy | None = None
    unusable: tuple[tuple[str, str], ...] = ()
    triggered: bool = False
    wake: Wake
    data_at: dt.datetime | None = None
    received_at: dt.datetime | None = None
    detected_at: dt.datetime
    decision: Decision | None = None

    @property
    def state(self) -> tuple[object, ...]:
        """What must change for a new row to be written."""
        return (self.outcome, self.held_by, self.unusable)


def _db(at: dt.datetime | None) -> str | None:
    return None if at is None else to_db(at)


def _event(row: sqlite3.Row) -> RuleEvent:
    d = dict(row)
    for key in ("data_at", "received_at", "detected_at"):
        d[key] = from_db(d[key]) if d[key] else None
    d["unusable"] = json.loads(d["unusable"])
    d["decision"] = json.loads(d["decision"]) if d["decision"] else None
    return RuleEvent.model_validate(d)


class RuleEventRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def add(self, e: RuleEvent) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO rule_events
                   (id, run_id, session, rule, side, probe, subject, outcome, held_by, unusable,
                    triggered, wake, data_at, received_at, detected_at, decision)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    e.id,
                    e.run_id,
                    e.session.isoformat(),
                    e.rule,
                    e.side,
                    int(e.probe),
                    e.subject,
                    e.outcome.value,
                    e.held_by.value if e.held_by else None,
                    json.dumps(e.unusable),
                    int(e.triggered),
                    e.wake,
                    _db(e.data_at),
                    _db(e.received_at),
                    to_db(e.detected_at),
                    e.decision.model_dump_json() if e.decision else None,
                ),
            )

    def latest(
        self, rule: str, subject: str, session: dt.date, *, known: bool = False
    ) -> RuleEvent | None:
        """The newest event of that session; *known* skips ``unknown`` ones."""
        row = self.conn.execute(
            """SELECT * FROM rule_events WHERE rule = ? AND subject = ? AND session = ?
               AND (? = 0 OR outcome != 'unknown') ORDER BY rowid DESC LIMIT 1""",
            (rule, subject, session.isoformat(), int(known)),
        ).fetchone()
        return _event(row) if row else None

    def fires(self, rule: str, subject: str) -> list[dt.datetime]:
        """When *rule* triggered on *subject*, over all sessions."""
        rows = self.conn.execute(
            """SELECT detected_at FROM rule_events
               WHERE rule = ? AND subject = ? AND triggered = 1 ORDER BY rowid""",
            (rule, subject),
        ).fetchall()
        return [from_db(r[0]) for r in rows]

    def of_session(self, session: dt.date) -> list[RuleEvent]:
        rows = self.conn.execute(
            "SELECT * FROM rule_events WHERE session = ? ORDER BY rowid", (session.isoformat(),)
        ).fetchall()
        return [_event(r) for r in rows]
