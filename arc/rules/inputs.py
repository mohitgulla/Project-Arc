"""The named inputs a rule may read, each computed in one place (E31.1, D146).

Both the backtest and the engine fill a :class:`RawInputs` through one builder
(:mod:`arc.inputs.build`, E34.9) and do nothing else; the arithmetic (averages, slopes,
percent of credit) lives here, so the two cannot disagree.

A raw value is a :class:`Point`: a number, when it was true, and its resolution. Daily
close series may hold later rows: only sessions completed at the evaluation time are read.
Pure: no clock, no network, no LLM.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic reads it at runtime
import math
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from arc.features._series import (
    to_daily_series,
    truncate,
    truncate_frame,
)
from arc.features.tracked import WARMUP, adx, ema_gap, money_flow_index, volume_shelves
from arc.features.vol import historical_vol
from arc.utils.calendar import (
    ET,
    dte_calendar,
    dte_trading,
    is_session,
    previous_session,
    session_close,
    session_open,
    sessions_between,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import pandas as pd

__all__ = [
    "INPUTS",
    "InputSpec",
    "InputStatus",
    "Observation",
    "Point",
    "Problem",
    "RawInputs",
    "Resolution",
    "Scope",
    "StructureState",
    "close_point",
    "closing_window",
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


class InputStatus(StrEnum):
    OK = "ok"
    MISSING = "missing"
    STALE = "stale"
    FUTURE = "future"  # dated after the evaluation time: look-ahead or clock skew
    CONFLICT = "conflict"  # two sources disagree by more than the tolerance


class Problem(BaseModel):
    """Why the builder says a raw value may not be used (E34.9)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: InputStatus
    reason: str


