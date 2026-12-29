"""E29.5 (D142): live wiring safety (caps file, registry keys, redaction, SOD baseline,
halt cleanup, kill switches, sizing clamp, open-time re-check).

Everything runs against fakes: the Robinhood calls go to ``tests.fake_robinhood_mcp``
on 127.0.0.1, time is injected, and no test places an order.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal as D
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from pydantic import ValidationError

from arc.broker.robinhood.baseline import baseline_key, observe_start_of_day
from arc.broker.robinhood.intents import IntentRepo
from arc.broker.robinhood.mcp_client import redact_number
from arc.config import ArcSettings
from arc.control.registry import REGISTRY, Target
from arc.live_limits import DEFAULT_LIVE_LIMITS_PATH, HARD_LIMITS, LiveLimits, load_live_limits
from arc.sizing import SizingResult, apply_live_cap
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET
from tests.fake_robinhood_mcp import AGENTIC, FakeRobinhood

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator

_FAKE_LIVE = Path(__file__)
PRE = dt.datetime(2026, 12, 28, 8, 0, tzinfo=ET)  # Monday, before the open
MID = dt.datetime(2026, 12, 28, 11, 0, tzinfo=ET)  # same session, market open


def live_cfg(**kw: object) -> ArcSettings:
    with mock.patch("arc.config._LIVE_ENV_PATH", _FAKE_LIVE):
        return ArcSettings(  # type: ignore[call-arg]
            _env_file=None, env="live", account_profile="margin", **kw
        )


@pytest.fixture(autouse=True)
def _no_host_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """The kill switches never read this machine's real agent configs in tests."""
    monkeypatch.setattr("arc.broker.robinhood.foreign_clients.scan_local_agent_configs", lambda: [])


def _mem() -> sqlite3.Connection:
    c = connect(":memory:")
    migrate(c)
    return c


# ---------------------------------------------------------------------------
# config/live.yaml + registry
# ---------------------------------------------------------------------------


def test_committed_caps_are_the_owner_decisions() -> None:
    lim = load_live_limits()
    assert lim.per_trade_max_loss == D(500)
    assert (lim.max_open_positions, lim.max_opens_per_day, lim.max_contracts) == (4, 2, 1)
    assert lim.daily_loss_halt_pct == D("0.10")
    assert lim.equity_floor == D(2000)
    assert lim.expect_trade_approvals is True
    assert lim.approval_wait_seconds == 900  # E29.4b


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("per_trade_max_loss", 1001),
        ("max_open_positions", 7),
        ("max_opens_per_day", 6),
        ("max_contracts", 6),
        ("daily_loss_halt_pct", 0.21),
        ("equity_floor", 999),
        ("approval_wait_seconds", 1201),
    ],
)
def test_no_file_or_override_passes_a_hard_limit(key: str, value: object) -> None:
    with pytest.raises(ValidationError):
        load_live_limits(overrides={(key,): value})


def test_unknown_key_refused(tmp_path: Path) -> None:
    p = tmp_path / "live.yaml"
    p.write_text(DEFAULT_LIVE_LIMITS_PATH.read_text() + "\nmax_loss_typo: 1\n")
    with pytest.raises(ValidationError):
        load_live_limits(p)


def test_registry_live_keys_mirror_the_hard_limits() -> None:
    live = {t.key: t for t in REGISTRY.values() if t.target is Target.LIVE}
    assert set(live) == {f"live.{k}" for k in LiveLimits.model_fields} - {
        "live.account_equity_reference"
    }
    for name, ceiling in HARD_LIMITS.items():
        assert D(str(live[f"live.{name}"].hard_ceiling)) == ceiling, name


def test_live_forces_robinhood_mcp_and_loads_caps() -> None:
    s = live_cfg(broker_venue="alpaca", broker_transport="rest")
    assert (s.broker_venue, s.broker_transport) == ("robinhood", "mcp")
    assert s.live_limits == load_live_limits()


