"""Index levels from Robinhood, read-only (E34.9). Robinhood lists VIX, and not VIX3M.

The tool is outside the live venue's list and has its own schema lock (D143): a changed schema
stops this read and nothing else.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from arc.data.robinhood import parse_rh_time
from arc.inputs.build import Reading
from arc.rules.inputs import Resolution

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["RobinhoodIndexes"]

TOOL = "get_index_quotes"


class IndexCaller(Protocol):
    def list_tools(self) -> list[dict[str, Any]]: ...
    def call_data(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


class RobinhoodIndexes:
    """*client* builds the caller on first use, so a sign-in problem fails the read only."""

    def __init__(self, client: Callable[[], IndexCaller]) -> None:
        self._client = client
        self._caller: IndexCaller | None = None

    def _checked(self) -> IndexCaller:
        if self._caller is None:
            from arc.broker.robinhood.data_reads import require_data_schema

            caller = self._client()
            require_data_schema(caller.list_tools())
            self._caller = caller
        return self._caller

    def quote(self, symbol: str) -> Reading:
        """The level now, dated when the exchange published it. ``LookupError`` without one."""
        answer = self._checked().call_data(TOOL, {"symbols": [symbol]})
        data = answer.get("data") if isinstance(answer, dict) else None
        rows = (data.get("quotes") if isinstance(data, dict) else None) or []
        row = next((r for r in rows if isinstance(r, dict) and r.get("symbol") == symbol), None)
        if row is None:
            msg = f"Robinhood has no quote for {symbol}"
            raise LookupError(msg)
        try:
            value = float(row["value"])
        except (KeyError, TypeError, ValueError):
            value = 0.0
        at = parse_rh_time(row.get("venue_timestamp"))
        if at is None or not 0 < value < 1000:
            msg = f"unusable {symbol} quote from Robinhood: {str(row)[:200]}"
            raise LookupError(msg)
        return Reading(value=value, at=at, resolution=Resolution.QUOTE, source="robinhood")
