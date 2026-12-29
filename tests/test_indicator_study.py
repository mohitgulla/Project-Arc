"""E33.8 (D215): the tracked chart indicators. Synthetic data only; no 2010-2019 result is read."""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import yaml
from pydantic import ValidationError

from arc.costs import load_cost_model
from arc.research import indicators as ind
from arc.research.data import VALIDATION_INPUTS, StudyRefusedError
from arc.research.report import _window
from arc.research.simulate import spec_hash
from arc.research.trials import TrialLog
from arc.utils.calendar import sessions_between
from scripts import index_bars_2009 as bars_script
from scripts.index_study_reprice import main as reprice_main
from tests.research_log import NOW, commit, log_lines, trial_log, write_spec
from tests.test_index_entry import _rules
from tests.test_index_inputs_2009 import ENTRY, _full, _history, _yahoo
from tests.test_index_study import _spec

REPO = Path(__file__).resolve().parent.parent
SPEC = REPO / ind.SPEC
FOUR = [
    "spy_vs_sma200_pct > 0",
    "vix_term_slope_pct > 0",
    "iv_minus_rv_pts > 0",
    "sessions_to_fomc > 2",
    "sessions_to_cpi > 2",
]


def _doc(**change: Any) -> dict[str, Any]:
    return {**copy.deepcopy(yaml.safe_load(SPEC.read_text())), **change}


def _bars(close: list[float], *, spread: float = 1.0, volume: float = 1e6) -> pd.DataFrame:
    days = sessions_between(dt.date(2013, 1, 2), dt.date(2013, 12, 31))[: len(close)]
    c = np.array(close, dtype=float)
    cols = {"open": c, "high": c + spread, "low": c - spread, "close": c, "volume": volume}
    return pd.DataFrame(cols, index=days)


# --- the committed spec ----------------------------------------------------------


def test_the_spec_has_the_eleven_versions_and_the_frozen_trade() -> None:
    spec = ind.read_spec(SPEC)
    assert spec.name == SPEC.stem
    assert list(spec.versions) == [
        "adx",
        "shelf",
        "mfi",
        "ema",
        "four_and_adx",
        "score_3of4",
        "score_4of5",
        "score_5of8",
        "score_6of8",
        "relaxed_four",
        "relaxed_four_adx30",
    ]
    assert spec.sealed_read.descriptive
    trade = ind.trade_spec(spec, spec.validation, REPO)
    assert [c.strategy for c in trade.cells()] == ["bull_put_d16_w1.2pct_dte30_daybefore"]
    assert trade.quotes is not None
    assert (trade.quotes.provider, trade.quotes.spread_times) == ("lambdaclass", 1.5)


