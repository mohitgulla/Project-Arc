"""E30.9 (D146): the both-directions specs, the trade minimum and the $5,000 account."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from arc.research.account import account_stats, spy_account, strategy_account
from arc.research.data import IndexData
from arc.research.report import n_cells, pass_rule
from arc.research.simulate import read_index_spec, spec_hash
from arc.utils.calendar import sessions_between
from tests.research_log import run_study
from tests.test_index_study import COST, DAY, DIVIDEND, RATE, _spec, _write

SPECS = Path(__file__).resolve().parent.parent / "config" / "index_studies"
END = DAY + dt.timedelta(days=11)  # Friday of the next week


# --- specs -------------------------------------------------------------------


def test_the_e309_specs_share_one_correction() -> None:
    bear = read_index_spec(SPECS / "two-way-bear.yaml")
    pull = read_index_spec(SPECS / "two-way-pullback.yaml")
    assert bear.entry_rules is not None and pull.entry_rules is not None
    assert list(bear.entry_rules.rules) == ["downtrend", "downtrend_stress"]
    assert list(pull.entry_rules.rules) == ["pullback"]
    # 293 viewed, 24 + 4 new study rows, 5 previous-close cells, 2 two-way books.
    assert n_cells(bear) + bear.prior_cells == n_cells(pull) + pull.prior_cells == 328
    for spec in (bear, pull):
        assert spec.min_trades == 30
        assert spec.dev_end < dt.date(2024, 1, 1)


def test_older_specs_keep_their_published_hash() -> None:
    for name, want in (("entry-rules", "d6acfd91d857"), ("exit-rules", "e9c2a98cc88e")):
        assert spec_hash(read_index_spec(SPECS / f"{name}.yaml")).startswith(want)
    assert spec_hash(_spec(min_trades=30)) != spec_hash(_spec())


# --- pass rule ---------------------------------------------------------------


def _cells(n: int, by_year: dict[int, float]) -> pd.DataFrame:
    row = {
        "underlying": "SPY",
        "strategy": "s",
        "n": n,
        "delta_adj": 5.0,
        "delta_adj_lo_corr": 1.0,
        "delta_adj_by_year": by_year,
        "max_dd_usd": 500.0,
    }
    return pd.DataFrame([{**row, "x": x} for x in (0.25, 0.5)])


def test_too_few_trades_cannot_pass() -> None:
    good = {2020: 1.0, 2022: 1.0, 2023: 1.0}
    assert pass_rule(_cells(30, good), min_trades=30)["passes"].tolist() == [True]
    few = pass_rule(_cells(29, good), min_trades=30).iloc[0]
    assert not few["passes"] and not few["enough_trades"]
    assert pass_rule(_cells(29, good))["passes"].tolist() == [True]  # earlier studies


def test_a_year_without_trades_is_not_positive() -> None:
    assert not pass_rule(_cells(50, {2020: 1.0, 2022: 1.0})).iloc[0]["passes"]


def test_the_report_names_a_cell_with_too_few_trades(tmp_path: Path) -> None:
    spec = _spec(dev_start=DAY, dev_end=DAY, min_trades=30)
    root = _write(tmp_path / "d")
    run = run_study(spec, root, tmp_path / "o", cost=COST)
    report = (run / "report.md").read_text()
    assert "At least 30 trades." in report
    assert "too few trades" in report


# --- the account -------------------------------------------------------------


def _trade(entry: dt.date, end: dt.date, net: float, marks: list[float], pnl: float) -> dict:
    """One contract, entered 2 cents a share worse than mid, *net* per share at the fill."""
    return {
        "entry_date": entry,
        "exit_date": end,
        "entry_net": net,
        "entry_net_mid": net - 0.02,
        "marks": marks,
        "pnl_net": pnl,
        "width": 5.0,
    }


def test_the_account_marks_credit_and_debit_trades(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path))
    tue, thu = DAY + dt.timedelta(days=1), DAY + dt.timedelta(days=3)
    trades = pd.DataFrame(
        [
            _trade(DAY, thu, -1.0, [30.0, np.nan], 97.0),  # Wednesday has no mark
            _trade(tue, thu, 2.0, [-40.0], -200.0),
        ]
    )
    got = strategy_account(data, trades, DAY, END, interest=False)
    assert got["value"].iloc[:4].tolist() == pytest.approx(
        [4998.0, 4998 + 30 - 2, 4998 + 30 - 2 - 40, 5000 + 97 - 200]
    )
    assert got["value"].iloc[-1] == pytest.approx(4897.0)
    assert got["open"].tolist()[:4] == [1, 2, 2, 0]
    # Cash after the credit, less the $500 width; the debit leaves cash but holds no more.
    assert got["free"].iloc[:4].tolist() == pytest.approx([4600.0, 4400.0, 4400.0, 4897.0])


def test_interest_is_paid_on_cash_not_on_a_debit(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path))
    trades = pd.DataFrame([_trade(DAY, DAY + dt.timedelta(days=1), 2.0, [], 0.0)])
    plain = strategy_account(data, trades, DAY, DAY + dt.timedelta(days=7), interest=False)["value"]
    paid = (
        strategy_account(data, trades, DAY, DAY + dt.timedelta(days=7), interest=True)["value"]
        - plain
    )
    assert paid.iloc[0] == 0
    first = 4800 * RATE / 365
    assert paid.iloc[1] == pytest.approx(first)
    assert paid.iloc[2] - paid.iloc[1] == pytest.approx((5000 + first) * RATE / 365)
    weekend = paid[DAY + dt.timedelta(days=7)] - paid[DAY + dt.timedelta(days=4)]
    assert weekend == pytest.approx(5000 * RATE * 3 / 365, rel=1e-3)


def test_both_legs_share_the_four_slots(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path))
    days = sessions_between(DAY, END)
    trades = pd.DataFrame(
        [
            _trade(d, days[-1], -1.0, [0.0] * (len(days) - 2 - i), 10.0)
            for i, d in enumerate(days[:6])
        ]
    )
    got = strategy_account(data, trades, DAY, END, interest=False)
    assert got["open"].max() == 4
    assert got["value"].iloc[-1] == pytest.approx(5040.0)
    fewer = strategy_account(data, trades, DAY, END, interest=False, max_open=2)
    assert fewer["open"].max() == 2
    assert fewer["value"].iloc[-1] == pytest.approx(5020.0)


def test_spy_reinvests_dividends_at_the_ex_date_close(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path, final=110.0))  # 100, then 110 from day 11
    got = spy_account(data, DAY, END)
    assert got.iloc[0] == 5000
    assert got.iloc[-1] == pytest.approx(50 * (1 + DIVIDEND / 100) * 110)


def test_account_stats() -> None:
    days = sessions_between(dt.date(2022, 1, 31), dt.date(2023, 1, 31))
    v = pd.Series(100.0, index=days)
    v[[d >= dt.date(2022, 2, 10) for d in days]] = 120.0
    v[[d >= dt.date(2022, 6, 10) for d in days]] = 90.0
    v[days[-1]] = 110.0
    s = account_stats(v)
    assert s.end_value == 110
    assert s.annual_return_pct == pytest.approx(10.0, abs=0.02)
    assert s.max_drawdown_pct == pytest.approx(25.0)
    assert (s.worst_month, s.worst_month_pct) == ("2022-06", pytest.approx(-25.0))
