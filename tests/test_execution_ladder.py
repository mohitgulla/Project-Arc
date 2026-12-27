"""The D24 price-band ladder (E6.2): steps, cancel-confirm, fills, position model, journal.

The broker is a scripted fake: each submitted attempt gets a list of statuses
that ``order_status`` returns in turn (the last one repeats). The clock is fake
and ``sleep`` advances it, so a 60 s step runs instantly.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal as D
from typing import TYPE_CHECKING

import pytest
import requests
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st_
from structlog.testing import capture_logs

from arc.broker.base import BrokerOrderStatus, MlegOrder
from arc.execution.ladder import ExecStatus, execute, fill_net_price
from arc.gate import HaltSwitch, issue_token, proposal_hash
from arc.gate.band import PriceBand
from arc.models import ApprovalDecision, ApprovalRecord, GateDecision, Proposal
from arc.store.db import connect
from arc.store.execution import ExecutionRepo, OpenStructureRepo
from arc.store.migrate import migrate
from arc.store.repos import CandidateRepo, HaltRepo, OrderRepo, ProposalRepo
from tests import test_execution_submit as S

if TYPE_CHECKING:
    import sqlite3

    from arc.config import ArcSettings

SECRET = S.SECRET
NOW = S.NOW
BAND = PriceBand(lo=D("-0.85"), hi=D("-0.76"), max_steps=3)  # -0.85 -0.82 -0.79 -0.76


class Clock:
    def __init__(self) -> None:
        self.t = NOW

    def __call__(self) -> dt.datetime:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += dt.timedelta(seconds=s)


def st(
    bid: str, status: str, filled: int = 0, price: str | None = None, side: str | None = None
) -> BrokerOrderStatus:
    return BrokerOrderStatus(
        broker_order_id=bid,
        status=status,
        filled_qty=D(filled),
        filled_avg_price=D(price) if price is not None else None,
        side=side,
    )


class ScriptedBroker:
    """Attempt k returns ``scripts[k]`` statuses in order; the last one repeats.

    ``cancel_script[k]`` (optional) replaces the remaining statuses once cancel is called.
    Records every call so tests can check ordering (one working order at a time).
    """

    def __init__(
        self,
        scripts: list[list[str]],
        cancel_scripts: dict[int, list[tuple[str, int]]] | None = None,
        fills: dict[int, tuple[int, str]] | None = None,
        sides: dict[int, str] | None = None,
    ) -> None:
        self.scripts = scripts
        self.sides = sides or {}
        self.cancel_scripts = cancel_scripts or {}
        self.fills = fills or {}
        self.orders: list[MlegOrder] = []
        self.calls: list[tuple[str, int, str]] = []
        self._queue: dict[str, list[tuple[str, int]]] = {}
        self.working: set[str] = set()
        self.max_working = 0

    def submit_mleg(self, order: MlegOrder) -> str:
        k = len(self.orders)
        self.orders.append(order)
        bid = f"brk-{k}"
        filled = self.fills.get(k, (0, ""))[0]
        self._queue[bid] = [
            (s, filled if s in ("filled", "partially_filled") else 0) for s in self.scripts[k]
        ]
        self.calls.append(("submit", k, str(order.limit_price)))
        self.working.add(bid)
        self.max_working = max(self.max_working, len(self.working))
        return bid

    def cancel(self, broker_order_id: str) -> None:
        k = int(broker_order_id.split("-")[1])
        self.calls.append(("cancel", k, ""))
        if k in self.cancel_scripts:
            self._queue[broker_order_id] = list(self.cancel_scripts[k])

    def order_status(self, broker_order_id: str) -> BrokerOrderStatus:
        k = int(broker_order_id.split("-")[1])
        q = self._queue[broker_order_id]
        status, filled = q.pop(0) if len(q) > 1 else q[0]
        self.calls.append(("status", k, status))
        if status in ("filled", "canceled", "expired", "rejected"):
            self.working.discard(broker_order_id)
        price = self.fills.get(k, (0, None))[1] if filled else None
        return st(broker_order_id, status, filled, price, self.sides.get(k))


def cfg(**kw: object) -> ArcSettings:
    base: dict[str, object] = {"execution_step_seconds": 60, "execution_poll_seconds": 2.0}
    base.update(kw)
    return S.cfg(**base)


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


def seed(conn: sqlite3.Connection, p: Proposal) -> None:
    cid = CandidateRepo(conn).insert(
        ticker="SPY", stance="bullish", catalyst_type="t", confidence=0.7, id=p.candidate_id
    )
    assert cid == p.candidate_id
    ProposalRepo(conn).insert(
        candidate_id=cid,
        proposal_hash=proposal_hash(p),
        structure_json=p.structure.model_dump_json(),
        thesis=p.thesis,
        quant_json=p.quant.model_dump_json(),
        sizing_json=p.sizing.model_dump_json(),
        expires_at=p.expires_at.isoformat(),
        ticker="SPY",
    )


def approved(p: Proposal) -> ApprovalRecord:
    return ApprovalRecord(
        proposal_hash=proposal_hash(p),
        slack_user="U0C5KUMH28G",
        slack_ts="1.0",
        decision=ApprovalDecision.APPROVED,
        at=NOW - dt.timedelta(minutes=1),
    )


def gated(p: Proposal, band: PriceBand | None = BAND) -> GateDecision:
    d = GateDecision(proposal_hash=proposal_hash(p), passed=True)
    return issue_token(d, p, secret=SECRET.encode(), now=NOW, band=band)


def run(conn, broker, *, p: Proposal | None = None, decision=None, config=None, clock=None, **kw):
    p = p or S.proposal(expires_at=NOW + dt.timedelta(minutes=20))
    if not conn.execute("SELECT 1 FROM proposals").fetchone():
        seed(conn, p)
    c = clock or Clock()
    return execute(
        p,
        decision or gated(p),
        approved(p),
        conn=conn,
        broker=broker,
        config=config or cfg(),
        halt=HaltSwitch(HaltRepo(conn)),
        clock=c,
        sleep=c.sleep,
        **kw,
    )


def journal(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute("SELECT choice, reason_code FROM decisions ORDER BY rowid").fetchall()
    return [(r[0], r[1]) for r in rows]


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


def test_fills_at_mid(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["new", "filled"]], fills={0: (2, "-0.85")})
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED
    assert out.steps_used == 0 and out.filled_qty == 2 and out.fill_price == D("-0.85")
    (order,) = b.orders
    assert order.limit_price == D("-0.85") and order.client_order_id.endswith(".s0")
    assert ("cancel", 0, "") not in b.calls
    ex = ExecutionRepo(conn).get(out.proposal_hash)
    assert ex is not None and ex["status"] == "filled" and ex["attempts"] == 1
    (os_,) = OpenStructureRepo(conn).list_open()
    assert os_["contracts"] == 2 and D(os_["entry_net"]) == D("-0.85")
    lots = conn.execute("SELECT occ_symbol, side, qty FROM tax_lots ORDER BY occ_symbol").fetchall()
    assert [tuple(r) for r in lots] == [(S.LP, "long", 2), (S.SP, "short", 2)]
    fills = conn.execute("SELECT qty, price FROM fills").fetchall()
    assert [tuple(r) for r in fills] == [(2, "-0.85")]
    assert ("filled", "order:filled") in journal(conn)


def test_steps_through_band_then_fills(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker(
        [["new"], ["new"], ["new", "filled"]],
        cancel_scripts={0: [("pending_cancel", 0), ("canceled", 0)], 1: [("canceled", 0)]},
        fills={2: (2, "-0.79")},
    )
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED and out.steps_used == 2
    assert [o.limit_price for o in b.orders] == [D("-0.85"), D("-0.82"), D("-0.79")]
    assert [o.client_order_id[-3:] for o in b.orders] == [".s0", ".s1", ".s2"]
    assert all(BAND.contains(o.limit_price) for o in b.orders)
    assert b.max_working == 1, "never two working orders"
    states = conn.execute("SELECT state FROM orders ORDER BY created_at, rowid").fetchall()
    assert [r[0] for r in states] == ["cancelled", "cancelled", "filled"]
    codes = [c for _, c in journal(conn)]
    assert codes.count("order:step") == 3 and codes.count("order:timeout_cancelled") == 2


def test_next_attempt_waits_for_cancel_confirm(conn: sqlite3.Connection) -> None:
    """D28: attempt k+1 is sent only after the broker reports attempt k canceled."""
    b = ScriptedBroker(
        [["new"], ["new", "filled"]],
        cancel_scripts={0: [("pending_cancel", 0)] * 3 + [("canceled", 0)]},
        fills={1: (2, "-0.82")},
    )
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED and out.steps_used == 1
    submit_1 = b.calls.index(("submit", 1, "-0.82"))
    canceled_0 = b.calls.index(("status", 0, "canceled"))
    assert canceled_0 < submit_1
    pending = [i for i, c in enumerate(b.calls) if c == ("status", 0, "pending_cancel")]
    assert len(pending) == 3 and max(pending) < submit_1


def test_cancel_never_confirmed_stops_the_ladder(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["new"]], cancel_scripts={0: [("pending_cancel", 0)]})
    out = run(conn, b, config=cfg(execution_cancel_confirm_seconds=10))
    assert out.status is ExecStatus.UNCONFIRMED
    assert len(b.orders) == 1
    assert ("failed", "order:cancel_unconfirmed") in journal(conn)
    ex = ExecutionRepo(conn).get(out.proposal_hash)
    assert ex is not None and ex["status"] == "unconfirmed"


def test_fill_during_cancel_stops_ladder(conn: sqlite3.Connection) -> None:
    """The cancel races a fill: record the fill, send nothing more."""
    b = ScriptedBroker(
        [["new"]],
        cancel_scripts={0: [("pending_cancel", 0), ("filled", 2)]},
        fills={0: (2, "-0.85")},
    )
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED and out.steps_used == 0
    assert len(b.orders) == 1
    assert out.structure_id is not None


def test_partial_fill_then_cancel_stops(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker(
        [["new"]],
        cancel_scripts={0: [("canceled", 1)]},
        fills={0: (1, "-0.85")},
    )
    out = run(conn, b)
    assert out.status is ExecStatus.PARTIALLY_FILLED and out.filled_qty == 1
    assert len(b.orders) == 1
    (os_,) = OpenStructureRepo(conn).list_open()
    assert os_["contracts"] == 1
    states = [r[0] for r in conn.execute("SELECT to_state FROM order_events ORDER BY id")]
    assert states[-2:] == ["partially_filled", "cancelled"]


def test_no_fill_cancels_after_last_attempt(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["new"]] * 4, cancel_scripts={k: [("canceled", 0)] for k in range(4)})
    clock = Clock()
    out = run(conn, b, clock=clock)
    assert out.status is ExecStatus.CANCELLED and out.filled_qty == 0
    assert [o.limit_price for o in b.orders] == list(BAND.ladder(D("0.01")))
    assert b.orders[-1].limit_price == BAND.hi
    assert "no fill after 4 attempt(s)" in out.detail
    assert clock.t - NOW >= dt.timedelta(seconds=4 * 60)
    assert OpenStructureRepo(conn).list_open() == []


def test_broker_rejects(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["rejected"]])
    out = run(conn, b)
    assert out.status is ExecStatus.REJECTED and len(b.orders) == 1
    assert ("rejected", "order:broker_rejected") in journal(conn)


# ---------------------------------------------------------------------------
# E11.1 (D71): unknown submit state, resolved by client_order_id
# ---------------------------------------------------------------------------


class FaultBroker(ScriptedBroker):
    """``faults[k]`` = (exception, accepted): attempt k raises *exception* from
    ``submit_mleg``; *accepted* means the venue took the order first (so a lookup by
    client id finds it). ``lookup_errors`` makes the first N lookups raise.
    """

    def __init__(
        self,
        scripts: list[list[str]],
        faults: dict[int, tuple[Exception, bool]],
        *,
        lookup_errors: int = 0,
        **kw: object,
    ) -> None:
        super().__init__(scripts, **kw)  # type: ignore[arg-type]
        self.faults = faults
        self.lookup_errors = lookup_errors
        self.by_coid: dict[str, str] = {}
        self.lookups: list[str] = []
        self.coid_cancels: list[str] = []
        self.sent_coids: list[str] = []

    def submit_mleg(self, order: MlegOrder) -> str:
        k = len(self.orders)
        self.sent_coids.append(str(order.client_order_id))
        fault = self.faults.get(k)
        if fault is not None and not fault[1]:
            self.orders.append(order)  # count the attempt; the venue never saw it
            self._queue[f"brk-{k}"] = [("rejected", 0)]
            raise fault[0]
        bid = super().submit_mleg(order)
        self.by_coid[str(order.client_order_id)] = bid
        if fault is not None:
            raise fault[0]
        return bid

    def order_status_by_client_id(self, coid: str) -> BrokerOrderStatus | None:
        self.lookups.append(coid)
        if self.lookup_errors:
            self.lookup_errors -= 1
            raise requests.ConnectionError("lookup down")
        bid = self.by_coid.get(coid)
        return None if bid is None else self.order_status(bid)

    def cancel_by_client_id(self, coid: str) -> None:
        self.coid_cancels.append(coid)


class Api422(Exception):
    status_code = 422


def order_states(conn: sqlite3.Connection, coid_suffix: str) -> list[str]:
    rows = conn.execute(
        """SELECT e.to_state FROM order_events e JOIN orders o ON o.id = e.order_id
           WHERE o.client_order_id LIKE ? ORDER BY e.id""",
        (f"%{coid_suffix}",),
    ).fetchall()
    return [r[0] for r in rows]


def intraday_events(conn: sqlite3.Connection) -> list[dict[str, str]]:
    rows = conn.execute(
        "SELECT payload FROM routine_events WHERE name = 'reconcile.intraday' ORDER BY rowid"
    ).fetchall()
    return [json.loads(r[0]) for r in rows]


def test_submit_timeout_after_broker_accepted_is_adopted_and_filled(
    conn: sqlite3.Connection,
) -> None:
    """The fault-injected submit: the venue took it, the POST timed out reading."""
    b = FaultBroker(
        [["filled"]], {0: (requests.ReadTimeout("read timed out"), True)}, fills={0: (2, "-0.85")}
    )
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED and out.filled_qty == 2
    assert len(b.orders) == 1 and b.lookups == [b.sent_coids[0]]
    (order,) = conn.execute("SELECT state, broker_order_id FROM orders").fetchall()
    assert (order[0], order[1]) == ("filled", "brk-0")
    assert order_states(conn, ".s0")[-3:] == ["approved", "submitted", "filled"]
    assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 1
    ex = ExecutionRepo(conn).get(out.proposal_hash)
    assert ex is not None and ex["status"] == "filled"
    steps = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code = 'order:step'"
    ).fetchall()
    assert len(steps) == 1 and json.loads(steps[0][0])["adopted"] is True
    codes = [c for _, c in journal(conn)]
    assert "order:cancel_unconfirmed" not in codes and "order:unconfirmed" not in codes
    assert intraday_events(conn) == []


def test_adopted_working_order_is_worked_and_cancelled(conn: sqlite3.Connection) -> None:
    """Adopted while still ``new``: normal step/cancel path, then the next step."""
    b = FaultBroker(
        [["new"], ["filled"]],
        {0: (requests.ReadTimeout("t"), True)},
        cancel_scripts={0: [("canceled", 0)]},
        fills={1: (2, "-0.82")},
    )
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED and out.steps_used == 1
    assert ("cancel", 0, "") in b.calls
    assert order_states(conn, ".s0")[-3:] == ["approved", "submitted", "cancelled"]


def test_submit_connect_error_absent_moves_to_next_step(conn: sqlite3.Connection) -> None:
    b = FaultBroker(
        [["rejected"], ["filled"]],
        {0: (requests.ConnectionError("refused"), False)},
        fills={1: (2, "-0.82")},
    )
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED and out.steps_used == 1
    assert [c.rsplit(".", 1)[1] for c in b.sent_coids] == ["s0", "s1"]
    assert b.lookups == [b.sent_coids[0]] * 3  # execution_unknown_submit_lookups
    assert order_states(conn, ".s0")[-2:] == ["approved", "cancelled"]
    assert ("failed", "order:submit_failed") in journal(conn)
    assert b.orders[1].limit_price == D("-0.82"), "next step, never the same price again"


def test_submit_non_transport_error_absent_stops(conn: sqlite3.Connection) -> None:
    """A non-transport error the broker has no order for: cancelled, ladder stops."""
    b = FaultBroker([["rejected"], ["filled"]], {0: (RuntimeError("bad payload"), False)})
    out = run(conn, b)
    assert out.status is ExecStatus.CANCELLED and len(b.sent_coids) == 1
    assert "submit failed" in out.detail
    assert intraday_events(conn) == []


def test_submit_api_4xx_is_rejected(conn: sqlite3.Connection) -> None:
    b = FaultBroker([["rejected"], ["filled"]], {0: (Api422("unprocessable"), False)})
    out = run(conn, b)
    assert out.status is ExecStatus.REJECTED
    assert len(b.lookups) == 1, "a 4xx is an answer: one lookup, no loop"
    assert len(b.sent_coids) == 1
    assert ("rejected", "order:broker_rejected") in journal(conn)
    assert order_states(conn, ".s0")[-2:] == ["approved", "cancelled"]


def test_submit_4xx_duplicate_id_is_adopted(conn: sqlite3.Connection) -> None:
    """422 "client_order_id must be unique" after a retried POST landed: adopted."""
    b = FaultBroker([["filled"]], {0: (Api422("must be unique"), True)}, fills={0: (2, "-0.85")})
    out = run(conn, b)
    assert out.status is ExecStatus.FILLED and len(b.lookups) == 1


def test_submit_unknown_marks_unconfirmed_and_queues_intraday_reconcile(
    conn: sqlite3.Connection,
) -> None:
    b = FaultBroker([["new"]], {0: (requests.ReadTimeout("t"), True)}, lookup_errors=99)
    out = run(conn, b)
    assert out.status is ExecStatus.UNCONFIRMED and len(b.sent_coids) == 1
    assert b.coid_cancels == [b.sent_coids[0]]
    ex = ExecutionRepo(conn).get(out.proposal_hash)
    assert ex is not None and ex["status"] == "unconfirmed"
    (row,) = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code = 'order:cancel_unconfirmed'"
    ).fetchall()
    facts = json.loads(row[0])
    assert facts["lookups"] == 3 and facts["cancel_sent"] is True
    assert "ConnectionError" in facts["lookup_error"]
    (ev,) = intraday_events(conn)
    assert ev["proposal_hash"] == out.proposal_hash and "order state unknown" in ev["reason"]

    from arc.reconcile.intraday import queue_intraday_reconcile

    assert queue_intraday_reconcile(conn, out.proposal_hash, reason="again", now=NOW) is None
    assert len(intraday_events(conn)) == 1, "one event per proposal"


def test_unconfirmed_without_intraday_flag_queues_nothing(conn: sqlite3.Connection) -> None:
    b = FaultBroker([["new"]], {0: (requests.ReadTimeout("t"), True)}, lookup_errors=99)
    out = run(conn, b, config=cfg(execution_intraday_reconcile=False))
    assert out.status is ExecStatus.UNCONFIRMED and intraday_events(conn) == []


def test_cancel_never_confirmed_queues_intraday_reconcile(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["new"]], cancel_scripts={0: [("pending_cancel", 0)]})
    out = run(conn, b, config=cfg(execution_cancel_confirm_seconds=10))
    assert out.status is ExecStatus.UNCONFIRMED
    assert [e["proposal_hash"] for e in intraday_events(conn)] == [out.proposal_hash]


def test_broker_without_client_id_lookup_is_unconfirmed(conn: sqlite3.Connection) -> None:
    class Boom(ScriptedBroker):
        def submit_mleg(self, order: MlegOrder) -> str:
            raise RuntimeError("503")

    out = run(conn, Boom([["new"]]))
    assert out.status is ExecStatus.UNCONFIRMED
    assert (
        "cannot look orders up"
        in conn.execute(
            "SELECT payload FROM decisions WHERE reason_code = 'order:cancel_unconfirmed'"
        ).fetchone()[0]
    )


def test_poll_transport_error_within_deadline_retries(conn: sqlite3.Connection) -> None:
    class Flaky(ScriptedBroker):
        def __init__(self, *a: object, raises: int, **kw: object) -> None:
            super().__init__(*a, **kw)  # type: ignore[arg-type]
            self.raises = raises

        def order_status(self, broker_order_id: str) -> BrokerOrderStatus:
            if self.raises:
                self.raises -= 1
                raise requests.ReadTimeout("poll slow")
            return super().order_status(broker_order_id)

    b = Flaky([["filled"]], raises=1, fills={0: (2, "-0.85")})
    assert run(conn, b).status is ExecStatus.FILLED

    c2 = connect(":memory:")
    migrate(c2)
    b2 = Flaky([["new"]], raises=10**6)
    out = run(c2, b2, config=cfg(execution_cancel_confirm_seconds=10))
    assert out.status is ExecStatus.UNCONFIRMED
    assert ("cancel", 0, "") in b2.calls, "past the deadline the cancel path runs"
    assert len(b2.orders) == 1
    assert "status unreadable" in out.detail


_FAULTS = st_.sampled_from(["ok", "timeout_accepted", "connect_absent", "unknown"])


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(faults=st_.lists(_FAULTS, min_size=4, max_size=4))
def test_same_client_order_id_never_resubmitted(faults: list[str]) -> None:
    """Whatever the fault sequence, each client_order_id reaches submit_mleg at most once."""
    c = connect(":memory:")
    migrate(c)
    fmap: dict[int, tuple[Exception, bool]] = {}
    for k, f in enumerate(faults):
        if f == "timeout_accepted":
            fmap[k] = (requests.ReadTimeout("t"), True)
        elif f == "connect_absent":
            fmap[k] = (requests.ConnectionError("c"), False)
        elif f == "unknown":
            fmap[k] = (requests.ReadTimeout("t"), True)
    errs = 99 if "unknown" in faults else 0
    b = FaultBroker(
        [["new"]] * 4,
        fmap,
        lookup_errors=errs,
        cancel_scripts={k: [("canceled", 0)] for k in range(4)},
    )
    run(c, b)
    assert len(b.sent_coids) == len(set(b.sent_coids))
    suffixes = [x.rsplit(".", 1)[1] for x in b.sent_coids]
    assert suffixes == [f"s{k}" for k in range(len(suffixes))], "steps are monotone"


def test_cancel_error_still_polls(conn: sqlite3.Connection) -> None:
    class CancelBoom(ScriptedBroker):
        def cancel(self, broker_order_id: str) -> None:
            super().cancel(broker_order_id)
            raise RuntimeError("order is not cancelable")

    b = CancelBoom([["new"]], cancel_scripts={0: [("filled", 2)]}, fills={0: (2, "-0.85")})
    assert run(conn, b).status is ExecStatus.FILLED


# ---------------------------------------------------------------------------
# Fail-closed paths
# ---------------------------------------------------------------------------


def test_halt_mid_ladder_stops_next_attempt(conn: sqlite3.Connection) -> None:
    class HaltOnCancel(ScriptedBroker):
        def cancel(self, broker_order_id: str) -> None:
            super().cancel(broker_order_id)
            HaltSwitch(HaltRepo(conn)).halt(actor="U1", reason="vol", now=NOW)

    b = HaltOnCancel([["new"], ["new"]], cancel_scripts={0: [("canceled", 0)]})
    out = run(conn, b)
    assert out.status is ExecStatus.REJECTED
    assert len(b.orders) == 1, "the halt is re-read before every attempt"
    assert ("rejected", "order:refused") in journal(conn)


def test_idempotent_second_call_is_noop(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["filled"]], fills={0: (2, "-0.85")})
    p = S.proposal(expires_at=NOW + dt.timedelta(minutes=20))
    run(conn, b, p=p)
    again = run(conn, b, p=p)
    assert again.status is ExecStatus.ALREADY and len(b.orders) == 1


def test_arc1_token_single_attempt(conn: sqlite3.Connection) -> None:
    p = S.proposal(expires_at=NOW + dt.timedelta(minutes=20))
    b = ScriptedBroker([["new"]], cancel_scripts={0: [("canceled", 0)]})
    out = run(conn, b, p=p, decision=gated(p, band=None))
    assert out.status is ExecStatus.CANCELLED and len(b.orders) == 1
    assert out.band.max_steps == 0
    assert b.orders[0].client_order_id.startswith("arc1.")


def test_invalid_token_refused_without_broker(conn: sqlite3.Connection) -> None:
    p = S.proposal(expires_at=NOW + dt.timedelta(minutes=20))
    bad = GateDecision(proposal_hash=proposal_hash(p), passed=True, token="garbage")
    b = ScriptedBroker([["new"]])
    out = run(conn, b, p=p, decision=bad)
    assert out.status is ExecStatus.REJECTED and b.orders == []
    row = conn.execute("SELECT client_order_id FROM orders").fetchone()
    assert row[0].startswith("invalid-token.")


# ---------------------------------------------------------------------------
# Closing an open structure
# ---------------------------------------------------------------------------


def test_close_reduces_structure_and_closes_lots(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["filled"]], fills={0: (2, "-0.85")})
    opened = run(conn, b)
    assert opened.structure_id is not None
    close_p = S.proposal(
        thesis="exit",
        limit_price=D("0.40"),
        expires_at=NOW + dt.timedelta(minutes=20),
    )
    seed_close = ProposalRepo(conn)
    seed_close.insert(
        candidate_id=close_p.candidate_id,
        proposal_hash=proposal_hash(close_p),
        structure_json=close_p.structure.model_dump_json(),
        thesis=close_p.thesis,
        quant_json=close_p.quant.model_dump_json(),
        sizing_json=close_p.sizing.model_dump_json(),
        expires_at=close_p.expires_at.isoformat(),
        ticker="SPY",
        kind="close",
    )
    band = PriceBand(lo=D("0.40"), hi=D("0.40"), max_steps=0)
    b2 = ScriptedBroker([["filled"]], fills={0: (2, "0.40")})
    out = run(
        conn,
        b2,
        p=close_p,
        decision=gated(close_p, band=band),
        kind="close",
        structure_id=opened.structure_id,
    )
    assert out.status is ExecStatus.FILLED
    row = OpenStructureRepo(conn).get(opened.structure_id)
    assert row is not None and row["status"] == "closed" and D(row["close_net"]) == D("0.40")
    pnl = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code = 'exit:closed'"
    ).fetchone()[0]
    assert json.loads(pnl)["realized_pnl"] == "90.00"  # (0.85 - 0.40) x 100 x 2
    open_lots = conn.execute("SELECT COUNT(*) FROM tax_lots WHERE closed_at IS NULL").fetchone()
    assert open_lots[0] == 0


def test_close_without_structure_id_raises(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker([["filled"]], fills={0: (2, "-0.85")})
    with pytest.raises(ValueError, match="needs the structure"):
        run(conn, b, kind="close")


# ---------------------------------------------------------------------------
# fill price
# ---------------------------------------------------------------------------


def test_fill_net_price_from_legs() -> None:
    s = BrokerOrderStatus(
        broker_order_id="b",
        status="filled",
        filled_qty=D(2),
        legs=[
            {"side": "sell", "filled_qty": "2", "filled_avg_price": "2.05"},
            {"side": "buy", "filled_qty": "2", "filled_avg_price": "1.23"},
        ],
    )
    assert fill_net_price(s, D("-0.85")) == D("-0.82")


def test_fill_net_price_fallbacks() -> None:
    s = BrokerOrderStatus(broker_order_id="b", status="filled", filled_qty=D(1))
    assert fill_net_price(s, D("-0.85")) == D("-0.85")
    s2 = s.model_copy(update={"filled_avg_price": D("1.10")})
    assert fill_net_price(s2, D("0")) == D("1.10")


# ---------------------------------------------------------------------------
# E6.2f: single-leg fills are reported unsigned; the order's side signs them
# ---------------------------------------------------------------------------


def _one_leg(**kw: object) -> BrokerOrderStatus:
    base: dict[str, object] = {
        "broker_order_id": "b",
        "status": "filled",
        "filled_qty": D(1),
        "filled_avg_price": D("43.45"),
    }
    base.update(kw)
    return BrokerOrderStatus(**base)  # type: ignore[arg-type]


def test_fill_net_price_single_leg_sell_is_a_credit() -> None:
    assert fill_net_price(_one_leg(side="sell"), D("-43.26")) == D("-43.45")


def test_fill_net_price_single_leg_buy_is_a_debit() -> None:
    assert fill_net_price(_one_leg(side="buy", filled_avg_price=D("44.20")), D("44.20")) == D(
        "44.20"
    )


def test_fill_net_price_side_unknown_takes_the_limit_sign() -> None:
    assert fill_net_price(_one_leg(), D("-43.26")) == D("-43.45")
    assert fill_net_price(_one_leg(), D("44.20")) == D("43.45")
    assert fill_net_price(_one_leg(), D("0")) == D("43.45")  # no sign known: + (logged)


def test_fill_sign_mismatch_takes_the_limit_sign() -> None:
    legs = [
        {"side": "buy", "filled_qty": "1", "filled_avg_price": "2.05"},
        {"side": "sell", "filled_qty": "1", "filled_avg_price": "1.23"},
    ]
    s = BrokerOrderStatus(broker_order_id="b", status="filled", filled_qty=D(1), legs=legs)
    with capture_logs() as logs:
        # A buy can't fill a credit limit (and vice versa): the limit's sign wins.
        assert fill_net_price(_one_leg(side="buy"), D("-43.26")) == D("-43.45")
        assert fill_net_price(_one_leg(side="sell"), D("44.20")) == D("43.45")
        # an mleg net that came back as a debit against a credit limit is flipped too
        assert fill_net_price(s, D("-0.85")) == D("-0.82")
        # agreeing signs log nothing
        assert fill_net_price(_one_leg(side="sell"), D("-43.26")) == D("-43.45")
    assert [e["event"] for e in logs] == ["fill_sign_mismatch"] * 3


def test_fill_net_price_mleg_price_improvement_kept() -> None:
    # a debit-limit spread filled at a small credit is real improvement, not a sign error
    legs = [
        {"side": "buy", "filled_qty": "1", "filled_avg_price": "1.00"},
        {"side": "sell", "filled_qty": "1", "filled_avg_price": "1.05"},
    ]
    s = BrokerOrderStatus(broker_order_id="b", status="filled", filled_qty=D(1), legs=legs)
    assert fill_net_price(s, D("0.10")) == D("-0.05")


def _seed_close(conn: sqlite3.Connection, p: Proposal) -> None:
    ProposalRepo(conn).insert(
        candidate_id=p.candidate_id,
        proposal_hash=proposal_hash(p),
        structure_json=p.structure.model_dump_json(),
        thesis=p.thesis,
        quant_json=p.quant.model_dump_json(),
        sizing_json=p.sizing.model_dump_json(),
        expires_at=p.expires_at.isoformat(),
        ticker="SPY",
        kind="close",
    )


def test_single_leg_open_and_sell_close_signed(conn: sqlite3.Connection) -> None:
    """The META 2026-10-08 case: long call opened @ 44.20, sold @ 43.45 → −$75, not −$8,765."""
    from arc.structures import long_call

    exp = dt.date(2026, 11, 20)
    lc = long_call("SPY", exp, strike=600, premium="44.20", as_of=dt.date(2026, 10, 9))
    sizing = S.Sizing(contracts=1, notional=D("4420"), pct_equity=0.04)
    open_p = S.proposal(
        structure=lc, sizing=sizing, limit_price=D("44.20"),
        expires_at=NOW + dt.timedelta(minutes=20),
    )  # fmt: skip
    one = PriceBand(lo=D("44.20"), hi=D("44.20"), max_steps=0)
    b = ScriptedBroker([["filled"]], fills={0: (1, "44.20")}, sides={0: "buy"})
    opened = run(conn, b, p=open_p, decision=gated(open_p, band=one))
    assert opened.status is ExecStatus.FILLED and opened.fill_price == D("44.20")
    assert opened.structure_id is not None

    close_p = S.proposal(
        structure=lc, sizing=sizing, thesis="exit", limit_price=D("-43.62"),
        expires_at=NOW + dt.timedelta(minutes=20),
    )  # fmt: skip
    _seed_close(conn, close_p)
    band = PriceBand(lo=D("-43.62"), hi=D("-43.26"), max_steps=1)
    b2 = ScriptedBroker(
        [["new"], ["filled"]],
        cancel_scripts={0: [("canceled", 0)]},
        fills={1: (1, "43.45")},  # Alpaca's unsigned average
        sides={0: "sell", 1: "sell"},
    )
    out = run(
        conn, b2, p=close_p, decision=gated(close_p, band=band),
        kind="close", structure_id=opened.structure_id,
    )  # fmt: skip
    assert out.status is ExecStatus.FILLED and out.fill_price == D("-43.45")
    ex = ExecutionRepo(conn).get(out.proposal_hash)
    assert ex is not None and D(ex["fill_price"]) == D("-43.45")
    row = OpenStructureRepo(conn).get(opened.structure_id)
    assert row is not None and row["status"] == "closed"
    assert D(row["close_net"]) == D("-43.45")
    # the fills row carries the same signed per-unit net as executions.fill_price
    fill = conn.execute(
        """SELECT f.price FROM fills f JOIN orders o ON o.id = f.order_id
           WHERE o.proposal_hash = ?""",
        (out.proposal_hash,),
    ).fetchone()
    assert D(fill[0]) == D("-43.45")
    pnl = conn.execute(
        "SELECT payload FROM decisions WHERE reason_code = 'exit:closed'"
    ).fetchone()[0]
    assert D(json.loads(pnl)["realized_pnl"]) == D("-75.00")  # -(44.20 - 43.45) x 100 x 1


def test_attempt_rows_carry_unique_client_ids(conn: sqlite3.Connection) -> None:
    b = ScriptedBroker(
        [["new"], ["filled"]], cancel_scripts={0: [("canceled", 0)]}, fills={1: (2, "-0.82")}
    )
    out = run(conn, b)
    ids = [a.client_order_id for a in out.attempts]
    assert len(set(ids)) == 2
    for a in out.attempts:
        row = OrderRepo(conn).get(a.order_id)
        assert row is not None and row["client_order_id"] == a.client_order_id
        assert row["broker_order_id"] == a.broker_order_id


def _penny_call(premium: str, penny: bool | None) -> Proposal:
    from arc.structures import long_call

    lc = long_call("COIN", dt.date(2026, 11, 20), strike=300, premium=premium,
                   as_of=dt.date(2026, 10, 9))  # fmt: skip
    lc = lc.model_copy(update={"legs": [lc.legs[0].model_copy(update={"penny_program": penny})]})
    return S.proposal(
        structure=lc, limit_price=D(premium),
        sizing=S.Sizing(contracts=1, notional=D(premium) * 100, pct_equity=0.01),
        expires_at=NOW + dt.timedelta(minutes=20),
    )  # fmt: skip


def test_single_leg_penny_ladder_sends_only_grid_prices(conn: sqlite3.Connection) -> None:
    """D66: penny class ≥$3 → every attempt on $0.05, distinct, inside the band."""
    p = _penny_call("4.60", True)
    band = PriceBand(lo=D("4.60"), hi=D("4.73"), max_steps=3)
    b = ScriptedBroker([["new"], ["new"], ["new"]], cancel_scripts={0: [("canceled", 0)],
                       1: [("canceled", 0)], 2: [("canceled", 0)]})  # fmt: skip
    out = run(conn, b, p=p, decision=gated(p, band=band))
    assert [o.limit_price for o in b.orders] == [D("4.60"), D("4.65"), D("4.70")]
    assert out.status is ExecStatus.CANCELLED and "after 3 attempt(s)" in (out.detail or "")


def test_band_without_grid_price_sends_nothing(conn: sqlite3.Connection) -> None:
    """Unknown ppind → standard grid ($0.10 at $3+): [4.61, 4.69] holds no valid price."""
    p = _penny_call("4.61", None)
    band = PriceBand(lo=D("4.61"), hi=D("4.69"), max_steps=2)
    b = ScriptedBroker([["new"]])
    out = run(conn, b, p=p, decision=gated(p, band=band))
    assert b.orders == []
    assert out.status is ExecStatus.CANCELLED
    assert "holds no exchange-valid price (single-leg standard ≥$3)" in (out.detail or "")


# ---------------------------------------------------------------------------
# E29.4b (D142): an order held for the owner's in-app trade approval
# ---------------------------------------------------------------------------


class ApprovalBroker:
    """Robinhood-like: ``timeline`` = (seconds after the send, status), last reached wins.

    ``cancel`` on a pending approval declines it (``declines``), else cancels the order.
    """

    def __init__(self, clock: Clock, *timelines: list[tuple[float, str]]) -> None:
        self.clock = clock
        self.timelines = timelines
        self.orders: list[MlegOrder] = []
        self.sent: list[dt.datetime] = []
        self.polls: list[tuple[dt.datetime, str]] = []
        self.declines: list[dt.datetime] = []
        self.cancels: list[dt.datetime] = []
        self.done: set[str] = set()
        self.unreadable_until = 0.0

    def submit_mleg(self, order: MlegOrder) -> str:
        self.orders.append(order)
        self.sent.append(self.clock())
        return f"approval:ap-{len(self.orders) - 1}"

    def _now(self, bid: str) -> str:
        if bid in self.done:
            return "cancelled"
        k = int(bid.rsplit("-", 1)[1])
        age = (self.clock() - self.sent[k]).total_seconds()
        return [s for at, s in self.timelines[k] if at <= age][-1]

    def cancel(self, broker_order_id: str) -> None:
        pending = self._now(broker_order_id) == "pending_approval"
        (self.declines if pending else self.cancels).append(self.clock())
        self.done.add(broker_order_id)

    def order_status(self, broker_order_id: str) -> BrokerOrderStatus:
        if (self.clock() - self.sent[0]).total_seconds() < self.unreadable_until:
            raise requests.ConnectionError("venue down")
        status = self._now(broker_order_id)
        self.polls.append((self.clock(), status))
        if status == "filled":
            return st(broker_order_id, status, 2, "-0.85")
        return st(broker_order_id, status)


PENDING = [(0, "pending_approval")]


def _elapsed(at: dt.datetime) -> float:
    return (at - NOW).total_seconds()


def test_pending_approval_waits_for_the_owner_then_works_the_order(
    conn: sqlite3.Connection,
) -> None:
    clock, beats = Clock(), []
    b = ApprovalBroker(clock, [*PENDING, (300, "accepted"), (340, "filled")])
    out = run(conn, b, clock=clock, heartbeat=lambda: beats.append(clock()))
    assert out.status is ExecStatus.FILLED and out.steps_used == 0
    assert len(b.orders) == 1 and not b.cancels and not b.declines
    waits = [t for t, s in b.polls if s == "pending_approval"]
    gaps = [(y - x).total_seconds() for x, y in zip(waits, waits[1:], strict=False)]
    assert gaps and min(gaps) >= 10
    assert len(beats) >= len(b.polls), "every poll beats the heartbeat"


def test_pending_approval_declined_only_at_the_approval_deadline(
    conn: sqlite3.Connection,
) -> None:
    clock = Clock()
    b = ApprovalBroker(clock, PENDING)
    out = run(conn, b, clock=clock)
    assert [_elapsed(t) for t in b.declines] == [900] and not b.cancels
    assert out.status is ExecStatus.EXPIRED and "not given in time" in out.detail
    codes = [c for _, c in journal(conn)]
    assert codes.count("order:step") == 1 and codes[-1] == "order:approval_expired"
    ex = ExecutionRepo(conn).get(out.proposal_hash)
    assert ex is not None and (ex["status"], ex["detail"]) == ("cancelled", out.detail)
    assert conn.execute("SELECT state FROM orders").fetchall()[0][0] == "expired"


def test_pending_approval_never_advances_the_band(conn: sqlite3.Connection) -> None:
    clock = Clock()
    b = ApprovalBroker(clock, PENDING, PENDING, PENDING, PENDING)
    run(conn, b, clock=clock)
    assert [o.limit_price for o in b.orders] == [D("-0.85")]


def test_approval_wait_ends_at_the_proposal_expiry(conn: sqlite3.Connection) -> None:
    clock = Clock()
    b = ApprovalBroker(clock, PENDING)
    out = run(conn, b, clock=clock, p=S.proposal(expires_at=NOW + dt.timedelta(seconds=305)))
    assert [_elapsed(t) for t in b.declines] == [305]
    assert out.status is ExecStatus.EXPIRED


@pytest.mark.parametrize("ended", ["cancelled", "expired"])  # declined / expired in the app
def test_approval_ended_at_the_venue_stops_the_ladder(conn: sqlite3.Connection, ended: str) -> None:
    clock = Clock()
    b = ApprovalBroker(clock, [*PENDING, (120, ended)])
    out = run(conn, b, clock=clock)
    assert out.status is ExecStatus.EXPIRED and f"{ended} at the venue" in out.detail
    assert len(b.orders) == 1 and not b.declines and not b.cancels
    assert ("expired", "order:approval_expired") in journal(conn)


def test_approved_order_gets_a_full_step_then_the_next_step_asks_again(
    conn: sqlite3.Connection,
) -> None:
    clock = Clock()
    b = ApprovalBroker(
        clock, [*PENDING, (300, "accepted")], [*PENDING, (30, "accepted"), (50, "filled")]
    )
    out = run(conn, b, clock=clock)
    approved_at = next(t for t, s in b.polls if s == "accepted")
    assert [(t - approved_at).total_seconds() for t in b.cancels] == [60]
    assert [o.limit_price for o in b.orders] == [D("-0.85"), D("-0.82")]
    assert out.status is ExecStatus.FILLED and out.steps_used == 1


def test_unreadable_approval_is_still_waited_for(conn: sqlite3.Connection) -> None:
    """A venue outage longer than a step never declines a held approval."""
    clock = Clock()
    b = ApprovalBroker(clock, [*PENDING, (200, "accepted"), (210, "filled")])
    b.unreadable_until = 150
    out = run(conn, b, clock=clock)
    assert out.status is ExecStatus.FILLED and not b.declines and not b.cancels


def test_unconfirmed_decline_is_unconfirmed(conn: sqlite3.Connection) -> None:
    clock = Clock()
    b = ApprovalBroker(clock, PENDING)
    b.cancel = lambda broker_order_id: b.declines.append(clock())  # type: ignore[method-assign]
    out = run(conn, b, clock=clock)
    assert out.status is ExecStatus.UNCONFIRMED and len(b.orders) == 1
    assert _elapsed(b.declines[0]) == 900


def test_approval_race_at_the_bound_never_asks_again(conn: sqlite3.Connection) -> None:
    """Approved just as Arc declines: the order is cancelled and the ladder still stops."""
    clock = Clock()
    b = ApprovalBroker(clock, [*PENDING, (901, "accepted")], PENDING)
    real, calls = b.cancel, []

    def cancel(broker_order_id: str) -> None:
        calls.append(broker_order_id)
        if len(calls) > 1:  # the first one lost the race
            real(broker_order_id)

    b.cancel = cancel  # type: ignore[method-assign]
    out = run(conn, b, clock=clock)
    assert out.status is ExecStatus.EXPIRED and len(b.orders) == 1 and len(b.cancels) == 1


def test_approval_race_at_the_bound_records_the_fill(conn: sqlite3.Connection) -> None:
    """The owner approves as Arc declines: the fill wins."""
    clock = Clock()
    b = ApprovalBroker(clock, [*PENDING, (901, "filled")])
    b.cancel = lambda broker_order_id: None  # type: ignore[method-assign]
    out = run(conn, b, clock=clock)
    assert out.status is ExecStatus.FILLED and out.structure_id is not None
