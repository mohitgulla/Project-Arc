"""Robinhood read-only data tools outside the live allow-list (E29.11, E34.9, D143).

:data:`DATA_READS` is separate from :data:`~arc.broker.robinhood.tools.ALLOWED_TOOLS`
and has its own lock (``data_schema_lock.json``). Drift in a data tool stops the job
that reads it; it never reaches the live schema check, whose drift is a kill switch
(E29.5). Every tool here must be ``readOnlyHint: true`` on the server and takes no
account number (both pinned by tests; the hint is also re-checked on every run).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from arc.broker.robinhood.schema_snapshot import SchemaCheck, check_schema, load_lock
from arc.broker.robinhood.tools import ToolArgumentsError, ToolNotAllowed

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "DATA_LOCK_PATH",
    "DATA_READS",
    "DataToolDriftError",
    "check_data_schema",
    "prepare_data_read",
    "require_data_schema",
]

DATA_LOCK_PATH = Path(__file__).with_name("data_schema_lock.json")


class DataToolDriftError(RuntimeError):
    """A data tool's schema differs from its lock (the job stops; live is unaffected)."""


class GetEarningsCalendar(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start_date: str
    end_date: str  # at most 31 days after start_date, else the server truncates
    symbols: list[str] = Field(min_length=1)


class GetIndexQuotes(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbols: list[str] = Field(min_length=1)


#: Tool name -> argument model.
DATA_READS: Mapping[str, type[BaseModel]] = {
    "get_earnings_calendar": GetEarningsCalendar,
    "get_index_quotes": GetIndexQuotes,  # E34.9: live VIX for the engine
}


def prepare_data_read(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """The exact arguments to send for data tool *name*, or raise (pure, no I/O)."""
    model = DATA_READS.get(name)
    if model is None:
        msg = f"Robinhood tool {name!r} refused: not a data read (D143)"
        raise ToolNotAllowed(msg)
    try:
        args = model.model_validate(arguments or {})
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
        msg = f"{name}: invalid arguments {fields}"
        raise ToolArgumentsError(msg) from None
    return args.model_dump(mode="json", exclude_none=True)


def check_data_schema(tools: list[dict[str, Any]]) -> SchemaCheck:
    """The data tools of a ``tools/list`` answer against their own lock."""
    return check_schema(tools, load_lock(DATA_LOCK_PATH), DATA_READS)


def require_data_schema(tools: list[dict[str, Any]]) -> None:
    """Raise :class:`DataToolDriftError` on drift or a lost ``readOnlyHint``."""
    check = check_data_schema(tools)
    if not check.ok:
        what = f"missing {check.missing}" if check.missing else "input schema changed"
        msg = f"Robinhood data tools {what}; re-pin with `arc robinhood tools --write-data-lock`"
        raise DataToolDriftError(msg)
    writable = sorted(
        str(t["name"])
        for t in tools
        if t.get("name") in DATA_READS
        and (t.get("annotations") or {}).get("readOnlyHint") is not True
    )
    if writable:
        msg = f"Robinhood data tools no longer marked read-only: {writable}"
        raise DataToolDriftError(msg)
