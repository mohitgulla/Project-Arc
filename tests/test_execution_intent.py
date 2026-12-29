"""An engine intent through ``submit()`` and the engine store (E34.7).

The checks both payloads share run for both in ``test_execution_submit.py``.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from decimal import Decimal as D
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from arc.config import ArcEnv, ArcSettings
from arc.engine_store import files
from arc.engine_store import repos as r
from arc.engine_store.models import (
    Approval,
    GateResult,
    Intent,
    LegQuote,
    Order,
    Position,
    RuleEvent,
    Strategy,
    new_id,
)
from arc.execution import RefusalCode, SubmitRefused, attempt_order_id, submit
from arc.execution.submission import parse_order_id
from arc.gate import TokenError, issue_token, proposal_hash
from arc.gate.band import PriceBand
from arc.gate.halt import HaltScope, HaltSwitch
from arc.gate.intent_token import verify_intent_order_id
from arc.models import ApprovalDecision, ApprovalRecord, GateDecision, OrderState
from arc.store.db import connect
from arc.store.identity import insert_store_env
from arc.store.migrate import migrate_in_transaction
from arc.structures import format_occ
from arc.utils.calendar import ET
from tests.intent_fixtures import (
    CLOSE_LEGS,
    EXP,
    LP,
    NOW,
    OPEN_LEGS,
    QUOTES,
    SECRET,
    SP,
    STAMP,
    close,
    intent,
    position,
    signed,
)
from tests.test_execution_submit import FakeBroker, proposal, switch

if TYPE_CHECKING:
    from collections.abc import Iterator

CFG = ArcSettings(_env_file=None, gate_secret=SECRET.decode())  # type: ignore[call-arg]
MIN = dt.timedelta(minutes=1)


def yes(payload_hash: str) -> ApprovalRecord:
    return ApprovalRecord(
        proposal_hash=payload_hash, slack_user="s1.v1", slack_ts="",
        decision=ApprovalDecision.APPROVED, at=NOW - MIN,
    )  # fmt: skip


def send(i: Intent, broker: FakeBroker, **kw: Any) -> str:
    args: dict[str, Any] = {"config": CFG, "now": NOW, "halt": switch(), **kw}
    decision = args.pop("decision", None) or signed(i)
    return submit(i, decision, yes(i.payload_hash), broker=broker, **args)  # type: ignore[arg-type]


def refusal(i: Intent, **kw: Any) -> SubmitRefused:
    broker = FakeBroker()
    with pytest.raises(SubmitRefused) as e:
        send(i, broker, **kw)
    assert broker.orders == []
    return e.value


# --- submit() --------------------------------------------------------------------------------


def test_an_open_is_sent_and_names_its_strategy() -> None:
    i, broker = intent(), FakeBroker()
    assert i.band is not None
    for step, price in enumerate(i.band.ladder(D("0.01"))):
        send(i, broker, step=step, limit_price=price)
    send(i, broker)  # no price given: where the band starts
    assert [o.limit_price for o in broker.orders] == [*i.band.ladder(D("0.01")), D("-0.85")]
    first = broker.orders[0]
    sent = {(x.symbol, x.side, x.ratio_qty) for x in first.legs}
    assert sent == {(LP, "buy", 1), (SP, "sell", 1)}
    assert (first.qty, first.position_effect) == (2, "open")
    assert first.client_order_id == f"{signed(i).token}.s0" and len(first.client_order_id) <= 128
    tag = parse_order_id(first.client_order_id)
    assert (tag.strategy, tag.arm_code, tag.gate_id) == ("s1.v1", None, first.client_order_id)
    assert parse_order_id("test.smoke").strategy is None
    assert len({o.client_order_id for o in broker.orders}) == 4


def test_two_strategies_send_the_same_trade_under_two_ids() -> None:
    broker = FakeBroker()
    send(intent(id="i1"), broker)
    send(intent(id="i1", strategy_id="s2", strategy_hash="h2"), broker)
    a, b = broker.orders
    assert a.legs == b.legs and a.client_order_id != b.client_order_id
    assert [parse_order_id(o.client_order_id).strategy for o in broker.orders] == ["s1.v1", "s2.v1"]


def test_an_intent_carries_no_experiment_arm_code() -> None:
    token = signed(intent()).token
    assert token is not None
    with pytest.raises(TokenError):
        attempt_order_id(token, 0, arm_code="7")


def test_a_token_and_an_approval_never_cross_the_formats() -> None:
    i, p = intent(), proposal()
    old = issue_token(
        GateDecision(proposal_hash=proposal_hash(p), passed=True), p, secret=SECRET, now=NOW
    )
    assert refusal(i, decision=old).code is RefusalCode.DECISION_MISMATCH
    relabelled = old.model_copy(update={"proposal_hash": i.payload_hash})
    assert refusal(i, decision=relabelled).code is RefusalCode.TOKEN_INVALID

    def old_order(decision: GateDecision, approval: ApprovalRecord) -> RefusalCode:
        broker = FakeBroker()
        with pytest.raises(SubmitRefused) as e:
            submit(p, decision, approval, broker=broker, config=CFG, now=NOW, halt=switch())  # type: ignore[arg-type]
        assert broker.orders == []
        return e.value.code

    new = signed(i).model_copy(update={"proposal_hash": proposal_hash(p)})
    assert old_order(new, yes(proposal_hash(p))) is RefusalCode.TOKEN_INVALID
    assert old_order(old, yes(i.payload_hash)) is RefusalCode.APPROVAL_MISMATCH


def test_only_a_fired_intent_of_this_environment_is_sent() -> None:
    good = signed(intent())
    for bad in (
        intent(kind="shadow"),
        intent(kind="live"),
        intent(outcome="skipped", reason="missed"),
    ):
        assert refusal(bad, decision=good).code is RefusalCode.INTENT_INVALID


def test_a_live_intent_still_needs_the_live_venue() -> None:
    live = CFG.model_copy(update={"env": ArcEnv.LIVE})
    assert refusal(intent(kind="live"), config=live).code is RefusalCode.NOT_PAPER


def test_an_intent_off_the_price_grid_is_refused() -> None:
    # one leg: 1-cent steps do not exist without a Penny Program flag, SPY aside
    leg = OPEN_LEGS[0].model_copy(update={"occ_symbol": format_occ("COIN", EXP, "call", 300)})
    quote = QUOTES[0].model_copy(update={"occ_symbol": leg.occ_symbol})
    band = PriceBand(lo=D("2.10"), hi=D("2.20"), max_steps=2)
    i = intent(legs=(leg,), quotes=(quote,), band=band)
    assert refusal(i, limit_price=D("2.12")).code is RefusalCode.OFF_GRID
    broker = FakeBroker()
    send(i, broker, limit_price=D("2.15"))
    assert broker.orders[0].limit_price == D("2.15")


# --- closes ----------------------------------------------------------------------------------


def test_a_close_is_sent_as_one_and_passes_an_opens_only_halt() -> None:
    sw, broker = switch(), FakeBroker()
    sw.halt(actor="arc:x", reason="mismatch", now=NOW, scope=HaltScope.OPENS)
    send(close(), broker, position=position(), halt=sw)
    send(close(qty=1), broker, position=position(), halt=sw)
    assert [(o.qty, o.position_effect) for o in broker.orders] == [(2, "close"), (1, "close")]
    assert refusal(intent(), halt=sw).code is RefusalCode.HALTED
    sw.halt(actor="U1", reason="stop", now=NOW)
    assert refusal(close(), position=position(), halt=sw).code is RefusalCode.HALTED


def test_a_close_of_a_frozen_position_is_refused() -> None:
    class Repo:
        """The engine store has no frozen positions yet, so the answer is given here."""

        def active(self) -> list[Any]:
            return []

        def frozen(self) -> dict[str, str]:
            return {"pos-1": "legs differ at the broker"}

    got = refusal(close(), position=position(), halt=HaltSwitch(Repo()))  # type: ignore[arg-type]
    assert got.code is RefusalCode.HALTED and "pos-1 is frozen" in got.detail


GONE = {"qty": 0, "closed_at": NOW, "exit_reason": "flat_by"}


@pytest.mark.parametrize(
    ("change", "held", "why"),
    [
        ({"qty": 3}, {}, "cannot close 3 of 2"),
        ({}, {"qty": 1}, "cannot close 2 of 1"),
        ({}, GONE, "is closed"),
        ({}, {"id": "pos-2"}, "does not close position pos-2"),
        ({}, {"strategy_id": "s2"}, "another strategy"),
        ({}, {"strategy_version": 2}, "another strategy"),
        ({}, {"kind": "shadow"}, "another strategy version or book"),
        ({"legs": OPEN_LEGS}, {}, "not the reverse"),  # would double it
        ({"legs": CLOSE_LEGS[:1]}, {}, "not the reverse"),  # would leave a naked leg
        (
            {"legs": (CLOSE_LEGS[0], CLOSE_LEGS[1].model_copy(update={"ratio": 2}))},
            {},
            "not the reverse",
        ),
    ],
)
def test_a_close_can_only_reduce_its_position(
    change: dict[str, Any], held: dict[str, Any], why: str
) -> None:
    got = refusal(close(**change), position=position(**held))
    assert got.code is RefusalCode.NOT_REDUCING and why in got.detail


def test_a_close_needs_its_position_and_says_so_itself() -> None:
    assert refusal(close()).code is RefusalCode.NOT_REDUCING
    # `closing` would let an open pass an opens-only halt
    assert refusal(intent(), closing=True).code is RefusalCode.INTENT_INVALID
    assert refusal(intent(), structure_id="pos-1").code is RefusalCode.INTENT_INVALID
    assert position().close_problem(intent()) is not None


# --- the store -------------------------------------------------------------------------------


def _engine_store() -> sqlite3.Connection:
    conn = connect(":memory:")
    with r.write_txn(conn):
        migrate_in_transaction(conn, files.SCHEMA_DIR)
        insert_store_env(conn, "paper", NOW)
    for sid in ("s1", "s2"):
        r.StrategyRepo(conn).register(
            Strategy(strategy_id=sid, strategy_version=1, strategy_hash=f"h{sid[1]}", spec={},
                     registered_at=NOW)
        )  # fmt: skip
    return conn


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = _engine_store()
    yield c
    c.close()


def _order(conn: sqlite3.Connection, i: Intent, **kw: Any) -> Order:
    """Store the intent if it is new, its pass and approval, and the order for one attempt."""
    if r.IntentRepo(conn).get(i.id) is None:
        r.IntentRepo(conn).add(i)
    token = signed(i, now=i.created_at).token
    base = {"intent_id": i.id, "kind": i.kind, "payload_hash": i.payload_hash, "at": NOW}
    gate = GateResult(**base, passed=True, token=token)
    ok = Approval(**base, decision="approved", approver="s1.v1", via="standing")
    r.GateResultRepo(conn).add(gate)
    r.ApprovalRepo(conn).add(ok)
    step = kw.get("step", 0)
    row = {
        **{k: getattr(i, k) for k in STAMP}, "kind": i.kind, "intent_id": i.id,
        "gate_decision_id": gate.id, "approval_id": ok.id, "payload_hash": i.payload_hash,
        "client_order_id": attempt_order_id(token or "", step), "qty": i.qty,
        "limit_price": i.band.lo if i.band else None, "created_at": NOW, "updated_at": NOW, **kw,
    }  # fmt: skip
    return r.OrderRepo(conn).create(Order(**row))


def _held(conn: sqlite3.Connection, qty: int = 2) -> Position:
    opened = intent()
    r.IntentRepo(conn).add(opened)
    pos = position(intent_id=opened.id, qty=qty)
    r.PositionRepo(conn).open(pos)
    return pos


def test_a_stored_intent_gate_pass_and_approval_send_the_order(conn: sqlite3.Connection) -> None:
    order, broker = _order(conn, intent()), FakeBroker()
    i = r.IntentRepo(conn).get(order.intent_id)
    (gate,) = r.GateResultRepo(conn).for_intent(order.intent_id)
    (ok,) = r.ApprovalRepo(conn).for_intent(order.intent_id)
    assert i is not None
    submit(i, gate.decision(), ok.record(), broker=broker, config=CFG, now=NOW, halt=switch())  # type: ignore[arg-type]
    assert broker.orders[0].client_order_id == order.client_order_id
    assert broker.orders[0].limit_price == order.limit_price
    bad = Approval(**{**dict(ok), "decision": "rejected"})
    with pytest.raises(SubmitRefused, match="not_approved"):
        submit(i, gate.decision(), bad.record(), broker=broker, config=CFG, now=NOW, halt=switch())  # type: ignore[arg-type]


def test_the_same_trade_of_two_strategies_is_stored_twice(conn: sqlite3.Connection) -> None:
    a, b = _order(conn, intent()), _order(conn, intent(strategy_id="s2", strategy_hash="h2"))
    assert a.payload_hash != b.payload_hash
    assert len(r.OrderRepo(conn).list(kind=a.kind)) == 2


def test_the_store_takes_no_close_that_would_not_reduce(conn: sqlite3.Connection) -> None:
    repo = r.IntentRepo(conn)
    with pytest.raises(ValueError, match="no such position"):
        repo.add(close())
    _held(conn)
    with pytest.raises(ValueError, match="cannot close 3 of 2"):
        repo.add(close(qty=3))
    assert [i.action for i in repo.list(kind=intent().kind)] == ["open"]
    repo.add(close(outcome="skipped", reason="no quote", legs=(), quotes=(), qty=None))
    repo.add(close())


def test_working_closes_never_add_up_to_more_than_the_position(conn: sqlite3.Connection) -> None:
    _held(conn)
    orders, first, second = r.OrderRepo(conn), close(qty=1), close(qty=2)
    one = _order(conn, first)
    with pytest.raises(sqlite3.IntegrityError, match="exceed the position"):
        _order(conn, second)  # 1 working + 2 > 2
    orders.transition(one.id, OrderState.SUBMITTED, actor="x", now=NOW)
    with pytest.raises(sqlite3.IntegrityError, match="exceed the position"):
        _order(conn, second)
    orders.transition(one.id, OrderState.CANCELLED, actor="x", now=NOW)
    _order(conn, second)  # the first one can no longer fill


def test_a_filled_close_leaves_only_the_rest(conn: sqlite3.Connection) -> None:
    pos = _held(conn)
    orders, late = r.OrderRepo(conn), close(qty=2)
    r.IntentRepo(conn).add(late)  # planned while both were still held
    one = _order(conn, close(qty=1))
    orders.transition(one.id, OrderState.SUBMITTED, actor="x", now=NOW)
    with r.write_txn(conn):
        orders.transition(one.id, OrderState.FILLED, actor="x", now=NOW)
        r.PositionRepo(conn).reduce(pos.id, 1, reason="flat_by", now=NOW)
    with pytest.raises(sqlite3.IntegrityError, match="exceed the position"):
        _order(conn, late)
    _order(conn, close(qty=1))


def test_an_order_is_for_its_intents_quantity(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="quantity"):
        _order(conn, intent(), qty=1)


def test_rule_events_belong_to_the_intents_strategy_and_position(conn: sqlite3.Connection) -> None:
    pos = _held(conn)
    check = {"at": NOW, "role": "entry", "rule": "vix", "result": "pass"}
    r.RuleRepo(conn).log([RuleEvent(**STAMP, **check)])
    r.RuleRepo(conn).log([RuleEvent(**{**STAMP, **check, "role": "exit"}, position_id=pos.id)])
    entry, exit_ = (n for (n,) in conn.execute("SELECT id FROM rule_events ORDER BY id"))
    repo = r.IntentRepo(conn)
    good = [
        intent(window="w2", rule_events=(entry,)),
        close(rule_events=(exit_,)),
    ]
    for i in good:
        repo.add(i)
        assert repo.get(i.id) == i
    for bad in (
        intent(window="w3", rule_events=(exit_,)),
        intent(window="w3", rule_events=(99,)),
        intent(strategy_id="s2", strategy_hash="h2", rule_events=(entry,)),
        close(rule_events=(entry,)),
    ):
        with pytest.raises(ValueError, match="does not belong"):
            repo.add(bad)


_CENTS = st.integers(0, 99_999).map(lambda n: D(n) / 100)
_TIMES = st.datetimes(
    dt.datetime(2026, 1, 1),  # noqa: DTZ001 - the zone is drawn next to it
    dt.datetime(2027, 12, 31),  # noqa: DTZ001
    timezones=st.sampled_from([ET, dt.UTC]),
)


@st.composite
def intents(draw: st.DrawFn) -> Intent:
    lo = draw(st.integers(-5000, 5000))
    made = draw(_TIMES)
    quotes = tuple(
        LegQuote(occ_symbol=s, bid=draw(st.none() | _CENTS), ask=draw(_CENTS), at=draw(_TIMES),
                 bid_size=draw(st.none() | st.integers(0, 999)))
        for s in (LP, SP)
    )  # fmt: skip
    flip = draw(st.booleans())
    sid = draw(st.sampled_from(["1", "2"]))
    return intent(
        strategy_id=f"s{sid}",
        strategy_hash=f"h{sid}",
        legs=CLOSE_LEGS if flip else OPEN_LEGS,
        quotes=quotes,
        qty=draw(st.integers(1, 500)),
        reason=draw(st.none() | st.text(min_size=1, max_size=20).filter(str.isprintable)),
        created_at=made,
        expires_at=made.astimezone(dt.UTC) + dt.timedelta(seconds=draw(st.integers(1, 90_000))),
        band=PriceBand(
            lo=D(lo) / 100,
            hi=D(lo + draw(st.integers(0, 500))) / 100,
            max_steps=draw(st.integers(0, 9)),
        ),
    )


STORE = _engine_store()


def _round_trip(i: Intent) -> None:
    order = _order(STORE, i)
    back = r.IntentRepo(STORE).get(i.id)
    (gate,) = r.GateResultRepo(STORE).for_intent(i.id)
    assert back == i and i.band is not None
    assert back.payload_hash == i.payload_hash == gate.payload_hash == order.payload_hash
    stored = r.OrderRepo(STORE).get(order.id)
    assert stored is not None
    token, step = verify_intent_order_id(
        stored.client_order_id, intent=back, limit_price=stored.limit_price, secret=SECRET,
        now=i.created_at,
    )  # fmt: skip
    assert (token.encode(), step) == (gate.token, 0)


@given(drawn=intents())
def test_hash_and_token_survive_the_store(drawn: Intent) -> None:
    # hypothesis may replay a draw, and a strategy opens once per window
    _round_trip(Intent(**{**dict(drawn), "id": new_id(), "window": new_id()}))


@pytest.mark.parametrize(
    "made",
    [
        dt.datetime(2026, 3, 8, 2, 0, tzinfo=ET),  # the hour March skips
        dt.datetime(2026, 11, 1, 1, 59, 59, tzinfo=ET),  # the hour November repeats
        dt.datetime(2026, 11, 1, 1, 30, tzinfo=ET, fold=1),
    ],
)
def test_a_clock_change_does_not_break_the_hash_or_the_expiry(made: dt.datetime) -> None:
    later = made.astimezone(dt.UTC) + dt.timedelta(seconds=1)
    i = intent(id=new_id(), window=new_id(), created_at=made, expires_at=later)
    _round_trip(i)
    with pytest.raises(TokenError, match="expiry"):
        signed(i, now=later)
    with pytest.raises(ValueError, match="expires before"):
        intent(created_at=later, expires_at=made)
