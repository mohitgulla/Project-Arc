"""Small repositories over the engine's store (E34.5).

* A write method joins the caller's transaction (:func:`write_txn`), or makes its own.
* A list or sum over trades takes ``kind`` as a required keyword, so shadow, paper and live
  rows are never pooled by leaving something out. A lookup by one id needs no kind.
* Halts use :class:`arc.store.repos.HaltRepo` and :class:`arc.gate.halt.HaltSwitch`: the
  ``halts`` table has the same columns as the audit store's, and the owner-only rule for
  clearing stays in one place.
"""

from __future__ import annotations

import contextlib
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog

from arc.engine_store.models import (
    Approval,
    DailyInput,
    Event,
    Fill,
    GateResult,
    Intent,
    LedgerEntry,
    Mark,
    Order,
    OrderChange,
    Position,
    Row,
    RuleEvent,
    RuleMinutes,
    Stage,
    Strategy,
    TradeKind,
)
from arc.models import OrderState
from arc.store.order_state import validate_transition
from arc.utils.timestamps import to_db

if TYPE_CHECKING:
    import datetime as dt
    import sqlite3
    from collections.abc import Iterable, Iterator, Sequence

log = structlog.get_logger(__name__)

__all__ = [
    "ApprovalRepo",
    "DailyInputRepo",
    "EventRepo",
    "FillRepo",
    "GateResultRepo",
    "IntentRepo",
    "LedgerRepo",
    "MarkRepo",
    "OrderRepo",
    "PositionRepo",
    "RuleRepo",
    "StrategyChangedError",
    "StrategyRepo",
    "write_txn",
]


class StrategyChangedError(ValueError):
    """A strategy version is registered with another hash; it needs a new version."""


