"""Gate token for an order of the rules engine (E34.7): ``arc3``.

:mod:`arc.gate.token` signs a *proposal*, which names no strategy. An engine order is an
:class:`arc.engine_store.models.Intent`, and its token is::

    arc3.<strategy id>.v<version>.<payload hash prefix>.<signature>

- ``payload hash prefix``: first 16 bytes of ``Intent.payload_hash``, base64url. That hash
  covers strategy, version, intent id, legs, quantity, quotes, price band and expiry, so the
  token repeats none of the last five: change one and the token no longer fits.
- ``signature``: base64url(HMAC-SHA256(secret, everything before the last dot)).

One token authorises ``band.max_steps + 1`` attempts. Attempt ``k`` is sent with
``client_order_id = <token>.s<k>``: the broker shows which strategy an order belongs to, and
rejects a second use.

The formats never stand in for each other: each parser refuses the other's token, and the
hashes are taken over different documents. The ``pre_tool_call`` hook knows no intents, so it
refuses every ``arc3`` id. Pure, like the rest of the gate: the caller passes ``now`` and the
secret.
"""

from __future__ import annotations

import hmac
import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from arc.gate.token import (
    _MAX_ID,
    OrderPayload,
    TokenError,
    TokenErrorCode,
    _check_aware,
    _check_secret,
    _hash_prefix,
    _sign,
    client_order_id,
)
from arc.models import LegIntent

if TYPE_CHECKING:
    import datetime as dt
    from decimal import Decimal

    from arc.engine_store.models import Intent
    from arc.gate.band import PriceBand
    from arc.models import GateDecision

__all__ = [
    "INTENT_TOKEN_VERSION",
    "MAX_STRATEGY_CODE",
    "IntentToken",
    "intent_order",
    "intent_order_id",
    "is_intent_token",
    "issue_intent_token",
    "strategy_of",
    "verify_intent_order_id",
]

INTENT_TOKEN_VERSION = "arc3"
#: Longest ``<id>.v<version>``. Leaves room for the step and the integration tests' prefix.
MAX_STRATEGY_CODE = 40

_CODE = r"[a-z][a-z0-9-]*\.v[1-9][0-9]*"  # the ids arc.strategies.files allows
_TOKEN = rf"arc3\.(?P<code>{_CODE})\.(?P<hash>[A-Za-z0-9_-]{{22}})\.(?P<sig>[A-Za-z0-9_-]{{43}})"
_TOKEN_RE = re.compile(_TOKEN, re.ASCII)
_ORDER_ID_RE = re.compile(rf"(?P<token>{_TOKEN})\.s(?P<step>[0-9])", re.ASCII)


class IntentToken(BaseModel):
    """Parsed ``arc3`` token. ``encode()`` is what the gate decision stores."""

    model_config = ConfigDict(frozen=True)

    version: Literal["arc3"] = INTENT_TOKEN_VERSION
    strategy_code: str
    payload_prefix: str
    signature: str

    @property
    def body(self) -> str:
        return f"{self.version}.{self.strategy_code}.{self.payload_prefix}"

    def encode(self) -> str:
        return f"{self.body}.{self.signature}"

    @classmethod
    def parse(cls, token: str) -> IntentToken:
        m = _TOKEN_RE.fullmatch(token)
        if m is None:
            raise TokenError(TokenErrorCode.MALFORMED, "token does not match arc3 format")
        return cls(strategy_code=m["code"], payload_prefix=m["hash"], signature=m["sig"])


def is_intent_token(token: str) -> bool:
    return token.startswith(f"{INTENT_TOKEN_VERSION}.")


def _terms(intent: Intent) -> tuple[PriceBand, dt.datetime]:
    """Band and expiry of an intent that may become an order; refuses any other."""
    if intent.kind == "shadow" or intent.outcome != "fired":
        msg = f"a {intent.outcome} {intent.kind.value} intent is never an order"
        raise TokenError(TokenErrorCode.BAD_PAYLOAD, msg)
    if intent.band is None or intent.expires_at is None:
        raise TokenError(TokenErrorCode.BAD_PAYLOAD, "the intent has no price band or expiry")
    return intent.band, intent.expires_at


