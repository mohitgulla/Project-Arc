"""E34.9: one builder of rule inputs for the backtest and the engine, and where they come from."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
import pytest
import requests

from arc.broker.robinhood import data_reads
from arc.cli import main
from arc.data.base import HistoryBar, OptionContract, UnderlyingQuote
from arc.data.index_quotes import RobinhoodIndexes
from arc.engine_store.files import init_engine_store, open_engine_store
from arc.engine_store.models import DailyInput
from arc.engine_store.repos import DailyInputRepo
from arc.features.tracked import WARMUP, adx, ema_gap, money_flow_index, volume_shelves
from arc.inputs.build import EventDates, Facts, Limits, Reading, build_raw, close_reading
from arc.inputs.daily import facts_from_store, update
from arc.inputs.live import NearExpiries, live_iv30, price_from_quote, with_live
from arc.inputs.show import input_lines
from arc.inputs.sources import (
    bar_rows,
    calendar_rows,
    dividend_rows,
    investment_yield,
    iv_rows,
    tbill_rows,
    vol_rows,
)
from arc.research.data import IndexData
from arc.research.entry import atm_iv_30d, decide_entries
from arc.research.event_days import load_event_days
from arc.research.simulate import _EntryDay
from arc.rules.evaluate import InputReading, read_inputs
from arc.rules.inputs import INPUTS, InputStatus, RawInputs, Resolution, Scope
from arc.rules.models import Freshness
from arc.store.db import connect
from arc.store.identity import write_store_env
from arc.store.migrate import migrate
from arc.utils.calendar import ET, previous_session, session_close, sessions_between
from tests.fake_robinhood_mcp import fixture_tools
from tests.test_index_entry import _indexes, _rules
from tests.test_index_study import DAY, _spec, _write

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator
    from pathlib import Path

NOW = dt.datetime(2026, 12, 28, 15, 45, tzinfo=ET)  # a Monday; Friday was a holiday
LAST = dt.date(2026, 12, 24)  # the last completed session, an early close
FRESH = Freshness.model_validate({"daily_close_sessions": 0, "minute_1": "185s", "quote": "1m"})
FIVE = (
    "spy_vs_sma200_pct",
    "vix_term_slope_pct",
    "iv_minus_rv_pts",
    "sessions_to_fomc",
    "sessions_to_cpi",
)
TRACKED = ("adx14", "mfi14", "ema8_21_gap_usd", "shelf_distance_usd", "shelves_above_strike")


# --- synthetic facts --------------------------------------------------------------------------


def _bars(n: int = 300, last: dt.date = LAST, seed: int = 7) -> pd.DataFrame:
    days = sessions_between(last - dt.timedelta(days=int(n * 1.6) + 10), last)[-n:]
    rng = np.random.default_rng(seed)
    close = 600.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.009, n)))
    span = close * rng.uniform(0.002, 0.012, n)
    return pd.DataFrame(
        {
            "high": close + span * rng.uniform(0.2, 1, n),
            "low": close - span * rng.uniform(0.2, 1, n),
            "close": close,
            "volume": rng.uniform(4e7, 9e7, n),
        },
        index=pd.Index(days),
    )


def _facts(**change: Any) -> Facts:
    bars = _bars()
    base: dict[str, Any] = {
        "closes": {"SPY": {"alpaca": bars["close"]}},
        "spy_bars": {"alpaca": bars},
        "vix": (close_reading(15.0, LAST, "cboe"),),
        "vix3m": (close_reading(18.0, LAST, "cboe"),),
        "iv30": {"SPY": (close_reading(0.13, LAST, "alpaca"),)},
        "events": {
            "fomc": EventDates((dt.date(2027, 1, 27),), "federalreserve.gov", NOW),
            "cpi": EventDates((dt.date(2027, 1, 13),), "bls.gov", NOW),
        },
    }
    return Facts(**(base | change))


def _read(facts: Facts, *names: str, now: dt.datetime = NOW, **kw: Any) -> dict[str, InputReading]:
    raw = build_raw(facts, "SPY", now=now, **kw)
    return {i.name: i for i in read_inputs(names, raw, now=now, fresh=FRESH)}


def _one(facts: Facts, name: str, **kw: Any) -> InputReading:
    return _read(facts, name, **kw)[name]


# --- the builder ------------------------------------------------------------------------------


def test_good_facts_give_every_input_a_value_and_a_source() -> None:
    got = _read(_facts(), *FIVE, *TRACKED, short_strike=560.0)
    assert {n: i.status for n, i in got.items()} == dict.fromkeys(got, InputStatus.OK)
    assert got["vix_term_slope_pct"].value == pytest.approx(20.0)
    assert got["vix_term_slope_pct"].origin == "cboe"
    assert all(i.origin and not i.reason for i in got.values())


def test_the_average_leaves_out_today_until_the_close() -> None:
    bars = _bars(301, last=dt.date(2026, 12, 28))
    closes = bars["close"].copy()
    closes.iloc[-1] = 9999.0  # a half-day bar that must not count
    facts = _facts(closes={"SPY": {"alpaca": closes}})
    done = closes.iloc[-201:-1]
    before = _one(facts, "spy_vs_sma200_pct")
    assert before.value == pytest.approx((done.iloc[-1] / done.mean() - 1) * 100)
    after = _one(facts, "spy_vs_sma200_pct", now=session_close(NOW.date()))
    assert after.value is not None and after.value > 100


def test_only_the_live_reading_counts_the_price_as_todays_close() -> None:
    price = Reading(
        value=700.0, at=NOW - dt.timedelta(seconds=5), resolution=Resolution.QUOTE, source="feed"
    )
    closes = _bars()["close"]
    got = _one(_facts(spy_price=price), "spy_live_vs_sma200_pct")
    average = (closes.iloc[-199:].sum() + 700.0) / 200
    assert got.value == pytest.approx((700.0 / average - 1) * 100)
    assert (got.status, got.origin) == (InputStatus.OK, "feed+alpaca")


def test_both_vix3m_readings() -> None:
    live = Reading(
        value=17.0, at=NOW - dt.timedelta(seconds=9), resolution=Resolution.QUOTE, source="rh"
    )
    got = _read(_facts(vix_live=live), "vix_term_slope_pct", "vix_term_slope_live_pct")
    assert got["vix_term_slope_pct"].value == pytest.approx(20.0)
    assert got["vix_term_slope_live_pct"].value == pytest.approx((18 / 17 - 1) * 100)


@pytest.mark.parametrize(
    ("name", "change", "status", "reason"),
    [
        ("spy_vs_sma200_pct", {"closes": {}}, "missing", "0 closes, needs 200"),
        (
            "spy_vs_sma200_pct",
            {"closes": {"SPY": {"alpaca": _bars()["close"].drop(dt.date(2026, 11, 3))}}},
            "missing",
            "1 of the last 201 closes missing",
        ),
        (
            "spy_vs_sma200_pct",
            {"closes": {"SPY": {"alpaca": _bars()["close"].iloc[:-1]}}},
            "stale",
            "close of 2026-12-23, the last session is 2026-12-24",
        ),
        ("vix_term_slope_pct", {"vix": ()}, "missing", "no VIX close"),
        ("vix_term_slope_pct", {"vix3m": ()}, "missing", "no VIX3M close"),
        (
            "vix_term_slope_pct",
            {"vix3m": (close_reading(18.0, dt.date(2026, 12, 23), "cboe"),)},
            "stale",
            "close of 2026-12-23",
        ),
        (
            "vix_term_slope_pct",
            {"vix": (close_reading(15.0, dt.date(2026, 12, 29), "cboe"),)},
            "future",
            "after now",
        ),
        (
            "vix_term_slope_pct",
            {"vix": (close_reading(15.0, LAST, "cboe"), close_reading(16.0, LAST, "fred"))},
            "conflict",
            "2026-12-24: cboe 15, fred 16",
        ),
        ("iv_minus_rv_pts", {"iv30": {}}, "missing", "no 30-day implied volatility"),
        (
            "iv_minus_rv_pts",
            {
                "iv30": {
                    "SPY": (
                        close_reading(0.13, LAST, "alpaca"),
                        close_reading(0.17, LAST, "robinhood"),
                    )
                }
            },
            "conflict",
            "alpaca 0.13, robinhood 0.17",
        ),
        ("vix_term_slope_live_pct", {}, "missing", "no live VIX"),
        ("vix_term_slope_live_pct", {"failed": {"vix": "signed out"}}, "missing", "signed out"),
        ("iv_live_minus_rv_pts", {"failed": {"SPY": "no chain"}}, "missing", "no chain"),
        ("sessions_to_cpi", {"events": {}}, "missing", "no date ahead"),
        (
            "sessions_to_cpi",
            {"events": {"cpi": EventDates((dt.date(2026, 12, 10),), "bls.gov", NOW)}},
            "missing",
            "no date ahead",
        ),
        (
            "sessions_to_cpi",
            {
                "events": {
                    "cpi": EventDates(
                        (dt.date(2027, 1, 13),), "bls.gov", NOW - dt.timedelta(days=6)
                    )
                }
            },
            "stale",
            "calendar last read on 2026-12-22",
        ),
        (
            "sessions_to_cpi",
            {
                "events": {
                    "cpi": EventDates(
                        (dt.date(2027, 1, 13),), "bls.gov", NOW + dt.timedelta(hours=1)
                    )
                }
            },
            "future",
            "after now",
        ),
        ("adx14", {"spy_bars": {}}, "missing", "no SPY daily bars"),
        ("adx14", {"spy_bars": {"alpaca": _bars(100)}}, "missing", f"100 closes, needs {WARMUP}"),
        ("shelf_distance_usd", {}, "missing", "no short strike"),
    ],
)
def test_an_unusable_input_says_why(
    name: str, change: dict[str, Any], status: str, reason: str
) -> None:
    got = _one(_facts(**change), name)
    assert got.status == status
    assert reason in got.reason


def test_a_live_value_goes_stale() -> None:
    old = Reading(
        value=17.0, at=NOW - dt.timedelta(seconds=61), resolution=Resolution.QUOTE, source="rh"
    )
    got = _one(_facts(vix_live=old), "vix_term_slope_live_pct")
    assert (got.status, got.reason) == (InputStatus.STALE, "61s old, limit 60s")


def test_two_sources_of_closes_fill_gaps_and_expose_a_conflict() -> None:
    closes = _bars()["close"]
    short = closes.drop(dt.date(2026, 11, 3))
    filled = _one(_facts(closes={"SPY": {"alpaca": short, "robinhood": closes}}), FIVE[0])
    assert (filled.status, filled.origin) == (InputStatus.OK, "alpaca+robinhood")
    assert filled.value == _one(_facts(), FIVE[0]).value

    off = closes.copy()
    off[dt.date(2026, 12, 22)] *= 1.002
    got = _one(_facts(closes={"SPY": {"alpaca": closes, "robinhood": off}}), FIVE[0])
    assert got.status is InputStatus.CONFLICT
    assert got.reason.startswith("2026-12-22: alpaca")
    # The same gap inside the tolerance is no conflict, and the first source's value counts.
    wide = Limits(close_pct=0.5)
    facts = _facts(closes={"SPY": {"alpaca": closes, "robinhood": off}})
    same = _one(facts, FIVE[0], limits=wide)
    assert same.value == _one(_facts(), FIVE[0]).value


def test_a_future_reading_never_hides_the_known_one() -> None:
    vix = (close_reading(15.0, LAST, "cboe"), close_reading(30.0, dt.date(2026, 12, 29), "fred"))
    got = _one(_facts(vix=vix), "vix_term_slope_pct")
    assert (got.status, got.value) == (InputStatus.OK, pytest.approx(20.0))


# --- tracked indicators -----------------------------------------------------------------------


def _loop_adx(b: pd.DataFrame, n: int = 14) -> float:
    """Wilder's ADX step by step, as in his book."""
    h, lo, c = (b[k].tolist() for k in ("high", "low", "close"))
    tr, plus, minus = [], [], []
    for i in range(1, len(c)):
        tr.append(max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])))
        up, down = h[i] - h[i - 1], lo[i - 1] - lo[i]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
    st, sp, sm = sum(tr[:n]), sum(plus[:n]), sum(minus[:n])
    dx = []
    for i in range(n - 1, len(tr)):
        if i >= n:
            st, sp, sm = st - st / n + tr[i], sp - sp / n + plus[i], sm - sm / n + minus[i]
        p, m = 100 * sp / st, 100 * sm / st
        dx.append(100 * abs(p - m) / (p + m))
    out = sum(dx[:n]) / n
    for d in dx[n:]:
        out = (out * (n - 1) + d) / n
    return out


