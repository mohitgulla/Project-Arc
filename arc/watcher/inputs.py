"""Rule inputs for the watcher, from the store and Alpaca REST (E31.2, D146).

Bars only wake the rules; no rule input reads them yet. Values keep their own data time, so
the evaluator decides what is stale. Leg quotes come from the indicative feed: good enough to
log a trigger, never to price an order.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import pandas as pd
import structlog

from arc.context.kinds import MacroCalendarPayload, VolTermPayload
from arc.context.store import ContextStore
from arc.iv.store import IvStore
from arc.models import LegIntent, Structure
from arc.rules.inputs import (
    Point,
    RawInputs,
    Resolution,
    StructureState,
    close_point,
    last_completed_session,
)
from arc.store.execution import OpenStructureRepo
from arc.structures.occ import parse_occ
from arc.utils.calendar import ET

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable, Sequence

    from arc.data.base import HistoryBar, OptionContract

__all__ = ["LiveInputs", "MarketReads", "WatchedStructure", "structure_state"]

log = structlog.get_logger(__name__)

TREND_SYMBOL = "SPY"
CLOSES_LOOKBACK = dt.timedelta(days=330)  # 200 sessions need about 290 calendar days


class MarketReads(Protocol):
    """The two reads the watcher needs (:class:`arc.data.alpaca.AlpacaMarketData`)."""

    def history_bars(
        self, symbol: str, start: dt.date, end: dt.date, timeframe: str = "1Day", *, feed: str
    ) -> list[HistoryBar]: ...

    def option_quotes(self, occ_symbols: Iterable[str]) -> dict[str, OptionContract]: ...


@dataclass(frozen=True)
class WatchedStructure:
    id: str
    ticker: str
    state: StructureState
    quoted_at: dt.datetime | None  # oldest leg quote; None when a leg has none


def _mid(c: OptionContract | None) -> float | None:
    if c is None or c.bid is None or c.ask is None or not 0 <= c.bid <= c.ask or c.ask <= 0:
        return None
    return (c.bid + c.ask) / 2


def structure_state(
    structure: Structure, entry_net: float, quotes: dict[str, OptionContract]
) -> StructureState:
    """Mark *structure* at mid. ``entry_net``: per share, + debit / - credit."""
    value: float | None = 0.0
    times: list[dt.datetime] = []
    shorts: list[Point | None] = []
    for leg in structure.legs:
        c = quotes.get(parse_occ(leg.occ_symbol).format())
        mid = _mid(c)
        at = c.quote_timestamp if c is not None else None
        sign = 1 if leg.side is LegIntent.LONG else -1
        if mid is None or at is None:
            value = None
        elif value is not None:
            value += sign * leg.ratio * mid
            times.append(at)
        if sign < 0:
            delta = c.greeks.delta if c is not None and c.greeks is not None else None
            shorts.append(
                None
                if delta is None or at is None
                else Point(value=delta, at=at, resolution=Resolution.QUOTE)
            )
    pnl = None
    if value is not None:
        pnl = Point(value=value - entry_net, at=min(times), resolution=Resolution.QUOTE)
    # A short leg without a delta may be the one nearest the money, so then none is reported.
    known = [p for p in shorts if p is not None]
    nearest = None
    if known and len(known) == len(shorts):
        nearest = max(known, key=lambda p: abs(p.value))
    return StructureState(
        expiration=min(parse_occ(leg.occ_symbol).expiration for leg in structure.legs),
        entry_credit=-entry_net if entry_net < 0 else None,
        pnl=pnl,
        short_strike_delta=nearest,
    )


class LiveInputs:
    def __init__(
        self, conn: sqlite3.Connection, market: MarketReads, symbols: Sequence[str]
    ) -> None:
        self.conn = conn
        self.market = market
        self.symbols = tuple(symbols)
        self._closes: dict[str, pd.Series] = {}
        self._iv: dict[str, Point] = {}
        self._vix: Point | None = None
        self._vix3m: Point | None = None
        self._fomc: tuple[dt.date, ...] = ()
        self._cpi: tuple[dt.date, ...] = ()

    def refresh(self, now: dt.datetime) -> None:
        """Re-read the slow inputs. A failed read keeps the old values, which then go stale."""
        done = last_completed_session(now)
        tickers = {TREND_SYMBOL, *self.symbols}
        tickers |= {str(r["ticker"]) for r in OpenStructureRepo(self.conn).list_open()}
        iv = IvStore(self.conn)
        for ticker in sorted(tickers):
            self._load_closes(ticker, done)
            series = iv.series(ticker, until=done)
            if series:
                day = max(series)
                self._iv[ticker] = close_point(series[day], day)
        self._load_vix()
        entries = ContextStore(self.conn).query(as_of=now, kinds=["macro_calendar"])
        events = MacroCalendarPayload.model_validate(entries[-1].payload).events if entries else []
        self._fomc = tuple(dt.date.fromisoformat(e.date) for e in events if e.kind == "fomc")
        self._cpi = tuple(dt.date.fromisoformat(e.date) for e in events if e.kind == "cpi")

    def _load_closes(self, ticker: str, done: dt.date) -> None:
        have = self._closes.get(ticker)
        if have is not None and have.index[-1] >= done:
            return
        try:
            bars = self.market.history_bars(ticker, done - CLOSES_LOOKBACK, done, feed="sip")
        except Exception as exc:  # noqa: BLE001 - retried at the next refresh
            log.warning("watcher.closes_failed", ticker=ticker, error=str(exc)[:200])
            return
        closes = {b.timestamp.astimezone(ET).date(): b.close for b in bars}
        if closes:
            self._closes[ticker] = pd.Series(closes).sort_index()

    def _load_vix(self) -> None:
        # The newest row in any status: its ttl is hours, but the close is good all session.
        row = self.conn.execute(
            """SELECT payload FROM context_entries WHERE kind = 'vol_term'
               ORDER BY created_at DESC, rowid DESC LIMIT 1"""
        ).fetchone()
        if row is None:
            return
        v = VolTermPayload.model_validate(json.loads(row["payload"]))
        day = dt.date.fromisoformat(v.as_of)
        self._vix = close_point(v.vix, day)
        self._vix3m = None if v.vix3m is None else close_point(v.vix3m, day)

    def raw(self, ticker: str, structure: StructureState | None = None) -> RawInputs:
        return RawInputs(
            spy_closes=self._closes.get(TREND_SYMBOL),
            underlying_closes=self._closes.get(ticker),
            vix=self._vix,
            vix3m=self._vix3m,
            atm_iv_30d=self._iv.get(ticker),
            fomc_days=self._fomc,
            cpi_days=self._cpi,
            structure=structure,
        )

    def structures(self) -> list[WatchedStructure]:
        """Every open structure, marked from one quote read. A failed read leaves no marks."""
        rows = OpenStructureRepo(self.conn).list_open()
        if not rows:
            return []
        parsed = [(r, Structure.model_validate_json(r["structure_json"])) for r in rows]
        occs = {parse_occ(leg.occ_symbol).format() for _, s in parsed for leg in s.legs}
        try:
            quotes = self.market.option_quotes(sorted(occs))
        except Exception as exc:  # noqa: BLE001 - the exit rules report the missing input
            log.warning("watcher.legs_failed", legs=len(occs), error=str(exc)[:200])
            quotes = {}
        out = []
        for r, s in parsed:
            state = structure_state(s, float(r["entry_net"]), quotes)
            at = state.pnl.at if state.pnl else None
            out.append(WatchedStructure(str(r["id"]), str(r["ticker"]), state, at))
        return out
