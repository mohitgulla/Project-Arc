"""Recorded Alpaca 30-day IV against the backtest's method, on days that have both (E34.9).

    PYTHONPATH=. .venv/bin/python scripts/iv_method_gap.py --audit-db data/arc.db --data-dir data

The engine reads the IV of the live Alpaca chain. The backtest computes it from ThetaData's
closing quotes (``arc.research.entry.atm_iv_30d``). This reports how far apart they are, and how
often ``iv_minus_rv_pts > 0`` would answer differently. Both sides use the same realised
volatility, so only the IV differs.

These days are after 2024-01-01, which the study reader locks. The script therefore reads the
sessions' quotes itself and computes **implied volatility only**: it picks no spread, reads no
later price of any contract and computes no trade outcome. The databases are opened read-only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pandas as pd

from arc.data.history.store import ParquetHistoryStore
from arc.features.vol import historical_vol
from arc.iv.store import FORWARD
from arc.research.closes import UnderlyingStore
from arc.research.data import RateCurve
from arc.research.entry import atm_iv_30d
from arc.research.simulate import _EntryDay, read_index_spec
from arc.rules.inputs import RV_SESSIONS
from arc.store.db import connect_ro

if TYPE_CHECKING:
    from arc.research.data import IndexData

PROVIDER = "thetadata"
SPEC = Path(__file__).resolve().parents[1] / "config/index_studies/live-gaps-expiry.yaml"


class RecordedDays:
    """The three reads ``_EntryDay`` makes, for one session at a time."""

    def __init__(self, data_dir: Path) -> None:
        self._store = ParquetHistoryStore(data_dir)
        self._underlying = UnderlyingStore(data_dir)
        self._rates = RateCurve.load(data_dir, flat=0.0, source="treasury")

    def closes(self, ticker: str) -> pd.Series:
        return self._underlying.read(ticker).dropna()

    def raw_day(self, ticker: str, day: dt.date) -> pd.DataFrame:
        return self._store.read(PROVIDER, ticker, day, day)

    def close(self, ticker: str, day: dt.date) -> float | None:
        v = self.closes(ticker).get(day)
        return None if v is None else float(v)

    def rate(self, day: dt.date) -> float:
        return self._rates.rate(day)


def gaps(audit_db: Path, data_dir: Path, tickers: list[str]) -> pd.DataFrame:
    data = RecordedDays(data_dir)
    spec = read_index_spec(SPEC)
    conn = connect_ro(audit_db)
    out: list[dict[str, Any]] = []
    for ticker in tickers:
        closes = data.closes(ticker)
        rows = conn.execute(
            "SELECT day, iv30 FROM iv_daily WHERE ticker = ? AND source = ? ORDER BY day",
            (ticker, FORWARD),
        ).fetchall()
        for day_text, recorded in rows:
            day = dt.date.fromisoformat(day_text)
            row: dict[str, Any] = {"ticker": ticker, "day": day, "alpaca": recorded * 100}
            out.append(row)
            if data.close(ticker, day) is None or data.raw_day(ticker, day).empty:
                continue
            iv = atm_iv_30d(_EntryDay(cast("IndexData", data), ticker, day, spec))
            row["theta"] = None if iv is None else iv * 100
            row["rv20"] = historical_vol(closes[pd.Index(closes.index) <= day], RV_SESSIONS) * 100
    conn.close()
    return pd.DataFrame(out, columns=["ticker", "day", "alpaca", "theta", "rv20"])


def report(df: pd.DataFrame) -> list[str]:
    out = [
        "| Ticker | Recorded days | Days with both | From | To | Mean gap | Mean abs gap "
        "| Largest | Rule flips |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    flips = []
    for ticker, all_rows in df.groupby("ticker", sort=False):
        g = all_rows.dropna(subset=["theta", "rv20"])
        if g.empty:
            out.append(f"| {ticker} | {len(all_rows)} | 0 | | | | | | |")
            continue
        gap = g["alpaca"] - g["theta"]
        flip = (g["alpaca"] > g["rv20"]) != (g["theta"] > g["rv20"])
        flips.append(g[flip])
        out.append(
            f"| {ticker} | {len(all_rows)} | {len(g)} | {g['day'].min()} | {g['day'].max()} "
            f"| {gap.mean():+.2f} | {gap.abs().mean():.2f} | {gap.abs().max():.2f} "
            f"| {int(flip.sum())} |"
        )
    out += ["", "Gap = recorded Alpaca minus ThetaData method, vol points. Flips:"]
    out += [
        f"- {r.ticker} {r.day}: IV minus RV {r.alpaca - r.rv20:+.2f} (Alpaca), "
        f"{r.theta - r.rv20:+.2f} (ThetaData method)"
        for part in flips
        for r in part.itertuples(index=False)
    ] or ["- none"]
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--audit-db", type=Path, required=True)
    p.add_argument("--data-dir", type=Path, required=True)
    p.add_argument("--tickers", nargs="+", default=["SPY", "QQQ", "IWM"])
    args = p.parse_args()
    sys.stdout.write("\n".join(report(gaps(args.audit_db, args.data_dir, args.tickers))) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
