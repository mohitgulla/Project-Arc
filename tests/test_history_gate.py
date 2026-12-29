"""E33.6: the frozen 2010-2019 spec and its pass rule. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError
from scipy.stats import binom, multivariate_normal, norm

from arc.costs import load_cost_model
from arc.research.data import VALIDATION_INPUTS, IndexData, StudyRefusedError
from arc.research.gate import (
    decide,
    judge,
    loss_rate_p_value,
    overlap_factor,
    scaled,
    session_spans,
)
from arc.research.report import _check_gate
from arc.research.simulate import (
    EntryPick,
    HistoryGate,
    IndexSpec,
    _EntryDay,
    pick_entry,
    read_index_spec,
    simulate,
    spec_hash,
)
from arc.utils.calendar import sessions_between
from scripts import history_gate_power as power
from scripts import spy_2010_2019_detail as detail
from scripts.index_study_reprice import main as reprice_main
from tests.research_log import run_study
from tests.test_index_entry import _rules
from tests.test_index_inputs_2009 import ENTRY, _history
from tests.test_index_study import COST, DAY, _spec, _write

REPO = Path(__file__).resolve().parent.parent
SPEC = REPO / "config" / "index_studies" / "spy-2010-2019.yaml"
FROZEN_HASH = "994fc8eaaa64d76bd32309b91b9b71296367e352d3a06fbd03db09c05b7e5ef2"  # D221
GATE = {
    "width_share": 0.05,
    "read_at": "close",
    "live_width_share": 0.03,
    "test_level": 0.05,
    "full_loss": 0.5,
    "max_open": 2,
    "max_drawdown_pct": 20,
}
MONTHLY = sessions_between(dt.date(2013, 1, 7), dt.date(2018, 6, 29))[::20][:60]


def _gated(**kw: Any) -> IndexSpec:
    base: dict[str, Any] = {
        "widths": [],
        "width_shares": [0.05, 0.03],
        "exits": [{"name": "hold"}],
        "entry_rules": _rules(up="spy_vs_sma200_pct > 0"),
        "gate": GATE,
    }
    return _spec(**{**base, **kw})


# --- quotes, expiry and width ----------------------------------------------------


def test_wider_spreads_keep_the_mid_at_entry_and_at_exit(tmp_path: Path) -> None:
    root, spec = _write(tmp_path), _spec(max_leg_spread_pct=0.9)
    one, wide = IndexData(root), IndexData(root, spread_times=1.5)
    exp = DAY + dt.timedelta(days=11)
    a, b = (_EntryDay(d, "SPY", DAY, spec).chain(exp) for d in (one, wide))
    assert a is not None and b is not None
    got = a[0].merge(b[0], on="symbol", suffixes=("", "_w"))
    assert len(got) > 10
    assert got["mid_w"].tolist() == pytest.approx(got["mid"].tolist())
    assert got["spread_w"].tolist() == pytest.approx((1.5 * got["spread"]).tolist())
    p, q = one.quotes("SPY", DAY), wide.quotes("SPY", DAY)
    assert set(p) == set(q)
    for s, (mid, spread) in p.items():
        assert q[s] == pytest.approx((mid, 1.5 * spread))


def test_nearest_built_moves_on_only_when_the_nearest_cannot_be_built(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path))
    near, far = DAY + dt.timedelta(days=11), DAY + dt.timedelta(days=25)
    old, new = _spec(dte_tol=14), _spec(dte_tol=14, expiry="nearest_built")
    ed = _EntryDay(data, "SPY", DAY, old)
    for spec in (old, new):
        got = pick_entry(ed, spec.cells()[0], spec, COST)
        assert isinstance(got, EntryPick) and got.expiration == near
    chain = ed.chain
    ed.chain = lambda e: None if e == near else chain(e)  # type: ignore[method-assign]
    assert pick_entry(ed, old.cells()[0], old, COST) == "no_forward"
    moved = pick_entry(ed, new.cells()[0], new, COST)
    assert isinstance(moved, EntryPick) and moved.expiration == far
    ed.chain = lambda _: None  # type: ignore[method-assign]
    assert pick_entry(ed, new.cells()[0], new, COST) == "no_forward"  # the nearest one's reason


def test_a_share_worth_less_than_a_dollar_is_skipped(tmp_path: Path) -> None:
    spec = _spec(widths=[], width_shares=[0.007])  # $0.70 of 100
    trades, skips = simulate(IndexData(_write(tmp_path)), spec, [DAY], cost=COST)
    assert trades.empty
    assert skips["reason"].tolist() == ["width_under_1_dollar"]


# --- formulas --------------------------------------------------------------------


@given(st.integers(1, 300), st.floats(0.01, 0.3), st.data())
def test_without_overlap_the_test_is_the_exact_binomial(
    n: int, b: float, data: st.DataObject
) -> None:
    k = data.draw(st.integers(0, n))
    assert loss_rate_p_value(k, n, b, 1.0) == pytest.approx(binom.cdf(k, n, b), abs=1e-9)


@given(st.integers(20, 300), st.floats(0.03, 0.2), st.floats(1.0, 4.0))
def test_overlap_makes_a_clean_record_prove_less(n: int, b: float, d: float) -> None:
    assert loss_rate_p_value(0, n, b, d) >= loss_rate_p_value(0, n, b, 1.0) - 1e-12


def test_overlap_factor_matches_the_bivariate_normal() -> None:
    p = 0.07
    assert overlap_factor([(0, 20), (20, 40), (45, 60)], p) == 1.0
    z = norm.ppf(p)
    joint = multivariate_normal([0, 0], [[1, 0.75], [0.75, 1]]).cdf([z, z])
    want = 1 + (joint - p * p) / (p * (1 - p))  # two trades, one pair: 1 + 2 r / 2
    assert overlap_factor([(0, 20), (5, 25)], p) == pytest.approx(want, abs=1e-4)
    assert overlap_factor([(0, 20), (0, 20)], p) == pytest.approx(2.0, abs=0.02)
    with pytest.raises(ValueError, match="must end after"):
        overlap_factor([(3, 3)], p)


def test_overlap_factor_matches_simulated_losses() -> None:
    p, spans = 0.07, [(5 * i, 5 * i + 20) for i in range(60)]
    moves = np.random.default_rng(1).standard_normal((40_000, 320))
    level = np.concatenate([np.zeros((40_000, 1)), moves.cumsum(axis=1)], axis=1)
    lost = sum((level[:, b] - level[:, a]) / 20**0.5 < norm.ppf(p) for a, b in spans)
    seen = np.var(lost) / (60 * p * (1 - p))
    assert overlap_factor(spans, p) == pytest.approx(seen, rel=0.04)


@pytest.mark.parametrize(
    ("change", "want"),
    [
        ({}, "pass"),
        ({"averages": [2.0, 0.0]}, "fail"),
        ({"averages": [-0.1, 1.0]}, "fail"),
        ({"k": 7}, "fail"),  # exactly at break-even
        ({"p_value": 0.051}, "inconclusive"),
        ({"p_value": 0.05, "drawdown_pct": 20.0}, "pass"),
        ({"drawdown_pct": 20.1}, "inconclusive"),
        ({"averages": [2.0, -1.0], "drawdown_pct": 50.0}, "fail"),
    ],
)
def test_the_verdict_table(change: dict[str, Any], want: str) -> None:
    base = {"k": 1, "n": 100, "break_even": 0.07, "p_value": 0.01}
    base |= {"averages": [2.0, 1.0], "drawdown_pct": 10.0}
    assert decide(HistoryGate.model_validate(GATE), **{**base, **change}) == want


# --- the verdict on a book ---------------------------------------------------------


def _book(spec: IndexSpec, results: list[float], live: float = 10.0) -> pd.DataFrame:
    """One trade per month, $1 wide and never overlapping; *results* in dollars."""
    rows = []
    for cell in spec.cells():
        for x in spec.fills:
            for day, pnl in zip(MONTHLY, results, strict=False):
                got = pnl if cell.width == 0.05 else live
                end = sessions_between(day, day + dt.timedelta(days=21))
                rows.append(
                    {
                        "strategy": f"{cell.strategy}+up",
                        "x": x,
                        "entry_date": day,
                        "exit_date": end[-1],
                        "width": 1.0,
                        "max_loss": 90.0,
                        "entry_net": -0.10,
                        "entry_net_mid": -0.10,
                        "pnl_net": got,
                        "pnl_delta_adj": got,
                        "marks": [0.0] * (len(end) - 2),
                    }
                )
    return pd.DataFrame(rows)


def test_a_book_without_a_full_loss_passes_and_reports_its_numbers() -> None:
    spec = _gated()
    got = judge(_book(spec, [10.0] * 60), spec)
    assert (got.outcome, got.counts_for_live) == ("pass", True)
    assert (got.trades, got.full_losses, got.overlap) == (60, 0, 1.0)
    assert got.break_even_pct == pytest.approx(10.0)
    assert got.p_value == pytest.approx(0.9**60)
    assert got.average_high_cost == pytest.approx(100 * 10 / 90)
    assert got.drawdown_pct == 0.0


def test_a_loss_at_todays_width_does_not_count_for_live() -> None:
    spec = _gated()
    got = judge(_book(spec, [10.0] * 60, live=-1.0), spec)
    assert (got.outcome, got.counts_for_live) == ("pass", False)


def test_half_the_maximum_is_a_full_loss_and_drawdown_is_at_todays_size() -> None:
    spec = _gated()
    results = [10.0] * 60
    results[10], results[30] = -45.0, -44.0
    got = judge(_book(spec, results), spec)
    assert got.full_losses == 1
    # $45 on a $1 spread is $225 on a $5 one, 4.5% of $5,000.
    assert got.drawdown_pct == pytest.approx(4.5)


def test_an_empty_book_is_inconclusive() -> None:
    spec = _gated()
    got = judge(pd.DataFrame(), spec)
    assert (got.outcome, got.trades, got.counts_for_live) == ("inconclusive", 0, False)


def test_scaling_keeps_the_return_and_spans_count_sessions() -> None:
    book = _book(_gated(), [10.0])
    wide = scaled(book)
    assert (wide["pnl_net"] / book["pnl_net"]).tolist() == [5.0] * len(book)
    friday, monday = dt.date(2013, 1, 4), dt.date(2013, 1, 7)
    assert session_spans([friday], [monday]) == [(0, 1)]


# --- the spec ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"width_shares": [0.05]},
        {"gate": {**GATE, "read_at": "previous_close"}},
        {"entry_rules": None},
        {"dte_targets": [14, 30]},
        {"gate": {**GATE, "test_level": 0.1}},
    ],
)
def test_a_gate_that_cannot_be_judged_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _gated(**bad)


def test_a_read_that_can_pass_needs_its_rule_and_its_level() -> None:
    def spec(name: str, **kw: Any) -> IndexSpec:
        read = {"years": "validation", "strategy": name, "approval": "2026-12-28, card t_x"}
        return _gated(sealed_read={**read, **kw.pop("read", {})}, **kw)

    _check_gate(spec("s1.v1"), {})
    _check_gate(spec("s1.v1"), {"s1.v1": "h"})  # a rerun of the first
    with pytest.raises(StudyRefusedError, match="tested at 0.025"):
        _check_gate(spec("s2.v1"), {"s1.v1": "h"})
    _check_gate(spec("s2.v1", gate={**GATE, "test_level": 0.025}), {"s1.v1": "h"})
    with pytest.raises(StudyRefusedError, match="needs its pass rule"):
        _check_gate(spec("s1.v1", gate=None), {})
    _check_gate(spec("look", gate=None, read={"descriptive": True}), {"s1.v1": "h"})


def test_the_frozen_spec_keeps_its_hash_and_its_approval() -> None:
    """Frozen by the owner's merge (D221). A red test here means the spec or its reading changed."""
    spec = read_index_spec(SPEC)
    assert spec_hash(spec) == FROZEN_HASH
    assert spec.sealed_read is not None
    assert spec.sealed_read.model_dump() == {
        "years": "validation",
        "strategy": "s1.v1",
        "approval": "2026-12-29, card t_ec81b8e2",
        "descriptive": False,
    }
    _check_gate(spec, {})


