"""Forward daily 30-DTE IV (``iv.record``, E4.12 / D55) with a Robinhood cross-check.

For each ticker (SPY, QQQ and IWM, the active list, open underlyings, today's candidates):
the Alpaca chain for 7-75 DTE, spot from :func:`arc.data.base.market_spot` (never a
one-sided half-price mid), and :func:`arc.features.vol.atm_iv_from_chain` at 30 DTE,
stored as ``alpaca_cm30``. SPY, QQQ and up to ``iv_crosscheck_max_names`` other names
are compared with Robinhood's IV for the same at-the-money contracts (E2.5c; Cboe's
``iv30`` until its quotes began to answer 403 on 2026-11-20). A row whose
``|ours - reference|`` exceeds ``iv_crosscheck_max_pts`` carries ``detail.breach = true``,
which the monitor's ``iv_crosscheck`` check turns into an [Ops] alert; so is a day on
which no sampled name got a reference.
"""

from __future__ import annotations

import datetime as _dt
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from arc.data.base import OptionContract, market_spot
from arc.features.vol import (
    CHAIN_DTE_MAX,
    CHAIN_DTE_MIN,
    TARGET_DTE,
    atm_term_points,
    bracketing_points,
    constant_maturity_iv,
)
from arc.iv.store import FORWARD, IvRow, IvStore

if TYPE_CHECKING:
    import sqlite3

    from arc.data.base import MarketDataProvider

log = structlog.get_logger(__name__)

#: Always cross-checked (index ETFs: liquid, stable IV).
CROSSCHECK_ALWAYS = ("SPY", "QQQ")
#: The reference source stored on a cross-checked row (``detail.ref_source``).
REF_SOURCE = "robinhood"

#: Contracts of one ticker -> their reference IV by OCC symbol (decimal).
ReferenceIv = Callable[[Sequence[OptionContract]], Mapping[str, float]]


def atm_contracts(
    chain: Sequence[OptionContract], spot: float, day: _dt.date, *, target_dte: int = TARGET_DTE
) -> list[OptionContract]:
    """The contracts the 30-day IV is built on: the strike nearest *spot* on the expiries
    either side of *target_dte*."""
    own = atm_term_points(chain, spot, day)
    dtes = {p[0] for p in bracketing_points(own, target_dte=target_dte) if p is not None}
    picked: list[OptionContract] = []
    for dte in dtes:
        rows = [c for c in chain if (c.expiration - day).days == dte and c.implied_volatility]
        near = min(abs(c.strike - spot) for c in rows)
        picked += [c for c in rows if abs(abs(c.strike - spot) - near) <= 1e-9]
    return picked


def reference_iv30(
    chain: Sequence[OptionContract],
    spot: float,
    day: _dt.date,
    reference: ReferenceIv,
    *,
    target_dte: int = TARGET_DTE,
) -> float | None:
    """30-DTE IV from *reference*'s IVs of the contracts ours is built on: the strike
    nearest *spot* on the bracketing expiries. ``None`` when an expiry has no answer."""
    picked = atm_contracts(chain, spot, day, target_dte=target_dte)
    dtes = {(c.expiration - day).days for c in picked}
    ivs = reference(picked)
    points = atm_term_points(
        [c.model_copy(update={"implied_volatility": ivs.get(c.symbol)}) for c in picked], spot, day
    )
    if {p[0] for p in points} != dtes:
        return None
    return constant_maturity_iv(points, target_dte=target_dte)


@dataclass(frozen=True)
class CrossCheck:
    ticker: str
    ours: float
    ref: float | None
    max_pts: float

    @property
    def diff_pts(self) -> float | None:
        return None if self.ref is None else round((self.ours - self.ref) * 100, 2)

    @property
    def breach(self) -> bool:
        d = self.diff_pts
        return d is not None and abs(d) > self.max_pts


@dataclass
class RecordResult:
    day: _dt.date
    rows: list[IvRow] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    checks: list[CrossCheck] = field(default_factory=list)

    @property
    def breaches(self) -> list[CrossCheck]:
        return [c for c in self.checks if c.breach]

    def metrics(self) -> dict[str, Any]:
        return {
            "recorded": len(self.rows),
            "errors": len(self.errors),
            "crosscheck": {
                c.ticker: {
                    "ours": round(c.ours * 100, 2),
                    "ref": None if c.ref is None else round(c.ref * 100, 2),
                    "diff_pts": c.diff_pts,
                }
                for c in self.checks
            },
            "breaches": [c.ticker for c in self.breaches],
        }


