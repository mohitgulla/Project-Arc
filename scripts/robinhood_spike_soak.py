"""E29.2 Q2/Q3/Q4 soak: auth survival, Robinhood vs Alpaca option quotes, OCC↔UUID map.

Read-only. One ``tick`` per invocation; a LaunchAgent runs it every 30 minutes
(``install`` writes the plist and copies this script + its helper to
``~/.arc/spike/bin`` so the soak outlives the card worktree).

    python scripts/robinhood_spike_soak.py tick     [--out DIR] [--until YYYY-MM-DD]
    python scripts/robinhood_spike_soak.py burst    [--out DIR] [-n 60] [--threads 4]
    python scripts/robinhood_spike_soak.py report   [--out DIR]
    python scripts/robinhood_spike_soak.py install  [--until YYYY-MM-DD] [--python PATH]

``tick`` always:
  * forces one OAuth refresh (``access_token(rejected=current)``) and records whether
    the refresh token rotated (compared by sha256 prefix; no token is printed);
  * calls ``get_accounts`` and checks the pinned row is ``agentic_allowed``.
During RTH it also resolves ~40 contracts (2 rotating underlyings x 2 DTE sleeves x
call/put x ATM±2 strikes) through chains → instruments, quotes them on Robinhood
(``get_option_quotes``) and on Alpaca (``indicative`` snapshot, ALPACA_TEST_* data
keys, market data only), and scores both against the gate's spread (≤10% of mid or
≤$0.10) and freshness (≤60 s) rules. Every OCC→UUID resolution is checked against
``uuid_map.json`` (stability). Output: ``<out>/soak.jsonl`` (one line per tick),
``<out>/quotes.jsonl`` (one line per contract per tick), ``<out>/soak.log``.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import os
import shutil
import statistics
import sys
import time
import traceback
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import data_of, write_json  # noqa: E402

from arc.broker.robinhood.account import load_account_pin, pinned_account  # noqa: E402
from arc.broker.robinhood.mcp_client import McpClient  # noqa: E402
from arc.broker.robinhood.oauth import TokenProvider, TokenStore  # noqa: E402
from arc.structures.occ import format_occ  # noqa: E402
from arc.utils.calendar import ET, is_open, now_et  # noqa: E402

REPO = Path.home() / "GitHub/Project-Arc"
DEFAULT_OUT = Path.home() / ".arc/spike/robinhood"
LABEL = "com.projectarc.robinhood-soak"
SLEEVES = {"short": (10, 35), "swing": (36, 60)}  # config/account_profiles.yaml margin
SPREAD_MAX_PCT = Decimal("0.10")  # ArcSettings.spread_max_pct
SPREAD_MAX_ABS = Decimal("0.10")  # ArcSettings.spread_max_abs
QUOTE_MAX_AGE_S = 60  # ArcSettings.quote_max_age_seconds
#: Underlyings of the paper gate's recent spread_too_wide / stale_data cases
#: (gate_decisions 2026-10-26..11-13), quoted first so Q3 covers the names that failed.
GATE_CASE_TICKERS = ["AAPL", "MSFT", "FTNT", "AMD", "XOM", "GOOGL", "HIMS", "DIS", "CSCO", "ANET"]
TICKERS_PER_TICK = 2
STRIKES_EACH_SIDE = 2


def _fp(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()[:12]


def _d(x: Any) -> Decimal | None:
    try:
        return None if x in (None, "") else Decimal(str(x))
    except ArithmeticError:
        return None


def _age_s(ts: str | dt.datetime | None, at: dt.datetime) -> float | None:
    if ts is None:
        return None
    t = (
        ts
        if isinstance(ts, dt.datetime)
        else dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    )
    return round((at - t).total_seconds(), 1)


def gate_spread_ok(bid: Decimal | None, ask: Decimal | None) -> bool | None:
    if bid is None or ask is None or bid > ask:
        return None if bid is None or ask is None else False
    spread, mid = ask - bid, (ask + bid) / 2
    return (mid > 0 and spread <= SPREAD_MAX_PCT * mid) or spread <= SPREAD_MAX_ABS


def _append(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(row, sort_keys=True, default=str) + "\n")


def _log(out: Path, msg: str) -> None:
    _append_line(out / "soak.log", f"{now_et().isoformat(timespec='seconds')} {msg}")


def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(line + "\n")


def _load_env_keys(names: tuple[str, ...]) -> dict[str, str]:
    """Only *names* from ~/.hermes/.env (values never printed)."""
    vals: dict[str, str] = {}
    env = Path.home() / ".hermes/.env"
    for raw in env.read_text().splitlines() if env.is_file() else []:
        k, sep, v = raw.strip().partition("=")
        if sep and k.strip() in names:
            vals[k.strip()] = v.strip().strip("'\"")
    return vals


def _active_list() -> list[str]:
    """Today's active list from the paper store, opened read-only."""
    try:
        from arc.config import get_settings
        from arc.universe.tiers import active_tickers_ro

        settings = get_settings().model_copy(update={"db_path": str(REPO / "data/arc.db")})
        return list(active_tickers_ro(settings, now_et()))
    except Exception:  # noqa: BLE001 - the pool falls back to the gate-case names
        return []