def test_every_row_counts_once_and_the_baselines_are_the_logged_ones() -> None:
    spec, logged = ind.read_spec(SPEC), TrialLog(REPO).read().cells
    for window, years in ((spec.dev, "dev"), (spec.validation, "validation")):
        trade = ind.trade_spec(spec, window, REPO)
        rows = ind.cells(spec, trade, window, *_window(trade, years))  # type: ignore[arg-type]
        assert len({v for _, v in rows}) == len({c for c, _ in rows}) == len(rows) == 26
        assert {v for _, v in rows[:2]} <= {c.version for c in logged}, years
    # The dev part repeats published rows, so each version must be in the log by name.
    dev = [c for c, _ in ind.cells(spec, trade, spec.dev, *_window(trade, "dev"))]
    assert len(dev) == 26


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"signals": {"adx": "rsi14 < 25"}}, "inputs are"),
        ({"signals": {"adx": "adx14 < 25"}}, "unknown signals"),
        ({"baseline": {"at_least": 2, "of": ["adx"]}}, "different signals"),
        ({"versions": {"all_four": {"at_least": 1, "of": ["adx"]}}}, "baselines"),
    ],
)
def test_a_spec_that_cannot_be_read_is_refused(change: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        ind.IndicatorSpec.model_validate(_doc(**change))


def test_the_read_must_be_descriptive_and_the_trade_unchanged() -> None:
    doc = _doc()
    doc["sealed_read"]["descriptive"] = False
    with pytest.raises(ValidationError, match="descriptive"):
        ind.IndicatorSpec.model_validate(doc)
    doc = _doc()
    doc["validation"]["study_hash"] = "0" * 64
    spec = ind.IndicatorSpec.model_validate(doc)
    with pytest.raises(StudyRefusedError, match="not the one this study names"):
        ind.trade_spec(spec, spec.validation, REPO)


# --- indicators --------------------------------------------------------------------


def test_a_straight_climb_is_a_full_trend() -> None:
    got = ind.chart(_bars([100.0 + i for i in range(60)])).iloc[-1]
    assert got["adx14"] == pytest.approx(100.0)
    assert got["mfi14"] == pytest.approx(100.0)
    assert got["atr14"] == pytest.approx(2.0)  # high to low; the gap to the last close is 2 too
    assert got["ema8_less_ema21"] > 0


def test_mfi_weighs_up_days_against_down_days_by_dollar_volume() -> None:
    close = [100.0 + (i % 2) for i in range(40)]
    got = ind.chart(_bars(close))["mfi14"].iloc[-1]  # seven days at 101 up, seven at 100 down
    assert got == pytest.approx(100 * 101 / 201)


def test_wilder_starts_with_a_plain_mean() -> None:
    got = ind._wilder(np.array([1.0, 2.0, 3.0, 7.0]), n=3)
    assert np.isnan(got[:2]).all()
    assert got[2:].tolist() == pytest.approx([2.0, (2.0 * 2 + 7.0) / 3])


def test_no_indicator_sees_a_later_bar() -> None:
    walk = 100 + np.random.default_rng(3).standard_normal(120).cumsum()
    bars = _bars(list(walk))
    whole, cut = ind.chart(bars), ind.chart(bars.iloc[:90])
    pd.testing.assert_frame_equal(whole.iloc[:90], cut)
    day = bars.index[89]
    assert ind.shelf(whole, day, walk[89] - 5) == ind.shelf(cut, day, walk[89] - 5)


def test_a_shelf_must_lie_between_the_strike_and_the_close() -> None:
    charted = ind.chart(_bars([100.0] * 50 + [110.0] * 20, spread=0.5))
    day = charted.index[-1]
    assert ind.shelf(charted, day, 95.0) == 1.0  # the volume near 100 is above the strike
    assert ind.shelf(charted, day, 105.0) in (0.0, 1.0)
    assert ind.shelf(charted, day, 111.0) == 0.0  # nothing fits above the close
    assert np.isnan(ind.shelf(charted, charted.index[40], 95.0))  # fewer than 60 bars


# --- books and conditions ------------------------------------------------------------


def _inputs(**change: float) -> pd.DataFrame:
    good = dict.fromkeys(ind.INPUTS, 1.0) | {"sessions_to_event": 5.0, "adx14": 20.0, "mfi14": 60.0}
    return pd.DataFrame([{**good, **change, "rule_fired": True}], index=[ENTRY])


def test_versions_count_their_signals_and_a_missing_input_never_fires() -> None:
    spec = ind.read_spec(SPEC)
    assert ind.fires(spec, _inputs()).iloc[0].all()
    off = ind.fires(spec, _inputs(adx14=np.nan, shelf=np.nan, mfi14=np.nan)).iloc[0]
    assert not off[
        ["adx", "shelf", "mfi", "four_and_adx", "score_6of8", "relaxed_four_adx30"]
    ].any()
    assert off[["no_rules", "all_four", "ema", "score_5of8", "score_4of5", "relaxed_four"]].all()
    assert ind.fires(spec, _inputs(adx14=27.0)).iloc[0][["adx", "relaxed_four_adx30"]].tolist() == [
        False,
        True,
    ]


def test_a_baseline_that_differs_from_the_rule_evaluator_stops_the_study() -> None:
    with pytest.raises(ValueError, match="differ on 1 days"):
        ind.fires(ind.read_spec(SPEC), _inputs(iv_minus_rv_pts=-1.0))


def test_beating_the_baseline_takes_all_three_at_both_costs() -> None:
    base = {"n": 9, "added": 0, "adj": [1.0, 0.0], "usd_a_year": [50.0, 40.0]}
    good = {"n": 12, "added": 3, "adj": [2.0, 1.0], "usd_a_year": [60.0, 50.0]}
    good["added_adj"] = [3.0, 0.5]
    assert ind.beats(good, base)
    for change in (
        {"adj": [2.0, 0.0]},
        {"usd_a_year": [50.0, 50.0]},
        {"added_adj": [3.0, 0.0]},
        {"added": 0},
    ):
        assert not ind.beats({**good, **change}, base)
    assert not ind.beats(good, {**base, "n": 0})


# --- the bars ---------------------------------------------------------------------------


def _answer(days: list[dt.date]) -> bytes:
    doc = json.loads(_yahoo(days, []))
    quote = doc["chart"]["result"][0]["indicators"]["quote"][0]
    flat = {"open": 93.0, "high": 93.5, "low": 92.5, "volume": 1000}
    quote |= {k: [v] * len(days) for k, v in flat.items()}
    return json.dumps(doc).encode()


def test_bars_are_stored_only_when_complete_and_equal_to_the_closes() -> None:
    days, _ = _full()
    got = bars_script.parse_bars(_answer(days))
    assert got["date"].iloc[-1] == dt.date(2023, 12, 29)
    closes = got.set_index("date")["close"]
    assert closes.iloc[0] == 92.96
    assert bars_script.problems(got, closes) == ""
    assert "every session" in bars_script.problems(got.drop(index=5), closes)
    assert "closes differ" in bars_script.problems(got, closes + 0.01)
    assert "1 bars contradict" in bars_script.problems(
        got.assign(high=got["high"].where(got.index != 7, 90.0)), closes
    )


# --- a whole run --------------------------------------------------------------------------


@pytest.fixture
def study(tmp_path: Path) -> tuple[TrialLog, Path, Path]:
    """A repository with a one-trade 2013 study, its data, and the indicator spec for it."""
    data = _history(tmp_path / "d")
    folder = data / VALIDATION_INPUTS
    days = sessions_between(dt.date(2009, 12, 1), dt.date(2019, 12, 31))
    pd.DataFrame({"date": days, "rate": 0.01}).to_parquet(folder / "rates" / "treasury_3m.parquet")
    closes = pd.read_parquet(folder / "underlying_daily" / "SPY.parquet")
    bars = closes[["date", "close"]].assign(volume=1e6)
    bars = bars.assign(open=bars["close"], high=bars["close"] + 1, low=bars["close"] - 1)
    (folder / "underlying_ohlc").mkdir()
    bars.to_parquet(folder / ind.BARS_FILE)

    log = trial_log(tmp_path / "repo")
    trade = _spec(
        name="trade",
        dev_start=dt.date(2020, 1, 1),
        entry_rules=_rules(all_four={"all": FOUR}),
        quotes={"provider": "file", "spread_times": 1.0},
        widths=[],
        width_shares=[0.05],
        max_leg_spread_pct=0.9,
    )
    write_spec(log.root, trade)
    window = {"study": "trade", "study_hash": spec_hash(trade), "read_at": "close"}
    window |= {"full_loss": 0.5, "full_loss_cost": "high"}
    doc = _doc(name="look", resamples=20000, validation=window)
    path = log.root / "config" / "indicator_studies" / "look.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(doc))
    return log, path, data


def _run(study: tuple[TrialLog, Path, Path], out: Path, years: Any = "validation") -> Path:
    log, path, data = study
    return ind.run_study(path, data, out, years=years, cost=load_cost_model(), now=NOW, trials=log)


def test_a_run_is_logged_first_and_reports_every_version(
    study: tuple[TrialLog, Path, Path], tmp_path: Path
) -> None:
    log, _, data = study
    commit(log.root, merged=False)
    with pytest.raises(StudyRefusedError, match="not on origin/main"):
        _run(study, tmp_path / "o")
    assert log_lines(log.root) == []

    commit(log.root)
    out = _run(study, tmp_path / "o")
    lines = log_lines(log.root)
    assert [x["kind"] for x in lines] == ["cell"] * 26 + ["result"]
    assert all(x["descriptive"] and x["corrected_for"] == 26 for x in lines[:-1])
    assert log.read().validation_strategies() == {}  # takes none of the three reads
    meta = json.loads((out / "summary.json").read_text())
    weekly = meta["tables"]["weekly"]
    assert weekly["no_rules"]["n"] == 1
    # CPI was due two sessions later, so the four rules skip and the looser events rule does not.
    assert weekly["all_four"]["n"] == 0
    assert not any(r["beats"] for r in weekly.values())
    report = (out / "report.md").read_text()
    assert all(report.count(f"| {v} |") == 2 for v in weekly)
    assert reprice_main([str(out), "--data-dir", str(data)]) == 0

    # The same spec again: same result, nothing new in the log.
    commit(log.root)
    ind.run_study(
        study[1],
        data,
        tmp_path / "again",
        years="validation",
        cost=load_cost_model(),
        now=NOW + dt.timedelta(days=1),
        trials=log,
    )
    assert log_lines(log.root) == lines


def test_missing_bars_stop_the_run_before_it_is_counted(
    study: tuple[TrialLog, Path, Path], tmp_path: Path
) -> None:
    log, _, data = study
    commit(log.root)
    (data / VALIDATION_INPUTS / ind.BARS_FILE).unlink()
    with pytest.raises(FileNotFoundError, match="index_bars_2009"):
        _run(study, tmp_path / "o")
    assert log_lines(log.root) == []


def test_inputs_counts_trades_without_logging_or_pricing(
    study: tuple[TrialLog, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    log, path, data = study
    monkeypatch.setattr(ind, "simulate", lambda *_a, **_k: pytest.fail("priced a trade"))
    got = ind.entry_counts(ind.read_spec(path), data, log.root)
    assert got.loc["no_rules"].tolist() == [1, 1]
    assert got.loc["all_four"].tolist() == [0, 0]
    assert log_lines(log.root) == []


def test_a_dev_run_refuses_versions_nobody_published(
    study: tuple[TrialLog, Path, Path], tmp_path: Path
) -> None:
    log, path, _ = study
    doc = yaml.safe_load(path.read_text())
    doc["dev"] = {**doc["validation"], "counted": 26}
    path.write_text(yaml.safe_dump(doc))
    commit(log.root)
    with pytest.raises(StudyRefusedError, match="not in the trial log"):
        _run(study, tmp_path / "o", years="dev")
