"""BrokerAdapter protocol — venue-agnostic broker interface.

See docs/archive/2026-12/PLAN.md §2.2 (arc/broker/) and §4 (E1.4).
Only ``arc.execution.submit()`` may call ``submit_mleg``; personas never
call the broker directly.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 — used at runtime in Protocol signatures
from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

#: Broker-id prefix of an order held as a venue trade approval (Robinhood, E29.4).
APPROVAL_PREFIX = "approval:"

# ---------------------------------------------------------------------------
# Data contracts returned by the adapter
# ---------------------------------------------------------------------------


class AccountInfo(BaseModel):
    """Snapshot of the brokerage account."""

    account_id: str
    equity: Decimal
    buying_power: Decimal
    cash: Decimal
    currency: str = "USD"
    options_buying_power: Decimal | None = None
    non_marginable_buying_power: Decimal | None = None
    options_approved_level: int | None = None
    last_equity: Decimal | None = Field(
        None, description="Equity at the previous session close (gate daily-loss basis)"
    )
    sod_equity: Decimal | None = Field(
        None,
        description=(
            "E29.5 (D142): the venue's own start-of-day equity, recorded before the open "
            "or while flat (Robinhood: arc.broker.robinhood.baseline). Preferred over "
            "Arc's prior close; None = the venue has none (Alpaca)."
        ),
    )
    transfers_today: Decimal = Field(
        Decimal(0),
        description=(
            "E29.5 (D142): deposits since Arc's prior close that sod_equity does not "
            "include; added to that close so a transfer never reads as P&L."
        ),
    )


class BrokerPosition(BaseModel):
    """A single position as reported by the broker."""

    symbol: str
    qty: Decimal
    side: str  # "long" | "short"
    market_value: Decimal | None = None
    avg_entry_price: Decimal | None = None
    unrealized_pl: Decimal | None = None
    asset_class: str = "us_option"
    # E5.3a: intraday marks the monitor heartbeat carries for the tower.
    current_price: Decimal | None = Field(None, description="Broker's latest mark per share")
    lastday_price: Decimal | None = Field(None, description="Previous session close per share")
    change_today: Decimal | None = Field(
        None, description="Fractional change vs lastday_price (0.05 = +5%)"
    )


class MlegLeg(BaseModel):
    """One leg of a multi-leg order request."""

    symbol: str = Field(..., description="OCC option symbol")
    side: str = Field(..., description="buy | sell")
    ratio_qty: int = Field(1, ge=1)


class MlegOrder(BaseModel):
    """A multi-leg order to submit to the broker."""

    legs: list[MlegLeg]
    qty: int = Field(1, ge=1, description="Number of spread units (legs scale by ratio_qty)")
    limit_price: Decimal
    time_in_force: str = "day"
    client_order_id: str | None = None
    # E29.4 (D142): Robinhood needs each leg's open/close effect; Arc's orders open or
    # close a whole structure, so one value covers every leg. Alpaca ignores it.
    position_effect: Literal["open", "close"] = "open"


class BrokerOrderStatus(BaseModel):
    """Status of an order as reported by the broker."""

    broker_order_id: str
    client_order_id: str | None = None
    status: str  # new, partially_filled, filled, canceled, expired, rejected, etc.
    filled_qty: Decimal = Decimal("0")
    # Alpaca reports the average unsigned; ``side`` (``buy``/``sell``) signs a
    # simple one-leg order's fill (E6.2f). None on mleg parents / when unknown.
    filled_avg_price: Decimal | None = None
    side: str | None = None
    legs: list[dict] | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None


class BrokerOrderRef(BaseModel):
    """One broker order as listed for the day (D32 order-budget cross-check)."""

    broker_order_id: str
    client_order_id: str | None = None
    status: str = ""
    asset_class: str = ""  # us_option for single-leg option orders; "" on mleg parents
    mleg: bool = False
    submitted_at: dt.datetime | None = None


class Fill(BaseModel):
    """A fill event from the broker."""

    broker_order_id: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    filled_at: dt.datetime
    client_order_id: str | None = Field(
        None, description="The order's client_order_id (``test.`` = an integration-test order)"
    )


class BrokerActivity(BaseModel):
    """A non-trade activity (E11.4, D73): option assignment / exercise / expiry.

    Alpaca NTAs ``OPASN`` / ``OPEXC`` / ``OPEXP`` (each paired with an ``OPTRD``).
    ``symbol`` is the OCC symbol. Read by the reconcile's expiry classifier.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    activity_type: Literal["OPASN", "OPEXC", "OPEXP", "OPTRD"]
    symbol: str
    qty: Decimal = Decimal(0)
    date: dt.date
    price: Decimal | None = None
    status: str = ""
    raw: dict[str, Any] = Field(default_factory=dict)


