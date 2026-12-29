"""One session's closing option quotes: usable marks, implied vol, delta, at-the-money IV.

Every function reads one session's rows only, so nothing here can look ahead.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict
from scipy.stats import norm

from arc.features.vol import atm_term_points
from arc.pricing.bs import price_vectorized

if TYPE_CHECKING:
    from numpy.typing import NDArray

__all__ = [
    "DROP_REASONS",
    "IV_HI",
    "IV_LO",
    "TermPoint",
    "delta_vec",
    "implied_vol_vec",
    "quote_marks",
    "quote_rows",
    "quoted_marks",
    "term_points",
]

IV_LO = 0.01
IV_HI = 5.0
_BISECT_ITERS = 60

#: Why :func:`quote_rows` calls a contract untradeable; the first matching reason counts.
DROP_REASONS: tuple[str, ...] = (
    "no_quote",
    "ask_le_zero",
    "crossed_locked",
    "zero_bid",
    "wide_spread",
)


def implied_vol_vec(
    price: np.ndarray,
    spot: np.ndarray | float,
    strike: np.ndarray,
    t: np.ndarray,
    r: float,
    q: float,
    flag: np.ndarray,
) -> np.ndarray:
    """Vectorised BSM implied vol by bisection on [IV_LO, IV_HI]; NaN when not bracketed."""
    price = np.asarray(price, dtype=float)
    strike = np.asarray(strike, dtype=float)
    t = np.asarray(t, dtype=float)
    flag = np.asarray(flag)
    spot_a = np.broadcast_to(np.asarray(spot, dtype=float), price.shape)
    lo = np.full(price.shape, IV_LO)
    hi = np.full(price.shape, IV_HI)
    p_lo = price_vectorized(flag, spot_a, strike, t, r, lo, q)
    p_hi = price_vectorized(flag, spot_a, strike, t, r, hi, q)
    ok = np.isfinite(price) & (price > p_lo) & (price < p_hi) & (t > 0)
    for _ in range(_BISECT_ITERS):
        mid = 0.5 * (lo + hi)
        p_mid = price_vectorized(flag, spot_a, strike, t, r, mid, q)
        above = p_mid > price
        hi = np.where(above, mid, hi)
        lo = np.where(above, lo, mid)
    return np.where(ok, 0.5 * (lo + hi), np.nan)


def delta_vec(
    spot: float, strike: np.ndarray, t: np.ndarray, r: float, q: float, sigma: np.ndarray, is_call
) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore"):
        d1 = (np.log(spot / strike) + (r - q + 0.5 * sigma**2) * t) / (sigma * np.sqrt(t))
    df_q = np.exp(-q * t)
    return np.where(is_call, df_q * norm.cdf(d1), df_q * (norm.cdf(d1) - 1.0))


def quote_rows(
    rows: pd.DataFrame,
    spot: float,
    *,
    r: float,
    q: float = 0.0,
    max_spread_pct: float,
    spread_times: float = 1.0,
) -> tuple[pd.DataFrame, dict[str, NDArray[np.bool_]]]:
    """Every unexpired contract of one session, marked, and a mask per :data:`DROP_REASONS`.

    ``mid = (bid + ask) / 2`` and ``spread = ask - bid`` from the closing NBBO, the spread
    multiplied by *spread_times* (D217). ``quoted`` is False when any reason applies, and such a
    contract has no IV or delta:

    1. ``no_quote``: bid or ask missing;
    2. ``ask_le_zero``: ask <= 0;
    3. ``crossed_locked``: bid >= ask;
    4. ``zero_bid``: bid = 0 *and* the spread rule below fails. A zero-bid contract the spread
       rule keeps has ``sellable = False``;
    5. ``wide_spread``: ``spread / mid > max_spread_pct``.
    """
    df = rows.copy()
    df["dte"] = (pd.to_datetime(df["expiration"]) - pd.to_datetime(df["date"])).dt.days.astype(int)
    df = df[df["dte"] > 0].reset_index(drop=True)
    bid = df["bid"].to_numpy(dtype=float) if "bid" in df else np.full(len(df), np.nan)
    ask = df["ask"].to_numpy(dtype=float) if "ask" in df else np.full(len(df), np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        mid = (bid + ask) / 2.0
        spread = (ask - bid) * spread_times
        wide = ~(spread / mid <= max_spread_pct)
    no_quote = ~(np.isfinite(bid) & np.isfinite(ask))
    ask_le_zero = ~no_quote & (ask <= 0)
    crossed = ~no_quote & ~ask_le_zero & (bid >= ask)
    ok_so_far = ~(no_quote | ask_le_zero | crossed)
    zero_bid = ok_so_far & (bid <= 0) & wide
    wide_spread = ok_so_far & ~zero_bid & wide
    drop = no_quote | ask_le_zero | crossed | zero_bid | wide_spread
    df["mid"] = mid
    df["spread"] = spread
    df["quoted"] = ~drop
    df["sellable"] = ~drop & (bid > 0)
    t = df["dte"].to_numpy(dtype=float) / 365.0
    k = df["strike"].to_numpy(dtype=float)
    is_call = (df["right"].astype(str) == "call").to_numpy()
    flag = np.where(is_call, "c", "p")
    iv = implied_vol_vec(np.where(drop, np.nan, mid), spot, k, t, r, q, flag)
    df["iv"] = iv
    df["delta"] = delta_vec(spot, k, t, r, q, iv, is_call)
    masks = (no_quote, ask_le_zero, crossed, zero_bid, wide_spread)
    return df, dict(zip(DROP_REASONS, masks, strict=True))


def quoted_marks(
    rows: pd.DataFrame, spot: float, *, r: float, max_spread_pct: float, spread_times: float = 1.0
) -> pd.DataFrame:
    """The tradeable contracts of :func:`quote_rows`."""
    df, _ = quote_rows(rows, spot, r=r, max_spread_pct=max_spread_pct, spread_times=spread_times)
    return df[df["quoted"]].reset_index(drop=True)


def quote_marks(
    raw: pd.DataFrame, closes: pd.Series, *, dte_max: int
) -> dict[dt.date, pd.DataFrame]:
    """Per session, ``symbol``/``mid``/``spread`` of every two-sided closing quote.

    A held position is marked on its legs' quotes whatever their width, as live does, so this
    is looser than :func:`quoted_marks`. A quote counts when bid and ask are finite,
    ``ask > 0`` and ``bid <= ask`` (a zero bid is a valid mark for a long leg). Only sessions
    with an underlying close are kept.
    """
    if raw.empty:
        return {}
    df = raw[["date", "symbol", "expiration", "bid", "ask"]]
    dte = (pd.to_datetime(df["expiration"]) - pd.to_datetime(df["date"])).dt.days
    bid = pd.to_numeric(df["bid"], errors="coerce")
    ask = pd.to_numeric(df["ask"], errors="coerce")
    ok = (dte >= 1) & (dte <= dte_max) & bid.notna() & ask.notna() & (ask > 0) & (bid >= 0)
    ok &= bid <= ask
    df = pd.DataFrame(
        {
            "date": df["date"][ok],
            "symbol": df["symbol"][ok].astype(str),
            "mid": ((bid + ask) / 2.0)[ok],
            "spread": (ask - bid)[ok],
        }
    )
    have = set(closes.index)
    return {
        d: g[["symbol", "mid", "spread"]].reset_index(drop=True)
        for d, g in df.groupby("date", sort=True)
        if d in have
    }


class TermPoint(BaseModel):
    """ATM IV of one expiry on one session."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    expiration: dt.date
    dte: int
    iv: float


@dataclass(frozen=True)
class _Contract:
    """The ``ChainContractLike`` view of one marked-chain row."""

    expiration: dt.date
    strike: float
    implied_volatility: float | None


def term_points(chain: pd.DataFrame, spot: float, day: dt.date) -> list[TermPoint]:
    """Per-expiry ATM IV of one session's marked chain (live ``atm_term_points``)."""
    if chain.empty or spot <= 0:
        return []
    contracts = [
        _Contract(e, float(k), None if pd.isna(v) else float(v))
        for e, k, v in zip(chain["expiration"], chain["strike"], chain["iv"], strict=True)
    ]
    return [
        TermPoint(expiration=day + dt.timedelta(days=d), dte=d, iv=v)
        for d, v in atm_term_points(contracts, spot, day)
    ]
