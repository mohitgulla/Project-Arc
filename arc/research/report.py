"""Index study statistics and report (card E30.2, PLAN D146).

Returns are per-trade dollars / that trade's max loss. A **cell** is one row that gets a
confidence interval: underlying x structure x delta x width x DTE, plus a pooled ``ALL``
row per strategy when the spec has more than one underlying. Fill levels are not extra
cells: E30's pass rule needs both, so they only make it harder to pass.

**CI**: percentile bootstrap that resamples blocks of ``block_months`` consecutive entry
months and takes the mean over the trades drawn. **Correction**: Bonferroni. The corrected
interval has level ``1 - (1 - ci) / m`` with m = every version counted in the trial log
(:mod:`arc.research.trials`), this run included. It is conservative here, because the cells are
strongly correlated, and unlike a joint max-t it still works when later studies add cells.

**Luck** (E33.2): :func:`expected_best` is how many standard errors above zero the best of m
versions lands when none has an edge. Each cell shows it in its own units. It explains a
result; the pass rule does not use it.

**Entry rules** (E30.4). Each rule adds a filtered copy of every cell, counted as a cell. A
better filtered mean can come from trading less, so :func:`compare_rules` also tests fired
against skipped entries, and rotates the rule's fire pattern through the entry weeks: the
same number of trades, clustered the same way, at other times. These only explain a result;
they cannot make a cell pass, so they are not extra cells.

**Exits** (E30.5). Every exit sees the same entries, so :func:`compare_exits` measures each
one against holding the same trades to expiry. It explains a result and adds no cell.

**Pass rule** (D146, :func:`pass_rule`), fixed before E30.3 ran. It uses
:func:`live_drawdown`: one cell traded alone at live sizing, marked at every close.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from statistics import NormalDist
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from arc.research.data import (
    DEV_START,
    HOLDOUT_START,
    VALIDATION_START,
    DataYears,
    IndexData,
    StudyRefusedError,
    check_entry_window,
)
from arc.research.entry import decide_entries, filtered_strategy, with_rules
from arc.research.gate import judge
from arc.research.legs import MULT
from arc.research.simulate import (
    MIN_WIDTH,
    WIDTH_ROOM,
    Cell,
    ExitPolicy,
    IndexSpec,
    simulate,
    spec_doc,
    spec_hash,
)
from arc.research.strategy import read_study, stamp_trades
from arc.research.trials import version_id
from arc.strategies.files import entry_sessions
from arc.utils.calendar import sessions_between
from arc.utils.hashing import document_hash

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from arc.costs import CostModel
    from arc.research.gate import GateResult
    from arc.research.trials import TrialLog

__all__ = [
    "check_resamples",
    "compare_exits",
    "compare_rules",
    "expected_best",
    "live_drawdown",
    "month_bootstrap",
    "n_cells",
    "pass_rule",
    "register_index_study",
    "render_index_report",
    "result_hash",
    "run_index_study",
    "study_cells",
    "summarize_cells",
    "take_trades",
    "worst_month",
]

POOLED = "ALL"
#: Resampled means that must fall in each corrected tail for the quantile to mean anything.
MIN_TAIL_DRAWS = 10
#: Live sizing of the pass rule (D146): one contract per trade, first come first served.
ACCOUNT_USD = 5000.0
MAX_OPEN = 4
MAX_DRAWDOWN_PCT = 20.0
MIN_POSITIVE_YEARS = 3
#: Test level of the second and third strategy on 2010-2019; the first has 5% (PLAN section 3).
LATER_TEST_LEVEL = 0.025


def n_cells(spec: IndexSpec) -> int:
    """Rows with a CI in one run: every cell, plus the pooled row per strategy.

    Each entry rule adds a filtered copy of every cell, two with ``previous_close``.
    """
    rules = len(spec.entry_rules.rules) * len(spec.readings()) if spec.entry_rules else 0
    n = len(spec.cells()) * (1 + rules)
    return n if len(spec.underlyings) == 1 else n + n // len(spec.underlyings)


#: Spec fields that do not define the trade. Any other field, also one added later, makes a new
#: version when it changes. The lists are replaced by each cell's own value. ``closes`` says which
#: price file is read: the same trade on corrected prices is not another version (E33.9).
_NOT_THE_TRADE = frozenset(
    {"name", "question", "ci", "resamples", "block_months", "seed", "prior_cells", "min_trades"}
    | {"sealed_read", "dev_start", "dev_end", "holdout_end", "underlyings", "structures"}
    | {"widths", "dte_targets", "exits", "entry_rules", "exit_rules"}
    | {"width_shares", "previous_close", "closes", "gate"}
)


def study_cells(spec: IndexSpec, start: dt.date, end: dt.date) -> list[tuple[str, str]]:
    """``(cell id, version)`` of every row :func:`n_cells` counts, for the trial log.

    The version leaves out names and descriptions, so the same trade in two studies is one
    version.
    """
    doc = spec_doc(spec)
    shared = {k: v for k, v in doc.items() if k not in _NOT_THE_TRADE}

    def rules(side: str) -> dict[str, Any]:
        book = doc.get(side, {"rules": {}})
        rest = {k: v for k, v in book.items() if k != "rules"}
        return {
            name: {**rest, **{k: v for k, v in rule.items() if k != "description"}}
            for name, rule in book["rules"].items()
        }

    entries: dict[str | None, Any] = {None: None, **rules("entry_rules")}
    filters: list[tuple[str | None, str]] = [(None, "")]
    filters += [(r, tag) for tag in spec.readings() for r in entries if r]
    exits = rules("exit_rules")

    def row(c: Cell, underlying: str | list[str], rule: str | None, tag: str) -> tuple[str, str]:
        close: Any = {"take_profit": c.exit.take_profit, "exit_dte": c.exit.exit_dte.get(c.dte)}
        if c.exit.before_expiry:
            close["before_expiry"] = True
        share = {"share": c.width, "at_least": MIN_WIDTH, "room": WIDTH_ROOM}
        version: Any = {
            **shared,
            "window": [start.isoformat(), end.isoformat()],
            "underlying": underlying,
            "structure": c.structure.model_dump(mode="json"),
            "width": share if c.pct else c.width,
            "dte": c.dte,
            "exit": exits[c.exit_rule] if c.exit_rule else close,
            "entry": entries[rule],
        }
        if tag:  # written as in the seeded log, so E30.4's previous-close trade is one version
            version = {"version": version_id(version), "rules_read_at": "previous close"}
        strategy = filtered_strategy(c.strategy, f"{rule}{tag}") if rule else c.strategy
        name = POOLED if isinstance(underlying, list) else underlying
        return f"{name}:{strategy}", version_id(version)

    out = [row(c, c.underlying, *f) for c in spec.cells() for f in filters]
    if len(spec.underlyings) > 1:
        first = [c for c in spec.cells() if c.underlying == spec.underlyings[0]]
        out += [row(c, sorted(spec.underlyings), *f) for c in first for f in filters]
    return out


def _corrected_ci(spec: IndexSpec, m: int) -> float:
    return 1.0 - (1.0 - spec.ci) / m


def expected_best(m: int) -> float:
    """Standard errors above zero of the best of *m* independent versions without an edge.

    Bailey and Lopez de Prado's approximation (the deflated Sharpe ratio's benchmark). Our
    versions overlap, so the true figure is lower.
    """
    if m < 2:
        return 0.0
    z = NormalDist().inv_cdf
    g = float(np.euler_gamma)
    return (1 - g) * z(1 - 1 / m) + g * z(1 - 1 / (m * math.e))


def check_resamples(spec: IndexSpec, m: int) -> None:
    """Refuse a corrected CI whose tails would rest on a handful of resamples."""
    tail = (1.0 - _corrected_ci(spec, m)) / 2.0
    if spec.resamples * tail < MIN_TAIL_DRAWS:
        need = math.ceil(MIN_TAIL_DRAWS / tail)
        msg = f"{m} versions need resamples >= {need}, the spec has {spec.resamples}"
        raise StudyRefusedError(msg)


def month_bootstrap(
    values: pd.Series, entry_dates: pd.Series, *, block_months: int, resamples: int, seed: int
) -> np.ndarray:
    """Resampled means of *values*, drawing blocks of consecutive entry months.

    Empty when there are fewer than two blocks' worth of months.
    """
    month = pd.to_datetime(entry_dates).dt.to_period("M")
    g = values.astype(float).groupby(month.to_numpy()).agg(["sum", "count"]).to_numpy()
    n = len(g)
    if n < 2 * block_months:
        return np.empty(0)
    drawn = g[_month_blocks(n, block_months, resamples, seed)].sum(axis=1)
    return drawn[:, 0] / drawn[:, 1]


def _month_blocks(n: int, block_months: int, resamples: int, seed: int) -> np.ndarray:
    """Month numbers per resample, ``(resamples, n)``."""
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - block_months + 1, size=(resamples, math.ceil(n / block_months)))
    return (starts[:, :, None] + np.arange(block_months)).reshape(resamples, -1)[:, :n]


def _gap_draws(values: pd.Series, fired: pd.Series, dates: pd.Series, spec: IndexSpec) -> Any:
    """Resampled ``mean(fired) - mean(skipped)``; both groups come from the same months."""
    month = pd.to_datetime(dates).dt.to_period("M").to_numpy()
    f = fired.astype(float)
    parts = pd.DataFrame({"a": values * f, "na": f, "b": values * (1 - f), "nb": 1 - f})
    g = parts.groupby(month).sum().to_numpy()
    if len(g) < 2 * spec.block_months:
        return np.empty(0)
    d = g[_month_blocks(len(g), spec.block_months, spec.resamples, spec.seed)].sum(axis=1)
    d = d[(d[:, 1] > 0) & (d[:, 3] > 0)]  # a resample without both groups has no gap
    return d[:, 0] / d[:, 1] - d[:, 2] / d[:, 3]


def _ci(draws: np.ndarray, level: float) -> tuple[float, float]:
    if not len(draws):
        return math.nan, math.nan
    a = (1.0 - level) / 2.0
    return float(np.quantile(draws, a)), float(np.quantile(draws, 1.0 - a))


def take_trades(trades: pd.DataFrame, max_open: int = MAX_OPEN) -> list[Any]:
    """The trades one account takes, in entry order (rows of *trades* as named tuples).

    A trade is skipped while *max_open* are open; one closing that day frees its slot.
    """
    taken: list[Any] = []
    for tr in trades.sort_values("entry_date").itertuples():
        if sum(o.exit_date > tr.entry_date for o in taken) < max_open:
            taken.append(tr)
    return taken


def _live_equity(
    trades: pd.DataFrame, max_open: int = MAX_OPEN
) -> tuple[list[dt.date], np.ndarray, int]:
    """``(sessions, cumulative P&L in dollars, trades taken)`` for one cell and fill level.

    Open trades count at mid less the entry slippage, and an unmarked close keeps the last mark.
    """
    taken = take_trades(trades, max_open)
    days = sessions_between(taken[0].entry_date, max(t.exit_date for t in taken))
    at = {d: i for i, d in enumerate(days)}
    pnl = np.zeros(len(days))
    for tr in taken:
        start, end = at[tr.entry_date], at[tr.exit_date]
        slip = (tr.entry_net - tr.entry_net_mid) * MULT
        pnl[start:end] += pd.Series([0.0, *tr.marks]).ffill().to_numpy() - slip
        pnl[end:] += tr.pnl_net
    return days, pnl, len(taken)


def live_drawdown(trades: pd.DataFrame, max_open: int = MAX_OPEN) -> tuple[float, int]:
    """``(largest peak-to-trough loss in dollars, trades taken)`` of the live book."""
    _, pnl, taken = _live_equity(trades, max_open)
    peak = np.maximum(np.maximum.accumulate(pnl), 0.0)
    return float((peak - pnl).max()), taken


def _slots(spec: IndexSpec) -> int:
    """Trades open at once: one of weight 0.2 takes a fifth of a full-size slot."""
    return round(MAX_OPEN / spec.weight)


def worst_month(trades: pd.DataFrame, max_open: int = MAX_OPEN) -> tuple[float, str]:
    """``(dollars, YYYY-MM)`` of the live book's worst calendar month, open trades marked."""
    days, pnl, _ = _live_equity(trades, max_open)
    ends = pd.Series(pnl, index=[f"{d:%Y-%m}" for d in days]).groupby(level=0).last()
    change = ends.diff().fillna(ends.iloc[0])
    return float(change.min()), str(change.idxmin())


