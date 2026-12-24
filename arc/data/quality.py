"""Option-contract data-quality checks shared by the market-data adapters.

Moved out of :mod:`arc.data.alpaca` for E29.3 (D142) so the Robinhood adapter flags
contracts by the same rules (one copy of the stale/zero-bid/missing-greeks checks).
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - runtime types in the signature

from arc.data.base import DataQualityFlag, OptionGreeks
from arc.utils.calendar import ET

__all__ = ["STALE_SECONDS", "check_quality"]

#: A quote older than this is flagged ``stale_timestamp`` (15 minutes).
STALE_SECONDS = 900


def check_quality(
    symbol: str,
    bid: float | None,
    greeks: OptionGreeks | None,
    quote_ts: dt.datetime | None,
    now: dt.datetime,
) -> list[DataQualityFlag]:
    """Run data-quality checks on a single option contract snapshot."""
    flags: list[DataQualityFlag] = []

    # Zero bid
    if bid is not None and bid == 0.0:
        flags.append(DataQualityFlag(symbol=symbol, issue="zero_bid", detail="bid=0"))

    # Missing greeks
    if greeks is None or greeks.delta is None:
        flags.append(
            DataQualityFlag(
                symbol=symbol,
                issue="missing_greeks",
                detail="greeks absent or delta=None",
            )
        )

    # Stale timestamp
    if quote_ts is not None:
        # Ensure both are tz-aware for comparison
        if quote_ts.tzinfo is None:
            quote_ts = quote_ts.replace(tzinfo=ET)
        age = (now - quote_ts).total_seconds()
        if age > STALE_SECONDS:
            flags.append(
                DataQualityFlag(
                    symbol=symbol,
                    issue="stale_timestamp",
                    detail=f"quote age {age:.0f}s > {STALE_SECONDS}s",
                )
            )

    return flags
