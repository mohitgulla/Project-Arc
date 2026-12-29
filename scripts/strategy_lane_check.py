"""Strategy-lane CI check (E34.6, D86): no strategy change without a study.

    .venv/bin/python scripts/strategy_lane_check.py --base <sha> --head <sha> --body-file <f>

It fails, never warns. The PR body carries one of two lines:

* ``Study: <name>[, <name>]`` names studies in the committed trial log
  (``docs/RESEARCH/trials.jsonl``) that tested exactly what the PR ships;
* ``Fix: <reason>`` says it is a bug or safety fix.

What each change needs (paths in ``config/strategy_lane.yaml``):

==============================  ==========================================================
New strategy file               a study registered with its hash, or ``Fix:``
Changed value in an old one     never passes: a version is frozen, add ``<id>.v<n+1>.yaml``
Removed strategy file           never passes: rows still name it. Remove its stage line
Stage raised to paper or live   a study with a result, run on today's ``study_paths``.
                                ``Fix:`` does not help
``study_paths`` (costs, rules)  a study whose result names the new file's hash, or ``Fix:``
``fix_only_paths`` (old exits)  ``Fix:``, because no study runs that code
==============================  ==========================================================

Comments and key order in YAML do not count as a change.

Deterministic: ``git`` on the local checkout, no network, no LLM. :func:`evaluate` is pure.
Exit 0 = pass, 1 = fail, 2 = usage or config error.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from arc.engine_store.models import Stage
from arc.research.trials import LOG_FILE, Trials
from arc.strategies.assumptions import LANE_FILE, content_hash
from arc.strategies.files import Benchmark, StrategyFile, parse_benchmark, parse_strategy
from arc.strategies.stages import StageLine, parse_stages

REPO = Path(__file__).resolve().parent.parent

_STUDY_RE = re.compile(r"^\s*(?:[-*>]\s*)?study\s*:(.*)$", re.I | re.M)
_FIX_RE = re.compile(r"^\s*(?:[-*>]\s*)?fix\s*:(.*)$", re.I | re.M)
_NO_REASON = re.compile(r"^(<.*>|none|n/?a|tbd|todo|-*)\.?$", re.I)
_RANK = {Stage.SHADOW: 0, Stage.PAPER: 1, Stage.LIVE: 2}


@dataclass(frozen=True)
class LaneConfig:
    strategy_paths: tuple[str, ...]  # not used here: arc-sentinel and `shipped` read it
    strategy_files: str
    stages_file: str
    study_paths: tuple[str, ...]
    fix_only_paths: tuple[str, ...]

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> LaneConfig:
        keys = set(cls.__dataclass_fields__)
        if set(data) != keys:
            msg = f"{LANE_FILE}: needs exactly the keys {sorted(keys)}, got {sorted(data)}"
            raise ValueError(msg)
        return cls(
            strategy_paths=tuple(data["strategy_paths"]),
            strategy_files=str(data["strategy_files"]),
            stages_file=str(data["stages_file"]),
            study_paths=tuple(data["study_paths"]),
            fix_only_paths=tuple(data["fix_only_paths"]),
        )

    def covers(self, path: str) -> bool:
        exact = (self.stages_file, *self.study_paths)
        globs = (self.strategy_files, *self.fix_only_paths)
        return path in exact or any(fnmatch.fnmatchcase(path, g) for g in globs)


@dataclass(frozen=True)
class Body:
    studies: tuple[str, ...]
    fix: str | None


@dataclass(frozen=True)
class Change:
    """One covered file: its content on the merge base and at the PR head."""

    base: bytes | None
    head: bytes | None


@dataclass
class Result:
    files: list[str]
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def render(self) -> str:
        if not self.files:
            return "strategy-lane: PASS (no strategy, exit or cost file touched)"
        lines = [f"strategy-lane: {'PASS' if self.ok else 'FAIL'}"]
        lines += [f"  {p}" for p in self.files]
        lines += [f"note: {n}" for n in self.notes]
        lines += [f"error: {e}" for e in self.errors]
        if not self.ok:
            lines.append("help: docs/RUNBOOK.md section 9. Edit the PR body, then re-run the job")
        return "\n".join(lines)


def load_lane_config(path: Path) -> LaneConfig:
    return LaneConfig.from_mapping(yaml.safe_load(path.read_text()) or {})


def parse_body(body: str) -> Body:
    body = re.sub(r"\*\*|__|`", "", body.replace("\r", ""))
    names = [n for m in _STUDY_RE.findall(body) for n in re.split(r"[,\s]+", m) if n]
    reasons = [m.strip() for m in _FIX_RE.findall(body)]
    real = [r for r in reasons if not _NO_REASON.match(r)]
    return Body(studies=tuple(dict.fromkeys(names)), fix=real[0] if real else None)


class _Studies:
    """The studies the PR names, looked up in the trial log at the PR head."""

    def __init__(self, names: tuple[str, ...], trials: Trials, today: Mapping[str, str]) -> None:
        self._cells = [c for c in trials.cells if c.study in names and c.spec_hash]
        specs = {c.spec_hash for c in self._cells}
        self._results = [r for r in trials.results if r.spec_hash in specs]
        self._today = dict(today)
        self.unknown = sorted(set(names) - {c.study for c in self._cells})

    def registered(self, strategy_hash: str) -> bool:
        return any(c.strategy_hash == strategy_hash for c in self._cells)

    def tested(self, strategy_hash: str) -> bool:
        """Is there a result of this strategy with today's cost and rule files?"""
        specs = {c.spec_hash for c in self._cells if c.strategy_hash == strategy_hash}
        return any(r.spec_hash in specs and r.assumptions == self._today for r in self._results)

    def ran_with(self, path: str, digest: str) -> bool:
        return any((r.assumptions or {}).get(path) == digest for r in self._results)


