"""E29.6a (D142): Approve / Reject clicks on LIVE cards reach the live store, and only it.

The end-to-end tests run the real plugin, which spawns the real ``arc approve`` CLI on two
scratch stores (one stamped paper, one live). The launcher that stands in for
``.venv/bin/arc`` pins the clock and moves the default live store into ``tmp_path``. The
venue is ``tests.fake_robinhood_mcp`` on 127.0.0.1; no test places an order.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from arc.approvals import (
    ACTION_APPROVE,
    ACTION_APPROVE_LIVE,
    ACTION_REJECT,
    ACTION_REJECT_LIVE,
    render_card,
)
from arc.approvals.service import ApprovalService, LogCardPoster, PostedCard, approval_record
from arc.config import ArcSettings
from arc.context.store import ContextStore
from arc.context.ttl import to_db
from arc.gate import HaltSwitch, issue_token, proposal_hash
from arc.gate.band import PriceBand
from arc.models import GateDecision, Proposal, QuantMetrics, Sizing
from arc.slack.client import ArcSlackClient
from arc.slack.templates import proposal_card
from arc.store.identity import open_store, read_store_env
from arc.store.repos import CandidateRepo, GateDecisionRepo, HaltRepo, ProposalRepo
from arc.structures import credit_vertical
from tests import test_robinhood_broker as RB
from tests.test_robinhood_broker import fake as fake  # noqa: F401 - fixture

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

    from tests.fake_robinhood_mcp import FakeRobinhood

REPO = Path(__file__).resolve().parent.parent
OWNER = "U0OWNER0001"
STRANGER = "U0STRANGER1"
SECRET = "s" * 32
NOW = RB.BEFORE  # 2026-12-28 10:00 ET: orders are still date-locked
CLICK = NOW + dt.timedelta(minutes=1)
H = "c" * 64
_FAKE_LIVE = Path(__file__)  # any existing file satisfies the ~/.arc/live.env guard


@pytest.fixture
def plugin() -> Any:
    path = REPO / "hermes/plugins/arc-approvals/__init__.py"
    spec = importlib.util.spec_from_file_location("arc_approvals_plugin_e296a", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _body(user: str = OWNER) -> dict[str, Any]:
    return {"user": {"id": user}, "container": {"message_ts": "5.5"}, "trigger_id": "T1"}


async def _ack() -> None:
    return None


def _click(plugin: Any, action_id: str, value: str, user: str = OWNER) -> None:
    asyncio.run(plugin.on_action(_ack, _body(user), {"action_id": action_id, "value": value}))


def _submit(plugin: Any, metadata: str, text: str) -> None:
    view = {
        "callback_id": plugin.REASON_CALLBACK_ID,
        "private_metadata": metadata,
        "state": {"values": {"arc_reason": {"reason": {"value": text}}}},
    }
    asyncio.run(plugin.on_reason_submit(_ack, _body(), view))


# ---------------------------------------------------------------------------
# Cards: the action id carries the env
# ---------------------------------------------------------------------------


def _proposal(thesis: str = "t") -> Proposal:
    return Proposal(
        candidate_id=f"cand-{thesis}",
        structure=credit_vertical(
            "put",
            "SPY",
            RB.EXP,
            short_strike=570,
            short_premium="2.10",
            long_strike=565,
            long_premium="1.25",
            as_of=NOW.date(),
        ),
        thesis=thesis,
        quant=QuantMetrics(pop=0.7, ev=D("1"), cost_bps=0.0),
        sizing=Sizing(contracts=1, notional=D("415"), pct_equity=0.083),
        expires_at=NOW + dt.timedelta(minutes=20),
    )


def _buttons(blocks: list[dict[str, Any]]) -> dict[str, str]:
    (actions,) = [b for b in blocks if b["type"] == "actions"]
    return {e["action_id"]: e["value"] for e in actions["elements"]}


def _as_paper(blocks: list[dict[str, Any]]) -> str:
    return json.dumps(blocks).replace('_live"', '"')


#: The paper actions block as it was before E29.6a.
_PAPER_ACTIONS = {
    "type": "actions",
    "block_id": f"arc_approval_{H[:16]}",
    "elements": [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "✅ Approve", "emoji": True},
            "style": "primary",
            "action_id": "arc_approve",
            "value": H,
        },
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "❌ Reject", "emoji": True},
            "style": "danger",
            "action_id": "arc_reject",
            "value": H,
        },
    ],
}


def test_paper_actions_block_is_unchanged() -> None:
    view = render_card(_proposal(), None, proposal_hash=H, actionable=True)
    (actions,) = [b for b in view.blocks if b["type"] == "actions"]
    assert json.dumps(actions) == json.dumps(_PAPER_ACTIONS)


def test_live_card_differs_from_paper_in_the_action_ids_only() -> None:
    p = _proposal()
    paper = render_card(p, None, proposal_hash=H, actionable=True)
    live = render_card(p, None, proposal_hash=H, actionable=True, live=True)
    assert _buttons(paper.blocks) == {"arc_approve": H, "arc_reject": H}
    assert _buttons(live.blocks) == {"arc_approve_live": H, "arc_reject_live": H}
    assert live.text == paper.text
    assert _as_paper(live.blocks) == json.dumps(paper.blocks)


def test_template_card_and_client_follow_the_process_env() -> None:
    kw: dict[str, Any] = {
        "ticker": "SPY",
        "thesis": "t",
        "structure_summary": "s",
        "pop": 0.6,
        "ev": "$1",
        "sizing": "1",
        "proposal_id": H,
    }
    assert list(_buttons(proposal_card(**kw))) == [ACTION_APPROVE, ACTION_REJECT]
    assert _as_paper(proposal_card(**kw, live=True)) == json.dumps(proposal_card(**kw))
    sent: list[dict[str, Any]] = []
    web = SimpleNamespace(chat_postMessage=lambda **m: sent.append(m) or {"ts": "1"})
    for live in (False, True):
        ArcSlackClient(client=web, live=live).post_proposal(thread_ts="1", **kw)  # type: ignore[arg-type]
    assert list(_buttons(sent[0]["blocks"])) == [ACTION_APPROVE, ACTION_REJECT]
    assert list(_buttons(sent[1]["blocks"])) == [ACTION_APPROVE_LIVE, ACTION_REJECT_LIVE]


# ---------------------------------------------------------------------------
# Plugin: action id -> env
# ---------------------------------------------------------------------------


@pytest.fixture
def runs(plugin: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str]]]:
    """Every CLI call the plugin makes, from a gateway pointed at a paper store."""
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append((cmd[1:], kw["env"]))
        return subprocess.CompletedProcess(cmd, 1, '{"outcome": "unknown_proposal"}', "")

    monkeypatch.setattr(plugin.subprocess, "run", fake_run)
    monkeypatch.setenv("ARC_DB_PATH", "/paper/arc.db")
    monkeypatch.delenv("ARC_ENV", raising=False)
    return seen


@pytest.mark.parametrize(
    ("action_id", "flag"), [(ACTION_APPROVE_LIVE, "--approve"), (ACTION_REJECT_LIVE, "--reject")]
)
def test_live_click_runs_live_once_without_the_paper_path(
    plugin: Any, runs: list, action_id: str, flag: str
) -> None:
    """The CLI answers ``unknown_proposal``; there is still exactly one call, in live."""
    _click(plugin, action_id, H)
    ((cmd, env),) = runs
    assert cmd == [
        "approve", "decide", "--proposal", H, "--user", OWNER, flag, "--slack-ts", "5.5",
    ]  # fmt: skip
    assert env["ARC_ENV"] == "live" and "ARC_DB_PATH" not in env


@pytest.mark.parametrize("action_id", [ACTION_APPROVE, ACTION_REJECT])
def test_paper_click_keeps_the_gateway_env(plugin: Any, runs: list, action_id: str) -> None:
    _click(plugin, action_id, H)
    ((_, env),) = runs
    assert env == plugin._arc_env()
    assert env["ARC_DB_PATH"] == "/paper/arc.db" and "ARC_ENV" not in env


def test_reject_modal_carries_the_env_to_the_reason(plugin: Any, runs: list) -> None:
    views: list[dict[str, Any]] = []

    class Client:
        async def views_open(self, **kw: Any) -> None:
            views.append(kw["view"])

    plugin.SLACK.client = Client()
    _click(plugin, ACTION_REJECT_LIVE, H)
    _click(plugin, ACTION_REJECT, H)
    assert [v["private_metadata"] for v in views] == [f"live:{H}", H]
    assert "LIVE" in json.dumps(views[0]) and "LIVE" not in json.dumps(views[1])
    runs.clear()
    for v in views:
        _submit(plugin, v["private_metadata"], "too wide")
    assert [c for c, _ in runs] == [
        ["approve", "reason", H, "--user", OWNER, "--text", "too wide"]
    ] * 2
    live_env, paper_env = (e for _, e in runs)
    assert live_env["ARC_ENV"] == "live" and "ARC_DB_PATH" not in live_env
    assert paper_env == plugin._arc_env()


@pytest.mark.parametrize(
    ("action_id", "value"),
    [
        ("arc_approve_LIVE", H),
        ("arc_approve_live2", H),
        ("arc_approve_paper", H),
        (ACTION_APPROVE_LIVE, f"live:{H}"),
        (ACTION_APPROVE_LIVE, H + "\n"),
        (ACTION_APPROVE, H + "0"),
        (ACTION_REJECT_LIVE, ""),
    ],
)
def test_malformed_clicks_run_nothing(plugin: Any, runs: list, action_id: str, value: str) -> None:
    _click(plugin, action_id, value)
    assert runs == []


@pytest.mark.parametrize(
    "meta",
    [f"LIVE:{H}", f"paper:{H}", f"staging:{H}", f"live:live:{H}", "live:", f":{H}", H + "\n"],
)
def test_malformed_modal_metadata_runs_nothing(plugin: Any, runs: list, meta: str) -> None:
    _submit(plugin, meta, "x")
    assert runs == []


def test_all_four_ids_are_registered(plugin: Any) -> None:
    got: list[str] = []
    plugin.register(SimpleNamespace(register_slack_action_handler=lambda a, cb: got.append(a)))
    assert got == [ACTION_APPROVE, ACTION_REJECT, ACTION_APPROVE_LIVE, ACTION_REJECT_LIVE]


# ---------------------------------------------------------------------------
# End to end: two scratch stores, the real CLI, a fake venue
# ---------------------------------------------------------------------------

#: Stands in for ``.venv/bin/arc``: the real CLI, with a pinned clock and the per-env
#: default live store (``<repo>/data/arc-live.db``) under the scratch repo.
_LAUNCHER = """\
#!{python}
import datetime, sys
sys.path.insert(0, {repo!r})
import arc.config, arc.utils.calendar as cal
arc.config.__file__ = {config!r}
now = datetime.datetime.fromisoformat({now!r}).replace(tzinfo=cal.ET)
cal.now_et = lambda: now
from arc.cli import main
sys.exit(main())
"""


def _settings(env: str) -> ArcSettings:
    return ArcSettings(  # type: ignore[call-arg]
        _env_file=None, env=env, account_profile="margin", gate_secret=SECRET
    )


def _seed(conn: sqlite3.Connection, p: Proposal, *, published: bool = True) -> str:
    """*p* gated (with a token) and, if *published*, pending approval as the sweep leaves it."""
    ph = proposal_hash(p)
    CandidateRepo(conn).insert(
        ticker="SPY", stance="bullish", catalyst_type="t", confidence=0.7, id=p.candidate_id
    )
    ProposalRepo(conn).insert(
        candidate_id=p.candidate_id,
        proposal_hash=ph,
        structure_json=p.structure.model_dump_json(),
        thesis=p.thesis,
        quant_json=p.quant.model_dump_json(),
        sizing_json=p.sizing.model_dump_json(),
        expires_at=p.expires_at.isoformat(),
        ticker="SPY",
    )
    band = PriceBand(lo=D("-0.85"), hi=D("-0.76"), max_steps=3)
    gate = issue_token(
        GateDecision(proposal_hash=ph, passed=True), p, secret=SECRET.encode(), now=NOW, band=band
    )
    GateDecisionRepo(conn).insert(proposal_hash=ph, passed=True, token=gate.token)
    if not published:
        return ph
    with conn:
        conn.execute(
            "INSERT INTO approval_requests (proposal_hash, ticker, day, proposal_json, status, "
            "channel, created_at, expires_at) VALUES (?, 'SPY', ?, ?, 'pending', 'log', ?, ?)",
            (ph, NOW.date().isoformat(), p.model_dump_json(), to_db(NOW), to_db(p.expires_at)),
        )
    return ph


@pytest.fixture
def stores(
    plugin: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[sqlite3.Connection, sqlite3.Connection]:
    """``(paper, live)`` scratch stores; the plugin and its CLI see only these."""
    monkeypatch.setattr("arc.config._LIVE_ENV_PATH", _FAKE_LIVE)
    for var in ("ARC_ENV", "ARC_DB_PATH", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    root = tmp_path / "repo"
    arc_bin = root / ".venv" / "bin" / "arc"
    arc_bin.parent.mkdir(parents=True)
    arc_bin.write_text(
        _LAUNCHER.format(
            python=sys.executable,
            repo=str(REPO),
            config=str(root / "arc" / "config.py"),
            now=CLICK.replace(tzinfo=None).isoformat(),
        )
    )
    arc_bin.chmod(0o755)
    monkeypatch.setattr(plugin, "REPO_DIR", root)

    home = tmp_path / "home"
    (home / ".arc").mkdir(parents=True)
    (home / ".arc" / "live.env").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ARC_APPROVER_SLACK_USER_IDS", OWNER)

    paper = open_store(root / "data" / "arc.db", settings=_settings("paper"), now=NOW)
    live = open_store(root / "data" / "arc-live.db", settings=_settings("live"), now=NOW)
    # The gateway's env names the paper store: a live click must not inherit it.
    monkeypatch.setenv("ARC_DB_PATH", str(root / "data" / "arc.db"))
    return paper, live


def _state(conn: sqlite3.Connection, ph: str) -> tuple[str, str] | None:
    r = conn.execute(
        "SELECT status, reason FROM approval_requests WHERE proposal_hash = ?", (ph,)
    ).fetchone()
    return None if r is None else (r[0], r[1])


def test_live_clicks_resolve_only_the_live_request(
    plugin: Any,
    stores: tuple[sqlite3.Connection, sqlite3.Connection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paper, live = stores
    outcomes: list[str] = []
    real: Callable[..., dict] = plugin._run

    def spy(cmd: list[str], what: str, env: str) -> dict:
        res = real(cmd, what, env)
        outcomes.append(f"{env} {cmd[2]}: {res['outcome']}")
        return res

    monkeypatch.setattr(plugin, "_run", spy)
    both = _proposal("both")
    ph = _seed(paper, both)
    assert _seed(live, both) == ph  # the same hash is pending in both stores
    live_only, paper_only = _seed(live, _proposal("live")), _seed(paper, _proposal("paper"))

    _click(plugin, ACTION_APPROVE_LIVE, ph, STRANGER)  # the CLI's approver rule holds in live
    _click(plugin, ACTION_APPROVE_LIVE, ph)
    assert _state(live, ph) == ("approved", "") and _state(paper, ph) == ("pending", "")
    _click(plugin, ACTION_REJECT, ph)
    assert _state(live, ph) == ("approved", "")
    assert (_state(paper, ph) or ("",))[0] == "rejected"

    _click(plugin, ACTION_APPROVE, live_only)  # neither store falls back to the other
    _click(plugin, ACTION_APPROVE_LIVE, paper_only)
    assert _state(live, live_only) == _state(paper, paper_only) == ("pending", "")

    _click(plugin, ACTION_REJECT_LIVE, live_only)
    _submit(plugin, f"live:{live_only}", "too close to FOMC")
    assert _state(live, live_only) == ("rejected", f"rejected by <@{OWNER}>: too close to FOMC")

    assert outcomes == [
        "live decide: unauthorized",
        "live decide: approved",
        "paper decide: rejected",
        "paper decide: unknown_proposal",
        "live decide: unknown_proposal",
        "live decide: rejected",
        "live reason: recorded",
    ]
    assert [(read_store_env(c) or SimpleNamespace(env="")).env for c in (paper, live)] == [
        "paper",
        "live",
    ]


def test_an_approved_live_card_ends_in_a_shadow_review(
    plugin: Any,
    stores: tuple[sqlite3.Connection, sqlite3.Connection],
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
) -> None:
    from arc.broker.ladder_job import load_approved
    from arc.execution.ladder import ExecStatus, execute

    paper, live = stores
    ph = _seed(live, _proposal())
    _click(plugin, ACTION_APPROVE_LIVE, ph)
    approval = approval_record(live, ph)
    assert approval is not None and approval.slack_user == OWNER and approval.at == CLICK

    now = CLICK + dt.timedelta(minutes=1)
    broker, _, _ = RB._broker(fake, live, tmp_path, now=now)
    proposal, decision, kind, ticker, _ = load_approved(live, ph)
    assert decision is not None
    out = execute(
        proposal,
        decision,
        approval,
        conn=live,
        broker=broker,
        config=_settings("live"),
        halt=HaltSwitch(HaltRepo(live)),
        clock=lambda: now,
        sleep=lambda s: None,
        kind=kind,
        ticker=ticker,
    )
    assert out.status is ExecStatus.CANCELLED and out.detail.startswith("shadow:")
    tools = RB._tools(fake)
    assert "review_option_order" in tools and "place_option_order" not in tools
    assert [tuple(r) for r in live.execute("SELECT mode, state FROM robinhood_order_intents")] == [
        ("shadow", "shadow")
    ]
    assert paper.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# The sweep sets the ids from its settings' env
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "ids"),
    [
        ("paper", [ACTION_APPROVE, ACTION_REJECT]),
        ("live", [ACTION_APPROVE_LIVE, ACTION_REJECT_LIVE]),
    ],
)
def test_sweep_posts_and_reposts_with_the_env_ids(
    env: str, ids: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """First post fails, the retry goes out: both cards use the running env."""
    monkeypatch.setattr("arc.config._LIVE_ENV_PATH", _FAKE_LIVE)
    monkeypatch.delenv("ARC_DB_PATH", raising=False)
    s = _settings(env).model_copy(update={"auto_approve": False})
    conn = open_store(":memory:", settings=s, now=NOW)
    p = _proposal()
    ph = _seed(conn, p, published=False)
    ContextStore(conn).write(
        kind="proposal", subject="SPY", payload=p, produced_by="t", run_id="run-1", now=NOW
    )
    conn.execute("PRAGMA foreign_keys = OFF")  # no routine_runs row for run-1
    with conn:
        conn.execute(
            "UPDATE proposals SET day = ?, run_id = 'run-1' WHERE proposal_hash = ?",
            (NOW.date().isoformat(), ph),
        )

    class Flaky(LogCardPoster):
        def post(self, day: dt.date, view: Any, *, chain_run_id: str | None = None) -> PostedCard:
            super().post(day, view, chain_run_id=chain_run_id)
            if len(self.posted) == 1:
                raise RuntimeError("slack down")
            return PostedCard(channel="C", thread_ts="1", message_ts="2")

    poster = Flaky()
    svc = ApprovalService(conn, s, poster)
    svc.sweep(NOW)
    svc.sweep(NOW + dt.timedelta(minutes=5))
    assert [list(_buttons(v.blocks)) for _, v in poster.posted] == [ids, ids]
    assert _state(conn, ph) == ("pending", "")
