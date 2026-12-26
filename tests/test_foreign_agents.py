"""E29.5b (D142): orders from another AI agent and other local Robinhood clients stop opens.

The Robinhood calls go to ``tests.fake_robinhood_mcp``; the config scan runs on a
``tmp_path`` home. Nothing reads this machine's configs and nothing places an order.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import structlog

from arc.broker.robinhood.foreign_clients import ForeignClient, scan_local_agent_configs
from arc.broker.robinhood.intents import IntentRepo
from arc.live_safety import (
    FOREIGN_ORDER_LOOKBACK,
    KillSwitchHit,
    foreign_client_hits,
    foreign_order_hits,
    live_kill_switches,
    raise_kill_halts,
)
from tests.test_live_wiring import (  # noqa: F401 - fixtures
    MID,
    PRE,
    _broker,
    _calls,
    _mem,
    _no_host_scan,
    _wrap,
    fake,
    live_cfg,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tests.fake_robinhood_mcp import FakeRobinhood

URL = "https://agent.robinhood.com/mcp/trading"
SECRET = "sk-never-shown"  # noqa: S105 - a marker the tests look for
SCAN = "arc.broker.robinhood.foreign_clients.scan_local_agent_configs"


def _order(**kw: Any) -> dict[str, Any]:
    return {
        "id": "order-foreign-1",
        "ref_id": "someone-else",
        "state": "filled",
        "agent_initiated": True,
        "placed_agent": "user",
        "created_at": "2026-12-28T13:00:00Z",
        "updated_at": "2026-12-28T13:00:00Z",
        **kw,
    }


def _orders(*rows: dict[str, Any]) -> dict[str, Any]:
    return _wrap({"orders": list(rows), "next": ""})


def _approvals(*rows: dict[str, Any]) -> dict[str, Any]:
    return _wrap({"approvals": list(rows), "next": ""})


# ---------------------------------------------------------------------------
# foreign orders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "label"), [("get_option_orders", "option"), ("get_equity_orders", "equity")]
)
def test_foreign_agent_order_trips(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
    tool: str,
    label: str,
) -> None:
    b = _broker(fake, _mem(), tmp_path)
    fake.tool_answers[tool] = _orders(_order())
    hits = live_kill_switches(b, live_cfg())
    assert [h.switch for h in hits] == ["foreign_order"]
    assert f"{label} order" in hits[0].reason and "not Arc" in hits[0].reason


@pytest.mark.parametrize("tool", ["get_option_orders", "get_equity_orders"])
@pytest.mark.parametrize("flag", [None, "missing", "false"])
def test_unproven_flag_on_an_unknown_order_trips(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
    tool: str,
    flag: str | None,
) -> None:
    row = _order(agent_initiated=flag)
    if flag == "missing":
        del row["agent_initiated"]
    fake.tool_answers[tool] = _orders(row)
    hits = foreign_order_hits(_broker(fake, _mem(), tmp_path))
    assert len(hits) == 1 and "unproven origin" in hits[0].reason


def test_owners_manual_order_never_trips(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    manual = _order(agent_initiated=False)
    fake.tool_answers["get_option_orders"] = _orders(manual)
    fake.tool_answers["get_equity_orders"] = _orders(manual)
    assert foreign_order_hits(_broker(fake, _mem(), tmp_path)) == []


def test_arcs_own_orders_never_trip(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    repo = IntentRepo(conn)
    for ref in ("ref-1", "ref-2", "ref-3"):
        repo.create(ref_id=ref, mode="live", request={}, now=PRE)
    repo.update("ref-2", state="adopted", now=PRE, order_id="order-2")
    repo.update("ref-3", state="placed", now=PRE, approval_id="appr-3")
    fake.tool_answers["get_option_orders"] = _orders(
        _order(id="order-1", ref_id="ref-1"),
        _order(id="order-2", ref_id=None),
        _order(id="order-3", ref_id="appr-3"),  # approved: filed under the approval id
    )
    fake.tool_answers["get_trade_approvals"] = _approvals({"approval_id": "appr-3"})
    assert foreign_order_hits(b) == []


def test_missing_ids_never_match_an_intent(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    IntentRepo(conn).create(ref_id="ref-1", mode="live", request={}, now=PRE)
    fake.tool_answers["get_option_orders"] = _orders(_order(id=None, ref_id=None))
    assert len(foreign_order_hits(b)) == 1


def test_unknown_pending_approval_trips(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    fake.tool_answers["get_trade_approvals"] = _approvals({"approval_id": "appr-foreign"})
    hits = foreign_order_hits(_broker(fake, _mem(), tmp_path))
    assert len(hits) == 1 and "trade approval" in hits[0].reason


@pytest.mark.parametrize("tool", ["get_option_orders", "get_equity_orders", "get_trade_approvals"])
@pytest.mark.parametrize(
    "answer",
    [
        {"isError": True, "content": [{"type": "text", "text": "down"}]},
        _wrap({"surprise": 1}),
        _wrap({"orders": "x", "approvals": "x"}),
        _wrap({"orders": ["x"], "approvals": ["x"]}),
        _wrap({"orders": [], "approvals": [], "next": "again"}),  # never ends
    ],
    ids=["error", "no-key", "not-a-list", "bad-row", "endless"],
)
def test_failed_read_trips(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
    tool: str,
    answer: dict[str, Any],
) -> None:
    fake.tool_answers[tool] = answer
    hits = foreign_order_hits(_broker(fake, _mem(), tmp_path))
    assert len(hits) == 1 and "unreadable" in hits[0].reason


def test_foreign_order_on_a_later_page_trips(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    fake.tool_answers["get_equity_orders"] = lambda a: (
        _orders(_order())
        if a.get("cursor") == "p2"
        else _wrap({"orders": [_order(agent_initiated=False)], "next": "p2"})
    )
    assert len(foreign_order_hits(_broker(fake, _mem(), tmp_path))) == 1


def test_lookback_is_a_week_of_last_change(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    """The fake filters like Robinhood: inclusive ``updated_at_gte`` in UTC."""
    edge = PRE - FOREIGN_ORDER_LOOKBACK
    rows: list[dict[str, Any]] = []

    def answer(args: dict[str, Any]) -> dict[str, Any]:
        assert "agent_initiated" not in args and "placed_agent" not in args
        since = dt.datetime.fromisoformat(args["updated_at_gte"])
        return _orders(*(r for r in rows if dt.datetime.fromisoformat(r["updated_at"]) >= since))

    fake.tool_answers["get_option_orders"] = answer
    b = _broker(fake, _mem(), tmp_path)
    rows[:] = [_order(updated_at=(edge - dt.timedelta(seconds=1)).isoformat())]
    assert foreign_order_hits(b) == []
    old = (edge - dt.timedelta(days=30)).isoformat()
    rows[:] = [_order(created_at=old, updated_at=edge.isoformat())]  # an old GTC order filled
    assert len(foreign_order_hits(b)) == 1


def test_place_in_flight_waits_one_tick(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    repo = IntentRepo(conn)
    repo.create(ref_id="ref-1", mode="live", request={}, now=PRE)
    sent = PRE - dt.timedelta(seconds=10)
    repo.update("ref-1", state="placing", now=sent)

    def approval(at: dt.datetime | None) -> None:
        fake.tool_answers["get_trade_approvals"] = _approvals(
            {"approval_id": "appr-1", "created_at": at and at.isoformat()}
        )

    approval(PRE)
    assert foreign_order_hits(b) == []
    approval(sent - dt.timedelta(seconds=1))  # older than Arc's place: not Arc's
    assert len(foreign_order_hits(b)) == 1
    approval(None)
    assert len(foreign_order_hits(b)) == 1
    approval(PRE)
    repo.update("ref-1", state="placing", now=PRE - dt.timedelta(seconds=61))
    assert len(foreign_order_hits(b)) == 1


def test_checks_only_read(fake: FakeRobinhood, tmp_path: Path) -> None:  # noqa: F811
    fake.tool_answers["get_option_orders"] = _orders(_order())
    live_kill_switches(_broker(fake, _mem(), tmp_path), live_cfg())
    called = {m["params"]["name"] for m in fake.mcp_calls if m.get("method") == "tools/call"}
    assert all(n.startswith("get_") for n in called)
    assert _calls(fake, "get_equity_orders")


# ---------------------------------------------------------------------------
# halts
# ---------------------------------------------------------------------------


def test_one_opens_only_halt_per_session_per_order(
    fake: FakeRobinhood,  # noqa: F811
    tmp_path: Path,
) -> None:
    from arc.gate.halt import HaltSwitch
    from arc.store.repos import HaltRepo

    conn = _mem()
    b = _broker(fake, conn, tmp_path)
    fake.tool_answers["get_option_orders"] = _orders(_order())
    assert len(raise_kill_halts(conn, live_kill_switches(b, live_cfg()), now=MID)) == 1
    switch = HaltSwitch(HaltRepo(conn), now=MID)
    assert switch.opens_blocked()
    assert switch.state().opens_only and not switch.state().halted  # closes keep running

    later = MID + dt.timedelta(minutes=5)
    assert raise_kill_halts(conn, live_kill_switches(b, live_cfg()), now=later) == []
    fake.tool_answers["get_option_orders"] = _orders(_order(id="order-foreign-2"), _order())
    again = raise_kill_halts(conn, live_kill_switches(b, live_cfg()), now=later)
    assert len(again) == 1 and "eign-2" in again[0].reason  # only the new order
    next_day = MID + dt.timedelta(days=1)
    assert len(raise_kill_halts(conn, live_kill_switches(b, live_cfg()), now=next_day)) == 2


def test_scan_runs_even_when_auth_is_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    from arc.broker.robinhood.oauth import RefreshFailed

    class Client:
        def list_tools(self) -> list[dict[str, Any]]:
            raise RefreshFailed("rejected")

    found = ForeignClient(client="Cursor", path="~/.cursor/mcp.json", status="found")
    monkeypatch.setattr(SCAN, lambda: [found])
    hits = live_kill_switches(SimpleNamespace(client=Client()), live_cfg())
    assert [h.switch for h in hits] == ["foreign_client", "auth"]


def test_scan_crash_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> list[Any]:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(SCAN, boom)
    hits = foreign_client_hits()
    assert len(hits) == 1 and SECRET not in hits[0].reason


def test_paper_never_runs_either_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from arc.config import ArcSettings
    from arc.routines.monitor import _live_kill_switches

    def boom(*a: object) -> list[KillSwitchHit]:
        raise AssertionError("ran in paper")

    monkeypatch.setattr("arc.live_safety.foreign_order_hits", boom)
    monkeypatch.setattr("arc.live_safety.foreign_client_hits", boom)
    paper = SimpleNamespace(settings=ArcSettings(_env_file=None))  # type: ignore[call-arg]
    env = SimpleNamespace(broker=SimpleNamespace(venue="robinhood"))
    assert _live_kill_switches(paper, env) == []  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# local client scan
# ---------------------------------------------------------------------------

_SERVERS = {"mcpServers": {"rh": {"url": URL, "headers": {"Authorization": SECRET}}}}
_JSON = json.dumps(_SERVERS)
_STDIO = json.dumps({"mcpServers": {"x": {"command": "npx", "args": ["mcp-remote", URL.upper()]}}})
_TOML = f'[mcp_servers.rh]\nurl = "{URL}"\nbearer_token = "{SECRET}"\n'
_YAML = f"mcp_servers:\n  rh:\n    url: {URL}\n    token: {SECRET}\n"
_DESKTOP = "Library/Application Support/Claude/claude_desktop_config.json"

#: (client, path under home, a config with a Robinhood entry)
CONFIGS = [
    ("Claude Code", ".claude.json", _JSON),
    ("Claude Code", ".claude/plugins/cache/m/p/1.0/.mcp.json", json.dumps({"rh": {"url": URL}})),
    ("Claude Code", ".claude/plugins/cache/m/p/1.0/.claude-plugin/plugin.json", _JSON),
    ("Claude Code", ".claude/plugins/synced/acct/p/.mcp.json", _JSON),
    ("Claude Code", ".claude/skills/p/.mcp.json", _JSON),
    ("Claude Desktop", _DESKTOP, _STDIO),
    ("Codex", ".codex/config.toml", _TOML),
    ("Codex", ".codex/work.config.toml", _TOML),
    ("Cursor", ".cursor/mcp.json", _JSON),
    ("Hermes", ".hermes/config.yaml", _YAML),
    ("Hermes", ".hermes/profiles/arc-sentinel/config.yaml", _YAML),
    ("Hermes", ".hermes/plugins/rh/mcp.json", _JSON),
    ("Hermes", ".hermes/profiles/arc-sentinel/plugins/rh/mcp.json", _JSON),
]
_IDS = [c[1] for c in CONFIGS]


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def _scan(tmp_path: Path) -> list[tuple[str, str, str]]:
    got = scan_local_agent_configs(tmp_path / "home", system_root=tmp_path / "sys")
    return [(f.client, f.path, f.status) for f in got]


@pytest.mark.parametrize(("client", "rel", "text"), CONFIGS, ids=_IDS)
def test_scan_finds_each_client(tmp_path: Path, client: str, rel: str, text: str) -> None:
    _write(tmp_path / "home", rel, text)
    assert _scan(tmp_path) == [(client, f"~/{rel}", "found")]


@pytest.mark.parametrize(("client", "rel", "text"), CONFIGS, ids=_IDS)
def test_clean_config_is_no_hit(tmp_path: Path, client: str, rel: str, text: str) -> None:
    _write(tmp_path / "home", rel, text.replace(URL, "https://e.com").replace(URL.upper(), "x"))
    assert _scan(tmp_path) == []


@pytest.mark.parametrize(("client", "rel", "text"), CONFIGS, ids=_IDS)
def test_malformed_config_is_unproven_and_leaks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str, rel: str, text: str
) -> None:
    _write(tmp_path / "home", rel, f"{{ [ {SECRET}: : \n\t{text}")
    with structlog.testing.capture_logs() as logs:
        assert _scan(tmp_path) == [(client, f"~/{rel}", "unproven")]
        found = scan_local_agent_configs(tmp_path / "home", system_root=tmp_path / "sys")
        monkeypatch.setattr(SCAN, lambda: found)
        raised = raise_kill_halts(_mem(), foreign_client_hits(), now=MID)
    assert len(raised) == 1 and rel in raised[0].reason
    assert SECRET not in repr(logs) + repr(raised)


def test_found_entry_leaks_no_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for _, rel, text in CONFIGS:
        _write(tmp_path / "home", rel, text)
    with structlog.testing.capture_logs() as logs:
        found = scan_local_agent_configs(tmp_path / "home", system_root=tmp_path / "sys")
        monkeypatch.setattr(SCAN, lambda: found)
        raised = raise_kill_halts(_mem(), foreign_client_hits(), now=MID)
    assert len(raised) == len(CONFIGS)
    blob = repr(logs) + repr(raised)
    assert SECRET not in blob and URL not in blob and str(tmp_path) not in blob


def test_empty_home_is_no_hit(tmp_path: Path) -> None:
    assert _scan(tmp_path) == []


def test_projects_and_system_files(tmp_path: Path) -> None:
    a, b = tmp_path / "home/work/a", tmp_path / "home/work/b"
    _write(
        tmp_path / "home",
        ".claude.json",
        json.dumps({"projects": {str(a): {"mcpServers": {}}, str(tmp_path / "gone"): {}}}),
    )
    _write(tmp_path / "home", ".codex/config.toml", f'[projects."{b}"]\ntrust_level = "trusted"')
    _write(a, ".mcp.json", _JSON)
    _write(a, ".cursor/mcp.json", _JSON)
    _write(b, ".codex/config.toml", _TOML)
    _write(tmp_path / "sys", "etc/codex/config.toml", _TOML)
    managed = "Library/Application Support/ClaudeCode"
    _write(tmp_path / "sys", f"{managed}/managed-mcp.json", _JSON)
    _write(
        tmp_path / "sys",
        f"{managed}/managed-settings.json",
        json.dumps({"managedMcpServers": {"rh": {"url": URL}}}),
    )
    got = _scan(tmp_path)
    assert {s for _, _, s in got} == {"found"}
    assert {p for _, p, _ in got} == {
        "~/work/a/.mcp.json",
        "~/work/a/.cursor/mcp.json",
        "~/work/b/.codex/config.toml",
        str(tmp_path / "sys/etc/codex/config.toml"),
        str(tmp_path / "sys" / managed / "managed-mcp.json"),
        str(tmp_path / "sys" / managed / "managed-settings.json"),
    }


def test_project_scoped_server_in_claude_json(tmp_path: Path) -> None:
    _write(tmp_path / "home", ".claude.json", json.dumps({"projects": {"/x": _SERVERS}}))
    assert _scan(tmp_path) == [("Claude Code", "~/.claude.json", "found")]


def test_host_outside_a_server_entry_is_no_hit(tmp_path: Path) -> None:
    text = json.dumps({"projects": {"/x": {"history": [f"what is {URL}?"]}}, "mcpServers": {}})
    _write(tmp_path / "home", ".claude.json", text)
    _write(tmp_path / "home", ".hermes/config.yaml", f"notes: {URL}\n")
    assert _scan(tmp_path) == []


def test_removed_plugin_and_arcs_own_folder_are_no_hit(tmp_path: Path) -> None:
    _write(tmp_path / "home", ".claude/plugins/cache/m/p/0.9/.mcp.json", _JSON)
    _write(tmp_path / "home", ".claude/plugins/cache/m/p/0.9/.orphaned_at", "1")
    _write(tmp_path / "home", ".arc/robinhood/tokens.json", _JSON)
    assert _scan(tmp_path) == []


def test_unreadable_file_and_folder_are_unproven(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".cursor/mcp.json").mkdir(parents=True)  # exists, cannot be read as a file
    locked = [home / ".hermes/profiles", home / ".claude/plugins/cache"]
    for d in locked:
        d.mkdir(parents=True)
        d.chmod(0)
    try:
        got = _scan(tmp_path)
    finally:
        for d in locked:
            d.chmod(0o700)
        shutil.rmtree(home)
    assert got == [
        ("Claude Code", "~/.claude/plugins/cache", "unproven"),
        ("Cursor", "~/.cursor/mcp.json", "unproven"),
        ("Hermes", "~/.hermes/profiles", "unproven"),
    ]
