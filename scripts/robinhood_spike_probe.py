"""E29.2 exploration probe: chain → instruments → quotes for one underlying (read-only).

    .venv/bin/python scripts/robinhood_spike_probe.py SPY [--out <dir>]

Prints answer shapes (keys, first rows) with the account masked; writes raw
(redacted) answers under ``--out``. Read tools only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import client, data_of, redact, timed, write_json  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--out", type=Path, default=Path.home() / ".hermes/cache/scratch/e292/probe")
    a = ap.parse_args()
    c, pin = client()
    chains, ms = timed(c, "get_option_chains", {"underlying_symbol": a.symbol})
    write_json(a.out / f"{a.symbol}_chains.json", redact(chains, pin))
    cd = data_of(chains)
    print("chains ms", ms, "count", len(cd["chains"]))
    for ch in cd["chains"]:
        print(
            " chain",
            ch["id"],
            ch["symbol"],
            "exps",
            len(ch["expiration_dates"] or []),
            (ch["expiration_dates"] or [])[:6],
            "ticks",
            ch["min_ticks"],
        )
    ch = cd["chains"][0]
    exp = ch["expiration_dates"][min(5, len(ch["expiration_dates"]) - 1)]
    inst, ms = timed(
        c, "get_option_instruments", {"chain_id": ch["id"], "expiration_dates": exp, "type": "call"}
    )
    write_json(a.out / f"{a.symbol}_instruments_{exp}.json", redact(inst, pin))
    rows = data_of(inst)["instruments"]
    print("instruments ms", ms, "rows", len(rows), "next", bool(data_of(inst).get("next")))
    print(json.dumps(rows[0], indent=1))
    ids = [r["id"] for r in rows[:3]]
    q, ms = timed(c, "get_option_quotes", {"instrument_ids": ids})
    write_json(a.out / f"{a.symbol}_quotes.json", redact(q, pin))
    print("quotes ms", ms)
    print(json.dumps(redact(q, pin), indent=1)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