def _parse(data: bytes, name: str) -> StrategyFile | Benchmark:
    doc = yaml.safe_load(data)
    if isinstance(doc, dict) and doc.get("kind") == "benchmark":
        return parse_benchmark(data, name)
    return parse_strategy(data, name)


def _strategy_file(path: str, change: Change, studies: _Studies, body: Body) -> str | None:
    """Why this strategy file may not ship, or ``None``."""
    name = path.rsplit("/", 1)[-1]
    if change.head is None:
        return f"{path}: keep the file, rows still name it. To retire it, remove its stage line"
    try:
        new = _parse(change.head, name)
    except (ValueError, yaml.YAMLError) as exc:
        return f"{path}: does not load: {exc}"
    if change.base is not None:
        try:
            same = _parse(change.base, name).hash == new.hash
        except (ValueError, yaml.YAMLError):
            same = False
        if same:
            return None
        return f"{path}: {new.label} is frozen. Put the change in {new.id}.v{new.version + 1}.yaml"
    if isinstance(new, Benchmark) or body.fix or studies.registered(new.hash):
        return None
    return (
        f"{path}: no named study is registered with hash {new.hash[:12]}. Run "
        f"`arc research index --spec {path}` (or add --register-only), commit the trial log, "
        f"and add `Study: {new.label.replace('.', '-')}` to the PR body"
    )


def _stages(
    base: Mapping[str, StageLine], head: Mapping[str, StageLine], studies: _Studies
) -> list[str]:
    errors = []
    for label, line in head.items():
        old = base.get(label)
        if old is not None and old.hash != line.hash:
            errors.append(f"{label}: its registered hash may not change; add a new version")
        rank = _RANK[line.stage]
        raised = rank > (_RANK[old.stage] if old is not None else 0)
        if raised and not studies.tested(line.hash):
            errors.append(
                f"{label}: stage {line.stage.value} needs `Study: <name>` with a result for hash "
                f"{line.hash[:12]} on today's cost and rule files. `Fix:` does not replace it"
            )
    return errors


