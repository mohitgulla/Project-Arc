"""E29.4 (D142): the Robinhood broker adapter against the fake MCP server.

No test places a real order: every call goes to ``tests.fake_robinhood_mcp`` on
127.0.0.1. Time is injected (never the wall clock); the D142 date lock is
checked on both sides of 2027-01-04.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal as D
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

from arc.backtest.costs import load_cost_model
from arc.broker.base import (
    MlegLeg,
    MlegOrder,
    MultiLegUnavailable,
    OrderAmbiguous,
    OrderRefusedByVenue,
    ShadowOrder,
)
from arc.broker.robinhood import LIVE_ORDERS_NOT_BEFORE, LiveOrdersLocked, live_orders_block
from arc.broker.robinhood.account import AccountPin
from arc.broker.robinhood.broker import APPROVAL_PREFIX, RobinhoodBroker, check_tick
from arc.broker.robinhood.intents import IntentRepo
from arc.broker.robinhood.mcp_client import McpClient
from arc.broker.robinhood.oauth import TokenProvider, TokenStore, login
from arc.broker.robinhood.tools import ALLOWED_TOOLS, NEVER_ALLOWED, ToolNotAllowed
from arc.config import ArcSettings
from arc.data.robinhood import InstrumentMap, InstrumentRecord
from arc.experiments.conflict import OPEN_ORDER_STATUSES
from arc.journal.reasons import REASON_LABELS, ReasonCode
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.structures.occ import format_occ
from arc.utils.calendar import ET
from tests.fake_robinhood_mcp import AGENTIC, FakeRobinhood

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator

REPO = Path(__file__).resolve().parents[1]
BEFORE = dt.datetime(2026, 12, 28, 10, 0, tzinfo=ET)  # inside the 2026 date lock
AFTER = dt.datetime(2027, 1, 4, 10, 0, tzinfo=ET)  # first session it may place
EXP = dt.date(2027, 1, 15)
LONG = format_occ("SPY", EXP, "put", 565)
SHORT = format_occ("SPY", EXP, "put", 570)
UUIDS = {
    LONG: "11111111-aaaa-4aaa-8aaa-000000000565",
    SHORT: "11111111-aaaa-4aaa-8aaa-000000000570",
}
PIN = AccountPin.of(AGENTIC)
REVIEW = {
    "direction": "credit",
    "collateral": {"cash": {"amount": "500.00", "direction": "debit"}},
    "fees": {"contract_fee": "0", "orf_fee": "0.08"},
    "customer_approval_required": True,
    "customer_approval_required_reason": "account_setting",
    "order_checks": {},
}
#: What the live server actually answers: the collateral echoes the account number.
REVIEW_RAW = {
    **REVIEW,
    "collateral": {"account_number": AGENTIC, **REVIEW["collateral"]},  # type: ignore[dict-item]
}


def _wrap(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps({"data": data})}],
        "structuredContent": {"data": data},
    }


def _error(text: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": text}]}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class Clock:
    def __init__(self, t: dt.datetime) -> None:
        self.t = t

    def __call__(self) -> dt.datetime:
        return self.t


@pytest.fixture
def fake() -> Iterator[FakeRobinhood]:
    with FakeRobinhood() as f:
        f.tool_answers["review_option_order"] = _wrap(REVIEW_RAW)
        f.tool_answers["get_option_orders"] = _wrap({"orders": [], "next": None})
        f.tool_answers["get_trade_approvals"] = _wrap({"approvals": [], "next": None})
        yield f


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


def _record(occ: str, ticks: dict[str, str] | None = None) -> InstrumentRecord:
    kind = "put" if occ[-9] == "P" else "call"
    return InstrumentRecord(
        occ_symbol=occ,
        instrument_id=UUIDS.get(occ, "u-" + occ),
        chain_id="chain-spy",
        chain_symbol="SPY",
        expiration=EXP,
        strike=f"{int(occ[-8:]) / 1000:.4f}",
        option_type=kind,  # type: ignore[arg-type]
        min_ticks=ticks or {"above_tick": "0.01", "below_tick": "0.01", "cutoff_price": "0.00"},
        as_of=BEFORE,
    )


def _broker(
    fake: FakeRobinhood,
    conn: sqlite3.Connection,
    tmp_path: Path,
    *,
    now: dt.datetime = BEFORE,
    enabled: bool = False,
    multi_leg: bool = True,
) -> tuple[RobinhoodBroker, Clock, list[bool]]:
    store = TokenStore(tmp_path / "rh")
    from tests.test_robinhood_client import _browser

    login(store, open_url=_browser(fake), now=lambda: now, endpoints=fake.endpoints, timeout_s=10)
    client = McpClient(
        TokenProvider(store, endpoints=fake.endpoints, now=lambda: now),
        PIN,
        url=fake.mcp_url,
        sleep=lambda s: None,
    )
    instruments = InstrumentMap(conn)
    instruments.put([_record(LONG), _record(SHORT)])
    clock, switch = Clock(now), [enabled]
    b = RobinhoodBroker(
        client,
        conn=conn,
        instruments=instruments,
        now=clock,
        orders_enabled=lambda: switch[0],
        multi_leg=multi_leg,
    )
    return b, clock, switch


def _vertical(coid: str = "arc2.tok.s0", limit: str = "-0.85", **kw: Any) -> MlegOrder:
    return MlegOrder(
        legs=[MlegLeg(symbol=LONG, side="buy"), MlegLeg(symbol=SHORT, side="sell")],
        qty=2,
        limit_price=D(limit),
        client_order_id=coid,
        **kw,
    )


def _tools(fake: FakeRobinhood) -> list[str]:
    return [m["params"]["name"] for m in fake.mcp_calls if m.get("method") == "tools/call"]


def _args_of(fake: FakeRobinhood, tool: str) -> list[dict[str, Any]]:
    return [
        m["params"]["arguments"]
        for m in fake.mcp_calls
        if m.get("method") == "tools/call" and m["params"]["name"] == tool
    ]


# ---------------------------------------------------------------------------
# Date lock + owner switch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "enabled", "blocked"),
    [
        (BEFORE, False, "date lock"),
        (BEFORE, True, "date lock"),
        (AFTER, False, "live.orders_enabled is off"),
        (dt.datetime(2027, 1, 3, 23, 59, tzinfo=ET), True, "date lock"),
        (AFTER, True, None),
    ],
)
def test_live_orders_block(now: dt.datetime, enabled: bool, blocked: str | None) -> None:
    why = live_orders_block(now, orders_enabled=enabled)
    assert (why is None) if blocked is None else (blocked in (why or ""))


def test_date_lock_reads_et_not_utc() -> None:
    # 2027-01-04 03:00 UTC is still Jan 3 in New York: locked.
    utc = dt.datetime(2027, 1, 4, 3, 0, tzinfo=dt.UTC)
    assert "date lock" in (live_orders_block(utc, orders_enabled=True) or "")
    assert live_orders_block(dt.datetime(2027, 1, 4, 10, 0), orders_enabled=True)  # naive
    assert dt.date(2027, 1, 4) == LIVE_ORDERS_NOT_BEFORE


def test_call_write_refuses_place_before_any_io(fake: FakeRobinhood, tmp_path: Path) -> None:
    b, _, _ = _broker(fake, _mem(), tmp_path)
    before = len(fake.mcp_calls)
    for now, on in ((BEFORE, True), (AFTER, False)):
        with pytest.raises(LiveOrdersLocked):
            b.client.call_write("place_option_order", {"legs": []}, now=now, orders_enabled=on)
    assert len(fake.mcp_calls) == before, "refused before the network"
    with pytest.raises(ToolNotAllowed, match="gated write"):
        b.client.call("place_option_order", {})  # type: ignore[attr-defined]
    with pytest.raises(ToolNotAllowed, match="not a gated write"):
        b.client.call_write("get_portfolio", {}, now=AFTER, orders_enabled=True)


def _mem() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


def test_owner_switch_is_store_only_and_needs_a_confirm_code(monkeypatch, tmp_path) -> None:
    from arc.control.registry import NEVER_TUNABLE, Risk, lookup

    monkeypatch.setenv("ARC_LIVE_ORDERS_ENABLED", "1")
    assert ArcSettings(_env_file=None).live_orders_enabled is False  # type: ignore[call-arg]
    t = lookup("live.orders_enabled")
    assert t.risk is Risk.TRUE and t.env == "live"
    assert "live_orders_not_before" in NEVER_TUNABLE


# ---------------------------------------------------------------------------
# Shadow path
# ---------------------------------------------------------------------------


def test_shadow_before_the_date_lock_records_the_review(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, now=BEFORE, enabled=True)
    with pytest.raises(ShadowOrder) as e:
        b.submit_mleg(_vertical())
    assert e.value.review == REVIEW
    assert "date lock" in e.value.detail
    assert "place_option_order" not in _tools(fake)
    (args,) = _args_of(fake, "review_option_order")
    assert args["direction"] == "credit" and args["price"] == "0.85" and args["type"] == "limit"
    assert args["market_hours"] == "regular_hours" and args["quantity"] == "2"
    assert args["account_number"] == AGENTIC  # injected from the pin
    assert {(leg["option_id"], leg["side"], leg["position_effect"]) for leg in args["legs"]} == {
        (UUIDS[LONG], "buy", "open"),
        (UUIDS[SHORT], "sell", "open"),
    }
    row = IntentRepo(conn).get("arc2.tok.s0")
    assert row is not None and (row.mode, row.state) == ("shadow", "shadow")
    assert row.review == REVIEW and row.request["occ"] == [LONG, SHORT]
    assert AGENTIC not in json.dumps(row.request), "the account number is never stored"
    stored = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM robinhood_order_intents")])
    assert AGENTIC not in stored and AGENTIC not in json.dumps(e.value.review)


def test_venue_error_text_is_redacted(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["review_option_order"] = _error(f"account {AGENTIC} not eligible")
    b, _, _ = _broker(fake, conn, tmp_path)
    with pytest.raises(OrderRefusedByVenue) as e:
        b.submit_mleg(_vertical())
    assert AGENTIC not in e.value.detail and AGENTIC[-4:] in e.value.detail
    stored = json.dumps([tuple(r) for r in conn.execute("SELECT * FROM robinhood_order_intents")])
    assert AGENTIC not in stored


def test_shadow_with_the_switch_off_after_the_lock(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=False)
    with pytest.raises(ShadowOrder, match="orders_enabled is off"):
        b.submit_mleg(_vertical())
    assert "place_option_order" not in _tools(fake)


def test_a_shadow_ref_id_is_never_sent_again(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path)
    with pytest.raises(ShadowOrder):
        b.submit_mleg(_vertical())
    n = len(_tools(fake))
    with pytest.raises(ShadowOrder):
        b.submit_mleg(_vertical())
    assert len(_tools(fake)) == n


def test_close_orders_send_position_effect_close(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path)
    with pytest.raises(ShadowOrder):
        b.submit_mleg(_vertical(position_effect="close", limit="0.40"))
    (args,) = _args_of(fake, "review_option_order")
    assert {leg["position_effect"] for leg in args["legs"]} == {"close"}
    assert args["direction"] == "debit"


# ---------------------------------------------------------------------------
# Refusals before place
# ---------------------------------------------------------------------------


def test_order_checks_refuse(fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path) -> None:
    fake.tool_answers["review_option_order"] = _wrap(
        {**REVIEW, "order_checks": {"buying_power": "insufficient"}}
    )
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with pytest.raises(OrderRefusedByVenue, match="order_checks"):
        b.submit_mleg(_vertical())
    assert "place_option_order" not in _tools(fake)
    row = IntentRepo(conn).get("arc2.tok.s0")
    assert row is not None and row.state == "refused"


def test_multi_leg_refusal_raises_multi_leg_unavailable(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["review_option_order"] = _error("multi-leg orders are not supported")
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with pytest.raises(MultiLegUnavailable):
        b.submit_mleg(_vertical())
    assert "place_option_order" not in _tools(fake), "never legged in"


def test_multi_leg_off_refuses_spreads_before_any_io(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, multi_leg=False)
    assert b.supports_mleg is False and b.info().supports_paper is False
    before = len(fake.mcp_calls)
    with pytest.raises(MultiLegUnavailable):
        b.submit_mleg(_vertical())
    assert len(fake.mcp_calls) == before


def test_off_tick_limit_refused_before_review(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path)
    coarse = {"above_tick": "0.05", "below_tick": "0.01", "cutoff_price": "3.00"}
    b.instruments.put([_record(LONG, coarse)])
    with pytest.raises(OrderRefusedByVenue, match="tick"):
        b.submit_mleg(_vertical(limit="-3.12"))
    assert _args_of(fake, "review_option_order") == []


@pytest.mark.parametrize(
    ("limit", "ok"),
    [("3.10", True), ("3.12", False), ("2.99", True), ("0.07", True), ("-3.15", True)],
)
def test_check_tick(limit: str, ok: bool) -> None:
    rec = _record(LONG, {"above_tick": "0.05", "below_tick": "0.01", "cutoff_price": "3.00"})
    assert (check_tick(D(limit), [rec]) is None) is ok


# ---------------------------------------------------------------------------
# Place (gates open, fake server only)
# ---------------------------------------------------------------------------


def test_place_sends_ref_id_once_and_returns_the_order(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["place_option_order"] = _wrap({"order_id": "rh-ord-1"})
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    assert b.submit_mleg(_vertical()) == "rh-ord-1"
    assert _tools(fake).index("review_option_order") < _tools(fake).index("place_option_order")
    (args,) = _args_of(fake, "place_option_order")
    assert args["ref_id"] == "arc2.tok.s0"
    row = IntentRepo(conn).get("arc2.tok.s0")
    assert row is not None and (row.mode, row.state, row.order_id) == ("live", "placed", "rh-ord-1")
    assert row.review == REVIEW
    assert b.submit_mleg(_vertical()) == "rh-ord-1"  # replay: answered from the intent
    assert len(_args_of(fake, "place_option_order")) == 1


def test_pending_approval_is_open_and_a_decline_is_a_cancel(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["place_option_order"] = _wrap({"approval_id": "ap-1"})
    approval = {
        "approval_id": "ap-1",
        "state": "APPROVAL_STATE_PENDING",
        "created_at": AFTER.isoformat(),
        "proposed_order": {"option": {"legs": [{"option_id": UUIDS[LONG]}]}},
    }
    fake.tool_answers["get_trade_approvals"] = lambda a: _wrap({"approvals": [approval]})
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    bid = b.submit_mleg(_vertical())
    assert bid == APPROVAL_PREFIX + "ap-1"
    st = b.order_status(bid)
    assert st.status == "pending_approval" and st.client_order_id == "arc2.tok.s0"
    assert "pending_approval" in OPEN_ORDER_STATUSES
    refs = b.option_orders_since(AFTER - dt.timedelta(hours=1))
    assert [r.status for r in refs] == ["pending_approval"]
    b.cancel(bid)  # Arc's own pending approval: declined
    assert _args_of(fake, "decline_trade_approval") == [
        {"approval_id": "ap-1", "account_number": AGENTIC}
    ]
    approval["state"] = "APPROVAL_STATE_DECLINED"
    assert b.order_status(bid).status == "cancelled"
    approval["state"] = "APPROVAL_STATE_EXPIRED"
    assert b.order_status(bid).status == "expired"


def test_approved_resolves_to_the_order_under_ref_id_approval_id(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["place_option_order"] = _wrap({"approval_id": "ap-2"})
    fake.tool_answers["get_trade_approvals"] = _wrap(
        {"approvals": [{"approval_id": "ap-2", "state": "APPROVAL_STATE_APPROVED"}]}
    )
    order = {
        "id": "rh-ord-9",
        "ref_id": "ap-2",
        "state": "filled",
        "direction": "credit",
        "processed_quantity": "2",
        "processed_premium": "170",
        "legs": [],
    }
    fake.tool_answers["get_option_orders"] = _wrap({"orders": [order]})
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    bid = b.submit_mleg(_vertical())
    st = b.order_status(bid)
    assert st.status == "filled" and st.filled_qty == 2 and st.filled_avg_price == D("0.85")
    assert IntentRepo(conn).get("arc2.tok.s0").order_id == "rh-ord-9"  # type: ignore[union-attr]


def test_never_declines_an_approval_arc_did_not_create(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with pytest.raises(PermissionError, match="not Arc's"):
        b.cancel(APPROVAL_PREFIX + "someone-elses")
    assert _args_of(fake, "decline_trade_approval") == []


# ---------------------------------------------------------------------------
# Ambiguous place: adopt or unknown, never re-sent
# ---------------------------------------------------------------------------


def test_ambiguous_place_adopts_the_listed_order(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["place_option_order"] = _wrap({"order_id": "rh-lost"})
    fake.drop_reply_for.add("place_option_order")
    fake.tool_answers["get_option_orders"] = _wrap(
        {"orders": [{"id": "rh-lost", "ref_id": "arc2.tok.s0", "state": "queued", "legs": []}]}
    )
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    assert b.submit_mleg(_vertical()) == "rh-lost"
    assert len(_args_of(fake, "place_option_order")) == 1, "a write is never retried"
    row = IntentRepo(conn).get("arc2.tok.s0")
    assert row is not None and (row.state, row.order_id) == ("adopted", "rh-lost")


def test_ambiguous_place_with_no_match_is_unknown(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.drop_reply_for.add("place_option_order")
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with pytest.raises(OrderAmbiguous):
        b.submit_mleg(_vertical())
    with pytest.raises(OrderAmbiguous):
        b.submit_mleg(_vertical())  # never re-sent
    assert len(_args_of(fake, "place_option_order")) == 1
    row = IntentRepo(conn).get("arc2.tok.s0")
    assert row is not None and row.state == "unknown"


def test_ambiguous_place_adopts_a_matching_pending_approval(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.drop_reply_for.add("place_option_order")
    legs = [{"option_id": UUIDS[LONG]}, {"option_id": UUIDS[SHORT]}]
    fake.tool_answers["get_trade_approvals"] = _wrap(
        {
            "approvals": [
                {
                    "approval_id": "ap-7",
                    "state": "APPROVAL_STATE_PENDING",
                    "created_at": AFTER.isoformat(),
                    "proposed_order": {"option": {"legs": legs}},
                }
            ]
        }
    )
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    assert b.submit_mleg(_vertical()) == APPROVAL_PREFIX + "ap-7"


def test_place_answer_refusal_is_not_ambiguous(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["place_option_order"] = _error("market is closed")
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with pytest.raises(OrderRefusedByVenue, match="market is closed"):
        b.submit_mleg(_vertical())
    assert IntentRepo(conn).get("arc2.tok.s0").state == "refused"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Reads: positions, orders, fills
# ---------------------------------------------------------------------------


def test_positions_and_order_status_map_uuid_to_occ(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["get_option_positions"] = _wrap(
        {
            "positions": [
                {
                    "option_id": UUIDS[SHORT],
                    "quantity": "2",
                    "type": "short",
                    "average_price": "-210",
                },
                {"option_id": UUIDS[LONG], "quantity": "2", "type": "long", "average_price": "125"},
                {"option_id": UUIDS[LONG], "quantity": "0", "type": "long"},
            ]
        }
    )
    order = {
        "id": "o1",
        "ref_id": "arc2.tok.s0",
        "state": "partially_filled",
        "direction": "credit",
        "processed_quantity": "1",
        "processed_premium": "85",
        "created_at": AFTER.isoformat(),
        "legs": [
            {
                "option_id": UUIDS[SHORT],
                "side": "sell",
                "executions": [{"quantity": "1", "price": "2.10", "timestamp": AFTER.isoformat()}],
            }
        ],
    }
    fake.tool_answers["get_option_orders"] = _wrap({"orders": [order]})
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER)
    pos = {p.symbol: (p.qty, p.side, p.avg_entry_price) for p in b.positions()}
    assert pos == {SHORT: (D(-2), "short", D("2.1")), LONG: (D(2), "long", D("1.25"))}
    st = b.order_status("o1")
    assert (st.status, st.filled_qty, st.filled_avg_price) == ("partially_filled", 1, D("0.85"))
    assert st.legs is not None and st.legs[0]["symbol"] == SHORT
    (f,) = b.fills(AFTER - dt.timedelta(minutes=1))
    assert (f.symbol, f.qty, f.price, f.client_order_id) == (SHORT, 1, D("2.10"), "arc2.tok.s0")
    (ref,) = b.option_orders_since(AFTER - dt.timedelta(hours=1))
    assert ref.mleg is False and ref.submitted_at == AFTER


def test_account_is_the_pinned_row_masked(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    fake.tool_answers["get_portfolio"] = _wrap(
        {
            "total_value": "5000",
            "cash": "5000",
            "buying_power": {"buying_power": "5000", "unleveraged_buying_power": "5000"},
        }
    )
    b, _, _ = _broker(fake, conn, tmp_path)
    a = b.account()
    assert a.account_id.endswith(AGENTIC[-4:]) and AGENTIC not in a.account_id
    assert (a.equity, a.options_approved_level) == (D(5000), 3)


# ---------------------------------------------------------------------------
# Ladder wiring
# ---------------------------------------------------------------------------


def test_ladder_records_a_shadow_attempt_and_stops(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    from tests import test_execution_ladder as L

    b, _, _ = _broker(fake, conn, tmp_path, now=BEFORE)
    with mock.patch("arc.execution.submission._is_live_venue", return_value=False):
        out = L.run(conn, _AsVertical(b))
    assert out.status is L.ExecStatus.CANCELLED and out.detail.startswith("shadow:")
    assert len(out.attempts) == 1 and out.attempts[0].review == REVIEW
    assert ("noted", "order:shadow") in L.journal(conn)
    assert "place_option_order" not in _tools(fake)


def test_ladder_halts_opens_on_an_unknown_place(
    fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path
) -> None:
    from tests import test_execution_ladder as L

    fake.drop_reply_for.add("place_option_order")
    b, _, _ = _broker(fake, conn, tmp_path, now=AFTER, enabled=True)
    with mock.patch("arc.execution.submission._is_live_venue", return_value=False):
        out = L.run(conn, _AsVertical(b))
    assert out.status is L.ExecStatus.UNCONFIRMED
    assert ("failed", "order:ambiguous") in L.journal(conn)
    rows = conn.execute("SELECT scope, cleared_at FROM halts").fetchall()
    assert [(r[0], r[1]) for r in rows] == [("opens", None)]
    assert len(_args_of(fake, "place_option_order")) == 1


class _AsVertical:
    """The ladder fixture's SPY 565/570 put credit vertical through the real adapter."""

    def __init__(self, broker: RobinhoodBroker) -> None:
        self._b = broker

    def __getattr__(self, name: str) -> Any:
        return getattr(self._b, name)

    def submit_mleg(self, order: MlegOrder) -> str:
        from tests import test_execution_submit as S

        legs = [
            MlegLeg(symbol=LONG if x.symbol == S.LP else SHORT, side=x.side) for x in order.legs
        ]
        return self._b.submit_mleg(order.model_copy(update={"legs": legs}))


