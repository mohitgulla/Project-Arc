"""Input contracts for the risk-proxy gate (pydantic v2, pure data).

The gate never fetches anything. Callers (E5.2 pipeline, E6 execution) build
these snapshots from the broker, the market-data provider and the audit store,
then hand them to :func:`arc.gate.rules.evaluate`.

Units follow :mod:`arc.structures`:
  - money is ``Decimal`` dollars; option prices are per share;
  - Greeks are share-equivalents (per-share Greek x 100 x signed ratio);
    vega is per 1.00 of sigma, so vega / 100 is dollars per vol point;
  - dollar delta (D57) is share-equivalent delta x the underlying's spot, dollars;
    for debit verticals and long options the delta caps count sign(delta) x max loss
    instead (D116, E3.8; arc.gate.delta);
  - beta-weighted dollar delta (D62) is dollar delta x max(beta vs SPY, 1.0), dollars.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from arc.models import Greeks


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class AccountSnapshot(_Frozen):
    """Broker account state at evaluation time."""

    equity: Decimal = Field(..., description="Current equity (realized + unrealized), dollars")
    last_equity: Decimal = Field(
        ...,
        description=(
            "Start-of-day equity (prev close), dollars: Arc's prior-session close mark; "
            "the broker's last_equity only as fallback (E5.9b, D43). Computed outside "
            "the gate by arc.reconcile.baseline and passed in."
        ),
    )
    halted: bool = Field(False, description="Kill switch / daily halt is active (E3.3)")
    opens_halted: bool = Field(
        False,
        description=(
            "E11.4 (D73): an opens-only halt is active (halts.scope = 'opens', e.g. "
            "arc:expiry). New opens fail the halt rule; closes still pass."
        ),
    )
    settled_cash: Decimal | None = Field(
        None,
        description=(
            "Cash a cash account may spend now (D25). Built by "
            "arc.pipeline.market.settled_cash: the most conservative of Alpaca's `cash`, "
            "`non_marginable_buying_power` and `options_buying_power`, floored at 0. "
            "None = unknown, which fails the cash_settled profile check closed."
        ),
    )
    options_buying_power: Decimal | None = Field(
        None,
        description=(
            "D129: Alpaca's `options_buying_power` as reported (margin profiles). Open "
            "defined-risk spreads already reduce it by their max loss. None = unknown, "
            "which fails the margin profile's buying-power check closed."
        ),
    )
    orders_used_today: int | None = Field(
        None,
        ge=0,
        description=(
            "D32 daily options order budget: broker orders already used this ET day "
            "(arc.budget.current_budget: max(local, broker) + reserved). None = not counted, "
            "so the order_budget rule is skipped; live callers always count."
        ),
    )
    day_trades_used: int | None = Field(
        None,
        ge=0,
        description=(
            "E10.2: day trades (a structure opened and closed the same ET day) in the "
            "profile's rolling window, from arc.pipeline.market.day_trades_used. None = "
            "not counted, so the day_trades rule is skipped."
        ),
    )
    live_gate_met: bool | None = Field(
        None,
        description=(
            "D70: the live scorecard gate is met (LIVE closes on the live store, "
            "arc.approvals.live_gate). Filled by live callers; None = not live / unknown, "
            "so the live_size_cap rule caps (fail closed). Ignored in paper."
        ),
    )
    live_opens_today: int | None = Field(
        None,
        ge=0,
        description=(
            "E29.5 (D142): live open orders Arc already started this ET day "
            "(arc.pipeline.market.live_opens_today). None = not counted, which the "
            "live_max_opens_per_day rule treats as over the cap (fail closed). Live only."
        ),
    )
    as_of: dt.datetime = Field(..., description="When the snapshot was taken (tz-aware)")


class Position(_Frozen):
    """One open position, as the gate needs to see it."""

    underlying: str
    max_loss: Decimal = Field(..., ge=0, description="Total max loss of the position, dollars")
    entry_dte: int | None = Field(
        None,
        ge=0,
        description="E22.1 (D97): calendar DTE at the open (its sleeve); None = unknown, "
        "counted toward every sleeve by rule sleeve_max_positions (fail closed)",
    )


class ClosedLot(_Frozen):
    """A closed tax lot from the audit store (``tax_lots`` table)."""

    underlying: str
    closed_at: dt.datetime
    realized_pnl: Decimal

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> ClosedLot:
        """Build from a ``TaxLotRepo`` row (``ticker``, ``closed_at``, ``realized_pnl``).

        The store writes UTC ISO-8601; a naive timestamp is read as UTC.
        """
        closed_at = dt.datetime.fromisoformat(row["closed_at"])
        if closed_at.tzinfo is None:
            closed_at = closed_at.replace(tzinfo=dt.UTC)
        return cls(
            underlying=row["ticker"],
            closed_at=closed_at,
            realized_pnl=Decimal(row["realized_pnl"]),
        )


class Portfolio(_Frozen):
    """Open positions, their aggregate Greeks, and recent closed lots."""

    positions: list[Position] = Field(default_factory=list)
    greeks: Greeks = Field(default_factory=Greeks, description="Net portfolio Greeks")
    dollar_delta: Decimal = Field(
        Decimal(0),
        description=(
            "D57/D116: signed Σ over open structures of the delta-cap term, dollars: "
            "sign(Δ) × max loss for vertical_debit/long_call/long_put (D116, E3.8), "
            "else net Δ share-eq × the underlying's spot (arc.gate.delta). Built by "
            "arc.pipeline.market.build_portfolio (fails closed on a missing spot); the "
            "gate's delta cap reads this, not greeks.delta."
        ),
    )
    beta_dollar_delta: Decimal = Field(
        Decimal(0),
        description=(
            "D62/D116: the same per-structure terms as dollar_delta × β used, dollars, "
            "where β used = max(stored 1y β vs SPY, 1.0) and 1.0 when missing/stale. Built "
            "by arc.pipeline.market.build_portfolio; the gate's beta-weighted delta cap "
            "reads it."
        ),
    )
    dollar_delta_raw: Decimal = Field(
        Decimal(0),
        description=(
            "D116: Σ net Δ share-eq × spot over every structure (the pre-E3.8 unit), "
            "dollars. Display only: the gate never reads it."
        ),
    )
    beta_dollar_delta_raw: Decimal = Field(
        Decimal(0),
        description="D116: dollar_delta_raw × β used per underlying. Display only.",
    )
    reserved_max_loss: Decimal = Field(
        Decimal(0),
        ge=0,
        description=(
            "D116 (E3.7): max loss reserved by in-flight opens (approval requests still "
            "pending, open executions still working / unconfirmed, unfilled part only), "
            "dollars. Built outside the gate by arc.pipeline.market.reserved_open_max_loss; "
            "counted toward 'deployed' for the tiered per-underlying cap (arc.gate.caps)."
        ),
    )
    reserved_underlyings: tuple[str, ...] = Field(
        default=(),
        exclude=True,
        description=(
            "D131 (E28.5): underlyings of the in-flight opens behind reserved_max_loss "
            "(arc.store.execution.reserved_opens), counted as open names by rule "
            "cluster_cap. Left out of dumps (the Risk prompt's portfolio_json is unchanged)."
        ),
    )
    closed_lots: list[ClosedLot] = Field(default_factory=list)
    legs: dict[str, int] = Field(
        default_factory=dict,
        description="Held option contracts by OCC symbol: + long / − short (closing checks)",
    )
    opened_today: frozenset[str] = Field(
        default_factory=frozenset,
        description="E10.2: OCC symbols of structures opened this ET day (a close = day trade)",
    )


class Quote(_Frozen):
    """Top-of-book quote for one option contract (per-share prices)."""

    bid: Decimal = Field(..., ge=0)
    ask: Decimal = Field(..., ge=0)
    as_of: dt.datetime


class MarketTrend(_Frozen):
    """D131 (E28.2): the market reference's daily close vs its simple moving average.

    Built outside the gate (:func:`arc.pipeline.market.market_trend`) from the stored
    ``regime`` technicals of the market reference (SPY); the gate's
    ``short_premium_regime`` rule only compares the numbers.
    """

    ticker: str = Field(..., description="Market reference, e.g. 'SPY'")
    close: Decimal = Field(..., gt=0, description="Latest daily close used, dollars")
    ma: int = Field(..., ge=1, description="SMA length in sessions (regime_gate_ma)")
    sma: Decimal = Field(..., gt=0, description="Simple moving average of `ma` daily closes")
    as_of: dt.date = Field(..., description="Session date of the close (the bar date)")


class MarketSnapshot(_Frozen):
    """Quotes and calendar facts the gate checks the proposal against."""

    quotes: dict[str, Quote] = Field(
        default_factory=dict, description="Quote per leg, keyed by the leg's occ_symbol"
    )
    next_earnings: dict[str, dt.date | None] = Field(
        default_factory=dict,
        description="Next earnings date per underlying. Missing key = unknown (fails closed "
        "for short premium); None = known to have no scheduled earnings.",
    )
    underlying_spot: dict[str, Decimal] = Field(
        default_factory=dict,
        description=(
            "D57: spot per underlying, the same spot the proposal was re-priced at. The "
            "dollar-delta cap needs it: a missing or non-positive spot on an opening "
            "proposal fails closed (missing_spot)."
        ),
    )
    underlying_beta: dict[str, Decimal] = Field(
        default_factory=dict,
        description=(
            "D62: β used per underlying (already floored: max(1y β vs SPY, 1.0)), from "
            "arc.betas.store.betas_used. A missing key counts as 1.0: a missing β never "
            "fails closed."
        ),
    )
    penny_program: dict[str, bool | None] = Field(
        default_factory=dict,
        description=(
            "D66: Penny Program flag (Alpaca `ppind`) per leg, keyed by occ_symbol. A "
            "missing key or None is unknown: a single-leg order is then priced on the "
            "wider standard grid (arc.gate.ticks)."
        ),
    )
    quote_ref_time: dict[str, dt.datetime] = Field(
        default_factory=dict,
        description=(
            "E10.2d: per leg (occ_symbol), the time a replayed quote's age is measured "
            "against instead of the gate's `now`. Set only for an experiment arm's quotes "
            "replayed from the paired control chain's market tape: the paired chain's "
            "clock (its record time plus the arm's own time since the replay), so the arm "
            "judges the same snapshot at the same age control did. A missing key (every "
            "control quote, every quote the arm fetched live on a tape miss) is measured "
            "against `now` (wall clock). The account snapshot is always measured against "
            "`now`: an arm's virtual account is its own, fetched at the arm's clock."
        ),
    )
    market_trend: MarketTrend | None = Field(
        None,
        description=(
            "D131 (E28.2): the market reference's close vs SMA(regime_gate_ma) for rule "
            "short_premium_regime. None = unknown: fails closed for the blocked kinds only."
        ),
    )
    correlations: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "D131 (E28.5): 60-session daily log-return correlations for rule cluster_cap, "
            "keyed by arc.gate.rules.corr_key ('AAA|BBB', upper-case, sorted). Built outside "
            "the gate (arc.pipeline.market.cluster_correlations) from the stored "
            "`correlations` table. A missing pair counts as not correlated."
        ),
    )
