"""E32.4: VIX timing and backup, the VIX history files, and IV retries for SPY, QQQ and IWM."""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING, Any

import pytest
import requests

from arc.config import ArcSettings
from arc.context.kinds import VolTermPayload
from arc.context.store import ContextStore
from arc.ingest.options_data import parse_fred_csv
from arc.iv import topup
from arc.iv.store import BACKFILL, FORWARD, IvRow, IvStore
from arc.pipeline.market_guard import read_vix
from arc.research.closes import index_path, read_index_closes, update_index_closes
from arc.routines.config import load_routines
from arc.routines.dispatcher import Dispatcher
from arc.routines.handlers import (
    JobContext,
    JobResult,
    JobSkippedError,
    iv_record_source,
    vol_term_source,
)
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET
from tests.test_iv import _Hist, _Market

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

WED, THU, FRI = (dt.date(2026, 10, d) for d in (7, 8, 9))
EVENING = dt.datetime(2026, 10, 8, 21, 45, tzinfo=ET)
MORNING = dt.datetime(2026, 10, 9, 8, 0, tzinfo=ET)
ETFS = ["SPY", "QQQ", "IWM"]


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = connect(tmp_path / "arc.db")
    migrate(c)
    return c


def _ctx(conn: sqlite3.Connection, job: str, now: dt.datetime) -> JobContext:
    routines = load_routines()
    kind, spec = routines.step(job)
    return JobContext(
        job=job,
        kind=kind,
        spec=spec,
        run_id="run-e324",
        chain_run_id=None,
        scheduled_for=now,
        now=now,
        conn=conn,
        snapshot=ContextStore(conn).snapshot(now),
        routines=routines,
        settings_factory=lambda: ArcSettings(_env_file=None),  # type: ignore[call-arg]
    )


class Web:
    """Cboe and FRED: ``closes[(source, index)]`` = {day: close}; a missing key is down."""

    def __init__(self, **closes: dict[dt.date, float]) -> None:
        self.closes = closes
        self.asked: list[str] = []

    def __call__(self, url: str, ua: str) -> bytes:
        cboe = "cboe.com" in url
        index = url.rsplit("/", 1)[-1].removesuffix("_History.csv")
        if not cboe:
            index = {"VIXCLS": "VIX", "VXVCLS": "VIX3M"}[url.split("id=")[1].split("&")[0]]
            assert "@" in ua  # FRED hangs on a browser User-Agent
        key = f"{'cboe' if cboe else 'fred'}_{index}"
        self.asked.append(key)
        if key not in self.closes:
            raise requests.ConnectionError("down")
        rows = self.closes[key].items()
        if cboe:
            body = "DATE,OPEN,HIGH,LOW,CLOSE\n" + "".join(
                f"{d:%m/%d/%Y},1,1,1,{v}\n" for d, v in rows
            )
        else:
            body = "observation_date,X\n" + "".join(f"{d},{v}\n" for d, v in rows)
        return body.encode()


def _stored(conn: sqlite3.Connection) -> list[VolTermPayload]:
    rows = conn.execute("SELECT payload FROM context_entries WHERE kind='vol_term' ORDER BY rowid")
    return [VolTermPayload.model_validate(json.loads(r[0])) for r in rows]


# -- VIX: source order, late data ------------------------------------------------------


def test_cboe_is_first_and_fred_is_not_asked(conn: sqlite3.Connection) -> None:
    web = Web(cboe_VIX={WED: 15, THU: 16}, cboe_VIX3M={THU: 18}, fred_VIX={THU: 99})
    res = vol_term_source(_ctx(conn, "vol_term", EVENING), web)
    (p,) = _stored(conn)
    assert (p.as_of, p.vix, p.vix3m, p.source) == ("2026-10-08", 16, 18, "cboe")
    assert p.sources == {"vix": "cboe", "vix3m": "cboe"}
    assert p.fetched_at == EVENING.isoformat()
    assert not [k for k in web.asked if k.startswith("fred")]
    assert "as of 2026-10-08 · cboe" in res.summary


def test_fred_fills_only_what_cboe_lacks(conn: sqlite3.Connection) -> None:
    web = Web(cboe_VIX={WED: 15}, cboe_VIX3M={THU: 18}, fred_VIX={WED: 15, THU: 16})
    vol_term_source(_ctx(conn, "vol_term", MORNING), web)
    (p,) = _stored(conn)
    assert (p.as_of, p.vix, p.vix3m, p.source) == ("2026-10-08", 16, 18, "cboe+fred")
    assert p.sources == {"vix": "fred", "vix3m": "cboe"}
    assert "fred_VIX3M" not in web.asked


def test_fred_alone_is_enough(conn: sqlite3.Connection) -> None:
    vol_term_source(_ctx(conn, "vol_term", MORNING), Web(fred_VIX={THU: 16}, fred_VIX3M={THU: 18}))
    (p,) = _stored(conn)
    assert (p.source, p.structure, p.vix9d) == ("fred", "contango", None)


