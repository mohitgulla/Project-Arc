"""Which optional CI jobs does this change need? (D144, D145; CI job `changes`)

    python3 scripts/ci_heavy_paths.py --base <sha> --head <sha>

Prints ``heavy=true|false`` and ``audit=true|false`` (append to ``$GITHUB_OUTPUT``).

``audit`` (pip-audit) depends only on the locked dependencies, and a new advisory turns it
red on every open PR at once, so it runs when they change and every night. Tests marked
``heavy`` rebuild full option menus on synthetic data, about a third of the suite's time,
so CI runs them only when a changed file can move their result, plus every night on main.

Fails safe: without two usable commits, or when git fails, the answer is ``true``.
Standard library only: the job runs it on the runner's own python3, with no install.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

# fnmatch globs on repo-relative paths; `*` also crosses `/`.
HEAVY_PATHS = (
    # What the simulator runs on.
    "arc/backtest/*",
    "arc/costs.py",
    "arc/research/*",
    "arc/exits/*",
    "arc/pricing/*",
    "arc/scanner/*",
    "arc/structures/*",
    "arc/sizing.py",
    "arc/gate/*",
    "arc/ml/*",
    "arc/features/*",
    "arc/positions/*",
    "arc/betas/*",
    "arc/iv/*",
    "arc/data/history/*",
    "arc/utils/*",
    "arc/account_profiles.py",
    "arc/config.py",
    "arc/models.py",
    # Their config.
    "config/account_profiles.yaml",
    "config/backtest*",
    "config/costs.yaml",
    "config/exits.yaml",
    "config/ranking.yaml",
    "config/strategy.yaml",
    "config/experiments/backtest/*",
    # The heavy tests, their helpers and goldens.
    "tests/conftest.py",
    "tests/*backtest*",
    "tests/*ranking*",
    "tests/golden_compare.py",
    "tests/sim_margin_golden.py",
    "tests/experiment_fixtures.py",
    "tests/legacy_profiles.py",
    "tests/test_features_technicals.py",
    "tests/test_gate_sleeves.py",
    "tests/test_pipeline.py",
    "tests/fixtures/*_golden.*",
    "tests/fixtures/ml/*",
    "tests/fixtures/options_data/*",
    "tests/fixtures/regime/*",
    "tests/test_e282_regime_gate.py",
    "tests/test_gate.py",
    "tests/test_menu_measure.py",
    "tests/test_reserved_max_loss.py",
    "tests/test_e285_cluster_cap.py",
    "tests/test_e286_backtest_knobs.py",
    "tests/test_loss_anatomy_e718.py",
    "scripts/loss_anatomy*",
    # Dependencies and CI itself.
    "pyproject.toml",
    "uv.lock",
    "Makefile",
    ".github/workflows/ci.yml",
    "scripts/ci_heavy_paths.py",
    "tests/ci_shard.py",
)

AUDIT_PATHS = (
    "pyproject.toml",
    "uv.lock",
    "Makefile",
    ".github/workflows/ci.yml",
    "scripts/ci_heavy_paths.py",
)

NO_COMMIT = "0" * 40  # GitHub's `before` on the first push of a branch


def matching(changed: Iterable[str], globs: Iterable[str] = HEAVY_PATHS) -> list[str]:
    """The changed paths that match one of ``globs`` (default: the heavy tests' paths)."""
    globs = tuple(globs)
    return [p for p in changed if any(fnmatchcase(p, g) for g in globs)]


def changed_files(base: str, head: str) -> list[str] | None:
    """Paths changed since the merge base, both sides of a rename; None when unknown."""
    if not base or not head or base == NO_COMMIT:
        return None
    cmd = ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}"]
    try:
        out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return [p for p in out.split("\0") if p]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="")
    ap.add_argument("--head", default="")
    a = ap.parse_args(argv)
    changed = changed_files(a.base, a.head)
    for job, globs in (("heavy", HEAVY_PATHS), ("audit", AUDIT_PATHS)):
        hits = None if changed is None else matching(changed, globs)
        why = "no usable diff" if hits is None else ", ".join(hits[:10]) or "none"
        sys.stderr.write(f"files that need {job}: {why}\n")
        sys.stdout.write(f"{job}={'false' if hits == [] else 'true'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
