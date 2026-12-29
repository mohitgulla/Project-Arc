"""Row models of the engine's store (E34.5): one per table, unknown fields refused.

A model is what the code reads and writes; :meth:`Row.to_row` and :meth:`Row.from_row` are
the only places that know the column form (UTC text, Decimal text, ``*_json``).
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from decimal import Decimal
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from arc.gate.band import PriceBand  # noqa: TC001 - pydantic field
from arc.models import ApprovalDecision, ApprovalRecord, GateDecision, LegIntent, OrderState
from arc.utils.calendar import ET
from arc.utils.hashing import document_hash
from arc.utils.timestamps import require_aware, to_db

if TYPE_CHECKING:
    import sqlite3

__all__ = [
    "Approval",
    "Blocker",
    "DailyInput",
    "Event",
    "Fill",
    "GateResult",
    "Halt",
    "InputSeen",
    "Intent",
    "Leg",
    "LedgerEntry",
    "LegQuote",
    "Mark",
    "Order",
    "OrderChange",
    "Position",
    "Row",
    "RuleEvent",
    "RuleMinutes",
    "Stage",
    "Strategy",
    "TradeKind",
    "new_id",
]


def _to_et(value: dt.datetime) -> dt.datetime:
    # Through UTC: an ET time in the hour that March skips gets its one real name, so it reads
    # back, and hashes, as it was stored.
    return require_aware(value).astimezone(dt.UTC).astimezone(ET)


Time = Annotated[dt.datetime, AfterValidator(_to_et)]
Text = Annotated[str, StringConstraints(min_length=1)]
Json = dict[str, Any]


class TradeKind(StrEnum):
    """Which book a row belongs to. Every list query must name one."""

    SHADOW = "shadow"
    PAPER = "paper"
    LIVE = "live"


Stage = TradeKind  # a strategy's stage uses the same three words


def new_id() -> str:
    return uuid.uuid4().hex


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


def _column(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return to_db(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Enum):
        return value.value
    return int(value) if isinstance(value, bool) else value


class Row(_Model):
    """A stored row. ``json_fields`` live in a ``<name>_json`` column."""

    table: ClassVar[str]
    json_fields: ClassVar[frozenset[str]] = frozenset()

    def to_row(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        plain = self.model_dump(mode="json", include=set(self.json_fields))
        for name in type(self).model_fields:
            value = getattr(self, name)
            if name not in self.json_fields:
                out[name] = _column(value)
            elif value is None:
                out[f"{name}_json"] = None
            else:
                out[f"{name}_json"] = json.dumps(plain[name], separators=(",", ":"))
        return out

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        data = {k: row[k] for k in row.keys()}  # noqa: SIM118 - a sqlite3.Row iterates values
        for name in cls.json_fields:
            text = data.pop(f"{name}_json")
            data[name] = None if text is None else json.loads(text)
        return cls.model_validate(data)


class _OfStrategy(Row):
    strategy_id: Text
    strategy_version: Annotated[int, Field(ge=1)]
    strategy_hash: Text


class Strategy(_OfStrategy):
    """One frozen version. A stage above shadow needs a named approval."""

    table = "strategies"
    json_fields = frozenset({"spec"})

    spec: Json
    stage: Stage = Stage.SHADOW
    approved_by: Text | None = None
    approved_at: Time | None = None
    registered_at: Time

    @model_validator(mode="after")
    def _approved(self) -> Self:
        if (self.approved_by is None) != (self.approved_at is None):
            msg = "approved_by and approved_at come together"
            raise ValueError(msg)
        if self.stage is not Stage.SHADOW and self.approved_by is None:
            msg = f"stage {self.stage.value} needs an approval"
            raise ValueError(msg)
        return self


class DailyInput(Row):
    """One reading of a daily value: a number, or a date (next Fed or CPI day)."""

    table = "daily_inputs"

    id: int | None = None
    name: Text
    symbol: str = ""
    value: float | None = None
    value_date: dt.date | None = None
    source: Text
    data_at: Time
    fetched_at: Time

    @model_validator(mode="after")
    def _one_value(self) -> Self:
        if (self.value is None) == (self.value_date is None):
            msg = "exactly one of value and value_date"
            raise ValueError(msg)
        return self


class InputSeen(_Model):
    """An input as a rule saw it."""

    name: Text
    value: float | None = None
    source: str | None = None
    at: Time | None = None
    age_s: float | None = None
    status: Text = "ok"


class RuleEvent(_OfStrategy):
    """One check of one rule. ``distance`` is signed: above zero is the passing side."""

    table = "rule_events"
    json_fields = frozenset({"inputs"})

    id: int | None = None
    at: Time
    role: Literal["entry", "exit", "tracked"]
    rule: Text
    position_id: Text | None = None
    result: Literal["pass", "fail", "unknown"]
    reason: Text | None = None
    value: float | None = None
    threshold: float | None = None
    distance: float | None = None
    changed: bool = False
    only_blocker: bool = False
    inputs: tuple[InputSeen, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.result == "unknown" and self.reason is None:
            msg = "an unknown result needs a reason"
            raise ValueError(msg)
        if (self.role == "exit") != (self.position_id is not None):
            msg = "exit rules, and only exit rules, name a position"
            raise ValueError(msg)
        if self.only_blocker and (self.role != "entry" or self.result == "pass"):
            msg = "only an entry rule that did not pass can be the only blocker"
            raise ValueError(msg)
        return self


class RuleMinutes(_OfStrategy):
    """How often a rule passed, failed or was unknown in one session."""

    table = "rule_minutes"

    session: dt.date
    role: Literal["entry", "exit", "tracked"]
    rule: Text
    passed: int = 0
    failed: int = 0
    unknown: int = 0
    only_blocker: int = 0


class Leg(_Model):
    occ_symbol: Text
    side: LegIntent
    ratio: Annotated[int, Field(ge=1)] = 1


class LegQuote(_Model):
    """A leg's quote. ``bid`` is None when nobody bids."""

    occ_symbol: Text
    bid: Annotated[Decimal, Field(ge=0)] | None
    ask: Annotated[Decimal, Field(ge=0)] | None
    bid_size: int | None = None
    ask_size: int | None = None
    at: Time


