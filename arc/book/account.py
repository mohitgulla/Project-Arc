"""The gate's view of the account: cash, start-of-day equity, live caps, day trades.

An unknown start-of-day equity (no Arc prior close and no broker ``last_equity``,
:mod:`arc.reconcile.baseline`) becomes 0, so the gate's daily-loss rule fails closed.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog

from arc.gate.inputs import AccountSnapshot
from arc.utils.calendar import ET
from arc.utils.timestamps import from_db, to_db

if TYPE_CHECKING:
    from arc.broker.base import AccountInfo
    from arc.config import ArcSettings
    from arc.reconcile.baseline import Baseline

log = structlog.get_logger(__name__)

__all__ = [
    "account_baseline",
    "account_snapshot",
    "day_trades_used",
    "live_gate_status",
    "live_loss_cap",
    "live_opens_today",
    "live_size_cap",
    "settled_cash",
]


def settled_cash(info: AccountInfo) -> Decimal:
    """Cash a no-margin (``cash_settled``) account can spend now (D25).

    Alpaca reports no "settled cash" field. The most conservative of the fields it
    does report is used: ``cash`` (includes unsettled proceeds on a cash account),
    ``non_marginable_buying_power`` (cash not backed by margin) and
    ``options_buying_power`` (what Alpaca will let options orders use), floored at 0.
    A field Alpaca leaves out is skipped; ``cash`` is always present.
    """
    fields = [info.cash, info.non_marginable_buying_power, info.options_buying_power]
    return max(min(v for v in fields if v is not None), Decimal(0))


def account_baseline(
    conn: sqlite3.Connection, info: AccountInfo, now: _dt.datetime
) -> Baseline | None:
    """Start-of-day equity for the ET day of *now* (E5.9b, D43).

    Arc's prior-session close from ``pnl_snapshots``; the broker's ``last_equity``
    only when no Arc close exists (:func:`arc.reconcile.baseline.start_of_day_equity`).
    """
    from arc.reconcile.baseline import start_of_day_equity

    return start_of_day_equity(
        conn,
        now.astimezone(ET).date(),
        broker_last_equity=info.last_equity,
        venue_sod=info.sod_equity,  # E29.5 (D142): Robinhood's own start-of-day reading
        transfers=info.transfers_today,
    )


def account_snapshot(
    info: AccountInfo,
    now: _dt.datetime,
    *,
    baseline: Baseline | None,
    orders_used_today: int | None = None,
    day_trades_used: int | None = None,
    live_gate_met: bool | None = None,
    live_opens_today: int | None = None,
) -> AccountSnapshot:
    """Gate view of the account. The halt flag is stamped later by ``HaltSwitch.apply``.

    *baseline* (E5.9b, D43) is :func:`account_baseline`: the start-of-day equity the
    loop root, monitor and tower also use. It becomes ``AccountSnapshot.last_equity``
    (the gate's daily-loss basis); ``None`` (unknown) becomes 0, so the rule fails
    closed. The broker's raw ``last_equity`` never reaches the gate directly.

    ``orders_used_today`` (D32) is the day's order count from
    :func:`arc.budget.current_budget`; live callers pass it so the gate's
    ``order_budget`` rule runs. ``None`` skips the rule (fixtures, dry runs).
    ``day_trades_used`` (E10.2) feeds the profile's day-trade rule on closes;
    ``None`` skips it.
    ``live_gate_met`` (D70) is :func:`live_gate_status`; ``None`` makes the gate's
    live size cap apply (fail closed). Ignored in paper.
    """
    return AccountSnapshot(
        equity=info.equity,
        last_equity=baseline.value if baseline is not None else Decimal(0),
        settled_cash=settled_cash(info),
        options_buying_power=info.options_buying_power,  # D129: as reported; None = unknown
        orders_used_today=orders_used_today,
        day_trades_used=day_trades_used,
        live_gate_met=live_gate_met,
        live_opens_today=live_opens_today,
        as_of=now,
    )


def live_gate_status(
    conn: sqlite3.Connection, settings: ArcSettings, *, now: _dt.datetime
) -> bool | None:
    """D70: is the live scorecard gate met? ``None`` in paper (the cap never applies).

    True once the sticky ``live.gate_met`` is on, or when the live readiness on
    this (live-stamped) store is met now. Any error → False (fail closed: capped).
    """
    if settings.env.value != "live":
        return None
    if settings.live_gate_met:
        return True
    from arc.journal.scorecard import env_readiness, live_gate_met

    try:
        return live_gate_met(env_readiness(conn, settings, now=now))
    except Exception:  # noqa: BLE001 - unknown gate status caps; never blocks the loop
        log.exception("pipeline.live_gate_status_failed")
        return False


def live_size_cap(settings: ArcSettings, account: AccountSnapshot) -> int | None:
    """Contracts a live open is clamped to, or ``None`` (paper / no live cap).

    D70: ``live_max_contracts_until_gate`` until the live gate is met. E29.5 (D142):
    ``live.max_contracts`` always; the smaller of the two applies.
    """
    if settings.env.value != "live":
        return None
    caps: list[int] = []
    if account.live_gate_met is not True:
        caps.append(settings.live_max_contracts_until_gate)
    if settings.live_limits is not None:
        caps.append(settings.live_limits.max_contracts)
    return min(caps) if caps else None


def live_loss_cap(settings: ArcSettings) -> Decimal | None:
    """E29.5 (D142): ``live.per_trade_max_loss`` in live, else ``None`` (no clamp)."""
    if settings.env.value != "live" or settings.live_limits is None:
        return None
    return settings.live_limits.per_trade_max_loss


def live_opens_today(
    conn: sqlite3.Connection,
    settings: ArcSettings,
    *,
    now: _dt.datetime,
    exclude_proposal_hash: str | None = None,
) -> int | None:
    """E29.5 (D142): open executions Arc started this ET day (``None`` in paper).

    Every started open counts (unfilled and cancelled ones too), so a retry loop
    cannot pass the owner's ``live.max_opens_per_day``. A re-gate passes its own
    order's hash as *exclude_proposal_hash* (it is not a new open). Any error →
    ``None``, which the gate's ``live_max_opens_per_day`` rule refuses (fail closed).
    """
    if settings.env.value != "live":
        return None
    start = _dt.datetime.combine(now.astimezone(ET).date(), _dt.time.min, tzinfo=ET)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM executions WHERE kind = 'open' AND started_at >= ? "
            "AND proposal_hash IS NOT ?",
            (to_db(start), exclude_proposal_hash),
        ).fetchone()
    except sqlite3.Error:
        log.exception("pipeline.live_opens_today_failed")
        return None
    return int(row[0])


def day_trades_used(conn: sqlite3.Connection, day: _dt.date, window_sessions: int) -> int:
    """E10.2: structures opened and closed on the same ET day in the last *window_sessions*.

    Read from ``open_structures`` (``opened_at`` / ``closed_at``), so a store's count
    is its own account's: an experiment arm counts its own day trades.
    """
    from arc.utils.calendar import is_session, previous_session

    start = day
    if is_session(day):
        for _ in range(window_sessions - 1):
            start = previous_session(start)
    n = 0
    for r in conn.execute(
        "SELECT opened_at, closed_at FROM open_structures WHERE closed_at IS NOT NULL"
    ):
        opened = from_db(r[0]).astimezone(ET).date()
        closed = from_db(r[1]).astimezone(ET).date()
        if opened == closed and start <= closed <= day:
            n += 1
    return n
