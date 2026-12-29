"""E33.7 (D200, D221): the tables of docs/RESEARCH/spy-2010-2019.md.

    .venv/bin/python scripts/spy_2010_2019_detail.py <run-dir> [--data-dir data]

It reads the one finished 2010-2019 run and simulates nothing. The verdict is the run's own; the
script stops when :func:`arc.research.gate.judge` gives another one on the saved trades. Written
after the read, so everything else here describes the result and cannot change it.

Two checks ask whether the cost model made the verdict. Same trades, so they are no new versions:

* **Loss capped**: at the higher cost a deep loser is bought back for more than its width, which
  nobody would pay. Here no trade loses more than its max loss.
* **File's own spreads**: without the 1.5 of D217, by the separate arithmetic of
  ``scripts/index_study_reprice.py``. Trades the wider spreads refused stay out.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if TYPE_CHECKING:
    from arc.research.simulate import IndexSpec

BASE = "bull_put_d16_w{}pct_dte30_daybefore"
READS = {
    "+all_four@previous-close": "previous close",
    "+all_four": "entry close",
    "": "no rules",
}
DECIDES = BASE.format("1.2") + "+all_four@previous-close"
#: SPY's closing high and low around each sell-off.
SELL_OFFS = {
    "2011": (dt.date(2011, 7, 22), dt.date(2011, 10, 3)),
    "2015": (dt.date(2015, 7, 20), dt.date(2015, 8, 25)),
    "February 2018": (dt.date(2018, 1, 26), dt.date(2018, 2, 8)),
    "Late 2018": (dt.date(2018, 9, 20), dt.date(2018, 12, 24)),
}
MONEY = ["entry_net", "max_loss", "pnl_net", "pnl_delta_adj"]
out = sys.stdout.write


def load(run_dir: Path) -> tuple[dict[str, Any], IndexSpec, pd.DataFrame, pd.DataFrame]:
    """``(summary, spec, unfiltered trades, decisions)``."""
    from arc.research.simulate import read_index_spec, spec_hash

    meta = json.loads((run_dir / "summary.json").read_text())
    spec = read_index_spec(ROOT / "config" / "index_studies" / f"{meta['name']}.yaml")
    if spec_hash(spec) != meta["spec_hash"] or meta["phase"] != "validation":
        msg = f"{run_dir}: not the 2010-2019 run of the committed spec"
        raise SystemExit(msg)
    votes = pd.read_csv(run_dir / "decisions.csv")
    votes["entry_date"] = pd.to_datetime(votes["entry_date"]).dt.date
    return meta, spec, pd.read_parquet(run_dir / "trades.parquet"), votes


def returns(t: pd.DataFrame) -> pd.DataFrame:
    """Adds ``net`` and ``adj`` (net less the market's move), % of max loss."""
    return t.assign(
        net=100 * t["pnl_net"] / t["max_loss"], adj=100 * t["pnl_delta_adj"] / t["max_loss"]
    )


def capped(book: pd.DataFrame) -> pd.DataFrame:
    """*book* with no loss above the trade's max loss."""
    over = (-book["max_loss"] - book["pnl_net"]).clip(lower=0.0)
    return book.assign(pnl_net=book["pnl_net"] + over, pnl_delta_adj=book["pnl_delta_adj"] + over)


def own_spreads(trades: pd.DataFrame, data_dir: Path, meta: dict[str, Any]) -> pd.DataFrame:
    """The unfiltered *trades* at the option file's spreads as published."""
    from scripts.index_study_reprice import inputs, reprice

    src = inputs(data_dir, meta)._replace(spread_times=1.0)
    new = pd.DataFrame([reprice(tr, src) for _, tr in trades.iterrows()], index=trades.index)
    return trades.assign(**{c: new[c] for c in MONEY})


def table(head: list[str], rows: list[list[str]]) -> None:
    out("\n| " + " | ".join(head) + " |\n" + "|---" * len(head) + "|\n")
    for r in rows:
        out("| " + " | ".join(r) + " |\n")


def pair(a: pd.Series, b: pd.Series) -> str:
    """Average at the low and the high cost."""
    return f"{a.mean():+.1f} / {b.mean():+.1f}" if len(a) else "none"


def skipped(data: Any, spec: IndexSpec, book: pd.DataFrame, votes: pd.DataFrame) -> None:
    """Why weeks that passed the rules have no trade. Entry-day quotes only."""
    from arc.costs import load_cost_model
    from arc.research.simulate import _EntryDay, pick_entry

    cost = load_cost_model()
    fired = votes[(votes["rule"] == "all_four@previous-close") & (votes["outcome"] == "fire")]
    rows = []
    for cell in spec.cells():
        name = cell.strategy + "+all_four@previous-close"
        traded = set(book.loc[book["strategy"] == name, "entry_date"])
        why: dict[str, list[int]] = {}
        for day in sorted(set(fired["entry_date"]) - traded):
            ed = _EntryDay(data, "SPY", day, spec)
            got = pick_entry(ed, cell, spec, cost)
            if not isinstance(got, str):
                msg = f"{day}: {name} can be built but has no trade"
                raise SystemExit(msg)
            why.setdefault(got, []).append(day.year)
        for reason, years in sorted(why.items(), key=lambda r: -len(r[1])):
            count = pd.Series(years).value_counts().sort_index()
            when = ", ".join(f"{y}: {n}" for y, n in count.items())
            rows.append([f"{cell.width:.1%}", reason, str(len(years)), when])
        rows.append([f"{cell.width:.1%}", "**traded**", str(len(traded)), f"of {len(fired)}"])
    table(["width", "reason", "weeks", "by year"], rows)


def accounts(data: Any, book: pd.DataFrame) -> None:
    """One contract a trade in $5,000, next to SPY and T-bills on the same money."""
    from arc.research.account import account_stats, spy_account, strategy_account
    from arc.research.gate import scaled
    from arc.research.report import take_trades

    mine = book[book["strategy"] == DECIDES]
    start, end = dt.date(2010, 1, 4), max(mine["exit_date"])
    rows = []

    def add(name: str, value: pd.Series, taken: str, profit: str) -> None:
        s = account_stats(value)
        rows.append(
            [name, taken, profit, f"${s.end_value:,.0f}", f"{s.annual_return_pct:.1f}%"]
            + [f"{s.max_drawdown_pct:.1f}%", f"{s.worst_month_pct:.1f}% ({s.worst_month})"]
        )

    for label, trades in (("real size", mine), ("scaled to $5 wide", scaled(mine))):
        for n in (1, 2):
            for x, t in trades.groupby("x"):
                got = take_trades(t, n)
                acc = strategy_account(data, t, start, end, interest=True, max_open=n)
                add(
                    f"{label}, {n} open, cost {x:g}",
                    acc["value"],
                    str(len(got)),
                    f"${sum(r.pnl_net for r in got):+,.0f}",
                )
    none = strategy_account(data, mine.iloc[:0], start, end, interest=True)
    add("T-bills only", none["value"], "0", "$0")
    add("SPY, dividends reinvested", spy_account(data, start, end), "-", "-")
    out(f"\n{start} to {end}. Idle cash earns the T-bill rate.\n")
    table(["account", "trades", "from trades", "end", "a year", "drawdown", "worst month"], rows)


def main(argv: list[str] | None = None) -> int:
    from arc.research.data import IndexData
    from arc.research.entry import with_rules
    from arc.research.gate import judge

    ap = argparse.ArgumentParser(description="Tables of the 2010-2019 test (E33.7)")
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    args = ap.parse_args(argv)
    meta, spec, trades, votes = load(args.run_dir)
    book = with_rules(trades, votes)
    verdict = judge(book, spec)
    if verdict.model_dump(mode="json") != meta["gate"]:
        out("the saved trades give another verdict than the run\n")
        return 1
    g, q = spec.gate, spec.quotes
    if g is None or q is None:
        msg = "the spec needs gate and quotes"
        raise SystemExit(msg)
    data = IndexData(
        args.data_dir, years="validation", quotes_from=q.provider, spread_times=q.spread_times
    )
    book = returns(book)
    lo, hi = min(spec.fills), max(spec.fills)
    lost = -100 * g.full_loss

    def cell(name: str) -> tuple[pd.DataFrame, pd.DataFrame]:
        t = book[book["strategy"] == name].sort_values("entry_date")
        return t[t["x"] == lo], t[t["x"] == hi]

    out(f"Verdict: **{verdict.outcome}**\n\n## 1. All versions, low / high cost\n")
    rows = []
    for w in ("1.2", "0.7"):
        for tag, read in READS.items():
            a, b = cell(BASE.format(w) + tag)
            full = b["net"] <= lost
            rows.append(
                [f"{w}%", read, str(len(b)), f"{int(full.sum())} ({100 * full.mean():.1f}%)"]
                + [f"{100 * (1 - b['max_loss'] / (100 * b['width'])).mean():.1f}%"]
                + [f"{(b['net'] > 0).mean():.0%}", pair(a["net"], b["net"])]
                + [pair(a["adj"], b["adj"])]
                + [f"${a['pnl_net'].mean():+.1f} / ${b['pnl_net'].mean():+.1f}"]
            )
    table(
        ["width", "rules read at", "trades", "full losses", "break-even", "won"]
        + ["net", "after market move", "net $ a trade"],
        rows,
    )

    out("\n## 2. Does the cost model make the verdict?\n")
    rows = []
    plain = with_rules(own_spreads(trades, args.data_dir, meta), votes)
    checks = {
        "as in the spec": book,
        "loss capped at max loss": capped(book),
        "file's own spreads": plain,
        "both": capped(plain),
    }
    for name, t in checks.items():
        v = judge(t, spec)
        rows.append(
            [name, v.outcome, f"{v.full_losses} of {v.trades}", f"{v.p_value:.3f}"]
            + [f"{v.average_low_cost:+.1f} / {v.average_high_cost:+.1f}", f"{v.drawdown_pct:.0f}%"]
            + [f"{v.live_average_low_cost:+.1f} / {v.live_average_high_cost:+.1f}"]
        )
    table(
        ["costs", "rule says", "full losses", "p", "average", "drawdown", "average at 0.7%"], rows
    )

    out("\n## 3. Full losses, high cost\n")
    names = {(w, r): BASE.format(w) + r for w in ("1.2", "0.7") for r in list(READS)[:2]}
    full_days = {k: set(cell(n)[1].query("net <= @lost")["entry_date"]) for k, n in names.items()}
    a, b = cell(DECIDES)
    rows = []
    for r in b[b["net"] <= lost].itertuples():
        low = a.loc[a["entry_date"] == r.entry_date, "net"].iloc[0]
        rows.append(
            [str(r.entry_date), str(r.exit_date), f"{100 * (r.spot_exit / r.spot_entry - 1):+.1f}%"]
            + [f"{low:+.0f}% / {r.net:+.0f}%"]
            + ["yes" if r.entry_date in full_days[k] else "no" for k in list(names)[1:]]
        )
    table(
        ["entry", "exit", "SPY", "net, low / high cost"]
        + ["also at entry close", "also at 0.7%", "also at 0.7%, entry close"],
        rows,
    )
    mine = full_days["1.2", "+all_four@previous-close"]
    for (w, tag), days in full_days.items():
        extra = ", ".join(map(str, sorted(days - mine))) or "none"
        out(f"\n- {w}%, {READS[tag]}: {len(days)} full losses; not in the table: {extra}")
    out(f"\n\nWithout the {len(mine)} full losses the other {len(b) - len(mine)} trades average ")
    rest_a, rest_b = (t[~t["entry_date"].isin(mine)] for t in (a, b))
    out(f"{pair(rest_a['net'], rest_b['net'])} net. The full losses average ")
    out(f"{pair(a[a['entry_date'].isin(mine)]['net'], b[b['entry_date'].isin(mine)]['net'])}.\n")

    out("\n## 4. By year of entry, after market move, low / high cost (trades, full losses)\n")
    rows = []
    for year in range(2010, 2020):
        row = [str(year)]
        for name in names.values():
            a, b = (t[[d.year == year for d in t["entry_date"]]] for t in cell(name))
            k = int((b["net"] <= lost).sum())
            row.append(f"{pair(a['adj'], b['adj'])} ({len(b)}, {k})" if len(b) else "none")
        a, b = (t[[d.year == year for d in t["entry_date"]]] for t in cell(DECIDES))
        rows.append([*row, pair(a["net"], b["net"]), f"${b['pnl_net'].sum():+.0f}"])
    head = [f"{w}%, {READS[r]}" for w, r in names]
    table(["year", *head, "net, deciding version", "$ in the year, high cost"], rows)

    out("\n## 5. Sell-offs: trades of the deciding version open at any time in them\n")
    rows = []
    spy = data.closes("SPY")
    for name, (top, low_day) in SELL_OFFS.items():
        a, b = (t[(t["entry_date"] <= low_day) & (t["exit_date"] > top)] for t in cell(DECIDES))
        weeks = votes[votes["entry_date"].between(top, low_day)]
        weeks = weeks[weeks["rule"] == "all_four@previous-close"]
        rows.append(
            [name, f"{top} to {low_day}", f"{100 * (spy[low_day] / spy[top] - 1):+.1f}%"]
            + [str(len(b)), str(int((b["net"] <= lost).sum())), pair(a["net"], b["net"])]
            + [f"${b['pnl_net'].sum():+.0f}"]
            + [f"{int((weeks['outcome'] != 'fire').sum())} of {len(weeks)}"]
        )
    table(
        ["sell-off", "high to low", "SPY", "trades open", "full losses", "net", "$, high cost"]
        + ["entry weeks in it the rules blocked"],
        rows,
    )

    out("\n## 6. One contract in $5,000\n")
    accounts(data, book)
    out("\n## 7. Weeks that passed the rules (previous close)\n")
    skipped(data, spec, book, votes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
