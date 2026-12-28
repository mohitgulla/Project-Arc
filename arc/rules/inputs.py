"""The named inputs a rule may read, each computed in one place (E31.1, D146).

Both the backtest and the live adapter fill a :class:`RawInputs` and nothing else; the
arithmetic (averages, slopes, percent of credit) lives here, so the two cannot disagree.

A raw value is a :class:`Point`: a number, when it was true, and its resolution. Daily
close series may hold later rows: only sessions completed at the evaluation time are read.
Pure: no clock, no network, no LLM.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic reads it at runtime
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from arc.features._series import InsufficientHistoryError, to_daily_series, truncate
from arc.features.vol import historical_vol
from arc.utils.calendar import (
    ET,
    dte_calendar,
    dte_trading,
    is_session,
    previous_session,
    session_close,
    session_open,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import pandas as pd

__all__ = [
    "INPUTS",
    "InputSpec",
    "Observation",
    "Point",
    "RawInputs",
    "Resolution",
    "Scope",
    "StructureState",
    "close_point",
    "derive",
    "last_completed_session",
]

SMA_SESSIONS = 200
HIGH_SESSIONS = 252
RV_SESSIONS = 20
#: Hides binary noise, so 0.83 of a 1.66 credit is exactly 50%.
DECIMALS = 6


class Resolution(StrEnum):
    """How often a value is observed, coarsest first."""

    DAILY_CLOSE = "daily_close"
    MINUTE_1 = "minute_1"
    QUOTE = "quote"


class Scope(StrEnum):
    MARKET = "market"
    UNDERLYING = "underlying"
    STRUCTURE = "structure"


class Point(BaseModel):
    """One raw value and its data time (a bar's end, a quote's timestamp)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: float
    at: AwareDatetime
    resolution: Resolution


class Observation(BaseModel):
    """A derived input. ``sources`` are the points behind it; empty = known from the clock."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: float | None
    sources: tuple[Point, ...] = ()


MISSING = Observation(value=None)


class StructureState(BaseModel):
    """An open structure, per share and at mid."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expiration: dt.date
    entry_credit: float | None = Field(None, gt=0, description="None for a debit structure")
    pnl: Point | None = None
    short_strike_delta: Point | None = Field(
        None, description="Delta of the short leg nearest the money, either sign"
    )


@dataclass(frozen=True, kw_only=True)
class RawInputs:
    """Everything an adapter can supply; leave out what is not known."""

    spy_closes: pd.Series | None = None
    underlying_closes: pd.Series | None = None
    vix: Point | None = None
    vix3m: Point | None = None
    atm_iv_30d: Point | None = None  # annualised fraction, 0.20 = 20%
    fomc_days: tuple[dt.date, ...] = ()
    cpi_days: tuple[dt.date, ...] = ()
    structure: StructureState | None = None


def close_point(value: float, day: dt.date) -> Point:
    """A daily close, stamped at that session's closing time."""
    return Point(value=value, at=session_close(day), resolution=Resolution.DAILY_CLOSE)


def last_completed_session(now: dt.datetime) -> dt.date:
    """The latest session that has closed at *now* (early closes included)."""
    today = now.astimezone(ET).date()
    if is_session(today) and now >= session_close(today):
        return today
    return previous_session(today)


def _observe(value: float, *sources: Point) -> Observation:
    return Observation(value=round(value, DECIMALS), sources=sources)


def _completed(closes: pd.Series | None, now: dt.datetime) -> pd.Series | None:
    if closes is None:
        return None
    done = truncate(to_daily_series(closes, name="close"), last_completed_session(now))
    return None if done.empty else done


def _spy_vs_sma200(raw: RawInputs, now: dt.datetime) -> Observation:
    closes = _completed(raw.spy_closes, now)
    if closes is None or len(closes) < SMA_SESSIONS:
        return MISSING
    last = float(closes.iloc[-1])
    average = float(closes.iloc[-SMA_SESSIONS:].mean())
    return _observe((last / average - 1.0) * 100.0, close_point(last, closes.index[-1]))


def _spy_vs_high252(raw: RawInputs, now: dt.datetime) -> Observation:
    closes = _completed(raw.spy_closes, now)
    if closes is None or len(closes) < HIGH_SESSIONS:
        return MISSING
    last = float(closes.iloc[-1])
    high = float(closes.iloc[-HIGH_SESSIONS:].max())
    return _observe((last / high - 1.0) * 100.0, close_point(last, closes.index[-1]))


def _vix_term_slope(raw: RawInputs, _now: dt.datetime) -> Observation:
    if raw.vix is None or raw.vix3m is None or raw.vix.value <= 0:
        return MISSING
    return _observe((raw.vix3m.value / raw.vix.value - 1.0) * 100.0, raw.vix, raw.vix3m)


