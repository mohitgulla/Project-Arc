"""OAuth for the Robinhood MCP: DCR + PKCE login, token store, single-flight refresh.

What the server advertises (probed 2026-12-23, no credentials)::

    issuer                  https://agent.robinhood.com/mcp/trading
    authorization_endpoint  https://robinhood.com/oauth
    token_endpoint          https://api.robinhood.com/oauth2/token/
    registration_endpoint   https://agent.robinhood.com/oauth/trading/register
    PKCE S256, grants authorization_code + refresh_token, public client
    (token_endpoint_auth_methods_supported: none), scope `internal`,
    authorization_response_iss_parameter_supported: true

**Login** (:func:`login`, run once by the owner): a loopback listener on
``127.0.0.1:<random port>/callback``, dynamic client registration for that
redirect URI, the browser authorize step with PKCE S256 + ``state``, then the code
exchange. The callback must carry the expected ``state`` and (RFC 9207, since the
server advertises it) an ``iss`` equal to the issuer, or the login is refused.

**Token store** (:class:`TokenStore`): ``~/.arc/robinhood/`` (mode 0700) holds
``tokens.json`` and ``state.json`` (0600, written atomically: temp file + fsync +
``os.replace``) and ``refresh.lock``. Tokens are :class:`~pydantic.SecretStr` in
memory and are never logged, printed or put in an exception message.

**Refresh** (:class:`TokenProvider`): refresh tokens are single-use and rotate on
every grant, so two processes refreshing at once would burn the pair. Refresh is
single-flight across processes: an exclusive ``fcntl.flock`` on ``refresh.lock``,
re-read the store under the lock (another process may already have rotated it),
grant, write the new pair before releasing the lock. A **rejected** grant (HTTP
4xx, e.g. ``invalid_grant``) marks auth ``expired`` in ``state.json`` and raises
:class:`AuthExpired`; every later call refuses before the network until the owner
logs in again, so nothing retries a dead token in a loop. A network error or 5xx
raises :class:`RefreshFailed` without touching the stored pair (the grant may never
have reached the server); the next caller tries once more, and a token the server
did consume then comes back 4xx and marks auth expired.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import stat
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, urlencode, urlparse

import requests
import structlog
from pydantic import BaseModel, ConfigDict, SecretStr

from arc.broker.robinhood import MCP_URL

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Callable, Iterator

__all__ = [
    "DEFAULT_HOME",
    "ROBINHOOD_ENDPOINTS",
    "AuthExpired",
    "AuthState",
    "IssuerMismatch",
    "NotSignedIn",
    "OAuthEndpoints",
    "OAuthError",
    "RefreshFailed",
    "TokenProvider",
    "TokenSet",
    "TokenStore",
    "discover",
    "login",
    "pkce_pair",
]

log = structlog.get_logger(__name__)

DEFAULT_HOME = Path.home() / ".arc" / "robinhood"
SCOPE = "internal"
CLIENT_NAME = "project-arc"
#: Refresh this long before ``expires_at`` (token lifetime is not published).
REFRESH_SKEW_S = 300.0
HTTP_TIMEOUT = (5.0, 20.0)


class OAuthError(RuntimeError):
    """Login or token exchange failed. Messages never carry a token or code."""


class IssuerMismatch(OAuthError):
    """The authorization response's ``iss`` (or discovery's issuer) is not ours."""


class NotSignedIn(OAuthError):
    """No token store yet: the owner must run ``arc robinhood login``."""


class AuthExpired(OAuthError):
    """A refresh was rejected; auth stays expired until the next login."""


class RefreshFailed(OAuthError):
    """A refresh did not complete (network/5xx); the stored pair is unchanged."""


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


class OAuthEndpoints(BaseModel):
    """The authorization server's endpoints (tests point these at a fake server)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    issuer: str
    resource: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str


ROBINHOOD_ENDPOINTS = OAuthEndpoints(
    issuer=MCP_URL,
    resource=MCP_URL,
    authorization_endpoint="https://robinhood.com/oauth",
    token_endpoint="https://api.robinhood.com/oauth2/token/",
    registration_endpoint="https://agent.robinhood.com/oauth/trading/register",
)


def _get_json(http: requests.Session, url: str) -> dict[str, Any]:
    resp = http.get(url, timeout=HTTP_TIMEOUT, headers={"Accept": "application/json"})
    if resp.status_code != 200:
        msg = f"GET {url} -> HTTP {resp.status_code}"
        raise OAuthError(msg)
    body = resp.json()
    if not isinstance(body, dict):
        msg = f"GET {url}: not a JSON object"
        raise OAuthError(msg)
    return body


