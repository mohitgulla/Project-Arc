"""Fed and CPI days for studies, as they were known on the day a rule is read (E33.4).

Two committed files, 2009-2019 and 2020-2026, joined into one calendar so that an entry in
December 2019 sees the events of January 2020. Unscheduled Fed decisions are kept as a record
and never returned by :meth:`EventDays.known`.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic reads it at runtime
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from arc.utils.yamlload import safe_load

__all__ = [
    "CALENDARS",
    "EVENT_KINDS",
    "EventDays",
    "EventKind",
    "MovedDate",
    "UnscheduledFed",
    "load_event_days",
]

EventKind = Literal["fomc", "cpi"]
EVENT_KINDS: tuple[EventKind, ...] = ("fomc", "cpi")

_FOLDER = Path(__file__).resolve().parents[2] / "config" / "backtest"
CALENDARS = (
    _FOLDER / "macro_calendar_2009_2019.yaml",
    _FOLDER / "macro_calendar_2020_2026.yaml",
)

_STRICT = ConfigDict(extra="forbid", frozen=True)


class UnscheduledFed(BaseModel):
    """A Fed call or decision outside the published schedule."""

    model_config = _STRICT

    date: dt.date
    what: str
    statement: dt.date | None = None


class MovedDate(BaseModel):
    """An event whose published date changed: *was* stood until the end of *announced*."""

    model_config = _STRICT

    kind: EventKind
    was: dt.date
    now: dt.date
    announced: dt.date


class EventDays(BaseModel):
    """Scheduled days, ascending, with later changes of the schedule."""

    model_config = _STRICT

    fomc: tuple[dt.date, ...]
    cpi: tuple[dt.date, ...]
    nfp: tuple[dt.date, ...] = ()
    fomc_unscheduled: tuple[UnscheduledFed, ...] = ()
    moved: tuple[MovedDate, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        for kind, days in (("fomc", self.fomc), ("cpi", self.cpi)):
            if list(days) != sorted(set(days)):
                msg = f"{kind}: dates must ascend without repeats"
                raise ValueError(msg)
        for m in self.moved:
            days = self.actual(m.kind)
            if m.now not in days or m.was in days:
                msg = f"{m.kind} moved from {m.was} to {m.now}: list the new date only"
                raise ValueError(msg)
        both = {u.date for u in self.fomc_unscheduled} & set(self.fomc)
        if both:
            msg = f"fomc: {sorted(both)} listed as scheduled and as unscheduled"
            raise ValueError(msg)
        return self

    def actual(self, kind: EventKind) -> tuple[dt.date, ...]:
        """The scheduled events on the days they took place."""
        return self.fomc if kind == "fomc" else self.cpi

    def known(self, kind: EventKind, day: dt.date) -> tuple[dt.date, ...]:
        """The published schedule as it stood on *day*."""
        days = set(self.actual(kind))
        for m in self.moved:
            if m.kind == kind and day <= m.announced:
                days = (days - {m.now}) | {m.was}
        return tuple(sorted(days))


def load_event_days(paths: tuple[Path, ...] = CALENDARS) -> EventDays:
    """The files of *paths*, oldest first, as one calendar."""
    files = [EventDays.model_validate(safe_load(p.read_text())) for p in paths]
    return EventDays(
        fomc=tuple(d for f in files for d in f.fomc),
        cpi=tuple(d for f in files for d in f.cpi),
        nfp=tuple(d for f in files for d in f.nfp),
        fomc_unscheduled=tuple(u for f in files for u in f.fomc_unscheduled),
        moved=tuple(m for f in files for m in f.moved),
    )
