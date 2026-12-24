"""Pick the option chain/quote provider by ``options_quote_source`` (E29.3, D142).

``alpaca`` (default, paper) builds Alpaca's chains and quotes behind the open-interest
merge (E2.5; Robinhood's OI first since E2.5c). ``robinhood`` (forced in ``ARC_ENV=live``) builds
:class:`arc.data.robinhood.RobinhoodMarketData`, whose quotes, OI and volume are the
venue's own; history bars still come from Alpaca (regime/VWAP keep their feed).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    import datetime as dt
    import sqlite3
    from collections.abc import Callable

    from arc.config import ArcSettings
    from arc.data.base import MarketDataProvider
    from arc.data.robinhood import RobinhoodCaller

__all__ = ["options_market", "robinhood_market"]

log = structlog.get_logger(__name__)


def robinhood_market(
    settings: ArcSettings,
    *,
    conn: sqlite3.Connection | None,
    now: Callable[[], dt.datetime],
    caller: RobinhoodCaller | None = None,
    history: MarketDataProvider | None = None,
) -> MarketDataProvider:
    """A Robinhood provider: instrument map in *conn*, the settings' rate guard."""
    from arc.data.robinhood import CallGuard, InstrumentMap, RobinhoodMarketData

    if caller is None:  # pragma: no cover - live OAuth token store + network
        from arc.broker.robinhood.data import market_data_client

        caller = market_data_client(now=now)
    return RobinhoodMarketData(
        caller,
        now=now,
        instruments=InstrumentMap(conn),
        history=history,
        guard=CallGuard(settings.robinhood_calls_per_minute),
        risk_free_rate=settings.scanner_risk_free_rate,
    )


def options_market(
    settings: ArcSettings,
    *,
    conn: sqlite3.Connection | None = None,
    now: Callable[[], dt.datetime] | None = None,
    alpaca: Callable[[], MarketDataProvider] | None = None,
    caller: RobinhoodCaller | None = None,
    merge_oi: bool = True,
) -> MarketDataProvider:
    """The option chain/quote provider for *settings* (module doc).

    *merge_oi*: wrap the Alpaca provider in the OI merge (the scan path); the
    broker ladder's re-quote reads plain Alpaca (``False``), as before E29.3.

    *alpaca*: builds the Alpaca provider (default :class:`AlpacaMarketData`); it is
    also the history source under ``robinhood``. *caller*: a Robinhood MCP caller
    (default: the stored-token client).
    """
    if alpaca is None:  # pragma: no cover - live Alpaca keys
        from arc.data.alpaca import AlpacaMarketData

        alpaca = AlpacaMarketData
    if settings.options_quote_source == "robinhood":
        from arc.utils.calendar import now_et

        log.info("market_data.source", options_quote_source="robinhood")
        try:
            history = alpaca()
        except RuntimeError as exc:  # no Alpaca keys: Robinhood's own bars
            log.warning("market_data.no_alpaca_history", error=str(exc)[:200])
            history = None
        return robinhood_market(
            settings, conn=conn, now=now or now_et, caller=caller, history=history
        )
    if not merge_oi:
        return alpaca()
    from arc.data.oi import RobinhoodOpenInterestMarket, robinhood_reader

    # E2.5c: Robinhood's open interest first, Alpaca's (when fresh) as the fallback.
    return RobinhoodOpenInterestMarket(
        alpaca(), reader=robinhood_reader(settings, conn=conn, now=now, caller=caller)
    )
