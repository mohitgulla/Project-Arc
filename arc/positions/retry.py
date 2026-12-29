"""D218: retry a close that had no usable quote, every minute.

``exits.mandatory`` runs every 30 minutes. When a position could not be priced, it starts
one detached ``arc routines exit-retry`` child (:func:`start_retry`). The child re-runs the
whole ``positions.evaluate`` chain once a minute (:func:`retry_closes`) until no position is
blocked, a full stop is active, or the session ends. Each run is a normal chain run, so the
halt, gate, token, approval and submit checks all apply again. Nothing here prices, proposes
or submits by itself, and a close is never turned into a market order.

It is a child process, not a wait inside the step: a wait would hold up the tick (the
daily-loss check included) and any other position's close in the same chain.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from arc.utils.spawn import arc_command, spawn_detached

if TYPE_CHECKING:
    import datetime as _dt
    import sqlite3
    from collections.abc import Callable, Sequence

    from arc.jobs import JobContext

__all__ = ["RETRY_JOB", "RETRY_LOCK", "retry_closes", "start_retry"]

log = structlog.get_logger(__name__)

RETRY_JOB = "positions.evaluate"
RETRY_LOCK = "exits.retry"  # one retry child per store


def _session_end(now: _dt.datetime) -> _dt.datetime | None:
    from arc.utils.calendar import ET, session_close

    try:
        return session_close(now.astimezone(ET).date())
    except ValueError:  # not a session
        return None


def start_retry(ctx: JobContext, *, spawn: Callable[[Sequence[str]], int] = spawn_detached) -> bool:
    """Start the retry child; ``False`` when one is running or none is wanted.

    ``run_env.lock_dir`` is set only by a real ``arc routines`` process, so a test, a dry
    run or a replay never spawns. A stopped experiment arm has no retry of its own.
    """
    from arc.gate.halt import HaltSwitch
    from arc.routines.locks import ARM_LOCK_PREFIX, LockBusyError, LockManager
    from arc.store.repos import HaltRepo

    lock_dir = ctx.run_env.lock_dir
    if lock_dir is None or Path(lock_dir).name.startswith(ARM_LOCK_PREFIX):
        return False
    now = ctx.clock()
    end = _session_end(now)
    if end is None or now >= end or HaltSwitch(HaltRepo(ctx.conn), now=now).is_halted():
        return False
    try:
        with LockManager(lock_dir).hold(RETRY_LOCK):
            pass
    except LockBusyError:
        return False  # already retrying
    try:
        pid = spawn(arc_command(ctx.run_env, ["routines", "exit-retry"]))
    except OSError as exc:  # the next scheduled chain tries again
        log.error("exits.retry_spawn_failed", error=str(exc))
        return False
    log.info("exits.retry_started", pid=pid)
    return True


def retry_closes(
    conn: sqlite3.Connection,
    run_chain: Callable[[_dt.datetime], object],
    *,
    clock: Callable[[], _dt.datetime],
    sleep: Callable[[float], None],
) -> int:
    """Run *run_chain* once a minute while a position is blocked; returns the runs made.

    Stops when nothing is blocked, at the session's close, or under a full stop (an
    opens-only halt does not stop it). A run that raises is logged and tried again.
    """
    from arc.execution.exits import RETRY_SECONDS, quote_blocked
    from arc.gate.halt import HaltSwitch
    from arc.store.repos import HaltRepo

    runs = 0
    while quote_blocked(conn):
        sleep(RETRY_SECONDS)
        now = clock()
        end = _session_end(now)
        if end is None or now >= end:
            log.warning("exits.retry_session_over", runs=runs)
            break
        if HaltSwitch(HaltRepo(conn), now=now).is_halted():
            log.warning("exits.retry_halted", runs=runs)
            break
        runs += 1
        try:
            run_chain(now)
        except Exception as exc:  # noqa: BLE001 - one failed try must not end the retry
            log.error("exits.retry_failed", runs=runs, error=str(exc))
    log.info("exits.retry_done", runs=runs)
    return runs