def test_live_registry_override_reaches_effective_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from arc.control.effective import effective_settings
    from arc.control.service import ControlService

    # every config read re-validates ArcSettings, and CI has no ~/.arc/live.env
    monkeypatch.setattr("arc.config._LIVE_ENV_PATH", _FAKE_LIVE)
    owner = "U0OWNER0001"
    conn = _mem()
    s = live_cfg(approver_slack_user_ids=[owner])
    svc = ControlService(conn, base=s, now=lambda: PRE, is_halted=lambda: False)
    r = svc.set("live.max_opens_per_day", "1", actor=owner, source="cli")
    assert r.outcome == "applied", r.message  # lowering a cap is safer
    eff = effective_settings(conn, base=s)
    assert eff.live_limits is not None and eff.live_limits.max_opens_per_day == 1
    bad = svc.set("live.max_opens_per_day", "9", actor=owner, source="cli")
    assert bad.outcome in {"refused", "error"}


# ---------------------------------------------------------------------------
# redaction at the MCP client boundary
# ---------------------------------------------------------------------------


def test_redact_number_masks_every_string_but_the_pin_field() -> None:
    masked = "****5678"
    node = {
        "account_number": AGENTIC,
        "approval_url": f"https://robinhood.com/approve?accountNumber={AGENTIC}&x=1",
        "nested": [{"note": f"acct {AGENTIC} ok"}, AGENTIC],
        AGENTIC: "key",
    }
    out = redact_number(node, AGENTIC, masked)
    assert out["account_number"] == AGENTIC  # pin matching needs it; _scrub drops it
    assert AGENTIC not in json.dumps({k: v for k, v in out.items() if k != "account_number"})
    assert masked in out["approval_url"]


# ---------------------------------------------------------------------------
# start-of-day baseline
# ---------------------------------------------------------------------------


def _sod(conn: sqlite3.Connection, now: dt.datetime, eq: str, pend: str = "0", flat=True):
    return observe_start_of_day(
        conn, now=now, equity=D(eq), pending_deposits=D(pend), flat=lambda: flat
    )


def test_pre_open_reading_is_the_baseline_and_first_wins() -> None:
    conn = _mem()
    assert _sod(conn, PRE, "5000").sod_equity == D(5000)
    assert _sod(conn, MID, "4700", flat=False).sod_equity == D(5000)  # loss stays visible
    row = json.loads(
        conn.execute(
            "SELECT value FROM routine_state WHERE key = ?", (baseline_key(PRE.date()),)
        ).fetchone()[0]
    )
    assert row["reason"] == "pre_open"


def test_in_session_reading_needs_flat_and_no_intent() -> None:
    conn = _mem()
    assert _sod(conn, MID, "5000", flat=False).sod_equity is None
    IntentRepo(conn).create(ref_id="arc2.x", mode="shadow", request={}, now=MID)
    assert _sod(conn, MID, "5000", flat=True).sod_equity is None  # Arc acted today
    other = _mem()
    assert _sod(other, MID, "5000", flat=True).sod_equity == D(5000)


def test_unknown_book_is_not_flat() -> None:
    conn = _mem()

    def boom() -> bool:
        raise RuntimeError("venue down")

    got = observe_start_of_day(conn, now=MID, equity=D(5000), pending_deposits=D(0), flat=boom)
    assert got.sod_equity is None


def test_deposit_after_the_baseline_is_netted_out() -> None:
    conn = _mem()
    _sod(conn, PRE, "5000")
    got = _sod(conn, MID, "6000", pend="1000", flat=False)  # +$1,000 deposit, no P&L
    assert got.sod_equity == D(6000)
    settled = _sod(conn, MID + dt.timedelta(hours=1), "6000", pend="0", flat=False)
    assert settled.sod_equity == D(6000)  # settling (pending falls) is not a withdrawal


