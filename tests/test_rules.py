"""Entry/exit rule contract (E31.1, D146): YAML in, one evaluator, two adapters."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from arc.journal.store import JournalStore
from arc.monitoring.alerts import RecordingOpsNotifier
from arc.rules.adapters import BacktestRules, LiveRules
from arc.rules.conditions import ConditionError, evaluate_known, numeric_condition_names
from arc.rules.evaluate import Decision, Flag, HeldBy, InputStatus, Outcome, decide
from arc.rules.inputs import (
    INPUTS,
    Point,
    RawInputs,
    Resolution,
    StructureState,
    close_point,
    derive,
)
from arc.rules.models import RuleBook, load_rules
from arc.store.migrate import migrate
from arc.utils.calendar import ET, session_close, sessions_between
from arc.utils.yamlload import safe_load

DAY = dt.date(2023, 6, 7)  # a Wednesday; the next FOMC decision is 2023-06-14
CLOSE = session_close(DAY)
NOON = dt.datetime(2023, 6, 7, 12, 0, tzinfo=ET)
FOMC = (dt.date(2023, 5, 3), dt.date(2023, 6, 14))
CPI = (dt.date(2023, 6, 13),)

RULES = """
freshness: {daily_close_sessions: 0, minute_1: 3m, quote: 1m}
rules:
  calm_uptrend:
    side: entry
    description: Uptrend, contango, rich premium, no event close by
    when:
      all:
        - spy_vs_sma200_pct > 0
        - vix_term_slope_pct > 0
        - iv_minus_rv_pts > 2
        - sessions_to_fomc > 2 and sessions_to_cpi > 2
    cooldown: 7d
    max_fires_per_session: 1
    validated_on: daily_close
  either_signal:
    side: entry
    description: Either signal is enough
    when: {any: [spy_vs_sma200_pct > 0, vix_term_slope_pct > 0]}
  manage:
    side: exit
    description: Half the credit, 21 days left, or twice the credit to close
    when:
      any:
        - structure_pnl_pct_credit >= 50
        - structure_pnl_pct_credit <= -100
        - dte <= 21
        - all: [short_strike_delta_abs > 0.5, minutes_to_close <= 30]