# ---------------------------------------------------------------------------
# Rails
# ---------------------------------------------------------------------------


def test_allow_list_still_excludes_exercise_and_replace() -> None:
    for name in ("exercise_option", "cancel_option_exercise", "replace_option_order"):
        assert name in NEVER_ALLOWED and name not in ALLOWED_TOOLS


def test_submit_reaches_only_the_robinhood_adapter_in_live(monkeypatch) -> None:
    from arc.execution.submission import _is_live_venue

    live = mock.Mock(env=ArcSettings.model_fields["env"].annotation("live"))  # type: ignore[misc]
    assert _is_live_venue(object(), live) is False
    rb = RobinhoodBroker.__new__(RobinhoodBroker)
    assert _is_live_venue(rb, live) is True
    paper = mock.Mock(env=ArcSettings.model_fields["env"].annotation("paper"))  # type: ignore[misc]
    assert _is_live_venue(rb, paper) is False


def test_gate_never_imports_the_client() -> None:
    for p in (REPO / "arc" / "gate").rglob("*.py"):
        text = p.read_text()
        assert "arc.broker.robinhood" not in text, p


def test_reason_codes_have_labels() -> None:
    for code in (
        ReasonCode.ORDER_SHADOW,
        ReasonCode.ORDER_VENUE_REFUSED,
        ReasonCode.ORDER_AMBIGUOUS,
    ):
        assert code in REASON_LABELS


def test_robinhood_cost_overlay() -> None:
    rh, base = load_cost_model(venue="robinhood"), load_cost_model()
    assert rh.orf_per_contract == 0.04 and rh.occ_per_contract == 0.0
    assert rh.commission_per_contract == 0.0
    assert load_cost_model(venue="unknown") == base
