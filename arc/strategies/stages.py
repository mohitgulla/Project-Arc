"""``config/strategy_stages.yaml``: which versions run, at which stage and with which limits.

Only the owner changes this file, by approving the PR. Each line names the **hash** he
approved, so it is also the register of versions: a file whose content no longer has that hash
does not run, in the engine or in a backtest.

A problem with one version refuses that version, not the others: a typo in one strategy must
not stop another one's exits.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from yaml import YAMLError

from arc.engine_store.models import Stage
from arc.strategies.files import STRATEGIES_DIR, StrategyFile, load_strategy
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

__all__ = [
    "ACCOUNT_USD",
    "MAX_LOSS_USD",
    "MAX_OPEN",
    "STAGES_FILE",
    "Registry",
    "StageLine",
    "StrategyRefusedError",
    "check_hash",
    "load_registry",
    "load_stages",
    "parse_stages",
]

STAGES_FILE = STRATEGIES_DIR.parent / "strategy_stages.yaml"

#: Ceilings (D200, D205). The file may set less, never more, and the gate reads both.
#: ``MAX_OPEN`` counts full-size spreads. Live goes to 2 only when the owner decides it.
MAX_OPEN = {Stage.SHADOW: 4, Stage.PAPER: 2, Stage.LIVE: 1}
MAX_LOSS_USD = 500.0
ACCOUNT_USD = 5000.0
_ACCOUNT = {Stage.SHADOW: "none", Stage.PAPER: "alpaca-paper", Stage.LIVE: "robinhood"}

_FORBID = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
_Label = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*\.v[1-9]\d*$")]


class StrategyRefusedError(ValueError):
    """This strategy version may not run."""


class Approval(BaseModel):
    model_config = _FORBID

    by: str = Field(..., min_length=1, description="Who, and where: the card, thread or PR")
    at: AwareDatetime


class Limits(BaseModel):
    model_config = _FORBID

    account_usd: float = Field(
        ..., gt=0.0, le=ACCOUNT_USD, description="The basis of the gate's limits and the results"
    )
    max_loss_per_trade_usd: float = Field(..., gt=0.0, le=MAX_LOSS_USD)
    max_open: int = Field(..., ge=1, description="Open spreads, whatever their weight")


class StageLine(BaseModel):
    model_config = _FORBID

    hash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    stage: Stage
    account: Literal["none", "alpaca-paper", "robinhood"]
    limits: Limits
    approval: Approval | None = Field(None, description="Needed above shadow")

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.account != _ACCOUNT[self.stage]:
            msg = f"stage {self.stage.value} uses account {_ACCOUNT[self.stage]!r}"
            raise ValueError(msg)
        if self.stage is not Stage.SHADOW and self.approval is None:
            msg = f"stage {self.stage.value} needs the owner's approval"
            raise ValueError(msg)
        return self


class _Stages(BaseModel):
    model_config = _FORBID

    strategies: dict[_Label, StageLine]

    @model_validator(mode="after")
    def _one_at_a_time(self) -> Self:
        for stage in (Stage.PAPER, Stage.LIVE):
            many = [k for k, v in self.strategies.items() if v.stage is stage]
            if len(many) > 1:
                msg = f"one strategy at a time trades at stage {stage.value}, got {many}"
                raise ValueError(msg)
        return self


class Registry(BaseModel):
    """The versions that may run, and why each other one may not."""

    model_config = ConfigDict(frozen=True)

    ready: dict[str, tuple[StrategyFile, StageLine]]
    refused: dict[str, str]


def parse_stages(data: str | bytes) -> dict[str, StageLine]:
    return _Stages.model_validate(safe_load(data)).strategies


def load_stages(path: Path = STAGES_FILE) -> dict[str, StageLine]:
    return parse_stages(path.read_bytes())


def check_hash(strategy: StrategyFile, stages: Mapping[str, StageLine]) -> StageLine | None:
    """The version's line, ``None`` when it has none yet, or a refusal when the file changed."""
    line = stages.get(strategy.label)
    if line is not None and line.hash != strategy.hash:
        msg = (
            f"{strategy.label} is registered as {line.hash[:12]}, the file is "
            f"{strategy.hash[:12]}: a changed strategy needs a new version"
        )
        raise StrategyRefusedError(msg)
    return line


def _check_limits(strategy: StrategyFile, line: StageLine) -> None:
    if strategy.weight != 1.0 and line.stage is not Stage.SHADOW:
        msg = f"weight {strategy.weight:g} exists only in shadow"
        raise StrategyRefusedError(msg)
    cap = MAX_OPEN[line.stage]
    if line.limits.max_open * strategy.weight > cap + 1e-9:
        msg = f"max_open {line.limits.max_open} is above {cap} full-size spreads"
        raise StrategyRefusedError(msg)


def load_registry(folder: Path = STRATEGIES_DIR, stages_file: Path = STAGES_FILE) -> Registry:
    """Every version named in the stages file, checked against the hash approved there."""
    ready: dict[str, tuple[StrategyFile, StageLine]] = {}
    refused: dict[str, str] = {}
    stages = load_stages(stages_file)
    for label, line in stages.items():
        try:
            strategy = load_strategy(folder / f"{label}.yaml")
            check_hash(strategy, stages)
            _check_limits(strategy, line)
        except (OSError, ValueError, YAMLError) as exc:  # pydantic's errors are ValueErrors
            refused[label] = str(exc)
        else:
            ready[label] = (strategy, line)
    return Registry(ready=ready, refused=refused)
