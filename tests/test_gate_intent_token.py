"""The engine's gate token, ``arc3``: bound to one intent, never usable as the old one (E34.7).

Part of ``make test-gate`` (100% branch coverage on ``arc.gate``).
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal as D
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from arc.engine_store.models import Blocker, Intent, Leg, LegQuote
from arc.gate import OrderPayload, TokenError, TokenErrorCode, mint
from arc.gate.band import PriceBand
from arc.gate.hook_policy import check_tool_call
from arc.gate.intent_token import (
    MAX_STRATEGY_CODE,
    IntentToken,
    intent_order,
    intent_order_id,
    is_intent_token,
    issue_intent_token,
    strategy_of,
    verify_intent_order_id,
)
from arc.gate.token import mint_band, parse_any, verify_client_order_id
from arc.models import GateDecision, LegIntent
from tests.intent_fixtures import LP, NOW, OPEN_LEGS, QUOTES, SECRET, SP, close, intent, signed

PRICE = D("-0.80")


def token_of(i: Intent) -> str:
    token = signed(i).token
    assert token is not None
    return token


def check(order_id: object, i: Intent, **kw: Any) -> tuple[IntentToken, int]:
    args = {"limit_price": PRICE, "secret": SECRET, "now": NOW, **kw}
    return verify_intent_order_id(order_id, intent=i, **args)


def code_of(order_id: object, i: Intent, **kw: Any) -> TokenErrorCode:
    with pytest.raises(TokenError) as e:
        check(order_id, i, **kw)
    return e.value.code


# --- the hash --------------------------------------------------------------------------------


def test_same_trade_from_two_strategies_has_two_hashes_and_tokens() -> None:
    a, b = intent(id="i1"), intent(id="i1", strategy_id="s2", strategy_hash="h2")
    assert a.legs == b.legs and a.payload_hash != b.payload_hash
    token = token_of(a)
    assert token != token_of(b)
    assert check(f"{token}.s0", a)[0].strategy_code == "s1.v1"
    assert code_of(f"{token}.s0", b) is TokenErrorCode.PROPOSAL_MISMATCH
    again = intent()  # the same strategy, later
    assert again.payload_hash != intent().payload_hash


MIN = dt.timedelta(minutes=1)
CHANGES: dict[str, Any] = {
    "id": "other",
    "kind": "live",
    "strategy_id": "s2",
    "strategy_version": 2,
    "strategy_hash": "h2",
    "window": "2026-W42",
    "reason": "x",
    "legs": (OPEN_LEGS[0].model_copy(update={"ratio": 2}), OPEN_LEGS[1]),
    "quotes": (QUOTES[0].model_copy(update={"bid": D("1.21")}), QUOTES[1]),
    "qty": 3,
    "created_at": NOW - MIN,
    "rule_events": (7,),
    "band": PriceBand(lo=D("-0.85"), hi=D("-0.75"), max_steps=3),
    "expires_at": NOW + 11 * MIN,
}


def test_the_list_of_changes_is_complete() -> None:
    """A new field must be signed, or be named as unsigned on purpose."""
    together = {"action", "position_id"}  # these two change together, see below
    assert set(CHANGES) | together | Intent.unsigned == set(Intent.model_fields)


@pytest.mark.parametrize("field", sorted(CHANGES))
def test_any_changed_field_breaks_the_token(field: str) -> None:
    i = intent()
    changed = Intent(**{**dict(i), field: CHANGES[field]})
    assert changed.payload_hash != i.payload_hash
    assert code_of(f"{token_of(i)}.s0", changed) is TokenErrorCode.PROPOSAL_MISMATCH


def test_a_close_token_is_for_one_position() -> None:
    a = close()
    b = Intent(**{**dict(a), "position_id": "pos-2"})
    c = Intent(**{**dict(a), "action": "open", "position_id": None, "window": "w"})
    for other in (b, c):
        assert code_of(f"{token_of(a)}.s0", other, limit_price=D("0.40")) is (
            TokenErrorCode.PROPOSAL_MISMATCH
        )


def test_the_gate_answer_is_not_part_of_what_is_signed() -> None:
    i = intent()
    stopped = Intent(**{**dict(i), "outcome": "blocked", "blockers": [Blocker(source="limit",
                     code="max_loss")]})  # fmt: skip
    assert stopped.payload_hash == i.payload_hash
    assert code_of(f"{token_of(i)}.s0", stopped) is TokenErrorCode.BAD_PAYLOAD


# --- the order -------------------------------------------------------------------------------


def test_the_order_is_the_intents_legs_quantity_and_price() -> None:
    order = intent_order(intent())
    legs = {(x.symbol, x.side, x.ratio_qty) for x in order.legs}
    assert legs == {(LP, "buy", 1), (SP, "sell", 1)}
    assert (order.qty, order.limit_price) == (2, D("-0.85"))
    assert intent_order(intent(), PRICE).limit_price == PRICE


# --- issue -----------------------------------------------------------------------------------


def _refuses(i: Intent, why: TokenErrorCode, decision: GateDecision | None = None) -> None:
    decision = decision or GateDecision(proposal_hash=i.payload_hash, passed=True)
    with pytest.raises(TokenError) as e:
        issue_intent_token(decision, i, secret=SECRET, now=NOW)
    assert e.value.code is why


def test_a_refusal_gets_no_token() -> None:
    i = intent()
    no = GateDecision(proposal_hash=i.payload_hash, passed=False, violations=["x"])
    assert issue_intent_token(no, i, secret=SECRET, now=NOW) == no
    _refuses(i, TokenErrorCode.NOT_PASSED, no.model_copy(update={"passed": True}))


def test_only_an_order_of_this_payload_gets_a_token() -> None:
    i = intent()
    _refuses(i, TokenErrorCode.PROPOSAL_MISMATCH, GateDecision(proposal_hash="0" * 64, passed=True))
    _refuses(intent(kind="shadow"), TokenErrorCode.BAD_PAYLOAD)
    _refuses(intent(outcome="skipped", reason="missed"), TokenErrorCode.BAD_PAYLOAD)
    _refuses(i.model_copy(update={"band": None}), TokenErrorCode.BAD_PAYLOAD)
    _refuses(intent(expires_at=NOW), TokenErrorCode.BAD_EXPIRY)


def test_a_strategy_id_that_does_not_fit_in_an_order_id_is_refused() -> None:
    longest = "s" * (MAX_STRATEGY_CODE - len(".v1"))
    assert len(intent_order_id(token_of(intent(strategy_id=longest)), 9)) <= 128 - len("test.")
    for bad in (longest + "s", "S1", "s1.v2", "s 1", "1"):
        _refuses(intent(strategy_id=bad), TokenErrorCode.BAD_PAYLOAD)


# --- verify ----------------------------------------------------------------------------------


def test_every_step_of_the_band_verifies_and_nothing_past_it() -> None:
    i = intent()
    token = token_of(i)
    for step, price in enumerate(i.band.ladder(D("0.01")) if i.band else []):
        order_id = intent_order_id(token, step)
        assert check(order_id, i, limit_price=price) == (IntentToken.parse(token), step)
        assert strategy_of(order_id) == "s1.v1"
    assert code_of(f"{token}.s4", i) is TokenErrorCode.BAD_STEP
    for price in (D("-0.86"), D("-0.75")):
        assert code_of(f"{token}.s0", i, limit_price=price) is TokenErrorCode.OUT_OF_BAND


def test_expiry_and_secret_are_checked() -> None:
    i = intent()
    order_id = f"{token_of(i)}.s0"
    assert check(order_id, i, now=NOW + dt.timedelta(minutes=9, seconds=59))[1] == 0
    assert code_of(order_id, i, now=i.expires_at) is TokenErrorCode.EXPIRED
    assert code_of(order_id, i, secret=b"o" * 32) is TokenErrorCode.BAD_SIGNATURE
    swapped = order_id.replace("arc3.s1.v1", "arc3.s2.v1")
    assert code_of(swapped, i) is TokenErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize("bad", [None, "", 7, "arc3", "x" * 129])
def test_a_malformed_id_is_refused(bad: object) -> None:
    assert code_of(bad, intent()) is TokenErrorCode.MALFORMED


def test_a_token_without_its_step_is_no_order_id() -> None:
    i = intent()
    token = token_of(i)
    for bad in (token, f"{token}.s", f"{token}.s10", f"{token}.s0\n", f"{token}.s\u0661"):
        assert code_of(bad, i) is TokenErrorCode.MALFORMED
        assert strategy_of(bad) is None
    with pytest.raises(TokenError, match="arc3 format"):
        intent_order_id(f"{token}.s0", 0)


@given(text=st.text(max_size=130))
def test_random_text_never_verifies(text: str) -> None:
    with pytest.raises(TokenError):
        check(text, intent())
    with pytest.raises(TokenError):
        check(f"arc3.{text}", intent())


# --- old and new never mix -------------------------------------------------------------------


def _old(i: Intent, *, band: bool) -> str:
    """An old-format order id for exactly this order, made with the intent's own hash."""
    assert i.band is not None
    passed = GateDecision(proposal_hash=i.payload_hash, passed=True)
    args: dict[str, Any] = {
        "order": intent_order(i), "secret": SECRET, "expires_at": NOW + 10 * MIN, "now": NOW,
    }  # fmt: skip
    if band:
        return f"{mint_band(i.payload_hash, passed, band=i.band, **args)}.s0"
    return mint(i.payload_hash, passed, **args)


