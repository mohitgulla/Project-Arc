"""CPI and Fed dates for the event rule (E32.3).

The two pages in tests/fixtures/options_data are trimmed copies of what bls.gov and
federalreserve.gov served on 2026-12-28.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import requests
from hypothesis import given
from hypothesis import strategies as st

import arc.ingest.options_data as od
from arc.context.kinds import MacroCalendarPayload, MacroEvent
from arc.context.store import ContextStore
from arc.ingest.macro_dates import DATES_FILE, load_macro_dates, reconcile
from arc.ingest.options_data import (
    fetch_macro_calendar,
    macro_calendar,
    parse_bls_cpi_page,
    parse_fomc_calendar,
)
from arc.monitoring import alerts, checks
from arc.monitoring.alerts import RecordingOpsNotifier
from arc.monitoring.config import MonitoringSettings
from arc.routines.config import load_routines
from arc.rules.evaluate import Outcome, decide
from arc.rules.inputs import RawInputs, StructureState, derive
from arc.rules.models import RuleBook
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET
from arc.watcher.inputs import LiveInputs
from tests.test_options_data import _ctx

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

FIX = Path(__file__).parent / "fixtures" / "options_data"
CPI_PAGE = (FIX / "cpi_2026-12-28.htm").read_bytes()
FED_PAGE = (FIX / "fomccalendars_2026-12-28.htm").read_bytes()
TODAY = dt.date(2026, 12, 28)
NOW = dt.datetime(2026, 12, 28, 5, 45, tzinfo=ET)
DAY = dt.timedelta(days=1)
ROUTINES = load_routines()
MS = MonitoringSettings()
FILE = "config/calendar/us_macro_dates.yaml"


def _get(**pages: bytes | None) -> Callable[[str, str], bytes]:
    """Serve cpi / fomc / ics; ``None`` or absent = the site is down."""

    def get(url: str, _ua: str) -> bytes:
        key = {"cpi.htm": "cpi", "fomccalendars.htm": "fomc", "bls.ics": "ics"}
        body = pages.get(key.get(url.rsplit("/", 1)[-1], ""))
        if body is None:
            raise requests.ConnectionError("down")
        return body

    return get


GOOD = _get(cpi=CPI_PAGE, fomc=FED_PAGE)


def _ics(*days: str) -> bytes:
    return "".join(
        f"BEGIN:VEVENT\r\nSUMMARY:Consumer Price Index\r\nDTSTART:{d}T083000\r\nEND:VEVENT\r\n"
        for d in days
    ).encode()


def _file(tmp_path: Path, cpi: str, fomc: str = "2027-01-27") -> Path:
    path = tmp_path / "dates.yaml"
    path.write_text(f"checked: 2026-12-28\nfomc: [{fomc}]\ncpi: [{cpi}]\n")
    return path


def _first(payload: MacroCalendarPayload, kind: str) -> MacroEvent:
    return next(e for e in payload.events if e.kind == kind)


def _event(day: dt.date, source: str) -> MacroEvent:
    return MacroEvent(date=day.isoformat(), kind="cpi", name="CPI", source=source)


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


# -- the pages and the committed file --------------------------------------------


def test_recorded_bls_page_matches_the_committed_file() -> None:
    events = parse_bls_cpi_page(CPI_PAGE.decode())
    assert [e.date for e in events[:3]] == ["2026-11-10", "2026-12-10", "2027-01-13"]
    assert {(e.time, e.kind, e.source) for e in events} == {("08:30", "cpi", "bls.gov/cpi.htm")}
    listed = tuple(dt.date.fromisoformat(e.date) for e in events)
    assert tuple(d for d in listed if d.year == 2027) == load_macro_dates().cpi


def test_recorded_fed_page_matches_the_committed_file() -> None:
    listed = tuple(dt.date.fromisoformat(e.date) for e in parse_fomc_calendar(FED_PAGE.decode()))
    assert tuple(d for d in listed if d.year == 2027) == load_macro_dates().fomc


def test_a_strategy_meeting_is_not_a_fed_decision() -> None:
    """The Fed's 2027 schedule (2026-11-12): no policy decision at the October 26-27 meeting."""
    text = FED_PAGE.decode()
    days = {e.date for e in parse_fomc_calendar(text)}
    assert "2027-10-27" not in days
    assert {"2027-09-15", "2027-11-17"} <= days  # its neighbours stay
    # January 2026 links a "... Monetary Policy Strategy" statement and did decide.
    assert "2026-01-28" in days
    label = "Monetary Policy Strategy Meeting"
    assert text.count(label) == 1
    assert "2027-10-27" in {e.date for e in parse_fomc_calendar(text.replace(label, ""))}


