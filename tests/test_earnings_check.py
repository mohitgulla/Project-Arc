"""E29.11 (D143): Robinhood's earnings dates next to Finnhub's.

The data-tool list and its own lock, the daily compare job and its posts, the gate input
behind ``earnings_robinhood_gate`` (default off) at every reader that decides a trade,
and the source alert. Offline: the Robinhood client is a fake, every clock is injected.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import sqlite3
from decimal import Decimal as D
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from arc.broker.robinhood import data_reads as dr
from arc.broker.robinhood.schema_snapshot import check_schema
from arc.broker.robinhood.tools import (
    ALLOWED_TOOLS,
    NEVER_ALLOWED,
    ToolArgumentsError,
    ToolNotAllowed,
)
from arc.config import ArcSettings
from arc.context import ContextStore
from arc.context.kinds import EarningsDateRow, EarningsDatesPayload
from arc.context.ttl import to_db
from arc.control.registry import Risk, lookup
from arc.ingest import earnings_check as ec
from arc.ingest.store import RawDocRepo
from arc.monitoring import checks
from arc.pipeline import market as pm
from arc.routines.config import load_routines
from arc.routines.handlers import JobContext, earnings_robinhood_source
from arc.store.migrate import migrate
from arc.utils.calendar import ET
from tests.fake_robinhood_mcp import FakeRobinhood, fixture_tools
from tests.test_robinhood_client import _client, _signed_in

if TYPE_CHECKING:
    from collections.abc import Iterator

ROUTINES = load_routines(Path(__file__).resolve().parents[1] / "config" / "routines.yaml")
JOB = "earnings.robinhood"
NOW = dt.datetime(2026, 12, 28, 6, 20, tzinfo=ET)  # Monday
TODAY = NOW.date()
D5, D9 = dt.date(2027, 1, 5), dt.date(2027, 1, 9)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    migrate(c)
    yield c
    c.close()


def cfg(*, on: bool) -> ArcSettings:
    return ArcSettings(_env_file=None, earnings_robinhood_gate=on)  # type: ignore[call-arg]


def result(sym: str, day: str, timing: str | None = "pm", *, verified: bool = True) -> dict:
    return {"symbol": sym, "report": {"date": day, "timing": timing, "verified": verified}}


class FakeClient:
    def __init__(self, results: list[dict], tools: list[dict] | None = None) -> None:
        self.results = results
        self.tools = fixture_tools() if tools is None else tools
        self.calls: list[tuple[str, dict]] = []

    def list_tools(self) -> list[dict]:
        return self.tools

    def call_data(self, name: str, arguments: dict | None = None) -> Any:
        self.calls.append((name, dr.prepare_data_read(name, arguments)))
        return {"data": {"results": self.results}}


class Posts:
    def __init__(self, ts: str | None = "1.1") -> None:
        self.texts: list[str] = []
        self.ts = ts

    def post(self, text: str, thread_ts: str | None = None) -> str | None:
        self.texts.append(text)
        return self.ts


def finnhub(conn: sqlite3.Connection, sym: str, day: dt.date) -> None:
    RawDocRepo(conn).insert(
        source="earnings",
        url=f"https://finnhub.io/calendar/earnings/{sym}/{day.isoformat()}",
        published_at=f"{day.isoformat()}T00:00:00+00:00",
        text=f"{sym} {day}",
        tickers_hint=[sym],
    )


def row(sym: str, rh: dt.date | None, fh: dt.date | None) -> EarningsDateRow:
    found = {} if rh is None else {sym: ec.Report(rh, "amc", True)}
    (r,) = ec.compare([sym], found, {sym: fh}, TODAY + dt.timedelta(days=90))
    return r


def payload(rows: list[EarningsDateRow], day: dt.date = TODAY) -> EarningsDatesPayload:
    return EarningsDatesPayload(
        as_of=day,
        window_end=day + dt.timedelta(days=30),
        fetched_at=dt.datetime.combine(day, dt.time(6, 20), tzinfo=ET),
        asked=[r.ticker for r in rows],
        rows=rows,
    )


def store(conn: sqlite3.Connection, p: EarningsDatesPayload, at: dt.datetime = NOW) -> None:
    ContextStore(conn).write(
        kind="earnings_dates", subject="market", payload=p, produced_by=JOB, ttl="2 sessions",
        now=at,
    )  # fmt: skip
    conn.commit()


def run(
    conn: sqlite3.Connection, client: FakeClient, posts: Posts, now: dt.datetime = NOW, **kw: Any
) -> Any:
    kind, spec = ROUTINES.step(JOB)
    ctx = JobContext(
        job=JOB, kind=kind, spec=spec, run_id=f"run-{now:%m%d%H%M}", chain_run_id=None,
        scheduled_for=now, now=now, conn=conn,
        snapshot=ContextStore(conn).snapshot(now, kinds=[]), routines=ROUTINES,
        _settings=kw.pop("settings", cfg(on=False)),
    )  # fmt: skip
    out = earnings_robinhood_source(ctx, client, posts)
    conn.commit()
    return out


def entries(conn: sqlite3.Connection) -> list[dict]:
    q = "SELECT payload FROM context_entries WHERE kind = 'earnings_dates' ORDER BY rowid"
    return [json.loads(r[0]) for r in conn.execute(q)]


# --- data tools and their lock ----------------------------------------------------------


def test_data_tools_are_read_only_and_apart_from_the_live_list() -> None:
    by_name = {t["name"]: t for t in fixture_tools()}
    risky = ("order", "transfer", "bank", "crypto", "place", "cancel", "review", "account")
    for name in dr.DATA_READS:
        assert by_name[name]["annotations"]["readOnlyHint"] is True
        assert name not in ALLOWED_TOOLS and name not in NEVER_ALLOWED
        assert not any(w in name for w in risky)
        offered = set(by_name[name]["inputSchema"]["properties"])
        assert set(dr.DATA_READS[name].model_fields) <= offered
        assert "account_number" not in offered
    dr.require_data_schema(fixture_tools())


def _tool(tools: list[dict]) -> dict:
    return next(t for t in tools if t["name"] == ec.TOOL)


def test_data_tool_drift_stops_the_job_and_leaves_the_live_lock_green(
    conn: sqlite3.Connection,
) -> None:
    changed, writable = copy.deepcopy(fixture_tools()), copy.deepcopy(fixture_tools())
    _tool(changed)["inputSchema"]["properties"]["symbols"] = {"type": "string"}
    _tool(writable)["annotations"] = {"readOnlyHint": False}
    gone = [t for t in fixture_tools() if t["name"] != ec.TOOL]
    for tools in (changed, writable, gone):
        client = FakeClient([result("NVDA", "2027-01-05")], tools)
        with pytest.raises(dr.DataToolDriftError):
            run(conn, client, Posts())
        assert client.calls == [] and entries(conn) == []
        assert check_schema(tools).ok, "the live kill switch must not see data-tool drift"


@pytest.mark.parametrize("name", ["place_option_order", "get_accounts", "get_option_chains"])
def test_call_data_refuses_everything_else(name: str) -> None:
    with pytest.raises(ToolNotAllowed):
        dr.prepare_data_read(name, {})


def test_client_sends_a_data_read_and_the_live_path_still_refuses_it(tmp_path: Path) -> None:
    args = {"start_date": "2026-12-28", "end_date": "2027-01-27", "symbols": ["NVDA"]}
    with FakeRobinhood() as fake:
        client = _client(fake, _signed_in(fake, tmp_path / "rh"), pin=None)
        assert client.call_data(ec.TOOL, args) == {"data": {"echo": args}}
        with pytest.raises(ToolNotAllowed):
            client.call(ec.TOOL, args)
        with pytest.raises(ToolArgumentsError):
            client.call_data(ec.TOOL, args | {"account_number": "x"})
        sent = [c for c in fake.mcp_calls if c.get("method") == "tools/call"]
        assert len(sent) == 1


# --- parse and compare ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rh", "fh", "status"),
    [
        (D5, D5, "agree"),
        (D5, D9, "differ"),
        (D5, None, "robinhood_only"),
        (None, D5, "finnhub_only"),
    ],
)
def test_compare(rh: dt.date | None, fh: dt.date | None, status: str) -> None:
    r = row("NVDA", rh, fh)
    assert (r.status, r.robinhood, r.finnhub) == (status, rh, fh)


def test_compare_skips_tickers_without_a_date_in_the_window() -> None:
    late = TODAY + dt.timedelta(days=40)
    end = TODAY + dt.timedelta(days=30)
    assert ec.compare(["A", "B"], {"A": ec.Report(late, None, True)}, {"B": late}, end) == []


def test_parse_keeps_the_earliest_future_report_timing_and_verified() -> None:
    got = ec.parse_calendar(
        {
            "data": {
                "results": [
                    result("NVDA", "2027-01-09"),
                    result("NVDA", "2027-01-05", "am", verified=False),
                    result("NVDA", "2026-12-01"),
                    result("MU", "2027-01-05", None),
                ]
            }
        },
        TODAY,
    )
    assert got == {"NVDA": ec.Report(D5, "bmo", False), "MU": ec.Report(D5, None, True)}


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "x",
        {},
        {"data": {"results": None}},
        {"data": {"results": [{"symbol": "NVDA"}]}},
        {"data": {"results": [{"symbol": "NVDA", "report": {"date": "soon"}}]}},
    ],
)
def test_an_unreadable_answer_is_an_error_not_no_reports(bad: Any) -> None:
    with pytest.raises(ValueError, match=ec.TOOL):
        ec.parse_calendar(bad, TODAY)


# --- the job ----------------------------------------------------------------------------


def test_job_stores_one_entry_apart_from_raw_docs(conn: sqlite3.Connection) -> None:
    finnhub(conn, "NVDA", D9)
    before = conn.execute("SELECT COUNT(*) FROM raw_docs").fetchone()[0]
    client, posts = FakeClient([result("NVDA", "2027-01-05", verified=False)]), Posts()
    out = run(conn, client, posts)
    ((name, args),) = client.calls
    assert name == ec.TOOL and args["start_date"] == "2026-12-28"
    assert args["end_date"] == "2027-01-27" and "NVDA" in args["symbols"]
    assert not set(args["symbols"]) & pm.ETF_UNDERLYINGS
    (e,) = entries(conn)
    assert e["rows"] == [
        {
            "ticker": "NVDA", "status": "differ", "robinhood": "2027-01-05", "timing": "amc",
            "verified": False, "finnhub": "2027-01-09",
        }
    ]  # fmt: skip
    assert e["fetched_at"].startswith("2026-12-28T06:20")
    assert conn.execute("SELECT COUNT(*) FROM raw_docs").fetchone()[0] == before
    assert pm.next_earnings(conn, ["NVDA"], TODAY) == {"NVDA": D9}
    assert out.metrics["differ"] == 1
    assert posts.texts == [
        "[Ops] Earnings dates disagree: NVDA Robinhood Jan 5 after close (unverified), "
        "Finnhub Jan 9. The gate uses Finnhub's dates only."
    ]


def test_posts_only_new_or_changed_disagreements_once_a_day(conn: sqlite3.Connection) -> None:
    finnhub(conn, "NVDA", D9)
    posts = Posts()
    day = dt.timedelta(days=1)
    first, moved = [result("NVDA", "2027-01-05")], [result("NVDA", "2027-01-06")]
    run(conn, FakeClient(first), posts)
    run(conn, FakeClient(moved), posts, NOW + dt.timedelta(hours=1))  # same day: no second line
    assert len(posts.texts) == 1
    run(conn, FakeClient(moved), posts, NOW + day)  # the change is reported the next day
    assert len(posts.texts) == 2 and "Jan 6" in posts.texts[1]
    run(conn, FakeClient(moved), posts, NOW + 2 * day)  # unchanged
    run(conn, FakeClient([result("NVDA", "2027-01-09")]), posts, NOW + 3 * day)  # agrees
    assert len(posts.texts) == 2
    run(conn, FakeClient(first), posts, NOW + 4 * day)  # a new disagreement after agreeing
    assert len(posts.texts) == 3
    assert len(entries(conn)) == 6  # superseded, never deleted


def test_a_failed_post_is_retried(conn: sqlite3.Connection) -> None:
    client = FakeClient([result("NVDA", "2027-01-05")])
    run(conn, client, Posts(ts=None))
    again = Posts()
    run(conn, client, again, NOW + dt.timedelta(hours=1))
    assert len(again.texts) == 1


def test_summary_posts_once_after_twenty_logged_sessions(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ec, "SUMMARY_AFTER", 3)
    posts = Posts()
    client = FakeClient([result("NVDA", "2027-01-05")])
    for i in range(5):
        run(conn, client, posts, NOW + dt.timedelta(days=i))
    summaries = [t for t in posts.texts if "Robinhood vs Finnhub" in t]
    assert len(summaries) == 1
    assert "3 sessions (2026-12-28 to 2026-12-30)" in summaries[0]
    assert "!arc set earnings_robinhood_gate on" in summaries[0]


def test_logged_days_skip_non_sessions(conn: sqlite3.Connection) -> None:
    sat, fri = dt.date(2026, 12, 26), dt.date(2026, 12, 24)
    for i, d in enumerate((sat, fri, TODAY)):
        store(conn, payload([], d), NOW + dt.timedelta(minutes=i))
    assert [p.as_of for p in ec.logged_days(conn)] == [fri, TODAY]


def test_summary_threshold_is_the_owners() -> None:
    assert ec.SUMMARY_AFTER == 20


def test_score_uses_the_8k_filing_date(conn: sqlite3.Connection) -> None:
    for sym in ("AA", "BB", "CC"):
        RawDocRepo(conn).insert(
            source="edgar",
            url=f"https://sec.gov/{sym}",
            published_at="2027-01-05T21:05:00+00:00",
            title=f"8-K {sym}: Item 2.02 Results of Operations",
            text=sym,
            tickers_hint=[sym],
        )
    days = [
        payload(
            [
                row("AA", D5, D9), row("BB", D9, D5), row("CC", D9, None), row("DD", D5, D9),
                row("EE", D5, D5),
            ]
        )
    ]  # fmt: skip
    assert ec.score(days, ec.filed_reports(conn)) == {
        "disagree": 4,
        "robinhood": 1,
        "finnhub": 1,
        "neither": 1,
        "unresolved": 1,
    }


# --- the gate input ---------------------------------------------------------------------


def test_switch_is_registered_and_off() -> None:
    assert ArcSettings(_env_file=None).earnings_robinhood_gate is False  # type: ignore[call-arg]
    assert lookup("earnings_robinhood_gate").risk is Risk.FALSE


@pytest.mark.parametrize(
    ("rh", "fh", "want"),
    [(D5, D9, D5), (D9, D5, D5), (D5, D5, D5), (None, D5, D5)],
)
def test_on_takes_the_earlier_date_and_never_clears_finnhub(
    conn: sqlite3.Connection, rh: dt.date | None, fh: dt.date, want: dt.date
) -> None:
    finnhub(conn, "NVDA", fh)
    store(conn, payload([row("NVDA", rh, fh)]))
    at = NOW + dt.timedelta(hours=4)
    assert pm.gate_earnings(conn, cfg(on=True), ["NVDA"], TODAY, now=at) == {"NVDA": want}
    assert pm.gate_earnings(conn, cfg(on=False), ["NVDA"], TODAY, now=at) == {"NVDA": fh}


def test_on_keeps_unknown_unknown_and_ignores_stale_past_and_future_rows(
    conn: sqlite3.Connection,
) -> None:
    on = cfg(on=True)
    finnhub(conn, "NVDA", D9)
    names = ["NVDA", "MU", "SPY"]
    base = {"NVDA": D9, "SPY": None}
    assert pm.gate_earnings(conn, on, names, TODAY, now=NOW) == base  # nothing stored
    store(conn, payload([row("NVDA", D5, D9), row("MU", D5, None), row("SPY", D5, None)]))
    assert pm.gate_earnings(conn, on, names, TODAY, now=NOW) == {"NVDA": D5, "SPY": D5}
    assert pm.gate_earnings(conn, on, names, TODAY, now=NOW - dt.timedelta(minutes=1)) == base
    stale = NOW + dt.timedelta(days=7)
    assert pm.gate_earnings(conn, on, names, stale.date(), now=stale) == base
    # a Robinhood date already behind *today* says nothing about the next report
    got = pm.gate_earnings(conn, on, ["NVDA"], dt.date(2027, 1, 6), now=NOW)
    assert got == {"NVDA": D9}


def test_off_reads_only_finnhub(conn: sqlite3.Connection) -> None:
    store(conn, payload([row("NVDA", D5, None)]))
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    pm.gate_earnings(conn, cfg(on=False), ["NVDA"], TODAY, now=NOW)
    conn.set_trace_callback(None)
    assert seen and not any("context_entries" in q for q in seen)


# --- readers that decide a trade --------------------------------------------------------


def _propose(monkeypatch: pytest.MonkeyPatch, *, on: bool, seed: bool) -> tuple[Any, Any]:
    """The fixture propose run (one SPY iron condor to Oct 30), with a Robinhood SPY report
    on Oct 20 stored just before the gate reads its dates."""
    from arc.pipeline import steps
    from tests.test_menu_measure import _run

    real = pm.gate_earnings

    def seeded(c: sqlite3.Connection, s: Any, t: Any, today: dt.date, *, now: dt.datetime) -> Any:
        if seed:
            r = row("SPY", dt.date(2026, 10, 20), None)
            store(c, payload([r], today), now - dt.timedelta(hours=1))
        return real(c, s, t, today, now=now)

    monkeypatch.setattr(steps, "gate_earnings", seeded)
    monkeypatch.setenv("ARC_EARNINGS_ROBINHOOD_GATE", "true" if on else "false")
    conn, _, _ = _run("margin", monkeypatch, menu_measure="control")
    gate = [
        tuple(r)
        for r in conn.execute(
            "SELECT passed, violations_json, account_snapshot, structure_json, sizing_json"
            " FROM gate_decisions JOIN proposals USING (proposal_hash)"
        )
    ]
    return conn, gate


def test_pipeline_off_is_identical_and_on_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, off = _propose(monkeypatch, on=False, seed=True)
    _, plain = _propose(monkeypatch, on=False, seed=False)
    assert off == plain and [g[0] for g in off] == [1]
    _, no_rows = _propose(monkeypatch, on=True, seed=False)
    assert no_rows == plain  # nothing from Robinhood = Finnhub alone
    _, on = _propose(monkeypatch, on=True, seed=True)
    assert [g[0] for g in on] == [0]
    assert "short premium through SPY earnings on 2026-10-20" in on[0][1]
    # the summary counts exactly that open
    day = dt.date(2026, 9, 25)
    inside, outside = dt.date(2026, 10, 20), dt.date(2026, 11, 20)
    assert ec.would_block(conn, [payload([row("SPY", inside, None)], day)]) == ["SPY 2026-09-25"]
    assert ec.would_block(conn, [payload([row("SPY", outside, None)], day)]) == []
    assert ec.would_block(conn, [payload([row("SPY", inside, inside)], day)]) == []


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []
    real = pm.market_snapshot

    def spy(contracts: Any, earnings: Any, *a: Any, **k: Any) -> Any:
        seen.append(dict(earnings))
        return real(contracts, earnings, *a, **k)

    monkeypatch.setattr(pm, "market_snapshot", spy)
    return seen


@pytest.mark.parametrize("on", [False, True])
def test_regate_of_an_open_uses_the_gate_dates(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    from arc.approvals.service import approval_record
    from arc.broker import regate
    from arc.broker.regate import quote_reader, regater
    from arc.gate.band import PriceBand
    from tests import test_broker_regate as T
    from tests import test_execution_exits as X

    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    migrate(c)
    phash, (proposal, *_rest) = T._closing(c)  # noqa: SLF001
    report = X.NOW.date() + dt.timedelta(days=10)
    store(c, payload([row("SPY", report, None)], X.NOW.date()), X.NOW - dt.timedelta(hours=1))
    s = X.settings().model_copy(update={"earnings_robinhood_gate": on})
    rg = regater(
        conn=c, broker=T.AccountBroker([]), market=T.Moved(0.10), settings=s,
        proposal=proposal, approval=approval_record(c, phash), kind="open", clock=lambda: T.T1,
    )  # fmt: skip
    read = quote_reader(T.Moved(0.10), proposal, clock=lambda: T.T1, r=0.04)()
    assert read is not None
    # this close-shaped fixture fails the Net EV floor, which runs before the gate input
    monkeypatch.setattr(regate, "_ev_floor", lambda *_a, **_k: (True, ""))
    seen = _capture(monkeypatch)
    rg(PriceBand(lo=D("0.10"), hi=D("0.20"), max_steps=3), read, 1)
    assert {"SPY": report if on else None} in seen


@pytest.mark.parametrize("on", [False, True])
def test_swap_open_uses_the_gate_dates(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    from arc.store.swaps import SwapRepo
    from tests import test_positions_steps as T

    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    migrate(c)
    env, st, swap = T._swap_setup(c)  # noqa: SLF001
    sw = SwapRepo(c).get(swap)
    assert sw is not None
    T._approve(c, sw["close_proposal_hash"])  # noqa: SLF001
    T._fill(c, sw["close_proposal_hash"])  # noqa: SLF001
    env.positions = list
    report = T.NOW.date() + dt.timedelta(days=10)
    store(c, payload([row("SPY", report, None)], T.NOW.date()), T.NOW - dt.timedelta(hours=1))
    seen = _capture(monkeypatch)
    st = st.model_copy(update={"earnings_robinhood_gate": on})
    T._advance(c, env, st, T.NOW + dt.timedelta(seconds=20))  # noqa: SLF001
    assert {"SPY": report if on else None} in seen


def test_ml_menu_reads_the_gate_dates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tests import test_ml_shadow_pipeline as T

    calls: list[bool] = []
    real = pm.gate_earnings

    def spy(c: Any, s: Any, t: Any, today: Any, *, now: Any) -> Any:
        calls.append(s.earnings_robinhood_gate)
        return real(c, s, t, today, now=now)

    monkeypatch.setattr(pm, "gate_earnings", spy)  # steps.py holds its own reference
    monkeypatch.setenv("ARC_EARNINGS_ROBINHOOD_GATE", "true")
    conn, _, _ = T._run(monkeypatch, on=True, data=T._models(tmp_path))  # noqa: SLF001
    assert T._entry(conn) is not None  # noqa: SLF001
    assert calls == [True]


def test_arms_get_controls_rows() -> None:
    from arc.experiments.runner import sync_shared_context
    from tests.test_experiment_fork_personas import _db

    control, arm = _db(), _db()
    p = payload([row("NVDA", D5, D9)])
    store(control, p)
    chain = ["research", "quant.open", "risk.open", "quant.propose", "broker.execute"]
    sync_shared_context(control, arm, ROUTINES, chain, [], as_of=NOW)
    assert entries(arm) == [p.model_dump(mode="json")]


# --- the source alert -------------------------------------------------------------------


def _run_row(conn: sqlite3.Connection, at: dt.datetime, status: str, error: str = "") -> None:
    conn.execute(
        "INSERT INTO routine_runs (run_id, job, reason, scheduled_for, started_at, status, error)"
        " VALUES (?, ?, 'schedule', ?, ?, ?, ?)",
        (f"r-{at.isoformat()}", JOB, to_db(at), to_db(at), status, error),
    )


def test_alert_on_failure_and_expiry_then_clears(conn: sqlite3.Connection) -> None:
    def judge(at: dt.datetime) -> Any:
        return checks.earnings_robinhood(conn, ROUTINES, at)

    assert judge(NOW).severity == "ok"  # never ran
    _run_row(conn, NOW, "ok")
    store(conn, payload([]))
    assert judge(NOW).severity == "ok"
    day = NOW + dt.timedelta(days=1)
    _run_row(conn, day, "failed", "DataToolDriftError: input schema changed")
    res = judge(day)
    assert res.severity == "failed" and res.findings[0].key == checks.EARNINGS_CHECK
    assert "last good dates are still current" in res.findings[0].message
    assert "none are current" in judge(NOW + dt.timedelta(days=7)).findings[0].message
    _run_row(conn, day + dt.timedelta(hours=1), "ok")
    store(conn, payload([], day.date()), day + dt.timedelta(hours=1))
    assert judge(day + dt.timedelta(hours=2)).severity == "ok"
