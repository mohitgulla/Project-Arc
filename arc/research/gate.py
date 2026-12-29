"""The 2010-2019 pass rule, gate G2 (card E33.6). Settings: ``gate`` in the study spec.

The rule judges one cell: the spec's trade at ``width_share``, on the weeks where the entry rule
fired at ``read_at``. All its trades count, not only those an account has room for. "Low" and
"high cost" are the smallest and largest of ``fills``.

* **Full loss**: at high cost the trade lost at least ``full_loss`` of its max loss. Closed a day
  before expiry, a trade can lose 71% and never show the whole loss, so a line at 90% would miss
  it. Counting 50% as a whole loss only makes the test harder.
* **Break-even rate** ``b``: a trade that keeps its credit ``C`` and otherwise loses ``L`` breaks
  even at a loss rate of ``C / (C + L)``. ``C + L`` is the width, so
  ``b_i = 1 - max_loss_i / (100 * width_i)``, at high cost, entry fees included. ``b`` is the mean
  over the trades. When the ``b_i`` differ, the number of losses varies less than a binomial with
  their mean, so using the mean errs against passing.
* **Overlap** ``D``: trades that share sessions tend to lose together. Two trades that share a
  part ``o`` of their sessions (shared / geometric mean of both lengths) have moves with
  correlation ``o`` under a random walk, and full losses with correlation
  ``r(o) = (P2(z, z; o) - b^2) / (b (1 - b))``, where ``z`` is the normal quantile of ``b`` and
  ``P2`` the bivariate normal probability. ``D = 1 + (2 / n) * sum of r over all pairs``. It uses
  dates and credits only, never a result.
* **Loss-rate test**: ``k`` full losses in ``n`` trades count as ``k / D`` in ``n / D`` (Korn and
  Graubard's effective sample size). ``p_value = P(X <= k / D)`` for a binomial at rate ``b``,
  through the beta function because the numbers are not whole.
* **Average return**: mean of ``pnl_delta_adj / max_loss``: after costs and the market's move.
* **Drawdown**: high cost, at most ``max_open`` open, marked at every close, as a share of a
  $5,000 account. Every trade is scaled to a $5-wide spread first, today's size: at SPY's prices
  of 2010 one contract risks about $120 and could never lose 20%.

===============  =================================================================
**fail**         average at or below 0 at either cost level, or ``k / n >= b``
**pass**         not a fail, ``p_value <= test_level``, and drawdown within the limit
**inconclusive** anything else, also without a trade
===============  =================================================================

A pass counts for live only if the ``live_width_share`` trade also has an average above 0 at both
cost levels.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict
from scipy.special import betainc
from scipy.stats import norm

from arc.research.entry import filtered_strategy
from arc.research.simulate import PREVIOUS_CLOSE
from arc.utils.calendar import sessions_between

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Sequence

    import pandas as pd
    from numpy.typing import NDArray

    from arc.research.simulate import HistoryGate, IndexSpec

__all__ = [
    "GateResult",
    "decide",
    "judge",
    "loss_rate_p_value",
    "overlap_factor",
    "scaled",
    "session_spans",
]

Outcome = Literal["pass", "fail", "inconclusive"]
#: Every trade is scaled to this width for the drawdown, on this account.
SCALE_WIDTH = 5.0
_NODES, _WEIGHTS = np.polynomial.legendre.leggauss(40)


class GateResult(BaseModel):
    """The verdict and every number it rests on. Returns are in % of max loss."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Outcome
    counts_for_live: bool
    strategy: str
    trades: int
    full_losses: int
    loss_rate_pct: float | None = None
    break_even_pct: float | None = None
    overlap: float | None = None
    p_value: float | None = None
    test_level: float
    average_low_cost: float | None = None
    average_high_cost: float | None = None
    drawdown_pct: float | None = None
    max_drawdown_pct: float
    live_strategy: str
    live_trades: int
    live_average_low_cost: float | None = None
    live_average_high_cost: float | None = None


def _loss_correlation(shared: NDArray[np.float64], p: float) -> NDArray[np.float64]:
    """Correlation of two events of probability *p* whose normal scores correlate by *shared*."""
    z = float(norm.ppf(p))
    # Plackett: P2(z, z; o) - p^2 is the integral over r from 0 to o of the density at (z, z).
    r = shared[..., None] * (_NODES + 1.0) / 2.0
    density = np.exp(-z * z / (1.0 + r)) / (2.0 * math.pi * np.sqrt(1.0 - r * r))
    joint = (density * _WEIGHTS).sum(axis=-1) * shared / 2.0
    out: NDArray[np.float64] = joint / (p * (1.0 - p))
    return out


