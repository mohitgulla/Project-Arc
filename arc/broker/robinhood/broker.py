"""``RobinhoodBroker``: the ``robinhood/live/mcp`` adapter (E29.4, PLAN D142).

A :class:`~arc.broker.base.BrokerAdapter` over the allow-listed Robinhood MCP
client. Only :func:`arc.execution.submit` calls :meth:`RobinhoodBroker.submit_mleg`
(gate token + approval checked there); this module adds the venue rails:

* **Review before place, always.** Every attempt runs ``review_option_order`` first;
  the answer (collateral, fees, ``order_checks``, approval flag) is stored on the
  attempt's intent row. A non-empty ``order_checks`` refuses the order
  (:class:`~arc.broker.base.OrderRefusedByVenue`); a venue that refuses a spread
  raises :class:`~arc.broker.base.MultiLegUnavailable` (never legged in).
* **Date lock + owner switch.** Unless :func:`~arc.broker.robinhood.live_orders_block`
  is ``None`` at the injected *now* (on or after
  :data:`~arc.broker.robinhood.LIVE_ORDERS_NOT_BEFORE` **and** the store-only
  ``live.orders_enabled`` is on), the review is the whole attempt: it is recorded
  as a ``shadow`` intent and :class:`~arc.broker.base.ShadowOrder` is raised, so
  no order exists. :meth:`McpClient.call_write` re-checks both before any place.
* **Intent before place.** The ``robinhood_order_intents`` row (keyed by the
  attempt's client order id, sent as ``ref_id``) is committed before the review;
  an id already present is never sent again.
* **No retry of a place.** The intent is committed as ``placing`` right before the
  place is sent. Only an explicit answer (tool error / JSON-RPC error) or a refusal
  raised before any I/O is a refusal; after anything else (lost, truncated or
  unreadable answer) the place is ``ambiguous``: the adapter lists orders
  (``ref_id``) and pending approvals once and adopts the one match, else marks the
  intent ``unknown`` and raises :class:`~arc.broker.base.OrderAmbiguous` (the ladder
  halts opens).
* **An unresolved place is never "absent" (E29.4a).** A row left ``placing`` (the
  process died), ``ambiguous`` or ``unknown`` is looked up again by
  :meth:`RobinhoodBroker.order_status_by_client_id`; without exactly one match it
  halts opens and raises instead of answering ``None``.
* **Trade approvals.** A place that needs in-app approval answers with an
  ``approval_id``; the broker id is then ``approval:<id>``. A pending approval is
  status ``pending_approval`` (open in the order budget, the ladder and reconcile);
  approved → the order Robinhood placed under ``ref_id == approval_id``; declined or
  expired → ``cancelled`` / ``expired``. Cancelling a pending approval declines it,
  and only Arc's own (one bound to an intent row).

Prices are per share, debit > 0 / credit < 0 (Arc's sign); Robinhood gets the
unsigned net price plus ``direction``. Limit orders only.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, Protocol

import structlog

from arc.broker.base import (
    APPROVAL_PREFIX,
    AccountInfo,
    BrokerOrderRef,
    BrokerOrderStatus,
    BrokerPosition,
    Fill,
    MlegOrder,
    MultiLegUnavailable,
    OrderAmbiguous,
    OrderRefusedByVenue,
    ShadowOrder,
)
from arc.broker.robinhood import LiveOrdersLocked, live_orders_block
from arc.broker.robinhood.account import AccountPinError
from arc.broker.robinhood.intents import UNRESOLVED_STATES, IntentRepo, IntentRow
from arc.broker.robinhood.mcp_client import McpError, ToolCallError
from arc.broker.robinhood.tools import ToolArgumentsError, ToolNotAllowed

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from arc.broker.registry import BrokerInfo, BrokerSpec
    from arc.data.robinhood import InstrumentMap, InstrumentRecord

__all__ = [
    "APPROVAL_PREFIX",
    "RH_ORDER_STATUS",
    "RobinhoodBroker",
    "RobinhoodCaller",
    "check_tick",
]

log = structlog.get_logger(__name__)

#: Robinhood order ``state`` → the status vocabulary the ladder/reconcile use.
RH_ORDER_STATUS: dict[str, str] = {
    "queued": "new",
    "unconfirmed": "new",
    "confirmed": "accepted",
    "partially_filled": "partially_filled",
    "filled": "filled",
    "cancelled": "cancelled",
    "rejected": "rejected",
    "failed": "rejected",
    "voided": "cancelled",
    "pending_cancelled": "pending_cancel",
}

#: Trade-approval ``state`` → status (approved ones resolve to their order).
_APPROVAL_STATUS: dict[str, str] = {
    "APPROVAL_STATE_PENDING": "pending_approval",
    "APPROVAL_STATE_DECLINED": "cancelled",  # owner update: declined in the app = a cancel
    "APPROVAL_STATE_EXPIRED": "expired",
}
_APPROVED = {"APPROVAL_STATE_APPROVED", "APPROVAL_STATE_AUTO_APPROVED"}

_MULTI_LEG_REFUSAL = re.compile(r"multi[\s_-]?leg|spread|strateg", re.IGNORECASE)
#: The only place failures that prove no order exists: an explicit venue answer, or a
#: refusal raised before any I/O. Everything else is ambiguous (fail closed, E29.4a).
_PLACE_REFUSALS = (McpError, ToolCallError, ToolNotAllowed, ToolArgumentsError, AccountPinError)
_ACTOR = "arc:robinhood"
_PAGES = 20
_ADOPT_WINDOW = dt.timedelta(minutes=5)


class RobinhoodCaller(Protocol):
    """The slice of :class:`~arc.broker.robinhood.mcp_client.McpClient` the adapter uses."""

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...

    def call_write(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        now: dt.datetime,
        orders_enabled: bool,
    ) -> Any: ...


def _data(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        inner = payload.get("data", payload)
        return inner if isinstance(inner, dict) else {}
    return {}


def _dec(v: object) -> Decimal | None:
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        return Decimal(str(v))
    except InvalidOperation:
        return None


def _time(v: object) -> dt.datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        t = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


def _bound_id(row: IntentRow) -> str | None:
    """The broker id *row* is bound to (order, else pending approval), if any."""
    if row.order_id:
        return row.order_id
    return APPROVAL_PREFIX + row.approval_id if row.approval_id else None


def _scrub(node: Any) -> Any:
    """*node* without any ``account_number`` key (the review echoes it under
    ``collateral``; it is never stored or logged, D142)."""
    if isinstance(node, dict):
        return {k: _scrub(v) for k, v in node.items() if k != "account_number"}
    if isinstance(node, list):
        return [_scrub(v) for v in node]
    return node


def _option_ids(node: Any) -> set[str]:
    """Every ``option_id`` value anywhere under *node* (approval proposed orders)."""
    out: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "option_id" and isinstance(v, str):
                out.add(v)
            else:
                out |= _option_ids(v)
    elif isinstance(node, list):
        for v in node:
            out |= _option_ids(v)
    return out


def check_tick(limit: Decimal, records: Iterable[InstrumentRecord]) -> str | None:
    """Why *limit* is off Robinhood's tick for these legs (``None`` = on the tick). Pure.

    Each instrument's ``min_ticks`` gives ``below_tick`` under ``cutoff_price`` and
    ``above_tick`` at or over it, judged on the unsigned net price; the coarsest
    leg's tick applies. A leg without ``min_ticks`` imposes nothing beyond $0.01.
    """
    price = abs(limit)
    tick = Decimal("0.01")
    for rec in records:
        mt = rec.min_ticks or {}
        cutoff = _dec(mt.get("cutoff_price"))
        below, above = _dec(mt.get("below_tick")), _dec(mt.get("above_tick"))
        leg_tick = above if cutoff is not None and price >= cutoff else below
        if leg_tick is not None and leg_tick > tick:
            tick = leg_tick
    if price % tick != 0:
        return f"limit {price} is off Robinhood's {tick} tick"
    return None


class RobinhoodBroker:
    """``robinhood/live/mcp`` (module doc). All I/O goes through *client*.

    *conn*: the live store (``robinhood_order_intents``). *instruments*: the
    OCC ↔ UUID map (E29.3). *now*: the clock (ET-aware; tests inject it).
    *orders_enabled*: reads the owner's ``live.orders_enabled`` switch on every
    attempt (store-only, D142). *multi_leg*: ``False`` makes every spread raise
    :class:`MultiLegUnavailable` before any I/O.
    """

    venue = "robinhood"
    env = "live"
    supports_paper = False  # D1: Robinhood has no paper mode

    def __init__(
        self,
        client: RobinhoodCaller,
        *,
        conn: sqlite3.Connection,
        instruments: InstrumentMap,
        now: Callable[[], dt.datetime],
        orders_enabled: Callable[[], bool],
        spec: BrokerSpec | None = None,
        account_label: str = "live",
        multi_leg: bool = True,
    ) -> None:
        self.client = client
        self.conn = conn
        self.intents = IntentRepo(conn)
        self.instruments = instruments
        self.now = now
        self.orders_enabled = orders_enabled
        self._spec = spec
        self.account_label = account_label
        self.multi_leg = multi_leg

    # E29.2: review accepted singles, verticals and a 4-leg IC atomically.
    @property
    def supports_mleg(self) -> bool:
        return self.multi_leg

    def info(self) -> BrokerInfo:
        from arc.broker.registry import BrokerInfo, BrokerSpec

        spec = self._spec or BrokerSpec(venue="robinhood", env="live", transport="mcp")
        return BrokerInfo(
            spec=spec,
            account_label=self.account_label,
            supports_mleg=self.supports_mleg,
            supports_paper=False,
        )

    # -- instruments -------------------------------------------------------------

    def _record(self, occ: str) -> InstrumentRecord | None:
        rec = self.instruments.get(occ)
        if rec is not None:
            return rec
        from arc.data.robinhood import record_from_instrument
        from arc.structures.occ import parse_occ

        leg = parse_occ(occ)
        rows = _data(
            self.client.call(
                "get_option_instruments",
                {
                    "chain_symbol": leg.root,
                    "expiration_dates": leg.expiration.isoformat(),
                    "strike_price": f"{leg.strike:.4f}",
                    "type": "call" if leg.kind.value == "c" else "put",
                    "state": "active",
                },
            )
        ).get("instruments")
        recs = []
        for r in rows or []:
            try:
                recs.append(record_from_instrument(r, self.now()))
            except (KeyError, ValueError, TypeError):
                continue
        recs = [r for r in recs if r.occ_symbol == leg.format()]
        self.instruments.put(recs)
        return recs[0] if recs else None

    def _occ(self, instrument_id: str | None) -> str:
        if not instrument_id:
            return ""
        occ = self.instruments.occ_of(instrument_id)
        if occ is not None:
            return occ
        from arc.data.robinhood import record_from_instrument

        rows = _data(self.client.call("get_option_instruments", {"ids": instrument_id})).get(
            "instruments"
        )
        for r in rows or []:
            try:
                rec = record_from_instrument(r, self.now())
            except (KeyError, ValueError, TypeError):
                continue
            self.instruments.put([rec])
            if rec.instrument_id == instrument_id:
                return rec.occ_symbol
        return instrument_id  # unresolved: reconcile reports the raw UUID

    # -- account / positions ---------------------------------------------------

    def account(self) -> AccountInfo:
        """The pinned account only (other rows dropped, number masked)."""
        from arc.broker.robinhood.account import pinned_account

        pin = getattr(self.client, "pin", None)
        if pin is None:
            msg = "the Robinhood broker needs the account pin"
            raise PermissionError(msg)
        acct = pinned_account(self.client.call("get_accounts", {}), pin)
        m = re.search(r"(\d)$", str(acct.option_level or ""))
        p = _data(self.client.call("get_portfolio", {}))
        raw_bp = p.get("buying_power")
        bp: dict[str, Any] = raw_bp if isinstance(raw_bp, dict) else {}
        equity = _dec(p.get("total_value")) or Decimal(0)
        # E29.5 (D142): Robinhood has no previous-close equity; record our own
        # start-of-day reading (before the open or while flat) and net out deposits.
        from arc.broker.robinhood.baseline import observe_start_of_day

        sod = observe_start_of_day(
            self.conn,
            now=self.now(),
            equity=equity,
            pending_deposits=_dec(p.get("pending_deposits")) or Decimal(0),
            flat=lambda: not self.positions(),
        )
        return AccountInfo(
            account_id=acct.masked,
            equity=equity,
            buying_power=_dec(bp.get("buying_power")) or Decimal(0),
            cash=_dec(p.get("cash")) or Decimal(0),
            options_buying_power=_dec(bp.get("buying_power")),
            non_marginable_buying_power=_dec(bp.get("unleveraged_buying_power")),
            options_approved_level=int(m.group(1)) if m else None,
            sod_equity=sod.sod_equity,
            transfers_today=sod.transfers,
        )

    def _pages(self, tool: str, args: dict[str, Any], key: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(_PAGES):
            page = _data(self.client.call(tool, {**args, "cursor": cursor} if cursor else args))
            rows += [r for r in page.get(key) or [] if isinstance(r, dict)]
            cursor = page.get("next") or None
            if not cursor:
                return rows
        msg = f"{tool} did not finish within {_PAGES} pages"
        raise RuntimeError(msg)

    def positions(self) -> list[BrokerPosition]:
        out: list[BrokerPosition] = []
        for r in self._pages("get_option_positions", {"nonzero": True}, "positions"):
            qty = _dec(r.get("quantity")) or Decimal(0)
            if qty == 0:
                continue
            short = r.get("type") == "short"
            mult = _dec(r.get("trade_value_multiplier")) or Decimal(100)
            avg = _dec(r.get("average_price"))  # signed $ per contract
            out.append(
                BrokerPosition(
                    symbol=self._occ(r.get("option_id")),
                    qty=-qty if short else qty,
                    side="short" if short else "long",
                    avg_entry_price=None if avg is None else abs(avg) / mult,
                    asset_class="us_option",
                )
            )
        return out

    # -- orders: read ------------------------------------------------------------

    def _orders(self, **args: Any) -> list[dict[str, Any]]:
        return self._pages("get_option_orders", {"limit": 200, **args}, "orders")

    def _status_of(self, o: dict[str, Any], bid: str | None = None) -> BrokerOrderStatus:
        legs: list[dict[str, Any]] = []
        for leg in o.get("legs") or []:
            if not isinstance(leg, dict):
                continue
            ex = [e for e in leg.get("executions") or [] if isinstance(e, dict)]
            qp = [(_dec(e.get("quantity")) or Decimal(0), _dec(e.get("price"))) for e in ex]
            q = sum((qi for qi, _ in qp), Decimal(0))
            px = sum((qi * (pi or 0) for qi, pi in qp), Decimal(0)) / q if q else None
            legs.append(
                {
                    "symbol": self._occ(leg.get("option_id")),
                    "side": leg.get("side"),
                    "position_effect": leg.get("position_effect"),
                    "ratio_qty": leg.get("ratio_quantity"),
                    "filled_qty": str(q),
                    "filled_avg_price": None if px is None else str(px),
                }
            )
        state = str(o.get("state") or "")
        filled = _dec(o.get("processed_quantity")) or Decimal(0)
        avg: Decimal | None = None
        prem = _dec(o.get("processed_premium"))
        mult = _dec(o.get("trade_value_multiplier")) or Decimal(100)
        if prem is not None and filled > 0:
            avg = abs(prem) / (filled * mult)
        return BrokerOrderStatus(
            broker_order_id=bid or str(o.get("id")),
            client_order_id=o.get("ref_id"),
            status=RH_ORDER_STATUS.get(state, state or "unknown"),
            filled_qty=filled,
            filled_avg_price=avg,
            side="buy" if o.get("direction") == "debit" else "sell",
            legs=legs or None,
            created_at=_time(o.get("created_at")),
            updated_at=_time(o.get("updated_at") or o.get("last_transaction_at")),
        )

    def _approvals(self, ids: list[str] | None = None) -> list[dict[str, Any]]:
        args: dict[str, Any] = {"asset_class": "ASSET_CLASS_OPTION"}
        if ids is not None:
            args["approval_ids"] = ids
        return self._pages("get_trade_approvals", args, "approvals")

    def _order_by_id(self, order_id: str) -> dict[str, Any] | None:
        rows = self._orders(order_id=order_id)
        return next((o for o in rows if str(o.get("id")) == order_id), None)

    def order_status(self, broker_order_id: str) -> BrokerOrderStatus:
        if broker_order_id.startswith(APPROVAL_PREFIX):
            return self._approval_status(broker_order_id)
        o = self._order_by_id(broker_order_id)
        if o is None:
            msg = f"Robinhood order {broker_order_id} not found"
            raise LookupError(msg)
        return self._status_of(o)

    def _approval_status(self, bid: str) -> BrokerOrderStatus:
        approval_id = bid.removeprefix(APPROVAL_PREFIX)
        rows = [a for a in self._approvals([approval_id]) if a.get("approval_id") == approval_id]
        if not rows:
            msg = f"Robinhood trade approval {approval_id} not found"
            raise LookupError(msg)
        a = rows[0]
        state = str(a.get("state") or "")
        intent = self.intents.by_approval_id(approval_id)
        coid = intent.ref_id if intent is not None else None
        if state in _APPROVED:
            # Robinhood places the approved order under ref_id == approval_id (E29.2).
            since = _time(a.get("created_at"))
            args = {"created_at_gte": since.isoformat()} if since else {}
            for o in self._orders(**args):
                if o.get("ref_id") == approval_id:
                    st = self._status_of(o, bid)
                    if intent is not None and intent.order_id != str(o.get("id")):
                        self.intents.update(
                            intent.ref_id, state=intent.state, now=self.now(), order_id=str(o["id"])
                        )
                    return st.model_copy(update={"client_order_id": coid})
            status = "accepted"  # approved; the order is not listed yet
        else:
            status = _APPROVAL_STATUS.get(state, "pending_approval")
        return BrokerOrderStatus(
            broker_order_id=bid,
            client_order_id=coid,
            status=status,
            created_at=_time(a.get("created_at")),
            updated_at=_time(a.get("updated_at")),
        )

    def order_status_by_client_id(self, client_order_id: str) -> BrokerOrderStatus | None:
        """The order under *client_order_id*; ``None`` only when none can exist.

        An unresolved place (module doc) is looked up at Robinhood: one match is
        adopted; no match or a failed lookup halts opens and raises
        :class:`OrderAmbiguous`, so no caller settles it as absent.
        """
        intent = self.intents.get(client_order_id)
        if intent is not None:
            if bid := _bound_id(intent):
                return self.order_status(bid)
            if intent.state in UNRESOLVED_STATES:
                try:
                    bid = self._resolve(intent)
                except OrderAmbiguous as exc:
                    self._halt_opens(intent, exc)
                    raise
                return self.order_status(bid)
            if intent.state in ("shadow", "refused", "intent", "reviewed"):
                return None  # nothing was ever placed under this id
        for o in self._orders():
            if o.get("ref_id") == client_order_id:
                return self._status_of(o)
        return None

    def option_orders_since(self, since: dt.datetime) -> list[BrokerOrderRef]:
        """Every option order since *since* plus every pending approval (both open)."""
        refs = [
            BrokerOrderRef(
                broker_order_id=str(o.get("id")),
                client_order_id=o.get("ref_id"),
                status=RH_ORDER_STATUS.get(str(o.get("state")), str(o.get("state") or "")),
                asset_class="us_option" if len(o.get("legs") or []) <= 1 else "",
                mleg=len(o.get("legs") or []) > 1,
                submitted_at=_time(o.get("created_at")),
            )
            for o in self._orders(created_at_gte=since.isoformat())
        ]
        for a in self._approvals():
            if a.get("state") != "APPROVAL_STATE_PENDING":
                continue
            legs = len(_option_ids(a.get("proposed_order")))
            refs.append(
                BrokerOrderRef(
                    broker_order_id=APPROVAL_PREFIX + str(a.get("approval_id")),
                    status="pending_approval",
                    asset_class="us_option" if legs <= 1 else "",
                    mleg=legs > 1,
                    submitted_at=_time(a.get("created_at")),
                )
            )
        return refs

    def fills(self, since: dt.datetime) -> list[Fill]:
        out: list[Fill] = []
        for o in self._orders(updated_at_gte=since.isoformat()):
            for leg in o.get("legs") or []:
                if not isinstance(leg, dict):
                    continue
                symbol = self._occ(leg.get("option_id"))
                for e in leg.get("executions") or []:
                    at = _time(e.get("timestamp")) if isinstance(e, dict) else None
                    q, px = _dec(e.get("quantity")), _dec(e.get("price"))
                    if at is None or not q or px is None or at < since:
                        continue
                    out.append(
                        Fill(
                            broker_order_id=str(o.get("id")),
                            symbol=symbol,
                            side=str(leg.get("side") or "buy"),
                            qty=q,
                            price=px,
                            filled_at=at,
                            client_order_id=o.get("ref_id"),
                        )
                    )
        return out

    # -- orders: write -----------------------------------------------------------

    def _request(self, order: MlegOrder) -> tuple[dict[str, Any], list[InstrumentRecord]]:
        """``review_option_order`` arguments for *order* (no I/O beyond instrument lookups)."""
        if order.limit_price == 0:
            raise OrderRefusedByVenue("a zero net limit is not a Robinhood limit order")
        recs: list[InstrumentRecord] = []
        legs: list[dict[str, Any]] = []
        for leg in order.legs:
            rec = self._record(leg.symbol)
            if rec is None:
                raise OrderRefusedByVenue(f"no Robinhood instrument for {leg.symbol}")
            recs.append(rec)
            legs.append(
                {
                    "option_id": rec.instrument_id,
                    "side": leg.side,
                    "position_effect": order.position_effect,
                    "ratio_quantity": leg.ratio_qty,
                }
            )
        why = check_tick(order.limit_price, recs)
        if why is not None:
            raise OrderRefusedByVenue(why)
        args: dict[str, Any] = {
            "legs": legs,
            "type": "limit",
            "quantity": str(order.qty),
            "price": f"{abs(order.limit_price):.2f}",
            "time_in_force": "gfd" if order.time_in_force in ("day", "gfd") else "gtc",
            "market_hours": "regular_hours",
        }
        if len(legs) > 1:
            args["direction"] = "debit" if order.limit_price > 0 else "credit"
        return args, recs

    def submit_mleg(self, order: MlegOrder) -> str:
        """Review, then place (gates open) or record a shadow attempt (module doc)."""
        ref_id = order.client_order_id
        if not ref_id:
            raise OrderRefusedByVenue("a Robinhood order needs the attempt's client order id")
        if len(order.legs) > 1 and not self.multi_leg:
            raise MultiLegUnavailable("Robinhood multi-leg orders are unavailable")
        if len(order.legs) > 4:
            raise MultiLegUnavailable(f"Robinhood takes at most 4 legs, got {len(order.legs)}")
        existing = self.intents.get(ref_id)
        if existing is not None:
            return self._replayed(existing)
        args, _ = self._request(order)
        now = self.now()
        enabled = bool(self.orders_enabled())
        block = live_orders_block(now, orders_enabled=enabled)
        mode: Literal["shadow", "live"] = "shadow" if block else "live"
        request = {
            **args,
            "occ": [leg.symbol for leg in order.legs],
            "limit_price": str(order.limit_price),
        }
        try:
            self.intents.create(ref_id=ref_id, mode=mode, request=request, now=now)
        except sqlite3.IntegrityError:  # a racing attempt wrote it first
            row = self.intents.get(ref_id)
            assert row is not None  # noqa: S101
            return self._replayed(row)
        review = self._review(ref_id, args, multi=len(order.legs) > 1)
        if block is not None:
            self.intents.update(ref_id, state="shadow", now=self.now(), detail=block)
            log.info("robinhood.order_shadow", ref=ref_id[-6:], legs=len(order.legs), why=block)
            raise ShadowOrder(f"shadow: {block}", review=review)
        return self._place(ref_id, {**args, "ref_id": ref_id}, order, review)

    def _redact(self, text: str) -> str:
        """*text* with the pinned account number masked (venue errors may echo it)."""
        pin = getattr(self.client, "pin", None)
        if pin is None:
            return text
        number = pin.number.get_secret_value()
        return text.replace(number, pin.masked) if number else text

    def _replayed(self, row: IntentRow) -> str:
        """*row*'s ref_id was attempted already: never send it again."""
        if bid := _bound_id(row):
            return bid
        if row.state == "shadow":
            raise ShadowOrder(f"shadow: {row.detail}", review=row.review)
        if row.state == "refused":
            raise OrderRefusedByVenue(row.detail, review=row.review)
        msg = f"intent {row.ref_id[-6:]} is {row.state}; never re-sent"
        raise OrderAmbiguous(msg)

    def _review(self, ref_id: str, args: dict[str, Any], *, multi: bool) -> dict[str, Any]:
        try:
            review = _scrub(_data(self.client.call("review_option_order", args)))
        except (ToolNotAllowed, ToolArgumentsError):
            raise
        except Exception as exc:  # noqa: BLE001 - nothing was placed; refuse the attempt
            detail = self._redact(f"review failed: {type(exc).__name__}: {exc}")[:500]
            self.intents.update(ref_id, state="refused", now=self.now(), detail=detail)
            if multi and _MULTI_LEG_REFUSAL.search(str(exc)):
                raise MultiLegUnavailable(detail) from exc
            raise OrderRefusedByVenue(detail) from exc
        checks = review.get("order_checks")
        self.intents.update(ref_id, state="reviewed", now=self.now(), review=review)
        if checks:
            detail = self._redact(f"order_checks: {checks}")[:400]
            self.intents.update(ref_id, state="refused", now=self.now(), detail=detail)
            if multi and _MULTI_LEG_REFUSAL.search(str(checks)):
                raise MultiLegUnavailable(detail, review=review)
            raise OrderRefusedByVenue(detail, review=review)
        return review

    def _place(
        self, ref_id: str, args: dict[str, Any], order: MlegOrder, review: dict[str, Any]
    ) -> str:
        now, enabled = self.now(), bool(self.orders_enabled())
        # Committed before the send: if the process dies now, the order may exist.
        self.intents.update(ref_id, state="placing", now=now)
        try:
            answer = _data(
                self.client.call_write("place_option_order", args, now=now, orders_enabled=enabled)
            )
        except LiveOrdersLocked as exc:  # the switch flipped between review and place
            self.intents.update(ref_id, state="shadow", now=self.now(), detail=str(exc))
            raise ShadowOrder(f"shadow: {exc}", review=review) from exc
        except _PLACE_REFUSALS as exc:
            detail = self._redact(f"place refused: {type(exc).__name__}: {exc}")[:500]
            self.intents.update(ref_id, state="refused", now=self.now(), detail=detail)
            if len(order.legs) > 1 and _MULTI_LEG_REFUSAL.search(str(exc)):
                raise MultiLegUnavailable(detail, review=review) from exc
            raise OrderRefusedByVenue(detail, review=review) from exc
        except Exception as exc:  # noqa: BLE001 - no readable answer: the order may exist
            return self._ambiguous(ref_id, self._redact(f"{type(exc).__name__}: {exc}")[:500])
        nested_order = answer.get("order") if isinstance(answer.get("order"), dict) else {}
        nested_appr = answer.get("approval") if isinstance(answer.get("approval"), dict) else {}
        order_id = answer.get("order_id") or nested_order.get("id")
        approval_id = answer.get("approval_id") or nested_appr.get("approval_id")
        if not order_id and not approval_id:
            return self._ambiguous(ref_id, "place answered without an order or approval id")
        self.intents.update(
            ref_id,
            state="placed",
            now=self.now(),
            order_id=str(order_id) if order_id else None,
            approval_id=str(approval_id) if approval_id else None,
        )
        log.info("robinhood.order_placed", ref=ref_id[-6:], approval=bool(approval_id))
        return str(order_id) if order_id else APPROVAL_PREFIX + str(approval_id)

    def _ambiguous(self, ref_id: str, why: str) -> str:
        """The place has no readable answer: one listing, adopt the match, else unknown."""
        self.intents.update(ref_id, state="ambiguous", now=self.now(), detail=why)
        log.error("robinhood.place_ambiguous", ref=ref_id[-6:], error=why)
        row = self.intents.get(ref_id)
        assert row is not None  # noqa: S101
        return self._resolve(row)

    def _resolve(self, row: IntentRow) -> str:
        """Look an unresolved place up once: the adopted broker id, or mark it
        ``unknown`` and raise :class:`OrderAmbiguous`. Never sends anything.
        """
        ref_id, why = row.ref_id, row.detail or "the place was sent but no answer was stored"
        match: tuple[str, str] | None = None
        try:
            match = self._find(row)
            outcome = "no match"
        except Exception as exc:  # noqa: BLE001 - a failed lookup leaves it unknown
            outcome = self._redact(f"lookup failed: {type(exc).__name__}: {exc}")[:400]
        if match is not None:
            kind, value = match
            wrote = self.intents.update(
                ref_id,
                state="adopted",
                now=self.now(),
                order_id=value if kind == "order" else None,
                approval_id=value if kind == "approval" else None,
                detail=f"{why}; adopted {kind}",
                only_unresolved=True,
            )
            if wrote:
                log.warning("robinhood.place_adopted", ref=ref_id[-6:], kind=kind)
        elif row.state != "unknown":  # a repeated lookup keeps the first detail
            self.intents.update(
                ref_id,
                state="unknown",
                now=self.now(),
                detail=f"{why}; {outcome}",
                only_unresolved=True,
            )
        # Read back: the placing process may have stored its answer meanwhile.
        stored = self.intents.get(ref_id)
        if stored is not None and (bid := _bound_id(stored)):
            return bid
        log.error("robinhood.place_unknown", ref=ref_id[-6:], outcome=outcome)
        msg = f"Robinhood place {ref_id[-6:]} state unknown ({why}; {outcome}); not re-sent"
        raise OrderAmbiguous(msg)

    def _halt_opens(self, row: IntentRow, exc: OrderAmbiguous) -> None:
        """Opens-only halt for an unresolved place, once per session per order."""
        from arc.gate.halt import HaltSwitch
        from arc.store.repos import HaltRepo

        HaltSwitch(HaltRepo(self.conn)).halt_opens_once(
            actor=_ACTOR,
            reason=f"Robinhood order {row.ref_id[-16:]} state unknown; check it in the app",
            now=self.now(),
        )
        log.error("robinhood.opens_halted", ref=row.ref_id[-6:], error=str(exc))

    def _find(self, row: IntentRow) -> tuple[str, str] | None:
        taken = self.intents.adopted_ids()
        since = (row.created_at - _ADOPT_WINDOW).isoformat()
        orders = [
            o
            for o in self._orders(created_at_gte=since)
            if o.get("ref_id") == row.ref_id and str(o.get("id")) not in taken
        ]
        if len(orders) == 1:
            return "order", str(orders[0]["id"])
        if orders:
            return None  # two orders under one ref_id: never guess
        want = {leg["option_id"] for leg in row.request["legs"]}
        # Bounded on both sides: a lookup long after a crash must not adopt a later
        # attempt's approval on the same legs.
        pending = [
            a
            for a in self._approvals()
            if a.get("state") == "APPROVAL_STATE_PENDING"
            and str(a.get("approval_id")) not in taken
            and _option_ids(a.get("proposed_order")) == want
            and abs((_time(a.get("created_at")) or row.created_at) - row.created_at)
            <= _ADOPT_WINDOW
        ]
        if len(pending) == 1:
            return "approval", str(pending[0]["approval_id"])
        return None

    def cancel(self, broker_order_id: str) -> None:
        """Cancel an order, or decline Arc's own pending approval (never anyone else's)."""
        now, enabled = self.now(), bool(self.orders_enabled())
        if broker_order_id.startswith(APPROVAL_PREFIX):
            approval_id = broker_order_id.removeprefix(APPROVAL_PREFIX)
            if self.intents.by_approval_id(approval_id) is None:
                msg = f"approval {approval_id[-6:]} is not Arc's; not declined"
                raise PermissionError(msg)
            st = self._approval_status(broker_order_id)
            if st.status == "pending_approval":
                self.client.call_write(
                    "decline_trade_approval",
                    {"approval_id": approval_id},
                    now=now,
                    orders_enabled=enabled,
                )
                return
            intent = self.intents.by_approval_id(approval_id)
            if intent is None or not intent.order_id:
                return  # declined/expired already, or approved with no order listed yet
            broker_order_id = intent.order_id
        self.client.call_write(
            "cancel_option_order", {"order_id": broker_order_id}, now=now, orders_enabled=enabled
        )

    def cancel_by_client_id(self, client_order_id: str) -> None:
        st = self.order_status_by_client_id(client_order_id)
        if st is not None:
            self.cancel(st.broker_order_id)

    def decline_own_pending(self, *, opens_only: bool = False) -> int:
        """Decline every pending approval bound to an Arc intent (halt cleanup); count."""
        n = 0
        for a in self._approvals():
            aid = str(a.get("approval_id") or "")
            row = self.intents.by_approval_id(aid)
            if a.get("state") == "APPROVAL_STATE_PENDING" and row is not None:
                if opens_only and row.closes:
                    continue
                self.client.call_write(
                    "decline_trade_approval",
                    {"approval_id": aid},
                    now=self.now(),
                    orders_enabled=bool(self.orders_enabled()),
                )
                n += 1
        return n

    def cancel_open_orders(self, *, opens_only: bool = False) -> int:
        """E29.5 (D142) ``!halt`` cleanup: cancel Arc's working orders, decline its approvals.

        Only orders whose ``ref_id`` is one of Arc's intents are touched (the owner's
        own app orders are never cancelled). *opens_only* (E34.4): orders that close a
        position keep working. Cancels and declines only remove risk, so
        they are not date-locked. Returns how many were cancelled or declined.
        """
        n = self.decline_own_pending(opens_only=opens_only)
        since = (self.now() - dt.timedelta(days=7)).isoformat()
        for o in self._orders(created_at_gte=since):
            status = RH_ORDER_STATUS.get(str(o.get("state") or ""), "")
            row = self.intents.get(str(o.get("ref_id") or ""))
            if status not in _WORKING or row is None or (opens_only and row.closes):
                continue
            self.client.call_write(
                "cancel_option_order",
                {"order_id": str(o.get("id"))},
                now=self.now(),
                orders_enabled=bool(self.orders_enabled()),
            )
            n += 1
        return n