def ticker_pool() -> list[str]:
    seen: list[str] = []
    for t in [*GATE_CASE_TICKERS, "SPY", "QQQ", *_active_list()]:
        if t not in seen:
            seen.append(t)
    return seen


class Timed:
    """Allow-listed calls with per-tool latency + error bookkeeping."""

    def __init__(self, client: McpClient) -> None:
        self.c = client
        self.calls: list[dict[str, Any]] = []

    def __call__(self, name: str, args: dict[str, Any] | None = None) -> Any:
        t0 = time.monotonic()
        try:
            out = self.c.call(name, args or {})
        except Exception as exc:
            self.calls.append(
                {
                    "tool": name,
                    "ms": round((time.monotonic() - t0) * 1000),
                    "err": type(exc).__name__,
                    "msg": str(exc)[:200],
                }
            )
            raise
        self.calls.append({"tool": name, "ms": round((time.monotonic() - t0) * 1000)})
        return out


def pick_expiry(exps: list[str], today: dt.date, lo: int, hi: int) -> str | None:
    inside = [e for e in exps if lo <= (dt.date.fromisoformat(e) - today).days <= hi]
    mid = (lo + hi) / 2
    return min(
        inside, key=lambda e: abs((dt.date.fromisoformat(e) - today).days - mid), default=None
    )


def resolve(
    call: Timed, symbol: str, today: dt.date
) -> tuple[Decimal | None, list[dict[str, Any]]]:
    """Spot + the ATM±2 call/put instruments per sleeve (OCC, UUID, sleeve)."""
    eq = data_of(call("get_equity_quotes", {"symbols": [symbol]}))
    rows = eq.get("quotes") or eq.get("results") or []
    q = (rows[0] if rows else {}) or {}
    q = q.get("quote", q)
    spot = _d(q.get("last_trade_price")) or _d(q.get("mark_price")) or _d(q.get("ask_price"))
    chains = [
        c
        for c in data_of(call("get_option_chains", {"underlying_symbol": symbol}))["chains"]
        if c.get("symbol") == symbol and c.get("can_open_position", True)
    ]
    if spot is None or not chains:
        return spot, []
    chain = chains[0]
    picked: list[dict[str, Any]] = []
    for sleeve, (lo, hi) in SLEEVES.items():
        exp = pick_expiry(chain.get("expiration_dates") or [], today, lo, hi)
        if exp is None:
            continue
        insts: list[dict[str, Any]] = []
        cursor = None
        for _ in range(20):
            args: dict[str, Any] = {
                "chain_id": chain["id"],
                "expiration_dates": exp,
                "state": "active",
            }
            if cursor:
                args["cursor"] = cursor
            page = data_of(call("get_option_instruments", args))
            insts += page.get("instruments") or []
            cursor = page.get("next")
            if not cursor:
                break
        for kind in ("call", "put"):
            side = sorted(
                (r for r in insts if r.get("type") == kind and r.get("tradability") == "tradable"),
                key=lambda r: Decimal(r["strike_price"]),
            )
            if not side:
                continue
            i = min(range(len(side)), key=lambda j: abs(Decimal(side[j]["strike_price"]) - spot))
            for r in side[max(0, i - STRIKES_EACH_SIDE) : i + STRIKES_EACH_SIDE + 1]:
                picked.append(
                    {
                        "occ": format_occ(
                            symbol,
                            dt.date.fromisoformat(r["expiration_date"]),
                            kind,
                            Decimal(r["strike_price"]),
                        ),
                        "uuid": r["id"],
                        "chain_id": r["chain_id"],
                        "sleeve": sleeve,
                        "symbol": symbol,
                        "expiry": r["expiration_date"],
                        "strike": r["strike_price"],
                        "type": kind,
                    }
                )
    return spot, picked


