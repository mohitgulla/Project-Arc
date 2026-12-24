"""Start-of-day equity for the Robinhood live account (E29.5, D142).

Robinhood's ``get_portfolio`` has no previous-close equity, so
``AccountInfo.last_equity`` was ``None`` and, on a live store with no prior Arc
close, the gate refused every open (``daily_loss_halt: invalid start-of-day equity
0``). This module keeps one row per ET day in ``routine_state``
(``live_sod_equity:<YYYY-MM-DD>``) that the broker hands to the baseline
(:func:`arc.reconcile.baseline.start_of_day_equity`, source ``venue_sod``).

Rules (owner, 2026-12-24):

* ``equity`` is recorded only from a reading that cannot hide a loss: one taken
  **before the session opens** (09:30 ET, or on a non-session day), or while the
  account is **flat** (no option position) and Arc has **no order intent today**.
  A reading with positions on during the session is never used; the day then falls
  back to Arc's prior close, and with neither the gate's daily-loss rule fails
  closed.
* The first qualifying reading wins (never overwritten the same day).
* Transfers: a deposit raises ``total_value`` and ``pending_deposits`` together, so
  every rise of ``pending_deposits`` counts in ``deposits_added`` (a settling
  deposit lowers ``pending_deposits`` without changing ``total_value``, so a fall is
  ignored). The day's row starts from the previous row's ``last_pending``, so an
  overnight deposit counts against Arc's prior close too. Deposits already inside
  the recorded ``equity`` are not counted twice. A withdrawal cannot be told apart
  from a loss on these fields; it reads as a loss (fails safe: a false halt, never
  a hidden loss).
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic fields
import sqlite3
from decimal import Decimal
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, ValidationError

from arc.utils.calendar import ET, is_session, session_open

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["KEY_PREFIX", "SodBaseline", "SodReading", "baseline_key", "observe_start_of_day"]

KEY_PREFIX = "live_sod_equity:"


class SodBaseline(BaseModel):
    """The stored row for one ET day."""

    model_config = ConfigDict(frozen=True)

    day: dt.date
    equity: Decimal | None = None  # None = no qualifying reading yet
    reason: str | None = None  # pre_open | flat
    at: dt.datetime | None = None  # when ``equity`` was read
    last_pending: Decimal
    deposits_added: Decimal = Decimal(0)  # deposits seen and not inside ``equity``

    def observe(self, pending: Decimal) -> SodBaseline:
        """Account for a reading's ``pending_deposits``: a rise is a new deposit."""
        if pending == self.last_pending:
            return self
        added = max(pending - self.last_pending, Decimal(0))
        return self.model_copy(
            update={"last_pending": pending, "deposits_added": self.deposits_added + added}
        )


class SodReading(BaseModel):
    """What :func:`observe_start_of_day` returns (both feed ``AccountInfo``)."""

    model_config = ConfigDict(frozen=True)

    sod_equity: Decimal | None  # recorded equity + deposits since (None = none today)
    transfers: Decimal  # deposits today that no baseline equity includes


def baseline_key(day: dt.date) -> str:
    return f"{KEY_PREFIX}{day.isoformat()}"


def _parse(value: str) -> SodBaseline | None:
    try:
        return SodBaseline.model_validate_json(value)
    except ValidationError:
        return None  # unreadable: treated as no baseline (fail closed)


def _read(conn: sqlite3.Connection, day: dt.date) -> SodBaseline | None:
    row = conn.execute(
        "SELECT value FROM routine_state WHERE key = ?", (baseline_key(day),)
    ).fetchone()
    return None if row is None else _parse(row[0])


def _previous(conn: sqlite3.Connection, day: dt.date) -> SodBaseline | None:
    row = conn.execute(
        "SELECT value FROM routine_state WHERE key LIKE ? AND key < ? ORDER BY key DESC LIMIT 1",
        (f"{KEY_PREFIX}%", baseline_key(day)),
    ).fetchone()
    return None if row is None else _parse(row[0])


def _write(conn: sqlite3.Connection, b: SodBaseline, now: dt.datetime) -> None:
    with conn:
        conn.execute(
            """INSERT INTO routine_state (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                              updated_at = excluded.updated_at""",
            (baseline_key(b.day), b.model_dump_json(), now.isoformat()),
        )


def _intents_today(conn: sqlite3.Connection, day: dt.date) -> int:
    # created_at is an ET ISO datetime (migration 043), so the date prefix sorts.
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM robinhood_order_intents WHERE created_at >= ?",
            (day.isoformat(),),
        ).fetchone()
    except sqlite3.Error:
        return 1  # unknown: assume activity (fail closed)
    return int(row[0])


def _is_flat(flat: Callable[[], bool]) -> bool:
    try:
        return flat() is True
    except Exception:  # noqa: BLE001 - an unknown book is not flat (fail closed)
        return False


def _qualifies(
    conn: sqlite3.Connection, local: dt.datetime, flat: Callable[[], bool]
) -> str | None:
    day = local.date()
    if not is_session(day) or local < session_open(day):
        return "pre_open"  # no session yet today (or none at all): nothing traded
    if _intents_today(conn, day) == 0 and _is_flat(flat):
        return "flat"
    return None


def observe_start_of_day(
    conn: sqlite3.Connection,
    *,
    now: dt.datetime,
    equity: Decimal,
    pending_deposits: Decimal,
    flat: Callable[[], bool],
) -> SodReading:
    """Fold this account reading into today's row; return the day's baseline inputs.

    *flat* is called only while today's equity is still unrecorded during the
    session (it costs a positions read); it must return True only for an account
    with no option position, and an error counts as not flat.
    """
    local = now.astimezone(ET)
    day = local.date()
    stored = _read(conn, day)
    if stored is None:
        prev = _previous(conn, day)
        seed = prev.last_pending if prev is not None else pending_deposits
        stored = SodBaseline(day=day, last_pending=seed)
        changed = True
    else:
        changed = False
    row = stored.observe(pending_deposits)
    if row.equity is None and equity > 0:
        reason = _qualifies(conn, local, flat)
        if reason is not None:  # today's deposits so far are inside this equity
            row = row.model_copy(
                update={"equity": equity, "reason": reason, "at": now, "deposits_added": Decimal(0)}
            )
    if changed or row != stored:
        _write(conn, row, now)
    if row.equity is None:
        return SodReading(sod_equity=None, transfers=row.deposits_added)
    return SodReading(sod_equity=row.equity + row.deposits_added, transfers=Decimal(0))
