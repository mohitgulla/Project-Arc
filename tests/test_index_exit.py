"""E30.5 (D146): exit rules on index study trades, on synthetic data."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from arc.costs import load_cost_model
from arc.research.data import IndexData
from arc.research.report import compare_exits, run_index_study, worst_month
from arc.research.simulate import read_index_spec, simulate, spec_hash
from tests.test_index_study import COST, DAY, NOW, _edit_quotes, _position, _spec, _write

REPO = Path(__file__).resolve().parent.parent
FRESH = {"daily_close_sessions": 0, "minute_1": "3m", "quote": "1m"}
HOLD = {"name": "hold"}


def _rules(side: str = "exit", **when: object) -> dict[str, object]:
    rules = {k: {"side": side, "description": k, "when": v} for k, v in when.items()}
    return {"freshness": FRESH, "rules": rules}


def test_the_evaluator_and_the_policy_close_on_the_same_day(tmp_path: Path) -> None:
    data = IndexData(_write(tmp_path, marked=4))
    held, _ = simulate(data, _spec(), [DAY], cost=COST)
    pct = held.iloc[0]["marks"][2] / -held.iloc[0]["entry_net_mid"]  # Thursday, % of credit
    spec = _spec(
        dte_tol=3,
        exits=[
            HOLD,
            {"name": "tp", "take_profit": pct / 100 - 1e-6},
            {"name": "days", "exit_dte": {14: 9}},
        ],
        exit_rules=_rules(
            rtp=f"structure_pnl_pct_credit >= {pct - 1e-4}",
            rdays="dte <= 9",
            rboth={"any": [f"structure_pnl_pct_credit >= {pct - 1e-4}", "dte <= 9"]},
        ),
    )
    trades, _ = simulate(data, spec, [DAY], cost=COST)
    trades = trades[trades["x"] == 0.25]
    by = {str(s).rsplit("_", 1)[-1]: t for s, t in trades.set_index("strategy").iterrows()}
    assert by["rtp"]["exit_date"] == by["tp"]["exit_date"] == DAY + dt.timedelta(days=3)
    assert by["rdays"]["exit_date"] == by["days"]["exit_date"] == DAY + dt.timedelta(days=2)
    assert by["rboth"]["exit_date"] == by["rdays"]["exit_date"]
    assert by["rtp"]["pnl_net"] == by["tp"]["pnl_net"]
    assert by["rboth"]["exit_reason"] == "dte <= 9"


def test_the_stop_closes_at_the_quotes_of_the_first_day_it_is_hit(tmp_path: Path) -> None:
    root = _write(tmp_path, marked=4)
    held, _ = simulate(IndexData(root), _spec(), [DAY], cost=COST)
    credit = -held.iloc[0]["entry_net_mid"]
    long, short = (leg[1:] for leg in held.iloc[0]["legs"].split())
    day = DAY + dt.timedelta(days=2)
    _edit_quotes(root, day, long, bid=0.99, ask=1.01)
    _edit_quotes(root, day, short, bid=0.99 + 2 * credit, ask=1.01 + 2 * credit)
    spec = _spec(
        exits=[HOLD],
        exit_rules=_rules(
            stop="structure_pnl_pct_credit <= -100", far="structure_pnl_pct_credit <= -100.1"
        ),
    )
    trades, _ = simulate(IndexData(root), spec, [DAY], cost=COST)
    far = trades[trades["strategy"].str.endswith("_far")]
    assert set(far["exit_reason"]) == {"expiry"}
    stopped = trades[trades["strategy"].str.endswith("_stop")]
    assert set(stopped["exit_date"]) == {day}
    assert stopped["pnl_mid"].tolist() == pytest.approx([-100 * credit] * 2)


def test_compare_exits_pairs_the_same_trades(tmp_path: Path) -> None:
    spec = _spec(dte_tol=3, exits=[HOLD], exit_rules=_rules(days="dte <= 9"))
    trades, _ = simulate(IndexData(_write(tmp_path, marked=4)), spec, [DAY], cost=COST)
    row = compare_exits(trades, spec).iloc[0]
    r = trades[trades["x"] == 0.25].set_index("strategy")
    r = 100 * r["pnl_net"] / r["max_loss"]
    assert (row["n"], row["early"], row["reasons"]) == (1, 1, {"dte <= 9": 1})
    assert row["net_gap"] == pytest.approx(r.iloc[1] - r.iloc[0])
    assert row["better_when_early"] == float(r.iloc[1] > r.iloc[0])
    assert compare_exits(trades, _spec()).empty


def test_worst_month_marks_open_trades() -> None:
    # Sessions 0-18 are in March 2023; the trade closes on session 21, in April.
    one = _position(0, 21, [0.0] * 17 + [-200.0] * 3, 50.0)
    assert worst_month(pd.DataFrame([one])) == (pytest.approx(-205.0), "2023-03")


@pytest.mark.parametrize(
    "bad",
    [
        {"exit_rules": _rules()},
        {"exit_rules": _rules(side="entry", a="sessions_to_cpi > 2")},
        {"exit_rules": _rules(a="short_strike_delta_abs > 0.3")},
        {"exit_rules": _rules(hold="dte <= 5")},
        {"exit_rules": _rules(two_words="dte <= 5")},
        {
            "exit_rules": _rules(a="dte <= 5"),
            "structures": [{"kind": "bull_call", "delta": 0.5, "anchor": "long"}],
        },
    ],
)
def test_spec_rejects_exit_rules_it_cannot_run(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _spec(**bad)


def test_hashes_of_earlier_specs_are_unchanged() -> None:
    folder = REPO / "config" / "index_studies"
    assert spec_hash(read_index_spec(folder / "baseline.yaml")).startswith("4ecacafb295c")
    assert spec_hash(read_index_spec(folder / "entry-rules.yaml")).startswith("d6acfd91d857")


def test_the_run_reports_exits_and_the_hand_check_agrees(tmp_path: Path) -> None:
    from scripts.index_study_reprice import main

    root = _write(tmp_path / "d", marked=4)
    held, _ = simulate(IndexData(root), _spec(), [DAY], cost=COST)
    for leg in held.iloc[0]["legs"].split():  # the spread is worth nothing on Wednesday
        _edit_quotes(root, DAY + dt.timedelta(days=2), leg[1:], bid=0.04, ask=0.06)
    spec = _spec(
        exits=[HOLD],
        exit_rules=_rules(
            profit50="structure_pnl_pct_credit >= 50", stop2x="structure_pnl_pct_credit <= -100"
        ),
        dev_start=DAY,
        dev_end=DAY,
    )
    run = run_index_study(spec, root, tmp_path / "o", cost=load_cost_model(), now=NOW, git_sha="x")
    report = (run / "report.md").read_text()
    assert "**Cells: 3**" in report
    assert "## Exits" in report
    assert len(json.loads((run / "summary.json").read_text())["exits_vs_hold"]) == 2
    trades = pd.read_parquet(run / "trades.parquet")
    early = trades[trades["exit_reason"] != "expiry"]
    assert {s.rsplit("_", 1)[-1] for s in early["strategy"]} == {"profit50"}
    argv = [str(run), "--data-dir", str(root)]
    assert main(argv) == 0
    # A held trade relabelled as a profit exit: the hand check finds the missed exit day.
    trades["strategy"] = trades["strategy"].str.replace("stop2x", "profit50")
    trades.to_parquet(run / "trades.parquet", index=False)
    assert main(argv) == 1
