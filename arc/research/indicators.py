"""E33.8 (D215): the tracked chart indicators on the SPY put spread. A description, never a pass.

    arc research indicators reproduce           # 2020-2023 again: the table of the rebuild plan
    arc research indicators inputs              # 2010-2019: how often each version trades
    arc research indicators run                 # 2010-2019: results, once, logged first

``config/indicator_studies/<name>.yaml`` holds the signals, the versions built from them and, per
data window, the study whose trade is used with its hash. A version trades when ``at_least`` of its
signals fire. The dev part repeats 22 versions the trial log already counts, so it logs nothing and
refuses a version that is not there. ``inputs`` reads entry-day quotes only and prices no trade.

**Inputs**, from SPY's daily bars up to the day the rules are read (``read_at``):

* ``adx14``: Wilder's average directional index over 14 sessions.
* ``mfi14``: Money Flow Index over 14 sessions, on the typical price.
* ``ema8_less_ema21``: the 8-session exponential average of the close less the 21-session one.
* ``shelf``: 1 when a high-volume node lies between the short strike and SPY's close. Nodes come
  from the last 60 daily bars, volume spread evenly over each day's range, in bins of 0.25 x
  ATR(14), and hold at least 3% of the volume (:mod:`arc.features.volume_profile`).
* The inputs of the four rules, as :func:`arc.research.entry.decide_entries` reads them.
  ``sessions_to_event`` is the nearer of the next Fed decision and CPI release.

A signal without its input does not fire. The report counts such days.

**Views.** ``weekly`` enters on the first session of each week, like the strategy. ``all_days``
enters every session. Its trades overlap heavily, so it is a consistency check.

**Beats the baseline** (:func:`beats`), fixed before the 2010-2019 run: in the weekly view, at both
cost levels, a higher average after the market's move, more dollars a year with ``max_open`` open,
and an average above 0 on the trades it adds. A version that adds no trade cannot beat it. Beating
a baseline that failed gate G2 is no pass either.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from arc.costs import load_cost_model
from arc.features.volume_profile import build_profile
from arc.research.data import HOLDOUT_START, IndexData, StudyRefusedError
from arc.research.entry import decide_entries, filtered_strategy
from arc.research.report import (
    _ci,
    _corrected_ci,
    _live_equity,
    _table,
    _window,
    check_resamples,
    month_bootstrap,
    result_hash,
    study_cells,
)
from arc.research.simulate import (
    PREVIOUS_CLOSE,
    EntryPick,
    IndexSpec,
    SealedRead,
    _EntryDay,
    pick_entry,
    read_index_spec,
    simulate,
    spec_hash,
    weekly_entries,
)
from arc.research.trials import TrialLog, version_id
from arc.utils.calendar import now_et, previous_session, sessions_between
from arc.utils.hashing import document_hash
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    import argparse
    import datetime as dt
    from collections.abc import Mapping, Sequence

    from arc.costs import CostModel

__all__ = [
    "BARS_FILE",
    "IndicatorSpec",
    "add_args",
    "beats",
    "chart",
    "entry_counts",
    "read_spec",
    "run",
    "run_study",
    "shelf",
    "signal_inputs",
]

#: SPY's daily bars, inside the folder of closes, dividends and rates of each data window.
BARS_FILE = Path("underlying_ohlc") / "SPY.parquet"
SPEC = Path("config") / "indicator_studies" / "indicators-2010-2019.yaml"
ATR_DAYS, SHELF_DAYS, SHELF_BIN_ATR, SHELF_SHARE = 14, 60, 0.25, 0.03
RULE = "all_four"
RULE_INPUTS = ("spy_vs_sma200_pct", "vix_term_slope_pct", "iv_minus_rv_pts")
CHART_INPUTS = ("adx14", "mfi14", "ema8_less_ema21")
INPUTS = (*RULE_INPUTS, "sessions_to_event", *CHART_INPUTS, "shelf")
NO_RULES = "no_rules"
VIEWS = ("weekly", "all_days")
View = Literal["weekly", "all_days"]
#: No event on the published schedule: far away.
FAR = 99.0
_SIGNAL = re.compile(r"^(\w+) ([<>]) (-?\d+(?:\.\d+)?)$")
_FORBID = ConfigDict(extra="forbid", frozen=True)
out = sys.stdout.write


# ---------------------------------------------------------------------------
# Spec
# ---------------------------------------------------------------------------


class Version(BaseModel):
    """Trades when *at_least* of the signals *of* fire."""

    model_config = _FORBID

    at_least: int = Field(..., ge=1)
    of: tuple[str, ...] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _possible(self) -> Version:
        if len(set(self.of)) < len(self.of) or self.at_least > len(self.of):
            msg = f"needs {self.at_least} different signals out of {self.of}"
            raise ValueError(msg)
        return self


class Window(BaseModel):
    """The trade and the reading for one data window."""

    model_config = _FORBID

    study: str = Field(..., description="config/index_studies/<study>.yaml: the trade")
    study_hash: str
    width_share: float | None = Field(None, description="One of its widths, when it has several")
    read_at: Literal["close", "previous_close"]
    full_loss: float = Field(..., gt=0.0, le=1.0, description="Net loss, share of max loss")
    full_loss_cost: Literal["low", "high"]
    counted: int | None = Field(None, ge=1, description="Dev: versions its table is corrected for")


class IndicatorSpec(BaseModel):
    """``config/indicator_studies/<name>.yaml``."""

    model_config = _FORBID

    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]*$")
    question: str
    signals: dict[str, str]
    baseline: Version
    versions: dict[str, Version] = Field(..., min_length=1)
    dev: Window
    validation: Window
    max_open: int = Field(..., ge=1)
    ci: float = Field(0.90, gt=0.0, lt=1.0)
    block_months: int = Field(..., ge=1)
    resamples: int = Field(..., ge=100)
    seed: int
    sealed_read: SealedRead

    @field_validator("signals")
    @classmethod
    def _readable(cls, v: dict[str, str]) -> dict[str, str]:
        for name, text in v.items():
            got = _SIGNAL.match(text)
            if got is None or got[1] not in INPUTS:
                msg = f"signal {name!r}: write '<input> > <number>', inputs are {INPUTS}"
                raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _known(self) -> IndicatorSpec:
        used = {s for v in (self.baseline, *self.versions.values()) for s in v.of}
        if used - self.signals.keys():
            msg = f"unknown signals {sorted(used - self.signals.keys())}"
            raise ValueError(msg)
        if self.versions.keys() & {RULE, NO_RULES}:
            msg = f"{RULE!r} and {NO_RULES!r} are the baselines"
            raise ValueError(msg)
        if not self.sealed_read.descriptive or self.sealed_read.years != "validation":
            msg = "this study describes 2010-2019: sealed_read needs descriptive: true"
            raise ValueError(msg)
        if self.dev.counted is None:
            msg = "dev needs counted: it repeats a published table"
            raise ValueError(msg)
        return self

    def books(self) -> dict[str, Version | None]:
        """Every row of the tables; ``None`` trades each entry day."""
        return {NO_RULES: None, RULE: self.baseline, **self.versions}


def read_spec(path: Path) -> IndicatorSpec:
    return IndicatorSpec.model_validate(safe_load(path.read_text()))


def trade_spec(spec: IndicatorSpec, window: Window, root: Path) -> IndexSpec:
    """The trade of *window*'s study, on SPY and at one width, with this study's statistics."""
    base = read_index_spec(root / "config" / "index_studies" / f"{window.study}.yaml")
    if spec_hash(base) != window.study_hash:
        msg = f"{window.study}: hash {spec_hash(base)[:12]}, not the one this study names"
        raise StudyRefusedError(msg)
    change: dict[str, Any] = {k: getattr(spec, k) for k in ("ci", "block_months", "seed")}
    change |= {"resamples": spec.resamples, "underlyings": ["SPY"], "gate": None}
    if window.width_share is not None:
        change |= {"widths": [], "width_shares": [window.width_share]}
    trade = base.model_copy(update=change)
    rules = trade.entry_rules.rules if trade.entry_rules else {}
    late = window.read_at == "previous_close"
    if len(trade.cells()) != 1 or RULE not in rules or (late and not trade.previous_close):
        msg = f"{window.study}: need one trade, its rule {RULE!r} and the reading it is read at"
        raise StudyRefusedError(msg)
    if window.width_share is not None and window.width_share not in base.width_shares:
        msg = f"{window.study} has no width {window.width_share}"
        raise StudyRefusedError(msg)
    return trade


# ---------------------------------------------------------------------------
# Indicators
# ---------------------------------------------------------------------------


def daily_bars(data: IndexData) -> pd.DataFrame:
    """SPY's bars before 2024, by session. The volume may sit in the file of closes."""
    path = data.inputs_dir / BARS_FILE
    if not path.is_file():
        msg = f"{path} is missing: run scripts/index_bars_2009.py"
        raise FileNotFoundError(msg)
    bars = pd.read_parquet(path)
    data._note(path)
    if "volume" not in bars:
        closes = data.inputs_dir / "underlying_daily" / "SPY.parquet"
        bars = bars.merge(pd.read_parquet(closes)[["date", "volume"]], on="date")
        data._note(closes)
    bars = bars[[d < HOLDOUT_START for d in bars["date"]]]
    return bars.set_index("date")[["open", "high", "low", "close", "volume"]].astype(float)


