"""Index study statistics, holdout ledger and report (card E30.2, PLAN D146).

Returns are per-trade dollars / that trade's max loss. A **cell** is one row that gets a
confidence interval: underlying x structure x delta x width x DTE, plus a pooled ``ALL``
row per strategy when the spec has more than one underlying. Fill levels are not extra
cells: E30's pass rule needs both, so they only make it harder to pass.

**CI**: percentile bootstrap that resamples blocks of ``block_months`` consecutive entry
months and takes the mean over the trades drawn. **Correction**: Bonferroni. The corrected
interval has level ``1 - (1 - ci) / m`` with m = cells in this run + ``prior_cells``. It is
conservative here, because the cells are strongly correlated, and unlike a joint max-t it
still works when E30.4 / E30.5 add cells later.

**Entry rules** (E30.4). Each rule adds a filtered copy of every cell, counted as a cell. A
better filtered mean can come from trading less, so :func:`compare_rules` also tests fired
against skipped entries, and rotates the rule's fire pattern through the entry weeks: the
same number of trades, clustered the same way, at other times. These only explain a result;
they cannot make a cell pass, so they are not extra cells.

**Pass rule** (D146, :func:`pass_rule`), fixed before E30.3 ran. It uses
:func:`live_drawdown`: one cell traded alone at live sizing, marked at every close.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic resolves it at runtime
import json
import math
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from arc.backtest.engine import MULT
from arc.backtest.index_entry import decide_entries, filtered_strategy, with_rules
from arc.backtest.index_study import (
    HOLDOUT_START,
    IndexData,
    IndexSpec,
    check_entry_window,
    simulate,
    spec_hash,
    weekly_entries,
)
from arc.backtest.study import StudyRefusedError
from arc.utils.calendar import sessions_between

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from arc.backtest.costs import CostModel

__all__ = [
    "IndexLedgerEntry",
    "check_resamples",
    "compare_rules",
    "live_drawdown",
    "read_index_ledger",
    "month_bootstrap",
    "n_cells",
    "pass_rule",
    "render_index_report",
    "run_index_study",
    "summarize_cells",
]

POOLED = "ALL"
#: Resampled means that must fall in each corrected tail for the quantile to mean anything.
MIN_TAIL_DRAWS = 10
#: Live sizing of the pass rule (D146): one contract per trade, first come first served.
ACCOUNT_USD = 5000.0
MAX_OPEN = 4
MAX_DRAWDOWN_PCT = 20.0
MIN_POSITIVE_YEARS = 3


class IndexLedgerEntry(BaseModel):
    """One finished run (``ledger.jsonl``, append-only)."""

    model_config = ConfigDict(extra="forbid")

    at: dt.datetime
    name: str
    spec_hash: str
    phase: Literal["dev", "holdout"]
    start: dt.date
    end: dt.date
    cells: int
    trades: int
    git_sha: str
    inputs_sha256: str


def read_index_ledger(path: Path) -> list[IndexLedgerEntry]:
    if not path.is_file():
        return []
    return [IndexLedgerEntry.model_validate_json(x) for x in path.read_text().splitlines() if x]


def n_cells(spec: IndexSpec) -> int:
    """Rows with a CI in one run: every cell, plus the pooled row per strategy.

    Each entry rule adds a filtered copy of every cell.
    """
    n = len(spec.cells()) * (1 + (len(spec.entry_rules.rules) if spec.entry_rules else 0))
    return n if len(spec.underlyings) == 1 else n + n // len(spec.underlyings)


def _corrected_ci(spec: IndexSpec) -> float:
    return 1.0 - (1.0 - spec.ci) / (n_cells(spec) + spec.prior_cells)


def check_resamples(spec: IndexSpec) -> None:
    """Refuse a corrected CI whose tails would rest on a handful of resamples."""
    tail = (1.0 - _corrected_ci(spec)) / 2.0
    if spec.resamples * tail < MIN_TAIL_DRAWS:
        need = math.ceil(MIN_TAIL_DRAWS / tail)
        msg = f"{n_cells(spec) + spec.prior_cells} cells need resamples >= {need}"
        raise ValueError(msg)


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


def live_drawdown(trades: pd.DataFrame) -> tuple[float, int]:
    """``(largest peak-to-trough loss in dollars, trades taken)`` for one cell and fill level.

    A trade is skipped while ``MAX_OPEN`` are open; one closing that day frees its slot. Open
    trades count at mid less the entry slippage, and an unmarked close keeps the last mark.
    """
    taken: list[Any] = []
    for tr in trades.sort_values("entry_date").itertuples():
        if sum(o.exit_date > tr.entry_date for o in taken) < MAX_OPEN:
            taken.append(tr)
    days = sessions_between(taken[0].entry_date, max(t.exit_date for t in taken))
    at = {d: i for i, d in enumerate(days)}
    pnl = np.zeros(len(days))
    for tr in taken:
        start, end = at[tr.entry_date], at[tr.exit_date]
        slip = (tr.entry_net - tr.entry_net_mid) * MULT
        pnl[start:end] += pd.Series([0.0, *tr.marks]).ffill().to_numpy() - slip
        pnl[end:] += tr.pnl_net
    peak = np.maximum(np.maximum.accumulate(pnl), 0.0)
    return float((peak - pnl).max()), len(taken)


def compare_rules(trades: pd.DataFrame, decisions: pd.DataFrame, spec: IndexSpec) -> pd.DataFrame:
    """Fired against skipped entries per rule, at the best fill, in % of max loss.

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
    level = _corrected_ci(spec)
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
            own_dd = live_drawdown(g[mask])[0]
            turned = [np.roll(mask, k) for k in range(1, len(g))]
            row["rot_return"] = float(
                np.mean([ret[m].mean() >= ret[mask].mean() - 1e-9 for m in turned])
            )
            row["rot_drawdown"] = float(
                np.mean([live_drawdown(g[m])[0] <= own_dd + 1e-9 for m in turned])
            )
        rows.append(row)
    return pd.DataFrame(rows)


