"""E30.9 (D146): entry counts, detail and the two-way book of the both-directions study.

    .venv/bin/python scripts/index_two_way.py counts [--data-dir data]
    .venv/bin/python scripts/index_two_way.py detail <bear-run> <pullback-run> <entry-rules-run>

Committed with the specs, before any result. The verdict per cell is in each run's
``report.md``; nothing printed here can make a cell pass.

``counts`` prints trades per cell and year and no outcome, so it can be read before the runs.

``detail`` reads three finished runs (the third is E30.4's, for its ``all_four`` decisions):

1. SPY, every book: net by year, full losses, live book.
2. The largest SPY losses of each bearish rule, by entry month.
3. The rebounds: bearish trades open at a SPY low, or entered before the rebound's high. The
   windows are the well-known lows and highs of SPY closes, fixed here before the run.
4. Rules read at the previous close (robustness only), all inputs, fills at the entry close.
5. The two-way book: E30.4's ``all_four`` put spread plus ``downtrend`` bear calls in one $5,000
   account, plus ``downtrend`` bear puts in another, next to the put spread alone and SPY.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SPECS = ("two-way-bear", "two-way-pullback")
FULL_LOSS = -90.0  # net return, % of max loss
#: Low close -> high close of the rebound that followed.
REBOUNDS = (
    (dt.date(2020, 3, 23), dt.date(2020, 6, 8)),
    (dt.date(2022, 3, 14), dt.date(2022, 3, 29)),
    (dt.date(2022, 6, 16), dt.date(2022, 8, 16)),
    (dt.date(2022, 10, 12), dt.date(2022, 11, 30)),
)
out = sys.stdout.write


def table(head: list[str], rows: list[list[str]]) -> None:
    out("\n| " + " | ".join(head) + " |\n" + "|---" * len(head) + "|\n")
    for r in rows:
        out("| " + " | ".join(r) + " |\n")


def counts(data_dir: Path) -> int:
    from arc.backtest.costs import load_cost_model
    from arc.backtest.index_entry import decide_entries, with_rules
    from arc.backtest.index_study import IndexData, read_index_spec, simulate, weekly_entries

    rows, unknown = [], 0
    for name in SPECS:
        spec = read_index_spec(ROOT / "config" / "index_studies" / f"{name}.yaml")
        entries = weekly_entries(spec.dev_start, spec.dev_end)
        data = IndexData(data_dir)
        trades, _ = simulate(data, spec, entries, cost=load_cost_model())
        decisions = decide_entries(data, spec, entries)
        unknown += int((decisions["outcome"] == "unknown").sum())
        book = with_rules(trades, decisions)
        book = book[book["x"] == book["x"].min()]
        year = pd.to_datetime(book["entry_date"]).dt.year
        for (und, strat), g in book.groupby(["underlying", "strategy"], sort=False):
            n = g.groupby(year).size()
            by_year = " / ".join(str(int(n.get(y, 0))) for y in range(2020, 2024))
            few = spec.min_trades is not None and len(g) < spec.min_trades
            rows.append([str(und), str(strat), str(len(g)), by_year, "too few" if few else ""])
    table(["underlying", "strategy", "trades", "2020 / 21 / 22 / 23", ""], rows)
    out(f"\nDecisions with a missing input: {unknown}\n")
    return 0


def load(run_dir: Path) -> tuple[dict, pd.DataFrame, pd.DataFrame]:
    """``(summary, SPY trades with returns, SPY decisions)`` of the committed spec's run."""
    from arc.backtest.index_study import read_index_spec, spec_hash

    meta = json.loads((run_dir / "summary.json").read_text())
    spec = read_index_spec(ROOT / "config" / "index_studies" / f"{meta['name']}.yaml")
    if spec_hash(spec) != meta["spec_hash"] or meta["phase"] != "dev":
        msg = f"{run_dir}: not a dev run of the committed spec"
        raise SystemExit(msg)
    t = pd.read_parquet(run_dir / "trades.parquet")
    t = t[t["underlying"] == "SPY"].copy()
    t["net"] = 100 * t["pnl_net"] / t["max_loss"]
    t["adj"] = 100 * t["pnl_delta_adj"] / t["max_loss"]
    d = pd.read_csv(run_dir / "decisions.csv")
    d["entry_date"] = pd.to_datetime(d["entry_date"]).dt.date
    return meta, t, d[d["underlying"] == "SPY"]


def years(g: pd.DataFrame, col: str) -> str:
    m = g.groupby(pd.to_datetime(g["entry_date"]).dt.year)[col].mean()
    return " / ".join(f"{m[y]:+.1f}" if y in m.index else "none" for y in range(2020, 2024))


