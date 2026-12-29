"""E29.10 (D143): compare Robinhood's read tools with Arc's current data sources.

    .venv/bin/python scripts/robinhood_data_eval.py capture [--db <store>] [--out <dir>]
    .venv/bin/python scripts/robinhood_data_eval.py summary [--out <dir>]

``capture`` makes one read-only pass (Robinhood, plus the incumbent source for the same
tickers) and writes ``<out>/<ET date>/raw/*.json`` and ``metrics.json``. Run it once on
each trading session, outside 09:40-15:50 ET. ``summary`` prints every captured day, then
the scanner volatilities that did not change from one capture to the next.

Safety: only :data:`CANDIDATE_READS` can be called, each with a typed argument model.
The list is separate from the live ``ALLOWED_TOOLS`` and schema lock (the E29.5 drift
kill switch), and a test pins it to ``readOnlyHint: true`` tools. It reuses the one
``McpClient`` / ``TokenProvider``. The store is opened ``mode=ro``. Account-scoped reads
take the pinned account only, and output is masked before it is printed or written.
Alpaca is read for market data only, with the ``ALPACA_TEST_*`` keys.
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import os
import sqlite3
import statistics
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests
from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import client, data_of, redact, write_json  # noqa: E402

from arc.book.gate_inputs import ETF_UNDERLYINGS  # noqa: E402
from arc.config import ArcSettings  # noqa: E402
from arc.ingest.edgar import FORM_TYPES, _company_tickers, _fetch_submissions  # noqa: E402
from arc.ingest.finnhub import FinnhubClient, MemoryRateLimiter  # noqa: E402
from arc.ingest.options_data import (  # noqa: E402
    BROWSER_UA,
    CBOE_HISTORY_URL,
    http_get,
    parse_cboe_history,
)
from arc.utils.calendar import now_et  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from arc.broker.robinhood.account import AccountPin
    from arc.broker.robinhood.mcp_client import McpClient

DEFAULT_DB = Path.home() / "GitHub/Project-Arc/data/arc.db"
DEFAULT_OUT = Path.home() / ".hermes/data/e2910-eval"  # scratch is pruned after a day
MARKET = ("SPY", "QQQ", "IWM")
MIN_INTERVAL_S = 0.25  # at most 4 calls/s, far below the live loop's own traffic
GATE_LEADS = (1, 7, 21)  # days before the real report at which the gate is replayed
REPLAY_FROM = "2026-10-25"  # 28 days after the live calendar store starts
LOOP_WINDOW = (dt.time(9, 40), dt.time(15, 50))


# ---------------------------------------------------------------------------
# Candidate tools: typed, separate from ALLOWED_TOOLS
# ---------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NoArgs(_Args):
    pass


class Symbols100(_Args):
    symbols: list[str] = Field(min_length=1, max_length=100)


class Symbols75(_Args):
    symbols: list[str] = Field(min_length=1, max_length=75)


class Symbols4(_Args):
    symbols: list[str] = Field(min_length=1, max_length=4)


class Financials(_Args):
    symbols: list[str] = Field(min_length=1, max_length=20)
    period: str = "quarterly"
    limit: int = Field(default=8, ge=1, le=40)


class EarningsCalendar(_Args):
    start_date: str
    end_date: str
    symbols: list[str] | None = None


class OneSymbol(_Args):
    symbol: str


class FilingIndex(_Args):
    symbol: str
    form_type: list[str] | None = None
    since: str | None = None
    cursor: str | None = None


class Filing(_Args):
    filing_id: str
    section: str | None = None


class FilingFacts(_Args):
    filing_ids: list[str] = Field(min_length=1, max_length=3)
    concepts: list[str] = Field(min_length=1, max_length=10)


class FilingCatalog(_Args):
    filing_id: str


class IndexQuotes(_Args):
    symbols: list[str] = Field(min_length=1)


class IndexHistoricals(_Args):
    instrument_ids: list[str] = Field(min_length=1, max_length=10)
    start_time: str
    interval: str = "day"


class Scan(_Args):
    filters: list[dict[str, Any]] = Field(min_length=1)
    columns: list[dict[str, Any]] | None = None


class Datapoints(_Args):
    category: str


class WatchlistItems(_Args):
    list_id: str


class Technicals(_Args):
    symbols: list[str] = Field(min_length=1, max_length=10)
    type: str
    interval: str
    start_time: str
    output: str = "latest"


class Politicians(_Args):
    equity_symbol: str


class PinnedPnl(_Args):
    """``account_number`` is not a field: :func:`prepare` injects the pin."""

    span: str = "month"


CANDIDATE_READS: dict[str, type[_Args]] = {
    "get_earnings_calendar": EarningsCalendar,
    "get_earnings_results": OneSymbol,
    "get_equity_analyst_ratings": Symbols75,
    "get_equity_fundamentals": Symbols100,
    "get_equity_price_book": Symbols4,
    "get_equity_technical_indicators": Technicals,
    "get_financials": Financials,
    "get_index_historicals": IndexHistoricals,
    "get_index_quotes": IndexQuotes,
    "get_indexes": NoArgs,
    "get_pnl_trade_history": PinnedPnl,
    "get_politician_trades": Politicians,
    "get_popular_watchlists": NoArgs,
    "get_realized_pnl": PinnedPnl,
    "get_scanner_datapoints": Datapoints,
    "get_scanner_filter_specs": NoArgs,
    "get_sec_filing": Filing,
    "get_sec_filing_facts": FilingFacts,
    "get_sec_filing_facts_catalog": FilingCatalog,
    "get_sec_filing_index": FilingIndex,
    "get_watchlist_items": WatchlistItems,
    "preview_scan": Scan,
}


class CandidateRefusedError(PermissionError):
    """The tool is not a candidate read (refused before the network)."""


def prepare(name: str, args: dict[str, Any] | None, pin: AccountPin) -> dict[str, Any]:
    """Validated arguments for candidate *name*; the pin is the only account ever sent."""
    model = CANDIDATE_READS.get(name)
    if model is None:
        msg = f"{name!r} is not in CANDIDATE_READS"
        raise CandidateRefusedError(msg)
    out = model.model_validate(args or {}).model_dump(exclude_none=True)
    if model is PinnedPnl:
        out["account_number"] = pin.number.get_secret_value()
    return out


class EvalClient:
    """Candidate reads and allow-listed reads over the single :class:`McpClient`."""

    def __init__(self, mcp: McpClient, pin: AccountPin) -> None:
        self.mcp, self.pin = mcp, pin
        self.log: list[dict[str, Any]] = []
        self._last = 0.0

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        """:meth:`_once`, repeated once when the server answered a transient 5xx."""
        out = self._once(name, args)
        if out is None and "API error 5" in (self.log[-1]["error"] or ""):
            out = self._once(name, args)
        return out

    def _once(self, name: str, args: dict[str, Any] | None) -> Any:
        """``data`` of the answer (masked), or ``None`` on an error; every call is logged."""
        time.sleep(max(0.0, self._last + MIN_INTERVAL_S - time.monotonic()))
        t0, err, out = time.monotonic(), None, None
        try:
            if name in CANDIDATE_READS:
                sent = prepare(name, args, self.pin)
                self.mcp._ensure()
                res = self.mcp._rpc("tools/call", {"name": name, "arguments": sent}, retryable=True)
                if res.get("isError"):
                    err = json.dumps(redact(res.get("content"), self.pin))[:200]
                else:
                    out = redact(res.get("structuredContent"), self.pin)
            else:
                out = redact(self.mcp.call(name, args or {}), self.pin)  # ALLOWED_TOOLS only
        except CandidateRefusedError:
            raise
        except Exception as exc:  # noqa: BLE001 - an evaluation records failures
            err = f"{type(exc).__name__}: {str(redact(str(exc), self.pin))[:200]}"
        self._last = time.monotonic()
        ms = round((self._last - t0) * 1000)
        self.log.append({"tool": name, "ms": ms, "bytes": len(json.dumps(out)), "error": err})
        return data_of(out) if out is not None else None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def ymd(v: Any) -> str | None:
    """The scanner's ``2.0270129e+07`` date encoding as ISO."""
    f = num(v)
    if not f:
        return None
    s = str(int(f))
    return f"{s[:4]}-{s[4:6]}-{s[6:]}"


