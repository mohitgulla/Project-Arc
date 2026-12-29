"""The ``routine_state`` table: a small key/value store shared by jobs (E34.2)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from arc.utils.calendar import now_et
from arc.utils.timestamps import from_db, to_db

if TYPE_CHECKING:
    import datetime as _dt
    import sqlite3

__all__ = ["RoutineStateRepo"]


class RoutineStateRepo:
    """Small key/value store for dispatcher cursors and heartbeat state."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def get(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM routine_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set(self, key: str, value: str, *, now: _dt.datetime | None = None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO routine_state (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                  updated_at = excluded.updated_at""",
                (key, value, to_db(now or now_et())),
            )

    def delete(self, key: str) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM routine_state WHERE key = ?", (key,))

    def get_time(self, key: str) -> _dt.datetime | None:
        val = self.get(key)
        return from_db(val) if val else None

    def set_time(self, key: str, value: _dt.datetime) -> None:
        self.set(key, to_db(value))
