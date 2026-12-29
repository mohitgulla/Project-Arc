"""Is another source of SPY option quotes good enough for 2010-2019? (card E33.3)

Quotes only. Nothing here holds a position to its end: no profit, loss, win or settlement value
is computed, and no single trade is printed or saved.

* :func:`compare`: the file against our ThetaData closing quotes, 2020-2023
* :func:`coverage`: each year of the file on its own, and how often the trade can be built
* :func:`verdict`: both against ``config/data_checks/spy-history.yaml``, which is committed first

**Width rule.** The target is a share of SPY's price and at least $1. The long strike is the
listed one nearest to it, at least $1 below the short. The spread counts as built when its
width is within $0.50 of the target, which is what rounding to whole dollars allows.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from arc.data.history.store import ParquetHistoryStore
from arc.research.data import HOLDOUT_START, RateCurve, StudyRefusedError
from arc.research.simulate import (
    IndexSpec,
    IndexStructure,
    _EntryDay,
    implied_forward,
    pick_expiry,
    pick_spread,
    weekly_entries,
)
from arc.utils.calendar import sessions_between
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "Limits",
    "QuoteSource",
    "WeekTrade",
    "compare",
    "coverage",
    "read_limits",
    "verdict",
    "week_trade",
]

_FORBID = ConfigDict(extra="forbid", frozen=True)

DTE, DTE_TOL, DELTA, DELTA_TOL = 30, 7, 0.16, 0.05
ZONE_DTE = (20, 40)
ZONE_DELTA = (0.05, 0.30)
WIDTH_SHARE, WIDTH_TODAY = 0.012, 0.007
MIN_WIDTH, WIDTH_ROOM = 1.0, 0.50
#: The worse of the two cost levels the studies use, as a share of the quoted spread.
WORST_FILL = 0.5
BASELINE = IndexStructure(kind="bull_put", delta=DELTA)
BASELINE_WIDTH = 5.0
#: Only its quote rules are used: the 35% limit on a leg's spread.
SPEC = IndexSpec(
    name="spy-history", question="quote checks only", underlyings=["SPY"], structures=[BASELINE]
)


class CompareLimits(BaseModel):
    model_config = _FORBID

    min_sessions_found: float
    min_legs_found: float
    max_leg_mid_diff_pct: float
    max_credit_bias: float
    max_credit_diff: float
    max_exit_bias: float
    max_exit_diff: float
    min_spread_bias: float
    max_spread_bias: float
    min_two_sided: float
    max_missing_expiries: float
    max_extra_expiries: float
    max_missing_strikes: float
    max_extra_strikes: float
    min_close_match: float
    max_splits: float
    min_weeks_with_trade: float
    min_same_expiry: float
    min_same_short_strike: float


class YearLimits(BaseModel):
    model_config = _FORBID

    min_sessions: float
    min_two_sided: float
    max_price_order_errors: float
    min_parity_sessions: float
    max_repeated_sessions: float
    min_usable_weeks: float


class AllYearsLimits(BaseModel):
    model_config = _FORBID

    min_usable_weeks: float
    min_exit_quotes: float


class Limits(BaseModel):
    """``config/data_checks/spy-history.yaml``. ``min_x`` and ``max_x`` bound the figure ``x``."""

    model_config = _FORBID

    name: str
    compare: CompareLimits
    each_year: YearLimits
    all_years: AllYearsLimits


def read_limits(path: Path | str) -> Limits:
    return Limits.model_validate(safe_load(Path(path).read_text()))


class QuoteSource:
    """One provider's closing SPY quotes, with the closes and rates used to mark them."""

    spread_times = 1.0  # the check judges the file as it is

    def __init__(self, data_dir: Path, provider: str, closes: pd.Series, rates: RateCurve) -> None:
        self.store = ParquetHistoryStore(data_dir)
        self.provider = provider
        self.closes = closes
        self.rates = rates

    def raw_day(self, ticker: str, day: dt.date) -> pd.DataFrame:
        if day >= HOLDOUT_START:
            msg = f"{day}: data from {HOLDOUT_START} on is locked (D146)"
            raise StudyRefusedError(msg)
        return self.store.read(self.provider, ticker, day, day)

    def close(self, ticker: str, day: dt.date) -> float | None:  # noqa: ARG002 - SPY only
        v = self.closes.get(day)
        return None if v is None or pd.isna(v) else float(v)

    def rate(self, day: dt.date) -> float:
        return self.rates.rate(day)

    def day(self, day: dt.date) -> _EntryDay | None:
        """The session's marked chains, or None without rows or a close."""
        ed = _EntryDay(self, "SPY", day, SPEC)
        return None if ed.raw.empty or ed.spot is None else ed