def agreement(pairs: Iterable[tuple[Any, Any]], tol: float) -> dict[str, Any]:
    """Of the pairs where both sides have a number: the share within *tol* (relative)."""
    both = [(a, b) for x, y in pairs if (a := num(x)) is not None and (b := num(y)) is not None]
    if not both:
        return {"n": 0}
    diffs = [abs(a - b) / max(abs(b), 1e-9) for a, b in both]
    return {
        "n": len(both),
        "within_tol_pct": round(100 * sum(d <= tol for d in diffs) / len(both), 1),
        "tol": tol,
        "median_diff_pct": round(100 * statistics.median(diffs), 3),
        "max_diff_pct": round(100 * max(diffs), 2),
    }


def pct(n: int, d: int) -> float | None:
    return round(100 * n / d, 1) if d else None


def known_date(stored: Iterable[tuple[str, str]], asof: str) -> str | None:
    """``next_earnings`` replayed: the first date >= *asof* among rows ingested by *asof*."""
    return min((d for at, d in stored if at <= asof <= d), default=None)


def error_side(seen: str | None, real: str) -> str:
    """Which way a stored date misses: only ``late`` lets short premium span the report."""
    if seen is None:
        return "unknown_fails_closed"
    return "right" if seen == real else "early_overblocks" if seen < real else "late_leaks"


def nearest_gap(day: str, truth: Iterable[str]) -> int | None:
    """Signed days from the closest *truth* date to *day*."""
    d = dt.date.fromisoformat(day)
    gaps = [(d - dt.date.fromisoformat(t)).days for t in truth]
    return min(gaps, key=abs) if gaps else None


