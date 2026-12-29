"""How often the 2010-2019 pass rule says pass, fail or inconclusive (card E33.6).

    python scripts/history_gate_power.py config/index_studies/spy-2010-2019.yaml

**No 2010-2019 result is read.** From the real data it takes only what is known when a trade is
entered: the weeks the rules pass, the strikes, credits, spreads and expiry dates. What SPY does
after that is simulated:

* SPY moves by a random walk without drift. Its daily volatility is the short strike's implied
  volatility of the latest entry week, times a factor. The factor is set so that the trades have the
  asked full-loss rate, by the spec's own definition of a full loss.
* ``calm``: that volatility is all there is. ``clustered``: it also swings by itself (log-volatility
  with a standard deviation of 0.4 and a half-life of 20 sessions), so losses bunch and extreme
  days are more common.
* An open spread is worth its Black-Scholes value at the implied volatilities of its entry. The
  exit pays the same fees as the entry and a bid-ask spread that grows with the loss.

The verdict uses the functions of :mod:`arc.research.gate`, so the table is of the rule as coded.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
from scipy.special import ndtr

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arc.costs import load_cost_model  # noqa: E402
from arc.research.data import DEV_START, VALIDATION_START, IndexData  # noqa: E402
from arc.research.entry import decide_entries  # noqa: E402
from arc.research.gate import (  # noqa: E402
    SCALE_WIDTH,
    decide,
    loss_rate_p_value,
    overlap_factor,
)
from arc.research.report import ACCOUNT_USD  # noqa: E402
from arc.research.simulate import (  # noqa: E402
    PREVIOUS_CLOSE,
    IndexSpec,
    _EntryDay,
    pick_entry,
    read_index_spec,
)
from arc.utils.calendar import sessions_between, weekly_entries  # noqa: E402

if TYPE_CHECKING:
    import datetime as dt

RATES = (0.02, 0.04, 0.06, 0.087)
YEAR = 252.0
SWING, HALF_LIFE = 0.4, 20.0
#: Bid-ask spread of both legs at the exit, from the published 2020-2023 trades (E33.5): about
#: $0.02 when the trade won, here times the 1.5 of D217, and 3.2 times the entry's when it lost.
WORTHLESS_SPREAD, LOST_SPREAD = 0.03, 3.2


@dataclass(frozen=True)
class Entry:
    """One trade as entered; dollars per share, except ``max_loss`` and ``fees`` per contract."""

    start: int  # session numbers
    end: int  # the session before expiry
    left: float  # sessions from the exit to expiry
    spot: float
    carry: float  # log(forward / spot) per session
    strikes: tuple[float, float]  # long, short
    ivs: tuple[float, float]
    credit: float  # at mid
    spread: float  # both legs together
    delta: float
    width: float
    max_loss: dict[float, float]
    fees: float


def read_entries(spec: IndexSpec, data: IndexData, read_at: str) -> tuple[list[Entry], int, Any]:
    """``(trades of the deciding cell, weeks the rules pass, volatility per session)``."""
    assert spec.gate is not None and spec.entry_rules is not None  # noqa: S101 - checked in main
    end = DEV_START.replace(year=DEV_START.year - 1, month=12, day=31)
    weeks = weekly_entries(VALIDATION_START, end)
    rule = next(iter(spec.entry_rules.rules)) + (PREVIOUS_CLOSE if read_at != "close" else "")
    decided = decide_entries(data, spec, weeks)
    mine = decided[(decided["rule"] == rule) & (decided["outcome"] == "fire")]
    fired = set(mine["entry_date"])
    cell = next(c for c in spec.cells() if c.pct and c.width == spec.gate.width_share)
    cost = load_cost_model()
    days = sessions_between(VALIDATION_START, end.replace(year=end.year + 1, month=3))
    vol = np.full(len(days), np.nan)
    found: list[tuple[dt.date, dt.date, dict[str, Any]]] = []
    for day in weeks:
        ed = _EntryDay(data, "SPY", day, spec)
        got = None if ed.raw.empty or ed.spot is None else pick_entry(ed, cell, spec, cost)
        if got is None or isinstance(got, str):
            continue
        low, short = got.worst
        vol[days.index(day)] = short.iv
        if day not in fired:
            continue
        settle = sessions_between(day, got.expiration)
        high = max(spec.fills)
        paid = got.risk[high] - 100.0 * (got.width + sum(lg.side * lg.fill for lg in got.worst))
        facts = {
            "left": 1.0,
            "spot": ed.spot,
            "carry": float(np.log(got.forward / ed.spot)) / (len(settle) - 1),
            "strikes": (low.strike, short.strike),
            "ivs": (low.iv, short.iv),
            "credit": -sum(lg.side * lg.mid for lg in got.worst),
            "spread": sum(lg.spread for lg in got.worst),
            "delta": sum(lg.side * lg.delta for lg in got.worst),
            "width": got.width,
            "max_loss": got.risk,
            "fees": paid,
        }
        found.append((day, settle[-2], facts))
    at = {d: i for i, d in enumerate(days)}
    entries = [Entry(start=at[a], end=at[b], **f) for a, b, f in found]
    known = np.flatnonzero(~np.isnan(vol))
    latest = np.maximum(np.searchsorted(known, np.arange(len(days)), side="right") - 1, 0)
    return entries, len(fired), vol[known][latest]


def paths(vol: np.ndarray, factor: float, n: int, seed: int, *, clustered: bool) -> np.ndarray:
    """Cumulated log moves of SPY, ``(n, sessions)``; column t is the close of session t."""
    rng = np.random.default_rng(seed)
    z = rng.standard_normal((n, len(vol)))
    day_vol = np.broadcast_to(factor * vol / np.sqrt(YEAR), z.shape)
    if clustered:
        keep = 0.5 ** (1.0 / HALF_LIFE)
        u = rng.standard_normal(z.shape)
        level = np.empty_like(u)
        level[:, 0] = u[:, 0]
        for t in range(1, u.shape[1]):
            level[:, t] = keep * level[:, t - 1] + np.sqrt(1 - keep * keep) * u[:, t]
        day_vol = day_vol * np.exp(SWING * level - SWING * SWING)  # same mean variance
    moves = day_vol * z - day_vol**2 / 2.0
    # The volatility set at a close drives the next session's move.
    return np.concatenate([np.zeros((n, 1)), np.cumsum(moves[:, :-1], axis=1)], axis=1)


def _put(forward: np.ndarray, strike: float, vol: np.ndarray) -> np.ndarray:
    d1 = np.log(forward / strike) / vol + vol / 2.0
    out: np.ndarray = strike * ndtr(vol - d1) - forward * ndtr(-d1)
    return out


def _value(e: Entry, log_moves: np.ndarray, first: int, last: int) -> tuple[np.ndarray, np.ndarray]:
    """``(SPY, cost to buy the spread back at mid)`` at the closes *first* to *last*."""
    spot = e.spot * np.exp(log_moves[:, first : last + 1] - log_moves[:, [e.start]])
    togo = e.end + e.left - np.arange(first, last + 1)
    forward = spot * np.exp(e.carry * togo)
    low, short = (
        _put(forward, k, iv * np.sqrt(togo / YEAR)) for k, iv in zip(e.strikes, e.ivs, strict=True)
    )
    return spot, np.clip(short - low, 0.0, e.width)


def _net(e: Entry, exit_value: np.ndarray, x: float) -> np.ndarray:
    """Net dollars of one contract at cost level *x*."""
    wide = WORTHLESS_SPREAD + LOST_SPREAD * e.spread * exit_value / e.width
    out: np.ndarray = 100.0 * (e.credit - exit_value - x * (e.spread + wide)) - 2.0 * e.fees
    return out


def loss_rate(entries: list[Entry], log_moves: np.ndarray, full: float, x: float) -> float:
    """Share of full losses over all trades and paths."""
    lost = [
        (_net(e, _value(e, log_moves, e.end, e.end)[1][:, 0], x) <= -full * e.max_loss[x]).mean()
        for e in entries
    ]
    return float(np.mean(lost))


def take(entries: list[Entry], max_open: int) -> list[Entry]:
    """As :func:`arc.research.report.take_trades`: exits are dates, so no result is needed."""
    out: list[Entry] = []
    for e in entries:
        if sum(o.end > e.start for o in out) < max_open:
            out.append(e)
    return out


def verdicts(entries: list[Entry], log_moves: np.ndarray, spec: IndexSpec) -> dict[str, float]:
    """Share of paths with each verdict, and how often each part of the pass rule holds."""
    g = spec.gate
    assert g is not None  # noqa: S101 - checked in main
    n, size = len(entries), len(log_moves)
    low, high = min(spec.fills), max(spec.fills)
    k = np.zeros(size, dtype=int)
    average = {x: np.zeros(size) for x in (low, high)}
    equity = np.zeros_like(log_moves)
    taken = {e.start for e in take(entries, g.max_open)}
    for e in entries:
        spot, value = _value(e, log_moves, e.start + 1, e.end)
        for x in average:
            net = _net(e, value[:, -1], x)
            move = 100.0 * e.delta * (spot[:, -1] - e.spot)
            average[x] += 100.0 * (net - move) / e.max_loss[x] / n
        k += net <= -g.full_loss * e.max_loss[high]
        if e.start in taken:
            by = SCALE_WIDTH / e.width
            slip = 100.0 * high * e.spread
            equity[:, e.start] -= by * slip
            equity[:, e.start + 1 : e.end] += by * (100.0 * (e.credit - value[:, :-1]) - slip)
            equity[:, e.end :] += by * net[:, None]
    # Entry-day cost counts on the entry day only; from then on the marks carry it.
    peak = np.maximum(np.maximum.accumulate(equity, axis=1), 0.0)
    drawdown = 100.0 * (peak - equity).max(axis=1) / ACCOUNT_USD
    b = float(np.mean([1.0 - e.max_loss[high] / (100.0 * e.width) for e in entries]))
    d = overlap_factor([(e.start, e.end) for e in entries], b)
    p = {i: loss_rate_p_value(i, n, b, d) for i in set(k.tolist())}
    got = [
        decide(
            g,
            k=int(k[i]),
            n=n,
            break_even=b,
            p_value=p[int(k[i])],
            averages=[average[low][i], average[high][i]],
            drawdown_pct=float(drawdown[i]),
        )
        for i in range(size)
    ]
    return {
        **{v: got.count(v) / size for v in ("pass", "fail", "inconclusive")},
        "rate_test": float(np.mean([p[i] <= g.test_level for i in k.tolist()])),
        "average": float(np.mean(np.minimum(average[low], average[high]) > 0)),
        "drawdown": float((drawdown <= g.max_drawdown_pct).mean()),
        "mean_low": float(average[low].mean()),
        "mean_high": float(average[high].mean()),
        "spread_of_k": float(k.var() / (n * k.mean() / n * (1 - k.mean() / n))),
    }


def out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Power of the 2010-2019 pass rule (E33.6)")
    ap.add_argument("spec", type=Path)
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    ap.add_argument("--paths", type=int, default=4000)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args(argv)
    spec = read_index_spec(args.spec)
    if spec.gate is None or spec.quotes is None:
        ap.error("the spec needs gate and quotes")
    g, q = spec.gate, spec.quotes
    data = IndexData(
        args.data_dir, years="validation", quotes_from=q.provider, spread_times=q.spread_times
    )
    high = max(spec.fills)
    for read_at in ("previous_close", "close"):
        entries, weeks, vol = read_entries(spec, data, read_at)
        n = len(entries)
        spans = [(e.start, e.end) for e in entries]
        b = float(np.mean([1.0 - e.max_loss[high] / (100.0 * e.width) for e in entries]))
        d = overlap_factor(spans, b)
        most = max(
            (i for i in range(n) if loss_rate_p_value(i, n, b, d) <= g.test_level), default=-1
        )
        held = np.mean([e.end - e.start for e in entries])
        decides = " (decides)" if read_at == g.read_at else ""
        out(f"\n## Rules read at the {read_at.replace('_', ' ')}{decides}\n")
        out(f"- {weeks} weeks pass the rules, {n} have a trade, {len(take(entries, g.max_open))}")
        out(f"  fit with {g.max_open} open. Held {held:.1f} sessions on average.")
        out(f"- Break-even full-loss rate b = {100 * b:.2f}%. Overlap D = {d:.2f}, so {n} trades")
        out(f"  count as {n / d:.0f}. The rate test passes with at most {most} full losses.")
        for clustered in (False, True):
            name = "clustered" if clustered else "calm"
            out(f"\n**{name}**, {args.paths} paths per row\n")
            out(
                "| true full-loss rate | pass | fail | inconclusive | rate test | average > 0 |"
                " drawdown ok | average, low / high cost | variance of losses, times binomial |"
            )
            out("|---" * 9 + "|")
            for rate in sorted({*RATES, round(b, 4)}):
                lo, hi = 0.2, 3.0
                for _ in range(14):  # the same seed, so the rate rises with the factor
                    mid = (lo + hi) / 2.0
                    trial = paths(vol, mid, 1500, args.seed + 1, clustered=clustered)
                    if loss_rate(entries, trial, g.full_loss, high) < rate:
                        lo = mid
                    else:
                        hi = mid
                moves = paths(vol, hi, args.paths, args.seed, clustered=clustered)
                v = verdicts(entries, moves, spec)
                label = f"{100 * rate:.1f}%" + (" (break-even)" if rate == round(b, 4) else "")
                out(
                    f"| {label} | {v['pass']:.1%} | {v['fail']:.1%} | {v['inconclusive']:.1%} "
                    f"| {v['rate_test']:.1%} | {v['average']:.1%} | {v['drawdown']:.1%} "
                    f"| {v['mean_low']:+.1f} / {v['mean_high']:+.1f} | {v['spread_of_k']:.2f} |"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
