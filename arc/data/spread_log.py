"""E30.6 (D146): quoted cost of $5-wide index spreads through the day. Quotes only, no orders.

Every sample re-picks the same three spreads per underlying and DTE target, so each time
of day is compared at the same delta:

- ``put_16d`` / ``put_30d``: short put nearest |delta| 0.16 / 0.30, long put $5 below;
- ``call_debit_50d``: long call nearest delta 0.50, short call $5 above.

Alpaca's indicative chain (one request per expiry) gives the deltas and the comparison
quote; Robinhood's real-time quote for the same legs is read right after it. Only raw
bids, asks and quote ages are stored; every ratio is computed in
:mod:`arc.data.spread_report`. A leg older than :data:`arc.data.quality.STALE_SECONDS`
drops that source's quote (status ``stale``, prices removed) and is counted.

One JSON line per spread per sample in ``<data_dir>/<YYYY-MM-DD>.jsonl`` (gitignored).

XSP (E38.1) is logged next to SPY by :func:`sample_paired`: same slots, structures and
expiries, in its own folder (:func:`paired_dir`), which :func:`read_records` never reads
from *data_dir*. So it cannot change the E30.6 tables.
"""

from __future__ import annotations

import datetime as dt
import math
from pathlib import Path  # noqa: TC003 - pydantic field type
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

import structlog
from pydantic import BaseModel, ConfigDict, Field, model_validator

from arc.data.quality import STALE_SECONDS
from arc.utils.calendar import ET

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from arc.data.base import OptionContract

__all__ = [
    "STRUCTURES",
    "WIDTH",
    "Record",
    "SourceQuote",
    "SpreadLogSettings",
    "append_records",
    "paired_dir",
    "pick_expiration",
    "pick_spread",
    "read_records",
    "sample",
    "sample_paired",
    "source_quote",
]

log = structlog.get_logger(__name__)

WIDTH = 5.0
DELTA_TOL = 0.05  # same tolerances as the E30.2 study harness
DTE_TOL = 7

Structure = Literal["put_16d", "put_30d", "call_debit_50d"]
#: structure -> (right, |delta| of the anchor leg, wing offset in $, anchor is the short leg)
STRUCTURES: dict[Structure, tuple[str, float, float, bool]] = {
    "put_16d": ("put", 0.16, -WIDTH, True),
    "put_30d": ("put", 0.30, -WIDTH, True),
    "call_debit_50d": ("call", 0.50, WIDTH, False),
}

Status = Literal["ok", "stale", "no_quote", "error"]


class SpreadLogSettings(BaseModel):
    """Options of the ``index.spreads`` job block in ``config/routines.yaml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tickers: list[str] = Field(default=["SPY", "QQQ", "IWM"], min_length=1)
    dte_targets: list[int] = Field(default=[14, 30, 45], min_length=1)
    # The tick is every 10 min, so one run takes two samples to get a 5-minute grid.
    samples: Annotated[int, Field(ge=1, le=5)] = 2
    sample_gap_s: Annotated[int, Field(ge=30, le=600)] = 300
    data_dir: Path
    paired_tickers: dict[str, str] = Field(
        default={}, description="E38.1: index root -> the logged ticker whose expiries it uses"
    )

    @model_validator(mode="after")
    def _pairs(self) -> SpreadLogSettings:
        for root, partner in self.paired_tickers.items():
            if partner not in self.tickers or root in self.tickers:
                msg = f"paired_tickers {root}: {partner} must be in tickers and {root} must not"
                raise ValueError(msg)
        return self


class SourceQuote(BaseModel):
    """One source's quote for both legs. Prices are ``None`` unless ``status`` is ``ok``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Status
    short_bid: float | None = None
    short_ask: float | None = None
    long_bid: float | None = None
    long_ask: float | None = None
    age_s: float | None = Field(default=None, description="Age of the older leg when it was read")
    anchor_delta: float | None = None

    @property
    def spread(self) -> float | None:
        """Sum of both legs' bid/ask spreads, $ per share."""
        if (
            self.short_bid is None
            or self.short_ask is None
            or self.long_bid is None
            or self.long_ask is None
        ):
            return None
        return (self.short_ask - self.short_bid) + (self.long_ask - self.long_bid)

    @property
    def net_mid(self) -> float | None:
        """Short mid minus long mid: + credit received, - debit paid, $ per share."""
        if (
            self.short_bid is None
            or self.short_ask is None
            or self.long_bid is None
            or self.long_ask is None
        ):
            return None
        return (self.short_bid + self.short_ask - self.long_bid - self.long_ask) / 2


