"""The backtest caller of :func:`arc.rules.evaluate.decide` (E31.1, D146).

Apart from :mod:`arc.rules.adapters`, so research code does not reach the live alert path.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from arc.rules.evaluate import Decision, Outcome, decide
from arc.utils.calendar import session_close, session_open

if TYPE_CHECKING:
    import datetime as dt

    from arc.rules.inputs import RawInputs
    from arc.rules.models import RuleBook

__all__ = ["BacktestRules"]


class BacktestRules:
    """Evaluates at each session's close and remembers its own fires for one simulation."""

    def __init__(self, book: RuleBook) -> None:
        self.book = book
        self._fires: defaultdict[tuple[str, str], list[dt.datetime]] = defaultdict(list)

    def decide(
        self, name: str, raw: RawInputs, day: dt.date, *, subject: str, at_open: bool = False
    ) -> Decision:
        """At *day*'s close, or *at_open*: daily inputs are then the previous session's."""
        fires = self._fires[name, subject]
        now = session_open(day) if at_open else session_close(day)
        d = decide(self.book, name, raw, now=now, fires=fires, subject=subject)
        if d.outcome is Outcome.FIRE:
            fires.append(d.at)
        return d
