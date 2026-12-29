"""Entry rules on index study entries, decided by the live evaluator (card E30.4, D146).

The study enters every week. This module asks :func:`arc.rules.evaluate.decide`, at each
entry session's close, whether each rule of ``IndexSpec.entry_rules`` fires, and records the
inputs it read. Every trade is simulated on its own, so the filtered book of a rule is the
subset of trades whose entry day fired: nothing is simulated twice.

Inputs at the close of the entry session, all known then, put together by the engine's own
builder (:mod:`arc.inputs.build`):

* SPY's closes. The study's own closes start in 2019-09, too late for a 200-session average
  in early 2020, so ``market_index/SPY.parquet`` supplies the sessions before that.
* Cboe's VIX and VIX3M closes (``market_index/``, ``scripts/fetch_index_rule_inputs.py``).
* The underlying's 30-day at-the-money IV, from the same quotes, forward and rate the
  trades are priced with, interpolated as live does (:mod:`arc.features.vol`).
* Fed decision and CPI release days as published on the entry day (:mod:`arc.research.event_days`).

With ``IndexSpec.previous_close`` each rule is decided a second time, at the entry day's open:
prices and volatility are the previous session's, event days still count from the entry day.
Live can do that. It cannot read the closing price it trades at.
"""

from __future__ import annotations

from itertools import product
from typing import TYPE_CHECKING, Any

import pandas as pd

from arc.features.vol import CHAIN_DTE_MAX, CHAIN_DTE_MIN, TARGET_DTE, constant_maturity_iv
from arc.inputs.build import EventDates, Facts, build_raw, close_reading
from arc.research.data import IndexData, check_entry_window
from arc.research.event_days import EVENT_KINDS, load_event_days
from arc.research.quotes import term_points
from arc.research.simulate import PREVIOUS_CLOSE, IndexSpec, _EntryDay
from arc.rules.backtest import BacktestRules
from arc.utils.calendar import previous_session, session_close, session_open

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Sequence

    from arc.inputs.build import Reading

__all__ = ["atm_iv_30d", "decide_entries", "filtered_strategy", "with_rules"]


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


def _index_reading(data: IndexData, index: str, day: dt.date) -> tuple[Reading, ...]:
    v = data.index_closes(index).get(day)
    return () if v is None else (close_reading(float(v), day, "cboe"),)


def decide_entries(data: IndexData, spec: IndexSpec, entries: Sequence[dt.date]) -> pd.DataFrame:
    """One row per underlying, entry day and rule: ``outcome`` and the inputs it read."""
    if spec.entry_rules is None:
        return pd.DataFrame()
    if entries:
        check_entry_window(min(entries), max(entries), years=data.years)
    spy = data.closes("SPY")
    before = data.index_closes("SPY")
    spy = pd.concat([before[pd.Index(before.index) < min(spy.index)], spy])
    events = load_event_days()
    # One memory of past fires per reading, for rules with a cooldown.
    readings = {tag: BacktestRules(spec.entry_rules) for tag in spec.readings()}
    rows: list[dict[str, Any]] = []
    for ticker, day, tag in product(spec.underlyings, entries, readings):
        at_open = tag == PREVIOUS_CLOSE
        known = previous_session(day) if at_open else day
        iv = atm_iv_30d(_EntryDay(data, ticker, known, spec))
        now = session_open(day) if at_open else session_close(day)
        source = data.quotes_provider()
        facts = Facts(
            closes={
                "SPY": {"alpaca": spy},
                ticker: {"alpaca": spy if ticker == "SPY" else data.closes(ticker)},
            },
            vix=_index_reading(data, "VIX", known),
            vix3m=_index_reading(data, "VIX3M", known),
            iv30={} if iv is None else {ticker: (close_reading(iv, known, source),)},
            events={
                kind: EventDates(events.known(kind, day), "config/backtest", now)
                for kind in EVENT_KINDS
            },
        )
        raw = build_raw(facts, ticker, now=now)
        for name in spec.entry_rules.rules:
            d = readings[tag].decide(name, raw, day, subject=ticker, at_open=at_open)
            rows.append(
                {
                    "underlying": ticker,
                    "entry_date": day,
                    "rule": f"{name}{tag}",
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