class Record(BaseModel):
    """One spread at one sample time, or the reason (``miss``) it could not be read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot: dt.datetime = Field(..., description="Planned 5-minute grid time (ET)")
    at: dt.datetime = Field(..., description="When the quotes were read (ET)")
    underlying: str
    dte_target: int
    structure: Structure
    miss: str | None = None
    expiration: dt.date | None = None
    dte: int | None = None
    short_occ: str | None = None
    long_occ: str | None = None
    robinhood: SourceQuote | None = None
    alpaca: SourceQuote | None = None


class SpreadQuotes(Protocol):
    """The two Robinhood reads a sample needs (:class:`arc.data.robinhood.RobinhoodMarketData`)."""

    def expirations(self, underlying: str) -> list[dt.date]: ...

    def option_quotes(self, occ_symbols: Iterable[str]) -> dict[str, OptionContract]: ...


class ChainSource(Protocol):
    def option_chain(
        self, underlying: str, exp_start: dt.date, exp_end: dt.date
    ) -> list[OptionContract]: ...


def pick_expiration(expirations: Iterable[dt.date], today: dt.date, target: int) -> dt.date | None:
    """The expiry nearest *target* calendar days within :data:`DTE_TOL`; ties: the earlier."""
    near = [e for e in expirations if abs((e - today).days - target) <= DTE_TOL]
    return min(near, key=lambda e: (abs((e - today).days - target), e), default=None)


def pick_spread(
    chain: Iterable[OptionContract], structure: Structure
) -> tuple[OptionContract, OptionContract] | str:
    """``(short, long)`` of one expiry's *chain*, or the miss reason."""
    right, target, offset, anchor_short = STRUCTURES[structure]
    side = {round(c.strike, 3): c for c in chain if c.option_type == right}
    anchors: list[tuple[float, float]] = []
    for strike, c in side.items():
        delta = c.greeks.delta if c.greeks is not None else None
        if delta is None or not math.isfinite(delta):
            continue
        gap = abs(abs(delta) - target)
        if gap <= DELTA_TOL:
            anchors.append((gap, strike))
    if not anchors:
        return "no_anchor_delta"
    for _, strike in sorted(anchors):
        wing = side.get(round(strike + offset, 3))
        if wing is not None:
            anchor = side[strike]
            return (anchor, wing) if anchor_short else (wing, anchor)
    return "width_not_listed"


def source_quote(
    short: OptionContract | None,
    long: OptionContract | None,
    *,
    read_at: dt.datetime,
    anchor_short: bool,
) -> SourceQuote:
    """Both legs from one source, dropped when a leg is missing, unusable or stale."""
    prices: list[float] = []
    ages: list[float] = []
    for c in (short, long):
        if c is None or c.bid is None or c.ask is None or c.quote_timestamp is None:
            return SourceQuote(status="no_quote")
        if not (math.isfinite(c.bid) and math.isfinite(c.ask) and 0 < c.bid <= c.ask):
            return SourceQuote(status="no_quote")
        prices += [c.bid, c.ask]
        ages.append((read_at - c.quote_timestamp).total_seconds())
    age = round(max(ages), 1)
    if age > STALE_SECONDS:
        return SourceQuote(status="stale", age_s=age)
    anchor = short if anchor_short else long
    greeks = anchor.greeks if anchor is not None else None
    return SourceQuote(
        status="ok",
        short_bid=prices[0],
        short_ask=prices[1],
        long_bid=prices[2],
        long_ask=prices[3],
        age_s=age,
        anchor_delta=greeks.delta if greeks is not None else None,
    )