def _wilder(x: np.ndarray, n: int = ATR_DAYS) -> np.ndarray:
    """Wilder's average: the mean of the first *n* values, then 1/n of each new one."""
    avg = np.full(len(x), np.nan)
    if len(x) >= n:
        avg[n - 1] = x[:n].mean()
    for i in range(n, len(x)):
        avg[i] = (avg[i - 1] * (n - 1) + x[i]) / n
    return avg


def chart(bars: pd.DataFrame) -> pd.DataFrame:
    """*bars* with ``atr14`` and :data:`CHART_INPUTS`; a row uses no later bar."""
    high, low, close = (bars[k].to_numpy() for k in ("high", "low", "close"))
    before = np.r_[close[0], close[:-1]]
    true_range = np.maximum(high - low, np.maximum(abs(high - before), abs(low - before)))[1:]
    up, down = np.diff(high), -np.diff(low)
    plus = _wilder(np.where((up > down) & (up > 0), up, 0.0))
    minus = _wilder(np.where((down > up) & (down > 0), down, 0.0))
    with np.errstate(invalid="ignore", divide="ignore"):
        dx = 100 * abs(plus - minus) / (plus + minus)
    adx = np.full(len(dx), np.nan)
    adx[ATR_DAYS - 1 :] = _wilder(dx[ATR_DAYS - 1 :])

    typical = (high + low + close) / 3
    flow = typical * bars["volume"].to_numpy()
    change = np.r_[0, np.diff(typical)]
    gain = pd.Series(np.where(change > 0, flow, 0)).rolling(14).sum().to_numpy()
    loss = pd.Series(np.where(change < 0, flow, 0)).rolling(14).sum().to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        mfi = 100 * gain / (gain + loss)
    fast, slow = (bars["close"].ewm(span=n, adjust=False).mean() for n in (8, 21))
    return bars.assign(
        atr14=np.r_[np.nan, _wilder(true_range)],
        adx14=np.r_[np.nan, adx],
        mfi14=mfi,
        ema8_less_ema21=fast - slow,
    )


