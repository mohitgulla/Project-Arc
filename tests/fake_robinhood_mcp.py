"""An in-process fake of Robinhood's OAuth server + MCP endpoint (E29.1 tests).

Runs a real HTTP server on ``127.0.0.1:<random>`` so the client's ``requests``
code paths are exercised end to end. Tool schemas come from the committed
``tests/fixtures/robinhood/tools_list.json``. It places nothing: it has no order
book, and ``tools/call`` only answers the read tools Arc may call.

Behaviour that matters to the tests:

* dynamic registration issues ``client_id``s and remembers each redirect URI;
* ``/authorize`` is never fetched (the test's ``open_url`` plays the browser);
  :meth:`FakeRobinhood.browser` returns the callback URL a consenting user's
  browser would be sent to, optionally with a wrong ``iss``;
* the token endpoint checks PKCE S256 and makes refresh tokens **single-use**:
  each grant rotates the pair, and a reused refresh token answers
  ``400 invalid_grant``;
* ``/mcp`` requires a live access token (401 + ``WWW-Authenticate`` otherwise),
  hands out an ``Mcp-Session-Id`` on ``initialize`` and requires it afterwards.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlparse

from arc.broker.robinhood.oauth import OAuthEndpoints

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURE = Path(__file__).parent / "fixtures" / "robinhood" / "tools_list.json"
AGENTIC = "5RH00012345678"  # fake numbers: not real accounts
OTHER = "5RH00099990000"


def fixture_tools() -> list[dict[str, Any]]:
    return json.loads(FIXTURE.read_text())["tools"]


class FakeRobinhood:
    def __init__(self, *, token_lifetime: int = 3600, tools: list[dict] | None = None) -> None:
        self.token_lifetime = token_lifetime
        self.tools = tools if tools is not None else fixture_tools()
        self.lock = threading.Lock()
        self.clients: dict[str, list[str]] = {}
        self.codes: dict[str, dict[str, str]] = {}
        self.refresh_tokens: dict[str, str] = {}  # live refresh token -> client_id
        self.access_tokens: set[str] = set()
        self.sessions: set[str] = set()
        self.grants: list[str] = []  # grant_type per successful grant
        self.rejected_grants = 0
        self.mcp_calls: list[dict[str, Any]] = []  # JSON-RPC payloads received
        self.mcp_status_script: list[int] = []  # statuses to answer before normal handling
        self.tool_answers: dict[str, Any] = {}
        self.drop_reply_for: set[str] = set()  # tools whose reply is dropped after processing
        #: tool -> (content type, body from the JSON-RPC id): processed, garbled answer (E29.4a)
        self.raw_reply_for: dict[str, tuple[str, Callable[[int], str]]] = {}
        self.token_delay_s = 0.0
        self.require_session = True
        self.sse = False
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # -- lifecycle ----------------------------------------------------------

    def __enter__(self) -> FakeRobinhood:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def mcp_url(self) -> str:
        return f"{self.base}/mcp/trading"

    @property
    def endpoints(self) -> OAuthEndpoints:
        return OAuthEndpoints(
            issuer=self.mcp_url,
            resource=self.mcp_url,
            authorization_endpoint=f"{self.base}/oauth",
            token_endpoint=f"{self.base}/oauth2/token/",
            registration_endpoint=f"{self.base}/oauth/trading/register",
        )

    # -- the "browser" ------------------------------------------------------

    def browser(self, authorize_url: str, *, iss: str | None = "default") -> str:
        """The callback URL the browser lands on after the user approves."""
        q = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        assert q["code_challenge_method"] == "S256"
        assert q["client_id"] in self.clients
        assert q["redirect_uri"] in self.clients[q["client_id"]]
        code = secrets.token_urlsafe(16)
        with self.lock:
            self.codes[code] = {
                "client_id": q["client_id"],
                "redirect_uri": q["redirect_uri"],
                "challenge": q["code_challenge"],
            }
        params = {"code": code, "state": q["state"]}
        if iss == "default":
            params["iss"] = self.mcp_url
        elif iss is not None:
            params["iss"] = iss
        return f"{q['redirect_uri']}?{urlencode(params)}"

    # -- token helpers --------------------------------------------------------

    def _issue(self, client_id: str, grant: str) -> dict[str, Any]:
        access, refresh = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        self.access_tokens.add(access)
        self.refresh_tokens[refresh] = client_id
        self.grants.append(grant)
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": "Bearer",
            "expires_in": self.token_lifetime,
            "scope": "internal",
        }

    def expire_access_tokens(self) -> None:
        with self.lock:
            self.access_tokens.clear()

    # -- MCP tool answers ---------------------------------------------------

    def answer(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name in self.tool_answers:
            value = self.tool_answers[name]
            return value(args) if callable(value) else value
        if name == "get_accounts":
            data = {
                "accounts": [
                    {
                        "account_number": OTHER,
                        "agentic_allowed": False,
                        "type": "margin",
                        "brokerage_account_type": "individual",
                        "option_level": "option_level_2",
                    },
                    {
                        "account_number": AGENTIC,
                        "agentic_allowed": True,
                        "type": "margin",
                        "brokerage_account_type": "individual",
                        "option_level": "option_level_3",
                    },
                ]
            }
        elif name == "get_trade_approval_setting":
            data = {"setting": {"account_number": AGENTIC, "human_must_approve_trades": True}}
        else:
            data = {"echo": args}
        return {
            "content": [{"type": "text", "text": json.dumps({"data": data})}],
            "structuredContent": {"data": data},
        }

    # -- HTTP ---------------------------------------------------------------

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _json(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path == "/.well-known/oauth-protected-resource/mcp/trading":
                    self._json(
                        200,
                        {
                            "resource": fake.mcp_url,
                            "authorization_servers": [fake.mcp_url],
                            "scopes_supported": ["internal"],
                            "bearer_methods_supported": ["header"],
                        },
                    )
                elif path == "/.well-known/oauth-authorization-server/mcp/trading":
                    e = fake.endpoints
                    self._json(
                        200,
                        {
                            "issuer": e.issuer,
                            "authorization_endpoint": e.authorization_endpoint,
                            "token_endpoint": e.token_endpoint,
                            "registration_endpoint": e.registration_endpoint,
                            "code_challenge_methods_supported": ["S256"],
                            "grant_types_supported": ["authorization_code", "refresh_token"],
                            "token_endpoint_auth_methods_supported": ["none"],
                            "authorization_response_iss_parameter_supported": True,
                        },
                    )
                else:
                    self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                if path == "/oauth/trading/register":
                    body = json.loads(self._body())
                    assert body["token_endpoint_auth_method"] == "none"
                    cid = "client-" + secrets.token_hex(4)
                    with fake.lock:
                        fake.clients[cid] = list(body["redirect_uris"])
                    self._json(201, {"client_id": cid, **body})
                elif path == "/oauth2/token/":
                    self._token({k: v[0] for k, v in parse_qs(self._body().decode()).items()})
                elif path == "/mcp/trading":
                    self._mcp()
                else:
                    self._json(404, {"error": "not_found"})

            def _token(self, form: dict[str, str]) -> None:
                if fake.token_delay_s:
                    time.sleep(fake.token_delay_s)
                with fake.lock:
                    if form.get("grant_type") == "authorization_code":
                        rec = fake.codes.pop(form.get("code", ""), None)
                        verifier = form.get("code_verifier", "")
                        digest = hashlib.sha256(verifier.encode()).digest()
                        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                        if (
                            rec is None
                            or rec["client_id"] != form.get("client_id")
                            or rec["redirect_uri"] != form.get("redirect_uri")
                            or rec["challenge"] != challenge
                        ):
                            fake.rejected_grants += 1
                            self._json(400, {"error": "invalid_grant"})
                            return
                        self._json(200, fake._issue(rec["client_id"], "authorization_code"))
                        return
                    if form.get("grant_type") == "refresh_token":
                        cid = fake.refresh_tokens.pop(form.get("refresh_token", ""), None)
                        if cid is None or cid != form.get("client_id"):
                            fake.rejected_grants += 1
                            self._json(400, {"error": "invalid_grant"})
                            return
                        self._json(200, fake._issue(cid, "refresh_token"))
                        return
                self._json(400, {"error": "unsupported_grant_type"})

            def _mcp(self) -> None:
                raw = self._body()
                auth = self.headers.get("Authorization", "")
                token = auth.removeprefix("Bearer ")
                with fake.lock:
                    known = token in fake.access_tokens
                    scripted = fake.mcp_status_script.pop(0) if fake.mcp_status_script else None
                if not known:
                    meta = f"{fake.base}/.well-known/oauth-protected-resource/mcp/trading"
                    self._json(
                        401,
                        {"error": "invalid_token"},
                        {"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'},
                    )
                    return
                msg = json.loads(raw)
                with fake.lock:
                    fake.mcp_calls.append(msg)
                if scripted is not None:
                    self._json(scripted, {"error": f"scripted {scripted}"})
                    return
                method = msg.get("method")
                sid = self.headers.get("Mcp-Session-Id")
                if method == "initialize":
                    new = secrets.token_hex(8)
                    with fake.lock:
                        fake.sessions.add(new)
                    result = {
                        "protocolVersion": msg["params"]["protocolVersion"],
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake-robinhood", "version": "0"},
                    }
                    self._reply(msg, result, {"Mcp-Session-Id": new})
                    return
                if fake.require_session and sid not in fake.sessions:
                    self._json(404, {"error": "unknown session"})
                    return
                if "id" not in msg:  # notification
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "tools/list":
                    self._reply(msg, {"tools": fake.tools})
                elif method == "tools/call":
                    p = msg["params"]
                    answer = fake.answer(p["name"], p.get("arguments") or {})
                    if p["name"] in fake.drop_reply_for:  # processed, answer lost (E29.4)
                        self.close_connection = True
                        return
                    if p["name"] in fake.raw_reply_for:
                        ctype, body = fake.raw_reply_for[p["name"]]
                        self._raw(ctype, body(msg["id"]).encode())
                        return
                    self._reply(msg, answer)
                else:
                    self._json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {"code": -32601, "message": "no method"},
                        },
                    )

            def _raw(self, ctype: str, raw: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _reply(self, msg: dict, result: Any, headers: dict[str, str] | None = None) -> None:
                body = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
                if not fake.sse:
                    self._json(200, body, headers)
                    return
                raw = f"event: message\ndata: {json.dumps(body)}\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

        return H
