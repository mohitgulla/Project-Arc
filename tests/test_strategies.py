"""E34.6: strategy files, their hash, the owner's stage file, and what refuses to run."""

from __future__ import annotations

import datetime as dt
import shutil
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from pydantic import ValidationError

from arc.cli import main
from arc.engine_store.files import init_engine_store, open_engine_store
from arc.engine_store.models import Stage
from arc.engine_store.repos import EventRepo, StrategyRepo
from arc.rules.evaluate import Outcome
from arc.strategies import files, stages
from arc.strategies.files import StrategyFile, load_strategy, parse_strategy
from arc.strategies.register import register_strategies
from arc.strategies.stages import MAX_OPEN, StrategyRefusedError, check_hash, load_registry
from arc.utils.calendar import ET
from tests.test_engine_store import _audit

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator
    from pathlib import Path

NOW = dt.datetime(2026, 12, 28, 18, 0, tzinfo=ET)
S1 = files.STRATEGIES_DIR / "s1.v1.yaml"
LOCKED = "live orders start on 2027-01-04"


def _doc(name: str = "s1") -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load((files.STRATEGIES_DIR / f"{name}.v1.yaml").read_text())
    return doc


def _set(doc: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    node = doc
    *parents, last = path.split(".")
    for key in parents:
        node = node[key]
    node[last] = value
    return doc


# --- the committed files ----------------------------------------------------------------------


def test_every_committed_version_runs_and_starts_in_shadow() -> None:
    got = load_registry()
    assert got.refused == {}
    assert sorted(got.ready) == ["s1.v1", "s2.v1", "s3.v1", "s4.v1", "s5.v1"]
    assert {line.stage for _, line in got.ready.values()} == {Stage.SHADOW}
    on_disk = {p.stem for p in files.STRATEGIES_DIR.glob("*.yaml")}
    assert on_disk - set(got.ready) == {"s0.v1"}
    assert files.load_benchmark(files.STRATEGIES_DIR / "s0.v1.yaml").hold == ("SPY", "TBILL")


def test_s2_to_s5_differ_from_s1_only_where_the_plan_says() -> None:
    def trade(name: str) -> dict[str, Any]:
        doc = load_strategy(files.STRATEGIES_DIR / f"{name}.v1.yaml").document()
        return {k: v for k, v in doc.items() if k not in ("id", "description")}

    s1 = trade("s1")
    rules = s1["entry"]["rules"]["rules"]
    assert list(rules) == ["uptrend", "contango", "iv_over_rv", "no_event"]
    assert trade("s2") == _set(trade("s1"), "entry.rules.rules", {})
    assert trade("s3") == {**s1, "underlying": "XSP", "exit": {"close_by": "cash_settlement"}}
    two = {k: rules[k] for k in ("uptrend", "iv_over_rv")}
    assert trade("s4") == _set(trade("s1"), "entry.rules.rules", two)
    assert trade("s5") == {**_set(trade("s1"), "entry.window.days", "every_session"), "weight": 0.2}


# --- the hash ---------------------------------------------------------------------------------


def _reversed(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _reversed(node[k]) for k in reversed(node)}
    return node


def test_comments_key_order_and_number_style_do_not_change_the_hash() -> None:
    want = load_strategy(S1).hash
    text = S1.read_text()
    assert parse_strategy("# another comment\n" + text, S1.name).hash == want
    bare = yaml.safe_dump(_reversed(_doc()), sort_keys=False)
    assert "#" not in bare and parse_strategy(bare, S1.name).hash == want
    assert "width_usd: 5\n" in text
    assert parse_strategy(text.replace("width_usd: 5\n", "width_usd: 5.0\n"), S1.name).hash == want


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("description", "x"),
        ("underlying", "QQQ"),
        ("structure.short_delta", 0.17),
        ("structure.width_usd", 6),
        ("structure.dte", 31),
        ("structure.delta_tol", 0.06),
        ("structure.dte_tol", 8),
        ("structure.max_leg_spread_pct", 0.3),
        ("structure.max_loss_usd", 400),
        ("entry.window.days", "every_session"),
        ("entry.window.at", "15:50"),
        ("entry.rules.freshness.minute_1", "180s"),
        ("entry.rules.rules.uptrend.when", "spy_vs_sma200_pct > 1"),
        ("costs.fill", 0.3),
        ("costs.stress", 0.6),
        ("weight", 0.5),
    ],
)
def test_every_value_changes_the_hash(path: str, value: Any) -> None:
    changed = StrategyFile.model_validate(_set(_doc(), path, value))
    assert changed.hash != load_strategy(S1).hash