def shelf(charted: pd.DataFrame, day: dt.date, strike: float) -> float:
    """1.0 with a high-volume node between *strike* and *day*'s close, else 0.0."""
    at = charted.index.get_loc(day)
    window = charted.iloc[max(0, at - SHELF_DAYS + 1) : at + 1]
    atr, close = charted["atr14"].iloc[at], charted["close"].iloc[at]
    if len(window) < SHELF_DAYS or not np.isfinite(atr):
        return np.nan
    rows = [
        SimpleNamespace(timestamp=None, **r._asdict())
        for r in window[["open", "high", "low", "close", "volume"]].itertuples(index=False)
    ]
    profile = build_profile(rows, bin_width=SHELF_BIN_ATR * atr, hvn_min_share=SHELF_SHARE)
    return float(profile is not None and any(strike < x < close for x in profile.hvns))


def signal_inputs(
    data: IndexData, trade: IndexSpec, window: Window, strikes: Mapping[dt.date, float]
) -> pd.DataFrame:
    """:data:`INPUTS` for each entry day of *strikes* (entry day -> short strike)."""
    late = window.read_at == "previous_close"
    days = sorted(strikes)
    votes = decide_entries(data, trade, days)
    votes = votes[votes["rule"] == RULE + (PREVIOUS_CLOSE if late else "")]
    votes = votes.set_index("entry_date").reindex(days)
    got = votes[list(RULE_INPUTS)].astype(float)
    events = votes[["sessions_to_fomc", "sessions_to_cpi"]].astype(float)
    got["sessions_to_event"] = events.fillna(FAR).min(axis=1)
    charted = chart(daily_bars(data))
    known = [previous_session(d) if late else d for d in days]
    for c in CHART_INPUTS:
        got[c] = charted[c].reindex(known).to_numpy()
    got["shelf"] = [
        shelf(charted, k, strikes[d]) if k in charted.index else np.nan
        for d, k in zip(days, known, strict=True)
    ]
    got["rule_fired"] = votes["outcome"] == "fire"
    return got


