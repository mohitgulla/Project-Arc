"""E29.4a (D142): a Robinhood place whose result is unknown is never absent or refused.

Two failure classes against the fake MCP server: the process dies between the send
and the stored answer (restart + reconcile), and a place whose answer can't be read.
No test places a real order; time is injected.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

from arc.broker.base import OrderAmbiguous, OrderRefusedByVenue, ShadowOrder
from arc.broker.robinhood.account import AccountPinError
from arc.broker.robinhood.broker import APPROVAL_PREFIX, RobinhoodBroker
from arc.broker.robinhood.intents import IntentRepo
from arc.broker.robinhood.mcp_client import McpTransportError
from arc.broker.robinhood.tools import ToolArgumentsError, ToolNotAllowed
from arc.reconcile.engine import reconcile
from arc.store.db import connect
from arc.store.migrate import migrate, pending_migrations
from tests import test_execution_ladder as L
from tests.test_robinhood_broker import (
    AFTER,
    LONG,
    SHORT,
    UUIDS,
    _args_of,
    _AsVertical,
    _broker,
    _error,
    _vertical,
    _wrap,
    conn,  # noqa: F401 - fixture
    fake,  # noqa: F401 - fixture
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests.fake_robinhood_mcp import FakeRobinhood

REF = "arc2.tok.s0"
LATER = AFTER + dt.timedelta(hours=6)


class Died(BaseException):
    """The process vanished (SIGKILL): nothing after this line ran."""


def _die_after_send(b: RobinhoodBroker) -> None:
    """The place reaches the venue; the process dies before its answer is stored."""
    send = b.client.call_write

    def call_write(name: str, *a: Any, **kw: Any) -> Any:
        send(name, *a, **kw)
        raise Died

    b.client.call_write = call_write  # type: ignore[method-assign]


def _order(ref_id: str, oid: str = "rh-real") -> dict[str, Any]:
    return {
        "id": oid,
        "ref_id": ref_id,
        "state": "queued",
        "direction": "credit",
        "created_at": AFTER.isoformat(),
        "legs": [],
    }


def _approval(created: dt.datetime = AFTER, aid: str = "ap-real") -> dict[str, Any]:
    legs = [{"option_id": UUIDS[LONG]}, {"option_id": UUIDS[SHORT]}]
    return {
        "approval_id": aid,
        "state": "APPROVAL_STATE_PENDING",
        "created_at": created.isoformat(),
        "proposed_order": {"option": {"legs": legs}},
    }


def _halts(c: sqlite3.Connection, actor: str = "arc:robinhood") -> list[str]:
    rows = c.execute(
        "SELECT scope FROM halts WHERE actor = ? AND cleared_at IS NULL", (actor,)
    ).fetchall()
    return [r[0] for r in rows]


def _state(c: sqlite3.Connection, ref: str = REF) -> str:
    row = IntentRepo(c).get(ref)
    assert row is not None
    return row.state


# ---------------------------------------------------------------------------
# Killed mid-place, then restart + reconcile
# ---------------------------------------------------------------------------


def _crash_then_restart(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
) -> tuple[sqlite3.Connection, RobinhoodBroker, str]:
    """A ladder dies mid-place; returns a reopened store, a fresh broker and the ref_id."""
    db = tmp_path / "store.db"
    c1 = connect(db)
    migrate(c1)
    b1, _, _ = _broker(fake, c1, tmp_path / "a", now=AFTER, enabled=True)
    _die_after_send(b1)
    with (
        mock.patch("arc.execution.submission._is_live_venue", return_value=False),
        pytest.raises(Died),
    ):
        L.run(c1, _AsVertical(b1))
    c1.close()  # anything uncommitted is lost, as in a real crash
    c2 = connect(db)
    (ref,) = [a["ref_id"] for a in _args_of(fake, "place_option_order")]
    assert _state(c2, ref) == "placing"
    b2, _, _ = _broker(fake, c2, tmp_path / "b", now=LATER, enabled=True)
    return c2, b2, ref


def _reconcile(c: sqlite3.Connection, b: RobinhoodBroker) -> Any:
    return reconcile(c, b, settings=L.cfg(), now=LATER)  # type: ignore[arg-type]


def _local(c: sqlite3.Connection, ref: str) -> tuple[str, str | None]:
    r = c.execute(
        "SELECT state, broker_order_id FROM orders WHERE client_order_id = ?", (ref,)
    ).fetchone()
    return r[0], r[1]


def test_crash_mid_place_reconcile_adopts_the_order(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
) -> None:
    c, b, ref = _crash_then_restart(fake, tmp_path)
    fake.tool_answers["get_option_orders"] = _wrap({"orders": [_order(ref)]})
    _reconcile(c, b)
    assert _local(c, ref) == ("submitted", "rh-real")
    assert _state(c, ref) == "adopted" and _halts(c) == []
    assert len(_args_of(fake, "place_option_order")) == 1


def test_crash_mid_place_reconcile_adopts_the_pending_approval(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
) -> None:
    c, b, ref = _crash_then_restart(fake, tmp_path)
    fake.tool_answers["get_trade_approvals"] = _wrap({"approvals": [_approval()]})
    _reconcile(c, b)
    assert _local(c, ref) == ("submitted", APPROVAL_PREFIX + "ap-real")
    assert _state(c, ref) == "adopted" and _halts(c) == []
    assert len(_args_of(fake, "place_option_order")) == 1


@pytest.mark.parametrize("lookup", ["no match", "fails"])
def test_crash_mid_place_unresolved_is_not_cancelled_and_halts_opens(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
    lookup: str,
) -> None:
    c, b, ref = _crash_then_restart(fake, tmp_path)
    if lookup == "fails":
        fake.tool_answers["get_option_orders"] = _error("listing unavailable")
    report = _reconcile(c, b)
    assert _local(c, ref) == ("approved", None), "never settled as absent"
    assert report.mismatches and _state(c, ref) == "unknown"
    assert _halts(c) == ["opens"]
    _reconcile(c, b)  # asked again, still unknown, one halt per session
    assert _local(c, ref) == ("approved", None) and _halts(c) == ["opens"]
    assert len(_args_of(fake, "place_option_order")) == 1
    # The venue lists it late: the next lookup adopts it.
    fake.tool_answers["get_option_orders"] = _wrap({"orders": [_order(ref)]})
    st = b.order_status_by_client_id(ref)
    assert st is not None and st.broker_order_id == "rh-real" and _state(c, ref) == "adopted"


def test_placing_row_is_never_sent_again(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    _die_after_send(b)
    with pytest.raises(Died):
        b.submit_mleg(_vertical())
    b2, _, _ = _broker(fake, conn, tmp_path / "b", now=AFTER, enabled=True)
    with pytest.raises(OrderAmbiguous, match="never re-sent"):
        b2.submit_mleg(_vertical())
    assert len(_args_of(fake, "place_option_order")) == 1


def test_late_lookup_ignores_a_later_attempts_approval(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
) -> None:
    b, clock, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    _die_after_send(b)
    with pytest.raises(Died):
        b.submit_mleg(_vertical())
    clock.t = LATER
    late = _approval(AFTER + dt.timedelta(hours=1))
    fake.tool_answers["get_trade_approvals"] = _wrap({"approvals": [late]})
    with pytest.raises(OrderAmbiguous):
        b.order_status_by_client_id(REF)
    assert _state(conn) == "unknown"


def test_lookup_never_overwrites_an_answer_stored_meanwhile(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    _die_after_send(b)
    with pytest.raises(Died):
        b.submit_mleg(_vertical())

    find = b._find

    def racing(row: Any) -> Any:
        b.intents.update(REF, state="placed", now=AFTER, order_id="rh-real")
        return find(row)

    fake.tool_answers["get_option_orders"] = lambda a: _wrap(
        {"orders": [_order(REF)] if a.get("order_id") else []}
    )
    with mock.patch.object(b, "_find", racing):
        st = b.order_status_by_client_id(REF)
    assert st is not None and st.broker_order_id == "rh-real"
    assert _state(conn) == "placed" and _halts(conn) == []


# ---------------------------------------------------------------------------
# A place answer that can't be read
# ---------------------------------------------------------------------------


def _rpc(body: dict[str, Any]) -> Callable[[int], str]:
    return lambda i: json.dumps({"jsonrpc": "2.0", "id": i, **body})


UNREADABLE: dict[str, tuple[str, Callable[[int], str]]] = {
    "truncated sse": ("text/event-stream", lambda i: f'data: {{"jsonrpc": "2.0", "id": {i}, "re'),
    "truncated json": ("application/json", lambda i: f'{{"jsonrpc": "2.0", "id": {i}, "re'),
    "json array": ("application/json", lambda _i: "[1, 2]"),
    "json string": ("application/json", lambda _i: '"ok"'),
    "result not an object": ("application/json", _rpc({"result": "ok"})),
    "result list": ("application/json", _rpc({"result": [1]})),
    "error not an object": ("application/json", _rpc({"error": "boom"})),
    "error null": ("application/json", _rpc({"error": None, "result": {}})),
    "content not blocks": ("application/json", _rpc({"result": {"content": 7}})),
    "text answer": (
        "application/json",
        _rpc({"result": {"content": [{"type": "text", "text": "done"}]}}),
    ),
}


@pytest.mark.parametrize("case", UNREADABLE)
@pytest.mark.parametrize("listed", [True, False])
def test_unreadable_place_answer_is_ambiguous(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
    case: str,
    listed: bool,
) -> None:
    fake.raw_reply_for["place_option_order"] = UNREADABLE[case]
    if listed:
        fake.tool_answers["get_option_orders"] = _wrap({"orders": [_order(REF)]})
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    if listed:
        assert b.submit_mleg(_vertical()) == "rh-real"
        assert _state(conn) == "adopted"
    else:
        with pytest.raises(OrderAmbiguous):
            b.submit_mleg(_vertical())
        assert _state(conn) == "unknown"
    assert len(_args_of(fake, "place_option_order")) == 1


def test_ladder_halts_opens_on_a_truncated_place_answer(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
) -> None:
    fake.raw_reply_for["place_option_order"] = UNREADABLE["truncated sse"]
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with mock.patch("arc.execution.submission._is_live_venue", return_value=False):
        out = L.run(conn, _AsVertical(b))
    assert out.status is L.ExecStatus.UNCONFIRMED
    scopes = [r[0] for r in conn.execute("SELECT scope FROM halts WHERE cleared_at IS NULL")]
    assert scopes and set(scopes) == {"opens"}


def test_truncated_sse_is_a_transport_error(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
) -> None:
    fake.raw_reply_for["get_portfolio"] = UNREADABLE["truncated sse"]
    b, _, _ = _broker(fake, conn, tmp_path)
    with pytest.raises(McpTransportError, match="undecodable"):
        b.client.call("get_portfolio", {})


# ---------------------------------------------------------------------------
# Explicit answers and pre-I/O refusals stay refusals
# ---------------------------------------------------------------------------


def test_json_rpc_error_is_a_refusal(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
) -> None:
    body = _rpc({"error": {"code": -32602, "message": "bad price"}})
    fake.raw_reply_for["place_option_order"] = ("application/json", body)
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with pytest.raises(OrderRefusedByVenue, match="bad price"):
        b.submit_mleg(_vertical())
    assert _state(conn) == "refused"
    assert b.order_status_by_client_id(REF) is None and _halts(conn) == []


@pytest.mark.parametrize("exc", [ToolNotAllowed, ToolArgumentsError, AccountPinError])
def test_refusals_before_io_are_not_ambiguous(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
    exc: type[Exception],
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with (
        mock.patch.object(b.client, "call_write", side_effect=exc("no")),
        pytest.raises(OrderRefusedByVenue),
    ):
        b.submit_mleg(_vertical())
    assert _state(conn) == "refused"


def test_switch_flipped_before_the_place_is_shadow(
    fake: FakeRobinhood,  # noqa: F811
    conn: sqlite3.Connection,  # noqa: F811
    tmp_path: Path,
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    answers = iter([True, False])  # on at submit, off at the place
    b.orders_enabled = lambda: next(answers)
    with pytest.raises(ShadowOrder):
        b.submit_mleg(_vertical())
    assert _state(conn) == "shadow" and _args_of(fake, "place_option_order") == []


# ---------------------------------------------------------------------------
# Migration 044
# ---------------------------------------------------------------------------


def test_migration_044_keeps_rows_and_indexes() -> None:
    c = connect(":memory:")
    with mock.patch(
        "arc.store.migrate.pending_migrations",
        lambda x: [m for m in pending_migrations(x) if m[0] < 44],
    ):
        migrate(c)
    IntentRepo(c).create(ref_id="r1", mode="live", request={"legs": []}, now=AFTER)
    IntentRepo(c).update("r1", state="placed", now=AFTER, order_id="o1", detail="d")
    before = [tuple(r) for r in c.execute("SELECT * FROM robinhood_order_intents")]
    with pytest.raises(sqlite3.IntegrityError):
        IntentRepo(c).update("r1", state="placing", now=AFTER)
    assert 44 in migrate(c)
    assert [tuple(r) for r in c.execute("SELECT * FROM robinhood_order_intents")] == before
    names = {
        r[0]
        for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'robinhood_order_intents' AND sql IS NOT NULL"
        )
    }
    assert names == {"robinhood_order_intents_order", "robinhood_order_intents_approval"}
    IntentRepo(c).update("r1", state="placing", now=AFTER)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE robinhood_order_intents SET state = 'bogus'")