def compare_rules(
    trades: pd.DataFrame, decisions: pd.DataFrame, spec: IndexSpec, m: int
) -> pd.DataFrame:
    """Fired against skipped entries per rule, at the best fill, in % of max loss.

    Intervals are corrected for *m* versions.

    *trades* is the unfiltered book. ``rot_return`` is the share of rotations of the fire
    pattern whose delta-adjusted mean is at least the rule's; ``rot_drawdown`` the share whose
    live drawdown is at most the rule's. A rule that only trades less sits near 50%.
    """
    if trades.empty or decisions.empty:
        return pd.DataFrame()
    base = trades[trades["x"] == trades["x"].min()]
    t = base.merge(decisions[["underlying", "entry_date", "rule", "outcome"]])
    for c in ("net", "delta_adj"):
        t[c] = 100.0 * t[f"pnl_{c}"] / t["max_loss"]
    level = _corrected_ci(spec, m)
    rows = []
    frames = [t, t.assign(underlying=POOLED)] if len(spec.underlyings) > 1 else [t]
    for (und, strat, rule), g in pd.concat(frames).groupby(
        ["underlying", "strategy", "rule"], sort=False
    ):
        g = g.sort_values(["entry_date"], kind="stable").reset_index(drop=True)
        fired = g["outcome"] == "fire"
        row: dict[str, Any] = {
            "underlying": und,
            "strategy": filtered_strategy(strat, rule),
            "fired": int(fired.sum()),
            "skipped": int((~fired).sum()),
            "unknown": int((g["outcome"] == "unknown").sum()),
        }
        for c in ("net", "delta_adj"):
            row[f"{c}_fired"] = float(g.loc[fired, c].mean())
            row[f"{c}_skipped"] = float(g.loc[~fired, c].mean())
            draws = _gap_draws(g[c], fired, g["entry_date"], spec)
            row[f"{c}_gap"] = row[f"{c}_fired"] - row[f"{c}_skipped"]
            row[f"{c}_gap_lo"], row[f"{c}_gap_hi"] = _ci(draws, spec.ci)
            row[f"{c}_gap_lo_corr"], row[f"{c}_gap_hi_corr"] = _ci(draws, level)
        row["rot_return"] = row["rot_drawdown"] = math.nan
        if und != POOLED and fired.any() and not fired.all():
            mask, ret = fired.to_numpy(), g["delta_adj"].to_numpy()
            slots = _slots(spec)
            own_dd = live_drawdown(g[mask], slots)[0]
            turned = [np.roll(mask, k) for k in range(1, len(g))]
            row["rot_return"] = float(
                np.mean([ret[r].mean() >= ret[mask].mean() - 1e-9 for r in turned])
            )
            row["rot_drawdown"] = float(
                np.mean([live_drawdown(g[r], slots)[0] <= own_dd + 1e-9 for r in turned])
            )
        rows.append(row)
    return pd.DataFrame(rows)