def check_uuid_map(out: Path, contracts: list[dict[str, Any]], at: str) -> dict[str, int]:
    path = out / "uuid_map.json"
    m: dict[str, Any] = json.loads(path.read_text()) if path.is_file() else {}
    stats = {"new": 0, "same": 0, "changed": 0}
    for c in contracts:
        prev = m.get(c["occ"])
        if prev is None:
            m[c["occ"]] = {
                "uuid": c["uuid"],
                "chain_id": c["chain_id"],
                "first_seen": at,
                "last_seen": at,
                "seen": 1,
                "changes": [],
            }
            stats["new"] += 1
        elif prev["uuid"] == c["uuid"]:
            prev["last_seen"], prev["seen"] = at, prev["seen"] + 1
            stats["same"] += 1
        else:
            prev["changes"].append({"at": at, "old": prev["uuid"], "new": c["uuid"]})
            prev.update(uuid=c["uuid"], last_seen=at)
            stats["changed"] += 1
    write_json(path, m)
    return stats


def rh_quotes(call: Timed, uuids: list[str]) -> dict[str, dict[str, Any]]:
    got: dict[str, dict[str, Any]] = {}
    for i in range(0, len(uuids), 20):  # >20 ids drops the closes block
        for r in (
            data_of(call("get_option_quotes", {"instrument_ids": uuids[i : i + 20]})).get("results")
            or []
        ):
            q = r.get("quote") or {}
            got[q.get("instrument_id")] = q
    return got


def alpaca_snapshots(occs: list[str]) -> tuple[dict[str, Any], float, str | None]:
    from alpaca.data.enums import OptionsFeed
    from alpaca.data.historical.option import OptionHistoricalDataClient
    from alpaca.data.requests import OptionSnapshotRequest

    keys = _load_env_keys(("ALPACA_TEST_API_KEY", "ALPACA_TEST_SECRET_KEY"))
    t0 = time.monotonic()
    try:
        cli = OptionHistoricalDataClient(
            keys["ALPACA_TEST_API_KEY"], keys["ALPACA_TEST_SECRET_KEY"]
        )
        snaps = cli.get_option_snapshot(
            OptionSnapshotRequest(symbol_or_symbols=occs, feed=OptionsFeed.INDICATIVE)
        )
        return snaps, round((time.monotonic() - t0) * 1000), None
    except Exception as exc:  # noqa: BLE001 - recorded, the RH side still counts
        return {}, round((time.monotonic() - t0) * 1000), f"{type(exc).__name__}: {str(exc)[:200]}"


