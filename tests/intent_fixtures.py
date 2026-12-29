"""Engine intents for tests (E34.7): the 565/570 SPY put spread of the submit tests."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal as D
from typing import Any

from arc.engine_store.models import Intent, Leg, LegQuote, Position
from arc.gate.band import PriceBand
from arc.gate.intent_token import issue_intent_token
from arc.models import GateDecision, LegIntent
from arc.structures import format_occ
from arc.utils.calendar import ET

NOW = dt.datetime(2026, 10, 9, 10, 0, tzinfo=ET)
EXP = dt.date(2026, 11, 20)
LP = format_occ("SPY", EXP, "put", 565)
SP = format_occ("SPY", EXP, "put", 570)
SECRET = b"s" * 32
STAMP: dict[str, Any] = {"strategy_id": "s1", "strategy_version": 1, "strategy_hash": "h1"}
OPEN_LEGS = (Leg(occ_symbol=LP, side=LegIntent.LONG), Leg(occ_symbol=SP, side=LegIntent.SHORT))
CLOSE_LEGS = (Leg(occ_symbol=LP, side=LegIntent.SHORT), Leg(occ_symbol=SP, side=LegIntent.LONG))
QUOTES = (
    LegQuote(occ_symbol=LP, bid=D("1.20"), ask=D("1.30"), at=NOW),
    LegQuote(occ_symbol=SP, bid=D("2.05"), ask=D("2.15"), at=NOW),
)


def intent(**kw: Any) -> Intent:
    """A fired paper open for two spreads. Each call is a new intent, with its own id."""
    base = {
        **STAMP, "kind": "paper", "action": "open", "window": "2026-W41", "outcome": "fired",
        "legs": OPEN_LEGS, "quotes": QUOTES, "qty": 2, "created_at": NOW - dt.timedelta(minutes=2),
        "band": PriceBand(lo=D("-0.85"), hi=D("-0.76"), max_steps=3),
        "expires_at": NOW + dt.timedelta(minutes=10),
    }  # fmt: skip
    return Intent(**{**base, **kw})


def position(**kw: Any) -> Position:
    """The two spreads :func:`intent` opens, still held."""
    base = {
        **STAMP, "id": "pos-1", "kind": "paper", "intent_id": "open-1", "legs": OPEN_LEGS,
        "qty": 2, "entry_price": D("-0.85"), "settlement": "flat_by", "expiry": EXP,
        "opened_at": NOW - dt.timedelta(days=1),
    }  # fmt: skip
    return Position(**{**base, **kw})


def close(**kw: Any) -> Intent:
    """The close of :func:`position`, in full."""
    base: dict[str, Any] = {
        "action": "close", "window": None, "position_id": "pos-1", "legs": CLOSE_LEGS,
        "band": PriceBand(lo=D("0.40"), hi=D("0.50"), max_steps=2),
    }  # fmt: skip
    return intent(**{**base, **kw})


def signed(i: Intent, *, now: dt.datetime = NOW, secret: bytes = SECRET) -> GateDecision:
    passed = GateDecision(proposal_hash=i.payload_hash, passed=True)
    return issue_intent_token(passed, i, secret=secret, now=now)
