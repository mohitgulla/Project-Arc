"""The owner's stop, resume and status replies, and halt notices (E3.3, E34.4).

The policy lives in :mod:`arc.gate.halt` and the work on both databases in
:mod:`arc.engine_store.halts`; this module turns a message into a call and the result
into words.

- ``!stop opens`` and ``!stop all`` (also ``!halt``) work for anyone, from any thread.
- ``!resume`` works only for ``ARC_OWNER_SLACK_USER_ID``; anyone else gets a denial and
  every halt stays.
- Each reply says whether exits still run, and what each database now holds.
- A daily-loss auto-halt is announced in ``#arc-investor`` (E3.9: new opens only).

Slack posting is best-effort: the halt is persisted *before* anything is posted,
so a Slack failure can never leave trading un-halted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from arc.engine_store.halts import describe_halt
from arc.gate.halt import HaltScope, ResumeNotAuthorizedError
from arc.slack.commands import CommandVerb, parse_command
from arc.slack.templates import daily_loss_halt_notice, resume_denied_notice

if TYPE_CHECKING:
    import datetime as dt

    from arc.config import ArcSettings
    from arc.engine_store.halts import BothResult, BothStores
    from arc.gate.halt import HaltRecord, HaltSwitch
    from arc.gate.inputs import AccountSnapshot
    from arc.slack.client import ArcSlackClient

log = structlog.get_logger(__name__)


def handle_command(text: str, *, user: str, stores: BothStores, now: dt.datetime) -> str | None:
    """Apply a stop or resume message; return the reply, or None if it is not a command.

    ``user`` must be the Slack user id as delivered by the platform (never taken
    from message text).
    """
    cmd = parse_command(text, slack_user=user)
    if cmd is None:
        return None
    if not user:
        log.warning("halt.command_without_user", verb=cmd.verb)
    if cmd.verb is CommandVerb.RESUME:
        try:
            return resume_reply(stores.resume(actor=user, now=now), by=f"<@{user}>")
        except ResumeNotAuthorizedError:
            return resume_denied_notice(user=user or "unknown")
    scope = HaltScope.OPENS if cmd.verb is CommandVerb.STOP_OPENS else HaltScope.ALL
    reason = cmd.reason or f"manual !stop {scope.value}"
    note = ""
    if cmd.unclear:
        reason = f"unclear command, treated as !stop all: {cmd.raw_text}"
        note = "I could not read that as a known command, so I stopped everything.\n"
    result = stores.stop(actor=user or "unknown", reason=reason, scope=scope, now=now)
    return note + stop_reply(result, scope=scope, by=f"<@{user or 'unknown'}>", reason=reason)


def stop_reply(result: BothResult, *, scope: HaltScope, by: str, reason: str) -> str:
    """What was stopped, whether exits still run, and where a write failed."""
    done = [s for s in result.stores if s.changed]
    what = "opens" if scope is HaltScope.OPENS else "all"
    if not done:
        head = f"⚠️ *STOP FAILED* (`!stop {what}` by {by}): no halt was written."
    elif result.failed:
        missed = " and the ".join(s.label for s in result.failed)
        head = f"⚠️ *ONLY PARTLY STOPPED* (`!stop {what}` by {by}): the {missed} is NOT stopped."
    else:
        name = "OPENS HALTED" if scope is HaltScope.OPENS else "HALTED: EVERYTHING STOPPED"
        head = f"🛑 *{name}* by {by}"
    lines = [head, f"Reason: {reason}"]
    if done:
        where = f"In the {done[0].label} only: " if result.failed else ""
        lines.append(where + _exits_sentence(result, scope))
    for s in result.stores:
        lines.append(f"• {s.name}: " + (f"NOT STOPPED: {s.error}" if s.error else s.effect))
    lines.append("Only the owner can `!resume`.")
    return "\n".join(lines)


def _exits_sentence(result: BothResult, scope: HaltScope) -> str:
    if scope is HaltScope.ALL:
        return "New trades and exits are stopped: no new order goes out, closing orders included."
    if not result.exits_stopped:
        return "New trades are stopped. Exits still run."
    where = " and the ".join(s.label for s in result.exits_stopped)
    return (
        f"New trades are stopped. Exits do NOT run in the {where}: "
        "an earlier full stop is still active."
    )


def resume_reply(result: BothResult, *, by: str) -> str:
    """What was cleared in each database; never "resumed" while one failed or is halted."""
    count = sum(len(s.changed) for s in result.stores)
    if result.failed:
        head = f"⚠️ *NOT RESUMED* (by {by}): a database failed. What was halted there stays halted."
    elif result.blocked:
        head = f"⚠️ *NOT RESUMED* (by {by}): a new halt came in. See below."
    elif not count:
        head = f"ℹ️ Trading was not halted (`!resume` by {by})."
    else:
        head = f"✅ *RESUMED* by {by}. New trades and exits are allowed."
    lines = [head]
    for s in result.stores:
        if s.error:
            lines.append(f"• {s.name}: NOT CLEARED: {s.error}")
        elif s.state is None:
            lines.append(f"• {s.name}: {s.skipped}")
        else:
            lines.append(f"• {s.name}: cleared {len(s.changed)} halt(s); now {s.effect}")
        lines += [f"    - cleared: {describe_halt(h)}" for h in s.changed]
        lines += [f"    - ACTIVE: {describe_halt(h)}" for h in (s.state.active if s.state else [])]
    return "\n".join(lines)


def status_reply(result: BothResult) -> str:
    """Every active halt of both databases, and where the two differ."""
    lines = []
    for s in result.stores:
        if s.error:
            lines.append(f"{s.name}: UNREADABLE, treat it as halted: {s.error}")
            continue
        n = f"; {len(s.state.active)} active halt(s)" if s.state and s.state.active else ""
        lines.append(f"{s.name}: {s.effect}{n}")
        lines += [f"  {h.id}  {describe_halt(h)}" for h in (s.state.active if s.state else [])]
        lines += [f"  frozen until !resume: structure {i}: {why}" for i, why in s.frozen.items()]
    diffs = result.differences()
    if diffs:
        lines.append("The two databases differ:")
        lines += [f"  {d}" for d in diffs]
    return "\n".join(lines)


def auto_halt_on_daily_loss(
    switch: HaltSwitch,
    account: AccountSnapshot,
    config: ArcSettings,
    *,
    now: dt.datetime,
    slack: ArcSlackClient | None,
    thread_ts: str | None = None,
    ticks: int = 1,
) -> HaltRecord | None:
    """Run the daily-loss auto-halt; on a new halt, announce it in #arc-investor.

    *ticks*: consecutive breached marks, this one included (E3.9, D122: the halt
    needs ``daily_loss_confirm_ticks``). Returns the new halt, if one was raised.
    """
    record = switch.check_daily_loss(account, config, now=now, ticks=ticks)
    if record is None or slack is None:
        return record
    try:
        slack.post_investor(text=daily_loss_halt_notice(detail=record.reason), thread_ts=thread_ts)
    except Exception as exc:  # noqa: BLE001 — halt is already persisted; posting is best-effort
        log.error("halt.post_failed", halt_id=record.id, error=str(exc))
    return record
