"""E38.1: can the Robinhood account trade an XSP put spread, and what does it quote?

    .venv/bin/python scripts/robinhood_xsp_check.py --out <scratch dir>

Reads plus ``review_option_order`` (simulate only) through Arc's allow-listed client.
``client.call`` refuses every gated write, and this script never uses ``call_write``.
XSP is read on SPY's expiry and, when it differs, on its own nearest one.
Each review is priced so that it could not fill: a credit asks twice the combo's high
side, a debit bids half its low side. Answers go to ``--out`` with the account masked;
nothing is written to a store.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import client, data_of, redact, stamp, timed, today, write_json
from robinhood_spike_review import instruments, nonmarketable, pick_expiry, quotes

from arc.broker.robinhood.mcp_client import McpError, ToolCallError
from arc.structures.occ import format_occ

SHORT_DELTAS = (0.16, 0.30)
WIDTH = Decimal(5)


def _near(rows: list[dict], q: dict[str, dict], delta: float) -> dict | None:
    """The put nearest *delta* that also has a strike $5 below it."""
    strikes = {Decimal(r["strike_price"]) for r in rows}
    ok = [
        r
        for r in rows
        if q.get(r["id"], {}).get("delta") is not None
        and Decimal(r["strike_price"]) - WIDTH in strikes
    ]
    return min(ok, key=lambda r: abs(abs(float(q[r["id"]]["delta"])) - delta), default=None)


def spread_rows(c: Any, symbol: str, dte: int, expiry: str | None = None) -> dict[str, Any]:
    """The chain facts and both put spreads' quotes for *symbol* at *expiry* or near *dte*."""
    ans, _ = timed(c, "get_option_chains", {"underlying_symbol": symbol})
    chains = data_of(ans).get("chains") or []
    out: dict[str, Any] = {
        "chains": [
            {k: v for k, v in ch.items() if k != "expiration_dates"}
            | {"expirations": len(ch.get("expiration_dates") or [])}
            for ch in chains
        ]
    }
    if not chains:
        return out
    chain = chains[0]
    exp = expiry or pick_expiry(chain["expiration_dates"], today(), dte)
    if exp not in chain["expiration_dates"]:
        return out
    puts = instruments(c, chain["id"], exp, "put")
    q: dict[str, dict] = {}
    for i in range(0, len(puts), 20):
        q |= quotes(c, [r["id"] for r in puts[i : i + 20]])
    out |= {"expiry": exp, "puts": len(puts), "quoted": len(q), "spreads": {}}
    by_strike = {Decimal(r["strike_price"]): r for r in puts}
    for delta in SHORT_DELTAS:
        short = _near(puts, q, delta)
        if short is None:
            continue
        long = by_strike[Decimal(short["strike_price"]) - WIDTH]
        out["spreads"][f"put_{round(delta * 100)}d"] = {
            "legs": [
                {
                    "occ": format_occ(
                        r["chain_symbol"],
                        dt.date.fromisoformat(exp),
                        "put",
                        Decimal(r["strike_price"]),
                    ),
                    "instrument": r,
                    "quote": q.get(r["id"]),
                }
                for r in (short, long)
            ]
        }
    return out


def review(c: Any, pin: Any, spread: dict[str, Any], effect: str) -> dict[str, Any]:
    """One simulated order: sell the spread to open, or buy it back to close."""
    short, long = (x["instrument"] for x in spread["legs"])
    q = {x["instrument"]["id"]: x["quote"] for x in spread["legs"]}
    first, second, direction = (
        ("sell", "buy", "credit") if effect == "open" else ("buy", "sell", "debit")
    )
    legs = [
        {"option_id": short["id"], "side": first, "position_effect": effect},
        {"option_id": long["id"], "side": second, "position_effect": effect},
    ]
    args = {
        "legs": legs,
        "quantity": "1",
        "direction": direction,
        "price": nonmarketable(legs, q, direction),
        "time_in_force": "gfd",
    }
    try:
        ans, ms = timed(c, "review_option_order", args)
    except (ToolCallError, McpError) as exc:
        return {"accepted": False, "request": args, "error": str(exc)}
    return {"accepted": True, "ms": ms, "request": args, "answer": redact(ans, pin)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dte", type=int, default=30)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    c, pin = client()
    out: dict[str, Any] = {"at": stamp()}
    for name, symbol in (("SPY", "SPY"), ("XSP", "XSP"), ("XSP_own_expiry", "XSP")):
        got = spread_rows(c, symbol, a.dte, out["SPY"].get("expiry") if name == "XSP" else None)
        spread = got.get("spreads", {}).get("put_16d")
        if spread and name != "XSP_own_expiry":
            got["reviews"] = {e: review(c, pin, spread, e) for e in ("open", "close")}
        out[name] = got
    path = a.out / f"xsp_check_{out['at'][:16].replace(':', '')}.json"
    write_json(path, redact(out, pin))
    sys.stdout.write(f"written {path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
