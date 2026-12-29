"""A throwaway git repository with a trial log, so a test can register and run a study."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from typing import TYPE_CHECKING, Any

from arc.research.report import run_index_study
from arc.research.trials import LOG_FILE, TrialLog
from arc.utils.calendar import ET

if TYPE_CHECKING:
    from pathlib import Path

    from arc.costs import CostModel
    from arc.research.simulate import IndexSpec

NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=ET)


def git(root: Path, *args: str) -> None:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    subprocess.run(  # noqa: S603 - fixed program, test arguments
        ["git", "-C", str(root), *who, *args],  # noqa: S607
        check=True,
        capture_output=True,
    )


def trial_log(root: Path) -> TrialLog:
    """The repository at *root*, created with an empty log on first use."""
    log = TrialLog(root)
    if not log.path.is_file():
        log.path.parent.mkdir(parents=True)
        log.path.touch()
        git(root, "init", "-q")
        commit(root)
    return log


def commit(root: Path, *, merged: bool = True) -> None:
    """Commit everything; *merged* also moves ``origin/main`` there."""
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "x")
    if merged:
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def write_spec(root: Path, spec: IndexSpec) -> Path:
    doc = spec.model_dump(mode="json", by_alias=True)
    for side in ("entry_rules", "exit_rules"):
        book = getattr(spec, side)
        for k in ("minute_1", "quote") if book else ():  # the loader reads "180s", not ISO 8601
            doc[side]["freshness"][k] = f"{getattr(book.freshness, k).total_seconds():.0f}s"
    path = root / "config" / "index_studies" / f"{spec.name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))
    return path


def run_study(
    spec: IndexSpec, data: Path, out: Path, *, cost: CostModel, now: dt.datetime = NOW, **kw: Any
) -> Path:
    """Commit *spec* in the repository next to *out*, then run it."""
    log = trial_log(out.parent / "repo")
    path = write_spec(log.root, spec)
    git(log.root, "add", "config")
    if log._git("diff", "--cached", "--quiet") is None:  # the spec is new or changed
        commit(log.root)
    return run_index_study(path, data, out, cost=cost, now=now, trials=log, **kw)


def log_lines(root: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in (root / LOG_FILE).read_text().splitlines()]
