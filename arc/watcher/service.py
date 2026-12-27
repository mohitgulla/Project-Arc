"""The watcher's loop: bars and leg quotes in, rule state changes out (E31.2, D146).

* A new, fresh bar evaluates every entry rule for its symbol. A leg poll evaluates every
  exit rule for each open structure.
* A row is written only when a rule's state changes for a subject, or it triggers. States
  and fires are read back from the store, so a restart carries on where it stopped.
* A rule with no cooldown or session limit triggers once each time its conditions turn true;
  a gap of unknown data in between does not count as turning false.
* Old bars mean unknown: entry rules get one ``silence`` row and Ops one alert.

One thread. A slow REST read delays the next bar, which waits in the socket.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from arc.monitoring.store import AlertRepo, HeartbeatRepo
from arc.rules.adapters import LiveRules
from arc.rules.alerts import ALERT_KIND as EXIT_INPUT
from arc.rules.evaluate import Decision, InputStatus, Outcome, decide
from arc.rules.inputs import INPUTS, Scope
from arc.utils.calendar import ET, is_session, session_close, session_open
from arc.watcher.store import RuleEvent, RuleEventRepo, Wake

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

    from arc.monitoring.alerts import OpsNotifier
    from arc.monitoring.store import HeartbeatStatus
    from arc.rules.inputs import RawInputs
    from arc.rules.models import Rule, RuleBook
    from arc.watcher.config import WatcherConfig
    from arc.watcher.feed import Bar, BarFeed
    from arc.watcher.inputs import LiveInputs

__all__ = ["COMPONENT", "Watcher", "session_window"]

log = structlog.get_logger(__name__)

COMPONENT = "watcher"
BARS_ALERT = "watcher_bars"
ENTRY_INPUT = "watcher_input"
#: A bar that ends further ahead of our clock than this is bad data, not clock skew.
MAX_AHEAD = dt.timedelta(seconds=5)
SILENCE_STATE = (("bars", InputStatus.STALE.value),)


def session_window(now: dt.datetime, lead: dt.timedelta) -> tuple[dt.datetime, dt.datetime] | None:
    """``(open, close)`` when *now* is between *lead* before the open and the close."""
    day = now.astimezone(ET).date()
    if not is_session(day) or not session_open(day) - lead <= now < session_close(day):
        return None
    return session_open(day), session_close(day)


@dataclass
class SymbolStats:
    """One symbol's bars since this process started."""

    last_end: dt.datetime | None = None
    counts: dict[str, int] = field(
        default_factory=lambda: {"bars": 0, "duplicate": 0, "late": 0, "ahead": 0}
    )
    delays: list[float] = field(default_factory=list)  # bar end -> received, seconds

    def accept(self, bar: Bar) -> bool:
        """Count *bar*; True when it is the newest so far."""
        if bar.end > bar.received_at + MAX_AHEAD:
            kind = "ahead"
        elif self.last_end is not None and bar.end <= self.last_end:
            kind = "duplicate" if bar.end == self.last_end else "late"
        else:
            kind = "bars"
            self.last_end = bar.end
            self.delays.append((bar.received_at - bar.end).total_seconds())
        self.counts[kind] += 1
        return kind == "bars"