def unchanged(before: dict[str, Any], after: dict[str, Any]) -> tuple[list[str], int]:
    """Names whose value is the same to the last digit in two captures, and how many have both.

    A live volatility does not repeat to eight digits a session later, so these are stuck.
    """
    both = [t for t in after if num(after[t]) is not None and num(before.get(t)) is not None]
    return sorted(t for t in both if num(before[t]) == num(after[t])), len(both)


def scan_iv30(day: Path) -> dict[str, Any]:
    """``{ticker: IV30}`` as the scanner gave it in one captured day."""
    path = day / "raw/scan.json"
    raw = json.loads(path.read_text()) if path.is_file() else {}
    rows = (raw.get("result") or {}).get("results") or []
    return {r["ticker"]: r["columns"].get("Implied volatility") for r in rows}


# ---------------------------------------------------------------------------
# Incumbent sources
# ---------------------------------------------------------------------------


def env_keys(*names: str) -> dict[str, str]:
    """Named keys from the environment, else ``~/.hermes/.env`` (values never printed)."""
    found = {n: os.environ[n] for n in names if os.environ.get(n)}
    path = Path.home() / ".hermes/.env"
    for line in path.read_text().splitlines() if path.is_file() else []:
        k, _, v = line.partition("=")
        if k.strip() in names:
            found[k.strip()] = v.strip().strip("'\"")  # the file wins (keys rotate there)
    return found


def alpaca_bars(tickers: list[str], start: str, feed: str) -> dict[str, dict[str, dict]]:
    """``{ticker: {day: bar}}`` of split-adjusted daily bars."""
    k = env_keys("ALPACA_TEST_API_KEY", "ALPACA_TEST_SECRET_KEY")
    head = {
        "APCA-API-KEY-ID": k["ALPACA_TEST_API_KEY"],
        "APCA-API-SECRET-KEY": k["ALPACA_TEST_SECRET_KEY"],
    }
    # The free plan serves SIP only for windows that ended at least 15 minutes ago.
    end = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=20)).isoformat()
    q = {"symbols": ",".join(tickers), "timeframe": "1Day", "start": start, "end": end}
    q |= {"feed": feed, "adjustment": "split", "limit": "10000"}
    out: dict[str, dict[str, dict]] = {}
    token: str | None = None
    while True:
        r = requests.get(
            "https://data.alpaca.markets/v2/stocks/bars",
            params=q | ({"page_token": token} if token else {}),
            headers=head,
            timeout=30,
        )
        r.raise_for_status()
        body = r.json()
        for t, bars in (body.get("bars") or {}).items():
            out.setdefault(t, {}).update({b["t"][:10]: b for b in bars})
        token = body.get("next_page_token")
        if not token:
            return out


def latest_payloads(db: sqlite3.Connection, kind: str) -> dict[str, dict]:
    rows = db.execute(
        "SELECT subject, payload FROM context_entries WHERE kind = ? ORDER BY created_at", (kind,)
    )
    return {s: json.loads(p) for s, p in rows}


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


