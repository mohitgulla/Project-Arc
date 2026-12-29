"""E30.2 (D146): the index study harness on synthetic quotes (no real market rows)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from arc.costs import CostModel, load_cost_model
from arc.data.history.store import ParquetHistoryStore
from arc.research.data import HOLDOUT_START, IndexData, StudyRefusedError, check_entry_window
from arc.research.report import (
    check_resamples,
    expected_best,
    live_drawdown,
    month_bootstrap,
    n_cells,
    pass_rule,
    summarize_cells,
)
from arc.research.simulate import (
    ExitPolicy,
    IndexSpec,
    IndexStructure,
    implied_forward,
    pick_expiry,
    pick_spread,
    read_index_spec,
    simulate,
    spec_hash,
    weekly_entries,
)
from arc.utils.calendar import ET, sessions_between
from tests.backtest_data_fixtures import synth_rows, write_history, write_underlying
from tests.research_log import commit, log_lines, run_study, trial_log, write_spec

REPO = Path(__file__).resolve().parent.parent
DAY = dt.date(2023, 3, 6)  # a Monday; synthetic expiries sit 4, 11, 25 and 39 days out
EXP = dt.date(2023, 3, 17)
NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=ET)
RATE = 0.04
DIVIDEND = 0.5
#: A flat $0.10 per contract and leg, so fees can be checked by eye.
COST = CostModel(
    slippage_frac=0.25,
    commission_per_contract=0.10,
    spread_pct=0.0,
    spread_min=0.0,
    orf_per_contract=0.0,
    occ_per_contract=0.0,
    cat_per_share=0.0,
    taf_per_contract_sell=0.0,
    sec_rate_sell=0.0,
)


def _spec(**kw: object) -> IndexSpec:
    base: dict[str, object] = {
        "name": "t",
        "question": "q",
        "underlyings": ["SPY"],
        "structures": [{"kind": "bull_put", "delta": 0.30}],
        "dte_targets": [14],
        "delta_tol": 0.10,
        "resamples": 1000,
    }
    return IndexSpec.model_validate({**base, **kw})


def _write(
    root: Path,
    *,
    final: float = 100.0,
    entry: dt.date = DAY,
    step: float = 1.0,
    marked: int = 1,
) -> Path:
    """Spot 100 until the last week, then *final*; option quotes on the first *marked* days."""
    days = sessions_between(entry, entry + dt.timedelta(days=45))
    spots = [100.0 if (d - entry).days < 11 else final for d in days]
    rows = synth_rows(
        "SPY", days[:marked], spots[:marked], strikes_each_side=int(15 / step), step=step
    )
    write_history(root, "SPY", rows)
    write_underlying(root, "SPY", days, spots)
    (root / "rates").mkdir()
    pd.DataFrame({"date": [entry - dt.timedelta(days=3)], "rate": [RATE]}).to_parquet(
        root / "rates" / "treasury_3m.parquet"
    )
    ex = (entry + dt.timedelta(days=2)).isoformat()
    cover = {"from": "2019-12-01", "to": "2026-12-01", "rows": [[ex, DIVIDEND]]}
    (root / "rates" / "dividends.json").write_text(json.dumps({"SPY": cover}))
    return root


def _edit_quotes(root: Path, day: dt.date, symbol: str, **cols: float | None) -> None:
    path = ParquetHistoryStore(root).path_for("thetadata", "SPY", day)
    df = pd.read_parquet(path)
    for c, v in cols.items():
        df.loc[df["symbol"] == symbol, c] = v
    df.to_parquet(path, index=False)


def _strikes(tr: pd.Series) -> list[float]:
    return [int(leg[-8:]) / 1000 for leg in tr["legs"].split()]


# --- selection -------------------------------------------------------------


def test_weekly_entries_use_the_first_session_of_each_week() -> None:
    got = weekly_entries(dt.date(2023, 1, 1), dt.date(2023, 1, 20))
    assert got == [dt.date(2023, 1, 3), dt.date(2023, 1, 9), dt.date(2023, 1, 17)]
    # A window that opens mid-week does not invent a second entry for that week.
    assert weekly_entries(dt.date(2023, 1, 11), dt.date(2023, 1, 18)) == [dt.date(2023, 1, 17)]


def test_pick_expiry_nearest_within_tolerance_tie_goes_earlier() -> None:
    exps = [DAY, DAY + dt.timedelta(days=10), DAY + dt.timedelta(days=18)]
    assert pick_expiry(exps, DAY, 14, 7) == exps[1]
    assert pick_expiry(exps, DAY, 17, 7) == exps[2]
    assert pick_expiry(exps, DAY, 30, 7) is None


def _chain(rows: list[tuple[str, float, float, bool]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["right", "strike", "delta", "sellable"])


def test_width_is_exact_and_moves_to_the_next_anchor_when_unlisted() -> None:
    s = IndexStructure(kind="bull_put", delta=0.30)
    chain = _chain(
        [
            ("put", 97.0, -0.31, True),  # nearest delta, but no 92 strike
            ("put", 96.0, -0.27, True),
            ("put", 93.0, -0.15, True),
            ("put", 91.0, -0.10, True),
        ]
    )
    legs = pick_spread(chain, chain, s, 5.0, 0.05)
    assert [leg["strike"] for leg in legs] == [91.0, 96.0]
    assert pick_spread(chain, chain, s, 2.0, 0.05) == "width_not_listed"
    assert pick_spread(chain, chain, s, 5.0, 0.02) == "width_not_listed"  # 96 is out of tolerance
    assert pick_spread(chain, chain, IndexStructure(kind="bull_put", delta=0.6), 5.0, 0.05) == (
        "no_anchor_delta"
    )


def test_listed_but_unquoted_wing_is_reported_as_missing_quote() -> None:
    s = IndexStructure(kind="bull_put", delta=0.30)
    listed = _chain([("put", 97.0, -0.31, True), ("put", 92.0, -0.1, True)])
    assert pick_spread(listed.iloc[:1], listed, s, 5.0, 0.05) == "leg_not_quoted"


def test_a_zero_bid_leg_is_never_sold() -> None:
    s = IndexStructure(kind="bull_call", delta=0.50, anchor="long")
    chain = _chain([("call", 100.0, 0.50, True), ("call", 105.0, 0.10, False)])
    assert pick_spread(chain, chain, s, 5.0, 0.05) == "leg_not_quoted"


@pytest.mark.parametrize("width", [2.0, 3.0, 5.0])
@pytest.mark.parametrize(
    ("structure", "n_legs"),
    [
        ({"kind": "bull_put", "delta": 0.30}, 2),
        ({"kind": "bear_call", "delta": 0.30}, 2),
        ({"kind": "bull_call", "delta": 0.50, "anchor": "long"}, 2),
        ({"kind": "bear_put", "delta": 0.50, "anchor": "long"}, 2),
        ({"kind": "iron_condor", "delta": 0.25}, 4),
    ],
)
def test_every_structure_gets_the_requested_width_and_fits_the_cap(
    tmp_path: Path, width: float, structure: dict[str, object], n_legs: int
) -> None:
    data = IndexData(_write(tmp_path))
    spec = _spec(structures=[structure], widths=[width])
    trades, skips = simulate(data, spec, [DAY], cost=COST)
    assert skips.empty
    for _, tr in trades.iterrows():
        k = _strikes(tr)
        assert len(k) == n_legs
        assert all(abs(k[i] - k[i + 1]) == width for i in range(0, n_legs, 2))
        assert 0 < tr["max_loss"] <= 500


def test_unlisted_width_is_skipped_not_substituted(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path, step=2.5))
    trades, skips = simulate(data, _spec(widths=[3, 2.5]), [DAY], cost=COST)
    assert set(trades["width"]) == {2.5}
    assert skips[["reason", "n"]].to_numpy().tolist() == [["width_not_listed", 1]]


# --- pricing ---------------------------------------------------------------


@pytest.mark.parametrize(("final", "settled"), [(100.0, 0.0), (90.0, -5.0)])
def test_expiry_settlement_fills_and_fees_by_hand(
    tmp_path: Path, final: float, settled: float
) -> None:
    data = IndexData(_write(tmp_path, final=final))
    trades, _ = simulate(data, _spec(), [DAY], cost=COST)
    raw = data.raw_day("SPY", DAY).set_index("symbol")
    assert list(trades["x"]) == [0.25, 0.5]
    for _, tr in trades.iterrows():
        long, short = (raw.loc[leg[1:]] for leg in tr["legs"].split())
        mids = [(q["bid"] + q["ask"]) / 2 for q in (long, short)]
        spreads = [q["ask"] - q["bid"] for q in (long, short)]
        net = mids[0] - mids[1] + tr["x"] * sum(spreads)
        fees = 0.20 if settled == 0 else 0.40  # OTM legs lapse without a closing fee
        assert tr["exit_reason"] == "expiry"
        assert tr["exit_date"] == tr["expiration"] == EXP
        assert tr["exit_net"] == pytest.approx(settled)
        assert tr["pnl_mid"] == pytest.approx((settled - (mids[0] - mids[1])) * 100)
        assert tr["pnl_net"] == pytest.approx((settled - net) * 100 - fees)
        assert tr["cost"] == pytest.approx(tr["pnl_mid"] - tr["pnl_net"])
        assert tr["max_loss"] == pytest.approx((net + 5.0) * 100 + 0.20)


def test_partial_settlement_between_the_strikes(tmp_path: Path) -> None:
    root = _write(tmp_path, final=96.5)
    trades, _ = simulate(IndexData(root), _spec(), [DAY], cost=COST)
    short = _strikes(trades.iloc[0])[1]
    assert short > 96.5
    assert trades.iloc[0]["exit_net"] == pytest.approx(-(short - 96.5))


def test_expiry_on_a_holiday_settles_on_the_session_before(tmp_path: Path) -> None:
    entry = dt.date(2023, 3, 27)  # its 11-day expiry is Good Friday, 2023-04-07
    data = IndexData(_write(tmp_path, entry=entry))
    trades, _ = simulate(data, _spec(), [entry], cost=COST)
    assert set(trades["expiration"]) == {dt.date(2023, 4, 7)}
    assert set(trades["exit_date"]) == {dt.date(2023, 4, 6)}


def test_delta_adjustment_and_benchmarks(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path, final=110.0))
    trades, _ = simulate(data, _spec(), [DAY], cost=COST)
    for _, tr in trades.iterrows():
        shares = tr["entry_delta"] * 100
        assert 0 < tr["entry_delta"] < 0.5
        carry = 100.0 * RATE * 11 / 365
        assert tr["pnl_delta_adj"] == pytest.approx(tr["pnl_net"] - shares * 10.0)
        assert tr["pnl_carry_adj"] == pytest.approx(
            tr["pnl_net"] - shares * (10.0 + DIVIDEND - carry)
        )
        assert tr["bench_spy"] == pytest.approx(shares * (10.0 + DIVIDEND))
        assert tr["bench_tbill"] == pytest.approx(tr["max_loss"] * RATE * 11 / 365)


def test_delta_adjustment_is_zero_when_the_underlying_does_not_move(tmp_path: Path) -> None:
    trades, _ = simulate(IndexData(_write(tmp_path)), _spec(), [DAY], cost=COST)
    assert trades["pnl_delta_adj"].tolist() == pytest.approx(trades["pnl_net"].tolist())


def test_implied_forward_recovers_parity_and_rejects_bad_quotes() -> None:
    t, r, fwd = 0.1, RATE, 101.0
    df = np.exp(-r * t)
    rows = [
        {"right": right, "strike": k, "bid": p - 0.01, "ask": p + 0.01}
        for k in (98.0, 100.0, 102.0)
        for right, p in (("call", 4 + df * (fwd - k)), ("put", 4.0))
    ]
    frame = pd.DataFrame(rows)
    assert implied_forward(frame, 100.0, r, t) == pytest.approx(fwd)
    assert implied_forward(frame, 80.0, r, t) is None
    assert implied_forward(frame[frame["right"] == "call"], 100.0, r, t) is None


# --- missing quotes --------------------------------------------------------


def test_missing_entry_quote_moves_or_skips_and_is_counted(tmp_path: Path) -> None:
    root = _write(tmp_path)
    spec = _spec(delta_tol=0.04)
    first, _ = simulate(IndexData(root), spec, [DAY], cost=COST)
    wing = first.iloc[0]["legs"].split()[0][1:]
    _edit_quotes(root, DAY, wing, bid=None, ask=None)
    trades, skips = simulate(IndexData(root), spec, [DAY], cost=COST)
    assert trades.empty or wing not in trades.iloc[0]["legs"]
    assert (0 if trades.empty else trades["trade_id"].nunique()) + skips["n"].sum() == 1


def test_day_without_option_data_is_counted(tmp_path: Path) -> None:
    later = dt.date(2023, 3, 13)
    trades, skips = simulate(IndexData(_write(tmp_path)), _spec(), [DAY, later], cost=COST)
    assert set(trades["entry_date"]) == {DAY}
    assert skips[["reason", "n"]].to_numpy().tolist() == [["no_option_data", 1]]


def test_exit_dte_closes_at_quotes_and_never_marks_a_missing_leg(tmp_path: Path) -> None:
    root = _write(tmp_path, marked=4)
    held, _ = simulate(IndexData(root), _spec(), [DAY], cost=COST)
    leg = held.iloc[0]["legs"].split()[1][1:]
    # Wednesday is 9 days from expiry, so the 9-DTE exit is due then, but it has no quote.
    wednesday, thursday = DAY + dt.timedelta(days=2), DAY + dt.timedelta(days=3)
    _edit_quotes(root, wednesday, leg, bid=None, ask=None)
    data = IndexData(root)
    spec = _spec(dte_tol=3, exits=[{"name": "early", "exit_dte": {14: 9}}])
    trades, _ = simulate(data, spec, [DAY], cost=COST)
    assert set(trades["strategy"]) == {"bull_put_d30_w5_dte14_early"}
    raw = data.raw_day("SPY", thursday).set_index("symbol")
    for _, tr in trades.iterrows():
        assert (tr["exit_reason"], tr["exit_date"]) == ("exit_dte", thursday)
        assert tr["unmarked_sessions"] == 1
        assert len(tr["marks"]) == 2  # Tuesday and Wednesday; the exit day is not a mark
        long, short = (raw.loc[s[1:]] for s in tr["legs"].split())
        mid = (long["bid"] + long["ask"] - short["bid"] - short["ask"]) / 2
        spread = long["ask"] - long["bid"] + short["ask"] - short["bid"]
        assert tr["exit_net_mid"] == pytest.approx(mid)
        assert tr["exit_net"] == pytest.approx(mid - tr["x"] * spread)
        assert tr["fees"] == pytest.approx(0.40)


def test_take_profit_closes_on_the_first_close_that_reaches_it(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path, marked=4))
    held, _ = simulate(data, _spec(), [DAY], cost=COST)
    marks, credit = held.iloc[0]["marks"], -100 * held.iloc[0]["entry_net_mid"]
    frac = marks[2] / credit  # exactly Thursday's profit: reaching it counts
    assert max(marks[:2]) < marks[2]
    spec = _spec(exits=[{"name": "hold"}, {"name": "tp", "take_profit": frac}])
    trades, _ = simulate(data, spec, [DAY], cost=COST)
    assert len(trades) == 4  # two policies x two fills, each its own cell
    tp = trades[trades["strategy"].str.endswith("_tp")]
    assert set(tp["exit_reason"]) == {"take_profit"}
    assert set(tp["exit_date"]) == {DAY + dt.timedelta(days=3)}
    assert tp["pnl_mid"].tolist() == pytest.approx([marks[2]] * 2)


@pytest.mark.parametrize(("entry_net", "due"), [(-1.0, 0.5), (2.5, 1.25)])
def test_take_profit_is_a_share_of_the_credit_or_debit(entry_net: float, due: float) -> None:
    p = ExitPolicy(name="m", take_profit=0.5, exit_dte={45: 21})
    kw = {"target": 45, "entry_net": entry_net}
    assert p.reason(dte=30, pnl=due, **kw) == "take_profit"
    assert p.reason(dte=30, pnl=due - 0.005, **kw) is None
    assert p.reason(dte=21, pnl=-1.0, **kw) == "exit_dte"
    assert ExitPolicy().reason(dte=1, pnl=9.0, **kw) is None


def test_trade_over_the_loss_cap_is_skipped_at_every_fill(tmp_path: Path) -> None:
    trades, skips = simulate(IndexData(_write(tmp_path)), _spec(max_loss_cap=100), [DAY], cost=COST)
    assert trades.empty
    assert skips["reason"].tolist() == ["over_max_loss_cap"]


# --- holdout ---------------------------------------------------------------


def test_2024_entries_are_refused_without_the_holdout_flag(tmp_path: Path) -> None:
    root = _write(tmp_path / "d", entry=dt.date(2024, 1, 2))
    day = dt.date(2024, 1, 2)
    locked = IndexData(root)
    with pytest.raises(StudyRefusedError, match="holdout"):
        simulate(locked, _spec(), [day], cost=COST)
    with pytest.raises(StudyRefusedError):
        locked.raw_day("SPY", day)
    with pytest.raises(StudyRefusedError):
        locked.close("SPY", day)
    assert locked.closes("SPY").empty
    out = tmp_path / "out"
    with pytest.raises(StudyRefusedError):
        run_study(_spec(dev_end=HOLDOUT_START), root, out, cost=COST)
    assert not out.exists()
    trades, _ = simulate(IndexData(root, years="holdout"), _spec(), [day], cost=COST)
    assert set(trades["entry_date"]) == {day}


def test_entry_window_edges() -> None:
    last = HOLDOUT_START - dt.timedelta(days=1)
    check_entry_window(dt.date(2020, 1, 1), last, years="dev")
    check_entry_window(HOLDOUT_START, HOLDOUT_START, years="holdout")
    with pytest.raises(StudyRefusedError):
        check_entry_window(last, HOLDOUT_START, years="dev")
    with pytest.raises(StudyRefusedError):
        check_entry_window(last, HOLDOUT_START, years="holdout")


def test_dev_entry_that_settles_in_2024_is_skipped(tmp_path: Path) -> None:
    day = dt.date(2023, 12, 26)
    data = IndexData(_write(tmp_path, entry=day))
    trades, skips = simulate(data, _spec(), [day], cost=COST)
    assert trades.empty
    assert skips["reason"].tolist() == ["settles_in_holdout"]


def test_holdout_is_read_once_for_the_whole_track(tmp_path: Path) -> None:
    root = _write(tmp_path / "d", entry=dt.date(2024, 1, 2))
    out = tmp_path / "out"
    sealed = {"years": "holdout", "strategy": "s1.v1", "approval": "synthetic test data"}
    kw = {"holdout_end": dt.date(2024, 1, 3), "sealed_read": sealed}
    run_study(_spec(**kw), root, out, cost=COST, years="holdout")
    assert {x["data_years"] for x in log_lines(tmp_path / "repo")} == {"holdout"}
    with pytest.raises(StudyRefusedError, match="already read by 't'"):
        run_study(_spec(name="other", **kw), root, out, cost=COST, years="holdout")


# --- statistics and report -------------------------------------------------


def test_month_bootstrap_resamples_whole_months() -> None:
    dates = pd.Series([dt.date(2023, m, d) for m in range(1, 13) for d in (3, 10, 17)])
    values = pd.Series(np.repeat(np.arange(12.0), 3))
    kw = {"resamples": 4000, "seed": 1}
    draws = month_bootstrap(values, dates, block_months=1, **kw)
    assert draws.mean() == pytest.approx(values.mean(), abs=0.1)
    # Whole months drawn: the spread is that of 12 month values, not of 36 trades.
    assert draws.std() == pytest.approx(np.arange(12).std() / 12**0.5, rel=0.1)
    assert (draws == month_bootstrap(values, dates, block_months=1, **kw)).all()
    assert len(month_bootstrap(values[:3], dates[:3], block_months=1, **kw)) == 0


def test_cell_count_correction_and_resample_floor() -> None:
    one = _spec(widths=[5, 3], dte_targets=[14, 30])
    three = _spec(underlyings=["SPY", "QQQ", "IWM"], widths=[5, 3], dte_targets=[14, 30])
    assert (n_cells(one), n_cells(three)) == (4, 16)  # 12 cells + 4 pooled rows
    check_resamples(one, 4)
    with pytest.raises(StudyRefusedError, match="resamples >="):
        check_resamples(one, 501)


def _position(entry: int, exit_: int, marks: list[float], pnl: float) -> dict[str, object]:
    """One trade between numbered sessions, entered 5 dollars worse than mid."""
    days = sessions_between(DAY, DAY + dt.timedelta(days=60))
    return {
        "entry_date": days[entry],
        "exit_date": days[exit_],
        "entry_net": -0.95,
        "entry_net_mid": -1.0,
        "marks": marks,
        "pnl_net": pnl,
    }


def test_live_drawdown_marks_open_trades_and_limits_positions() -> None:
    nan = float("nan")
    # Equity: -5, +95, (unmarked) +95, -305, then closed at -100. Peak 95 to -305 = 400.
    one = _position(0, 4, [100.0, nan, -300.0], -100.0)
    assert live_drawdown(pd.DataFrame([one])) == (pytest.approx(400.0), 1)
    # A loss from the first day counts against the starting account, not against that day.
    assert live_drawdown(pd.DataFrame([_position(0, 1, [], -50.0)])) == (pytest.approx(50.0), 1)
    # Five trades at once: the fifth is not taken. One that enters as another closes is.
    same = [_position(0, 2, [0.0], -100.0) for _ in range(5)]
    later = _position(2, 3, [], -100.0)
    assert live_drawdown(pd.DataFrame([*same, later])) == (pytest.approx(500.0), 5)


@pytest.mark.parametrize(
    ("change", "passes"),
    [
        ({}, True),
        ({"delta_adj_lo_corr": 0.0}, False),
        ({"stress": -0.1}, False),
        ({"years": [1.0, 1.0, -1.0, -1.0]}, False),
        ({"max_dd_usd": 1001.0}, False),
    ],
)
def test_pass_rule_needs_every_condition(change: dict[str, object], passes: bool) -> None:
    v: dict[str, object] = {
        "delta_adj_lo_corr": 0.1,
        "stress": 0.5,
        "years": [1.0, 1.0, 1.0, -1.0],
        "max_dd_usd": 1000.0,
        **change,
    }
    row = {
        "strategy": "s",
        "delta_adj_lo_corr": v["delta_adj_lo_corr"],
        "delta_adj_by_year": dict(zip(range(2020, 2024), v["years"], strict=True)),
        "max_dd_usd": v["max_dd_usd"],
    }
    cells = pd.DataFrame(
        [
            {**row, "underlying": u, "x": x, "delta_adj": d}
            for u in ("SPY", "ALL")
            for x, d in ((0.5, v["stress"]), (0.25, 1.0))
        ]
    )
    got = pass_rule(cells)
    assert got["underlying"].tolist() == ["SPY"]  # the pooled row is not judged
    assert got["passes"].tolist() == [passes]


def test_corrected_interval_contains_the_plain_one() -> None:
    rng = np.random.default_rng(0)
    n = 48
    pnl = rng.normal(5, 40, n)
    trades = pd.DataFrame(
        {
            "underlying": "SPY",
            "strategy": "s",
            "x": 0.25,
            "entry_date": [dt.date(2020 + i // 12, i % 12 + 1, 6) for i in range(n)],
            "max_loss": 200.0,
            **{c: pnl for c in ("pnl_mid", "pnl_net", "pnl_delta_adj", "pnl_carry_adj")},
            "cost": 3.0,
            "bench_spy": 1.0,
            "bench_tbill": 1.0,
            "entry_net": -0.97,
            "entry_net_mid": -1.0,
        }
    )
    trades["entry_date"] = [
        sessions_between(d, d + dt.timedelta(days=5))[0] for d in trades["entry_date"]
    ]
    trades["exit_date"] = trades["entry_date"]
    trades["marks"] = [[] for _ in range(n)]
    row = summarize_cells(trades, _spec(resamples=5000), 10).iloc[0]
    assert row["luck"] == pytest.approx(expected_best(10) * pnl.std(ddof=1) / 2 / n**0.5)
    assert row["net"] == pytest.approx(pnl.mean() / 2)
    assert row["avg_win"] == pytest.approx(pnl[pnl > 0].mean() / 2)
    assert row["avg_loss"] == pytest.approx(pnl[pnl <= 0].mean() / 2)
    assert row["cost_share"] == pytest.approx(3.0)
    assert list(row["net_by_year"]) == [2020, 2021, 2022, 2023]
    assert row["delta_adj_lo_corr"] < row["delta_adj_lo"] < row["delta_adj"]
    assert row["delta_adj"] < row["delta_adj_hi"] < row["delta_adj_hi_corr"]


def test_run_writes_a_reproducible_report(tmp_path: Path) -> None:
    root = _write(tmp_path / "d")
    spec = _spec(dev_start=DAY, dev_end=DAY)
    a, b = (
        run_study(spec, root, tmp_path / "out", cost=COST, now=NOW + dt.timedelta(hours=h))
        for h in (0, 1)
    )
    report = (a / "report.md").read_text()
    assert report == (b / "report.md").read_text()
    assert "**Cells: 1**" in report
    assert "Bonferroni" in report
    assert "Versions counted so far: 1**" in report
    assert "expected from luck alone" in report
    summary = json.loads((a / "summary.json").read_text())
    assert (summary["cells"], summary["correction"]) == (1, "bonferroni")
    assert summary["spec_hash"] == spec_hash(spec)
    assert [x["kind"] for x in log_lines(tmp_path / "repo")] == ["cell", "result"]


def test_missing_rate_or_dividend_inputs_fail_loudly(tmp_path: Path) -> None:
    root = _write(tmp_path)
    data = IndexData(root)
    with pytest.raises(ValueError, match="T-bill"):
        data.rate(DAY + dt.timedelta(days=60))
    with pytest.raises(ValueError, match="does not cover QQQ"):
        data.dividends("QQQ", DAY, EXP)
    (root / "rates" / "dividends.json").unlink()
    with pytest.raises(FileNotFoundError, match="fetch_index_inputs"):
        IndexData(root)


@pytest.mark.parametrize(
    "bad",
    [
        {"structures": [{"kind": "long_call", "delta": 0.5}]},
        {"underlyings": ["AAPL"]},
        {"widths": [5, 5]},
        {"fills": [1.5]},
        {"dte_targets": [0]},
        {"exits": [{"name": "early"}]},
        {"exits": [{"name": "hold", "take_profit": 0.5}]},
        {"exits": [{"name": "a", "take_profit": 0.5}, {"name": "a", "take_profit": 0.6}]},
        {"exits": [{"name": "a", "exit_dte": {30: 21}}]},
        {"exits": [{"name": "a", "exit_dte": {14: 7}}]},
    ],
)
def test_spec_rejects(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _spec(**bad)


def test_committed_specs_load_and_have_enough_resamples() -> None:
    paths = sorted((REPO / "config" / "index_studies").glob("*.yaml"))
    assert paths
    for p in paths:
        spec = read_index_spec(p)
        assert spec.name == p.stem
        assert spec.dev_end < HOLDOUT_START
        check_resamples(spec, n_cells(spec) + spec.prior_cells)


def test_cli_runs_and_reports_a_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from arc.research.cli import run_index as run_index_cli

    root = _write(tmp_path / "d")
    log = trial_log(tmp_path / "repo")
    monkeypatch.setattr("arc.research.cli.TrialLog.default", lambda: log)
    path = write_spec(log.root, _spec(dev_start=DAY, dev_end=DAY))
    commit(log.root)
    args = argparse.Namespace(
        spec=path,
        data_dir=root,
        out=tmp_path / "o",
        holdout=False,
        validation=False,
        register_only=False,
    )
    assert run_index_cli(args) == 0
    assert "report.md" in capsys.readouterr().out
    write_spec(log.root, _spec(dev_start=DAY, dev_end=dt.date(2024, 6, 28)))
    assert run_index_cli(args) == 2
    assert "D146" in capsys.readouterr().err


def test_reprice_script_agrees_and_catches_a_wrong_figure(tmp_path: Path) -> None:
    from scripts.index_study_reprice import main

    root = _write(tmp_path / "d", final=96.5, marked=4)
    spec = _spec(
        structures=[{"kind": "bull_put", "delta": 0.30}, {"kind": "iron_condor", "delta": 0.25}],
        exits=[{"name": "hold"}, {"name": "m", "take_profit": 0.9, "exit_dte": {14: 9}}],
        dte_tol=3,
        dev_start=DAY,
        dev_end=DAY,
    )
    run = run_study(spec, root, tmp_path / "o", cost=load_cost_model())
    argv = [str(run), "--data-dir", str(root)]
    assert main(argv) == 0
    trades = pd.read_parquet(run / "trades.parquet")
    assert set(trades["exit_reason"]) == {"expiry", "exit_dte"}
    trades["pnl_delta_adj"] += 0.02
    trades.to_parquet(run / "trades.parquet", index=False)
    assert main(argv) == 1
