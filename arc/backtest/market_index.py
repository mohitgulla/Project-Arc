"""Index closes for the backtest's market-regime knobs (card E28.6, D131).

The E28.6 regime-gate variant ("SMA50 with VIX percentile > 80") needs VIX's daily
closes over the whole backtest window. The live market-health job reads them from
Cboe's free ``VIX_History.csv`` (:func:`arc.ingest.options_data.fetch_index_closes`);
the backtest reads an offline copy, ``<data-dir>/market_index/<INDEX>.parquet``
(columns ``date``, ``close``), written once by ``scripts/fetch_vix_history.py``. The
sim never touches the network.

:func:`vix_high_days` applies the live ``vix_pct_1y`` definition
(:func:`arc.features.market_health.percentile_prior`: share of the prior ≤ 252 closes
strictly below the session's close, ≥ 120 prior observations) point in time: a
session's value reads closes on or before that session only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from arc.features.market_health import percentile_prior
from arc.research.closes import (  # noqa: F401 - remove in E37.4
    index_path,
    read_index_closes,
    write_index_closes,
)

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Sequence

    import pandas as pd

__all__ = [
    "vix_high_days",
    "vix_percentiles",
]


def vix_percentiles(closes: pd.Series, sessions: Sequence[dt.date]) -> dict[dt.date, float | None]:
    """VIX 1-year percentile per session (``None`` = no close that day or < 120 prior)."""
    s = closes.dropna().sort_index()
    idx = list(s.index)
    vals = [float(v) for v in s.to_numpy()]
    pos = {d: i for i, d in enumerate(idx)}
    out: dict[dt.date, float | None] = {}
    for d in sessions:
        i = pos.get(d)
        out[d] = None if i is None else percentile_prior(vals[: i + 1])
    return out


def vix_high_days(
    closes: pd.Series, sessions: Sequence[dt.date], above: float
) -> dict[dt.date, bool]:
    """``True`` when the session's VIX percentile is strictly above *above*.

    A session without a percentile counts as high (fail closed, like the live regime
    rule's missing input), so a VIX gap can only block, never open, short premium.
    """
    pct = vix_percentiles(closes, sessions)
    return {d: (p is None or p > above) for d, p in pct.items()}
