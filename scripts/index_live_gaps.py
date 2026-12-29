"""E33.5 (D200): the tables of docs/RESEARCH/index-live-gaps.md.

    .venv/bin/python scripts/index_live_gaps.py <expiry-run> <width-run>

Committed with the two specs, before any result. It reads two finished runs and simulates
nothing. All intervals are corrected for the larger count of the two runs.

Fixed before the runs:

* **Full loss**: a net loss of at least 90% of the most the trade could lose, as in earlier
  studies. A trade closed a day early can lose nearly everything and miss that line, so losses of
  at least half are counted too.
* **Break-even full-loss rate**: the share of full losses that brings the average to zero.
  *Own credit*: ``1 - max loss / width`` of each trade, averaged. *After closing*: the same with
  what each winner really kept, so the cost of closing early is in it.
* **Dollars a year**: net profit of the trades an account with at most 2 open takes, over 4 years.
* **Wider spread**: the held trade again with the entry's bid-ask cost times 2 and 3. Settlement
  has no spread. Same trades, so it is a cost level and not a new version.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FULL_LOSS, HALF_LOSS = -90.0, -50.0  # net return, % of max loss
YEARS = range(2020, 2024)
SPREADS = (1, 2, 3)
LIVE_CAP = 500.0
HELD, EARLY = "bull_put_d16_w5_dte30", "bull_put_d16_w5_dte30_daybefore"
NARROW, WIDE = (f"bull_put_d16_w{w}pct_dte30_daybefore" for w in ("0.7", "1.2"))
LABELS = {
    HELD: "$5, held to cash settlement",
    EARLY: "$5, closed the day before",
    NARROW: "0.7% wide, closed the day before",
    WIDE: "1.2% wide, closed the day before",
}
READS = {"+all_four": "close", "+all_four@previous-close": "previous close"}
out = sys.stdout.write


def load(run_dir: Path) -> tuple[dict, pd.DataFrame, pd.DataFrame]:
    """``(summary, trades with their filtered copies, decisions)`` of the committed spec's run."""
    from arc.research.entry import with_rules
    from arc.research.simulate import read_index_spec, spec_hash

    meta = json.loads((run_dir / "summary.json").read_text())
    spec = read_index_spec(ROOT / "config" / "index_studies" / f"{meta['name']}.yaml")
    if spec_hash(spec) != meta["spec_hash"] or meta["phase"] != "dev":
        msg = f"{run_dir}: not a dev run of the committed spec"
        raise SystemExit(msg)
    votes = pd.read_csv(run_dir / "decisions.csv")
    votes["entry_date"] = pd.to_datetime(votes["entry_date"]).dt.date
    return meta, returns(with_rules(pd.read_parquet(run_dir / "trades.parquet"), votes)), votes


def returns(t: pd.DataFrame) -> pd.DataFrame:
    """Adds ``net`` and ``adj`` (net less the market's move), % of max loss."""
    return t.assign(
        net=100 * t["pnl_net"] / t["max_loss"], adj=100 * t["pnl_delta_adj"] / t["max_loss"]
    )


def wider(t: pd.DataFrame, times: int) -> pd.DataFrame:
    """The held trades *t* with the entry's bid-ask cost multiplied by *times*."""
    extra = (times - 1) * 100 * (t["entry_net"] - t["entry_net_mid"])
    return returns(
        t.assign(
            entry_net=t["entry_net"] + extra / 100,
            max_loss=t["max_loss"] + extra,
            pnl_net=t["pnl_net"] - extra,
            pnl_delta_adj=t["pnl_delta_adj"] - extra,
        )
    )


def break_even(t: pd.DataFrame) -> tuple[float, float]:
    """``(from each trade's own credit and width, after what closing the winners cost)``, %."""
    own = 1 - t["max_loss"] / (100 * t["width"])
    won = t[t["pnl_net"] > 0]
    kept = won["pnl_net"] / (won["pnl_net"] + won["max_loss"])
    return 100 * float(own.mean()), 100 * float(kept.mean())