# ---------------------------------------------------------------------------
# One session
# ---------------------------------------------------------------------------


def _share(n: float, of: float) -> float:
    return float(n) / float(of) if of else float("nan")


def _median(v: Sequence[float] | np.ndarray, q: float = 0.5) -> float:
    return float(np.quantile(v, q)) if len(v) else float("nan")


def _mean(v: Sequence[float] | np.ndarray) -> float:
    return float(np.mean(v)) if len(v) else float("nan")


def _two_sided(rows: pd.DataFrame) -> pd.Series:
    return (rows["bid"] > 0) & (rows["ask"] > rows["bid"])


def _puts(ed: _EntryDay, exp: dt.date) -> pd.DataFrame:
    return ed.raw[(ed.raw["expiration"] == exp) & (ed.raw["right"] == "put")]


def _near(ed: _EntryDay) -> list[dt.date]:
    return [e for e in ed.expiries if ZONE_DTE[0] <= (e - ed.day).days <= ZONE_DTE[1]]


def _zone(ed: _EntryDay, exp: dt.date) -> pd.DataFrame:
    """The accepted quotes of the puts around the two legs, by strike."""
    got = ed.chain(exp)
    if got is None:
        return pd.DataFrame(columns=["symbol", "strike", "mid", "spread", "delta"])
    c = got[0]
    c = c[(c["right"].astype(str) == "put") & c["delta"].abs().between(*ZONE_DELTA)]
    return c.sort_values("strike")


def _marks(rows: pd.DataFrame, symbols: Sequence[str]) -> list[float] | None:
    """Closing mids, as the studies mark a held leg (a zero bid is a price), or None."""
    r = rows.set_index("symbol")
    out = []
    for s in symbols:
        if s not in r.index:
            return None
        bid, ask = float(r.at[s, "bid"]), float(r.at[s, "ask"])
        if not (0 <= bid <= ask and ask > 0):
            return None
        out.append((bid + ask) / 2)
    return out


def _exit_day(exp: dt.date) -> dt.date:
    """The session before the last one on or before *exp*."""
    return sessions_between(exp - dt.timedelta(days=12), exp)[-2]


class WeekTrade(BaseModel):
    """Whether one week's spread can be built. ``status`` is ``ok`` or the first reason why not."""

    model_config = _FORBID

    day: dt.date
    status: str
    expiration: dt.date | None = None
    short: float | None = None
    short_delta: float | None = None
    long: float | None = None
    target: float | None = None
    symbols: tuple[str, str] | None = None

    @property
    def width(self) -> float | None:
        return None if self.short is None or self.long is None else self.short - self.long