def compare_exits(trades: pd.DataFrame, spec: IndexSpec, m: int) -> pd.DataFrame:
    """Each exit less holding the same trades to expiry, at the best fill, in % of max loss.

    ``better_when_early`` is the share of early closes that ended above holding, net.
    """
    cells = [c for c in spec.cells() if c.exit_rule or c.exit.name != "hold"]
    if trades.empty or not cells:
        return pd.DataFrame()
    base = trades[trades["x"] == trades["x"].min()].copy()
    names = {"pnl_net": "net", "pnl_delta_adj": "delta_adj"}
    for col, name in names.items():
        base[name] = 100.0 * base[col] / base["max_loss"]
    keep = ["underlying", "entry_date", "net", "delta_adj"]
    rows = []
    unds = [*spec.underlyings, *([POOLED] if len(spec.underlyings) > 1 else [])]
    for c in (c for c in cells if c.underlying == spec.underlyings[0]):
        held_name = c.model_copy(update={"exit": ExitPolicy(), "exit_rule": None}).strategy
        held = base.loc[base["strategy"] == held_name, keep]
        pairs = base[base["strategy"] == c.strategy].merge(
            held, on=["underlying", "entry_date"], suffixes=("", "_hold")
        )
        for und in unds:
            g = pairs if und == POOLED else pairs[pairs["underlying"] == und]
            if g.empty:
                continue
            early = g["exit_reason"] != "expiry"
            row: dict[str, Any] = {
                "underlying": und,
                "strategy": c.strategy,
                "n": len(g),
                "early": int(early.sum()),
                "better_when_early": float((g["net"] > g["net_hold"])[early].mean()),
                "reasons": g["exit_reason"].value_counts().to_dict(),
            }
            for name in names.values():
                gap = g[name] - g[f"{name}_hold"]
                draws = month_bootstrap(
                    gap,
                    g["entry_date"],
                    block_months=spec.block_months,
                    resamples=spec.resamples,
                    seed=spec.seed,
                )
                row[f"{name}_gap"] = float(gap.mean())
                row[f"{name}_gap_lo"], row[f"{name}_gap_hi"] = _ci(draws, spec.ci)
                row[f"{name}_gap_lo_corr"], row[f"{name}_gap_hi_corr"] = _ci(
                    draws, _corrected_ci(spec, m)
                )
            rows.append(row)
    return pd.DataFrame(rows)


