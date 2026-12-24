"""Shared helpers for the E29.2 Robinhood spike scripts (D142).

Every spike script talks to the live Robinhood MCP through Arc's allow-listed
:class:`~arc.broker.robinhood.mcp_client.McpClient` (reads + ``review_option_order``
only; ``place_option_order`` does not exist in the client). The account pin comes
from ``~/.arc/live.env``; output is passed through :func:`redact`, which masks the
pinned account number (and any ``account_number``-like field) to its last 4, so
nothing a script prints or writes carries a full account number or a token.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from arc.broker.robinhood.account import AccountPin, load_account_pin, mask, pinned_account
from arc.broker.robinhood.mcp_client import McpClient
from arc.broker.robinhood.oauth import TokenProvider, TokenStore
from arc.utils.calendar import now_et

if TYPE_CHECKING:
    import datetime as dt
    from pathlib import Path

ACCOUNT_KEYS = frozenset({"account_number", "rhs_account_number", "account", "account_id"})


def client() -> tuple[McpClient, AccountPin]:
    pin = load_account_pin()
    if pin is None:
        msg = "ARC_ROBINHOOD_ACCOUNT missing from ~/.arc/live.env"
        raise SystemExit(msg)
    provider = TokenProvider(TokenStore(), now=now_et)
    return McpClient(provider, pin), pin


def redact(obj: Any, pin: AccountPin) -> Any:
    """*obj* with the pin (and every account-number field) masked to the last 4."""
    secret = pin.number.get_secret_value()

    def walk(x: Any, key: str | None = None) -> Any:
        if isinstance(x, dict):
            return {k: walk(v, k) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v) for v in x]
        if isinstance(x, str):
            if key in ACCOUNT_KEYS and x and not x.startswith("http"):
                return mask(x)
            return x.replace(secret, pin.masked)
        return x

    return walk(obj)


def accounts_row(c: McpClient, pin: AccountPin) -> dict[str, Any]:
    """Only the pinned agentic row of ``get_accounts`` (other accounts never kept)."""
    payload = c.call("get_accounts")
    acct = pinned_account(payload, pin)  # raises unless pinned + agentic_allowed
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    for row in data.get("accounts") or []:
        if pin.matches(row.get("account_number")):
            return {"row": redact(row, pin), "summary": acct.model_dump()}
    raise AssertionError("unreachable")


def timed(c: McpClient, name: str, args: dict[str, Any] | None = None) -> tuple[Any, float]:
    """``(answer, latency_ms)`` of one allow-listed call."""
    t0 = time.monotonic()
    out = c.call(name, args or {})
    return out, round((time.monotonic() - t0) * 1000, 1)


def data_of(payload: Any) -> Any:
    return payload.get("data", payload) if isinstance(payload, dict) else payload


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str) + "\n")


def stamp() -> str:
    return now_et().isoformat(timespec="seconds")


def today() -> dt.date:
    return now_et().date()
