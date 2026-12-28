"""Typed portfolio-context and market-guard models (E5.9, D33). Leaf: no pipeline imports.

:class:`PortfolioContext` is the payload of the ``portfolio_context`` context kind
(:mod:`arc.context.kinds`); :class:`MarketGuard` rides on the ``shortlist`` payload.
The builders live in :mod:`arc.pipeline.portfolio_context` and
:mod:`arc.pipeline.market_guard`.
"""

from __future__ import annotations

import datetime as _dt  # noqa: TC003 - pydantic field
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from arc.journal.reasons import ReasonCode
from arc.models import Greeks, Stance
from arc.reconcile.baseline import BaselineSource  # noqa: TC001 - pydantic field

__all__ = [
    "BUCKET_DISPLAY",
    "ExpiryBucket",
    "GreekUsage",
    "MarketGuard",
    "VixReading",
    "PortfolioAccount",
    "PortfolioAggregates",
    "PortfolioContext",
    "PortfolioFlag",
    "PortfolioPosition",
    "PortfolioThesis",
    "PositionFacts",
    "bucket_display",
    "expiry_bucket",
    "relabel_buckets",
]

_FORBID = ConfigDict(extra="forbid")

PortfolioFlag = Literal[
    "over_concentrated_sector",
    "stance_skew",
    "expiry_cluster",
    "delta_near_cap",
    "beta_delta_near_cap",
    "vega_near_cap",
]
ExpiryBucket = Literal["0-7", "8-21", "22-45", "46+"]
_BUCKETS: tuple[tuple[int, ExpiryBucket], ...] = ((7, "0-7"), (21, "8-21"), (45, "22-45"))

# E3.4a (Analyst A-4): prompts show the expiry concentration buckets in weeks, never
# as day ranges next to "DTE", so a bucket label ("22-45") cannot be read back as an
# entry window. The stored ``ExpiryBucket`` values (context payloads) are unchanged.
BUCKET_DISPLAY: dict[str, str] = {"0-7": "0-1w", "8-21": "1-3w", "22-45": "3-6w", "46+": "6w+"}
_LEGACY_BUCKET = re.compile(r"(?<![\d.])(0-7|8-21|22-45|46\+)(?![\d])")


def bucket_display(label: str) -> str:
    """The week-based prompt label of an expiry bucket."""
    return BUCKET_DISPLAY.get(label, label)


def relabel_buckets(block: str) -> str:
    """Rewrite day-range bucket labels in a rendered portfolio block to week labels.

    The renderer already writes week labels; this covers blocks recorded before
    E3.4a (``persona_calls.prompt_inputs.portfolio_block``) so a replay or a carried
    block never shows ``22-45`` / ``46+`` to a persona.
    """
    return _LEGACY_BUCKET.sub(lambda m: BUCKET_DISPLAY[m.group(1)], block)


def expiry_bucket(dte: int) -> ExpiryBucket:
    """DTE -> one of four buckets (``0-7``, ``8-21``, ``22-45``, ``46+``)."""
    for upper, name in _BUCKETS:
        if dte <= upper:
            return name
    return "46+"


# ---------------------------------------------------------------------------
# Models (extra="forbid")
# ---------------------------------------------------------------------------


class PortfolioAccount(BaseModel):
    model_config = _FORBID

    equity: float
    day_pnl: float | None = Field(
        None, description="equity − prev_close (E5.9b, D43: Arc's prior-session close)"
    )
    prev_close: float | None = Field(
        None, description="Start-of-day equity day P&L is measured from (arc.reconcile.baseline)"
    )
    prev_close_source: BaselineSource | None = Field(
        None,
        description=(
            "arc_close = Arc's prior EOD mark; broker_last_equity = fallback; "
            "venue_sod = the venue's own start-of-day reading (Robinhood)"
        ),
    )
    open_pnl_total: float = Field(0.0, description="Sum of open positions' mark P&L ($)")
    cash: float
    buying_power: float
    halted: bool
    order_budget_tier: str


class PortfolioThesis(BaseModel):
    model_config = _FORBID

    research: str = Field("", description="Research's thesis when the position was proposed")
    scalp_catalyst: str | None = None
    scalp_catalyst_date: str | None = None
    scalp_stance: Stance | None = None
    scalp_confidence: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _legacy_keys(cls, data: object) -> object:
        """Payloads stored before a rename carry ``scout_*`` (D54) or ``sweep_*`` /
        ``director`` (D56) keys; they read as ``scalp_*`` / ``research``."""
        if not isinstance(data, dict):
            return data
        out: dict[object, object] = {}
        for k, v in data.items():
            key = str(k)
            for old in ("scout_", "sweep_"):
                if key.startswith(old):
                    key = f"scalp_{key[len(old) :]}"
            if key == "director":
                key = "research"
            out[key] = v
        return out


class PositionFacts(BaseModel):
    """Code-built research facts for one open position (E13.17, D56).

    Built for Research's exit watch. The last six fields come straight from the position's
    :class:`~arc.positions.evaluate.PositionReview`; the rest from the context store.
    """

    model_config = _FORBID

    iv_rank: float | None = Field(None, description="regime entry vol.iv_rank (0..1)")
    next_earnings: str | None = Field(None, description="YYYY-MM-DD; None = unknown / ETF")
    ex_dividend: str | None = Field(None, description="ex_dividend ex_date, YYYY-MM-DD")
    stories_fresh: int = Field(0, ge=0, description="active story entries naming the ticker")
    newest_story: str | None = Field(None, description="headline of the newest such story")
    newest_story_id: str | None = None
    scout_mention: Stance | None = Field(None, description="scout_read ticker call stance")
    review_signals: list[str] = Field(default_factory=list)
    theta_per_day: float | None = None
    remaining_ev: float | None = None
    remaining_ev_per_bp: float | None = None
    remaining_pop: float | None = None
    take_profit_pct: float | None = None