class Blocker(_Model):
    """What stood in the way, and of which sort: a strategy rule, a gate limit, or the
    account's state (a halt). The three are never merged."""

    source: Literal["rule", "limit", "account"]
    code: Text
    detail: str = ""


class Intent(_OfStrategy):
    """A planned open or close, and the order contract of the engine (E34.7).

    For opens: exactly one per strategy, kind and entry window. A close names the position it
    reduces (:meth:`Position.close_problem`).

    **Signed.** The gate token and the approval are for :attr:`payload_hash`, which covers
    every field except ``outcome`` and ``blockers``: those record the gate's own answer, so
    they are only known after it. ``arc.execution.submit()`` checks the outcome itself. Two
    strategies with the same legs differ in strategy and id, so their hashes differ. A field
    added later must be optional and ``None`` when absent: ``None`` is left out of the hash.
    """

    table = "intents"
    json_fields = frozenset({"band", "blockers", "legs", "quotes", "rule_events"})
    unsigned: ClassVar[frozenset[str]] = frozenset({"outcome", "blockers"})

    id: Text = Field(default_factory=new_id)
    kind: TradeKind
    action: Literal["open", "close"]
    window: Text | None = None
    position_id: Text | None = None
    outcome: Literal["fired", "blocked", "skipped"]
    blockers: tuple[Blocker, ...] = ()
    reason: Text | None = None
    legs: tuple[Leg, ...] = ()
    quotes: tuple[LegQuote, ...] = ()
    qty: Annotated[int, Field(ge=1)] | None = None
    created_at: Time
    rule_events: tuple[int, ...] = ()  # ids of the checks behind it; empty when no rule was
    band: PriceBand | None = None  # limit prices per share, a credit is negative
    expires_at: Time | None = None  # no order is sent from this moment on

    @property
    def only_blocker(self) -> str | None:
        """The rule that blocked it alone, if one did."""
        return self.blockers[0].code if len(self.blockers) == 1 else None

    @property
    def strategy_code(self) -> str:
        """``s1.v2``: carried by every broker order, so it can be traced back."""
        return f"{self.strategy_id}.v{self.strategy_version}"

    @property
    def payload_hash(self) -> str:
        """SHA-256 over everything that is signed."""
        signed = self.model_dump(mode="json", exclude=set(self.unsigned), exclude_none=True)
        return document_hash(signed)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        symbols = {leg.occ_symbol for leg in self.legs}
        problems = {
            "an open names its window, a close does not": (self.action == "open")
            != (self.window is not None),
            "a close names its position, an open does not": (self.action == "close")
            != (self.position_id is not None),
            "a skipped intent needs a reason": self.outcome == "skipped" and self.reason is None,
            "legs, quotes and qty are missing": self.outcome != "skipped"
            and not (self.legs and self.quotes and self.qty),
            "blockers belong to a blocked intent": (self.outcome == "blocked")
            != bool(self.blockers),
            "a contract appears in one leg only": len(symbols) != len(self.legs),
            "every leg needs a quote": self.outcome != "skipped"
            and not symbols <= {q.occ_symbol for q in self.quotes},
            "a fired paper or live intent needs its price band and expiry": self.outcome == "fired"
            and self.kind is not TradeKind.SHADOW
            and (self.band is None or self.expires_at is None),
            # instants, not ET wall clocks: those repeat an hour in November
            "it expires before it was made": self.expires_at is not None
            and self.expires_at.timestamp() <= self.created_at.timestamp(),
        }
        if bad := [text for text, wrong in problems.items() if wrong]:
            raise ValueError("; ".join(bad))
        return self


