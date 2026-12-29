"""One builder of rule inputs, for the backtest and the engine (E34.9).

Both fill a :class:`Facts` with what their sources said and call :func:`build_raw`. Choosing
between sources, and refusing a value that sources disagree on, happens only here; the
arithmetic happens only in :mod:`arc.rules.inputs`. So the same facts give the same inputs.

* Of several readings the newest that is not later than *now* counts; at the same time the
  first in the caller's order (best source first) does.
* Two sources further apart than :class:`Limits` allows are a **conflict**: the input is
  unknown, with both values in the reason. Nothing is averaged.
* A session one source lacks is filled from the next. A session all lack stays a gap, and
  the averages that need it are unknown.

Pure: no clock, store or network.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic reads it at runtime
from collections.abc import Mapping  # noqa: TC003 - the dataclass fields name it
from dataclasses import dataclass, field

import pandas as pd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from arc.rules.inputs import (
    HIGH_SESSIONS,
    InputStatus,
    Point,
    Problem,
    RawInputs,
    Resolution,
    StructureState,
    last_completed_session,
)
from arc.utils.calendar import ET, session_close

__all__ = [
    "TREND_SYMBOL",
    "EventDates",
    "Facts",
    "Limits",
    "Reading",
    "build_raw",
    "close_reading",
    "combine_closes",
]

TREND_SYMBOL = "SPY"


class Reading(BaseModel):
    """One value from one source, with the time it describes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: float
    at: AwareDatetime
    resolution: Resolution
    source: str = Field(..., min_length=1)

    @property
    def point(self) -> Point:
        return Point(value=self.value, at=self.at, resolution=self.resolution)


def close_reading(value: float, day: dt.date, source: str) -> Reading:
    at = session_close(day)
    return Reading(value=value, at=at, resolution=Resolution.DAILY_CLOSE, source=source)


@dataclass(frozen=True)
class EventDates:
    """Published days of one kind of event, and when the list was last read."""

    days: tuple[dt.date, ...]
    source: str
    checked_at: dt.datetime


