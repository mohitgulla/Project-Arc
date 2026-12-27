"""JSON-RPC over MCP streamable HTTP for the Robinhood MCP (E29.1, D142).

One :class:`McpClient` per process holds the MCP session (``Mcp-Session-Id``) and
calls tools through :func:`arc.broker.robinhood.tools.prepare_call`, so the
allow-list and the account pin are enforced before a token is fetched or a byte
is sent.

Transport rules:

* every request carries ``Authorization: Bearer <token>`` from the
  :class:`~arc.broker.robinhood.oauth.TokenProvider`; a 401 refreshes once (the
  server did not process the request) and resends;
* a 404 on a request that carried a session id means the session expired: the
  client re-initializes once and resends (the server did not process it either);
* answers may be ``application/json`` or a ``text/event-stream`` (SSE); both are
  parsed and matched on the JSON-RPC ``id``;
* transport failures (connection errors, timeouts, 5xx, 429) are retried with a
  bounded backoff **for read tools only**; ``review_option_order`` and the gated
  writes are never sent twice (an unanswered place is *ambiguous*, E29.4);
* gated writes go only through :meth:`McpClient.call_write`, which re-checks the
  D142 date lock and the owner switch for ``place_option_order`` before any I/O;
* logs carry the tool name, outcome, attempt count and latency, never arguments,
  answers, the session id or a token.
"""

from __future__ import annotations

import itertools
import json
import time
from typing import TYPE_CHECKING, Any

import requests
import structlog

from arc.broker.robinhood import MCP_URL, require_live_orders
from arc.broker.robinhood.data_reads import prepare_data_read
from arc.broker.robinhood.tools import ALLOWED_TOOLS, GATED_WRITES, ToolNotAllowed, prepare_call

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Callable

    from arc.broker.robinhood.account import AccountPin
    from arc.broker.robinhood.oauth import TokenProvider

__all__ = [
    "PROTOCOL_VERSION",
    "McpClient",
    "McpError",
    "McpTransportError",
    "ToolCallError",
]

log = structlog.get_logger(__name__)

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "project-arc", "version": "0.1.0"}
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_TRANSIENT = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)


class McpError(RuntimeError):
    """A JSON-RPC error answer (protocol level)."""

    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(f"MCP error {code}: {message}")
        self.code = code


