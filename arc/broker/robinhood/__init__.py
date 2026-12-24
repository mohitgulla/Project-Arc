"""Robinhood Agentic Trading MCP client (E29.1, PLAN D142).

Deterministic Python code that talks to Robinhood's hosted MCP server
(``https://agent.robinhood.com/mcp/trading``) as a plain JSON-RPC transport. No LLM
ever sees or drives this connection: the MCP is never registered in a Hermes or
Claude profile (the arc-gate hook blocks every ``*robinhood*`` tool, E13.11).

Modules:

* :mod:`~arc.broker.robinhood.oauth`: dynamic client registration, PKCE S256,
  the loopback redirect (``127.0.0.1``, random port, ``iss`` check), the token
  store in ``~/.arc/robinhood/`` (dir 0700, files 0600) and single-flight refresh
  under an ``fcntl`` lock (refresh tokens are single-use and rotate on every grant).
* :mod:`~arc.broker.robinhood.account`: the account pin read from ``~/.arc/live.env``
  (``ARC_ROBINHOOD_ACCOUNT``), masked to its last 4 everywhere.
* :mod:`~arc.broker.robinhood.tools`: the client-side tool allow-list (reads plus
  ``review_option_order``), pydantic argument models, account-pin injection.
* :mod:`~arc.broker.robinhood.mcp_client`: JSON-RPC over streamable HTTP
  (``Mcp-Session-Id``), timeouts, bounded retries for reads only.
* :mod:`~arc.broker.robinhood.schema_snapshot`: the hash of the allow-listed tools'
  ``inputSchema``; a mismatch with the committed lock is schema drift.

E29.1 places no orders. E29.4 adds the three gated writes (``place_option_order``,
``cancel_option_order``, ``decline_trade_approval``) behind
:meth:`~arc.broker.robinhood.mcp_client.McpClient.call_write`; ``place_option_order``
is refused before :data:`LIVE_ORDERS_NOT_BEFORE` (never tunable) whatever the owner's
``live.orders_enabled`` switch says, and while that switch is off
(:func:`require_live_orders`). The adapter is
:class:`~arc.broker.robinhood.broker.RobinhoodBroker`.
"""

from __future__ import annotations

import datetime as _dt
from zoneinfo import ZoneInfo

__all__ = [
    "LIVE_ORDERS_NOT_BEFORE",
    "MCP_URL",
    "LiveOrdersLocked",
    "live_orders_block",
    "require_live_orders",
]

#: The hosted MCP endpoint (streamable HTTP) and the OAuth protected resource.
MCP_URL = "https://agent.robinhood.com/mcp/trading"

#: D142: no real Robinhood order before the first NYSE session of 2027. A code
#: constant on purpose: no registry key, env var or config file can move it.
LIVE_ORDERS_NOT_BEFORE = _dt.date(2027, 1, 4)

_ET = ZoneInfo("America/New_York")


class LiveOrdersLocked(PermissionError):
    """A real Robinhood order is refused (date lock or owner switch), before any I/O."""


def live_orders_block(now: _dt.datetime, *, orders_enabled: bool) -> str | None:
    """Why a real order may not be placed at *now* (``None`` = it may). Pure.

    *now* must be timezone-aware; the lock date is read in ET.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        return "now must be timezone-aware"
    day = now.astimezone(_ET).date()
    if day < LIVE_ORDERS_NOT_BEFORE:
        return f"date lock: no real order before {LIVE_ORDERS_NOT_BEFORE.isoformat()} ET (D142)"
    if not orders_enabled:
        return "live.orders_enabled is off (owner switch, D142)"
    return None


def require_live_orders(now: _dt.datetime, *, orders_enabled: bool) -> None:
    """Raise :class:`LiveOrdersLocked` unless :func:`live_orders_block` is ``None``."""
    why = live_orders_block(now, orders_enabled=orders_enabled)
    if why is not None:
        raise LiveOrdersLocked(why)