class Capture:
    def __init__(self, rh: EvalClient, db: sqlite3.Connection, day: Path, now: dt.datetime) -> None:
        self.rh, self.db, self.dir, self.now = rh, db, day, now
        self.today = now.date()
        self.settings = ArcSettings()
        self.fh = FinnhubClient(
            self.settings.finnhub_api_key, limiter=MemoryRateLimiter(calls_per_minute=40)
        )
        au = latest_payloads(db, "active_universe")
        active = [m["ticker"] for m in next(iter(au.values()))["members"]] if au else []
        self.tickers = list(dict.fromkeys([*active, *self.settings.universe, *MARKET]))
        self.stocks = [t for t in self.tickers if t not in ETF_UNDERLYINGS]
        self._subs: dict[str, dict | None] = {}
        self._ciks: dict[str, str] = {}

    def raw(self, name: str, obj: Any) -> Any:
        write_json(self.dir / "raw" / f"{name}.json", obj)
        return obj

    def finnhub(self, path: str, **params: Any) -> Any:
        try:
            return self.fh.get(path, params)
        except Exception as exc:  # noqa: BLE001
            return {"_error": str(exc)[:120]}

    def submissions(self, t: str) -> dict:
        if not self._ciks:
            self._ciks = _company_tickers(self.settings)
        if t not in self._subs:
            cik = self._ciks.get(t)
            self._subs[t] = _fetch_submissions(cik, self.settings) if cik else None
        return ((self._subs[t] or {}).get("filings") or {}).get("recent") or {}

    # -- one method per comparison -------------------------------------------

    def fundamentals(self) -> dict[str, Any]:
        rows = (self.rh.call("get_equity_fundamentals", {"symbols": self.tickers}) or {}).get(
            "results"
        ) or []
        rh = {r["symbol"]: r for r in rows if r}
        fin: dict[str, dict] = {}
        for i in range(0, len(self.stocks), 20):
            d = self.rh.call("get_financials", {"symbols": self.stocks[i : i + 20]}) or {}
            fin |= {r["symbol"]: r for r in d.get("results") or [] if r}
        scan = self.scan_columns()
        fh = {t: (self.finnhub("/stock/metric", symbol=t, metric="all") or {}) for t in self.stocks}
        self.raw("fundamentals", {"rh": rh, "financials": fin, "finnhub": fh})
        m = {t: (v.get("metric") or {}) for t, v in fh.items()}

        def field(get: Callable[[str], Any], key: str, tol: float) -> dict[str, Any]:
            return agreement([(get(t), m[t].get(key)) for t in self.stocks], tol)

        def growth(t: str) -> float | None:
            q = [num(x.get("revenue")) for x in (fin.get(t) or {}).get("financials") or []]
            if len(q) < 8 or None in q[:8] or not sum(q[4:8]):  # type: ignore[arg-type]
                return None
            return 100 * (sum(q[:4]) / sum(q[4:8]) - 1)  # type: ignore[arg-type]

        return {
            "rh_coverage_pct": pct(len(rh), len(self.tickers)),
            "financials_coverage_pct": pct(
                sum(bool(v.get("financials")) for v in fin.values()), len(self.stocks)
            ),
            "finnhub_coverage_pct": pct(sum(bool(v) for v in m.values()), len(self.stocks)),
            "fields": {
                "high_52w": field(lambda t: rh.get(t, {}).get("high_52_weeks"), "52WeekHigh", 0.01),
                "low_52w": field(lambda t: rh.get(t, {}).get("low_52_weeks"), "52WeekLow", 0.01),
                "market_cap": field(
                    lambda t: (num(rh.get(t, {}).get("market_cap")) or 0) / 1e6 or None,
                    "marketCapitalization",
                    0.05,
                ),
                "beta (scanner)": field(lambda t: scan.get(t, {}).get("beta"), "beta", 0.10),
                "forward_pe (scanner)": field(
                    lambda t: scan.get(t, {}).get("fwd_pe"), "forwardPE", 0.10
                ),
                "revenue_growth_ttm (derived)": field(growth, "revenueGrowthTTMYoy", 0.05),
            },
            "rh_financials_quarter_older_than_120d": {
                t: q[0]["period_end_date"]
                for t, r in fin.items()
                if (q := r.get("financials") or [])
                and (self.today - dt.date.fromisoformat(q[0]["period_end_date"])).days > 120
            },
            "rh_financials_fields": sorted(
                {k for r in fin.values() for q in (r.get("financials") or [])[:1] for k in q}
            ),
        }

    def scan_columns(self) -> dict[str, dict[str, Any]]:
        """One ``preview_scan`` over the sample: IV, option volume, dates, beta."""
        if hasattr(self, "_scan"):
            return self._scan
        want = {
            "beta": "fundamental.beta",
            "timing": "fundamental.earningsAnnouncementTimeOfDay",
            "oi": "optionsTotalOpenInterest",
            "iv90": "atmIv90Day",
            "iv_rank": "ivRank",
        }
        filt = {"expression": "symbol", "predicate": "ANY_OF", "values": self.tickers}
        extra = ["fundamental.forwardPeRatio", "fundamental.earningsYmd", "fundamental.exYmd"]
        extra += ["atmIv30Day", "optionsCallDayVolume", "optionsPutDayVolume"]
        cols = [{"display_name": f"arc_{k}", "expression": e} for k, e in want.items()]
        cols += [{"display_name": f"std_{i}", "expression": e} for i, e in enumerate(extra)]
        d = self.rh.call("preview_scan", {"filters": [filt], "columns": cols}) or {}
        self.raw("scan", d)
        self._scan: dict[str, dict[str, Any]] = {}
        for r in (d.get("result") or {}).get("results") or []:
            c = r["columns"]
            row = {k: c.get(f"arc_{k}") for k in want}
            row |= {"fwd_pe": c.get("Forward P/E"), "iv30": c.get("Implied volatility")}
            row |= {
                "earnings": ymd(c.get("Earnings date")),
                "ex_div": ymd(c.get("Ex-dividend date")),
            }
            row |= {"call_vol": c.get("Total call volume"), "put_vol": c.get("Total put volume")}
            self._scan[r["ticker"]] = row
        return self._scan

    def earnings(self) -> dict[str, Any]:
        """Dates forward (vs Finnhub) and back (both vs the SEC 8-K Item 2.02 filing date)."""
        end = self.today + dt.timedelta(days=30)
        cal = self.rh.call(
            "get_earnings_calendar",
            {
                "start_date": self.today.isoformat(),
                "end_date": end.isoformat(),
                "symbols": self.stocks,
            },
        )
        rh_next = {r["symbol"]: r["report"] for r in (cal or {}).get("results") or []}
        fh_next: dict[str, dict] = {}
        for off in range(0, 31, 7):
            a = self.today + dt.timedelta(days=off)
            b = min(a + dt.timedelta(days=6), end)
            d = self.finnhub("/calendar/earnings", **{"from": a.isoformat(), "to": b.isoformat()})
            for r in d.get("earningsCalendar") or []:
                if r.get("symbol") in self.stocks:
                    fh_next.setdefault(r["symbol"], r)
        results = {
            t: (self.rh.call("get_earnings_results", {"symbol": t}) or {}).get("results") or []
            for t in self.stocks
        }
        fh_hist = {t: self.finnhub("/stock/earnings", symbol=t) for t in self.stocks}
        self.raw(
            "earnings",
            {"rh_next": rh_next, "fh_next": fh_next, "rh_results": results, "fh_hist": fh_hist},
        )

        timing = {"bmo": "am", "amc": "pm"}
        disagree, date_ok, both, time_ok, time_n = [], 0, 0, 0, 0
        for t in sorted(set(rh_next) | set(fh_next)):
            r, f = rh_next.get(t), fh_next.get(t)
            if r and f:
                both += 1
                date_ok += r["date"] == f["date"]
                if f.get("hour") in timing and r.get("timing"):
                    time_n += 1
                    time_ok += r["timing"] == timing[f["hour"]]
            if not (r and f and r["date"] == f["date"]):
                disagree.append(
                    {
                        "ticker": t,
                        "rh": r and [r["date"], r.get("timing"), r.get("verified")],
                        "finnhub": f and [f["date"], f.get("hour")],
                    }
                )

        # Past reports against the filing the company itself made.
        stored: dict[str, list[tuple[str, str]]] = {}  # ticker -> (ingested day, report date)
        for url, at in self.db.execute(
            "SELECT url, ingested_at FROM raw_docs WHERE source = 'earnings'"
        ):
            sym, day = url.rstrip("/").split("/")[-2:]
            stored.setdefault(sym, []).append((str(at)[:10], day))
        fh_past: dict[str, set[str]] = {}
        for back in range(91, 0, -7):  # Finnhub's calendar as it reads today
            a = self.today - dt.timedelta(days=back)
            b = a + dt.timedelta(days=6)
            d = self.finnhub("/calendar/earnings", **{"from": a.isoformat(), "to": b.isoformat()})
            for r in d.get("earningsCalendar") or []:
                if r.get("symbol") in self.stocks:
                    fh_past.setdefault(r["symbol"], set()).add(r["date"])
        recent = (self.today - dt.timedelta(days=91)).isoformat()
        srcs = ("rh_1y", "rh_91d", "finnhub_today_91d")
        gaps: dict[str, Counter] = {k: Counter() for k in srcs}
        replay: dict[str, Counter] = {f"{n}d_before": Counter() for n in GATE_LEADS}
        replay_bad: list[dict] = []
        direction: Counter = Counter()  # every day from 21 days before to the report day
        off_by: list[dict] = []
        since = (self.today - dt.timedelta(days=365)).isoformat()
        for t in self.stocks:
            s = self.submissions(t)
            rows = zip(s.get("form", []), s.get("filingDate", []), s.get("items", []), strict=False)
            truth = [d for f, d, i in rows if f == "8-K" and "2.02" in (i or "")]
            past = [
                q["report"]["date"]
                for q in results[t]
                if (q.get("eps") or {}).get("actual") is not None and q.get("report")
            ]
            for real in (d for d in truth if d >= REPLAY_FROM):
                for back in range(22):
                    asof = (dt.date.fromisoformat(real) - dt.timedelta(days=back)).isoformat()
                    direction[error_side(known_date(stored.get(t, []), asof), real)] += 1
                for n in GATE_LEADS:
                    asof = (dt.date.fromisoformat(real) - dt.timedelta(days=n)).isoformat()
                    seen = known_date(stored.get(t, []), asof)
                    key = "unknown" if seen is None else str(nearest_gap(seen, [real]))
                    replay[f"{n}d_before"][key] += 1
                    if key != "0":
                        replay_bad.append(
                            {"ticker": t, "reported": real, "asof": asof, "gate_saw": seen}
                        )
            for src, days, lo in (
                ("rh_1y", past, since),
                ("rh_91d", past, recent),
                ("finnhub_today_91d", sorted(fh_past.get(t, ())), recent),
            ):
                for d in days:
                    if not lo <= d < self.today.isoformat():
                        continue
                    g = nearest_gap(d, truth)
                    key = "no_8k" if g is None or abs(g) > 20 else str(g)
                    gaps[src][key] += 1
                    if key != "0":
                        off_by.append({"ticker": t, "source": src, "date": d, "gap_days": key})
        eps = []
        for t in self.stocks:
            a = {round(num(q["eps"]["actual"]) or 0, 2) for q in results[t] if q["eps"]["actual"]}
            f = fh_hist[t] if isinstance(fh_hist[t], list) else []
            eps += [round(num(q.get("actual")) or 0, 2) in a for q in f[:4]]
        return {
            "window": [self.today.isoformat(), end.isoformat()],
            "names": {"stocks": len(self.stocks), "rh": len(rh_next), "finnhub": len(fh_next)},
            "both": both,
            "date_agree": date_ok,
            "timing_agree": [time_ok, time_n],
            "rh_unverified": sorted(t for t, r in rh_next.items() if not r.get("verified")),
            "disagreements": disagree,
            "past_vs_8k_gap_days": {k: dict(v) for k, v in gaps.items()},
            "past_mismatches": off_by,
            "gate_replay_gap_days": {k: dict(v) for k, v in replay.items()},
            "gate_replay_days_by_side": dict(direction),
            "gate_replay_wrong": replay_bad,
            "eps_history_covered_pct": pct(
                sum(bool(v) for v in results.values()), len(self.stocks)
            ),
            "eps_actual_agree_pct": pct(sum(eps), len(eps)),
        }

    def ratings(self) -> dict[str, Any]:
        d = self.rh.call("get_equity_analyst_ratings", {"symbols": self.stocks}) or {}
        rh = {r["symbol"]: r.get("ratings") for r in d.get("results") or []}
        fh = {t: self.finnhub("/stock/recommendation", symbol=t) for t in self.stocks}
        self.raw("ratings", {"rh": rh, "finnhub": fh})
        bull, age = [], []
        for t in self.stocks:
            r, f = rh.get(t), fh[t][0] if isinstance(fh[t], list) and fh[t] else None
            if r and r.get("updated_at"):
                age.append((self.today - dt.date.fromisoformat(r["updated_at"][:10])).days)
            if r and f:
                n = r["num_buy_ratings"] + r["num_hold_ratings"] + r["num_sell_ratings"]
                g = sum(f[k] for k in ("strongBuy", "buy", "hold", "sell", "strongSell"))
                if n and g:
                    bull.append(
                        abs(r["num_buy_ratings"] / n - (f["strongBuy"] + f["buy"]) / g) * 100
                    )
        return {
            "rh_coverage_pct": pct(sum(bool(v) for v in rh.values()), len(self.stocks)),
            "finnhub_coverage_pct": pct(
                sum(isinstance(v, list) and bool(v) for v in fh.values()), len(self.stocks)
            ),
            "with_price_target": sum(bool(v and v.get("mean_price_target")) for v in rh.values()),
            "buy_share_diff_pts": {
                "n": len(bull),
                "median": round(statistics.median(bull), 1) if bull else None,
                "max": round(max(bull), 1) if bull else None,
            },
            "rh_age_days": {"median": statistics.median(age), "max": max(age)} if age else None,
        }

    def filings(self) -> dict[str, Any]:
        """Accession-level match against EDGAR for Arc's form types, last 60 days."""
        since = (self.today - dt.timedelta(days=60)).isoformat()
        found: Counter = Counter()
        total: Counter = Counter()
        missing, unread, content = [], [], Counter()
        sample_10q = None
        for t in self.stocks:
            s = self.submissions(t)
            rows = zip(
                s.get("form", []),
                s.get("filingDate", []),
                s.get("accessionNumber", []),
                strict=False,
            )
            truth = {a: (f, d) for f, d, a in rows if f in FORM_TYPES and d >= since}
            d = self.rh.call(
                "get_sec_filing_index",
                {"symbol": t, "form_type": list(FORM_TYPES), "since": since},
            )
            if d is None:
                unread.append(t)
                continue
            got = {f["accession_number"]: f for f in d.get("filings") or []}
            self.raw(f"filings_{t}", got)
            for a, (form, day) in truth.items():
                total[form] += 1
                if a in got:
                    found[form] += 1
                    content[bool(got[a].get("has_content"))] += 1
                    if form == "10-Q" and got[a].get("has_content"):
                        sample_10q = sample_10q or got[a]["filing_id"]
                else:
                    missing.append([t, form, day, a])
        detail = None
        if sample_10q:
            toc = self.rh.call("get_sec_filing", {"filing_id": sample_10q}) or {}
            facts = self.rh.call(
                "get_sec_filing_facts",
                {"filing_ids": [sample_10q], "concepts": ["NetIncomeLoss", "Assets"]},
            )
            cat = self.rh.call("get_sec_filing_facts_catalog", {"filing_id": sample_10q}) or {}
            detail = {
                "sections": len((toc.get("table_of_contents") or {}).get("sections") or []),
                "facts": len((facts or {}).get("facts") or []),
                "concepts": cat.get("count"),
            }
        return {
            "since": since,
            "edgar": dict(total),
            "in_rh": dict(found),
            "coverage_pct": pct(sum(found.values()), sum(total.values())),
            "has_content": {str(k): v for k, v in content.items()},
            "missing": missing,
            "unread_tickers": unread,
            "sample_10q": detail,
        }

    def indexes(self) -> dict[str, Any]:
        want = ["VIX", "VIX1D", "VIX9D", "VIX3M", "VVIX", "VXN", "SPX", "NDX"]
        q = self.rh.call("get_index_quotes", {"symbols": want}) or {}
        ids = {x["symbol"]: x["instrument_id"] for x in q.get("quotes") or []}
        out: dict[str, Any] = {"offered": sorted(ids), "not_offered": q.get("not_found")}
        if "VIX" in ids:
            start = (self.today - dt.timedelta(days=45)).isoformat()
            d = self.rh.call(
                "get_index_historicals", {"instrument_ids": [ids["VIX"]], "start_time": start}
            )
            bars = (d or {}).get("results", [{}])[0].get("bars") or []
            self.raw("vix", bars)
            cboe = parse_cboe_history(
                http_get(CBOE_HISTORY_URL.format(index="VIX"), BROWSER_UA).decode()
            )
            pairs = [
                (b["close_value"], cboe.get(dt.date.fromisoformat(b["begins_at"][:10])))
                for b in bars
                if not b.get("interpolated")
            ]
            out["vix_close_vs_cboe"] = agreement(pairs, 0.005)
        status = {}
        for u in ("quotes/_VIX", "options/NVDA"):
            r = requests.get(
                f"https://cdn.cboe.com/api/global/delayed_quotes/{u}.json",
                headers={"User-Agent": BROWSER_UA},
                timeout=20,
            )
            status[u] = r.status_code
        return out | {"cboe_delayed_http": status}

    def bars(self) -> dict[str, Any]:
        start = (self.today - dt.timedelta(days=30)).isoformat()
        d = self.rh.call(
            "get_equity_historicals",
            {"symbols": self.tickers, "start_time": start, "interval": "day"},
        )
        rh = {
            r["symbol"]: {b["begins_at"][:10]: b for b in r["bars"] if not b.get("interpolated")}
            for r in (d or {}).get("results") or []
        }
        sip, iex = (alpaca_bars(self.tickers, start, f) for f in ("sip", "iex"))
        self.raw("bars", {"rh": rh, "sip": sip})
        today = self.today.isoformat()
        keys = [(t, x) for t in rh for x in rh[t] if x in sip.get(t, {}) and x != today]
        return {
            "rh_coverage_pct": pct(len(rh), len(self.tickers)),
            "sessions": len({x for _, x in keys}),
            "close_vs_sip": agreement(
                [(rh[t][x]["close_price"], sip[t][x]["c"]) for t, x in keys], 0.001
            ),
            "volume_vs_sip": agreement(
                [(rh[t][x]["volume"], sip[t][x]["v"]) for t, x in keys], 0.05
            ),
            "iex_share_of_sip_pct": round(
                statistics.median(
                    100 * iex[t][x]["v"] / sip[t][x]["v"] for t, x in keys if x in iex.get(t, {})
                ),
                2,
            ),
        }

    def scanner(self) -> dict[str, Any]:
        s = self.scan_columns()
        iv = {
            r[0]: (r[1], r[2])
            for r in self.db.execute("SELECT ticker, day, iv30 FROM iv_daily ORDER BY day")
        }
        last = max((v[0] for v in iv.values()), default=None)
        both = [t for t in s if num(s[t]["iv30"]) and iv.get(t, ("",))[0] == last]
        diffs = [100 * abs(num(s[t]["iv30"]) - iv[t][1]) for t in both]  # type: ignore[operator]
        worst = sorted(zip(diffs, both, strict=True), reverse=True)[:5]
        ex = latest_payloads(self.db, "ex_dividend")
        ex = {t: p["ex_date"] for t, p in ex.items() if p["ex_date"] >= self.today.isoformat()}
        liquid = self.rh.call(
            "preview_scan",
            {
                "filters": [
                    {"expression": e, "predicate": ">", "values": [v]}
                    for e, v in (
                        ("fundamental.marketCap", "2000000000"),
                        ("optionsTotalVolumeAvg10Day", "20000"),
                    )
                ]
            },
        )
        names = {r["ticker"] for r in ((liquid or {}).get("result") or {}).get("results") or []}
        return {
            "coverage_pct": pct(len(s), len(self.tickers)),
            "with_iv30": sum(num(v["iv30"]) is not None for v in s.values()),
            "with_option_volume": sum(num(v["call_vol"]) is not None for v in s.values()),
            "iv30_vs_iv_daily": {
                "iv_daily_day": last,
                "n": len(diffs),
                "median_pts": round(statistics.median(diffs), 2) if diffs else None,
                "within_3pts_pct": pct(sum(d <= 3 for d in diffs), len(diffs)),
                "worst": [
                    [t, round(100 * num(s[t]["iv30"]), 1), round(100 * iv[t][1], 1)]  # type: ignore[operator]
                    for _, t in worst
                ],
            },
            "ex_div": {t: {"alpaca": d, "rh": s.get(t, {}).get("ex_div")} for t, d in ex.items()},
            "liquid_scan": {
                "names": len(names),
                "core_found": len(names & set(self.settings.universe)),
            },
        }

    def lists(self) -> dict[str, Any]:
        d = self.rh.call("get_popular_watchlists") or {}
        ids = {x["display_name"]: x["id"] for x in d.get("lists") or []}
        buzz = latest_payloads(self.db, "retail_buzz").get("all") or {}
        inputs = buzz.get("inputs") or {}
        have = {k: {r["symbol"] for r in v.get("rows") or []} for k, v in inputs.items()}
        out: dict[str, Any] = {"buzz_as_of": buzz.get("as_of")}
        for name in ("100 most popular", "Trending stocks", "Daily movers"):
            if name not in ids:
                continue
            got = self.rh.call("get_watchlist_items", {"list_id": ids[name]}) or {}
            syms = [i["symbol"] for i in got.get("items") or [] if i.get("symbol")]
            self.raw(f"list_{name.replace(' ', '_')}", syms)
            out[name] = {
                "n": len(syms),
                "in_active": len(set(syms) & set(self.tickers)),
                **{f"in_{k}": len(set(syms) & v) for k, v in have.items()},
            }
        return out

    def small_tools(self) -> dict[str, Any]:
        book = self.rh.call("get_equity_price_book", {"symbols": self.stocks[:4]}) or {}
        lags: list[int] = []
        for t in self.stocks[:10]:
            d = self.rh.call("get_politician_trades", {"equity_symbol": t}) or {}
            for x in d.get("trades") or []:
                a, b = x.get("transaction_date"), x.get("disclosure_date")
                if a and b:
                    lags.append((dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days)
        start = (self.today - dt.timedelta(days=120)).isoformat()
        rsi = self.rh.call(
            "get_equity_technical_indicators",
            {"symbols": self.stocks[:10], "type": "rsi", "interval": "day", "start_time": start},
        )
        pnl = self.rh.call("get_realized_pnl") or {}
        hist = self.rh.call("get_pnl_trade_history") or {}
        return {
            "price_book_levels": {
                b["symbol"]: [len(b.get("bids") or []), len(b.get("asks") or [])]
                for b in book.get("books") or []
            },
            "politician_lag_days": {
                "n": len(lags),
                "median": statistics.median(lags) if lags else None,
                "max": max(lags, default=None),
            },
            "rsi_names_per_call": len((rsi or {}).get("results") or []),
            "realized_pnl": {
                "account": pnl.get("account_number"),
                "days": len(pnl.get("data_points") or []),
                "trades": len(hist.get("trades") or []),
            },
        }

    STEPS = (
        "fundamentals",
        "earnings",
        "ratings",
        "filings",
        "indexes",
        "bars",
        "scanner",
        "lists",
        "small_tools",
    )

    def run(self) -> dict[str, Any]:
        out: dict[str, Any] = {"at": self.now.isoformat(), "tickers": self.tickers}
        for step in self.STEPS:
            try:
                out[step] = getattr(self, step)()
            except Exception as exc:  # noqa: BLE001 - one bad source must not lose the rest
                out[step] = {"_error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        by: dict[str, list[dict]] = {}
        for c in self.rh.log:
            by.setdefault(c["tool"], []).append(c)
        out["calls"] = {
            t: {
                "n": len(v),
                "errors": sum(bool(c["error"]) for c in v),
                "ms_median": round(statistics.median(c["ms"] for c in v)),
                "ms_max": max(c["ms"] for c in v),
                "kb_max": round(max(c["bytes"] for c in v) / 1024, 1),
                "first_error": next((c["error"] for c in v if c["error"]), None),
            }
            for t, v in sorted(by.items())
        }
        out["finnhub_calls"] = self.fh.calls
        return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("command", choices=("capture", "summary"))
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--force", action="store_true", help="allow a capture in the loop window")
    a = ap.parse_args(argv)
    if a.command == "summary":
        days = sorted(p.parent for p in a.out.glob("*/metrics.json"))
        for day in days:
            print(day.name)
            print((day / "metrics.json").read_text())
        for d0, d1 in itertools.pairwise(days):
            same, n = unchanged(scan_iv30(d0), scan_iv30(d1))
            print(f"scanner IV30 unchanged {d0.name} -> {d1.name}: {len(same)} of {n}: {same}")
        return 0
    now = now_et()
    if LOOP_WINDOW[0] <= now.time() <= LOOP_WINDOW[1] and not a.force:
        print("inside the 09:40-15:50 ET loop window; use --force on a closed market")
        return 2
    mcp, pin = client()
    db = sqlite3.connect(f"file:{urllib.parse.quote(str(a.db))}?mode=ro", uri=True)
    try:
        day = a.out / now.date().isoformat()
        metrics = Capture(EvalClient(mcp, pin), db, day, now).run()
    finally:
        db.close()
    write_json(day / "metrics.json", metrics)
    print(json.dumps(metrics, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