class _OfIntent(Row):
    id: Text = Field(default_factory=new_id)
    intent_id: Text
    kind: TradeKind


class GateResult(_OfIntent):
    """What the gate said about one payload. A shadow trade is judged but gets no token."""

    table = "gate_decisions"
    json_fields = frozenset({"violations", "inputs"})

    payload_hash: Text
    passed: bool
    violations: tuple[Blocker, ...] = ()
    token: Text | None = None
    inputs: Json = Field(default_factory=dict)
    at: Time

    @model_validator(mode="after")
    def _token(self) -> Self:
        if self.token is not None and (not self.passed or self.kind is TradeKind.SHADOW):
            msg = "only a passed paper or live decision carries a token"
            raise ValueError(msg)
        if self.passed == bool(self.violations):
            msg = "a refusal names its violations, a pass has none"
            raise ValueError(msg)
        return self

    def decision(self) -> GateDecision:
        """The form ``arc.execution.submit()`` takes."""
        return GateDecision(
            proposal_hash=self.payload_hash,
            passed=self.passed,
            violations=[f"{b.code}: {b.detail}" for b in self.violations],
            token=self.token,
        )


class Approval(_OfIntent):
    table = "approvals"

    kind: Literal[TradeKind.PAPER, TradeKind.LIVE]
    payload_hash: Text
    decision: ApprovalDecision
    approver: Text
    via: Literal["button", "standing", "timeout"]
    at: Time

    def record(self) -> ApprovalRecord:
        """The form ``arc.execution.submit()`` takes. No Slack message is named."""
        return ApprovalRecord(
            proposal_hash=self.payload_hash,
            slack_user=self.approver,
            slack_ts="",
            decision=self.decision,
            at=self.at,
        )


class Order(_OfStrategy):
    """A real order. It can only be stored with a passed gate decision and an approval for
    the same intent and payload hash, so it starts at ``approved``."""

    table = "orders"

    id: Text = Field(default_factory=new_id)
    kind: Literal[TradeKind.PAPER, TradeKind.LIVE]
    intent_id: Text
    gate_decision_id: Text
    approval_id: Text
    payload_hash: Text
    step: Annotated[int, Field(ge=0)] = 0
    client_order_id: Text
    broker_order_id: Text | None = None
    limit_price: Decimal
    qty: Annotated[int, Field(ge=1)]
    state: OrderState = OrderState.APPROVED
    created_at: Time
    updated_at: Time


class OrderChange(Row):
    table = "order_events"
    json_fields = frozenset({"detail"})

    id: int | None = None
    order_id: Text
    from_state: OrderState
    to_state: OrderState
    actor: Text
    detail: Json = Field(default_factory=dict)
    at: Time