def _quote_row(
    src: str, bid: Any, ask: Any, ts: Any, iv: Any, delta: Any, at: dt.datetime
) -> dict[str, Any]:
    b, a = _d(bid), _d(ask)
    age = _age_s(ts, at)
    mid = (a + b) / 2 if a is not None and b is not None else None
    return {
        f"{src}_bid": None if b is None else str(b),
        f"{src}_ask": None if a is None else str(a),
        f"{src}_mid": None if mid is None else str(mid),
        f"{src}_spread": None if mid is None else str(a - b),
        f"{src}_age_s": age,
        f"{src}_iv": iv is not None,
        f"{src}_greeks": delta is not None,
        f"{src}_spread_ok": gate_spread_ok(b, a),
        f"{src}_fresh_ok": None if age is None else age <= QUOTE_MAX_AGE_S,
    }


def cmd_tick(a: argparse.Namespace) -> int:
    out: Path = a.out
    at = now_et()
    if a.until and at.date() > a.until:
        return 0
    rec: dict[str, Any] = {"at": at.isoformat(timespec="seconds"), "rth": is_open(at)}
    pin = load_account_pin()
    store = TokenStore()
    provider = TokenProvider(store, now=now_et)
    try:
        before = store.load()
        if before is None:
            raise RuntimeError("not signed in")
        t0 = time.monotonic()
        provider.access_token(rejected=before.access_token.get_secret_value())  # forced refresh
        after = store.load()
        assert after is not None
        rec["auth"] = {
            "ok": True,
            "refresh_ms": round((time.monotonic() - t0) * 1000),
            "rotated_refresh": _fp(after.refresh_token.get_secret_value())
            != _fp(before.refresh_token.get_secret_value()),
            "rotated_access": _fp(after.access_token.get_secret_value())
            != _fp(before.access_token.get_secret_value()),
            "expires_in_s": round(after.expires_at - after.obtained_at),
            "state": store.state().auth,
        }
    except Exception as exc:  # noqa: BLE001 - the failure mode is the evidence
        rec["auth"] = {
            "ok": False,
            "error": type(exc).__name__,
            "msg": str(exc)[:300],
            "state": store.state().auth,
            "state_reason": store.state().reason,
        }
        _append(out / "soak.jsonl", rec)
        _log(out, f"tick auth FAILED {rec['auth']}")
        return 1
    call = Timed(McpClient(provider, pin))
    try:
        acct = pinned_account(call("get_accounts"), pin)
        rec["account"] = {
            "ok": True,
            "agentic_allowed": acct.agentic_allowed,
            "masked": pin.masked if pin else None,
        }
    except Exception as exc:  # noqa: BLE001
        rec["account"] = {"ok": False, "error": type(exc).__name__, "msg": str(exc)[:200]}
    if rec["rth"] or a.force_quotes:
        rec["quotes"] = quote_tick(out, call, at, a)
    rec["calls"] = call.calls
    rec["errors"] = [c for c in call.calls if "err" in c]
    _append(out / "soak.jsonl", rec)
    _log(
        out,
        f"tick ok rth={rec['rth']} auth_rotated={rec['auth']['rotated_refresh']} "
        f"calls={len(call.calls)} errors={len(rec['errors'])} "
        f"quotes={rec.get('quotes', {}).get('contracts')}",
    )
    return 0


