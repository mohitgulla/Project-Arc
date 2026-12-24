"""E29.2 Q5/Q6: ``review_option_order`` shapes on singles, verticals and an iron condor.

    .venv/bin/python scripts/robinhood_spike_review.py SPY --out <dir>

Simulate only. ``review_option_order`` places nothing, and Arc's client has no
``place_option_order`` (E29.1 allow-list). Every price is deliberately
non-marketable: a debit is bid well under the combo's natural (low) side, a credit
asks well over the combo's natural (high) side. The script also reads the
trade-approval setting, pending approvals and option orders (all reads), and writes
every answer (account masked) under ``--out``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import client, data_of, redact, stamp, timed, write_json  # noqa: E402

from arc.broker.robinhood.mcp_client import ToolCallError  # noqa: E402

TICK = Decimal("0.01")


def _d(x: Any) -> Decimal:
    return Decimal(str(x))


def pick_expiry(exps: list[str], today: dt.date, target_dte: int) -> str:
    return min(exps, key=lambda e: abs((dt.date.fromisoformat(e) - today).days - target_dte))


def instruments(c: Any, chain_id: str, exp: str, kind: str) -> list[dict]:
    rows: list[dict] = []
    cursor = None
    while True:
        args = {"chain_id": chain_id, "expiration_dates": exp, "type": kind}
        if cursor:
            args["cursor"] = cursor
        out, _ = timed(c, "get_option_instruments", args)
        d = data_of(out)
        rows += d.get("instruments") or []
        cursor = d.get("next")
        if not cursor:
            return sorted(rows, key=lambda r: _d(r["strike_price"]))


def nearest(rows: list[dict], strike: Decimal) -> int:
    return min(range(len(rows)), key=lambda i: abs(_d(rows[i]["strike_price"]) - strike))


def quotes(c: Any, ids: list[str]) -> dict[str, dict]:
    out, _ = timed(c, "get_option_quotes", {"instrument_ids": ids})
    return {r["quote"]["instrument_id"]: r["quote"] for r in data_of(out)["results"]}


def leg(r: dict, side: str) -> dict:
    return {"option_id": r["id"], "side": side, "position_effect": "open"}


def nonmarketable(legs: list[dict], q: dict[str, dict], direction: str) -> str:
    """Debit: half the combo's low side (bid-side) net; credit: twice its high side."""
    low = high = Decimal(0)
    for lg in legs:
        bid, ask = _d(q[lg["option_id"]]["bid_price"]), _d(q[lg["option_id"]]["ask_price"])
        if lg["side"] == "buy":
            low, high = low + bid, high + ask
        else:
            low, high = low - ask, high - bid
    if direction == "debit":
        price = max(TICK, (low / 2).quantize(TICK))
    else:
        price = max(TICK, (-low * 2).quantize(TICK))  # receive 2x the most a buyer pays
    return str(price)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--dte", type=int, default=30)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    c, pin = client()
    out: dict[str, Any] = {"at": stamp(), "symbol": a.symbol}

    setting, ms = timed(c, "get_trade_approval_setting")
    out["get_trade_approval_setting"] = {"ms": ms, "answer": redact(setting, pin)}
    approvals, ms = timed(c, "get_trade_approvals")
    out["get_trade_approvals"] = {"ms": ms, "answer": redact(approvals, pin)}
    orders, ms = timed(c, "get_option_orders")
    out["get_option_orders"] = {"ms": ms, "answer": redact(orders, pin)}
    portfolio, ms = timed(c, "get_portfolio")
    out["get_portfolio"] = {"ms": ms, "answer": redact(portfolio, pin)}

    spot_ans, _ = timed(c, "get_equity_quotes", {"symbols": [a.symbol]})
    out["get_equity_quotes"] = redact(spot_ans, pin)
    sq = (data_of(spot_ans).get("quotes") or data_of(spot_ans).get("results") or [{}])[0]
    sq = sq.get("quote", sq)
    spot = _d(sq.get("last_trade_price") or sq.get("mark_price") or sq.get("ask_price"))
    chains, _ = timed(c, "get_option_chains", {"underlying_symbol": a.symbol})
    chain = data_of(chains)["chains"][0]
    today = dt.date.fromisoformat(out["at"][:10])
    exp = pick_expiry(chain["expiration_dates"], today, a.dte)
    calls = instruments(c, chain["id"], exp, "call")
    puts = instruments(c, chain["id"], exp, "put")
    ic, ip = nearest(calls, spot), nearest(puts, spot)
    step = max(1, len(calls) // 60)  # ~a few strikes apart on dense chains
    c_atm, c_otm = calls[ic], calls[min(ic + 2 * step, len(calls) - 1)]
    c_far = calls[min(ic + 4 * step, len(calls) - 1)]
    p_atm, p_otm = puts[ip], puts[max(ip - 2 * step, 0)]
    p_far = puts[max(ip - 4 * step, 0)]
    ids = [r["id"] for r in (c_atm, c_otm, c_far, p_atm, p_otm, p_far)]
    q = quotes(c, ids)
    out["context"] = {
        "spot": str(spot),
        "expiry": exp,
        "strikes": {
            k: r["strike_price"]
            for k, r in {
                "c_atm": c_atm,
                "c_otm": c_otm,
                "c_far": c_far,
                "p_atm": p_atm,
                "p_otm": p_otm,
                "p_far": p_far,
            }.items()
        },
        "quotes": {
            i: {k: q[i][k] for k in ("bid_price", "ask_price", "mark_price", "updated_at")}
            for i in q
        },
    }

    cases: dict[str, tuple[list[dict], str | None]] = {
        "single_long_call": ([leg(c_atm, "buy")], None),
        "single_long_put": ([leg(p_atm, "buy")], None),
        "debit_call_vertical": ([leg(c_atm, "buy"), leg(c_otm, "sell")], "debit"),
        "debit_put_vertical": ([leg(p_atm, "buy"), leg(p_otm, "sell")], "debit"),
        "credit_put_vertical": ([leg(p_otm, "sell"), leg(p_far, "buy")], "credit"),
        "credit_call_vertical": ([leg(c_otm, "sell"), leg(c_far, "buy")], "credit"),
        "iron_condor": (
            [leg(p_far, "buy"), leg(p_otm, "sell"), leg(c_otm, "sell"), leg(c_far, "buy")],
            "credit",
        ),
    }
    out["reviews"] = {}
    for name, (legs, direction) in cases.items():
        args: dict[str, Any] = {
            "legs": legs,
            "quantity": "1",
            "price": nonmarketable(legs, q, direction or "debit"),
            "time_in_force": "gfd",
        }
        if direction:
            args["direction"] = direction
        try:
            ans, ms = timed(c, "review_option_order", args)
            rec = {"ok": True, "ms": ms, "request": redact(args, pin), "answer": redact(ans, pin)}
        except ToolCallError as exc:
            rec = {"ok": False, "request": redact(args, pin), "error": str(exc)}
        out["reviews"][name] = rec
        d = data_of(rec.get("answer") or {})
        print(
            f"{name:22s} ok={rec['ok']} price={args['price']} "
            f"approval={d.get('customer_approval_required')} "
            f"reason={d.get('customer_approval_required_reason')} "
            f"checks={d.get('order_checks')} collateral={(d.get('collateral') or {}).get('cash')} "
            f"fee={(d.get('fees') or {}).get('total_fee')} err={rec.get('error', '')[:160]}"
        )
    write_json(a.out / f"review_{a.symbol}_{out['at'][:10]}.json", out)
    print("written", a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
