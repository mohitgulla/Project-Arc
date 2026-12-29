"""E33.2: the trial log, study registration and the limits on sealed years. Synthetic data only."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
from pydantic import ValidationError

from arc.research.cli import main
from arc.research.data import (
    VALIDATION_INPUTS,
    IndexData,
    StudyRefusedError,
    check_entry_window,
)
from arc.research.report import expected_best, n_cells, result_hash, study_cells
from arc.research.simulate import read_index_spec, spec_hash
from arc.research.trials import LOG_FILE, TrialLog
from tests.research_log import commit, git, log_lines, run_study, trial_log, write_spec
from tests.test_index_study import COST, DAY, NOW, _edit_quotes, _spec, _write

if TYPE_CHECKING:
    from arc.research.simulate import IndexSpec

REPO = Path(__file__).resolve().parent.parent
SPECS = REPO / "config" / "index_studies"
APPROVED = "owner, 2027-01-10, card E33.7"
#: study -> versions counted after it, as published (indicators: plan v3).
PUBLISHED = {
    "pilot": 84,
    "harness-check": 192,
    "baseline": 252,
    "entry-rules": 272,
    "entry-robustness": 281,
    "exit-rules": 293,
    "two-way-detail": 328,
    "indicators": 350,
}


def _dev(**kw: object) -> IndexSpec:
    return _spec(**{"dev_start": DAY, "dev_end": DAY, **kw})


def _sealed(strategy: str, years: str = "validation", **kw: object) -> dict[str, object]:
    return {"years": years, "strategy": strategy, "approval": APPROVED, **kw}


def _register(log: TrialLog, spec: IndexSpec, **kw: Any) -> int:
    """Register without simulating: no outcome is computed for sealed years."""
    path = write_spec(log.root, spec)
    commit(log.root)
    years = kw.pop("years", "validation")
    start, end = {
        "dev": (spec.dev_start, spec.dev_end),
        "validation": (dt.date(2010, 1, 1), dt.date(2019, 12, 31)),
        "holdout": (dt.date(2024, 1, 1), dt.date(2024, 6, 28)),
    }[years]
    args = {
        "study": spec.name,
        "spec_file": path,
        "spec_hash": spec_hash(spec),
        "cells": study_cells(spec, start, end),
        "years": years,
        "start": start,
        "end": end,
        "now": NOW,
        "read": "returns",
        "result_file": "r/summary.json",
        "sealed": spec.sealed_read,
    }
    return log.register(**{**args, **kw})


# --- the seeded log ----------------------------------------------------------


def test_the_seeded_log_reproduces_every_published_count() -> None:
    trials = TrialLog(REPO).read()
    studies = [c.study for c in trials.cells]
    for study, total in PUBLISHED.items():
        last = len(studies) - studies[::-1].index(study)
        assert trials.count(trials.cells[:last]) == total, study
        assert trials.cells[last - 1].corrected_for == total, study
        assert trials.cells[last - 1].data_years == "dev"


def test_the_seeded_cells_are_the_cells_of_the_committed_specs() -> None:
    trials = TrialLog(REPO).read()
    for name in ("baseline", "entry-rules", "exit-rules", "two-way-bear", "two-way-pullback"):
        spec = read_index_spec(SPECS / f"{name}.yaml")
        logged = trials.study(spec_hash(spec), "dev")
        cells = study_cells(spec, spec.dev_start, spec.dev_end)
        assert [(c.cell, c.version) for c in logged] == cells
        assert len(cells) == n_cells(spec)
        # The correction each report was published with.
        assert {c.corrected_for for c in logged} == {n_cells(spec) + spec.prior_cells}
        assert trials.result(spec_hash(spec), "dev") is not None


# --- what counts as one version ----------------------------------------------


def test_a_version_is_the_trade_not_its_name_or_statistics() -> None:
    def versions(**kw: object) -> set[str]:
        return {v for _, v in study_cells(_spec(**kw), DAY, DAY)}

    one = versions()
    assert versions(name="other", question="again", seed=1, resamples=5000, min_trades=9) == one
    for change in ({"widths": [4]}, {"max_loss_cap": 300}, {"dte_tol": 5}, {"fills": [0.5]}):
        assert not versions(**change) & one
    assert {v for _, v in study_cells(_spec(), DAY, DAY + dt.timedelta(days=7))} != one


def test_expected_best_under_no_edge() -> None:
    assert expected_best(1) == 0
    draws = np.random.default_rng(1).standard_normal((20_000, 350)).max(axis=1).mean()
    assert expected_best(350) == pytest.approx(draws, abs=0.03)


# --- registration ------------------------------------------------------------


def test_an_uncommitted_spec_is_refused_and_leaves_no_trace(tmp_path: Path) -> None:
    from arc.research.report import run_index_study

    data, log = _write(tmp_path / "d"), trial_log(tmp_path / "repo")
    path = write_spec(log.root, _dev())
    args = {"cost": COST, "now": NOW, "trials": log}
    with pytest.raises(StudyRefusedError, match="not committed"):
        run_index_study(path, data, tmp_path / "o", **args)
    commit(log.root)
    path.write_text(path.read_text() + "\n")
    with pytest.raises(StudyRefusedError, match="not committed"):
        run_index_study(path, data, tmp_path / "o", **args)
    assert log_lines(log.root) == []
    assert not (tmp_path / "o").exists()


def test_uncommitted_code_and_a_spec_elsewhere_are_refused(tmp_path: Path) -> None:
    log = trial_log(tmp_path / "repo")
    _register(log, _dev(), years="dev")
    (log.root / "arc").mkdir()
    (log.root / "arc" / "x.py").write_text("")
    path = log.root / "config" / "index_studies" / "t.yaml"
    args = {"spec_hash": "h", "cells": [], "years": "dev", "start": DAY, "end": DAY, "now": NOW}
    args |= {"study": "t", "read": "r", "result_file": "f"}
    with pytest.raises(StudyRefusedError, match=r"commit the code.*arc/"):
        log.register(spec_file=path, **args)
    with pytest.raises(StudyRefusedError, match="outside"):
        log.register(spec_file=tmp_path / "t.yaml", **args)


def test_a_rerun_counts_once_and_keeps_its_correction(tmp_path: Path) -> None:
    data, out = _write(tmp_path / "d"), tmp_path / "o"
    first = run_study(_dev(), data, out, cost=COST)
    before = log_lines(tmp_path / "repo")
    assert [x["kind"] for x in before] == ["cell", "result"]
    run_study(_dev(name="wider", widths=[4]), data, out, cost=COST)
    later = NOW + dt.timedelta(hours=1)
    again = run_study(_dev(), data, out, cost=COST, now=later)
    lines = log_lines(tmp_path / "repo")
    assert lines[:2] == before
    assert [x["study"] for x in lines] == ["t", "t", "wider", "wider"]
    assert lines[2]["corrected_for"] == TrialLog(tmp_path / "repo").read().total == 2
    a, b = (json.loads((r / "summary.json").read_text()) for r in (first, again))
    assert (a["results"], a["corrected_ci"]) == (b["results"], b["corrected_ci"])


def test_the_same_trade_in_another_study_is_not_a_new_version(tmp_path: Path) -> None:
    log = trial_log(tmp_path)
    assert _register(log, _dev(), years="dev") == 1
    assert _register(log, _dev(name="u", widths=[5, 4]), years="dev") == 2
    assert len(log.read().cells) == 3


def test_a_changed_result_is_refused_and_not_saved(tmp_path: Path) -> None:
    data, out = _write(tmp_path / "d", marked=4), tmp_path / "o"
    run = run_study(_dev(), data, out, cost=COST)
    before = log_lines(tmp_path / "repo")
    leg = _leg(run)
    _edit_quotes(data, DAY, leg, bid=1.0, ask=1.1)
    with pytest.raises(StudyRefusedError, match=r"different result.*different inputs"):
        run_study(_dev(), data, out, cost=COST, now=NOW + dt.timedelta(hours=1))
    assert log_lines(tmp_path / "repo") == before
    assert list(out.iterdir()) == [run]


def _leg(run: Path) -> str:
    import pandas as pd

    return str(pd.read_parquet(run / "trades.parquet")["legs"].iloc[0]).split()[1][1:]


def test_the_result_hash_sees_the_trades_only(tmp_path: Path) -> None:
    import pandas as pd

    trades = pd.read_parquet(
        run_study(_dev(), _write(tmp_path / "d"), tmp_path / "o", cost=COST) / "trades.parquet"
    )
    h = result_hash(trades)
    assert result_hash(trades.iloc[::-1].assign(new_column=1)) == h
    assert result_hash(trades.assign(pnl_net=trades["pnl_net"] + 1e-9)) == h
    assert result_hash(trades.assign(pnl_net=trades["pnl_net"] + 0.01)) != h


def test_a_log_that_lost_lines_is_refused(tmp_path: Path) -> None:
    log = trial_log(tmp_path)
    _register(log, _dev(), years="dev")
    commit(log.root)
    log.path.write_text("")
    path = write_spec(log.root, _dev(name="u"))
    git(log.root, "add", str(path))
    git(log.root, "commit", "-q", "-m", "u")
    with pytest.raises(StudyRefusedError, match="lacks 1 line"):
        log.register(
            study="u",
            spec_file=path,
            spec_hash="h",
            cells=[("a", "b")],
            years="dev",
            start=DAY,
            end=DAY,
            now=NOW,
            read="r",
            result_file="f",
        )


def test_prior_cells_in_a_new_spec_is_refused(tmp_path: Path) -> None:
    with pytest.raises(StudyRefusedError, match="prior_cells is retired"):
        run_study(_dev(prior_cells=3), _write(tmp_path / "d"), tmp_path / "o", cost=COST)
    assert log_lines(tmp_path / "repo") == []


def test_too_few_resamples_for_the_count_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(StudyRefusedError, match="resamples >="):
        run_study(_dev(resamples=100), _write(tmp_path / "d"), tmp_path / "o", cost=COST)
    assert log_lines(tmp_path / "repo") == []


_APPEND = """
import datetime as dt, sys
from pathlib import Path
from arc.research.trials import TrialLog

