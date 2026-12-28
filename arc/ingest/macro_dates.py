"""CPI and Fed dates from several sources, merged into one list (E32.3).

The event rule needs the next CPI release and the next Fed decision. Each kind has an
official page and a committed file (``config/calendar/us_macro_dates.yaml``) as backup.
:func:`reconcile` merges them; when they disagree about a date that is close, the earlier
one counts and the event records what every source said. Pure: no network, no clock.
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from arc.context.kinds import MacroEvent, SourcedDate
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["DATES_FILE", "RULE_KINDS", "MacroDates", "RuleKind", "load_macro_dates", "reconcile"]

RuleKind = Literal["fomc", "cpi"]
#: The kinds the entry rules read, with the words alerts use.
RULE_KINDS: dict[RuleKind, str] = {"fomc": "Fed decision", "cpi": "CPI release"}

DATES_FILE = Path(__file__).resolve().parents[2] / "config" / "calendar" / "us_macro_dates.yaml"
FILE_SOURCE = "config/calendar/us_macro_dates.yaml"

#: Dates from different sources this close are the same event. Two real CPI releases or Fed
#: decisions are at least 25 days apart.
SAME_EVENT = _dt.timedelta(days=14)

_FILE_EVENT: dict[RuleKind, tuple[str, str]] = {
    "fomc": ("14:00", "FOMC rate decision"),
    "cpi": ("08:30", "Consumer Price Index"),
}


class MacroDates(BaseModel):
    """The committed file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checked: _dt.date = Field(..., description="Day the lists were compared with the pages")
    fomc: tuple[_dt.date, ...] = Field(..., min_length=1)
    cpi: tuple[_dt.date, ...] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _ascending(self) -> Self:
        for kind in RULE_KINDS:
            days = self.days(kind)
            if any(b - a <= SAME_EVENT for a, b in zip(days, days[1:], strict=False)):
                msg = f"{kind}: dates must ascend, more than {SAME_EVENT.days} days apart"
                raise ValueError(msg)
        return self

    def days(self, kind: RuleKind) -> tuple[_dt.date, ...]:
        return self.fomc if kind == "fomc" else self.cpi

    def events(self, kind: RuleKind) -> list[MacroEvent]:
        time, name = _FILE_EVENT[kind]
        return [
            MacroEvent(date=d.isoformat(), time=time, kind=kind, name=name, source=FILE_SOURCE)
            for d in self.days(kind)
        ]


def load_macro_dates(path: Path = DATES_FILE) -> MacroDates:
    """The committed dates; ``ValueError`` when the file is missing or invalid."""
    try:
        return MacroDates.model_validate(safe_load(path.read_text()))
    except OSError as exc:
        msg = f"cannot read {path}: {exc}"
        raise ValueError(msg) from exc


def _day(e: MacroEvent) -> _dt.date:
    return _dt.date.fromisoformat(e.date)


def reconcile(
    sources: Sequence[Sequence[MacroEvent]], today: _dt.date, conflict_days: int
) -> list[MacroEvent]:
    """One event per real release from *sources*, in order of trust. One kind per call.

    * All agree: the most trusted source's event.
    * They disagree within *conflict_days*: the earliest date that is not past, with every
      source's date in ``dispute``. A source whose list runs past the date without having it
      also disagrees; a source whose list ends earlier says nothing.
    * They disagree further out: the most trusted source's date, no dispute yet.

    An empty source (failed fetch) is ignored. Events that are past everywhere are dropped.
    """
    listed = [s for s in sources if s]
    ends = [max(_day(e) for e in s) for s in listed]
    names = [s[0].source for s in listed]
    rows = sorted(
        ((_day(e), rank, e) for rank, s in enumerate(listed) for e in s), key=lambda r: r[:2]
    )
    groups: list[list[tuple[_dt.date, int, MacroEvent]]] = []
    for row in rows:
        if groups and row[0] - groups[-1][0][0] <= SAME_EVENT:
            groups[-1].append(row)
        else:
            groups.append([row])

    out: list[MacroEvent] = []
    for group in groups:
        ahead = [r for r in group if r[0] >= today]
        if not ahead:
            continue
        first = ahead[0]  # earliest day, then most trusted
        if first[0] > today + _dt.timedelta(days=conflict_days):
            out.append(min(ahead, key=lambda r: r[1])[2])
            continue
        said = [
            SourcedDate(source=e.source, date=e.date)
            for _, _, e in sorted(group, key=lambda r: r[1])
        ]
        present = {rank for _, rank, _ in group}
        said += [
            SourcedDate(source=names[rank], date=None)
            for rank, end in enumerate(ends)
            if rank not in present and end > first[0]
        ]
        agree = len({s.date for s in said}) == 1
        dispute = [] if agree else list(dict.fromkeys(said))
        out.append(first[2].model_copy(update={"dispute": dispute}))
    return out
