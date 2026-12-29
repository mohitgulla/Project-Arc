"""Live-only hard caps and kill-switch expectations (E29.5, D142): ``config/live.yaml``.

``ARC_ENV=live`` trades the Robinhood MCP account under these limits on top of every
paper rule. Paper never reads them. Values are the owner's decisions of 2026-12-24
(PLAN D142, option B); each key is tunable from the D26 registry (``live.*``) but
never past the code ceilings below, which the model enforces on load and on every
override (an override past a ceiling fails validation and is ignored).

* ``per_trade_max_loss`` — dollars of worst-case max loss one live open may carry
  (sizing clamps to it; the gate rule ``live_per_trade_max_loss`` rejects above it).
* ``max_open_positions`` / ``max_opens_per_day`` / ``max_contracts`` — counts.
  ``max_contracts`` is the absolute live contract cap; the D70 cap
  (``live_max_contracts_until_gate``) still applies on top until the live
  scorecard gate is met, so the effective cap is the smaller one.
* ``daily_loss_halt_pct`` — the live daily-loss halt (``>=``, of start-of-day
  equity). Paper keeps ``ArcSettings.daily_loss_halt_pct``.
* ``equity_floor`` — below it new opens are blocked (closes never are).
* ``expect_trade_approvals`` — the Robinhood "Trade approvals" setting the current
  E29.9 stage expects (``human_must_approve_trades``); a mismatch halts opens.
* ``approval_wait_seconds`` — how long an order may wait for the owner's in-app
  approval before Arc declines it (E29.4b); never past the proposal's own expiry.
* ``account_equity_reference`` — the starting balance the caps were sized on
  (informational: reports and the OPS runbook).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field

from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "DEFAULT_APPROVAL_WAIT_SECONDS",
    "DEFAULT_LIVE_LIMITS_PATH",
    "HARD_LIMITS",
    "LiveLimits",
    "load_live_limits",
]

DEFAULT_LIVE_LIMITS_PATH = Path(__file__).resolve().parent.parent / "config" / "live.yaml"

DEFAULT_APPROVAL_WAIT_SECONDS = 900

#: Code ceilings (floors for ``equity_floor``): no file edit or registry override
#: may go past them. Pinned by tests and mirrored in the registry's hard ceilings.
HARD_LIMITS: dict[str, Decimal] = {
    "per_trade_max_loss": Decimal(1000),
    "max_open_positions": Decimal(6),
    "max_opens_per_day": Decimal(5),
    "max_contracts": Decimal(5),
    "daily_loss_halt_pct": Decimal("0.20"),
    "equity_floor": Decimal(1000),  # a floor: lower is riskier
}


class LiveLimits(BaseModel):
    """``config/live.yaml`` (see the module doc). Frozen; bounds = the hard limits."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    per_trade_max_loss: Annotated[Decimal, Field(gt=0, le=HARD_LIMITS["per_trade_max_loss"])]
    max_open_positions: Annotated[int, Field(ge=1, le=int(HARD_LIMITS["max_open_positions"]))]
    max_opens_per_day: Annotated[int, Field(ge=1, le=int(HARD_LIMITS["max_opens_per_day"]))]
    max_contracts: Annotated[int, Field(ge=1, le=int(HARD_LIMITS["max_contracts"]))]
    daily_loss_halt_pct: Annotated[Decimal, Field(gt=0, le=HARD_LIMITS["daily_loss_halt_pct"])]
    equity_floor: Annotated[Decimal, Field(ge=HARD_LIMITS["equity_floor"])]
    expect_trade_approvals: bool = True
    approval_wait_seconds: Annotated[int, Field(ge=60, le=1200)] = DEFAULT_APPROVAL_WAIT_SECONDS
    account_equity_reference: Annotated[Decimal, Field(gt=0)] = Decimal(5000)


def _set(data: dict[str, object], path: tuple[str, ...], value: object) -> None:
    node = data
    for part in path[:-1]:
        nxt = node.setdefault(part, {})
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[path[-1]] = value


def load_live_limits(
    path: Path | str | None = None,
    *,
    overrides: Mapping[tuple[str, ...], object] | None = None,
) -> LiveLimits:
    """Load and validate ``config/live.yaml`` (or *path*), with D26 *overrides*."""
    p = Path(path) if path is not None else DEFAULT_LIVE_LIMITS_PATH
    raw = safe_load(p.read_text()) or {}
    data = dict(raw) if isinstance(raw, dict) else {}
    for key, value in (overrides or {}).items():
        _set(data, key, value)
    return LiveLimits.model_validate(data)
