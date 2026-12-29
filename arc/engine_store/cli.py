"""``arc engine`` (E34.5): make the engine's database, and check that the engine may use it.

    arc engine init   [--db P] [--audit-db P]
    arc engine status [--db P] [--audit-db P]

``init`` creates ``data/engine-<env>.db`` and copies the audit store's active halts in the same
transaction. Again on an existing file it only adds halts that are missing. ``status`` opens
both files read-only and says whether the engine may start (exit 0) or why not (exit 1).
Neither ever clears a halt.
"""

from __future__ import annotations

import contextlib
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from arc.config import get_settings

if TYPE_CHECKING:
    import argparse

__all__ = ["add_engine_parser", "run_engine"]


def add_engine_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("engine", help="The engine's database (E34.5)")
    esub = p.add_subparsers(dest="engine_command", required=True)
    for name, text in (
        ("init", "Create the database and copy the audit store's active halts"),
        ("status", "Say whether the engine may start, and list its halts (read-only)"),
    ):
        c = esub.add_parser(name, help=text)
        c.add_argument("--db", type=Path, help="Engine database (default: data/engine-<env>.db)")
        c.add_argument("--audit-db", type=Path, help="Audit store (default: ARC_DB_PATH or env's)")


def _write(text: str) -> None:
    sys.stdout.write(text + "\n")


def run_engine(args: argparse.Namespace) -> int:
    from arc.engine_store.files import (
        EngineStoreError,
        engine_db_path,
        init_engine_store,
        open_engine_ro,
        start_problems,
    )
    from arc.gate.halt import HaltSwitch
    from arc.store.identity import StoreEnvMismatchError, store_path
    from arc.store.migrate import WrongStoreError
    from arc.store.repos import HaltRepo
    from arc.utils.calendar import now_et

    settings = get_settings()
    env = settings.env
    db: Path = args.db or engine_db_path(env)
    audit = Path(store_path(settings, args.audit_db))
    try:
        if args.engine_command == "init":
            copied = init_engine_store(env, now=now_et(), db=db, audit_db=audit)
            _write(f"{db}: ready, {len(copied)} active halt(s) copied from {audit}")
        with contextlib.closing(open_engine_ro(env, db=db)) as conn:
            problems = start_problems(conn, env, audit)
            state = HaltSwitch(HaltRepo(conn), now=now_et).state()
    except (
        EngineStoreError,
        StoreEnvMismatchError,
        WrongStoreError,
        OSError,
        sqlite3.Error,
    ) as exc:
        _write(f"REFUSED: {exc}")
        return 1
    _write(f"{env.value} engine may start: {'no' if problems else 'yes'}")
    for problem in problems:
        _write(f"  {problem}")
    effect = "opens and closes stopped" if state.halted else "opens stopped"
    _write(f"active halts: {len(state.active)}" + (f" ({effect})" if state.opens_blocked else ""))
    if state.error:
        _write(f"  unreadable: {state.error}")
    for h in state.active:
        _write(f"  {h.at:%Y-%m-%d %H:%M %Z}  scope {h.scope.value}  {h.actor}: {h.reason}")
    return 1 if problems or state.error else 0
