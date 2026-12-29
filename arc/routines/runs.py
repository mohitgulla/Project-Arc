"""Persistence for the dispatcher: ``routine_runs``, ``routine_events``, ``routine_state``."""

from __future__ import annotations

import datetime as _dt
import enum
import json
import sqlite3
import uuid
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from arc.utils.calendar import ET, now_et
from arc.utils.timestamps import from_db, to_db

if TYPE_CHECKING:
    from collections.abc import Iterable

#: E13.21a: what a scheduled claim is unique over (see :meth:`RoutineRunRepo.claim`).
type ClaimScope = Literal["slot", "chain"]


class RunStatus(enum.StrEnum):
    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"
    SKIPPED = "skipped"


class RoutineRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    job: str
    chain_run_id: str | None = None
    step_index: int = 0
    reason: str
    scheduled_for: _dt.datetime
    started_at: _dt.datetime | None = None
    finished_at: _dt.datetime | None = None
    status: RunStatus
    attempts: int = 1
    inputs_snapshot: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    summary: str | None = None
    error: str | None = None
    event_id: str | None = None  # E6.2d: the routine_events.id an event-triggered run is for
    pid: int | None = None  # E11.2: the process that ran it (os.getpid() at claim)
    heartbeat_at: _dt.datetime | None = None  # E11.2: refreshed by a working ladder


def owner_lock(run_id: str) -> str:
    """E11.2 (D72): the flock an event-triggered run holds while its handler runs.

    Held by the process running it and released by the kernel when that process
    dies, so ``broker.reattach`` tells a live ladder from a dead one by probing it.
    """
    return f"run-{run_id}"


def pid_alive(pid: int | None) -> bool | None:
    """Whether *pid* names a live process on this host (``None`` when unknown)."""
    import os

    if pid is None or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _row(row: sqlite3.Row) -> RoutineRun:
    keys = row.keys()
    return RoutineRun(
        run_id=row["run_id"],
        job=row["job"],
        chain_run_id=row["chain_run_id"],
        step_index=row["step_index"],
        reason=row["reason"],
        scheduled_for=from_db(row["scheduled_for"]),
        started_at=from_db(row["started_at"]) if row["started_at"] else None,
        finished_at=from_db(row["finished_at"]) if row["finished_at"] else None,
        status=RunStatus(row["status"]),
        attempts=row["attempts"],
        inputs_snapshot=json.loads(row["inputs_snapshot"] or "[]"),
        outputs=json.loads(row["outputs"] or "[]"),
        summary=row["summary"],
        error=row["error"],
        event_id=row["event_id"],
        pid=row["pid"] if "pid" in keys else None,
        heartbeat_at=(
            from_db(row["heartbeat_at"]) if "heartbeat_at" in keys and row["heartbeat_at"] else None
        ),
    )