"""
BOOK = RuleBook.model_validate(safe_load(RULES))


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    migrate(c)
    return c


def closes(until: dt.date = DAY, *, up: bool = True, n: int = 260) -> pd.Series:
    days = sessions_between(until - dt.timedelta(days=500), until)[-n:]
    step = 0.2 if up else -0.2
    return pd.Series([400.0 + step * i for i in range(len(days))], index=days)


def raw(**kw: Any) -> RawInputs:
    base: dict[str, Any] = {
        "spy_closes": closes(),
        "underlying_closes": closes(),
        "vix": close_point(14.0, DAY),
        "vix3m": close_point(17.0, DAY),
        "atm_iv_30d": close_point(0.14, DAY),
        "fomc_days": FOMC,
        "cpi_days": CPI,
    }
    return RawInputs(**{**base, **kw})


def held(pnl: Point | None, *, days_left: int = 40, delta: Point | None = None) -> RawInputs:
    return RawInputs(
        structure=StructureState(
            expiration=DAY + dt.timedelta(days=days_left),
            entry_credit=1.66,
            pnl=pnl,
            short_strike_delta=delta or close_point(-0.3, DAY),
        )
    )


def one(when: Any, side: str = "entry", **kw: Any) -> RuleBook:
    return RuleBook.model_validate(
        {
            "freshness": {"daily_close_sessions": 0, "minute_1": "3m", "quote": "1m"},
            "rules": {"r": {"side": side, "description": "d", "when": when, **kw}},
        }
    )


# -- expressions -------------------------------------------------------------


@pytest.mark.parametrize(
    ("expr", "env", "want"),
    [
        ("a > 1", {"a": 2}, True),
        ("a > 1", {}, None),
        ("not a > 1", {}, None),
        ("not a > 1", {"a": 1}, True),
        ("a > 1 and b > 1", {"a": 0}, False),
        ("a > 1 and b > 1", {"a": 2}, None),
        ("a > 1 or b > 1", {"a": 2}, True),
        ("a > 1 or b > 1", {"a": 0}, None),
        ("0 < a < b", {"a": -1}, False),
        ("0 < a < b", {"a": 1}, None),
        ("-a < 0", {}, None),
        ("a in (1, 2)", {"a": 2}, True),
        ("a not in (1, b)", {"a": 2}, None),
    ],
)
def test_missing_values_stay_unknown(expr: str, env: dict[str, float], want: bool | None) -> None:
    assert evaluate_known(expr, env) is want


@pytest.mark.parametrize(
    "expr",
    ["a", "not a", "1 > 0", "a > '1'", "a > True", "a > None", "(a > 1) > 0", "a > 1e999",
     "a in b", "a > (1, 2)", "a + 1 > 2", "f(a) > 1", "a >"],
)  # fmt: skip
def test_only_numeric_comparisons(expr: str) -> None:
    with pytest.raises(ConditionError):
        numeric_condition_names(expr)


# -- models ------------------------------------------------------------------


def test_shipped_file_loads_with_no_rules_and_every_input_is_documented() -> None:
    """In the header of the rules file, or in the table of RUNBOOK section 8 (E34.9)."""
    assert load_rules().rules == {}
    root = Path(__file__).parent.parent
    header = (root / "config/rules.yaml").read_text()
    table = (root / "docs/RUNBOOK.md").read_text()
    assert [n for n in INPUTS if f"#   {n} " not in header and f"| `{n}` |" not in table] == []


@pytest.mark.parametrize(
    ("when", "kw", "match"),
    [
        ("vixx > 1", {}, "unknown input vixx"),
        ("dte", {}, "not a comparison"),
        ({"all": []}, {}, "at least 1"),
        ({"all": ["sessions_to_cpi > 1"], "any": ["sessions_to_cpi > 1"]}, {}, "Extra inputs"),
        ("dte <= 21", {}, "no open structure"),
        ("sessions_to_cpi > 1", {"threshold": 3}, "Extra inputs"),
        ("sessions_to_cpi > 1", {"cooldown": "soon"}, "invalid duration"),
        ("sessions_to_cpi > 1", {"max_fires_per_session": 0}, "greater than or equal to 1"),
    ],
)
def test_bad_rules_fail_at_load(when: Any, kw: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        one(when, **kw)


def test_new_rule_needs_only_yaml(tmp_path: Path) -> None:
    path = tmp_path / "rules.yaml"
    path.write_text(
        RULES
        + """
  late_and_quiet:
    side: entry
    description: Last hour, premium rich
    when: {all: [minutes_to_close <= 60, {any: [iv_minus_rv_pts > 3, vix_term_slope_pct > 10]}]}
