"""Creating and opening the engine's database files (E34.5).

``data/engine-paper.db`` and ``data/engine-live.db`` hold the engine's rows; the audit store
(``data/arc.db``, ``data/arc-live.db``) is only read, never written.

A halt must survive the move to the new files. So:

* :func:`init_engine_store` writes the schema, the environment stamp, every active halt of the
  matching audit store and the ``engine.init`` note in **one** transaction.
* :func:`open_engine_store` compares the two again at every start and refuses while an active
  halt of the audit store has no row here, or while that store cannot be read. Running init
  again copies what is missing. It never clears anything.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from arc.engine_store.models import Event, Halt
from arc.engine_store.repos import EventRepo, insert, write_txn
from arc.store.db import DEFAULT_DB_DIR, connect, connect_ro
from arc.store.identity import (
    StoreEnvMismatchError,
    check_store_env,
    default_db_path,
    insert_store_env,
)
from arc.store.migrate import (
    ENGINE_APPLICATION_ID,
    WrongStoreError,
    application_id,
    migrate_in_transaction,
    pending_in,
)

if TYPE_CHECKING:
    import datetime as dt

log = structlog.get_logger(__name__)

__all__ = [
    "INIT_EVENT",
    "SCHEMA_DIR",
    "EngineStoreError",
    "active_audit_halts",
    "engine_db_path",
    "init_engine_store",
    "open_engine_halts",
    "open_engine_ro",
    "open_engine_store",
    "start_problems",
]

SCHEMA_DIR = Path(__file__).parent / "schema"
INIT_EVENT = "engine.init"


class EngineStoreError(RuntimeError):
    """The engine may not start on this database."""


def engine_db_path(env: object) -> Path:
    """``data/engine-paper.db`` or ``data/engine-live.db``."""
    name = str(getattr(env, "value", env))
    if name not in ("paper", "live"):
        msg = f"unknown environment {name!r}"
        raise ValueError(msg)
    return DEFAULT_DB_DIR / f"engine-{name}.db"


def active_audit_halts(audit_db: Path, env: object) -> list[Halt]:
    """Every active halt of the audit store, as rows for this one. Opened read-only.

    An unreadable, unstamped or wrong store raises: not knowing is not the same as no halt.
    """
    try:
        with contextlib.closing(connect_ro(audit_db)) as conn:
            if application_id(conn) == ENGINE_APPLICATION_ID:
                msg = f"{audit_db} is an engine store, not the audit store"
                raise EngineStoreError(msg)
            if check_store_env(conn, env, path=str(audit_db)) is None:
                msg = f"{audit_db} has no environment stamp"
                raise EngineStoreError(msg)
            rows = conn.execute(
                "SELECT id AS origin_id, at, reason, actor, run_id, kind, session_date, scope "
                "FROM halts WHERE cleared_at IS NULL ORDER BY at, rowid"
            ).fetchall()
            return [Halt.model_validate(dict(r)) for r in rows]
    except (OSError, sqlite3.Error, ValueError) as exc:
        msg = f"cannot read the halts of the audit store {audit_db}: {exc}"
        raise EngineStoreError(msg) from exc


def _missing(conn: sqlite3.Connection, halts: list[Halt]) -> list[Halt]:
    known = {r[0] for r in conn.execute("SELECT origin_id FROM halts")}
    return [h for h in halts if h.origin_id not in known]


def _need_file(path: Path) -> None:
    if not path.is_file():
        msg = f"{path} does not exist: run `arc engine init`"
        raise EngineStoreError(msg)


def _check_file(conn: sqlite3.Connection, env: object, path: Path) -> None:
    if application_id(conn) != ENGINE_APPLICATION_ID:
        msg = f"{path} is not an engine store"
        raise WrongStoreError(msg)
    if check_store_env(conn, env, path=str(path)) is None:
        msg = f"{path} has no environment stamp"
        raise EngineStoreError(msg)


def init_engine_store(
    env: object, *, now: dt.datetime, db: Path | None = None, audit_db: Path | None = None
) -> list[Halt]:
    """Create the database with the audit store's active halts; returns the halts copied.

    On an existing database it only adds active halts that are not there yet.
    """
    path, audit = db or engine_db_path(env), audit_db or default_db_path(env)
    active_audit_halts(audit, env)  # a bad audit store stops us before a file is made
    with contextlib.closing(connect(path)) as conn, write_txn(conn):
        fresh = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
        if not fresh:
            _check_file(conn, env, path)
        migrate_in_transaction(conn, SCHEMA_DIR)
        if fresh:
            insert_store_env(conn, env, now)
        copied = _missing(conn, active_audit_halts(audit, env))
        for halt in copied:
            insert(conn, halt)
        if fresh or copied:
            note = Event(
                at=now,
                type=INIT_EVENT,
                message=f"{len(copied)} active halt(s) copied from {audit.name}",
                data={"created": fresh, "halts": [h.origin_id for h in copied]},
            )
            EventRepo(conn).add(note)
    log.info("engine_store.init", path=str(path), created=fresh, halts_copied=len(copied))
    return copied


def start_problems(conn: sqlite3.Connection, env: object, audit_db: Path) -> list[str]:
    """Why the engine may not start on this store; empty when it may. Reads only."""
    if EventRepo(conn).last(INIT_EVENT) is None:
        return ["the halts of the audit store were never copied in"]
    try:
        missing = _missing(conn, active_audit_halts(audit_db, env))
    except (EngineStoreError, StoreEnvMismatchError) as exc:
        return [str(exc)]
    return [
        f"active halt {h.origin_id} of {audit_db.name} is missing here: {h.reason}" for h in missing
    ]


def open_engine_store(
    env: object, *, db: Path | None = None, audit_db: Path | None = None
) -> sqlite3.Connection:
    """The engine's read-write connection. Refuses to start without the copied halts.

    Never creates a file. Applies schema files added since the database was made.
    """
    path, audit = db or engine_db_path(env), audit_db or default_db_path(env)
    _need_file(path)
    conn = connect(path)
    try:
        # Without it, INSERT OR REPLACE removes the old row and skips the no-delete triggers.
        conn.execute("PRAGMA recursive_triggers = ON")
        _check_file(conn, env, path)
        if pending_in(conn, SCHEMA_DIR):
            with write_txn(conn):
                migrate_in_transaction(conn, SCHEMA_DIR)
        if problems := start_problems(conn, env, audit):
            msg = f"{path.name}: {'; '.join(problems)}. Run `arc engine init`"
            raise EngineStoreError(msg)
    except BaseException:
        conn.close()
        raise
    return conn


def open_engine_halts(env: object, *, db: Path | None = None) -> sqlite3.Connection:
    """A read-write connection for the stop and resume commands only (E34.4).

    No start check: a stop must work on a store the engine itself may not start on.
    Never creates a file.
    """
    path = db or engine_db_path(env)
    _need_file(path)
    conn = connect(path)
    try:
        conn.execute("PRAGMA recursive_triggers = ON")
        _check_file(conn, env, path)
    except BaseException:
        conn.close()
        raise
    return conn


def open_engine_ro(env: object, *, db: Path | None = None) -> sqlite3.Connection:
    """A read-only connection for pages and reports; it never blocks the engine."""
    path = db or engine_db_path(env)
    _need_file(path)
    conn = connect_ro(path)
    try:
        _check_file(conn, env, path)
    except BaseException:
        conn.close()
        raise
    return conn
