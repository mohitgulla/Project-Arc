"""Test modules of the paused stock loop (E32.2).

E32.2 set ``enabled: false`` on the jobs the SPY rebuild does not need. These modules test
those jobs, or a full day of them, through the shipped ``config/routines.yaml``. Until E37
deletes the code they run on a copy of that file with the E32.2 pauses lifted
(``tests/conftest.py``). Every other module, and ``tests/test_e322_paused_jobs.py``, reads
the shipped file.
"""

from __future__ import annotations

import pathlib
import re
import tempfile
from typing import TYPE_CHECKING

from arc.routines.config import REPO_ROOT, load_routines

if TYPE_CHECKING:
    from pathlib import Path

    from arc.routines.config import RoutinesConfig

OLD_LOOP_MODULES = frozenset(
    {
        "test_betas",
        "test_categories_v3",
        "test_control",
        "test_earnings_check",
        "test_experiment_fork_personas",
        "test_feed_alerts",
        "test_feed_filters",
        "test_iv_backfill_topup",
        "test_levels",
        "test_live_inputs",
        "test_loop_shared_steps_e1321a",
        "test_market_movers",
        "test_ml_retrain",
        "test_paused_context_jobs",
        "test_pipeline",
        "test_pullback_watch",
        "test_range_edges",
        "test_routines",
        "test_routines_e510",
        "test_routines_e53",
        "test_routines_e58",
        "test_scalp",
        "test_scout_rescreen",
        "test_source_fairness",
        "test_strategy_config",
        "test_sweep_rename",
        "test_ticker_news",
        "test_tower_arm_scope",
        "test_tower_ops",
        "test_tower_ops_bands",
        "test_tower_ops_config",
        "test_tower_universe",
        "test_universe_config_e204",
        "test_universe_momentum",
        "test_youtube_briefs",
    }
)

_PAUSE_LINE = re.compile(r"^    enabled: false  # PAUSED \(E32\.2\).*\n", re.M)


def load_unpaused() -> RoutinesConfig:
    """The same config for a module-level constant, which no fixture reaches."""
    with tempfile.TemporaryDirectory() as folder:
        return load_routines(write_unpaused(pathlib.Path(folder)))


def write_unpaused(folder: Path) -> Path:
    """Copy ``routines.yaml`` (E32.2 pauses lifted) and ``strategy.yaml`` into *folder*."""
    text = (REPO_ROOT / "config" / "routines.yaml").read_text()
    text = _PAUSE_LINE.sub("", text).replace("edgar:    {enabled: false, ", "edgar:    {")
    (folder / "strategy.yaml").write_text((REPO_ROOT / "config" / "strategy.yaml").read_text())
    out = folder / "routines.yaml"
    out.write_text(text)
    return out