def test_the_stored_document_loads_back_to_the_same_hash() -> None:
    for path in files.STRATEGIES_DIR.glob("s[1-9]*.yaml"):
        s = load_strategy(path)
        assert StrategyFile.model_validate(s.document()).hash == s.hash


# --- what fails to load -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "value", "why"),
    [
        ("exit.close_by", "cash_settlement", "SPY delivers shares"),
        ("stage", "live", "Extra inputs"),
        ("structure.dte", None, "valid integer"),
        ("entry.window.at", 945, "in quotes"),  # what YAML makes of an unquoted 15:45
        ("entry.window.at", "16:00", "outside the session"),
        ("entry.rules.rules.uptrend.side", "exit", "entry rule"),
        ("entry.rules.rules.uptrend.cooldown", "5m", "not a cooldown"),
        ("costs.stress", 0.25, "worse than"),
    ],
)
def test_a_bad_file_is_refused(path: str, value: Any, why: str) -> None:
    with pytest.raises(ValidationError, match=why):
        StrategyFile.model_validate(_set(_doc(), path, value))


@pytest.mark.parametrize("underlying", ["SPY", "QQQ", "IWM"])
def test_only_cash_settled_products_may_be_held_to_settlement(underlying: str) -> None:
    doc = _set(_doc("s3"), "underlying", underlying)
    with pytest.raises(ValidationError, match="delivers shares"):
        StrategyFile.model_validate(doc)
    assert load_strategy(files.STRATEGIES_DIR / "s3.v1.yaml").underlying == "XSP"


def test_no_field_has_a_silent_default() -> None:
    doc = _doc()
    for key in list(doc):
        with pytest.raises(ValidationError):
            StrategyFile.model_validate({k: v for k, v in doc.items() if k != key})
    for part in ("structure", "costs"):
        for key in doc[part]:
            short = {**doc, part: {k: v for k, v in doc[part].items() if k != key}}
            with pytest.raises(ValidationError):
                StrategyFile.model_validate(short)


def test_the_file_name_must_match_the_version() -> None:
    with pytest.raises(ValueError, match=r"name it s1\.v1\.yaml"):
        parse_strategy(S1.read_text(), "s1.v2.yaml")


# --- entry window and rules -------------------------------------------------------------------


def test_the_entry_window_follows_the_calendar() -> None:
    weekly = load_strategy(S1).entry.window
    assert weekly.on(dt.date(2026, 12, 28)) == dt.datetime(2026, 12, 28, 15, 45, tzinfo=ET)
    assert weekly.on(dt.date(2026, 12, 29)) is None
    assert weekly.on(dt.date(2026, 9, 7)) is None  # Labor Day
    assert weekly.on(dt.date(2026, 9, 8)) == dt.datetime(2026, 9, 8, 15, 45, tzinfo=ET)
    daily = load_strategy(files.STRATEGIES_DIR / "s5.v1.yaml").entry.window
    assert daily.on(dt.date(2026, 12, 29)) is not None
    assert daily.on(dt.date(2026, 11, 27)) == dt.datetime(2026, 11, 27, 12, 45, tzinfo=ET)


@pytest.mark.parametrize(
    ("outcomes", "want"),
    [
        ([], Outcome.FIRE),
        ([Outcome.FIRE, Outcome.FIRE], Outcome.FIRE),
        ([Outcome.FIRE, Outcome.UNKNOWN], Outcome.UNKNOWN),
        ([Outcome.UNKNOWN, Outcome.NO_FIRE], Outcome.NO_FIRE),
    ],
)
def test_every_rule_must_fire(outcomes: list[Outcome], want: Outcome) -> None:
    assert files.entry_outcome(outcomes) is want


# --- the stage file ---------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A copy of config/strategies and config/strategy_stages.yaml."""
    shutil.copytree(files.STRATEGIES_DIR, tmp_path / "strategies")
    shutil.copy(stages.STAGES_FILE, tmp_path / "strategy_stages.yaml")
    return tmp_path


