"""Stored daily closes: the ETFs' raw closes and the Cboe index closes.

ETF closes are raw (unadjusted) consolidated daily bars: option strikes are raw prices, so
split- or dividend-adjusted closes would misprice moneyness. One parquet per ticker under
``<data-dir>/underlying_daily/``.

Index closes (VIX, VIX3M, and SPY before 2019-09) are one parquet per index under
``<data-dir>/market_index/`` (columns ``date``, ``close``). The daily ``vol_term`` job keeps
VIX and VIX3M current (E32.4); ``scripts/fetch_vix_history.py`` and
``scripts/fetch_index_rule_inputs.py`` write a file from scratch.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 — runtime in index comparisons
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import pandas as pd
import structlog

from arc.utils.calendar import ET

if TYPE_CHECKING:
    from collections.abc import Mapping

log = structlog.get_logger()

__all__ = [
    "AlpacaBarsSource",
    "BarsSource",
    "UnderlyingStore",
    "index_path",
    "load_closes",
    "read_index_closes",
    "update_index_closes",
    "write_index_closes",
]


class BarsSource(Protocol):
    """Anything that returns daily raw closes for a symbol."""

    def daily_closes(self, symbol: str, start: dt.date, end: dt.date) -> pd.Series:
        """Close per session date (``datetime.date`` index), ascending."""
        ...


class AlpacaBarsSource:  # pragma: no cover - network
    """Alpaca SIP daily bars (historical SIP is free once >15 min old)."""

    def __init__(self) -> None:
        from arc.data.alpaca import AlpacaMarketData

        self._md = AlpacaMarketData(data_feed="sip")

    def daily_closes(self, symbol: str, start: dt.date, end: dt.date) -> pd.Series:
        # Free tier rejects SIP data from the last 15 min; never ask past yesterday.
        from arc.utils.calendar import now_et

        end = min(end, now_et().date() - dt.timedelta(days=1))
        bars = self._md.history_bars(symbol, start, end, "1Day")
        idx = [b.timestamp.astimezone(ET).date() for b in bars]
        return pd.Series([b.close for b in bars], index=idx, name=symbol, dtype=float)


class UnderlyingStore:
    """Parquet cache: ``<root>/underlying_daily/<SYM>.parquet`` with columns date, close.

    E7.7 (D84) adds an optional raw ``volume`` column (shares) for the point-in-time
    universe's dollar-volume screen. :meth:`write` keeps an existing volume column for
    the dates it rewrites, so the closes-only callers never drop it.
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root) / "underlying_daily"

    def path_for(self, symbol: str) -> Path:
        return self.root / f"{symbol.upper()}.parquet"

    def read(self, symbol: str) -> pd.Series:
        p = self.path_for(symbol)
        if not p.is_file():
            return pd.Series(dtype=float, name=symbol.upper())
        df = pd.read_parquet(p)
        vals = df["close"].to_numpy(dtype=float)
        s = pd.Series(vals, index=list(df["date"]), name=symbol.upper())
        return s.sort_index()

    def read_bars(self, symbol: str) -> pd.DataFrame:
        """Columns ``close`` and ``volume`` (NaN where never fetched) by session date."""
        p = self.path_for(symbol)
        if not p.is_file():
            return pd.DataFrame({"close": [], "volume": []}, dtype=float)
        df = pd.read_parquet(p)
        vol = df["volume"].to_numpy(dtype=float) if "volume" in df.columns else float("nan")
        out = pd.DataFrame(
            {"close": df["close"].to_numpy(dtype=float), "volume": vol}, index=list(df["date"])
        )
        return out.sort_index()

    def write(self, symbol: str, closes: pd.Series) -> Path:
        old = self.read_bars(symbol)["volume"]
        vol = [old.get(d, float("nan")) for d in closes.index]
        return self._write(symbol, list(closes.index), closes.to_numpy(dtype=float), vol)

    def write_bars(self, symbol: str, bars: pd.DataFrame) -> Path:
        """Write ``close`` + ``volume`` (raw, unadjusted) indexed by session date."""
        bars = bars.sort_index()
        return self._write(
            symbol,
            list(bars.index),
            bars["close"].to_numpy(dtype=float),
            bars["volume"].to_numpy(dtype=float),
        )

    def _write(self, symbol: str, dates: list[dt.date], close: object, volume: object) -> Path:
        p = self.path_for(symbol)
        p.parent.mkdir(parents=True, exist_ok=True)
        df = pd.DataFrame({"date": dates, "close": close, "volume": volume})
        tmp = p.with_suffix(".parquet.tmp")
        df.to_parquet(tmp, index=False)
        tmp.replace(p)
        return p


def load_closes(
    store: UnderlyingStore,
    symbol: str,
    start: dt.date,
    end: dt.date,
    source: BarsSource | None = None,
) -> pd.Series:
    """Cached closes covering [start, end]; fetch from *source* when the cache falls short."""
    cached = store.read(symbol)
    have = len(cached) > 0 and min(cached.index) <= start and max(cached.index) >= end
    if not have and source is not None:
        fetched = source.daily_closes(symbol, start, end)
        merged = pd.concat([cached, fetched])
        merged = merged[~pd.Index(merged.index).duplicated(keep="last")].sort_index()
        store.write(symbol, merged)
        log.info("underlying.fetched", symbol=symbol, rows=len(fetched))
        cached = merged
    return cached[(pd.Index(cached.index) >= start) & (pd.Index(cached.index) <= end)]


def index_path(data_dir: Path | str, index: str) -> Path:
    return Path(data_dir) / "market_index" / f"{index.upper()}.parquet"


def write_index_closes(data_dir: Path | str, index: str, closes: Mapping[dt.date, float]) -> Path:
    """Write ``{date: close}`` (sorted, positive closes only); returns the path."""
    p = index_path(data_dir, index)
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted((d, float(v)) for d, v in closes.items() if v and v > 0)
    tmp = p.with_suffix(".parquet.tmp")
    pd.DataFrame(rows, columns=["date", "close"]).to_parquet(tmp, index=False)
    tmp.replace(p)
    return p


def update_index_closes(data_dir: Path | str, index: str, closes: Mapping[dt.date, float]) -> int:
    """Merge *closes* into the stored file (*closes* wins on a shared date, no date is
    dropped); returns the number of new dates. An unchanged file is not rewritten."""
    stored = read_index_closes(data_dir, index)
    old = {} if stored is None else stored.to_dict()
    merged = {**old, **{d: float(v) for d, v in closes.items() if v and v > 0}}
    if merged != old:
        write_index_closes(data_dir, index, merged)
    return len(merged) - len(old)


def read_index_closes(data_dir: Path | str, index: str) -> pd.Series | None:
    """The stored closes as a date-indexed series, or ``None`` when no file exists."""
    p = index_path(data_dir, index)
    if not p.is_file():
        return None
    df = pd.read_parquet(p)
    s = pd.Series(
        pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float),
        index=[pd.Timestamp(d).date() for d in df["date"]],
        name="close",
    )
    return s.dropna().sort_index()