class Limits(BaseModel):
    """How far two sources may differ, and how old a calendar may be."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    close_pct: float = Field(0.1, gt=0, description="Two closes of one ETF, % of the first")
    index_pts: float = Field(0.1, gt=0, description="Two closes of VIX or VIX3M, points")
    iv_pts: float = Field(3.0, gt=0, description="Two 30-day IVs, vol points")
    calendar_age: dt.timedelta = Field(
        dt.timedelta(days=5), description="Covers a long weekend with one failed read"
    )


@dataclass(frozen=True, kw_only=True)
class Facts:
    """What the sources said. Every collection is in order of trust, best source first."""

    closes: Mapping[str, Mapping[str, pd.Series]] = field(default_factory=dict)  # ticker, source
    spy_bars: Mapping[str, pd.DataFrame] = field(default_factory=dict)  # source
    vix: tuple[Reading, ...] = ()
    vix3m: tuple[Reading, ...] = ()
    iv30: Mapping[str, tuple[Reading, ...]] = field(default_factory=dict)  # ticker
    events: Mapping[str, EventDates] = field(default_factory=dict)  # fomc, cpi
    # Read just before a check; the engine adds them to the stored facts.
    spy_price: Reading | None = None
    vix_live: Reading | None = None
    iv_live: Mapping[str, Reading] = field(default_factory=dict)  # ticker
    failed: Mapping[str, str] = field(default_factory=dict)  # live value (IV: its ticker), why


def _conflict(what: str) -> Problem:
    return Problem(status=InputStatus.CONFLICT, reason=what)


def combine_closes(
    by_source: Mapping[str, pd.Series], *, until: dt.date, limits: Limits
) -> tuple[pd.Series | None, str, Problem | None]:
    """One series up to *until*, the sources that filled it, and a conflict if there is one."""
    out: pd.Series | None = None
    used: list[str] = []
    problem = None
    for source, closes in by_source.items():
        s = closes[pd.Index(closes.index) <= until].dropna().iloc[-HIGH_SESSIONS * 2 :]
        if s.empty:
            continue
        if out is None:
            out, used = s, [source]
            continue
        recent = out.iloc[-HIGH_SESSIONS:]
        both = recent.index.intersection(s.index)
        gap = (s[both] / recent[both] - 1.0).abs() * 100.0
        if problem is None and (gap > limits.close_pct).any():
            day = gap.idxmax()
            problem = _conflict(f"{day}: {used[0]} {out[day]:.2f}, {source} {s[day]:.2f}")
        new = s[~s.index.isin(out.index) & (s.index > out.index[0])]
        if not new.empty:
            out = pd.concat([out, new]).sort_index()
            used.append(source)
    return out, "+".join(used), problem


def _pick(
    readings: tuple[Reading, ...], now: dt.datetime, tolerance: float
) -> tuple[Reading | None, Problem | None]:
    known = [r for r in readings if r.at <= now]
    if not known:
        # Only future-dated readings: pass one on, so the check says "future", not "missing".
        return (readings[0] if readings else None), None
    newest = max(r.at for r in known)
    first, *others = [r for r in known if r.at == newest]
    for r in others:
        if abs(r.value - first.value) > tolerance:
            said = f"{first.source} {first.value:.4g}, {r.source} {r.value:.4g}"
            return first, _conflict(f"{newest.astimezone(ET).date()}: {said}")
    return first, None


def build_raw(
    facts: Facts,
    ticker: str,
    *,
    now: dt.datetime,
    structure: StructureState | None = None,
    short_strike: float | None = None,
    limits: Limits | None = None,
) -> RawInputs:
    """The raw inputs of every rule for *ticker* at *now*."""
    limits = limits or Limits()
    done = last_completed_session(now)
    origins: dict[str, str] = {}
    problems: dict[str, Problem] = {}

    def note(name: str, origin: str, problem: Problem | None) -> None:
        if origin:
            origins[name] = origin
        if problem is not None:
            problems[name] = problem

    def closes(name: str, symbol: str) -> pd.Series | None:
        s, origin, problem = combine_closes(facts.closes.get(symbol, {}), until=done, limits=limits)
        note(name, origin, problem)
        return s

    def point(name: str, readings: tuple[Reading, ...], tolerance: float) -> Point | None:
        reading, problem = _pick(readings, now, tolerance)
        note(name, "" if reading is None else reading.source, problem)
        return None if reading is None else reading.point

    def live(name: str, reading: Reading | None, key: str) -> Point | None:
        if reading is None and key in facts.failed:
            problem = Problem(status=InputStatus.MISSING, reason=facts.failed[key])
            note(name, "", problem)
        return point(name, () if reading is None else (reading,), 0.0)

    def days(kind: str) -> tuple[dt.date, ...]:
        found = facts.events.get(kind)
        if found is None:
            return ()
        problem = None
        if now - found.checked_at > limits.calendar_age:
            read = found.checked_at.astimezone(ET).date()
            problem = Problem(status=InputStatus.STALE, reason=f"calendar last read on {read}")
        elif found.checked_at > now:
            problem = Problem(status=InputStatus.FUTURE, reason="calendar read after now")
        note(f"{kind}_days", found.source, problem)
        return found.days

    bars_source, bars = next(iter(facts.spy_bars.items()), ("", None))
    note("spy_bars", bars_source, None)
    return RawInputs(
        spy_closes=closes("spy_closes", TREND_SYMBOL),
        underlying_closes=closes("underlying_closes", ticker),
        spy_bars=bars,
        vix=point("vix", facts.vix, limits.index_pts),
        vix3m=point("vix3m", facts.vix3m, limits.index_pts),
        atm_iv_30d=point("atm_iv_30d", facts.iv30.get(ticker, ()), limits.iv_pts / 100.0),
        fomc_days=days("fomc"),
        cpi_days=days("cpi"),
        structure=structure,
        spy_price=live("spy_price", facts.spy_price, "price"),
        vix_live=live("vix_live", facts.vix_live, "vix"),
        iv_live=live("iv_live", facts.iv_live.get(ticker), ticker),
        short_strike=short_strike,
        origins=origins,
        problems=problems,
    )
