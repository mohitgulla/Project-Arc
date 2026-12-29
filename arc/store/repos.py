"""SQLite-backed repositories for every audit entity.

Each repository operates on a ``sqlite3.Connection`` passed at
construction time.  Writes are explicit (no implicit commits).

Order-related writes go through ``OrderRepository``, which enforces
the state machine and writes event rows atomically.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from arc.models import OrderState
from arc.store.order_state import validate_transition

if TYPE_CHECKING:
    from collections.abc import Mapping

log = structlog.get_logger()


def _uuid() -> str:
    return uuid.uuid4().hex[:16]


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------------------------------------------------------------------
# Candidate repository
# ---------------------------------------------------------------------------


class CandidateRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(
        self,
        *,
        ticker: str,
        stance: str,
        catalyst_type: str,
        catalyst_date: str | None = None,
        confidence: float,
        sources: list[str] | None = None,
        created_at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
    ) -> str:
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO candidates
               (id, ticker, stance, catalyst_type, catalyst_date,
                confidence, sources, created_at, run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                ticker,
                stance,
                catalyst_type,
                catalyst_date,
                confidence,
                json.dumps(sources or []),
                created_at or _now_iso(),
                run_id,
            ),
        )
        self.conn.commit()
        return row_id

    def get(self, candidate_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
        return dict(row) if row else None

    # -- Per ticker/day (E4.2 Scalp pipeline) --------------------------------

    def get_for_day(self, ticker: str, day: str) -> dict[str, Any] | None:
        """Return the merged candidate row for *ticker* on ET trading *day*."""
        row = self.conn.execute(
            "SELECT * FROM candidates WHERE ticker = ? AND day = ?", (ticker, day)
        ).fetchone()
        return dict(row) if row else None

    def upsert_for_day(
        self,
        *,
        day: str,
        ticker: str,
        stance: str,
        catalyst_type: str,
        catalyst_date: str | None,
        confidence: float,
        sources: list[str],
        created_at: str,
        run_id: str | None = None,
        corroboration: int | None = None,
    ) -> str:
        """Insert or replace the single candidate row for ``(ticker, day)``.

        The caller is responsible for merging with any existing row first;
        this keeps the original ``id`` and ``created_at`` on update.
        """
        existing = self.get_for_day(ticker, day)
        now = _now_iso()
        if existing is None:
            row_id = _uuid()
            self.conn.execute(
                """INSERT INTO candidates
                   (id, ticker, stance, catalyst_type, catalyst_date, confidence,
                    sources, created_at, run_id, day, updated_at, corroboration)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row_id,
                    ticker,
                    stance,
                    catalyst_type,
                    catalyst_date,
                    confidence,
                    json.dumps(sources),
                    created_at,
                    run_id,
                    day,
                    now,
                    corroboration,
                ),
            )
        else:
            row_id = existing["id"]
            self.conn.execute(
                """UPDATE candidates
                   SET stance = ?, catalyst_type = ?, catalyst_date = ?, confidence = ?,
                       sources = ?, run_id = ?, updated_at = ?, corroboration = ?
                   WHERE id = ?""",
                (
                    stance,
                    catalyst_type,
                    catalyst_date,
                    confidence,
                    json.dumps(sources),
                    run_id,
                    now,
                    corroboration,
                    row_id,
                ),
            )
        self.conn.commit()
        return row_id

    def list_for_day(self, day: str, *, min_confidence: float = 0.0) -> list[dict[str, Any]]:
        """Candidates for *day* at or above *min_confidence*, best first."""
        rows = self.conn.execute(
            """SELECT * FROM candidates
               WHERE day = ? AND confidence >= ?
               ORDER BY confidence DESC, ticker ASC""",
            (day, min_confidence),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Proposal repository
# ---------------------------------------------------------------------------


class ProposalRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(
        self,
        *,
        candidate_id: str,
        proposal_hash: str,
        structure_json: str,
        thesis: str,
        quant_json: str,
        risk_narrative: str = "",
        sizing_json: str,
        expires_at: str,
        created_at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
        day: str | None = None,
        ticker: str | None = None,
        kind: str = "open",
        swap_id: str | None = None,
        chain_run_id: str | None = None,
        fingerprint: str | None = None,
        spot: str | None = None,
        regime: str | None = None,
        commit: bool = True,
    ) -> str:
        """Insert a proposal; ``kind`` is ``open`` (new structure) or ``close`` (an exit).

        ``swap_id`` links the two proposals of an E6.4 close-to-reallocate swap.
        E5.9 (D33): ``chain_run_id`` keys per-chain idempotency (one open per ticker
        per chain); ``fingerprint`` / ``spot`` / ``regime`` feed the idea dedupe.
        """
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO proposals
               (id, candidate_id, proposal_hash, structure_json, thesis,
                quant_json, risk_narrative, sizing_json, expires_at, created_at, run_id,
                day, ticker, kind, swap_id, chain_run_id, fingerprint, spot, regime)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                candidate_id,
                proposal_hash,
                structure_json,
                thesis,
                quant_json,
                risk_narrative,
                sizing_json,
                expires_at,
                created_at or _now_iso(),
                run_id,
                day,
                ticker,
                kind,
                swap_id,
                chain_run_id,
                fingerprint,
                spot,
                regime,
            ),
        )
        if commit:
            self.conn.commit()
        return row_id

    def get_by_hash(self, proposal_hash: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM proposals WHERE proposal_hash = ?", (proposal_hash,)
        ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Gate decision repository
# ---------------------------------------------------------------------------


class GateDecisionRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(
        self,
        *,
        proposal_hash: str,
        passed: bool,
        violations: list[str] | None = None,
        token: str | None = None,
        account_snapshot: dict[str, Any] | None = None,
        decided_at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
        commit: bool = True,
        ref_time: str = "wall",
    ) -> str:
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO gate_decisions
               (id, proposal_hash, passed, violations_json, token,
                account_snapshot, decided_at, run_id, ref_time)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                proposal_hash,
                1 if passed else 0,
                json.dumps(violations or []),
                token,
                json.dumps(account_snapshot or {}),
                decided_at or _now_iso(),
                run_id,
                ref_time,
            ),
        )
        if commit:
            self.conn.commit()
        return row_id