def fires(spec: IndicatorSpec, inputs: pd.DataFrame) -> pd.DataFrame:
    """Per entry day and book: does it trade? The baseline must agree with the live evaluator."""
    signals = {}
    for name, text in spec.signals.items():
        got = _SIGNAL.match(text)
        assert got is not None  # noqa: S101 - checked in the spec
        value, limit = inputs[got[1]], float(got[3])
        signals[name] = value > limit if got[2] == ">" else value < limit
    on = pd.DataFrame(signals, index=inputs.index)
    books = {
        name: pd.Series(True, index=on.index)  # noqa: FBT003
        if v is None
        else on[list(v.of)].sum(axis=1) >= v.at_least
        for name, v in spec.books().items()
    }
    if (books[RULE] != inputs["rule_fired"]).any():
        days = list(on.index[books[RULE] != inputs["rule_fired"]])
        msg = f"the four signals and the rule {RULE!r} differ on {len(days)} days, first {days[0]}"
        raise ValueError(msg)
    return pd.DataFrame(books)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def _pct(t: pd.DataFrame, col: str) -> pd.Series:
    return 100.0 * t[col] / t["max_loss"]


def _by_cost(trades: pd.DataFrame, fills: Sequence[float]) -> tuple[pd.DataFrame, pd.DataFrame]:
    return trades[trades["x"] == min(fills)], trades[trades["x"] == max(fills)]


def _full(trades: pd.DataFrame, trade: IndexSpec, window: Window) -> int:
    t = _by_cost(trades, trade.fills)[window.full_loss_cost == "high"]
    return int((_pct(t, "pnl_net") <= -100 * window.full_loss + 1e-7).sum())


