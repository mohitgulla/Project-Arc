"""Sliding-window call budgets for keyed data APIs (Finnhub, Alpaca market data).

:class:`DbRateLimiter` shares one budget across processes through a ``routine_state``
row; :class:`MemoryRateLimiter` is the in-process version. The defaults are Finnhub's.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

import structlog

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

__all__ = [
    "DEFAULT_CALLS_PER_MINUTE",
    "RATE_STATE_KEY",
    "WINDOW_S",
    "DbRateLimiter",
    "MemoryRateLimiter",
    "RateLimiter",
]

log = structlog.get_logger()

RATE_STATE_KEY = "finnhub:calls"  # routine_state row: JSON list of epoch seconds
DEFAULT_CALLS_PER_MINUTE = 55  # headroom under the key's 60/min
WINDOW_S = 60.0


class RateLimiter(Protocol):
    def acquire(self) -> float:
        """Block until one call fits the budget; record it. Returns the seconds waited."""
        ...


def _admit(
    stamps: list[float], now: float, limit: int, window_s: float
) -> tuple[list[float], float]:
    """Pure sliding-window step: ``(kept stamps [+ now if admitted], wait seconds)``."""
    kept = sorted(t for t in stamps if t > now - window_s)
    if len(kept) < limit:
        return [*kept, now], 0.0
    # The oldest stamp that must age out before one more call fits.
    return kept, max(kept[len(kept) - limit] + window_s - now, 0.001)


@dataclass
class MemoryRateLimiter:
    """In-process sliding window (no DB: ``arc ingest`` without a store, tests)."""

    calls_per_minute: int = DEFAULT_CALLS_PER_MINUTE
    window_s: float = WINDOW_S
    sleep: Callable[[float], None] = time.sleep
    wall: Callable[[], float] = time.time
    stamps: list[float] = field(default_factory=list)

    def acquire(self) -> float:
        waited = 0.0
        while True:
            self.stamps, wait = _admit(
                self.stamps, self.wall(), self.calls_per_minute, self.window_s
            )
            if wait == 0.0:
                return waited
            self.sleep(wait)
            waited += wait


@dataclass
class DbRateLimiter:
    """Cross-process sliding window in ``routine_state[finnhub:calls]``.

    Every process that calls Finnhub (the tick, each background child, a manual
    ``arc routines run``) shares the same DB row, so the key's budget holds across
    them. The read-modify-write runs inside ``BEGIN IMMEDIATE`` (one writer at a
    time; SQLite's busy timeout serialises the others). Wall-clock seconds, because
    a monotonic clock is not comparable across processes.
    """

    conn: sqlite3.Connection
    calls_per_minute: int = DEFAULT_CALLS_PER_MINUTE
    window_s: float = WINDOW_S
    sleep: Callable[[float], None] = time.sleep
    wall: Callable[[], float] = time.time
    key: str = RATE_STATE_KEY

    def _step(self) -> float:
        own_txn = not self.conn.in_transaction
        if own_txn:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT value FROM routine_state WHERE key = ?", (self.key,)
            ).fetchone()
            stamps: list[float] = []
            if row is not None:
                try:
                    stamps = [float(x) for x in json.loads(row[0])]
                except (TypeError, ValueError):
                    stamps = []  # a corrupt row is reset, never a crash
            now = self.wall()
            kept, wait = _admit(stamps, now, self.calls_per_minute, self.window_s)
            if wait == 0.0:
                updated = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + "Z"
                self.conn.execute(
                    """INSERT INTO routine_state (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                      updated_at = excluded.updated_at""",
                    (self.key, json.dumps(kept), updated),
                )
        except BaseException:
            if own_txn:
                self.conn.rollback()
            raise
        if own_txn:
            self.conn.commit()
        return wait

    def acquire(self) -> float:
        waited = 0.0
        while True:
            wait = self._step()
            if wait == 0.0:
                return waited
            log.info("finnhub.rate_wait", wait_s=round(wait, 2), limit=self.calls_per_minute)
            self.sleep(wait)
            waited += wait