# ---------------------------------------------------------------------------
# Approval repository
# ---------------------------------------------------------------------------


class ApprovalRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(
        self,
        *,
        proposal_hash: str,
        slack_user: str,
        slack_ts: str,
        decision: str,
        decided_at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
    ) -> str:
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO approvals
               (id, proposal_hash, slack_user, slack_ts, decision, decided_at, run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                proposal_hash,
                slack_user,
                slack_ts,
                decision,
                decided_at or _now_iso(),
                run_id,
            ),
        )
        self.conn.commit()
        return row_id


# ---------------------------------------------------------------------------
# Order repository (event-sourced state machine)
# ---------------------------------------------------------------------------


class OrderRepo:
    """Event-sourced order repository.

    Every ``transition()`` validates the state machine, writes an event
    row, and updates the order's ``state`` + ``updated_at`` atomically.

    Idempotency: ``client_order_id`` is UNIQUE.  ``create()`` with a
    duplicate is a no-op returning the existing order id.

    Event replay: ``transition()`` with an identical
    ``(order_id, from_state, to_state, event_at)`` tuple is a no-op
    (UNIQUE constraint on ``order_events``).
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def create(
        self,
        *,
        proposal_hash: str,
        client_order_id: str,
        run_id: str | None = None,
        id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Create a new order in ``proposed`` state.

        Returns the order id.  If ``client_order_id`` already exists,
        returns the existing id (idempotent).
        """
        existing = self.conn.execute(
            "SELECT id FROM orders WHERE client_order_id = ?", (client_order_id,)
        ).fetchone()
        if existing:
            log.info("order.duplicate_client_id", client_order_id=client_order_id)
            return existing[0]

        row_id = id or _uuid()
        now = created_at or _now_iso()
        self.conn.execute(
            """INSERT INTO orders
               (id, proposal_hash, client_order_id, state, broker_order_id,
                created_at, updated_at, run_id)
               VALUES (?, ?, ?, ?, NULL, ?, ?, ?)""",
            (row_id, proposal_hash, client_order_id, OrderState.PROPOSED.value, now, now, run_id),
        )
        self.conn.commit()
        return row_id

    def get(self, order_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    def get_events(self, order_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM order_events WHERE order_id = ? ORDER BY id", (order_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def transition(
        self,
        *,
        order_id: str,
        to_state: OrderState,
        actor: str = "",
        detail: str = "",
        event_at: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """Transition an order to a new state.

        Raises ``IllegalTransitionError`` on invalid moves.
        Idempotent: replaying the exact same event (same from, to, event_at)
        is a silent no-op.
        """
        order = self.get(order_id)
        if order is None:
            msg = f"Order not found: {order_id}"
            raise ValueError(msg)

        from_state = OrderState(order["state"])
        now = event_at or _now_iso()

        # Idempotency: if this exact event already exists, it's a replay — no-op.
        existing = self.conn.execute(
            """SELECT 1 FROM order_events
               WHERE order_id = ? AND to_state = ? AND event_at = ?""",
            (order_id, to_state.value, now),
        ).fetchone()
        if existing:
            log.info(
                "order.event_replay_noop",
                order_id=order_id,
                to_state=to_state.value,
            )
            return

        validate_transition(from_state, to_state)

        try:
            self.conn.execute(
                """INSERT INTO order_events
                   (order_id, from_state, to_state, actor, detail, event_at, run_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (order_id, from_state.value, to_state.value, actor, detail, now, run_id),
            )
        except sqlite3.IntegrityError:
            # Belt-and-suspenders: concurrent replay.
            log.info(
                "order.event_replay_noop",
                order_id=order_id,
                to_state=to_state.value,
            )
            return

        self.conn.execute(
            "UPDATE orders SET state = ?, updated_at = ? WHERE id = ?",
            (to_state.value, now, order_id),
        )
        self.conn.commit()
        log.info(
            "order.transitioned",
            order_id=order_id,
            from_state=from_state.value,
            to_state=to_state.value,
            actor=actor,
        )

    def set_broker_order_id(self, order_id: str, broker_order_id: str) -> None:
        self.conn.execute(
            "UPDATE orders SET broker_order_id = ? WHERE id = ?",
            (broker_order_id, order_id),
        )
        self.conn.commit()


# ---------------------------------------------------------------------------
# Fill repository
# ---------------------------------------------------------------------------


class FillRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(
        self,
        *,
        order_id: str,
        qty: int,
        price: str,
        filled_at: str | None = None,
        broker_fill_id: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
    ) -> str:
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO fills
               (id, order_id, broker_fill_id, qty, price, filled_at, run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (row_id, order_id, broker_fill_id, qty, price, filled_at or _now_iso(), run_id),
        )
        self.conn.commit()
        return row_id


# ---------------------------------------------------------------------------
# Snapshot repositories (positions, PnL)
# ---------------------------------------------------------------------------


class PositionsSnapshotRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(
        self,
        *,
        positions_json: str,
        snapshot_at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
        commit: bool = True,
    ) -> str:
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO positions_snapshots (id, snapshot_at, positions_json, run_id)
               VALUES (?, ?, ?, ?)""",
            (row_id, snapshot_at or _now_iso(), positions_json, run_id),
        )
        if commit:
            self.conn.commit()
        return row_id


class PnlSnapshotRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def insert(
        self,
        *,
        realized: str,
        unrealized: str,
        total: str,
        details_json: str = "{}",
        snapshot_at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
        commit: bool = True,
    ) -> str:
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO pnl_snapshots
               (id, snapshot_at, realized, unrealized, total, details_json, run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (row_id, snapshot_at or _now_iso(), realized, unrealized, total, details_json, run_id),
        )
        if commit:
            self.conn.commit()
        return row_id

    def daily(self) -> list[dict[str, Any]]:
        """The latest snapshot per ET day (``details_json.day``), oldest day first."""
        rows = self.conn.execute(
            """SELECT * FROM pnl_snapshots
               WHERE json_extract(details_json, '$.day') IS NOT NULL
               ORDER BY json_extract(details_json, '$.day'), snapshot_at, rowid"""
        ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            latest[json.loads(r["details_json"])["day"]] = dict(r)
        return list(latest.values())


# ---------------------------------------------------------------------------
# Halt repository
# ---------------------------------------------------------------------------


class HaltRepo:
    """Persisted kill-switch rows (``halts``: reason, actor, at, cleared_at).

    A row with ``cleared_at IS NULL`` is an active halt. Rows are never deleted,
    so the table is also the halt audit trail. Policy (who may clear, when the
    daily-loss rule trips) lives in :mod:`arc.gate.halt`, not here.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def halt(
        self,
        *,
        reason: str = "",
        actor: str = "",
        kind: str = "manual",
        session_date: str | None = None,
        at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
        scope: str = "all",
        origin_id: str | None = None,
        freeze: Mapping[str, str] | None = None,
    ) -> str:
        """Insert one halt, with the positions it freezes, in one transaction.

        *origin_id*: the audit store's id of the same halt; only the engine's table has
        the column. *freeze*: ``open_structures.id -> why`` (audit store only).
        """
        row_id, when = id or _uuid(), at or _now_iso()
        cols = "id, at, reason, actor, kind, session_date, run_id, scope"
        vals = [row_id, when, reason, actor, kind, session_date, run_id, scope]
        if origin_id is not None:
            cols += ", origin_id"
            vals.append(origin_id)
        marks = ", ".join("?" * len(vals))
        try:
            self.conn.execute(f"INSERT INTO halts ({cols}) VALUES ({marks})", vals)  # noqa: S608 - fixed names
            self._freeze(row_id, freeze or {}, at=when, run_id=run_id)
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()
        log.info("halt.set", halt_id=row_id, kind=kind, actor=actor, reason=reason, scope=scope)
        return row_id

    def _freeze(
        self, halt_id: str, positions: Mapping[str, str], *, at: str, run_id: str | None
    ) -> None:
        if positions:
            self.conn.executemany(
                """INSERT INTO halt_positions (halt_id, structure_id, reason, at, run_id)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                [(halt_id, sid, why, at, run_id) for sid, why in positions.items()],
            )

    def freeze(
        self,
        halt_id: str,
        positions: Mapping[str, str],
        *,
        at: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """Freeze more positions under an existing halt (E34.4)."""
        self._freeze(halt_id, positions, at=at or _now_iso(), run_id=run_id)
        self.conn.commit()

    def frozen(self) -> dict[str, str]:
        """``structure id -> why`` for every position an active halt freezes (E34.4).

        Empty on a store without the table (the engine's, or one not migrated yet):
        nothing was ever frozen there.
        """
        if not self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'halt_positions'"
        ).fetchone():
            return {}
        rows = self.conn.execute(
            """SELECT p.structure_id, p.reason FROM halt_positions p
               JOIN halts h ON h.id = p.halt_id
               WHERE h.cleared_at IS NULL ORDER BY p.at DESC, p.rowid DESC"""
        ).fetchall()
        return {str(r[0]): str(r[1]) for r in rows}  # the oldest reason wins

    def origins(self) -> dict[str, str | None]:
        """Engine store only: ``halt id -> audit store's id of the same halt`` (all rows)."""
        return {str(r[0]): r[1] for r in self.conn.execute("SELECT id, origin_id FROM halts")}

    def resume(self, halt_id: str, *, actor: str = "", at: str | None = None) -> bool:
        """Clear one halt row (no-op if already cleared); True when this call cleared it."""
        cur = self.conn.execute(
            "UPDATE halts SET cleared_at = ?, cleared_by = ? WHERE id = ? AND cleared_at IS NULL",
            (at or _now_iso(), actor, halt_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def clear_all(self, *, actor: str, at: str | None = None) -> int:
        """Clear every active halt atomically; returns how many rows were cleared."""
        cur = self.conn.execute(
            "UPDATE halts SET cleared_at = ?, cleared_by = ? WHERE cleared_at IS NULL",
            (at or _now_iso(), actor),
        )
        self.conn.commit()
        log.info("halt.cleared", actor=actor, count=cur.rowcount)
        return cur.rowcount

    def active(self) -> list[dict[str, Any]]:
        """Active (uncleared) halts, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM halts WHERE cleared_at IS NULL ORDER BY at, rowid"
        ).fetchall()
        return [dict(r) for r in rows]

    def exists_for_reason(self, *, actor: str, reason: str, session_date: str) -> bool:
        """True if *actor* raised a halt with *reason* in ``session_date`` (cleared or not)."""
        row = self.conn.execute(
            """SELECT 1 FROM halts WHERE actor = ? AND reason = ? AND session_date = ?
               LIMIT 1""",
            (actor, reason, session_date),
        ).fetchone()
        return row is not None

    def exists_for_session(self, *, kind: str, session_date: str) -> bool:
        """True if a halt of ``kind`` was ever raised for ``session_date`` (cleared or not)."""
        row = self.conn.execute(
            "SELECT 1 FROM halts WHERE kind = ? AND session_date = ? LIMIT 1",
            (kind, session_date),
        ).fetchone()
        return row is not None

    def is_halted(self) -> bool:
        """True if there is an active (uncleared) halt."""
        row = self.conn.execute("SELECT 1 FROM halts WHERE cleared_at IS NULL LIMIT 1").fetchone()
        return row is not None


# ---------------------------------------------------------------------------
# Tax lot repository
# ---------------------------------------------------------------------------


class TaxLotRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def open_lot(
        self,
        *,
        order_id: str,
        ticker: str,
        occ_symbol: str,
        side: str,
        qty: int,
        open_price: str,
        opened_at: str | None = None,
        run_id: str | None = None,
        id: str | None = None,
    ) -> str:
        row_id = id or _uuid()
        self.conn.execute(
            """INSERT INTO tax_lots
               (id, order_id, ticker, occ_symbol, side, qty, open_price,
                opened_at, run_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row_id,
                order_id,
                ticker,
                occ_symbol,
                side,
                qty,
                open_price,
                opened_at or _now_iso(),
                run_id,
            ),
        )
        self.conn.commit()
        return row_id

    def close_lot(
        self,
        lot_id: str,
        *,
        close_price: str,
        realized_pnl: str,
        closed_at: str | None = None,
    ) -> None:
        self.conn.execute(
            """UPDATE tax_lots
               SET close_price = ?, realized_pnl = ?, closed_at = ?
               WHERE id = ? AND closed_at IS NULL""",
            (close_price, realized_pnl, closed_at or _now_iso(), lot_id),
        )
        self.conn.commit()

    def with_structure(self) -> list[dict[str, Any]]:
        """Every lot with the proposal hash of the order that opened it (one structure each)."""
        rows = self.conn.execute(
            """SELECT l.*, o.proposal_hash AS structure_hash
               FROM tax_lots l LEFT JOIN orders o ON o.id = l.order_id
               ORDER BY l.opened_at, l.rowid"""
        ).fetchall()
        return [dict(r) for r in rows]

    def set_prices(
        self,
        lot_id: str,
        *,
        open_price: str | None = None,
        close_price: str | None = None,
        commit: bool = True,
    ) -> None:
        """Replace a lot's open and/or close price (e.g. mid at proposal -> broker fill)."""
        if open_price is not None:
            self.conn.execute(
                "UPDATE tax_lots SET open_price = ? WHERE id = ?", (open_price, lot_id)
            )
        if close_price is not None:
            self.conn.execute(
                "UPDATE tax_lots SET close_price = ? WHERE id = ?", (close_price, lot_id)
            )
        if commit:
            self.conn.commit()

    def mark_wash_sale(self, lot_id: str, *, commit: bool = True) -> None:
        self.conn.execute("UPDATE tax_lots SET wash_sale = 1 WHERE id = ?", (lot_id,))
        if commit:
            self.conn.commit()

    def open_lots_for_ticker(self, ticker: str, *, days: int = 30) -> list[dict[str, Any]]:
        """Return lots closed within ``days`` for wash-sale checking."""
        rows = self.conn.execute(
            """SELECT * FROM tax_lots
               WHERE ticker = ?
                 AND closed_at IS NOT NULL
                 AND julianday('now') - julianday(closed_at) <= ?""",
            (ticker, days),
        ).fetchall()
        return [dict(r) for r in rows]
