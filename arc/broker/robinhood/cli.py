"""``arc robinhood login|status|tools`` (E29.1, D142).

* ``login``: the owner's one-time browser sign-in. Checks the server's OAuth
  metadata, registers a client for a loopback redirect, prints the authorize URL
  and opens the browser, then stores the token pair in ``~/.arc/robinhood/``.
* ``status``: token age/expiry and auth state (offline), then, when signed in,
  the pinned account (last 4, ``agentic_allowed``, type, option level), the
  trade-approval setting and the allow-listed schema hash vs the committed lock.
  Nothing is written anywhere except a token refresh. Exit 0 only when all is well.
* ``tools``: what the server offers vs the allow-list, the schema hash, and with
  ``--snapshot <path>`` the full ``tools/list`` written as JSON (E29.2 commits it as
  ``tests/fixtures/robinhood/tools_list.json``; ``--write-lock`` re-pins the hash).

No subcommand prints a token, a code or a full account number.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Any

from arc.broker.robinhood import MCP_URL
from arc.broker.robinhood.account import (
    DEFAULT_LIVE_ENV,
    AccountPinError,
    load_account_pin,
    pinned_account,
)
from arc.broker.robinhood.data_reads import DATA_LOCK_PATH, DATA_READS, check_data_schema
from arc.broker.robinhood.oauth import (
    DEFAULT_HOME,
    ROBINHOOD_ENDPOINTS,
    OAuthEndpoints,
    OAuthError,
    TokenProvider,
    TokenStore,
    discover,
    login,
)
from arc.broker.robinhood.schema_snapshot import LOCK_PATH, check_schema, schema_hash
from arc.broker.robinhood.tools import ALLOWED_TOOLS, check_models_against

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable

    import requests

__all__ = ["add_robinhood_parser", "run_robinhood"]


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def add_robinhood_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser("robinhood", help="Robinhood MCP client: login, status, tools (D142)")
    rsub = p.add_subparsers(dest="robinhood_command", required=True)

    def common(q: argparse.ArgumentParser) -> None:
        q.add_argument("--home", type=Path, default=DEFAULT_HOME, help="token store directory")

    lg = rsub.add_parser("login", help="One-time browser sign-in; stores the token pair")
    common(lg)
    lg.add_argument("--no-browser", action="store_true", help="print the URL only")
    lg.add_argument("--timeout", type=float, default=300.0, help="seconds to wait for sign-in")

    st = rsub.add_parser("status", help="Token, pinned account, approvals, schema hash")
    common(st)
    st.add_argument("--live-env", type=Path, default=DEFAULT_LIVE_ENV, help="account pin file")
    st.add_argument("--offline", action="store_true", help="token state only; no network")
    st.add_argument("--json", action="store_true")

    tl = rsub.add_parser("tools", help="Server tools vs the allow-list; optional snapshot")
    common(tl)
    tl.add_argument("--snapshot", type=Path, help="write the full tools/list JSON here")
    tl.add_argument(
        "--write-lock", action="store_true", help=f"re-pin the schema hash in {LOCK_PATH.name}"
    )
    tl.add_argument(
        "--write-data-lock",
        action="store_true",
        help=f"re-pin the read-only data tools in {DATA_LOCK_PATH.name} (D143)",
    )


def _now() -> dt.datetime:
    from arc.utils.calendar import now_et

    return now_et()


def _age(seconds: float) -> str:
    s = int(abs(seconds))
    h, rem = divmod(s, 3600)
    return f"{'-' if seconds < 0 else ''}{h}h{rem // 60:02d}m"


def _token_report(store: TokenStore, now: float) -> dict[str, Any]:
    state = store.state()
    tokens = store.load()
    rep: dict[str, Any] = {"auth": state.auth if tokens else "not_signed_in"}
    if state.reason:
        rep["reason"] = state.reason
    if tokens is not None:
        rep["token_age"] = _age(now - tokens.obtained_at)
        rep["expires_in"] = _age(tokens.expires_at - now)
        rep["expires_at"] = dt.datetime.fromtimestamp(tokens.expires_at, tz=dt.UTC).isoformat()
    if state.last_refresh_at:
        rep["last_refresh_age"] = _age(now - state.last_refresh_at)
    if state.last_refresh_error:
        rep["last_refresh_error"] = state.last_refresh_error
    return rep


def _approval_setting(payload: Any) -> bool | None:
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    setting = data.get("setting") if isinstance(data, dict) else None
    value = setting.get("human_must_approve_trades") if isinstance(setting, dict) else None
    return value if isinstance(value, bool) else None


def _client(
    args: argparse.Namespace,
    *,
    pin: Any,
    endpoints: OAuthEndpoints,
    url: str,
    http: requests.Session | None,
    now: Callable[[], dt.datetime],
) -> Any:
    from arc.broker.robinhood.mcp_client import McpClient

    provider = TokenProvider(TokenStore(args.home), endpoints=endpoints, http=http, now=now)
    return McpClient(provider, pin, url=url, http=http)


def _status(args: argparse.Namespace, **kw: Any) -> int:
    now = kw["now"]
    store = TokenStore(args.home)
    rep: dict[str, Any] = {"token": _token_report(store, now().timestamp())}
    ok = rep["token"]["auth"] == "ok"
    try:
        pin = load_account_pin(args.live_env)
    except AccountPinError as exc:
        pin, rep["pin"] = None, f"invalid: {exc}"
        ok = False
    else:
        rep["pin"] = pin.masked if pin else f"missing (ARC_ROBINHOOD_ACCOUNT in {args.live_env})"
        ok = ok and pin is not None
    if not args.offline and rep["token"]["auth"] == "ok":
        client = _client(args, pin=pin, **kw)
        try:
            tools = client.list_tools()
            check = check_schema(tools)
            rep["schema"] = {
                "match": check.ok,
                "actual": check.actual[:12],
                "expected": check.expected[:12],
                "missing": check.missing,
            }
            ok = ok and check.ok
            if pin is not None:
                acct = pinned_account(client.call("get_accounts"), pin)
                rep["account"] = acct.model_dump(exclude_none=True)
                try:
                    approvals = _approval_setting(client.call("get_trade_approval_setting"))
                except Exception as exc:  # noqa: BLE001 - shape unverified until E29.2
                    rep["approvals"] = f"unknown ({type(exc).__name__})"
                else:
                    rep["approvals"] = (
                        "unknown" if approvals is None else ("on" if approvals else "off")
                    )
        except (OAuthError, AccountPinError) as exc:
            rep["error"] = str(exc)
            ok = False
        except Exception as exc:  # noqa: BLE001 - report, don't trace back
            rep["error"] = f"{type(exc).__name__}: {exc}"
            ok = False
    rep["ok"] = ok
    if args.json:
        _out(json.dumps(rep, indent=2, sort_keys=True))
    else:
        for key, value in rep.items():
            if isinstance(value, dict):
                _out(f"{key}:")
                for k, v in value.items():
                    _out(f"  {k}: {v}")
            else:
                _out(f"{key}: {value}")
    return 0 if ok else 1


def _tools(args: argparse.Namespace, **kw: Any) -> int:
    client = _client(args, pin=None, **kw)
    tools = client.list_tools()
    offered = {t.get("name") for t in tools}
    _out(f"server offers {len(tools)} tools; allow-list {len(ALLOWED_TOOLS)}")
    for name in sorted(ALLOWED_TOOLS):
        _out(f"  {'ok     ' if name in offered else 'MISSING'} {name}")
    problems = check_models_against(tools)
    for line in problems:
        _out(f"  model drift: {line}")
    check = check_schema(tools)
    _out(f"schema sha256 {check.actual} ({'matches' if check.ok else 'DIFFERS FROM'} lock)")
    verdict = "matches" if check_data_schema(tools).ok else "DIFFERS FROM"
    _out(f"data tools ({', '.join(sorted(DATA_READS))}): schema {verdict} their own lock")
    if args.snapshot:
        doc = {
            "_source": f"arc robinhood tools --snapshot, {kw['now']().isoformat()}",
            "tools": sorted(tools, key=lambda t: str(t.get("name"))),
        }
        args.snapshot.parent.mkdir(parents=True, exist_ok=True)
        args.snapshot.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
        _out(f"snapshot written: {args.snapshot}")
    if args.write_data_lock:
        lock = {
            "sha256": schema_hash(tools, DATA_READS),
            "tools": sorted(n for n in DATA_READS if n in offered),
            "source": f"live tools/list {kw['now']().date().isoformat()}",
        }
        DATA_LOCK_PATH.write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n")
        _out(f"data lock written: {DATA_LOCK_PATH}")
    if args.write_lock:
        lock = {
            "sha256": schema_hash(tools),
            "tools": sorted(n for n in ALLOWED_TOOLS if n in offered),
            "source": f"live tools/list {kw['now']().date().isoformat()}",
        }
        LOCK_PATH.write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n")
        _out(f"lock written: {LOCK_PATH}")
        return 0
    return 0 if check.ok and not problems else 1


def _login(args: argparse.Namespace, **kw: Any) -> int:
    endpoints: OAuthEndpoints = kw["endpoints"]
    http = kw["http"]
    if endpoints == ROBINHOOD_ENDPOINTS:
        import requests

        discover(http or requests.Session(), MCP_URL)  # refuses changed/off-host endpoints

    def open_url(url: str) -> None:
        _out("Open this URL to sign in to Robinhood (it opens automatically):")
        _out(url)
        if not args.no_browser:
            webbrowser.open(url)

    tokens = login(
        TokenStore(args.home),
        open_url=kw.get("open_url") or open_url,
        now=kw["now"],
        endpoints=endpoints,
        http=http,
        timeout_s=args.timeout,
    )
    life = tokens.expires_at - tokens.obtained_at
    _out(f"signed in; tokens stored in {args.home} (access token lifetime {_age(life)})")
    _out("next: `arc robinhood status`")
    return 0


def run_robinhood(
    args: argparse.Namespace,
    *,
    endpoints: OAuthEndpoints = ROBINHOOD_ENDPOINTS,
    url: str = MCP_URL,
    http: requests.Session | None = None,
    now: Callable[[], dt.datetime] = _now,
    open_url: Callable[[str], object] | None = None,
) -> int:
    kw: dict[str, Any] = {"endpoints": endpoints, "url": url, "http": http, "now": now}
    try:
        if args.robinhood_command == "login":
            return _login(args, open_url=open_url, **kw)
        if args.robinhood_command == "status":
            return _status(args, **kw)
        return _tools(args, **kw)
    except (OAuthError, AccountPinError) as exc:
        _out(f"robinhood {args.robinhood_command}: {exc}")
        return 2
