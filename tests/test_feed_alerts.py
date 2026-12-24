"""E2.5c: broker flags survive an Alpaca outage, and dead data sources raise alerts."""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING, Any

import pytest

from arc.context.ttl import to_db
from arc.data.oi import OiHealth
from arc.monitoring import alerts, checks
from arc.routines.config import load_routines
from arc.routines.runs import RoutineStateRepo
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.universe.config import SymbolMasterConfig
from arc.universe.master import SymbolMaster, load_symbol_master, refresh_symbol_master
from arc.universe.tiers import Tier, TierMember, UniverseTierPayload
from arc.universe.trending import InputResult, _empty_reason, eligible
from arc.utils.calendar import ET

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from pathlib import Path

DAY1 = dt.date(2026, 12, 22)
DAY2 = dt.date(2026, 12, 23)
NOW = dt.datetime(2026, 12, 23, 17, 0, tzinfo=ET)  # after Wednesday's close
ROUTINES = load_routines()


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


def _at(day: dt.date, hour: int) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour), tzinfo=ET)


# ---------------------------------------------------------------------------
# symbol master
# ---------------------------------------------------------------------------

SEC = [
    {"ticker": t, "name": t, "cik": i, "exchange": "Nasdaq"}
    for i, t in enumerate(("NVDA", "MU", "NEW"), 1)
]


def _asset(sym: str, *, options: bool = True) -> dict[str, Any]:
    return {
        "symbol": sym,
        "name": sym,
        "tradable": True,
        "status": "active",
        "exchange": "NASDAQ",
        "attributes": ["has_options"] if options else [],
    }


def _refresh(
    tmp_path: Path,
    alpaca: Callable[[], Any],
    now: dt.datetime = NOW,
    sec: list[dict[str, Any]] = SEC,
) -> SymbolMaster:
    cfg = SymbolMasterConfig(cache=str(tmp_path / "m.json"))
    return refresh_symbol_master(
        cfg, user_agent="t", now=now, sec_fetcher=lambda: sec, alpaca_fetcher=alpaca
    )


def _down() -> Any:
    raise ConnectionError("no route")


@pytest.mark.parametrize("bad", [_down, list, lambda: [_asset("NVDA", options=False)]])
def test_alpaca_outage_keeps_prior_flags(tmp_path: Path, bad: Callable[[], Any]) -> None:
    listed = [_asset("NVDA"), _asset("MU"), _asset("SPY")]
    good = _refresh(tmp_path, lambda: listed, sec=SEC[:2])  # NEW is not at the SEC yet
    assert good.optionable == 3 and good.broker_current
    later = NOW + dt.timedelta(days=7)
    kept = _refresh(tmp_path, bad, later)
    assert kept.optionable == 3 and not kept.broker_current
    assert kept.broker_date is not None and kept.broker_date.date() == NOW.date()
    assert kept.symbols["NVDA"].options is True and kept.symbols["SPY"].options is True
    assert kept.symbols["NEW"].options is None  # never guessed
    cached = load_symbol_master(
        SymbolMasterConfig(cache=str(tmp_path / "m.json")),
        user_agent="t",
        now=later,
        fetch_if_missing=False,
    )
    assert cached == kept
    res = checks.symbol_master(kept)
    assert res.severity == "degraded" and "2026-12-23" in res.findings[0].message
    assert _refresh(tmp_path, lambda: [_asset("MU")], later).broker_current  # recovers


def test_first_build_without_alpaca_is_sec_only_and_alerts(tmp_path: Path) -> None:
    m = _refresh(tmp_path, _down)
    assert set(m.symbols) == {"NVDA", "MU", "NEW"} and m.optionable == 0
    res = checks.symbol_master(m)
    assert res.severity == "failed" and "0 optionable" in res.findings[0].message
    assert checks.symbol_master(None).severity == "ok"


def test_unknown_flag_and_not_optionable_are_different_reasons(tmp_path: Path) -> None:
    m = _refresh(tmp_path, _down)
    assert eligible("NVDA", m) == "broker option flag unknown"
    m = _refresh(tmp_path, lambda: [_asset("MU")])
    assert eligible("NVDA", m) == "no listed options at the broker"


# ---------------------------------------------------------------------------
# alerts: each opens once and clears
# ---------------------------------------------------------------------------


def _run_row(
    conn: sqlite3.Connection, job: str, at: dt.datetime, status: str = "ok", summary: str = ""
) -> None:
    conn.execute(
        "INSERT INTO routine_runs (run_id, job, reason, scheduled_for, status, summary) "
        "VALUES (?, ?, 'schedule', ?, ?, ?)",
        (f"{job}-{at.isoformat()}", job, to_db(at), status, summary),
    )


_N = iter(range(10_000))


def _entry(
    conn: sqlite3.Connection, kind: str, at: dt.datetime, subject: str = "x", payload: str = "{}"
) -> None:
    conn.execute(
        "INSERT INTO context_entries (id, kind, subject, schema_version, produced_by, payload, "
        "valid_from, created_at) VALUES (?, ?, ?, 1, 't', ?, ?, ?)",
        (f"e{next(_N)}", kind, subject, payload, to_db(at), to_db(at)),
    )