def quote_tick(out: Path, call: Timed, at: dt.datetime, a: argparse.Namespace) -> dict[str, Any]:
    pool = ticker_pool()
    state_path = out / "rotation.json"
    idx = json.loads(state_path.read_text())["next"] if state_path.is_file() else 0
    tickers = [pool[(idx + k) % len(pool)] for k in range(a.tickers)]
    write_json(state_path, {"next": (idx + a.tickers) % len(pool), "pool": pool})
    contracts: list[dict[str, Any]] = []
    spots: dict[str, str | None] = {}
    errors: list[str] = []
    for t in tickers:
        try:
            spot, picked = resolve(call, t, at.date())
            spots[t] = None if spot is None else str(spot)
            contracts += picked
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{t}: {type(exc).__name__}: {str(exc)[:160]}")
    stamp = at.isoformat(timespec="seconds")
    umap = check_uuid_map(out, contracts, stamp)
    t_rh = dt.datetime.now(tz=ET)
    rhq = rh_quotes(call, [c["uuid"] for c in contracts]) if contracts else {}
    alp, alp_ms, alp_err = (
        alpaca_snapshots([c["occ"] for c in contracts]) if contracts else ({}, 0, None)
    )
    t_alp = dt.datetime.now(tz=ET)
    for c in contracts:
        q = rhq.get(c["uuid"]) or {}
        s = alp.get(c["occ"])
        lq = getattr(s, "latest_quote", None)
        g = getattr(s, "greeks", None)
        row = {"at": stamp, **c}
        row.update(
            _quote_row(
                "rh",
                q.get("bid_price"),
                q.get("ask_price"),
                q.get("updated_at"),
                q.get("implied_volatility"),
                q.get("delta"),
                t_rh,
            )
        )
        row.update(
            _quote_row(
                "alp",
                getattr(lq, "bid_price", None),
                getattr(lq, "ask_price", None),
                getattr(lq, "timestamp", None),
                getattr(s, "implied_volatility", None),
                getattr(g, "delta", None),
                t_alp,
            )
        )
        row["rh_oi"] = q.get("open_interest")
        row["rh_volume"] = q.get("volume")
        _append(out / "quotes.jsonl", row)
    return {
        "tickers": tickers,
        "spots": spots,
        "contracts": len(contracts),
        "rh_quoted": len(rhq),
        "alpaca_quoted": len(alp),
        "alpaca_ms": alp_ms,
        "alpaca_error": alp_err,
        "uuid_map": umap,
        "errors": errors,
    }


def cmd_burst(a: argparse.Namespace) -> int:
    """Rate-limit probe: *n* get_option_quotes calls over *threads* clients, no retries."""
    pin = load_account_pin()
    provider = TokenProvider(TokenStore(), now=now_et)
    seed = McpClient(provider, pin)
    chain = data_of(seed.call("get_option_chains", {"underlying_symbol": "SPY"}))["chains"][0]
    exp = chain["expiration_dates"][3]
    insts = data_of(
        seed.call(
            "get_option_instruments",
            {"chain_id": chain["id"], "expiration_dates": exp, "type": "call"},
        )
    )["instruments"]
    ids = [r["id"] for r in insts[:20]]
    clients = [McpClient(provider, pin, retries=0) for _ in range(a.threads)]
    for c in clients:
        c.initialize()

    def one(i: int) -> dict[str, Any]:
        c = clients[i % a.threads]
        t0 = time.monotonic()
        try:
            c.call("get_option_quotes", {"instrument_ids": ids})
            return {"i": i, "ms": round((time.monotonic() - t0) * 1000), "ok": True}
        except Exception as exc:  # noqa: BLE001
            return {
                "i": i,
                "ms": round((time.monotonic() - t0) * 1000),
                "ok": False,
                "err": f"{type(exc).__name__}: {str(exc)[:160]}",
            }

    t0 = time.monotonic()
    with cf.ThreadPoolExecutor(a.threads) as pool:
        res = list(pool.map(one, range(a.n)))
    wall = time.monotonic() - t0
    ms = [r["ms"] for r in res if r["ok"]]
    summary = {
        "at": now_et().isoformat(timespec="seconds"),
        "n": a.n,
        "threads": a.threads,
        "ids_per_call": len(ids),
        "ok": len(ms),
        "failed": [r for r in res if not r["ok"]][:10],
        "fail_count": sum(not r["ok"] for r in res),
        "wall_s": round(wall, 1),
        "calls_per_min": round(a.n / wall * 60),
        "ms_p50": statistics.median(ms) if ms else None,
        "ms_p95": sorted(ms)[int(len(ms) * 0.95) - 1] if ms else None,
        "ms_max": max(ms) if ms else None,
    }
    _append(a.out / "burst.jsonl", summary)
    print(json.dumps(summary, indent=1))
    return 0


