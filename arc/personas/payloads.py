"""Context payloads the personas write (D16). Kinds: :mod:`arc.context.kinds`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from arc.exits.model import ExitModelResult  # noqa: TC001 - pydantic field
from arc.models import Candidate, Proposal
from arc.personas.schemas import (
    ExitWatchItem,
    QuantOutput,
    ReconcileOutput,
    ResearchOutput,
    RiskExitVerdict,
    RiskOpenAssessment,
    RiskOutput,
    ScoutTickerCall,
)
from arc.positions.portfolio import MarketGuard  # noqa: TC001 - pydantic field

if TYPE_CHECKING:
    from arc.personas.schemas import ResearchRankedItem

__all__ = [
    "CandidatePayload",
    "ExitWatchlistPayload",
    "JournalPayload",
    "ProposalPayload",
    "PullbackWatchPayload",
    "PullbackWatchStatus",
    "RiskExitReviewPayload",
    "RiskReviewPayload",
    "ScoutCategoryPresence",
    "ScoutInputsPresence",
    "ScoutReadPayload",
    "ShortlistPayload",
    "StructuresPayload",
]

_FORBID = ConfigDict(extra="forbid")


class CandidatePayload(Candidate):
    """Candidate entry (E4.2 Scalp; v3, E13.7: also the Scout; v4, E23.2: pullback watch).

    v3 (D53/D56, text-free additions, both defaulted so v2 rows still validate):
    ``feed`` names the persona that raised it; ``origins`` are the Scout's YouTube
    channel ids (``youtube:<slug>``), validated by code against that run's briefs.
    v4 (E23.2, D98): ``origin`` (defaulted ``feed``, so v3 rows still validate) is
    ``pullback_watch`` when the Research step re-raised an anti-chase drop whose
    stretch reset (the ticker was not in the day's candidates).
    """

    model_config = _FORBID

    feed: Literal["scalp", "scout"] = "scalp"
    origins: list[str] = Field(default_factory=list, max_length=6)
    origin: Literal["feed", "pullback_watch"] = "feed"

    @field_validator("origins")
    @classmethod
    def _origin_ids(cls, v: list[str]) -> list[str]:
        for o in v:
            if not o or len(o) > 80 or any(ch.isspace() for ch in o):
                msg = f"origin must be a single id token, got {o[:60]!r}"
                raise ValueError(msg)
        return v


class ShortlistPayload(ResearchOutput):
    """Research ranked shortlist (v2, E5.7: every ranked name, exclusions, evidence).

    ``budget`` is the Quant/Risk budget (``pipeline_max_shortlist``) in force when the
    Research ran: the first ``budget`` ranked tickers get a structure; the rest stay
    on the card as "Ranked, not structured". Never shown to Research.
    """

    model_config = _FORBID

    budget: int | None = Field(None, ge=0)
    # E5.9 (D33), schema v3. All default: v2 rows still validate.
    market_guard: MarketGuard | None = Field(
        None, description="The deterministic market-conditions guard result for this run"
    )
    suppressed: list[str] = Field(
        default_factory=list,
        description="Ideas (ticker stance structure) the dedupe held back from Research",
    )
    # E13.8 (D56/D53), schema v4 (additive): the idea pool's make-up; None = a
    # pre-cutover (Scalp-only pool, full prompt) or v3 row.
    pool_counts: dict[Literal["scalp", "scout", "both", "scout_only_capped"], int] | None = Field(
        None, description="Idea pool size by feed, plus Scout-only ideas cut by the cap"
    )
    # E13.17 (D56), schema v5 (additive): the exit watchlist's hold / review counts;
    # None = a pre-cutover (deterministic exits, no watchlist) or older row.
    exit_watchlist_counts: dict[Literal["hold", "review"], int] | None = Field(
        None, description="Research's exit watchlist: positions to hold / to review"
    )
    # D128, schema v7 (additive): ideas the anti-chase / range-edge filters kept for
    # their credit structures only (the debit ones leave the Quant menu); [] = none.
    credit_only: list[str] = Field(
        default_factory=list,
        description="Tickers whose Quant menu holds credit structures only (D128)",
    )

    def budgeted(self) -> list[ResearchRankedItem]:
        """The ranked items inside the Quant/Risk budget (all of them when unset)."""
        ranked = sorted(self.shortlist, key=lambda i: i.rank)
        return ranked if self.budget is None else ranked[: self.budget]

    def over_budget(self) -> list[ResearchRankedItem]:
        ranked = sorted(self.shortlist, key=lambda i: i.rank)
        return [] if self.budget is None else ranked[self.budget :]


class StructuresPayload(QuantOutput):
    """Quant structures with analytics (v2, E5.7: every budgeted ticker accounted for).

    ``skipped`` holds the Quant's own skips plus the deterministic ones (no chain,
    account profile). ``not_structured`` = budgeted tickers with a menu that got
    neither a structure nor a reason. ``over_budget`` = ranked beyond the budget.

    v3 (E13.9, additive): a ``quant.revise`` entry sets ``revision_of`` (the
    ``risk_review`` entry id it answers) and ``kept`` (revise-requested tickers
    re-emitted unchanged); it supersedes the first ``structures`` entry.
    """

    model_config = _FORBID

    not_structured: list[str] = Field(default_factory=list)
    over_budget: list[str] = Field(default_factory=list)
    revision_of: str | None = None
    kept: list[str] = Field(default_factory=list)


class RiskReviewPayload(RiskOutput):
    """Risk persona advisory review (v2, E13.9: per-structure ``verdict``, default accept)."""

    model_config = _FORBID

    assessments: list[RiskOpenAssessment] = Field(  # type: ignore[assignment]
        ..., description="One assessment per proposed structure"
    )


class ProposalPayload(Proposal):
    """Full trade proposal (pre-gate), plus the E2.4 exit model for the card.

    ``exit_model`` is context only: it is not part of :class:`Proposal`, so it never
    enters the gate's proposal hash. ``revised`` (E13.9) marks a structure that came
    out of the ``quant.revise`` round; context only, never hashed.
    """

    model_config = _FORBID

    exit_model: ExitModelResult | None = None
    revised: bool = False
    # E13.18 (D56), schema v3: Risk's exit verdict on a research-path close (closes
    # only; context only, never hashed).
    exit_review: RiskExitVerdict | None = None


class ExitWatchlistPayload(BaseModel):
    """Research's exit watchlist (E13.17, D56); kind ``exit_watchlist``, subject ``session``.

    ``items`` are the code-validated watch items (unknown structure ids dropped, one
    per structure, a missing position defaults to ``hold``). ``inputs`` counts what
    Research had to go on, by code: stories, scout_mentions, iv_rank_known,
    earnings_known, ex_div_known. Advisory: it never creates a proposal.
    """

    model_config = _FORBID

    as_of: str
    items: list[ExitWatchItem] = Field(default_factory=list)
    positions_seen: int = Field(..., ge=0)
    missing: list[str] = Field(
        default_factory=list, description="Open structure ids Research gave no item for"
    )
    inputs: dict[str, int] = Field(default_factory=dict)
    schema_version: int = 1


PullbackWatchStatus = Literal["watching", "expired", "invalidated", "retired"]


class PullbackWatchPayload(BaseModel):
    """E23.2 (D98): an anti-chase drop kept on watch for a pullback; kind ``pullback_watch``.

    Subject ``<TICKER>:<stance>`` (one live entry per ticker and stance; supersede
    latest). Written by the Research step in the run that journals ``stretched_entry``;
    every later Research run re-checks it (:func:`arc.pipeline.pullback.rearm_verdict`).
    A watch is closed by writing a successor with ``status`` ``expired`` /
    ``invalidated`` / ``retired`` (dedupe: an open position or pending proposal on
    the ticker), so the store keeps the history. ``rearmed_at`` is set the first time
    the watch is ready (journaled ``pullback_rearmed`` once). Numbers only, plus
    Research's thesis text (<= 400 chars) for the ready line; never a gate input.
    """

    model_config = _FORBID

    ticker: str = Field(..., pattern=r"^[A-Z][A-Z0-9.]{0,9}$")
    stance: Literal["bullish", "bearish"]
    status: PullbackWatchStatus = "watching"
    dropped_at: str = Field(..., description="ISO-8601 ET time of the stretched_entry drop")
    drop_session: str = Field(..., description="YYYY-MM-DD session of the drop")
    expires_session: str = Field(..., description="YYYY-MM-DD: last session it is watched")
    research_call_id: str | None = None
    confidence: float = Field(..., ge=0.0, le=1.0, description="Research's confidence")
    price_at_drop: float | None = Field(None, description="Daily close behind the drop")
    stretch_atr_at_drop: float | None = None
    vwap_stretch_at_drop: float | None = None
    rsi14_at_drop: float | None = None
    sma20: float | None = None
    atr14: float | None = None
    thesis: str = Field("", max_length=400)
    rearmed_at: str | None = None
    closed_reason: str | None = Field(None, max_length=240)
    schema_version: int = 1


class RiskExitReviewPayload(BaseModel):
    """Risk's review of the exit cases (E13.18, D56); kind ``risk_exit_review``.

    Subject ``session``. ``verdicts`` holds one entry per reviewed case (code fills a
    missing one with ``hold``). ``unavailable`` = the Risk call failed, timed out or
    did not parse: every verdict is ``hold`` and ``quant.propose`` applies the fallback
    rules (a deterministic discretionary signal closes as today).
    """

    model_config = _FORBID

    as_of: str
    case_ids: list[str] = Field(default_factory=list, description="exit_case entry ids reviewed")
    verdicts: list[RiskExitVerdict] = Field(default_factory=list)
    unavailable: bool = False
    persona_call_id: str | None = None
    schema_version: int = 1


class JournalPayload(ReconcileOutput):
    """Auditor daily journal."""  # D56: Broker reconcile journal; schema text pinned (v1)

    model_config = _FORBID


class ScoutCategoryPresence(BaseModel):
    """Code-counted briefs of one YouTube category in a Scout run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    present: int = Field(..., ge=0)
    configured: int = Field(..., ge=0)
    missing: list[str] = Field(
        default_factory=list, description="Channel labels with no fresh brief"
    )


