"""Durations and timestamp text: how Arc parses ``"15m"`` and stores times in SQLite."""

from __future__ import annotations

import datetime as _dt
import re

from arc.utils.calendar import ET

__all__ = ["from_db", "parse_duration", "require_aware", "to_db"]

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# Fixed-width UTC format: lexicographic order == chronological order in SQLite.
_DB_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"


def parse_duration(text: str) -> _dt.timedelta:
    """Parse ``"90s" | "15m" | "2h" | "3d"`` into a timedelta (must be > 0)."""
    m = _DURATION_RE.match(str(text))
    if not m:
        msg = f"invalid duration {text!r}; expected e.g. '30s', '15m', '2h', '3d'"
        raise ValueError(msg)
    value = int(m.group(1))
    if value <= 0:
        msg = f"duration must be positive, got {text!r}"
        raise ValueError(msg)
    return _dt.timedelta(seconds=value * _UNIT_SECONDS[m.group(2)])


def require_aware(dt: _dt.datetime, name: str = "datetime") -> _dt.datetime:
    """Reject naive datetimes: every time in Arc carries a timezone."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        msg = f"{name} must be timezone-aware, got naive {dt!r}"
        raise ValueError(msg)
    return dt


def to_db(dt: _dt.datetime) -> str:
    """Serialize an aware datetime as fixed-width UTC text for SQLite."""
    return require_aware(dt).astimezone(_dt.UTC).strftime(_DB_FMT)


def from_db(text: str) -> _dt.datetime:
    """Parse a :func:`to_db` string back into an ET-aware datetime."""
    return _dt.datetime.strptime(text, _DB_FMT).replace(tzinfo=_dt.UTC).astimezone(ET)