class Observation(BaseModel):
    """A derived input. ``sources`` are the points behind it; empty = known from the clock."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: float | None
    sources: tuple[Point, ...] = ()
    origin: str = Field("", description="Where the raw values came from, e.g. cboe")
    problem: Problem | None = None


def _missing(reason: str) -> Observation:
    return Observation(value=None, problem=Problem(status=InputStatus.MISSING, reason=reason))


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
    """Everything the builder can supply; leave out what is not known.

    ``origins`` and ``problems`` are keyed by the field they describe.
    """

    spy_closes: pd.Series | None = None
    underlying_closes: pd.Series | None = None
    vix: Point | None = None
    vix3m: Point | None = None
    atm_iv_30d: Point | None = None  # annualised fraction, 0.20 = 20%
    fomc_days: tuple[dt.date, ...] = ()
    cpi_days: tuple[dt.date, ...] = ()
    structure: StructureState | None = None
    vix_live: Point | None = None
    iv_live: Point | None = None
    spy_price: Point | None = None
    spy_bars: pd.DataFrame | None = None  # high, low, close, volume by session
    short_strike: float | None = None  # of the spread that would be opened, or is held
    origins: Mapping[str, str] = field(default_factory=dict)
    problems: Mapping[str, Problem] = field(default_factory=dict)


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


def closing_window(series: pd.Series | None, n: int, until: dt.date) -> pd.Series | Observation:
    """The last *n* closes up to *until*, or why there is no such run without a gap."""
    s = None if series is None else truncate(to_daily_series(series), until)
    have = 0 if s is None else len(s)
    if s is None or have < n:
        return _missing(f"{have} closes, needs {n}")
    s = s.iloc[-n:]
    gaps = len(sessions_between(s.index[0], s.index[-1])) - n
    return s if gaps == 0 else _missing(f"{gaps} of the last {n + gaps} closes missing")


def _spy_vs_sma200(raw: RawInputs, now: dt.datetime) -> Observation:
    w = closing_window(raw.spy_closes, SMA_SESSIONS, last_completed_session(now))
    if isinstance(w, Observation):
        return w
    last = float(w.iloc[-1])
    return _observe((last / float(w.mean()) - 1.0) * 100.0, close_point(last, w.index[-1]))


def _spy_live_vs_sma200(raw: RawInputs, _now: dt.datetime) -> Observation:
    """What the close would give if SPY closed here: the price counts as the 200th close."""
    price = raw.spy_price
    if price is None:
        return _missing("no SPY price")
    before = previous_session(price.at.astimezone(ET).date())
    w = closing_window(raw.spy_closes, SMA_SESSIONS - 1, before)
    if isinstance(w, Observation):
        return w
    if w.index[-1] != before:
        return _missing(f"no SPY close for {before}")
    average = (float(w.sum()) + price.value) / SMA_SESSIONS
    return _observe((price.value / average - 1.0) * 100.0, price)


def _spy_vs_high252(raw: RawInputs, now: dt.datetime) -> Observation:
    w = closing_window(raw.spy_closes, HIGH_SESSIONS, last_completed_session(now))
    if isinstance(w, Observation):
        return w
    last = float(w.iloc[-1])
    return _observe((last / float(w.max()) - 1.0) * 100.0, close_point(last, w.index[-1]))


def _slope(vix: Point | None, vix3m: Point | None, name: str) -> Observation:
    if vix is None or vix.value <= 0:
        return _missing(f"no {name}")
    if vix3m is None:
        return _missing("no VIX3M close")
    return _observe((vix3m.value / vix.value - 1.0) * 100.0, vix, vix3m)


def _vix_term_slope(raw: RawInputs, _now: dt.datetime) -> Observation:
    return _slope(raw.vix, raw.vix3m, "VIX close")


def _vix_term_slope_live(raw: RawInputs, _now: dt.datetime) -> Observation:
    return _slope(raw.vix_live, raw.vix3m, "live VIX")


def _minus_rv(iv: Point | None, raw: RawInputs, now: dt.datetime) -> Observation:
    if iv is None:
        return _missing("no 30-day implied volatility")
    w = closing_window(raw.underlying_closes, RV_SESSIONS + 1, last_completed_session(now))
    if isinstance(w, Observation):
        return w
    rv = historical_vol(w, RV_SESSIONS)
    return _observe((iv.value - rv) * 100.0, iv, close_point(float(w.iloc[-1]), w.index[-1]))


def _iv_minus_rv(raw: RawInputs, now: dt.datetime) -> Observation:
    return _minus_rv(raw.atm_iv_30d, raw, now)


def _iv_live_minus_rv(raw: RawInputs, now: dt.datetime) -> Observation:
    return _minus_rv(raw.iv_live, raw, now)


def _sessions_to(days: tuple[dt.date, ...], now: dt.datetime) -> Observation:
    today = now.astimezone(ET).date()
    ahead = [d for d in days if d >= today]
    # Past the end of the calendar the next event is unknown, not far away.
    return _observe(dte_trading(today, min(ahead))) if ahead else _missing("no date ahead")


def _minutes(now: dt.datetime, mark: Callable[[dt.date], dt.datetime], sign: int) -> Observation:
    today = now.astimezone(ET).date()
    if not is_session(today):
        return _missing("no session today")
    return _observe(sign * (now - mark(today)).total_seconds() / 60.0)


def _pnl_pct_credit(raw: RawInputs, _now: dt.datetime) -> Observation:
    s = raw.structure
    if s is None or s.pnl is None or s.entry_credit is None:
        return _missing("no mark of a credit structure")
    return _observe(s.pnl.value / s.entry_credit * 100.0, s.pnl)


def _dte(raw: RawInputs, now: dt.datetime) -> Observation:
    if raw.structure is None:
        return _missing("no open structure")
    return _observe(dte_calendar(now.astimezone(ET).date(), raw.structure.expiration))


def _short_delta(raw: RawInputs, _now: dt.datetime) -> Observation:
    p = raw.structure.short_strike_delta if raw.structure else None
    return _missing("no delta for every short leg") if p is None else _observe(abs(p.value), p)


def _tracked(
    raw: RawInputs, now: dt.datetime, compute: Callable[[pd.DataFrame], float | None]
) -> Observation:
    """An indicator on SPY's completed daily bars; it may be logged and decides nothing."""
    bars = raw.spy_bars
    if bars is not None:
        bars = truncate_frame(bars, last_completed_session(now))
    if bars is None:
        return _missing("no SPY daily bars")
    w = closing_window(bars["close"], WARMUP, last_completed_session(now))
    if isinstance(w, Observation):
        return w
    bars = bars.iloc[-WARMUP:]
    value = compute(bars)
    if value is None:
        return _missing("the indicator has no value on these bars")
    return _observe(value, close_point(float(bars["close"].iloc[-1]), bars.index[-1]))


def _shelf(
    raw: RawInputs, now: dt.datetime, measure: Callable[[list[float], float, float], float | None]
) -> Observation:
    strike = raw.short_strike
    if strike is None:
        return _missing("no short strike")

    def compute(bars: pd.DataFrame) -> float | None:
        shelves = volume_shelves(bars)
        return None if shelves is None else measure(shelves, strike, float(bars["close"].iloc[-1]))

    return _tracked(raw, now, compute)


def _shelf_distance(shelves: list[float], strike: float, _spot: float) -> float | None:
    gaps = [s - strike for s in shelves]
    return min(gaps, key=lambda g: (abs(g), g)) if gaps else None


def _shelves_between(shelves: list[float], strike: float, spot: float) -> float:
    return float(sum(strike < s < spot for s in shelves))