def test_indicators_match_their_definitions() -> None:
    b = _bars(WARMUP)
    assert adx(b) == pytest.approx(_loop_adx(b), rel=1e-9)
    typical = (b["high"] + b["low"] + b["close"]) / 3
    flow, step = typical * b["volume"], typical.diff()
    last = pd.DataFrame({"f": flow, "s": step}).iloc[-14:]
    up, down = last.f[last.s > 0].sum(), last.f[last.s < 0].sum()
    assert money_flow_index(b) == pytest.approx(100 - 100 / (1 + up / down))
    fast = slow = b["close"].iloc[0]
    for c in b["close"].iloc[1:]:
        fast, slow = fast + (c - fast) * 2 / 9, slow + (c - slow) * 2 / 22
    assert ema_gap(b) == pytest.approx(fast - slow)


def test_a_shelf_sits_where_the_volume_traded() -> None:
    b = _bars(WARMUP)
    b[["high", "low", "close"]] = [[605.0, 595.0, 600.0]] * len(b)
    b.loc[b.index[-40:], ["high", "low", "close"]] = [560.5, 559.5, 560.0]
    shelves = volume_shelves(b)
    assert shelves is not None
    assert min(abs(s - 560.0) for s in shelves) < 2.0
    facts = _facts(spy_bars={"alpaca": b})
    got = _read(facts, "shelf_distance_usd", "shelves_above_strike", short_strike=550.0)
    assert got["shelf_distance_usd"].value == pytest.approx(10.0, abs=2.5)
    assert got["shelves_above_strike"].value is not None