class McpTransportError(RuntimeError):
    """The HTTP exchange failed (after any allowed retries)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ToolCallError(RuntimeError):
    """The tool answered ``isError: true``."""


def _short(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _body_text(resp: requests.Response) -> str:
    """The answer body as text, UTF-8 unless the server names another charset.

    E29.2: Robinhood answers ``text/event-stream`` with no ``charset``, and
    ``requests`` then falls back to ISO-8859-1 (RFC 2616 for ``text/*``), which turns
    every non-ASCII character (``—``, ``×``, ``•``) into mojibake. SSE is UTF-8 by
    definition (WHATWG), so only an explicit charset parameter overrides it.
    """
    ctype = resp.headers.get("Content-Type") or ""
    explicit = "charset=" in ctype.lower()
    return resp.content.decode(resp.encoding if explicit and resp.encoding else "utf-8", "replace")


def _parse_body(resp: requests.Response, want_id: int) -> dict[str, Any]:
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype == "text/event-stream":
        data_lines: list[str] = []
        for line in [*_body_text(resp).splitlines(), ""]:
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif not line and data_lines:
                try:
                    msg = json.loads("\n".join(data_lines))
                except ValueError:  # e.g. a truncated stream: no answer was read
                    err = "undecodable event-stream data"
                    raise McpTransportError(err, status=resp.status_code) from None
                data_lines = []
                if isinstance(msg, dict) and msg.get("id") == want_id:
                    return msg
        err = "event stream ended without the JSON-RPC response"
        raise McpTransportError(err, status=resp.status_code)
    try:
        msg = resp.json()
    except ValueError:
        err = f"non-JSON answer (HTTP {resp.status_code}, {ctype or 'no content type'})"
        raise McpTransportError(err, status=resp.status_code) from None
    if isinstance(msg, list):
        msg = next((m for m in msg if isinstance(m, dict) and m.get("id") == want_id), None)
    if not isinstance(msg, dict) or msg.get("id") != want_id:
        err = "answer does not carry the request id"
        raise McpTransportError(err, status=resp.status_code)
    return msg


def _raise_rpc_error(msg: dict[str, Any]) -> None:
    """Raise :class:`McpError` for a JSON-RPC ``error`` object.

    ``error: null`` is no error, and any other non-object is a malformed answer
    (:class:`McpTransportError`): neither may read as the venue refusing the call.
    """
    e = msg.get("error")
    if e is None:
        return
    if not isinstance(e, dict):
        err = "malformed JSON-RPC error member"
        raise McpTransportError(err)
    raise McpError(e.get("code"), _short(str(e.get("message", ""))))


class McpClient:
    """Allow-listed tool calls against the Robinhood MCP."""

    def __init__(
        self,
        tokens: TokenProvider,
        pin: AccountPin | None,
        *,
        url: str = MCP_URL,
        http: requests.Session | None = None,
        timeout: tuple[float, float] = (5.0, 30.0),
        retries: int = 2,
        backoff_s: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.tokens = tokens
        self.pin = pin
        self.url = url
        self.http = http or requests.Session()
        self.timeout = timeout
        self.retries = retries
        self.backoff_s = backoff_s
        self.sleep = sleep
        self.monotonic = monotonic
        self.session_id: str | None = None
        self.server_info: dict[str, Any] | None = None
        self._ids = itertools.count(1)

    # -- HTTP ---------------------------------------------------------------

    def _post(self, payload: dict[str, Any], token: str) -> requests.Response:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return self.http.post(self.url, json=payload, headers=headers, timeout=self.timeout)

    def _exchange(self, payload: dict[str, Any], *, retryable: bool) -> requests.Response:
        """POST with auth refresh on 401, and transport retries when *retryable*."""
        attempt = 0
        token = self.tokens.access_token()
        refreshed = False
        while True:
            attempt += 1
            try:
                resp = self._post(payload, token)
            except _TRANSIENT as exc:
                if retryable and attempt <= self.retries:
                    self.sleep(self.backoff_s * 3 ** (attempt - 1))
                    continue
                err = f"transport failure: {type(exc).__name__}"
                raise McpTransportError(err) from None
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                token = self.tokens.access_token(rejected=token)
                continue
            if resp.status_code in _RETRY_STATUSES and retryable and attempt <= self.retries:
                self.sleep(self.backoff_s * 3 ** (attempt - 1))
                continue
            return resp

    def _rpc(self, method: str, params: dict[str, Any] | None, *, retryable: bool) -> Any:
        req_id = next(self._ids)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        resp = self._exchange(payload, retryable=retryable)
        if resp.status_code == 404 and self.session_id and method != "initialize":
            log.info("robinhood.mcp.session_expired")
            self.session_id = None
            self.initialize()
            resp = self._exchange(payload, retryable=retryable)
        if resp.status_code not in (200, 202):
            err = f"{method}: HTTP {resp.status_code}"
            raise McpTransportError(err, status=resp.status_code)
        msg = _parse_body(resp, req_id)
        _raise_rpc_error(msg)
        return msg.get("result")

    def _notify(self, method: str) -> None:
        resp = self._exchange({"jsonrpc": "2.0", "method": method}, retryable=True)
        if resp.status_code not in (200, 202, 204):
            err = f"{method}: HTTP {resp.status_code}"
            raise McpTransportError(err, status=resp.status_code)

    # -- MCP ----------------------------------------------------------------

    def initialize(self) -> dict[str, Any]:
        payload = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        }
        req_id = next(self._ids)
        resp = self._exchange(
            {"jsonrpc": "2.0", "id": req_id, "method": "initialize", "params": payload},
            retryable=True,
        )
        if resp.status_code != 200:
            err = f"initialize: HTTP {resp.status_code}"
            raise McpTransportError(err, status=resp.status_code)
        msg = _parse_body(resp, req_id)
        _raise_rpc_error(msg)
        self.session_id = resp.headers.get("Mcp-Session-Id") or None
        result = msg.get("result") or {}
        self.server_info = result.get("serverInfo")
        self._notify("notifications/initialized")
        log.info(
            "robinhood.mcp.initialized",
            protocol=result.get("protocolVersion"),
            server=(self.server_info or {}).get("name"),
            session=self.session_id is not None,
        )
        return result

    def _ensure(self) -> None:
        if self.server_info is None:
            self.initialize()

    def list_tools(self) -> list[dict[str, Any]]:
        """Every tool the server offers (all pages of ``tools/list``)."""
        self._ensure()
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(50):
            result = self._rpc("tools/list", {"cursor": cursor} if cursor else {}, retryable=True)
            tools.extend(t for t in (result or {}).get("tools", []) if isinstance(t, dict))
            cursor = (result or {}).get("nextCursor")
            if not cursor:
                return tools
        err = "tools/list did not finish within 50 pages"
        raise McpTransportError(err)

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Call allow-listed read/simulate tool *name*; returns its structured answer.

        A ``gated_write`` tool is refused here: it goes through :meth:`call_write`.
        """
        if name in GATED_WRITES:
            msg = f"Robinhood tool {name!r} is a gated write: use call_write (D142)"
            raise ToolNotAllowed(msg)
        return self._call(name, arguments)

    def call_write(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        now: dt.datetime,
        orders_enabled: bool,
    ) -> Any:
        """Call gated write *name* once (never retried on a transport failure).

        ``place_option_order`` is refused before any I/O unless the D142 date lock
        has passed at *now* (injected) **and** the owner's switch is on. Cancels and
        approval declines only ever remove risk, so they are not date-locked.
        """
        if name not in GATED_WRITES:
            msg = f"Robinhood tool {name!r} is not a gated write"
            raise ToolNotAllowed(msg)
        if name == "place_option_order":
            require_live_orders(now, orders_enabled=orders_enabled)
        return self._call(name, arguments)

    def call_data(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Call read-only data tool *name* (D143: ``DATA_READS``, not the live allow-list)."""
        return self._send(name, prepare_data_read(name, arguments), retryable=True)

    def _call(self, name: str, arguments: dict[str, Any] | None) -> Any:
        args = prepare_call(name, arguments, self.pin)  # refuses before any I/O
        return self._send(name, args, retryable=ALLOWED_TOOLS[name].retryable)

    def _send(self, name: str, args: dict[str, Any], *, retryable: bool) -> Any:
        """``tools/call`` with arguments a ``prepare_*`` function already checked."""
        self._ensure()
        t0 = self.monotonic()
        try:
            result = self._rpc("tools/call", {"name": name, "arguments": args}, retryable=retryable)
        except McpError as exc:
            log.warning(
                "robinhood.mcp.call_failed",
                tool=name,
                error=type(exc).__name__,
                ms=round((self.monotonic() - t0) * 1000),
            )
            text = self._redact(str(exc))
            if text != str(exc):  # E29.5: the error text echoed the account number
                raise McpError(exc.code, text.removeprefix(f"MCP error {exc.code}: ")) from None
            raise
        except Exception as exc:
            log.warning(
                "robinhood.mcp.call_failed",
                tool=name,
                error=type(exc).__name__,
                ms=round((self.monotonic() - t0) * 1000),
            )
            raise
        result = result or {}
        if not isinstance(result, dict):
            err = f"{name}: result is not an object"
            raise McpTransportError(err)
        ms = round((self.monotonic() - t0) * 1000)
        if result.get("isError"):
            log.warning("robinhood.mcp.tool_error", tool=name, ms=ms)
            text = self._redact(_text_of(result))
            raise ToolCallError(f"{name}: {_short(text)}")
        log.info("robinhood.mcp.call", tool=name, ms=ms)
        if "structuredContent" in result:
            return self._redact(result["structuredContent"])
        text = _text_of(result)
        try:
            return self._redact(json.loads(text))
        except ValueError:
            return self._redact(text)

    def _redact(self, node: Any) -> Any:
        """E29.5 (D142): the pinned number masked inside every string value, at any depth.

        ``get_trade_approvals`` returns ``approval_url`` with ``accountNumber=<full>``
        and error texts may echo it; nothing past the client boundary sees it.
        """
        if self.pin is None:
            return node
        return redact_number(node, self.pin.number.get_secret_value(), self.pin.masked)


def redact_number(node: Any, number: str, masked: str, *, _key: object = None) -> Any:
    """*node* with *number* replaced by *masked* inside every string (keys and values).

    One exception: an ``account_number`` field holding exactly *number* is kept, because
    :func:`~arc.broker.robinhood.account.pinned_account` matches the pin on it and then
    drops the row's number (and the broker's ``_scrub`` drops the key everywhere else).
    """
    if not number:
        return node
    if isinstance(node, str):
        if _key in _NUMBER_KEYS and node == number:
            return node
        return node.replace(number, masked) if number in node else node
    if isinstance(node, dict):
        return {
            redact_number(k, number, masked): redact_number(v, number, masked, _key=k)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [redact_number(v, number, masked) for v in node]
    return node


#: Fields whose exact value is an account number the pin is matched on.
_NUMBER_KEYS = frozenset({"account_number"})


def _text_of(result: dict[str, Any]) -> str:
    parts = [
        str(b.get("text", ""))
        for b in result.get("content") or []
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    return "\n".join(parts)
