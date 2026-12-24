"""D145: the red-main watch posts once per red run, on recovery, and when nightlies stop."""

from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parent.parent / "hermes" / "ci" / "arc_ci_watch.py"
_spec = importlib.util.spec_from_file_location("arc_ci_watch", SCRIPT)
assert _spec and _spec.loader
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)

NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.UTC)


def _run(i: int, conclusion: str, status: str = "completed", hours_ago: int = 1) -> dict[str, Any]:
    at = (NOW - dt.timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "databaseId": i, "status": status, "conclusion": conclusion, "createdAt": at,
        "url": f"https://x/{i}", "displayTitle": "t",
    }  # fmt: skip


FRESH = [_run(90, "success", hours_ago=3)]


def _assess(
    runs: list[dict[str, Any]],
    prev: dict[str, Any],
    nightly: list[dict[str, Any]] = FRESH,
    now: dt.datetime = NOW,
) -> tuple[list[str], dict[str, Any]]:
    return watch.assess("CI", runs, nightly, prev, now)


def test_green_is_silent() -> None:
    assert _assess([_run(1, "success")], {})[0] == []


def test_red_posts_once_per_run_then_recovery() -> None:
    out, st = _assess([_run(2, "failure"), _run(1, "success")], {})
    assert len(out) == 1 and "red" in out[0] and "https://x/2" in out[0]
    assert _assess([_run(2, "failure")], st)[0] == []
    out, st = _assess([_run(3, "timed_out"), _run(2, "failure")], st)
    assert len(out) == 1 and "https://x/3" in out[0]
    out, st = _assess([_run(4, "success"), _run(3, "timed_out")], st)
    assert len(out) == 1 and "green again" in out[0]
    assert _assess([_run(4, "success")], st)[0] == []


def test_running_and_cancelled_runs_do_not_change_the_answer() -> None:
    red = _run(2, "failure")
    _, st = _assess([red], {})
    out, st = _assess([_run(4, "", status="in_progress"), _run(3, "cancelled"), red], st)
    assert out == [] and st["red"] == 2


def test_missing_nightly_runs_are_reported_once() -> None:
    ok, old = [_run(1, "success")], [_run(80, "success", hours_ago=31)]
    out, st = _assess(ok, {}, old)
    assert len(out) == 1 and "no nightly run" in out[0]
    assert _assess(ok, st, old)[0] == []
    assert _assess(ok, st, FRESH)[1]["stale"] is False


def test_a_new_install_waits_before_calling_nightlies_missing() -> None:
    ok = [_run(1, "success")]
    out, st = _assess(ok, {}, [])
    assert out == []
    assert _assess(ok, st, [], NOW + dt.timedelta(hours=29))[0] == []
    assert len(_assess(ok, st, [], NOW + dt.timedelta(hours=31))[0]) == 1