def pass_rule(cells: pd.DataFrame, *, min_trades: int | None = None) -> pd.DataFrame:
    """The dev conditions of D146 per cell; the largest fill level is the stress fill.

    With *min_trades*, a cell with fewer trades does not pass, whatever its figures. A year
    without a trade is not a positive year.

    Drawdown is a share of the starting account, never looser than of the running peak.
    Pooled rows have no single account, so they are not judged.
    """
    rows = []
    for (und, strat), g in cells[cells["underlying"] != POOLED].groupby(["underlying", "strategy"]):
        by_fill = g.sort_values("x")
        base, stress = by_fill.iloc[0], by_fill.iloc[-1]
        ci = bool(base["delta_adj_lo_corr"] > 0)
        worst_fill = bool(stress["delta_adj"] > 0)
        years = sum(v > 0 for v in base["delta_adj_by_year"].values())
        dd = 100.0 * float(base["max_dd_usd"]) / ACCOUNT_USD
        enough = min_trades is None or int(base["n"]) >= min_trades
        rows.append(
            {
                "underlying": und,
                "strategy": strat,
                "ci_above_0": ci,
                "positive_at_stress_fill": worst_fill,
                "positive_years": years,
                "drawdown_pct": dd,
                "enough_trades": enough,
                "passes": enough
                and ci
                and worst_fill
                and years >= MIN_POSITIVE_YEARS
                and dd <= MAX_DRAWDOWN_PCT,
            }
        )
    return pd.DataFrame(rows)


