"""The one rule evaluator, called by the backtest and the live engine (E31.1, D146).

:func:`decide` is a pure function: same arguments, same answer.

* **fire**: the conditions hold, and the cooldown and session limit allow it.
* **no_fire**: the conditions fail, or a limit holds the rule back (``held_by``).
* **unknown**: a missing, stale or future-dated input leaves the result open.

An entry rule never fires while any input it reads is unusable, even if an ``any`` branch
holds without it. An exit rule does fire in that case: a stop that is hit must not wait
for an unrelated feed. ``Decision.unusable`` names the bad inputs either way.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic reads it at runtime
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from arc.rules.conditions import all_known, any_known, evaluate_known
from arc.rules.inputs import Point, Resolution, derive, last_completed_session
from arc.rules.models import AllOf, Side
from arc.utils.calendar import ET, add_sessions, is_session, session_close, session_open
from arc.utils.timestamps import require_aware

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from arc.rules.inputs import Observation, RawInputs
    from arc.rules.models import Condition, Freshness, RuleBook

__all__ = ["Decision", "Flag", "HeldBy", "InputReading", "InputStatus", "Outcome", "decide"]


class Outcome(StrEnum):
    FIRE = "fire"
    NO_FIRE = "no_fire"
    UNKNOWN = "unknown"


class InputStatus(StrEnum):
    OK = "ok"
    MISSING = "missing"
    STALE = "stale"
    FUTURE = "future"  # dated after the evaluation time: look-ahead or clock skew


class HeldBy(StrEnum):
    COOLDOWN = "cooldown"
    SESSION_LIMIT = "max_fires_per_session"


class Flag(StrEnum):
    """Warnings; they never change the outcome."""

    NOT_VALIDATED = "not_validated"
    DAILY_RULE_INTRADAY = "daily_rule_intraday"  # validated on closes, evaluated before one


class InputReading(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    status: InputStatus
    value: float | None
    sources: tuple[Point, ...]


class Decision(BaseModel):
    """One evaluation, with everything needed to explain it later."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: str
    side: Side
    subject: str
    at: dt.datetime
    outcome: Outcome
    decided_by: tuple[str, ...]  # the comparisons that settled the conditions
    held_by: HeldBy | None = None
    inputs: tuple[InputReading, ...]
    flags: tuple[Flag, ...] = ()

    @property
    def unusable(self) -> tuple[InputReading, ...]:
        return tuple(i for i in self.inputs if i.status is not InputStatus.OK)


def _status(obs: Observation, now: dt.datetime, fresh: Freshness) -> InputStatus:
    if any(p.at > now for p in obs.sources):
        return InputStatus.FUTURE
    if obs.value is None:
        return InputStatus.MISSING
    for p in obs.sources:
        if p.resolution is Resolution.DAILY_CLOSE:
            good_until = add_sessions(p.at.astimezone(ET).date(), fresh.daily_close_sessions)
            stale = good_until < last_completed_session(now)
        else:
            limit = fresh.quote if p.resolution is Resolution.QUOTE else fresh.minute_1
            stale = now - p.at > limit
        if stale:
            return InputStatus.STALE
    return InputStatus.OK


def _settle(node: Condition, env: Mapping[str, float | None]) -> tuple[bool | None, list[str]]:
    """The node's result and the comparisons that settled it."""
    if isinstance(node, str):
        return evaluate_known(node, env), [node]
    results = [_settle(item, env) for item in node.items]
    combine = all_known if isinstance(node, AllOf) else any_known
    result = combine(r for r, _ in results)
    return result, [leaf for r, leaves in results if r is result for leaf in leaves]


def _intraday(now: dt.datetime) -> bool:
    today = now.astimezone(ET).date()
    return is_session(today) and session_open(today) <= now < session_close(today)


def decide(
    book: RuleBook,
    name: str,
    raw: RawInputs,
    *,
    now: dt.datetime,
    fires: Sequence[dt.datetime] = (),
    subject: str = "",
) -> Decision:
    """Evaluate rule *name* at *now*.

    *fires* are this rule's earlier fires for the same *subject* (an underlying or an open
    structure). A fire dated after *now* still counts, so clock skew cannot double-fire.
    """
    require_aware(now, "now")
    rule = book.rules[name]
    readings: list[InputReading] = []
    env: dict[str, float | None] = {}
    for key, obs in derive(rule.inputs, raw, now).items():
        status = _status(obs, now, book.freshness)
        env[key] = obs.value if status is InputStatus.OK else None
        readings.append(InputReading(name=key, status=status, value=obs.value, sources=obs.sources))

    result, decided_by = _settle(rule.when, env)
    held: HeldBy | None = None
    if result is None or (result and rule.side == "entry" and None in env.values()):
        outcome = Outcome.UNKNOWN
    elif result:
        today = now.astimezone(ET).date()
        in_session = sum(f.astimezone(ET).date() == today for f in fires)
        if rule.max_fires_per_session is not None and in_session >= rule.max_fires_per_session:
            held = HeldBy.SESSION_LIMIT
        elif rule.cooldown is not None and any(now - f < rule.cooldown for f in fires):
            held = HeldBy.COOLDOWN
        outcome = Outcome.NO_FIRE if held else Outcome.FIRE
    else:
        outcome = Outcome.NO_FIRE

    flags: list[Flag] = []
    if rule.validated_on is None:
        flags.append(Flag.NOT_VALIDATED)
    elif rule.validated_on is Resolution.DAILY_CLOSE and _intraday(now):
        flags.append(Flag.DAILY_RULE_INTRADAY)
    return Decision(
        rule=name,
        side=rule.side,
        subject=subject,
        at=now,
        outcome=outcome,
        decided_by=tuple(decided_by),
        held_by=held,
        inputs=tuple(readings),
        flags=tuple(flags),
    )
