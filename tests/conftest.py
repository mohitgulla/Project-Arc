"""Suite-wide fixtures."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest import mock

import pytest
import yaml

from arc.universe.config import DEFAULT_UNIVERSE_CONFIG
from tests.ci_shard import current_shard, shard_of
from tests.hermes_env import refresh_alpaca_env
from tests.old_loop import OLD_LOOP_MODULES, write_unpaused
from tests.pre_d85_env import PRE_D85_ENV

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def pytest_configure(config: pytest.Config) -> None:
    """~/.hermes/.env wins over stale inherited ALPACA_* keys (see tests/hermes_env.py)."""
    refresh_alpaca_env()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """D134: under ``ARC_TEST_SHARD=i/n`` (CI), keep only this shard's tests."""
    shard = current_shard()
    if shard is None:
        return
    i, n = shard
    keep, drop = [], []
    for item in items:
        (keep if shard_of(item.nodeid, n) == i else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


@pytest.fixture(autouse=True)
def _hermetic_symbol_master(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> Path:
    """E5.7: never read (or write) the real ``data/symbol_master.json`` from a test.

    Points ``ARC_UNIVERSE_CONFIG_FILE`` at a copy of ``config/universe.yaml`` whose
    symbol-master cache lives in an empty temp dir, so the open universe starts with
    no master (seed list only) unless a test provides one.
    """
    root = tmp_path_factory.mktemp("universe")
    data = yaml.safe_load(DEFAULT_UNIVERSE_CONFIG.read_text())
    data.setdefault("symbol_master", {})["cache"] = str(root / "symbol_master.json")
    cfg = root / "universe.yaml"
    cfg.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("ARC_UNIVERSE_CONFIG_FILE", str(cfg))
    return cfg


# D85 (E20.1): the suite runs on the pre-D85 defaults; see tests/pre_d85_env.py.
# Session scope so module-scoped fixtures (the shared fixture-pipeline DBs) see it too;
# a test's own monkeypatch.setenv/delenv still restores to these values afterwards.
@pytest.fixture(autouse=True, scope="session")
def _pre_d85_defaults() -> Iterator[None]:
    """Pin the pre-D85 per-env switches, scorecard gate and per-underlying cap."""
    with pytest.MonkeyPatch.context() as mp:
        for var, value in PRE_D85_ENV.items():
            mp.setenv(var, value)
        yield


@pytest.fixture(autouse=True, scope="module")
def _old_loop_jobs_on(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """E32.2: the paused stock loop's own test modules run with its jobs on."""
    if request.module.__name__.rpartition(".")[2] not in OLD_LOOP_MODULES:
        yield
        return
    from arc.control import effective
    from arc.control.registry import Target
    from arc.routines import config

    path = write_unpaused(tmp_path_factory.mktemp("old_loop"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "DEFAULT_ROUTINES_PATH", path)
        mp.setitem(effective.YAML_PATHS, Target.ROUTINES, path)
        if hasattr(request.module, "DEFAULT_ROUTINES_PATH"):  # imported by value
            mp.setattr(request.module, "DEFAULT_ROUTINES_PATH", path)
        yield


@pytest.fixture(autouse=True)
def _stop_leaked_patches() -> Iterator[None]:
    """Stop every ``mock.patch(...).start()`` when its test ends.

    Helpers such as ``tests.test_scout_persona._guard`` start a patch on
    ``arc.universe.guard.measure_liquidity`` and rely on the calling module's own
    ``stopall`` fixture. A module that borrows the helper without that fixture
    (``test_carryover_d64``) leaked the fake into later tests on the same xdist
    worker, so ``test_universe`` saw every name as liquid, depending on test order.
    """
    yield
    mock.patch.stopall()
