"""``robinhood_order_intents``: one row per Robinhood order attempt (E29.4, D142).

The row is written **before** any review/place call (intent-before-place) and moves
to ``placing`` right before the place is sent. A place whose answer was lost is
``ambiguous`` and is never sent again; it is resolved by listing orders/approvals
(``adopted``) or left ``unknown`` (opens halted). An order may exist for any row in
:data:`UNRESOLVED_STATES`. The account number is never stored. Migrations
``043_robinhood_order_intents.sql`` and ``044_robinhood_intent_placing.sql``.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

__all__ = ["UNRESOLVED_STATES", "IntentMode", "IntentRepo", "IntentRow", "IntentState"]

IntentMode = Literal["shadow", "live"]
IntentState = Literal[
    "intent",
    "reviewed",
    "placing",
    "shadow",
    "refused",
    "placed",
    "ambiguous",
    "adopted",
    "unknown",
]
#: A place was (or may have been) sent and its result is not known (E29.4a).
UNRESOLVED_STATES: tuple[IntentState, ...] = ("placing", "ambiguous", "unknown")

_COLS = (
    "ref_id, mode, state, request_json, review_json, order_id, approval_id, detail, "
    "created_at, updated_at"
)


class IntentRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    ref_id: str
    mode: IntentMode
    state: IntentState
    request: dict[str, Any]
    review: dict[str, Any] | None = None
    order_id: str | None = None
    approval_id: str | None = None
    detail: str = ""
    created_at: dt.datetime
    updated_at: dt.datetime

    @property
    def closes(self) -> bool:
        """Every leg closes a position (E34.4); unknown counts as an open."""
        legs = self.request.get("legs") or []
        return bool(legs) and all(leg.get("position_effect") == "close" for leg in legs)


def _row(r: tuple[Any, ...]) -> IntentRow:
    return IntentRow(
        ref_id=r[0],
        mode=r[1],
        state=r[2],
        request=json.loads(r[3]),
        review=None if r[4] is None else json.loads(r[4]),
        order_id=r[5],
        approval_id=r[6],
        detail=r[7] or "",
        created_at=dt.datetime.fromisoformat(r[8]),
        updated_at=dt.datetime.fromisoformat(r[9]),
    )


class IntentRepo:
    """Reads/writes ``robinhood_order_intents``; every write commits at once."""

    def __init__(self, conn: Any) -> None:  # sqlite3.Connection
        self.conn = conn

    def create(
        self, *, ref_id: str, mode: IntentMode, request: dict[str, Any], now: dt.datetime
    ) -> IntentRow:
        """Insert the intent; raises ``sqlite3.IntegrityError`` when *ref_id* exists."""
        at = now.isoformat()
        with self.conn:
            self.conn.execute(
                f"INSERT INTO robinhood_order_intents ({_COLS}) "  # noqa: S608 - fixed columns
                "VALUES (?, ?, 'intent', ?, NULL, NULL, NULL, '', ?, ?)",
                (ref_id, mode, json.dumps(request, sort_keys=True), at, at),
            )
        row = self.get(ref_id)
        assert row is not None  # noqa: S101 - just inserted
        return row

    def update(
        self,
        ref_id: str,
        *,
        state: IntentState,
        now: dt.datetime,
        review: dict[str, Any] | None = None,
        order_id: str | None = None,
        approval_id: str | None = None,
        detail: str | None = None,
        only_unresolved: bool = False,
    ) -> bool:
        """Write the given fields; ``False`` when no row was changed.

        *only_unresolved*: leave the row alone unless it is still in
        :data:`UNRESOLVED_STATES` (a late lookup never overwrites a stored answer).
        """
        sets = ["state = ?", "updated_at = ?"]
        vals: list[Any] = [state, now.isoformat()]
        if review is not None:
            sets.append("review_json = ?")
            vals.append(json.dumps(review, sort_keys=True, default=str))
        if order_id is not None:
            sets.append("order_id = ?")
            vals.append(order_id)
        if approval_id is not None:
            sets.append("approval_id = ?")
            vals.append(approval_id)
        if detail is not None:
            sets.append("detail = ?")
            vals.append(detail[:1000])
        where = "ref_id = ?"
        vals.append(ref_id)
        if only_unresolved:
            where += f" AND state IN ({', '.join('?' for _ in UNRESOLVED_STATES)})"
            vals.extend(UNRESOLVED_STATES)
        with self.conn:
            cur = self.conn.execute(
                f"UPDATE robinhood_order_intents SET {', '.join(sets)} WHERE {where}",  # noqa: S608
                vals,
            )
        return bool(cur.rowcount > 0)

    def get(self, ref_id: str) -> IntentRow | None:
        r = self.conn.execute(
            f"SELECT {_COLS} FROM robinhood_order_intents WHERE ref_id = ?",  # noqa: S608
            (ref_id,),
        ).fetchone()
        return None if r is None else _row(tuple(r))

    def by_order_id(self, order_id: str) -> IntentRow | None:
        r = self.conn.execute(
            f"SELECT {_COLS} FROM robinhood_order_intents WHERE order_id = ?",  # noqa: S608
            (order_id,),
        ).fetchone()
        return None if r is None else _row(tuple(r))

    def by_approval_id(self, approval_id: str) -> IntentRow | None:
        r = self.conn.execute(
            f"SELECT {_COLS} FROM robinhood_order_intents WHERE approval_id = ?",  # noqa: S608
            (approval_id,),
        ).fetchone()
        return None if r is None else _row(tuple(r))

    def adopted_ids(self) -> set[str]:
        """Order and approval ids already bound to an intent (never adopted twice)."""
        rows = self.conn.execute(
            "SELECT order_id, approval_id FROM robinhood_order_intents"
        ).fetchall()
        return {v for r in rows for v in r if v}

    def ref_ids(self) -> set[str]:
        """Every Arc ``ref_id`` (E29.5: a halt cancels only Arc's own orders)."""
        rows = self.conn.execute("SELECT ref_id FROM robinhood_order_intents").fetchall()
        return {str(r[0]) for r in rows}

    def in_state(self, *states: IntentState) -> list[IntentRow]:
        marks = ", ".join("?" for _ in states)
        rows = self.conn.execute(
            f"SELECT {_COLS} FROM robinhood_order_intents WHERE state IN ({marks}) "  # noqa: S608
            "ORDER BY created_at",
            states,
        ).fetchall()
        return [_row(tuple(r)) for r in rows]