def test_an_old_token_cannot_approve_an_intent_nor_the_reverse() -> None:
    i = intent()
    order: OrderPayload = intent_order(i)
    for old in (_old(i, band=False), _old(i, band=True)):
        assert verify_client_order_id(old, secret=SECRET, now=NOW, order=order)[1] == 0
        assert code_of(old, i, limit_price=D("-0.85")) is TokenErrorCode.MALFORMED
        assert strategy_of(old) is None and not is_intent_token(old)
    new = token_of(i)
    assert is_intent_token(new)
    for order_id in (new, f"{new}.s0"):
        with pytest.raises(TokenError):
            verify_client_order_id(order_id, secret=SECRET, now=NOW, order=order)
        with pytest.raises(TokenError):
            parse_any(order_id)


def test_the_tool_hook_refuses_an_engine_order() -> None:
    """Only ``submit()`` can check an intent, so an agent's own call never passes."""
    args = {
        "qty": "2", "type": "limit", "time_in_force": "day", "limit_price": "-0.85",
        "order_class": "mleg", "client_order_id": f"{token_of(intent())}.s0",
        "legs": [{"symbol": SP, "side": "sell", "ratio_qty": "1"},
                 {"symbol": LP, "side": "buy", "ratio_qty": "1"}],
    }  # fmt: skip
    tool = "mcp__alpaca__place_option_order"
    assert not check_tool_call(tool, args, secret=SECRET, now=NOW).allow
    args["client_order_id"] = _old(intent(), band=True)
    assert check_tool_call(tool, args, secret=SECRET, now=NOW).allow  # the call itself was fine


# --- the intent refuses what cannot be an order ----------------------------------------------


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"band": None}, "price band"),
        ({"expires_at": None}, "price band and expiry"),
        ({"expires_at": NOW - dt.timedelta(minutes=2)}, "expires before"),
        ({"quotes": QUOTES[:1]}, "every leg needs a quote"),
        ({"legs": (OPEN_LEGS[0], Leg(occ_symbol=LP, side=LegIntent.SHORT))}, "one leg only"),
        ({"thesis": "cheap vol"}, "extra"),
        ({"ev": 1}, "extra"),
    ],
)
def test_an_incomplete_intent_is_refused(change: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        intent(**change)


def test_a_shadow_intent_needs_no_band() -> None:
    quotes = (*QUOTES, LegQuote(occ_symbol="SPY", bid=None, ask=None, at=NOW))
    assert intent(kind="shadow", band=None, expires_at=None, quotes=quotes).payload_hash
