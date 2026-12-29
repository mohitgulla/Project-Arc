"""Trigger watcher (E31.2, D146): a local websocket server plays Alpaca, a fake clock the day."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import plistlib
import queue
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

from arc.cli import main
from arc.data.base import HistoryBar, OptionContract, OptionGreeks
from arc.monitoring.alerts import RecordingOpsNotifier
from arc.monitoring.checks import watcher_liveness
from arc.monitoring.config import MonitoringSettings, WatcherCheck
from arc.monitoring.store import AlertRepo, HeartbeatRepo
from arc.rules.evaluate import HeldBy, Outcome
from arc.rules.inputs import RawInputs, StructureState
from arc.rules.models import RuleBook, load_rules
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET, session_close, session_open, sessions_between
from arc.watcher import cli as watcher_cli
from arc.watcher.config import WatcherConfig, load_watcher
from arc.watcher.feed import BarFeed
from arc.watcher.inputs import LiveInputs, WatchedStructure, structure_state
from arc.watcher.service import COMPONENT, Watcher, session_window
from arc.watcher.store import RuleEventRepo

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from arc.models import Structure

REPO = Path(__file__).resolve().parent.parent
DAY = dt.date(2023, 6, 7)
OPEN = session_open(DAY)
CLOSE = session_close(DAY)
MIN = dt.timedelta(minutes=1)
SEC = dt.timedelta(seconds=1)
KEY, SECRET = "test-key", "test-secret"


class FakeAlpaca:
    """Speaks the documented handshake, then sends whatever the test pushes."""

    def __init__(self) -> None:
        self.out: queue.Queue[Any] = queue.Queue()
        self.subscriptions: list[dict[str, Any]] = []
        self.refuse: dict[str, Any] | None = None
        self.server = serve(self._handle, "127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{self.server.socket.getsockname()[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _handle(self, ws: Any) -> None:
        try:
            ws.send(json.dumps([{"T": "success", "msg": "connected"}]))
            auth = json.loads(ws.recv())
            if self.refuse is not None:
                ws.send(json.dumps([self.refuse]))
                return
            assert auth == {"action": "auth", "key": KEY, "secret": SECRET}
            ws.send(json.dumps([{"T": "success", "msg": "authenticated"}]))
            sub = json.loads(ws.recv())
            self.subscriptions.append(sub)
            ws.send(json.dumps([{"T": "subscription", "bars": sub["bars"]}]))
            mine = len(self.subscriptions)
            while mine == len(self.subscriptions):  # a newer connection takes over the queue
                try:
                    item = self.out.get(timeout=0.02)
                except queue.Empty:
                    continue
                if mine != len(self.subscriptions):
                    self.out.put(item)
                    return
                if item is None:  # drop this connection
                    return
                ws.send(item if isinstance(item, str) else json.dumps(item))
        except ConnectionClosed:
            return

    def bar(self, end: dt.datetime, *symbols: str) -> None:
        start = (end - MIN).astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.out.put(
            [
                {"T": "b", "S": s, "o": 1, "h": 1, "l": 1, "c": 430.5, "v": 10, "t": start}
                for s in symbols or ("SPY",)
            ]
        )

    def stop(self) -> None:
        self.out.put(None)
        self.server.shutdown()
        self.thread.join(5)


@pytest.fixture
def server() -> Iterator[FakeAlpaca]:
    s = FakeAlpaca()
    yield s
    s.stop()


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now


class FakeInputs:
    """No store reads; open structures are whatever the test sets."""

    def __init__(self) -> None:
        self.open: list[WatchedStructure] = []
        self.refreshes = 0

    def refresh(self, now: dt.datetime) -> None:
        self.refreshes += 1

    def raw(self, ticker: str, structure: StructureState | None = None) -> RawInputs:
        return RawInputs(structure=structure)

    def structures(self) -> list[WatchedStructure]:
        return self.open


def _rule(when: Any, side: str = "entry", **kw: Any) -> dict[str, Any]:
    return {"side": side, "description": "test", "when": when, **kw}


def _book(**rules: Any) -> RuleBook:
    return RuleBook.model_validate(
        {
            "freshness": {"daily_close_sessions": 0, "minute_1": "3m", "quote": "1m"},
            "rules": rules,
        }
    )


def _cfg(server_url: str = "ws://127.0.0.1:1", **kw: Any) -> WatcherConfig:
    base: dict[str, Any] = {
        "symbols": ["SPY"],
        "feed_url": server_url,
        "start_before_open": "10m",
        "silence_after": "150s",
        "reconnect_min": dt.timedelta(milliseconds=10),
        "reconnect_max": dt.timedelta(milliseconds=40),
        "legs_every": "30s",
        "inputs_every": "5m",
        "heartbeat_every": "60s",
        "poll": dt.timedelta(milliseconds=20),
    }
    return WatcherConfig.model_validate({**base, **kw})


def _conn(path: Path | str = ":memory:") -> sqlite3.Connection:
    c = connect(path)
    migrate(c)
    return c


class Rig:
    def __init__(
        self, url: str, book: RuleBook, *, at: dt.datetime, conn: Any = None, **cfg: Any
    ) -> None:
        self.conn = conn if conn is not None else _conn()
        self.cfg = _cfg(url, **cfg)
        self.clock = Clock(at)
        self.ops = RecordingOpsNotifier()
        self.inputs = FakeInputs()
        self.feed = BarFeed(
            url,
            key=KEY,
            secret=SECRET,
            symbols=self.cfg.symbols,
            clock=self.clock,
            backoff_min=self.cfg.reconnect_min,
            backoff_max=self.cfg.reconnect_max,
        )
        self.w = Watcher(
            self.conn,
            self.cfg,
            book,
            feed=self.feed,
            inputs=self.inputs,  # type: ignore[arg-type]
            notifier=self.ops,
            clock=self.clock,
            run_id=f"watch-{id(self)}",
        )

    def until(self, done: Callable[[], bool], timeout: float = 10) -> None:
        deadline = time.monotonic() + timeout
        while not done():
            assert time.monotonic() < deadline, "the watcher never got there"
            self.w.step()

    def bar(self, server: FakeAlpaca, end: dt.datetime, *symbols: str) -> None:
        """Deliver bars two seconds after they end and wait until they are counted."""
        self.clock.now = max(self.clock.now, end + 2 * SEC)
        want = self.seen() + max(1, len(symbols))
        server.bar(end, *symbols)
        self.until(lambda: self.seen() >= want)

    def seen(self) -> int:
        return sum(sum(s.counts.values()) for s in self.w.stats.values())

    def events(self) -> list[tuple[str, str, bool]]:
        rows = RuleEventRepo(self.conn).of_session(DAY)
        return [(e.rule, e.outcome.value, e.triggered) for e in rows]


ALWAYS = _book(go=_rule("minutes_since_open >= 0"))
ONCE = _book(go=_rule("minutes_since_open >= 0", max_fires_per_session=1))


# -- feed: disconnect, silence, bad bars -----------------------------------------


def test_disconnect_reconnects_and_resubscribes(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN)
    rig.bar(server, OPEN + MIN)
    server.out.put(None)
    rig.until(lambda: rig.feed.connects == 2)
    assert server.subscriptions == [{"action": "subscribe", "bars": ["SPY"]}] * 2
    rig.bar(server, OPEN + 2 * MIN)
    assert rig.w.stats["SPY"].counts["bars"] == 2
    assert rig.events() == [("go", "fire", True)]  # still true, so no second trigger


def test_silence_reads_unknown_alerts_once_and_reconnects(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN)
    rig.bar(server, OPEN + MIN)
    rig.clock.now = OPEN + 5 * MIN  # connected, nothing for four minutes
    rig.until(lambda: rig.feed.connects == 2)
    rig.w.step()
    last = RuleEventRepo(rig.conn).latest("go", "SPY", DAY)
    assert last is not None
    assert (last.outcome, last.wake, last.unusable) == (
        Outcome.UNKNOWN,
        "silence",
        (("bars", "stale"),),
    )
    assert last.data_at == OPEN + MIN
    assert len(rig.ops.posts) == 1
    assert "no 1-minute bar for SPY" in rig.ops.posts[0]

    rig.bar(server, OPEN + 6 * MIN)
    rig.w.step()
    assert len(rig.ops.posts) == 2
    assert "arriving again" in rig.ops.posts[1]
    # Unknown in between is not "turned false": no second trigger.
    assert rig.events() == [("go", "fire", True), ("go", "unknown", False), ("go", "fire", False)]


def test_one_silent_symbol_does_not_hide_behind_another(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN, symbols=["SPY", "IWM"])
    for i in range(1, 6):
        rig.bar(server, OPEN + i * MIN, "SPY")
    rig.w.step()
    assert rig.w.stale_symbols(rig.clock()) == ["IWM"]
    assert "for IWM in" in rig.ops.posts[0]
    assert rig.feed.connects == 1  # bars still flow, so the connection is kept


def test_duplicate_late_and_future_bars_are_counted_not_evaluated(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN)
    rig.bar(server, OPEN + 3 * MIN)
    n = rig.w.evaluations
    rig.bar(server, OPEN + 3 * MIN)
    rig.bar(server, OPEN + 2 * MIN)
    server.bar(OPEN + 60 * MIN)
    rig.until(lambda: rig.seen() == 4)
    assert rig.w.stats["SPY"].counts == {"bars": 1, "duplicate": 1, "late": 1, "ahead": 1}
    assert rig.w.stats["SPY"].last_end == OPEN + 3 * MIN
    assert rig.w.evaluations == n


def test_backlog_of_old_bars_is_not_evaluated(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN + 30 * MIN)
    rig.bar(server, OPEN + 10 * MIN)
    assert rig.w.evaluations == 0


@pytest.mark.parametrize(
    "junk", ["not json", '{"T": "b"}', '[{"T": "b", "S": "SPY"}]', '[{"T": "error", "code": 407}]']
)
def test_junk_drops_the_connection_and_recovers(server: FakeAlpaca, junk: str) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN)
    rig.bar(server, OPEN + MIN)
    server.out.put(junk)
    rig.until(lambda: rig.feed.connects == 2)
    assert rig.feed.last_error


def test_refused_connection_backs_off_and_never_logs_keys(
    server: FakeAlpaca, capsys: pytest.CaptureFixture[str]
) -> None:
    server.refuse = {"T": "error", "code": 406, "msg": "connection limit exceeded"}
    rig = Rig(server.url, ALWAYS, at=OPEN)
    rig.until(lambda: rig.feed.last_error is not None)
    assert rig.feed.last_error == "FeedError: server error 406: connection limit exceeded"
    assert not rig.feed.connected
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    server.refuse = None
    rig.until(lambda: rig.feed.connected)


def test_backoff_doubles_to_its_cap_and_resets_on_a_bar(
    server: FakeAlpaca, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr("arc.watcher.feed.time.monotonic", lambda: now[0])
    feed = BarFeed(
        server.url,
        key=KEY,
        secret=SECRET,
        symbols=["SPY"],
        clock=Clock(OPEN),
        backoff_min=SEC,
        backoff_max=5 * SEC,
    )
    waits = []
    for _ in range(5):
        feed.drop("test")
        waits.append(feed._retry_at - now[0])
    assert waits == [1, 2, 4, 5, 5]
    feed._bars([{"T": "b", "S": "SPY", "t": "2023-06-07T13:30:00Z", "c": 1.0}])
    feed.drop("test")
    assert feed._retry_at - now[0] == 1


# -- triggers and restarts -------------------------------------------------------


@pytest.mark.parametrize("book", [ALWAYS, ONCE], ids=["edge", "max_per_session"])
def test_restart_mid_session_does_not_fire_twice(
    server: FakeAlpaca, tmp_path: Path, book: RuleBook
) -> None:
    db = tmp_path / "arc.db"
    first = Rig(server.url, book, at=OPEN, conn=_conn(db))
    first.bar(server, OPEN + MIN)
    assert first.events() == [("go", "fire", True)]
    first.feed.close()
    first.conn.close()

    second = Rig(server.url, book, at=OPEN + 2 * MIN, conn=_conn(db))
    second.until(lambda: second.feed.connected)  # else the old handler eats the bar
    second.bar(server, OPEN + 3 * MIN)
    second.bar(server, OPEN + 4 * MIN)
    assert second.w.evaluations == 2
    assert sum(t for _, _, t in second.events()) == 1


def test_only_state_changes_are_written(server: FakeAlpaca) -> None:
    book = _book(late=_rule("minutes_since_open >= 3", cooldown="2m"))
    rig = Rig(server.url, book, at=OPEN)
    for i in range(1, 7):
        rig.bar(server, OPEN + i * MIN)
    rows = RuleEventRepo(rig.conn).of_session(DAY)
    # false (min 1-2), fires at 3, held at 4, fires at 5, held at 6
    assert [(e.outcome.value, e.held_by, e.triggered) for e in rows] == [
        ("no_fire", None, False),
        ("fire", None, True),
        ("no_fire", HeldBy.COOLDOWN, False),
        ("fire", None, True),
        ("no_fire", HeldBy.COOLDOWN, False),
    ]
    fired = rows[1]
    assert (fired.data_at, fired.received_at) == (OPEN + 3 * MIN, OPEN + 3 * MIN + 2 * SEC)
    assert fired.decision is not None
    assert [i.name for i in fired.decision.inputs] == ["minutes_since_open"]


def test_a_rule_without_limits_fires_again_after_turning_false(server: FakeAlpaca) -> None:
    book = _book(w=_rule({"any": ["minutes_since_open <= 1.5", "minutes_since_open >= 3"]}))
    rig = Rig(server.url, book, at=OPEN)
    for i in range(1, 5):
        rig.bar(server, OPEN + i * MIN)
    assert rig.events() == [("w", "fire", True), ("w", "no_fire", False), ("w", "fire", True)]


def test_nothing_is_evaluated_before_the_open(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN - 5 * MIN)
    rig.bar(server, OPEN - 4 * MIN)
    rig.w.step()
    assert (rig.w.evaluations, rig.events(), rig.ops.posts) == (0, [], [])


def test_missing_entry_input_alerts_once_per_input(server: FakeAlpaca) -> None:
    book = _book(a=_rule("spy_vs_sma200_pct > 0"), b=_rule("spy_vs_sma200_pct < 0"))
    rig = Rig(server.url, book, at=OPEN)
    rig.bar(server, OPEN + MIN)
    rig.bar(server, OPEN + 2 * MIN)
    assert len(rig.ops.posts) == 1
    assert "`spy_vs_sma200_pct` (market) is missing" in rig.ops.posts[0]


def test_probes_log_but_never_alert(server: FakeAlpaca) -> None:
    probes = {"p": _rule("spy_vs_sma200_pct > 0"), "x": _rule("dte <= 21", "exit")}
    rig = Rig(server.url, _book(), at=OPEN, probes=probes)
    rig.bar(server, OPEN + MIN)
    rows = RuleEventRepo(rig.conn).of_session(DAY)
    assert [(e.rule, e.probe, e.outcome.value) for e in rows] == [("p", True, "unknown")]
    assert rig.ops.posts == []


def test_exit_rules_follow_structures_and_orphan_alerts_close(server: FakeAlpaca) -> None:
    book = _book(half=_rule("structure_pnl_pct_credit >= 50", "exit", max_fires_per_session=1))
    rig = Rig(server.url, book, at=OPEN + MIN)
    s = _spread()
    good = structure_state(s, -1.0, _quotes(0.50, 0.10, at=OPEN + MIN))
    blind = structure_state(s, -1.0, {})
    rig.inputs.open = [
        WatchedStructure("s-good", "SPY", good, OPEN + MIN),
        WatchedStructure("s-blind", "SPY", blind, None),
    ]
    rig.w.poll_legs()
    rows = {e.subject: e for e in RuleEventRepo(rig.conn).of_session(DAY)}
    assert (rows["s-good"].triggered, rows["s-good"].wake) == (True, "legs")
    assert rows["s-blind"].outcome is Outcome.UNKNOWN
    assert [a.key for a in AlertRepo(rig.conn).open_alerts()] == ["exit_rule_input:half:s-blind"]

    rig.inputs.open = []
    rig.w.poll_legs()
    assert AlertRepo(rig.conn).open_alerts() == []


def test_run_stops_at_the_close_and_writes_no_orders(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=CLOSE - 2 * MIN)
    server.bar(CLOSE - 2 * MIN)
    real = rig.w.step

    def step() -> None:
        real()
        rig.clock.now += 5 * SEC

    rig.w.step = step  # type: ignore[method-assign]
    rig.w.run()
    beat = HeartbeatRepo(rig.conn).latest(COMPONENT)
    assert beat is not None
    assert (beat.detail["stopped"], beat.status) == ("session closed", "ok")
    assert not rig.feed.connected
    for table in ("proposals", "approvals", "orders", "executions"):
        known = rig.conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone()
        if known:
            assert rig.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_crash_is_recorded_and_raised(server: FakeAlpaca) -> None:
    rig = Rig(server.url, ALWAYS, at=OPEN)

    def boom(now: dt.datetime) -> None:
        raise sqlite3.OperationalError("database is locked")

    rig.inputs.refresh = boom  # type: ignore[method-assign]
    with pytest.raises(sqlite3.OperationalError):
        rig.w.run()
    beat = HeartbeatRepo(rig.conn).latest(COMPONENT)
    assert beat is not None
    assert (beat.status, beat.detail["stopped"]) == ("failed", "error")


# -- inputs ----------------------------------------------------------------------

SHORT, LONG = "SPY230721P00400000", "SPY230721P00395000"


def _spread() -> Structure:
    from arc.structures import credit_vertical

    return credit_vertical(
        "put",
        "SPY",
        dt.date(2023, 7, 21),
        short_strike=400,
        long_strike=395,
        short_premium=2.0,
        long_premium=1.0,
        as_of=DAY,
    )


def _quote(occ: str, mid: float, delta: float | None, at: dt.datetime) -> OptionContract:
    return OptionContract(
        symbol=occ,
        underlying="SPY",
        expiration=dt.date(2023, 7, 21),
        strike=400.0 if occ == SHORT else 395.0,
        option_type="put",
        bid=mid - 0.01,
        ask=mid + 0.01,
        mid=mid,
        greeks=None if delta is None else OptionGreeks(delta=delta),
        quote_timestamp=at,
    )


def _quotes(short: float, long: float, *, at: dt.datetime) -> dict[str, OptionContract]:
    return {SHORT: _quote(SHORT, short, -0.2, at), LONG: _quote(LONG, long, -0.1, at - 5 * SEC)}


def test_structure_state_marks_a_credit_spread() -> None:
    at = OPEN + MIN
    s = structure_state(_spread(), -1.0, _quotes(0.50, 0.10, at=at))
    assert s.entry_credit == 1.0
    assert s.pnl is not None
    assert s.pnl.value == pytest.approx(0.60)  # sold at 1.00, costs 0.40 to close
    assert s.pnl.at == at - 5 * SEC  # the older leg decides the age
    assert s.short_strike_delta is not None
    assert s.short_strike_delta.value == -0.2
    assert s.expiration == dt.date(2023, 7, 21)


@pytest.mark.parametrize("broken", ["absent", "crossed", "no_bid"])
def test_structure_state_has_no_pnl_without_every_leg(broken: str) -> None:
    q = _quotes(0.50, 0.10, at=OPEN)
    if broken == "absent":
        del q[LONG]
    else:
        update = {"bid": 0.2, "ask": 0.1} if broken == "crossed" else {"bid": None}
        q[LONG] = q[LONG].model_copy(update=update)
    assert structure_state(_spread(), -1.0, q).pnl is None


class FakeMarket:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail = False

    def history_bars(
        self, symbol: str, start: dt.date, end: dt.date, timeframe: str = "1Day", *, feed: str
    ) -> list[HistoryBar]:
        self.calls.append(symbol)
        if self.fail:
            raise RuntimeError("503")
        return [
            HistoryBar(
                timestamp=dt.datetime.combine(d, dt.time(), tzinfo=ET),
                open=1,
                high=1,
                low=1,
                close=400.0 + i,
                volume=1,
            )
            for i, d in enumerate(sessions_between(start, end))
        ]

    def option_quotes(self, occ_symbols: Any) -> dict[str, OptionContract]:
        raise RuntimeError("503")


def test_live_inputs_read_closes_once_and_survive_failures() -> None:
    market = FakeMarket()
    inputs = LiveInputs(_conn(), market, ["SPY", "QQQ"])
    market.fail = True
    inputs.refresh(OPEN)
    assert inputs.raw("QQQ").underlying_closes is None
    market.fail = False
    inputs.refresh(OPEN + 5 * MIN)
    inputs.refresh(OPEN + 10 * MIN)
    assert market.calls == ["QQQ", "SPY"] * 2  # retried once, then kept
    raw = inputs.raw("QQQ")
    assert raw.underlying_closes is not None
    assert raw.underlying_closes.index[-1] == dt.date(2023, 6, 6)
    assert len(raw.underlying_closes) >= 200
    assert (raw.vix, raw.atm_iv_30d, raw.fomc_days) == (None, None, ())
    assert inputs.structures() == []


# -- config, health, CLI, installer ----------------------------------------------


def test_shipped_config_loads_and_probes_are_valid_rules() -> None:
    cfg = load_watcher()
    assert cfg.symbols == ("SPY", "QQQ", "IWM")
    book = cfg.probe_book(load_rules())
    assert all(name.startswith("probe_") for name in book.rules)


def test_shipped_bar_limit_allows_two_empty_minutes_not_three() -> None:
    limit = load_rules().freshness.minute_1
    worst_delay = dt.timedelta(seconds=1.6)  # measured 2026-12-28
    assert 3 * MIN + worst_delay < limit < 4 * MIN


def test_config_rejects_bad_values() -> None:
    with pytest.raises(ValidationError, match="reconnect_max"):
        _cfg(reconnect_min="10s", reconnect_max="1s")
    with pytest.raises(ValueError, match="share a name: go"):
        _cfg(probes={"go": _rule("dte <= 1", "exit")}).probe_book(ALWAYS)


@pytest.mark.parametrize(
    ("now", "inside"),
    [
        (OPEN - 11 * MIN, False),
        (OPEN - 10 * MIN, True),
        (CLOSE - SEC, True),
        (CLOSE, False),
        (OPEN + dt.timedelta(days=3), False),  # Saturday
    ],
)
def test_session_window(now: dt.datetime, inside: bool) -> None:
    assert (session_window(now, 10 * MIN) is not None) is inside


def test_session_window_ends_early_on_a_half_day() -> None:
    noon = dt.datetime(2023, 11, 24, 12, 0, tzinfo=ET)
    window = session_window(noon, 10 * MIN)
    assert window is not None
    assert window[1].hour == 13


def test_health_check_reads_the_heartbeat() -> None:
    conn, on = _conn(), MonitoringSettings()
    noon = OPEN + 150 * MIN
    assert watcher_liveness(conn, on, noon).summary == "never started"
    HeartbeatRepo(conn).record(COMPONENT, "ok", at=noon - MIN)
    assert watcher_liveness(conn, on, noon).severity == "ok"
    late = watcher_liveness(conn, on, noon + 10 * MIN)
    assert (late.severity, [f.key for f in late.findings]) == ("failed", ["watcher_stale"])
    assert watcher_liveness(conn, on, CLOSE + MIN).severity == "ok"
    assert watcher_liveness(conn, on, OPEN + MIN).severity == "ok"
    off = MonitoringSettings(watcher=WatcherCheck(enabled=False))
    assert watcher_liveness(conn, off, noon + 10 * MIN).summary == "off"


def test_cli_run_outside_the_session_touches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("arc.utils.calendar.now_et", lambda: CLOSE + MIN)
    db = tmp_path / "arc.db"
    assert main(["watch", "run", "--db", str(db), "--lock-dir", str(tmp_path)]) == 0
    assert not db.exists()


def test_cli_log_prints_a_session(
    server: FakeAlpaca, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "arc.db"
    rig = Rig(server.url, ALWAYS, at=OPEN, conn=_conn(db))
    rig.bar(server, OPEN + MIN)
    rig.w.heartbeat(rig.clock(), stopped="SIGTERM")
    rig.conn.close()
    argv = ["watch", "log", "--db", str(db), "--day", DAY.isoformat()]
    assert main(argv) == 0
    text = capsys.readouterr().out
    assert "TRIGGER" in text
    assert "SPY: 1 bars, 0 duplicate" in text
    assert "stopped: SIGTERM" in text
    assert main([*argv, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["events"][0]["triggered"] is True


def test_watcher_has_its_own_lock() -> None:
    names = (REPO / "arc" / "routines").rglob("*.py")
    assert not any(f'"{watcher_cli.LOCK}"' in p.read_text() for p in names)


def test_installer_plist() -> None:
    out = subprocess.run(
        ["bash", str(REPO / "hermes" / "watcher" / "install.sh"), "--print", str(REPO)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    p = plistlib.loads(out.encode())
    assert p["Label"] == "com.projectarc.watcher"
    assert p["ProgramArguments"][1].endswith("hermes/watcher/arc_watcher.py")
    assert "KeepAlive" not in p  # it would restart all night
    assert "ALPACA" not in out


def test_runner_env_prefers_the_file_and_forces_paper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = REPO / "hermes" / "watcher" / "arc_watcher.py"
    spec = importlib.util.spec_from_file_location("arc_watcher", path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    env = tmp_path / ".env"
    env.write_text("export ALPACA_API_KEY='new'\nARC_ENV=live\nOTHER=x\n# c\n")
    monkeypatch.setattr(mod, "HERMES_ENV", env)
    monkeypatch.setenv("ALPACA_API_KEY", "old")
    monkeypatch.delenv("OTHER", raising=False)
    got = mod.build_env()
    assert (got["ALPACA_API_KEY"], got["ARC_ENV"]) == ("new", "paper")
    assert "OTHER" not in got
