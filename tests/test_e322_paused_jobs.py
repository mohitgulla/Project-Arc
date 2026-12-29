"""E32.2: the jobs the SPY rebuild does not need are paused; the kept ones serve the ETFs."""

from __future__ import annotations

import datetime as dt
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from arc.book.gate_inputs import gate_earnings
from arc.config import ArcSettings
from arc.context.store import ContextStore
from arc.ingest import options_data
from arc.live_plan import load_live_inputs
from arc.monitoring import checks
from arc.monitoring.store import HeartbeatRepo
from arc.routines import handlers
from arc.routines.config import REPO_ROOT, load_routines
from arc.routines.dispatcher import Dispatcher
from arc.routines.handlers import JobContext, JobResult
from arc.routines.runs import RoutineRunRepo, RoutineStateRepo
from arc.routines.scorecard import report_path
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET
from tests.old_loop import load_unpaused

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

ETFS = ["SPY", "QQQ", "IWM"]
KEPT = {
    "vol_term", "macro_calendar", "iv.record", "iv.backfill", "ex_dividend", "index.spreads",
    "symbols", "history.topup", "monitor", "positions.evaluate", "broker", "broker.reattach",
    "broker.reconcile", "reconcile.intraday", "scorecard", "store.backup",
}  # fmt: skip
PAUSED = {
    "rss", "edgar", "ticker_news", "youtube.briefs", "retail_buzz", "universe.trending",
    "universe.momentum", "finnhub.insider", "finnhub.recs", "finnhub.fundamentals",
    "finnhub.earnings_history", "earnings", "earnings.robinhood", "betas", "levels",
    "options_fast", "options_daily", "vix_futures", "market_health", "ml.refresh", "ml.retrain",
    "backtest.recon", "backtest.studies", "experiments.evaluate", "scout", "scout.rescreen",
    "scalp", "research",
    "market_movers", "retail_sentiment",  # paused earlier (E29.12)
}  # fmt: skip
DAY = dt.datetime(2026, 12, 28, tzinfo=ET)  # a Monday session


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = connect(tmp_path / "arc.db")
    migrate(c)
    return c


def _ctx(conn: sqlite3.Connection, job: str, now: dt.datetime) -> JobContext:
    routines = load_routines()
    found = routines.job(job)
    assert found is not None
    kind, spec = found
    return JobContext(
        job=job,
        kind=kind,
        spec=spec,
        run_id="run-e322",
        chain_run_id=None,
        scheduled_for=now,
        now=now,
        conn=conn,
        snapshot=ContextStore(conn).snapshot(now),
        routines=routines,
        settings_factory=lambda: ArcSettings(_env_file=None),  # type: ignore[call-arg]
    )


def test_every_job_is_kept_or_paused_and_live_inputs_lists_each_once() -> None:
    r = load_routines()
    assert set(r.jobs()) == KEPT
    assert {*r.sources, *r.personas} == KEPT | PAUSED
    j = load_live_inputs().jobs
    listed = [*j.copy_, *j.fill, *j.run, *j.never]
    assert sorted(listed) == sorted(KEPT | PAUSED)


def test_each_pause_has_a_reason() -> None:
    text = (REPO_ROOT / "config" / "routines.yaml").read_text()
    assert len(re.findall(r"# PAUSED \(E32\.2\): \S", text)) == 28


def test_a_week_of_ticks_runs_only_the_kept_jobs(conn: sqlite3.Connection) -> None:
    ran: list[str] = []

    def handler(ctx: JobContext) -> JobResult:
        ran.append(ctx.job)
        return JobResult(summary="ok")

    routines = load_routines()
    fakes = dict.fromkeys([*KEPT, *PAUSED, *handlers.BUILTIN_HANDLERS], handler)
    d = Dispatcher(conn, routines, handlers=fakes, is_halted=lambda: False)
    for day in (0, 1, 4):  # Mon, Tue, and Fri = Jan 1, a holiday
        for h, m in ((5, 30), (6, 20), (7, 20), (9, 50), (10, 0), (15, 50), (16, 30), (18, 30)):
            d.tick(DAY + dt.timedelta(days=day, hours=h, minutes=m))
    steps = {"exits.mandatory", "broker.execute"}  # the position chain
    assert ran and set(ran) <= KEPT | steps
    assert {"symbols", "ex_dividend", "iv.record", "monitor", "broker.reconcile"} <= set(ran)


# -- alerts ---------------------------------------------------------------------------


