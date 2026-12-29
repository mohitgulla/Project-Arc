"""Values read just before a check: SPY's price, VIX, and 30-day implied volatility (E34.9).

VIX3M has no free live source, so the live VIX is compared with VIX3M's last close
(``vix_term_slope_live_pct``) beside the reading from two closes (``vix_term_slope_pct``).

Take the time of the check **after** these reads: a chain takes seconds, and a quote newer
than the check counts as future-dated.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from typing import TYPE_CHECKING

import structlog

from arc.inputs.build import Reading
from arc.iv.record import atm_contracts, iv30_and_chain
from arc.rules.inputs import Resolution
from arc.utils.calendar import ET

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from arc.data.base import MarketDataProvider, OptionContract, UnderlyingQuote
    from arc.data.robinhood import RobinhoodMarketData
    from arc.inputs.build import Facts

__all__ = ["NearExpiries", "live_iv30", "price_from_quote", "with_live"]

log = structlog.get_logger(__name__)

#: Past this age the next source is asked (``freshness.minute_1`` in config/rules.yaml).
IV_MAX_AGE = dt.timedelta(minutes=3)


def price_from_quote(quote: UnderlyingQuote, source: str, *, max_spread_pct: float) -> Reading:
    """The middle of a tight two-sided quote. The engine's 1-minute bars need no helper."""
    if not 0 < quote.bid <= quote.ask or quote.ask - quote.bid > max_spread_pct * quote.mid:
        msg = f"{quote.symbol}: no tight quote ({quote.bid} / {quote.ask})"
        raise LookupError(msg)
    return Reading(value=quote.mid, at=quote.timestamp, resolution=Resolution.QUOTE, source=source)


class NearExpiries:
    """Robinhood's chain cut to the two expiries around *dte*: the whole one needs hundreds
    of calls, and the 30-day IV reads no other expiry."""

    def __init__(self, market: RobinhoodMarketData, dte: int = 30) -> None:
        self._market = market
        self._dte = dte
        self.underlying_quote = market.underlying_quote
        self.history_bars = market.history_bars

    def option_chain(
        self, underlying: str, exp_start: dt.date, exp_end: dt.date
    ) -> list[OptionContract]:
        target = self._market.now().astimezone(ET).date() + dt.timedelta(days=self._dte)
        listed = [e for e in self._market.expirations(underlying) if exp_start <= e <= exp_end]
        near = {
            *[e for e in listed if e <= target][-1:],
            *[e for e in listed if e >= target][:1],
        }
        return [c for e in sorted(near) for c in self._market.option_chain(underlying, e, e)]


def live_iv30(
    markets: Mapping[str, MarketDataProvider],
    ticker: str,
    *,
    clock: Callable[[], dt.datetime],
    max_spread_pct: float,
) -> Reading:
    """30-day at-the-money IV now, as ``iv.record`` computes it at 15:50, from the first of
    *markets* that has a fresh one. Its time is the oldest quote it rests on."""
    failed = []
    for source, market in markets.items():
        try:
            day = clock().astimezone(ET).date()
            row, chain = iv30_and_chain(market, ticker, day, max_spread_pct=max_spread_pct)
            times = [c.quote_timestamp for c in atm_contracts(chain, float(row.spot or 0), day)]
            known = [t for t in times if t is not None]
            if not known or len(known) < len(times):
                msg = "a quote without a time"
                raise LookupError(msg)
            at = min(known)
            if clock() - at > IV_MAX_AGE:
                msg = f"quotes from {at.astimezone(ET):%Y-%m-%d %H:%M:%S}"
                raise LookupError(msg)
        except Exception as exc:  # noqa: BLE001 - the next source is asked
            failed.append(f"{source}: {str(exc)[:120]}")
            log.warning("inputs.live_iv_failed", ticker=ticker, source=source, error=failed[-1])
            continue
        return Reading(value=row.iv30, at=at, resolution=Resolution.MINUTE_1, source=source)
    msg = f"no live 30-day IV for {ticker}: {'; '.join(failed)}"
    raise LookupError(msg)


def with_live(
    facts: Facts,
    *,
    price: Callable[[], Reading] | None = None,
    vix: Callable[[], Reading] | None = None,
    iv: Mapping[str, Callable[[], Reading]] | None = None,
) -> Facts:
    """*facts* plus the live values. A failed read leaves its value out, never an old one."""

    failed: dict[str, str] = {}

    def read(what: str, source: Callable[[], Reading] | None) -> Reading | None:
        if source is None:
            return None
        try:
            return source()
        except Exception as exc:  # noqa: BLE001 - the rule then reports it as missing
            failed[what] = str(exc)[:300]
            log.warning("inputs.live_failed", what=what, error=failed[what])
            return None

    # The slow chain first, so that the price and VIX are fresh when the check starts.
    ivs = {t: r for t, source in (iv or {}).items() if (r := read(t, source))}
    vix_now, price_now = read("vix", vix), read("price", price)
    return replace(facts, iv_live=ivs, vix_live=vix_now, spy_price=price_now, failed=failed)