class ScoutInputsPresence(BaseModel):
    """What the Scout actually read, counted by code (not the LLM)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    youtube_macro: ScoutCategoryPresence
    youtube_micro: ScoutCategoryPresence
    options_daily: str | None = Field(None, description="as_of of the fresh entry; None = absent")
    vx_curve: str | None = None
    vol_term: str | None = None
    # v2 (E13.20, D58): as_of of the fresh retail_buzz entry read (None = absent / v1 row)
    retail_buzz: str | None = None


class ScoutReadPayload(BaseModel):
    """The Scout's structured daily read (E13.7, D56); ``scout_read`` kind.

    ``discovery`` is the code-screened discovery tier written this run (<=
    ``funnel.scout.max_discovery``); ``discovery_fill`` its length, alerted as
    ``coverage:scout`` below ``funnel.scout.min_discovery_alert``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(..., description="ISO time (ET) of the run")
    session: str = Field(..., description="Trading session the read is for (YYYY-MM-DD)")
    regime: str = Field(..., max_length=600)
    options_sentiment: str = Field(..., max_length=600)
    themes: list[str] = Field(default_factory=list, max_length=8)
    risks: list[str] = Field(default_factory=list, max_length=6)
    ticker_calls: list[ScoutTickerCall] = Field(default_factory=list, max_length=30)
    inputs: ScoutInputsPresence
    discovery: list[str] = Field(default_factory=list, max_length=25)
    discovery_fill: int = Field(..., ge=0)
    screened_out: dict[str, str] = Field(
        default_factory=dict, description="ticker -> why it is not in discovery"
    )
    prompt_sha: str
    model: str
