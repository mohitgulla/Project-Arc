"""Copy rows between two audit stores (same ids, idempotent).

Moved out of ``arc.experiments.runner`` (E29.6b) so two callers share one copy path:
an experiment arm reading control (D69 / D106) and the live store reading the paper
store's market data (:mod:`arc.live_inputs`, D142). *control* is always the source and
is only read; *arm* is the store written to.
"""

from __future__ import annotations

import datetime as _dt
import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Mapping

    from arc.routines.config import RoutinesConfig

__all__ = ["copy_candidates", "copy_entries", "copy_raw_docs", "copy_rows", "sync_raw_docs"]

_INGEST_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"  # raw_docs.ingested_at (arc.ingest.store)


def copy_entries(
    control: sqlite3.Connection,
    arm: sqlite3.Connection,
    rows: list[sqlite3.Row],
    routines: RoutinesConfig,
    *,
    chain_run_id: str | None = None,
    run_ids: Mapping[str, str] | None = None,
) -> int:
    """Insert control's context rows into the arm store (same ids), superseding like a write.

    E15.11: a ``candidate`` entry brings its ``candidates`` row along in the same
    transaction (:func:`_target_candidate_payload`), so ``proposals.candidate_id`` always
    resolves in the arm, whichever path copied the entry.
    """
    from arc.context.store import Supersede

    n = 0
    with arm:
        for r in rows:
            if arm.execute("SELECT 1 FROM context_entries WHERE id = ?", (r["id"],)).fetchone():
                continue
            payload = r["payload"]
            if r["kind"] == "candidate":
                payload = _target_candidate_payload(control, arm, payload)
            policy = routines.context_ttl.get(r["kind"])
            if policy is None or policy.supersede is Supersede.LATEST:
                arm.execute(
                    """UPDATE context_entries SET status = 'superseded'
                       WHERE kind = ? AND subject = ? AND status = 'active'""",
                    (r["kind"], r["subject"]),
                )
            run_id = (run_ids or {}).get(r["run_id"], r["run_id"])
            arm.execute(
                """INSERT INTO context_entries
                   (id, kind, subject, payload, schema_version, produced_by, run_id,
                    chain_run_id, created_at, valid_from, expires_at, supersedes_id, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'active')""",
                (
                    r["id"],
                    r["kind"],
                    r["subject"],
                    payload,
                    r["schema_version"],
                    r["produced_by"],
                    run_id,
                    chain_run_id or r["chain_run_id"],
                    r["created_at"],
                    r["valid_from"],
                    r["expires_at"],
                ),
            )
            n += 1
    return n


def _target_candidate_payload(
    control: sqlite3.Connection, arm: sqlite3.Connection, payload: str
) -> str:
    """E15.11: make a copied ``candidate`` entry's ``id`` resolve in the arm store.

    ``proposals.candidate_id`` references ``candidates(id)`` and ``candidates`` is
    unique per ``(ticker, day)``. Two paths used to leave the id dangling (``quant.propose``
    then failed ``FOREIGN KEY constraint failed``, XP-1 2026-10-16 / XP-2 2026-10-20):

    * the entry came through :func:`_reuse_upstream` (control's Research run, e.g. a
      re-armed pullback watch's candidate), which copied entries but never their rows;
    * the arm already holds its own row for that ``(ticker, day)`` under another id
      (its own Research wrote it before a fork), so ``INSERT OR IGNORE`` of control's
      row was a silent no-op.

    Control's row is copied when the arm has none for the ticker/day; when the arm has
    one under another id, the entry's ``id`` is pointed at the arm's row (the arm's view
    of the same candidate). Called inside the caller's transaction.
    """
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return payload
    cid = data.get("id") if isinstance(data, dict) else None
    if not cid or arm.execute("SELECT 1 FROM candidates WHERE id = ?", (cid,)).fetchone():
        return payload
    cur = control.execute("SELECT * FROM candidates WHERE id = ?", (cid,))
    found = cur.fetchone()
    if found is None:  # control has no row either: nothing to copy (propose skips it)
        return payload
    src = dict(zip([d[0] for d in cur.description], tuple(found), strict=True))
    if src["day"] is not None:
        mine = arm.execute(
            "SELECT id FROM candidates WHERE ticker = ? AND day = ?", (src["ticker"], src["day"])
        ).fetchone()
        if mine is not None:
            return json.dumps({**data, "id": mine[0]}, sort_keys=True)
    arm_cols = {c[1] for c in arm.execute("PRAGMA table_info(candidates)")}
    keep = [c for c in src if c in arm_cols]
    arm.execute(
        f"INSERT INTO candidates ({', '.join(keep)}) "  # noqa: S608 - column names from PRAGMA
        f"VALUES ({', '.join('?' * len(keep))})",
        tuple(src[c] for c in keep),
    )
    return payload