def iv30_from_chain(
    market: MarketDataProvider,
    ticker: str,
    day: _dt.date,
    *,
    max_spread_pct: float,
    target_dte: int = TARGET_DTE,
) -> IvRow:
    """One ``alpaca_cm30`` row for *ticker* on *day* (raises ``LookupError`` if none)."""
    return iv30_and_chain(
        market, ticker, day, max_spread_pct=max_spread_pct, target_dte=target_dte
    )[0]


def iv30_and_chain(
    market: MarketDataProvider,
    ticker: str,
    day: _dt.date,
    *,
    max_spread_pct: float,
    target_dte: int = TARGET_DTE,
) -> tuple[IvRow, list[OptionContract]]:
    """:func:`iv30_from_chain` plus the chain it read (for the cross-check)."""
    spot = market_spot(market, ticker, day, max_spread_pct=max_spread_pct)
    if spot.price is None:
        msg = "no usable spot (one-sided quote and no recent close)"
        raise LookupError(msg)
    chain = market.option_chain(
        ticker, day + _dt.timedelta(days=CHAIN_DTE_MIN), day + _dt.timedelta(days=CHAIN_DTE_MAX)
    )
    points = atm_term_points(chain, spot.price, day)
    if not points:
        msg = f"no contract with an IV in the {CHAIN_DTE_MIN}-{CHAIN_DTE_MAX} DTE chain"
        raise LookupError(msg)
    lo, hi = bracketing_points(points, target_dte=target_dte)
    n_iv = sum(
        1 for c in chain if c.implied_volatility and c.implied_volatility > 0 and c.expiration > day
    )
    row = IvRow(
        ticker=ticker.upper(),
        day=day,
        iv30=constant_maturity_iv(points, target_dte=target_dte),
        method="chain_cm30",
        source=FORWARD,
        spot=round(spot.price, 4),
        spot_basis=spot.basis,
        n_contracts=n_iv,
        detail={
            "chain_contracts": len(chain),
            "bracket": [
                None if p is None else {"dte": p[0], "atm_iv": round(p[1], 6)} for p in (lo, hi)
            ],
            "expiries": len(points),
        },
    )
    return row, chain


def crosscheck_names(tickers: Sequence[str], max_names: int) -> list[str]:
    """SPY and QQQ when asked for, then the first *max_names* other tickers (input order)."""
    others = [t for t in tickers if t not in CROSSCHECK_ALWAYS][:max_names]
    return [*(t for t in CROSSCHECK_ALWAYS if t in tickers), *others]


def record_day(
    conn: sqlite3.Connection,
    market: MarketDataProvider,
    tickers: Sequence[str],
    day: _dt.date,
    *,
    now: _dt.datetime,
    max_spread_pct: float,
    reference: ReferenceIv | None,
    crosscheck_max_pts: float,
    crosscheck_max_names: int,
) -> RecordResult:
    """Record *day*'s 30-DTE IV for *tickers*; cross-check with *reference*."""
    out = RecordResult(day=day)
    wanted = list(dict.fromkeys(t.upper() for t in tickers))
    check = set(crosscheck_names(wanted, crosscheck_max_names)) if reference else set()
    for t in wanted:
        try:
            row, chain = iv30_and_chain(market, t, day, max_spread_pct=max_spread_pct)
        except Exception as exc:  # noqa: BLE001 - one ticker must not sink the rest
            out.errors[t] = str(exc)[:300]
            log.warning("iv.record_failed", ticker=t, error=str(exc))
            continue
        if t in check and reference is not None:
            try:
                ref = reference_iv30(chain, float(row.spot or 0), day, reference)
            except Exception as exc:  # noqa: BLE001 - the cross-check is best effort
                log.warning("iv.reference_failed", ticker=t, error=str(exc)[:200])
                ref = None
            cc = CrossCheck(t, row.iv30, ref, crosscheck_max_pts)
            out.checks.append(cc)
            row.detail.update(
                {
                    "ref_iv30": ref,
                    "ref_source": REF_SOURCE,
                    "ref_diff_pts": cc.diff_pts,
                    "crosscheck_max_pts": crosscheck_max_pts,
                    "breach": cc.breach,
                }
            )
        out.rows.append(row)
    IvStore(conn).upsert(out.rows, now=now)
    log.info(
        "iv.recorded",
        day=str(day),
        rows=len(out.rows),
        errors=len(out.errors),
        breaches=[c.ticker for c in out.breaches],
    )
    return out