def discover(
    http: requests.Session,
    resource: str = MCP_URL,
    *,
    expected: OAuthEndpoints | None = ROBINHOOD_ENDPOINTS,
) -> OAuthEndpoints:
    """Read the RFC 9728 + RFC 8414 metadata for *resource* and check it.

    Refuses (``OAuthError``) a server without PKCE S256 or a public-client token
    endpoint, and (``IssuerMismatch``) one whose issuer or endpoints differ from
    *expected* (the probed Robinhood values; ``None`` skips that check, for tests).
    """
    u = urlparse(resource)
    base = f"{u.scheme}://{u.netloc}"
    prm = _get_json(http, f"{base}/.well-known/oauth-protected-resource{u.path}")
    if prm.get("resource") != resource:
        msg = "protected-resource metadata names another resource"
        raise IssuerMismatch(msg)
    servers = prm.get("authorization_servers") or []
    issuer = servers[0] if servers else resource
    iu = urlparse(issuer)
    # RFC 8414 §3.1: the issuer's path goes after the well-known segment.
    meta = _get_json(
        http, f"{iu.scheme}://{iu.netloc}/.well-known/oauth-authorization-server{iu.path}"
    )
    if meta.get("issuer") != issuer:
        msg = "authorization-server metadata issuer differs from the advertised server"
        raise IssuerMismatch(msg)
    if "S256" not in (meta.get("code_challenge_methods_supported") or []):
        msg = "authorization server does not support PKCE S256"
        raise OAuthError(msg)
    if "none" not in (meta.get("token_endpoint_auth_methods_supported") or []):
        msg = "authorization server does not accept a public client"
        raise OAuthError(msg)
    found = OAuthEndpoints(
        issuer=issuer,
        resource=resource,
        authorization_endpoint=str(meta.get("authorization_endpoint", "")),
        token_endpoint=str(meta.get("token_endpoint", "")),
        registration_endpoint=str(meta.get("registration_endpoint", "")),
    )
    if expected is not None and found != expected:
        msg = "discovered OAuth endpoints differ from the pinned Robinhood endpoints"
        raise IssuerMismatch(msg)
    return found


# ---------------------------------------------------------------------------
# Tokens and the store
# ---------------------------------------------------------------------------


class TokenSet(BaseModel):
    """One access/refresh pair. ``repr``/``str`` never show the secrets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_id: str
    access_token: SecretStr
    refresh_token: SecretStr
    token_type: str = "Bearer"
    obtained_at: float  # epoch seconds
    expires_at: float  # epoch seconds; == obtained_at when the server sent no expires_in

    def fresh(self, now: float, skew: float = REFRESH_SKEW_S) -> bool:
        return self.expires_at - now > skew

    def dump(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "access_token": self.access_token.get_secret_value(),
            "refresh_token": self.refresh_token.get_secret_value(),
            "token_type": self.token_type,
            "obtained_at": self.obtained_at,
            "expires_at": self.expires_at,
        }


class AuthState(BaseModel):
    """``state.json``: whether the stored pair is usable."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    auth: Literal["ok", "expired"] = "ok"
    reason: str | None = None
    at: float | None = None
    last_refresh_at: float | None = None
    last_refresh_error: str | None = None


