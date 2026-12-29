"""The open book: positions grouped per structure, their max loss and net Greeks.

An open position that cannot be valued raises :class:`PortfolioError`, so no new trade is
proposed against a book nobody can price (fail closed).
"""

from __future__ import annotations

import datetime as _dt
import json
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog

from arc.betas.store import betas_used
from arc.data.base import DEFAULT_SPOT_MAX_SPREAD_PCT, market_spot
from arc.data.oi import chain_without_oi
from arc.gate.delta import delta_exposure, kind_of
from arc.gate.inputs import ClosedLot, Portfolio, Position
from arc.models import Greeks, Leg, LegIntent
from arc.store.execution import reserved_open_max_loss, reserved_opens
from arc.structures import MarketInputs, max_gain_loss, net_greeks, parse_occ
from arc.utils.calendar import ET, dte_calendar
from arc.utils.timestamps import from_db

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence

    from arc.broker.base import BrokerPosition
    from arc.data.base import MarketDataProvider

log = structlog.get_logger(__name__)

__all__ = [
    "PortfolioError",
    "book_underlyings",
    "build_portfolio",
    "deployed_book_max_loss",
    "held_portfolio",
    "open_entry_dtes",
    "opened_today_symbols",
    "portfolio_names",
]


class PortfolioError(RuntimeError):
    """Open positions could not be valued, so no new trade is proposed (fail closed)."""


def _group_legs(
    conn: sqlite3.Connection | None,
    positions: Sequence[BrokerPosition],
) -> list[tuple[str, str, list[Leg]]]:
    """Open option legs as valuation groups ``(root, label, legs)``: one per structure.

    E6.3 / Sentinel S-5: broker legs are attributed to Arc's ``open_structures``
    (:func:`arc.reconcile.attribution.attribute`), so each structure is valued on
    its own even when two share an underlying and an expiration. Legs no local
    structure accounts for are grouped by ``(root, expiration)``; the reconciler
    reports them as a mismatch. ``check_per_underlying`` sums the rows per root.
    """
    from arc.reconcile.attribution import attribute, broker_legs, holdings_from_rows

    try:
        legs, _ = broker_legs(positions)
    except ValueError as exc:
        raise PortfolioError(str(exc)) from exc
    entry = {leg.occ_symbol: leg.avg_entry_price for leg in legs}
    holdings = []
    if conn is not None:
        rows = conn.execute(
            "SELECT * FROM open_structures WHERE status = 'open' ORDER BY opened_at, id"
        ).fetchall()
        holdings = holdings_from_rows(dict(r) for r in rows)
    att = attribute(holdings, legs)
    groups: list[tuple[str, str, list[Leg]]] = [
        (
            h.ticker,
            h.structure_id,
            [
                Leg(
                    occ_symbol=sym,
                    side=LegIntent.LONG if q > 0 else LegIntent.SHORT,
                    ratio=abs(q),
                    premium=h.premiums.get(sym) or entry.get(sym),
                )
                for sym, q in sorted(h.legs.items())
                if q != 0
            ],
        )
        for h in att.attributed
    ]
    for (root, exp), group in sorted(att.leftover_groups(entry).items()):
        groups.append((root, f"{root} {exp.isoformat()}", group))
    return groups


def _entry_dtes(conn: sqlite3.Connection | None) -> dict[str, int]:
    """E22.1 (D97): ``open_structures.id -> entry DTE`` of every open structure.

    Derived (no column): the stored structure's ``dte`` as priced at the open, else
    expiry minus the ``opened_at`` ET date (:func:`arc.account_profiles.entry_dte_of`).
    A row whose structure cannot be read is left out (its legs count as unknown).
    """
    from arc.account_profiles import entry_dte_of
    from arc.models import Structure as _Structure

    if conn is None:
        return {}
    out: dict[str, int] = {}
    rows = conn.execute(
        "SELECT id, structure_json, opened_at FROM open_structures WHERE status = 'open'"
    ).fetchall()
    for sid, sj, opened_at in rows:
        try:
            out[str(sid)] = entry_dte_of(_Structure.model_validate_json(sj), opened_at)
        except ValueError:
            log.warning("portfolio.entry_dte_unreadable", structure_id=str(sid))
    return out