def evaluate(
    changes: Mapping[str, Change],
    body: str,
    trials: Trials,
    today: Mapping[str, str],
    cfg: LaneConfig,
) -> Result:
    """Decide one PR. *changes* holds every changed path the config covers; *today* the hash
    of each ``study_paths`` file at the PR head."""
    said = parse_body(body)
    studies = _Studies(said.studies, trials, today)
    out = Result(files=sorted(changes))
    if not changes:
        return out
    if said.fix:
        out.notes.append(f"Fix: {said.fix}")
    out.notes += [f"Study: {s}" for s in said.studies if s not in studies.unknown]
    out.errors += [f"Study: {s} is not in {LOG_FILE}" for s in studies.unknown]
    for path, change in sorted(changes.items()):
        if path == cfg.stages_file:
            if change.head is None:
                out.errors.append(f"{path}: may not be removed")
                continue
            try:
                head = parse_stages(change.head)
                base = parse_stages(change.base) if change.base is not None else {}
            except (ValueError, yaml.YAMLError) as exc:
                out.errors.append(f"{path}: does not load: {exc}")
                continue
            out.errors += _stages(base, head, studies)
        elif fnmatch.fnmatchcase(path, cfg.strategy_files):
            why = _strategy_file(path, change, studies, said)
            out.errors += [why] if why else []
        elif said.fix:
            continue
        elif path in cfg.study_paths and change.head is not None:
            digest = content_hash(path, change.head)
            if change.base is not None and content_hash(path, change.base) == digest:
                continue
            if not studies.ran_with(path, digest):
                out.errors.append(
                    f"{path}: no named study has a result with this content ({digest[:12]}). Run "
                    "or rerun one on this branch and name it as `Study: <name>`, or write "
                    "`Fix: <reason>` if this is a bug or safety fix"
                )
        else:
            out.errors.append(f"{path}: no study runs this, so it needs `Fix: <reason>`")
    return out


# ---------------------------------------------------------------------------
# Git
# ---------------------------------------------------------------------------

Show = Callable[[str, str], bytes | None]


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


def _show(root: Path) -> Show:
    def show(rev: str, path: str) -> bytes | None:
        if not _git(root, "ls-tree", rev, "--", path).strip():
            return None  # no such file at that commit
        return _git(root, "show", f"{rev}:{path}")

    return show


def check(root: Path, base: str, head: str, body: str) -> Result:
    show = _show(root)
    raw = show(head, LANE_FILE)
    if raw is None:
        msg = f"{LANE_FILE} is missing"
        raise ValueError(msg)
    cfg = LaneConfig.from_mapping(yaml.safe_load(raw) or {})
    merge_base = _git(root, "merge-base", base, head).decode().strip()
    # Without rename detection: a renamed file is one removed and one added.
    names = _git(root, "diff", "--name-only", "--no-renames", "-z", merge_base, head).decode()
    changes = {
        p: Change(base=show(merge_base, p), head=show(head, p))
        for p in names.split("\0")
        if p and cfg.covers(p)
    }
    log = show(head, LOG_FILE.as_posix())
    now = {p: show(head, p) for p in cfg.study_paths}
    today = {p: content_hash(p, data) for p, data in now.items() if data is not None}
    return evaluate(changes, body, Trials.parse((log or b"").decode()), today, cfg)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Strategy-lane CI check (E34.6, D86).")
    ap.add_argument("--base", required=True, help="base commit (PR base sha)")
    ap.add_argument("--head", required=True, help="head commit (PR head sha)")
    ap.add_argument("--body-file", type=Path, required=True, help="PR body text")
    ap.add_argument("--repo", type=Path, default=REPO)
    args = ap.parse_args(argv)
    try:
        result = check(args.repo, args.base, args.head, args.body_file.read_text())
    except (OSError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"strategy-lane: config error: {exc}\n")
        return 2
    text = result.render()
    sys.stdout.write(text + "\n")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for e in result.errors:
            one_line = e.replace("%", "%25").replace("\n", "%0A")
            sys.stdout.write(f"::error title=strategy-lane::{one_line}\n")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with Path(summary).open("a") as fh:
                fh.write(f"```\n{text}\n```\n")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
