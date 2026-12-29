"""E33.5 (D200): closing before expiry, widths as a share of price, rules read a session earlier."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from arc.research.data import IndexData
from arc.research.entry import atm_iv_30d, decide_entries
from arc.research.report import live_drawdown, n_cells, study_cells, take_trades
from arc.research.simulate import (
    PREVIOUS_CLOSE,
    ExitPolicy,
    IndexSpec,
    IndexStructure,
    _EntryDay,
    pick_spread,
    read_index_spec,
    simulate,
    spec_hash,
)
from arc.research.trials import TrialLog
from arc.utils.calendar import sessions_between
from tests.backtest_data_fixtures import synth_rows, write_history
from tests.research_log import run_study
from tests.test_index_entry import _indexes, _rules
from tests.test_index_study import COST, DAY, EXP, _edit_quotes, _spec, _write

REPO = Path(__file__).resolve().parent.parent
SPECS = REPO / "config" / "index_studies"
DAYBEFORE = {"name": "daybefore", "before_expiry": True}
THURSDAY = EXP - dt.timedelta(days=1)


def _quoted_to_the_end(root: Path, **kw: float) -> Path:
    """Quotes on the entry day and the day before expiry, at a volatility that prices both legs."""
    _write(root, **kw)  # type: ignore[arg-type]
    rows = synth_rows(
        "SPY", [THURSDAY], [100.0], iv_fn=lambda *_: 0.9, strikes_each_side=15, step=1.0
    )
    write_history(root, "SPY", rows)
    return root


# --- close before expiry -------------------------------------------------------


def test_the_trade_closes_the_session_before_expiry_and_pays_again(tmp_path: Path) -> None:
    data = IndexData(_quoted_to_the_end(tmp_path, final=96.5))
    spec = _spec(exits=[{"name": "hold"}, DAYBEFORE])
    trades, _ = simulate(data, spec, [DAY], cost=COST)
    one = trades[trades["x"] == 0.25].set_index("exit_reason")
    early, held = one.loc["before_expiry"], one.loc["expiry"]
    assert (early["exit_date"], held["exit_date"]) == (THURSDAY, EXP)
    quotes = data.quotes("SPY", THURSDAY)
    legs = [(1 if s[0] == "+" else -1, quotes[s[1:]]) for s in early["legs"].split()]
    mid = sum(side * q[0] for side, q in legs)
    paid = sum(side * (q[0] - side * 0.25 * q[1]) for side, q in legs)
    assert early["exit_net_mid"] == pytest.approx(mid)
    assert early["exit_net"] == pytest.approx(paid)
    assert early["fees"] == pytest.approx(0.4)  # two legs, twice
    # The held trade has one more mark: Thursday's close, where the early one ends.
    assert list(held["marks"][:-1]) == pytest.approx(list(early["marks"]), nan_ok=True)
    assert held["marks"][-1] == pytest.approx(early["pnl_mid"])


def test_without_a_quote_the_day_before_the_trade_settles(tmp_path: Path) -> None:
    root = _quoted_to_the_end(tmp_path)
    spec = _spec(exits=[DAYBEFORE])
    first, _ = simulate(IndexData(root), spec, [DAY], cost=COST)
    _edit_quotes(root, THURSDAY, first["legs"].iloc[0].split()[1][1:], bid=None, ask=None)
    again, _ = simulate(IndexData(root), spec, [DAY], cost=COST)
    assert set(first["exit_reason"]) == {"before_expiry"}
    assert set(again["exit_reason"]) == {"expiry"}
    assert set(again["exit_date"]) == {EXP}


def test_a_policy_that_closes_early_is_not_called_hold() -> None:
    with pytest.raises(ValidationError):
        ExitPolicy(name="hold", before_expiry=True)
    kw = {"target": 30, "dte": 1, "entry_net": -1.0, "pnl": 0.0}
    policy = ExitPolicy.model_validate(DAYBEFORE)
    assert policy.reason(**kw, last=True) == "before_expiry"
    assert policy.reason(**kw) is None


# --- width as a share of price -------------------------------------------------


def _chain(strikes: list[float]) -> pd.DataFrame:
    """Puts whose |delta| rises by 0.01 per dollar, 0.16 at 100."""
    return pd.DataFrame(
        {
            "symbol": [f"P{k:g}" for k in strikes],
            "right": "put",
            "strike": strikes,
            "delta": [-(0.16 + (k - 100) / 100) for k in strikes],
            "sellable": True,
        }
    )


@pytest.mark.parametrize(
    ("strikes", "target", "want"),
    [
        ([100, 98, 97, 95], 2.8, (97, 100)),  # nearest listed strike
        ([100, 98, 97, 95], 2.5, (98, 100)),  # a tie takes the narrower spread
        ([100, 99.5, 99], 1.0, (99, 100)),  # never under $1
        ([101, 100, 95, 98], 2.8, (98, 101)),  # 100 has no strike in reach: the next 16-delta put
        ([100, 95, 90], 2.8, "width_not_listed"),  # $5 is not a stand-in for $2.80
    ],
)
def test_share_width_takes_the_nearest_strike_in_reach(
    strikes: list[float], target: float, want: object
) -> None:
    chain = _chain([float(k) for k in strikes])
    s = IndexStructure(kind="bull_put", delta=0.16)
    got = pick_spread(chain, chain, s, target, 0.05, 0.5)
    assert (got if isinstance(got, str) else tuple(leg["strike"] for leg in got)) == want


def test_share_width_without_a_quote_is_not_an_unlisted_width() -> None:
    listed = _chain([100.0, 97.0])
    s = IndexStructure(kind="bull_put", delta=0.16)
    assert pick_spread(listed.iloc[:1], listed, s, 3.0, 0.02, 0.5) == "leg_not_quoted"


def test_share_width_trades_record_the_width_they_got(tmp_path: Path) -> None:
    spec = _spec(widths=[], width_shares=[0.0125, 0.03])  # of 100: $1.25 -> 1, and $3
    trades, skips = simulate(IndexData(_write(tmp_path)), spec, [DAY], cost=COST)
    assert skips.empty
    widths = trades.groupby("strategy")["width"].first().to_dict()
    assert widths == {"bull_put_d30_w1.25pct_dte14": 1.0, "bull_put_d30_w3pct_dte14": 3.0}
    assert (trades["max_loss"] < 100 * trades["width"]).all()


def test_spec_needs_a_width_and_rules_to_read_earlier() -> None:
    for bad in ({"widths": []}, {"width_shares": [5.0]}, {"previous_close": True}):
        with pytest.raises(ValidationError):
            _spec(**bad)


# --- rules read at the previous close --------------------------------------------


def test_previous_close_reads_yesterdays_market_and_todays_calendar(tmp_path: Path) -> None:
    friday = DAY - dt.timedelta(days=3)
    root = _indexes(_write(tmp_path, entry=friday, marked=2), vix=20.0, vix3m=22.0)
    vix = root / "market_index" / "VIX.parquet"
    df = pd.read_parquet(vix)
    df.loc[[pd.Timestamp(d).date() == friday for d in df["date"]], "close"] = 25.0
    df.to_parquet(vix, index=False)
    data = IndexData(root)
    when = {
        "term": "vix_term_slope_pct > 0",
        "vol": "iv_minus_rv_pts > 0",
        "cpi": "sessions_to_cpi > 2",
    }
    spec = _spec(entry_rules=_rules(**when), previous_close=True)
    got = decide_entries(data, spec, [DAY]).set_index("rule")
    assert set(got["entry_date"]) == {DAY}
    slope = got["vix_term_slope_pct"]
    assert slope["term"] == pytest.approx(10.0)
    assert slope[f"term{PREVIOUS_CLOSE}"] == pytest.approx(-12.0)
    assert got.loc[f"term{PREVIOUS_CLOSE}", "outcome"] == "no_fire"
    # The event is as far from the entry day either way: Tuesday the 14th.
    assert got["sessions_to_cpi"].dropna().tolist() == [6, 6]
    assert got.loc[f"vol{PREVIOUS_CLOSE}", "outcome"] != "unknown"
    ivs = [atm_iv_30d(_EntryDay(data, "SPY", d, spec)) for d in (DAY, friday)]
    assert None not in ivs and ivs[0] != ivs[1]


# --- counting ------------------------------------------------------------------


def _versions(name: str) -> dict[str, str]:
    spec = read_index_spec(SPECS / f"{name}.yaml")
    cells = study_cells(spec, spec.dev_start, spec.dev_end)
    assert len(cells) == n_cells(spec)
    return dict(cells)


def test_the_held_trade_is_a_version_we_already_counted() -> None:
    mine, old = _versions("live-gaps-expiry"), _versions("entry-rules")
    held = "SPY:bull_put_d16_w5_dte30"
    assert mine[held] == old[held]
    assert mine[f"{held}+all_four"] == old[f"{held}+all_four"]
    seeded = {c.cell: c.version for c in TrialLog(REPO).read().cells}
    late = f"{held}+all_four{PREVIOUS_CLOSE}"
    assert mine[late] == seeded[late] == "eb596754fbd35cda"
    new = {**mine, **_versions("live-gaps-width")}
    assert len(set(new.values()) - set(old.values()) - {mine[late]}) == 9


def test_the_specs_change_only_what_they_say() -> None:
    old = read_index_spec(SPECS / "entry-rules.yaml")
    assert spec_hash(old).startswith("d6acfd91d857")
    for name in ("live-gaps-expiry", "live-gaps-width"):
        spec = read_index_spec(SPECS / f"{name}.yaml")
        assert spec.entry_rules is not None and old.entry_rules is not None
        assert spec.entry_rules.rules["all_four"] == old.entry_rules.rules["all_four"]
        same = ("structures", "dte_targets", "dte_tol", "delta_tol", "fills", "block_months")
        same += ("max_leg_spread_pct", "dev_start", "dev_end", "ci", "seed")
        assert [getattr(spec, k) for k in same] == [getattr(old, k) for k in same]
        assert spec.previous_close


# --- the account and the tables -------------------------------------------------


def test_drawdown_with_fewer_open_positions() -> None:
    days = sessions_between(DAY, DAY + dt.timedelta(days=10))
    row = {"entry_date": days[0], "exit_date": days[2], "entry_net": -1.0, "entry_net_mid": -1.0}
    t = pd.DataFrame([{**row, "marks": [0.0], "pnl_net": -100.0} for _ in range(3)])
    assert [live_drawdown(t, n) for n in (1, 2, 4)] == [(100.0, 1), (200.0, 2), (300.0, 3)]
    assert len(take_trades(t, 2)) == 2


def test_wider_spread_and_break_even() -> None:
    from scripts.index_live_gaps import break_even, returns, wider

    t = returns(
        pd.DataFrame(
            {
                "entry_net": [-0.48],
                "entry_net_mid": [-0.50],
                "width": [5.0],
                "max_loss": [452.0],
                "pnl_net": [48.0],
                "pnl_delta_adj": [40.0],
            }
        )
    )
    assert break_even(t) == pytest.approx((9.6, 9.6))
    w = wider(t, 3).iloc[0]  # $2 of slippage becomes $6
    assert (w["entry_net"], w["max_loss"]) == pytest.approx((-0.44, 456.0))
    assert (w["pnl_net"], w["pnl_delta_adj"]) == pytest.approx((44.0, 36.0))
    assert w["net"] == pytest.approx(100 * 44 / 456)


def test_reprice_agrees_on_a_close_before_expiry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from arc.costs import load_cost_model
    from scripts.index_study_reprice import main

    root = _quoted_to_the_end(tmp_path / "d", final=96.5)
    spec: IndexSpec = _spec(
        exits=[{"name": "hold"}, DAYBEFORE], width_shares=[0.03], dev_start=DAY, dev_end=DAY
    )
    run = run_study(spec, root, tmp_path / "o", cost=load_cost_model())
    argv = [str(run), "--data-dir", str(root)]
    assert main(argv) == 0
    trades = pd.read_parquet(run / "trades.parquet")
    assert trades["trade_id"].nunique() == 4
    early = trades["exit_reason"] == "before_expiry"
    trades.loc[early, "exit_date"] = DAY  # a day with quotes, but not the due one
    trades.to_parquet(run / "trades.parquet", index=False)
    assert "0 with a different exit day" in capsys.readouterr().out
    assert main(argv) == 1
    assert "2 with a different exit day" in capsys.readouterr().out