def _write_private(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically with mode 0600 (temp file in the same dir, then replace)."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


class TokenStore:
    """``<home>/tokens.json`` + ``state.json`` + ``refresh.lock`` (dir 0700, files 0600)."""

    def __init__(self, home: Path | None = None) -> None:
        self.home = Path(home or DEFAULT_HOME)

    @property
    def tokens_path(self) -> Path:
        return self.home / "tokens.json"

    @property
    def state_path(self) -> Path:
        return self.home / "state.json"

    @property
    def lock_path(self) -> Path:
        return self.home / "refresh.lock"

    def ensure_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if stat.S_IMODE(self.home.stat().st_mode) != 0o700:
            os.chmod(self.home, 0o700)

    def load(self) -> TokenSet | None:
        try:
            raw = self.tokens_path.read_text()
        except FileNotFoundError:
            return None
        return TokenSet.model_validate(json.loads(raw))

    def save(self, tokens: TokenSet) -> None:
        self.ensure_home()
        _write_private(self.tokens_path, tokens.dump())

    def state(self) -> AuthState:
        try:
            return AuthState.model_validate(json.loads(self.state_path.read_text()))
        except FileNotFoundError:
            return AuthState()

    def save_state(self, state: AuthState) -> None:
        self.ensure_home()
        _write_private(self.state_path, state.model_dump())

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Exclusive cross-process lock (``flock``); held for a whole refresh."""
        self.ensure_home()
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ---------------------------------------------------------------------------
# Token endpoint
# ---------------------------------------------------------------------------


def _epoch(now: Callable[[], dt.datetime]) -> float:
    return now().timestamp()


def _token_grant(
    http: requests.Session, endpoints: OAuthEndpoints, form: dict[str, str]
) -> requests.Response:
    """POST *form* to the token endpoint. The form and answer are never logged."""
    return http.post(
        endpoints.token_endpoint,
        data=form,
        headers={"Accept": "application/json"},
        timeout=HTTP_TIMEOUT,
    )


def _tokens_from(client_id: str, resp: requests.Response, now: float) -> TokenSet:
    try:
        body = resp.json()
    except ValueError as exc:
        msg = "token endpoint answered non-JSON"
        raise OAuthError(msg) from exc
    access, refresh = body.get("access_token"), body.get("refresh_token")
    if not isinstance(access, str) or not isinstance(refresh, str) or not access or not refresh:
        msg = "token response carried no access_token or refresh_token"
        raise OAuthError(msg)
    try:
        lifetime = float(body.get("expires_in") or 0)
    except (TypeError, ValueError):
        lifetime = 0.0
    return TokenSet(
        client_id=client_id,
        access_token=SecretStr(access),
        refresh_token=SecretStr(refresh),
        token_type=str(body.get("token_type") or "Bearer"),
        obtained_at=now,
        expires_at=now + max(lifetime, 0.0),  # no lifetime -> stale now -> next use refreshes
    )


def _oauth_error_code(resp: requests.Response) -> str:
    with contextlib.suppress(ValueError, AttributeError):
        code = resp.json().get("error")
        if isinstance(code, str) and code.isascii() and len(code) <= 64:
            return code
    return "unknown"


class TokenProvider:
    """Hands out a valid access token; refreshes single-flight across processes."""

    def __init__(
        self,
        store: TokenStore,
        *,
        endpoints: OAuthEndpoints = ROBINHOOD_ENDPOINTS,
        http: requests.Session | None = None,
        now: Callable[[], dt.datetime],
        skew_s: float = REFRESH_SKEW_S,
    ) -> None:
        self.store = store
        self.endpoints = endpoints
        self.http = http or requests.Session()
        self.now = now
        self.skew_s = skew_s

    def _check_state(self) -> TokenSet:
        state = self.store.state()
        if state.auth == "expired":
            msg = f"Robinhood auth expired ({state.reason}); run `arc robinhood login`"
            raise AuthExpired(msg)
        tokens = self.store.load()
        if tokens is None:
            msg = "not signed in to Robinhood; run `arc robinhood login`"
            raise NotSignedIn(msg)
        return tokens

    def access_token(self, *, rejected: str | None = None) -> str:
        """A usable access token.

        *rejected*: a token the server just answered 401 to; it is refreshed even if
        it looks fresh (unless another process already replaced it).
        """
        tokens = self._check_state()
        now = _epoch(self.now)
        current = tokens.access_token.get_secret_value()
        if tokens.fresh(now, self.skew_s) and current != rejected:
            return current
        with self.store.locked():
            tokens = self._check_state()  # re-read under the lock: maybe already rotated
            current = tokens.access_token.get_secret_value()
            if tokens.fresh(now, self.skew_s) and current != rejected:
                log.info("robinhood.oauth.refresh_skipped", reason="rotated_by_peer")
                return current
            return self._refresh_locked(tokens, now).access_token.get_secret_value()

    def _refresh_locked(self, tokens: TokenSet, now: float) -> TokenSet:
        state = self.store.state()
        try:
            resp = _token_grant(
                self.http,
                self.endpoints,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": tokens.refresh_token.get_secret_value(),
                    "client_id": tokens.client_id,
                },
            )
        except requests.RequestException as exc:
            err = type(exc).__name__
            self.store.save_state(state.model_copy(update={"last_refresh_error": err}))
            log.warning("robinhood.oauth.refresh_failed", error=err)
            msg = f"token refresh did not complete ({err})"
            raise RefreshFailed(msg) from None
        if 400 <= resp.status_code < 500:
            code = _oauth_error_code(resp)
            self.store.save_state(
                AuthState(
                    auth="expired",
                    reason=f"refresh rejected: HTTP {resp.status_code} {code}",
                    at=now,
                    last_refresh_at=state.last_refresh_at,
                    last_refresh_error=code,
                )
            )
            log.error("robinhood.oauth.auth_expired", status=resp.status_code, error=code)
            msg = f"refresh rejected (HTTP {resp.status_code} {code}); run `arc robinhood login`"
            raise AuthExpired(msg)
        if resp.status_code != 200:
            err = f"HTTP {resp.status_code}"
            self.store.save_state(state.model_copy(update={"last_refresh_error": err}))
            log.warning("robinhood.oauth.refresh_failed", error=err)
            msg = f"token refresh did not complete ({err})"
            raise RefreshFailed(msg)
        fresh = _tokens_from(tokens.client_id, resp, now)
        self.store.save(fresh)  # before the lock is released: the old refresh token is dead
        self.store.save_state(AuthState(auth="ok", at=now, last_refresh_at=now))
        log.info("robinhood.oauth.refreshed", expires_in_s=round(fresh.expires_at - now))
        return fresh


# ---------------------------------------------------------------------------
# Login (owner, once, in a browser)
# ---------------------------------------------------------------------------


def pkce_pair() -> tuple[str, str]:
    """``(verifier, S256 challenge)`` per RFC 7636."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _Callback:
    """One authorization response captured by the loopback listener."""

    def __init__(self) -> None:
        self.params: dict[str, str] | None = None
        self.done = threading.Event()


def _make_handler(cb: _Callback) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            u = urlparse(self.path)
            if u.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            if not cb.done.is_set():
                cb.params = {k: v[0] for k, v in parse_qs(u.query).items()}
                cb.done.set()
            body = b"Project Arc: Robinhood sign-in received. You can close this tab.\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # the query string carries the code: never log it

    return Handler


def _register(http: requests.Session, endpoints: OAuthEndpoints, redirect_uri: str) -> str:
    resp = http.post(
        endpoints.registration_endpoint,
        json={
            "client_name": CLIENT_NAME,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "application_type": "native",
            "scope": SCOPE,
        },
        headers={"Accept": "application/json"},
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code not in (200, 201):
        msg = f"client registration failed: HTTP {resp.status_code}"
        raise OAuthError(msg)
    client_id = resp.json().get("client_id")
    if not isinstance(client_id, str) or not client_id:
        msg = "client registration returned no client_id"
        raise OAuthError(msg)
    return client_id


def login(
    store: TokenStore,
    *,
    open_url: Callable[[str], object],
    now: Callable[[], dt.datetime],
    endpoints: OAuthEndpoints = ROBINHOOD_ENDPOINTS,
    http: requests.Session | None = None,
    timeout_s: float = 300.0,
) -> TokenSet:
    """Run the browser login once and store the token pair; returns it.

    *open_url* receives the authorize URL (the CLI prints it and opens the browser).
    Refuses a callback with the wrong ``state``, a missing/different ``iss``, or an
    ``error`` parameter. A successful login clears an ``expired`` auth state.
    """
    http = http or requests.Session()
    store.ensure_home()
    cb = _Callback()
    server = HTTPServer(("127.0.0.1", 0), _make_handler(cb))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"
        client_id = _register(http, endpoints, redirect_uri)
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": SCOPE,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": endpoints.resource,
            }
        )
        log.info("robinhood.oauth.login_started", redirect_port=server.server_address[1])
        open_url(f"{endpoints.authorization_endpoint}?{query}")
        if not cb.done.wait(timeout_s):
            msg = f"sign-in timed out after {timeout_s:.0f}s (the browser never returned)"
            raise OAuthError(msg)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    params = cb.params or {}
    if not secrets.compare_digest(params.get("state", ""), state):
        msg = "authorization response state mismatch"
        raise OAuthError(msg)
    if "error" in params:
        msg = f"authorization refused: {params['error'][:64]}"
        raise OAuthError(msg)
    if params.get("iss") != endpoints.issuer:  # RFC 9207: advertised, so required
        msg = "authorization response iss missing or not the Robinhood issuer"
        raise IssuerMismatch(msg)
    code = params.get("code")
    if not code:
        msg = "authorization response carried no code"
        raise OAuthError(msg)
    resp = _token_grant(
        http,
        endpoints,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    if resp.status_code != 200:
        msg = f"token exchange failed: HTTP {resp.status_code} {_oauth_error_code(resp)}"
        raise OAuthError(msg)
    t = _epoch(now)
    tokens = _tokens_from(client_id, resp, t)
    with store.locked():
        store.save(tokens)
        store.save_state(AuthState(auth="ok", at=t, last_refresh_at=t))
    log.info("robinhood.oauth.signed_in", expires_in_s=round(tokens.expires_at - t))
    return tokens
