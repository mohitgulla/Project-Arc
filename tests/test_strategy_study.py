"""E34.6: a strategy file runs in the study harness, and its rows name the version."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd
import pytest
import yaml

from arc.research.data import IndexData, StudyRefusedError
from arc.research.entry import decide_entries
from arc.research.report import register_index_study, run_index_study, study_cells
from arc.research.simulate import read_index_spec, spec_hash
from arc.research.strategy import ALL_RULES, stamp_trades, strategy_spec
from arc.research.trials import TrialLog
from arc.rules.evaluate import Outcome
from arc.strategies.files import STRATEGIES_DIR, StrategyFile, entry_outcome, load_strategy
from arc.strategies.stages import STAGES_FILE
from arc.utils.calendar import sessions_between, weekly_entries
from tests.research_log import commit, log_lines, trial_log
from tests.test_index_study import COST, DAY, NOW, _write

if TYPE_CHECKING:
    from arc.research.simulate import IndexSpec

REPO = Path(__file__).resolve().parent.parent
STUDIES = REPO / "config" / "index_studies"


def _strategy(name: str) -> StrategyFile:
    return load_strategy(STRATEGIES_DIR / f"{name}.v1.yaml")


def _versions(spec: IndexSpec) -> dict[str, str]:
    return dict(study_cells(spec, spec.dev_start, spec.dev_end))


# --- the study a file stands for --------------------------------------------------------------


def test_s1_is_the_trade_that_was_already_tested() -> None:
    """Same version ids as live-gaps-expiry's `daybefore` cells, so nothing new is counted."""
    tested = _versions(read_index_spec(STUDIES / "live-gaps-expiry.yaml"))
    mine = _versions(strategy_spec(_strategy("s1")))
    assert len(mine) == 2 and set(mine.values()) <= set(tested.values())
    (cell,) = [c for c, v in tested.items() if v == mine[next(c for c in mine if ALL_RULES in c)]]
    assert "daybefore" in cell and cell.endswith("all_four")
    assert set(_versions(strategy_spec(_strategy("s2"))).values()) <= set(mine.values())


def test_old_specs_keep_their_hash() -> None:
    """The new spec fields must not change what the trial log already holds."""
    logged = {c.study: c.spec_hash for c in TrialLog.default().read().cells if c.spec_hash}
    for name in ("live-gaps-expiry", "live-gaps-width", "entry-rules", "baseline"):
        if name in logged:
            assert spec_hash(read_index_spec(STUDIES / f"{name}.yaml")) == logged[name]
    assert "live-gaps-expiry" in logged


def test_every_committed_strategy_is_registered_with_its_hash() -> None:
    cells = TrialLog.default().read().cells
    for path in STRATEGIES_DIR.glob("s[1-9]*.yaml"):
        s = load_strategy(path)
        mine = [c for c in cells if c.strategy_hash == s.hash]
        assert {c.version for c in mine} == set(_versions(strategy_spec(s)).values()), s.label


def test_the_harness_refuses_a_window_it_cannot_see() -> None:
    doc = _strategy("s1").document()
    doc["entry"]["window"]["at"] = "10:00"
    with pytest.raises(StudyRefusedError, match="closing quotes"):
        strategy_spec(StrategyFile.model_validate(doc))


# --- running one ------------------------------------------------------------------------------


@pytest.fixture
def log(tmp_path: Path) -> TrialLog:
    """A repository holding this repository's strategy files, all committed."""
    got = trial_log(tmp_path / "repo")
    shutil.copytree(STRATEGIES_DIR, got.root / "config" / "strategies")
    shutil.copy(STAGES_FILE, got.root / "config")
    shutil.copy(REPO / "config" / "strategy_lane.yaml", got.root / "config")
    shutil.copy(REPO / "config" / "costs.yaml", got.root / "config")
    commit(got.root)
    return got


def _file(log: TrialLog, name: str) -> Path:
    return log.root / "config" / "strategies" / f"{name}.v1.yaml"


def _small(log: TrialLog) -> Path:
    """A version of S2 that trades on the synthetic quotes, not registered as a stage yet."""
    doc = yaml.safe_load(_file(log, "s2").read_text())
    doc["id"] = "t1"
    doc["structure"].update(short_delta=0.30, delta_tol=0.10, dte=14)
    path = _file(log, "t1")
    path.write_text(yaml.safe_dump(doc))
    commit(log.root)
    return path


def test_a_strategy_file_runs_and_stamps_its_rows(
    log: TrialLog, tmp_path: Path, one_day: None
) -> None:
    data = _write(tmp_path / "d")
    path = _small(log)
    run = run_index_study(path, data, tmp_path / "o", cost=COST, now=NOW, trials=log)
    s = load_strategy(path)
    trades = pd.read_parquet(run / "trades.parquet")
    assert list(trades["entry_date"]) == [DAY, DAY]  # one row per fill level
    assert trades[list(s.stamp)].to_dict("records") == [s.stamp, s.stamp]
    assert json.loads((run / "summary.json").read_text())["strategy"] == s.stamp
    lines = log_lines(log.root)
    assert {x["strategy_hash"] for x in lines if x["kind"] == "cell"} == {s.hash}
    (result,) = [x for x in lines if x["kind"] == "result"]
    assert set(result["assumptions"]) == {"config/costs.yaml"}  # the only listed file here


