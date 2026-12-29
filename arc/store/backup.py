"""Nightly database copies (E32.5): copy, check, rotate.

One folder per ET day under ``monitoring.backup.dir``: the copied databases plus
``manifest.json``. The copies use SQLite's backup API on a read-only connection, so a
running writer is never blocked and each copy is one consistent snapshot. A folder only
gets its final name after every copy passed ``integrity_check``; old folders are removed
only after that.
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path  # noqa: TC003 - pydantic resolves it at runtime
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel, ConfigDict

from arc.utils.calendar import ET

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from arc.monitoring.config import BackupSettings

log = structlog.get_logger(__name__)

MANIFEST = "manifest.json"
GB = 1_000_000_000
_TMP = ".tmp-"


class BackupError(RuntimeError):
    """The backup did not complete. Earlier copies are untouched."""


class DatabaseCopy(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    bytes: int


class Backup(BaseModel):
    """One completed backup folder (its ``manifest.json``)."""

    model_config = ConfigDict(frozen=True)

    day: _dt.date
    taken_at: _dt.datetime
    databases: list[DatabaseCopy]

    @property
    def total_bytes(self) -> int:
        return sum(d.bytes for d in self.databases)


class BackupResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    backup: Backup
    path: Path
    removed: list[_dt.date]
    free_gb: float

    def summary(self) -> str:
        names = ", ".join(f"{d.name} {d.bytes / GB:.2f} GB" for d in self.backup.databases)
        dropped = f", removed {len(self.removed)} old" if self.removed else ""
        return f"copied and checked {names}{dropped}; {self.free_gb:.0f} GB free"


def list_backups(root: Path) -> list[Backup]:
    """Completed backups, oldest first. Anything else in *root* is ignored."""
    out: list[Backup] = []
    if not root.is_dir():
        return out
    for folder in sorted(root.iterdir()):
        try:
            day = _dt.date.fromisoformat(folder.name)
            found = Backup.model_validate_json((folder / MANIFEST).read_text())
        except (OSError, ValueError):
            continue
        if found.day == day:
            out.append(found)
    return out


def days_to_keep(days: Iterable[_dt.date], *, daily: int, weekly: int) -> set[_dt.date]:
    """The newest *daily* days, plus the last day of each of the *weekly* ISO weeks before."""
    ordered = sorted(set(days), reverse=True)
    recent = set(ordered[:daily])
    last_of_week: dict[tuple[int, int], _dt.date] = {}
    for d in ordered:
        last_of_week.setdefault(d.isocalendar()[:2], d)
    older = [d for d in last_of_week.values() if d not in recent]
    return recent | set(older[:weekly])


def check_database(path: Path) -> None:
    """Raise :class:`BackupError` unless *path* is a sound SQLite file with tables."""
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            rows = [str(r[0]) for r in conn.execute("PRAGMA integrity_check(5)")]
            tables = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
    except sqlite3.Error as exc:
        msg = f"{path.name}: unreadable copy ({exc})"
        raise BackupError(msg) from exc
    if rows != ["ok"]:
        msg = f"{path.name}: integrity_check failed ({'; '.join(rows)[:200]})"
        raise BackupError(msg)
    if not tables:
        msg = f"{path.name}: the copy is empty"
        raise BackupError(msg)


def copy_database(source: Path, target: Path) -> None:
    """Copy *source* (opened read-only) to *target* with SQLite's backup API."""
    with (
        closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst)
        # One plain file: opening the copy read-only needs no -wal / -shm next to it.
        dst.execute("PRAGMA journal_mode = DELETE")
    target.chmod(0o600)


@contextmanager
def _exclusive(root: Path) -> Iterator[None]:
    with (root / ".lock").open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            msg = "another backup is running"
            raise BackupError(msg) from exc
        yield


def free_bytes(path: Path) -> int:
    """Free space on the disk holding *path* (or its nearest existing parent)."""
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def run_backup(
    cfg: BackupSettings,
    *,
    data_dir: Path,
    now: _dt.datetime,
    copy: Callable[[Path, Path], None] = copy_database,
    free: Callable[[Path], int] = free_bytes,
) -> BackupResult:
    """Copy every configured database, check the copies, then drop the old ones.

    A ``when_created`` database that no kept backup holds yet may still be missing.

    Raises :class:`BackupError` and leaves every earlier backup in place when a database is
    missing, the disk is too full, or a copy fails its check. A second run on the same ET
    day replaces that day's copy.
    """
    root = cfg.root
    seen = {d.name for b in list_backups(root) for d in b.databases}
    created = [n for n in cfg.when_created if n in seen or (data_dir / n).is_file()]
    sources = [data_dir / name for name in (*cfg.databases, *created)]
    if missing := [p.name for p in sources if not p.is_file()]:
        msg = f"database not found: {', '.join(missing)}"
        raise BackupError(msg)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _exclusive(root):
        for stale in root.glob(f"{_TMP}*"):
            shutil.rmtree(stale)
        need, have = sum(p.stat().st_size for p in sources), free(root)
        if have - need < cfg.min_free_gb * GB:
            msg = (
                f"disk too full: {have / GB:.0f} GB free, the copy needs {need / GB:.1f} GB "
                f"and must leave {cfg.min_free_gb:g} GB"
            )
            raise BackupError(msg)
        day = now.astimezone(ET).date()
        tmp = root / f"{_TMP}{day}"
        tmp.mkdir(mode=0o700)
        try:
            copies: list[DatabaseCopy] = []
            for source in sources:
                target = tmp / source.name
                copy(source, target)
                check_database(target)
                copies.append(DatabaseCopy(name=source.name, bytes=target.stat().st_size))
            backup = Backup(day=day, taken_at=now, databases=copies)
            (tmp / MANIFEST).write_text(json.dumps(backup.model_dump(mode="json"), indent=2))
        except BackupError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        except (OSError, sqlite3.Error) as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            msg = f"copy failed ({type(exc).__name__}: {exc})"
            raise BackupError(msg) from exc
        final, replaced = root / day.isoformat(), root / f"{_TMP}replaced"
        if final.exists():
            os.replace(final, replaced)
        os.replace(tmp, final)
        shutil.rmtree(replaced, ignore_errors=True)
        days = [b.day for b in list_backups(root)]
        keep = days_to_keep(days, daily=cfg.keep_daily, weekly=cfg.keep_weekly)
        removed = [d for d in days if d not in keep]
        for d in removed:
            shutil.rmtree(root / d.isoformat())
        left = free(root)
    log.info("store.backup", day=day.isoformat(), bytes=backup.total_bytes, removed=len(removed))
    return BackupResult(backup=backup, path=final, removed=removed, free_gb=left / GB)