def week_trade(
    ed: _EntryDay | None, day: dt.date, share: float, expiration: dt.date | None = None
) -> WeekTrade:
    """The put spread *share* of SPY's price wide (module docstring), from one session's quotes.

    It uses *expiration*, or by default the listed expiry nearest 30 days, as the studies do.
    """
    if ed is None:
        return WeekTrade(day=day, status="no_option_data")
    exp = expiration or pick_expiry(ed.expiries, day, DTE, DTE_TOL)
    if exp is None:
        return WeekTrade(day=day, status="no_expiry")
    got = ed.chain(exp)
    if got is None:
        return WeekTrade(day=day, status="no_forward", expiration=exp)
    chain = got[0]
    puts = chain[(chain["right"].astype(str) == "put") & np.isfinite(chain["delta"])]
    near = sorted(
        (abs(abs(float(d)) - DELTA), float(k), float(d))
        for k, d, sell in zip(puts["strike"], puts["delta"], puts["sellable"], strict=True)
        if sell and abs(abs(float(d)) - DELTA) <= DELTA_TOL
    )
    if not near:
        return WeekTrade(day=day, status="no_16_delta_put", expiration=exp)
    _, short, delta = near[0]
    assert ed.spot is not None  # noqa: S101 - QuoteSource.day() drops days without a close
    target = max(MIN_WIDTH, share * ed.spot)
    base: dict[str, Any] = {
        "day": day,
        "expiration": exp,
        "short": short,
        "short_delta": delta,
        "target": target,
    }
    below = [float(k) for k in _puts(ed, exp)["strike"] if k <= short - MIN_WIDTH]
    if not below:
        return WeekTrade(status="width_not_listed", **base)
    long = min(below, key=lambda k: (abs(short - k - target), -k))
    base["long"] = long
    if abs(short - long - target) > WIDTH_ROOM + 1e-9:
        return WeekTrade(status="width_not_listed", **base)
    rows = puts.set_index("strike")
    if long not in rows.index:
        return WeekTrade(status="leg_not_quoted", **base)
    s, lo = rows.loc[short], rows.loc[long]
    if s["mid"] - lo["mid"] <= WORST_FILL * (s["spread"] + lo["spread"]):
        return WeekTrade(status="no_credit_after_cost", **base)
    return WeekTrade(status="ok", symbols=(str(s["symbol"]), str(lo["symbol"])), **base)


# ---------------------------------------------------------------------------
# Against our own quotes
# ---------------------------------------------------------------------------


def _compare_zone(ours: _EntryDay, theirs: _EntryDay, n: Counter[str]) -> list[float]:
    """Count expiries, strikes and quotes around the legs; returns the relative mid gaps."""
    gaps: list[float] = []
    a, b = set(_near(ours)), set(_near(theirs))
    n["expiries"] += len(a)
    n["expiries_missing"] += len(a - b)
    n["file_expiries"] += len(b)
    n["expiries_extra"] += len(b - a)
    for exp in sorted(a & b):
        z = _zone(ours, exp)
        if z.empty:
            continue
        mine, file = _puts(ours, exp), _puts(theirs, exp)
        m = z[["symbol", "mid"]].merge(file[["symbol", "bid", "ask"]], on="symbol", how="left")
        n["strikes"] += len(m)
        n["strikes_missing"] += int((~m["symbol"].isin(file["symbol"])).sum())
        two = _two_sided(m)
        n["two_sided"] += int(two.sum())
        gaps += list(((m["bid"] + m["ask"]) / 2 / m["mid"] - 1)[two])
        inside = file[file["strike"].between(z["strike"].min(), z["strike"].max())]
        n["file_strikes"] += len(inside)
        n["strikes_extra"] += int((~inside["strike"].isin(mine["strike"])).sum())
    return gaps


def _baseline(ed: _EntryDay, day: dt.date) -> tuple[dt.date, pd.Series, pd.Series, float] | None:
    """``(expiry, long, short, forward)`` of the baseline trade, or None."""
    exp = pick_expiry(ed.expiries, day, DTE, DTE_TOL)
    got = ed.chain(exp) if exp else None
    if exp is None or got is None:
        return None
    legs = pick_spread(got[0], got[1], BASELINE, BASELINE_WIDTH, DELTA_TOL)
    return None if isinstance(legs, str) else (exp, legs[0], legs[1], got[2])