def test_a_lost_strategy_label_shows_as_a_dispute() -> None:
    page = FED_PAGE.replace(b"Monetary Policy Strategy Meeting", b"")
    payload, _ = fetch_macro_calendar(dt.date(2027, 10, 1), 90, get=_get(fomc=page))
    first = _first(payload, "fomc")
    assert first.date == "2027-10-27"
    assert [(s.source, s.date) for s in first.dispute] == [
        ("federalreserve.gov", "2027-10-27"),
        (FILE, None),
    ]


@pytest.mark.parametrize(
    "text",
    ["", "checked: 2026-12-28\nfomc: []\ncpi: []\n", "cpi: [2027-02-01, 2027-01-01]\n"],
)
def test_a_bad_dates_file_is_a_value_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "dates.yaml"
    with pytest.raises(ValueError, match="cannot read"):
        load_macro_dates(path)
    path.write_text(text)
    with pytest.raises(ValueError, match="MacroDates"):
        load_macro_dates(path)
    with pytest.raises(ValueError, match="ascend"):
        load_macro_dates(_file(tmp_path, "2027-02-10, 2027-01-13"))


# -- sources in order --------------------------------------------------------------


def test_official_pages_win_and_carry_source_and_fetch_time() -> None:
    payload, counts = fetch_macro_calendar(TODAY, 90, get=GOOD, fetched_at=NOW)
    cpi, fomc = _first(payload, "cpi"), _first(payload, "fomc")
    assert (cpi.date, cpi.source, cpi.dispute) == ("2027-01-13", "bls.gov/cpi.htm", [])
    assert (fomc.date, fomc.source, fomc.dispute) == ("2027-01-27", "federalreserve.gov", [])
    assert cpi.fetched_at == fomc.fetched_at == NOW.isoformat()
    assert counts == {"fomc": 15, "cpi": 14, "bls": 0, "bea": 0, "file": 19}


@pytest.mark.parametrize(
    "page",
    [
        b"<html>We moved</html>",
        CPI_PAGE.replace(b"Release Date", b"Published"),
        CPI_PAGE.replace(b"Jan. 13, 2027", b"To be announced"),
        CPI_PAGE.replace(b"Jan. 13, 2027", b"Jan. 32, 2027"),
        CPI_PAGE.replace(b"<td>08:30 AM</td>", b""),
    ],
)
def test_cpi_layout_change_falls_back_to_the_ics_then_the_file(page: bytes) -> None:
    status: dict[str, str] = {}
    ics = _get(cpi=page, fomc=FED_PAGE, ics=_ics("20270113"))
    payload, counts = fetch_macro_calendar(TODAY, 90, get=ics, status=status)
    assert (counts["cpi"], status["cpi"]) == (0, "failed:ValueError")
    assert [(e.date, e.source) for e in payload.events if e.kind == "cpi"] == [
        ("2027-01-13", "bls.gov/bls.ics"),
        ("2027-02-11", FILE),
        ("2027-03-10", FILE),
    ]
    payload, _ = fetch_macro_calendar(TODAY, 90, get=_get(cpi=page))
    assert (_first(payload, "cpi").date, _first(payload, "cpi").source) == ("2027-01-13", FILE)