def summarize_cells(trades: pd.DataFrame, spec: IndexSpec, m: int) -> pd.DataFrame:
    """One row per cell and fill level; returns in % of max loss, corrected for *m* versions."""
    if trades.empty:
        return pd.DataFrame()
    level = _corrected_ci(spec, m)
    t = trades.copy()
    for c in ("pnl_mid", "cost", "pnl_net", "pnl_delta_adj", "pnl_carry_adj"):
        t[f"r_{c}"] = 100.0 * t[c] / t["max_loss"]
    for c in ("bench_spy", "bench_tbill"):
        t[f"r_{c}"] = 100.0 * t[c] / t["max_loss"]
    frames = [t]
    if len(spec.underlyings) > 1:
        frames.append(t.assign(underlying=POOLED))
    rows = []
    for (und, strat, x), g in pd.concat(frames).groupby(["underlying", "strategy", "x"]):
        won = g["pnl_net"] > 0
        row: dict[str, Any] = {
            "underlying": und,
            "strategy": strat,
            "x": x,
            "n": len(g),
            "win_pct": 100.0 * float(won.mean()),
            "avg_win": float(g.loc[won, "r_pnl_net"].mean()),
            "avg_loss": float(g.loc[~won, "r_pnl_net"].mean()),
            "cost_share": 100.0 * g["cost"].sum() / (MULT * g["entry_net_mid"].abs().sum()),
            "median_max_loss": float(g["max_loss"].median()),
            "mean_net_usd": float(g["pnl_net"].mean()),
            "mid": float(g["r_pnl_mid"].mean()),
            "cost": float(g["r_cost"].mean()),
            "bench_spy": float(g["r_bench_spy"].mean()),
            "bench_tbill": float(g["r_bench_tbill"].mean()),
        }
        for name, col in (
            ("net", "r_pnl_net"),
            ("delta_adj", "r_pnl_delta_adj"),
            ("carry_adj", "r_pnl_carry_adj"),
        ):
            draws = month_bootstrap(
                g[col],
                g["entry_date"],
                block_months=spec.block_months,
                resamples=spec.resamples,
                seed=spec.seed,
            )
            row[name] = float(g[col].mean())
            row[f"{name}_lo"], row[f"{name}_hi"] = _ci(draws, spec.ci)
            row[f"{name}_lo_corr"], row[f"{name}_hi_corr"] = _ci(draws, level)
        se = float(g["r_pnl_delta_adj"].std(ddof=1)) / math.sqrt(len(g))
        row["luck"] = expected_best(m) * se
        year = pd.to_datetime(g["entry_date"]).dt.year
        for name in ("net", "delta_adj"):
            by_year = g.groupby(year)[f"r_pnl_{name}"].mean()
            row[f"{name}_by_year"] = {int(y): float(v) for y, v in by_year.items()}
        # The pooled row would need three books in one account: not simulated.
        dd, taken = (math.nan, 0) if und == POOLED else live_drawdown(g, _slots(spec))
        usd, month = (math.nan, "") if und == POOLED else worst_month(g, _slots(spec))
        row["max_dd_usd"], row["live_trades"] = dd * spec.weight, taken
        row["worst_month_usd"], row["worst_month"] = usd * spec.weight, month
        held = pd.to_datetime(g["exit_date"]) - pd.to_datetime(g["entry_date"])
        row["days_held"] = float(held.dt.days.mean())
        rows.append(row)
    return pd.DataFrame(rows)


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [
        "| " + " | ".join(head) + " |",
        "|" + "---|" * len(head),
        *("| " + " | ".join(r) + " |" for r in rows),
    ]


def _rule_lines(meta: dict[str, Any], gaps: pd.DataFrame) -> list[str]:
    ci = f"{meta['ci']:.0%}"
    rules = meta["spec"]["entry_rules"]["rules"]
    return [
        "",
        "## Entry rules: fired against skipped entries",
        "",
        *(f"- `{name}`: {r['description']}" for name, r in rules.items()),
        "",
        "Best fill, % of max loss. The rotation columns move the rule's fire pattern through the "
        "entry weeks: the share of moves with at least its return, and with at most its "
        "drawdown. Trading less without timing gives about 50%.",
        "",
        *_table(
            ["underlying", "strategy", "fired", "skipped", "unknown", "net fired / skipped"]
            + ["delta-adj fired / skipped", "gap", f"{ci} CI", "corrected CI"]
            + ["rotations: return", "rotations: drawdown"],
            [
                [
                    g.underlying,
                    g.strategy,
                    str(g.fired),
                    str(g.skipped),
                    str(g.unknown),
                    f"{g.net_fired:+.1f} / {g.net_skipped:+.1f}",
                    f"{g.delta_adj_fired:+.1f} / {g.delta_adj_skipped:+.1f}",
                    f"{g.delta_adj_gap:+.1f}",
                    f"[{g.delta_adj_gap_lo:+.1f}, {g.delta_adj_gap_hi:+.1f}]",
                    f"[{g.delta_adj_gap_lo_corr:+.1f}, {g.delta_adj_gap_hi_corr:+.1f}]",
                    "-" if math.isnan(g.rot_return) else f"{g.rot_return:.0%}",
                    "-" if math.isnan(g.rot_drawdown) else f"{g.rot_drawdown:.0%}",
                ]
                for g in gaps.itertuples()
            ],
        ),
    ]


def _exit_lines(meta: dict[str, Any], cells: pd.DataFrame, gaps: pd.DataFrame) -> list[str]:
    ci = f"{meta['ci']:.0%}"
    rules = (meta["spec"]["exit_rules"] or {"rules": {}})["rules"]
    live = cells[(cells["underlying"] != POOLED) & (cells["x"] == cells["x"].min())]
    return [
        "",
        "## Exits",
        "",
        *(f"- `{name}`: {r['description']}" for name, r in rules.items()),
        "",
        f"The live book: one cell alone, ${ACCOUNT_USD:g}, one contract, {MAX_OPEN} positions, "
        "best fill.",
        "",
        *_table(
            ["underlying", "strategy", "days held", "trades taken", "worst month $", "month"]
            + ["drawdown $"],
            [
                [
                    c.underlying,
                    c.strategy,
                    f"{c.days_held:.0f}",
                    str(c.live_trades),
                    f"{c.worst_month_usd:+.0f}",
                    c.worst_month,
                    f"{c.max_dd_usd:.0f}",
                ]
                for c in live.itertuples()
            ],
        ),
        "",
        "Each exit less holding the same trades to expiry, best fill, % of max loss.",
        "",
        *_table(
            ["underlying", "strategy", "n", "closed early", "early close beat holding", "net gap"]
            + ["delta-adj gap", f"{ci} CI", "corrected CI"],
            [
                [
                    g.underlying,
                    g.strategy,
                    str(g.n),
                    str(g.early),
                    "-" if math.isnan(g.better_when_early) else f"{g.better_when_early:.0%}",
                    f"{g.net_gap:+.1f}",
                    f"{g.delta_adj_gap:+.1f}",
                    f"[{g.delta_adj_gap_lo:+.1f}, {g.delta_adj_gap_hi:+.1f}]",
                    f"[{g.delta_adj_gap_lo_corr:+.1f}, {g.delta_adj_gap_hi_corr:+.1f}]",
                ]
                for g in gaps.itertuples()
            ],
        ),
    ]