def test_the_committed_spec_is_the_trade_of_the_card() -> None:
    spec = read_index_spec(SPEC)
    assert spec.gate is not None and spec.quotes is not None
    assert (spec.quotes.provider, spec.quotes.spread_times) == ("lambdaclass", 1.5)
    assert [c.strategy for c in spec.cells()] == [
        "bull_put_d16_w1.2pct_dte30_daybefore",
        "bull_put_d16_w0.7pct_dte30_daybefore",
    ]
    assert (spec.fills, spec.gate.max_open, spec.gate.max_drawdown_pct) == ([0.25, 0.5], 2, 20)


def test_a_2013_run_reports_the_verdict(tmp_path: Path) -> None:
    read = {"years": "validation", "strategy": "s1.v1", "approval": "2026-12-28, card t_x"}
    spec = _gated(
        dev_start=dt.date(2020, 1, 1),
        sealed_read=read,
        quotes={"provider": "file", "spread_times": 1.5},
        max_leg_spread_pct=0.9,
    )
    data = _history(tmp_path / "d")
    days = sessions_between(dt.date(2009, 12, 1), dt.date(2019, 12, 31))
    pd.DataFrame({"date": days, "rate": 0.01}).to_parquet(
        data / VALIDATION_INPUTS / "rates" / "treasury_3m.parquet"
    )
    out = run_study(spec, data, tmp_path / "o", cost=load_cost_model(), years="validation")
    gate = json.loads((out / "summary.json").read_text())["gate"]
    trades = pd.read_parquet(out / "trades.parquet")
    assert set(trades["entry_date"]) == {ENTRY}
    assert gate["trades"] == 1
    assert f"## Gate G2: {gate['outcome']}" in (out / "report.md").read_text()

    # The separate arithmetic reads the same files: their folder, closes and wider spreads.
    assert reprice_main([str(out), "--data-dir", str(data)]) == 0
    meta = json.loads((out / "summary.json").read_text())
    plain = detail.own_spreads(trades, data, meta)
    cost = trades["entry_net"] - trades["entry_net_mid"]
    assert (cost > 0).all()
    want = trades["entry_net_mid"] + cost / 1.5
    assert plain["entry_net"].tolist() == pytest.approx(want.tolist())


