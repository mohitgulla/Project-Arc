"""E34.4 (D219): what a mismatch stops. New opens, and the exits of the position in doubt only."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal as D
from typing import TYPE_CHECKING, Any

import pytest

from arc.config import ArcSettings
from arc.execution.exits import propose_close, quote_blocked
from arc.execution.ladder import ExecStatus
from arc.gate.band import PriceBand
from arc.gate.halt import HaltKind, HaltScope, HaltSwitch
from arc.gate.rules import proposal_hash
from arc.models import OrderState
from arc.reconcile.engine import RECONCILE_ACTOR, MismatchKind, reconcile
from arc.store.db import connect
from arc.store.execution import ExecutionRepo, OpenStructureRepo
from arc.store.migrate import migrate
from arc.store.repos import HaltRepo, OrderRepo, ProposalRepo
from arc.structures import debit_vertical
from arc.utils.calendar import ET
from tests import test_execution_ladder as L
from tests import test_execution_submit as S
from tests import test_exit_path as E
from tests import test_reconcile as R

if TYPE_CHECKING:
    import sqlite3

    from arc.models import Structure

OWNER = "U0C5KUMH28G"


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


def _switch(conn: sqlite3.Connection) -> HaltSwitch:
    return HaltSwitch(HaltRepo(conn))


def _resume(conn: sqlite3.Connection, now: dt.datetime) -> None:
    cfg = ArcSettings(_env_file=None, owner_slack_user_id=OWNER)  # type: ignore[call-arg]
    _switch(conn).resume(actor=OWNER, config=cfg, now=now)


# --- the two replays -----------------------------------------------------------------------------

FRI = dt.date(2026, 11, 20)
MON = dt.datetime(2026, 11, 23, 16, 30, tzinfo=ET)


def _call_debit(root: str, long: int, short: int) -> Structure:
    return debit_vertical(
        "call", root, FRI, long_strike=long, long_premium="12.83",
        short_strike=short, short_premium="3.98", as_of=dt.date(2026, 10, 27),
    )  # fmt: skip


@pytest.mark.parametrize(
    ("root", "long", "short", "settle"),
    [("TXN", 305, 330, "290"), ("SPY", 700, 710, "690")],
)
def test_replay_2026_11_23_a_worthless_expiry_reconciles_clean(
    conn: sqlite3.Connection, root: str, long: int, short: int, settle: str
) -> None:
    """It said "expected +0 TXN shares ... the broker holds none" and stopped everything."""
    st = _call_debit(root, long, short)
    pos = R.open_position(
        conn, st=st, n=1, entry="8.85", opened=dt.datetime(2026, 10, 27, 11, 26, tzinfo=ET)
    )
    acts = [R.act("OPEXP", sym, FRI, 1) for sym in R.legs_of(st)]
    rep = reconcile(
        conn, R.ActivityBroker(activities=acts), settings=R.settings(), now=MON, run_id="r",
        settle_price=lambda r, d: D(settle),
    )  # fmt: skip
    assert rep.clean, rep.mismatches
    assert rep.expired == [pos["sid"]]
    assert not rep.halted and not _switch(conn).state().active
    row = OpenStructureRepo(conn).get(pos["sid"])
    assert row is not None and row["status"] == "closed" and D(row["close_net"]) == 0


def test_share_rows_that_cancel_out_expect_no_position(conn: sqlite3.Connection) -> None:
    """Two assignments, +200 and -200, not unwound yet: the broker nets them to nothing."""
    for i, qty in enumerate((200, -200)):
        pos = R.open_position(conn, phash=str(i) * 64, bid=f"b{i}")
        conn.execute("UPDATE open_structures SET status = 'closed' WHERE id = ?", (pos["sid"],))
        conn.execute(
            """INSERT INTO assignment_shares (id, structure_id, root, qty, via, from_occ, basis,
                   detected_at, evidence_json, run_id)
               VALUES (?, ?, 'SPY', ?, 'activity', '', '700', '2026-09-25 20:00:00', '{}', 'r')""",
            (f"asn{i}", pos["sid"], qty),
        )
    conn.commit()
    kinds = {m.kind for m in R.run(conn, R.FakeBroker(), halt=False).mismatches}
    assert MismatchKind.POSITION_MISSING not in kinds


def test_replay_2026_11_20_a_mismatch_elsewhere_does_not_trap_the_txn_exit(
    conn: sqlite3.Connection,
) -> None:
    """An unrelated position goes missing at the broker; the TXN spread still closes."""
    txn = E.open_txn(conn)
    lost = R.open_position(conn)
    row = E.RECORDED[0]
    now, env = E.at(row), E.env_of(row)
    rep = reconcile(
        conn, R.FakeBroker(positions=env.positions()), settings=R.settings(), now=now, run_id="r"
    )
    assert rep.halted and rep.halt_scope == "opens" and list(rep.in_doubt) == [lost["sid"]]
    state = _switch(conn).state()
    assert state.opens_only and [h.actor for h in state.active] == [RECONCILE_ACTOR]
    conn.execute("UPDATE open_structures SET status = 'closed' WHERE id = ?", (lost["sid"],))
    conn.commit()  # the fake market quotes TXN only
    assert E.run(conn, env, now).metrics["gate_passed"] == 1
    assert E.approve_and_send(conn, env, now).metrics["status"] == "filled"
    closed = OpenStructureRepo(conn).get(txn)
    assert closed is not None and closed["status"] == "closed"


# --- the position in doubt -----------------------------------------------------------------------


def _doubt_txn(conn: sqlite3.Connection) -> tuple[str, dt.datetime, Any]:
    """The broker holds only the long leg: closing the spread would sell a naked call."""
    sid, row = E.open_txn(conn), E.RECORDED[0]
    now, env = E.at(row), E.env_of(row)
    rep = reconcile(
        conn, R.FakeBroker(positions=env.positions()[:1]), settings=R.settings(), now=now,
        run_id="r",
    )  # fmt: skip
    assert rep.in_doubt == {sid: "the broker does not hold its legs in full"}
    assert "1 position(s) in doubt frozen" in rep.summary()
    return sid, now, env


def test_a_position_in_doubt_waits_for_the_owner(conn: sqlite3.Connection) -> None:
    sid, now, env = _doubt_txn(conn)
    out = E.run(conn, env, now)
    assert out.metrics["proposed"] == 0 and out.metrics["frozen"] == 1
    assert env.broker.orders == [] and quote_blocked(conn) == []
    _resume(conn, now)
    assert _switch(conn).frozen_reason(sid) is None
    assert E.run(conn, env, now).metrics["gate_passed"] == 1
    assert E.approve_and_send(conn, env, now).metrics["status"] == "filled"


def test_a_missing_quote_starts_no_retry_for_a_frozen_position(conn: sqlite3.Connection) -> None:
    _, now, env = _doubt_txn(conn)
    env.market.quotes = {}
    E.run(conn, env, now)
    assert quote_blocked(conn) == []


def test_a_close_approved_before_the_freeze_is_not_sent(conn: sqlite3.Connection) -> None:
    sid, row = E.open_txn(conn), E.RECORDED[0]
    now, env = E.at(row), E.env_of(row)
    assert E.run(conn, env, now).metrics["gate_passed"] == 1
    _switch(conn).halt(
        actor=RECONCILE_ACTOR, reason="m", now=now, scope=HaltScope.OPENS, freeze={sid: "doubt"}
    )
    assert E.approve_and_send(conn, env, now).metrics["status"] == "rejected"
    assert env.broker.orders == []


def test_propose_close_refuses_a_frozen_position(conn: sqlite3.Connection) -> None:
    """The shared close path (swaps, reviews) says so too, before it looks at a quote."""
    sid, now, _ = _doubt_txn(conn)
    row = OpenStructureRepo(conn).get(sid)
    unread: Any = None  # nothing else may be looked at
    out = propose_close(
        conn, row=row or {}, switch=_switch(conn), reason="stop", now=now, priced=unread,
        thesis="", reason_code=unread, persona=unread, close_now_net=0.0, settings=unread,
        account=unread, portfolio=unread, run_id=None, write_context=None, secret=None, payload={},
    )  # fmt: skip
    assert out.frozen and out.proposal_hash is None and "frozen until !resume" in out.line


def test_a_position_sharing_a_contract_is_in_doubt_too(conn: sqlite3.Connection) -> None:
    """Two structures on the same legs and the broker holds one: which one is a guess."""
    a = R.open_position(conn, n=1)
    b = R.open_position(
        conn, phash="b" * 64, n=1, bid="b2", opened=R.OPENED + dt.timedelta(hours=1)
    )
    rep = R.run(conn, R.FakeBroker(positions=R.held_positions(a["st"], 1)))
    assert set(rep.in_doubt) == {a["sid"], b["sid"]}
    assert "shares SPY" in rep.in_doubt[a["sid"]]


def test_a_close_with_an_unknown_result_freezes_its_position(conn: sqlite3.Connection) -> None:
    """It may have filled. A second close would open the reverse spread."""
    pos = R.open_position(conn)
    other = R.open_position(conn, phash="b" * 64, bid="b2", opened=R.OPENED - dt.timedelta(days=1))
    close = "c" * 64
    ProposalRepo(conn).insert(
        candidate_id=conn.execute("SELECT id FROM candidates").fetchone()[0], proposal_hash=close,
        structure_json=pos["st"].model_dump_json(), thesis="t", quant_json="{}",
        sizing_json="{}", expires_at="2026-09-28 20:00:00", ticker="SPY", kind="close",
    )  # fmt: skip
    ExecutionRepo(conn).start(
        proposal_hash=close, kind="close", token_version="arc2", band_lo=D("0.4"),
        band_hi=D("0.5"), max_steps=3, contracts=2, now=R.OPENED, structure_id=pos["sid"],
    )  # fmt: skip
    conn.execute("UPDATE executions SET status = 'unconfirmed'")
    orders = OrderRepo(conn)
    oid = orders.create(proposal_hash=close, client_order_id="coid-close")
    for s in (OrderState.GATED, OrderState.APPROVED):
        orders.transition(order_id=oid, to_state=s, actor="t", event_at="2026-09-28 15:00:00")
    conn.commit()
    broker = R.ClientIdBroker(
        by_coid={}, lookup_error=True, positions=R.held_positions(pos["st"], 4)
    )
    rep = R.run(conn, broker)
    assert list(rep.in_doubt) == [pos["sid"]] and other["sid"] not in rep.in_doubt
    assert "unknown" in rep.in_doubt[pos["sid"]]


def test_a_broker_that_cannot_be_read_freezes_nothing(conn: sqlite3.Connection) -> None:
    R.open_position(conn)
    rep = R.run(conn, R.FakeBroker(fail={"positions"}))
    assert rep.halted and rep.halt_scope == "opens" and rep.in_doubt == {}
    assert "exits still run" in rep.stop_text


def test_a_second_mismatch_adds_its_positions_to_the_same_halt(conn: sqlite3.Connection) -> None:
    a = R.open_position(conn)
    R.run(conn, R.FakeBroker())
    b = R.open_position(conn, phash="b" * 64, bid="b2")
    rep = R.run(conn, R.FakeBroker())
    assert len(_switch(conn).state().active) == 1
    assert set(HaltRepo(conn).frozen()) == set(rep.in_doubt) == {a["sid"], b["sid"]}


def test_an_older_full_mismatch_halt_keeps_its_scope(conn: sqlite3.Connection) -> None:
    """The halt of 2026-11-23 is scope all. A new mismatch joins it and changes nothing."""
    old = _switch(conn).halt(actor=RECONCILE_ACTOR, reason="old", now=R.OPENED)
    R.open_position(conn)
    rep = R.run(conn, R.FakeBroker())
    assert (rep.halt_id, rep.halt_scope) == (old.id, "all")
    assert _switch(conn).state().halted and "exits included" in rep.summary()


def test_freeze_rows_cannot_be_edited_or_deleted(conn: sqlite3.Connection) -> None:
    import sqlite3 as sq

    _switch(conn).halt(actor="a", reason="r", now=R.NOW, freeze={"s1": "why"})
    for sql in ("UPDATE halt_positions SET reason = 'x'", "DELETE FROM halt_positions"):
        with pytest.raises(sq.IntegrityError, match="never"):
            conn.execute(sql)


def test_a_failed_freeze_leaves_no_half_written_halt(conn: sqlite3.Connection) -> None:
    import sqlite3 as sq

    conn.execute("DROP TABLE halt_positions")
    conn.commit()
    with pytest.raises(sq.OperationalError):
        _switch(conn).halt(actor="a", reason="r", now=R.NOW, freeze={"s1": "why"})
    assert not _switch(conn).state().active


# --- a halt while a close order is working ------------------------------------------------------

HALTS: dict[str, tuple[dict[str, Any], bool]] = {
    "stop all": ({"actor": "U1", "reason": "x"}, False),
    "stop opens": ({"actor": "U1", "reason": "x", "scope": HaltScope.OPENS}, True),
    "daily loss": (
        {"actor": "arc:daily-loss", "reason": "x", "scope": HaltScope.OPENS,
         "kind": HaltKind.DAILY_LOSS}, True,
    ),
    "expiry": ({"actor": "arc:expiry", "reason": "x", "scope": HaltScope.OPENS}, True),
    "mismatch elsewhere": (
        {"actor": RECONCILE_ACTOR, "reason": "x", "scope": HaltScope.OPENS,
         "freeze": {"other": "doubt"}}, True,
    ),
    "mismatch here": (
        {"actor": RECONCILE_ACTOR, "reason": "x", "scope": HaltScope.OPENS,
         "freeze": {"SELF": "doubt"}}, False,
    ),
}  # fmt: skip


@pytest.mark.parametrize("name", HALTS)
def test_halt_during_an_open_close_order(conn: sqlite3.Connection, name: str) -> None:
    """The first price is working when the halt arrives; does the next price still go out?"""
    halt, goes_on = HALTS[name]
    opened = L.run(conn, L.ScriptedBroker([["filled"]], fills={0: (2, "-0.85")}))
    sid = opened.structure_id
    assert sid is not None
    if "freeze" in halt:
        halt = {**halt, "freeze": {sid if k == "SELF" else k: v for k, v in halt["freeze"].items()}}

    class HaltWhileWorking(L.ScriptedBroker):
        def cancel(self, broker_order_id: str) -> None:
            super().cancel(broker_order_id)
            if len(self.orders) == 1:
                _switch(conn).halt(now=L.NOW, **halt)

    p = S.proposal(
        thesis="exit", limit_price=D("0.40"), expires_at=L.NOW + dt.timedelta(minutes=20)
    )
    ProposalRepo(conn).insert(
        candidate_id=p.candidate_id, proposal_hash=proposal_hash(p),
        structure_json=p.structure.model_dump_json(), thesis=p.thesis,
        quant_json=p.quant.model_dump_json(), sizing_json=p.sizing.model_dump_json(),
        expires_at=p.expires_at.isoformat(), ticker="SPY", kind="close",
    )  # fmt: skip
    b = HaltWhileWorking(
        [["new"], ["filled"]], cancel_scripts={0: [("canceled", 0)]}, fills={1: (2, "0.41")}
    )
    band = PriceBand(lo=D("0.40"), hi=D("0.42"), max_steps=2)
    out = L.run(conn, b, p=p, decision=L.gated(p, band=band), kind="close", structure_id=sid)
    row = OpenStructureRepo(conn).get(sid)
    assert row is not None
    if goes_on:
        assert out.status is ExecStatus.FILLED and len(b.orders) == 2
        assert row["status"] == "closed"
    else:
        assert out.status is ExecStatus.REJECTED and len(b.orders) == 1
        assert row["status"] == "open" and b.working == set()  # the first order was cancelled
