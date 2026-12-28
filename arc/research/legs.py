"""Spread kinds and one priced leg: intrinsic value at expiry and defined-risk max loss."""

from __future__ import annotations

import math
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, field_validator

from arc.models import Leg, LegIntent
from arc.pricing.bs import OptionKind
from arc.structures import format_occ, is_defined_risk, max_gain_loss

if TYPE_CHECKING:
    import datetime as dt
    from collections.abc import Sequence

__all__ = [
    "CREDIT_KINDS",
    "MULT",
    "SINGLE_KINDS",
    "StrategyKind",
    "TradeLeg",
    "intrinsic",
    "max_loss",
    "nan_if_none",
]

MULT = 100.0


class StrategyKind(StrEnum):
    LONG_CALL = "long_call"
    LONG_PUT = "long_put"
    BULL_CALL = "bull_call"
    BEAR_PUT = "bear_put"
    BULL_PUT = "bull_put"
    BEAR_CALL = "bear_call"
    IRON_CONDOR = "iron_condor"


CREDIT_KINDS = frozenset({StrategyKind.BULL_PUT, StrategyKind.BEAR_CALL, StrategyKind.IRON_CONDOR})
SINGLE_KINDS = frozenset({StrategyKind.LONG_CALL, StrategyKind.LONG_PUT})


def nan_if_none(v: object) -> object:
    """JSON has no NaN: pydantic writes a NaN float as ``null``; read it back as NaN."""
    return math.nan if v is None else v


class TradeLeg(BaseModel):
    """One leg at entry. ``side`` is +1 long, -1 short; prices are per share."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    right: str
    strike: float
    side: int
    mid: float
    spread: float
    fill: float
    delta: float
    iv: float

    # A quoted wing without an IV solution has NaN greeks; only the anchor needs a delta.
    _nan_greeks = field_validator("delta", "iv", mode="before")(nan_if_none)


def intrinsic(right: str, strike: float, spot: float) -> float:
    return max(spot - strike, 0.0) if right == "call" else max(strike - spot, 0.0)


def max_loss(legs: Sequence[TradeLeg], underlying: str, expiration: dt.date) -> float | None:
    """Worst case in dollars for one contract at the fills, before fees; None = not defined-risk."""
    mleg = [
        Leg(
            occ_symbol=format_occ(
                underlying,
                expiration,
                OptionKind.CALL if lg.right == "call" else OptionKind.PUT,
                Decimal(str(lg.strike)),
            ),
            side=LegIntent.LONG if lg.side > 0 else LegIntent.SHORT,
            ratio=1,
            intent="",
            premium=Decimal(str(round(lg.fill, 6))),
        )
        for lg in legs
    ]
    if not is_defined_risk(mleg):  # e.g. a naked short put has bounded but undefined risk
        return None
    ml = max_gain_loss(mleg)[1]
    return None if ml is None else float(ml)