def _row(
    book: pd.DataFrame,
    added: pd.DataFrame,
    *,
    trade: IndexSpec,
    window: Window,
    view: View,
    max_open: int,
    years: int,
    m: int,
) -> dict[str, Any]:
    """One line of a table. Pairs are at the low and the high cost."""
    row: dict[str, Any] = {"n": len(book) // len(trade.fills), "added": len(added) // 2}
    row |= {"full": _full(book, trade, window), "added_full": _full(added, trade, window)}
    if book.empty:
        return row
    low, high = _by_cost(book, trade.fills)
    adj = _pct(low, "pnl_delta_adj")
    draws = month_bootstrap(
        adj,
        low["entry_date"],
        block_months=trade.block_months,
        resamples=trade.resamples,
        seed=trade.seed,
    )
    row |= {
        "win_pct": 100.0 * float((low["pnl_net"] > 0).mean()),
        "net": [float(_pct(t, "pnl_net").mean()) for t in (low, high)],
        "adj": [float(_pct(t, "pnl_delta_adj").mean()) for t in (low, high)],
        "ci": _ci(draws, trade.ci),
        "corrected": _ci(draws, _corrected_ci(trade, m)),
    }
    if view == "weekly":
        live = [_live_equity(t, max_open) for t in (low, high)]
        row["usd_a_year"] = [float(pnl[-1]) / years for _, pnl, _ in live]
        row["taken"] = live[0][2]
    if len(added):
        extra = _by_cost(added, trade.fills)
        row["added_adj"] = [float(_pct(t, "pnl_delta_adj").mean()) for t in extra]
    return row


def beats(row: dict[str, Any], base: dict[str, Any]) -> bool:
    """The three conditions in the module text; both rows are weekly."""
    if not row["added"] or not base["n"]:
        return False
    more = [row[k][i] > base[k][i] for k in ("adj", "usd_a_year") for i in (0, 1)]
    return all(more) and min(row["added_adj"]) > 0.0


def tables(
    trades: pd.DataFrame,
    books: pd.DataFrame,
    spec: IndicatorSpec,
    *,
    trade: IndexSpec,
    window: Window,
    start: dt.date,
    end: dt.date,
    m: int,
) -> dict[str, dict[str, dict[str, Any]]]:
    """View -> book -> :func:`_row`."""
    weekly = set(weekly_entries(start, end))
    years = end.year - start.year + 1
    got: dict[str, dict[str, dict[str, Any]]] = {}
    for view in VIEWS:
        seen = trades if view == "all_days" else trades[trades["entry_date"].isin(weekly)]
        on = {b: seen["entry_date"].map(books[b]).astype(bool) for b in books}
        got[view] = {
            b: _row(
                seen[on[b]],
                seen[on[b] & ~on[RULE]],
                trade=trade,
                window=window,
                view=view,
                max_open=spec.max_open,
                years=years,
                m=m,
            )
            for b in books
        }
    for row in got["weekly"].values():
        row["beats"] = beats(row, got["weekly"][RULE])
    return got


# ---------------------------------------------------------------------------
# Trial log
# ---------------------------------------------------------------------------


def cells(
    spec: IndicatorSpec, trade: IndexSpec, window: Window, start: dt.date, end: dt.date
) -> list[tuple[str, str]]:
    """``(cell, version)`` of every row of both tables.

    The two weekly baselines are the frozen study's own versions, so they are not counted twice.
    """
    tag = PREVIOUS_CLOSE if window.read_at == "previous_close" else ""
    known = dict(study_cells(trade, start, end))
    name = trade.cells()[0].strategy
    plain = known[f"SPY:{name}"]
    ruled = f"SPY:{filtered_strategy(name, RULE + tag)}"
    rows = [(f"SPY:{name}", plain), (ruled, known[ruled])]
    for view in VIEWS:
        for book, v in spec.books().items():
            if view == "weekly" and book in (NO_RULES, RULE):
                continue
            need = {s: spec.signals[s] for s in v.of} if v else {}
            doc = {"trade": plain, "at_least": v.at_least if v else 0, "of": need}
            doc |= {"read_at": window.read_at, "entry_days": view}
            rows.append((f"SPY:{filtered_strategy(name, book + tag)}@{view}", version_id(doc)))
    return rows


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def _data(trade: IndexSpec, data_dir: Path, years: Literal["dev", "validation"]) -> IndexData:
    q = trade.quotes
    return IndexData(
        data_dir,
        years=years,
        closes_from=trade.closes,
        quotes_from=q.provider if q else None,
        spread_times=q.spread_times if q else 1.0,
    )


def _short_strike(legs: str) -> float:
    return next(int(s[-8:]) / 1000 for s in legs.split() if s[0] == "-")


def entry_counts(spec: IndicatorSpec, data_dir: Path, root: Path) -> pd.DataFrame:
    """2010-2019, weekly and all days: trades per book. Reads entry-day quotes only."""
    window = spec.validation
    trade = trade_spec(spec, window, root)
    start, end = _window(trade, "validation")
    data, cost = _data(trade, data_dir, "validation"), load_cost_model()
    strikes: dict[dt.date, float] = {}
    for day in sessions_between(start, end):
        ed = _EntryDay(data, "SPY", day, trade)
        if ed.raw.empty or ed.spot is None:
            continue
        got = pick_entry(ed, trade.cells()[0], trade, cost)
        if isinstance(got, EntryPick):
            strikes[day] = next(lg.strike for lg in got.worst if lg.side < 0)
    inputs = signal_inputs(data, trade, window, strikes)
    books = fires(spec, inputs)
    weekly = books[books.index.isin(weekly_entries(start, end))]
    missing = inputs[list(INPUTS)].isna().sum()
    out(f"Trades that can be built: {len(books)}. Missing inputs: {missing.to_dict()}\n\n")
    return pd.DataFrame({"weekly": weekly.sum(), "all_days": books.sum()})


def run_study(
    spec_file: Path,
    data_dir: Path,
    out_dir: Path,
    *,
    years: Literal["dev", "validation"],
    cost: CostModel,
    now: dt.datetime,
    trials: TrialLog,
) -> Path:
    """Simulate every entry day once, split it into the books and write one run."""
    spec = read_spec(spec_file)
    window = spec.dev if years == "dev" else spec.validation
    trade = trade_spec(spec, window, trials.root)
    start, end = _window(trade, years)
    data = _data(trade, data_dir, years)
    h = document_hash(spec.model_dump(mode="json"))
    run_dir = out_dir / f"{spec.name}-{years}-{h[:12]}-{now:%Y%m%dT%H%M%S}"
    result_file = f"{run_dir.name}/summary.json"
    rows = cells(spec, trade, window, start, end)
    daily_bars(data)  # a missing file must stop the run before it is logged

    def check(total: int) -> None:
        data.quotes_provider()
        check_resamples(trade, total)

    if years == "dev":
        logged = {c.cell for c in trials.read().cells}
        new = [c for c, _ in rows if c.split("+")[-1].split("@")[0] in spec.versions]
        new = [c for c in new if c not in logged]
        if new:
            msg = f"not in the trial log, so no repeat of a published table: {new}"
            raise StudyRefusedError(msg)
        assert spec.dev.counted is not None  # noqa: S101 - checked in the spec
        m = spec.dev.counted
        check(m)
    else:
        m = trials.register(
            study=spec.name,
            spec_file=spec_file,
            spec_hash=h,
            cells=rows,
            years=years,
            start=start,
            end=end,
            now=now,
            read="returns, win rate, dollars a year",
            result_file=result_file,
            sealed=spec.sealed_read,
            check=check,
        )
    trades, skips = simulate(data, trade, sessions_between(start, end), cost=cost)
    strikes = {
        d: _short_strike(s) for d, s in zip(trades["entry_date"], trades["legs"], strict=True)
    }
    inputs = signal_inputs(data, trade, window, strikes)
    books = fires(spec, inputs)
    if years == "validation":
        on = [trades[trades["entry_date"].map(books[b]).astype(bool)] for b in books]
        named = [t.assign(strategy=b) for t, b in zip(on, books, strict=True)]
        trials.record_result(
            spec_hash=h,
            years=years,
            now=now,
            inputs_sha256=data.inputs_sha256,
            result_sha256=result_hash(pd.concat(named)),
            result_file=result_file,
        )
    got = tables(trades, books, spec, trade=trade, window=window, start=start, end=end, m=m)
    meta = {
        "at": now.isoformat(),
        "name": spec.name,
        "spec_hash": h,
        "phase": years,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "git_sha": trials.git_sha(),
        "inputs_sha256": data.inputs_sha256,
        "versions_counted": m,
        "missing_inputs": {k: int(v) for k, v in inputs[list(INPUTS)].isna().sum().items()},
        "indicators": spec.model_dump(mode="json"),
        # The trade, where scripts/index_study_reprice.py looks for it.
        "spec": trade.model_dump(mode="json", by_alias=True),
        "tables": got,
    }
    run_dir.mkdir(parents=True)
    trades.to_parquet(run_dir / "trades.parquet", index=False)
    skips.to_csv(run_dir / "skips.csv", index=False)
    inputs.join(books.add_prefix("trades_")).to_csv(run_dir / "signals.csv")
    (run_dir / "summary.json").write_text(json.dumps(meta, indent=2) + "\n")
    (run_dir / "report.md").write_text(render(meta))
    return run_dir


def _pair(v: Sequence[float] | None, form: str = "{:+.1f}") -> str:
    return "-" if v is None else " / ".join(form.format(x).replace("$-", "-$") for x in v)


def render(meta: dict[str, Any]) -> str:
    """Both tables. Aggregates only."""
    window = meta["indicators"][meta["phase"]]
    line = f"{100 * window['full_loss']:.0f}% of max loss, {window['full_loss_cost']} cost"
    lines = [
        f"# Tracked indicators, entries {meta['start']} to {meta['end']}",
        "",
        "**A description: nothing here can pass.** Averages per trade in % of max loss, after "
        "costs and the market's move, at the low / high cost. The range is at the low cost and "
        f"corrected for {meta['versions_counted']} versions. Full loss: at least {line}.",
        "",
        f"- Trade of `{window['study']}`, signals read at the {window['read_at']}".replace("_", " ")
        + ".",
        f"- Spec `{meta['spec_hash'][:12]}`, code `{meta['git_sha'][:12]}`, inputs "
        f"`{meta['inputs_sha256'][:12]}`.",
        f"- Entry days without an input: {meta['missing_inputs']}",
    ]
    head = ["version", "trades", "full losses", "average", "corrected range"]
    more = ["added trades", "added full losses", "average of added"]
    for view in VIEWS:
        weekly = view == "weekly"
        title = "First session of each week" if weekly else "Every session (overlapping trades)"
        rows = []
        for name, r in meta["tables"][view].items():
            row = [name, str(r["n"]), str(r["full"]), _pair(r.get("adj"))]
            row.append(
                " to ".join(f"{x:+.1f}" for x in r["corrected"]) if "corrected" in r else "-"
            )
            if weekly:
                row.append(_pair(r.get("usd_a_year"), "${:.0f}"))
            row += [str(r["added"]), str(r["added_full"]), _pair(r.get("added_adj"))]
            if weekly:
                row.append("**yes**" if r["beats"] else "no")
            rows.append(row)
        cols = [*head, *(["$ a year"] if weekly else []), *more]
        lines += ["", f"## {title}", "", *_table([*cols, *(["beats"] if weekly else [])], rows)]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def add_args(p: argparse.ArgumentParser) -> None:
    sub = p.add_subparsers(dest="indicators_command", required=True)
    helps = {
        "reproduce": "2020-2023 again. Logs nothing: the trial log counts these versions",
        "inputs": "2010-2019: trades per version. Prices none",
        "run": "2010-2019: results. Logged first, and the spec must be merged",
    }
    for name, text in helps.items():
        q = sub.add_parser(name, help=text)
        q.add_argument("--spec", type=Path, default=SPEC)
        q.add_argument("--data-dir", type=Path, default=Path("data"))
        q.add_argument("--out", type=Path, default=Path("data/backtest/index"))


def run(args: argparse.Namespace) -> int:
    trials = TrialLog.default()
    try:
        if args.indicators_command == "inputs":
            out(entry_counts(read_spec(args.spec), args.data_dir, trials.root).to_string() + "\n")
            return 0
        run_dir = run_study(
            args.spec,
            args.data_dir,
            args.out,
            years="dev" if args.indicators_command == "reproduce" else "validation",
            cost=load_cost_model(),
            now=now_et(),
            trials=trials,
        )
    except StudyRefusedError as exc:
        sys.stderr.write(f"arc research indicators: {exc}\n")
        return 2
    out((run_dir / "report.md").read_text() + f"\nrun: {run_dir}\n")
    return 0