# --- the tables of the 2010-2019 report (E33.7) ------------------------------------


def test_a_capped_loss_is_the_max_loss_and_nothing_else_moves() -> None:
    book = pd.DataFrame(
        {
            "max_loss": [90.0, 90.0, 90.0],
            "pnl_net": [-100.0, -90.0, 10.0],
            "pnl_delta_adj": [-70.0, -60.0, 8.0],
        }
    )
    got = detail.capped(book)
    assert got["pnl_net"].tolist() == [-90.0, -90.0, 10.0]
    assert got["pnl_delta_adj"].tolist() == [-60.0, -60.0, 8.0]


# --- the power table ---------------------------------------------------------------


def _entries(n: int = 40) -> list[power.Entry]:
    return [
        power.Entry(
            start=5 * i,
            end=5 * i + 20,
            left=1.0,
            spot=100.0,
            carry=0.0,
            strikes=(95.0, 96.0),
            ivs=(0.2, 0.2),
            credit=0.12,
            spread=0.02,
            delta=0.03,
            width=1.0,
            max_loss={0.25: 88.6, 0.5: 89.1},
            fees=0.1,
        )
        for i in range(n)
    ]


def test_power_rises_as_the_loss_rate_falls_and_the_shares_add_up() -> None:
    entries, vol = _entries(), np.full(230, 0.2)
    seen = []
    for factor in (0.5, 1.5):
        moves = power.paths(vol, factor, 400, 3, clustered=False)
        v = power.verdicts(entries, moves, _gated())
        assert v["pass"] + v["fail"] + v["inconclusive"] == pytest.approx(1.0)
        seen.append((power.loss_rate(entries, moves, 0.5, 0.5), v["fail"]))
    assert seen[0][0] < seen[1][0]
    assert seen[0][1] < seen[1][1]


def test_the_simulated_book_takes_trades_like_the_study() -> None:
    taken = power.take(_entries(9), 2)
    assert [e.start for e in taken] == [0, 5, 20, 25, 40]