class PortfolioPosition(BaseModel):
    """One open structure as Research sees it (money in $ for all contracts)."""

    model_config = _FORBID

    structure_id: str
    ticker: str
    sector: str
    kind: str | None
    stance: Stance
    dte: int
    expiry_bucket: ExpiryBucket
    contracts: int
    entry_net: float = Field(..., description="Per share, + debit / − credit")
    mark_pnl_per_share: float | None = None
    mark_pnl_total: float | None = None
    pct_of_max_gain: float | None = None
    pct_of_max_loss: float | None = None
    max_loss_total: float
    max_loss_pct_equity: float
    remaining_ev: float | None = Field(None, description="$ per unit (E6.4 review)")
    greeks: Greeks = Field(default_factory=Greeks, description="Contribution, all contracts")
    thesis: PortfolioThesis = Field(default_factory=PortfolioThesis)
    exit_pending: bool = False
    signals: list[str] = Field(default_factory=list, description="Fired exit signals (kinds)")
    review_source: Literal["position_review", "computed", "none"] = "none"
    opened_at: str
    # E13.17 (D56): research facts for the exit watch (None off the exit path).
    facts: PositionFacts | None = None


class GreekUsage(BaseModel):
    """Net exposure against its gate cap. Delta (D57): net dollar delta and the dollar
    cap; vega: $ per vol point and its cap. D116 (E3.8): the delta caps count debit
    verticals / long options at sign(Δ) × max loss; ``net_raw`` keeps Σ Δ × spot."""

    model_config = _FORBID

    net: float
    cap: float
    pct_used: float | None = Field(None, description="|net| / cap; None when the cap is 0")
    net_raw: float | None = Field(
        None,
        description=(
            "D116 (delta rows only): the plain Σ Δ × spot (× β) before debit structures "
            "are counted at max loss. Display only; None for vega or when unknown."
        ),
    )


class PortfolioAggregates(BaseModel):
    model_config = _FORBID

    total_max_loss: float
    by_underlying: dict[str, float] = Field(default_factory=dict, description="share of max loss")
    by_sector: dict[str, float] = Field(default_factory=dict)
    by_stance: dict[str, float] = Field(default_factory=dict)
    by_expiry_bucket: dict[str, float] = Field(default_factory=dict)
    hhi_underlying: float = Field(0.0, description="Σ share² over underlyings (1 = one name)")
    delta: GreekUsage | None = Field(
        ...,
        description=(
            "D57: net dollar delta (Σ Δ share-eq × spot) vs the dollar cap. None = a spot "
            "is unknown (as_opened book without a stored spot): never guessed."
        ),
    )
    delta_shares: float | None = Field(
        None, description="v3 (D57): net Δ in share-equivalents (unweighted, for reference)"
    )
    beta_delta: GreekUsage | None = Field(
        None,
        description=(
            "v4 (D62): beta-weighted net dollar delta (Σ Δ × spot × max(β vs SPY, 1)) vs "
            "its cap. None = a spot is unknown (as_opened book without a stored spot)."
        ),
    )
    betas: dict[str, float] = Field(
        default_factory=dict,
        description="v4 (D62): β used per open underlying (≥ 1.0; 1.0 = missing or stale)",
    )
    vega: GreekUsage
    gamma: float
    theta: float
    greeks_source: Literal["market", "as_opened"] = "market"
    positions: int
    max_positions: int
    flags: list[PortfolioFlag] = Field(default_factory=list)
    flagged_sectors: list[str] = Field(default_factory=list)
    flagged_stances: list[str] = Field(default_factory=list)
    flagged_expiry_buckets: list[str] = Field(default_factory=list)
    at_cap_underlyings: list[str] = Field(
        default_factory=list, description="Names at the per-underlying max-loss cap"
    )


class PortfolioContext(BaseModel):
    """Research's view of the book (E5.9). ``empty`` = behave as today."""

    model_config = _FORBID

    as_of: _dt.datetime
    empty: bool
    account: PortfolioAccount
    positions: list[PortfolioPosition] = Field(default_factory=list)
    aggregates: PortfolioAggregates | None = None
    thresholds: dict[str, float] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Market-conditions guard (arc.pipeline.market_guard evaluates it)
# ---------------------------------------------------------------------------


class VixReading(BaseModel):
    model_config = _FORBID

    value: float = Field(..., gt=0)
    as_of: str
    source: Literal["vol_term", "market"]
    structure: Literal["contango", "flat", "backwardation"] | None = None


class MarketGuard(BaseModel):
    """What the guard decided and why (journaled, shown on Research card)."""

    model_config = _FORBID

    opens_allowed: bool
    reason_code: Literal["market_unclear", "market_data_missing"] | None = None
    reasons: list[str] = Field(default_factory=list)
    vix: VixReading | None = None
    regime: str | None = None
    regime_stickiness: float | None = None
    # D77 (E17.2): SPY confirmation fields from a v2 regime entry (None on v1 / old rows).
    regime_run_length: int | None = None
    regime_margin_z: float | None = None
    regime_check: Literal["confirmation", "legacy"] | None = Field(
        default=None,
        description="Which transitional test ran: v2 confirmation or the stickiness fallback",
    )
    checked: list[str] = Field(default_factory=list, description="Checks that ran")

    @property
    def code(self) -> ReasonCode | None:
        return ReasonCode(self.reason_code) if self.reason_code else None

    def summary(self) -> str:
        if self.opens_allowed:
            return "market guard: clear" + (f" (VIX {self.vix.value:.1f})" if self.vix else "")
        return f"market guard: no new opens ({'; '.join(self.reasons)})"
