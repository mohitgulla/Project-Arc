"""Context kinds: every context entry's payload is validated by one of these models.

The kind registry is an immutable mapping built at import time. Cards that add a
kind later (e.g. E6.4 ``position_review``) add a line to :data:`KINDS`; unknown
kinds are rejected on write so nothing untyped reaches the store.

A model lives with the package that writes it (``arc.personas.payloads``,
``arc.positions.payloads``, ``arc.features.payloads``, ...); the source models are here.

All payload models use ``extra="forbid"`` at the top level (D16).
"""

from __future__ import annotations

import datetime as _dt  # noqa: TC003 - pydantic field types
import enum
import importlib
import json
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from arc.models import CatalystType, ChannelBrief, Stance

if TYPE_CHECKING:
    from collections.abc import Mapping

_FORBID = ConfigDict(extra="forbid")


class RawDocRefPayload(BaseModel):
    """Pointer to a stored ``raw_docs`` row (the text itself stays in raw_docs)."""

    model_config = _FORBID

    doc_id: str
    source: str
    url: str
    published_at: str = Field(..., description="ISO-8601, as stored in raw_docs")


class ChannelBriefPayload(ChannelBrief):
    """Channel brief (E4.4 ``ChannelBrief``, D14); keeps its strict/frozen config.

    TTL and supersede policy come from the channel profile (D14), passed by the
    producer on write.
    """


class NoteTopic(enum.StrEnum):
    """What a :class:`NotePayload` is about (D27)."""

    THESIS = "thesis"  # why a trade/ticker/idea (Research, Quant)
    REGIME_VIEW = "regime_view"  # market/sector regime read (Research, Scalp)
    PORTFOLIO_VIEW = "portfolio_view"  # E5.9: Research's read of the open book
    THESIS_CHECK = "thesis_check"  # E5.9: is an open position's thesis still intact?
    EXIT_WATCH = "exit_watch"  # E13.17: Research's exit watchlist read (session)
    OBSERVATION = "observation"  # informational: news theme, scan summary (Scalp)
    RISK_FLAG = "risk_flag"  # portfolio/calendar concern (Risk)
    LESSON = "lesson"  # post-trade learning (Broker reconcile / Ops)
    EXECUTION = "execution"  # fill/market-conditions note (Broker)
    OPTIONS_SENTIMENT = "options_sentiment"  # E13.13: Scout's options read
    THEME = "theme"  # E13.13: a market theme (Scout)
    DISCOVERY = "discovery"  # E13.13: discovery-tier admissions (Scout)


#: E13.13 (D56): section labels of a note, in render order (the Literal order).
NoteSectionLabel = Literal[
    "Thesis",
    "Regime",
    "Options sentiment",
    "Evidence",
    "Risks",
    "Themes",
    "Portfolio",
    "Opens",
    "Exits",
    "Execution",
    "Lesson",
    "Summary",
]
NOTE_SECTION_ORDER: tuple[str, ...] = NoteSectionLabel.__args__  # type: ignore[attr-defined]
NOTE_SECTION_MAX = 1500


class NoteSection(BaseModel):
    """One bold-labelled block of a note (E13.13): ``*Thesis:* text`` in Slack."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: NoteSectionLabel
    text: str = Field(..., min_length=1, max_length=NOTE_SECTION_MAX)


class NoteHorizon(enum.StrEnum):
    INTRADAY = "intraday"
    SESSION = "session"
    SWING = "swing"  # days-weeks
    MACRO = "macro"  # weeks+


class Evidence(BaseModel):
    """One piece of support for a note."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ref: str = Field(..., min_length=1, description="URL, context entry id, or 'metric:<name>'")
    quote: str | None = Field(None, max_length=400, description="Verbatim excerpt, if textual")


