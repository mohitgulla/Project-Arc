"""E33.9 (D219): the published 2020-2023 result on stored closes against the one on official closes.

    .venv/bin/python scripts/index_closes_recheck.py <entry-rules-run> <entry-rules-closes-run>

Committed with the spec, before the run. It reads two finished runs and simulates nothing.
``config/index_studies/entry-rules-closes.yaml`` says what decides.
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

from arc.research.entry import with_rules  # noqa: E402
from arc.research.report import pass_rule, summarize_cells  # noqa: E402
from arc.research.simulate import IndexSpec, read_index_spec, spec_hash  # noqa: E402

SPECS = ("entry-rules", "entry-rules-closes")
HELD = "bull_put_d16_w5_dte30"
BOOKS = {f"{HELD}+all_four": "all four rules", HELD: "no rule"}
AS_PUBLISHED = 272
FULL_LOSS = -90.0  # net return, % of max loss
MOST_CHANGED = 8
out = sys.stdout.write


def load(run_dir: Path, name: str) -> tuple[dict, IndexSpec, pd.DataFrame]:
    """``(summary, spec, SPY trades with their filtered copies)`` of the committed spec's run."""
    meta = json.loads((run_dir / "summary.json").read_text())
    spec = read_index_spec(ROOT / "config" / "index_studies" / f"{name}.yaml")
    if spec_hash(spec) != meta["spec_hash"] or meta["phase"] != "dev":
        msg = f"{run_dir}: not a dev run of {name}"
        raise SystemExit(msg)
    votes = pd.read_csv(run_dir / "decisions.csv")
    votes["entry_date"] = pd.to_datetime(votes["entry_date"]).dt.date
    t = with_rules(pd.read_parquet(run_dir / "trades.parquet"), votes)
    t = t[(t["underlying"] == "SPY") & t["strategy"].isin(BOOKS)]
    pct = {
        n: 100 * t[f"pnl_{c}"] / t["max_loss"] for n, c in (("net", "net"), ("adj", "delta_adj"))
    }
    return meta, spec, t.assign(**pct)


def table(head: list[str], rows: list[list[str]]) -> None:
    out("\n| " + " | ".join(head) + " |\n" + "|---" * len(head) + "|\n")
    for r in rows:
        out("| " + " | ".join(r) + " |\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Old against new closes on 2020-2023 (E33.9)")
    ap.add_argument("old_run", type=Path)
    ap.add_argument("new_run", type=Path)
    args = ap.parse_args(argv)
    _, _, old = load(args.old_run, SPECS[0])
    meta, spec, new = load(args.new_run, SPECS[1])
    runs = {"stored": old, "official": new}
    decides = meta["versions_counted"]

    verdicts: dict[tuple[int, str, str], bool] = {}
    for m in (decides, AS_PUBLISHED):
        out(f"\n## Corrected for {m} versions\n")
        rows = []
        for strategy, label in BOOKS.items():
            for closes, t in runs.items():
                # One spec for both, so that the resampling is the same.
                cells = summarize_cells(t[t["strategy"] == strategy], spec, m)
                p = pass_rule(cells).iloc[0]
                a, b = cells.sort_values("x").iloc[0], cells.sort_values("x").iloc[-1]
                full = t[(t["strategy"] == strategy) & (t["x"] == a["x"])]["net"] <= FULL_LOSS
                verdicts[m, strategy, closes] = bool(p["passes"])
                rows.append(
                    [label, closes, str(a["n"]), str(int(full.sum())), f"{a['win_pct']:.0f}"]
                    + [f"{a[c]:+.2f} / {b[c]:+.2f}" for c in ("net", "delta_adj")]
                    + [f"[{a['delta_adj_lo']:+.2f}, {a['delta_adj_hi']:+.2f}]"]
                    + [f"[{a['delta_adj_lo_corr']:+.2f}, {a['delta_adj_hi_corr']:+.2f}]"]
                    + [" / ".join(f"{v:+.1f}" for v in a["delta_adj_by_year"].values())]
                    + [f"{p['drawdown_pct']:.1f}", "yes" if p["passes"] else "no"]
                )
        table(
            ["book", "closes", "trades", "full losses", "win %", "net", "after market move"]
            + ["90% range", "corrected range", "by year", "drawdown %", "passes"],
            rows,
        )
    main_book = next(iter(BOOKS))
    was, now = (verdicts[decides, main_book, c] for c in runs)
    out(f"\nVerdict at {decides}: stored {was}, official {now}: ")
    out("CHANGED\n" if was != now else "unchanged\n")

    for strategy, label in BOOKS.items():
        a, b = (t[(t["strategy"] == strategy) & (t["x"] == t["x"].min())] for t in runs.values())
        both = a.merge(b, on="entry_date", how="outer", suffixes=("", "_new"), indicator=True)
        only = both["_merge"].value_counts()
        both = both[both["_merge"] == "both"]
        same = both["legs"] == both["legs_new"]
        moved = {c: both[f"{c}_new"] - both[c] for c in ("net", "adj")}
        out(f"\n## {label}: {len(both)} shared trades, {only['left_only']} only with stored, ")
        out(f"{only['right_only']} only with official, {int((~same).sum())} with other strikes\n\n")
        for c, name in (("net", "Net"), ("adj", "After market move")):
            n = int((moved[c].abs() > 0.005).sum())
            out(f"{name}: {n} trades change, mean {moved[c].mean():+.3f}, ")
            out(f"from {moved[c].min():+.2f} to {moved[c].max():+.2f}\n")
        order = (moved["net"].abs() + moved["adj"].abs()).sort_values(ascending=False).index
        table(
            ["entry", "expiry", "short strike", "SPY at entry, stored / official"]
            + ["SPY at exit, stored / official", "net", "after market move"],
            [
                [str(r["entry_date"]), str(r["expiration"])]
                + [f"{int(r['legs'].split()[1][-8:]) / 1000:g}"]
                + [f"{r[c]:.2f} / {r[f'{c}_new']:.2f}" for c in ("spot_entry", "spot_exit")]
                + [f"{r[c]:+.1f} / {r[f'{c}_new']:+.1f}" for c in ("net", "adj")]
                for _, r in both.loc[order[:MOST_CHANGED]].iterrows()
            ],
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
