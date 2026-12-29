"""Managed-exit numbers of a re-priced structure: the input of the Net EV floors."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from arc.exits import model_exits, realized_vol_forecast

if TYPE_CHECKING:
    from arc.config import ArcSettings
    from arc.context.store import ContextSnapshot
    from arc.costs import CostModel
    from arc.exits import ExitConfig, ExitModelResult

log = structlog.get_logger(__name__)

__all__ = [
    "proposal_exit_model",
    "regime_realized_vol",
    "restrictive_check",
]


def regime_realized_vol(snapshot: ContextSnapshot, ticker: str) -> float | None:
    """Realised-vol forecast (mean HV20/HV60) from the ticker's ``regime`` entry, if any."""
    entry = snapshot.latest("regime", ticker)
    vol = entry.payload.get("vol") if entry is not None else None
    if not isinstance(vol, dict):
        return None
    return realized_vol_forecast(vol.get("hv20"), vol.get("hv60"))


def proposal_exit_model(
    priced: Any,
    exits: ExitConfig,
    r: float,
    realized_vol: float | None,
    cost: CostModel | None = None,
    exit_block: str | None = None,
) -> ExitModelResult | None:
    """E2.4 model for the re-priced proposal structure (None without spot/IV).

    *exit_block* (E22.1): the structure's sleeve exit block; ``None`` = kind policy.
    """
    st = priced.structure
    if priced.spot is None or priced.atm_iv is None or st.dte < 1:
        return None
    try:
        return model_exits(
            st,
            exits.policy_for(st.kind, exit_block),
            spot=priced.spot,
            iv=priced.atm_iv,
            r=r,
            cfg=exits.model,
            spreads=priced.leg_spreads(),
            realized_vol=realized_vol,
            cost=cost,
        )
    except ValueError as exc:  # e.g. a stop basis that does not fit this structure
        log.warning("pipeline.exit_model_failed", error=str(exc))
        return None


def restrictive_check(
    priced: Any,
    exits: ExitConfig,
    settings: ArcSettings,
    cost: CostModel | None,
    realized_vol: float | None,
) -> tuple[bool, str]:
    """D32 restrictive tier: does the re-priced structure clear the stricter floors?

    Net EV floor = ``min_net_ev_multiplier × round-trip costs`` (entry costs twice);
    PoP floor = breakeven PoP (``max_loss / (max_loss + max_gain)``) +
    ``min_pop_delta_pp``. Both on the managed (exit-policy) numbers after costs; a
    structure without a managed model fails closed.
    """
    from arc.budget.orders import RestrictiveConfig, restrictive_floors

    st = priced.structure
    model = proposal_exit_model(
        priced,
        exits,
        settings.scanner_risk_free_rate,
        realized_vol,
        cost,
        settings.exit_block_for_dte(st.dte),
    )
    floors = restrictive_floors(
        RestrictiveConfig(
            min_net_ev_multiplier=settings.order_budget_restrictive_min_net_ev_multiplier,
            min_pop_delta_pp=settings.order_budget_restrictive_min_pop_delta_pp,
        ),
        base_net_ev_floor=0.0,
        base_pop_floor=0.0,
        round_trip_cost=0.0 if model is None else 2 * model.entry_costs,
        max_loss=None if st.max_loss is None else float(st.max_loss),
        max_gain=None if st.max_gain is None else float(st.max_gain),
    )
    if model is None:
        return floors.passes(None, None)
    return floors.passes(model.managed.net_ev, model.managed.pop)