class NotePayload(BaseModel):
    """Free-form but structured persona text (D27): thesis, regime view, observation, ...

    Notes are context that other personas may read back. They are never a gate
    input and never widen :class:`~arc.models.Candidate`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    persona: Literal[
        "scalp", "scout", "research", "quant", "risk", "investor", "auditor", "broker", "ops"
    ] = Field(
        ...,
        description=(
            "Author. D54: 'scout' before the rename cutover is the Scalp (legacy rows); "
            "after it, the slow-feed Scout persona (E5.13). D56: stored v1 'sweep' / "
            "'director' notes read as 'scalp' / 'research'."
        ),
    )

    @field_validator("persona", mode="before")
    @classmethod
    def _legacy_persona(cls, v: object) -> object:
        # D56 (E13.1): v1 notes were written as 'sweep' / 'director' (arc.journal.legacy).
        return {"sweep": "scalp", "director": "research"}.get(v, v) if isinstance(v, str) else v

    topic: NoteTopic
    horizon: NoteHorizon = NoteHorizon.SESSION
    stance: Stance | None = None
    title: str = Field(..., min_length=1, max_length=120)
    # v5 (E13.13): ``body`` is legacy free text; v2-envelope writers leave it None and
    # fill ``sections`` instead (rendered by arc.context.render.render_note_text).
    body: str | None = Field(None, min_length=1, max_length=4000)
    sections: list[NoteSection] = Field(default_factory=list, max_length=8)
    confidence: float | None = Field(None, ge=0.0, le=1.0)
    tags: list[str] = Field(default_factory=list, max_length=12)
    evidence: list[Evidence] = Field(default_factory=list, max_length=20)
    about: list[str] = Field(
        default_factory=list, description="Context entry ids this note comments on"
    )
    # v3 (E13.10): code-counted facts about the run the note describes (e.g. the
    # Scalp's ``mentions`` count). v5 (E13.13): any scalar (``{"vix": 17.6}``), <= 20.
    facts: dict[str, str | float | int | bool] = Field(default_factory=dict, max_length=20)

    @model_validator(mode="after")
    def _body_or_sections(self) -> NotePayload:
        if not (self.body or "").strip() and not self.sections:
            msg = "a note needs a body or at least one section"
            raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# E4.5 (D30): story digests + options-trading data sources
# ---------------------------------------------------------------------------


class StoryEvidence(BaseModel):
    """A verbatim quote from one of the story's documents (checked against the text)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str = Field(..., min_length=1)
    quote: str = Field(..., min_length=1, max_length=300)


class StoryPayload(BaseModel):
    """Stage-1 digest of one story (a cluster of near-duplicate docs, D30).

    ``distinct_sources`` / ``source_keys`` / ``urls`` are computed by the code from
    the cluster, never by the LLM; the LLM only writes ``summary``, the catalyst and
    the evidence quotes (each quote must occur in its document or it is dropped).
    ``mode`` = ``llm`` (cheap-tier digest) or ``extractive`` (no LLM: fixtures, or
    the digest call failed).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    story_id: str = Field(..., min_length=1)
    headline: str = Field(..., max_length=300)
    category: str
    source_keys: list[str] = Field(..., min_length=1)
    distinct_sources: int = Field(..., ge=1)
    doc_ids: list[str] = Field(..., min_length=1)
    urls: list[str] = Field(..., min_length=1, max_length=50)
    first_published: str
    last_published: str
    tickers: list[str] = Field(default_factory=list, max_length=20)
    summary: str = Field(..., min_length=1, max_length=600)
    catalyst_type: CatalystType | None = None
    catalyst_date: str | None = None
    evidence: list[StoryEvidence] = Field(default_factory=list, max_length=3)
    mode: Literal["llm", "extractive"] = "llm"


class VolTermPayload(BaseModel):
    """VIX term structure (daily closes, all of day ``as_of``): feeds the regime read (E4.3).

    v2 (E32.4): FRED backs up Cboe for VIX and VIX3M; ``sources`` and ``fetched_at`` added.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(..., description="Trading date of the closes (YYYY-MM-DD)")
    vix9d: float | None = None
    vix: float = Field(..., gt=0)
    vix3m: float | None = None
    vvix: float | None = None
    ratio_3m_1m: float | None = Field(None, description="VIX3M / VIX (> 1 = contango)")
    ratio_9d_1m: float | None = Field(None, description="VIX9D / VIX (> 1 = front stress)")
    structure: Literal["contango", "flat", "backwardation"]
    source: str = "cboe"  # "cboe", "fred" or "cboe+fred"
    sources: dict[str, str] = Field(
        default_factory=dict, description="Index (vix, vix3m, ...) -> source of its close"
    )
    fetched_at: str | None = Field(None, description="ISO time (ET) of the fetch; None on v1 rows")


# E13.5 (D56): options_slow, Cboe daily market statistics + CFE VX settlements.
PcSegment = Literal["total", "index", "etp", "equity", "vix", "spx"]
OiProduct = Literal["all", "index", "etp", "equity", "vix", "spx"]