def sample(
    alpaca: ChainSource,
    robinhood: SpreadQuotes,
    *,
    tickers: Sequence[str],
    dte_targets: Sequence[int],
    slot: dt.datetime,
    clock: Callable[[], dt.datetime],
) -> list[Record]:
    """One record per underlying x DTE target x structure. A failed read is a miss, not a raise."""
    out: list[Record] = []
    slot = slot.astimezone(ET)

    def missed(ticker: str, target: int, structure: Structure, why: str) -> None:
        out.append(
            Record(
                slot=slot,
                at=clock().astimezone(ET),
                underlying=ticker,
                dte_target=target,
                structure=structure,
                miss=why,
            )
        )

    for ticker in tickers:
        today = clock().astimezone(ET).date()
        try:
            expirations = robinhood.expirations(ticker)
        except Exception as exc:  # noqa: BLE001 - recorded as a miss; other names go on
            log.warning("spread_log.expirations_failed", ticker=ticker, error=str(exc)[:200])
            for target in dte_targets:
                for s in STRUCTURES:
                    missed(ticker, target, s, f"robinhood_expirations:{type(exc).__name__}")
            continue
        for target in dte_targets:
            exp = pick_expiration(expirations, today, target)
            if exp is None:
                for s in STRUCTURES:
                    missed(ticker, target, s, "no_expiration")
                continue
            try:
                chain = alpaca.option_chain(ticker, exp, exp)
            except Exception as exc:  # noqa: BLE001 - recorded as a miss; other expiries go on
                log.warning("spread_log.chain_failed", ticker=ticker, error=str(exc)[:200])
                for s in STRUCTURES:
                    missed(ticker, target, s, f"alpaca_chain:{type(exc).__name__}")
                continue
            alpaca_at = clock()
            picks: dict[Structure, tuple[OptionContract, OptionContract]] = {}
            for s in STRUCTURES:
                got = pick_spread(chain, s)
                if isinstance(got, str):
                    missed(ticker, target, s, got)
                else:
                    picks[s] = got
            if not picks:
                continue
            quotes: dict[str, OptionContract] | None
            try:
                quotes = robinhood.option_quotes(
                    list(dict.fromkeys(c.symbol for pair in picks.values() for c in pair))
                )
            except Exception as exc:  # noqa: BLE001 - Alpaca's side is still recorded
                log.warning("spread_log.quotes_failed", ticker=ticker, error=str(exc)[:200])
                quotes = None
            at = clock()
            for s, (short, long) in picks.items():
                anchor_short = STRUCTURES[s][3]
                rh = (
                    SourceQuote(status="error")
                    if quotes is None
                    else source_quote(
                        quotes.get(short.symbol),
                        quotes.get(long.symbol),
                        read_at=at,
                        anchor_short=anchor_short,
                    )
                )
                out.append(
                    Record(
                        slot=slot,
                        at=at.astimezone(ET),
                        underlying=ticker,
                        dte_target=target,
                        structure=s,
                        expiration=exp,
                        dte=(exp - today).days,
                        short_occ=short.symbol,
                        long_occ=long.symbol,
                        robinhood=rh,
                        alpaca=source_quote(
                            short, long, read_at=alpaca_at, anchor_short=anchor_short
                        ),
                    )
                )
    return out