def _gate_lines(v: GateResult) -> list[str]:
    def num(x: float | None, form: str = "+.1f") -> str:
        return "-" if x is None else format(x, form)

    return [
        "",
        f"## Gate G2: {v.outcome}",
        "",
        f"`{v.strategy}` decides. Formulas: `arc/research/gate.py`.",
        "",
        *_table(
            ["condition", "value", "needed to pass"],
            [
                [
                    "full losses",
                    f"{v.full_losses} of {v.trades} ({num(v.loss_rate_pct, '.1f')}%)",
                    f"below break-even, {num(v.break_even_pct, '.1f')}%",
                ],
                [
                    f"loss-rate test, overlap {num(v.overlap, '.2f')}",
                    f"p = {num(v.p_value, '.3f')}",
                    f"at most {v.test_level:g}",
                ],
                [
                    "average, low / high cost",
                    f"{num(v.average_low_cost)} / {num(v.average_high_cost)}",
                    "both above 0",
                ],
                [
                    "drawdown, scaled to $5 wide",
                    f"{num(v.drawdown_pct, '.0f')}%",
                    f"at most {v.max_drawdown_pct:g}%",
                ],
            ],
        ),
        "",
        f"Today's width, `{v.live_strategy}`: {v.live_trades} trades, average "
        f"{num(v.live_average_low_cost)} / {num(v.live_average_high_cost)}. "
        f"Counts for live: **{'yes' if v.counts_for_live else 'no'}**.",
    ]


def _check_gate(spec: IndexSpec, used: dict[str, str]) -> None:
    """A 2010-2019 read that can pass carries its rule, at the level its place in line allows."""
    sealed = spec.sealed_read
    if sealed is None or sealed.descriptive:
        return
    if spec.gate is None:
        msg = "a 2010-2019 read needs its pass rule in the spec (gate), or descriptive: true"
        raise StudyRefusedError(msg)
    first = next(iter(used), sealed.strategy) == sealed.strategy
    if not first and spec.gate.test_level > LATER_TEST_LEVEL:
        msg = f"the second and third 2010-2019 reads are tested at {LATER_TEST_LEVEL}"
        raise StudyRefusedError(msg)


