"""Canonical JSON and its hash: the lock on pre-registered specs."""

from __future__ import annotations

import hashlib
import json
from typing import Any

__all__ = ["canonical_dumps", "document_hash"]


def canonical_dumps(doc: Any) -> str:
    """*doc* as canonical JSON: sorted keys, no whitespace, non-ASCII kept."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def document_hash(doc: Any) -> str:
    """SHA-256 hex of :func:`canonical_dumps` (also locks E7.12 backtest study specs)."""
    return hashlib.sha256(canonical_dumps(doc).encode()).hexdigest()
