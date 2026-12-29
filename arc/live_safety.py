"""Live-only safety wiring around the venue (E29.5, PLAN D142).

Two pieces the gate cannot hold (it is pure and network-free):

* :func:`cancel_venue_orders`: ``!halt`` / ``arc halt`` in live also cancels Arc's
  working Robinhood orders and declines its pending trade approvals. The halt row is
  written first, so a venue failure never undoes the halt.
* :func:`live_kill_switches`: the per-tick checks that block new opens and post
  ``[Ops]`` (schema-hash drift, auth expired / refresh failed, account pin mismatch,
  intent ``unknown``, equity under the floor, trade-approval setting differing from
  the expected stage, and since E29.5b an order or pending approval from another AI
  agent, or another local AI client set up for Robinhood). Each one raises an
  opens-only halt once per ET session per reason
  (:meth:`arc.gate.halt.HaltSwitch.halt_opens_once`), so an owner ``!resume`` is not
  undone by the next tick while the cause is still being looked at.

Reconcile mismatches already halt opens through the reconciler (E5.9, scope
``opens``) on every venue, live included.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable
    from decimal import Decimal

    from arc.config import ArcSettings

log = structlog.get_logger(__name__)

__all__ = [
    "FOREIGN_ORDER_LOOKBACK",
    "KILL_ACTOR",
    "KillSwitchHit",
    "approval_setting_hit",
    "cancel_venue_orders",
    "equity_floor_hit",
    "foreign_client_hits",
    "foreign_order_hits",
    "live_kill_switches",
    "raise_kill_halts",
]

#: Halt actor of every live kill switch (cleared by the owner's ``!resume``).
KILL_ACTOR = "arc:live-kill"

#: How far back the foreign-order check looks, by the order's last change. A week covers
#: every market closure plus a few days of Arc being off, and matches the ``!halt``
#: cleanup window. An unknown agent order stops tripping a week after its last change.
FOREIGN_ORDER_LOOKBACK = dt.timedelta(days=7)
#: Newest foreign orders reported per tool per tick (one is enough to stop opens).
_MAX_FOREIGN = 5
_MAX_PAGES = 20
#: A place in flight: its approval/order id is stored when the answer arrives.
_PLACING_GRACE = dt.timedelta(seconds=60)


class KillSwitchHit(BaseModel):
    """One tripped live kill switch. ``reason`` is stable per cause (the once-per-
    session key) and never holds an account number or token."""

    model_config = ConfigDict(frozen=True)

    #: schema_drift | auth | account_pin | intent_unknown | equity_floor | approvals |
    #: foreign_order | foreign_client
    switch: str
    reason: str


def cancel_venue_orders(broker: Any, *, opens_only: bool = False) -> str:
    """Cancel Arc's open venue orders; a short result line for the halt reply.

    *broker* is the live adapter; one without ``cancel_open_orders`` (paper Alpaca)
    is skipped. *opens_only* (E34.4) leaves closing orders alone. Never raises: the halt
    already stands.
    """
    cancel: Callable[..., int] | None = getattr(broker, "cancel_open_orders", None)
    if cancel is None:
        return ""
    try:
        n = cancel(opens_only=opens_only)
    except Exception as exc:  # noqa: BLE001 - the halt row is written; report and go on
        log.error("live.halt_cancel_failed", error=type(exc).__name__)
        return (
            f"Robinhood cancel FAILED ({type(exc).__name__}); cancel open orders in the "
            "Robinhood app"
        )
    log.warning("live.halt_cancelled", count=n, opens_only=opens_only)
    kept = "; closing orders were left working" if opens_only else ""
    return f"Robinhood: cancelled/declined {n} open Arc order(s){kept}"


def equity_floor_hit(equity: Decimal, settings: ArcSettings) -> KillSwitchHit | None:
    """Equity under ``live.equity_floor`` (the gate's ``live_equity_floor`` blocks too)."""
    lim = settings.live_limits
    if lim is None or equity >= lim.equity_floor:
        return None
    return KillSwitchHit(
        switch="equity_floor",
        reason=f"live equity below the ${lim.equity_floor:,.0f} floor; new opens stopped",
    )


def approval_setting_hit(
    human_must_approve: bool | None, settings: ArcSettings
) -> KillSwitchHit | None:
    """Robinhood's trade-approval setting differs from the expected stage (D142).

    ``None`` (the setting could not be read) also trips: it cannot be proven.
    """
    lim = settings.live_limits
    expected = True if lim is None else lim.expect_trade_approvals
    if human_must_approve is expected:
        return None
    seen = "unreadable" if human_must_approve is None else ("ON" if human_must_approve else "OFF")
    want = "ON" if expected else "OFF"
    return KillSwitchHit(
        switch="approvals",
        reason=f"Robinhood trade approvals are {seen}, expected {want}; new opens stopped",
    )


def _approval_setting(client: Any) -> bool | None:
    try:
        payload = client.call("get_trade_approval_setting", {})
    except Exception:  # noqa: BLE001 - unreadable = unproven (trips the switch)
        return None
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    setting = data.get("setting", data) if isinstance(data, dict) else {}
    value = setting.get("human_must_approve_trades") if isinstance(setting, dict) else None
    return value if isinstance(value, bool) else None


def _rows(client: Any, tool: str, args: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Every row of a paged read. Raises on an answer that is not the documented shape
    (the broker's own pager reads that as empty, which would prove nothing here)."""
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(_MAX_PAGES):
        payload = client.call(tool, {**args, "cursor": cursor} if cursor else args)
        data = payload.get("data", payload) if isinstance(payload, dict) else None
        if not isinstance(data, dict) or key not in data:
            msg = f"{tool}: no {key} in the answer"
            raise ValueError(msg)
        page = data[key] or []  # null = empty per the schema
        if not isinstance(page, list) or not all(isinstance(r, dict) for r in page):
            msg = f"{tool}: malformed {key}"
            raise ValueError(msg)
        rows += page
        cursor = data.get("next") or None
        if cursor is None:
            return rows
    msg = f"{tool} did not finish within {_MAX_PAGES} pages"
    raise RuntimeError(msg)


def _in_flight(row: dict[str, Any], placing: list[dt.datetime]) -> bool:
    """*row* appeared after a place Arc sent under a minute ago and has no answer for yet.

    With trade approvals Robinhood files the order under an approval id Arc learns only
    from that answer. The next tick decides; by then the id is stored or the intent is
    ``unknown`` (which trips its own switch).
    """
    try:
        created = dt.datetime.fromisoformat(str(row.get("created_at")))
    except ValueError:
        return False
    return created.tzinfo is not None and any(created >= sent for sent in placing)


def foreign_order_hits(broker: Any) -> list[KillSwitchHit]:
    """Orders and pending approvals on the pinned account from an agent that is not Arc.

    Arc's own rows match an intent by ``ref_id``, order id or approval id (an approved
    order carries the approval id as its ``ref_id``). ``agent_initiated: false`` is the
    owner's own order. True, null or missing on an order Arc does not know trips, and
    so does a failed read. Every approval is an agent's proposal, so an unknown one
    trips. ``placed_agent`` is not used: an approved agent order reads ``user`` there.
    """
    now: dt.datetime = broker.now()
    since = (now - FOREIGN_ORDER_LOOKBACK).astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    # No agent_initiated filter: a null flag must be seen, not filtered out.
    order_args = {"updated_at_gte": since, "limit": 200}
    reads: tuple[tuple[str, str, dict[str, Any], str, str], ...] = (
        ("get_option_orders", "orders", order_args, "id", "option order"),
        ("get_equity_orders", "orders", order_args, "id", "equity order"),
        ("get_trade_approvals", "approvals", {}, "approval_id", "pending trade approval"),
    )
    hits: list[KillSwitchHit] = []
    seen: dict[str, int | None] = {}
    for tool, key, args, id_key, label in reads:
        try:
            rows = _rows(broker.client, tool, args, key)
        except Exception as exc:  # noqa: BLE001 - unread = unproven (trips the switch)
            seen[tool] = None
            hits.append(
                KillSwitchHit(
                    switch="foreign_order",
                    reason=(
                        f"Robinhood {label}s unreadable ({type(exc).__name__}), cannot rule "
                        "out another agent; new opens stopped"
                    ),
                )
            )
            continue
        seen[tool] = len(rows)
        # After the read, so an order Arc placed meanwhile is already known.
        known = broker.intents.ref_ids() | broker.intents.adopted_ids()
        placing = [
            r.updated_at
            for r in broker.intents.in_state("placing")
            if now - r.updated_at <= _PLACING_GRACE
        ]
        foreign = [
            r
            for r in rows
            if r.get("agent_initiated") is not False
            and r.get(id_key) not in known
            and r.get("ref_id") not in known
            and not _in_flight(r, placing)
        ]
        for r in foreign[:_MAX_FOREIGN]:  # newest first
            ident = str(r.get(id_key) or "")[-6:] or "without an id"
            proven = key == "approvals" or r.get("agent_initiated") is True
            who = "from an AI agent that is not Arc" if proven else "of unproven origin, not Arc's"
            hits.append(
                KillSwitchHit(
                    switch="foreign_order",
                    reason=(
                        f"Robinhood {label} {ident} is {who}; new opens stopped, check "
                        "connected agents in the app"
                    ),
                )
            )
    log.info("live.foreign_order_check", since=since, rows=seen, hits=len(hits))
    return hits


def foreign_client_hits() -> list[KillSwitchHit]:
    """Other AI clients on this Mac with a Robinhood MCP entry (or an unreadable config)."""
    from arc.broker.robinhood import foreign_clients

    try:
        found = foreign_clients.scan_local_agent_configs()
    except Exception as exc:  # noqa: BLE001 - unscanned = unproven
        return [
            KillSwitchHit(
                switch="foreign_client",
                reason=f"local AI client scan failed ({type(exc).__name__}); new opens stopped",
            )
        ]
    return [
        KillSwitchHit(
            switch="foreign_client",
            reason=(
                f"{f.client} has a Robinhood MCP entry in {f.path}; new opens stopped"
                if f.status == "found"
                else f"{f.client} config {f.path} cannot be read, so a Robinhood entry "
                "cannot be ruled out; new opens stopped"
            ),
        )
        for f in found
    ]


def live_kill_switches(broker: Any, settings: ArcSettings) -> list[KillSwitchHit]:
    """Run every live kill switch against *broker* (a ``RobinhoodBroker``); the hits.

    Read-only: tools/list, get_accounts, get_portfolio, get_trade_approval_setting,
    get_option_orders, get_equity_orders, get_trade_approvals, the local intent table
    and this Mac's agent configs. Any failure maps to the switch it proves (fail closed).
    """
    from arc.broker.robinhood.account import AccountPinError
    from arc.broker.robinhood.oauth import OAuthError
    from arc.broker.robinhood.schema_snapshot import check_schema

    hits = foreign_client_hits()  # local files: needs no token, so it always runs
    client = broker.client
    try:
        check = check_schema(client.list_tools())
        if not check.ok:
            what = "changed" if check.changed else f"missing {', '.join(check.missing)}"
            hits.append(
                KillSwitchHit(
                    switch="schema_drift",
                    reason=f"Robinhood tool schema {what}; new opens stopped until re-pinned",
                )
            )
    except OAuthError as exc:
        hits.append(_auth_hit(exc))
        return hits  # every later read needs the same token
    except Exception as exc:  # noqa: BLE001 - schema unproven
        hits.append(
            KillSwitchHit(
                switch="schema_drift",
                reason=f"Robinhood tool schema unreadable ({type(exc).__name__}); opens stopped",
            )
        )
    try:
        info = broker.account()
    except OAuthError as exc:
        hits.append(_auth_hit(exc))
        return hits
    except AccountPinError:
        hits.append(
            KillSwitchHit(
                switch="account_pin",
                reason="Robinhood account pin mismatch; new opens stopped",
            )
        )
        info = None
    except Exception as exc:  # noqa: BLE001 - reported by monitor's broker error path
        log.warning("live.kill_account_unreadable", error=type(exc).__name__)
        info = None
    if info is not None and (hit := equity_floor_hit(info.equity, settings)) is not None:
        hits.append(hit)
    unknown = broker.intents.in_state("unknown")
    if unknown:
        hits.append(
            KillSwitchHit(
                switch="intent_unknown",
                reason=f"{len(unknown)} Robinhood order(s) in state unknown; check the app",
            )
        )
    if (hit := approval_setting_hit(_approval_setting(client), settings)) is not None:
        hits.append(hit)
    hits.extend(foreign_order_hits(broker))
    return hits


def _auth_hit(exc: Exception) -> KillSwitchHit:
    return KillSwitchHit(
        switch="auth",
        reason=(
            f"Robinhood auth failed ({type(exc).__name__}); run `arc robinhood login`; "
            "new opens stopped"
        ),
    )


def raise_kill_halts(
    conn: sqlite3.Connection,
    hits: list[KillSwitchHit],
    *,
    now: dt.datetime,
    run_id: str | None = None,
) -> list[KillSwitchHit]:
    """Opens-only halt per hit, once per ET session per reason; the newly raised ones."""
    from arc.gate.halt import HaltSwitch
    from arc.store.repos import HaltRepo

    switch = HaltSwitch(HaltRepo(conn))
    raised: list[KillSwitchHit] = []
    for hit in hits:
        rec = switch.halt_opens_once(actor=KILL_ACTOR, reason=hit.reason, now=now, run_id=run_id)
        if rec is not None:
            raised.append(hit)
            log.error("live.kill_switch", switch=hit.switch, halt_id=rec.id)
    return raised