def render_index_report(
    meta: dict[str, Any],
    cells: pd.DataFrame,
    skips: pd.DataFrame,
    gaps: pd.DataFrame | None = None,
    exits: pd.DataFrame | None = None,
    verdict: GateResult | None = None,
) -> str:
    """Aggregates only; ThetaData's terms keep raw quotes out of any shared file."""
    ci = f"{meta['ci']:.0%}"
    weight = meta["spec"]["weight"]
    days = "weekly" if meta["spec"]["entry_days"] == "first_session_of_week" else "daily"
    lines = [
        f"# Index study `{meta['name']}` ({meta['phase']})",
        "",
        meta["question"],
        "",
        f"- Entries {meta['start']} to {meta['end']}: {meta['entry_days']} {days} sessions, "
        f"{meta['trades']} trades.",
        f"- Spec `{meta['spec_hash'][:12]}`, code `{meta['git_sha'][:12]}`, inputs "
        f"`{meta['inputs_sha256'][:12]}`.",
        f"- **Cells: {meta['cells']}** in this run. **Versions counted so far: "
        f"{meta['versions_counted']}** (trial log). Correction: Bonferroni, so the corrected "
        f"{ci} CI is a {meta['corrected_ci']:.3%} interval.",
        f"- **Best result expected from luck alone:** {meta['expected_best_se']:.2f} standard "
        f"errors above zero, for the best of {meta['versions_counted']} versions without an "
        "edge. The `luck` column gives it for each cell. Similar versions make the true figure "
        "lower; overlapping trades make it higher.",
        f"- CI: bootstrap over blocks of {meta['block_months']} entry month(s), "
        f"{meta['resamples']} resamples, seed {meta['seed']}.",
        "",
        "## Cells (mean per trade, % of max loss)",
        "",
        "`delta-adj` removes entry delta x the underlying's price move. `carry-adj` also "
        "credits those shares with dividends and charges them the T-bill rate.",
        "",
    ]
    if weight != 1.0:
        lines[4:4] = [
            f"**Weight {weight:g}:** an entry counts as {weight:g} contracts in the account "
            f"figures, so {round(MAX_OPEN / weight)} may be open instead of {MAX_OPEN}.",
            "",
        ]
    sealed = meta["spec"].get("sealed_read") or {}
    if sealed:
        lines[4:4] = [
            f"**Sealed read** of `{sealed['strategy']}`. Approval: {sealed['approval']}",
            "",
        ]
    rows = [
        [
            c.underlying,
            c.strategy,
            f"{c.x:g}",
            str(c.n),
            f"{c.win_pct:.0f}",
            f"{c.median_max_loss:.0f}",
            f"{c.mid:+.1f}",
            f"{c.cost:.1f}",
            f"{c.net:+.1f}",
            f"{c.delta_adj:+.1f}",
            f"[{c.delta_adj_lo:+.1f}, {c.delta_adj_hi:+.1f}]",
            f"[{c.delta_adj_lo_corr:+.1f}, {c.delta_adj_hi_corr:+.1f}]",
            "-" if math.isnan(c.luck) else f"{c.luck:+.1f}",
            f"{c.carry_adj:+.1f}",
            f"{c.bench_spy:+.1f}",
            f"{c.bench_tbill:+.2f}",
        ]
        for c in cells.itertuples()
    ]
    head = [
        "underlying",
        "strategy",
        "fill x",
        "n",
        "win %",
        "max loss $ (median)",
        "mid",
        "cost",
        "net",
        "delta-adj",
        f"{ci} CI",
        "corrected CI",
        "luck",
        "carry-adj",
        "SPY shares",
        "T-bill",
    ]
    lines += _table(head, rows) if rows else ["No trades."]
    if sealed.get("descriptive"):
        lines += ["", "**Descriptive read (D200): counted, and nothing in it can pass.**"]
    elif verdict is not None:
        lines += _gate_lines(verdict)
    elif rows:
        fewest = meta["spec"]["min_trades"]
        lines += [
            "",
            "## Pass rule (D146, dev part)",
            "",
            f"Delta-adjusted: corrected CI above 0, positive at the worst fill, "
            f"{MIN_POSITIVE_YEARS} positive years. Drawdown <= {MAX_DRAWDOWN_PCT:g}% of "
            f"${ACCOUNT_USD:g} at one contract and {MAX_OPEN} positions."
            + (f" At least {fewest} trades." if fewest else ""),
            "",
            *_table(
                ["underlying", "strategy", "CI", "worst fill", "years > 0", "drawdown %", "passes"],
                [
                    [
                        p.underlying,
                        p.strategy,
                        "yes" if p.ci_above_0 else "no",
                        "yes" if p.positive_at_stress_fill else "no",
                        str(p.positive_years),
                        f"{p.drawdown_pct:.0f}",
                        "**yes**" if p.passes else "no" if p.enough_trades else "too few trades",
                    ]
                    for p in pass_rule(cells, min_trades=fewest).itertuples()
                ],
            ),
        ]
    if gaps is not None and len(gaps):
        lines += _rule_lines(meta, gaps)
    if exits is not None and len(exits):
        lines += _exit_lines(meta, cells, exits)
    lines += ["", "## Entry days without a trade", ""]
    lines += (
        _table(
            ["underlying", "strategy", "reason", "days"],
            [[s.underlying, s.strategy, s.reason, str(s.n)] for s in skips.itertuples()],
        )
        if len(skips)
        else ["None."]
    )
    lines += [
        "",
        "## Limits",
        "",
        "- One closing quote per day; stock closes print at 16:00 ET, option quotes up to 16:15.",
        "- An early exit is decided and filled on the same closing quote.",
        "- Held to expiry, ITM legs pay fees but no spread; early assignment is ignored.",
        "- Trades overlap when DTE exceeds the block length, so one-month blocks can make the "
        "CI too narrow.",
        "- SPY share returns are scaled to the trade's max loss, which is not the capital the "
        "shares would need.",
        "",
    ]
    return "\n".join(lines)


def result_hash(book: pd.DataFrame) -> str:
    """Hash of what a study found: each trade of each cell, and how it ended.

    Every statistic follows from these columns, so a report can gain a figure without
    changing the hash of an old study.
    """
    if book.empty:
        return document_hash([])
    t = book.sort_values(["underlying", "strategy", "x", "entry_date"], kind="stable")
    cols = [t[c].astype(str) for c in ("underlying", "strategy", "entry_date", "exit_date")]
    # To a millionth of a dollar; adding 0.0 turns -0.0 into 0.0.
    nums = ("x", "max_loss", "pnl_net", "pnl_delta_adj")
    cols += [t[c].astype(float).round(6) + 0.0 for c in nums]
    return document_hash([list(r) for r in zip(*(c.tolist() for c in cols), strict=True)])


def _window(spec: IndexSpec, years: DataYears) -> tuple[dt.date, dt.date]:
    if years == "dev":
        return spec.dev_start, spec.dev_end
    if years == "validation":
        return VALIDATION_START, DEV_START - dt.timedelta(days=1)
    if spec.holdout_end is None:
        msg = "a holdout read needs holdout_end in the spec, so a rerun reads the same days"
        raise StudyRefusedError(msg)
    return HOLDOUT_START, spec.holdout_end