def test_a_late_close_keeps_its_own_date_and_still_alerts(conn: sqlite3.Connection) -> None:
    web = Web(fred_VIX={WED: 15}, fred_VIX3M={WED: 17})
    with pytest.raises(JobSkippedError, match="VIX ends 2026-10-07.*as late.*want 2026-10-08"):
        vol_term_source(_ctx(conn, "vol_term", EVENING), web)
    assert [(p.as_of, p.source) for p in _stored(conn)] == [("2026-10-07", "fred")]
    # The morning slot still runs, and fails: the close should be out by now.
    d = Dispatcher(conn, load_routines(), handlers={"vol_term": lambda _c: JobResult(summary="")})
    plan = d.plan(MORNING, since=MORNING - dt.timedelta(minutes=10))
    assert ("vol_term", "run") in [(j.job, j.action) for j in plan]
    with pytest.raises(RuntimeError, match="catch-up: VIX ends 2026-10-07.*want 2026-10-08"):
        vol_term_source(_ctx(conn, "vol_term", MORNING), web)
    assert len(_stored(conn)) == 1  # nothing newer, so nothing stored again


def test_vix3m_of_another_day_is_never_paired(conn: sqlite3.Connection) -> None:
    """As seen live on 2026-12-28 at 18:25 ET: VIX3M is published hours before VIX."""
    web = Web(cboe_VIX={WED: 15}, cboe_VIX3M={WED: 17, THU: 30})
    with pytest.raises(JobSkippedError):
        vol_term_source(_ctx(conn, "vol_term", EVENING), web)
    (p,) = _stored(conn)
    assert (p.as_of, p.vix3m) == ("2026-10-07", 17)


def test_vix_without_vix3m_waits_for_the_morning(conn: sqlite3.Connection) -> None:
    web = Web(cboe_VIX={THU: 16})
    with pytest.raises(JobSkippedError, match="no VIX3M close"):
        vol_term_source(_ctx(conn, "vol_term", EVENING), web)
    assert _stored(conn) == []  # an entry for today would cancel the 08:00 slot
    with pytest.raises(RuntimeError, match="no VIX3M close"):
        vol_term_source(_ctx(conn, "vol_term", MORNING), web)
    assert [(p.as_of, p.vix3m) for p in _stored(conn)] == [("2026-10-08", None)]


def test_both_sources_down(conn: sqlite3.Connection) -> None:
    with pytest.raises(JobSkippedError, match="no VIX close"):
        vol_term_source(_ctx(conn, "vol_term", EVENING), Web())
    with pytest.raises(RuntimeError, match="no VIX close"):
        vol_term_source(_ctx(conn, "vol_term", MORNING), Web())


def test_a_row_after_the_wanted_session_is_not_used(conn: sqlite3.Connection) -> None:
    web = Web(cboe_VIX={THU: 16, FRI: 40}, cboe_VIX3M={THU: 18, FRI: 40})
    vol_term_source(_ctx(conn, "vol_term", MORNING), web)
    assert [p.as_of for p in _stored(conn)] == ["2026-10-08"]


def test_parse_fred_drops_holidays() -> None:
    text = "observation_date,VIXCLS\n2026-12-24,14.82\n2026-12-25,\n2026-12-28,.\n"
    assert parse_fred_csv(text) == {dt.date(2026, 12, 24): 14.82}
    assert parse_fred_csv("<html>busy</html>") == {}


def test_market_guard_ignores_a_late_close(conn: sqlite3.Connection) -> None:
    def write(as_of: dt.date) -> Any:
        _ctx(conn, "vol_term", MORNING).write(
            "vol_term",
            "market",
            VolTermPayload(as_of=as_of.isoformat(), vix=16, structure="flat"),
        )
        now = MORNING.replace(hour=10)
        return read_vix(ContextStore(conn).snapshot(now), lambda: (20.0, "quote"), now=now)

    assert write(WED).source == "market"
    assert write(THU).source == "vol_term"


# -- VIX history files -----------------------------------------------------------------


def test_the_job_keeps_the_history_files_current(conn: sqlite3.Connection, tmp_path: Path) -> None:
    update_index_closes(tmp_path, "VIX", {dt.date(2026, 10, 1): 14, WED: 1})
    web = Web(cboe_VIX={WED: 15}, cboe_VIX3M={WED: 17, THU: 18}, fred_VIX={THU: 16})
    vol_term_source(_ctx(conn, "vol_term", MORNING), web)
    vix, vix3m = (read_index_closes(tmp_path, i) for i in ("VIX", "VIX3M"))
    assert vix is not None and vix3m is not None
    # Cboe corrects a stored day, drops none, and FRED's closes stay out of the file.
    assert vix.to_dict() == {dt.date(2026, 10, 1): 14, WED: 15}
    assert vix3m.to_dict() == {WED: 17, THU: 18}