def _iv_minus_rv(raw: RawInputs, now: dt.datetime) -> Observation:
    closes = _completed(raw.underlying_closes, now)
    if raw.atm_iv_30d is None or closes is None:
        return MISSING
    try:
        rv = historical_vol(closes, RV_SESSIONS)
    except InsufficientHistoryError:
        return MISSING
    last = close_point(float(closes.iloc[-1]), closes.index[-1])
    return _observe((raw.atm_iv_30d.value - rv) * 100.0, raw.atm_iv_30d, last)


def _sessions_to(days: tuple[dt.date, ...], now: dt.datetime) -> Observation:
    today = now.astimezone(ET).date()
    ahead = [d for d in days if d >= today]
    # Past the end of the calendar the next event is unknown, not far away.
    return _observe(dte_trading(today, min(ahead))) if ahead else MISSING


def _minutes(now: dt.datetime, mark: Callable[[dt.date], dt.datetime], sign: int) -> Observation:
    today = now.astimezone(ET).date()
    if not is_session(today):
        return MISSING
    return _observe(sign * (now - mark(today)).total_seconds() / 60.0)


def _pnl_pct_credit(raw: RawInputs, _now: dt.datetime) -> Observation:
    s = raw.structure
    if s is None or s.pnl is None or s.entry_credit is None:
        return MISSING
    return _observe(s.pnl.value / s.entry_credit * 100.0, s.pnl)


def _dte(raw: RawInputs, now: dt.datetime) -> Observation:
    if raw.structure is None:
        return MISSING
    return _observe(dte_calendar(now.astimezone(ET).date(), raw.structure.expiration))


def _short_delta(raw: RawInputs, _now: dt.datetime) -> Observation:
    p = raw.structure.short_strike_delta if raw.structure else None
    return MISSING if p is None else _observe(abs(p.value), p)


@dataclass(frozen=True)
class InputSpec:
    """``resolutions``: what the input may be observed at; empty = computed from the clock."""

    description: str
    scope: Scope
    resolutions: frozenset[Resolution]
    compute: Callable[[RawInputs, dt.datetime], Observation]


_DAILY = frozenset({Resolution.DAILY_CLOSE})
_ANY = frozenset(Resolution)
_CLOCK: frozenset[Resolution] = frozenset()

INPUTS: dict[str, InputSpec] = {
    "spy_vs_sma200_pct": InputSpec(
        "SPY's last completed close above its 200-session average, %",
        Scope.MARKET, _DAILY, _spy_vs_sma200,
    ),
    "spy_vs_high252_pct": InputSpec(
        "SPY's last completed close vs its highest close of the last 252 sessions, %; 0 = the high",
        Scope.MARKET, _DAILY, _spy_vs_high252,
    ),
    "vix_term_slope_pct": InputSpec(
        "VIX3M above VIX, %; positive = contango",
        Scope.MARKET, _ANY, _vix_term_slope,
    ),
    "iv_minus_rv_pts": InputSpec(
        "30-day at-the-money implied vol minus 20-session realised vol, vol points",
        Scope.UNDERLYING, _ANY, _iv_minus_rv,
    ),
    "sessions_to_fomc": InputSpec(
        "Sessions until the next Fed decision day; 0 = today",
        Scope.MARKET, _CLOCK, lambda raw, now: _sessions_to(raw.fomc_days, now),
    ),
    "sessions_to_cpi": InputSpec(
        "Sessions until the next CPI release; 0 = today",
        Scope.MARKET, _CLOCK, lambda raw, now: _sessions_to(raw.cpi_days, now),
    ),
    "minutes_since_open": InputSpec(
        "Minutes since today's open; negative before it",
        Scope.MARKET, _CLOCK, lambda _raw, now: _minutes(now, session_open, 1),
    ),
    "minutes_to_close": InputSpec(
        "Minutes until today's close (early closes included); negative after it",
        Scope.MARKET, _CLOCK, lambda _raw, now: _minutes(now, session_close, -1),
    ),
    "structure_pnl_pct_credit": InputSpec(
        "P&L at mid, % of the entry credit; -100 = costs twice the credit to close",
        Scope.STRUCTURE, _ANY, _pnl_pct_credit,
    ),
    "dte": InputSpec(
        "Calendar days to the structure's expiry",
        Scope.STRUCTURE, _CLOCK, _dte,
    ),
    "short_strike_delta_abs": InputSpec(
        "|delta| of the short leg nearest the money",
        Scope.STRUCTURE, _ANY, _short_delta,
    ),
}  # fmt: skip


def derive(names: tuple[str, ...], raw: RawInputs, now: dt.datetime) -> dict[str, Observation]:
    """Compute *names* as known at *now*."""
    out: dict[str, Observation] = {}
    for name in names:
        spec = INPUTS[name]
        obs = spec.compute(raw, now)
        wrong = {p.resolution for p in obs.sources} - spec.resolutions
        if wrong:
            msg = f"{name} is not defined at resolution {', '.join(sorted(wrong))}"
            raise ValueError(msg)
        if obs.value is not None and not math.isfinite(obs.value):
            obs = Observation(value=None, sources=obs.sources)
        out[name] = obs
    return out
