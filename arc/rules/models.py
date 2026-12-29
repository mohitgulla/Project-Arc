"""Entry/exit rule models and the ``config/rules.yaml`` loader (E31.1, D146).

A rule is a tree of ``all`` / ``any`` groups whose leaves are comparisons of named inputs,
in the expression syntax ``config/routines.yaml`` already uses
(:mod:`arc.rules.conditions`)::

    rules:
      example_entry:
        side: entry
        description: Uptrend, and no Fed decision within two sessions
        when:
          all:
            - spy_vs_sma200_pct > 0
            - sessions_to_fomc > 2
        cooldown: 7d
        max_fires_per_session: 1
        validated_on: daily_close

Everything is checked at load: unknown fields, unknown inputs, non-numeric comparisons,
and an entry rule that reads an open structure.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from arc.rules.conditions import numeric_condition_names
from arc.rules.inputs import INPUTS, Resolution, Scope
from arc.utils.timestamps import parse_duration
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "DEFAULT_RULES_PATH",
    "AllOf",
    "AnyOf",
    "Condition",
    "Freshness",
    "Rule",
    "RuleBook",
    "Side",
    "load_rules",
]

DEFAULT_RULES_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "rules.yaml"

_FORBID = ConfigDict(extra="forbid", frozen=True)

Side = Literal["entry", "exit"]


def _duration(v: Any) -> Any:
    # ISO 8601 ("PT3M") is what a dumped model holds, such as a strategy in the engine's store.
    return parse_duration(v) if isinstance(v, str) and not v.startswith("P") else v


def _known_inputs(v: str) -> str:
    unknown = numeric_condition_names(v) - INPUTS.keys()
    if unknown:
        msg = f"unknown input {', '.join(sorted(unknown))} in {v!r}; known: {', '.join(INPUTS)}"
        raise ValueError(msg)
    return v


Duration = Annotated[dt.timedelta, BeforeValidator(_duration), Field(gt=dt.timedelta(0))]
Comparison = Annotated[str, AfterValidator(_known_inputs)]


class AllOf(BaseModel):
    """Every item must hold."""

    model_config = _FORBID

    items: tuple[Condition, ...] = Field(..., alias="all", min_length=1)


class AnyOf(BaseModel):
    """At least one item must hold."""

    model_config = _FORBID

    items: tuple[Condition, ...] = Field(..., alias="any", min_length=1)


type Condition = Comparison | AllOf | AnyOf

AllOf.model_rebuild()
AnyOf.model_rebuild()


def _leaves(node: Condition) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    else:
        for item in node.items:
            yield from _leaves(item)


class Rule(BaseModel):
    """One entry or exit rule."""

    model_config = _FORBID

    side: Side
    description: str = Field(..., min_length=1)
    when: Condition
    cooldown: Duration | None = Field(None, description="Minimum time between two fires")
    max_fires_per_session: int | None = Field(None, ge=1)
    validated_on: Resolution | None = Field(
        None, description="Data resolution of the study behind this rule; None = untested"
    )

    @property
    def inputs(self) -> tuple[str, ...]:
        """Names of the inputs the rule reads, sorted."""
        names = {n for leaf in _leaves(self.when) for n in numeric_condition_names(leaf)}
        return tuple(sorted(names))

    @model_validator(mode="after")
    def _entry_has_no_structure(self) -> Rule:
        bad = [n for n in self.inputs if INPUTS[n].scope is Scope.STRUCTURE]
        if self.side == "entry" and bad:
            msg = f"an entry rule has no open structure to read {', '.join(bad)} from"
            raise ValueError(msg)
        return self


class Freshness(BaseModel):
    """How old an input may be before it counts as stale."""

    model_config = _FORBID

    daily_close_sessions: int = Field(
        ..., ge=0, description="Sessions a daily close may lag the last completed session"
    )
    minute_1: Duration
    quote: Duration


class RuleBook(BaseModel):
    """``config/rules.yaml``."""

    model_config = _FORBID

    freshness: Freshness
    rules: dict[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")], Rule]


def load_rules(path: Path | str = DEFAULT_RULES_PATH) -> RuleBook:
    return RuleBook.model_validate(safe_load(Path(path).read_text()))
