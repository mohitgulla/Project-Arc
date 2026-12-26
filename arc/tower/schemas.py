"""Response models for the control tower API (E8.7, D35).

Every response is a pydantic model with ``extra="forbid"`` and carries ``as_of``
(ET, ISO 8601). The snapshot endpoint returns :class:`arc.tower.data.TowerSnapshot`
as-is, so ``arc tower snapshot`` and the pages read the same views.
"""

from __future__ import annotations

import datetime as _dt  # noqa: TC003 - pydantic resolves field annotations at runtime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from arc.tower.catalogue import CategoryMeta, PersonaMeta  # noqa: TC001 - pydantic fields
from arc.tower.data_sleeves import SleeveMeta  # noqa: TC001 - pydantic fields
from arc.tower.scope import ArmMeta, ScopeInfo  # noqa: TC001 - pydantic fields

__all__ = [
    "REFRESH_CHOICES",
    "AppInfo",
    "Cadence",
    "EnvMeta",
    "ErrorResponse",
    "GateCaps",
    "HealthResponse",
    "MetaResponse",
]

REFRESH_CHOICES: tuple[int, ...] = (30, 60, 120)
"""Client polling intervals the Settings menu offers, seconds (TOWER_DESIGN §7)."""

STALE_FACTOR = 3
"""A number is stale once its age exceeds this many cadences of its producer (§3)."""

_STRICT = ConfigDict(extra="forbid", frozen=True)


class ErrorResponse(BaseModel):
    """Every non-2xx response: ``{error, detail, as_of}``."""

    model_config = _STRICT

    error: str = Field(description="Stable machine code, e.g. db_unavailable, not_found")
    detail: str = Field(description="Human-readable explanation")
    as_of: _dt.datetime


class HealthResponse(BaseModel):
    model_config = _STRICT

    status: Literal["ok"]
    db: str = Field(description="Audit store path, opened read-only")
    as_of: _dt.datetime
    scope: ScopeInfo = Field(default_factory=ScopeInfo, description="E15.6 (D69)")
    shared_from_control: bool = False


class AppInfo(BaseModel):
    model_config = _STRICT

    name: Literal["arc"] = "arc"
    version: str
    git_sha: str | None = None


class Cadence(BaseModel):
    """How often a producing job runs and when its output counts as stale."""

    model_config = _STRICT

    job: str
    label: str = Field(description="Human cadence, e.g. 'every 30m 09:30-16:00 ET (trading)'")
    every_s: int = Field(description="Nominal seconds between runs")
    stale_after_s: int = Field(description=f"{STALE_FACTOR} x every_s")
    window: str | None = Field(default=None, description="Intraday window (ET), if any")
    days: str | None = Field(default=None, description="daily | trading | weekdays | mon,fri…")


class GateCaps(BaseModel):
    """The gate's portfolio caps (PLAN §5), from the effective settings."""

    model_config = _STRICT

    portfolio_dollar_delta_cap_pct: float = Field(
        description="D57: |net dollar delta| cap as a fraction of equity"
    )
    portfolio_beta_delta_cap_pct: float = Field(
        description="D62: |beta-weighted net dollar delta| cap as a fraction of equity"
    )
    portfolio_vega_cap_pct: float = Field(description="|ν| cap as a fraction of equity")
    max_alloc_pct: float | None = Field(
        default=None,
        description="D116: per-underlying cap, base tier (deployed below the threshold)",
    )
    max_alloc_pct_reduced: float | None = Field(
        default=None,
        description="D116: per-underlying cap, reduced tier (deployed at/above the threshold)",
    )
    alloc_tier_threshold_pct: float | None = Field(
        default=None, description="D116: deployed max loss / equity at which the cap drops"
    )


class EnvMeta(BaseModel):
    """One store the tower can show with ``?env=`` (E29.5a, D142)."""

    model_config = _STRICT

    env: Literal["paper", "live"]
    available: bool = Field(description="True when ?env=<env> is served")
    detail: str | None = Field(default=None, description="Why it is not available")


class MetaResponse(BaseModel):
    model_config = _STRICT

    as_of: _dt.datetime
    app: AppInfo
    env: str = Field(description="Environment of the store shown (paper | live)")
    envs: list[EnvMeta] = Field(
        default_factory=list, description="E29.5a: the stores ?env= can show, paper first"
    )
    account: str | None = Field(
        default=None,
        description="E29.5a: the live account's last 4 ('••••1234') from the latest monitor "
        "run; null in paper. The full number is never served.",
    )
    account_profile: str
    config_version: int = Field(description="Latest D26 config_changes id (0 = none)")
    refresh_interval_s: int = Field(description="Default client poll interval")
    refresh_choices_s: list[int] = Field(default_factory=lambda: list(REFRESH_CHOICES))
    lookback_days: int
    cadences: dict[str, Cadence] = Field(description="monitor, broker.reconcile, tick")
    gate_caps: GateCaps
    theme_default: Literal["system", "light", "dark"] = "system"
    personas: list[PersonaMeta] = Field(
        default_factory=list,
        description="E13.14 (D56): persona catalogue (labels + emoji), from routines.yaml",
    )
    categories: list[CategoryMeta] = Field(
        default_factory=list,
        description="E13.14 (D56): the six source categories + the reference-data group",
    )
    sleeves: list[SleeveMeta] = Field(
        default_factory=list,
        description="E22.5 (D97): the profile's entry-DTE sleeves (window, slots, exit "
        "policy per kind); [] for a single-window profile",
    )
    arms: list[ArmMeta] = Field(
        default_factory=list,
        description="E15.6 (D69): experiment arms the tower can be scoped to with ?arm=<id>, "
        "running first (the default view is Production, never listed here)",
    )
    scope: ScopeInfo = Field(default_factory=ScopeInfo, description="E15.6 (D69)")
    shared_from_control: bool = False
