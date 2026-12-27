"""Alpaca 1-minute bar stream: connect, authenticate, subscribe, reconnect (E31.2, D146).

``poll`` never raises for a feed problem. It drops the connection, notes why, and tries
again after a doubling backoff. The backoff resets when a bar arrives, not on connect, so a
server that accepts and then drops us is not hammered. The free plan allows one connection
per endpoint and account; a second one gets error 406.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from websockets.sync.client import ClientConnection

__all__ = ["Bar", "BarFeed", "FeedError"]

log = structlog.get_logger(__name__)

HANDSHAKE_S = 10.0
BAR_LENGTH = dt.timedelta(minutes=1)


class FeedError(RuntimeError):
    """The server refused us or sent something unreadable."""


class Bar(BaseModel):
    """One 1-minute bar, with when it reached us."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(alias="S")
    start: AwareDatetime = Field(alias="t")
    close: float = Field(alias="c", gt=0)
    received_at: AwareDatetime

    @property
    def end(self) -> dt.datetime:
        return self.start + BAR_LENGTH


class BarFeed:
    def __init__(
        self,
        url: str,
        *,
        key: str,
        secret: str,
        symbols: Sequence[str],
        clock: Callable[[], dt.datetime],
        backoff_min: dt.timedelta,
        backoff_max: dt.timedelta,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._url = url
        self._key = key
        self._secret = secret
        self._symbols = list(symbols)
        self._clock = clock
        self._sleep = sleep
        self._min = backoff_min.total_seconds()
        self._max = backoff_max.total_seconds()
        self._ws: ClientConnection | None = None
        self._pending: list[dict[str, Any]] = []
        self._failures = 0
        self._retry_at = 0.0  # time.monotonic
        self.connected_at: dt.datetime | None = None
        self.connects = 0
        self.last_error: str | None = None

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def poll(self, timeout: float) -> list[Bar]:
        """Bars that arrived within *timeout* seconds; connects first when needed."""
        try:
            if self._ws is None:
                wait = self._retry_at - time.monotonic()
                if wait > 0:
                    self._sleep(min(wait, timeout))
                    return []
                self._open()
            messages, self._pending = self._pending, []
            if not messages:
                messages = self._receive(timeout)
            return self._bars(messages)
        except TimeoutError:
            if self._ws is None:  # the handshake timed out, not a quiet minute
                self.drop("connect timed out")
            return []
        except (OSError, WebSocketException, FeedError) as exc:
            self.drop(f"{type(exc).__name__}: {exc}"[:200])
            return []

    def drop(self, reason: str) -> None:
        """Close the connection and schedule the next attempt."""
        delay = min(self._max, self._min * 2 ** min(self._failures, 16))
        self._failures += 1
        self._retry_at = time.monotonic() + delay
        self.last_error = reason
        log.warning("watcher.feed_down", reason=reason, retry_in_s=delay)
        self.close()

    def close(self) -> None:
        ws, self._ws = self._ws, None
        self._pending = []
        self.connected_at = None
        if ws is not None:
            ws.close()

    def _receive(self, timeout: float) -> list[dict[str, Any]]:
        assert self._ws is not None  # noqa: S101 - poll opens it first
        return _decode(self._ws.recv(timeout=timeout))

    def _open(self) -> None:
        ws = connect(self._url, open_timeout=HANDSHAKE_S, close_timeout=2)
        try:
            _expect(ws, lambda m: m.get("msg") == "connected")
            ws.send(json.dumps({"action": "auth", "key": self._key, "secret": self._secret}))
            _expect(ws, lambda m: m.get("msg") == "authenticated")
            ws.send(json.dumps({"action": "subscribe", "bars": self._symbols}))
            self._pending = _expect(
                ws,
                lambda m: (
                    m.get("T") == "subscription" and set(self._symbols) <= set(m.get("bars") or ())
                ),
            )
        except BaseException:
            ws.close()
            raise
        self._ws = ws
        self.connects += 1
        self.connected_at = self._clock()
        log.info("watcher.feed_up", symbols=self._symbols, connects=self.connects)

    def _bars(self, messages: list[dict[str, Any]]) -> list[Bar]:
        now = self._clock()
        out: list[Bar] = []
        for m in messages:
            if m.get("T") == "error":
                raise _refusal(m)
            if m.get("T") != "b":
                continue
            try:
                out.append(Bar.model_validate({**m, "received_at": now}))
            except ValidationError as exc:
                msg = f"unreadable bar: {exc.errors()[0]['msg']}"
                raise FeedError(msg) from None
        if out:
            self._failures = 0
        return out


def _decode(raw: str | bytes) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, list) or not all(isinstance(m, dict) for m in data):
        msg = "message is not a JSON list of objects"
        raise FeedError(msg)
    return data


def _refusal(m: dict[str, Any]) -> FeedError:
    return FeedError(f"server error {m.get('code')}: {m.get('msg')}")


def _expect(ws: ClientConnection, wanted: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    """Read until a message is *wanted*; returns what followed it in the same frame."""
    deadline = time.monotonic() + HANDSHAKE_S
    while True:
        messages = _decode(ws.recv(timeout=max(0.0, deadline - time.monotonic())))
        for i, m in enumerate(messages):
            if m.get("T") == "error":
                raise _refusal(m)
            if wanted(m):
                return messages[i + 1 :]