def table(head: list[str], rows: list[list[str]]) -> None:
    out("\n| " + " | ".join(head) + " |\n" + "|---" * len(head) + "|\n")
    for r in rows:
        out("| " + " | ".join(r) + " |\n")


def main(argv: list[str] | None = None) -> int:
    from arc.research.report import _ci, live_drawdown, month_bootstrap, take_trades

    ap = argparse.ArgumentParser(description="Tables of the E33.5 live-gap study")
    ap.add_argument("expiry_run", type=Path)
    ap.add_argument("width_run", type=Path)
    args = ap.parse_args(argv)
    runs = [load(args.expiry_run), load(args.width_run)]
    m = max(meta["versions_counted"] for meta, _, _ in runs)
    level = 1 - 0.1 / m
    trades = pd.concat([t for _, t, _ in runs], ignore_index=True)
    lo, hi = trades["x"].min(), trades["x"].max()

    def book(name: str, read: str = "", x: float = lo) -> pd.DataFrame:
        t = trades[(trades["strategy"] == name + read) & (trades["x"] == x)]
        return t.sort_values("entry_date")

    def ranges(values: pd.Series, dates: pd.Series) -> tuple[str, str]:
        kw = {"block_months": 2, "resamples": runs[0][0]["resamples"], "seed": 7}
        draws = month_bootstrap(values, dates, **kw)
        both = [_ci(draws, 0.9), _ci(draws, level)]
        return tuple(f"[{a:+.1f}, {b:+.1f}]" for a, b in both)  # type: ignore[return-value]

    def yearly(t: pd.DataFrame) -> float:
        return sum(r.pnl_net for r in take_trades(t, 2)) / len(YEARS)

    cells = [(s, r) for s in LABELS for r in READS]
    out(f"Intervals corrected for {m} versions.\n\n## 1. Results\n")
    rows, risk = [], []
    for s, r in cells:
        a, b = book(s, r), book(s, r, hi)
        plain, corrected = ranges(a["adj"], a["entry_date"])
        year = a.groupby(pd.to_datetime(a["entry_date"]).dt.year)["adj"].agg(["size", "mean"])
        rows.append(
            [LABELS[s], READS[r], str(len(a))]
            + [str(int((a["net"] <= cut).sum())) for cut in (FULL_LOSS, HALF_LOSS)]
            + [f"{a['net'].mean():+.1f} / {b['net'].mean():+.1f}"]
            + [f"{a['adj'].mean():+.1f} / {b['adj'].mean():+.1f}", plain, corrected]
            + [
                " / ".join(
                    f"{year.loc[y, 'mean']:+.1f} ({int(year.loc[y, 'size'])})"
                    if y in year.index
                    else "none"
                    for y in YEARS
                )
            ]
        )
        dd = [live_drawdown(a, n)[0] for n in (1, 2)]
        own, kept = break_even(a)
        risk.append(
            [LABELS[s], READS[r], f"${a['pnl_net'].mean():+.0f}", f"${a['max_loss'].median():.0f}"]
            + [f"${d:.0f} ({d / 50:.0f}%)" for d in dd]
            + [f"{len(take_trades(a, 2))} of {len(a)}", f"${yearly(a):.0f} / ${yearly(b):.0f}"]
            + [f"{own:.1f}%", f"{kept:.1f}%"]
        )
    table(
        ["trade", "rules read at", "trades", "full losses", "lost half or more", "net"]
        + ["after market move", "90% range", "corrected range", "by year (trades)"],
        rows,
    )
    out("\n## 2. Risk and dollars\n")
    table(
        ["trade", "rules read at", "net a trade", "median max loss", "drawdown, 1 open"]
        + ["drawdown, 2 open", "taken, 2 open", "$ a year, 2 open"]
        + ["break-even, own credit", "break-even, after closing"],
        risk,
    )

    out("\n## 3. Held to settlement with a wider spread at entry\n")
    rows = []
    for r in READS:
        for k in SPREADS:
            a, b = (wider(book(HELD, r, x), k) for x in (lo, hi))
            plain, corrected = ranges(a["adj"], a["entry_date"])
            rows.append(
                [READS[r], f"{k}x", f"{a['net'].mean():+.1f} / {b['net'].mean():+.1f}"]
                + [f"{a['adj'].mean():+.1f} / {b['adj'].mean():+.1f}", plain, corrected]
                + [f"${yearly(a):.0f} / ${yearly(b):.0f}"]
                + [f"{break_even(a)[0]:.1f}% / {break_even(b)[0]:.1f}%"]
                + [f"{int((a['entry_net'] >= 0).sum())} / {int((b['entry_net'] >= 0).sum())}"]
            )
    table(
        ["rules read at", "spread", "net", "after market move", "90% range", "corrected range"]
        + ["$ a year, 2 open", "break-even", "no credit left"],
        rows,
    )

    out("\n## 4. The same weeks, one change at a time (after market move)\n")
    rows = []
    for new, old in ((EARLY, HELD), (NARROW, EARLY), (WIDE, EARLY)):
        for r in READS:
            pair = book(new, r).merge(book(old, r), on="entry_date", suffixes=("", "_old"))
            gap = pair["adj"] - pair["adj_old"]
            rows.append(
                [f"{LABELS[new]} less {LABELS[old]}", READS[r], str(len(pair))]
                + [f"{pair['adj'].mean():+.1f}", f"{pair['adj_old'].mean():+.1f}"]
                + [f"{gap.mean():+.1f}", ranges(gap, pair["entry_date"])[0]]
                + [f"${(pair['pnl_net'] - pair['pnl_net_old']).mean():+.1f}"]
            )
    head = ["change", "rules read at", "shared trades", "new", "old", "difference", "90% range"]
    table([*head, "net $ a trade"], rows)

    out("\n## 5. Weeks and widths\n")
    votes = {s: runs[0 if s in (HELD, EARLY) else 1][2] for s in LABELS}
    rows = []
    for s, r in cells:
        a, v = book(s, r), votes[s]
        fired = v[(v["rule"] == r[1:]) & (v["outcome"] == "fire")]
        unknown = v[(v["rule"] == r[1:]) & (v["outcome"] == "unknown")]
        rows.append(
            [LABELS[s], READS[r], str(len(fired)), str(len(unknown)), str(len(a))]
            + [", ".join(f"${w:g}: {n}" for w, n in a["width"].value_counts().items())]
            + [f"{(100 * a['width'] / a['spot_entry']).median():.2f}%"]
            + [f"{a['entry_delta'].mean():.3f}", str(int((a["max_loss"] > LIVE_CAP).sum()))]
            + [", ".join(f"{k}: {n}" for k, n in a["exit_reason"].value_counts().items())]
        )
    head = ["trade", "rules read at", "weeks passed", "unknown", "trades", "widths", "median width"]
    table([*head, "entry delta", "over $500", "exits"], rows)

    out("\n## 6. Every week, no rules: held against closed the day before\n")
    pair = book(HELD).merge(book(EARLY), on="entry_date", suffixes=("", "_early"))
    full, early = pair["net"] <= FULL_LOSS, pair["net_early"] <= FULL_LOSS
    table(
        ["", "held", "closed the day before"],
        [
            ["trades", str(len(pair)), str(len(pair))],
            ["full losses", str(int(full.sum())), str(int(early.sum()))],
            ["lost half or more"]
            + [str(int((pair[c] <= HALF_LOSS).sum())) for c in ("net", "net_early")],
            ["after market move", *(f"{pair[c].mean():+.1f}" for c in ("adj", "adj_early"))],
            [
                "the held full losses",
                *(f"{pair[c][full].mean():+.0f}" for c in ("net", "net_early")),
            ],
            ["the early full losses"]
            + [f"{pair[c][early].mean():+.0f}" for c in ("net", "net_early")],
        ],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
