"""Simple versioned SQL migration runner.

Reads numbered ``.sql`` files from ``arc/store/migrations/`` and applies
them in order, skipping any that have already been applied (tracked in
the ``schema_version`` table).

:func:`migrate` serves the audit store. :func:`migrate_in_transaction` applies another
store's folder of files (E34.5: ``arc/engine_store/schema``) inside the caller's transaction.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from collections.abc import Iterator

log = structlog.get_logger()

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


#: ``PRAGMA application_id`` of an engine store (E34.5). The audit store leaves it at 0.
ENGINE_APPLICATION_ID = 0x41524345  # "ARCE"

_VERSION_TABLE = """
        CREATE TABLE IF NOT EXISTS schema_version (
            version    INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
        """


class WrongStoreError(RuntimeError):
    """The file is another kind of Arc database than the caller expects."""


def application_id(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA application_id").fetchone()[0])


def _ensure_version_table(conn: sqlite3.Connection) -> None:
    conn.execute(_VERSION_TABLE)
    conn.commit()


def current_version(conn: sqlite3.Connection) -> int:
    """Return the highest applied migration version, or 0."""
    _ensure_version_table(conn)
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return row[0] or 0


def pending_migrations(conn: sqlite3.Connection) -> list[tuple[int, Path]]:
    """Return ``(version, path)`` pairs for unapplied migrations, sorted."""
    cur = current_version(conn)
    result: list[tuple[int, Path]] = []
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        # Filename must start with a zero-padded number, e.g. 001_initial.sql
        try:
            version = int(sql_file.stem.split("_", 1)[0])
        except ValueError:
            continue
        if version > cur:
            result.append((version, sql_file))
    return result


def migrate(conn: sqlite3.Connection) -> list[int]:
    """Apply all pending migrations inside a transaction.

    Returns the list of versions that were applied. Refuses an engine store (E34.5), so an
    old command given ``--db data/engine-paper.db`` cannot add the old tables to it.
    """
    if application_id(conn) == ENGINE_APPLICATION_ID:
        msg = "this is an engine store (E34.5); the audit store commands do not open it"
        raise WrongStoreError(msg)
    _ensure_version_table(conn)
    applied: list[int] = []
    for version, path in pending_migrations(conn):
        sql = path.read_text()
        log.info("migrate.applying", version=version, file=path.name)
        conn.executescript(sql)
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
        conn.commit()
        applied.append(version)
        log.info("migrate.applied", version=version)
    return applied


def _versions(directory: Path) -> list[tuple[int, Path]]:
    files = sorted(directory.glob("*.sql"))
    return [(int(f.stem.split("_", 1)[0]), f) for f in files]


def split_statements(sql: str) -> Iterator[str]:
    """The statements of a script, one by one (``executescript`` would commit first)."""
    buf = ""
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            yield buf
            buf = ""
    if any(line.strip() and not line.lstrip().startswith("--") for line in buf.splitlines()):
        msg = f"unfinished SQL statement: {buf.strip()[:80]!r}"
        raise ValueError(msg)


def pending_in(conn: sqlite3.Connection, directory: Path) -> list[tuple[int, Path]]:
    """``(version, path)`` pairs of *directory* not applied yet. Reads only."""
    known = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'schema_version'").fetchone()
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone() if known else None
    done = (row[0] or 0) if row else 0
    return [(v, f) for v, f in _versions(directory) if v > done]


def migrate_in_transaction(conn: sqlite3.Connection, directory: Path) -> list[int]:
    """Apply *directory*'s pending files inside the caller's open transaction.

    Nothing is committed here: the caller's rows and the schema land together or not at all.
    """
    if not conn.in_transaction:
        msg = "migrate_in_transaction needs an open transaction"
        raise RuntimeError(msg)
    conn.execute(_VERSION_TABLE)
    applied: list[int] = []
    for version, path in pending_in(conn, directory):
        for statement in split_statements(path.read_text()):
            conn.execute(statement)
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
        applied.append(version)
        log.info("migrate.applied", version=version, file=path.name)
    return applied