log, me = TrialLog(Path(sys.argv[1])), sys.argv[2]
day = dt.date(2023, 3, 6)
for i in range(15):
    log.register(
        study=me, spec_file=log.root / "config/index_studies/t.yaml", spec_hash=f"{me}{i}",
        cells=[(f"c{j}", f"{me}-{i}-{j}") for j in range(20)], years="dev", start=day, end=day,
        now=dt.datetime(2026, 12, 26, tzinfo=dt.UTC), read="r", result_file="f",
    )
"""


def test_two_processes_append_at_once(tmp_path: Path) -> None:
    log = trial_log(tmp_path / "repo")
    write_spec(log.root, _dev())
    commit(log.root)
    script = tmp_path / "append.py"
    script.write_text(_APPEND)
    procs = [
        subprocess.Popen(  # noqa: S603 - fixed argv
            [sys.executable, str(script), str(log.root), me], cwd=REPO, env=_env()
        )
        for me in ("a", "b")
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    trials = log.read()
    assert (len(trials.cells), trials.total) == (600, 600)
    # Each study saw all the lines before it: its own cells complete the count.
    seen = [c.corrected_for for c in trials.cells[::20]]
    assert seen == list(range(20, 601, 20))


def _env() -> dict[str, str]:
    import os

    return {**os.environ, "PYTHONPATH": str(REPO)}


# --- sealed years --------------------------------------------------------------


def test_a_fourth_validation_strategy_is_refused(tmp_path: Path) -> None:
    log = trial_log(tmp_path)
    for i in (1, 2, 3):
        spec = _spec(name=f"s{i}", widths=[i], sealed_read=_sealed(f"s{i}.v1"))
        assert _register(log, spec) == i
    # The same spec again is a rerun, not a fourth read.
    assert _register(log, _spec(name="s3", widths=[3], sealed_read=_sealed("s3.v1"))) == 3
    with pytest.raises(StudyRefusedError, match="limit of 3 strategies"):
        _register(log, _spec(name="s4", widths=[4], sealed_read=_sealed("s4.v1")))
    # A descriptive read takes no slot, but it counts.
    look = _spec(name="look", widths=[4], sealed_read=_sealed("look", descriptive=True))
    assert _register(log, look) == 4
    assert list(log.read().validation_strategies()) == ["s1.v1", "s2.v1", "s3.v1"]


def test_one_strategy_reads_2010_2019_with_one_spec(tmp_path: Path) -> None:
    log = trial_log(tmp_path)
    _register(log, _spec(name="a", sealed_read=_sealed("s1.v1")))
    with pytest.raises(StudyRefusedError, match="already had its 2010-2019 read"):
        _register(log, _spec(name="b", widths=[4], sealed_read=_sealed("s1.v1")))
    line = log_lines(tmp_path)[0]
    assert (line["approval"], line["data_years"]) == (APPROVED, "validation")


@pytest.mark.parametrize("years", ["validation", "holdout"])
def test_a_sealed_read_without_approval_is_refused(tmp_path: Path, years: str) -> None:
    data, out = _write(tmp_path / "d"), tmp_path / "o"
    shutil.copytree(data / "rates", data / VALIDATION_INPUTS / "rates")
    end = {"holdout_end": dt.date(2024, 1, 3)}
    with pytest.raises(StudyRefusedError, match="owner's approval"):
        run_study(_spec(**end), data, out, cost=COST, years=years)
    other = "holdout" if years == "validation" else "validation"
    wrong = _spec(name="w", **end, sealed_read=_sealed("s1.v1", other))
    with pytest.raises(StudyRefusedError, match="owner's approval"):
        run_study(wrong, data, out, cost=COST, years=years)
    if years == "validation":  # approved, but nobody said which option history to read
        good = _spec(name="g", sealed_read=_sealed("s1.v1"))
        with pytest.raises(StudyRefusedError, match="name the option history"):
            run_study(good, data, out, cost=COST, years=years)
    assert log_lines(tmp_path / "repo") == []
    assert not out.exists()


def test_an_approval_names_its_source() -> None:
    for bad in ({"approval": "  ok  "}, {"approval": ""}, {"years": "dev"}):
        with pytest.raises(ValidationError):
            _spec(sealed_read={**_sealed("s1.v1"), **bad})
    with pytest.raises(ValidationError, match="descriptive"):
        _spec(sealed_read=_sealed("s1.v1", "holdout", descriptive=True))


def test_a_sealed_spec_must_be_on_main(tmp_path: Path) -> None:
    log = trial_log(tmp_path)
    spec = _spec(sealed_read=_sealed("s1.v1"))
    path = write_spec(log.root, spec)
    commit(log.root, merged=False)
    with pytest.raises(StudyRefusedError, match="not on origin/main"):
        log.register(
            study="t",
            spec_file=path,
            spec_hash="h",
            cells=[("a", "b")],
            years="validation",
            start=DAY,
            end=DAY,
            now=NOW,
            read="r",
            result_file="f",
            sealed=spec.sealed_read,
        )


def test_the_holdout_is_read_once(tmp_path: Path) -> None:
    log = trial_log(tmp_path)
    spec = _spec(name="a", sealed_read=_sealed("s1.v1", "holdout"))
    _register(log, spec, years="holdout")
    # A run that stopped before its result may finish.
    _register(log, spec, years="holdout")
    done = {"now": NOW, "inputs_sha256": "i", "result_sha256": "r", "result_file": "f"}
    log.record_result(spec_hash=spec_hash(spec), years="holdout", **done)
    other = _spec(name="b", sealed_read=_sealed("s2.v1", "holdout"))
    for again in (spec, other):
        with pytest.raises(StudyRefusedError, match="already read by 'a'"):
            _register(log, again, years="holdout")


def test_dev_data_does_not_open_earlier_quotes(tmp_path: Path) -> None:
    day = dt.date(2019, 12, 30)
    with pytest.raises(StudyRefusedError, match="locked"):
        IndexData(_write(tmp_path)).raw_day("SPY", day)
    with pytest.raises(StudyRefusedError, match="validation flag"):
        check_entry_window(day, DAY, years="dev")
    for bad in ((dt.date(2009, 12, 31), day), (day, dt.date(2020, 1, 2))):
        with pytest.raises(StudyRefusedError, match="2010-2019"):
            check_entry_window(*bad, years="validation")


# --- command line ------------------------------------------------------------


def test_trials_command_prints_the_count(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["trials"]) == 0
    out = capsys.readouterr().out
    trials = TrialLog(REPO).read()
    assert f"Versions counted: {trials.total}." in out
    assert f"2010-2019 reads used: {len(trials.validation_strategies())} of 3" in out


def test_the_log_merges_line_by_line() -> None:
    assert f"{LOG_FILE.as_posix()} merge=union" in (REPO / ".gitattributes").read_text()