def _registry(tree: Path) -> stages.Registry:
    return load_registry(tree / "strategies", tree / "strategy_stages.yaml")


def _stage(tree: Path, label: str, **change: Any) -> None:
    path = tree / "strategy_stages.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["strategies"][label].update(change)
    path.write_text(yaml.safe_dump(doc))


OK = {"by": "owner in the card thread", "at": "2027-01-02T10:00:00-05:00"}
PAPER: dict[str, Any] = {
    "stage": "paper",
    "account": "alpaca-paper",
    "limits": {"account_usd": 5000, "max_loss_per_trade_usd": 500, "max_open": 2},
    "approval": OK,
}
LIVE = {
    **PAPER,
    "stage": "live",
    "account": "robinhood",
    "limits": {**PAPER["limits"], "max_open": 1},
}


def test_a_changed_file_does_not_run_and_the_others_do(tree: Path) -> None:
    path = tree / "strategies" / "s1.v1.yaml"
    path.write_text(path.read_text().replace("short_delta: 0.16", "short_delta: 0.20"))
    got = _registry(tree)
    assert sorted(got.ready) == ["s2.v1", "s3.v1", "s4.v1", "s5.v1"]
    assert "needs a new version" in got.refused["s1.v1"]
    with pytest.raises(StrategyRefusedError, match="new version"):
        check_hash(load_strategy(path), stages.load_stages())


def test_a_missing_or_broken_file_refuses_only_that_version(tree: Path) -> None:
    (tree / "strategies" / "s1.v1.yaml").unlink()
    (tree / "strategies" / "s2.v1.yaml").write_text("id: [")
    got = _registry(tree)
    assert sorted(got.refused) == ["s1.v1", "s2.v1"]
    assert sorted(got.ready) == ["s3.v1", "s4.v1", "s5.v1"]


def test_a_promotion_does_not_change_the_hash(tree: Path) -> None:
    before = _registry(tree).ready["s2.v1"][0].hash
    _stage(tree, "s2.v1", **PAPER)
    strategy, line = _registry(tree).ready["s2.v1"]
    assert (strategy.hash, line.stage) == (before, Stage.PAPER)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({**PAPER, "approval": None}, "owner's approval"),
        ({**PAPER, "account": "robinhood"}, "uses account"),
        ({"stage": "retired"}, "stage"),
        ({"hash": "abc"}, "hash"),
        ({"note": "x"}, "Extra inputs"),
        ({"limits": {**PAPER["limits"], "max_loss_per_trade_usd": 501}}, "less than or equal"),
    ],
)
def test_a_bad_stage_file_does_not_load(tree: Path, change: dict[str, Any], why: str) -> None:
    _stage(tree, "s1.v1", **change)
    with pytest.raises(ValidationError, match=why):
        _registry(tree)


def test_one_strategy_at_a_time_on_paper(tree: Path) -> None:
    _stage(tree, "s1.v1", **PAPER)
    _stage(tree, "s2.v1", **PAPER)
    with pytest.raises(ValidationError, match="one strategy at a time"):
        _registry(tree)


def test_a_part_size_strategy_never_leaves_shadow(tree: Path) -> None:
    _stage(tree, "s5.v1", **PAPER)
    assert "only in shadow" in _registry(tree).refused["s5.v1"]


def test_open_limits_count_full_size_spreads(tree: Path) -> None:
    assert MAX_OPEN[Stage.LIVE] == 1  # D205: 2 is a later owner change
    _stage(tree, "s1.v1", **{**PAPER, "limits": {**PAPER["limits"], "max_open": 3}})
    _stage(tree, "s5.v1", limits={**PAPER["limits"], "max_open": 21})
    got = _registry(tree)
    assert "above 2 full-size" in got.refused["s1.v1"]
    assert "above 4 full-size" in got.refused["s5.v1"]


def test_live_holds_one_spread_and_the_basis_is_at_most_5000(tree: Path) -> None:
    _stage(tree, "s1.v1", **{**LIVE, "limits": {**LIVE["limits"], "max_open": 2}})
    assert "above 1 full-size" in _registry(tree).refused["s1.v1"]
    _stage(tree, "s1.v1", **{**PAPER, "limits": {**PAPER["limits"], "account_usd": 5001}})
    with pytest.raises(ValidationError, match="account_usd"):
        _registry(tree)


