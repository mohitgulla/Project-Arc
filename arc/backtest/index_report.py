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
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic resolves it at runtime
import json
import math
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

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

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from arc.backtest.costs import CostModel
    from arc.backtest.index_study import ExitRule

__all__ = [
    "IndexLedgerEntry",
    "check_resamples",
    "read_index_ledger",
    "month_bootstrap",
    "n_cells",
    "render_index_report",
    "run_index_study",
    "summarize_cells",
]

POOLED = "ALL"
#: Resampled means that must fall in each corrected tail for the quantile to mean anything.
MIN_TAIL_DRAWS = 10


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
    """Rows with a CI in one run: every cell, plus the pooled row per strategy."""
    n = len(spec.cells())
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
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - block_months + 1, size=(resamples, math.ceil(n / block_months)))
    idx = (starts[:, :, None] + np.arange(block_months)).reshape(resamples, -1)[:, :n]
    drawn = g[idx].sum(axis=1)
    return drawn[:, 0] / drawn[:, 1]


def _ci(draws: np.ndarray, level: float) -> tuple[float, float]:
    if not len(draws):
        return math.nan, math.nan
    a = (1.0 - level) / 2.0
    return float(np.quantile(draws, a)), float(np.quantile(draws, 1.0 - a))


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
        row: dict[str, Any] = {
            "underlying": und,
            "strategy": strat,
            "x": x,
            "n": len(g),
            "win_pct": 100.0 * float((g["pnl_net"] > 0).mean()),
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
        by_year = g.groupby(pd.to_datetime(g["entry_date"]).dt.year)["r_pnl_delta_adj"].mean()
        row["delta_adj_by_year"] = {int(y): float(v) for y, v in by_year.items()}
        rows.append(row)
    return pd.DataFrame(rows)


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [
        "| " + " | ".join(head) + " |",
        "|" + "---|" * len(head),
        *("| " + " | ".join(r) + " |" for r in rows),
    ]


def render_index_report(meta: dict[str, Any], cells: pd.DataFrame, skips: pd.DataFrame) -> str:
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
        "- This report states measurements, not a verdict.",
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
    exit_rule: ExitRule | None = None,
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
    trades, skips = simulate(data, spec, entries, cost=cost, exit_rule=exit_rule)
    cells = summarize_cells(trades, spec)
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
        "spec": spec.model_dump(mode="json"),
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
    (run_dir / "summary.json").write_text(json.dumps(payload, indent=2) + "\n")
    (run_dir / "report.md").write_text(render_index_report(meta, cells, skips))
    return run_dir