def test_paused_jobs_raise_no_missed_or_stuck_alert(conn: sqlite3.Connection) -> None:
    shipped, before = load_routines(), load_unpaused()
    ms = shipped.monitoring
    now = DAY.replace(hour=17)
    HeartbeatRepo(conn).record("tick", "ok", at=DAY.replace(hour=1))
    runs = RoutineRunRepo(conn)
    at = now - dt.timedelta(days=5)
    dead = runs.claim(job="ml.retrain", scheduled_for=at, reason="schedule", now=at)
    kept = runs.claim(job="monitor", scheduled_for=at, reason="schedule", now=at)
    assert dead is not None and kept is not None

    def judged(r: Any) -> set[str]:
        missed = checks.missed_windows(conn, r, ms, now).findings
        slots = checks.slot_coverage(conn, r, ms, now).findings
        return {str(f.detail["job"]) for f in (*missed, *slots)}

    def stuck(r: Any) -> set[str]:
        return {f.key for f in checks.stuck_runs(conn, ms, now, r).findings}

    assert judged(before) & PAUSED  # the checks do see them when they are on
    assert judged(shipped) and not judged(shipped) & PAUSED
    assert stuck(before) == {f"stuck:{dead.run_id}", f"stuck:{kept.run_id}"}
    assert stuck(shipped) == {f"stuck:{kept.run_id}"}


def test_paused_jobs_raise_no_coverage_alert(conn: sqlite3.Connection) -> None:
    from arc.data.oi import OI_HEALTH_KEY, OiHealth

    r, now = load_routines(), DAY.replace(hour=17)
    results = [
        checks.earnings_coverage(conn, r, r.monitoring, now, ["NVDA"]),
        checks.momentum_coverage(conn, r, now, stale_after_days=40),
        checks.scout_coverage(conn, r, now),
        checks.source_parts(conn, r, now),
        checks.earnings_robinhood(conn, r, now),
        checks.tier_admissions(conn, r, now),
    ]
    assert [x.name for x in results if x.findings] == []

    bad = OiHealth(at=now.isoformat(), asked={"NVDA": 4}, unknown={"NVDA": 4})
    for scope in ("screen", "scan"):
        RoutineStateRepo(conn).set(f"{OI_HEALTH_KEY}{scope}", bad.model_dump_json(), now=now)
    assert len(checks.oi_coverage(conn, now, load_unpaused()).findings) == 2
    assert checks.oi_coverage(conn, now, r).findings == ()


# -- the kept jobs still serve SPY, QQQ and IWM ------------------------------------------


def test_iv_and_dividend_jobs_name_the_etfs() -> None:
    r = load_routines()
    for job in ("iv.record", "iv.backfill", "ex_dividend", "index.spreads"):
        assert r.sources[job].options["tickers"] == ETFS


def test_iv_record_asks_for_the_etfs_not_the_stock_list(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from arc.iv import record

    asked: list[str] = []

    def fake(_c: Any, _m: Any, tickers: list[str], day: dt.date, **_: Any) -> Any:
        asked.extend(tickers)
        return record.RecordResult(day=day)

    monkeypatch.setattr(record, "record_day", fake)
    ctx = _ctx(conn, "iv.record", DAY.replace(hour=15, minute=50))
    handlers.iv_record_source(ctx, market=object(), reference=lambda _: {})  # type: ignore[arg-type]
    assert asked == ETFS


def test_ex_dividend_finds_spy_which_pays_weeks_after_its_ex_date() -> None:
    """Alpaca selects by payment date: SPY's Dec 18 dividend is paid on Jan 29."""
    today = dt.date(2026, 12, 1)
    rows = {
        "SPY": (dt.date(2026, 12, 18), dt.date(2027, 1, 29)),
        "QQQ": (dt.date(2026, 12, 21), dt.date(2027, 1, 11)),
        "IWM": (dt.date(2026, 12, 15), dt.date(2026, 12, 18)),
    }

    def get(req: Any) -> Any:
        items = [
            {"symbol": s, "ex_date": ex, "payable_date": paid, "rate": 1.0}
            for s, (ex, paid) in rows.items()
            if s in req.symbols and req.start <= paid <= req.end
        ]
        return SimpleNamespace(data={"cash_dividends": items})

    client = SimpleNamespace(get_corporate_actions=get)
    found = options_data.fetch_ex_dividends(ETFS, today, 45, client)
    assert {k: v.ex_date for k, v in found.items()} == {
        s: ex.isoformat() for s, (ex, _) in rows.items()
    }
    # the longer query does not widen the horizon
    assert options_data.fetch_ex_dividends(ETFS, today, 10, client) == {}


def test_symbols_resolves_without_the_paused_tier_jobs(conn: sqlite3.Connection) -> None:
    now = DAY.replace(hour=5, minute=30)
    active = handlers.resolve_universe(_ctx(conn, "symbols", now))
    assert active.counts["core"] == len(active.members) > 0
    kinds = [r[0] for r in conn.execute("select distinct kind from context_entries")]
    assert kinds == ["active_universe"]


def test_gate_knows_the_etfs_have_no_earnings_without_the_calendar(
    conn: sqlite3.Connection,
) -> None:
    s = ArcSettings(_env_file=None)  # type: ignore[call-arg]
    assert gate_earnings(conn, s, ETFS, DAY.date(), now=DAY) == dict.fromkeys(ETFS)
    assert "NVDA" not in gate_earnings(conn, s, ["NVDA"], DAY.date(), now=DAY)


def test_weekly_scorecard_is_written_outside_git() -> None:
    folder = load_routines().personas["scorecard"].options["report_dir"]
    path = report_path(folder, dt.date(2026, 12, 28))
    assert path.relative_to(REPO_ROOT).parts[0] == "data"