def _compare_week(
    ours: QuoteSource, theirs: QuoteSource, day: dt.date, n: Counter[str], x: dict[str, list[float]]
) -> None:
    a, b = ours.day(day), theirs.day(day)
    mine = _baseline(a, day) if a else None
    if mine is None:
        return
    exp, long, short, forward = mine
    n["weeks"] += 1
    x["our_credit"].append(short["mid"] - long["mid"])
    x["our_spread"].append(short["spread"] + long["spread"])
    if b is None:
        return
    got = b.chain(exp) if exp in b.expiries else None
    if got is not None:
        x["forward"].append(got[2] / forward - 1)
        q = got[0].set_index("symbol")
        found = [leg for leg in (long, short) if leg["symbol"] in q.index]
        n["legs_found"] += len(found)
        x["leg_gap"] += [abs(q.at[g["symbol"], "mid"] / g["mid"] - 1) for g in found]
        if len(found) == 2:
            lo, sh = q.loc[long["symbol"]], q.loc[short["symbol"]]
            x["credit"].append((sh["mid"] - lo["mid"]) - (short["mid"] - long["mid"]))
            x["spread"].append((sh["spread"] + lo["spread"]) - (short["spread"] + long["spread"]))
    alone = _baseline(b, day)
    if alone is not None:
        n["file_trades"] += 1
        n["same_expiry"] += alone[0] == exp
        n["same_short"] += alone[0] == exp and abs(alone[2]["strike"] - short["strike"]) <= 2
    out = _exit_day(exp)
    if out >= HOLDOUT_START:
        return
    symbols = [long["symbol"], short["symbol"]]
    us = _marks(ours.raw_day("SPY", out), symbols)
    them = _marks(theirs.raw_day("SPY", out), symbols)
    n["exits"] += us is not None
    if us is not None and them is not None:
        n["exits_found"] += 1
        x["exit"].append((them[1] - them[0]) - (us[1] - us[0]))


def compare(
    ours: QuoteSource,
    theirs: QuoteSource,
    their_closes: pd.DataFrame,
    start: dt.date,
    end: dt.date,
) -> dict[str, float]:
    """The figure behind every limit of :class:`CompareLimits`, and a few that explain them."""
    n: Counter[str] = Counter()
    names = ("leg_gap", "credit", "spread", "our_spread", "our_credit", "exit", "forward")
    x: dict[str, list[float]] = {k: [] for k in names}
    zone: list[float] = []
    for day in sessions_between(start, end):
        a, b = ours.day(day), theirs.day(day)
        if a is None:
            continue
        n["sessions"] += 1
        if b is not None:
            n["sessions_found"] += 1
            zone += _compare_zone(a, b, n)
    weeks = weekly_entries(start, end)
    for day in weeks:
        _compare_week(ours, theirs, day, n, x)
    closes = pd.concat([ours.closes, their_closes["close"]], axis=1, keys=["us", "them"]).dropna()
    closes = closes[(closes.index >= start) & (closes.index <= end)]
    v = {k: np.asarray(got, dtype=float) for k, got in x.items()}
    return {
        "weeks": len(weeks),
        "our_weeks_with_trade": n["weeks"],
        "zone_quotes": n["strikes"],
        "sessions_found": _share(n["sessions_found"], n["sessions"]),
        "legs_found": _share(n["legs_found"], 2 * n["weeks"]),
        "leg_mid_diff_pct": _median(v["leg_gap"]),
        "zone_mid_diff_pct": _median(np.abs(zone)),
        "zone_mid_bias_pct": _mean(zone),
        "our_credit": _mean(v["our_credit"]),
        "credit_bias": _mean(v["credit"]),
        "credit_diff": _median(np.abs(v["credit"])),
        "credit_diff_p95": _median(np.abs(v["credit"]), 0.95),
        "exit_quotes_found": _share(n["exits_found"], n["exits"]),
        "exit_bias": _mean(v["exit"]),
        "exit_diff": _median(np.abs(v["exit"])),
        "our_spread": _mean(v["our_spread"]),
        "spread_bias": _mean(v["spread"]),
        "two_sided": _share(n["two_sided"], n["strikes"]),
        "missing_expiries": _share(n["expiries_missing"], n["expiries"]),
        "extra_expiries": _share(n["expiries_extra"], n["file_expiries"]),
        "missing_strikes": _share(n["strikes_missing"], n["strikes"]),
        "extra_strikes": _share(n["strikes_extra"], n["file_strikes"]),
        "close_match": float(((closes["us"] - closes["them"]).abs() <= 0.01 + 1e-9).mean()),
        "splits": float((their_closes["split_coefficient"] != 1.0).sum()),
        "weeks_with_trade": _share(n["file_trades"], n["weeks"]),
        "same_expiry": _share(n["same_expiry"], n["file_trades"]),
        "same_short_strike": _share(n["same_short"], n["file_trades"]),
        "forward_diff": _median(np.abs(v["forward"])),
        "forward_bias": _mean(v["forward"]),
    }


