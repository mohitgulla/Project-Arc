"""E29.2 Q4: resolve one OCC leg in a single get_option_instruments call (read-only).

    .venv/bin/python scripts/robinhood_spike_occ.py AAPL270115C00337500 [...]

Prints OCC -> instrument UUID, chain id, min_ticks and latency; no account data.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import client, data_of  # noqa: E402

from arc.structures.occ import parse_occ  # noqa: E402


def main(argv: list[str]) -> int:
    c, _ = client()
    for occ in argv or ["AAPL270115C00337500", "SPY270122P00722000"]:
        leg = parse_occ(occ)
        args = {
            "chain_symbol": leg.root,
            "expiration_dates": leg.expiration.isoformat(),
            "strike_price": f"{leg.strike:.4f}",
            "type": "call" if leg.kind.value == "c" else "put",
            "state": "active",
        }
        t0 = time.monotonic()
        rows = data_of(c.call("get_option_instruments", args)).get("instruments") or []
        ms = round((time.monotonic() - t0) * 1000)
        print(
            occ,
            f"{len(rows)} row(s)",
            [(r["id"], r["chain_id"], r["chain_symbol"], r.get("min_ticks")) for r in rows],
            f"{ms} ms",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