def test_an_unchanged_file_is_not_rewritten(tmp_path: Path) -> None:
    assert update_index_closes(tmp_path, "VIX", {WED: 15}) == 1
    before = index_path(tmp_path, "VIX").stat().st_mtime_ns
    assert update_index_closes(tmp_path, "VIX", {WED: 15, THU: 0}) == 0
    assert index_path(tmp_path, "VIX").stat().st_mtime_ns == before


# -- iv.record: three names, retries -----------------------------------------------------


class Flaky(_Market):
    """Quotes for every name but those in ``down``."""

    def __init__(self, *down: str) -> None:
        super().__init__(379.0, 379.2)
        self.down = set(down)
        self.asked: list[str] = []

    def option_chain(self, underlying: str, *a: Any, **kw: Any) -> Any:
        self.asked.append(underlying)
        if underlying in self.down:
            raise RuntimeError("chain timeout")
        return super().option_chain(underlying, *a, **kw)


def _record(conn: sqlite3.Connection, market: Flaky, hour: int, minute: int) -> JobResult:
    # the chain of tests.test_iv is dated 2026-10-05
    ctx = _ctx(conn, "iv.record", dt.datetime(2026, 10, 5, hour, minute, tzinfo=ET))
    market.asked.clear()
    return iv_record_source(ctx, market=market, reference=lambda _: {})


def _days(conn: sqlite3.Connection) -> set[str]:
    return {r.ticker for r in IvStore(conn).rows_on(dt.date(2026, 10, 5), FORWARD)}


def test_a_retry_asks_only_for_the_missing_name(conn: sqlite3.Connection) -> None:
    m = Flaky("IWM")
    res = _record(conn, m, 15, 50)
    assert "2 tickers recorded · 1 missing: IWM (chain timeout); next try 16:00" in res.summary
    assert _days(conn) == {"SPY", "QQQ"}
    m.down.clear()
    _record(conn, m, 16, 0)
    assert m.asked == ["IWM"] and _days(conn) == set(ETFS)
    with pytest.raises(JobSkippedError, match="already recorded today: SPY, QQQ, IWM"):
        _record(conn, m, 16, 10)
    assert m.asked == []


def test_the_last_slot_fails_and_invents_nothing(conn: sqlite3.Connection) -> None:
    m = Flaky(*ETFS)
    with pytest.raises(JobSkippedError, match="no IV recorded.*next try 16:00"):
        _record(conn, m, 15, 50)
    m.down = {"IWM"}
    _record(conn, m, 16, 0)
    with pytest.raises(RuntimeError, match=r"no IV recorded today for IWM \(chain timeout\)"):
        _record(conn, m, 16, 10)
    assert _days(conn) == {"SPY", "QQQ"}


def test_a_row_from_before_the_first_slot_does_not_count(conn: sqlite3.Connection) -> None:
    m = Flaky()
    _record(conn, m, 11, 0)  # a run by hand
    _record(conn, m, 15, 50)
    assert m.asked == ETFS


# -- iv.backfill: gaps of the three names ------------------------------------------------


def test_a_gap_in_an_etf_is_rebuilt_even_with_enough_history(conn: sqlite3.Connection) -> None:
    days = [dt.date(2024, 3, 4) + dt.timedelta(days=i) for i in range(5)]
    store = IvStore(conn)
    for t in ("IWM", "NVDA"):
        store.upsert([IvRow(t, d, 0.2, "chain_cm30", FORWARD) for d in days[:3]], now=EVENING)

    class Hist(_Hist):
        def contracts(self, _ticker: str, *a: Any) -> Any:
            return super().contracts("Q", *a)

    kw: dict[str, Any] = dict(
        sessions=days, lookback=days, now=EVENING, min_obs=3, max_tickers=5,
        max_runtime_s=900, r=0.04, dividend_yields={},
    )  # fmt: skip
    res = topup.run_topup(conn, lambda: Hist(days), ["NVDA", "IWM"], **kw)
    assert res.picked == ["IWM"]  # NVDA has enough days for IV rank
    assert set(store.series("IWM")) == set(days)
    assert {r.source for r in store.rows("IWM", [FORWARD, BACKFILL], since=days[3])} == {BACKFILL}
    assert topup.run_topup(conn, lambda: Hist(days), ["IWM"], **kw).picked == []


# -- shipped schedule --------------------------------------------------------------------


def test_shipped_slots() -> None:
    jobs = load_routines().jobs()
    slots = {j: [f"{t:%H:%M}" for t in jobs[j][1].schedule] for j in ("vol_term", "iv.record")}
    assert slots == {"vol_term": ["21:45", "08:00"], "iv.record": ["15:50", "16:00", "16:10"]}