class PcRatio(BaseModel):
    """One Cboe put/call segment for a session, with that product's call/put volume."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    segment: PcSegment
    ratio: float = Field(..., ge=0)
    call_volume: int | None = Field(None, ge=0)
    put_volume: int | None = Field(None, ge=0)


class ProductOi(BaseModel):
    """Open interest (and volume) per Cboe product group for a session."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    product: OiProduct
    call_oi: int = Field(..., ge=0)
    put_oi: int = Field(..., ge=0)
    total_oi: int = Field(..., ge=0)
    volume: int | None = Field(None, ge=0)


class OptionsDailyPayload(BaseModel):
    """Cboe daily options market statistics (E13.5, D56); subject = ``market``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(..., description="Session date of the statistics (YYYY-MM-DD)")
    fetched_at: str = Field(..., description="ISO time (ET) of the fetch")
    ratios: list[PcRatio] = Field(..., min_length=1)
    open_interest: list[ProductOi] = Field(default_factory=list)
    source: Literal["cboe"] = "cboe"
    url: str


class VxPoint(BaseModel):
    """One CFE VX futures settlement (monthly, or a weekly flagged ``weekly``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str = Field(..., description='CFE symbol, e.g. "VX/V6" (monthly) or "VX40/V6"')
    expiry: str = Field(..., description="Expiration date (YYYY-MM-DD)")
    settle: float = Field(..., gt=0)
    weekly: bool = False


class VxCurvePayload(BaseModel):
    """CFE VX futures settlement curve (E13.5, D56); subject = ``market``.

    ``front`` / ``second`` / ``back`` are the 1st, 2nd and last *monthly* settles;
    ``shape`` is ``flat`` when ``|slope_1_2_pct|`` is below ``options_slow.vx_flat_band``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(..., description="Settlement (session) date (YYYY-MM-DD)")
    fetched_at: str = Field(..., description="ISO time (ET) of the fetch")
    points: list[VxPoint] = Field(
        ..., min_length=2, description="Monthlies first by expiry, then weeklies by expiry"
    )
    front: float = Field(..., gt=0)
    second: float = Field(..., gt=0)
    back: float = Field(..., gt=0)
    slope_1_2_pct: float = Field(..., description="(second / front - 1) * 100")
    shape: Literal["contango", "flat", "backwardation"]
    source: Literal["cboe_cfe"] = "cboe_cfe"
    url: str


# E13.19 (D58): retail_buzz, the daily Reddit (ApeWisdom) + Stocktwits pull. Raw rows
# per input (symbols normalised, nothing scored): the trending ranker
# (arc.universe.trending) scores them; the Scout reads them as context (E13.20).
class RetailBuzzRow(BaseModel):
    """One symbol as one input listed it (position = its 1-based order in the input)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    position: int = Field(..., ge=1)
    rank: int | None = Field(None, description="The input's own rank field, if any")
    name: str = ""
    mentions: float | None = Field(None, description="apewisdom: mentions (24h)")
    rank_24h_ago: int | None = Field(None, description="apewisdom: rank 24 h ago")
    # v2 (E14.5, D60): raw counts for the mention velocity (None on v1 rows)
    mentions_24h_ago: float | None = Field(None, description="apewisdom: mentions 24 h ago")
    upvotes: float | None = Field(None, description="apewisdom: upvotes (24h)")
    trending_score: float | None = Field(None, description="stocktwits: trending_score")
    exchange: str | None = Field(None, description="stocktwits: exchange (CRYPTO dropped later)")
    region: str | None = Field(None, description="stocktwits: region (non-US dropped later)")


class RetailBuzzInput(BaseModel):
    """What one input fetched this run (``failed`` = no rows; contributes nothing)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["apewisdom", "stocktwits"]
    label: str = ""
    status: Literal["ok", "failed"]
    urls: list[str] = Field(default_factory=list)
    fetched_at: str = Field(..., description="ISO time (ET) of the fetch")
    digest: str = Field("", description="sha256 of the fetched pages' raw bytes")
    error: str | None = None
    rows: list[RetailBuzzRow] = Field(default_factory=list)


class RetailBuzzPayload(BaseModel):
    """``retail_buzz`` (subject ``all``): one entry per daily pull, every enabled input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(..., description="ISO time (ET) of the run")
    session: str = Field(..., description="Trading session the pull is for (YYYY-MM-DD)")
    inputs: dict[str, RetailBuzzInput] = Field(..., min_length=1)

    @property
    def live(self) -> list[str]:
        """Inputs that answered with at least one row, in config order."""
        return [n for n, i in self.inputs.items() if i.status == "ok" and i.rows]


class MoverRow(BaseModel):
    """One Alpaca screener row kept after the write-time exclusions (E14.3, D60).

    Movers carry ``price`` / ``pct`` from the screener (no volume); most-actives carry
    ``volume`` / ``trade_count`` from the screener and ``price`` / ``pct`` from one
    snapshot lookup (``None`` when the lookup did not answer for that name).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str = Field(..., min_length=1, max_length=12)
    price: float | None = Field(None, gt=0)
    pct: float | None = Field(None, description="percent change vs the previous close")
    volume: int | None = Field(None, ge=0)
    trade_count: int | None = Field(None, ge=0)
    in_active: bool = Field(..., description="on the active list when written")


class MarketMoversPayload(BaseModel):
    """``market_movers`` (subject ``market``): the tape's movers + most-actives (E14.3).

    Scalp context only, behind ``personas.scalp_movers_context`` (D60). Never a
    ``candidate`` / ``universe_tier`` input and never a discovery or trending input (D56).
    Rows under $3, warrants / units / rights and leveraged / inverse funds are dropped at
    write time; ``excluded`` counts the drops per reason.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(..., description="ISO time (ET) of the screener's last_updated")
    fetched_at: str = Field(..., description="ISO time (ET) of the fetch")
    gainers: list[MoverRow] = Field(default_factory=list, max_length=50)
    losers: list[MoverRow] = Field(default_factory=list, max_length=50)
    most_actives: list[MoverRow] = Field(default_factory=list, max_length=50)
    excluded: dict[str, int] = Field(default_factory=dict)
    source: Literal["alpaca_screener"] = "alpaca_screener"


# E14.6 (D60): retail_sentiment, the Stocktwits per-symbol stream (latest 30 messages
# per page) counted by code. Context only: never a gate input, never a ranking input.
class RetailSentimentPayload(BaseModel):
    """``retail_sentiment`` (subject = ticker): user-tagged Bullish/Bearish counts.

    ``bull_ratio = bullish / tagged`` is set only when ``tagged >= min_tagged``
    (None = "too few tags", never a 0% or 100% reading). Untagged messages are
    counted in ``messages`` only.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str = Field(..., description="ISO time (ET) of the fetch")
    source: Literal["stocktwits"] = "stocktwits"
    messages: int = Field(..., ge=0, description="Messages read (all pages)")
    tagged: int = Field(..., ge=0, description="Messages tagged Bullish or Bearish")
    bullish: int = Field(..., ge=0)
    bearish: int = Field(..., ge=0)
    bull_ratio: float | None = Field(
        None, ge=0.0, le=1.0, description="bullish / tagged; None when tagged < min_tagged"
    )
    min_tagged: int = Field(..., ge=1, description="The threshold this reading used")
    window_minutes: float | None = Field(
        None, ge=0.0, description="Newest minus oldest message time (chatter intensity proxy)"
    )
    newest_at: str | None = Field(None, description="ISO time (UTC) of the newest message")
    watchlist_count: int | None = Field(None, ge=0, description="Stocktwits watchers, if given")
    pages: int = Field(1, ge=1, description="Stream pages read")

    @model_validator(mode="after")
    def _counts(self) -> RetailSentimentPayload:
        if self.bullish + self.bearish != self.tagged or self.tagged > self.messages:
            msg = "retail_sentiment: bullish + bearish must equal tagged <= messages"
            raise ValueError(msg)
        if (self.bull_ratio is None) != (self.tagged < self.min_tagged):
            msg = "retail_sentiment: bull_ratio is set iff tagged >= min_tagged"
            raise ValueError(msg)
        return self


# E13.6 (D56): options_fast, Cboe ~15-min delayed quotes (index vols, per-ticker chain
# top-of-book) + the exchange symbol_data volume CSVs. Context only, never gate inputs.
IndexVolSymbol = Literal["VIX", "VIX9D", "VXN", "VIX1D", "VIX3M", "VVIX"]
IndexVolFlag = Literal["9d_over_30d", "backwardation_30d_3m", "vix_gt_25", "vix_gt_35"]
SymbolDataMarket = Literal["opt", "cone", "ctwo", "exo"]


class IndexVol(BaseModel):
    """One Cboe delayed index quote (~15 minutes delayed)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: IndexVolSymbol
    value: float = Field(..., gt=0)
    as_of: str = Field(..., description="Quote time (ET ISO), ~15 minutes delayed")


class IndexVolsPayload(BaseModel):
    """Intraday VIX complex + VXN (E13.6, D56); subject = ``market``.

    ``ratio_9d_30d`` = VIX9D / VIX, ``ratio_30d_3m`` = VIX / VIX3M (> 1 = backwardation).
    Flips (a flag turning on or off) are derived against the previous entry when the
    tape is rendered (:func:`arc.ingest.cboe_fast.detect_flips`), not stored.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    fetched_at: str
    quotes: list[IndexVol] = Field(..., min_length=1)
    ratio_9d_30d: float | None = None
    ratio_30d_3m: float | None = None
    flags: list[IndexVolFlag] = Field(default_factory=list)
    source: Literal["cboe_delayed"] = "cboe_delayed"

    def value(self, symbol: str) -> float | None:
        return next((q.value for q in self.quotes if q.symbol == symbol), None)


class BookLevel(BaseModel):
    """Top-of-book of one near-ATM contract from the delayed chain."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    occ_symbol: str
    option_type: Literal["call", "put"]
    strike: float
    expiry: str
    bid: float | None
    ask: float | None
    bid_size: int | None
    ask_size: int | None
    spread_pct: float | None = Field(..., description="(ask - bid) / mid; None if not two-sided")
    iv: float | None
    open_interest: int | None
    volume: int = Field(..., ge=0)


class ChainSnapshotPayload(BaseModel):
    """Per-ticker delayed chain snapshot (E13.6, D56); subject = ticker.

    Volumes are session-to-date over the whole chain; ``book`` is the 3 strikes
    nearest spot (call + put) on ``expiry``, the nearest expiry inside the entry
    DTE window.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    fetched_at: str
    spot: float | None
    expiry: str
    call_volume_td: int = Field(..., ge=0)
    put_volume_td: int = Field(..., ge=0)
    put_call_volume: float | None
    atm_spread_pct: float | None
    atm_oi: int | None
    book: list[BookLevel] = Field(..., max_length=6)
    source: Literal["cboe_delayed", "alpaca"] = "cboe_delayed"  # alpaca since E2.5c


class ExchangeVolumeRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    underlying: str
    market: SymbolDataMarket
    volume: int = Field(..., ge=0)
    matched: int | None
    routed: int | None
    contracts: int = Field(..., ge=0)


class ExchangeVolumePayload(BaseModel):
    """Cboe exchange ``symbol_data`` volume per underlying (E13.6, D56); subject = ``market``.

    Active-list names + the top 10 others by volume: Tower/Ops visibility only, never
    a Scout input and never a discovery source (D56 owner decision 1).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    fetched_at: str
    rows: list[ExchangeVolumeRow] = Field(..., max_length=60)
    total_rows_parsed: int = Field(..., ge=0)
    source: Literal["cboe_symbol_data"] = "cboe_symbol_data"


class SourcedDate(BaseModel):
    """What one source says about an event; ``date`` null = it does not list it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    date: str | None


class MacroEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    date: str = Field(..., description="YYYY-MM-DD (ET)")
    time: str | None = Field(None, description="HH:MM ET when known")
    kind: Literal["fomc", "cpi", "ppi", "nfp", "jolts", "eci", "pce", "gdp", "other"]
    name: str = Field(..., max_length=120)
    source: str
    fetched_at: str | None = Field(None, description="ISO-8601 time the source was read")
    dispute: list[SourcedDate] = Field(
        default_factory=list,
        description="Every source's date when they disagree; empty = they agree",
    )


class MacroCalendarPayload(BaseModel):
    """Upcoming scheduled macro events (FOMC decisions, BLS releases): IV-crush/event risk.

    v2 (E32.3): events carry ``fetched_at`` and ``dispute`` (both defaulted; v1 rows load).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: str
    horizon_days: int = Field(..., ge=1)
    events: list[MacroEvent] = Field(default_factory=list)

    def days(self, kind: str) -> tuple[_dt.date, ...]:
        """Every day *kind* may fall on, ascending. A disputed event counts on each of its
        dates, so it is still ahead after the earlier one passes."""
        found = {
            d
            for e in self.events
            if e.kind == kind
            for d in (e.date, *(s.date for s in e.dispute))
            if d is not None
        }
        return tuple(_dt.date.fromisoformat(d) for d in sorted(found))


class ExDividendPayload(BaseModel):
    """Next cash dividend for one underlying (early-assignment risk on short calls)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    ex_date: str
    amount: float | None = Field(None, ge=0)
    record_date: str | None = None
    payable_date: str | None = None
    source: str = "alpaca"


class EarningsDateRow(BaseModel):
    """One ticker's next report as each source had it (E29.11, D143)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    status: Literal["agree", "differ", "robinhood_only", "finnhub_only"]
    robinhood: _dt.date | None = None
    timing: Literal["bmo", "amc"] | None = Field(None, description="Robinhood's report time")
    verified: bool | None = Field(None, description="Robinhood marks the date as verified")
    finnhub: _dt.date | None = Field(None, description="What next_earnings() returned that day")


class EarningsDatesPayload(BaseModel):
    """E29.11 (D143): Robinhood's earnings calendar next to Finnhub's, one entry per day.

    ``rows`` holds every asked ticker with a date from either source inside
    ``[as_of, window_end]``; an asked ticker without a row had none. The gate reads the
    Robinhood dates only while ``earnings_robinhood_gate`` is on.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    as_of: _dt.date
    window_end: _dt.date
    fetched_at: _dt.datetime
    asked: list[str]
    rows: list[EarningsDateRow]


# ---------------------------------------------------------------------------
# E4.8 (D46): Finnhub per-ticker context. Data only: never a gate input, and the
# gate never imports these (import-linter contract in pyproject.toml).
# ---------------------------------------------------------------------------


class EarningsQuarter(BaseModel):
    """One reported quarter (Finnhub ``/stock/earnings``); EPS in USD per share."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    period: str = Field(..., description="Fiscal quarter end (YYYY-MM-DD)")
    actual: float | None = None
    estimate: float | None = None
    surprise: float | None = Field(None, description="actual - estimate")
    surprise_pct: float | None = Field(None, description="surprise / |estimate| x 100")


class EarningsHistoryPayload(BaseModel):
    """Last 4-8 reported quarters with EPS surprise; subject = ticker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    quarters: list[EarningsQuarter] = Field(default_factory=list, max_length=8)
    beat_count: int = Field(..., ge=0, description="Quarters with actual > estimate")
    miss_count: int = Field(..., ge=0, description="Quarters with actual < estimate")
    as_of: str = Field(..., description="ET date the data was fetched (YYYY-MM-DD)")
    source: Literal["finnhub"] = "finnhub"


class InsiderActivityPayload(BaseModel):
    """Open-market insider buys/sells (Form 4 codes P/S only) in the last ``window_days``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    window_days: int = Field(..., ge=1)
    buy_count: int = Field(..., ge=0)
    sell_count: int = Field(..., ge=0)
    net_shares: int = Field(..., description="Shares bought - shares sold")
    net_value_usd: float | None = Field(
        None, description="Sum of signed shares x price over priced trades; None = no price"
    )
    distinct_insiders_buying: int = Field(..., ge=0)
    distinct_insiders_selling: int = Field(..., ge=0)
    last_txn_date: str | None = None
    cluster_buy: bool = Field(
        ..., description="At least cluster_buyers distinct buyers within cluster_days"
    )
    as_of: str
    source: Literal["finnhub"] = "finnhub"


class AnalystRecCounts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    period: str
    strong_buy: int = Field(..., ge=0)
    buy: int = Field(..., ge=0)
    hold: int = Field(..., ge=0)
    sell: int = Field(..., ge=0)
    strong_sell: int = Field(..., ge=0)


class AnalystRecsPayload(BaseModel):
    """Latest monthly recommendation trend vs the month before; subject = ticker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    period: str
    strong_buy: int = Field(..., ge=0)
    buy: int = Field(..., ge=0)
    hold: int = Field(..., ge=0)
    sell: int = Field(..., ge=0)
    strong_sell: int = Field(..., ge=0)
    prev_period: AnalystRecCounts | None = None
    net_change: int | None = Field(
        None, description="(strong_buy+buy-sell-strong_sell) now minus the same for prev_period"
    )
    as_of: str
    source: Literal["finnhub"] = "finnhub"


class FundamentalsPayload(BaseModel):
    """Trimmed Finnhub basic financials (D46 field set); missing = None, never 0."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ticker: str
    beta: float | None = None
    high_52w: float | None = None
    high_52w_date: str | None = None
    low_52w: float | None = None
    low_52w_date: str | None = None
    market_cap_musd: float | None = Field(None, description="Market cap, USD millions")
    rel_sp500_4w: float | None = Field(None, description="Price relative to S&P 500, %")
    rel_sp500_13w: float | None = None
    rel_sp500_26w: float | None = None
    rel_sp500_52w: float | None = None
    return_5d_pct: float | None = None
    return_ytd_pct: float | None = None
    forward_pe: float | None = None
    eps_growth_ttm_yoy: float | None = Field(None, description="%")
    revenue_growth_ttm_yoy: float | None = Field(None, description="%")
    as_of: str
    source: Literal["finnhub"] = "finnhub"


# ---------------------------------------------------------------------------
# E13.7 (D56): the Scout's daily read (subject = "session")
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KindSpec:
    """A context kind: its payload model and current schema version.

    *source* is the model, or ``"module:Class"`` for a model another package owns. That
    module is imported when :attr:`model` is first read, so loading the registry loads no
    persona, universe or feature code (E34.2).
    """

    name: str
    source: type[BaseModel] | str
    schema_version: int = 1

    @property
    def model(self) -> type[BaseModel]:
        """The payload model, imported from its owner if needed."""
        if not isinstance(self.source, str):
            return self.source
        module, _, name = self.source.partition(":")
        model: type[BaseModel] = getattr(importlib.import_module(module), name)
        return model


def _registry(*specs: KindSpec) -> Mapping[str, KindSpec]:
    return MappingProxyType({s.name: s for s in specs})


KINDS: Mapping[str, KindSpec] = _registry(
    KindSpec("raw_doc_ref", RawDocRefPayload),
    KindSpec("channel_brief", ChannelBriefPayload),
    KindSpec(
        "candidate", "arc.personas.payloads:CandidatePayload", schema_version=4
    ),  # E23.2: origin
    KindSpec(
        "regime", "arc.features.payloads:RegimePayload", schema_version=7
    ),  # E28.2 (D131): sma100
    KindSpec(
        "shortlist", "arc.personas.payloads:ShortlistPayload", schema_version=7
    ),  # D128: credit_only
    KindSpec(
        "structures", "arc.personas.payloads:StructuresPayload", schema_version=4
    ),  # E18.1: profit_lock
    KindSpec(
        "risk_review", "arc.personas.payloads:RiskReviewPayload", schema_version=2
    ),  # E13.9: verdicts
    KindSpec(
        "proposal", "arc.personas.payloads:ProposalPayload", schema_version=8
    ),  # E27.2: path_vol_source m1
    KindSpec(
        "position_review", "arc.positions.payloads:PositionReviewPayload", schema_version=6
    ),  # E2.6: Liquidity.score
    KindSpec(
        "portfolio_context", "arc.positions.payloads:PortfolioContextPayload", schema_version=6
    ),  # E29.5c: venue_sod
    KindSpec("journal", "arc.personas.payloads:JournalPayload"),
    KindSpec("note", NotePayload, schema_version=5),  # E13.13: sections, scalar facts
    # E4.5 (D30): story digests + options-trading data sources
    KindSpec("story", StoryPayload),
    KindSpec("vol_term", VolTermPayload, schema_version=2),
    # E13.5 (D56): options_slow (Cboe daily stats + CFE VX settlement curve; subject market)
    KindSpec("options_daily", OptionsDailyPayload),
    KindSpec("vx_curve", VxCurvePayload),
    # E13.6 (D56): options_fast (Cboe delayed quotes + exchange symbol_data, 30-min RTH)
    KindSpec("index_vols", IndexVolsPayload),  # subject market
    KindSpec("chain_snapshot", ChainSnapshotPayload),  # subject = ticker
    KindSpec("exchange_volume", ExchangeVolumePayload),  # subject market
    # E14.3 (D60): Alpaca movers + most-actives, Scalp context only (subject market)
    KindSpec("market_movers", MarketMoversPayload),
    # E13.19 (D58): retail_buzz (Reddit + Stocktwits raw rows, daily; subject all)
    # E14.5 (D60): v2 rows carry mentions_24h_ago + upvotes (defaulted; v1 rows load)
    KindSpec("retail_buzz", RetailBuzzPayload, schema_version=2),
    # E14.6 (D60): Stocktwits per-ticker bull/bear counts (subject = ticker)
    KindSpec("retail_sentiment", RetailSentimentPayload),
    KindSpec("macro_calendar", MacroCalendarPayload, schema_version=2),  # E32.3: dispute
    KindSpec("ex_dividend", ExDividendPayload),
    # E29.11 (D143): Robinhood vs Finnhub report dates; subject = "market"
    KindSpec("earnings_dates", EarningsDatesPayload),
    # E16.4 (D76): market-health inputs (Cboe VIX/VVIX closes, subject = index; the
    # put/call history, subject market) and the daily read itself (subject market).
    KindSpec("index_history", "arc.features.market_health:IndexHistoryPayload"),
    KindSpec("pc_history", "arc.features.market_health:PcHistoryPayload"),
    KindSpec("market_health", "arc.features.market_health:MarketHealthPayload"),
    # E23.0 (D98): pre-market volume profile + OI walls; subject = ticker
    KindSpec("levels", "arc.features.levels:LevelsPayload"),
    # E4.8 (D46): Finnhub per-ticker context (subject = ticker)
    KindSpec("earnings_history", EarningsHistoryPayload),
    KindSpec("insider_activity", InsiderActivityPayload),
    KindSpec("analyst_recs", AnalystRecsPayload),
    KindSpec("fundamentals", FundamentalsPayload),
    # D51 (E12.1): tiered universe. universe_tier subject = tier name (E12.2/E12.3
    # write momentum/trending); active_universe subject = "active" (one per resolve).
    # E12.2: url, partial; E13.19 (D58): v3 member `inputs` (trending); D64 (E14.7): v4
    # member score / score_today / score_prev / runs / stance / origins, merged_from, merge;
    # E14.8 (D64): v5 member weight_pct (momentum); D138 (E13.7b): v6 merge.window_sessions
    # (merge.window_h now optional; exactly one window is stored)
    KindSpec("universe_tier", "arc.universe.tiers:UniverseTierPayload", schema_version=6),
    # E13.4: model, dropped rank; E13.19 (D58): v3 member `inputs`; D64: v4 member scores;
    # E14.8: v5 member weight_pct; D67 (E14.9): v6 fill / open_slots / slots
    KindSpec("active_universe", "arc.universe.tiers:ActiveUniverse", schema_version=6),
    # E13.7 (D56): the Scout's daily read; subject = "session"
    KindSpec(
        "scout_read", "arc.personas.payloads:ScoutReadPayload", schema_version=2
    ),  # E13.20: inputs.retail_buzz
    # E13.17 (D56): Research-managed exits. exit_watchlist subject = "session";
    # exit_case subject = open structure id.
    KindSpec("exit_watchlist", "arc.personas.payloads:ExitWatchlistPayload"),
    KindSpec("exit_case", "arc.positions.payloads:ExitCasePayload"),
    # E13.18 (D56): Risk's exit review; subject = "session"
    KindSpec("risk_exit_review", "arc.personas.payloads:RiskExitReviewPayload"),
    # E23.2 (D98): anti-chase drops on watch for a pullback; subject = "<TICKER>:<stance>"
    KindSpec("pullback_watch", "arc.personas.payloads:PullbackWatchPayload"),
    # E27.4 (D126): quant.open's shadow M2 scores of every menu item; subject = "session".
    # Context only: never rendered into a prompt, never a gate / sizing / ranking input.
    KindSpec("ml_scores", "arc.ml.scores:MlScoresPayload"),
)


SCHEMA_DIR = Path(__file__).resolve().parent.parent.parent / "schemas" / "context"


def render_schemas() -> dict[str, str]:
    """``<kind>.v<N>.json`` -> JSON Schema text for every registered kind (D27 registry).

    Committed under ``schemas/context/``; ``tests/test_context_schemas.py`` fails when a
    model changes without regenerating (``arc context schemas --write``).
    """
    return {
        f"{name}.v{spec.schema_version}.json": json.dumps(
            spec.model.model_json_schema(), indent=2, sort_keys=True
        )
        + "\n"
        for name, spec in KINDS.items()
    }


def kind_spec(kind: str) -> KindSpec:
    """Return the registered spec for *kind* or raise ``ValueError``."""
    try:
        return KINDS[kind]
    except KeyError:
        known = ", ".join(sorted(KINDS))
        msg = f"unknown context kind {kind!r}; registered kinds: {known}"
        raise ValueError(msg) from None


def validate_payload(kind: str, payload: BaseModel | Mapping[str, object]) -> BaseModel:
    """Validate *payload* against *kind*'s model and return the model instance.

    Payloads are normalised to JSON first (that is how they are stored), and
    validated in JSON mode so strict models (e.g. ``ChannelBrief``) accept
    ISO-8601 dates on read-back.
    """
    spec = kind_spec(kind)
    data = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else dict(payload)
    return spec.model.model_validate_json(json.dumps(data, default=str))
