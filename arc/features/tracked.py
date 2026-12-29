"""The tracked chart indicators (E34.9, D215): logged with every rule check, never a filter.

Definitions are those of the indicator study: Wilder's ADX(14), Money Flow Index(14), EMA(8)
minus EMA(21), and the volume shelves of the last 60 sessions (high-volume nodes of a daily
volume profile: volume spread over each day's range, bins of 0.25 x ATR(14), node share >= 3%).

Every function takes completed daily bars (``high low close volume`` by session, ascending) and
returns ``None`` when they are too few. ADX and the EMAs never forget their first bar, so every
caller passes exactly :data:`WARMUP` bars: two callers then agree, and a longer history would
change the value by less than one part in a million.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import numpy as np

from arc.features.technicals import true_range, wilder_atr
from arc.features.volume_profile import build_profile

if TYPE_CHECKING:
    import pandas as pd

__all__ = ["WARMUP", "adx", "ema_gap", "money_flow_index", "volume_shelves"]

PERIOD = 14
EMA_FAST, EMA_SLOW = 8, 21
SHELF_SESSIONS = 60
SHELF_BIN_ATR = 0.25
SHELF_MIN_SHARE = 0.03
WARMUP = 250


def _columns(bars: pd.DataFrame, *names: str) -> list[np.ndarray]:
    return [bars[n].to_numpy(dtype=float) for n in names]


def _wilder(x: np.ndarray, period: int) -> np.ndarray:
    """Wilder's average from the first full window on: the mean, then smoothed."""
    out = [float(x[:period].mean())]
    for v in x[period:]:
        out.append((out[-1] * (period - 1) + float(v)) / period)
    return np.array(out)


def adx(bars: pd.DataFrame, period: int = PERIOD) -> float | None:
    if len(bars) < WARMUP:
        return None
    high, low, close = _columns(bars, "high", "low", "close")
    up, down = np.diff(high), -np.diff(low)
    plus = _wilder(np.where((up > down) & (up > 0), up, 0.0), period)
    minus = _wilder(np.where((down > up) & (down > 0), down, 0.0), period)
    total = plus + minus
    if not (_wilder(true_range(high, low, close), period) > 0).all():
        return None
    # The true range cancels out of the ratio. No movement either way is no trend.
    dx = np.divide(100 * np.abs(plus - minus), total, out=np.zeros_like(total), where=total > 0)
    return float(_wilder(dx, period)[-1])


def money_flow_index(bars: pd.DataFrame, period: int = PERIOD) -> float | None:
    if len(bars) < period + 1:
        return None
    high, low, close, volume = _columns(
        bars.iloc[-(period + 1) :], "high", "low", "close", "volume"
    )
    typical = (high + low + close) / 3
    flow, change = (typical * volume)[1:], np.diff(typical)
    up, down = float(flow[change > 0].sum()), float(flow[change < 0].sum())
    return 100 * up / (up + down) if up + down > 0 else None


def ema_gap(bars: pd.DataFrame) -> float | None:
    if len(bars) < WARMUP:
        return None
    close = bars["close"].astype(float)
    fast, slow = (close.ewm(span=n, adjust=False).mean().iloc[-1] for n in (EMA_FAST, EMA_SLOW))
    return float(fast - slow)


def volume_shelves(bars: pd.DataFrame) -> list[float] | None:
    """Prices of the shelves, ascending; an empty list when no node is heavy enough."""
    if len(bars) < WARMUP:
        return None
    atr = wilder_atr(*_columns(bars, "high", "low", "close"), PERIOD)
    if not atr:
        return None
    rows = [
        SimpleNamespace(high=h, low=lo, close=c, volume=v)
        for h, lo, c, v in zip(
            *_columns(bars.iloc[-SHELF_SESSIONS:], "high", "low", "close", "volume"), strict=True
        )
    ]
    profile = build_profile(rows, bin_width=SHELF_BIN_ATR * atr, hvn_min_share=SHELF_MIN_SHARE)
    return None if profile is None else profile.hvns
