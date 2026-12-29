"""E30.2 (D146) acceptance: reprice sampled index-study trades from the raw quotes.

    .venv/bin/python scripts/index_study_reprice.py <run-dir> [--data-dir data] [--n 30]

Deliberately imports nothing from ``arc``: it reads the raw parquet rows and does the
arithmetic again (fills, fees, settlement, max loss, delta, benchmarks) with the fee table
of ``config/costs.yaml`` as published numbers. For an early exit it also walks the closes from
entry and checks that the exit day is the first one that meets the policy. Prints a table of
derived prices (no raw quotes) and exits 1 when any figure differs by $0.01 or more.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path
from statistics import NormalDist, median
from typing import Any, NamedTuple

import pandas as pd

BOTH_SIDES = 0.015 + 0.025 + 0.000003 * 100  # ORF + OCC + CAT, $ per contract
TAF_SELL, SEC_SELL = 0.00329, 0.0000206
N = NormalDist().cdf


def fee(price: float, sell: bool) -> float:
    return BOTH_SIDES + (TAF_SELL + SEC_SELL * price * 100 if sell else 0.0)


def black(call: bool, f: float, k: float, t: float, df: float, v: float) -> tuple[float, float]:
    d1 = (math.log(f / k) + v * v * t / 2) / (v * math.sqrt(t))
    d2 = d1 - v * math.sqrt(t)
    if call:
        return df * (f * N(d1) - k * N(d2)), N(d1)
    return df * (k * N(-d2) - f * N(-d1)), N(d1) - 1


def delta_of(price: float, call: bool, f: float, k: float, t: float, df: float) -> float:
    lo, hi = 0.01, 5.0
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if black(call, f, k, t, df, mid)[0] > price else (mid, hi)
    return black(call, f, k, t, df, (lo + hi) / 2)[1]


class Inputs(NamedTuple):
    """The files one run read, as its spec and data years name them."""

    quotes: Path  # one folder per underlying
    spread_times: float
    closes: Path
    rates: Path


def inputs(data: Path, meta: dict[str, Any]) -> Inputs:
    """Specs from before E33.6 name no option history, those from before E33.9 no closes."""
    spec = meta["spec"]
    history = spec.get("quotes") or {"provider": "thetadata", "spread_times": 1.0}
    own = data / "inputs_2009_2023" if meta["phase"] == "validation" else data
    closes = data / "closes_official" if spec.get("closes") == "official" else own
    return Inputs(
        quotes=data / "options_eod" / f"provider={history['provider']}",
        spread_times=history["spread_times"],
        closes=closes / "underlying_daily",
        rates=own / "rates",
    )


def chain(src: Inputs, u: str, day: dt.date) -> pd.DataFrame:
    return pd.read_parquet(
        src.quotes / f"underlying={u}" / f"{day}.parquet",
        columns=["symbol", "expiration", "strike", "right", "bid", "ask"],
    )


def is_due(policy: dict[str, Any], gain: float, credit: float, dte: int, target: int) -> bool:
    """Whether *policy* closes the trade; *gain* and *credit* are per share at mid."""
    tp, days = policy.get("take_profit"), policy.get("exit_dte") or {}
    stop = policy.get("stop_loss")
    return (
        (tp is not None and round(gain - tp * credit, 6) >= 0)
        or (bool(days) and dte <= days[str(target)])
        or (stop is not None and round(gain + stop * credit, 6) <= 0)
    )


#: The exit rules of E30.5 by name, written out again so that no rule code is reused.
RULES: dict[str, dict[str, Any]] = {
    "profit50": {"take_profit": 0.5},
    "dte21": {"exit_dte": {"30": 21}},
    "profit50dte21": {"take_profit": 0.5, "exit_dte": {"30": 21}},
    "stop2x": {"stop_loss": 1.0},
}


def first_exit(tr: pd.Series, src: Inputs, policy: dict[str, Any]) -> dt.date | None:
    """First close after entry that meets *policy*, up to the recorded exit day."""
    day, exp, end = (pd.Timestamp(tr[c]).date() for c in ("entry_date", "expiration", "exit_date"))
    target = int(re.search(r"_dte(\d+)", tr["strategy"])[1])
    legs = [(1 if s[0] == "+" else -1, s[1:]) for s in tr["legs"].split()]

    def value(d: dt.date) -> float | None:
        q = chain(src, tr["underlying"], d).set_index("symbol")
        total = 0.0
        for side, sym in legs:
            if sym not in q.index:
                return None
            bid, ask = q.loc[sym, "bid"], q.loc[sym, "ask"]
            if not (0 <= bid <= ask and ask > 0):  # also False for a missing (NaN) quote
                return None
            total += side * (bid + ask) / 2
        return total

    entry = value(day)
    folder = src.quotes / f"underlying={tr['underlying']}"
    if policy.get("before_expiry"):
        # Due at the session before the settlement day, and only with a quote for both legs.
        closes = pd.read_parquet(src.closes / f"{tr['underlying']}.parquet")
        due = sorted(pd.Timestamp(d).date() for d in closes["date"])
        due = [d for d in due if d <= exp][-2]
        known = (folder / f"{due}.parquet").is_file() and value(due) is not None
        return due if known else None
    d = day + dt.timedelta(days=1)
    while d <= end and d < exp:
        now = value(d) if (folder / f"{d}.parquet").is_file() else None
        if now is not None and is_due(policy, now - entry, abs(entry), (exp - d).days, target):
            return d
        d += dt.timedelta(days=1)
    return None


def reprice(tr: pd.Series, src: Inputs) -> dict[str, float]:
    day, exp, end = (pd.Timestamp(tr[c]).date() for c in ("entry_date", "expiration", "exit_date"))
    early = tr["exit_reason"] != "expiry"
    u, x = tr["underlying"], tr["x"] * src.spread_times
    q = chain(src, u, day)
    out = chain(src, u, end).set_index("symbol") if early else None
    close = {
        s: pd.read_parquet(src.closes / f"{s}.parquet").set_index("date")["close"]
        for s in {u, "SPY"}
    }
    rates = pd.read_parquet(src.rates / "treasury_3m.parquet")
    r = float(rates[rates["date"] <= day]["rate"].iloc[-1])
    divs = json.loads((src.rates / "dividends.json").read_text())

    def paid(s: str) -> float:
        return sum(a for ex, a in divs[s]["rows"] if day.isoformat() < ex <= end.isoformat())

    s0, s1 = float(close[u][day]), float(close[u][end])
    t = (exp - day).days / 365
    df = math.exp(-r * t)
    e = q[(q["expiration"] == exp) & (q["bid"] > 0) & (q["ask"] > q["bid"])]
    mids = {(x.right, x.strike): (x.bid + x.ask) / 2 for x in e.itertuples()}
    gaps = [
        (mids["call", k] - m, k)
        for (rt, k), m in mids.items()
        if rt == "put" and ("call", k) in mids
    ]
    gaps.sort(key=lambda g: (abs(g[0]), g[1]))
    fwd = median(k + g / df for g, k in gaps[:5])

    entry_mid = entry_net = exit_mid = exit_net = delta = fees_in = fees_out = 0.0
    payoffs: list[tuple[int, bool, float]] = []
    by_symbol = q.set_index("symbol")
    for token in tr["legs"].split():
        side, sym = (1 if token[0] == "+" else -1), token[1:]
        row = by_symbol.loc[sym]
        bid, ask, k, call = row["bid"], row["ask"], row["strike"], row["right"] == "call"
        mid = (bid + ask) / 2
        fill = mid + side * x * (ask - bid)
        value = paid_out = max(s1 - k, 0.0) if call else max(k - s1, 0.0)
        if out is not None:
            b, a = out.loc[sym, "bid"], out.loc[sym, "ask"]
            value = (b + a) / 2
            paid_out = max(value - side * x * (a - b), 0.0)
        entry_mid += side * mid
        entry_net += side * fill
        exit_mid += side * value
        exit_net += side * paid_out
        delta += side * delta_of(mid, call, fwd, k, t, df)
        fees_in += fee(fill, side < 0)
        if early or value > 0:
            fees_out += fee(paid_out, side > 0)
        payoffs.append((side, call, k))
    worst = min(
        sum(sd * (max(p - k, 0.0) if c else max(k - p, 0.0)) for sd, c, k in payoffs)
        for p in [0.0, 1e6, *(k for _, _, k in payoffs)]
    )
    max_loss = (entry_net - worst) * 100 + fees_in
    mid_pnl = (exit_mid - entry_mid) * 100
    net = (exit_net - entry_net) * 100 - fees_in - fees_out
    yrs = (end - day).days / 365
    spy0, spy1 = float(close["SPY"][day]), float(close["SPY"][end])
    return {
        "entry_net": entry_net,
        "exit_net": exit_net,
        "fees": fees_in + fees_out,
        "pnl_mid": mid_pnl,
        "pnl_net": net,
        "cost": mid_pnl - net,
        "max_loss": max_loss,
        "pnl_delta_adj": net - delta * 100 * (s1 - s0),
        "pnl_carry_adj": net - delta * 100 * (s1 - s0 + paid(u) - s0 * r * yrs),
        "bench_spy": delta * 100 * s0 / spy0 * (spy1 - spy0 + paid("SPY")),
        "bench_tbill": max_loss * r * yrs,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reprice sampled index-study trades (E30.2)")
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=30)
    args = ap.parse_args(argv)
    trades = pd.read_parquet(args.run_dir / "trades.parquet")
    meta = json.loads((args.run_dir / "summary.json").read_text())
    src = inputs(args.data_dir, meta)
    policies = RULES | {p["name"]: p for p in meta["spec"]["exits"]}
    late = 0
    ids = pd.Series(sorted(trades["trade_id"].unique()))
    ids = ids.sample(min(args.n, len(ids)), random_state=args.seed).sort_values()
    out = sys.stdout.write
    out("| trade | legs | S in -> out | fill x | entry net | exit net | fees $ | mid $ | net $ |")
    out(" hand net $ | delta-adj $ | hand delta-adj $ | largest gap $ |\n" + "|---" * 13 + "|\n")
    worst = 0.0
    for tid in ids:
        one = trades[trades["trade_id"] == tid].iloc[0]
        policy = policies.get(one["strategy"].rsplit("_", 1)[-1])
        if policy is not None:
            early = one["exit_reason"] != "expiry"
            want = pd.Timestamp(one["exit_date"]).date() if early else None
            late += first_exit(one, src, policy) != want
        for _, tr in trades[trades["trade_id"] == tid].sort_values("x").iterrows():
            hand = reprice(tr, src)
            gap = max(abs(hand[k] - float(tr[k])) for k in hand)
            worst = max(worst, gap)
            exp = pd.Timestamp(tr["expiration"]).date()
            legs = " ".join(f"{s[0]}{float(s[-8:]) / 1000:g}{s[-9]}" for s in tr["legs"].split())
            out(
                f"| {tid.replace('|', ' ')} | {exp:%y%m%d} {legs} | {tr['spot_entry']:.2f} -> "
                f"{tr['spot_exit']:.2f} | {tr['x']:g} | {tr['entry_net']:+.4f} | "
                f"{tr['exit_net']:+.2f} | {tr['fees']:.4f} | {tr['pnl_mid']:+.2f} | "
                f"{tr['pnl_net']:+.4f} | {hand['pnl_net']:+.4f} | {tr['pnl_delta_adj']:+.4f} | "
                f"{hand['pnl_delta_adj']:+.4f} | {gap:.6f} |\n"
            )
    out(f"\n{len(ids)} trades, largest difference over all 11 figures ${worst:.6f}, ")
    out(f"{late} with a different exit day\n")
    return 0 if len(ids) and worst < 0.01 and not late else 1


if __name__ == "__main__":
    raise SystemExit(main())
