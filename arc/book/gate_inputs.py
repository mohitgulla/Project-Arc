"""Market facts the gate judges a proposal on: quotes, earnings, trend, correlations, betas.

Unknown stays unknown: an earnings date nobody has is left out of ``next_earnings``, and a
contract without a quote time is left out of the quotes, so the gate fails closed on both.
"""

from __future__ import annotations

import datetime as _dt
import json
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog

from arc.betas.corr_store import corr_matrix
from arc.betas.store import betas_used
from arc.gate.cluster import corr_key
from arc.gate.inputs import MarketSnapshot, MarketTrend, Quote
from arc.utils.timestamps import to_db

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable, Mapping, Sequence

    from arc.betas.corr import CorrMatrix
    from arc.config import ArcSettings
    from arc.data.base import OptionContract

log = structlog.get_logger(__name__)

__all__ = [
    "ETF_UNDERLYINGS",
    "MARKET_TREND_TICKER",
    "cluster_correlations",
    "cluster_matrix",
    "gate_earnings",
    "market_snapshot",
    "market_trend",
    "next_earnings",
    "proposal_betas",
]

# Funds have no earnings reports. Every other underlying needs a known date
# (from the earnings connector), or the gate fails closed on short premium.
ETF_UNDERLYINGS: frozenset[str] = frozenset(
    {"SPY", "QQQ", "IWM", "DIA", "XLF", "XLE", "XLK", "XLV", "XLI", "XLY", "XLP", "XLU"}
)


def next_earnings(
    conn: sqlite3.Connection, tickers: Iterable[str], today: _dt.date
) -> dict[str, _dt.date | None]:
    """Next known earnings date per ticker, taken from the earnings connector's raw docs.

    An ETF maps to ``None`` (it has no earnings). A stock without a stored future
    date is **omitted**, meaning unknown, so the gate fails closed on short premium.
    """
    out: dict[str, _dt.date | None] = {}
    rows = conn.execute("SELECT url, tickers_hint FROM raw_docs WHERE source = 'earnings'")
    dates: dict[str, list[_dt.date]] = defaultdict(list)
    for row in rows.fetchall():
        # url: https://finnhub.io/calendar/earnings/<SYMBOL>/<YYYY-MM-DD>
        parts = str(row["url"]).rstrip("/").split("/")
        try:
            day = _dt.date.fromisoformat(parts[-1])
        except ValueError:
            continue
        for sym in json.loads(row["tickers_hint"] or "[]") or [parts[-2]]:
            dates[str(sym).upper()].append(day)
    for t in tickers:
        t = t.upper()
        future = sorted(d for d in dates.get(t, []) if d >= today)
        if future:
            out[t] = future[0]
        elif t in ETF_UNDERLYINGS:
            out[t] = None
    return out


def gate_earnings(
    conn: sqlite3.Connection,
    settings: ArcSettings,
    tickers: Iterable[str],
    today: _dt.date,
    *,
    now: _dt.datetime,
) -> dict[str, _dt.date | None]:
    """:func:`next_earnings` for the gate's blackout, tightened by Robinhood (E29.11, D143).

    With ``earnings_robinhood_gate`` off this *is* :func:`next_earnings` (nothing else is
    read). On, a ticker's date is the earlier of the two sources, so a report either one
    puts inside the trade blocks it. A ticker Finnhub leaves unknown stays unknown, and
    no unexpired ``earnings_dates`` entry at *now* means Finnhub alone.
    """
    out = next_earnings(conn, tickers, today)
    if not settings.earnings_robinhood_gate:
        return out
    row = conn.execute(
        """SELECT payload FROM context_entries
           WHERE kind = 'earnings_dates' AND valid_from <= ? AND expires_at > ?
           ORDER BY valid_from DESC, created_at DESC, rowid DESC LIMIT 1""",
        (to_db(now), to_db(now)),
    ).fetchone()
    if row is None:
        return out
    for r in json.loads(row[0])["rows"]:
        t, raw = r["ticker"], r["robinhood"]
        if t not in out or raw is None:
            continue
        day = _dt.date.fromisoformat(raw)
        known = out[t]
        if day >= today and (known is None or day < known):
            out[t] = day
    return out


#: D131 (E28.2): the market reference whose close vs SMA drives short_premium_regime.
MARKET_TREND_TICKER = "SPY"