def sync_raw_docs(
    control: sqlite3.Connection,
    arm: sqlite3.Connection,
    *,
    as_of: _dt.datetime,
    since: _dt.datetime | None = None,
) -> int:
    """Control's raw docs ingested in the 2 days up to *as_of* that the arm store lacks.

    ``ingested_at`` is ISO-8601 UTC text (``arc.ingest.store``), compared as text.
    """
    utc = as_of.astimezone(_dt.UTC)
    floor = utc - _dt.timedelta(days=2)
    if since is not None:
        floor = max(floor, since.astimezone(_dt.UTC))
    ids = [
        r[0]
        for r in control.execute(
            """SELECT id FROM raw_docs WHERE ingested_at <= ? AND ingested_at >= ?
               ORDER BY ingested_at, id""",
            (utc.strftime(_INGEST_FMT), floor.strftime(_INGEST_FMT)),
        )
    ]
    return copy_raw_docs(control, arm, ids)


def copy_candidates(
    control: sqlite3.Connection, arm: sqlite3.Connection, rows: list[sqlite3.Row]
) -> int:
    """The ``candidates`` rows behind copied ``candidate`` entries (same ids; skip existing)."""
    ids = sorted({str(i) for r in rows if (i := json.loads(r["payload"]).get("id"))})
    return copy_rows(control, arm, "candidates", ids)


def copy_raw_docs(control: sqlite3.Connection, arm: sqlite3.Connection, ids: list[str]) -> int:
    """E13.12: control's raw docs *ids* into the arm store for the arm's own Scalp.

    The Scalp bookkeeping (``scalped_at`` / ``scalp_run_id`` / ``scalp_status``) is kept
    per store: a copied doc arrives unread, except an ingest-time ``filtered`` close
    (D55), which is part of the doc, not of a Scalp run. Existing rows are untouched.
    """
    from arc.ingest.store import FILTERED_STATUS

    def reset(row: dict[str, Any]) -> dict[str, Any]:
        filtered = row.get("scalp_status") == FILTERED_STATUS
        return {
            **row,
            "scalped_at": row.get("scalped_at") if filtered else None,
            "scalp_run_id": None,
            "scalp_status": FILTERED_STATUS if filtered else None,
        }

    return copy_rows(control, arm, "raw_docs", ids, transform=reset)


def copy_rows(
    control: sqlite3.Connection,
    arm: sqlite3.Connection,
    table: str,
    ids: list[str],
    *,
    transform: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> int:
    if not ids:
        return 0
    cols = [r[1] for r in control.execute(f"PRAGMA table_info({table})")]
    arm_cols = {r[1] for r in arm.execute(f"PRAGMA table_info({table})")}
    keep = [c for c in cols if c in arm_cols]
    n = 0
    with arm:
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            have = {
                r[0]
                for r in arm.execute(
                    f"SELECT id FROM {table} WHERE id IN ({marks})",  # noqa: S608
                    chunk,
                )
            }
            for r in control.execute(
                f"SELECT * FROM {table} WHERE id IN ({marks})",  # noqa: S608
                chunk,
            ):
                row = {c: r[c] for c in keep}
                if row["id"] in have:
                    continue
                if transform is not None:
                    row = transform(row)
                cur = arm.execute(
                    f"INSERT OR IGNORE INTO {table} ({', '.join(keep)}) "  # noqa: S608
                    f"VALUES ({', '.join('?' * len(keep))})",
                    tuple(row[c] for c in keep),
                )
                n += cur.rowcount
    return n