def register_index_study(spec_file: Path, *, now: dt.datetime, trials: TrialLog) -> int:
    """Count a 2020-2023 study without running it; returns the versions counted so far.

    For a strategy that starts in shadow before it has a result (E34.6).
    """
    spec, strategy = read_study(spec_file, trials.root)
    start, end = _window(spec, "dev")
    return trials.register(
        study=spec.name,
        spec_file=spec_file,
        spec_hash=spec_hash(spec),
        cells=study_cells(spec, start, end),
        years="dev",
        start=start,
        end=end,
        now=now,
        read="registered before any result",
        result_file=None,
        strategy_hash=strategy.hash if strategy else None,
        check=lambda total: check_resamples(spec, total),
    )


def run_index_study(
    spec_file: Path,
    data_dir: Path,
    out_dir: Path,
    *,
    cost: CostModel,
    now: dt.datetime,
    trials: TrialLog,
    years: DataYears = "dev",
) -> Path:
    """Register, simulate, summarise and write one run; returns its directory.

    :mod:`arc.research.trials` decides whether the run may happen, and how many versions its
    intervals allow for.
    """
    spec, strategy = read_study(spec_file, trials.root)
    if "XSP" in spec.underlyings:
        msg = (
            "there is no XSP option history. --register-only records the study; SPY held to "
            "expiry is the stand-in (live-gaps-expiry)"
        )
        raise StudyRefusedError(msg)
    start, end = _window(spec, years)
    check_entry_window(start, end, years=years)
    h = spec_hash(spec)
    if spec.prior_cells and not trials.read().study(h, years):
        msg = "prior_cells is retired: leave it out, the trial log counts earlier versions"
        raise StudyRefusedError(msg)
    q = spec.quotes
    data = IndexData(
        data_dir,
        years=years,
        closes_from=spec.closes,
        quotes_from=q.provider if q else None,
        spread_times=q.spread_times if q else 1.0,
    )
    run_dir = out_dir / f"{spec.name}-{years}-{h[:12]}-{now:%Y%m%dT%H%M%S}"
    result_file = f"{run_dir.name}/summary.json"

    def check(total: int) -> None:
        data.quotes_provider()  # refuse before a sealed read is registered, not after
        check_resamples(spec, total)
        if years == "validation":
            _check_gate(spec, trials.read().validation_strategies())

    m = trials.register(
        study=spec.name,
        spec_file=spec_file,
        spec_hash=h,
        cells=study_cells(spec, start, end),
        years=years,
        start=start,
        end=end,
        now=now,
        read="returns, win rate, drawdown",
        result_file=result_file,
        sealed=spec.sealed_read,
        strategy_hash=strategy.hash if strategy else None,
        check=check,
    )
    entries = entry_sessions(spec.entry_days, start, end)
    trades, skips = simulate(data, spec, entries, cost=cost)
    decisions = decide_entries(data, spec, entries)
    book = with_rules(trades, decisions)
    # A sealed read counts as spent before anything readable is written.
    found = result_hash(book)
    trials.record_result(
        spec_hash=h,
        years=years,
        now=now,
        inputs_sha256=data.inputs_sha256,
        result_sha256=found,
        result_file=result_file,
    )
    cells = summarize_cells(book, spec, m)
    gaps = compare_rules(trades, decisions, spec, m)
    exits = compare_exits(trades, spec, m)
    meta = {
        "at": now.isoformat(),
        "name": spec.name,
        "spec_hash": h,
        "phase": years,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "cells": n_cells(spec),
        "trades": 0 if trades.empty else int(trades["trade_id"].nunique()),
        "git_sha": trials.git_sha(),
        "inputs_sha256": data.inputs_sha256,
        "result_sha256": found,
        "question": spec.question,
        "entry_days": len(entries),
        "versions_counted": m,
        "prior_cells": m - n_cells(spec),
        "expected_best_se": expected_best(m),
        "correction": "bonferroni",
        "ci": spec.ci,
        "corrected_ci": _corrected_ci(spec, m),
        "block_months": spec.block_months,
        "resamples": spec.resamples,
        "seed": spec.seed,
        "spec": spec.model_dump(mode="json", by_alias=True),
        "costs": cost.model_dump(mode="json", exclude={"slippage_frac"}),
    }
    if strategy is not None:
        meta["strategy"] = strategy.stamp
        trades = stamp_trades(trades, decisions, strategy)
        decisions = decisions.assign(**strategy.stamp)
    run_dir.mkdir(parents=True)
    trades.to_parquet(run_dir / "trades.parquet", index=False)
    skips.to_csv(run_dir / "skips.csv", index=False)
    payload = {**meta, "results": json.loads(cells.to_json(orient="records") or "[]")}
    verdict = None
    if spec.gate is not None:
        verdict = judge(book, spec)
        payload["gate"] = verdict.model_dump(mode="json")
    if spec.entry_rules is not None:
        decisions.to_csv(run_dir / "decisions.csv", index=False)
        payload["fired_vs_skipped"] = json.loads(gaps.to_json(orient="records") or "[]")
    if len(exits):
        payload["exits_vs_hold"] = json.loads(exits.to_json(orient="records"))
    (run_dir / "summary.json").write_text(json.dumps(payload, indent=2) + "\n")
    (run_dir / "report.md").write_text(
        render_index_report(meta, cells, skips, gaps, exits, verdict)
    )
    return run_dir
