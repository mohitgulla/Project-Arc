"""E30.4 (D146): is the one passing cell of the entry-rule study real or lucky?

    .venv/bin/python scripts/index_entry_robustness.py <run-dir> [--data-dir data]

Written after the study run (SPY put spread with all four rules passed) and before any
output of this script. It never changes a rule or a threshold. The verdict of the study stays
what the pre-set pass rule says; these checks say how far to trust it.

1. **Inputs again**: every SPY decision recomputed from the raw files, without ``arc.rules``
   or the study's IV code.
2. **Interval**: the corrected interval at other seeds and block lengths.
3. **Unseen full losses**: a bootstrap cannot draw a loss the sample does not hold. This
   gives the exact binomial upper bound on the full-loss rate, and the rate that would bring
   the mean to zero.
4. **Other entry days**: the same cell and rules, entered on the 2nd to 5th session of each
   week instead of the 1st. This views new outcomes: 8 more cells (4 days, with and without
   the rules).
5. **Yesterday's inputs** (added after seeing 1-4, before its own output): the study reads the
   close it also fills at, which live cannot do. Same trades, with the three market rules read
   at the previous session's close and the event rule on the entry day. One more cell.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
from pathlib import Path
from statistics import median

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.index_study_reprice import black, chain  # noqa: E402

RULE = "all_four"
EXTRA_CELLS = 9
FULL_LOSS = -90.0  # net return, % of max loss
out = sys.stdout.write


def _iv(price: float, call: bool, f: float, k: float, t: float, df: float) -> float:
    lo, hi = 0.01, 5.0
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if black(call, f, k, t, df, mid)[0] > price else (mid, hi)
    return (lo + hi) / 2


def raw_iv30(data: Path, day: dt.date, spot: float, r: float) -> float:
    q = chain(data, "SPY", day)
    q = q[(q["bid"] > 0) & (q["ask"] > q["bid"])]
    points = {}
    dtes = sorted({(e - day).days for e in q["expiration"]})
    for d in (
        max(x for x in dtes if 7 <= x <= 30),
        min(x for x in dtes if 30 <= x <= 75),
    ):
        e = q[q["expiration"] == day + dt.timedelta(days=d)]
        t, df = d / 365, math.exp(-r * d / 365)
        mids = {(x.right, x.strike): (x.bid + x.ask) / 2 for x in e.itertuples()}
        pairs = [k for rt, k in mids if rt == "put" and ("call", k) in mids]
        pairs.sort(key=lambda k: (abs(mids["call", k] - mids["put", k]), k))
        fwd = median(k + (mids["call", k] - mids["put", k]) / df for k in pairs[:5])
        k = min((k for _, k in mids), key=lambda x: abs(x - spot))
        ivs = [_iv(m, rt == "call", fwd, k, t, df) for (rt, s), m in mids.items() if s == k]
        points[d] = sum(ivs) / len(ivs)
    (d1, v1), (d2, v2) = min(points.items()), max(points.items())
    if d1 == d2:
        return v1
    w1, w2 = v1 * v1 * d1, v2 * v2 * d2
    return math.sqrt((w1 + (w2 - w1) * (30 - d1) / (d2 - d1)) / 30)


def check_inputs(data: Path, decisions: pd.DataFrame) -> None:
    import yaml

    def closes(folder: str, name: str) -> pd.Series:
        s = pd.read_parquet(data / folder / f"{name}.parquet").set_index("date")["close"]
        s.index = [pd.Timestamp(d).date() for d in s.index]
        return s[[d < dt.date(2024, 1, 1) for d in s.index]].astype(float)

    own, early = closes("underlying_daily", "SPY"), closes("market_index", "SPY")
    spy = pd.concat([early[early.index < own.index.min()], own]).sort_index()
    vix, vix3m = closes("market_index", "VIX"), closes("market_index", "VIX3M")
    rates = pd.read_parquet(data / "rates" / "treasury_3m.parquet")
    macro = yaml.safe_load(
        (ROOT / "config" / "backtest" / "macro_calendar_2020_2026.yaml").read_text()
    )
    sessions = list(spy.index)
    want = decisions[(decisions["underlying"] == "SPY")].set_index(["entry_date", "rule"])
    days = sorted(set(want.index.get_level_values(0)))
    different, worst_iv, close_calls = [], 0.0, 0
    for day in days:
        i = sessions.index(day)
        s = spy.iloc[: i + 1]
        r = float(rates[rates["date"] <= day]["rate"].iloc[-1])
        rv = float(np.log(s / s.shift()).iloc[-20:].std(ddof=1)) * math.sqrt(252)
        gap = (raw_iv30(data, day, float(s.iloc[-1]), r) - rv) * 100
        worst_iv = max(worst_iv, abs(gap - want.loc[(day, "iv_over_rv"), "iv_minus_rv_pts"]))
        close_calls += abs(gap) < 0.5
        soon = {day + dt.timedelta(days=n) for n in range(15)}
        # Weekdays that are not SPY sessions are holidays; Good Friday CPI days still count.
        events = [e for k in ("fomc", "cpi") for e in macro[k] if e in soon]
        far = all(sum(day < x <= e for x in sessions) > 2 for e in events)
        mine = {
            "uptrend": s.iloc[-1] > s.iloc[-200:].mean(),
            "contango": vix3m[day] > vix[day],
            "iv_over_rv": gap > 0,
            "no_event": far,
        }
        mine[RULE] = all(mine.values())
        different += [
            (day, k) for k, v in mine.items() if v != (want.loc[(day, k), "outcome"] == "fire")
        ]
    out(f"\n1. Inputs again: {len(days)} days x 5 rules, {len(different)} different decisions")
    out(f"{[f'{d} {k}' for d, k in different] or ''}; largest IV gap {worst_iv:.3f} points; ")
    out(f"{close_calls} days within 0.5 points of the IV threshold\n")


def main(argv: list[str] | None = None) -> int:
    from scipy.stats import beta

    from arc.costs import load_cost_model
    from arc.research.data import IndexData
    from arc.research.entry import decide_entries, with_rules
    from arc.research.report import (
        ACCOUNT_USD,
        _ci,
        live_drawdown,
        month_bootstrap,
    )
    from arc.research.simulate import read_index_spec, simulate, spec_hash
    from arc.utils.calendar import previous_session, sessions_between

    ap = argparse.ArgumentParser(description="Robustness of the E30.4 pass")
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    args = ap.parse_args(argv)
    meta = json.loads((args.run_dir / "summary.json").read_text())
    spec = read_index_spec(ROOT / "config" / "index_studies" / f"{meta['name']}.yaml")
    if spec_hash(spec) != meta["spec_hash"]:
        sys.stderr.write("the committed spec is not the one this run used\n")
        return 1
    spec = spec.model_copy(update={"underlyings": ["SPY"]})
    m = meta["cells"] + meta["prior_cells"]
    level, wider = (1 - 0.1 / n for n in (m, m + EXTRA_CELLS))
    decisions = pd.read_csv(args.run_dir / "decisions.csv")
    decisions["entry_date"] = pd.to_datetime(decisions["entry_date"]).dt.date
    trades = pd.read_parquet(args.run_dir / "trades.parquet")
    trades = trades[trades["underlying"] == "SPY"]
    trades["r"] = 100 * trades["pnl_delta_adj"] / trades["max_loss"]
    trades["net"] = 100 * trades["pnl_net"] / trades["max_loss"]
    base = trades[trades["x"] == trades["x"].min()]
    fires = decisions[(decisions["rule"] == RULE) & (decisions["underlying"] == "SPY")]
    fires = set(fires[fires["outcome"] == "fire"]["entry_date"])
    kept = base[base["entry_date"].isin(fires)]

    check_inputs(args.data_dir, decisions)

    out(f"\n2. Corrected interval (lower end), mean {kept['r'].mean():+.1f}, {m} cells\n")
    for blocks in (1, 2, 3, 6):
        lows = [
            _ci(
                month_bootstrap(
                    kept["r"], kept["entry_date"], block_months=blocks, resamples=200_000, seed=s
                ),
                level,
            )[0]
            for s in (1, 2, 3)
        ]
        out(f"   blocks of {blocks} months, 3 seeds: {[round(x, 1) for x in lows]}\n")

    full = base["net"] <= FULL_LOSS
    k, n = int((kept["net"] <= FULL_LOSS).sum()), len(kept)
    months = pd.to_datetime(kept["entry_date"]).dt.to_period("M").nunique()
    loss = float(base.loc[full, "r"].mean())
    rest = float(kept.loc[kept["net"] > FULL_LOSS, "r"].mean())
    out(f"\n3. Full losses: {k} of {n} filtered, {int(full.sum())} of {len(base)} unfiltered. ")
    out(f"Mean of a full loss {loss:+.1f}, of the other filtered trades {rest:+.1f}.\n")
    out(f"   Loss rate that brings the mean to 0: {rest / (rest - loss):.1%}\n")
    for label, size in (("trades", n), ("months with a trade", months)):
        for name, tail in (("90% CI", 0.05), ("corrected", (1 - level) / 2)):
            p = float(beta.ppf(1 - tail, k + 1, size - k))
            out(f"   {size} {label}, {name}: rate up to {p:.1%}, ")
            out(f"mean then {p * loss + (1 - p) * rest:+.1f}\n")

    out(f"\n4. Other entry days (corrected for {m + EXTRA_CELLS} cells)\n")
    out("| session of the week | book | n | full losses | net | delta-adj | 90% CI | corrected ")
    out("| delta-adj, 0.5 fill | by year | drawdown % |\n" + "|---" * 11 + "|\n")
    weeks: dict[tuple[int, int], list[dt.date]] = {}
    for d in sessions_between(spec.dev_start, spec.dev_end):
        iso = d.isocalendar()
        weeks.setdefault((iso.year, iso.week), []).append(d)
    data = IndexData(args.data_dir)
    pooled = []
    for nth in range(5):
        entries = [w[nth] for w in weeks.values() if len(w) > nth]
        got, _ = simulate(data, spec, entries, cost=load_cost_model())
        both = with_rules(got, decide_entries(data, spec, entries))
        both["r"] = 100 * both["pnl_delta_adj"] / both["max_loss"]
        both["net"] = 100 * both["pnl_net"] / both["max_loss"]
        for name, g in both.groupby("strategy", sort=False):
            if "+" in name and not name.endswith(f"+{RULE}"):
                continue
            a, b = g[g["x"] == g["x"].min()], g[g["x"] == g["x"].max()]
            if "+" in name:
                pooled.append(a)
            draws = month_bootstrap(
                a["r"], a["entry_date"], block_months=2, resamples=spec.resamples, seed=spec.seed
            )
            year = a.groupby(pd.to_datetime(a["entry_date"]).dt.year)["r"].mean()
            lo, hi = _ci(draws, 0.9)
            lo2, hi2 = _ci(draws, wider)
            out(f"| {nth + 1} | {RULE if '+' in name else 'unfiltered'} | {len(a)} ")
            out(f"| {int((a['net'] <= FULL_LOSS).sum())} | {a['net'].mean():+.1f} ")
            out(f"| {a['r'].mean():+.1f} | [{lo:+.1f}, {hi:+.1f}] | [{lo2:+.1f}, {hi2:+.1f}] ")
            out(f"| {b['r'].mean():+.1f} | {' / '.join(f'{v:+.1f}' for v in year)} ")
            out(f"| {100 * live_drawdown(a)[0] / ACCOUNT_USD:.0f} |\n")
    p = pd.concat(pooled)
    draws = month_bootstrap(
        p["r"], p["entry_date"], block_months=2, resamples=spec.resamples, seed=spec.seed
    )
    out(f"\n   All five days, {RULE}: {len(p)} trades, delta-adj {p['r'].mean():+.1f}, ")
    out(f"90% CI {[round(x, 1) for x in _ci(draws, 0.9)]}, ")
    out(f"corrected {[round(x, 1) for x in _ci(draws, wider)]}\n")
    worst = p[p["net"] <= FULL_LOSS]
    out(f"   Full losses entered on: {', '.join(str(d) for d in sorted(worst['entry_date']))}\n")

    before = {previous_session(d): d for d in sorted(set(base["entry_date"]))}
    late = decide_entries(data, spec, list(before)).assign(
        entry_date=lambda x: x["entry_date"].map(before)
    )
    late = late[late["rule"].isin(["uptrend", "contango", "iv_over_rv"])]
    today = decisions[(decisions["rule"] == "no_event") & (decisions["underlying"] == "SPY")]
    votes = pd.concat([late, today[today["entry_date"].isin(before.values())]])
    ok = votes.groupby("entry_date")["outcome"].agg(lambda o: len(o) == 4 and (o == "fire").all())
    a = base[base["entry_date"].isin(ok[ok].index)]
    draws = month_bootstrap(
        a["r"], a["entry_date"], block_months=2, resamples=spec.resamples, seed=spec.seed
    )
    year = a.groupby(pd.to_datetime(a["entry_date"]).dt.year)["r"].agg(["count", "mean"])
    out(f"\n5. Yesterday's inputs: {len(a)} trades, {len(set(a['entry_date']) & fires)} shared, ")
    out(f"{int((a['net'] <= FULL_LOSS).sum())} full losses, net {a['net'].mean():+.1f}, ")
    out(f"delta-adj {a['r'].mean():+.1f}, 90% CI {[round(x, 1) for x in _ci(draws, 0.9)]}, ")
    out(f"corrected {[round(x, 1) for x in _ci(draws, wider)]}, ")
    out(f"drawdown {100 * live_drawdown(a)[0] / ACCOUNT_USD:.0f}%\n   by year (n, mean): ")
    out(", ".join(f"{y}: {int(c)}, {v:+.1f}" for y, c, v in year.itertuples()) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