@contextlib.contextmanager
def write_txn(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction; joins the caller's if one is open.

    ``BEGIN IMMEDIATE`` takes the write lock before the first read. A second writer then
    waits (busy timeout) instead of failing halfway with "database is locked".
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def insert(conn: sqlite3.Connection, row: Row, *, or_skip: bool = False) -> int | None:
    """Insert one row; its rowid, or None when ``or_skip`` met an existing one."""
    values = row.to_row()
    if "id" in values and values["id"] is None:
        del values["id"]
    names, marks = ", ".join(values), ", ".join("?" * len(values))
    skip = " ON CONFLICT DO NOTHING" if or_skip else ""
    sql = f"INSERT INTO {row.table} ({names}) VALUES ({marks}){skip}"  # noqa: S608 - our names
    cur = conn.execute(sql, tuple(values.values()))
    return cur.lastrowid if cur.rowcount == 1 else None


class _Repo[R: Row]:
    model: type[R]

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def _add(self, row: R) -> None:
        with write_txn(self.conn):
            insert(self.conn, row)

    def _one(self, where: str, *args: Any) -> R | None:
        rows = self._many(f"{where} LIMIT 1", *args)
        return rows[0] if rows else None

    def _many(self, where: str, *args: Any) -> list[R]:
        sql = f"SELECT * FROM {self.model.table} WHERE {where}"  # noqa: S608 - our own text
        return [self.model.from_row(r) for r in self.conn.execute(sql, args)]

    def _of_kind(
        self,
        kind: TradeKind,
        order_by: str,
        since: dt.datetime | None = None,
        extra: str = "",
        args: Sequence[Any] = (),
    ) -> list[R]:
        column = order_by.split(",")[0]
        bound = "" if since is None else f" AND {column} >= ?"
        given = (TradeKind(kind).value, *(() if since is None else (to_db(since),)), *args)
        return self._many(f"kind = ?{bound}{extra} ORDER BY {order_by}", *given)


class StrategyRepo(_Repo[Strategy]):
    model = Strategy

    def register(self, strategy: Strategy) -> None:
        """Add a version. The same version again is a no-op, with another hash an error."""
        with write_txn(self.conn):
            old = self.get(strategy.strategy_id, strategy.strategy_version)
            if old is None:
                insert(self.conn, strategy)
            elif old.strategy_hash != strategy.strategy_hash:
                msg = (
                    f"{strategy.strategy_id} v{strategy.strategy_version} is registered as "
                    f"{old.strategy_hash[:12]}, not {strategy.strategy_hash[:12]}: "
                    "a changed strategy needs a new version"
                )
                raise StrategyChangedError(msg)

    def get(self, strategy_id: str, version: int) -> Strategy | None:
        return self._one("strategy_id = ? AND strategy_version = ?", strategy_id, version)

    def all(self) -> list[Strategy]:
        return self._many("1 ORDER BY strategy_id, strategy_version")

    def set_stage(
        self, strategy_id: str, version: int, stage: Stage, *, approved_by: str, now: dt.datetime
    ) -> None:
        """Move a version to another stage; the change is kept in ``events``."""
        with write_txn(self.conn):
            old = self.get(strategy_id, version)
            if old is None:
                msg = f"unknown strategy {strategy_id} v{version}"
                raise ValueError(msg)
            new = Strategy.model_validate(
                {**dict(old), "stage": stage, "approved_by": approved_by, "approved_at": now}
            )
            self.conn.execute(
                "UPDATE strategies SET stage = ?, approved_by = ?, approved_at = ? "
                "WHERE strategy_id = ? AND strategy_version = ?",
                (new.stage.value, new.approved_by, to_db(now), strategy_id, version),
            )
            change = {"from": old.stage.value, "to": new.stage.value, "by": approved_by}
            note = f"{strategy_id} v{version}: {old.stage.value} -> {new.stage.value}"
            EventRepo(self.conn).add(Event(at=now, type="strategy.stage", message=note,
                                           data=change))  # fmt: skip


def _reading_of(r: DailyInput) -> tuple[str, str, str, dt.datetime]:
    return r.name, r.symbol, r.source, r.data_at


class DailyInputRepo(_Repo[DailyInput]):
    model = DailyInput

    def add(self, row: DailyInput) -> None:
        self._add(row)

    def add_new(self, rows: Sequence[DailyInput]) -> int:
        """Store the rows that say something new, in one transaction; how many there were.

        A row is old when the last one of the same name, symbol, source and ``data_at`` has the
        same value. A changed value is a second row: the first stays, as what we then knew.
        """
        if not rows:
            return 0
        with write_txn(self.conn):
            stored = self.known(
                as_of=max(r.fetched_at for r in rows), since=min(r.data_at for r in rows),
                until=max(r.data_at for r in rows),
            )  # fmt: skip
            have = {_reading_of(r): (r.value, r.value_date) for r in stored}
            new = [r for r in rows if have.get(_reading_of(r)) != (r.value, r.value_date)]
            for r in new:
                insert(self.conn, r)
        return len(new)

    def known(
        self, *, as_of: dt.datetime, since: dt.datetime, until: dt.datetime | None = None
    ) -> list[DailyInput]:
        """The last reading of every value and source that was known at *as_of*, oldest first."""
        rows = self._many(
            "fetched_at <= ? AND data_at >= ? AND data_at <= ? ORDER BY data_at, fetched_at, id",
            to_db(as_of), to_db(since), to_db(until or as_of),
        )  # fmt: skip
        return list({_reading_of(r): r for r in rows}.values())

    def latest(self, name: str, *, symbol: str = "", as_of: dt.datetime) -> DailyInput | None:
        """The newest reading that was known at *as_of*, so a replay sees what we saw."""
        return self._one(
            "name = ? AND symbol = ? AND fetched_at <= ? AND data_at <= ? "
            "ORDER BY data_at DESC, fetched_at DESC, id DESC",
            name, symbol, to_db(as_of), to_db(as_of),
        )  # fmt: skip


class RuleRepo(_Repo[RuleEvent]):
    model = RuleEvent

    def log(self, checks: Iterable[RuleEvent]) -> int:
        """Store checks and count them in ``rule_minutes``, in one transaction.

        A check that is already stored (same strategy, rule, minute, position) is skipped and
        not counted again, so a restart or a repeated bar is harmless. Returns the new rows.
        """
        new = 0
        with write_txn(self.conn):
            for c in checks:
                if insert(self.conn, c, or_skip=True) is None:
                    continue
                new += 1
                self.conn.execute(
                    """INSERT INTO rule_minutes (strategy_id, strategy_version, strategy_hash,
                           session, role, rule, passed, failed, unknown, only_blocker)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT DO UPDATE SET passed = passed + excluded.passed,
                           failed = failed + excluded.failed,
                           unknown = unknown + excluded.unknown,
                           only_blocker = only_blocker + excluded.only_blocker""",
                    (c.strategy_id, c.strategy_version, c.strategy_hash, c.at.date().isoformat(),
                     c.role, c.rule, c.result == "pass", c.result == "fail",
                     c.result == "unknown", c.only_blocker),
                )  # fmt: skip
        return new

    def checks(
        self, strategy_id: str, version: int, rule: str, *, since: dt.datetime, until: dt.datetime
    ) -> list[RuleEvent]:
        """One rule's checks in [since, until], oldest first."""
        return self._many(
            "strategy_id = ? AND strategy_version = ? AND rule = ? AND at BETWEEN ? AND ? "
            "ORDER BY at",
            strategy_id, version, rule, to_db(since), to_db(until),
        )  # fmt: skip

    def last(
        self, strategy_id: str, version: int, rule: str, *, position_id: str | None = None
    ) -> RuleEvent | None:
        """A rule's newest check, for a restart or a "now" view."""
        return self._one(
            "strategy_id = ? AND strategy_version = ? AND rule = ? AND position_id IS ? "
            "ORDER BY at DESC",
            strategy_id, version, rule, position_id,
        )  # fmt: skip

    def minutes(self, session: dt.date) -> list[RuleMinutes]:
        rows = self.conn.execute(
            "SELECT * FROM rule_minutes WHERE session = ? "
            "ORDER BY strategy_id, strategy_version, role, rule",
            (session.isoformat(),),
        )
        return [RuleMinutes.from_row(r) for r in rows]


class IntentRepo(_Repo[Intent]):
    model = Intent

    def add(self, intent: Intent) -> None:
        """A second open for the same window raises ``sqlite3.IntegrityError``.

        Refused with ``ValueError``: a fired close that would do more than reduce its open
        position, and a rule event of another strategy version or position.
        """
        with write_txn(self.conn):
            if intent.action == "close" and intent.outcome == "fired":
                pos = PositionRepo(self.conn).get(intent.position_id or "")
                why = "no such position" if pos is None else pos.close_problem(intent)
                if why is not None:
                    msg = f"close refused: {why}"
                    raise ValueError(msg)
            for event_id in intent.rule_events:
                if not self._own_rule_event(intent, event_id):
                    msg = f"rule event {event_id} does not belong to this intent"
                    raise ValueError(msg)
            insert(self.conn, intent)

    def _own_rule_event(self, intent: Intent, event_id: int) -> bool:
        found = self.conn.execute(
            "SELECT 1 FROM rule_events WHERE id = ? AND strategy_id = ? "
            "AND strategy_version = ? AND position_id IS ?",
            (event_id, intent.strategy_id, intent.strategy_version, intent.position_id),
        )
        return found.fetchone() is not None

    def get(self, intent_id: str) -> Intent | None:
        return self._one("id = ?", intent_id)

    def for_window(
        self, strategy_id: str, version: int, window: str, *, kind: TradeKind
    ) -> Intent | None:
        return self._one(
            "kind = ? AND strategy_id = ? AND strategy_version = ? AND window = ? "
            "AND action = 'open'",
            TradeKind(kind).value, strategy_id, version, window,
        )  # fmt: skip

    def list(self, *, kind: TradeKind, since: dt.datetime | None = None) -> list[Intent]:
        return self._of_kind(kind, "created_at, rowid", since)


class GateResultRepo(_Repo[GateResult]):
    model = GateResult

    def add(self, row: GateResult) -> None:
        self._add(row)

    def for_intent(self, intent_id: str) -> list[GateResult]:
        return self._many("intent_id = ? ORDER BY at, rowid", intent_id)

    def list(self, *, kind: TradeKind, since: dt.datetime | None = None) -> list[GateResult]:
        return self._of_kind(kind, "at, rowid", since)


class ApprovalRepo(_Repo[Approval]):
    model = Approval

    def add(self, row: Approval) -> None:
        self._add(row)

    def for_intent(self, intent_id: str) -> list[Approval]:
        return self._many("intent_id = ? ORDER BY at, rowid", intent_id)

    def list(self, *, kind: TradeKind, since: dt.datetime | None = None) -> list[Approval]:
        return self._of_kind(kind, "at, rowid", since)


class OrderRepo(_Repo[Order]):
    model = Order

    def create(self, order: Order) -> Order:
        """Store an order. Its client id again returns the stored one, if it is the same order."""
        if order.state is not OrderState.APPROVED or order.broker_order_id is not None:
            msg = "a new order is approved and not yet sent"
            raise ValueError(msg)
        with write_txn(self.conn):
            old = self.by_client_id(order.client_order_id)
            if old is None:
                insert(self.conn, order)
                return order
        same = ("intent_id", "payload_hash", "step", "limit_price", "qty")
        if any(getattr(old, f) != getattr(order, f) for f in same):
            msg = f"client order id {order.client_order_id} belongs to another order"
            raise ValueError(msg)
        return old

    def get(self, order_id: str) -> Order | None:
        return self._one("id = ?", order_id)

    def by_client_id(self, client_order_id: str) -> Order | None:
        return self._one("client_order_id = ?", client_order_id)

    def transition(
        self,
        order_id: str,
        to_state: OrderState,
        *,
        actor: str,
        now: dt.datetime,
        broker_order_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> Order:
        """Move an order along ``order_state``'s table and append the event.

        The same move at the same time again is a no-op. An illegal move raises
        ``IllegalTransitionError`` and writes nothing.
        """
        with write_txn(self.conn):
            order = self.get(order_id)
            if order is None:
                msg = f"unknown order {order_id}"
                raise ValueError(msg)
            if (
                order.state is to_state
                and self.conn.execute(
                    "SELECT 1 FROM order_events WHERE order_id = ? AND to_state = ? AND at = ?",
                    (order_id, to_state.value, to_db(now)),
                ).fetchone()
            ):
                return order
            validate_transition(order.state, to_state)
            change = OrderChange(
                order_id=order_id, from_state=order.state, to_state=to_state, actor=actor,
                detail=detail or {}, at=now,
            )  # fmt: skip
            insert(self.conn, change)
            self.conn.execute(
                "UPDATE orders SET state = ?, updated_at = ?, "
                "broker_order_id = coalesce(?, broker_order_id) WHERE id = ?",
                (to_state.value, to_db(now), broker_order_id, order_id),
            )
            moved = self.get(order_id)
        assert moved is not None
        log.info("order.moved", order_id=order_id, to_state=to_state.value, actor=actor)
        return moved

    def changes(self, order_id: str) -> list[OrderChange]:
        rows = self.conn.execute(
            "SELECT * FROM order_events WHERE order_id = ? ORDER BY id", (order_id,)
        )
        return [OrderChange.from_row(r) for r in rows]

    def list(
        self,
        *,
        kind: TradeKind,
        states: Sequence[OrderState] | None = None,
        since: dt.datetime | None = None,
    ) -> list[Order]:
        extra, args = "", ()
        if states is not None:
            extra = f" AND state IN ({', '.join('?' * len(states))})"
            args = tuple(s.value for s in states)
        return self._of_kind(kind, "created_at, rowid", since, extra, args)


class FillRepo(_Repo[Fill]):
    model = Fill

    def add(self, fills: Iterable[Fill]) -> int:
        """Store fills; one with a known broker reference is skipped. Returns the new ones."""
        new = 0
        with write_txn(self.conn):
            for f in fills:
                if f.broker_ref is not None and self._one("broker_ref = ?", f.broker_ref):
                    continue
                insert(self.conn, f)
                new += 1
        return new

    def for_intent(self, intent_id: str) -> list[Fill]:
        return self._many("intent_id = ? ORDER BY at, rowid", intent_id)

    def list(self, *, kind: TradeKind, since: dt.datetime | None = None) -> list[Fill]:
        return self._of_kind(kind, "at, rowid", since)


class PositionRepo(_Repo[Position]):
    model = Position

    def open(self, position: Position) -> None:
        if position.closed_at is not None or position.qty < 1:
            msg = "a new position is open"
            raise ValueError(msg)
        self._add(position)

    def reduce(self, position_id: str, qty: int, *, reason: str, now: dt.datetime) -> Position:
        """Take *qty* off an open position; it closes when nothing is left."""
        with write_txn(self.conn):
            pos = self.get(position_id)
            if pos is None or pos.closed_at is not None:
                msg = f"no open position {position_id}"
                raise ValueError(msg)
            if not 1 <= qty <= pos.qty:
                msg = f"cannot close {qty} of {pos.qty}"
                raise ValueError(msg)
            left = pos.qty - qty
            done = (to_db(now), reason) if left == 0 else (None, None)
            self.conn.execute(
                "UPDATE positions SET qty = ?, closed_at = ?, exit_reason = ? WHERE id = ?",
                (left, *done, position_id),
            )
            after = self.get(position_id)
        assert after is not None
        return after

    def get(self, position_id: str) -> Position | None:
        return self._one("id = ?", position_id)

    def list(self, *, kind: TradeKind, open_only: bool = False) -> list[Position]:
        extra = " AND closed_at IS NULL" if open_only else ""
        return self._of_kind(kind, "opened_at, rowid", extra=extra)


class MarkRepo(_Repo[Mark]):
    model = Mark

    def add(self, mark: Mark) -> None:
        self._add(mark)

    def for_position(self, position_id: str, *, daily_only: bool = False) -> list[Mark]:
        extra = " AND daily = 1" if daily_only else ""
        return self._many(f"position_id = ?{extra} ORDER BY at", position_id)


class LedgerRepo(_Repo[LedgerEntry]):
    model = LedgerEntry

    def add(self, entry: LedgerEntry) -> None:
        """The same ``ref`` twice raises ``sqlite3.IntegrityError``: nothing is booked twice."""
        self._add(entry)

    def list(self, strategy_id: str, version: int, *, kind: TradeKind) -> list[LedgerEntry]:
        extra = " AND strategy_id = ? AND strategy_version = ?"
        return self._of_kind(kind, "id", extra=extra, args=(strategy_id, version))

    def cash(self, strategy_id: str, version: int, *, kind: TradeKind) -> Decimal:
        return sum((e.cash for e in self.list(strategy_id, version, kind=kind)), Decimal(0))

    def contracts(self, *, kind: TradeKind) -> dict[str, int]:
        """Net contracts per symbol over every strategy: what the broker should hold."""
        rows = self.conn.execute(
            "SELECT occ_symbol, SUM(contracts) AS net FROM ledger "
            "WHERE kind = ? AND occ_symbol IS NOT NULL GROUP BY occ_symbol HAVING net <> 0",
            (TradeKind(kind).value,),
        )
        return {r["occ_symbol"]: int(r["net"]) for r in rows}


class EventRepo(_Repo[Event]):
    model = Event

    def add(self, event: Event) -> None:
        self._add(event)

    def last(self, type_: str) -> Event | None:
        return self._one("type = ? ORDER BY at DESC, id DESC", type_)

    def list(self, *, since: dt.datetime, type_: str | None = None) -> list[Event]:
        if type_ is None:
            return self._many("at >= ? ORDER BY at, id", to_db(since))
        return self._many("type = ? AND at >= ? ORDER BY at, id", type_, to_db(since))