def test_fed_layout_change_falls_back_to_the_file() -> None:
    page = FED_PAGE.replace(b"fomc-meeting__date", b"meeting-day")
    status: dict[str, str] = {}
    payload, _ = fetch_macro_calendar(TODAY, 90, get=_get(fomc=page), status=status)
    assert status["fomc"] == "failed:ValueError"
    assert (_first(payload, "fomc").date, _first(payload, "fomc").source) == ("2027-01-27", FILE)


# -- disagreements -------------------------------------------------------------------


@pytest.mark.parametrize("other", ["2027-01-12", "2027-01-20"])
def test_disagreement_keeps_the_earlier_date_and_shows_both(tmp_path: Path, other: str) -> None:
    path = _file(tmp_path, other)
    payload, _ = fetch_macro_calendar(TODAY, 90, get=GOOD, dates_file=path)
    cpi = _first(payload, "cpi")
    assert cpi.date == min(other, "2027-01-13")
    assert [(s.source, s.date) for s in cpi.dispute] == [
        ("bls.gov/cpi.htm", "2027-01-13"),
        (FILE, other),
    ]
    assert _first(payload, "fomc").dispute == []


def test_a_disputed_date_still_counts_after_the_earlier_one_passes(tmp_path: Path) -> None:
    path = _file(tmp_path, "2027-01-20")
    stored, _ = fetch_macro_calendar(TODAY, 90, get=GOOD, dates_file=path)
    raw = RawInputs(cpi_days=stored.days("cpi"))
    jan14 = dt.datetime(2027, 1, 14, 15, 45, tzinfo=ET)
    assert derive(("sessions_to_cpi",), raw, jan14)["sessions_to_cpi"].value == 3
    # The next morning's run keeps it too: the 13th is past, the 20th may still be the day.
    fresh, _ = fetch_macro_calendar(jan14.date(), 90, get=GOOD, dates_file=path)
    assert _first(fresh, "cpi").date == "2027-01-20" and _first(fresh, "cpi").dispute


def test_a_far_disagreement_uses_the_official_page_without_an_alert(tmp_path: Path) -> None:
    path = _file(tmp_path, "2027-01-13, 2027-02-11, 2027-03-09")
    payload, _ = fetch_macro_calendar(TODAY, 90, get=GOOD, dates_file=path)
    march = [e for e in payload.events if e.kind == "cpi"][2]
    assert (march.date, march.dispute) == ("2027-03-10", [])


def test_a_source_that_skips_a_date_disagrees_only_if_its_list_goes_further() -> None:
    jan, feb = dt.date(2027, 1, 13), dt.date(2027, 2, 11)
    page, file = [_event(feb, "page")], [_event(jan, "file"), _event(feb, "file")]
    got = reconcile([page, file], TODAY, 45)
    assert [(e.date, len(e.dispute)) for e in got] == [("2027-01-13", 2), ("2027-02-11", 0)]
    assert [(s.source, s.date) for s in got[0].dispute] == [("file", "2027-01-13"), ("page", None)]
    ended = [_event(TODAY - 18 * DAY, "ics")]
    assert reconcile([ended, file], TODAY, 45) == file


_DAYS = st.lists(st.integers(-40, 120), unique=True, max_size=6)


@given(_DAYS, _DAYS, _DAYS)
def test_no_close_date_from_any_source_is_ever_lost(a: Any, b: Any, c: Any) -> None:
    sources = [
        [_event(TODAY + n * DAY, name) for n in days]
        for name, days in zip("abc", (a, b, c), strict=True)
    ]
    payload = macro_calendar(reconcile(sources, TODAY, 45), TODAY, 90)
    close = {TODAY + n * DAY for n in (*a, *b, *c) if 0 <= n <= 45}
    assert close <= set(payload.days("cpi"))


# -- alerts ----------------------------------------------------------------------------


