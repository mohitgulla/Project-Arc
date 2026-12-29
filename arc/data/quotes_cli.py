"""``arc data quotes``: option quotes from one or both sources, side by side (E29.3).

Read-only. For each ticker it takes the expiry nearest ``--dte`` and the ``--strikes``
strikes either side of spot (calls and puts), then prints each source's bid/ask,
spread, quote age, IV and delta for the same OCC symbols. ``--source both`` is the
D142 evidence table (Robinhood real-time vs Alpaca indicative). Nothing is written
to a store unless ``--db`` is given (the Robinhood OCC ↔ UUID map, migration 042).
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Sequence

    from arc.data.base import MarketDataProvider, OptionContract

__all__ = ["add_data_parser", "quote_rows", "run_data"]

SOURCES = ("alpaca", "robinhood")


def add_data_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    p = sub.add_parser("data", help="Market data reads (E29.3: option quotes by source)")
    dsub = p.add_subparsers(dest="data_command", required=True)
    q = dsub.add_parser("quotes", help="Option quotes near ATM from alpaca / robinhood / both")
    q.add_argument("--source", choices=(*SOURCES, "both"), default="both")
    q.add_argument("--tickers", required=True, help="comma list, e.g. SPY,AAPL,MSFT")
    q.add_argument("--dte", type=int, default=35, help="target days to expiry (nearest)")
    q.add_argument("--strikes", type=int, default=2, help="strikes either side of spot")
    q.add_argument("--db", type=Path, help="store for the Robinhood instrument map")
    q.add_argument("--json", action="store_true")
    r = dsub.add_parser("spread-report", help="E30.6: index spread cost tables from the log")
    r.add_argument("--dir", type=Path, default=Path("data/index_spreads"))
    r.add_argument(
        "--tickers", help="comma list (default: the E30.6 names); XSP needs its own --dir"
    )
    r.add_argument("--since", type=dt.date.fromisoformat, help="first session, YYYY-MM-DD")
    r.add_argument("--min-sessions", type=int, default=10)
    r.add_argument("--out", type=Path, help="write the markdown here (default: stdout)")


def _pick(chain: Sequence[OptionContract], spot: float, n: int) -> list[OptionContract]:
    strikes = sorted({c.strike for c in chain})
    if not strikes:
        return []
    i = min(range(len(strikes)), key=lambda k: (abs(strikes[k] - spot), strikes[k]))
    keep = set(strikes[max(0, i - n) : i + n + 1])
    return sorted((c for c in chain if c.strike in keep), key=lambda c: (c.option_type, c.strike))


def _row(c: OptionContract | None, now: dt.datetime) -> dict[str, Any]:
    if c is None:
        return {"quoted": False}
    spread = c.ask - c.bid if c.bid is not None and c.ask is not None else None
    age = (now - c.quote_timestamp).total_seconds() if c.quote_timestamp else None
    return {
        "quoted": c.bid is not None and c.ask is not None,
        "bid": c.bid,
        "ask": c.ask,
        "mid": c.mid,
        "spread": None if spread is None else round(spread, 4),
        "age_s": None if age is None else round(age),
        "iv": None if c.implied_volatility is None else round(c.implied_volatility, 4),
        "iv_source": c.iv_source or ("alpaca" if c.implied_volatility else None),
        "delta": None if c.greeks is None or c.greeks.delta is None else round(c.greeks.delta, 4),
        "oi": c.open_interest,
        "flags": sorted({f.issue for f in c.quality_flags}),
    }


def quote_rows(
    providers: dict[str, MarketDataProvider],
    tickers: Sequence[str],
    *,
    now: dt.datetime,
    dte: int,
    strikes: int,
) -> list[dict[str, Any]]:
    """One row per (ticker, OCC symbol) with each source's quote under its name.

    The first provider picks the expiry and strikes; the others are asked for the
    same expiry. A failing source shows ``error`` on that ticker's rows (or a row of
    its own) instead of stopping the table.
    """
    from arc.data.base import market_spot

    today = now.date()
    out: list[dict[str, Any]] = []
    names = list(providers)
    lead = providers[names[0]]
    for ticker in tickers:
        t = ticker.strip().upper()
        try:
            spot = market_spot(lead, t, today).price
            if spot is None:
                msg = "no usable spot"
                raise ValueError(msg)
            window = lead.option_chain(
                t, today + dt.timedelta(days=max(0, dte - 30)), today + dt.timedelta(days=dte + 30)
            )
            exps = sorted({c.expiration for c in window})
            if not exps:
                msg = "no expiries near the target DTE"
                raise ValueError(msg)
            exp = min(exps, key=lambda e: (abs((e - today).days - dte), e))
            picked = _pick([c for c in window if c.expiration == exp], spot, strikes)
        except Exception as exc:  # noqa: BLE001 - one bad ticker never stops the table
            out.append({"ticker": t, "error": f"{names[0]}: {type(exc).__name__}: {exc}"[:200]})
            continue
        by_src: dict[str, dict[str, OptionContract]] = {names[0]: {c.symbol: c for c in picked}}
        errors: dict[str, str] = {}
        for name in names[1:]:
            try:
                chain = providers[name].option_chain(t, exp, exp)
                by_src[name] = {c.symbol: c for c in chain}
            except Exception as exc:  # noqa: BLE001 - shown per row
                errors[name] = f"{type(exc).__name__}: {exc}"[:200]
                by_src[name] = {}
        for c in picked:
            row: dict[str, Any] = {
                "ticker": t,
                "spot": round(spot, 2),
                "symbol": c.symbol,
                "expiration": exp.isoformat(),
                "type": c.option_type,
                "strike": c.strike,
            }
            for name in names:
                row[name] = (
                    {"error": errors[name]}
                    if name in errors
                    else _row(by_src[name].get(c.symbol), now)
                )
            out.append(row)
    return out


def _fmt(v: object, spec: str = "") -> str:
    if v is None:
        return "-"
    return format(v, spec) if spec else str(v)


def _table(rows: list[dict[str, Any]], names: Sequence[str]) -> str:
    head = f"{'symbol':<22} {'spot':>8}"
    for n in names:
        head += f" | {n[:9]:<9} {'bid':>7} {'ask':>7} {'sprd':>6} {'age':>6} {'iv':>6} {'Δ':>6}"
    lines = [head]
    for r in rows:
        if "error" in r:
            lines.append(f"{r['ticker']:<22} error: {r['error']}")
            continue
        line = f"{r['symbol']:<22} {_fmt(r['spot'], '.2f'):>8}"
        for n in names:
            q = r[n]
            if "error" in q:
                line += f" | {'error':<9} {q['error'][:46]}"
                continue
            src = "no quote" if not q.get("quoted") else (q.get("iv_source") or "")
            line += (
                f" | {src[:9]:<9} {_fmt(q.get('bid'), '.2f'):>7} {_fmt(q.get('ask'), '.2f'):>7}"
                f" {_fmt(q.get('spread'), '.2f'):>6} {_fmt(q.get('age_s')):>6}"
                f" {_fmt(q.get('iv'), '.3f'):>6} {_fmt(q.get('delta'), '.2f'):>6}"
            )
        lines.append(line)
    return "\n".join(lines)


def _providers(
    source: str, db: Path | None, now: Callable[[], dt.datetime]
) -> dict[str, MarketDataProvider]:  # pragma: no cover - live Alpaca keys / OAuth tokens
    from arc.config import get_settings
    from arc.data.alpaca import AlpacaMarketData
    from arc.data.source import robinhood_market

    settings = get_settings()
    out: dict[str, MarketDataProvider] = {}
    if source in ("alpaca", "both"):
        out["alpaca"] = AlpacaMarketData()
    if source in ("robinhood", "both"):
        conn = None
        if db is not None:
            from arc.store.db import connect
            from arc.store.migrate import migrate

            conn = connect(db)
            migrate(conn)
        out["robinhood"] = robinhood_market(settings, conn=conn, now=now, history=out.get("alpaca"))
    return out


def _spread_report(args: argparse.Namespace) -> int:
    from arc.costs import load_cost_model
    from arc.data.spread_log import SpreadLogSettings, read_records
    from arc.data.spread_report import render_report

    records = read_records(args.dir, args.since)
    if not records:
        sys.stderr.write(f"arc data spread-report: no records under {args.dir}\n")
        return 1
    asked = [t.strip().upper() for t in (args.tickers or "").split(",") if t.strip()]
    text = render_report(
        records,
        tickers=asked or SpreadLogSettings(data_dir=args.dir).tickers,
        slippage_frac=load_cost_model().slippage_frac,
        min_sessions=args.min_sessions,
    )
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8")
    return 0


def run_data(
    args: argparse.Namespace,
    *,
    providers: dict[str, MarketDataProvider] | None = None,
    now: Callable[[], dt.datetime] | None = None,
) -> int:
    from arc.utils.calendar import now_et

    clock = now or now_et
    if args.data_command == "spread-report":
        return _spread_report(args)
    if args.data_command != "quotes":  # pragma: no cover - argparse requires one
        return 2
    if providers is None:  # pragma: no cover - live
        try:
            providers = _providers(args.source, args.db, clock)
        except Exception as exc:  # noqa: BLE001 - missing keys / not signed in
            sys.stderr.write(f"arc data quotes: {type(exc).__name__}: {exc}\n")
            return 2
    tickers = [t for t in args.tickers.split(",") if t.strip()]
    rows = quote_rows(providers, tickers, now=clock(), dte=args.dte, strikes=args.strikes)
    if args.json:
        sys.stdout.write(json.dumps(rows, indent=2, default=str) + "\n")
    else:
        sys.stdout.write(_table(rows, list(providers)) + "\n")
    return 1 if rows and all("error" in r for r in rows) else 0
