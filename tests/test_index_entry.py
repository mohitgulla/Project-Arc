"""E30.4 (D146): entry rules as filters on index study trades, on synthetic data."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from arc.research.closes import write_index_closes
from arc.research.data import HOLDOUT_START, IndexData
from arc.research.entry import atm_iv_30d, decide_entries, with_rules
from arc.research.report import (
    compare_rules,
    live_drawdown,
    n_cells,
    summarize_cells,
)
from arc.research.simulate import (
    IndexSpec,
    _EntryDay,
    read_index_spec,
    simulate,
    spec_hash,
    weekly_entries,
)
from arc.utils.calendar import sessions_between
from tests.research_log import run_study
from tests.test_index_study import COST, DAY, _spec, _write

REPO = Path(__file__).resolve().parent.parent
FRESH = {"daily_close_sessions": 0, "minute_1": "3m", "quote": "1m"}


def _rules(**when: object) -> dict[str, object]:
    rules = {k: {"side": "entry", "description": k, "when": v} for k, v in when.items()}
    return {"freshness": FRESH, "rules": rules}


def _indexes(root: Path, *, vix: float = 20.0, vix3m: float | None = 22.0) -> Path:
    """SPY history before the study's closes, 1% a day apart around 90; flat VIX and VIX3M."""
    before = sessions_between(DAY - dt.timedelta(days=400), DAY - dt.timedelta(days=1))
    write_index_closes(
        root, "SPY", {d: 90.0 * (1.0 + 0.01 * (i % 2)) for i, d in enumerate(before)}
    )
    write_index_closes(root, "VIX", {d: vix for d in [*before, DAY]})
    write_index_closes(root, "VIX3M", {d: vix3m or 22.0 for d in before} | {DAY: vix3m or 0.0})
    return root


def test_decisions_read_the_inputs_known_at_the_entry_close(tmp_path: Path) -> None:
    data = IndexData(_indexes(_write(tmp_path, final=50.0)))
    spec = _spec(
        entry_rules=_rules(
            up="spy_vs_sma200_pct > 0",
            term="vix_term_slope_pct > 0",
            vol="iv_minus_rv_pts > 0",
            cpi="sessions_to_cpi > 2",
        )
    )
    got = decide_entries(data, spec, [DAY]).set_index("rule")
    # 199 sessions near 90 from market_index/ plus today's 100; the later fall to 50 is unseen.
    past = data.index_closes("SPY").iloc[-199:]
    average = (past.sum() + 100.0) / 200
    assert got.loc["up", "spy_vs_sma200_pct"] == pytest.approx((100 / average - 1) * 100, abs=1e-6)
    assert got.loc["term", "vix_term_slope_pct"] == pytest.approx(10.0)
    rv = np.diff(np.log([*data.index_closes("SPY").iloc[-20:], 100.0])).std(ddof=1) * 252**0.5
    iv = atm_iv_30d(_EntryDay(data, "SPY", DAY, spec))
    assert iv is not None
    assert got.loc["vol", "iv_minus_rv_pts"] == pytest.approx((iv - rv) * 100, abs=1e-5)
    assert got.loc["cpi", "sessions_to_cpi"] == 6  # Monday 2023-03-06 to Tuesday the 14th
    assert got["outcome"].to_dict() == {"up": "fire", "term": "fire", "vol": "no_fire"} | {
        "cpi": "fire"
    }


def test_atm_iv_uses_the_at_the_money_expiries_around_30_days(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path))
    ed = _EntryDay(data, "SPY", DAY, _spec())
    iv = atm_iv_30d(ed)
    points = {}
    for exp in (DAY + dt.timedelta(days=25), DAY + dt.timedelta(days=39)):
        got = ed.chain(exp)
        assert got is not None
        points[(exp - DAY).days] = got[0].loc[got[0]["strike"] == 100.0, "iv"].mean()
    lo, hi = points[25] ** 2 * 25, points[39] ** 2 * 39
    assert iv == pytest.approx(((lo + (hi - lo) * 5 / 14) / 30) ** 0.5)


def test_a_missing_input_never_fires_and_a_missing_file_fails(tmp_path: Path) -> None:
    root = _write(tmp_path)
    spec = _spec(entry_rules=_rules(term="vix_term_slope_pct > 0"))
    with pytest.raises(FileNotFoundError, match="fetch_index_rule_inputs"):
        decide_entries(IndexData(root), spec, [DAY])
    data = IndexData(_indexes(root, vix3m=None))  # no VIX3M print on the entry day
    assert decide_entries(data, spec, [DAY])["outcome"].tolist() == ["unknown"]


def test_index_closes_hide_2024_without_the_holdout_flag(tmp_path: Path) -> None:
    root = _write(tmp_path)
    last = HOLDOUT_START - dt.timedelta(days=3)
    write_index_closes(root, "VIX", {last: 13.0, HOLDOUT_START: 14.0})
    assert list(IndexData(root).index_closes("VIX").index) == [last]
    assert len(IndexData(root, years="holdout").index_closes("VIX")) == 2


def test_run_adds_a_filtered_copy_per_rule(tmp_path: Path) -> None:
    root = _indexes(_write(tmp_path / "d"))
    spec = _spec(
        dev_start=DAY,
        dev_end=DAY,
        entry_rules=_rules(term="vix_term_slope_pct > 0", inverted="vix_term_slope_pct < 0"),
    )
    assert n_cells(spec) == 3
    run = run_study(spec, root, tmp_path / "o", cost=COST)
    report = (run / "report.md").read_text()
    assert "bull_put_d30_w5_dte14+term" in report
    assert "fired against skipped" in report
    assert pd.read_csv(run / "decisions.csv")["outcome"].tolist() == ["fire", "no_fire"]
    # The stored trades stay the unfiltered book.
    trades = pd.read_parquet(run / "trades.parquet")
    assert set(trades["strategy"]) == {"bull_put_d30_w5_dte14"}


