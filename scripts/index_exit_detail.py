"""E30.5 (D146): the exit study's SPY tables, and how far a daily close misses each exit level.

    .venv/bin/python scripts/index_exit_detail.py <run-dir>

Reads one finished run; simulates nothing and gives no new interval, so it adds no cell.

"At the level" replaces the mid P&L of each early close by exactly the rule's level (+50% or
-100% of the credit) and keeps the same trades, days and costs. For the stop that is the best an
intraday order could do on these days. It says nothing about stops hit and recovered within a
day, which closing data cannot show.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

#: Exit name -> its P&L level in % of the credit; None = decided by the calendar.
LEVELS = {"hold": None, "profit50": 50.0, "dte21": None, "profit50dte21": 50.0, "stop2x": -100.0}
FULL_LOSS = -90.0  # net return, % of max loss
out = sys.stdout.write


def load(run_dir: Path) -> pd.DataFrame:
    t = pd.read_parquet(run_dir / "trades.parquet")
    t = t[t["underlying"] == "SPY"].copy()
    tail = t["strategy"].str.rsplit("_", n=1).str[-1]
    t["exit"] = tail.where(tail.isin(list(LEVELS)), "hold")
    for name, col in (("net", "pnl_net"), ("adj", "pnl_delta_adj"), ("mid", "pnl_mid")):
        t[name] = 100 * t[col] / t["max_loss"]
    t["adj_mid"] = t["adj"] + 100 * t["cost"] / t["max_loss"]  # no costs at all
    t["pct_credit"] = -t["pnl_mid"] / t["entry_net_mid"]
    t["year"] = pd.to_datetime(t["entry_date"]).dt.year
    return t


def main(argv: list[str] | None = None) -> int:
    from arc.backtest.index_report import live_drawdown, worst_month

    ap = argparse.ArgumentParser(description="SPY detail of the E30.5 exit study")
    ap.add_argument("run_dir", type=Path)
    t = load(ap.parse_args(argv).run_dir)
    base = t[t["x"] == t["x"].min()]
    hold = base[base["exit"] == "hold"].set_index("entry_date")
    overshoot = 0.0

    out("| exit | n | avg win / loss | full losses | cost share % | net | delta-adj | no costs ")
    out("| delta-adj by year | net by year | worst month $ | drawdown $ | trades taken |\n")
    out("|---" * 13 + "|\n")
    for name in LEVELS:
        g = base[base["exit"] == name]
        won = g["pnl_net"] > 0
        adj, net = (g.groupby("year")[c].mean() for c in ("adj", "net"))
        dollars, month = worst_month(g)
        dd, taken = live_drawdown(g)
        out(f"| {name} | {len(g)} | {g.loc[won, 'net'].mean():+.0f} ")
        out(f"/ {g.loc[~won, 'net'].mean():+.0f} ")
        out(f"| {int((g['net'] <= FULL_LOSS).sum())} ")
        out(f"| {g['cost'].sum() / g['entry_net_mid'].abs().sum():.1f} ")
        out(f"| {g['net'].mean():+.1f} | {g['adj'].mean():+.1f} | {g['adj_mid'].mean():+.1f} ")
        out(f"| {' / '.join(f'{v:+.1f}' for v in adj)} | {' / '.join(f'{v:+.1f}' for v in net)} ")
        out(f"| {dollars:+.0f} ({month}) | {dd:.0f} | {taken} |\n")

    out("\nEarly closes against the same trades held:\n")
    for name in ("profit50", "dte21", "profit50dte21", "stop2x"):
        g = base[(base["exit"] == name) & (base["exit_reason"] != "expiry")]
        same = hold.loc[g["entry_date"]]
        lost = same["net"] <= FULL_LOSS
        rows = g.set_index("entry_date")["net"]
        out(f"- {name}: {len(g)} early; held, {int((same['pnl_net'] > 0).sum())} of them won and ")
        out(f"{int(lost.sum())} lost everything; mean net {rows.mean():+.1f} early, ")
        out(f"{same['net'].mean():+.1f} held; on the full losses {rows[lost].mean():+.1f} early\n")

    out("\nHow far the close is past the level (mid P&L, % of credit):\n")
    for name, level in LEVELS.items():
        if level is None:
            continue
        g = base[(base["exit"] == name) & base["exit_reason"].str.contains("pnl")]
        q = g["pct_credit"].quantile([0.0, 0.25, 0.5, 0.75, 1.0]).round(0).astype(int).tolist()
        out(f"- {name}: level {level:+.0f}, {len(g)} closes, mean {g['pct_credit'].mean():+.0f}, ")
        out(f"min / quartiles / max {q}\n")
        shift = 100 * (level * -g["entry_net_mid"] - g["pnl_mid"]) / g["max_loss"]
        everyone = base[base["exit"] == name]
        gain = shift.sum() / len(everyone)
        out(f"  at the level: delta-adj {everyone['adj'].mean() + gain:+.1f} ")
        out(f"instead of {everyone['adj'].mean():+.1f}, net {everyone['net'].mean() + gain:+.1f} ")
        out(f"instead of {everyone['net'].mean():+.1f}\n")
        if name == "profit50":
            overshoot = gain

    g = base[(base["exit"] == "profit50") & (base["exit_reason"] == "expiry")]
    best = 100 * g["marks"].map(lambda m: pd.Series(m).max()) / (-100 * g["entry_net_mid"])
    full = g["net"] <= FULL_LOSS
    out(f"\nTrades that never closed at +50%: {len(g)}, {int(full.sum())} of them full losses. ")
    out("Best close of each full loss, % of credit: ")
    out(f"{sorted(best[full].round(0).astype(int).tolist(), reverse=True)}\n")
    for near in (40, 30, 20, 0):
        # Suppose an intraday high took profit on every loss whose best close got this near.
        hit = full & (best >= near)
        everyone = base[base["exit"] == "profit50"]
        won = 0.5 * -g["entry_net_mid"] * 100 - g["cost"]
        extra = (100 * (won - g["pnl_net"]) / g["max_loss"])[hit].sum() / len(everyone)
        out(f"- if those that came within {near}% had touched it: {int(hit.sum())} trades, ")
        out(f"net {everyone['net'].mean() + extra:+.1f}, ")
        out(f"and {everyone['net'].mean() + extra + overshoot:+.1f} with all others at the level\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