def overlap_factor(spans: Sequence[tuple[int, int]], p: float) -> float:
    """``D``: how much more the loss count varies than for trades that never overlap.

    *spans* are ``(entry, exit)`` session numbers; the trade is exposed to the moves in between.
    """
    a = np.array([s for s, _ in spans], dtype=float)
    b = np.array([e for _, e in spans], dtype=float)
    if (b <= a).any():
        msg = "a trade must end after the session it starts in"
        raise ValueError(msg)
    i, j = np.triu_indices(len(a), k=1)
    both = np.minimum(b[i], b[j]) - np.maximum(a[i], a[j])
    near = both > 0
    i, j, both = i[near], j[near], both[near]
    shared = both / np.sqrt((b[i] - a[i]) * (b[j] - a[j]))
    # Two trades over the same sessions: a hair under 1, where the density has a pole.
    total = _loss_correlation(np.minimum(shared, 1.0 - 1e-9), p).sum()
    return float(1.0 + 2.0 * total / len(a))


def loss_rate_p_value(k: int, n: int, break_even: float, overlap: float) -> float:
    """Chance of at most *k* full losses in *n* trades if the true rate were *break_even*."""
    if k >= n:
        return 1.0
    return float(betainc((n - k) / overlap, k / overlap + 1.0, 1.0 - break_even))


def decide(
    gate: HistoryGate,
    *,
    k: int,
    n: int,
    break_even: float,
    p_value: float,
    averages: Sequence[float],
    drawdown_pct: float,
) -> Outcome:
    """The table in the module text. *averages*: one per cost level."""
    if min(averages) <= 0.0 or k / n >= break_even:
        return "fail"
    if p_value <= gate.test_level and drawdown_pct <= gate.max_drawdown_pct:
        return "pass"
    return "inconclusive"


def scaled(trades: pd.DataFrame) -> pd.DataFrame:
    """*trades* as if each spread were :data:`SCALE_WIDTH` dollars wide."""
    by = SCALE_WIDTH / trades["width"]
    money = {c: trades[c] * by for c in ("entry_net", "entry_net_mid", "pnl_net")}
    marks = [[m * f for m in got] for got, f in zip(trades["marks"], by, strict=True)]
    return trades.assign(**money, marks=marks)


def session_spans(entries: Sequence[dt.date], exits: Sequence[dt.date]) -> list[tuple[int, int]]:
    at = {d: i for i, d in enumerate(sessions_between(min(entries), max(exits)))}
    return [(at[a], at[b]) for a, b in zip(entries, exits, strict=True)]


def _averages(trades: pd.DataFrame) -> list[float]:
    """Mean return after costs and market move, lowest cost first."""
    r = 100.0 * trades["pnl_delta_adj"] / trades["max_loss"]
    return [float(v) for v in r.groupby(trades["x"]).mean().sort_index()]


def judge(book: pd.DataFrame, spec: IndexSpec) -> GateResult:
    """The verdict on *book*: every simulated trade with its rule-filtered copies."""
    from arc.research.report import ACCOUNT_USD, live_drawdown

    g = spec.gate
    if g is None or spec.entry_rules is None:
        msg = f"{spec.name} has no gate"
        raise ValueError(msg)
    rule = next(iter(spec.entry_rules.rules))
    tag = PREVIOUS_CLOSE if g.read_at == "previous_close" else ""
    names = {c.width: filtered_strategy(c.strategy, rule + tag) for c in spec.cells() if c.pct}
    mine, live = (
        book[book["strategy"] == names[w]] if len(book) else book
        for w in (g.width_share, g.live_width_share)
    )
    live_avg = _averages(live) if len(live) else []
    base: dict[str, Any] = {
        "strategy": names[g.width_share],
        "test_level": g.test_level,
        "max_drawdown_pct": g.max_drawdown_pct,
        "live_strategy": names[g.live_width_share],
        "live_trades": len(live) // len(spec.fills),
    }
    if live_avg:
        base |= {"live_average_low_cost": live_avg[0], "live_average_high_cost": live_avg[-1]}
    if mine.empty:
        return GateResult(
            outcome="inconclusive", counts_for_live=False, trades=0, full_losses=0, **base
        )
    dear = mine[mine["x"] == mine["x"].max()]
    n = len(dear)
    k = int((dear["pnl_net"] / dear["max_loss"] <= -g.full_loss + 1e-9).sum())
    b = float((1.0 - dear["max_loss"] / (100.0 * dear["width"])).mean())
    d = overlap_factor(session_spans(list(dear["entry_date"]), list(dear["exit_date"])), b)
    p = loss_rate_p_value(k, n, b, d)
    averages = _averages(mine)
    drawdown = 100.0 * live_drawdown(scaled(dear), g.max_open)[0] / ACCOUNT_USD
    outcome = decide(g, k=k, n=n, break_even=b, p_value=p, averages=averages, drawdown_pct=drawdown)
    return GateResult(
        outcome=outcome,
        counts_for_live=outcome == "pass" and bool(live_avg) and min(live_avg) > 0.0,
        trades=n,
        full_losses=k,
        loss_rate_pct=100.0 * k / n,
        break_even_pct=100.0 * b,
        overlap=d,
        p_value=p,
        average_low_cost=averages[0],
        average_high_cost=averages[-1],
        drawdown_pct=drawdown,
        **base,
    )
