"""One strategy version = one YAML file, ``config/strategies/<id>.v<n>.yaml`` (E34.6).

The file says what is traded: underlying, structure, entry window and rules, exit and cost
assumptions. It is frozen: any change is a new version, which starts again in shadow. Stage
and limits live in ``config/strategy_stages.yaml``, so a promotion does not touch the file.

**Hash.** :attr:`StrategyFile.hash` is taken over the validated content, so comments, key order
and ``5`` against ``5.0`` do not change it, and every value does. No field has a default: a
default changed in code would alter an old strategy under the same hash. A field added later
must be optional and ``None`` when absent, because ``None`` is left out of the hash.

**Not in the hash:** the fee table (``config/costs.yaml``) and the code. The CI rule covers
both (``scripts/strategy_lane_check.py``).
"""

from __future__ import annotations

import datetime as dt
import re
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from arc.rules.evaluate import Outcome
from arc.rules.models import RuleBook  # noqa: TC001 - pydantic resolves it at runtime
from arc.utils.calendar import session_close, sessions_between, weekly_entries
from arc.utils.hashing import document_hash
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "PRODUCTS",
    "STRATEGIES_DIR",
    "Benchmark",
    "EntryDays",
    "Settlement",
    "StrategyFile",
    "entry_outcome",
    "entry_sessions",
    "is_strategy",
    "load_benchmark",
    "load_strategy",
    "parse_benchmark",
    "parse_strategy",
]

STRATEGIES_DIR = Path(__file__).resolve().parents[2] / "config" / "strategies"

_FORBID = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
_REGULAR_CLOSE = dt.time(16, 0)


class Settlement(StrEnum):
    """How a product's position may end."""

    FLAT_BY = "flat_by"  # shares are delivered: always closed before expiry
    CASH_SETTLE = "cash_settle"  # no shares, no early assignment: may be held to settlement


PRODUCTS: dict[str, Settlement] = {
    "SPY": Settlement.FLAT_BY,
    "QQQ": Settlement.FLAT_BY,
    "IWM": Settlement.FLAT_BY,
    "XSP": Settlement.CASH_SETTLE,
}

EntryDays = Literal["first_session_of_week", "every_session"]


def entry_sessions(days: EntryDays, start: dt.date, end: dt.date) -> list[dt.date]:
    """The sessions in ``[start, end]`` on which a strategy may enter."""
    return sessions_between(start, end) if days == "every_session" else weekly_entries(start, end)


def _clock(v: Any) -> Any:
    # YAML reads an unquoted 15:45 as the number 945, which pydantic would take as 00:15:45.
    if isinstance(v, dt.time):
        return v
    if not isinstance(v, str) or not re.fullmatch(r"\d\d:\d\d(:00)?", v):
        msg = f'write the time in quotes, like "15:45", got {v!r}'
        raise ValueError(msg)
    return dt.time.fromisoformat(v)


class Structure(BaseModel):
    """The spread, and how far the listed strikes and expiries may be off it."""

    model_config = _FORBID

    kind: Literal["put_credit_spread"]
    short_delta: float = Field(..., gt=0.0, lt=1.0, description="|delta| of the short leg")
    width_usd: float = Field(..., gt=0.0)
    dte: int = Field(..., gt=0, description="Calendar days to expiry")
    delta_tol: float = Field(..., gt=0.0)
    dte_tol: int = Field(..., ge=0)
    max_leg_spread_pct: float = Field(..., gt=0.0, description="Per leg, quoted spread / mid")
    max_loss_usd: float = Field(..., gt=0.0, description="Per contract; a dearer trade is skipped")


class EntryWindow(BaseModel):
    model_config = _FORBID

    days: EntryDays
    at: Annotated[dt.time, BeforeValidator(_clock)] = Field(
        ..., description="ET, for a 16:00 close; as long before the bell on an early close"
    )

    @model_validator(mode="after")
    def _in_session(self) -> Self:
        if not dt.time(9, 30) <= self.at < _REGULAR_CLOSE:
            msg = f"the entry window {self.at:%H:%M} is outside the session"
            raise ValueError(msg)
        return self

    def on(self, day: dt.date) -> dt.datetime | None:
        """When entries are decided on *day*, or ``None`` when it is not an entry day."""
        if day not in entry_sessions(self.days, day, day):
            return None
        bell = dt.datetime.combine(day, _REGULAR_CLOSE)
        return session_close(day) - (bell - dt.datetime.combine(day, self.at))


