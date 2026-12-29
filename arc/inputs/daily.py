"""The ``daily_inputs`` table: how rows get in, and how a check reads them back (E34.9).

A row is one value from one source. ``data_at`` is the moment it describes and ``fetched_at``
when we first read it; a value that has not changed is not stored again. Two sources for the
same session are two rows: :mod:`arc.inputs.build` chooses, and sees when they disagree.

:func:`facts_from_store` returns only what was known at *now*, so a replay of an old check
reads what that check read.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pandas as pd
import structlog

from arc.engine_store.models import DailyInput
from arc.engine_store.repos import DailyInputRepo
from arc.features.vol import historical_vol
from arc.inputs.build import TREND_SYMBOL, EventDates, Facts, build_raw, close_reading
from arc.rules.inputs import (
    RV_SESSIONS,
    SMA_SESSIONS,
    Observation,
    closing_window,
    last_completed_session,
)
from arc.utils.calendar import ET, session_close

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Mapping

    from arc.inputs.build import Reading

__all__ = ["BARS", "NEXT_EVENT", "Update", "facts_from_store", "update"]

log = structlog.get_logger(__name__)

#: Best source first. A name not listed comes last.
TRUST = ("alpaca", "cboe", "robinhood", "fred")
BARS = ("high", "low", "close", "volume")
NEXT_EVENT = {"fomc": "next_fomc", "cpi": "next_cpi"}
#: 252 sessions are about 366 calendar days.
LOOKBACK = dt.timedelta(days=400)


def _rank(source: str) -> tuple[int, str]:
    return (TRUST.index(source) if source in TRUST else len(TRUST)), source


def facts_from_store(conn: sqlite3.Connection, now: dt.datetime) -> Facts:
    """Everything stored that was known at *now*; the live values are not here."""
    done = last_completed_session(now)
    values: defaultdict[tuple[str, str], defaultdict[str, dict[dt.date, float]]]
    values = defaultdict(lambda: defaultdict(dict))
    events: dict[str, EventDates] = {}
    kinds = {name: kind for kind, name in NEXT_EVENT.items()}
    for row in DailyInputRepo(conn).known(as_of=now, since=now - LOOKBACK):
        if row.value is not None:
            day = row.data_at.astimezone(ET).date()
            values[row.name, row.symbol][row.source][day] = row.value
        elif row.value_date is not None and row.name in kinds:
            events[kinds[row.name]] = EventDates((row.value_date,), row.source, row.data_at)

    def series(name: str, symbol: str) -> dict[str, pd.Series]:
        found = values.get((name, symbol), {})
        return {s: pd.Series(found[s]).sort_index() for s in sorted(found, key=_rank)}

    def readings(name: str, symbol: str) -> tuple[Reading, ...]:
        # Today's IV is recorded before the close, but as a daily value it counts after it.
        return tuple(
            close_reading(float(s.iloc[-1]), s.index[-1], source)
            for source, full in series(name, symbol).items()
            if not (s := full[full.index <= done]).empty
        )

    columns = {name: series(name, TREND_SYMBOL) for name in BARS}
    bars = {
        source: pd.DataFrame({name: columns[name][source] for name in BARS}).dropna()
        for source in columns["volume"]
        if all(source in columns[name] for name in BARS)
    }
    return Facts(
        closes={s: series("close", s) for n, s in values if n == "close"},
        spy_bars=bars,
        vix=readings("close", "VIX"),
        vix3m=readings("close", "VIX3M"),
        iv30={s: readings("iv30", s) for n, s in values if n == "iv30"},
        events=events,
    )


@dataclass
class Update:
    """What one run of the writer did."""

    added: dict[str, int] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


def _averages(conn: sqlite3.Connection, now: dt.datetime) -> list[DailyInput]:
    """SPY's 200-day average and 20-day realised volatility, for people to read. The rules
    compute their own from the closes, with the same functions."""
    raw = build_raw(facts_from_store(conn, now), TREND_SYMBOL, now=now)
    if problem := raw.problems.get("spy_closes"):
        raise ValueError(problem.reason)
    rows = []
    done = last_completed_session(now)
    for name, sessions in (("sma200", SMA_SESSIONS), ("rv20", RV_SESSIONS + 1)):
        w = closing_window(raw.spy_closes, sessions, done)
        if isinstance(w, Observation):
            raise LookupError(w.problem.reason if w.problem else name)
        value = float(w.mean()) if name == "sma200" else historical_vol(w, RV_SESSIONS)
        rows.append(
            DailyInput(
                name=name,
                symbol=TREND_SYMBOL,
                value=value,
                source=f"arc from {raw.origins['spy_closes']} closes",
                data_at=session_close(w.index[-1]),
                fetched_at=now,
            )
        )
    return rows


def update(
    conn: sqlite3.Connection,
    reads: Mapping[str, Callable[[], list[DailyInput]]],
    *,
    now: dt.datetime,
) -> Update:
    """Run every read and store what is new. One failing source never costs the others."""
    out = Update()
    repo = DailyInputRepo(conn)
    for name, read in {**reads, "averages": lambda: _averages(conn, now)}.items():
        try:
            out.added[name] = repo.add_new(read())
        except Exception as exc:  # noqa: BLE001 - reported; the value then goes stale
            out.failed[name] = f"{type(exc).__name__}: {str(exc)[:200]}"
            log.warning("inputs.read_failed", read=name, error=out.failed[name])
    log.info("inputs.updated", added=out.added, failed=sorted(out.failed))
    return out