def test_zero_equity_never_recorded() -> None:
    conn = _mem()
    assert _sod(conn, PRE, "0").sod_equity is None


def test_venue_sod_wins_in_the_baseline() -> None:
    from arc.reconcile.baseline import start_of_day_equity

    b = start_of_day_equity(
        _mem(), PRE.date(), broker_last_equity=None, venue_sod=D(5000), transfers=D(0)
    )
    assert b is not None and (b.value, b.source) == (D(5000), "venue_sod")


# ---------------------------------------------------------------------------
# sizing clamp
# ---------------------------------------------------------------------------


def _size(n: int, per: str) -> SizingResult:
    return SizingResult(
        contracts=n, cap_contracts=n, suggestion=n, max_loss_total=D(per) * n, pct_equity=0.1
    )


def test_sizing_clamps_to_live_max_loss() -> None:
    got = apply_live_cap(_size(3, "200"), None, D(5000), max_loss_cap=D(500))
    assert (got.contracts, got.max_loss_total, got.code) == (2, D(400), "live_capped")


def test_sizing_no_trade_when_one_contract_is_over_the_cap() -> None:
    got = apply_live_cap(_size(1, "600"), 1, D(5000), max_loss_cap=D(500))
    assert (got.contracts, got.code, got.trade) == (0, "live_loss_cap", False)


def test_sizing_untouched_in_paper() -> None:
    s = _size(3, "600")
    assert apply_live_cap(s, None, D(5000)) is s


# ---------------------------------------------------------------------------
# halt cleanup + kill switches (fake Robinhood)
# ---------------------------------------------------------------------------


def _wrap(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps({"data": data})}],
        "structuredContent": {"data": data},
    }


@pytest.fixture
def fake() -> Iterator[FakeRobinhood]:
    with FakeRobinhood() as f:
        f.tool_answers["get_option_orders"] = _wrap({"orders": [], "next": None})
        f.tool_answers["get_equity_orders"] = _wrap({"orders": [], "next": None})
        f.tool_answers["get_trade_approvals"] = _wrap({"approvals": [], "next": None})
        f.tool_answers["get_option_positions"] = _wrap({"positions": [], "next": None})
        f.tool_answers["get_portfolio"] = _wrap(
            {"total_value": "5000.00", "cash": "5000.00", "pending_deposits": "0"}
        )
        yield f


def _broker(fake: FakeRobinhood, conn: sqlite3.Connection, tmp_path: Path, now=PRE):
    from tests.test_robinhood_broker import _broker as make

    b, _, _ = make(fake, conn, tmp_path, now=now)
    return b


def _calls(fake: FakeRobinhood, tool: str) -> list[dict[str, Any]]:
    return [
        m["params"]["arguments"]
        for m in fake.mcp_calls
        if m.get("method") == "tools/call" and m["params"]["name"] == tool
    ]


def test_halt_cancels_only_arcs_working_orders(fake: FakeRobinhood, tmp_path: Path) -> None:
    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    IntentRepo(conn).create(ref_id="ref-arc", mode="live", request={}, now=PRE)
    IntentRepo(conn).create(ref_id="ref-done", mode="live", request={}, now=PRE)
    fake.tool_answers["get_option_orders"] = _wrap(
        {
            "orders": [
                {"id": "o-arc", "ref_id": "ref-arc", "state": "confirmed"},
                {"id": "o-own", "ref_id": "ref-owner-app", "state": "queued"},
                {"id": "o-done", "ref_id": "ref-done", "state": "filled"},
            ],
            "next": None,
        }
    )
    assert b.cancel_open_orders() == 1
    assert [a["order_id"] for a in _calls(fake, "cancel_option_order")] == ["o-arc"]


