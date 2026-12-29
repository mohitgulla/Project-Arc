"""The one INSERT into the append-only ``decisions`` table (migration 009).

Plain values in, no vocabulary check: :class:`arc.journal.store.JournalStore` validates for
the pipeline, and :mod:`arc.rules.alerts` writes its one fixed row without the journal.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

from arc.utils.timestamps import to_db

if TYPE_CHECKING:
    import datetime as _dt
    import sqlite3
    from collections.abc import Mapping

__all__ = ["insert_decision", "new_decision_id"]


def new_decision_id() -> str:
    return f"dec-{uuid.uuid4().hex[:16]}"


def insert_decision(
    conn: sqlite3.Connection,
    *,
    persona: str,
    stage: str,
    subject: str,
    choice: str,
    reason_code: str,
    at: _dt.datetime,
    payload: Mapping[str, Any],
    id: str | None = None,  # noqa: A002 - the column name
    reason_text: str = "",
    confidence: float | None = None,
    chain_run_id: str | None = None,
    run_id: str | None = None,
    inputs_snapshot_id: str | None = None,
    persona_call_id: str | None = None,
    proposal_hash: str | None = None,
    supersedes_id: str | None = None,
) -> None:
    """Append one row. Does not commit: the caller's own write does."""
    conn.execute(
        """INSERT INTO decisions
           (id, chain_run_id, run_id, persona, stage, subject, choice, reason_code,
            reason_text, confidence, inputs_snapshot_id, persona_call_id, proposal_hash,
            payload, supersedes_id, at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            id or new_decision_id(),
            chain_run_id,
            run_id,
            persona,
            stage,
            subject,
            choice,
            reason_code,
            reason_text,
            confidence,
            inputs_snapshot_id,
            persona_call_id,
            proposal_hash,
            json.dumps(payload, sort_keys=True, default=str),
            supersedes_id,
            to_db(at),
        ),
    )