def _store(conn: sqlite3.Connection, payload: MacroCalendarPayload) -> None:
    ContextStore(conn).write(
        kind="macro_calendar",
        subject="market",
        payload=payload,
        produced_by="macro_calendar",
        now=NOW,
        ttl=7 * DAY,
    )


def _check(conn: sqlite3.Connection, now: dt.datetime = NOW, **kw: Any) -> checks.CheckResult:
    return checks.macro_dates(conn, ROUTINES, MS, now, **kw)


def _keys(res: checks.CheckResult) -> list[str]:
    return [f.key.removeprefix(checks.MACRO_DATES) for f in res.findings]


def test_no_alert_when_both_dates_are_close(conn: sqlite3.Connection) -> None:
    assert _check(conn).summary == "dates not judged: job never ran"
    _store(conn, fetch_macro_calendar(TODAY, 90, get=GOOD)[0])
    res = _check(conn)
    assert (res.severity, res.findings) == ("ok", ())
    assert res.summary == "next Fed decision 2027-01-27, next CPI release 2027-01-13"


def test_alert_when_no_date_is_close_enough(conn: sqlite3.Connection) -> None:
    fomc = _event(TODAY + 71 * DAY, "x").model_copy(update={"kind": "fomc"})
    _store(conn, macro_calendar([fomc], TODAY, 90))
    res = _check(conn)
    assert (res.severity, _keys(res)) == ("failed", ["none:fomc", "none:cpi"])
    assert (
        "no Fed decision date in the next 70 days (next known: 2027-03-09)"
        in res.findings[0].message
    )
    assert "no CPI release date in the next 60 days (next known: none)" in res.findings[1].message
    assert _keys(_check(conn, NOW + DAY)) == ["none:cpi"]


def test_alert_when_the_job_stopped_and_its_dates_expired(conn: sqlite3.Connection) -> None:
    _store(conn, fetch_macro_calendar(TODAY, 90, get=GOOD)[0])
    assert _keys(_check(conn, NOW + 7 * DAY)) == ["none:fomc", "none:cpi"]


