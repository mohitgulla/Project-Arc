"""A chosen structure re-priced at mid from a fresh chain, and its limit price."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

import structlog

from arc.book.quotes import LegQuote, close_leg_quote, curve_mid
from arc.data.base import DEFAULT_SPOT_MAX_SPREAD_PCT, market_spot
from arc.data.oi import chain_without_oi
from arc.gate.band import as_grid
from arc.models import Leg, LegIntent
from arc.scanner.iv import atm_iv
from arc.structures import MarketInputs, analyze, parse_occ

if TYPE_CHECKING:
    import datetime as _dt
    from collections.abc import Sequence

    from arc.data.base import MarketDataProvider, OptionContract
    from arc.gate.ticks import TickGrid
    from arc.models import Structure

__all__ = [
    "PricedStructure",
    "limit_price",
    "price_close_legs",
    "price_structure",
]

log = structlog.get_logger(__name__)


class PricedStructure:
    """A structure re-priced at mid from fresh quotes, plus the gate's quote map.

    ``spot`` and ``atm_iv`` (the expiry's ATM IV, ``None`` if the chain has no IVs)
    feed the E2.4 exit model. ``curve`` holds each leg's strike-curve fair mid
    (E6.2a quote check). ``tape_lags`` (E10.2d): per leg replayed from a paired arm's
    market tape, how far the paired control chain's clock was behind the arm's
    (:meth:`arc.experiments.tape.TapeReplay.tape_lag`); a leg absent was read live.
    """

    def __init__(
        self,
        structure: Structure,
        contracts: dict[str, OptionContract],
        *,
        spot: float | None = None,
        atm_iv: float | None = None,
        spot_as_of: _dt.datetime | None = None,
        curve: dict[str, float | None] | None = None,
        tape_lags: dict[str, _dt.timedelta] | None = None,
    ) -> None:
        self.structure = structure
        self.contracts = contracts
        self.spot = spot
        self.atm_iv = atm_iv
        self.spot_as_of = spot_as_of
        self.curve = curve or {}
        self.tape_lags = tape_lags or {}

    def quote_ref_times(self, now: _dt.datetime) -> dict[str, _dt.datetime]:
        """E10.2d: per replayed leg, the paired chain's clock at *now* (``now - lag``)."""
        return {k: now - lag for k, lag in self.tape_lags.items()}

    def leg_spreads(self) -> dict[str, float]:
        """Quoted ask − bid per leg (per share)."""
        return {
            k: c.ask - c.bid
            for k, c in self.contracts.items()
            if c.ask is not None and c.bid is not None
        }

    def leg_quotes(self) -> list[LegQuote]:
        """Per-leg quote evidence (bid, ask, sizes, quote time, spread %, curve mid)."""
        out: list[LegQuote] = []
        for leg in self.structure.legs:
            c = self.contracts.get(leg.occ_symbol)
            mid = c.mid if c is not None else None
            spread_pct = (
                (c.ask - c.bid) / mid
                if c is not None and c.bid is not None and c.ask is not None and mid
                else None
            )
            out.append(
                LegQuote(
                    symbol=leg.occ_symbol,
                    side=leg.side,
                    ratio=leg.ratio,
                    bid=c.bid if c is not None else None,
                    ask=c.ask if c is not None else None,
                    mid=mid,
                    bid_size=c.bid_size if c is not None else None,
                    ask_size=c.ask_size if c is not None else None,
                    quote_ts=c.quote_timestamp if c is not None else None,
                    spread_pct=spread_pct,
                    curve_mid=self.curve.get(leg.occ_symbol),
                    tape_lag_s=(
                        lag.total_seconds()
                        if (lag := self.tape_lags.get(leg.occ_symbol)) is not None
                        else None
                    ),
                )
            )
        return out


def price_structure(
    market: MarketDataProvider,
    legs: Sequence[tuple[str, LegIntent, int]],
    *,
    as_of: _dt.date,
    r: float,
    require_iv: bool = True,
    spot_max_spread_pct: float = DEFAULT_SPOT_MAX_SPREAD_PCT,
) -> PricedStructure:
    """Fetch the chain for the legs' expiry and rebuild the structure at current mids.

    Spot comes from :func:`arc.data.base.market_spot` (E4.12): with no usable spot an
    entry raises ``LookupError``; an exit (``require_iv=False``) is priced at mids with
    ``spot=None`` and no Greeks.

    Raises ``LookupError`` if a leg is missing from the chain, has no usable quote,
    or (with ``require_iv``, the default) has no implied volatility (None, <= 0 or
    NaN). Without an IV on every leg the structure's Greeks cannot be computed, and
    all-zero Greeks would slip past the gate's Greek caps (PLAN §6.8: data quality
    fails the proposal closed).

    ``require_iv=False`` needs mids only, not Greeks (the between-step price check of a
    working order); Greeks are then left at zero when any IV is missing. A close is priced
    by :func:`price_close_legs`.
    """
    occs = [parse_occ(sym) for sym, _, _ in legs]
    root = occs[0].root
    exp = occs[0].expiration
    chain = {parse_occ(c.symbol).format(): c for c in chain_without_oi(market, root, exp, exp)}
    uq = market.underlying_quote(root)
    found = market_spot(market, root, as_of, max_spread_pct=spot_max_spread_pct, quote=uq)
    spot = found.price
    if spot is None and require_iv:
        # E4.12: fail closed rather than price off a one-sided (half-price) mid.
        msg = f"no usable spot for {root} (one-sided quote and no recent close)"
        raise LookupError(msg)
    out_legs: list[Leg] = []
    used: dict[str, OptionContract] = {}
    for occ, (_, side, ratio) in zip(occs, legs, strict=True):
        key = occ.format()
        c = chain.get(key)
        if c is None or c.bid is None or c.ask is None or c.mid is None:
            msg = f"no usable quote for {key}"
            raise LookupError(msg)
        iv = c.implied_volatility
        if require_iv and (iv is None or not float(iv) > 0):
            msg = f"no implied volatility for {key} (iv={iv!r}); cannot compute Greeks"
            raise LookupError(msg)
        used[key] = c
        out_legs.append(
            Leg(
                occ_symbol=key,
                side=side,
                ratio=ratio,
                premium=Decimal(str(round(c.mid, 4))),
                penny_program=c.penny_program,
            )
        )
    ivs = {
        k: float(c.implied_volatility)
        for k, c in used.items()
        if c.implied_volatility and float(c.implied_volatility) > 0
    }
    market_inputs = (
        MarketInputs(spot=spot, r=r, ivs=ivs)
        if spot is not None and len(ivs) == len(used)
        else None
    )
    chain_list = list(chain.values())
    from arc.experiments.tape import tape_lag  # noqa: PLC0415 - E10.2d, paired arms only

    lags = {k: lag for k in used if (lag := tape_lag(market, k)) is not None}
    return PricedStructure(
        analyze(out_legs, as_of=as_of, market=market_inputs),
        used,
        spot=spot,
        atm_iv=atm_iv(chain_list, spot) if spot is not None else None,
        spot_as_of=uq.timestamp,
        curve={k: curve_mid(chain_list, k) for k in used},
        tape_lags=lags,
    )


def price_close_legs(
    market: MarketDataProvider,
    legs: Sequence[tuple[str, LegIntent, int]],
    *,
    as_of: _dt.date,
) -> PricedStructure:
    """D218: the closing *legs* priced from their own quotes and nothing else.

    A sold leg with no bid counts as zero (:func:`arc.book.quotes.close_leg_quote`).
    Raises ``LookupError`` only when the chain cannot be read, a leg is missing from it, or
    a leg to buy back has no ask. Spot, ATM IV and the strike curve are extras for the exit
    model and the quote warnings: when one cannot be read it is left out, and the close is
    still priced. Greeks are zero (the gate skips the Greek caps on a close).
    """
    occs = [parse_occ(sym) for sym, _, _ in legs]
    root, exps = occs[0].root, [o.expiration for o in occs]
    try:
        chain_list = chain_without_oi(market, root, min(exps), max(exps))
    except Exception as exc:  # one failed read must not stop the other positions' exits
        msg = f"cannot read the {root} chain: {type(exc).__name__}: {str(exc)[:200]}"
        raise LookupError(msg) from exc
    chain = {parse_occ(c.symbol).format(): c for c in chain_list}
    out_legs: list[Leg] = []
    used: dict[str, OptionContract] = {}
    for occ, (_, side, ratio) in zip(occs, legs, strict=True):
        key = occ.format()
        c = close_leg_quote(chain.get(key), side)
        if c is None:
            msg = f"no usable quote for {key}"
            raise LookupError(msg)
        used[key] = c
        out_legs.append(
            Leg(
                occ_symbol=key,
                side=side,
                ratio=ratio,
                premium=Decimal(str(round(c.mid or 0.0, 4))),
                penny_program=c.penny_program,
            )
        )
    spot: float | None = None
    iv: float | None = None
    spot_as_of: _dt.datetime | None = None
    curve: dict[str, float | None] = {}
    try:
        uq = market.underlying_quote(root)
        spot = market_spot(market, root, as_of, quote=uq).price
        spot_as_of = uq.timestamp
        iv = atm_iv(chain_list, spot) if spot is not None else None
        curve = {k: curve_mid(chain_list, k) for k in used}
    except Exception as exc:  # noqa: BLE001 - extras only: they never stop a close
        log.warning("close.extras_unavailable", root=root, error=str(exc)[:200])
    from arc.experiments.tape import tape_lag  # noqa: PLC0415 - E10.2d, paired arms only

    return PricedStructure(
        analyze(out_legs, as_of=as_of),
        used,
        spot=spot,
        atm_iv=iv,
        spot_as_of=spot_as_of,
        curve=curve,
        tape_lags={k: lag for k in used if (lag := tape_lag(market, k)) is not None},
    )


def limit_price(net: Decimal, grid: TickGrid | Decimal) -> Decimal:
    """Round the mid net price onto the order's exchange grid, toward the marketable side.

    ``up`` (``ROUND_CEILING`` in signed terms) pays up by at most one increment
    on a debit and gives up at most one increment of credit (-1.6555 becomes
    -1.65 on a $0.01 grid). D66: *grid* is the order's grid
    (:func:`arc.gate.rules.grid_for`); a bare ``Decimal`` is a flat increment.
    The gate still checks the result against the combo NBBO and the grid.
    """
    return as_grid(grid).snap(net, "up")
