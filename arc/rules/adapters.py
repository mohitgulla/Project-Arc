"""The backtest and live callers of :func:`arc.rules.evaluate.decide` (E31.1, D146).

Neither holds rule logic. They differ only in where the time, the fire history and the
report of an unusable exit input come from.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from arc.rules.alerts import report_exit_inputs
from arc.rules.evaluate import Decision, Outcome, decide
from arc.utils.calendar import session_close

if TYPE_CHECKING:
    import datetime as dt
    import sqlite3
    from collections.abc import Sequence

    from arc.monitoring.alerts import OpsNotifier
    from arc.rules.inputs import RawInputs
    from arc.rules.models import RuleBook

__all__ = ["BacktestRules", "LiveRules"]


class BacktestRules:
    """Evaluates at each session's close and remembers its own fires for one simulation."""

    def __init__(self, book: RuleBook) -> None:
        self.book = book
        self._fires: defaultdict[tuple[str, str], list[dt.datetime]] = defaultdict(list)

    def decide(self, name: str, raw: RawInputs, day: dt.date, *, subject: str) -> Decision:
        fires = self._fires[name, subject]
        d = decide(self.book, name, raw, now=session_close(day), fires=fires, subject=subject)
        if d.outcome is Outcome.FIRE:
            fires.append(d.at)
        return d


class LiveRules:
    """Evaluates at *now*. The caller stores fires, so a restart cannot repeat one.

    An exit rule with an unusable input is journaled and alerted here, not left to the caller.
    """

    def __init__(self, book: RuleBook, conn: sqlite3.Connection, notifier: OpsNotifier) -> None:
        self.book = book
        self.conn = conn
        self.notifier = notifier

    def decide(
        self,
        name: str,
        raw: RawInputs,
        now: dt.datetime,
        *,
        subject: str,
        fires: Sequence[dt.datetime],
    ) -> Decision:
        d = decide(self.book, name, raw, now=now, fires=fires, subject=subject)
        report_exit_inputs(self.conn, d, self.notifier)
        return d
