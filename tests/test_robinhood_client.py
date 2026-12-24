"""E29.1 (D142): Robinhood MCP client, offline against tests/fake_robinhood_mcp.py.

No test talks to Robinhood: every URL points at the in-process fake on 127.0.0.1,
and every clock is injected.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock
from urllib.request import urlopen

import pytest
import requests
from structlog.testing import capture_logs

from arc.broker.robinhood import LIVE_ORDERS_NOT_BEFORE, MCP_URL
from arc.broker.robinhood import cli as rh_cli
from arc.broker.robinhood.account import (
    AccountPin,
    AccountPinError,
    load_account_pin,
    mask,
    pinned_account,
)
from arc.broker.robinhood.mcp_client import McpClient, McpTransportError, ToolCallError
from arc.broker.robinhood.oauth import (
    ROBINHOOD_ENDPOINTS,
    AuthExpired,
    IssuerMismatch,
    NotSignedIn,
    OAuthError,
    RefreshFailed,
    TokenProvider,
    TokenStore,
    discover,
    login,
    pkce_pair,
)
from arc.broker.robinhood.schema_snapshot import check_schema, load_lock, schema_hash
from arc.broker.robinhood.tools import (
    ALLOWED_TOOLS,
    GATED_WRITES,
    NEVER_ALLOWED,
    ToolArgumentsError,
    ToolNotAllowed,
    check_models_against,
    prepare_call,
)
from tests.fake_robinhood_mcp import AGENTIC, OTHER, FakeRobinhood, fixture_tools

REPO = Path(__file__).resolve().parents[1]
NOW = dt.datetime(2026, 12, 23, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=-5)))
PIN = AccountPin.of(AGENTIC)


def clock(start: dt.datetime = NOW) -> tuple[list[dt.datetime], object]:
    box = [start]
    return box, lambda: box[0]


@pytest.fixture
def fake() -> FakeRobinhood:
    with FakeRobinhood() as f:
        yield f


def _browser(fake: FakeRobinhood, **kw: object):
    """open_url stand-in: 'the user approves' and the browser hits the callback."""

    def open_url(url: str) -> None:
        cb = fake.browser(url, **kw)  # type: ignore[arg-type]

        def hit() -> None:
            with urlopen(cb, timeout=5) as r:  # noqa: S310 - 127.0.0.1 only
                r.read()

        threading.Thread(target=hit, daemon=True).start()

    return open_url


def _signed_in(fake: FakeRobinhood, home: Path, now=lambda: NOW) -> TokenStore:
    store = TokenStore(home)
    login(store, open_url=_browser(fake), now=now, endpoints=fake.endpoints, timeout_s=10)
    return store


def _client(fake: FakeRobinhood, store: TokenStore, now=lambda: NOW, **kw) -> McpClient:
    provider = TokenProvider(store, endpoints=fake.endpoints, now=now)
    return McpClient(provider, kw.pop("pin", PIN), url=fake.mcp_url, sleep=lambda s: None, **kw)


# ---------------------------------------------------------------------------
# Constants and rails
# ---------------------------------------------------------------------------


def test_live_orders_lock_date_is_first_2027_session() -> None:
    from arc.utils.calendar import is_session

    assert dt.date(2027, 1, 4) == LIVE_ORDERS_NOT_BEFORE
    assert is_session(LIVE_ORDERS_NOT_BEFORE)


def test_gated_writes_are_exactly_place_cancel_decline() -> None:
    """E29.4 owner update (D142): three gated writes, nothing else; exercise never."""
    assert {"place_option_order", "cancel_option_order", "decline_trade_approval"} == GATED_WRITES
    assert {"exercise_option", "cancel_option_exercise", "place_equity_order"} <= NEVER_ALLOWED
    assert "replace_option_order" in NEVER_ALLOWED
    assert not set(ALLOWED_TOOLS) & NEVER_ALLOWED
    assert {s.kind for s in ALLOWED_TOOLS.values()} == {"read", "simulate", "gated_write"}
    assert sorted(n for n, s in ALLOWED_TOOLS.items() if not s.retryable) == [
        "cancel_option_order",
        "decline_trade_approval",
        "place_option_order",
        "review_option_order",
    ]


def test_every_write_tool_in_the_fixture_is_refused() -> None:
    """Every fixture tool that is not a read, the review or a gated write is refused."""
    for t in fixture_tools():
        name = t["name"]
        if name in ALLOWED_TOOLS:
            assert name.startswith(("get_", "review_option_order")) or name in GATED_WRITES, name
        else:
            with pytest.raises(ToolNotAllowed):
                prepare_call(name, {}, PIN)


def test_only_robinhood_package_and_config_mention_live_env() -> None:
    allowed = {"arc/config.py", "arc/broker/registry.py"}
    hits = []
    for p in sorted((REPO / "arc").rglob("*.py")):
        rel = str(p.relative_to(REPO))
        if "live.env" in p.read_text() and rel not in allowed:
            hits.append(rel)
    assert hits and all(h.startswith("arc/broker/robinhood/") for h in hits), hits


def test_robinhood_client_is_not_registered_with_any_agent() -> None:
    """D142: the MCP is RPC for deterministic code, never an agent tool."""
    for cfg in [*(REPO / "hermes").rglob("*.yaml"), *(REPO / "hermes").rglob("*.json")]:
        text = cfg.read_text()
        assert "agent.robinhood.com" not in text, cfg


# ---------------------------------------------------------------------------
# OAuth: discovery, DCR + PKCE login, iss check
# ---------------------------------------------------------------------------


def test_pkce_pair_is_s256() -> None:
    import base64
    import hashlib

    v, c = pkce_pair()
    assert 43 <= len(v) <= 128
    want = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    assert c == want


def test_discover_against_fake(fake: FakeRobinhood) -> None:
    got = discover(requests.Session(), fake.mcp_url, expected=None)
    assert got == fake.endpoints
    with pytest.raises(IssuerMismatch, match="pinned"):
        discover(requests.Session(), fake.mcp_url)  # fake endpoints != Robinhood's


def test_login_happy_path(fake: FakeRobinhood, tmp_path: Path) -> None:
    home = tmp_path / "rh"
    store = TokenStore(home)
    tokens = login(
        store, open_url=_browser(fake), now=lambda: NOW, endpoints=fake.endpoints, timeout_s=10
    )
    assert fake.grants == ["authorization_code"]
    assert tokens.client_id in fake.clients
    redirect = fake.clients[tokens.client_id][0]
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/callback", redirect)
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    for f in ("tokens.json", "state.json"):
        assert stat.S_IMODE((home / f).stat().st_mode) == 0o600
    assert store.load() == tokens
    assert store.state().auth == "ok"
    assert tokens.expires_at - tokens.obtained_at == 3600
    assert tokens.access_token.get_secret_value() not in repr(tokens)
    assert tokens.refresh_token.get_secret_value() not in str(tokens)


def test_login_refuses_iss_mismatch(fake: FakeRobinhood, tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "rh")
    with pytest.raises(IssuerMismatch):
        login(
            store,
            open_url=_browser(fake, iss="https://evil.example/mcp"),
            now=lambda: NOW,
            endpoints=fake.endpoints,
            timeout_s=10,
        )
    assert store.load() is None and fake.grants == []


def test_login_refuses_missing_iss(fake: FakeRobinhood, tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "rh")
    with pytest.raises(IssuerMismatch):
        login(
            store,
            open_url=_browser(fake, iss=None),
            now=lambda: NOW,
            endpoints=fake.endpoints,
            timeout_s=10,
        )
    assert store.load() is None


def test_login_refuses_state_mismatch(fake: FakeRobinhood, tmp_path: Path) -> None:
    def open_url(url: str) -> None:
        cb = fake.browser(url).replace("state=", "state=x")
        threading.Thread(target=lambda: urlopen(cb, timeout=5).read(), daemon=True).start()  # noqa: S310

    with pytest.raises(OAuthError, match="state mismatch"):
        login(
            TokenStore(tmp_path / "rh"),
            open_url=open_url,
            now=lambda: NOW,
            endpoints=fake.endpoints,
            timeout_s=10,
        )


def test_login_times_out_without_callback(fake: FakeRobinhood, tmp_path: Path) -> None:
    with pytest.raises(OAuthError, match="timed out"):
        login(
            TokenStore(tmp_path / "rh"),
            open_url=lambda url: None,
            now=lambda: NOW,
            endpoints=fake.endpoints,
            timeout_s=0.2,
        )


# ---------------------------------------------------------------------------
# Refresh: rotation, single flight, expiry
# ---------------------------------------------------------------------------


def test_fresh_token_is_reused_without_a_grant(fake: FakeRobinhood, tmp_path: Path) -> None:
    store = _signed_in(fake, tmp_path / "rh")
    p = TokenProvider(store, endpoints=fake.endpoints, now=lambda: NOW)
    assert p.access_token() == store.load().access_token.get_secret_value()
    assert fake.grants == ["authorization_code"]


def test_refresh_rotates_and_old_refresh_token_is_dead(fake: FakeRobinhood, tmp_path: Path) -> None:
    store = _signed_in(fake, tmp_path / "rh")
    old = store.load()
    box, now = clock(NOW + dt.timedelta(hours=1))
    p = TokenProvider(store, endpoints=fake.endpoints, now=now)
    token = p.access_token()
    new = store.load()
    assert fake.grants == ["authorization_code", "refresh_token"]
    assert token == new.access_token.get_secret_value() != old.access_token.get_secret_value()
    assert new.refresh_token != old.refresh_token
    assert old.refresh_token.get_secret_value() not in fake.refresh_tokens
    assert store.state().last_refresh_at == box[0].timestamp()


def test_rejected_refresh_marks_expired_and_stops(fake: FakeRobinhood, tmp_path: Path) -> None:
    store = _signed_in(fake, tmp_path / "rh")
    fake.refresh_tokens.clear()  # server forgot the pair (revoked / consumed elsewhere)
    p = TokenProvider(store, endpoints=fake.endpoints, now=lambda: NOW + dt.timedelta(hours=2))
    with pytest.raises(AuthExpired, match="invalid_grant"):
        p.access_token()
    assert store.state().auth == "expired"
    assert fake.rejected_grants == 1
    with pytest.raises(AuthExpired):  # no second grant attempt: refused from the state file
        p.access_token()
    assert fake.rejected_grants == 1
    _signed_in(fake, tmp_path / "rh")  # a new login clears it
    assert store.state().auth == "ok"


def test_network_failure_keeps_pair_and_does_not_expire(
    fake: FakeRobinhood, tmp_path: Path
) -> None:
    store = _signed_in(fake, tmp_path / "rh")
    before = store.load()
    http = MagicMock()
    http.post.side_effect = requests.ConnectionError("boom")
    p = TokenProvider(
        store, endpoints=fake.endpoints, http=http, now=lambda: NOW + dt.timedelta(hours=2)
    )
    with pytest.raises(RefreshFailed):
        p.access_token()
    assert store.load() == before
    st = store.state()
    assert st.auth == "ok" and st.last_refresh_error == "ConnectionError"


def test_5xx_refresh_is_refresh_failed(fake: FakeRobinhood, tmp_path: Path) -> None:
    store = _signed_in(fake, tmp_path / "rh")
    http = MagicMock()
    http.post.return_value = MagicMock(status_code=503)
    p = TokenProvider(
        store, endpoints=fake.endpoints, http=http, now=lambda: NOW + dt.timedelta(hours=2)
    )
    with pytest.raises(RefreshFailed, match="503"):
        p.access_token()
    assert store.state().auth == "ok"


def test_not_signed_in(tmp_path: Path) -> None:
    p = TokenProvider(TokenStore(tmp_path / "none"), now=lambda: NOW)
    with pytest.raises(NotSignedIn):
        p.access_token()


_CHILD = textwrap.dedent(
    """
    import datetime as dt, json, sys, time
    from pathlib import Path
    from arc.broker.robinhood.oauth import OAuthEndpoints, TokenProvider, TokenStore
    home, endpoints, go, now = sys.argv[1], sys.argv[2], Path(sys.argv[3]), float(sys.argv[4])
    p = TokenProvider(
        TokenStore(Path(home)),
        endpoints=OAuthEndpoints.model_validate_json(endpoints),
        now=lambda: dt.datetime.fromtimestamp(now, tz=dt.timezone.utc),
    )
    while not go.exists():
        time.sleep(0.005)
    token = p.access_token()
    print(json.dumps({"token_len": len(token), "token_tail": token[-6:]}))
    """
)


def test_refresh_is_single_flight_across_two_processes(fake: FakeRobinhood, tmp_path: Path) -> None:
    """Two processes find the token stale at once: exactly one refresh grant happens."""
    home = tmp_path / "rh"
    _signed_in(fake, home)
    fake.token_delay_s = 0.5  # hold the lock long enough for the other process to queue
    go = tmp_path / "go"
    later = (NOW + dt.timedelta(hours=2)).timestamp()
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    args = [sys.executable, "-c", _CHILD, str(home), fake.endpoints.model_dump_json(), str(go)]
    procs = [
        subprocess.Popen(  # noqa: S603
            [*args, str(later)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
        )
        for _ in range(2)
    ]
    time.sleep(1.5)  # let both import and spin on the go file
    go.write_text("")
    outs = [p.communicate(timeout=60) for p in procs]
    for p, (_out, err) in zip(procs, outs, strict=True):
        assert p.returncode == 0, err
    tails = {json.loads(out.strip().splitlines()[-1])["token_tail"] for out, _ in outs}
    grants_logged = sum(out.count("robinhood.oauth.refreshed") for out, _ in outs)
    skipped_logged = sum(out.count("refresh_skipped") for out, _ in outs)
    assert (grants_logged, skipped_logged) == (1, 1)
    assert fake.grants == ["authorization_code", "refresh_token"]
    assert fake.rejected_grants == 0
    assert len(tails) == 1  # both use the same rotated token
    assert TokenStore(home).load().access_token.get_secret_value().endswith(tails.pop())


# ---------------------------------------------------------------------------
# Allow-list, account pin, arguments (all before the network)
# ---------------------------------------------------------------------------


class _NoNetwork:
    """Token provider + session that fail the test on any use."""

    def access_token(self, **kw: object) -> str:
        raise AssertionError("token fetched")

    def post(self, *a: object, **kw: object) -> None:
        raise AssertionError("network used")


def _offline_client(pin: AccountPin | None = PIN) -> McpClient:
    nn = _NoNetwork()
    return McpClient(nn, pin, http=nn)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "tool", ["place_option_order", "exercise_option", "place_equity_order", "delete_alert", "x"]
)
def test_refused_tools_never_reach_the_network(tool: str) -> None:
    with pytest.raises(ToolNotAllowed, match=tool):
        _offline_client().call(tool, {"account_number": AGENTIC})


def test_account_pin_is_injected() -> None:
    args = prepare_call("get_portfolio", {}, PIN)
    assert args == {"account_number": AGENTIC}
    assert prepare_call("get_portfolio", {"account_number": AGENTIC}, PIN) == args


def test_other_account_is_refused_before_network() -> None:
    with pytest.raises(AccountPinError, match=mask(AGENTIC)) as exc:
        _offline_client().call("get_option_positions", {"account_number": OTHER})
    assert OTHER not in str(exc.value) and AGENTIC not in str(exc.value)


def test_account_tool_without_pin_is_refused() -> None:
    with pytest.raises(AccountPinError, match="pin"):
        _offline_client(pin=None).call("get_portfolio")


def test_account_number_on_a_tool_without_one_is_refused() -> None:
    with pytest.raises(ToolArgumentsError):
        prepare_call("get_option_quotes", {"instrument_ids": ["u"], "account_number": AGENTIC}, PIN)


def test_unknown_argument_is_refused() -> None:
    with pytest.raises(ToolArgumentsError, match="bogus"):
        prepare_call("get_option_quotes", {"instrument_ids": ["u"], "bogus": 1}, PIN)


def test_review_option_order_is_limit_only_and_pinned() -> None:
    legs = [
        {"option_id": "a", "side": "buy", "position_effect": "open"},
        {"option_id": "b", "side": "sell", "position_effect": "open"},
    ]
    args = prepare_call(
        "review_option_order",
        {"legs": legs, "direction": "debit", "quantity": "1", "price": "1.05"},
        PIN,
    )
    assert args["account_number"] == AGENTIC and args["type"] == "limit"
    with pytest.raises(ToolArgumentsError, match="type"):
        prepare_call("review_option_order", {"legs": legs, "quantity": "1", "type": "market"}, PIN)
    with pytest.raises(ToolArgumentsError, match="legs"):
        prepare_call("review_option_order", {"legs": legs * 3, "quantity": "1"}, PIN)


def test_models_fit_the_fixture_schemas() -> None:
    assert check_models_against(fixture_tools()) == []
    broken = [t for t in fixture_tools() if t["name"] != "get_option_quotes"]
    assert check_models_against(broken) == ["get_option_quotes: not offered by the server"]


# ---------------------------------------------------------------------------
# Account pin file
# ---------------------------------------------------------------------------


def test_load_account_pin(tmp_path: Path) -> None:
    f = tmp_path / "live.env"
    assert load_account_pin(f) is None
    f.write_text(f"# comment\nOTHER=1\nexport ARC_ROBINHOOD_ACCOUNT='{AGENTIC}'\n")
    pin = load_account_pin(f)
    assert pin is not None and pin.matches(AGENTIC) and pin.last4 == AGENTIC[-4:]
    assert AGENTIC not in repr(pin) and AGENTIC not in str(pin)
    f.write_text("ARC_ROBINHOOD_ACCOUNT=bad number!\n")
    with pytest.raises(AccountPinError):
        load_account_pin(f)


def test_pinned_account_keeps_only_the_pinned_row() -> None:
    fake_self = FakeRobinhood.__new__(FakeRobinhood)  # answers only; no server started
    fake_self.tool_answers = {}
    payload = fake_self.answer("get_accounts", {})["structuredContent"]
    acct = pinned_account(payload, PIN)
    assert acct.agentic_allowed and acct.option_level == "option_level_3"
    assert OTHER[-4:] not in acct.model_dump_json() and AGENTIC not in acct.model_dump_json()
    with pytest.raises(AccountPinError, match="not agentic_allowed"):
        pinned_account(payload, AccountPin.of(OTHER))
    with pytest.raises(AccountPinError, match="not in get_accounts"):
        pinned_account(payload, AccountPin.of("ZZZZ9999"))


# ---------------------------------------------------------------------------
# MCP transport against the fake
# ---------------------------------------------------------------------------


def test_initialize_list_and_call(fake: FakeRobinhood, tmp_path: Path) -> None:
    client = _client(fake, _signed_in(fake, tmp_path / "rh"))
    tools = client.list_tools()
    assert len(tools) == len(fixture_tools())
    assert client.session_id
    out = client.call("get_portfolio")
    assert out == {"data": {"echo": {"account_number": AGENTIC}}}
    methods = [m.get("method") for m in fake.mcp_calls]
    assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/call"]


def test_sse_answers_are_parsed(fake: FakeRobinhood, tmp_path: Path) -> None:
    fake.sse = True
    client = _client(fake, _signed_in(fake, tmp_path / "rh"))
    assert client.call("get_option_quotes", {"instrument_ids": ["u1"]}) == {
        "data": {"echo": {"instrument_ids": ["u1"]}}
    }


def _sse_response(body: dict, content_type: str) -> requests.Response:
    resp = requests.Response()
    resp.status_code = 200
    resp.headers["Content-Type"] = content_type
    raw = f"event: message\ndata: {json.dumps(body, ensure_ascii=False)}\n\n"
    resp._content = raw.encode("utf-8")
    resp.encoding = requests.utils.get_encoding_from_headers(resp.headers)
    return resp


def test_sse_without_charset_is_decoded_as_utf8() -> None:
    """E29.2: the live server sends text/event-stream with no charset (requests would
    fall back to ISO-8859-1 and turn the guide's em dashes into mojibake)."""
    from arc.broker.robinhood.mcp_client import _parse_body

    body = {"jsonrpc": "2.0", "id": 7, "result": {"guide": "as of <updated_at> — 2×, ••••4136"}}
    resp = _sse_response(body, "text/event-stream")
    assert resp.encoding == "ISO-8859-1"  # what requests guesses for text/* without charset
    assert _parse_body(resp, 7)["result"]["guide"] == "as of <updated_at> — 2×, ••••4136"
    explicit = _sse_response(body, "text/event-stream; charset=utf-8")
    assert _parse_body(explicit, 7)["result"]["guide"].endswith("••••4136")


def test_401_refreshes_once_and_resends(fake: FakeRobinhood, tmp_path: Path) -> None:
    store = _signed_in(fake, tmp_path / "rh")
    client = _client(fake, store)
    client.initialize()
    fake.expire_access_tokens()  # server-side revocation of a token that looks fresh
    assert client.call("get_accounts")["data"]["accounts"]
    assert fake.grants == ["authorization_code", "refresh_token"]


def test_expired_session_reinitializes(fake: FakeRobinhood, tmp_path: Path) -> None:
    client = _client(fake, _signed_in(fake, tmp_path / "rh"))
    client.initialize()
    fake.sessions.clear()
    client.call("get_accounts")
    assert [m.get("method") for m in fake.mcp_calls].count("initialize") == 2


def test_reads_retry_transient_5xx(fake: FakeRobinhood, tmp_path: Path) -> None:
    client = _client(fake, _signed_in(fake, tmp_path / "rh"))
    client.initialize()
    fake.mcp_status_script = [503, 502]
    assert client.call("get_accounts")
    assert sum(m.get("method") == "tools/call" for m in fake.mcp_calls) == 3


def test_review_is_never_retried(fake: FakeRobinhood, tmp_path: Path) -> None:
    client = _client(fake, _signed_in(fake, tmp_path / "rh"))
    client.initialize()
    fake.mcp_status_script = [503]
    legs = [{"option_id": "a", "side": "buy", "position_effect": "open"}]
    with pytest.raises(McpTransportError, match="503"):
        client.call("review_option_order", {"legs": legs, "quantity": "1", "price": "0.05"})
    assert sum(m.get("method") == "tools/call" for m in fake.mcp_calls) == 1


def test_tool_error_masks_account_number(fake: FakeRobinhood, tmp_path: Path) -> None:
    fake.tool_answers["get_portfolio"] = {
        "isError": True,
        "content": [{"type": "text", "text": f"account {AGENTIC} is restricted"}],
    }
    client = _client(fake, _signed_in(fake, tmp_path / "rh"))
    with pytest.raises(ToolCallError) as exc:
        client.call("get_portfolio")
    assert AGENTIC not in str(exc.value) and mask(AGENTIC) in str(exc.value)


# ---------------------------------------------------------------------------
# Schema hash
# ---------------------------------------------------------------------------


def test_committed_lock_matches_fixture() -> None:
    lock = load_lock()
    check = check_schema(fixture_tools(), lock)
    assert check.ok, check
    assert lock.tools == sorted(ALLOWED_TOOLS)


def test_schema_hash_ignores_descriptions_and_other_tools() -> None:
    tools = fixture_tools()
    base = schema_hash(tools)
    reworded = [{**t, "description": "changed"} for t in tools]
    extra = [*tools, {"name": "brand_new_write_tool", "inputSchema": {"type": "object"}}]
    assert schema_hash(reworded) == base == schema_hash(extra)
    nested = json.loads(json.dumps(tools))
    for t in nested:
        for prop in (t.get("inputSchema") or {}).get("properties", {}).values():
            if isinstance(prop, dict):
                prop["description"] = "reworded property text"
    assert schema_hash(nested) == base
    # A property literally *named* "description" is part of the schema and counts.
    named = json.loads(json.dumps(tools))
    for t in named:
        if t["name"] == "get_portfolio":
            t["inputSchema"].setdefault("properties", {})["description"] = {"type": "string"}
    assert schema_hash(named) != base


def test_schema_drift_detected() -> None:
    tools = json.loads(json.dumps(fixture_tools()))
    for t in tools:
        if t["name"] == "get_portfolio":
            t["inputSchema"]["properties"]["account_id"] = {"type": "string"}
    check = check_schema(tools)
    assert not check.ok and check.changed and check.missing == []
    gone = [t for t in fixture_tools() if t["name"] != "review_option_order"]
    check = check_schema(gone)
    assert not check.ok and check.missing == ["review_option_order"]


# ---------------------------------------------------------------------------
# No token in logs or CLI output
# ---------------------------------------------------------------------------


def _secrets(store: TokenStore) -> list[str]:
    t = store.load()
    return [t.access_token.get_secret_value(), t.refresh_token.get_secret_value()]


def test_no_token_or_account_in_any_log_line(fake: FakeRobinhood, tmp_path: Path) -> None:
    seen: list[str] = []
    with capture_logs() as logs:
        store = _signed_in(fake, tmp_path / "rh")
        seen += _secrets(store)
        client = _client(fake, store, now=lambda: NOW + dt.timedelta(hours=2))
        client.call("get_accounts")  # triggers a refresh first
        seen += _secrets(store)
        fake.expire_access_tokens()
        client.call("get_portfolio")  # 401 -> refresh
        seen += _secrets(store)
        fake.refresh_tokens.clear()
        fake.expire_access_tokens()
        with pytest.raises(AuthExpired):
            client.call("get_portfolio")
    events = {e["event"] for e in logs}
    assert {"robinhood.oauth.signed_in", "robinhood.oauth.refreshed"} <= events
    assert "robinhood.oauth.auth_expired" in events
    blob = json.dumps(logs, default=str)
    for s in [*seen, AGENTIC]:
        assert s not in blob
    assert client.session_id not in blob


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _args(cmd: str, home: Path, **kw: object) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    rh_cli.add_robinhood_parser(parser.add_subparsers(dest="command"))
    argv = ["robinhood", cmd, "--home", str(home)]
    for k, v in kw.items():
        flag = "--" + k.replace("_", "-")
        argv += [flag] if v is True else [flag, str(v)]
    return parser.parse_args(argv)


def test_cli_parser_is_wired() -> None:
    from arc.cli import _make_parser

    ns = _make_parser().parse_args(["robinhood", "status", "--offline"])
    assert ns.command == "robinhood" and ns.robinhood_command == "status"


@pytest.fixture
def logs() -> list[dict]:
    """Structured logs captured (off stdout, where the CLI's JSON goes)."""
    with capture_logs() as captured:
        yield captured


def test_cli_login_status_tools(
    fake: FakeRobinhood, tmp_path: Path, capsys: pytest.CaptureFixture[str], logs: list[dict]
) -> None:
    home = tmp_path / "rh"
    live_env = tmp_path / "live.env"
    live_env.write_text(f"ARC_ROBINHOOD_ACCOUNT={AGENTIC}\n")
    kw = {"endpoints": fake.endpoints, "url": fake.mcp_url, "now": lambda: NOW}
    login_args = _args("login", home, no_browser=True)
    assert rh_cli.run_robinhood(login_args, open_url=_browser(fake), **kw) == 0
    out = capsys.readouterr().out
    assert "signed in" in out
    secrets_ = _secrets(TokenStore(home))

    rc = rh_cli.run_robinhood(_args("status", home, live_env=live_env, json=True), **kw)
    out = capsys.readouterr().out
    rep = json.loads(out)
    assert rc == 0, rep
    assert rep["token"]["auth"] == "ok" and rep["pin"] == mask(AGENTIC)
    assert rep["account"]["masked"] == mask(AGENTIC)
    assert rep["account"]["option_level"] == "option_level_3"
    assert rep["approvals"] == "on" and rep["schema"]["match"] is True

    snap = tmp_path / "snap.json"
    assert rh_cli.run_robinhood(_args("tools", home, snapshot=snap), **kw) == 0
    out += capsys.readouterr().out
    assert len(json.loads(snap.read_text())["tools"]) == len(fixture_tools())
    blob = out + json.dumps(logs, default=str)
    for s in [*secrets_, AGENTIC, OTHER]:
        assert s not in blob


def test_cli_status_offline_without_login(tmp_path: Path, capsys) -> None:
    rc = rh_cli.run_robinhood(
        _args("status", tmp_path / "none", live_env=tmp_path / "nope", offline=True)
    )
    out = capsys.readouterr().out
    assert rc == 1 and "not_signed_in" in out and "missing" in out


def test_cli_status_schema_drift_fails(
    fake: FakeRobinhood, tmp_path: Path, capsys: pytest.CaptureFixture[str], logs: list[dict]
) -> None:
    home = tmp_path / "rh"
    _signed_in(fake, home)
    live_env = tmp_path / "live.env"
    live_env.write_text(f"ARC_ROBINHOOD_ACCOUNT={AGENTIC}\n")
    fake.tools = [t for t in fake.tools if t["name"] != "get_option_quotes"]
    kw = {"endpoints": fake.endpoints, "url": fake.mcp_url, "now": lambda: NOW}
    rc = rh_cli.run_robinhood(_args("status", home, live_env=live_env, json=True), **kw)
    rep = json.loads(capsys.readouterr().out)
    assert rc == 1 and rep["schema"]["match"] is False
    assert rep["schema"]["missing"] == ["get_option_quotes"]


def test_mcp_url_constant() -> None:
    assert MCP_URL == ROBINHOOD_ENDPOINTS.issuer == ROBINHOOD_ENDPOINTS.resource