def sample_paired(
    alpaca: ChainSource,
    robinhood: ChainSource,
    *,
    ticker: str,
    partner: str,
    partner_records: Iterable[Record],
    dte_targets: Sequence[int],
    slot: dt.datetime,
    deadline: dt.datetime,
    clock: Callable[[], dt.datetime],
) -> list[Record]:
    """E38.1: the same spreads on index root *ticker*, right after *partner* was sampled.

    It uses the expiries *partner* used in this slot. XSP also lists Monday to Thursday
    expiries a month out, which nobody trades and which quote several times wider, so its
    own nearest expiry would measure the wrong thing. Alpaca sends no deltas for index
    options, so Robinhood's chain picks the strikes and Alpaca is the comparison quote.
    Nothing starts after *deadline*, which keeps the next sample on time.
    """
    out: list[Record] = []
    expiries = {
        r.dte_target: r.expiration
        for r in partner_records
        if r.underlying == partner and r.expiration is not None
    }
    for target in dte_targets:
        exp = expiries.get(target)
        miss: str | None = None
        chain: list[OptionContract] = []
        other: dict[str, OptionContract] | None = None
        if exp is None:
            miss = "no_partner_expiration"
        elif clock() >= deadline:
            miss = "late"
        else:
            try:
                chain = robinhood.option_chain(ticker, exp, exp)
            except Exception as exc:  # noqa: BLE001 - recorded as a miss; other expiries go on
                log.warning("spread_log.paired_chain_failed", ticker=ticker, error=str(exc)[:200])
                miss = f"robinhood_chain:{type(exc).__name__}"
            else:
                miss = None if chain else "no_expiration"
        at = clock()
        if miss is None and exp is not None:
            try:
                other = {c.symbol: c for c in alpaca.option_chain(ticker, exp, exp)}
            except Exception as exc:  # noqa: BLE001 - Robinhood's side is still recorded
                log.warning("spread_log.paired_alpaca_failed", ticker=ticker, error=str(exc)[:200])
        other_at = clock()
        for s, (_, _, _, anchor_short) in STRUCTURES.items():
            got = miss or pick_spread(chain, s)
            common = {
                "slot": slot.astimezone(ET),
                "at": at.astimezone(ET),
                "underlying": ticker,
                "dte_target": target,
                "structure": s,
            }
            if isinstance(got, str) or exp is None:
                out.append(Record(**common, miss=str(got)))
                continue
            short, long = got
            out.append(
                Record(
                    **common,
                    expiration=exp,
                    dte=(exp - at.astimezone(ET).date()).days,
                    short_occ=short.symbol,
                    long_occ=long.symbol,
                    robinhood=source_quote(short, long, read_at=at, anchor_short=anchor_short),
                    alpaca=SourceQuote(status="error")
                    if other is None
                    else source_quote(
                        other.get(short.symbol),
                        other.get(long.symbol),
                        read_at=other_at,
                        anchor_short=anchor_short,
                    ),
                )
            )
    return out


def paired_dir(data_dir: Path, ticker: str) -> Path:
    """Where *ticker*'s paired rows go: a subfolder, so SPY's reader never sees them."""
    return data_dir / ticker.lower()


def append_records(data_dir: Path, records: Sequence[Record]) -> None:
    """Append *records* to their session's file (one write, so a kill cannot split a sample)."""
    by_day: dict[dt.date, list[str]] = {}
    for r in records:
        by_day.setdefault(r.slot.date(), []).append(r.model_dump_json(exclude_none=True))
    data_dir.mkdir(parents=True, exist_ok=True)
    for day, lines in by_day.items():
        with (data_dir / f"{day.isoformat()}.jsonl").open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def read_records(data_dir: Path, since: dt.date | None = None) -> list[Record]:
    """Every record on disk from *since*; the last one wins if a slot was sampled twice."""
    seen: dict[tuple[dt.datetime, str, int, str], Record] = {}
    for p in sorted(data_dir.glob("????-??-??.jsonl")):
        if since is not None and dt.date.fromisoformat(p.stem) < since:
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = Record.model_validate_json(line)
                seen[(r.slot, r.underlying, r.dte_target, r.structure)] = r
    return list(seen.values())