# --- the engine's store -----------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    audit = _audit(tmp_path / "arc.db")
    db = tmp_path / "engine-paper.db"
    init_engine_store("paper", now=NOW, db=db, audit_db=audit)
    c = open_engine_store("paper", db=db, audit_db=audit)
    yield c
    c.close()


def test_versions_are_stored_once_with_their_hash(conn: sqlite3.Connection, tree: Path) -> None:
    for _ in range(2):  # every engine start does this
        got = register_strategies(conn, _registry(tree), now=NOW, live_block=LOCKED)
        assert len(got.ready) == 5 and got.refused == {}
    row = StrategyRepo(conn).get("s1", 1)
    assert row is not None and row.stage is Stage.SHADOW
    assert row.strategy_hash == load_strategy(S1).hash
    assert StrategyFile.model_validate(row.spec).hash == row.strategy_hash


def test_the_store_refuses_a_changed_file_even_with_an_edited_stage_line(
    conn: sqlite3.Connection, tree: Path
) -> None:
    register_strategies(conn, _registry(tree), now=NOW, live_block=LOCKED)
    path = tree / "strategies" / "s1.v1.yaml"
    path.write_text(path.read_text().replace("dte: 30 ", "dte: 45 "))
    _stage(tree, "s1.v1", hash=load_strategy(path).hash)
    assert "s1.v1" in _registry(tree).ready
    got = register_strategies(conn, _registry(tree), now=NOW, live_block=LOCKED)
    assert "new version" in got.refused["s1.v1"] and len(got.ready) == 4


def test_stage_changes_are_stored_with_who_approved(conn: sqlite3.Connection, tree: Path) -> None:
    register_strategies(conn, _registry(tree), now=NOW, live_block=LOCKED)
    _stage(tree, "s2.v1", **PAPER)
    register_strategies(conn, _registry(tree), now=NOW, live_block=LOCKED)
    row = StrategyRepo(conn).get("s2", 1)
    assert row is not None and (row.stage, row.approved_by) == (Stage.PAPER, OK["by"])
    shutil.copy(stages.STAGES_FILE, tree / "strategy_stages.yaml")
    register_strategies(conn, _registry(tree), now=NOW, live_block=LOCKED)
    row = StrategyRepo(conn).get("s2", 1)
    assert row is not None and row.stage is Stage.SHADOW
    note = EventRepo(conn).last("strategy.stage")
    assert note is not None and (note.data["from"], note.data["to"]) == ("paper", "shadow")


def test_live_is_refused_while_the_lock_or_the_switch_is_off(
    conn: sqlite3.Connection, tree: Path
) -> None:
    _stage(tree, "s1.v1", **LIVE)
    got = register_strategies(conn, _registry(tree), now=NOW, live_block=LOCKED)
    assert LOCKED in got.refused["s1.v1"] and "s1.v1" not in got.ready
    assert StrategyRepo(conn).get("s1", 1) is None


# --- arc engine strategies --------------------------------------------------------------------


def test_cli_lists_hash_and_stage(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["engine", "strategies"]) == 0
    out = capsys.readouterr().out
    assert f"s1.v1  {load_strategy(S1).hash}  shadow" in out and "s0" not in out


def test_cli_says_what_will_not_run(
    tree: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = S1.read_text()
    (tree / "strategies" / "s1.v1.yaml").write_text(text.replace("dte: 30 ", "dte: 45 "))
    new = text.replace("version: 1\n", "version: 2\n")
    (tree / "strategies" / "s1.v2.yaml").write_text(new)
    (tree / "strategies" / "s4.v1.yaml").unlink()
    monkeypatch.setattr(files, "STRATEGIES_DIR", tree / "strategies")
    monkeypatch.setattr(stages, "load_registry", lambda: _registry(tree))
    assert main(["engine", "strategies"]) == 1
    out = capsys.readouterr().out
    assert "s1.v1" in out and "a changed strategy needs a new version" in out
    assert "no line in config/strategy_stages.yaml" in out and "s4.v1  no file" in out