def _pct(xs: list[float], p: float) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    return None if not xs else xs[min(len(xs) - 1, int(len(xs) * p))]


def cmd_report(a: argparse.Namespace) -> int:
    ticks = (
        [json.loads(x) for x in (a.out / "soak.jsonl").read_text().splitlines()]
        if (a.out / "soak.jsonl").is_file()
        else []
    )
    quotes = (
        [json.loads(x) for x in (a.out / "quotes.jsonl").read_text().splitlines()]
        if (a.out / "quotes.jsonl").is_file()
        else []
    )
    auth = [t["auth"] for t in ticks]
    sessions = sorted({t["at"][:10] for t in ticks if t.get("rth") and t.get("quotes")})
    rep: dict[str, Any] = {
        "ticks": len(ticks),
        "first": ticks[0]["at"] if ticks else None,
        "last": ticks[-1]["at"] if ticks else None,
        "auth_ok": sum(x["ok"] for x in auth),
        "auth_failed": [t for t in ticks if not t["auth"]["ok"]][:5],
        "refresh_rotated": sum(bool(x.get("rotated_refresh")) for x in auth),
        "expires_in_s": sorted({x.get("expires_in_s") for x in auth if x.get("ok")}),
        "account_ok": sum(bool(t.get("account", {}).get("ok")) for t in ticks),
        "rth_sessions": sessions,
        "quote_rows": len(quotes),
    }
    lat: dict[str, list[int]] = {}
    errs: dict[str, int] = {}
    for t in ticks:
        for c in t.get("calls", []):
            lat.setdefault(c["tool"], []).append(c["ms"])
            if "err" in c:
                errs[f"{c['tool']}:{c['err']}"] = errs.get(f"{c['tool']}:{c['err']}", 0) + 1
    rep["latency_ms"] = {
        k: {"n": len(v), "p50": _pct(v, 0.5), "p95": _pct(v, 0.95), "max": max(v)}
        for k, v in sorted(lat.items())
    }
    rep["call_errors"] = errs
    for src in ("rh", "alp"):
        rows = [q for q in quotes if q.get(f"{src}_bid") is not None]
        rep[src] = {
            "quoted": len(rows),
            "two_sided": sum(
                1 for q in rows if Decimal(q[f"{src}_bid"]) > 0 and Decimal(q[f"{src}_ask"]) > 0
            ),
            "spread_ok": sum(bool(q[f"{src}_spread_ok"]) for q in rows),
            "fresh_ok": sum(bool(q[f"{src}_fresh_ok"]) for q in rows),
            "age_s_p50": _pct([q[f"{src}_age_s"] for q in rows], 0.5),
            "age_s_p95": _pct([q[f"{src}_age_s"] for q in rows], 0.95),
            "iv": sum(bool(q[f"{src}_iv"]) for q in rows),
            "greeks": sum(bool(q[f"{src}_greeks"]) for q in rows),
        }
    both = [q for q in quotes if q.get("rh_bid") is not None and q.get("alp_bid") is not None]
    alp_fail = [q for q in both if q["alp_spread_ok"] is False]
    alp_stale = [q for q in both if q["alp_fresh_ok"] is False]
    rel = [abs(Decimal(q["rh_spread"]) - Decimal(q["alp_spread"])) for q in both]
    narrower = sum(1 for q in both if Decimal(q["rh_spread"]) < Decimal(q["alp_spread"]))
    rep["paired"] = {
        "n": len(both),
        "rh_narrower": narrower,
        "rh_spread_med": _pct([float(q["rh_spread"]) for q in both], 0.5),
        "alp_spread_med": _pct([float(q["alp_spread"]) for q in both], 0.5),
        "abs_spread_diff_med": _pct([float(x) for x in rel], 0.5),
        "mid_diff_med": _pct([abs(float(q["rh_mid"]) - float(q["alp_mid"])) for q in both], 0.5),
        "alp_spread_fail": len(alp_fail),
        "alp_spread_fail_rh_pass": sum(bool(q["rh_spread_ok"]) for q in alp_fail),
        "alp_stale": len(alp_stale),
        "alp_stale_rh_fresh": sum(bool(q["rh_fresh_ok"]) for q in alp_stale),
        "rh_spread_fail_alp_pass": sum(
            1 for q in both if q["rh_spread_ok"] is False and q["alp_spread_ok"]
        ),
        "by_sleeve": {s: sum(1 for q in both if q["sleeve"] == s) for s in SLEEVES},
        "symbols": sorted({q["symbol"] for q in both}),
    }
    um = a.out / "uuid_map.json"
    if um.is_file():
        m = json.loads(um.read_text())
        rep["uuid_map"] = {
            "occ": len(m),
            "seen_more_than_once": sum(1 for v in m.values() if v["seen"] > 1),
            "changed": sum(1 for v in m.values() if v["changes"]),
        }
    bp = a.out / "burst.jsonl"
    if bp.is_file():
        rep["burst"] = [json.loads(x) for x in bp.read_text().splitlines()]
    write_json(a.out / "report.json", rep)
    print(json.dumps(rep, indent=1, default=str))
    return 0


PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{python}</string>
    <string>{script}</string>
    <string>tick</string>
    <string>--until</string><string>{until}</string>
  </array>
  <key>WorkingDirectory</key><string>{home}</string>
  <key>StartInterval</key><integer>1800</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{out}/launchd.out.log</string>
  <key>StandardErrorPath</key><string>{out}/launchd.err.log</string>
  <key>EnvironmentVariables</key>
  <dict><key>ARC_ENV</key><string>paper</string></dict>
</dict>
</plist>
"""


def cmd_install(a: argparse.Namespace) -> int:
    bin_dir = Path.home() / ".arc/spike/bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    here = Path(__file__).resolve().parent
    for name in ("robinhood_spike_soak.py", "robinhood_spike_common.py"):
        shutil.copy2(here / name, bin_dir / name)
    a.out.mkdir(parents=True, exist_ok=True)
    os.chmod(Path.home() / ".arc/spike", 0o700)
    plist = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
    plist.write_text(
        PLIST.format(
            label=LABEL,
            python=a.python,
            script=bin_dir / "robinhood_spike_soak.py",
            until=a.until,
            home=Path.home(),
            out=a.out,
        )
    )
    print(
        f"wrote {plist}\nload: launchctl bootstrap gui/$(id -u) {plist}\n"
        f"stop: launchctl bootout gui/$(id -u)/{LABEL}"
    )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("tick", "burst", "report", "install"):
        p = sub.add_parser(name)
        p.add_argument("--out", type=Path, default=DEFAULT_OUT)
        p.add_argument("--until", type=dt.date.fromisoformat, default=dt.date(2026, 12, 31))
        if name == "tick":
            p.add_argument("--tickers", type=int, default=TICKERS_PER_TICK)
            p.add_argument(
                "--force-quotes", action="store_true", help="quote outside RTH (shape test)"
            )
        if name == "burst":
            p.add_argument("-n", type=int, default=60)
            p.add_argument("--threads", type=int, default=4)
        if name == "install":
            p.add_argument("--python", default=str(REPO / ".venv/bin/python"))
    a = ap.parse_args()
    try:
        return {"tick": cmd_tick, "burst": cmd_burst, "report": cmd_report, "install": cmd_install}[
            a.cmd
        ](a)
    except Exception:
        _log(a.out, "CRASH " + traceback.format_exc().replace("\n", " | ")[:2000])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