def market_trend(
    conn: sqlite3.Connection,
    settings: ArcSettings,
    *,
    now: _dt.datetime,
    ticker: str = MARKET_TREND_TICKER,
) -> MarketTrend | None:
    """D131 (E28.2): *ticker*'s latest daily close vs ``SMA(regime_gate_ma)``, for the gate.

    Read from the newest stored ``regime`` entry for *ticker* visible at *now*
    (``valid_from <= now``, active **or expired**: a regime entry expires at the
    close, and the gate judges staleness itself from the bar date). Its
    ``technicals`` give ``close``, ``sma<ma>`` and ``bar_date``. ``None`` when
    ``regime_gate_enabled`` is off (nothing read: the pre-D131 snapshot), when no such
    entry exists, or when it carries no positive close / SMA (e.g. a pre-v7 row for
    ``regime_gate_ma`` 100): the gate then fails closed for the blocked kinds only.
    """
    if not settings.regime_gate_enabled:
        return None
    row = conn.execute(
        """SELECT payload FROM context_entries
           WHERE kind = 'regime' AND subject = ? AND status IN ('active', 'expired')
             AND valid_from <= ?
           ORDER BY valid_from DESC, created_at DESC, rowid DESC LIMIT 1""",
        (ticker, to_db(now)),
    ).fetchone()
    if row is None:
        log.info("pipeline.market_trend_missing", ticker=ticker, reason="no regime entry")
        return None
    tech = json.loads(row[0]).get("technicals") or {}
    ma = settings.regime_gate_ma
    close, sma, bar = tech.get("close"), tech.get(f"sma{ma}"), tech.get("bar_date")
    ok = all(isinstance(v, int | float) and not isinstance(v, bool) and v > 0 for v in (close, sma))
    if not ok or not bar:
        log.info("pipeline.market_trend_missing", ticker=ticker, reason=f"no close/sma{ma}")
        return None
    return MarketTrend(
        ticker=ticker,
        close=Decimal(str(close)),
        ma=ma,
        sma=Decimal(str(sma)),
        as_of=_dt.date.fromisoformat(str(bar)),
    )


def cluster_matrix(
    conn: sqlite3.Connection | None, settings: ArcSettings, *, today: _dt.date
) -> CorrMatrix | None:
    """D131 (E28.5): the stored correlation matrix the cluster cap reads *today*.

    ``None`` when ``cluster_cap_enabled`` is off (nothing read). A missing or stale
    store gives an empty matrix: every pair is then unknown and the rule ignores it.
    """
    if not settings.cluster_cap_enabled:
        return None
    return corr_matrix(conn, today)


def cluster_correlations(
    matrix: CorrMatrix | None, ticker: str, open_names: Iterable[str]
) -> dict[str, float]:
    """D131 (E28.5): ``MarketSnapshot.correlations`` for an open on *ticker*.

    *ticker*'s stored correlation with each other name in *open_names*, keyed by
    :func:`arc.gate.cluster.corr_key`; unknown pairs are left out (the gate treats
    them as not correlated). ``{}`` without a matrix (rule off).
    """
    if matrix is None:
        return {}
    me = ticker.upper()
    out: dict[str, float] = {}
    for name in open_names:
        other = name.upper()
        if other != me and (c := matrix.get(me, other)) is not None:
            out[corr_key(me, other)] = c
    return out


def market_snapshot(
    contracts: dict[str, OptionContract],
    earnings: dict[str, _dt.date | None],
    spots: Mapping[str, float | None] | None = None,
    betas: Mapping[str, float] | None = None,
    *,
    quote_ref_time: Mapping[str, _dt.datetime] | None = None,
    trend: MarketTrend | None = None,
    correlations: Mapping[str, float] | None = None,
) -> MarketSnapshot:
    """Gate quotes for the legs. A contract without a quote timestamp is left out (fails closed).

    *spots* (D57): underlying spot per root, the re-pricing spot. A ``None`` or
    non-positive spot is left out, so the gate's dollar-delta cap fails closed.
    *betas* (D62): β used per root (from :func:`proposal_betas`; already floored).
    D66: ``penny_program`` carries each contract's ``ppind`` (None = unknown).
    *quote_ref_time* (E10.2d): per leg replayed from a paired arm's tape, the paired
    chain's clock (:meth:`PricedStructure.quote_ref_times`); the gate ages those
    quotes against it. *trend* (D131, E28.2): :func:`market_trend`, the input of the
    gate's ``short_premium_regime`` rule (``None`` = unknown; opens only).
    *correlations* (D131, E28.5): :func:`cluster_correlations`, the input of the gate's
    ``cluster_cap`` rule (``None`` / missing pairs = unknown, not counted; opens only).
    """
    quotes: dict[str, Quote] = {}
    for sym, c in contracts.items():
        if c.bid is None or c.ask is None or c.quote_timestamp is None:
            continue
        quotes[sym] = Quote(
            bid=Decimal(str(c.bid)), ask=Decimal(str(c.ask)), as_of=c.quote_timestamp
        )
    spot_map = {
        root: Decimal(str(v)) for root, v in (spots or {}).items() if v is not None and v > 0
    }
    beta_map = {root: Decimal(str(v)) for root, v in (betas or {}).items()}
    return MarketSnapshot(
        quotes=quotes,
        next_earnings=earnings,
        underlying_spot=spot_map,
        underlying_beta=beta_map,
        penny_program={sym: c.penny_program for sym, c in contracts.items()},
        quote_ref_time={s: t for s, t in (quote_ref_time or {}).items() if s in quotes},
        market_trend=trend,
        correlations=dict(correlations or {}),
    )


def proposal_betas(
    conn: sqlite3.Connection | None, tickers: Sequence[str], today: _dt.date
) -> dict[str, float]:
    """D62: β used per ticker for a gate ``MarketSnapshot`` (floored; 1.0 by default)."""
    return {t: b.beta for t, b in betas_used(conn, tickers, today).items()}
