"""Journal and alert an exit rule that cannot read one of its inputs (E31.1, D146).

One journal row and one ops alert per rule and structure when the problem starts, and one
"readable again" post when it ends, however often the rule is evaluated in between.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from arc.monitoring.store import AlertRepo
from arc.store.decisions import insert_decision

if TYPE_CHECKING:
    import sqlite3

    from arc.rules.evaluate import Decision

__all__ = ["ALERT_KIND", "Notifier", "report_exit_inputs"]

ALERT_KIND = "exit_rule_input"


class Notifier(Protocol):
    """Where the alert goes (:class:`arc.monitoring.alerts.OpsNotifier` satisfies it)."""

    def post(self, text: str, thread_ts: str | None = None) -> str | None: ...


def report_exit_inputs(conn: sqlite3.Connection, d: Decision, notifier: Notifier) -> None:
    """Record a change in whether exit decision *d* could read all its inputs."""
    if d.side != "exit":
        return
    repo = AlertRepo(conn)
    key = f"{ALERT_KIND}:{d.rule}:{d.subject}"
    is_open = repo.open_for(key) is not None
    where = f"exit rule `{d.rule}` on {d.subject}"
    if not d.unusable:
        if is_open:
            repo.resolve(key, at=d.at)
            notifier.post(f":white_check_mark: [Ops] {where}: inputs readable again")
        return
    if is_open:
        return
    bad = ", ".join(f"{i.name} {i.status}" for i in d.unusable)
    message = f"{where}: {bad}; result {d.outcome}"
    # AlertRepo.open commits, so the journal row and the alert land together.
    insert_decision(
        conn,
        persona="system",
        stage="exit",
        subject=d.subject,
        choice="noted",
        reason_code="exit:rule_input",
        reason_text=message,
        at=d.at,
        payload=d.model_dump(mode="json"),
    )
    alert = repo.open(key, ALERT_KIND, message, at=d.at)
    ts = notifier.post(f":warning: [Ops] {message}")
    if ts:
        repo.set_posted([alert.id], ts)
