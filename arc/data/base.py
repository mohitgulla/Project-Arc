"""MarketDataProvider protocol — venue-agnostic market data interface.

See docs/archive/2026-12/PLAN.md §2.2 (arc/data/) and §4 (E1.4).
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 — used at runtime in pydantic models
from typing import Any, Literal, NamedTuple, Protocol, runtime_checkable

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

# ---------------------------------------------------------------------------
# Data contracts
# ---------------------------------------------------------------------------


class OptionGreeks(BaseModel):
    """Greeks for a single option contract from the data provider."""

    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    rho: float | None = None


class DataQualityFlag(BaseModel):
    """A data-quality issue flagged on an option contract."""

    symbol: str
    issue: str  # "stale_timestamp" | "missing_greeks" | "zero_bid"
    detail: str = ""


class OptionContract(BaseModel):
    """A single option contract with market data (from chain snapshot)."""

    symbol: str = Field(..., description="OCC option symbol")
    underlying: str
    expiration: dt.date
    strike: float
    option_type: str  # "call" | "put"

    # Quote data
    bid: float | None = None
    ask: float | None = None
    mid: float | None = None
    bid_size: float | None = Field(None, description="Top-of-book bid size (contracts)")
    ask_size: float | None = Field(None, description="Top-of-book ask size (contracts)")
    last_trade_price: float | None = None

    # Volume / interest
    open_interest: int | None = None
    volume: int | None = None
    # D66: Penny Program class (Alpaca contracts `ppind`); None = unknown
    penny_program: bool | None = None
    # E2.5 (D116): where open_interest / volume came from. Left out of dumps when
    # None, so recordings, tapes and hashes of contracts without them are unchanged.
    open_interest_date: dt.date | None = Field(
        None, description="Alpaca contracts `open_interest_date` (the provider's OI as-of)"
    )
    oi_source: Literal["cboe", "alpaca", "robinhood"] | None = Field(
        None,
        description=(
            "Set by the scanner's OI merge (arc.data.oi), or robinhood for the venue's own "
            "OI (E29.3, arc.data.robinhood); None = not merged"
        ),
    )
    volume_source: Literal["today", "prev_session"] | None = Field(
        None, description="Which session's daily bar `volume` is (arc.data.volume)"
    )

    # Volatility and Greeks
    implied_volatility: float | None = None
    greeks: OptionGreeks | None = None

    # Timestamp of the snapshot
    quote_timestamp: dt.datetime | None = None

    # E29.3 (D142): per-field provenance of a Robinhood-sourced contract. Left out of
    # dumps when None (every Alpaca / recorded contract), like the E2.5 fields above.
    quote_source: Literal["robinhood"] | None = Field(
        None, description="Venue of bid/ask/sizes/OI/volume (None = the Alpaca default)"
    )
    iv_source: Literal["robinhood", "arc"] | None = Field(
        None, description="robinhood = the venue's IV; arc = Arc's own BSM solve (arc.pricing)"
    )
    greeks_source: Literal["robinhood", "arc"] | None = Field(
        None, description="robinhood = the venue's greeks; arc = Arc's own BSM greeks"
    )

    # Data quality
    quality_flags: list[DataQualityFlag] = Field(default_factory=list)

    @property
    def is_flagged(self) -> bool:
        """Return True if any data-quality issues were flagged."""
        return len(self.quality_flags) > 0

    @model_serializer(mode="wrap")
    def _drop_unset_sources(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        out: dict[str, Any] = handler(self)
        for key in _OPTIONAL_SOURCE_FIELDS:
            if out.get(key) is None:
                out.pop(key, None)
        return out


_OPTIONAL_SOURCE_FIELDS = (
    "open_interest_date",
    "oi_source",
    "volume_source",
    "quote_source",
    "iv_source",
    "greeks_source",
)


class UnderlyingQuote(BaseModel):
    """Latest quote for an underlying equity."""

    symbol: str
    bid: float
    ask: float
    mid: float
    timestamp: dt.datetime


class HistoryBar(BaseModel):
    """A single OHLCV bar."""

    timestamp: dt.datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    trade_count: float | None = None
    vwap: float | None = None


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class MarketDataProvider(Protocol):
    """Venue-agnostic market data interface.

    Methods
    -------
    option_chain(underlying, exp_start, exp_end)
        Full option chain for *underlying* with expirations in
        [exp_start, exp_end].  Contracts include bid/ask/mid/oi/vol/IV/greeks.
        Stale, missing-greeks, and zero-bid contracts are flagged.
    underlying_quote(symbol)
        Latest bid/ask/mid for an underlying equity.
    history_bars(symbol, start, end, timeframe, *, feed=None)
        OHLCV bars for *symbol* over [start, end]. *feed* (E23.0a, D98) names the
        stock feed (``sip`` / ``iex``) where the venue has several; ``None`` = the
        provider's default. Providers with one feed ignore it.
    """

    def option_chain(
        self,
        underlying: str,
        exp_start: dt.date,
        exp_end: dt.date,
    ) -> list[OptionContract]: ...

    def underlying_quote(self, symbol: str) -> UnderlyingQuote: ...

    def history_bars(
        self,
        symbol: str,
        start: dt.date,
        end: dt.date,
        timeframe: str = "1Day",
        *,
        feed: str | None = None,
    ) -> list[HistoryBar]: ...


REFERENCE_LOOKBACK_DAYS = 10


def reference_price(
    provider: MarketDataProvider,
    symbol: str,
    *,
    today: dt.date,
) -> float | None:
    """A sanity-check reference price for *symbol*, or ``None`` if unavailable.

    Uses the quote mid only when both sides are positive. Off-hours IEX quotes
    often have a zero side (``ask=0``), which makes the adapter's mid half the
    real price; in that case the latest daily close is used instead.
    """
    q = provider.underlying_quote(symbol)
    if q.bid > 0 and q.ask > 0:
        return (q.bid + q.ask) / 2.0
    bars = provider.history_bars(symbol, today - dt.timedelta(days=REFERENCE_LOOKBACK_DAYS), today)
    return bars[-1].close if bars and bars[-1].close > 0 else None


#: E4.12 (D55): a two-sided quote wider than this share of its mid is not trusted as spot
#: when today's daily close exists (``ArcSettings.spot_max_spread_pct`` overrides it).
DEFAULT_SPOT_MAX_SPREAD_PCT = 0.05

SpotBasis = Literal["mid", "last_close"]


class Spot(NamedTuple):
    """Spot price of an underlying and where it came from (``None``/``None`` = no spot)."""

    price: float | None
    basis: SpotBasis | None


def _bar_day(bar: HistoryBar) -> dt.date:
    from arc.utils.calendar import ET

    ts = bar.timestamp
    return (ts.astimezone(ET) if ts.tzinfo is not None else ts).date()


def _after_close(stamp: dt.datetime, today: dt.date) -> bool:
    """True when a quote *stamp* is after *today*'s regular close (D102).

    Naive stamps and non-session days are never "after close" (the old rules apply).
    """
    from arc.utils.calendar import is_session, session_close

    if stamp.tzinfo is None or not is_session(today):
        return False
    return stamp > session_close(today)


def market_spot(
    provider: MarketDataProvider,
    symbol: str,
    today: dt.date,
    *,
    max_spread_pct: float = DEFAULT_SPOT_MAX_SPREAD_PCT,
    quote: UnderlyingQuote | None = None,
) -> Spot:
    """Spot for pricing *symbol* on *today*: never a one-sided half-price mid (E4.12).

    - a quote stamped after *today*'s session close: today's daily close when that
      bar exists (D102: the closing book can leave a stale far bid behind. QQQ on
      2026-10-12 at 16:00 ET quoted 727.10 / 746.09, a 2.6% spread inside the 5% cap,
      so the mid was 736.60 against a 746.04 close); else the rules below;
    - both sides > 0 and spread <= ``max_spread_pct`` of the mid: the mid;
    - both sides > 0 but wider: the latest daily close when that bar is from
      *today* (after hours the close is the real price), else the mid;
    - a zero side (off-hours ``ask=0``): the latest daily close (any recent day);
    - nothing usable: ``Spot(None, None)``. Callers fail that ticker closed.

    *quote* is an already fetched quote (saves a second request).
    """
    q = quote if quote is not None else provider.underlying_quote(symbol)
    if _after_close(q.timestamp, today):
        bars = provider.history_bars(
            symbol, today - dt.timedelta(days=REFERENCE_LOOKBACK_DAYS), today
        )
        last = bars[-1] if bars and bars[-1].close > 0 else None
        if last is not None and _bar_day(last) == today:
            return Spot(last.close, "last_close")
    two_sided = q.bid > 0 and q.ask > 0
    mid = (q.bid + q.ask) / 2.0 if two_sided else 0.0
    if two_sided and (q.ask - q.bid) <= max_spread_pct * mid:
        return Spot(mid, "mid")
    bars = provider.history_bars(symbol, today - dt.timedelta(days=REFERENCE_LOOKBACK_DAYS), today)
    last = bars[-1] if bars and bars[-1].close > 0 else None
    if two_sided:
        if last is not None and _bar_day(last) == today:
            return Spot(last.close, "last_close")
        return Spot(mid, "mid")
    if last is not None:
        return Spot(last.close, "last_close")
    return Spot(None, None)