def pass_rule(cells: pd.DataFrame) -> pd.DataFrame:
    """The dev conditions of D146 per cell; the largest fill level is the stress fill.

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
        rows.append(
            {
                "underlying": und,
                "strategy": strat,
                "ci_above_0": ci,
                "positive_at_stress_fill": worst_fill,
                "positive_years": years,
                "drawdown_pct": dd,
                "passes": ci
                and worst_fill
                and years >= MIN_POSITIVE_YEARS
                and dd <= MAX_DRAWDOWN_PCT,
            }
        )
    return pd.DataFrame(rows)


def summarize_cells(trades: pd.DataFrame, spec: IndexSpec) -> pd.DataFrame:
    """One row per cell and fill level; returns in % of max loss."""
    if trades.empty:
        return pd.DataFrame()
    level = _corrected_ci(spec)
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
        year = pd.to_datetime(g["entry_date"]).dt.year
        for name in ("net", "delta_adj"):
            by_year = g.groupby(year)[f"r_pnl_{name}"].mean()
            row[f"{name}_by_year"] = {int(y): float(v) for y, v in by_year.items()}
        # The pooled row would need three books in one account: not simulated.
        row["max_dd_usd"], row["live_trades"] = (math.nan, 0) if und == POOLED else live_drawdown(g)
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


def render_index_report(
    meta: dict[str, Any],
    cells: pd.DataFrame,
    skips: pd.DataFrame,
    gaps: pd.DataFrame | None = None,
) -> str:
    """Aggregates only; ThetaData's terms keep raw quotes out of any shared file."""
    ci = f"{meta['ci']:.0%}"
    lines = [
        f"# Index study `{meta['name']}` ({meta['phase']})",
        "",
        meta["question"],
        "",
        f"- Entries {meta['start']} to {meta['end']}: {meta['entry_days']} weekly sessions, "
        f"{meta['trades']} trades.",
        f"- Spec `{meta['spec_hash'][:12]}`, code `{meta['git_sha'][:12]}`, inputs "
        f"`{meta['inputs_sha256'][:12]}`.",
        f"- **Cells: {meta['cells']}** in this run, {meta['prior_cells']} counted from earlier "
        f"runs. Correction: Bonferroni, so the corrected {ci} CI is a "
        f"{meta['corrected_ci']:.3%} interval.",
        f"- CI: bootstrap over blocks of {meta['block_months']} entry month(s), "
        f"{meta['resamples']} resamples, seed {meta['seed']}.",
        "",
        "## Cells (mean per trade, % of max loss)",
        "",
        "`delta-adj` removes entry delta x the underlying's price move. `carry-adj` also "
        "credits those shares with dividends and charges them the T-bill rate.",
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
        "carry-adj",
        "SPY shares",
        "T-bill",
    ]
    lines += _table(head, rows) if rows else ["No trades."]
    if rows:
        lines += [
            "",
            "## Pass rule (D146, dev part)",
            "",
            f"Delta-adjusted: corrected CI above 0, positive at the worst fill, "
            f"{MIN_POSITIVE_YEARS} positive years. Drawdown <= {MAX_DRAWDOWN_PCT:g}% of "
            f"${ACCOUNT_USD:g} at one contract and {MAX_OPEN} positions.",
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
                        "**yes**" if p.passes else "no",
                    ]
                    for p in pass_rule(cells).itertuples()
                ],
            ),
        ]
    if gaps is not None and len(gaps):
        lines += _rule_lines(meta, gaps)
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