# ---------------------------------------------------------------------------
# The file on its own, year by year
# ---------------------------------------------------------------------------


def _session_quality(ed: _EntryDay, before: pd.DataFrame | None, n: Counter[str]) -> pd.DataFrame:
    """Count one session's quote faults; returns the rows the next session is compared with."""
    near = _near(ed)
    spot = ed.spot
    assert spot is not None  # noqa: S101 - QuoteSource.day() drops days without a close
    exp = pick_expiry(ed.expiries, ed.day, DTE, 14)
    n["no_parity_expiry"] += exp is None
    if exp is not None:
        t = (exp - ed.day).days / 365.0
        fwd = implied_forward(ed.raw[ed.raw["expiration"] == exp], spot, ed.rate, t)
        n["parity"] += fwd is not None and abs(fwd * np.exp(-ed.rate * t) / spot - 1) <= 0.01
    for e in near:
        z = _zone(ed, e)
        if len(z) < 2:
            continue
        raw = _puts(ed, e)
        raw = raw[raw["strike"].between(z["strike"].min(), z["strike"].max())]
        n["zone"] += len(raw)
        n["two_sided"] += int(_two_sided(raw).sum())
        n["pairs"] += len(z) - 1
        n["order_errors"] += int((np.diff(z["mid"]) < -0.01 - 1e-9).sum())
    now = ed.raw[ed.raw["expiration"].isin(near) & (ed.raw["bid"] >= 0.5)]
    now = now[["symbol", "bid", "ask"]]
    if before is not None:
        m = now.merge(before, on="symbol", suffixes=("", "_before"))
        same = (m["bid"] == m["bid_before"]) & (m["ask"] == m["ask_before"])
        n["repeated"] += len(m) >= 10 and bool(same.mean() >= 0.9)
    return now


def _any_expiry(ed: _EntryDay | None, day: dt.date) -> bool:
    """Whether any expiry within the 30-day window gives a usable trade, not only the nearest."""
    return ed is not None and any(
        week_trade(ed, day, WIDTH_SHARE, e).status == "ok"
        for e in ed.expiries
        if abs((e - day).days - DTE) <= DTE_TOL
    )


#: Reasons a week fails after its width was built, and after its short strike was found.
_AFTER_WIDTH = ("leg_not_quoted", "no_credit_after_cost")
_AFTER_SHORT = ("width_not_listed", *_AFTER_WIDTH)


def _strike_step(ed: _EntryDay, w: WeekTrade) -> float | None:
    """Dollars from the short strike to the next listed one below it."""
    if w.expiration is None or w.short is None:
        return None
    k = _puts(ed, w.expiration)["strike"]
    k = k[k < w.short]
    return None if k.empty else w.short - float(k.max())