# Integration-test orders carry this client_order_id prefix (E6.2c). Only the
# tests' broker wrapper adds it; ``arc.execution.submit()`` never does (its ids
# are gate tokens, ``arc1.``/``arc2.``). Reconcile reports a stray fill with it
# as ``fill_test`` instead of ``fill_unknown``.
TEST_CLIENT_ORDER_PREFIX = "test."


# ---------------------------------------------------------------------------
# Venue outcomes that are not an order (E29.4, D142)
# ---------------------------------------------------------------------------


class OrderNotSent(Exception):  # noqa: N818 - an outcome, not a failure of the code
    """``submit_mleg`` answered without creating any order (nothing to cancel or poll).

    *review* is the venue's simulate answer (stored on the attempt).
    """

    def __init__(self, detail: str, *, review: dict[str, Any] | None = None) -> None:
        self.detail = detail
        self.review = review
        super().__init__(detail)


class ShadowOrder(OrderNotSent):
    """The live-order gates are closed: the order was reviewed only (a shadow attempt)."""


class OrderRefusedByVenue(OrderNotSent):
    """The venue's pre-trade checks (or its tick rule) refused the order before placing."""


class MultiLegUnavailable(OrderNotSent):
    """The venue refused a multi-leg order; spreads must be dropped, never legged in."""


class OrderAmbiguous(Exception):  # noqa: N818
    """The place call failed with no answer and no listed order matched: state unknown.

    The venue never sees it again (no retry); opens are halted until it is resolved.
    """


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class BrokerAdapter(Protocol):
    """Venue-agnostic broker interface.

    Methods
    -------
    account()
        Current account snapshot.
    positions()
        All open positions.
    submit_mleg(order)
        Submit a multi-leg options order; returns the broker order id.
    cancel(broker_order_id)
        Cancel an order by broker id.
    order_status(broker_order_id)
        Poll the current status of an order.
    fills(since)
        Return fills since *since*.

    Optional (duck-typed, not part of the protocol so fakes stay small):

    option_orders_since(since) -> list[BrokerOrderRef]
        Every option order (single-leg ``us_option`` or mleg) the broker lists
        since *since*, any status. The D32 order budget cross-checks the local
        count against it; adapters without it are counted locally only.
    order_status_by_client_id(client_order_id) -> BrokerOrderStatus | None
        E11.1 (D71): the order the broker holds under *client_order_id* (any
        status), ``None`` when it has no such order (Alpaca: 404). Raises on a
        transport or other API error. Resolves an unknown submit
        (:mod:`arc.execution.resolve`) and an order with no broker id at
        reconcile. Adapters without it leave such an order unresolved.
    cancel_by_client_id(client_order_id) -> None
        E11.1 (D71): best-effort cancel of the order held under
        *client_order_id* (lookup, then cancel by broker id).
    activities(since, *, types) -> list[BrokerActivity]
        E11.4 (D73): option non-trade activities (``OPASN``/``OPEXC``/``OPEXP``/
        ``OPTRD``) dated on or after *since*. The reconcile classifies an expired
        structure's legs from them; without it the share footprint decides.
    do_not_exercise(occ) -> None
        E11.4 (D73): ask the broker not to auto-exercise the long contract *occ*
        (expiry day only). Only :func:`arc.execution.instructions.do_not_exercise`
        calls it (paper only, guarded, journaled).
    info() -> arc.broker.registry.BrokerInfo
        Venue/env/transport, an account label (never an account id) and
        whether the venue takes multi-leg orders / has a paper mode (E13.11).
    venue: str, env: str (read-only)
        ``"alpaca"``/``"robinhood"`` and ``"paper"``/``"live"`` (E13.11).
    supports_mleg: bool (read-only)
        ``False`` for a single-leg-only venue (Robinhood, D1);
        ``arc.execution.submit()`` then refuses any proposal with more than one
        leg (``RefusalCode.VENUE_SINGLE_LEG_ONLY``). Missing = ``True``.

    Adapters are built by :mod:`arc.broker.registry` (``resolve_broker``), never
    by constructing a venue class in trading code.
    """

    def account(self) -> AccountInfo: ...

    def positions(self) -> list[BrokerPosition]: ...

    def submit_mleg(self, order: MlegOrder) -> str: ...

    def cancel(self, broker_order_id: str) -> None: ...

    def order_status(self, broker_order_id: str) -> BrokerOrderStatus: ...

    def fills(self, since: dt.datetime) -> list[Fill]: ...
