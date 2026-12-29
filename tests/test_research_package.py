"""E33.1 (D200): the index studies run from arc.research without the old backtester."""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from arc.cli import _make_parser
from arc.research.data import HOLDOUT_START, IndexData, StudyRefusedError
from arc.research.simulate import simulate
from tests.test_index_study import COST, _spec, _write

if TYPE_CHECKING:
    from pathlib import Path


def test_research_loads_no_old_backtest_module() -> None:
    # A package's __init__ can pull modules in without import-linter seeing it.
    old = ["backtest", "ml", "experiments", "personas", "pipeline", "universe", "slack"]
    old += ["broker", "execution"]
    code = (
        "import sys, arc.research.cli\n"
        f"print([m for m in sys.modules if m.startswith('arc.') and m.split('.')[1] in {old}])"
    )
    out = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"


def test_a_2024_entry_is_refused_even_with_data_on_disk(tmp_path: Path) -> None:
    day = dt.date(2024, 1, 2)
    root = _write(tmp_path / "d", entry=day)
    assert day >= HOLDOUT_START
    with pytest.raises(StudyRefusedError, match="holdout"):
        simulate(IndexData(root), _spec(), [day], cost=COST)


def test_old_paths_are_the_same_objects() -> None:
    from arc.backtest import costs, engine, marks, sim, strategies, study, underlying
    from arc.costs import CostModel
    from arc.research import closes, data, legs, quotes

    assert costs.CostModel is CostModel
    assert underlying.UnderlyingStore is closes.UnderlyingStore
    assert engine.TradeLeg is legs.TradeLeg
    assert strategies.StrategyKind is legs.StrategyKind
    assert marks.RateCurve is data.RateCurve
    assert sim.quote_marks is quotes.quote_marks
    assert study.StudyRefusedError is StudyRefusedError


def test_backtest_index_is_an_alias_of_research_index() -> None:
    args = ["index", "--spec", "s.yaml", "--out", "o"]
    old = vars(_make_parser().parse_args(["backtest", *args]))
    new = vars(_make_parser().parse_args(["research", *args]))
    keys = ("spec", "data_dir", "out", "holdout", "validation")
    assert {k: old[k] for k in keys} == {k: new[k] for k in keys}