class Entry(BaseModel):
    """When to enter. Every rule must fire (:func:`entry_outcome`); no rules = always."""

    model_config = _FORBID

    window: EntryWindow
    rules: RuleBook

    @model_validator(mode="after")
    def _entry_rules(self) -> Self:
        for name, rule in self.rules.rules.items():
            if rule.side != "entry":
                msg = f"{name}: only entry rules belong here"
                raise ValueError(msg)
            if rule.cooldown is not None or rule.max_fires_per_session is not None:
                msg = f"{name}: the entry window sets how often a strategy enters, not a cooldown"
                raise ValueError(msg)
        return self


class Exit(BaseModel):
    model_config = _FORBID

    close_by: Literal["session_before_expiry", "cash_settlement"]


class Costs(BaseModel):
    """Assumed fills, as a share of each leg's quoted spread away from mid."""

    model_config = _FORBID

    fill: float = Field(..., ge=0.0, le=1.0)
    stress: float = Field(..., ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.stress <= self.fill:
            msg = "the stress fill must be worse than the assumed fill"
            raise ValueError(msg)
        return self


class _Versioned(BaseModel):
    model_config = _FORBID

    id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*$")]
    version: int = Field(..., ge=1)
    description: str = Field(..., min_length=1)

    @property
    def label(self) -> str:
        return f"{self.id}.v{self.version}"

    def document(self) -> dict[str, Any]:
        """The content the hash covers. The engine's store keeps it, and it loads again."""
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)

    @property
    def hash(self) -> str:
        return document_hash(self.document())


class StrategyFile(_Versioned):
    """A version that can be backtested, shadowed and traded."""

    underlying: Literal["SPY", "QQQ", "IWM", "XSP"]
    structure: Structure
    entry: Entry
    exit: Exit
    costs: Costs
    weight: float = Field(..., gt=0.0, le=1.0, description="Contracts per entry; below 1: shadow")

    @model_validator(mode="after")
    def _settlement(self) -> Self:
        held = self.exit.close_by == "cash_settlement"
        if held and PRODUCTS[self.underlying] is not Settlement.CASH_SETTLE:
            msg = f"{self.underlying} delivers shares: it must close the session before expiry"
            raise ValueError(msg)
        return self

    @property
    def stamp(self) -> dict[str, Any]:
        """The columns every row of this version carries."""
        return {
            "strategy_id": self.id,
            "strategy_version": self.version,
            "strategy_hash": self.hash,
        }


class Benchmark(_Versioned):
    """What a strategy is compared with. It is held, never traded, so it has no stage."""

    kind: Literal["benchmark"]
    hold: tuple[Literal["SPY", "TBILL"], ...] = Field(..., min_length=1)


def is_strategy(doc: Any) -> bool:
    """Is *doc* a strategy file, rather than a benchmark or an index study?"""
    return isinstance(doc, dict) and "structure" in doc and "version" in doc


def parse_strategy(data: str | bytes, name: str) -> StrategyFile:
    """The version in *data*; *name* is its file name, which must match its id and version."""
    return _named(StrategyFile.model_validate(safe_load(data)), name)


def parse_benchmark(data: str | bytes, name: str) -> Benchmark:
    return _named(Benchmark.model_validate(safe_load(data)), name)


def load_strategy(path: Path) -> StrategyFile:
    """One file as it is. :func:`arc.strategies.stages.load_registry` also checks its hash."""
    return parse_strategy(path.read_bytes(), path.name)


def load_benchmark(path: Path) -> Benchmark:
    return parse_benchmark(path.read_bytes(), path.name)


def _named[V: _Versioned](got: V, name: str) -> V:
    if name != f"{got.label}.yaml":
        msg = f"{name} holds {got.label}: name it {got.label}.yaml"
        raise ValueError(msg)
    return got


def entry_outcome(outcomes: Iterable[Outcome]) -> Outcome:
    """What a strategy's rules say together: all must fire, and unknown is not a pass."""
    got = set(outcomes)
    if Outcome.NO_FIRE in got:
        return Outcome.NO_FIRE
    return Outcome.UNKNOWN if Outcome.UNKNOWN in got else Outcome.FIRE
