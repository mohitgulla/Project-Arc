"""Leg quotes, and whether a close may be priced from them (E6.2a). Pure: no I/O."""

from __future__ import annotations

import datetime as _dt
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from arc.models import LegIntent
from arc.structures import parse_occ

if TYPE_CHECKING:
    from collections.abc import Sequence

    from arc.config import ArcSettings
    from arc.data.base import OptionContract

__all__ = [
    "LegQuote",
    "close_quote_sanity",
    "curve_mid",
]


class LegQuote(BaseModel):
    """One leg's quote evidence, as used to price a structure (E6.2a).

    ``curve_mid`` is the leg's fair mid read off the expiry's strike curve
    (:func:`curve_mid`), ``None`` when the chain has too few neighbours.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    side: LegIntent
    ratio: int
    bid: float | None
    ask: float | None
    mid: float | None
    bid_size: float | None = None
    ask_size: float | None = None
    quote_ts: _dt.datetime | None = None
    spread_pct: float | None = None
    curve_mid: float | None = None
    tape_lag_s: float | None = Field(
        None,
        description=(
            "E10.2d: seconds the paired control chain's clock was behind the arm's when "
            "this quote was replayed from the market tape; None = a live read (wall clock)"
        ),
    )

    @property
    def sign(self) -> int:
        """+1 for a leg bought, -1 for a leg sold (per-share net convention)."""
        return self.ratio if self.side == LegIntent.LONG else -self.ratio


def curve_mid(chain: Sequence[OptionContract], symbol: str, *, neighbours: int = 6) -> float | None:
    """Fair mid of *symbol* read off its expiry's strike curve, from its neighbours only.

    A least-squares quadratic in strike through the mids of the ``neighbours``
    nearest strikes of the same expiry and type (the leg itself excluded), so one
    jittery quote cannot vouch for itself. ``None`` unless there are at least 4
    usable neighbours with at least one strike on each side. Pure.
    """
    import numpy as np

    occ = parse_occ(symbol)
    strike = float(occ.strike)
    pts: list[tuple[float, float]] = []
    for c in chain:
        if c.mid is None or c.bid is None or c.ask is None or c.bid <= 0 or c.ask < c.bid:
            continue
        o = parse_occ(c.symbol)
        if o.expiration != occ.expiration or o.kind != occ.kind or float(o.strike) == strike:
            continue
        pts.append((float(o.strike), float(c.mid)))
    pts.sort(key=lambda p: (abs(p[0] - strike), p[0]))
    near = pts[:neighbours]
    if len(near) < 4 or not (min(k for k, _ in near) < strike < max(k for k, _ in near)):
        return None
    ks = np.array([k for k, _ in near]) - strike
    ms = np.array([m for _, m in near])
    return float(np.polyfit(ks, ms, 2)[-1])  # value of the fit at the strike itself


def close_quote_sanity(
    quotes: Sequence[LegQuote], now: _dt.datetime, cfg: ArcSettings
) -> list[str]:
    """Why a close must not be priced from these leg quotes; ``[]`` when they are usable.

    Deterministic and pure (E6.2a, PLAN §6.8 data quality fails closed). Every leg:

    * ``missing``: has a bid, an ask (bid <= ask) and a quote timestamp;
    * ``stale``: quote timestamp within ``close_quote_max_age_seconds`` of *now*
      (the quote's own time, not the fetch time; a future stamp fails too). E10.2d:
      a leg replayed from a paired arm's tape (``tape_lag_s``) is aged against the
      paired chain's clock, ``now - tape_lag_s``, the age control saw;
    * ``spread``: spread <= ``close_quote_max_spread_pct`` of mid, or
      <= ``close_quote_max_spread_abs`` (a cheap wing is never unclosable);

    across legs:

    * ``skew``: leg quote times within ``close_quote_max_skew_seconds`` of each other;
    * ``off_curve``: the combo mid is within ``close_quote_max_curve_dev`` ($/share)
      of the combo read off the strike curve. This is the observed failure: the
      indicative feed's per-leg quotes jitter by $0.10-0.30 read to read while each
      looks fresh and tight, so a band built from one read can sit wholly outside
      the market. Skipped when a leg has no curve mid (chain edge).

    Each problem is ``"<code>: <detail>"``.
    """
    out: list[str] = []
    stamps: list[_dt.datetime] = []
    max_age, max_skew = cfg.close_quote_max_age_seconds, cfg.close_quote_max_skew_seconds
    max_pct, max_abs = cfg.close_quote_max_spread_pct, cfg.close_quote_max_spread_abs
    for q in quotes:
        if q.bid is None or q.ask is None or q.mid is None or q.bid > q.ask or q.quote_ts is None:
            out.append(
                f"missing: {q.symbol} has no usable quote "
                f"(bid {q.bid}, ask {q.ask}, ts {q.quote_ts})"
            )
            continue
        stamps.append(q.quote_ts)
        ref = now if q.tape_lag_s is None else now - _dt.timedelta(seconds=q.tape_lag_s)
        age = (ref - q.quote_ts).total_seconds()
        if age < 0 or age > max_age:
            clock = "" if q.tape_lag_s is None else ", paired-chain clock"
            out.append(
                f"stale: {q.symbol} quote is {age:.0f}s old "
                f"(max {max_age}s, quote {q.quote_ts.isoformat()}{clock})"
            )
        spread = q.ask - q.bid
        pct = spread / q.mid if q.mid > 0 else float("inf")
        if pct > max_pct and spread > max_abs + 1e-9:
            out.append(
                f"spread: {q.symbol} {q.bid:.2f}/{q.ask:.2f} spread {pct:.1%} of mid "
                f"(max {max_pct:.0%} or ${max_abs:.2f})"
            )
    if len(stamps) > 1:
        skew = (max(stamps) - min(stamps)).total_seconds()
        if skew > max_skew:
            out.append(f"skew: leg quote times are {skew:.0f}s apart (max {max_skew}s)")
    if quotes and all(q.mid is not None and q.curve_mid is not None for q in quotes):
        combo = sum(q.sign * (q.mid or 0.0) for q in quotes)
        fair = sum(q.sign * (q.curve_mid or 0.0) for q in quotes)
        dev = combo - fair
        if abs(dev) > cfg.close_quote_max_curve_dev + 1e-9:
            out.append(
                f"off_curve: combo mid {combo:+.2f} is {dev:+.2f} from the strike-curve "
                f"value {fair:+.2f} (max ${cfg.close_quote_max_curve_dev:.2f})"
            )
    return out
