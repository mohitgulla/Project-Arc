"""The real sources, wired to the daily writer and the live reads (E34.9)."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from arc.data.index_quotes import RobinhoodIndexes
from arc.data.source import robinhood_market
from arc.inputs.daily import Update, update
from arc.inputs.live import NearExpiries, live_iv30, price_from_quote, with_live
from arc.inputs.sources import daily_reads

if TYPE_CHECKING:
    import datetime as dt
    import sqlite3
    from collections.abc import Callable, Sequence

    from arc.config import ArcSettings
    from arc.data.base import MarketDataProvider
    from arc.inputs.build import Facts

__all__ = ["LiveSources", "update_daily"]


def update_daily(
    engine: sqlite3.Connection,
    audit: sqlite3.Connection,
    settings: ArcSettings,
    *,
    alpaca: MarketDataProvider,
    clock: Callable[[], dt.datetime],
) -> Update:  # pragma: no cover - live keys and network
    # No history provider: these are Robinhood's own bars, so they can check Alpaca's.
    robinhood = robinhood_market(settings, conn=None, now=clock)
    now = clock()
    reads = daily_reads(
        now,
        alpaca=alpaca,
        robinhood=robinhood,
        audit=audit,
        contact_ua=settings.edgar_user_agent,
    )
    return update(engine, reads, now=now)


class LiveSources:  # pragma: no cover - live keys and network
    """Holds the clients for a session; :meth:`add_to` reads the values for one check."""

    def __init__(
        self,
        settings: ArcSettings,
        *,
        alpaca: MarketDataProvider,
        clock: Callable[[], dt.datetime],
    ) -> None:
        from arc.broker.robinhood.data import market_data_client

        self._settings = settings
        self._alpaca = alpaca
        self._clock = clock
        self._indexes = RobinhoodIndexes(lambda: market_data_client(now=clock))
        self._robinhood = robinhood_market(settings, conn=None, now=clock)

    def add_to(self, facts: Facts, tickers: Sequence[str]) -> Facts:
        """The time of the check is taken after this returns."""
        spread = self._settings.spot_max_spread_pct
        markets = {"alpaca": self._alpaca, "robinhood": NearExpiries(self._robinhood)}
        return with_live(
            facts,
            price=lambda: price_from_quote(
                self._robinhood.underlying_quote("SPY"), "robinhood", max_spread_pct=0.001
            ),
            vix=lambda: self._indexes.quote("VIX"),
            iv={
                t: partial(live_iv30, markets, t, clock=self._clock, max_spread_pct=spread)
                for t in tickers
            },
        )