def detail(bear_dir: Path, pull_dir: Path, bull_dir: Path, data_dir: Path) -> int:
    from arc.backtest.index_account import account_stats, spy_account, strategy_account
    from arc.backtest.index_entry import decide_entries, with_rules
    from arc.backtest.index_report import (
        _ci,
        live_drawdown,
        month_bootstrap,
        take_trades,
        worst_month,
    )
    from arc.backtest.index_study import IndexData, read_index_spec
    from arc.utils.calendar import previous_session, sessions_between

    runs = [load(bear_dir), load(pull_dir)]
    _, bull, bull_votes = load(bull_dir)
    data = IndexData(data_dir)
    low = bull["x"].min()

    out("\n## 1. SPY books, 0.25 fill\n")
    rows = []
    books: dict[str, pd.DataFrame] = {}
    for _, t, d in runs:
        for name, g in with_rules(t, d).groupby("strategy", sort=False):
            books[str(name)] = g
            a = g[g["x"] == low]
            won = a["pnl_net"] > 0
            usd, month = worst_month(a)
            dd, taken = live_drawdown(a)
            rows.append(
                [
                    str(name),
                    str(len(a)),
                    f"{a.loc[won, 'net'].mean():+.0f} / {a.loc[~won, 'net'].mean():+.0f}",
                    str(int((a["net"] <= FULL_LOSS).sum())),
                    f"{a['pnl_net'].mean():+.0f}",
                    years(a, "net"),
                    years(a, "adj"),
                    f"{usd:+.0f} ({month})",
                    f"{dd:.0f}",
                    str(taken),
                ]
            )
    head = ["book", "n", "avg win / loss", "full losses", "net $ a trade", "net by year"]
    table([*head, "delta-adj by year", "worst month $", "drawdown $", "trades taken"], rows)

    bearish = {k: g[g["x"] == low] for k, g in books.items() if k.startswith("bear") and "+" in k}
    out("\n## 2. Largest SPY losses\n")
    for name, a in bearish.items():
        worst = a.nsmallest(10, "pnl_net")
        out(f"\n{name}, ten worst: ")
        out(", ".join(f"{r.entry_date} {r.pnl_net:+.0f}" for r in worst.itertuples()) + "\n")
        full = a[a["net"] <= FULL_LOSS]
        by_month = full.groupby(pd.to_datetime(full["entry_date"]).dt.strftime("%Y-%m")).size()
        out(f"full losses by entry month: {by_month.to_dict()}\n")

    out("\n## 3. Rebounds: open at the low, or entered from the low to the high\n")
    rows = []
    for name, a in bearish.items():
        for lo, hi in REBOUNDS:
            at_low = a[(a["entry_date"] < lo) & (a["exit_date"] > lo)]
            inside = a[(a["entry_date"] >= lo) & (a["entry_date"] <= hi)]
            for label, g in (("open at the low", at_low), ("entered in it", inside)):
                rows.append(
                    [
                        name,
                        f"{lo} to {hi}",
                        label,
                        str(len(g)),
                        str(int((g["net"] <= FULL_LOSS).sum())),
                        f"{g['pnl_net'].sum():+.0f}",
                        f"{g['net'].mean():+.0f}" if len(g) else "-",
                    ]
                )
        rest = a["entry_date"].map(
            lambda d: not any(lo - dt.timedelta(days=32) <= d <= hi for lo, hi in REBOUNDS)
        )
        g = a[rest]
        cells = [
            name,
            "all other entries",
            "",
            str(len(g)),
            str(int((g["net"] <= FULL_LOSS).sum())),
        ]
        rows.append([*cells, f"{g['pnl_net'].sum():+.0f}", f"{g['net'].mean():+.0f}"])
    table(["book", "rebound", "trades", "n", "full losses", "net $", "net, % of max loss"], rows)

    out("\n## 4. Rules read at the previous close (robustness only)\n")
    rows = []
    for meta, t, _ in runs:
        spec = read_index_spec(ROOT / "config" / "index_studies" / f"{meta['name']}.yaml")
        spec = spec.model_copy(update={"underlyings": ["SPY"]})
        before = {previous_session(d): d for d in sorted(set(t["entry_date"]))}
        late = decide_entries(data, spec, list(before))
        late["entry_date"] = late["entry_date"].map(before)
        for name, g in with_rules(t, late).groupby("strategy", sort=False):
            if "+" not in str(name):
                continue
            a, b = g[g["x"] == g["x"].min()], g[g["x"] == g["x"].max()]
            draws = month_bootstrap(
                a["adj"],
                a["entry_date"],
                block_months=spec.block_months,
                resamples=spec.resamples,
                seed=spec.seed,
            )
            (lo, hi), (lo2, hi2) = _ci(draws, spec.ci), _ci(draws, meta["corrected_ci"])
            own = books[str(name)]
            rows.append(
                [
                    str(name),
                    f"{len(a)} ({len(set(a['entry_date']) & set(own['entry_date']))} shared)",
                    f"{a['net'].mean():+.1f}",
                    f"{a['adj'].mean():+.1f}",
                    f"[{lo:+.1f}, {hi:+.1f}]",
                    f"[{lo2:+.1f}, {hi2:+.1f}]",
                    f"{b['adj'].mean():+.1f}",
                    years(a, "adj"),
                    f"{100 * live_drawdown(a)[0] / 5000:.0f}",
                ]
            )
    head = ["book", "n", "net", "delta-adj", "90% CI", "corrected CI", "delta-adj, 0.5 fill"]
    table([*head, "delta-adj by year", "drawdown %"], rows)

    out("\n## 5. One $5,000 account\n")
    fired = set(
        bull_votes[(bull_votes["rule"] == "all_four") & (bull_votes["outcome"] == "fire")][
            "entry_date"
        ]
    )
    put = bull[bull["entry_date"].isin(fired)]
    legs = {
        k.split("_d")[0].split("_L")[0]: g for k, g in books.items() if k.endswith("+downtrend")
    }
    accounts = {
        "put spread alone": put,
        "put spread + bear call": pd.concat([put, legs["bear_call"]]),
        "put spread + bear put": pd.concat([put, legs["bear_put"]]),
    }
    start = min(bull["entry_date"])
    end = sessions_between(dt.date(2023, 12, 1), dt.date(2023, 12, 31))[-1]
    out(f"\n{start} to {end}\n")
    rows = []
    for name, book in accounts.items():
        for x in sorted(book["x"].unique()):
            for interest in (True, False):
                one = book[book["x"] == x]
                acc = strategy_account(data, one, start, end, interest=interest)
                s = account_stats(acc["value"])
                taken = take_trades(one)
                rows.append(
                    [
                        name,
                        f"{x:g}",
                        "yes" if interest else "no",
                        f"{s.end_value:,.0f}",
                        f"{s.annual_return_pct:+.1f}",
                        f"{s.max_drawdown_pct:.1f}",
                        f"{s.worst_month_pct:+.1f} ({s.worst_month})",
                        f"{100 * (acc['open'] > 0).mean():.0f}",
                        f"{len(taken)} of {len(one)}",
                        f"{sum(t.pnl_net for t in taken):+.0f}",
                        f"{acc['free'].min():,.0f}",
                    ]
                )
    s = account_stats(spy_account(data, start, end))
    worst = f"{s.worst_month_pct:+.1f} ({s.worst_month})"
    row = ["SPY, dividends reinvested", "-", "-", f"{s.end_value:,.0f}"]
    row += [f"{s.annual_return_pct:+.1f}", f"{s.max_drawdown_pct:.1f}", worst, "100"]
    rows.append([*row, "-", "-", "-"])
    head = ["account", "fill x", "interest", "end $", "a year %", "max drawdown %", "worst month %"]
    table(
        [*head, "days with a position %", "trades taken", "trade P&L $", "lowest free cash $"], rows
    )

    out("\nTrade P&L by leg and entry year, 0.25 fill, trades the account took:\n")
    rows = []
    for name, book in accounts.items():
        got = pd.DataFrame(take_trades(book[book["x"] == low]))
        for strat, g in got.groupby("strategy", sort=False):
            usd = g.groupby(pd.to_datetime(g["entry_date"]).dt.year)["pnl_net"].agg(["size", "sum"])
            cells = [
                f"{usd.loc[y, 'sum']:+.0f} ({int(usd.loc[y, 'size'])})"
                if y in usd.index
                else "none"
                for y in range(2020, 2024)
            ]
            rows.append([name, str(strat), *cells, f"{g['pnl_net'].sum():+.0f} ({len(g)})"])
    table(["account", "leg", "2020", "2021", "2022", "2023", "total"], rows)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Both-directions study: counts and detail (E30.9)")
    sub = ap.add_subparsers(dest="command", required=True)
    c = sub.add_parser("counts")
    d = sub.add_parser("detail")
    for name in ("bear_run", "pullback_run", "entry_rules_run"):
        d.add_argument(name, type=Path)
    for p in (c, d):
        p.add_argument("--data-dir", type=Path, default=Path("data"))
    args = ap.parse_args(argv)
    if args.command == "counts":
        return counts(args.data_dir)
    return detail(args.bear_run, args.pullback_run, args.entry_rules_run, args.data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