def test_stop_opens_leaves_closing_orders_working(fake: FakeRobinhood, tmp_path: Path) -> None:
    """E34.4: exits still run under `!stop opens`, so a working close is not cancelled."""
    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    repo = IntentRepo(conn)
    for name, effects in {
        "open": ["open", "open"], "close": ["close", "close"], "mixed": ["close", "open"],
        "unknown": [],
    }.items():  # fmt: skip
        legs = [{"position_effect": e} for e in effects]
        repo.create(ref_id=f"ref-{name}", mode="live", request={"legs": legs}, now=PRE)
    orders = [
        {"id": f"o-{n}", "ref_id": f"ref-{n}", "state": "confirmed"}
        for n in ("open", "close", "mixed", "unknown")
    ]
    fake.tool_answers["get_option_orders"] = _wrap({"orders": orders, "next": None})
    assert b.cancel_open_orders(opens_only=True) == 3
    sent = [a["order_id"] for a in _calls(fake, "cancel_option_order")]
    assert sent == ["o-open", "o-mixed", "o-unknown"]


def test_stop_opens_leaves_a_pending_close_approval(fake: FakeRobinhood, tmp_path: Path) -> None:
    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    repo = IntentRepo(conn)
    for name in ("open", "close"):
        legs = [{"position_effect": name}]
        repo.create(ref_id=f"ref-{name}", mode="live", request={"legs": legs}, now=PRE)
        conn.execute(
            "UPDATE robinhood_order_intents SET approval_id = ? WHERE ref_id = ?",
            (f"ap-{name}", f"ref-{name}"),
        )
    conn.commit()
    pending = [
        {"approval_id": f"ap-{n}", "state": "APPROVAL_STATE_PENDING"}
        for n in ("open", "close", "owner")
    ]
    fake.tool_answers["get_trade_approvals"] = _wrap({"approvals": pending, "next": None})
    fake.tool_answers["decline_trade_approval"] = _wrap({})
    assert b.decline_own_pending(opens_only=True) == 1
    assert [a["approval_id"] for a in _calls(fake, "decline_trade_approval")] == ["ap-open"]


