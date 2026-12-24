"""Robinhood MCP client for market-data reads (E29.3, PLAN D142).

The only place outside the CLI that opens the Robinhood token store
(``~/.arc/robinhood/``). Data tools take no account number, so no account pin is
loaded here: :class:`~arc.broker.robinhood.mcp_client.McpClient` gets ``pin=None``
and any account-bound tool would be refused before the network
(:func:`~arc.broker.robinhood.tools.prepare_call`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from arc.broker.robinhood.oauth import TokenProvider, TokenStore

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Callable
    from pathlib import Path

    from arc.broker.robinhood.mcp_client import McpClient

__all__ = ["DATA_TOOLS", "market_data_client"]

#: Tools :class:`arc.data.robinhood.RobinhoodMarketData` calls (all allow_read, no
#: account number). The owner update on E29.3 limits data reads to these.
DATA_TOOLS: frozenset[str] = frozenset(
    {
        "get_option_chains",
        "get_option_instruments",
        "get_option_quotes",
        "get_equity_quotes",
        "get_equity_historicals",
    }
)


def market_data_client(
    *, now: Callable[[], dt.datetime], home: Path | None = None
) -> McpClient:  # pragma: no cover - live OAuth token store + network
    """An MCP client for data reads, signed in with the stored OAuth tokens."""
    from arc.broker.robinhood.mcp_client import McpClient

    return McpClient(TokenProvider(TokenStore(home), now=now), None)
