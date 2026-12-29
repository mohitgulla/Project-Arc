"""E29.6b (D142): the live store's inputs copied from the paper store."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from arc.betas.corr_store import CorrRow, replace_day
from arc.betas.refresh import refresh_betas
from arc.betas.store import BetaRow
from arc.betas.store import upsert as upsert_betas
from arc.config import ArcSettings
from arc.context.kinds import KINDS
from arc.context.ttl import to_db
from arc.control.effective import effective_routines, effective_settings
from arc.gate.halt import HaltScope, HaltSwitch
from arc.ingest.store import RawDocRepo
from arc.iv.store import FORWARD, IvRow, IvStore
from arc.journal.reasons import ReasonCode
from arc.live_inputs import (
    ACTOR,
    LiveInputsError,
    SyncReport,
    missing_betas,
    notice_due,
    open_paper,
    refresh_live_inputs,
    sync_live_inputs,
    uncovered_betas,
    uncovered_subjects,
)
from arc.live_plan import COPIED_TABLES, OWN_TABLES, UNUSED_TABLES, LiveInputs, load_live_inputs
from arc.pipeline.runner import fixture_run
from arc.routines.config import load_routines
from arc.routines.dispatcher import Dispatcher
from arc.routines.locks import LLM_LOCK, LockBusyError, LockManager, env_lock_dir
from arc.store.db import connect
from arc.store.identity import write_store_env
from arc.store.migrate import migrate
from arc.store.repos import HaltRepo
from arc.utils.calendar import ET

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator

REPO = Path(__file__).resolve().parent.parent
NOW = dt.datetime(2026, 12, 28, 11, 0, tzinfo=ET)  # Monday, market open
DAY = NOW.date()
FRI = dt.date(2026, 12, 24)  # previous session (25th is a holiday)


def _store(path: Path, env: str) -> sqlite3.Connection:
    c = connect(path)
    migrate(c)
    write_store_env(c, env, NOW)
    return c


def _entry(
    c: sqlite3.Connection,
    kind: str,
    by: str,
    subject: str = "session",
    *,
    at: dt.datetime | None = None,
    ident: str | None = None,
) -> str:
    at = at or NOW - dt.timedelta(hours=2)
    i = ident or f"{kind}-{by}-{subject}"
    c.execute(
        """INSERT INTO context_entries (id, kind, subject, payload, schema_version, produced_by,
             run_id, created_at, valid_from, expires_at, status)
           VALUES (?, ?, ?, '{}', 1, ?, 'r', ?, ?, ?, 'active')""",
        (i, kind, subject, by, to_db(at), to_db(at), to_db(NOW + dt.timedelta(hours=5))),
    )
    c.commit()
    return i


def _doc(c: sqlite3.Connection, url: str, at: dt.datetime, source: str = "rss") -> str:
    i = RawDocRepo(c).insert(source=source, url=url, published_at=at.isoformat(), text=url)
    assert i
    c.execute(
        "UPDATE raw_docs SET ingested_at = ?, scalped_at = 'x', scalp_status = 'scalped',"
        " scalp_run_id = 'paper-run' WHERE id = ?",
        (at.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), i),
    )
    c.commit()
    return i


def _beta(t: str, day: dt.date = DAY) -> BetaRow:
    return BetaRow(ticker=t, day=day, beta=1.5, n_days=252, window=252, as_of=FRI, benchmark="SPY")


@pytest.fixture
def paper_path(tmp_path: Path) -> Path:
    return tmp_path / "paper.db"


@pytest.fixture
def paper(paper_path: Path) -> Iterator[sqlite3.Connection]:
    """A healthy paper store: every freshness input is current."""
    c = _store(paper_path, "paper")
    upsert_betas(c, [_beta("SPY"), _beta("NVDA")], now=NOW)
    replace_day(c, DAY, [CorrRow(DAY, "NVDA", "SPY", 0.6, 60, 60, FRI)], now=NOW)
    IvStore(c).upsert([IvRow("SPY", FRI, 0.15, "cm30", FORWARD)], now=NOW)
    _doc(c, "https://x/new", NOW - dt.timedelta(minutes=20))
    _doc(c, "https://x/old", NOW - dt.timedelta(days=9))
    _doc(
        c,
        "https://finnhub.io/calendar/earnings/NVDA/2027-02-24",
        NOW - dt.timedelta(days=9),
        "earnings",
    )
    for kind in load_live_inputs().freshness.kinds:
        _entry(c, kind, kind)
    yield c
    c.close()


@pytest.fixture
def live(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = _store(tmp_path / "live.db", "live")
    yield c
    c.close()


def _dump(c: sqlite3.Connection) -> list[str]:
    return list(c.iterdump())


# --- classification ---------------------------------------------------------


def test_every_job_kind_and_table_is_in_exactly_one_class() -> None:
    cfg, r = load_live_inputs(), load_routines()
    j = cfg.jobs
    assert {*j.copy_, *j.fill, *j.run, *j.never} == {*r.sources, *r.personas}
    assert {*cfg.kinds.copy_, *cfg.kinds.own} == set(KINDS)
    c = connect(":memory:")
    migrate(c)
    tables = {
        x[0]
        for x in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not x[0].startswith("sqlite_")
    }
    assert tables == COPIED_TABLES | OWN_TABLES | UNUSED_TABLES
    assert not (COPIED_TABLES & OWN_TABLES or OWN_TABLES & UNUSED_TABLES)
    assert not COPIED_TABLES & UNUSED_TABLES


def test_no_persona_is_a_copy_source_and_no_research_work_runs_live() -> None:
    cfg, r = load_live_inputs(), load_routines()
    assert not cfg.jobs.producers & set(r.personas)
    assert not cfg.jobs.planned & set(cfg.jobs.never)
    assert {"ml.retrain", "backtest.studies", "history.topup"} <= set(cfg.jobs.never)


def test_a_name_in_two_classes_or_an_uncopied_freshness_input_is_refused() -> None:
    raw = load_live_inputs().model_dump(by_alias=True)
    raw["jobs"]["never"] = [*raw["jobs"]["never"], "scout"]
    with pytest.raises(ValueError, match="more than once: scout"):
        LiveInputs.model_validate(raw)
    raw = load_live_inputs().model_dump(by_alias=True)
    raw["freshness"]["kinds"] = ["shortlist"]
    with pytest.raises(ValueError, match="not copied from paper: shortlist"):
        LiveInputs.model_validate(raw)


# --- the live plan ----------------------------------------------------------


def test_live_plan_runs_only_its_jobs_and_paper_plan_is_unchanged(
    paper: sqlite3.Connection, live: sqlite3.Connection
) -> None:
    assert effective_routines(paper) == load_routines()
    assert effective_routines(paper).jobs() == load_routines().jobs()
    r = effective_routines(live)
    enabled = {n for n, s in {**r.sources, **r.personas}.items() if s.enabled}
    assert set(r.jobs()) == load_live_inputs().jobs.planned & enabled
    assert "rss" not in r.jobs() and r.sources["rss"].enabled  # the Scalp's registry needs it
    assert {t.run for t in r.all_triggers()} <= load_live_inputs().jobs.planned
    assert r.monitoring.log.path != load_routines().monitoring.log.path


def test_a_copied_job_cannot_be_run_by_hand_on_live(live: sqlite3.Connection) -> None:
    with pytest.raises(KeyError, match="does not run on the live store"):
        Dispatcher(live, effective_routines(live)).run_manual("rss", now=NOW)


def test_live_vendor_budget_leaves_room_for_paper(
    paper: sqlite3.Connection, live: sqlite3.Connection
) -> None:
    base = ArcSettings(_env_file=None)  # type: ignore[call-arg]
    p, lv = effective_settings(paper, base=base), effective_settings(live, base=base)
    assert p.alpaca_data_calls_per_minute == base.alpaca_data_calls_per_minute
    assert p.alpaca_data_calls_per_minute + lv.alpaca_data_calls_per_minute <= 200
    assert p.finnhub_calls_per_minute + lv.finnhub_calls_per_minute <= 60


# --- the copy ---------------------------------------------------------------


def test_sync_copies_market_data_only_and_never_writes_paper(
    paper: sqlite3.Connection, live: sqlite3.Connection, paper_path: Path
) -> None:
    tier = _entry(paper, "universe_tier", "universe.trending", "trending")
    persona_rows = [
        _entry(paper, "universe_tier", "scout", "discovery"),  # a copied kind, a persona's row
        _entry(paper, "market_health", "research", "x"),
        *(_entry(paper, k, "research") for k in load_live_inputs().kinds.own),
    ]
    HaltSwitch(HaltRepo(paper)).halt(actor="owner", reason="paper halt", now=NOW)
    before = _dump(paper)
    own = sorted(OWN_TABLES)  # migrations seed a few rows (routine_state rename markers)
    own_before = {t: live.execute(f"SELECT * FROM {t}").fetchall() for t in own}  # noqa: S608

    ro = open_paper(paper_path)
    rep = sync_live_inputs(ro, live, effective_routines(live), now=NOW)
    assert rep.tables["betas"] == 2 and rep.kinds["universe_tier"] == 1

    ids = {r[0] for r in live.execute("SELECT id FROM context_entries")}
    assert tier in ids and not ids & set(persona_rows)
    for t in own:
        assert live.execute(f"SELECT * FROM {t}").fetchall() == own_before[t], t  # noqa: S608
    assert not HaltSwitch(HaltRepo(live), now=NOW).state().halted  # paper's halt stays on paper

    docs = {r["url"]: dict(r) for r in live.execute("SELECT * FROM raw_docs")}
    assert "https://x/old" not in docs  # two days of news, the whole earnings calendar
    assert len(docs) == 2
    assert all(d["scalped_at"] is None and d["scalp_run_id"] is None for d in docs.values())
    src = paper.execute("SELECT ingested_at FROM raw_docs WHERE url = 'https://x/new'").fetchone()
    assert docs["https://x/new"]["ingested_at"] == src[0]  # real age kept

    assert sync_live_inputs(ro, live, effective_routines(live), now=NOW).written == 0
    ro.close()
    assert _dump(paper) == before


def test_live_own_newer_row_is_not_replaced_by_an_older_paper_row(
    paper: sqlite3.Connection, live: sqlite3.Connection
) -> None:
    _entry(paper, "levels", "levels", "XYZ", at=NOW - dt.timedelta(hours=3), ident="p")
    _entry(live, "levels", "levels", "XYZ", at=NOW - dt.timedelta(hours=1), ident="l")
    sync_live_inputs(paper, live, effective_routines(live), now=NOW)
    rows = live.execute("SELECT id FROM context_entries WHERE kind = 'levels'").fetchall()
    assert [r[0] for r in rows] == ["l"]


def test_only_a_paper_store_is_a_source(tmp_path: Path, live: sqlite3.Connection) -> None:
    with pytest.raises(LiveInputsError, match="not found"):
        open_paper(tmp_path / "nope.db")
    with pytest.raises(LiveInputsError, match="not a paper store"):
        open_paper(tmp_path / "live.db")


# --- fail closed for opens --------------------------------------------------


def _refresh(live: sqlite3.Connection, path: Path, now: dt.datetime = NOW) -> SyncReport:
    return refresh_live_inputs(live, effective_routines(live), now=now, paper_db=path)


def test_missing_paper_stops_opens_only_then_clears(
    paper: sqlite3.Connection, live: sqlite3.Connection, paper_path: Path, tmp_path: Path
) -> None:
    assert _refresh(live, tmp_path / "gone.db").problems
    _refresh(live, tmp_path / "gone.db")
    active = HaltRepo(live).active()
    assert len(active) == 1 and active[0]["actor"] == ACTOR  # one row, not one per tick
    state = HaltSwitch(HaltRepo(live), now=NOW).state()
    assert state.opens_only and not state.halted  # jobs, exits and reconcile keep running
    assert _refresh(live, paper_path).problems == []
    assert HaltRepo(live).active() == []


@pytest.mark.parametrize(
    ("sql", "why"),
    [
        ("DELETE FROM betas", "betas"),
        ("DELETE FROM correlations", "correlations"),
        ("UPDATE iv_daily SET day = '2026-12-22'", "iv_daily"),
        ("UPDATE raw_docs SET ingested_at = '2026-12-28T10:00:00.000000Z'", "newest document"),
        ("UPDATE context_entries SET status = 'expired' WHERE kind = 'vol_term'", "vol_term"),
    ],
)
def test_each_stale_input_stops_opens(
    paper: sqlite3.Connection, live: sqlite3.Connection, paper_path: Path, sql: str, why: str
) -> None:
    paper.execute(sql)
    paper.commit()
    problems = _refresh(live, paper_path).problems
    assert len(problems) == 1 and why in problems[0]
    assert HaltSwitch(HaltRepo(live), now=NOW).state().opens_only


def test_freshness_is_judged_only_from_0920_to_the_session_close(
    paper: sqlite3.Connection, live: sqlite3.Connection, paper_path: Path
) -> None:
    paper.execute("DELETE FROM betas")
    paper.commit()
    for now in (
        dt.datetime(2026, 12, 28, 9, 10, tzinfo=ET),
        dt.datetime(2026, 12, 28, 16, 0, tzinfo=ET),
        dt.datetime(2026, 12, 24, 13, 0, tzinfo=ET),  # early close: daily entries just expired
        dt.datetime(2026, 12, 27, 11, 0, tzinfo=ET),  # Sunday
    ):
        assert _refresh(live, paper_path, now).problems == [], now


def test_clearing_never_touches_another_halt(
    paper: sqlite3.Connection, live: sqlite3.Connection, paper_path: Path
) -> None:
    HaltSwitch(HaltRepo(live)).halt(actor="owner", reason="mine", now=NOW, scope=HaltScope.OPENS)
    _refresh(live, paper_path)
    assert [h["actor"] for h in HaltRepo(live).active()] == ["owner"]


def test_one_notice_per_day(live: sqlite3.Connection) -> None:
    assert notice_due(live, NOW)
    assert not notice_due(live, NOW + dt.timedelta(hours=3))
    assert notice_due(live, NOW + dt.timedelta(days=1))


# --- names paper does not cover ---------------------------------------------


def test_uncovered_names(paper: sqlite3.Connection, live: sqlite3.Connection) -> None:
    _entry(paper, "levels", "levels", "NVDA")
    sync_live_inputs(paper, live, effective_routines(live), now=NOW)
    assert uncovered_betas(live, ["NVDA", "XYZ"], DAY) == ["XYZ"]
    assert uncovered_subjects(live, "levels", ["NVDA", "XYZ"], NOW) == ["XYZ"]


def test_beta_fill_adds_only_the_new_name_and_its_pairs(
    paper: sqlite3.Connection, live: sqlite3.Connection
) -> None:
    from types import SimpleNamespace

    from arc.utils.calendar import sessions_between

    sync_live_inputs(paper, live, effective_routines(live), now=NOW)
    copied = live.execute("SELECT * FROM betas ORDER BY ticker").fetchall()
    pair = live.execute("SELECT * FROM correlations").fetchall()
    days = sessions_between(dt.date(2025, 11, 24), FRI)

    class Bars:
        def history_bars(self, t: str, *_a: Any, **_k: Any) -> list[Any]:
            k = 1 + sum(map(ord, t)) % 5
            return [
                SimpleNamespace(
                    timestamp=dt.datetime(d.year, d.month, d.day, 12, tzinfo=ET),
                    close=100 + k * ((i * 7) % 11) + i * 0.01,
                )
                for i, d in enumerate(days)
            ]

    refresh_betas(live, Bars(), ["NVDA", "XYZ"], DAY, now=NOW, only=["XYZ"])  # type: ignore[arg-type]
    rows = live.execute("SELECT * FROM betas WHERE ticker != 'XYZ' ORDER BY ticker").fetchall()
    assert rows == copied
    pairs = {(r["a"], r["b"]) for r in live.execute("SELECT a, b FROM correlations")}
    assert {("NVDA", "SPY"), ("NVDA", "XYZ"), ("SPY", "XYZ")} <= pairs
    assert ("QQQ", "SPY") not in pairs
    kept = live.execute("SELECT * FROM correlations WHERE a = 'NVDA' AND b = 'SPY'").fetchall()
    assert kept == pair


def test_missing_beta_is_reported_on_live_only(
    paper: sqlite3.Connection, live: sqlite3.Connection
) -> None:
    sync_live_inputs(paper, live, effective_routines(live), now=NOW)
    assert missing_betas(live, ["NVDA", "XYZ"], DAY) == ["XYZ"]
    assert missing_betas(paper, ["XYZ"], DAY) == []  # paper keeps the D62 default
    assert missing_betas(None, ["XYZ"], DAY) == []


def test_live_propose_drops_a_name_without_a_beta(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("arc.config._LIVE_ENV_PATH", Path(__file__))
    monkeypatch.delenv("ARC_DB_PATH", raising=False)
    s = ArcSettings(_env_file=None, env="live", account_profile="margin")  # type: ignore[call-arg]
    conn, rep = fixture_run(s, load_routines())
    assert rep.proposals == []
    row = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code = ? AND subject = 'SPY'",
        (ReasonCode.NO_BETA_LIVE.value,),
    ).fetchone()
    assert json.loads(row[0])["missing"] == ["SPY"]


# --- two processes side by side ---------------------------------------------


def test_live_locks_are_separate_except_the_local_llm(tmp_path: Path) -> None:
    ldir = env_lock_dir(tmp_path, live=True)
    assert env_lock_dir(ldir, live=True) == ldir  # a detached child gets the resolved dir
    assert env_lock_dir(tmp_path, live=False) == tmp_path
    paper_locks, live_locks = LockManager(tmp_path), LockManager(ldir)
    with paper_locks.hold("research"), live_locks.hold("research"):
        pass
    with paper_locks.hold(LLM_LOCK), pytest.raises(LockBusyError), live_locks.hold(LLM_LOCK):
        pass


def test_live_tick_script_forces_live_over_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".hermes").mkdir()
    (tmp_path / ".hermes" / ".env").write_text("ARC_ENV=paper\nARC_DB_PATH=/x/arc.db\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "arc_routines_tick", raising=False)
    spec = importlib.util.spec_from_file_location(
        "tick_live_under_test", REPO / "hermes" / "routines" / "arc_routines_tick_live.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    env = mod.base._env("tick-1")
    assert env["ARC_ENV"] == "live"
    assert env["ARC_DB_PATH"].endswith("data/arc-live.db")
    assert env["ARC_CRON_JOB"] == "arc-routines-tick-live"
    assert mod.base.LOG.name == "routines-tick-live.log"
    sys.modules.pop("arc_routines_tick", None)
