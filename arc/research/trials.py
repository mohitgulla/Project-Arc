"""Trial log: every strategy version we looked at, counted by machine (card E33.2, D216).

``docs/RESEARCH/trials.jsonl`` is append-only and lives in git. Three kinds of line:

* ``cell``    one per row with a confidence interval, written **before** the study runs
* ``result``  one per finished study, written before anything readable is saved. It holds a
  hash of the trades, never a figure
* ``note``    something that was looked at but is not a version of our trade

**Count.** A version is a trade definition on a date window (:func:`version_id`). A version
seen again adds a line but not to the count. :attr:`Trials.total` is that count, and the
Bonferroni correction of the next study.

**Registration (gate G1).** :meth:`TrialLog.register` refuses a study when its spec is not
committed, when ``arc/`` or ``config/`` has uncommitted changes, or when the log lacks a line
that ``HEAD`` or ``origin/main`` has. :meth:`TrialLog.record_result` refuses a second,
different result for the same spec. A rerun keeps the correction of its first run. It adds a
result line only when a cost or rule file changed since: same trades, so the new file is proven.

**Data years** (D200). Dev runs are unlimited. The other two need ``sealed_read`` in the spec,
naming the owner's approval, and the spec must be merged to ``origin/main``:

* ``validation`` (2010-2019): one spec per strategy, at most three strategies. A
  ``descriptive`` read is logged and counted, but cannot pass and takes none of the three.
* ``holdout`` (2024+): one read, ever.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic resolves it at runtime
import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from arc.research.data import DataYears, StudyRefusedError
from arc.strategies.assumptions import assumption_hashes
from arc.utils.hashing import document_hash

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from typing import BinaryIO

    from arc.research.simulate import SealedRead

__all__ = [
    "LOG_FILE",
    "MAX_VALIDATION_STRATEGIES",
    "NoteLine",
    "ResultLine",
    "TrialCell",
    "TrialLog",
    "Trials",
    "version_id",
]

LOG_FILE = Path("docs") / "RESEARCH" / "trials.jsonl"
MAX_VALIDATION_STRATEGIES = 3
#: Code, costs and rules a result depends on: they must be committed too.
COMMITTED = ("arc", "config")

_LINE = ConfigDict(extra="forbid", frozen=True)


def version_id(definition: Any) -> str:
    """The id of one version: a hash of its trade definition and date window."""
    return document_hash(definition)[:16]


class TrialCell(BaseModel):
    """One version one study looked at."""

    model_config = _LINE

    kind: Literal["cell"] = "cell"
    study: str
    spec_hash: str | None = Field(None, description="None: a script or pilot without a spec")
    cell: str
    version: str
    same_as: str | None = Field(None, description="Same trades as this version, written otherwise")
    data_years: DataYears
    start: dt.date
    end: dt.date
    at: AwareDatetime
    git_sha: str
    read: str = Field(..., description="What was looked at")
    result_file: str | None = Field(None, description="Relative to the study's --out")
    corrected_for: int = Field(..., ge=1, description="Versions the study's interval allows for")
    strategy: str | None = None
    strategy_hash: str | None = Field(None, description="Set when the study is a strategy file")
    approval: str | None = None
    descriptive: bool = False
    source: str = Field(..., description="The spec, script or report the cell comes from")


class ResultLine(BaseModel):
    """One finished study. Its hash locks the trades; the figures stay in the result file."""

    model_config = _LINE

    kind: Literal["result"] = "result"
    study: str
    spec_hash: str
    data_years: DataYears
    at: AwareDatetime
    git_sha: str
    inputs_sha256: str
    result_sha256: str
    result_file: str
    assumptions: dict[str, str] | None = Field(
        None, description="Hash of each cost and rule file it ran with (E34.6)"
    )


class NoteLine(BaseModel):
    model_config = _LINE

    kind: Literal["note"] = "note"
    at: AwareDatetime
    text: str


Line = Annotated[TrialCell | ResultLine | NoteLine, Field(discriminator="kind")]
_PARSE: TypeAdapter[TrialCell | ResultLine | NoteLine] = TypeAdapter(Line)


class Trials:
    """The parsed log."""

    def __init__(self, lines: Sequence[TrialCell | ResultLine | NoteLine]) -> None:
        self.lines = list(lines)
        self.cells = [x for x in self.lines if isinstance(x, TrialCell)]
        self.results = [x for x in self.lines if isinstance(x, ResultLine)]
        self._same = {c.version: c.same_as for c in self.cells if c.same_as}

    @classmethod
    def parse(cls, text: str) -> Trials:
        return cls([_PARSE.validate_json(x) for x in text.splitlines()])

    def count(self, cells: Sequence[TrialCell]) -> int:
        """Different versions among *cells*."""
        return len({self._same.get(c.version, c.version) for c in cells})

    @property
    def total(self) -> int:
        return self.count(self.cells)

    def study(self, spec_hash: str, years: DataYears) -> list[TrialCell]:
        return [c for c in self.cells if (c.spec_hash, c.data_years) == (spec_hash, years)]

    def result(self, spec_hash: str, years: DataYears) -> ResultLine | None:
        mine = (r for r in self.results if (r.spec_hash, r.data_years) == (spec_hash, years))
        return next(mine, None)

    def proves(self, spec_hash: str, years: DataYears, used: dict[str, str] | None) -> bool:
        """Is there a result of this spec with exactly these cost and rule files?"""
        mine = (r for r in self.results if (r.spec_hash, r.data_years) == (spec_hash, years))
        return used is None or any(r.assumptions == used for r in mine)

    def validation_strategies(self) -> dict[str, str]:
        """Strategy -> the spec hash that took one of the three 2010-2019 reads."""
        return {
            c.strategy: c.spec_hash
            for c in self.cells
            if c.data_years == "validation" and not c.descriptive and c.strategy and c.spec_hash
        }


class TrialLog:
    """The log of one checkout; *root* is the repository that holds the code and the specs."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.path = self.root / LOG_FILE

    @classmethod
    def default(cls) -> TrialLog:
        """The log next to the running code, so a worktree writes its own copy."""
        return cls(Path(__file__).resolve().parents[2])

    def read(self) -> Trials:
        return Trials.parse(self.path.read_text())

    def git_sha(self) -> str:
        got = self._git("rev-parse", "HEAD")
        if got is None:
            msg = f"{self.root} is not a git checkout, so nothing can be registered"
            raise StudyRefusedError(msg)
        return got.decode().strip()

    def register(
        self,
        *,
        study: str,
        spec_file: Path,
        spec_hash: str,
        cells: Sequence[tuple[str, str]],
        years: DataYears,
        start: dt.date,
        end: dt.date,
        now: dt.datetime,
        read: str,
        result_file: str | None,
        sealed: SealedRead | None = None,
        strategy_hash: str | None = None,
        check: Callable[[int], None] = lambda _: None,
    ) -> int:
        """Log *cells* (``(cell id, version)``) before the study runs; returns the correction.

        *check* sees the correction first and may refuse it: then nothing is written.
        """
        source = self.committed_spec(spec_file, merged=years != "dev")
        sha = self.git_sha()
        with self._locked() as fh:
            text = fh.read().decode()
            self._check_nothing_lost(text)
            trials = Trials.parse(text)
            if years != "dev":
                _check_sealed(trials, spec_hash, years, sealed)
            before = trials.study(spec_hash, years)
            if before:
                if sorted(c.cell for c in before) != sorted(c for c, _ in cells):
                    msg = f"{study}: registered on {before[0].at:%Y-%m-%d} with other cells"
                    raise StudyRefusedError(msg)
                if before[0].strategy_hash != strategy_hash:
                    msg = f"{study}: registered on {before[0].at:%Y-%m-%d} as another strategy"
                    raise StudyRefusedError(msg)
                check(before[0].corrected_for)
                return before[0].corrected_for
            new = [
                TrialCell(
                    study=study,
                    spec_hash=spec_hash,
                    cell=cell,
                    version=version,
                    data_years=years,
                    start=start,
                    end=end,
                    at=now,
                    git_sha=sha,
                    read=read,
                    result_file=result_file,
                    corrected_for=1,
                    strategy=sealed.strategy if sealed else None,
                    strategy_hash=strategy_hash,
                    approval=sealed.approval if sealed else None,
                    descriptive=bool(sealed and sealed.descriptive),
                    source=source,
                )
                for cell, version in cells
            ]
            total = trials.count([*trials.cells, *new])
            check(total)
            _append(fh, [c.model_copy(update={"corrected_for": total}) for c in new])
        return total

    def record_result(
        self,
        *,
        spec_hash: str,
        years: DataYears,
        now: dt.datetime,
        inputs_sha256: str,
        result_sha256: str,
        result_file: str,
    ) -> bool:
        """Lock the result of a registered study. True when it is new, False for a rerun."""
        sha = self.git_sha()
        with self._locked() as fh:
            trials = Trials.parse(fh.read().decode())
            cells = trials.study(spec_hash, years)
            if not cells:
                msg = f"spec {spec_hash[:12]} was never registered for {years}"
                raise StudyRefusedError(msg)
            old = trials.result(spec_hash, years)
            if old is not None and old.result_sha256 != result_sha256:
                same = "same" if old.inputs_sha256 == inputs_sha256 else "different"
                msg = (
                    f"{old.study}: this spec already has a different result, from "
                    f"{old.at:%Y-%m-%d} (code {old.git_sha[:12]}, {same} inputs). Nothing was "
                    "saved. Find out why, then commit a new spec."
                )
                raise StudyRefusedError(msg)
            used = assumption_hashes(self.root) or None
            if old is None or not trials.proves(spec_hash, years, used):
                line = ResultLine(
                    study=cells[0].study,
                    spec_hash=spec_hash,
                    data_years=years,
                    at=now,
                    git_sha=sha,
                    inputs_sha256=inputs_sha256,
                    result_sha256=result_sha256,
                    result_file=result_file,
                    assumptions=used,
                )
                _append(fh, [line])
        return old is None

    # -- checks -----------------------------------------------------------------

    def committed_spec(self, spec_file: Path, *, merged: bool) -> str:
        """The spec's path in the repository, or a refusal."""
        full = spec_file.resolve()
        if not full.is_relative_to(self.root):
            msg = (
                f"{spec_file} is outside {self.root}, where the running code lives. In a worktree "
                "run it with PYTHONPATH=$PWD, or with the worktree's own environment."
            )
            raise StudyRefusedError(msg)
        rel = full.relative_to(self.root).as_posix()
        if self._git("show", f"HEAD:{rel}") != full.read_bytes():
            msg = f"{rel} is not committed: commit the spec before its first run"
            raise StudyRefusedError(msg)
        if merged and self._git("show", f"origin/main:{rel}") != full.read_bytes():
            msg = f"{rel} is not on origin/main: the owner merges a spec before a sealed read"
            raise StudyRefusedError(msg)
        dirty = self._git("status", "--porcelain", "--", *COMMITTED)
        if dirty is None or dirty.strip():
            files = [f for f in (dirty or b"").decode().splitlines() if f]
            msg = f"commit the code and settings before a run: {'; '.join(files[:5])}"
            raise StudyRefusedError(msg)
        return rel

    def _check_nothing_lost(self, text: str) -> None:
        have = set(text.splitlines())
        for ref in ("HEAD", "origin/main"):
            theirs = self._git("show", f"{ref}:{LOG_FILE.as_posix()}")
            lost = [x for x in (theirs or b"").decode().splitlines() if x not in have]
            if lost:
                msg = (
                    f"{LOG_FILE} lacks {len(lost)} line(s) of {ref}. The log only grows: "
                    "merge origin/main, or restore the lines."
                )
                raise StudyRefusedError(msg)

    def _git(self, *args: str) -> bytes | None:
        """Output of one git command, or None when it fails."""
        got = subprocess.run(  # noqa: S603 - fixed program, no shell
            ["git", "-C", str(self.root), *args],  # noqa: S607
            capture_output=True,
            check=False,
            timeout=60,
        )
        return got.stdout if got.returncode == 0 else None

    @contextmanager
    def _locked(self) -> Iterator[BinaryIO]:
        """The log open for reading and appending; other processes wait."""
        if not self.path.is_file():
            msg = f"{self.path} is missing: it is part of the repository, restore it"
            raise StudyRefusedError(msg)
        with self.path.open("rb+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield fh


def _append(fh: BinaryIO, lines: Sequence[BaseModel]) -> None:
    fh.seek(0, os.SEEK_END)
    fh.write("".join(x.model_dump_json(exclude_none=True) + "\n" for x in lines).encode())
    fh.flush()
    os.fsync(fh.fileno())


def _check_sealed(
    trials: Trials, spec_hash: str, years: DataYears, sealed: SealedRead | None
) -> None:
    if sealed is None or sealed.years != years:
        msg = f"a {years} read needs sealed_read in the spec, with the owner's approval"
        raise StudyRefusedError(msg)
    if years == "holdout":
        done = trials.result(spec_hash, years) is not None
        for c in trials.cells:
            if c.data_years == "holdout" and (done or c.spec_hash != spec_hash):
                msg = f"the index holdout was already read by {c.study!r} on {c.at:%Y-%m-%d}"
                raise StudyRefusedError(msg)
        return
    if sealed.descriptive:
        return
    used = trials.validation_strategies()
    if used.get(sealed.strategy, spec_hash) != spec_hash:
        msg = f"{sealed.strategy!r} already had its 2010-2019 read: a changed strategy is a new one"
        raise StudyRefusedError(msg)
    if sealed.strategy not in used and len(used) >= MAX_VALIDATION_STRATEGIES:
        msg = f"the limit of {len(used)} strategies on 2010-2019 is used up: {', '.join(used)}"
        raise StudyRefusedError(msg)