def open_entry_dtes(
    conn: sqlite3.Connection, positions: Sequence[BrokerPosition]
) -> list[int | None]:
    """E22.2 (D97): the entry DTE of every open position group, as the gate sees them.

    The same grouping and entry-DTE derivation :func:`build_portfolio` uses for
    ``Position.entry_dte`` (one row per attributed structure, leftover legs per
    root/expiry with ``None``), without the spot valuation, so ``quant.open`` can count
    each sleeve's free slots before it scans. Raises :class:`PortfolioError` on
    unreadable broker legs.
    """
    entry_dtes = _entry_dtes(conn)
    return [entry_dtes.get(label) for _, label, _ in _group_legs(conn, positions)]


def deployed_book_max_loss(
    conn: sqlite3.Connection, positions: Sequence[BrokerPosition], *, now: _dt.datetime
) -> Decimal:
    """D116: the book's deployed max loss without valuing it (no spot, no quotes).

    Σ max loss of the same position groups :func:`build_portfolio` builds, plus
    :func:`reserved_open_max_loss`; equal to
    ``arc.gate.caps.deployed_max_loss(build_portfolio(...))``. For prompt lines and the
    free-slots line, which run before (or without) a valued book. Raises
    :class:`PortfolioError` on a group that cannot be valued or has unbounded risk.
    """
    total = Decimal(0)
    for root, label, legs in _group_legs(conn, positions):
        try:
            _, max_loss = max_gain_loss(legs)
        except Exception as exc:
            msg = f"cannot value open {root} position ({label}): {exc}"
            raise PortfolioError(msg) from exc
        if max_loss is None:
            msg = f"open {root} position ({label}) has unbounded risk"
            raise PortfolioError(msg)
        total += max_loss
    return total + reserved_open_max_loss(conn, now=now)


def book_underlyings(
    conn: sqlite3.Connection, positions: Sequence[BrokerPosition], *, now: _dt.datetime
) -> list[str]:
    """D131 (E28.5): the open names the cluster cap counts, without valuing the book.

    The roots of :func:`build_portfolio`'s position groups plus the underlyings of the
    in-flight opens (:func:`arc.store.execution.reserved_opens`), as the gate's
    ``Portfolio.positions`` + ``reserved_underlyings`` carry them (duplicates kept; the
    rule ignores them). Raises :class:`PortfolioError` on unreadable broker legs.
    """
    roots = [root for root, _, _ in _group_legs(conn, positions)]
    return roots + [t for t, _ in reserved_opens(conn, now=now) if t]


def portfolio_names(portfolio: Portfolio) -> list[str]:
    """D131 (E28.5): the open names a gate ``Portfolio`` carries (positions + in flight)."""
    return [p.underlying for p in portfolio.positions] + list(portfolio.reserved_underlyings)


def held_portfolio(
    conn: sqlite3.Connection, positions: Sequence[BrokerPosition], *, now: _dt.datetime
) -> Portfolio:
    """D218: the portfolio a *close* is gated against: held contracts, and what opened today.

    No market data: no spot, IV, Greeks, beta or wash-sale read. The gate's closing rules
    read only ``legs`` (a close may only reduce a held leg) and ``opened_today`` (the
    day-trade rule), so valuing the rest of the book could only stop an exit, as one
    missing IV did. Never gate an open against it. Raises :class:`PortfolioError` on
    unreadable broker legs.
    """
    from arc.reconcile.attribution import broker_legs

    try:
        legs, _ = broker_legs(positions)
    except ValueError as exc:
        raise PortfolioError(str(exc)) from exc
    held: dict[str, int] = defaultdict(int)
    for leg in legs:
        held[leg.occ_symbol] += leg.qty
    return Portfolio(
        legs=dict(held),
        opened_today=frozenset(opened_today_symbols(conn, now.astimezone(ET).date())),
    )


