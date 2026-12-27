"""Schema-drift check for the allow-listed Robinhood MCP tools (E29.1, D142).

:func:`schema_hash` is the sha256 of the canonical JSON (sorted keys, no
whitespace) of ``{tool name: inputSchema}`` over the allow-listed tools a
``tools/list`` answer offers, with every ``description`` string removed at any
depth. Descriptions (tool- and property-level) and output schemas are left out:
they change wording often and do not change what Arc sends.

The expected value is committed in ``schema_lock.json`` beside this module,
computed from ``tests/fixtures/robinhood/tools_list.json`` (the live snapshot of
2026-12-23, E29.2; re-pin with ``arc robinhood tools --snapshot … --write-lock``).
A mismatch is schema drift; E29.5 turns it into a kill switch that blocks opens.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from arc.broker.robinhood.tools import ALLOWED_TOOLS

if TYPE_CHECKING:
    from collections.abc import Collection

__all__ = ["LOCK_PATH", "SchemaCheck", "SchemaLock", "check_schema", "load_lock", "schema_hash"]

LOCK_PATH = Path(__file__).with_name("schema_lock.json")


def _strip_descriptions(node: Any) -> Any:
    """*node* without any ``description`` string, at any depth (E29.2).

    The live schemas carry a ``description`` on every property; Robinhood rewords
    them often, and they do not change what Arc sends. A property literally named
    ``description`` (a dict value under ``properties``) is kept.
    """
    if isinstance(node, dict):
        return {
            k: _strip_descriptions(v)
            for k, v in node.items()
            if not (k == "description" and isinstance(v, str))
        }
    if isinstance(node, list):
        return [_strip_descriptions(v) for v in node]
    return node


def _schemas(tools: list[dict[str, Any]], names: Collection[str]) -> dict[str, Any]:
    return {
        str(t["name"]): _strip_descriptions(t.get("inputSchema") or {})
        for t in tools
        if isinstance(t, dict) and t.get("name") in names
    }


def schema_hash(tools: list[dict[str, Any]], names: Collection[str] = ALLOWED_TOOLS) -> str:
    """The hash over the tools in *names* (default: the live allow-list)."""
    canon = json.dumps(_schemas(tools, names), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


class SchemaLock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sha256: str
    tools: list[str]
    source: str


def load_lock(path: Path = LOCK_PATH) -> SchemaLock:
    return SchemaLock.model_validate(json.loads(path.read_text()))


class SchemaCheck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    expected: str
    actual: str
    missing: list[str]  # allow-listed tools the server does not offer
    changed: bool  # hash differs


def check_schema(
    tools: list[dict[str, Any]],
    lock: SchemaLock | None = None,
    names: Collection[str] = ALLOWED_TOOLS,
) -> SchemaCheck:
    lock = lock or load_lock()
    actual = schema_hash(tools, names)
    offered = set(_schemas(tools, names))
    missing = sorted(set(names) - offered)
    changed = actual != lock.sha256
    return SchemaCheck(
        ok=not changed and not missing,
        expected=lock.sha256,
        actual=actual,
        missing=missing,
        changed=changed,
    )