def run_index_study(
    spec: IndexSpec,
    data_dir: Path,
    out_dir: Path,
    *,
    cost: CostModel,
    now: dt.datetime,
    git_sha: str,
    holdout: bool = False,
) -> Path:
    """Simulate, summarise and write one run; returns its directory.

    Dev runs are unlimited. The holdout is read once for the whole index track (D146): any
    holdout line in ``<out_dir>/ledger.jsonl`` refuses the next one, whatever the spec.
    """
    check_resamples(spec)
    ledger = out_dir / "ledger.jsonl"
    done = [e for e in read_index_ledger(ledger) if e.phase == "holdout"]
    if holdout and done:
        msg = f"the index holdout was already read by {done[0].name!r} on {done[0].at:%Y-%m-%d}"
        raise StudyRefusedError(msg)
    if not holdout:
        check_entry_window(spec.dev_start, spec.dev_end, holdout=False)
    data = IndexData(data_dir, holdout=holdout)
    if holdout:
        start = HOLDOUT_START
        end = spec.holdout_end or max(data.closes("SPY").index)
    else:
        start, end = spec.dev_start, spec.dev_end
    check_entry_window(start, end, holdout=holdout)
    entries = weekly_entries(start, end)
    trades, skips = simulate(data, spec, entries, cost=cost)
    decisions = decide_entries(data, spec, entries)
    cells = summarize_cells(with_rules(trades, decisions), spec)
    gaps = compare_rules(trades, decisions, spec)
    phase: Literal["dev", "holdout"] = "holdout" if holdout else "dev"
    h = spec_hash(spec)
    n_trades = 0 if trades.empty else int(trades["trade_id"].nunique())
    entry = IndexLedgerEntry(
        at=now,
        name=spec.name,
        spec_hash=h,
        phase=phase,
        start=start,
        end=end,
        cells=n_cells(spec),
        trades=n_trades,
        git_sha=git_sha,
        inputs_sha256=data.inputs_sha256,
    )
    meta = {
        **entry.model_dump(mode="json"),
        "question": spec.question,
        "entry_days": len(entries),
        "prior_cells": spec.prior_cells,
        "correction": "bonferroni",
        "ci": spec.ci,
        "corrected_ci": _corrected_ci(spec),
        "block_months": spec.block_months,
        "resamples": spec.resamples,
        "seed": spec.seed,
        "spec": spec.model_dump(mode="json", by_alias=True),
        "costs": cost.model_dump(mode="json", exclude={"slippage_frac"}),
    }
    run_dir = out_dir / f"{spec.name}-{phase}-{h[:12]}-{now:%Y%m%dT%H%M%S}"
    run_dir.mkdir(parents=True)
    # The holdout counts as spent before anything readable is written.
    with ledger.open("a") as fh:
        fh.write(entry.model_dump_json() + "\n")
    trades.to_parquet(run_dir / "trades.parquet", index=False)
    skips.to_csv(run_dir / "skips.csv", index=False)
    payload = {**meta, "results": json.loads(cells.to_json(orient="records") or "[]")}
    if spec.entry_rules is not None:
        decisions.to_csv(run_dir / "decisions.csv", index=False)
        payload["fired_vs_skipped"] = json.loads(gaps.to_json(orient="records") or "[]")
    (run_dir / "summary.json").write_text(json.dumps(payload, indent=2) + "\n")
    (run_dir / "report.md").write_text(render_index_report(meta, cells, skips, gaps))
    return run_dir
