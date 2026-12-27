"""E29.12 (D143): ``market_movers`` and ``retail_sentiment`` are paused, not deleted."""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING

import pytest

from arc.cli import main
from arc.config import ArcSettings
from arc.control import cards
from arc.control.effective import effective_routines
from arc.control.registry import lookup
from arc.control.service import ControlService
from arc.monitoring import checks
from arc.monitoring.store import HeartbeatRepo
from arc.routines.config import CONTEXT_SWITCH_SOURCES, load_routines
from arc.routines.dispatcher import Dispatcher
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET
from tests.test_tower_universe_e148 import NOW as TOWER_NOW
from tests.test_tower_universe_e148 import _seed

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

    from arc.routines.config import RoutinesConfig

PAUSED = {"market_movers", "retail_sentiment"}
DAY = dt.datetime(2026, 9, 28, tzinfo=ET)  # a Monday session
NOW = DAY.replace(hour=16, minute=30)
OWNER = "U0OWNER"
ON = {("sources", job, "enabled"): True for job in PAUSED}


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


def _planned(conn: sqlite3.Connection, routines: RoutinesConfig) -> set[str]:
    d = Dispatcher(conn, routines, is_halted=lambda: False)
    out: set[str] = set()
    for h, m in ((5, 45), (10, 0), (12, 30)):
        at = DAY.replace(hour=h, minute=m)
        out |= {x.job for x in d.plan(at, since=at - dt.timedelta(minutes=5))}
    return out


def _judged(conn: sqlite3.Connection, routines: RoutinesConfig) -> set[str]:
    """Jobs the missed-window and slot-coverage checks report after a day with no runs."""
    found = [
        *checks.missed_windows(conn, routines, routines.monitoring, NOW).findings,
        *checks.slot_coverage(conn, routines, routines.monitoring, NOW).findings,
    ]
    return {str(f.detail["job"]) for f in found}


def test_dispatcher_plans_neither_job_and_reenabling_is_config_only(
    conn: sqlite3.Connection,
) -> None:
    shipped = load_routines()
    assert set(shipped.sources) >= PAUSED  # kept in the file
    assert not PAUSED & set(shipped.jobs())
    assert not PAUSED & _planned(conn, shipped)
    assert {"retail_buzz", "universe.trending"} <= set(shipped.jobs())
    assert _planned(conn, load_routines(overrides=ON)) >= PAUSED


def test_no_health_alert_for_paused_jobs(conn: sqlite3.Connection) -> None:
    HeartbeatRepo(conn).record("tick", "ok", at=DAY.replace(hour=5))
    shipped = _judged(conn, load_routines())
    assert shipped and not PAUSED & shipped
    assert _judged(conn, load_routines(overrides=ON)) >= PAUSED  # the checks do see them


# -- a context switch on while its job is paused --------------------------------------


@pytest.mark.parametrize(("flag", "job"), sorted(CONTEXT_SWITCH_SOURCES.items()))
def test_switch_on_with_paused_job_warns(conn: sqlite3.Connection, flag: str, job: str) -> None:
    key = f"personas.{flag}"
    assert f"routines.{job}.enabled" in lookup(key).description
    assert load_routines().paused_inputs() == []

    base = ArcSettings(_env_file=None, approver_slack_user_ids=[OWNER])  # type: ignore[call-arg]
    svc = ControlService(conn, base=base, now=lambda: NOW)
    staged = svc.set(key, "on", actor=OWNER, source="slack")
    assert staged.pending is not None
    done = svc.confirm(staged.pending.code, actor=OWNER, source="slack")
    assert done.outcome == "applied"
    for r in (staged, done):
        (warning,) = r.as_json()["warnings"]
        assert key in warning and f"routines.{job}.enabled on" in warning
        assert warning in cards.change_card(r).text
    assert [p.job for p in effective_routines(conn).paused_inputs()] == [job]

    # an unrelated change does not repeat it; the named fix clears it
    other = svc.set("routines.retail_buzz.enabled", "off", actor=OWNER, source="slack")
    assert other.outcome in ("applied", "pending") and "warnings" not in other.as_json()
    fix = svc.set(f"routines.{job}.enabled", "on", actor=OWNER, source="slack")
    if fix.pending is not None:
        fix = svc.confirm(fix.pending.code, actor=OWNER, source="slack")
    assert fix.outcome == "applied" and "warnings" not in fix.as_json()
    effective = effective_routines(conn)
    assert effective.paused_inputs() == [] and job in effective.jobs()


def test_validate_command_prints_the_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from arc.routines.config import DEFAULT_ROUTINES_PATH

    assert main(["routines", "validate"]) == 0
    assert "WARNING" not in capsys.readouterr().out
    for name in ("routines.yaml", "strategy.yaml"):
        text = DEFAULT_ROUTINES_PATH.with_name(name).read_text()
        off = "scalp_movers_context:\n  enabled: off"
        (tmp_path / name).write_text(text.replace(off, off[:-3] + "on"))
    assert main(["routines", "validate", "--config", str(tmp_path / "routines.yaml")]) == 0
    out = capsys.readouterr().out
    assert "WARNING: personas.scalp_movers_context" in out
    assert "routines.market_movers.enabled on" in out


# -- Tower ----------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [True, False])
def test_tower_shows_no_sentiment_while_paused(tmp_path: Path, stored: bool) -> None:
    from fastapi.testclient import TestClient

    from arc.tower.api import create_app

    db = _seed(tmp_path)  # holds two unexpired readings
    if not stored:
        c = connect(db)
        c.execute("DROP TRIGGER IF EXISTS context_entries_no_delete")
        c.execute("DELETE FROM context_entries WHERE kind = 'retail_sentiment'")
        c.commit()
        c.close()
    with TestClient(create_app(db, clock=lambda: TOWER_NOW)) as client:
        uni = client.get("/api/ops/universe")
        src = client.get("/api/ops/sources")
    assert uni.status_code == src.status_code == 200
    rows = json.loads(uni.text)["active"]
    assert rows
    fields = ("sentiment", "sentiment_bull_pct", "sentiment_tagged", "sentiment_age_s")
    assert all(r[f] is None for r in rows for f in fields)
    assert not any(f'"{job}"' in src.text for job in PAUSED)