# --- fired against skipped ---------------------------------------------------


def _book(pnl: np.ndarray) -> pd.DataFrame:
    """Weekly one-week trades with a $200 max loss, no fill cost."""
    days = weekly_entries(dt.date(2020, 1, 1), dt.date(2023, 12, 1))[: len(pnl)]
    one = {"underlying": "SPY", "strategy": "s", "x": 0.25, "max_loss": 200.0}
    return pd.DataFrame(
        {
            "entry_date": days,
            "exit_date": [sessions_between(d, d + dt.timedelta(days=5))[-1] for d in days],
            **one,
            **{f"pnl_{c}": pnl.astype(float) for c in ("mid", "net", "delta_adj", "carry_adj")},
            **dict.fromkeys(("cost", "bench_spy", "bench_tbill"), 1.0),
            "entry_net": -1.0,
            "entry_net_mid": -1.0,
            "marks": [[] for _ in days],
        }
    )


def _decisions(book: pd.DataFrame, fired: np.ndarray) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "underlying": "SPY",
            "entry_date": book["entry_date"],
            "rule": "r",
            "outcome": np.where(fired, "fire", "no_fire"),
        }
    )


def _rule_spec() -> IndexSpec:
    return _spec(resamples=2000, entry_rules=_rules(r="vix_term_slope_pct > 0"))


def test_a_rule_that_skips_the_losses_beats_its_rotations() -> None:
    fired = np.arange(200) % 7 != 0
    book = _book(np.where(fired, 20.0, -100.0))
    row = compare_rules(book, _decisions(book, fired), _rule_spec(), 2).iloc[0]
    assert (row["fired"], row["skipped"]) == (171, 29)
    assert row["delta_adj_fired"] == pytest.approx(10.0)
    assert row["delta_adj_skipped"] == pytest.approx(-50.0)
    assert row["delta_adj_gap"] == pytest.approx(60.0)
    assert row["delta_adj_gap_lo"] == pytest.approx(60.0)  # no spread inside either group
    # Only a turn by a multiple of 7 weeks lines up again, and 200 is not one.
    assert row["rot_return"] < 0.05
    assert row["rot_drawdown"] < 0.05


def test_a_rule_that_only_trades_less_shows_no_gap() -> None:
    rng = np.random.default_rng(3)
    fired = np.arange(200) % 8 < 4
    book = _book(rng.normal(5.0, 60.0, 200))
    row = compare_rules(book, _decisions(book, fired), _rule_spec(), 2).iloc[0]
    assert row["delta_adj_gap_lo"] < 0 < row["delta_adj_gap_hi"]
    assert row["delta_adj_gap_lo_corr"] < row["delta_adj_gap_lo"]
    assert 0.05 < row["rot_return"] < 0.95
    # Half the trades alone cut the drawdown; the rotations show that is not the rule's work.
    book_dd, half_dd = live_drawdown(book)[0], live_drawdown(book[fired])[0]
    assert half_dd < book_dd
    assert row["rot_drawdown"] > 0.05


def test_a_rule_that_always_fires_has_nothing_to_compare() -> None:
    book = _book(np.full(60, 5.0))
    row = compare_rules(book, _decisions(book, np.ones(60, dtype=bool)), _rule_spec(), 2).iloc[0]
    assert row["skipped"] == 0
    assert np.isnan([row["delta_adj_gap"], row["delta_adj_gap_lo"], row["rot_return"]]).all()


def test_filtered_rows_equal_the_fired_trades() -> None:
    book = _book(np.arange(100.0))
    fired = np.arange(100) >= 50
    cells = summarize_cells(with_rules(book, _decisions(book, fired)), _rule_spec(), 2)
    rows = cells.set_index("strategy")
    assert rows.loc["s", "n"] == 100
    assert rows.loc["s+r", "n"] == 50
    assert rows.loc["s+r", "delta_adj"] == pytest.approx(np.arange(50, 100).mean() / 2)


# --- spec --------------------------------------------------------------------


def test_entry_rules_refuse_exit_rules_and_empty_books() -> None:
    bad = _rules(r="dte < 21")
    bad["rules"]["r"]["side"] = "exit"  # type: ignore[index]
    for rules in (bad, _rules()):
        with pytest.raises(ValidationError, match="entry_rules"):
            _spec(entry_rules=rules)


def test_specs_without_rules_keep_their_published_hash() -> None:
    baseline = read_index_spec(REPO / "config" / "index_studies" / "baseline.yaml")
    assert spec_hash(baseline).startswith("4ecacafb295c")  # docs/RESEARCH/index-baseline.md


def test_the_e304_spec_tests_four_rules_and_their_combination() -> None:
    spec = read_index_spec(REPO / "config" / "index_studies" / "entry-rules.yaml")
    assert spec.entry_rules is not None
    rules = spec.entry_rules.rules
    assert list(rules) == ["uptrend", "contango", "iv_over_rv", "no_event", "all_four"]
    assert set(rules["all_four"].inputs) == {i for n in rules for i in rules[n].inputs}
    assert n_cells(spec) + spec.prior_cells == 252 - 4 + 24


def test_simulation_is_unchanged_by_the_rules(tmp_path: Path) -> None:
    root = _indexes(_write(tmp_path))
    plain, _ = simulate(IndexData(root), _spec(), [DAY], cost=COST)
    ruled, _ = simulate(IndexData(root), _rule_spec(), [DAY], cost=COST)
    pd.testing.assert_frame_equal(plain, ruled)
