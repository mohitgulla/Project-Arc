"""Hermes cron script: one ``arc routines tick`` of the LIVE store (E29.6b, D142).

Installed only by an owner session (``hermes/routines/install_live.sh``, docs/RUNBOOK.md §11) as
the cron job ``arc-routines-tick-live``. Everything is ``arc_routines_tick.py`` (installed
next to this file) except: ``ARC_ENV=live`` and the live store path are set after
``~/.hermes/.env`` is read, so no value there can point this tick at paper; the cron job
name and the log file are its own.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import arc_routines_tick as base

base.CRON_JOB = "arc-routines-tick-live"
base.LOG = base.REPO / "data" / "logs" / "routines-tick-live.log"
_base_env = base._env


def _env(tick_id: str) -> dict[str, str]:
    env = _base_env(tick_id)
    env["ARC_ENV"] = "live"
    # Set, not only dropped: arc reads ~/.hermes/.env itself, and an ARC_DB_PATH there
    # would still apply if the variable were just missing.
    env["ARC_DB_PATH"] = str(base.REPO / "data" / "arc-live.db")
    return env


base._env = _env

if __name__ == "__main__":
    sys.exit(base.main())