def build_portfolio(
    conn: sqlite3.Connection,
    positions: Sequence[BrokerPosition],
    market: MarketDataProvider,
    *,
    now: _dt.datetime,
    wash_sale_days: int,
    r: float,
    spot_max_spread_pct: float = DEFAULT_SPOT_MAX_SPREAD_PCT,
    delta_breakdown: dict[str, dict[str, float | str]] | None = None,
    exclude_reserved: str | None = None,
) -> Portfolio:
    """Open option positions (max loss per underlying + net Greeks) plus recent closed lots.

    D116: ``reserved_max_loss`` is :func:`reserved_open_max_loss` (in-flight opens,
    minus *exclude_reserved*, the proposal being re-gated).

    D57: ``dollar_delta`` sums each structure's net Δ (share-eq) × its root's spot (the
    same spot its Greeks were priced at), except that a ``vertical_debit`` /
    ``long_call`` / ``long_put`` counts sign(Δ) × its max loss (D116, E3.8;
    :func:`arc.gate.delta.delta_exposure`). D62: ``beta_dollar_delta`` sums the same
    terms × the root's β used (:func:`arc.betas.store.betas_used`: stored 1y β vs SPY
    floored at 1.0; missing or stale -> 1.0). ``dollar_delta_raw`` /
    ``beta_dollar_delta_raw`` keep the plain Δ × spot sums, for display only.
    *delta_breakdown* (when given) is filled per root with ``{dollar_delta, beta,
    beta_dollar_delta, beta_source, gamma, spot, dollar_delta_raw,
    beta_dollar_delta_raw}`` for the monitor heartbeat (D87: Γ share-eq and the spot it
    was priced at, for the Tower's $Γ).

    Raises :class:`PortfolioError` when any open position cannot be valued
    (e.g. undefined risk, missing quotes): no new trade is proposed then.
    """
    today = now.astimezone(ET).date()
    open_positions: list[Position] = []
    greeks = Greeks()
    dollar_delta = Decimal(0)
    beta_dollar_delta = Decimal(0)
    dollar_delta_raw = Decimal(0)
    beta_dollar_delta_raw = Decimal(0)
    groups = _group_legs(conn, positions)
    entry_dtes = _entry_dtes(conn)
    betas = betas_used(conn, sorted({root for root, _, _ in groups}), today)
    for root, label, legs in groups:
        try:
            _, max_loss = max_gain_loss(legs)
        except Exception as exc:
            msg = f"cannot value open {root} position ({label}): {exc}"
            raise PortfolioError(msg) from exc
        if max_loss is None:
            msg = f"open {root} position ({label}) has unbounded risk"
            raise PortfolioError(msg)
        open_positions.append(
            # E22.1: legs no open structure accounts for have no entry DTE (None: the
            # gate's sleeve_max_positions counts them toward every sleeve).
            Position(underlying=root, max_loss=max_loss, entry_dte=entry_dtes.get(label))
        )
        exps = sorted({parse_occ(leg.occ_symbol).expiration for leg in legs})
        try:
            found = market_spot(market, root, today, max_spread_pct=spot_max_spread_pct)
            if found.price is None:  # E4.12: never a half-price spot from a one-sided quote
                msg = f"no usable spot for open {root} position (one-sided quote, no close)"
                raise PortfolioError(msg)
            spot = found.price
            chain = {
                parse_occ(c.symbol).format(): c
                for c in chain_without_oi(market, root, exps[0], exps[-1])
            }
            by_exp: dict[_dt.date, list[Leg]] = defaultdict(list)
            for leg in legs:
                by_exp[parse_occ(leg.occ_symbol).expiration].append(leg)
            group_delta = group_gamma = 0.0
            for exp, exp_legs in by_exp.items():
                ivs = {leg.occ_symbol: chain[leg.occ_symbol].implied_volatility for leg in exp_legs}
                if any(not v for v in ivs.values()):
                    msg = f"no IV for an open {root} leg"
                    raise PortfolioError(msg)
                g = net_greeks(
                    exp_legs,
                    MarketInputs(spot=spot, r=r, ivs={k: float(v) for k, v in ivs.items() if v}),
                    dte_calendar(today, exp),
                )
                greeks = Greeks(
                    delta=greeks.delta + g.delta,
                    gamma=greeks.gamma + g.gamma,
                    vega=greeks.vega + g.vega,
                    theta=greeks.theta + g.theta,
                )
                group_delta += g.delta
                group_gamma += g.gamma
            # D116 (E3.8): a debit vertical / long option counts sign(Δ) × max loss
            b = betas[root.upper()]
            beta_used = Decimal(str(b.beta))
            spot_d = Decimal(str(spot))
            raw = Decimal(str(group_delta)) * spot_d
            term = delta_exposure(kind_of(legs), group_delta, spot_d, max_loss)
            assert term is not None  # spot is known
            dollar_delta += term
            beta_dollar_delta += term * beta_used
            dollar_delta_raw += raw
            beta_dollar_delta_raw += raw * beta_used
            if delta_breakdown is not None:
                row = delta_breakdown.setdefault(
                    root,
                    {
                        "dollar_delta": 0.0,
                        "beta": b.beta,
                        "beta_dollar_delta": 0.0,
                        "beta_source": b.source,
                        "gamma": 0.0,
                        "spot": round(float(spot), 4),
                        "dollar_delta_raw": 0.0,
                        "beta_dollar_delta_raw": 0.0,
                    },
                )
                # D87: the Tower's gamma advisory needs Γ per root at its own spot
                row["gamma"] = float(row["gamma"]) + float(group_gamma)
                for key, add in (
                    ("dollar_delta", term),
                    ("beta_dollar_delta", term * beta_used),
                    ("dollar_delta_raw", raw),
                    ("beta_dollar_delta_raw", raw * beta_used),
                ):
                    row[key] = round(float(row[key]) + float(add), 2)
        except PortfolioError:
            raise
        except Exception as exc:
            msg = f"cannot price open {root} position: {exc}"
            raise PortfolioError(msg) from exc

    since = (now - _dt.timedelta(days=wash_sale_days)).astimezone(_dt.UTC).isoformat()
    rows = conn.execute(
        "SELECT ticker, closed_at, realized_pnl FROM tax_lots "
        "WHERE closed_at IS NOT NULL AND closed_at >= ?",
        (since,),
    ).fetchall()
    lots = [ClosedLot.from_row(dict(r)) for r in rows]
    reserved = reserved_opens(conn, now=now, exclude=exclude_reserved)
    held: dict[str, int] = defaultdict(int)
    for _, _, legs in groups:
        for leg in legs:
            held[leg.occ_symbol] += leg.ratio if leg.side == LegIntent.LONG else -leg.ratio
    return Portfolio(
        positions=open_positions,
        greeks=greeks,
        dollar_delta=dollar_delta,
        beta_dollar_delta=beta_dollar_delta,
        dollar_delta_raw=dollar_delta_raw,
        beta_dollar_delta_raw=beta_dollar_delta_raw,
        reserved_max_loss=sum((x for _, x in reserved), Decimal(0)),
        reserved_underlyings=tuple(t for t, _ in reserved if t),  # D131 (E28.5)
        closed_lots=lots,
        legs=dict(held),
        opened_today=frozenset(opened_today_symbols(conn, today)),
    )


def _structure_symbols(structure_json: str) -> list[str]:
    try:
        legs = json.loads(structure_json).get("legs", [])
    except (ValueError, AttributeError):
        return []
    return [str(leg.get("occ_symbol")) for leg in legs if isinstance(leg, dict)]


def opened_today_symbols(conn: sqlite3.Connection, day: _dt.date) -> set[str]:
    """E10.2: OCC symbols of structures opened on ET *day* (a close of one is a day trade)."""
    out: set[str] = set()
    for r in conn.execute("SELECT structure_json, opened_at FROM open_structures"):
        if from_db(r[1]).astimezone(ET).date() == day:
            out.update(_structure_symbols(r[0]))
    return out