@pytest.mark.parametrize(
    ("text", "want"), [("!stop opens", [True]), ("!stop all", [False]), ("!resume", [])]
)
def test_the_slack_command_says_which_orders_to_cancel(
    text: str, want: list[bool], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from arc import cli

    seen: list[bool] = []

    def cancel(*, opens_only: bool) -> str:
        seen.append(opens_only)
        return "Robinhood: done"

    monkeypatch.setattr(cli, "_cancel_live_orders", cancel)
    monkeypatch.setenv("ARC_ENV", "paper")
    db = ["--db", str(tmp_path / "a.db"), "--engine-db", str(tmp_path / "none.db")]
    assert cli.main(["slack-command", "--user", "U1", "--text", text, *db]) == 0
    assert seen == want


def test_cancel_venue_orders_never_raises() -> None:
    from arc.live_safety import cancel_venue_orders

    class Boom:
        def cancel_open_orders(self, *, opens_only: bool = False) -> int:
            raise RuntimeError("down")

    assert "FAILED" in cancel_venue_orders(Boom())
    assert cancel_venue_orders(object()) == ""  # paper Alpaca: nothing to do


def test_kill_switches_clean_account(fake: FakeRobinhood, tmp_path: Path) -> None:
    from arc.live_safety import live_kill_switches

    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    assert live_kill_switches(b, live_cfg()) == []


def test_kill_switches_trip_and_halt_once(fake: FakeRobinhood, tmp_path: Path) -> None:
    from arc.gate.halt import HaltSwitch
    from arc.live_safety import live_kill_switches, raise_kill_halts
    from arc.store.repos import HaltRepo

    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    pf = next(t for t in fake.tools if t["name"] == "get_portfolio")
    drifted = {**pf, "inputSchema": {**pf.get("inputSchema", {}), "required": ["new_arg"]}}
    fake.tools = [t for t in fake.tools if t["name"] != "get_portfolio"] + [drifted]
    fake.tool_answers["get_portfolio"] = _wrap({"total_value": "1500.00", "cash": "1500"})
    fake.tool_answers["get_trade_approval_setting"] = _wrap(
        {"setting": {"account_number": AGENTIC, "human_must_approve_trades": False}}
    )
    IntentRepo(conn).create(ref_id="ref-u", mode="live", request={}, now=PRE)
    IntentRepo(conn).update("ref-u", state="unknown", now=PRE)
    hits = live_kill_switches(b, live_cfg())
    assert {h.switch for h in hits} == {
        "schema_drift",
        "equity_floor",
        "intent_unknown",
        "approvals",
    }
    assert AGENTIC not in json.dumps([h.model_dump() for h in hits])
    raised = raise_kill_halts(conn, hits, now=MID)
    assert len(raised) == 4
    assert HaltSwitch(HaltRepo(conn), now=MID).opens_blocked()
    assert raise_kill_halts(conn, hits, now=MID + dt.timedelta(minutes=5)) == []


def test_auth_failure_trips_the_auth_switch() -> None:
    from arc.broker.robinhood.oauth import RefreshFailed
    from arc.live_safety import live_kill_switches

    class Client:
        def list_tools(self) -> list[dict[str, Any]]:
            raise RefreshFailed("refresh rejected")

    class B:
        client = Client()

    hits = live_kill_switches(B(), live_cfg())
    assert [h.switch for h in hits] == ["auth"]
    assert "arc robinhood login" in hits[0].reason


def test_approval_setting_unreadable_trips() -> None:
    from arc.live_safety import approval_setting_hit

    assert approval_setting_hit(True, live_cfg()) is None
    hit = approval_setting_hit(None, live_cfg())
    assert hit is not None and "unreadable" in hit.reason


# ---------------------------------------------------------------------------
# opens/day counter + open-time re-check
# ---------------------------------------------------------------------------


def _exec(conn: sqlite3.Connection, phash: str, at: dt.datetime) -> None:
    from arc.context.ttl import to_db

    conn.execute("PRAGMA foreign_keys = OFF")  # no proposals row needed for a count
    conn.execute(
        "INSERT INTO executions (proposal_hash, kind, status, token_version, band_lo, "
        "band_hi, max_steps, contracts, started_at) "
        "VALUES (?, 'open', 'working', 'arc2', '1', '1', 1, 1, ?)",
        (phash, to_db(at)),
    )


def test_live_opens_today_counts_this_et_day_only() -> None:
    from arc.book.account import live_opens_today

    conn = _mem()
    paper = ArcSettings(_env_file=None)  # type: ignore[call-arg]
    assert live_opens_today(conn, paper, now=MID) is None
    assert live_opens_today(conn, live_cfg(), now=MID) == 0
    _exec(conn, "h-yesterday", MID - dt.timedelta(days=1))
    _exec(conn, "h-1", PRE)
    _exec(conn, "h-2", MID)
    assert live_opens_today(conn, live_cfg(), now=MID) == 2
    assert live_opens_today(conn, live_cfg(), now=MID, exclude_proposal_hash="h-2") == 1


# ---------------------------------------------------------------------------
# first live day, floor + halt boundaries, approval URL redaction (owner acceptance)
# ---------------------------------------------------------------------------


def test_first_live_day_baseline_lets_the_gate_evaluate(
    fake: FakeRobinhood, tmp_path: Path
) -> None:
    from arc.book.account import account_baseline, account_snapshot
    from arc.gate.rules import RuleCode
    from tests.test_gate import codes, run
    from tests.test_gate_live_limits import one

    conn = _mem()  # empty live store: no Arc close, Robinhood has no last_equity
    info = _broker(fake, conn, tmp_path, now=PRE).account()
    base = account_baseline(conn, info, PRE)
    assert base is not None and (base.value, base.source) == (D(5000), "venue_sod")
    snap = account_snapshot(info, PRE, baseline=base, live_opens_today=0)
    d = run(one(), snap, config=live_cfg())
    assert RuleCode.DAILY_LOSS.value not in codes(d)

    late = _mem()  # first reading mid-session with a position on: no baseline
    fake.tool_answers["get_option_positions"] = _wrap(
        {"positions": [{"option_id": "x", "quantity": "1"}], "next": None}
    )
    info2 = _broker(fake, late, tmp_path / "late", now=MID).account()
    assert account_baseline(late, info2, MID) is None
    snap2 = account_snapshot(info2, MID, baseline=None, live_opens_today=0)
    assert RuleCode.DAILY_LOSS.value in codes(run(one(), snap2, config=live_cfg()))


def test_research_portfolio_context_accepts_the_venue_baseline(
    fake: FakeRobinhood, tmp_path: Path
) -> None:
    """Research's account view builds on live, where the baseline is ``venue_sod``."""
    from arc.pipeline.env import PipelineEnv
    from arc.pipeline.portfolio_context import build_portfolio_context

    conn = _mem()
    info = _broker(fake, conn, tmp_path, now=PRE).account()
    env = PipelineEnv.fixtures()
    env.account = lambda: info
    env.positions = lambda: []
    pc = build_portfolio_context(
        conn, env, live_cfg(), info=info, now=MID, halted=False, budget_tier="normal"
    )
    assert pc.account.prev_close_source == "venue_sod"
    assert pc.account.prev_close == 5000.0
    assert pc.account.day_pnl == 0.0
    assert type(pc).model_validate_json(pc.model_dump_json()) == pc  # stored and re-read


def test_portfolio_account_accepts_every_baseline_source() -> None:
    from typing import get_args

    from arc.positions.portfolio import PortfolioAccount
    from arc.reconcile.baseline import BaselineSource

    for source in get_args(BaselineSource):
        acct = PortfolioAccount(
            equity=5000.0,
            prev_close_source=source,
            cash=5000.0,
            buying_power=5000.0,
            halted=False,
            order_budget_tier="normal",
        )
        assert acct.prev_close_source == source


@pytest.mark.parametrize(
    ("equity", "blocked"), [(D("2000.01"), False), (D(2000), False), (D("1999.99"), True)]
)
def test_equity_floor_boundary(equity: D, blocked: bool) -> None:
    from arc.gate.rules import RuleCode
    from tests.test_gate import codes, run
    from tests.test_gate_live_limits import live_acct, one

    d = run(one(), live_acct(equity=equity, last_equity=equity), config=live_cfg())
    assert (RuleCode.LIVE_EQUITY_FLOOR.value in codes(d)) is blocked


@pytest.mark.parametrize(
    ("equity", "blocked"), [(D("4500.01"), False), (D(4500), True), (D("4499.99"), True)]
)
def test_live_daily_loss_ten_percent_boundary(equity: D, blocked: bool) -> None:
    from arc.gate.rules import RuleCode
    from tests.test_gate import codes, run
    from tests.test_gate_live_limits import live_acct, one

    d = run(one(), live_acct(equity=equity, last_equity=D(5000)), config=live_cfg())
    assert (RuleCode.DAILY_LOSS.value in codes(d)) is blocked


def test_approval_url_number_never_reaches_the_store(fake: FakeRobinhood, tmp_path: Path) -> None:
    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    url = f"https://robinhood.com/us/en/agentic/approvals/a-1?accountNumber={AGENTIC}"
    fake.tool_answers["get_trade_approvals"] = _wrap(
        {
            "approvals": [
                {"approval_id": "a-1", "state": "APPROVAL_STATE_PENDING", "approval_url": url}
            ],
            "next": None,
        }
    )
    rows = b.client.call("get_trade_approvals", {})
    blob = json.dumps(rows)
    assert AGENTIC not in blob and "accountNumber=" in blob
    IntentRepo(conn).create(ref_id="r", mode="live", request={"echo": rows}, now=PRE)
    dump = "\n".join(conn.iterdump())
    assert AGENTIC not in dump


def test_error_text_is_redacted() -> None:
    from arc.broker.robinhood.account import AccountPin
    from arc.broker.robinhood.mcp_client import McpClient

    c = McpClient.__new__(McpClient)
    c.pin = AccountPin.of(AGENTIC)
    assert AGENTIC not in c._redact(f"account {AGENTIC} not eligible")


def test_open_time_recheck_refuses_past_the_caps() -> None:
    from types import SimpleNamespace

    from arc.execution.ladder import _live_open_refusal
    from tests.test_gate_live_limits import one

    conn = _mem()
    ctx = SimpleNamespace(conn=conn, config=live_cfg(), clock=lambda: MID, proposal=one())
    assert _live_open_refusal(ctx, "open") is None  # type: ignore[arg-type]
    assert _live_open_refusal(ctx, "close") is None  # type: ignore[arg-type]
    _exec(conn, "h-1", PRE)
    _exec(conn, "h-2", MID)
    why = _live_open_refusal(ctx, "open")  # type: ignore[arg-type]
    assert why is not None and "2 >= max 2" in why
    paper = SimpleNamespace(conn=conn, config=ArcSettings(_env_file=None), clock=lambda: MID)  # type: ignore[call-arg]
    assert _live_open_refusal(paper, "open") is None  # type: ignore[arg-type]
    bare = SimpleNamespace(
        conn=_mem(), config=live_cfg().model_copy(update={"live_limits": None}), clock=lambda: MID
    )
    assert "not loaded" in (_live_open_refusal(bare, "open") or "")  # type: ignore[arg-type]


def test_slack_posts_say_live_in_live_only() -> None:
    from arc.slack.client import LIVE_LABEL, ArcSlackClient

    class Web:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        def chat_postMessage(self, **kw: Any) -> dict[str, str]:  # noqa: N802 - slack_sdk name
            self.sent.append(kw)
            return {"ts": "1"}

    web = Web()
    ArcSlackClient(client=web, live=True).reply(channel="C", thread_ts="1", text="hi")  # type: ignore[arg-type]
    ArcSlackClient(client=web, live=True).post_thread_root(
        channel="C", text=f"{LIVE_LABEL} · x", blocks=[{"type": "section"}]
    )  # type: ignore[arg-type]
    ArcSlackClient(client=web, live=False).reply(channel="C", thread_ts="1", text="hi")  # type: ignore[arg-type]
    assert web.sent[0]["text"] == f"{LIVE_LABEL} · hi"
    assert web.sent[1]["text"].count(LIVE_LABEL) == 1
    assert web.sent[1]["blocks"][0]["type"] == "context"
    assert web.sent[2]["text"] == "hi"


def test_live_store_never_trades_an_arm_or_alpaca(monkeypatch: pytest.MonkeyPatch) -> None:
    from arc.broker.registry import BrokerNotAvailable
    from arc.experiments import broker as xb

    monkeypatch.setattr(xb, "read_identity", lambda conn: object())
    with pytest.raises(BrokerNotAvailable, match="never trades live"):
        xb.trading_broker(_mem(), settings=live_cfg())


def test_monitor_kill_switches_skip_paper_and_non_robinhood() -> None:
    from types import SimpleNamespace

    from arc.routines.monitor import _live_kill_switches

    paper = SimpleNamespace(settings=ArcSettings(_env_file=None))  # type: ignore[call-arg]
    assert _live_kill_switches(paper, SimpleNamespace()) == []  # type: ignore[arg-type]
    live = SimpleNamespace(settings=live_cfg())
    env = SimpleNamespace(broker=SimpleNamespace(venue="alpaca"))
    assert _live_kill_switches(live, env) == []  # type: ignore[arg-type]