#: Order statuses that can still fill (cancel them on a halt).
_WORKING = frozenset({"new", "accepted", "partially_filled", "pending_new", "pending_replace"})


def live_broker(
    spec: BrokerSpec,
    *,
    account_label: str,
    conn: sqlite3.Connection | None = None,
) -> RobinhoodBroker:  # pragma: no cover - live token store, pin and store
    """The production adapter: pin from ``~/.arc/live.env``, tokens from ``~/.arc/robinhood/``.

    Refuses unless the process runs ``ARC_ENV=live`` (D70: the live store only).
    E29.5: *conn* is the caller's (live-stamped) store, e.g. a job's ``--db``; without
    it the env's default live store is opened.
    """
    from arc.broker.registry import BrokerNotAvailable
    from arc.broker.robinhood.account import load_account_pin
    from arc.broker.robinhood.mcp_client import McpClient
    from arc.broker.robinhood.oauth import TokenProvider, TokenStore
    from arc.config import ArcEnv, get_settings
    from arc.control.effective import effective_settings
    from arc.data.robinhood import InstrumentMap
    from arc.store.identity import open_store
    from arc.utils.calendar import now_et

    settings = get_settings()
    if settings.env is not ArcEnv.LIVE:
        raise BrokerNotAvailable(spec, "the Robinhood adapter runs only with ARC_ENV=live")
    pin = load_account_pin()
    if pin is None:
        raise BrokerNotAvailable(spec, "no ARC_ROBINHOOD_ACCOUNT pin in ~/.arc/live.env")
    if conn is None:
        conn = open_store(settings=settings)
    conn.row_factory = sqlite3.Row
    client = McpClient(TokenProvider(TokenStore(), now=now_et), pin)
    return RobinhoodBroker(
        client,
        conn=conn,
        instruments=InstrumentMap(conn),
        now=now_et,
        orders_enabled=lambda: effective_settings(conn, base=settings).live_orders_enabled,
        spec=spec,
        account_label=account_label,
    )
