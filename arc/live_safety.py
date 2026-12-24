"""Live-only safety wiring around the venue (E29.5, PLAN D142).

Two pieces the gate cannot hold (it is pure and network-free):

* :func:`cancel_venue_orders`: ``!halt`` / ``arc halt`` in live also cancels Arc's
  working Robinhood orders and declines its pending trade approvals. The halt row is
  written first, so a venue failure never undoes the halt.
* :func:`live_kill_switches`: the per-tick checks that block new opens and post
  ``[Ops]`` (schema-hash drift, auth expired / refresh failed, account pin mismatch,
  intent ``unknown``, equity under the floor, trade-approval setting differing from
  the expected stage). Each one raises an opens-only halt once per ET session per
  reason (:meth:`arc.gate.halt.HaltSwitch.halt_opens_once`), so an owner ``!resume``
  is not undone by the next tick while the cause is still being looked at.

Reconcile mismatches already halt opens through the reconciler (E5.9, scope
``opens``) on every venue, live included.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    import datetime as dt
    import sqlite3
    from collections.abc import Callable
    from decimal import Decimal

    from arc.config import ArcSettings

log = structlog.get_logger(__name__)

__all__ = [
    "KILL_ACTOR",
    "KillSwitchHit",
    "approval_setting_hit",
    "cancel_venue_orders",
    "equity_floor_hit",
    "live_kill_switches",
    "raise_kill_halts",
]

#: Halt actor of every live kill switch (cleared by the owner's ``!resume``).
KILL_ACTOR = "arc:live-kill"


class KillSwitchHit(BaseModel):
    """One tripped live kill switch. ``reason`` is stable per cause (the once-per-
    session key) and never holds an account number or token."""

    model_config = ConfigDict(frozen=True)

    switch: str  # schema_drift | auth | account_pin | intent_unknown | equity_floor | approvals
    reason: str


def cancel_venue_orders(broker: Any) -> str:
    """Cancel Arc's open venue orders; a short result line for the halt reply.

    *broker* is the live adapter; one without ``cancel_open_orders`` (paper Alpaca)
    is skipped. Never raises: the halt already stands.
    """
    cancel: Callable[[], int] | None = getattr(broker, "cancel_open_orders", None)
    if cancel is None:
        return ""
    try:
        n = cancel()
    except Exception as exc:  # noqa: BLE001 - the halt row is written; report and go on
        log.error("live.halt_cancel_failed", error=type(exc).__name__)
        return (
            f"Robinhood cancel FAILED ({type(exc).__name__}); cancel open orders in the "
            "Robinhood app"
        )
    log.warning("live.halt_cancelled", count=n)
    return f"Robinhood: cancelled/declined {n} open Arc order(s)"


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


def live_kill_switches(broker: Any, settings: ArcSettings) -> list[KillSwitchHit]:
    """Run every live kill switch against *broker* (a ``RobinhoodBroker``); the hits.

    Read-only: tools/list, get_accounts, get_portfolio, get_trade_approval_setting and
    the local intent table. Any failure maps to the switch it proves (fail closed).
    """
    from arc.broker.robinhood.account import AccountPinError
    from arc.broker.robinhood.oauth import OAuthError
    from arc.broker.robinhood.schema_snapshot import check_schema

    hits: list[KillSwitchHit] = []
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