@pytest.fixture
def one_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """The synthetic quotes cover one entry day of the four years."""
    monkeypatch.setattr("arc.research.report.entry_sessions", lambda *_: [DAY])


def test_a_rerun_logs_only_a_changed_cost_file(
    log: TrialLog, tmp_path: Path, one_day: None
) -> None:
    data = _write(tmp_path / "d")
    path = _small(log)

    def results(out: str) -> int:
        run_index_study(path, data, tmp_path / out, cost=COST, now=NOW, trials=log)
        commit(log.root)
        return sum(x["kind"] == "result" for x in log_lines(log.root))

    assert results("a") == 1
    assert results("b") == 1
    costs = log.root / "config" / "costs.yaml"
    costs.write_text(yaml.safe_dump({**yaml.safe_load(costs.read_text()), "extra": 1}))
    commit(log.root)
    assert results("c") == 2  # same trades (COST is passed in), so the new file is proven


def test_a_changed_file_is_not_run_under_its_old_version(log: TrialLog, tmp_path: Path) -> None:
    path = _file(log, "s1")
    path.write_text(path.read_text().replace("short_delta: 0.16", "short_delta: 0.20"))
    commit(log.root)
    for go in (
        lambda: register_index_study(path, now=NOW, trials=log),
        lambda: run_index_study(
            path, tmp_path / "none", tmp_path / "o", cost=COST, now=NOW, trials=log
        ),
    ):
        with pytest.raises(StudyRefusedError, match="new version"):
            go()
    assert log_lines(log.root) == []


def test_register_only_counts_without_running(
    log: TrialLog, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from arc.research.cli import add_index_args, run_index

    monkeypatch.setattr("arc.research.cli.TrialLog.default", lambda: log)
    parser = argparse.ArgumentParser()
    add_index_args(parser)
    args = parser.parse_args(["--spec", str(_file(log, "s5")), "--register-only"])
    assert run_index(args) == 0 and "registered, not run" in capsys.readouterr().out
    lines = log_lines(log.root)
    assert {x["kind"] for x in lines} == {"cell"} and len(lines) == 2
    assert run_index(args) == 0 and log_lines(log.root) == lines


def test_xsp_can_be_registered_but_not_run(log: TrialLog, tmp_path: Path) -> None:
    path = _file(log, "s3")
    assert register_index_study(path, now=NOW, trials=log) == 2
    with pytest.raises(StudyRefusedError, match="no XSP option history"):
        run_index_study(path, tmp_path, tmp_path / "o", cost=COST, now=NOW, trials=log)


def test_only_the_trades_the_rules_took_are_stamped() -> None:
    days = [dt.date(2023, 3, 6), dt.date(2023, 3, 13)]
    trades = pd.DataFrame({"entry_date": days})
    outcomes = [str(Outcome.FIRE), str(Outcome.NO_FIRE)]
    s = _strategy("s1")
    got = stamp_trades(trades, pd.DataFrame({"entry_date": days, "outcome": outcomes}), s)
    assert list(got["strategy_hash"].dropna()) == [s.hash]
    assert got["strategy_version"].dtype == "Int64" and got["strategy_id"].isna().tolist() == [
        False,
        True,
    ]
    assert list(stamp_trades(trades, pd.DataFrame(), _strategy("s2"))["strategy_id"]) == ["s2"] * 2


def test_s5_enters_every_session_at_a_fifth() -> None:
    spec = strategy_spec(_strategy("s5"))
    assert (spec.entry_days, spec.weight) == ("every_session", 0.2)
    week = (dt.date(2023, 3, 6), dt.date(2023, 3, 10))
    assert len(sessions_between(*week)) * spec.weight == pytest.approx(len(weekly_entries(*week)))


# --- parity on the real inputs ----------------------------------------------------------------


@pytest.mark.skipif("ARC_RESEARCH_DATA" not in os.environ, reason="needs the local option history")
def test_s1_decides_like_all_four_on_every_2020_2023_entry_day() -> None:
    """Each S1 rule on its own, joined as the engine joins them, against the tested rule.

    Decisions only: no trade is priced.
    """
    data = IndexData(os.environ["ARC_RESEARCH_DATA"], years="dev")
    old = read_index_spec(STUDIES / "live-gaps-expiry.yaml")
    old = old.model_copy(update={"previous_close": False})
    book = _strategy("s1").entry.rules
    days = weekly_entries(old.dev_start, old.dev_end)
    want = decide_entries(data, old, days).set_index("entry_date")["outcome"]
    mine = decide_entries(data, old.model_copy(update={"entry_rules": book}), days)
    got = mine.groupby("entry_date")["outcome"].agg(
        lambda x: str(entry_outcome(Outcome(o) for o in x))
    )
    assert len(want) == len(days) > 200 and set(want) >= {"fire", "no_fire"}
    assert got.to_dict() == want.to_dict()
