"""The rule inputs as text: value, source, age, and why one may not be used (E34.9)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from arc.rules.evaluate import read_inputs
from arc.rules.inputs import INPUTS, InputStatus, Resolution, Scope
from arc.utils.calendar import ET

if TYPE_CHECKING:
    import datetime as dt

    from arc.rules.inputs import Point, RawInputs
    from arc.rules.models import Freshness

__all__ = ["input_lines"]


def _when(p: Point, now: dt.datetime) -> str:
    at = p.at.astimezone(ET)
    if p.resolution is Resolution.DAILY_CLOSE:
        return f"close {at:%Y-%m-%d}"
    return f"{at:%Y-%m-%d %H:%M:%S} ({(now - p.at).total_seconds():.0f}s old)"


def input_lines(raw: RawInputs, *, now: dt.datetime, fresh: Freshness) -> list[str]:
    """One line per input that needs no open position."""
    names = [n for n, spec in INPUTS.items() if spec.scope is not Scope.STRUCTURE]
    out = [f"SPY inputs at {now.astimezone(ET):%Y-%m-%d %H:%M:%S} ET"]
    for i in read_inputs(names, raw, now=now, fresh=fresh):
        value = "-" if i.value is None else f"{i.value:.4f}"
        state = "ok" if i.status is InputStatus.OK else f"UNKNOWN, {i.status.value}: {i.reason}"
        times = ", ".join(dict.fromkeys(_when(p, now) for p in i.sources))
        out.append(f"{i.name:<24}{value:>12}  {state}  [{i.origin or 'clock'}] {times}".rstrip())
    return out
