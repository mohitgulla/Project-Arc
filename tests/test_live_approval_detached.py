"""E29.4c (D142): a clicked live approval is worked in its own Broker process.

The live tick claims the event and spawns ``arc routines run broker --event <id>`` (the
D34 path), so a ladder waiting for the owner's in-app approval never holds exits, monitor
or kill switches. Paper keeps the inline run. No test here talks to a broker.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest

from arc.broker.ladder_job import LAPSED_NOT_STARTED, broker_command
from arc.gate import proposal_hash
from arc.routines.config import RoutinesConfig, load_routines
from arc.routines.dispatcher import Dispatcher
from arc.routines.handlers import JobContext, JobResult, RunEnv
from arc.routines.heartbeat import RecordingNotifier
from arc.routines.runs import RoutineEventRepo, RoutineRunRepo
from arc.store.db import connect
from arc.store.identity import write_store_env
from arc.store.migrate import migrate
from tests.test_event_dispatch_e62d import NOW, _seed, margin

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Mapping, Sequence

GRACE = dt.timedelta(minutes=10)
ENV = RunEnv(db_path="live-test.db", slack=False)  # argv only, never opened


class Spawner:
    """Records the argv; ``fail`` makes the spawn raise."""

    def __init__(self) -> None:
        self.argv: list[list[str]] = []
        self.fail = False

    def __call__(self, argv: Sequence[str], env: Mapping[str, str] | None = None) -> int:
        if self.fail:
            msg = "no more processes"
            raise OSError(msg)
        self.argv.append(list(argv))
        return 4242


def _store(env: str) -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    write_store_env(c, env, NOW)
    return c


@pytest.fixture
def live() -> sqlite3.Connection:
    return _store("live")


def _dispatcher(
    conn: sqlite3.Connection,
    ladders: list[str],
    spawner: Any,
    *,
    halted: list[bool] | None = None,
    monitor: list[dt.datetime] | None = None,
) -> Dispatcher:
    flag = halted if halted is not None else [False]
    personas: dict[str, Any] = {"broker": {"trigger": "approval", "llm": False}}
    if monitor is not None:
        personas["monitor"] = {"every": "10m", "days": "trading", "llm": False}

    def ladder(ctx: JobContext) -> JobResult:
        assert ctx.event is not None
        ladders.append(str(ctx.event.payload["proposal_hash"]))
        return JobResult(summary="worked")

    def tick_monitor(ctx: JobContext) -> JobResult:
        assert monitor is not None
        monitor.append(ctx.now)
        return JobResult(summary="ok")

    return Dispatcher(
        conn,
        RoutinesConfig.model_validate({"personas": personas}),
        handlers={"broker": ladder, "monitor": tick_monitor},
        notifier=RecordingNotifier(),
        is_halted=lambda: flag[0],
        settings_factory=lambda: margin(),
        run_env=ENV,
        spawner=spawner,
    )


def _click(conn: sqlite3.Connection, tag: str = "a", ttl: float | None = None) -> tuple[str, str]:
    """An approved proposal's queued event: ``(event id, proposal hash)``."""
    ph = proposal_hash(_seed(conn, tag))
    if ttl is not None:
        with conn:
            conn.execute("UPDATE proposals SET expires_at = ?", (_min(ttl).isoformat(),))
    return RoutineEventRepo(conn).emit("approval", {"proposal_hash": ph}, now=NOW).id, ph


def _broker(report: Any) -> list[str]:
    return [o.status for o in report.outcomes if o.job == "broker"]


def _min(n: float) -> dt.datetime:
    return NOW + dt.timedelta(minutes=n)


def test_live_tick_spawns_the_ladder_and_returns(live: sqlite3.Connection) -> None:
    ladders: list[str] = []
    sp = Spawner()
    ev_id, _ = _click(live)
    claimed: list[bool] = []

    def spawn(argv: Sequence[str], env: Mapping[str, str] | None = None) -> int:
        got = RoutineEventRepo(live).get(ev_id)
        claimed.append(got is not None and got.dispatched_at is not None)
        return sp(argv, env)

    report = _dispatcher(live, ladders, spawn).tick(_min(1), since=NOW)
    assert _broker(report) == ["spawned"] and ladders == []  # no ladder in this process
    assert claimed == [True]  # claimed before the spawn
    assert sp.argv == [broker_command(ENV, ev_id)]
    ev = RoutineEventRepo(live).get(ev_id)
    assert ev is not None and ev.dispatched_by == "tick" and ev.consumed_at is None


def test_argv_parses_back_to_the_event() -> None:
    from arc.cli import _make_parser

    argv = broker_command(ENV, "evt-1")
    args = _make_parser().parse_args(argv[argv.index("routines") :])
    assert (args.job, args.event) == ("broker", "evt-1")
    assert args.chain_run_id is None and args.parent_run_id is None