def _spread(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    v = sorted(values)
    return {
        "n": len(v),
        "p50": round(v[len(v) // 2], 3),
        "p95": round(v[int(len(v) * 0.95)], 3),
        "max": round(v[-1], 3),
    }


class Watcher:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: WatcherConfig,
        book: RuleBook,
        *,
        feed: BarFeed,
        inputs: LiveInputs,
        notifier: OpsNotifier,
        clock: Callable[[], dt.datetime],
        run_id: str,
    ) -> None:
        now = clock()
        window = session_window(now, cfg.start_before_open)
        if window is None:
            msg = f"{now.isoformat()} is outside the watcher's session window"
            raise ValueError(msg)
        self.open_at, self.close_at = window
        self.session = self.open_at.astimezone(ET).date()
        self.conn = conn
        self.cfg = cfg
        self.book = book
        self.probes = cfg.probe_book(book)
        self.feed = feed
        self.inputs = inputs
        self.notifier = notifier
        self.clock = clock
        self.run_id = run_id
        self.live = LiveRules(book, conn, notifier)
        self.events = RuleEventRepo(conn)
        self.alerts = AlertRepo(conn)
        self.stats = {s: SymbolStats() for s in cfg.symbols}
        self.quote_ages: list[float] = []
        self.structure_ids: set[str] = set()
        self.evaluations = 0
        self.stopping: str | None = None
        self._baseline = max(self.open_at, now)  # bars are due from here
        self._due: dict[str, dt.datetime] = {}

    # -- loop --------------------------------------------------------------------

    def run(self) -> None:
        """Until the close, or :meth:`stop`."""
        reason = "error"
        try:
            while self.stopping is None and self.clock() < self.close_at:
                self.step()
            reason = self.stopping or "session closed"
        finally:
            self.feed.close()
            self.heartbeat(self.clock(), stopped=reason)
        if self.stopping is None:
            self._condition(
                BARS_ALERT,
                BARS_ALERT,
                failing=None,
                cleared="trigger watcher: session over; bars were still missing at the close",
                now=self.clock(),
            )

    def stop(self, reason: str) -> None:
        self.stopping = reason

    def step(self) -> None:
        now = self.clock()
        if self._is_due("inputs", self.cfg.inputs_every, now):
            self.inputs.refresh(now)
        for bar in self.feed.poll(self.cfg.poll.total_seconds()):
            self.on_bar(bar)
        now = self.clock()
        if self.open_at <= now < self.close_at:
            if self._is_due("legs", self.cfg.legs_every, now):
                self.poll_legs()
            self.check_silence(self.clock())
        if self._is_due("heartbeat", self.cfg.heartbeat_every, now):
            self.heartbeat(now)

    def _is_due(self, name: str, every: dt.timedelta, now: dt.datetime) -> bool:
        if name in self._due and now < self._due[name]:
            return False
        self._due[name] = now + every
        return True

    # -- wake-ups ----------------------------------------------------------------

    def on_bar(self, bar: Bar) -> None:
        stats = self.stats.get(bar.symbol)
        if stats is None or not stats.accept(bar):
            return
        now = self.clock()
        fresh = now - bar.end <= self.book.freshness.minute_1
        if not fresh or bar.end <= self.open_at or now >= self.close_at:
            return
        raw = self.inputs.raw(bar.symbol)
        for name, rule, probe in self._rules("entry"):
            d = self._evaluate(
                name,
                rule,
                raw,
                probe=probe,
                subject=bar.symbol,
                wake="bar",
                data_at=bar.end,
                received_at=bar.received_at,
            )
            if not probe:
                self._report_entry_inputs(d)

    def poll_legs(self) -> None:
        structures = self.inputs.structures()
        received = self.clock()
        self.structure_ids = {s.id for s in structures}
        self._close_orphans(received)
        for s in structures:
            if s.quoted_at is not None:
                self.quote_ages.append((received - s.quoted_at).total_seconds())
            raw = self.inputs.raw(s.ticker, s.state)
            for name, rule, probe in self._rules("exit"):
                self._evaluate(
                    name,
                    rule,
                    raw,
                    probe=probe,
                    subject=s.id,
                    wake="legs",
                    data_at=s.quoted_at,
                    received_at=received,
                )

    def stale_symbols(self, now: dt.datetime) -> list[str]:
        """Symbols whose newest bar is older than the 1-minute freshness limit."""
        limit = self.book.freshness.minute_1
        return [
            s
            for s, st in self.stats.items()
            if now - max(st.last_end or self._baseline, self._baseline) > limit
        ]

    def check_silence(self, now: dt.datetime) -> None:
        stale = self.stale_symbols(now)
        for symbol in stale:
            for name, rule, probe in self._rules("entry"):
                self._record(
                    RuleEvent(
                        run_id=self.run_id,
                        session=self.session,
                        rule=name,
                        side=rule.side,
                        probe=probe,
                        subject=symbol,
                        outcome=Outcome.UNKNOWN,
                        unusable=SILENCE_STATE,
                        wake="silence",
                        data_at=self.stats[symbol].last_end,
                        detected_at=now,
                    )
                )
        failing = None
        if stale:
            limit = int(self.book.freshness.minute_1.total_seconds())
            failing = (
                f"trigger watcher: no 1-minute bar for {', '.join(stale)} in {limit}s; entry "
                f"rules read unknown (last feed error: {self.feed.last_error or 'none'})"
            )
        self._condition(
            BARS_ALERT,
            BARS_ALERT,
            failing=failing,
            cleared="trigger watcher: 1-minute bars arriving again",
            now=now,
        )
        since = self.feed.connected_at
        if since is not None:
            newest = [st.last_end for st in self.stats.values() if st.last_end is not None]
            if now - max([since, self._baseline, *newest]) > self.cfg.silence_after:
                self.feed.drop("silence: connected but no bars")

    # -- evaluation --------------------------------------------------------------

    def _rules(self, side: str) -> list[tuple[str, Rule, bool]]:
        return [
            (name, rule, probe)
            for book, probe in ((self.book, False), (self.probes, True))
            for name, rule in book.rules.items()
            if rule.side == side
        ]

    def _evaluate(
        self,
        name: str,
        rule: Rule,
        raw: RawInputs,
        *,
        probe: bool,
        subject: str,
        wake: Wake,
        data_at: dt.datetime | None,
        received_at: dt.datetime,
    ) -> Decision:
        now = self.clock()
        fires = self.events.fires(name, subject)
        if probe:  # probes raise no alerts
            d = decide(self.probes, name, raw, now=now, fires=fires, subject=subject)
        else:
            d = self.live.decide(name, raw, now, subject=subject, fires=fires)
        self.evaluations += 1
        triggered = d.outcome is Outcome.FIRE
        if triggered and rule.cooldown is None and rule.max_fires_per_session is None:
            before = self.events.latest(name, subject, self.session, known=True)
            triggered = before is None or before.outcome is not Outcome.FIRE
        self._record(
            RuleEvent(
                run_id=self.run_id,
                session=self.session,
                rule=name,
                side=rule.side,
                probe=probe,
                subject=subject,
                outcome=d.outcome,
                held_by=d.held_by,
                unusable=tuple((i.name, i.status.value) for i in d.unusable),
                triggered=triggered,
                wake=wake,
                data_at=data_at,
                received_at=received_at,
                detected_at=now,
                decision=d,
            )
        )
        return d

    def _record(self, e: RuleEvent) -> None:
        last = self.events.latest(e.rule, e.subject, self.session)
        if not e.triggered and last is not None and last.state == e.state:
            return
        self.events.add(e)
        log.info(
            "watcher.rule_event",
            rule=e.rule,
            subject=e.subject,
            outcome=e.outcome.value,
            triggered=e.triggered,
            probe=e.probe,
            wake=e.wake,
            unusable=e.unusable,
        )

    # -- alerts ------------------------------------------------------------------

    def _condition(
        self, key: str, kind: str, *, failing: str | None, cleared: str, now: dt.datetime
    ) -> None:
        """Post once when a condition starts and once when it ends."""
        is_open = self.alerts.open_for(key) is not None
        if failing is not None and not is_open:
            alert = self.alerts.open(
                key, kind, failing, at=now, correlation={"watcher_run": self.run_id}
            )
            ts = self.notifier.post(f":warning: [Ops] {failing}")
            if ts:
                self.alerts.set_posted([alert.id], ts)
        elif failing is None and is_open:
            self.alerts.resolve(key, at=now)
            self.notifier.post(f":white_check_mark: [Ops] {cleared}")

    def _report_entry_inputs(self, d: Decision) -> None:
        """One alert per unusable input, not per rule: an entry rule cannot fire without it."""
        for i in d.inputs:
            subject = "market" if INPUTS[i.name].scope is Scope.MARKET else d.subject
            what = f"trigger watcher: entry input `{i.name}` ({subject})"
            self._condition(
                f"{ENTRY_INPUT}:{i.name}:{subject}",
                ENTRY_INPUT,
                failing=None if i.status is InputStatus.OK else f"{what} is {i.status}",
                cleared=f"{what} is usable again",
                now=d.at,
            )

    def _close_orphans(self, now: dt.datetime) -> None:
        """Resolve input alerts nothing will re-check: the structure closed or the rule went."""
        entry_inputs = {n for r in self.book.rules.values() if r.side == "entry" for n in r.inputs}
        for a in self.alerts.open_alerts():
            if a.kind == EXIT_INPUT:
                _, rule, subject = a.key.split(":", 2)
                live = subject in self.structure_ids and rule in self.book.rules
            elif a.kind == ENTRY_INPUT:
                _, name, subject = a.key.split(":", 2)
                live = name in entry_inputs and (subject == "market" or subject in self.stats)
            else:
                continue
            if not live:
                self.alerts.resolve(a.key, at=now)
                log.info("watcher.alert_closed", key=a.key)

    # -- heartbeat ---------------------------------------------------------------

    def heartbeat(self, now: dt.datetime, *, stopped: str | None = None) -> None:
        in_session = self.open_at <= now < self.close_at
        stale = self.stale_symbols(now) if in_session else []
        status: HeartbeatStatus = "ok"
        if stopped == "error":
            status = "failed"
        elif stale or (in_session and not self.feed.connected and stopped is None):
            status = "degraded"
        mine = [e for e in self.events.of_session(self.session) if e.run_id == self.run_id]
        detail: dict[str, Any] = {
            "connected": self.feed.connected,
            "connects": self.feed.connects,
            "last_error": self.feed.last_error,
            "stale": stale,
            "symbols": {
                s: {
                    **st.counts,
                    "last_bar_end": st.last_end.isoformat() if st.last_end else None,
                    "delay_s": _spread(st.delays),
                }
                for s, st in self.stats.items()
            },
            "structures": len(self.structure_ids),
            "leg_quote_age_s": _spread(self.quote_ages),
            "evaluations": self.evaluations,
            "events": len(mine),
            "triggers": sum(e.triggered for e in mine),
        }
        if stopped is not None:
            detail["stopped"] = stopped
        HeartbeatRepo(self.conn).record(
            COMPONENT, status, at=now, correlation={"watcher_run": self.run_id}, detail=detail
        )