def intent_order(intent: Intent, limit_price: Decimal | None = None) -> OrderPayload:
    """The order an intent asks for, at *limit_price* (default: where its band starts)."""
    band, _ = _terms(intent)
    return OrderPayload.from_values(
        [
            (leg.occ_symbol, "buy" if leg.side is LegIntent.LONG else "sell", leg.ratio)
            for leg in intent.legs
        ],
        qty=intent.qty,
        limit_price=band.lo if limit_price is None else limit_price,
    )


def issue_intent_token(
    decision: GateDecision, intent: Intent, *, secret: bytes, now: dt.datetime
) -> GateDecision:
    """*decision* with its token when it passed; a refusal is returned unchanged.

    Raises ``TokenError`` when the decision is for another payload, or when the intent cannot
    be an order: shadow, not fired, expired, or a strategy id that does not fit.
    """
    if not decision.passed:
        return decision
    _check_secret(secret)
    _check_aware(now)
    if decision.violations:
        raise TokenError(TokenErrorCode.NOT_PASSED, "gate decision did not pass")
    if not hmac.compare_digest(decision.proposal_hash.encode(), intent.payload_hash.encode()):
        raise TokenError(TokenErrorCode.PROPOSAL_MISMATCH, "decision is for another payload")
    intent_order(intent)  # more than four legs, or no quantity: never sendable
    _, expires_at = _terms(intent)
    if expires_at.timestamp() <= now.timestamp():
        raise TokenError(TokenErrorCode.BAD_EXPIRY, "expiry is not in the future")
    code = intent.strategy_code
    if len(code) > MAX_STRATEGY_CODE or re.fullmatch(_CODE, code, re.ASCII) is None:
        msg = f"strategy {code!r} does not fit in an order id"
        raise TokenError(TokenErrorCode.BAD_PAYLOAD, msg)
    unsigned = IntentToken(
        strategy_code=code, payload_prefix=_hash_prefix(intent.payload_hash), signature=""
    )
    token = unsigned.model_copy(update={"signature": _sign(secret, unsigned.body)}).encode()
    return decision.model_copy(update={"token": token})


def intent_order_id(token: str, step: int) -> str:
    """The broker id for attempt *step* of an ``arc3`` token."""
    return client_order_id(IntentToken.parse(token).encode(), step)


def verify_intent_order_id(
    order_id: object, *, intent: Intent, limit_price: Decimal, secret: bytes, now: dt.datetime
) -> tuple[IntentToken, int]:
    """Check ``<token>.s<k>`` against the intent and the price it is sent with; fail closed.

    Returns the token and the step.
    """
    _check_secret(secret)
    _check_aware(now)
    m = None
    if isinstance(order_id, str) and len(order_id) <= _MAX_ID:
        m = _ORDER_ID_RE.fullmatch(order_id)
    if m is None:
        raise TokenError(TokenErrorCode.MALFORMED, "order id is not an arc3 token with its step")
    token, step = IntentToken.parse(m["token"]), int(m["step"])
    if not hmac.compare_digest(_sign(secret, token.body).encode(), token.signature.encode()):
        raise TokenError(TokenErrorCode.BAD_SIGNATURE, "signature does not verify")
    band, expires_at = _terms(intent)
    signed_for = f"{token.strategy_code}.{token.payload_prefix}"
    sent = f"{intent.strategy_code}.{_hash_prefix(intent.payload_hash)}"
    if not hmac.compare_digest(signed_for.encode(), sent.encode()):
        raise TokenError(TokenErrorCode.PROPOSAL_MISMATCH, "token is for another payload")
    if now.timestamp() >= expires_at.timestamp():
        raise TokenError(TokenErrorCode.EXPIRED, f"token expired at {expires_at.isoformat()}")
    if not band.contains(limit_price):
        msg = f"limit {limit_price} outside band [{band.lo}, {band.hi}]"
        raise TokenError(TokenErrorCode.OUT_OF_BAND, msg)
    if step > band.max_steps:
        raise TokenError(TokenErrorCode.BAD_STEP, f"step {step} outside 0..{band.max_steps}")
    return token, step


def strategy_of(order_id: str) -> str | None:
    """``s1.v2`` of an engine order's broker id, ``None`` for any other. Not verified."""
    m = _ORDER_ID_RE.fullmatch(order_id)
    return None if m is None else m["code"]