def test_one_ladder_per_event_while_ticks_go_on(live: sqlite3.Connection) -> None:
    """The child waits past the grace: monitor keeps its slots, no second ladder starts."""
    ladders: list[str] = []
    monitor: list[dt.datetime] = []
    sp = Spawner()
    d = _dispatcher(live, ladders, sp, monitor=monitor)
    ev_id, _ = _click(live)
    d.tick(_min(1), since=NOW)
    d.tick(_min(2))  # the child has not claimed its run yet
    assert len(sp.argv) == 1
    RoutineRunRepo(live).claim(
        job="broker", scheduled_for=_min(2), reason="event:approval", now=_min(2), event_id=ev_id
    )
    before = len(monitor)
    for m in (11, 21):
        r = d.tick(_min(m))
        assert r.reclaimed == 0 and _broker(r) == []
    assert len(monitor) == before + 2
    # A replayed child for the same event is a duplicate, not a second ladder.
    ev = RoutineEventRepo(live).get(ev_id)
    assert ev is not None
    assert [o.status for o in d.run_event("broker", ev, now=_min(22))] == ["duplicate"]
    assert len(sp.argv) == 1 and ladders == []


def test_the_child_runs_and_consumes_the_event(live: sqlite3.Connection) -> None:
    ladders: list[str] = []
    d = _dispatcher(live, ladders, Spawner())
    ev_id, ph = _click(live)
    d.tick(_min(1), since=NOW)
    ev = RoutineEventRepo(live).get(ev_id)
    assert ev is not None
    (o,) = d.run_event("broker", ev, now=_min(1.1))
    assert o.status == "ok" and ladders == [ph]
    got = RoutineEventRepo(live).get(ev_id)
    assert got is not None and got.consumed_by == [o.run_id]


def test_two_clicks_get_one_process_each(live: sqlite3.Connection) -> None:
    sp = Spawner()
    d = _dispatcher(live, [], sp)
    a, b = _click(live, "a")[0], _click(live, "b")[0]
    assert _broker(d.tick(_min(1), since=NOW)) == ["spawned", "spawned"]
    assert sp.argv == [broker_command(ENV, a), broker_command(ENV, b)]


def test_halted_approval_is_deferred_then_spawned(live: sqlite3.Connection) -> None:
    halted = [True]
    sp = Spawner()
    d = _dispatcher(live, [], sp, halted=halted)
    ev_id, _ = _click(live, ttl=20)
    assert _broker(d.tick(_min(1), since=NOW)) == ["deferred"] and sp.argv == []
    halted[0] = False  # !resume inside the TTL
    assert _broker(d.tick(_min(2))) == ["spawned"] and len(sp.argv) == 1
    # A halt that lands before the child starts hands the event back to the drain.
    halted[0] = True
    ev = RoutineEventRepo(live).get(ev_id)
    assert ev is not None
    assert [o.status for o in d.run_event("broker", ev, now=_min(2.1))] == ["deferred"]
    assert _broker(d.tick(_min(3))) == ["deferred"] and len(sp.argv) == 1


def test_failed_spawn_leaves_the_event_retryable(live: sqlite3.Connection) -> None:
    ladders: list[str] = []
    sp = Spawner()
    sp.fail = True
    d = _dispatcher(live, ladders, sp)
    ev_id, _ = _click(live, ttl=20)
    assert _broker(d.tick(_min(1), since=NOW)) == ["failed"] and ladders == []
    ev = RoutineEventRepo(live).get(ev_id)
    assert ev is not None and ev.dispatched_at is None and ev.consumed_at is None
    sp.fail = False
    assert _broker(d.tick(_min(2))) == ["spawned"]
    assert len(sp.argv) == 1 and ladders == []


def test_spawn_still_failing_past_the_ttl_lapses(live: sqlite3.Connection) -> None:
    sp = Spawner()
    sp.fail = True
    d = _dispatcher(live, [], sp)
    ev_id, ph = _click(live, ttl=5)
    assert _broker(d.tick(_min(6), since=NOW)) == ["failed", "skipped"]
    row = live.execute(
        "SELECT reason_text FROM decisions WHERE proposal_hash = ? AND stage = 'order'", (ph,)
    ).fetchone()
    assert row["reason_text"] == LAPSED_NOT_STARTED
    ev = RoutineEventRepo(live).get(ev_id)
    assert ev is not None and ev.consumed_at is not None


def test_child_that_never_started_is_reclaimed_and_respawned(live: sqlite3.Connection) -> None:
    ladders: list[str] = []
    sp = Spawner()
    d = _dispatcher(live, ladders, sp)
    _click(live, ttl=20)
    d.tick(_min(1), since=NOW)
    r = d.tick(_min(1) + GRACE)
    assert r.reclaimed == 1 and _broker(r) == ["spawned"]
    assert len(sp.argv) == 2 and ladders == []


@pytest.mark.parametrize(("env", "spawns"), [("paper", True), ("live", False)])
def test_paper_and_spawnerless_runs_stay_inline(env: str, spawns: bool) -> None:
    conn = _store(env)
    ladders: list[str] = []
    sp = Spawner()
    d = _dispatcher(conn, ladders, sp if spawns else None)
    _, ph = _click(conn)
    assert _broker(d.tick(_min(1), since=NOW)) == ["ok"] and ladders == [ph]
    assert sp.argv == []


def test_shipped_config_starts_only_the_broker_on_approval() -> None:
    """A second job on ``approval`` would put live ladders back inside the tick."""
    assert [r.run for r in load_routines().triggers_for("approval")] == ["broker"]