@dataclass(frozen=True)
class InputSpec:
    """``resolutions``: what the input may be observed at; empty = computed from the clock.
    ``reads``: the :class:`RawInputs` fields behind it, for their origin and problems.
    """

    description: str
    scope: Scope
    resolutions: frozenset[Resolution]
    compute: Callable[[RawInputs, dt.datetime], Observation]
    reads: tuple[str, ...] = ()


_DAILY = frozenset({Resolution.DAILY_CLOSE})
_ANY = frozenset(Resolution)
_CLOCK: frozenset[Resolution] = frozenset()

INPUTS: dict[str, InputSpec] = {
    "spy_vs_sma200_pct": InputSpec(
        "SPY's last completed close above its 200-session average, %",
        Scope.MARKET, _DAILY, _spy_vs_sma200, ("spy_closes",),
    ),
    "spy_live_vs_sma200_pct": InputSpec(
        "SPY's price now vs its 200-session average with that price as today's close, %",
        Scope.MARKET, _ANY, _spy_live_vs_sma200, ("spy_price", "spy_closes"),
    ),
    "spy_vs_high252_pct": InputSpec(
        "SPY's last completed close vs its highest close of the last 252 sessions, %; 0 = the high",
        Scope.MARKET, _DAILY, _spy_vs_high252, ("spy_closes",),
    ),
    "vix_term_slope_pct": InputSpec(
        "VIX3M above VIX, %; positive = contango; both from the last completed close",
        Scope.MARKET, _ANY, _vix_term_slope, ("vix", "vix3m"),
    ),
    "vix_term_slope_live_pct": InputSpec(
        "The last completed VIX3M close above VIX now, %; VIX3M has no live source",
        Scope.MARKET, _ANY, _vix_term_slope_live, ("vix_live", "vix3m"),
    ),
    "iv_minus_rv_pts": InputSpec(
        "30-day at-the-money implied vol minus 20-session realised vol, vol points",
        Scope.UNDERLYING, _ANY, _iv_minus_rv, ("atm_iv_30d", "underlying_closes"),
    ),
    "iv_live_minus_rv_pts": InputSpec(
        "30-day implied vol from the option chain now minus 20-session realised vol, vol points",
        Scope.UNDERLYING, _ANY, _iv_live_minus_rv, ("iv_live", "underlying_closes"),
    ),
    "sessions_to_fomc": InputSpec(
        "Sessions until the next Fed decision day; 0 = today",
        Scope.MARKET, _CLOCK, lambda raw, now: _sessions_to(raw.fomc_days, now),
        ("fomc_days",),
    ),
    "sessions_to_cpi": InputSpec(
        "Sessions until the next CPI release; 0 = today",
        Scope.MARKET, _CLOCK, lambda raw, now: _sessions_to(raw.cpi_days, now),
        ("cpi_days",),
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
    # Tracked (D215): logged with every check, no strategy may be blocked by them.
    "adx14": InputSpec(
        "Wilder's ADX(14) of SPY's completed daily bars",
        Scope.MARKET, _DAILY, lambda raw, now: _tracked(raw, now, adx), ("spy_bars",),
    ),
    "mfi14": InputSpec(
        "Money Flow Index(14) of SPY's completed daily bars",
        Scope.MARKET, _DAILY, lambda raw, now: _tracked(raw, now, money_flow_index),
        ("spy_bars",),
    ),
    "ema8_21_gap_usd": InputSpec(
        "EMA(8) minus EMA(21) of SPY's completed closes, $",
        Scope.MARKET, _DAILY, lambda raw, now: _tracked(raw, now, ema_gap), ("spy_bars",),
    ),
    "shelf_distance_usd": InputSpec(
        "Nearest volume shelf of the last 60 sessions minus the short strike, $; above 0 = "
        "the shelf is above the strike",
        Scope.MARKET, _DAILY, lambda raw, now: _shelf(raw, now, _shelf_distance), ("spy_bars",),
    ),
    "shelves_above_strike": InputSpec(
        "Volume shelves between the short strike and SPY's last completed close",
        Scope.MARKET, _DAILY, lambda raw, now: _shelf(raw, now, _shelves_between), ("spy_bars",),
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
            bad = Problem(status=InputStatus.MISSING, reason="not a finite number")
            obs = Observation(value=None, sources=obs.sources, problem=bad)
        found = [raw.problems[f] for f in spec.reads if f in raw.problems]
        origin = "+".join(dict.fromkeys(raw.origins[f] for f in spec.reads if f in raw.origins))
        out[name] = obs.model_copy(
            update={"origin": origin, "problem": found[0] if found else obs.problem}
        )
    return out