def test_a_longer_history_gives_the_same_indicator() -> None:
    long = _facts(spy_bars={"alpaca": _bars(300)})
    short = _facts(spy_bars={"alpaca": _bars(300).iloc[-WARMUP:]})
    for name in TRACKED:
        a, b = (_one(f, name, short_strike=560.0).value for f in (long, short))
        assert a == b


# --- the store --------------------------------------------------------------------------------


@pytest.fixture
def audit(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(tmp_path / "arc.db")
    migrate(conn)
    write_store_env(conn, "paper", NOW)
    yield conn
    conn.close()


@pytest.fixture
def engine(tmp_path: Path, audit: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    db = tmp_path / "engine-paper.db"
    init_engine_store("paper", now=NOW, db=db, audit_db=tmp_path / "arc.db")
    conn = open_engine_store("paper", db=db, audit_db=tmp_path / "arc.db")
    yield conn
    conn.close()


def _row(name: str, value: float, day: dt.date, source: str = "alpaca", **kw: Any) -> DailyInput:
    base: dict[str, Any] = {"symbol": "SPY", "data_at": session_close(day), "fetched_at": NOW}
    return DailyInput(name=name, value=value, source=source, **(base | kw))


def _store_rows(facts: Facts, now: dt.datetime) -> list[DailyInput]:
    """What the daily writer would have stored for *facts*."""
    out = [
        _row("close", float(v), d, source, symbol=symbol, fetched_at=now)
        for symbol, by_source in facts.closes.items()
        for source, closes in by_source.items()
        for d, v in closes.items()
    ]
    for symbol, readings in (("VIX", facts.vix), ("VIX3M", facts.vix3m)):
        out += [
            _row("close", r.value, r.at.date(), r.source, symbol=symbol, fetched_at=now)
            for r in readings
        ]
    out += [
        _row("iv30", r.value, r.at.date(), r.source, symbol=symbol, fetched_at=now)
        for symbol, readings in facts.iv30.items()
        for r in readings
    ]
    out += [
        DailyInput(
            name=f"next_{kind}",
            value_date=min(d for d in e.days if d >= now.date()),
            source=e.source,
            data_at=now,
            fetched_at=now,
        )
        for kind, e in facts.events.items()
    ]
    return out


def test_replay_the_backtest_and_the_engine_agree(
    tmp_path: Path, engine: sqlite3.Connection
) -> None:
    """The same raw inputs, once through the study and once through the engine's store.

    Tolerance: 1e-6 of the input's unit (percent, vol points or sessions).
    """
    data = IndexData(_indexes(_write(tmp_path / "d", final=50.0)))
    spec = _spec(entry_rules=_rules(all_five={"all": [f"{n} > -999" for n in FIVE]}))
    study = decide_entries(data, spec, [DAY]).iloc[0]

    now = session_close(DAY)
    before = data.index_closes("SPY")
    own = data.closes("SPY")
    spy = pd.concat([before[pd.Index(before.index) < min(own.index)], own])
    iv = atm_iv_30d(_EntryDay(data, "SPY", DAY, spec))
    assert iv is not None
    known = load_event_days()
    raw_inputs = Facts(
        closes={"SPY": {"alpaca": spy[pd.Index(spy.index) <= DAY]}},
        vix=(close_reading(20.0, DAY, "cboe"),),
        vix3m=(close_reading(22.0, DAY, "cboe"),),
        iv30={"SPY": (close_reading(iv, DAY, "alpaca"),)},
        events={k: EventDates(known.known(k, DAY), "official", now) for k in ("fomc", "cpi")},
    )
    DailyInputRepo(engine).add_new(_store_rows(raw_inputs, now))
    live = _read(facts_from_store(engine, now), *FIVE, now=now)
    assert study["outcome"] == "fire"
    for name in FIVE:
        assert live[name].status is InputStatus.OK, live[name]
        assert live[name].value == pytest.approx(study[name], abs=1e-6), name


def test_a_check_reads_only_what_was_known_then(engine: sqlite3.Connection) -> None:
    repo = DailyInputRepo(engine)
    vix = {"symbol": "VIX", "source": "cboe"}
    assert repo.add_new([_row("close", 15.0, LAST, **vix)]) == 1
    later = NOW + dt.timedelta(hours=6)
    assert repo.add_new([_row("close", 15.0, LAST, fetched_at=later, **vix)]) == 0  # unchanged
    assert repo.add_new([_row("close", 15.4, LAST, fetched_at=later, **vix)]) == 1  # corrected
    assert [r.value for r in facts_from_store(engine, NOW).vix] == [15.0]
    assert [r.value for r in facts_from_store(engine, later).vix] == [15.4]


def test_a_recorded_iv_counts_after_its_session(engine: sqlite3.Connection) -> None:
    today = NOW.date()
    at = dt.datetime(2026, 12, 28, 15, 50, tzinfo=ET)
    rows = [
        _row("iv30", 0.12, LAST),
        _row("iv30", 0.14, today, data_at=at, fetched_at=at),
    ]
    DailyInputRepo(engine).add_new(rows)
    five_to = dt.datetime(2026, 12, 28, 15, 55, tzinfo=ET)
    assert [r.value for r in facts_from_store(engine, five_to).iv30["SPY"]] == [0.12]
    closed = facts_from_store(engine, session_close(today))
    assert [r.value for r in closed.iv30["SPY"]] == [0.14]


def test_one_failing_source_costs_only_its_own_values(engine: sqlite3.Connection) -> None:
    def down() -> list[DailyInput]:
        msg = "503"
        raise ConnectionError(msg)

    closes = _bars()["close"]
    bars = [_row("close", float(v), d) for d, v in closes.items()]
    got = update(engine, {"vix": down, "bars": lambda: bars}, now=NOW)
    assert got.failed == {"vix": "ConnectionError: 503"}
    assert got.added == {"bars": 300, "averages": 2}
    repo = DailyInputRepo(engine)
    average = repo.latest("sma200", symbol="SPY", as_of=NOW)
    assert average is not None
    assert average.value == pytest.approx(closes.iloc[-200:].mean())
    assert average.source == "arc from alpaca closes"
    assert update(engine, {"bars": lambda: bars}, now=NOW).added == {"bars": 0, "averages": 0}


# --- sources ----------------------------------------------------------------------------------


class _Bars:
    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame

    def history_bars(
        self, _symbol: str, start: dt.date, end: dt.date, _tf: str = "1Day", *, feed: str | None
    ) -> list[HistoryBar]:
        assert feed in ("sip", None)
        return [
            HistoryBar(
                timestamp=dt.datetime.combine(d, dt.time(0), tzinfo=ET),
                open=r.close, high=r.high, low=r.low, close=r.close, volume=r.volume,
            )
            for d, r in zip(self.frame.index, self.frame.itertuples(), strict=True)
            if start <= d <= end + dt.timedelta(days=1)  # a source may return more than asked
        ]  # fmt: skip


def test_bars_exclude_a_session_that_is_not_settled() -> None:
    today = NOW.date()
    market = _Bars(_bars(40, last=today))
    for minutes, last in ((-15, LAST), (10, LAST), (31, today)):
        now = session_close(today) + dt.timedelta(minutes=minutes)
        rows = bar_rows(market, "alpaca", now, back=dt.timedelta(days=30), feed="sip")
        assert max(r.data_at for r in rows) == session_close(last)
    assert {r.name for r in rows if r.symbol == "SPY"} == {"high", "low", "close", "volume"}
    assert {r.name for r in rows if r.symbol == "IWM"} == {"close"}


def test_one_exchanges_volume_is_refused() -> None:
    frame = _bars(40)
    frame.loc[frame.index[-1], "volume"] *= 0.03
    with pytest.raises(ValueError, match="not the full market"):
        bar_rows(_Bars(frame), "alpaca", NOW, back=dt.timedelta(days=30), feed="sip")


def _cboe(rows: dict[str, float]) -> bytes:
    lines = [f"{d},{v},{v},{v},{v}" for d, v in rows.items()]
    return "\n".join(["DATE,OPEN,HIGH,LOW,CLOSE", *lines]).encode()


@pytest.mark.parametrize(("cboe_has", "source"), [("12/24/2026", "cboe"), ("12/23/2026", "fred")])
def test_fred_answers_for_a_close_cboe_lacks(cboe_has: str, source: str) -> None:
    def get(url: str, _ua: str) -> bytes:
        if "cboe" in url:
            return _cboe({cboe_has: 15.0, "12/28/2026": 16.0})
        series = "VIXCLS" if "VIXCLS" in url else "VXVCLS"
        return f"observation_date,{series}\n2026-12-24,15.0\n".encode()

    rows = vol_rows(NOW, get=get, contact_ua="arc test")
    newest = max(r.data_at for r in rows)
    assert newest == session_close(LAST)  # today's row is not a close yet
    got = {(r.symbol, r.source) for r in rows if r.data_at == newest}
    assert got == {("VIX", source), ("VIX3M", source)}


def test_iv_rows_carry_robinhoods_value_beside_ours(audit: sqlite3.Connection) -> None:
    audit.execute(
        "INSERT INTO iv_daily (ticker, day, iv30, method, source, detail, created_at) "
        "VALUES ('SPY', '2026-12-24', 0.118, 'chain_cm30', 'alpaca_cm30', "
        "'{\"ref_iv30\": 0.119}', '2026-12-24T20:50:14.000000Z')"
    )
    rows = iv_rows(audit, NOW)
    assert {(r.source, r.value) for r in rows} == {("alpaca", 0.118), ("robinhood", 0.119)}
    assert {r.data_at for r in rows} == {session_close(LAST)}  # recorded after the early close


def test_calendar_dividend_and_rate_rows() -> None:
    def no_net(url: str, _ua: str) -> bytes:
        if "DTB3" in url:
            return b"observation_date,DTB3\n2026-12-23,4.30\n2026-12-24,.\n"
        msg = "offline"
        raise requests.ConnectionError(msg)

    # With the official pages down, the dates kept in the repo answer.
    now = NOW
    names = {r.name: r for r in calendar_rows(now, get=no_net, contact_ua="arc test")}
    assert set(names) == {"next_fomc", "next_cpi"}
    assert all(r.value_date and r.value_date >= now.date() for r in names.values())

    bill = tbill_rows(NOW, get=no_net, contact_ua="arc test")
    assert [r.value for r in bill] == [pytest.approx(investment_yield(4.30))]

    paid = {"2026-12-18": 1.99, "2027-03-19": None}

    def fetch(_t: list[str], start: dt.date, days: int) -> dict[str, Any]:
        for ex, amount in paid.items():
            if start <= dt.date.fromisoformat(ex) <= start + dt.timedelta(days=days):
                return {"SPY": SimpleNamespace(ex_date=ex, amount=amount)}
        return {}

    got = [(r.name, r.value or r.value_date) for r in dividend_rows(NOW, fetch=fetch)]
    assert got == [("dividend_usd", 1.99), ("next_ex_dividend", dt.date(2027, 3, 19))]
    paid.clear()
    with pytest.raises(LookupError, match="no SPY dividend"):
        dividend_rows(NOW, fetch=fetch)


# --- live reads -------------------------------------------------------------------------------


class _Indexes:
    def __init__(self, row: dict[str, Any] | None, tools: list[dict[str, Any]]) -> None:
        self.row, self.tools, self.listed = row, tools, 0

    def list_tools(self) -> list[dict[str, Any]]:
        self.listed += 1
        return self.tools

    def call_data(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        data_reads.prepare_data_read(name, arguments or {})  # raises outside the allow-list
        return {"data": {"quotes": [self.row] if self.row else []}}


VIX_ROW = {
    "symbol": "VIX",
    "value": "15.43",
    "venue_timestamp": "2026-12-28T15:44:46.123456789-05:00",
}


def test_vix_is_dated_by_the_exchange() -> None:
    caller = _Indexes(VIX_ROW, fixture_tools())
    indexes = RobinhoodIndexes(lambda: caller)
    got = indexes.quote("VIX")
    assert (got.value, got.source) == (15.43, "robinhood")
    # Nanoseconds are cut and the UTC offset is kept.
    assert got.at == dt.datetime(2026, 12, 28, 15, 44, 46, 123456, tzinfo=ET)
    indexes.quote("VIX")
    assert caller.listed == 1  # the schema is checked once per client


@pytest.mark.parametrize(
    "row",
    [
        None,
        {**VIX_ROW, "value": None},
        {**VIX_ROW, "value": "0"},
        {**VIX_ROW, "venue_timestamp": None},
    ],
)
def test_an_unusable_index_quote_is_refused(row: dict[str, Any] | None) -> None:
    with pytest.raises(LookupError):
        RobinhoodIndexes(lambda: _Indexes(row, fixture_tools())).quote("VIX")


def test_a_changed_index_tool_stops_the_read() -> None:
    tools = [t for t in fixture_tools() if t["name"] != "get_index_quotes"]
    with pytest.raises(data_reads.DataToolDriftError):
        RobinhoodIndexes(lambda: _Indexes(VIX_ROW, tools)).quote("VIX")


class _Chain:
    def __init__(self, quoted_at: dt.datetime | None, iv: float = 0.13) -> None:
        self.at, self.iv = quoted_at, iv

    def underlying_quote(self, symbol: str) -> UnderlyingQuote:
        return UnderlyingQuote(symbol=symbol, bid=599.99, ask=600.01, mid=600.0, timestamp=NOW)

    def option_chain(self, u: str, start: dt.date, end: dt.date) -> list[OptionContract]:
        return [
            OptionContract(
                symbol=f"{u}{e:%y%m%d}{k[0].upper()}{int(s * 1000):08d}", underlying=u,
                expiration=e, strike=s, option_type=k, bid=9.9, ask=10.1, mid=10.0,
                implied_volatility=self.iv, quote_timestamp=self.at,
            )
            for days in (25, 32)
            if start <= (e := NOW.date() + dt.timedelta(days=days)) <= end
            for s in (595.0, 600.0, 605.0)
            for k in ("call", "put")
        ]  # fmt: skip


def test_live_iv_falls_back_to_the_next_source() -> None:
    def ask(**markets: Any) -> Reading:
        return live_iv30(markets, "SPY", clock=lambda: NOW, max_spread_pct=0.01)

    fresh = NOW - dt.timedelta(seconds=20)
    got = ask(alpaca=_Chain(fresh), robinhood=_Chain(fresh, 0.2))
    assert (got.value, got.at, got.source) == (pytest.approx(0.13), fresh, "alpaca")
    old = _Chain(NOW - dt.timedelta(minutes=16))
    assert ask(alpaca=old, robinhood=_Chain(fresh, 0.2)).source == "robinhood"
    with pytest.raises(LookupError, match=r"alpaca: quotes from .*robinhood: a quote without"):
        ask(alpaca=old, robinhood=_Chain(None))


def test_robinhoods_chain_is_cut_to_the_two_expiries_around_30_days() -> None:
    today = NOW.date()
    listed = [today + dt.timedelta(days=d) for d in (2, 18, 25, 32, 60)]
    asked: list[dt.date] = []

    def chain(_u: str, start: dt.date, end: dt.date) -> list[OptionContract]:
        assert start == end
        asked.append(start)
        return []

    market: Any = SimpleNamespace(
        now=lambda: NOW, expirations=lambda _u: listed, option_chain=chain,
        underlying_quote=None, history_bars=None,
    )  # fmt: skip
    NearExpiries(market).option_chain("SPY", today, today + dt.timedelta(days=75))
    assert asked == listed[2:4]


def test_a_failed_live_read_is_unknown_with_its_reason() -> None:
    def down() -> Reading:
        msg = "Robinhood is signed out"
        raise LookupError(msg)

    quote = UnderlyingQuote(symbol="SPY", bid=700.0, ask=700.02, mid=700.01, timestamp=NOW)
    facts = with_live(
        _facts(),
        price=lambda: price_from_quote(quote, "feed", max_spread_pct=0.001),
        vix=down,
    )
    names = ("spy_live_vs_sma200_pct", "vix_term_slope_live_pct", "vix_term_slope_pct")
    got = _read(facts, *names)
    assert [got[n].status for n in names] == ["ok", "missing", "ok"]
    assert got[names[1]].reason == "Robinhood is signed out"
    wide = quote.model_copy(update={"bid": 690.0})
    with pytest.raises(LookupError, match="no tight quote"):
        price_from_quote(wide, "feed", max_spread_pct=0.001)


def test_the_list_shows_value_source_age_and_reason() -> None:
    lines = input_lines(build_raw(_facts(vix3m=()), "SPY", now=NOW), now=NOW, fresh=FRESH)
    market = [n for n, s in INPUTS.items() if s.scope is not Scope.STRUCTURE]
    assert [x.split()[0] for x in lines[1:]] == market
    text = "\n".join(lines)
    assert "UNKNOWN, missing: no VIX3M close" in text
    assert "[alpaca] close 2026-12-24" in text


def test_no_facts_at_all_is_all_unknown() -> None:
    raw = build_raw(Facts(), "SPY", now=NOW)
    assert isinstance(raw, RawInputs)
    names = [n for n, s in INPUTS.items() if s.reads]
    got = read_inputs(names, raw, now=NOW, fresh=FRESH)
    assert {i.status for i in got} == {InputStatus.MISSING}
    assert all(i.reason for i in got)
    assert previous_session(NOW.date()) == LAST


def test_the_cli_lists_the_inputs_and_refuses_without_a_database(
    tmp_path: Path, engine: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    DailyInputRepo(engine).add_new(_store_rows(_facts(), NOW))
    args = ["engine", "inputs", "--audit-db", str(tmp_path / "arc.db"), "--db"]
    assert main([*args, str(tmp_path / "engine-paper.db")]) == 0
    assert "spy_vs_sma200_pct" in capsys.readouterr().out
    assert main([*args, str(tmp_path / "none.db")]) == 1
    assert "REFUSED" in capsys.readouterr().out