"""
    )
    d = decide(load_rules(path), "late_and_quiet", raw(), now=CLOSE)
    assert d.outcome is Outcome.FIRE


# -- inputs ------------------------------------------------------------------


def test_input_values() -> None:
    r = replace(raw(), structure=held(close_point(0.83, DAY)).structure)
    got = {k: v.value for k, v in derive(tuple(INPUTS), r, CLOSE).items()}
    s = closes()
    assert got["spy_vs_sma200_pct"] == pytest.approx((s.iloc[-1] / s.iloc[-200:].mean() - 1) * 100)
    assert got["vix_term_slope_pct"] == pytest.approx(300 / 14, abs=1e-5)
    assert got["iv_minus_rv_pts"] == pytest.approx(14.0, abs=0.1)  # a steady climb: RV near 0
    assert got["sessions_to_fomc"] == 5 and got["sessions_to_cpi"] == 4
    assert got["minutes_since_open"] == 390 and got["minutes_to_close"] == 0
    assert got["structure_pnl_pct_credit"] == 50.0
    assert got["dte"] == 40 and got["short_strike_delta_abs"] == 0.3


def test_event_day_is_zero_and_past_the_calendar_is_missing() -> None:
    def value(now: dt.datetime) -> float | None:
        return derive(("sessions_to_fomc",), raw(), now)["sessions_to_fomc"].value

    assert value(dt.datetime(2023, 6, 14, 15, 0, tzinfo=ET)) == 0
    assert value(dt.datetime(2023, 6, 15, 10, 0, tzinfo=ET)) is None


def test_early_close_and_holiday_times() -> None:
    def left(now: dt.datetime) -> float | None:
        return derive(("minutes_to_close",), RawInputs(), now)["minutes_to_close"].value

    assert left(dt.datetime(2023, 11, 24, 12, 30, tzinfo=ET)) == 30
    assert left(dt.datetime(2023, 11, 23, 12, 30, tzinfo=ET)) is None


def test_later_closes_never_leak_in() -> None:
    crash = pd.concat([closes(), pd.Series([1.0], index=[dt.date(2023, 6, 8)])])
    names = ("spy_vs_sma200_pct", "iv_minus_rv_pts")
    with_future = raw(spy_closes=crash, underlying_closes=crash)
    assert derive(names, with_future, CLOSE) == derive(names, raw(), CLOSE)
    # During the session today's row is unfinished: the previous close is the last one.
    obs = derive(names, raw(), NOON)["spy_vs_sma200_pct"]
    assert obs.sources[0].at == session_close(dt.date(2023, 6, 6))


def test_short_history_is_missing() -> None:
    r = raw(spy_closes=closes(n=199), underlying_closes=closes(n=20))
    got = derive(("spy_vs_sma200_pct", "iv_minus_rv_pts", "spy_vs_high252_pct"), r, CLOSE)
    assert [o.value for o in got.values()] == [None, None, None]


def test_distance_from_the_252_session_high() -> None:
    def value(s: pd.Series, now: dt.datetime = CLOSE) -> float | None:
        return derive(("spy_vs_high252_pct",), raw(spy_closes=s), now)["spy_vs_high252_pct"].value

    flat = closes(n=253) * 0 + 100.0
    old, inside = flat.copy(), flat.copy()
    old.iloc[0], inside.iloc[1] = 200.0, 200.0
    assert value(flat) == 0.0  # today's close counts as the high
    assert value(old) == 0.0  # 253 sessions back: outside the window
    assert value(inside) == -50.0  # the oldest of the 252
    assert value(flat.iloc[-252:]) == 0.0 and value(flat.iloc[-251:]) is None
    fell = flat.copy()
    fell.iloc[-1] = 95.0
    assert value(fell) == -5.0
    assert decide(
        one("spy_vs_high252_pct <= -5"), "r", raw(spy_closes=fell), now=CLOSE
    ).outcome is (Outcome.FIRE)
    assert value(pd.concat([flat, pd.Series([300.0], index=[dt.date(2023, 6, 8)])])) == 0.0


def test_undeclared_resolution_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = replace(INPUTS["vix_term_slope_pct"], resolutions=frozenset({Resolution.DAILY_CLOSE}))
    monkeypatch.setitem(INPUTS, "vix_term_slope_pct", spec)
    r = raw(vix=Point(value=14, at=CLOSE, resolution=Resolution.QUOTE))
    with pytest.raises(ValueError, match="not defined at resolution quote"):
        derive(("vix_term_slope_pct",), r, CLOSE)


# -- decisions ---------------------------------------------------------------


def test_fire_names_the_values_behind_it() -> None:
    d = decide(BOOK, "calm_uptrend", raw(), now=CLOSE, subject="SPY")
    assert d.outcome is Outcome.FIRE and not d.unusable and d.flags == ()
    assert len(d.decided_by) == 4
    assert {i.name for i in d.inputs} == set(BOOK.rules["calm_uptrend"].inputs)
    assert Decision.model_validate_json(d.model_dump_json()) == d


def test_no_fire_names_the_failing_condition() -> None:
    d = decide(BOOK, "calm_uptrend", raw(vix3m=close_point(13.0, DAY)), now=CLOSE)
    assert d.outcome is Outcome.NO_FIRE and d.held_by is None
    assert d.decided_by == ("vix_term_slope_pct > 0",)


def _aged(resolution: Resolution, **age: int) -> Point:
    return Point(value=17, at=CLOSE - dt.timedelta(**age), resolution=resolution)


@pytest.mark.parametrize(
    ("point", "status"),
    [
        (None, InputStatus.MISSING),
        (close_point(float("nan"), DAY), InputStatus.MISSING),
        (close_point(17.0, dt.date(2023, 6, 6)), InputStatus.STALE),
        (close_point(17.0, dt.date(2023, 6, 8)), InputStatus.FUTURE),
        (_aged(Resolution.QUOTE, seconds=61), InputStatus.STALE),
        (_aged(Resolution.QUOTE, seconds=60), InputStatus.OK),
        (_aged(Resolution.MINUTE_1, minutes=4), InputStatus.STALE),
        (_aged(Resolution.MINUTE_1, minutes=3), InputStatus.OK),
    ],
)
def test_unusable_input_never_opens(point: Point | None, status: InputStatus) -> None:
    for rule in ("calm_uptrend", "either_signal"):  # either_signal holds on the other branch
        d = decide(BOOK, rule, raw(vix3m=point), now=CLOSE)
        assert next(i for i in d.inputs if i.name == "vix_term_slope_pct").status is status
        assert d.outcome is (Outcome.FIRE if status is InputStatus.OK else Outcome.UNKNOWN)


def test_exit_still_fires_when_an_unrelated_input_is_missing() -> None:
    d = decide(BOOK, "manage", held(None, days_left=21), now=CLOSE)
    assert d.outcome is Outcome.FIRE and d.decided_by == ("dte <= 21",)
    assert [i.name for i in d.unusable] == ["structure_pnl_pct_credit"]
    assert decide(BOOK, "manage", held(None), now=CLOSE).outcome is Outcome.UNKNOWN


@pytest.mark.parametrize(
    ("pnl", "outcome"),
    [(0.83, "fire"), (0.82, "no_fire"), (-1.65, "no_fire"), (-1.66, "fire")],
)
def test_exit_thresholds_on_the_credit(pnl: float, outcome: str) -> None:
    assert decide(BOOK, "manage", held(close_point(pnl, DAY)), now=CLOSE).outcome == outcome


def test_cooldown_and_session_limit() -> None:
    b = one("sessions_to_cpi > 1", cooldown="30m", max_fires_per_session=2)

    def run(*minutes_ago: int) -> Decision:
        fires = [NOON - dt.timedelta(minutes=m) for m in minutes_ago]
        return decide(b, "r", raw(), now=NOON, fires=fires)

    assert run(29).held_by is HeldBy.COOLDOWN and run(29).outcome is Outcome.NO_FIRE
    assert run(30).outcome is Outcome.FIRE
    assert run(90, 60).held_by is HeldBy.SESSION_LIMIT
    assert run(24 * 60, 25 * 60, 60).outcome is Outcome.FIRE  # yesterday's do not count
    assert run(-1).held_by is HeldBy.COOLDOWN  # clock skew cannot double-fire


def test_flags() -> None:
    daily = one("sessions_to_cpi > 1", validated_on="daily_close")
    assert decide(daily, "r", raw(), now=NOON).flags == (Flag.DAILY_RULE_INTRADAY,)
    assert decide(daily, "r", raw(), now=NOON).outcome is Outcome.FIRE
    assert decide(daily, "r", raw(), now=CLOSE).flags == ()
    assert decide(one("sessions_to_cpi > 1"), "r", raw(), now=CLOSE).flags == (Flag.NOT_VALIDATED,)
    minute = one("sessions_to_cpi > 1", validated_on="minute_1")
    assert decide(minute, "r", raw(), now=NOON).flags == ()


def test_naive_time_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        decide(BOOK, "manage", held(None), now=NOON.replace(tzinfo=None))


# -- parity ------------------------------------------------------------------

DAYS = sessions_between(dt.date(2023, 5, 22), dt.date(2023, 6, 14))
UP, DOWN = closes(DAYS[-1]), closes(DAYS[-1], up=False)
_value = st.none() | st.floats(-3, 40, allow_nan=False)
_row = st.tuples(st.booleans(), _value, _value, _value, _value, st.integers(0, 60))


def _day_inputs(day: dt.date, row: tuple[Any, ...], res: Resolution) -> RawInputs:
    up, vix, vix3m, iv, pnl, left = row

    def pt(v: float | None) -> Point | None:
        return None if v is None else Point(value=v, at=session_close(day), resolution=res)

    return RawInputs(
        spy_closes=UP if up else DOWN,
        underlying_closes=UP if up else DOWN,
        vix=pt(vix),
        vix3m=pt(vix3m),
        atm_iv_30d=pt(None if iv is None else iv / 100),
        fomc_days=FOMC,
        cpi_days=CPI,
        structure=StructureState(
            expiration=day + dt.timedelta(days=left),
            entry_credit=1.5,
            pnl=pt(pnl),
            short_strike_delta=pt(-0.4),
        ),
    )


@settings(max_examples=40, deadline=None)
@given(st.lists(_row, min_size=len(DAYS), max_size=len(DAYS)))
def test_backtest_and_live_decide_the_same(rows: list[tuple[Any, ...]]) -> None:
    """Identical inputs give identical decisions; so do closing quotes at the same prices."""
    back, live = BacktestRules(BOOK), LiveRules(BOOK, _conn(), RecordingOpsNotifier())
    fires: dict[str, list[dt.datetime]] = {name: [] for name in BOOK.rules}
    no_sources = {"inputs": {"__all__": {"sources"}}}

    for day, row in zip(DAYS, rows, strict=True):
        now = session_close(day)
        daily = _day_inputs(day, row, Resolution.DAILY_CLOSE)
        quotes = _day_inputs(day, row, Resolution.QUOTE)
        for name in BOOK.rules:
            a = back.decide(name, daily, day, subject="SPY")
            assert a == live.decide(name, daily, now, subject="SPY", fires=fires[name])
            b = live.decide(name, quotes, now, subject="SPY", fires=fires[name])
            assert a.model_dump(exclude=no_sources) == b.model_dump(exclude=no_sources)
            if b.outcome is Outcome.FIRE:
                fires[name].append(now)


# -- standing alone (E34.1) --------------------------------------------------


@pytest.mark.parametrize("module", ["arc.rules.evaluate", "arc.rules.adapters"])
def test_the_rule_engine_loads_no_old_package(module: str) -> None:
    # A package's __init__ can pull modules in without import-linter seeing it.
    old = {"slack", "personas", "ml", "universe", "routines", "context", "journal", "pipeline"}
    code = f"import sys, {module}; print(*(m for m in sys.modules if m.startswith('arc.')))"
    out = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    loaded = out.stdout.split()
    assert module in loaded
    assert [m for m in loaded if m.split(".")[1] in old] == []


# -- exit alerts -------------------------------------------------------------


def test_unreadable_exit_is_journaled_and_alerted_once() -> None:
    conn, notes = _conn(), RecordingOpsNotifier()
    live = LiveRules(BOOK, conn, notes)

    def run(minute: int, *, pnl: bool) -> Decision:
        now = NOON + dt.timedelta(minutes=minute)
        q = Point(value=0.1, at=now, resolution=Resolution.QUOTE)
        return live.decide(
            "manage", held(q if pnl else None, delta=q), now, subject="os-1", fires=()
        )

    assert run(0, pnl=False).outcome is Outcome.UNKNOWN
    run(1, pnl=False)
    rows = conn.execute("SELECT * FROM decisions").fetchall()
    assert [(r["reason_code"], r["subject"]) for r in rows] == [("exit:rule_input", "os-1")]
    (rec,) = JournalStore(conn).decisions()  # the plain row still reads as a journal record
    assert (rec.persona, rec.stage, rec.choice) == ("system", "exit", "noted")
    payload = json.loads(rows[0]["payload"])
    assert payload["outcome"] == "unknown" and payload["inputs"]
    alert = conn.execute("SELECT * FROM ops_alerts").fetchone()
    assert alert["key"] == "exit_rule_input:manage:os-1" and alert["posted_ts"]
    assert len(notes.posts) == 1 and "structure_pnl_pct_credit missing" in notes.posts[0]

    run(2, pnl=True)
    run(3, pnl=True)
    assert conn.execute("SELECT resolved_at FROM ops_alerts").fetchone()[0]
    assert len(notes.posts) == 2 and "readable again" in notes.posts[1]
    run(4, pnl=False)  # a new outage is a new alert
    assert len(notes.posts) == 3


def test_unknown_entry_is_not_alerted() -> None:
    conn, notes = _conn(), RecordingOpsNotifier()
    live = LiveRules(BOOK, conn, notes)
    d = live.decide("calm_uptrend", RawInputs(), CLOSE, subject="SPY", fires=())
    assert d.outcome is Outcome.UNKNOWN and notes.posts == []
    assert conn.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0