def _opens_once_then_clears(
    conn: sqlite3.Connection,
    check: Callable[[dt.datetime], checks.CheckResult],
    fix: Callable[[], None],
    key: str,
) -> str:
    n = alerts.RecordingOpsNotifier()
    first = alerts.apply(conn, [check(NOW)], now=NOW, correlation={}, notifier=n)
    assert [a.key for a in first.opened] == [key]
    again = NOW + dt.timedelta(minutes=5)
    out = alerts.apply(conn, [check(again)], now=again, correlation={}, notifier=n)
    assert out.opened == [] and out.resolved == [] and len(n.posts) == 1
    fix()
    later = NOW + dt.timedelta(minutes=10)
    out = alerts.apply(conn, [check(later)], now=later, correlation={}, notifier=n)
    assert [a.key for a in out.resolved] == [key]
    assert len(n.posts) == 2
    return n.posts[0] + n.posts[1]


def test_silent_source_part(conn: sqlite3.Connection) -> None:
    _run_row(conn, "options_fast", _at(DAY2, 10))
    _entry(conn, "exchange_volume", _at(DAY2, 10))
    _entry(conn, "chain_snapshot", _at(DAY1, 10))
    text = _opens_once_then_clears(
        conn,
        lambda now: checks.source_parts(conn, ROUTINES, now),
        lambda: _entry(conn, "chain_snapshot", NOW),
        "feed:part:options_fast:chain_snapshot",
    )
    assert "chain_snapshot" in text and "writing again" in text


def test_source_part_waits_for_a_full_session(conn: sqlite3.Connection) -> None:
    _run_row(conn, "options_fast", _at(DAY2, 10))
    assert checks.source_parts(conn, ROUTINES, _at(DAY2, 12)).severity == "ok"
    assert checks.source_parts(conn, ROUTINES, NOW).severity == "failed"


def _health(conn: sqlite3.Connection, known: int) -> None:
    h = OiHealth(
        at=NOW.isoformat(),
        asked=dict.fromkeys(("NVDA", "MU", "SOFI"), 6),
        known=dict.fromkeys(("NVDA", "MU", "SOFI"), known),
        error=None if known else "RobinhoodAuthError: login needed",
    )
    RoutineStateRepo(conn).set("oi_health:screen", json.dumps(h.model_dump()), now=NOW)


def test_open_interest_unknown(conn: sqlite3.Connection) -> None:
    assert checks.oi_coverage(conn, NOW).severity == "ok"  # nothing recorded yet
    _health(conn, 0)
    text = _opens_once_then_clears(
        conn,
        lambda now: checks.oi_coverage(conn, now),
        lambda: _health(conn, 6),
        "feed:oi:screen",
    )
    assert "3/3 names" in text and "login needed" in text


def _tier(conn: sqlite3.Connection, day: dt.date, names: dict[str, list[dt.date]]) -> None:
    members = [
        TierMember(
            ticker=t, tier=Tier.TRENDING, rank=i, source="reddit", reason="r", as_of=day, runs=runs
        )
        for i, (t, runs) in enumerate(names.items(), 1)
    ]
    p = UniverseTierPayload(
        tier=Tier.TRENDING, fetched_at=_at(day, 7).isoformat(), source="reddit", members=members
    )
    _entry(conn, "universe_tier", _at(day, 7), "trending", p.model_dump_json())


def test_empty_tier_two_sessions(conn: sqlite3.Connection) -> None:
    _run_row(conn, "universe.trending", _at(DAY1, 7))
    _tier(conn, DAY1, {"OLD": [dt.date(2026, 12, 21)]})  # carried over, not admitted
    assert checks.tier_admissions(conn, ROUTINES, NOW).severity == "ok"  # one session only
    _run_row(conn, "universe.trending", _at(DAY2, 7), "failed")
    text = _opens_once_then_clears(
        conn,
        lambda now: checks.tier_admissions(conn, ROUTINES, now),
        lambda: _tier(conn, DAY2, {"NVDA": [DAY2]}),
        "feed:tier:trending",
    )
    assert "admitted 0 names" in text


def test_halted_tier_is_not_judged(conn: sqlite3.Connection) -> None:
    for d in (dt.date(2026, 12, 18), dt.date(2026, 12, 21)):
        _run_row(conn, "scout", _at(d, 6))
    assert checks.tier_admissions(conn, ROUTINES, NOW).severity == "degraded"
    _run_row(conn, "scout", _at(DAY2, 6), "skipped", "halted: drawdown")
    res = checks.tier_admissions(conn, ROUTINES, NOW)
    assert res.severity == "ok" and "discovery halted" in res.summary


def test_symbol_master_alert_opens_and_clears(conn: sqlite3.Connection, tmp_path: Path) -> None:
    box = [_refresh(tmp_path, _down)]
    text = _opens_once_then_clears(
        conn,
        lambda _: checks.symbol_master(box[0]),
        lambda: (
            box.append(box.pop()) or box.__setitem__(0, _refresh(tmp_path, lambda: [_asset("MU")]))
        ),  # type: ignore[func-returns-value]
        "feed:symbol_master",
    )
    assert "arc universe refresh" in text


def test_empty_input_says_why() -> None:
    res = InputResult(name="reddit", type="reddit", status="empty", count=3)
    res.dropped = {"A": "broker option flag unknown", "B": "broker option flag unknown", "C": "x"}
    assert _empty_reason(res) == "3 rows, 2 broker option flag unknown, 1 x"
    assert _empty_reason(InputResult("r", "r", "empty")) == "0 rows, none usable"
