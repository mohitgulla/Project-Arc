"""D142 $5K fit check (card E29.7): what Arc can trade on a $5,000 margin account.

    .venv/bin/python scripts/d142_5k_fit.py --db data/arc.db --data-dir data \
        [--equity 5000] [--caps 250,500,750,1000] [--sessions 60] [--end YYYY-MM-DD] \
        [--workers 8] [--out docs/RESEARCH/d142-5k-fit.md] [--json <path>]

Report-only. The store is opened **read-only** (``connect_ro``: ``mode=ro`` +
``query_only``); the history cache is only read; no broker, MCP or LLM is called and
no default changes. Every number in ``docs/RESEARCH/d142-5k-fit.md`` comes from here.

Three sources, each judged at 1 contract (D70 ``live.max_contracts_until_gate`` = 1):

1. **History replay** (the main table): the last ``--sessions`` sessions of the
   ThetaData EOD cache (closing NBBO, ``quoted`` marks, the sim's own
   :func:`arc.backtest.marks.mark_chains`). Each session's active-list names (the
   newest stored ``active_universe`` with ``as_of`` <= the session, with its tier) get
   the ``margin`` profile's backtest menu (``config/ranking.yaml``
   ``backtest.menus.margin``, both entry-DTE sleeves, 3 expiries per sleeve) through
   :func:`arc.backtest.strategies.select_legs`. Credit kinds are re-selected **per
   cap**: the live ``pct_spot`` wing is the widest gap <= 5% of spot whose 1-lot max
   loss fits the cap (D131), so a small account gets narrower wings, not zero trades.
2. **Past opens**: production ``open`` proposals (``proposals``, ``arm_id`` null).
3. **Quant menus**: the ``structures`` context items Quant offered live.

1-lot cost = max loss at the cost-model fill (mid +/- ``slippage_frac`` x spread per
leg) + round-trip fees at Robinhood's published rates (:data:`ROBINHOOD_FEES`).
Store sources have no leg spreads, so they use max loss at the recorded price + fees.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import statistics
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from arc.backtest.costs import MULTIPLIER, CostModel, load_cost_model
from arc.backtest.strategies import (
    CREDIT_KINDS,
    LegPick,
    StrategyKind,
    StrategySpec,
    pick_expirations,
    select_legs,
)
from arc.control.effective import effective_settings
from arc.gate.inputs import AccountSnapshot, MarketSnapshot, Portfolio
from arc.gate.rules import check_greek_caps
from arc.models import Leg, LegIntent, Proposal, QuantMetrics, Sizing, Structure
from arc.store.db import connect_ro
from arc.structures import analyze, format_occ
from arc.structures.analytics import MarketInputs

if TYPE_CHECKING:
    import sqlite3

    import pandas as pd

    from arc.config import ArcSettings

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO / "docs" / "RESEARCH" / "d142-5k-fit.md"
FEES_READ = "2026-12-23"
FEE_SOURCES = (
    "https://robinhood.com/us/en/support/articles/trading-fees-on-robinhood/",
    "https://cdn.robinhood.com/assets/robinhood/legal/RHF%20Fee%20Schedule.pdf",
)

#: Robinhood Financial, stock/ETF options (fee page + RHF fee schedule, read
#: 2026-12-23): $0 commission and $0 contract fee; a combined ORF + OCC fee of $0.04
#: per contract, buys and sells; CAT $0.0003 per contract; FINRA TAF $0.00329 per
#: contract sold (paused 2026-10-01 → 2026-12-31, so it applies from the first live
#: session 2027-01-04); SEC $20.60 per $1M of sale principal. The cost model's field
#: names are Alpaca's: the combined $0.04 sits in ``orf_per_contract``.
ROBINHOOD_FEES: dict[str, float] = {
    "commission_per_contract": 0.0,
    "orf_per_contract": 0.04,
    "occ_per_contract": 0.0,
    "cat_per_share": 0.000003,  # $0.0003 per contract / 100 shares
    "taf_per_contract_sell": 0.00329,
    "sec_rate_sell": 0.0000206,
}

GROUPS = ("debit vertical", "credit vertical", "iron condor", "long single")
_GROUP = {
    StrategyKind.BULL_CALL: "debit vertical",
    StrategyKind.BEAR_PUT: "debit vertical",
    StrategyKind.BULL_PUT: "credit vertical",
    StrategyKind.BEAR_CALL: "credit vertical",
    StrategyKind.IRON_CONDOR: "iron condor",
    StrategyKind.LONG_CALL: "long single",
    StrategyKind.LONG_PUT: "long single",
}
_STORE_GROUP = {
    "vertical_debit": "debit vertical",
    "vertical_credit": "credit vertical",
    "iron_condor": "iron condor",
    "long_call": "long single",
    "long_put": "long single",
}
TIERS = ("core", "momentum", "discovery", "trending")


def robinhood_cost(base: CostModel) -> CostModel:
    """*base* (slippage + spread estimate from ``config/costs.yaml``) at Robinhood fees."""
    return base.model_copy(update=ROBINHOOD_FEES)


# ---------------------------------------------------------------------------
# Cost of one lot
# ---------------------------------------------------------------------------


def round_trip_fees(cost: CostModel, picks: list[tuple[int, float]]) -> float:
    """Open at *picks* ``(side, price)`` and close every leg at the same price."""
    return sum(
        cost.trade_fees(1, side, price) + cost.trade_fees(1, -side, price) for side, price in picks
    )


def lot_cost(picks: list[LegPick], cost: CostModel) -> tuple[float, float, float | None]:
    """``(1-lot cost $, net premium per share at mid, width $)`` for selected legs.

    Cost = max loss at the fill price (each leg at mid +/- slippage x spread) + the
    round-trip fees. Width = the widest same-type strike gap (``None`` for one leg).
    """
    fills = [(p.side, cost.fill(p.mid, p.spread, p.side)) for p in picks]  # type: ignore[arg-type]
    net_fill = sum(s * f for s, f in fills)
    net_mid = sum(p.side * p.mid for p in picks)
    by: dict[str, list[float]] = defaultdict(list)
    for p in picks:
        by[p.right].append(p.strike)
    width = max((max(v) - min(v) for v in by.values()), default=0.0) or None
    if len(picks) == 1 or net_mid > 0:  # debit: the premium paid is the max loss
        max_loss = net_fill * MULTIPLIER
    else:  # credit vertical / condor: one side's width - total credit
        max_loss = ((width or 0.0) + net_fill) * MULTIPLIER
    return max_loss + round_trip_fees(cost, fills), net_mid, width


def store_lot_cost(st: Structure, cost: CostModel) -> float:
    """1-lot max loss at the recorded price + round-trip fees (no spreads stored)."""
    per_leg = abs(float(st.net_debit_credit)) / max(len(st.legs), 1)
    picks = [(1 if lg.side is LegIntent.LONG else -1, per_leg) for lg in st.legs]
    return float(st.max_loss or 0) + round_trip_fees(cost, picks)


# ---------------------------------------------------------------------------
# Gate Greek caps at 1 lot (the equity-scaled rules besides the per-underlying cap)
# ---------------------------------------------------------------------------


def _legs(picks: list[LegPick], ticker: str) -> list[Leg]:
    return [
        Leg(
            occ_symbol=format_occ(
                ticker.replace(".", ""), p.expiration, p.right, Decimal(str(p.strike))
            ),
            side=LegIntent.LONG if p.side > 0 else LegIntent.SHORT,
            premium=Decimal(str(round(p.mid, 6))),
        )
        for p in picks
    ]


def greek_blocks(
    picks: list[LegPick],
    *,
    ticker: str,
    day: dt.date,
    spot: float,
    r: float,
    beta: float,
    settings: ArcSettings,
    equity: Decimal,
) -> list[str]:
    """The gate's ``check_greek_caps`` codes for 1 lot on an empty book (``[]`` = pass)."""
    try:
        legs = _legs(picks, ticker)
    except ValueError:
        return ["structure_invalid"]
    ivs: dict[str, float] = {}
    finite = [p.iv for p in picks if p.iv is not None and math.isfinite(p.iv) and p.iv > 0]
    for lg, p in zip(legs, picks, strict=True):
        iv = p.iv if p.iv is not None and math.isfinite(p.iv) and p.iv > 0 else None
        ivs[lg.occ_symbol] = iv if iv is not None else (finite[0] if finite else 0.3)
    try:
        st = analyze(legs, as_of=day, market=MarketInputs(spot=spot, r=r, ivs=ivs))
    except ValueError:
        return ["structure_invalid"]
    ml = max(st.max_loss or Decimal(0), Decimal(0))
    prop = Proposal(
        candidate_id="replay",
        structure=st,
        thesis="",
        quant=QuantMetrics(pop=0.5, ev=Decimal(0)),
        sizing=Sizing(contracts=1, notional=ml, pct_equity=min(float(ml / equity), 1.0)),
        expires_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    acct = AccountSnapshot(
        equity=equity,
        last_equity=equity,
        settled_cash=equity,
        options_buying_power=equity,
        as_of=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
    )
    root = ticker.replace(".", "")
    mkt = MarketSnapshot(
        underlying_spot={root: Decimal(str(spot))},
        underlying_beta={root: Decimal(str(beta))},
    )
    return sorted({v.code.value for v in check_greek_caps(prop, acct, Portfolio(), mkt, settings)})


# ---------------------------------------------------------------------------
# History replay (one worker per ticker)
# ---------------------------------------------------------------------------


@dataclass
class Slot:
    """One menu slot (spec x expiry) on one name-session, at one cap (credit) or all."""

    ticker: str
    day: str
    tier: str
    group: str
    kind: str
    spec: str
    cap: float | None  # credit kinds: the wing_cap it was selected at (None = uncapped)
    cost: float
    premium: float  # net per share at mid (+ debit, - credit)
    width: float | None
    spot: float
    greek_blocks: list[str]


@dataclass
class Job:
    ticker: str
    days: dict[str, str]  # session -> tier
    data_dir: str
    specs: list[StrategySpec]
    caps: list[float]
    min_credit_width: float
    rate: float
    beta: float
    settings: ArcSettings
    equity: Decimal
    cost: CostModel
    max_spread_pct: float
    fallback: str


def _credit_ok(net_mid: float, width: float | None, floor: float) -> bool:
    return width is not None and width > 0 and (-net_mid / width) >= floor


#: Wing caps tried below the target cap: ``select_legs`` fits the wing on max loss at
#: mid (the scanner adds entry costs), so slippage + fees can push a mid-fitted wing
#: just over the cap; a narrower wing then stands in, as the live scanner would pick.
_WING_STEPS = (1.0, 0.95, 0.9, 0.85, 0.8)


def _select(
    chain: pd.DataFrame,
    spec: StrategySpec,
    spot: float,
    exp: dt.date,
    cap: float | None,
    job: Job,
) -> tuple[list[LegPick], float, float, float | None] | None:
    """A credit kind's legs at *cap* (``None`` = uncapped), credit/width floor applied.

    Returns the first wing (widest first) whose 1-lot cost fits *cap*, else the
    widest one at the cap (which then does not fit), else ``None``.
    """
    first: tuple[list[LegPick], float, float, float | None] | None = None
    for k in (1.0,) if cap is None else _WING_STEPS:
        s = spec.model_copy(update={"wing_cap": None if cap is None else cap * k})
        picks = select_legs(chain, s, spot, exp)
        if picks is None:
            continue
        cost, net_mid, width = lot_cost(picks, job.cost)
        if not _credit_ok(net_mid, width, job.min_credit_width):
            continue
        got = (picks, cost, net_mid, width)
        if cap is None or cost <= cap:
            return got
        first = first or got
    return first


def replay_ticker(job: Job) -> tuple[str, list[Slot], int]:
    """Every menu slot of *job.ticker* on its sessions; ``(ticker, slots, sessions)``."""
    from arc.backtest.marks import RateCurve, mark_chains
    from arc.backtest.underlying import UnderlyingStore
    from arc.data.history.store import ParquetHistoryStore

    days = sorted(dt.date.fromisoformat(d) for d in job.days)
    raw = ParquetHistoryStore(job.data_dir).read("thetadata", job.ticker, days[0], days[-1])
    if raw.empty:
        return job.ticker, [], 0
    closes = UnderlyingStore(job.data_dir).read_bars(job.ticker)["close"].dropna()
    chains, _ = mark_chains(
        raw,
        closes,
        mode="quoted",
        cost=job.cost,
        rate=RateCurve(job.rate),
        dte_min=1,
        dte_max=75,
        max_spread_pct=job.max_spread_pct,
        fallback=job.fallback,  # type: ignore[arg-type]
    )
    out: list[Slot] = []
    seen = 0
    for d in days:
        chain: pd.DataFrame | None = chains.get(d)
        if chain is None or chain.empty or d not in closes.index:
            continue
        seen += 1
        spot = float(closes[d])
        tier = job.days[d.isoformat()]
        for spec in job.specs:
            credit = spec.kind in CREDIT_KINDS
            caps: list[float | None] = [None, *job.caps] if credit else [None]
            for exp in pick_expirations(chain, spec):
                for cap in caps:
                    got = _select(chain, spec, spot, exp, cap, job) if credit else None
                    if credit:
                        if got is None:
                            continue
                        picks, cost, net_mid, width = got
                    else:
                        picks = select_legs(chain, spec, spot, exp)
                        if picks is None:
                            continue
                        cost, net_mid, width = lot_cost(picks, job.cost)
                    if cost <= 0:
                        continue
                    blocks = (
                        greek_blocks(
                            picks,
                            ticker=job.ticker,
                            day=d,
                            spot=spot,
                            r=job.rate,
                            beta=job.beta,
                            settings=job.settings,
                            equity=job.equity,
                        )
                        if cost <= job.caps[-1]
                        else []
                    )
                    out.append(
                        Slot(
                            ticker=job.ticker,
                            day=d.isoformat(),
                            tier=tier,
                            group=_GROUP[spec.kind],
                            kind=str(spec.kind),
                            spec=f"{spec.label}@{exp.isoformat()}",
                            cap=cap,
                            cost=round(cost, 2),
                            premium=round(net_mid, 4),
                            width=width,
                            spot=spot,
                            greek_blocks=blocks,
                        )
                    )
    return job.ticker, out, seen


# ---------------------------------------------------------------------------
# Store reads (read-only)
# ---------------------------------------------------------------------------


def active_lists(conn: sqlite3.Connection) -> list[tuple[dt.date, dict[str, str]]]:
    """``(as_of, {ticker: tier})`` per stored active list (newest entry per as_of)."""
    by: dict[str, dict[str, str]] = {}
    for (payload,) in conn.execute(
        "SELECT payload FROM context_entries WHERE kind = 'active_universe' ORDER BY created_at"
    ):
        p = json.loads(payload)
        if p.get("as_of") and p.get("members"):
            by[p["as_of"]] = {str(m["ticker"]).upper(): m["tier"] for m in p["members"]}
    return sorted((dt.date.fromisoformat(k), v) for k, v in by.items())


def list_on(lists: list[tuple[dt.date, dict[str, str]]], day: dt.date) -> dict[str, str]:
    """The newest list with ``as_of`` <= *day* (the first list before any exists)."""
    best = lists[0][1] if lists else {}
    for as_of, members in lists:
        if as_of <= day:
            best = members
    return best


def latest_betas(conn: sqlite3.Connection) -> dict[str, float]:
    out: dict[str, float] = {}
    for t, b in conn.execute("SELECT ticker, beta FROM betas WHERE beta IS NOT NULL ORDER BY day"):
        out[str(t).upper()] = max(float(b), 1.0)
    return out


@dataclass
class StoreRow:
    source: str  # open | menu
    ticker: str
    day: str
    tier: str
    group: str
    cost: float


def store_rows(
    conn: sqlite3.Connection, cost: CostModel, lists: list[tuple[dt.date, dict[str, str]]]
) -> list[StoreRow]:
    out: list[StoreRow] = []
    for t, sj, day in conn.execute(
        "SELECT ticker, structure_json, day FROM proposals WHERE kind = 'open' AND arm_id IS NULL"
    ):
        st = Structure.model_validate_json(sj)
        g = _STORE_GROUP.get(str(st.kind.value) if st.kind else "", "other")
        d = dt.date.fromisoformat(day)
        tier = list_on(lists, d).get(str(t).upper(), "off-list")
        out.append(StoreRow("open", str(t).upper(), day, tier, g, store_lot_cost(st, cost)))
    for payload, at in conn.execute(
        "SELECT payload, created_at FROM context_entries WHERE kind = 'structures'"
    ):
        d = dt.date.fromisoformat(at[:10])
        for it in json.loads(payload).get("structures", []):
            if it.get("max_loss") is None:
                continue
            n = len(it.get("legs") or [])
            net = float(it["net_debit_credit"])
            g = (
                "long single"
                if n == 1
                else "iron condor"
                if n == 4
                else "debit vertical"
                if net > 0
                else "credit vertical"
            )
            per_leg = abs(net) / max(n, 1)
            picks = [(1 if x["side"] == "long" else -1, per_leg) for x in it["legs"]]
            c = float(it["max_loss"]) + round_trip_fees(cost, picks)
            t = str(it["ticker"]).upper()
            tier = list_on(lists, d).get(t, "off-list")
            out.append(StoreRow("menu", t, d.isoformat(), tier, g, c))
    return out


def opens_per_day(conn: sqlite3.Connection) -> tuple[list[int], list[int], int]:
    """(executed opens per active day, proposed opens per day, peak simultaneous open)."""
    ex = Counter(at[:10] for (at,) in conn.execute("SELECT opened_at FROM open_structures"))
    pr = Counter(
        d
        for (d,) in conn.execute("SELECT day FROM proposals WHERE kind = 'open' AND arm_id IS NULL")
    )
    ev: list[tuple[str, int]] = []
    for o, c in conn.execute("SELECT opened_at, closed_at FROM open_structures"):
        ev.append((o, 1))
        if c:
            ev.append((c, -1))
    n = peak = 0
    for _, e in sorted(ev):
        n += e
        peak = max(peak, n)
    return sorted(ex.values()), sorted(pr.values()), peak


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def _fits(s: Slot, cap: float) -> bool:
    """Slot *s* is a candidate at *cap*: priced at this cap (credit) and cost <= cap."""
    if s.group in ("credit vertical", "iron condor") and s.cap != cap:
        return False
    return s.cost <= cap


def _ref(s: Slot) -> bool:
    """The reference (uncapped) slot set: the denominator."""
    return s.cap is None


def name_day_share(
    slots: list[Slot], caps: list[float], key: Any
) -> dict[Any, tuple[int, dict[float, int]]]:
    """Per *key(slot)*: ``(name-days offered, {cap: name-days with >= 1 fitting slot})``."""
    offered: dict[Any, set[tuple[str, str]]] = defaultdict(set)
    fit: dict[Any, dict[float, set[tuple[str, str]]]] = defaultdict(lambda: defaultdict(set))
    for s in slots:
        k = key(s)
        nd = (s.ticker, s.day)
        if _ref(s):
            offered[k].add(nd)
        for c in caps:
            if _fits(s, c):
                fit[k][c].add(nd)
    return {k: (len(v), {c: len(fit[k][c]) for c in caps}) for k, v in offered.items()}


def slot_share(slots: list[Slot], caps: list[float], group: str) -> tuple[int, dict[float, int]]:
    ref = sum(1 for s in slots if s.group == group and _ref(s))
    return ref, {c: sum(1 for s in slots if s.group == group and _fits(s, c)) for c in caps}


def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "—"


def _med(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


def _money(x: float | None) -> str:
    return "—" if x is None else f"${x:,.0f}"


# ---------------------------------------------------------------------------
# Build + render
# ---------------------------------------------------------------------------


def build(
    conn: sqlite3.Connection,
    *,
    data_dir: Path,
    equity: Decimal,
    caps: list[float],
    sessions: int,
    end: dt.date | None,
    workers: int,
) -> dict[str, Any]:
    from arc.backtest.ranking import load_ranking_file
    from arc.data.history.store import ParquetHistoryStore

    settings = effective_settings(conn)
    cfg = load_ranking_file()
    bt = cfg.backtest
    base = load_cost_model()
    rh = robinhood_cost(base)
    lists = active_lists(conn)
    store = ParquetHistoryStore(data_dir)
    spy_days = sorted(store.cached_dates("thetadata", "SPY"))
    if end is not None:
        spy_days = [d for d in spy_days if d <= end]
    window = spy_days[-sessions:]
    specs: list[StrategySpec] = []
    for w in settings.entry_sleeves:
        specs += bt.specs_for(settings.account_profile, w.dte_min, w.dte_max, w.exit_policy)
    per_ticker: dict[str, dict[str, str]] = defaultdict(dict)
    for d in window:
        for t, tier in list_on(lists, d).items():
            per_ticker[t][d.isoformat()] = tier
    betas = latest_betas(conn)
    cw_floor = max((s.min_credit_width for s in specs if s.kind in CREDIT_KINDS), default=0.0)
    jobs = [
        Job(
            ticker=t,
            days=days,
            data_dir=str(data_dir),
            specs=specs,
            caps=caps,
            min_credit_width=cw_floor,
            rate=bt.risk_free_rate,
            beta=betas.get(t, 1.0),
            settings=settings,
            equity=equity,
            cost=rh,
            max_spread_pct=bt.data.max_quoted_spread_pct,
            fallback=bt.data.quoted_fallback,
        )
        for t, days in sorted(per_ticker.items())
        if store.cached_dates("thetadata", t)
    ]
    no_history = sorted(t for t in per_ticker if not store.cached_dates("thetadata", t))
    slots: list[Slot] = []
    seen: dict[str, int] = {}
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for t, rows, n in ex.map(replay_ticker, jobs):
            slots += rows
            seen[t] = n
    ex_days, pr_days, peak = opens_per_day(conn)
    return {
        "settings": settings,
        "equity": equity,
        "caps": caps,
        "window": window,
        "lists": lists,
        "per_ticker": per_ticker,
        "no_history": no_history,
        "seen": seen,
        "slots": slots,
        "store": store_rows(conn, rh, lists),
        "base_cost": base,
        "rh_cost": rh,
        "ex_days": ex_days,
        "pr_days": pr_days,
        "peak": peak,
        "n_specs": len(specs),
        "cw_floor": cw_floor,
    }


def fee_compare(alp: CostModel, rh: CostModel) -> list[tuple[str, float, float]]:
    """Round-trip fees for 1 lot of typical structures at both venues."""
    cases = [
        ("long call, $3.00 premium", [(1, 3.0)]),
        ("debit vertical, $4.00 / $2.00 legs", [(1, 4.0), (-1, 2.0)]),
        ("credit vertical, $2.00 / $1.00 legs", [(-1, 2.0), (1, 1.0)]),
        ("iron condor, 4 legs $2/$1/$2/$1", [(-1, 2.0), (1, 1.0), (-1, 2.0), (1, 1.0)]),
    ]
    return [(n, round_trip_fees(alp, p), round_trip_fees(rh, p)) for n, p in cases]


def render(res: dict[str, Any]) -> str:  # noqa: C901, PLR0912, PLR0915 - one linear report
    s: ArcSettings = res["settings"]
    eq = float(res["equity"])
    caps: list[float] = res["caps"]
    slots: list[Slot] = res["slots"]
    window: list[dt.date] = res["window"]
    rh: CostModel = res["rh_cost"]
    alp: CostModel = res["base_cost"]
    per_u = s.max_alloc_pct * eq
    open_risk = s.max_open_risk_pct * eq
    L: list[str] = []
    w = L.append
    ch = " | ".join(f"≤ ${c:,.0f}" for c in caps)
    sep = "|".join("---:" for _ in caps)

    w("# D142 · $5K margin fit check (E29.7)")
    w("")
    w(
        "Report-only. Generated by `scripts/d142_5k_fit.py` from a read-only open of the "
        "paper store and the ThetaData EOD history cache. No default is changed; section 7 "
        "lists the `config/live.yaml` starting set for the owner to pick (E29.5). Plan "
        "refs: D142 (venue, $5K, 1 contract), D131 (40% open-risk cap, credit wings), D70 "
        "(live store, 1-contract cap until the live gate)."
    )
    w("")
    w(
        f"Account: equity **${eq:,.0f}**, margin, options level 3, empty book, **1 contract** "
        f"(D70 `live.max_contracts_until_gate` = {s.live_max_contracts_until_gate}). Effective "
        f"settings (`ArcSettings` + applied `config_changes`): profile `{s.account_profile}`, "
        f"sleeves "
        + ", ".join(f"{x.name} {x.dte_min}–{x.dte_max} DTE" for x in s.entry_sleeves)
        + f"; `max_alloc_pct` {s.max_alloc_pct:g} → per-underlying cap **${per_u:,.0f}**; "
        f"`max_open_risk_pct` {s.max_open_risk_pct:g} → open-risk budget **${open_risk:,.0f}**; "
        f"`max_open_positions` {s.max_open_positions}; `portfolio_dollar_delta_cap_pct` "
        f"{s.portfolio_dollar_delta_cap_pct:g}, `portfolio_beta_delta_cap_pct` "
        f"{s.portfolio_beta_delta_cap_pct:g}, `portfolio_vega_cap_pct` "
        f"{s.portfolio_vega_cap_pct:g} (vega cap ${s.portfolio_vega_cap_pct * eq:,.0f}/vol-pt); "
        f"`daily_loss_halt_pct` {s.daily_loss_halt_pct:g} (${s.daily_loss_halt_pct * eq:,.0f})."
    )
    w("")
    w(
        "**1-lot cost** = max loss at the cost-model fill (each leg at mid ± "
        f"{rh.slippage_frac:g} × quoted spread) + round-trip fees at Robinhood rates "
        "(section 4). A structure *fits* cap $X when its 1-lot cost ≤ $X."
    )
    w("")

    # 1 ----------------------------------------------------------------------
    n_names = len(res["per_ticker"])
    hist_names = len(res["seen"])
    nd = len({(x.ticker, x.day) for x in slots})
    w("## 1. History replay: what fits, per structure kind")
    w("")
    w(
        f"Sessions **{window[0]} → {window[-1]}** ({len(window)} sessions of the ThetaData "
        f"EOD cache, closing NBBO). Names: each session's active list (newest stored "
        f"`active_universe` with `as_of` ≤ the session; {n_names} distinct names, "
        f"{hist_names} with history, {nd:,} name-sessions with a marked chain). Menu: "
        f"`config/ranking.yaml` `backtest.menus.{s.account_profile}` on both sleeves "
        f"({res['n_specs']} specs, 3 expiries per sleeve) via `select_legs`, the sim's "
        f"menu path. Credit kinds are re-selected at each cap (D131 `pct_spot`: widest "
        f"gap ≤ {s.scanner_wing_pct_spot:.0%} of spot whose 1-lot max loss fits the cap), "
        f"then credit/width ≥ {res['cw_floor']:g}; the uncapped wing is the denominator."
    )
    w("")
    if res["no_history"]:
        w(
            f"No ThetaData history (not replayed, {len(res['no_history'])}): "
            + ", ".join(res["no_history"])
            + "."
        )
        w("")
    w("**Name-sessions with at least one fitting structure of the kind** (of name-sessions")
    w("where the kind was offered at all):")
    w("")
    w(f"| kind | name-sessions offered | {ch} |")
    w(f"|---|---:|{sep}|")
    by_g = name_day_share(slots, caps, lambda x: x.group)
    any_ = name_day_share(slots, caps, lambda x: "any")
    for g in GROUPS:
        n, f = by_g.get(g, (0, dict.fromkeys(caps, 0)))
        w(f"| {g} | {n:,} | " + " | ".join(_pct(f[c], n) for c in caps) + " |")
    n, f = any_.get("any", (0, dict.fromkeys(caps, 0)))
    w(f"| **any kind** | {n:,} | " + " | ".join(f"**{_pct(f[c], n)}**" for c in caps) + " |")
    w("")
    w("**Menu slots that fit** (spec × expiry; the share of the whole menu a $5K book keeps),")
    w("with the median 1-lot cost, width and premium of the uncapped menu:")
    w("")
    w(f"| kind | slots | {ch} | median cost | median width | median premium |")
    w(f"|---|---:|{sep}|---:|---:|---:|")
    for g in GROUPS:
        n, f = slot_share(slots, caps, g)
        ref = [x for x in slots if x.group == g and _ref(x)]
        mc = _med([x.cost for x in ref])
        mw = _med([x.width for x in ref if x.width])
        mp = _med([abs(x.premium) for x in ref])
        w(
            f"| {g} | {n:,} | "
            + " | ".join(_pct(f[c], n) for c in caps)
            + f" | {_money(mc)} | {'—' if mw is None else f'${mw:,.2f}'} | "
            + f"{'—' if mp is None else f'${mp:,.2f}'} |"
        )
    w("")
    w("Median 1-lot cost of the structures that fit, per cap (what a trade costs when it fits):")
    w("")
    w(f"| kind | {ch} |")
    w(f"|---|{sep}|")
    for g in GROUPS:
        cells = []
        for c in caps:
            m = _med([x.cost for x in slots if x.group == g and _fits(x, c)])
            cells.append(_money(m))
        w(f"| {g} | " + " | ".join(cells) + " |")
    w("")
    # greek caps
    gb = Counter()
    gtot = 0
    for x in slots:
        if _fits(x, caps[-1]):
            gtot += 1
            for b in x.greek_blocks:
                gb[b] += 1
    w(
        f"**Gate Greek caps at 1 lot** (`check_greek_caps` on an empty ${eq:,.0f} book, "
        f"β from `betas`): of {gtot:,} slots that fit ${caps[-1]:,.0f}, "
        + (
            ", ".join(f"`{k}` blocks {v:,} ({_pct(v, gtot)})" for k, v in gb.most_common())
            if gb
            else "none fails a Greek cap"
        )
        + ". "
        "Debit kinds count sign(Δ) × max loss toward the $Δ caps (D116), so at ≤ $1,000 "
        f"they never reach the ${s.portfolio_dollar_delta_cap_pct * eq:,.0f} $Δ cap; the "
        f"${s.portfolio_vega_cap_pct * eq:,.0f}/vol-pt vega cap is the one that can bind."
    )
    w("")

    # 2 ----------------------------------------------------------------------
    w("## 2. Per tier")
    w("")
    w("Name-sessions with at least one fitting structure, per tier and kind (tier = the")
    w("name's tier on that session's active list):")
    w("")
    w(f"| tier | kind | name-sessions | {ch} |")
    w(f"|---|---|---:|{sep}|")
    by_tg = name_day_share(slots, caps, lambda x: (x.tier, x.group))
    by_t = name_day_share(slots, caps, lambda x: x.tier)
    for t in TIERS:
        if t not in by_t:
            continue
        n, f = by_t[t]
        w(f"| **{t}** | any | {n:,} | " + " | ".join(f"**{_pct(f[c], n)}**" for c in caps) + " |")
        for g in GROUPS:
            if (t, g) not in by_tg:
                continue
            n, f = by_tg[(t, g)]
            w(f"| {t} | {g} | {n:,} | " + " | ".join(_pct(f[c], n) for c in caps) + " |")
    w("")
    tiers_seen = Counter()
    for days in res["per_ticker"].values():
        for tier in set(days.values()):
            tiers_seen[tier] += 1
    last_as_of, last_members = res["lists"][-1]
    last_open = max((r.day for r in res["store"] if r.source == "open"), default="—")
    w(
        "Names per tier in the window: "
        + ", ".join(f"{k} {v}" for k, v in sorted(tiers_seen.items()))
        + f". The newest stored active list is {last_as_of} ({len(last_members)} names: "
        + ", ".join(f"{k} {v}" for k, v in sorted(Counter(last_members.values()).items()))
        + f"); the last production open proposal is {last_open}. Trading is on hold, so "
        "sessions after that list replay its names."
    )
    w("")

    # 3 ----------------------------------------------------------------------
    w("## 3. Names: which fit and which never do")
    w("")
    per: dict[str, list[Slot]] = defaultdict(list)
    for x in slots:
        per[x.ticker].append(x)
    rows = []
    for t, xs in per.items():
        sess = len({x.day for x in xs})
        tiers = sorted({x.tier for x in xs})
        spot = statistics.median(x.spot for x in xs)
        cheapest = {g: _med([]) for g in GROUPS}
        for g in GROUPS:
            cs = [x.cost for x in xs if x.group == g and (x.cap is None or x.cap == caps[0])]
            cheapest[g] = min(cs) if cs else None
        share = {}
        for c in caps:
            share[c] = len({x.day for x in xs if _fits(x, c)})
        rows.append((t, tiers, spot, sess, cheapest, share))
    never = sorted(r[0] for r in rows if r[5][caps[-1]] == 0)
    only_hi = sorted(r[0] for r in rows if r[5][caps[-1]] > 0 and r[5][caps[0]] == 0)
    always = sorted(r[0] for r in rows if r[5][caps[0]] == r[3])
    no_long = sorted(
        t
        for t, xs in per.items()
        if not any(x.group == "long single" and x.cost <= caps[1] for x in xs)
    )
    w(
        f"**Never fit at any cap (≤ ${caps[-1]:,.0f}) on any session ({len(never)}):** "
        + (", ".join(never) or "none")
        + "."
    )
    w("")
    w(
        f"**Fit only above ${caps[0]:,.0f} ({len(only_hi)}):** "
        + (", ".join(only_hi) or "none")
        + f". **Fit at ${caps[0]:,.0f} on every session ({len(always)}):** "
        + (", ".join(always) or "none")
        + "."
    )
    w("")
    w(
        "Every name has some spread that fits, because a vertical's max loss scales with "
        "its wing, not the share price. The price shows in long singles: "
        f"**no long call/put ≤ ${caps[1]:,.0f} on any session ({len(no_long)}):** "
        + (", ".join(no_long) or "none")
        + "."
    )
    w("")
    w(
        "Per name: median spot, the cheapest 1-lot cost seen per kind over the window "
        f"(credit kinds at the ${caps[0]:,.0f} wing; `—` = never offered), and the sessions "
        "with at least one fitting structure, per cap."
    )
    w("")
    w(f"| ticker | tier | spot | sessions | debit vert. | credit vert. | condor | long | {ch} |")
    w(f"|---|---|---:|---:|---:|---:|---:|---:|{sep}|")
    for t, tiers, spot, sess, cheapest, share in sorted(
        rows, key=lambda r: (r[5][caps[-1]] / max(r[3], 1), r[5][caps[0]] / max(r[3], 1), r[0])
    ):
        w(
            f"| {t} | {'/'.join(tiers)} | ${spot:,.0f} | {sess} | "
            + " | ".join(_money(cheapest[g]) for g in GROUPS)
            + " | "
            + " | ".join(f"{share[c]} ({_pct(share[c], sess)})" for c in caps)
            + " |"
        )
    w("")

    # 4 ----------------------------------------------------------------------
    w("## 4. Fees: Robinhood vs Alpaca")
    w("")
    w(
        f"Robinhood read {FEES_READ} from the support article and the RHF fee schedule "
        f"({FEE_SOURCES[0]}, {FEE_SOURCES[1]}); Alpaca from `config/costs.yaml` (Alpaca "
        "Securities fee schedule rev. 2026-09-17)."
    )
    w("")
    w("| fee | Robinhood | Alpaca |")
    w("|---|---|---|")
    w("| commission / contract fee (stock + ETF options) | $0 | $0 |")
    w(
        "| options regulatory + OCC clearing, buys and sells | $0.04 / contract (combined, "
        "Robinhood's blended rate) | ORF $0.015 + OCC $0.025 = $0.04 / contract |"
    )
    w("| FINRA CAT | $0.0003 / contract | $0.000003 / share = $0.0003 / contract |")
    w(
        "| FINRA TAF, sells only | $0.00329 / contract (paused 2026-10-01 → 2026-12-31; "
        "back on 2027-01-04, our first live session) | $0.00329 / contract |"
    )
    w("| SEC fee, sells only | $20.60 per $1M of principal | 0.0000206 × trade value |")
    w(
        "| index options | $0.50 / contract (+ exchange fees; $0.35 with Gold) | +$0.50 / "
        "contract (not traded) |"
    )
    w("")
    w("Round-trip fees, 1 lot (open and close every leg):")
    w("")
    w("| structure | Alpaca | Robinhood |")
    w("|---|---:|---:|")
    fees = fee_compare(alp, rh)
    for name, a, r in fees:
        w(f"| {name} | ${a:.3f} | ${r:.3f} |")
    w("")
    same = all(abs(a - r) < 0.005 for _, a, r in fees)
    w(
        ("The two venues charge the same per-contract fees to the cent. " if same else "")
        + f"At 1 lot fees are ≤ ${max(r for _, _, r in fees):.2f} round trip, "
        f"{max(r for _, _, r in fees) / caps[0]:.2%} of a ${caps[0]:,.0f} trade, so they "
        "never decide whether a structure fits. "
        "Slippage is the real cost (the fill term above). Margin interest is not charged: "
        "defined-risk spreads hold collateral (width − credit for a credit spread), they "
        "don't borrow. Robinhood requires $2,000 of portfolio value for margin investing "
        "(FINRA minimum); level 3 spreads are margin-only, so equity below $2,000 (a 60% "
        "drawdown) would cost the account its spreads."
    )
    w("")

    # 5 ----------------------------------------------------------------------
    w("## 5. Concurrency under the 40% open-risk cap (D131)")
    w("")
    w(
        f"`open_risk_cap`: Σ open + reserved + new max loss ≤ {s.max_open_risk_pct:.0%} × "
        f"${eq:,.0f} = **${open_risk:,.0f}**. The per-underlying cap is "
        f"{s.max_alloc_pct:.0%} × equity = **${per_u:,.0f}** while deployed max loss is below "
        f"{s.alloc_tier_threshold_pct:.0%} of equity (D116), and the 40% cap keeps it below "
        f"that, so the reduced {s.max_alloc_pct_reduced:.0%} tier never engages: a per-trade "
        f"cap above ${per_u:,.0f} is clamped to ${per_u:,.0f} by the existing gate."
    )
    w("")
    w(
        "| per-trade cap | effective (≤ per-underlying) | positions at full cap | "
        "median fitting cost | positions at median | binding |"
    )
    w("|---:|---:|---:|---:|---:|---|")
    for c in caps:
        eff = min(c, per_u)
        full = int(open_risk // eff)
        med = _med([x.cost for x in slots if _fits(x, eff)])
        at_med = int(open_risk // med) if med else 0
        bind = (
            f"`max_open_positions` {s.max_open_positions} at the median"
            if at_med >= s.max_open_positions
            else "open-risk cap"
        )
        w(
            f"| ${c:,.0f} | ${eff:,.0f} | {full} | {_money(med)} | "
            f"{min(at_med, s.max_open_positions)} | {bind} |"
        )
    w("")
    ex_days, pr_days = res["ex_days"], res["pr_days"]
    w(
        f"Paper production for scale (store since the D80 reset): executed opens per "
        f"active day median {_med([float(x) for x in ex_days]) or 0:g} (max "
        f"{max(ex_days, default=0)}, {sum(ex_days)} opens on {len(ex_days)} days); proposed "
        f"opens per day median {_med([float(x) for x in pr_days]) or 0:g} (max "
        f"{max(pr_days, default=0)}); peak simultaneous open structures {res['peak']}. "
        f"The sleeves cap positions at "
        + " + ".join(f"{x.max_positions}" for x in s.entry_sleeves if x.max_positions)
        + "."
    )
    w("")

    # 6 ----------------------------------------------------------------------
    w("## 6. Cross-check on the live store (Robinhood fees, 1 lot)")
    w("")
    st_rows: list[StoreRow] = res["store"]
    for src, title in (("open", "Past proposed opens"), ("menu", "Quant menu items")):
        rs = [r for r in st_rows if r.source == src]
        if not rs:
            continue
        days = sorted({r.day for r in rs})
        w(
            f"**{title}** ({len(rs):,} rows, {days[0]} → {days[-1]}; max loss at the "
            "recorded price + fees, no slippage):"
        )
        w("")
        w(f"| kind | n | {ch} | median cost |")
        w(f"|---|---:|{sep}|---:|")
        for g in GROUPS:
            gr = [r for r in rs if r.group == g]
            if not gr:
                continue
            w(
                f"| {g} | {len(gr):,} | "
                + " | ".join(_pct(sum(r.cost <= c for r in gr), len(gr)) for c in caps)
                + f" | {_money(_med([r.cost for r in gr]))} |"
            )
        w("")
    w(
        "These were sized for the $25K paper account: Quant's credit wings were fitted "
        f"to its ${0.15 * 25000:,.0f} per-underlying cap, so the credit rows understate "
        "what a $5K book gets (its scanner fits the wing to the smaller cap, as section 1 "
        "replays). Debit and long rows are directly comparable."
    )
    w("")

    # 7 ----------------------------------------------------------------------
    w("## 7. Proposed `config/live.yaml` starting set (owner picks; nothing changed)")
    w("")
    any_n, any_f = any_.get("any", (0, dict.fromkeys(caps, 0)))
    lines = {c: _pct(any_f[c], any_n) for c in caps}
    w(
        "Every option keeps `max_contracts: 1` (D70 until the live gate) and the existing "
        "gate rules (per-underlying, open-risk, Greek caps, cluster cap) underneath. "
        "Share = name-sessions with ≥ 1 fitting structure (section 1)."
    )
    w("")
    w("| key | A · tight | B · balanced (recommended) | C · wide |")
    w("|---|---|---|---|")
    w(
        f"| `per_trade_max_loss` | $250 ({lines.get(250.0, '—')} of name-sessions) | "
        f"$500 ({lines.get(500.0, '—')}) | $750 ({lines.get(750.0, '—')}; = the "
        "per-underlying cap) |"
    )
    w(
        "| `max_open_positions` | 6 ($1,500 worst case, 30%) | 4 ($2,000 = the 40% budget) | "
        "2 ($1,500, 30%; the 40% cap allows 2 at $750) |"
    )
    w("| `max_opens_per_day` | 2 | 2 | 1 |")
    w("| `max_contracts` | 1 | 1 | 1 |")
    w(f"| one full loss as % of ${eq:,.0f} | 5% | 10% | 15% |")
    w("")
    w("Trade-offs:")
    w("")
    w(
        "- **Per-trade max loss.** The cap decides the menu, not the risk budget: a higher "
        "cap admits the high-priced names and the wider (better credit/width) wings, but "
        "each loss is a bigger share of a small account. Above $750 the per-underlying "
        "cap clamps anyway unless `max_alloc_pct` is raised for live."
    )
    w(
        "- **Max open positions.** With the 40% open-risk cap underneath, this only "
        "binds when trades are cheaper than the cap. A count equal to budget ÷ cap (B) "
        "makes the two rules agree; a smaller count (C) leaves headroom for a day with "
        "two closes and two reopens (a close frees risk at once on margin, not T+1)."
    )
    med_opens = _med([float(x) for x in ex_days]) or 0
    w(
        f"- **Max opens per day.** Paper opened a median {med_opens:g} "
        f"structures per active day (max {max(ex_days, default=0)}). 2/day fills option B's 4 "
        "slots in two sessions and limits a bad day's new risk to 2 × the cap. Robinhood "
        "trade approvals stay ON until E29.9, so every open is an owner tap anyway."
    )
    w(
        f"- **Daily loss halt.** `daily_loss_halt_pct` {s.daily_loss_halt_pct:.0%} is "
        f"${s.daily_loss_halt_pct * eq:,.0f} at ${eq:,.0f}: one $250 max loss (5%) trips it. "
        "That is the intended behaviour of a percentage halt, but the owner may want a "
        "live-specific value (e.g. 5–10%) so one stopped trade doesn't halt the day. Not "
        "changed here."
    )
    w(
        "- **Equity floor.** Robinhood's $2,000 margin minimum suggests a live kill "
        "switch on equity (e.g. halt opens below $3,000) for E29.5; owner decision."
    )
    w(
        "- **If E29.2 finds multi-leg orders are not atomic** (D142: no spreads without "
        "atomic multi-leg), only the long-single row of section 1 applies."
    )
    w("")
    w(
        "Reproduce: `.venv/bin/python scripts/d142_5k_fit.py --db data/arc.db --data-dir "
        f"data --end {window[-1]}` (store opened read-only; the history cache is only read)."
    )
    w("")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    ap.add_argument("--db", default=str(REPO / "data" / "arc.db"))
    ap.add_argument("--data-dir", default=str(REPO / "data"))
    ap.add_argument("--equity", type=Decimal, default=Decimal(5000))
    ap.add_argument("--caps", default="250,500,750,1000")
    ap.add_argument("--sessions", type=int, default=60)
    ap.add_argument("--end", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--json", default=None, help="also dump the replay slots as JSON")
    a = ap.parse_args(argv)
    caps = sorted(float(x) for x in a.caps.split(","))
    conn = connect_ro(a.db)
    try:
        res = build(
            conn,
            data_dir=Path(a.data_dir),
            equity=a.equity,
            caps=caps,
            sessions=a.sessions,
            end=a.end,
            workers=a.workers,
        )
    finally:
        conn.close()
    Path(a.out).write_text(render(res))
    if a.json:
        Path(a.json).write_text(
            json.dumps({"slots": [asdict(x) for x in res["slots"]]}, indent=None, default=str)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