class Fill(_OfIntent):
    """One leg filled. ``price`` is the broker's, or in shadow the strategy's own model."""

    table = "fills"
    json_fields = frozenset({"quote"})

    order_id: Text | None = None
    broker_ref: Text | None = None
    occ_symbol: Text
    side: Literal["buy", "sell"]
    qty: Annotated[int, Field(ge=1)]
    price: Decimal
    price_mid: Decimal | None = None
    price_25: Decimal | None = None
    price_50: Decimal | None = None
    fee: Decimal = Decimal(0)
    quote: LegQuote | None = None
    at: Time

    @model_validator(mode="after")
    def _shadow_or_real(self) -> Self:
        real = self.kind is not TradeKind.SHADOW
        if real != (self.order_id is not None) or real != (self.broker_ref is not None):
            msg = "a real fill has an order and a broker reference, a shadow fill has neither"
            raise ValueError(msg)
        if not real and None in (self.price_mid, self.price_25, self.price_50, self.quote):
            msg = "a shadow fill needs its quote and all three prices"
            raise ValueError(msg)
        return self


class Position(_OfStrategy):
    """Recorded once its open is complete; from then on ``qty`` only goes down."""

    table = "positions"
    json_fields = frozenset({"legs"})

    id: Text = Field(default_factory=new_id)
    kind: TradeKind
    intent_id: Text
    legs: Annotated[tuple[Leg, ...], Field(min_length=1)]
    qty: Annotated[int, Field(ge=0)]
    entry_price: Decimal
    settlement: Literal["flat_by", "cash_settle"]
    expiry: dt.date
    opened_at: Time
    closed_at: Time | None = None
    exit_reason: Text | None = None

    def close_problem(self, intent: Intent) -> str | None:
        """Why *intent* would do anything but reduce this position; ``None`` when it is fine."""
        flip = {LegIntent.LONG: LegIntent.SHORT, LegIntent.SHORT: LegIntent.LONG}
        stamp = ("kind", "strategy_id", "strategy_version", "strategy_hash")
        if intent.action != "close" or intent.position_id != self.id:
            return f"the intent does not close position {self.id}"
        if any(getattr(intent, f) != getattr(self, f) for f in stamp):
            return f"position {self.id} belongs to another strategy version or book"
        if self.closed_at is not None:
            return f"position {self.id} is closed"
        if {(x.occ_symbol, x.side, x.ratio) for x in intent.legs} != {
            (x.occ_symbol, flip[x.side], x.ratio) for x in self.legs
        }:
            return f"the legs are not the reverse of position {self.id}"
        if intent.qty is None or intent.qty > self.qty:
            return f"cannot close {intent.qty} of {self.qty}"
        return None


class Mark(Row):
    table = "marks"

    id: int | None = None
    position_id: Text
    kind: TradeKind
    at: Time
    daily: bool = False
    bid: Decimal
    ask: Decimal
    mid: Decimal
    pnl: Decimal
    underlying: Decimal | None = None


class LedgerEntry(_OfStrategy):
    """A signed cash or contract move. ``ref`` names its cause, which is booked once."""

    table = "ledger"

    id: int | None = None
    kind: TradeKind
    entry: Literal["deposit", "trade", "fee", "settlement", "adjustment"]
    cash: Decimal = Decimal(0)
    occ_symbol: Text | None = None
    contracts: int = 0
    position_id: Text | None = None
    ref: Text
    at: Time


class Halt(Row):
    """A halt. ``origin_id`` is the audit store's id of a copied one."""

    table = "halts"

    id: Text = Field(default_factory=new_id)
    at: Time
    cleared_at: Time | None = None
    reason: str
    actor: Text
    run_id: str | None = None
    cleared_by: Text | None = None
    kind: Literal["manual", "daily_loss"] = "manual"
    session_date: dt.date | None = None
    scope: Literal["all", "opens"]
    origin_id: Text | None = None


class Event(Row):
    table = "events"
    json_fields = frozenset({"data"})

    id: int | None = None
    at: Time
    type: Text
    severity: Literal["info", "warning", "failed"] = "info"
    message: str = ""
    data: Json = Field(default_factory=dict)
