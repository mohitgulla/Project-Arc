"""E34.3 (D218): a losing position can always be closed.

**The replay.** A long TXN 305/330 call spread (1 contract, $8.85 paid) lost its whole
$885. From 2026-11-12 its exits fired every session and every close was refused: first for
wide quotes, then, from 2026-11-18, because one missing implied volatility failed the whole
step (``PortfolioError: no IV for an open TXN leg``). ``RECORDED`` holds Arc's own journal
of the first refusal of each session: when, which exit fired, and the two leg quotes. The
sessions with no journal row (11-19 and 11-20) use the last quotes recorded before them.

**One test per defect** from the audit follows, then the missing-quote and retry rules.

The market here knows the two held legs and nothing else: no IV, no spot, no neighbouring
strikes. Any other read raises.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal as D
from typing import TYPE_CHECKING, Any

import pytest

from arc.approvals.service import ApprovalService, LogCardPoster
from arc.book.open_book import PortfolioError, build_portfolio, held_portfolio
from arc.book.pricing import price_close_legs
from arc.book.quotes import close_leg_quote
from arc.broker.base import AccountInfo, BrokerPosition
from arc.broker.ladder_job import broker_execute
from arc.config import ArcSettings
from arc.data.base import OptionContract, UnderlyingQuote
from arc.execution.exits import quote_blocked
from arc.gate.halt import HaltScope, HaltSwitch
from arc.jobs import RunEnv
from arc.models import Leg, LegIntent
from arc.positions import retry
from arc.positions.steps import evaluate, exits_mandatory
from arc.routines.locks import LockManager
from arc.store.db import connect
from arc.store.execution import OpenStructureRepo
from arc.store.migrate import migrate
from arc.store.repos import CandidateRepo, HaltRepo, ProposalRepo
from arc.structures import analyze
from arc.utils.calendar import ET
from tests import test_execution_exits as X
from tests.test_execution_ladder import ScriptedBroker
from tests.test_exits_v2 import _review
from tests.test_positions_steps import SPECS
from tests.test_routines_e53 import _ctx

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence

LONG = "TXN261120C00305000"
SHORT = "TXN261120C00330000"
EXP = dt.date(2026, 11, 20)
OPENED = dt.datetime(2026, 10, 27, 11, 26, tzinfo=ET)
ENTRY = 8.85
SECRET = "g" * 40

Row = tuple[str, str, float, float, float, float]
#: (UTC time, exit that fired, 305C bid, ask, 330C bid, ask)
RECORDED: list[Row] = [
    ("2026-11-12T14:42:24", "profit_lock", 11.08, 13.35, 2.20, 3.22),
    ("2026-11-13T14:42:26", "profit_lock", 9.32, 11.87, 1.52, 2.95),
    ("2026-11-16T14:41:59", "stop", 2.73, 4.49, 0.01, 0.98),
    ("2026-11-17T14:42:21", "stop", 3.67, 4.22, 0.11, 0.86),
    ("2026-11-18T14:42:17", "stop", 2.07, 2.90, 0.15, 0.58),
    # exits.mandatory died on the missing IV: quotes of 2026-11-18 20:31
    ("2026-11-19T14:42:00", "stop", 1.25, 1.77, 0.07, 0.50),
    ("2026-11-20T14:42:00", "expiry", 1.25, 1.77, 0.07, 0.50),
]


class LegsOnly:
    """A market that can quote the held legs and nothing else."""

    def __init__(self, now: dt.datetime, quotes: dict[str, tuple[float | None, float | None]]):
        self.now = now
        self.quotes = quotes
        self.age = 2.0
        self.fail: Exception | None = None
        self.iv: float | None = None  # set these two to rule out missing data as the cause
        self.spot: float | None = None

    def option_chain(self, underlying: str, start: dt.date, end: dt.date) -> list[OptionContract]:
        assert (underlying, start, end) == ("TXN", EXP, EXP)
        if self.fail is not None:
            raise self.fail
        return [
            OptionContract(
                symbol=sym, underlying="TXN", expiration=EXP, strike=int(sym[-8:]) / 1000,
                option_type="call", bid=bid, ask=ask,
                mid=None if bid is None or ask is None else (bid + ask) / 2,
                implied_volatility=self.iv, penny_program=True,
                quote_timestamp=self.now - dt.timedelta(seconds=self.age),
            )
            for sym, (bid, ask) in self.quotes.items()
        ]  # fmt: skip

    def underlying_quote(self, symbol: str) -> Any:
        if self.spot is not None:
            return UnderlyingQuote(
                symbol=symbol, bid=self.spot, ask=self.spot, mid=self.spot, timestamp=self.now
            )
        msg = f"no quote for {symbol}"
        raise LookupError(msg)


class FakeBroker(ScriptedBroker):
    def __init__(self) -> None:
        super().__init__([["filled"]], fills={0: (1, "0")})

    def account(self) -> AccountInfo:
        cash = D("100000")
        return AccountInfo(
            account_id="PAPER", equity=cash, buying_power=cash, cash=cash, last_equity=cash,
            options_buying_power=cash, options_approved_level=3,
        )  # fmt: skip

    def positions(self) -> list[BrokerPosition]:
        return [
            BrokerPosition(symbol=LONG, qty=D(1), side="long", avg_entry_price=D("12.83")),
            BrokerPosition(symbol=SHORT, qty=D(-1), side="short", avg_entry_price=D("3.98")),
        ]


class Env:
    """The parts of ``PipelineEnv`` the exit steps read."""

    def __init__(self, market: LegsOnly) -> None:
        self.market = market
        self.broker = FakeBroker()
        self.account = self.broker.account
        self.positions = self.broker.positions
        self.mint_tokens = True
        self.offline = False


def settings(**kw: Any) -> ArcSettings:
    return ArcSettings(_env_file=None, gate_secret=SECRET, env="paper", **kw)  # type: ignore[call-arg]


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


def open_txn(conn: sqlite3.Connection) -> str:
    st = analyze(
        [
            Leg(occ_symbol=LONG, side=LegIntent.LONG, premium=D("12.28"), penny_program=True),
            Leg(occ_symbol=SHORT, side=LegIntent.SHORT, premium=D("3.975"), penny_program=True),
        ],
        as_of=OPENED.date(),
    )
    cid = CandidateRepo(conn).insert(
        ticker="TXN", stance="bullish", catalyst_type="t", confidence=0.7
    )
    ProposalRepo(conn).insert(
        candidate_id=cid, proposal_hash="0" * 64, structure_json=st.model_dump_json(),
        thesis="entry", quant_json="{}", sizing_json="{}", expires_at=OPENED.isoformat(),
        ticker="TXN",
    )  # fmt: skip
    sid = OpenStructureRepo(conn).open(
        ticker="TXN", open_proposal_hash="0" * 64, candidate_id=cid,
        structure_json=st.model_dump_json(), contracts=1, entry_net=D(str(ENTRY)), now=OPENED,
    )  # fmt: skip
    # the recorded peak before 2026-11-12: 40.85% of max gain, which armed the profit lock
    _review(conn, sid, ENTRY + 0.4085 * 16.15, ENTRY, OPENED + dt.timedelta(days=3))
    return sid


def at(row: Row) -> dt.datetime:
    return dt.datetime.fromisoformat(row[0]).replace(tzinfo=dt.UTC).astimezone(ET)


def env_of(row: Row) -> Env:
    return Env(LegsOnly(at(row), {LONG: (row[2], row[3]), SHORT: (row[4], row[5])}))


def run(conn: sqlite3.Connection, env: Env, now: dt.datetime, st: ArcSettings | None = None) -> Any:
    """One ``positions.evaluate -> exits.mandatory`` chain at *now*."""
    env.market.now = now
    s = st or settings()
    evaluate(_ctx(conn, "positions.evaluate", SPECS["positions.evaluate"], now, s), env)  # type: ignore[arg-type]
    return exits_mandatory(  # type: ignore[arg-type]
        _ctx(conn, "exits.mandatory", SPECS["exits.mandatory"], now, s), env
    )


def approve_and_send(conn: sqlite3.Connection, env: Env, now: dt.datetime) -> Any:
    """Approval service, then the real order job against the fake broker."""
    phash = close_hash(conn)
    svc = ApprovalService(conn, settings(), LogCardPoster())
    svc.publish_pending(now)
    svc.decide(phash, user="U0C5KUMH28G", approve=True, now=now)
    env.broker.fills = {0: (1, str(limit_of(conn)))}
    later = now + dt.timedelta(seconds=10)
    return broker_execute(
        X._ctx(conn, phash, later),  # noqa: SLF001
        broker=env.broker,
        market=env.market,  # type: ignore[arg-type]
        clock=lambda: later,
        sleep=lambda s: None,
        market_open=lambda t: True,
    )


def close_hash(conn: sqlite3.Connection) -> str:
    (h,) = conn.execute("SELECT proposal_hash FROM proposals WHERE kind = 'close'").fetchone()
    return str(h)


def limit_of(conn: sqlite3.Connection) -> D:
    (b,) = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code LIKE 'exit:%' AND payload LIKE '%band%'"
    ).fetchone()
    return D(json.loads(b)["band"]["lo"])


def band_of(conn: sqlite3.Connection) -> tuple[D, D]:
    (b,) = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code LIKE 'exit:%' AND payload LIKE '%band%'"
    ).fetchone()
    band = json.loads(b)["band"]
    return D(band["lo"]), D(band["hi"])


# ---------------------------------------------------------------------------
# The replay
# ---------------------------------------------------------------------------


def test_replay_closes_on_the_first_day_it_fired(conn: sqlite3.Connection) -> None:
    """2026-11-12, first check of the day: proposed, approved, sent to the broker, filled."""
    sid = open_txn(conn)
    sent: list[str] = []
    for row in RECORDED:
        structure = OpenStructureRepo(conn).get(sid)
        assert structure is not None
        if structure["status"] != "open":
            break
        env = env_of(row)
        out = run(conn, env, at(row))
        assert out.metrics["gate_passed"] == 1, (row, out.summary)
        res = approve_and_send(conn, env, at(row))
        assert res.metrics["status"] == "filled", res
        (order,) = env.broker.orders
        assert {(leg.symbol, leg.side) for leg in order.legs} == {(LONG, "sell"), (SHORT, "buy")}
        assert order.limit_price == D("-9.50")  # mid: receive 12.215 - 2.71
        sent.append(row[0])
    assert sent == ["2026-11-12T14:42:24"]
    closed = OpenStructureRepo(conn).get(sid)
    assert closed is not None and closed["status"] == "closed"


@pytest.mark.parametrize("row", RECORDED, ids=[r[0][:10] for r in RECORDED])
def test_replay_every_recorded_day_would_have_closed(conn: sqlite3.Connection, row: Row) -> None:
    """Each day alone, as if nothing before it had worked: the same exit fires and is sent."""
    open_txn(conn)
    if row[1] == "stop":  # stops fire on end-of-day marks (D23)
        s = settings()
        now = at(row).replace(hour=15, minute=40)
    else:
        s, now = settings(), at(row)
    env = env_of(row)
    out = run(conn, env, now, s)
    assert out.metrics["proposed"] == 1 and out.metrics["gate_passed"] == 1, out.summary
    lo, hi = band_of(conn)
    far = D(str(row[5])) - D(str(row[2]))  # buy the 330 at its ask, sell the 305 at its bid
    assert hi == min(far, D("0.02")) and lo < hi  # the band goes all the way to the far touch
    assert approve_and_send(conn, env, now).metrics["status"] == "filled"


# ---------------------------------------------------------------------------
# One test per defect
# ---------------------------------------------------------------------------


def test_defect_1_a_wide_quote_does_not_block_a_close(conn: sqlite3.Connection) -> None:
    """IV and spot are present: the width of the quotes is the only problem."""
    open_txn(conn)
    env = env_of(RECORDED[0])
    env.market.iv, env.market.spot = 0.45, 318.0
    out = run(conn, env, at(RECORDED[0]))
    assert out.metrics["proposed"] == 1 and out.metrics["quote_blocked"] == 0, out.summary
    (payload,) = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code = 'exit:profit_lock'"
    ).fetchone()
    assert any(w.startswith("spread:") for w in json.loads(payload)["warnings"])  # on the record


def test_defect_2_a_missing_iv_does_not_stop_the_exit(conn: sqlite3.Connection) -> None:
    """Spot and tight quotes are there: the missing IV is the only problem, as recorded."""
    open_txn(conn)
    now = at(RECORDED[0])
    env = Env(LegsOnly(now, {LONG: (12.20, 12.25), SHORT: (2.70, 2.72)}))
    env.market.spot = 318.0
    with pytest.raises(PortfolioError, match="no IV"):  # valuing the book still fails closed
        build_portfolio(
            conn,
            env.positions(),
            env.market,
            now=now,
            wash_sale_days=30,
            r=0.04,  # type: ignore[arg-type]
        )
    assert run(conn, env, now).metrics["gate_passed"] == 1


def test_defect_3_a_close_priced_at_the_width_goes_out(conn: sqlite3.Connection) -> None:
    """The SPY 711/710 bull put, deep in the money: closing costs the full $1 width."""
    from tests import test_positions_steps as S

    env = S._env_with(S._held(S.BULL_PUT))  # noqa: SLF001
    st = S._dte_settings(conn)  # noqa: SLF001
    S._open(conn, env, S.BULL_PUT, "-0.03")  # noqa: SLF001
    for c in env.market.recording("SPY").contracts:  # type: ignore[attr-defined]
        if c.symbol == "SPY261030P00711000":
            c.bid, c.ask, c.mid = 30.00, 30.10, 30.05
        if c.symbol == "SPY261030P00710000":
            c.bid, c.ask, c.mid = 29.00, 29.10, 29.05
    S._run(conn, env, "positions.evaluate", st=st)  # noqa: SLF001
    out = S._run(conn, env, "exits.mandatory", st=st)  # noqa: SLF001
    (bad,) = conn.execute("SELECT violations_json FROM gate_decisions").fetchone()
    assert out.metrics["gate_passed"] == 1, bad
    assert band_of(conn) == (D("1.00"), D("1.02"))  # the width, plus a tick per leg


def test_defect_4_exits_run_under_an_opens_only_halt(conn: sqlite3.Connection) -> None:
    """A guard, not a fix: this already worked. The skipped runs were under a full stop.

    The dispatcher side is in test_e39_daily_loss_opens_only.
    """
    open_txn(conn)
    now = at(RECORDED[0])
    HaltSwitch(HaltRepo(conn)).halt(
        reason="mismatch", actor="arc:reconcile", now=now, scope=HaltScope.OPENS
    )
    env = Env(LegsOnly(now, {LONG: (12.20, 12.25), SHORT: (2.70, 2.72)}))
    env.market.iv, env.market.spot = 0.45, 318.0  # nothing but the halt could stop it
    assert run(conn, env, now).metrics["gate_passed"] == 1
    assert approve_and_send(conn, env, now).metrics["status"] == "filled"


def test_a_full_stop_still_stops_exits(conn: sqlite3.Connection) -> None:
    open_txn(conn)
    now = at(RECORDED[0])
    HaltSwitch(HaltRepo(conn)).halt(reason="stop", actor="owner", now=now)
    out = run(conn, env_of(RECORDED[0]), now)
    assert out.metrics["halted"] and out.metrics["proposed"] == 0


# ---------------------------------------------------------------------------
# Missing quotes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("no_bid", [None, 0.0])
def test_a_long_leg_without_a_bid_is_worth_zero_and_still_goes_out(
    conn: sqlite3.Connection, no_bid: float | None
) -> None:
    """Point 3: one order for both legs; the 330 call is bought back for its 0.05-0.15."""
    open_txn(conn)
    row = RECORDED[-1]
    env = Env(LegsOnly(at(row), {LONG: (no_bid, 0.40), SHORT: (0.05, 0.15)}))
    out = run(conn, env, at(row))
    assert out.metrics["gate_passed"] == 1, out.summary
    assert band_of(conn) == (
        D("0.02"),
        D("0.02"),
    )  # never more than a tick a leg for a debit spread
    assert approve_and_send(conn, env, at(row)).metrics["status"] == "filled"
    assert len(env.broker.orders) == 1 and len(env.broker.orders[0].legs) == 2


def test_no_quote_on_the_short_leg_alerts_at_once_and_sends_nothing(
    conn: sqlite3.Connection,
) -> None:
    sid = open_txn(conn)
    now = at(RECORDED[0])
    env = Env(LegsOnly(now, {LONG: (11.08, 13.35), SHORT: (2.20, None)}))
    ev = evaluate(
        _ctx(conn, "positions.evaluate", SPECS["positions.evaluate"], now, settings()), env
    )  # type: ignore[arg-type]
    assert "blocked 1 try" in ev.notice and SHORT in ev.notice
    assert quote_blocked(conn) == [sid]
    assert conn.execute("SELECT COUNT(*) FROM proposals WHERE kind = 'close'").fetchone()[0] == 0
    # the next minute has a quote: the close goes out and the block is cleared
    env.market.quotes[SHORT] = (2.20, 3.22)
    assert run(conn, env, now + dt.timedelta(minutes=1)).metrics["gate_passed"] == 1
    assert quote_blocked(conn) == []


def test_stale_leg_quotes_still_block(conn: sqlite3.Connection) -> None:
    sid = open_txn(conn)
    env = env_of(RECORDED[0])
    env.market.age = 120
    out = run(conn, env, at(RECORDED[0]))
    assert out.metrics["proposed"] == 0 and out.metrics["quote_blocked"] == 1
    assert "stale" in out.notice and quote_blocked(conn) == [sid]


def test_the_alert_repeats_about_every_half_hour(conn: sqlite3.Connection) -> None:
    open_txn(conn)
    env = env_of(RECORDED[0])
    env.market.age = 120
    told = [
        i
        for i in range(62)
        if "blocked" in run(conn, env, at(RECORDED[0]) + dt.timedelta(minutes=i)).notice
    ]
    assert told == [0, 30, 60]


def test_a_failed_chain_read_is_a_missing_quote() -> None:
    m = LegsOnly(at(RECORDED[0]), {})
    m.fail = TimeoutError("feed down")
    legs = [(LONG, LegIntent.SHORT, 1), (SHORT, LegIntent.LONG, 1)]
    with pytest.raises(LookupError, match="cannot read the TXN chain: TimeoutError"):
        price_close_legs(m, legs, as_of=dt.date(2026, 11, 12))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("side", "bid", "ask", "want"),
    [
        (LegIntent.SHORT, 1.0, 1.2, (1.0, 1.2, 1.1)),
        (LegIntent.SHORT, None, 0.4, (0.0, 0.4, 0.0)),  # nobody bids: worth nothing
        (LegIntent.SHORT, None, None, (0.0, 0.0, 0.0)),
        (LegIntent.SHORT, 0.3, None, (0.3, 0.3, 0.3)),  # no ask: worth the bid
        (LegIntent.LONG, None, 0.2, (0.0, 0.2, 0.1)),
        (LegIntent.LONG, 0.1, 0.0, None),  # nobody offers: cannot be bought back
    ],
)
def test_close_leg_quote(side: LegIntent, bid: Any, ask: Any, want: Any) -> None:
    c = LegsOnly(at(RECORDED[0]), {LONG: (bid, ask)}).option_chain("TXN", EXP, EXP)[0]
    got = close_leg_quote(c, side)
    assert (None if got is None else (got.bid, got.ask, got.mid)) == (
        None if want is None else pytest.approx(want)
    )
    assert close_leg_quote(None, side) is None


def test_held_portfolio_reads_the_legs_only(conn: sqlite3.Connection) -> None:
    p = held_portfolio(conn, FakeBroker().positions(), now=at(RECORDED[0]))
    assert p.legs == {LONG: 1, SHORT: -1} and not p.positions and not p.opened_today


# ---------------------------------------------------------------------------
# The one-minute retry
# ---------------------------------------------------------------------------


def blocked_ctx(conn: sqlite3.Connection, lock_dir: Any, now: dt.datetime) -> Any:
    ctx = _ctx(conn, "exits.mandatory", SPECS["exits.mandatory"], now, settings())
    ctx.run_env = RunEnv(db_path="x.db", lock_dir=str(lock_dir), slack=False)
    return ctx


def test_exits_mandatory_starts_one_retry_child(
    conn: sqlite3.Connection, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_txn(conn)
    now = at(RECORDED[0])
    env = env_of(RECORDED[0])
    env.market.age = 120
    calls: list[Sequence[str]] = []
    monkeypatch.setattr(retry, "start_retry", lambda ctx: calls.append(["x"]) or True)
    evaluate(_ctx(conn, "positions.evaluate", SPECS["positions.evaluate"], now, settings()), env)  # type: ignore[arg-type]
    out = exits_mandatory(blocked_ctx(conn, tmp_path, now), env)  # type: ignore[arg-type]
    assert out.metrics["quote_retry"] is True and len(calls) == 1


def test_start_retry_rules(conn: sqlite3.Connection, tmp_path: Any) -> None:
    now = at(RECORDED[0])
    calls: list[list[str]] = []

    def spawn(argv: Sequence[str]) -> int:
        calls.append(list(argv))
        return 7

    ctx = blocked_ctx(conn, tmp_path, now)
    assert retry.start_retry(ctx, spawn=spawn)
    assert calls[0][3:5] == ["routines", "exit-retry"] and "--no-slack" in calls[0]
    with LockManager(tmp_path).hold(retry.RETRY_LOCK):
        assert not retry.start_retry(ctx, spawn=spawn)  # one child at a time

    def broken(argv: Sequence[str]) -> int:
        raise OSError("no fork")

    assert not retry.start_retry(ctx, spawn=broken)
    no_env = _ctx(conn, "exits.mandatory", SPECS["exits.mandatory"], now, settings())
    assert not retry.start_retry(no_env, spawn=spawn)  # tests, dry runs, replays
    evening = blocked_ctx(conn, tmp_path, now.replace(hour=16, minute=1))
    assert not retry.start_retry(evening, spawn=spawn)
    sunday = blocked_ctx(conn, tmp_path, dt.datetime(2026, 11, 15, 11, 0, tzinfo=ET))
    assert not retry.start_retry(sunday, spawn=spawn)
    HaltSwitch(HaltRepo(conn)).halt(reason="stop", actor="owner", now=now)
    assert not retry.start_retry(ctx, spawn=spawn)
    assert len(calls) == 1


class Clock:
    def __init__(self, now: dt.datetime) -> None:
        self.now = now
        self.naps: list[float] = []

    def __call__(self) -> dt.datetime:
        return self.now

    def sleep(self, s: float) -> None:
        self.naps.append(s)
        self.now += dt.timedelta(seconds=s)


def test_retry_runs_every_minute_until_the_close_goes_out(conn: sqlite3.Connection) -> None:
    open_txn(conn)
    clk = Clock(at(RECORDED[0]))
    env = env_of(RECORDED[0])
    env.market.age = 120
    run(conn, env, clk.now)

    def chain(now: dt.datetime) -> None:
        if len(clk.naps) == 1:
            raise RuntimeError("one bad run")  # logged, then tried again
        if len(clk.naps) == 3:
            env.market.age = 1
        run(conn, env, now)

    assert retry.retry_closes(conn, chain, clock=clk, sleep=clk.sleep) == 3
    assert clk.naps == [60, 60, 60]
    assert close_hash(conn)


def test_retry_stops_at_the_close_and_under_a_full_stop(conn: sqlite3.Connection) -> None:
    open_txn(conn)
    env = env_of(RECORDED[0])
    env.market.age = 120
    clk = Clock(at(RECORDED[0]).replace(hour=15, minute=57, second=30))
    run(conn, env, clk.now)
    runs: list[dt.datetime] = []
    assert retry.retry_closes(conn, runs.append, clock=clk, sleep=clk.sleep) == 2  # 15:58, 15:59
    clk.now = at(RECORDED[0])
    HaltSwitch(HaltRepo(conn)).halt(reason="stop", actor="owner", now=clk.now)
    assert retry.retry_closes(conn, runs.append, clock=clk, sleep=clk.sleep) == 0


def test_the_retry_command_reruns_the_exit_chain_quietly(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``arc routines exit-retry`` as ``exits.mandatory`` spawns it: real parser, real store."""
    from arc.cli import main
    from arc.execution.exits import clear_quote_block, close_unpriced
    from arc.journal.reasons import JournalPersona
    from arc.routines.dispatcher import Dispatcher
    from arc.utils.spawn import arc_command

    db = tmp_path / "arc.db"
    c = connect(str(db))
    migrate(c)
    sid = open_txn(c)
    row = OpenStructureRepo(c).get(sid)
    assert row is not None
    clk = Clock(at(RECORDED[0]))
    close_unpriced(
        c, row=row, error=LookupError("no quote"), settings=settings(), now=clk.now,
        persona=JournalPersona.QUANT, run_id=None, fired="stop",
    )  # fmt: skip
    seen: list[tuple[str, str | None, bool]] = []

    def run_job(self: Dispatcher, job: str, *a: Any, reason: str | None = None, **kw: Any) -> list:
        seen.append((job, reason, self.quiet))
        if len(seen) == 2:
            clear_quote_block(self.conn, sid)
        return []

    monkeypatch.setattr(Dispatcher, "run_job", run_job)
    monkeypatch.setattr("arc.utils.calendar.now_et", clk)
    monkeypatch.setattr("arc.routines.cli.time.sleep", clk.sleep)
    env = RunEnv(db_path=str(db), lock_dir=str(tmp_path / "locks"), slack=False)
    assert main(arc_command(env, ["routines", "exit-retry"])[3:]) == 0
    assert seen == [("positions.evaluate", "retry:close_quote", True)] * 2
    assert clk.naps == [60, 60]