def _year(source: QuoteSource, year: int) -> dict[str, Any]:
    n: Counter[str] = Counter()
    first, last = dt.date(year, 1, 1), dt.date(year, 12, 31)
    days, weeks = sessions_between(first, last), weekly_entries(first, last)
    before = None
    built: list[WeekTrade] = []
    reasons: Counter[str] = Counter()
    from_30: list[float] = []
    steps: list[float] = []
    ratios: list[float] = []
    for day in days:
        ed = source.day(day)
        if ed is None:
            before = None
        else:
            n["sessions"] += 1
            before = _session_quality(ed, before, n)
        if day not in weeks:
            continue
        w = week_trade(ed, day, WIDTH_SHARE)
        n["any_expiry"] += w.status == "ok" or _any_expiry(ed, day)
        if w.width is not None and w.target:
            ratios.append(w.width / w.target)
        if ed is not None and w.expiration is not None:
            from_30.append(abs((w.expiration - day).days - DTE))
            step = _strike_step(ed, w)
            steps += [] if step is None else [step]
            if WIDTH_TODAY * (ed.spot or 0.0) >= MIN_WIDTH:
                n["narrow"] += week_trade(ed, day, WIDTH_TODAY).status == "ok"
        if w.status != "ok" or w.expiration is None or w.symbols is None:
            reasons[w.status] += 1
            continue
        built.append(w)
        out = _exit_day(w.expiration)
        if out < HOLDOUT_START:
            n["exits"] += 1
            n["exits_found"] += _marks(source.raw_day("SPY", out), w.symbols) is not None
    return {
        "year": year,
        "expected_sessions": len(days),
        "sessions": _share(n["sessions"], len(days)),
        "two_sided": _share(n["two_sided"], n["zone"]),
        "price_order_errors": _share(n["order_errors"], n["pairs"]),
        "parity_sessions": _share(n["parity"], n["sessions"]),
        "no_expiry_16_44_days": n["no_parity_expiry"],
        "repeated_sessions": _share(n["repeated"], n["sessions"]),
        "weeks": len(weeks),
        "weeks_with_expiry": len(from_30),
        "days_from_30": _median(from_30),
        "weeks_with_short": len(built) + sum(reasons[r] for r in _AFTER_SHORT),
        "delta_gap": _median([abs(abs(w.short_delta or 0.0) - DELTA) for w in built]),
        "one_dollar_strikes": _share(sum(s <= 1.0 + 1e-9 for s in steps), len(steps)),
        "width_built": len(built) + sum(reasons[r] for r in _AFTER_WIDTH),
        "usable": len(built),
        "usable_weeks": _share(len(built), len(weeks)),
        "usable_any_expiry": n["any_expiry"],
        "nearest_strike_width": _median(ratios),  # as a share of the target, any size
        "target_width": _median([w.target or 0.0 for w in built]),
        "real_width": _median([w.width or 0.0 for w in built]),
        "narrow": n["narrow"],
        "exits": n["exits"],
        "exits_found": n["exits_found"],
        "reasons": ", ".join(f"{k} {v}" for k, v in sorted(reasons.items())),
    }


def coverage(source: QuoteSource, years: Sequence[int]) -> pd.DataFrame:
    """One row per year: quote faults, and how often the trade could be entered."""
    return pd.DataFrame([_year(source, y) for y in years])


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def _checks(where: str, limits: BaseModel, got: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    bounds = limits.model_dump()
    for name, limit in bounds.items():
        side, key = name.split("_", 1)
        value = float(got[key])
        if key.endswith("_bias") and f"min_{key}" not in bounds:
            value = abs(value)  # one limit for both directions
        ok = value >= limit if side == "min" else value <= limit  # NaN fails both
        out.append({"where": where, "check": name, "limit": limit, "value": value, "ok": ok})
    return out


def verdict(limits: Limits, compared: dict[str, float], years: pd.DataFrame) -> pd.DataFrame:
    """One row per limit; the file is accepted when every ``ok`` is true.

    *years* may hold more years than the test: only 2010-2019 are judged.
    """
    test = years[years["year"].between(2010, 2019)]
    if sorted(test["year"]) != list(range(2010, 2020)):
        msg = "the verdict needs every year of 2010-2019"
        raise ValueError(msg)
    rows = _checks("2020-2023", limits.compare, compared)
    for y in test.to_dict("records"):
        rows += _checks(str(y["year"]), limits.each_year, y)
    overall = {
        "usable_weeks": _share(test["usable"].sum(), test["weeks"].sum()),
        "exit_quotes": _share(test["exits_found"].sum(), test["exits"].sum()),
    }
    return pd.DataFrame(rows + _checks("2010-2019", limits.all_years, overall))
