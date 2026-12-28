"""Entry rules on index study entries, decided by the live evaluator (card E30.4, D146).

The study enters every week. This module asks :func:`arc.rules.evaluate.decide`, at each
entry session's close, whether each rule of ``IndexSpec.entry_rules`` fires, and records the
inputs it read. Every trade is simulated on its own, so the filtered book of a rule is the
subset of trades whose entry day fired: nothing is simulated twice.

Inputs at the close of the entry session, all known then:

* SPY's closes. The study's own closes start in 2019-09, too late for a 200-session average
  in early 2020, so ``market_index/SPY.parquet`` supplies the sessions before that.
* Cboe's VIX and VIX3M closes (``market_index/``, ``scripts/fetch_index_rule_inputs.py``).
* The underlying's 30-day at-the-money IV, from the same quotes, forward and rate the
  trades are priced with, interpolated as live does (:mod:`arc.features.vol`).
* FOMC decision and CPI release days, from the static macro calendar.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

from arc.features.vol import CHAIN_DTE_MAX, CHAIN_DTE_MIN, TARGET_DTE, constant_maturity_iv
from arc.research.data import IndexData, check_entry_window
from arc.research.quotes import term_points
from arc.research.simulate import IndexSpec, _EntryDay
from arc.rules.backtest import BacktestRules
from arc.rules.inputs import RawInputs, close_point
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Sequence

    from arc.rules.inputs import Point

__all__ = ["MACRO_CALENDAR", "atm_iv_30d", "decide_entries", "filtered_strategy", "with_rules"]

MACRO_CALENDAR = (
    Path(__file__).resolve().parents[2] / "config" / "backtest" / "macro_calendar_2020_2026.yaml"
)


def atm_iv_30d(ed: _EntryDay) -> float | None:
    """The live 30-day at-the-money IV definition on one entry session's quotes.

    Only the expiries bracketing 30 days matter, so each side is searched outward from 30
    until one has an at-the-money IV.
    """
    if ed.spot is None:
        return None
    dtes = {(e - ed.day).days: e for e in ed.expiries}
    dtes = {d: e for d, e in dtes.items() if CHAIN_DTE_MIN <= d <= CHAIN_DTE_MAX}
    points: dict[int, float] = {}
    for side in (
        sorted((d for d in dtes if d <= TARGET_DTE), reverse=True),
        sorted(d for d in dtes if d >= TARGET_DTE),
    ):
        for d in side:
            got = ed.chain(dtes[d])
            found = term_points(got[0], ed.spot, ed.day) if got else []
            if found:
                points[d] = found[0].iv
                break
    return constant_maturity_iv(sorted(points.items())) if points else None


def _index_point(data: IndexData, index: str, day: dt.date) -> Point | None:
    v = data.index_closes(index).get(day)
    return None if v is None else close_point(float(v), day)


def decide_entries(data: IndexData, spec: IndexSpec, entries: Sequence[dt.date]) -> pd.DataFrame:
    """One row per underlying, entry day and rule: ``outcome`` and the inputs it read."""
    if spec.entry_rules is None:
        return pd.DataFrame()
    if entries:
        check_entry_window(min(entries), max(entries), holdout=data.holdout)
    spy = data.closes("SPY")
    before = data.index_closes("SPY")
    spy = pd.concat([before[pd.Index(before.index) < min(spy.index)], spy])
    macro = safe_load(MACRO_CALENDAR.read_text())
    rules = BacktestRules(spec.entry_rules)
    rows: list[dict[str, Any]] = []
    for ticker in spec.underlyings:
        for day in entries:
            iv = atm_iv_30d(_EntryDay(data, ticker, day, spec))
            raw = RawInputs(
                spy_closes=spy,
                underlying_closes=spy if ticker == "SPY" else data.closes(ticker),
                vix=_index_point(data, "VIX", day),
                vix3m=_index_point(data, "VIX3M", day),
                atm_iv_30d=None if iv is None else close_point(iv, day),
                fomc_days=tuple(macro["fomc"]),
                cpi_days=tuple(macro["cpi"]),
            )
            for name in spec.entry_rules.rules:
                d = rules.decide(name, raw, day, subject=ticker)
                rows.append(
                    {
                        "underlying": ticker,
                        "entry_date": day,
                        "rule": name,
                        "outcome": str(d.outcome),
                        **{i.name: i.value for i in d.inputs},
                    }
                )
    return pd.DataFrame(rows)


def filtered_strategy(strategy: str, rule: str) -> str:
    return f"{strategy}+{rule}"


def with_rules(trades: pd.DataFrame, decisions: pd.DataFrame) -> pd.DataFrame:
    """*trades* (the unfiltered book) plus one filtered copy per rule, as extra strategies."""
    if trades.empty or decisions.empty:
        return trades
    fired = decisions.loc[decisions["outcome"] == "fire", ["underlying", "entry_date", "rule"]]
    kept = trades.merge(fired, on=["underlying", "entry_date"])
    names = [filtered_strategy(s, r) for s, r in zip(kept["strategy"], kept["rule"], strict=True)]
    kept["strategy"] = names
    return pd.concat([trades, kept.drop(columns="rule")], ignore_index=True)