class RoutineRunRepo:
    """``routine_runs``: one row per (job, scheduled slot), or per (job, event) (E6.2d)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def claim(
        self,
        *,
        job: str,
        scheduled_for: _dt.datetime,
        reason: str,
        chain_run_id: str | None = None,
        step_index: int = 0,
        status: RunStatus = RunStatus.RUNNING,
        summary: str | None = None,
        now: _dt.datetime | None = None,
        event_id: str | None = None,
        scope: ClaimScope = "slot",
    ) -> RoutineRun | None:
        """Insert the row for ``(job, scheduled_for)``; ``None`` if it already exists.

        The unique key is what makes a duplicate tick a no-op. An event-triggered
        run (``event_id`` set) is unique per ``(job, event_id)`` instead (migration
        018), so two events created in the same second each get their own run.

        E13.21a: *scope* says what "already exists" means for a scheduled run.
        ``slot`` (default): any row of *job* for *scheduled_for* (one run per slot,
        whichever chain). ``chain`` (a chain step only, ``step_index > 0``): a root
        run of *job* for the slot or a row in the same chain; another chain's row of
        the same step does not count (``broker.execute`` publishes its own chain's
        proposals). The check and the insert are one statement (atomic).
        """
        now = now or now_et()
        run_id = f"run-{uuid.uuid4().hex[:16]}"
        finished = to_db(now) if status is not RunStatus.RUNNING else None
        values = (
            run_id,
            job,
            chain_run_id,
            step_index,
            reason,
            to_db(scheduled_for),
            to_db(now),
            finished,
            status.value,
            summary,
            event_id,
        )
        cols = """INSERT INTO routine_runs
                  (run_id, job, chain_run_id, step_index, reason, scheduled_for,
                   started_at, finished_at, status, summary, event_id)"""
        try:
            with self.conn:
                if event_id is not None:
                    cur = self.conn.execute(
                        f"{cols} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", values
                    )
                else:
                    per_chain = scope == "chain" and step_index > 0 and chain_run_id is not None
                    taken = "(step_index = 0 OR chain_run_id = ?)" if per_chain else "1 = 1"
                    cur = self.conn.execute(
                        f"""{cols} SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                            WHERE NOT EXISTS (
                                SELECT 1 FROM routine_runs
                                WHERE job = ? AND scheduled_for = ? AND event_id IS NULL
                                  AND {taken})""",  # noqa: S608 - fixed SQL, placeholders only
                        (
                            *values,
                            job,
                            to_db(scheduled_for),
                            *((chain_run_id,) if per_chain else ()),
                        ),
                    )
        except sqlite3.IntegrityError:
            return None
        if cur.rowcount != 1:
            return None
        return self.get(run_id)

    def slot_owner(self, job: str, scheduled_for: _dt.datetime) -> RoutineRun | None:
        """E13.21a: the earliest scheduled/manual row of *job* for one slot (any chain)."""
        row = self.conn.execute(
            """SELECT * FROM routine_runs
               WHERE job = ? AND scheduled_for = ? AND event_id IS NULL
               ORDER BY started_at, rowid LIMIT 1""",
            (job, to_db(scheduled_for)),
        ).fetchone()
        return _row(row) if row else None

    def restart(self, run_id: str, *, now: _dt.datetime | None = None) -> RoutineRun:
        """Re-open a failed row for a resume attempt (same slot, attempts + 1)."""
        now = now or now_et()
        with self.conn:
            cur = self.conn.execute(
                """UPDATE routine_runs
                   SET status = 'running', attempts = attempts + 1, started_at = ?,
                       finished_at = NULL, error = NULL
                   WHERE run_id = ? AND status = 'failed'""",
                (to_db(now), run_id),
            )
        if cur.rowcount != 1:
            msg = f"run {run_id} is not in a failed state"
            raise ValueError(msg)
        run = self.get(run_id)
        assert run is not None
        return run

    def set_config_version(self, run_id: str, version: int | None) -> None:
        """D26: record the ``config_changes`` version a run executes under."""
        if version is None:
            return
        with self.conn:
            self.conn.execute(
                "UPDATE routine_runs SET config_version = ? WHERE run_id = ?", (version, run_id)
            )

    def set_pid(self, run_id: str, pid: int, *, now: _dt.datetime) -> None:
        """E11.2 (D72): record the process running *run_id* and its first heartbeat."""
        with self.conn:
            self.conn.execute(
                "UPDATE routine_runs SET pid = ?, heartbeat_at = ? WHERE run_id = ?",
                (pid, to_db(now), run_id),
            )

    def beat(self, run_id: str, now: _dt.datetime) -> None:
        """E11.2 (D72): the run's owner is alive at *now* (a working ladder calls this)."""
        with self.conn:
            self.conn.execute(
                "UPDATE routine_runs SET heartbeat_at = ? WHERE run_id = ? AND status = 'running'",
                (to_db(now), run_id),
            )

    def fail_if_running(self, run_id: str, *, error: str, now: _dt.datetime) -> bool:
        """E11.2: finish a run whose process died as ``failed``; never touches a finished run."""
        with self.conn:
            cur = self.conn.execute(
                """UPDATE routine_runs SET status = 'failed', finished_at = ?, error = ?
                   WHERE run_id = ? AND status = 'running'""",
                (to_db(now), error, run_id),
            )
        return cur.rowcount == 1

    def set_inputs(self, run_id: str, snapshot_ids: Iterable[str]) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE routine_runs SET inputs_snapshot = ? WHERE run_id = ?",
                (json.dumps(list(snapshot_ids)), run_id),
            )

    def finish(
        self,
        run_id: str,
        *,
        status: RunStatus,
        outputs: Iterable[str] = (),
        summary: str | None = None,
        error: str | None = None,
        now: _dt.datetime | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE routine_runs
                   SET status = ?, finished_at = ?, outputs = ?, summary = ?, error = ?
                   WHERE run_id = ?""",
                (
                    status.value,
                    to_db(now or now_et()),
                    json.dumps(list(outputs)),
                    summary,
                    error,
                    run_id,
                ),
            )

    def get(self, run_id: str) -> RoutineRun | None:
        row = self.conn.execute("SELECT * FROM routine_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _row(row) if row else None

    def find(self, job: str, scheduled_for: _dt.datetime) -> RoutineRun | None:
        """The scheduled/manual run of *job* for one slot (event-triggered runs excluded)."""
        row = self.conn.execute(
            "SELECT * FROM routine_runs WHERE job = ? AND scheduled_for = ? AND event_id IS NULL",
            (job, to_db(scheduled_for)),
        ).fetchone()
        return _row(row) if row else None

    def for_event(self, job: str, event_id: str) -> RoutineRun | None:
        """The run of *job* for one event (unique since migration 018), if any."""
        row = self.conn.execute(
            "SELECT * FROM routine_runs WHERE job = ? AND event_id = ?", (job, event_id)
        ).fetchone()
        return _row(row) if row else None

    def chain(self, chain_run_id: str) -> list[RoutineRun]:
        """A chain's runs by step. D56: pre-rename job names read as current ones."""
        from arc.journal import legacy  # noqa: PLC0415 - avoid an import cycle

        rows = self.conn.execute(
            "SELECT * FROM routine_runs WHERE chain_run_id = ? ORDER BY step_index",
            (chain_run_id,),
        ).fetchall()
        cuts = legacy.cutovers(self.conn)
        return [
            r.model_copy(update={"job": legacy.job_name(r.job, r.scheduled_for, cuts)})
            for r in map(_row, rows)
        ]

    def latest_failed_chain(self, root_job: str, day: _dt.date) -> str | None:
        """chain_run_id of *root_job*'s most recent chain on ET *day* with a failed step.

        D56: *root_job* also matches its pre-rename name (``director`` before the cutover).
        """
        from arc.journal.legacy import job_clause  # noqa: PLC0415 - avoid an import cycle

        start = _dt.datetime.combine(day, _dt.time.min, tzinfo=ET)
        end = start + _dt.timedelta(days=1)
        clause, args = job_clause(self.conn, root_job, column="r.job", at_column="r.scheduled_for")
        row = self.conn.execute(
            f"""SELECT r.chain_run_id FROM routine_runs r
               WHERE {clause} AND r.step_index = 0 AND r.chain_run_id IS NOT NULL
                 AND r.scheduled_for >= ? AND r.scheduled_for < ?
                 AND EXISTS (SELECT 1 FROM routine_runs s
                             WHERE s.chain_run_id = r.chain_run_id AND s.status = 'failed')
               ORDER BY r.scheduled_for DESC LIMIT 1""",  # noqa: S608 - placeholders only
            (*args, to_db(start), to_db(end)),
        ).fetchone()
        return row["chain_run_id"] if row else None

    def history(self, *, job: str | None = None, limit: int = 50) -> list[RoutineRun]:
        """Newest runs first. D54/D56: rows written under a pre-rename name are listed
        under the current one (``sweep`` -> ``scalp``, ``director`` -> ``research``)."""
        from arc.journal import legacy  # noqa: PLC0415 - avoid an import cycle

        if job:
            clause, args = legacy.job_clause(self.conn, job)
            rows = self.conn.execute(
                f"""SELECT * FROM routine_runs WHERE {clause}
                   ORDER BY scheduled_for DESC, step_index DESC LIMIT ?""",  # noqa: S608
                (*args, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM routine_runs ORDER BY scheduled_for DESC, step_index DESC LIMIT ?",
                (limit,),
            ).fetchall()
        cuts = legacy.cutovers(self.conn)
        out = [_row(r) for r in rows]
        return [
            r.model_copy(update={"job": legacy.job_name(r.job, r.scheduled_for, cuts)}) for r in out
        ]


class RoutineEvent(BaseModel):
    """One ``routine_events`` row.

    Lifecycle (E6.2d): ``created`` → optionally ``dispatched`` (the D34 ``execute``
    step, or a live tick (E29.4c), claimed it for a Broker subprocess, so the tick's
    drain never fires it) → ``consumed`` (by exactly one run, or by a journaled refusal).
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: _dt.datetime
    dispatched_at: _dt.datetime | None = None
    dispatched_by: str | None = None
    consumed_at: _dt.datetime | None = None
    consumed_by: list[str] = Field(default_factory=list)


def _event(r: sqlite3.Row) -> RoutineEvent:
    return RoutineEvent(
        id=r["id"],
        name=r["name"],
        payload=json.loads(r["payload"]),
        created_at=from_db(r["created_at"]),
        dispatched_at=from_db(r["dispatched_at"]) if r["dispatched_at"] else None,
        dispatched_by=r["dispatched_by"],
        consumed_at=from_db(r["consumed_at"]) if r["consumed_at"] else None,
        consumed_by=json.loads(r["consumed_by"] or "[]"),
    )


class RoutineEventRepo:
    """External events (``approval``, ``halt``, ...) queued for the next tick."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def emit(
        self,
        name: str,
        payload: dict[str, Any] | None = None,
        *,
        now: _dt.datetime | None = None,
    ) -> RoutineEvent:
        ev = RoutineEvent(
            id=f"evt-{uuid.uuid4().hex[:16]}",
            name=name,
            payload=payload or {},
            created_at=now or now_et(),
        )
        with self.conn:
            self.conn.execute(
                "INSERT INTO routine_events (id, name, payload, created_at) VALUES (?, ?, ?, ?)",
                (ev.id, ev.name, json.dumps(ev.payload), to_db(ev.created_at)),
            )
        return ev

    def get(self, event_id: str) -> RoutineEvent | None:
        """One event by id, consumed or not (D34: a spawned Broker reads its own)."""
        r = self.conn.execute("SELECT * FROM routine_events WHERE id = ?", (event_id,)).fetchone()
        return _event(r) if r is not None else None

    def pending(self, *, until: _dt.datetime) -> list[RoutineEvent]:
        """Unconsumed events the tick's drain may fire; never a dispatched one (E6.2d)."""
        rows = self.conn.execute(
            """SELECT * FROM routine_events
               WHERE consumed_at IS NULL AND dispatched_at IS NULL AND created_at <= ?
               ORDER BY created_at, rowid""",
            (to_db(until),),
        ).fetchall()
        return [_event(r) for r in rows]

    def dispatch(self, event_id: str, *, by: str, now: _dt.datetime) -> bool:
        """Claim a pending event for one out-of-band run (D34 ``execute``).

        Atomic: ``True`` only for the caller that moved it from pending to
        dispatched. A dispatched event is invisible to :meth:`pending`.
        """
        with self.conn:
            cur = self.conn.execute(
                """UPDATE routine_events SET dispatched_at = ?, dispatched_by = ?
                   WHERE id = ? AND dispatched_at IS NULL AND consumed_at IS NULL""",
                (to_db(now), by, event_id),
            )
        return cur.rowcount == 1

    def release(self, event_id: str) -> None:
        """Undo :meth:`dispatch` (the spawn failed): back to the tick's drain."""
        with self.conn:
            self.conn.execute(
                """UPDATE routine_events SET dispatched_at = NULL, dispatched_by = NULL
                   WHERE id = ? AND consumed_at IS NULL""",
                (event_id,),
            )

    def dispatched_unconsumed(self) -> list[RoutineEvent]:
        """Every dispatched, not yet consumed event, oldest dispatch first (E6.2e)."""
        rows = self.conn.execute(
            """SELECT * FROM routine_events
               WHERE consumed_at IS NULL AND dispatched_at IS NOT NULL
               ORDER BY dispatched_at, rowid"""
        ).fetchall()
        return [_event(r) for r in rows]

    def stranded(self, *, dispatched_before: _dt.datetime) -> list[RoutineEvent]:
        """Dispatched events whose run never started (E6.2e).

        Stranded = dispatched at or before *dispatched_before*, not consumed, and no
        ``routine_runs`` row carries its id: the spawned Broker died (or never
        started) before it could claim its run.
        """
        rows = self.conn.execute(
            """SELECT * FROM routine_events e
               WHERE e.consumed_at IS NULL AND e.dispatched_at IS NOT NULL
                 AND e.dispatched_at <= ?
                 AND NOT EXISTS (SELECT 1 FROM routine_runs r WHERE r.event_id = e.id)
               ORDER BY e.dispatched_at, e.rowid""",
            (to_db(dispatched_before),),
        ).fetchall()
        return [_event(r) for r in rows]

    def reclaim(self, event_id: str, *, dispatched_at: _dt.datetime) -> bool:
        """Release a stranded dispatch back to the tick's drain (E6.2e).

        Atomic: only while the event is still unconsumed, still carries the same
        dispatch, and no run claimed it in the meantime. ``True`` if released.
        """
        with self.conn:
            cur = self.conn.execute(
                """UPDATE routine_events SET dispatched_at = NULL, dispatched_by = NULL
                   WHERE id = ? AND consumed_at IS NULL AND dispatched_at = ?
                     AND NOT EXISTS (SELECT 1 FROM routine_runs r
                                     WHERE r.event_id = routine_events.id)""",
                (event_id, to_db(dispatched_at)),
            )
        return cur.rowcount == 1

    def consume(self, event_id: str, run_ids: Iterable[str], *, now: _dt.datetime) -> bool:
        """Mark consumed once; ``False`` if it already was (the first consumer wins)."""
        with self.conn:
            cur = self.conn.execute(
                """UPDATE routine_events SET consumed_at = ?, consumed_by = ?
                   WHERE id = ? AND consumed_at IS NULL""",
                (to_db(now), json.dumps(list(run_ids)), event_id),
            )
        return cur.rowcount == 1


class RoutineStateRepo:
    """Small key/value store for dispatcher cursors and heartbeat state."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def get(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM routine_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set(self, key: str, value: str, *, now: _dt.datetime | None = None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO routine_state (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                  updated_at = excluded.updated_at""",
                (key, value, to_db(now or now_et())),
            )

    def delete(self, key: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM routine_state WHERE key = ?", (key,))

    def get_time(self, key: str) -> _dt.datetime | None:
        val = self.get(key)
        return from_db(val) if val else None

    def set_time(self, key: str, value: _dt.datetime) -> None:
        self.set(key, to_db(value))