def test_dispute_alert_shows_both_dates_then_clears(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    path = _file(tmp_path, "2027-01-12")
    notifier = RecordingOpsNotifier()

    def tick(now: dt.datetime) -> None:
        results = [_check(conn, now)]
        alerts.apply(conn, results, now=now, correlation={}, notifier=notifier)

    _store(conn, fetch_macro_calendar(TODAY, 90, get=GOOD, dates_file=path)[0])
    tick(NOW)
    tick(NOW + DAY)
    assert len(notifier.posts) == 1
    assert "bls.gov/cpi.htm says 2027-01-13" in notifier.posts[0]
    assert f"{FILE} says 2027-01-12 (using 2027-01-12)" in notifier.posts[0]
    _store(conn, fetch_macro_calendar(TODAY, 90, get=GOOD)[0])
    tick(NOW + 2 * DAY)
    assert "resolved: CPI / Fed dates: `dispute:cpi` cleared" in notifier.posts[1]


@pytest.mark.parametrize(
    ("day", "want"),
    [
        (dt.date(2027, 8, 19), []),  # 90 days before the last Fed date
        (dt.date(2027, 8, 20), ["file:fomc"]),
        (dt.date(2027, 9, 12), ["file:fomc", "file:cpi"]),
    ],
)
def test_alert_when_the_committed_file_runs_out(
    conn: sqlite3.Connection, day: dt.date, want: list[str]
) -> None:
    res = _check(conn, dt.datetime.combine(day, dt.time(9), tzinfo=ET))
    assert (_keys(res), res.severity) == (want, "degraded" if want else "ok")
    if len(want) == 1:
        assert "end 2027-11-17 (89 days left" in res.findings[0].message


def test_alert_when_the_committed_file_is_unreadable(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    assert _keys(_check(conn, dates_file=tmp_path / "gone.yaml")) == ["file:unreadable"]


def test_paused_job_is_not_judged(conn: sqlite3.Connection) -> None:
    paused = ROUTINES.model_copy(update={"sources": {}})
    late = dt.datetime(2028, 1, 3, 9, 0, tzinfo=ET)
    assert checks.macro_dates(conn, paused, MS, late).severity == "ok"


def test_every_feed_alert_has_a_resolve_line(conn: sqlite3.Connection) -> None:
    """``feed:earnings_robinhood`` had none, so resolving it crashed the health check."""
    for prefix, check in alerts._RESOLVED_BY:
        if not prefix.startswith("feed:"):
            continue
        failed = checks.Finding(key=f"{prefix}x", kind="feed", severity="failed", message="m")
        notifier = RecordingOpsNotifier()
        for findings in ((failed,), ()):
            result = checks.CheckResult(check, "ok", "s", findings)
            alerts.apply(conn, [result], now=NOW, correlation={}, notifier=notifier)
        assert "resolved:" in notifier.posts[1]


# -- from the job to the rule ----------------------------------------------------------


class _NoMarket:
    def history_bars(self, *_a: Any, **_kw: Any) -> list[Any]:
        return []

    def option_quotes(self, _occ: Any) -> dict[str, Any]:
        return {}


BOOK = RuleBook.model_validate(
    {
        "freshness": {"daily_close_sessions": 0, "minute_1": "3m", "quote": "1m"},
        "rules": {
            "enter": {
                "side": "entry",
                "description": "d",
                "when": {"any": ["minutes_since_open > 0", "sessions_to_cpi > 2"]},
            },
            "leave": {
                "side": "exit",
                "description": "d",
                "when": {"any": ["dte <= 21", "sessions_to_cpi < 1", "sessions_to_fomc < 1"]},
            },
        },
    }
)


def test_job_to_rule_inputs(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    from arc.routines.handlers import macro_calendar_source

    monkeypatch.setattr(od, "http_get", GOOD)
    shipped = ROUTINES.sources["macro_calendar"].options
    options = {k: shipped[k] for k in ("horizon_days", "conflict_days")}
    ctx = _ctx(conn, "macro_calendar", ["macro_calendar"], **options)
    ctx.now = NOW
    result = macro_calendar_source(ctx)
    assert "CPI 2027-01-13 (bls.gov/cpi.htm) · FOMC 2027-01-27" in result.summary
    inputs = LiveInputs(conn, _NoMarket(), ["SPY"])
    at = dt.datetime(2026, 12, 28, 15, 45, tzinfo=ET)
    inputs.refresh(at)
    got = derive(("sessions_to_cpi", "sessions_to_fomc"), inputs.raw("SPY"), at)
    assert {k: v.value for k, v in got.items()} == {"sessions_to_cpi": 11, "sessions_to_fomc": 20}
    assert decide(BOOK, "enter", inputs.raw("SPY"), now=at).outcome is Outcome.FIRE


def test_unknown_date_blocks_entries_never_exits() -> None:
    at = dt.datetime(2026, 12, 28, 15, 45, tzinfo=ET)
    held = StructureState(expiration=at.date() + 20 * DAY, entry_credit=1.0)
    raw = RawInputs(structure=held)
    assert decide(BOOK, "enter", raw, now=at).outcome is Outcome.UNKNOWN
    assert decide(BOOK, "leave", raw, now=at).outcome is Outcome.FIRE


def test_shipped_window_covers_the_alert_and_the_longest_gap() -> None:
    horizon = ROUTINES.sources["macro_calendar"].options["horizon_days"] * DAY
    cfg = ROUTINES.monitoring.macro_dates
    dates = load_macro_dates(DATES_FILE)
    for days, within in ((dates.cpi, cfg.no_cpi_within), (dates.fomc, cfg.no_fomc_within)):
        gap = max(b - a for a, b in zip(days, days[1:], strict=False))
        assert gap <= within < horizon  # a normal gap between two dates never alerts
