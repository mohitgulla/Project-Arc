"""E30.4 (D146): fetch the index entry rules' two missing free inputs into ``market_index/``.

    .venv/bin/python scripts/fetch_index_rule_inputs.py [--data-dir data]

* ``VIX3M.parquet``: Cboe's daily closes (``VIX.parquet`` comes from ``fetch_vix_history.py``).
* ``SPY.parquet``: raw SPY closes from 2018-06 to 2019-12 (Alpaca), so that a 200-session
  average exists from the first 2020 entry. The study reads only the sessions before its own
  closes begin, and this script refuses to write when the two series disagree.

Neither file holds an option outcome. Re-running overwrites both.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

START, END = dt.date(2018, 6, 1), dt.date(2019, 12, 31)


def main(argv: list[str] | None = None) -> int:
    from arc.backtest.market_index import write_index_closes
    from arc.backtest.underlying import AlpacaBarsSource, UnderlyingStore
    from arc.data.history.cli import _load_alpaca_env
    from arc.ingest.options_data import fetch_index_closes

    ap = argparse.ArgumentParser(description="Fetch VIX3M and early SPY closes (E30.4)")
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    args = ap.parse_args(argv)
    vix3m = fetch_index_closes("VIX3M")
    _load_alpaca_env()
    spy = AlpacaBarsSource().daily_closes("SPY", START, END)
    stored = UnderlyingStore(args.data_dir).read("SPY")
    gap = (spy - stored).dropna().abs()
    if not vix3m or gap.empty or gap.max() > 0.005:
        sys.stderr.write("VIX3M is empty, or the SPY closes disagree; nothing written\n")
        return 1
    for name, closes in (("VIX3M", vix3m), ("SPY", spy.to_dict())):
        p = write_index_closes(args.data_dir, name, closes)
        sys.stdout.write(f"{p}: {len(closes)} closes {min(closes)} -> {max(closes)}\n")
    sys.stdout.write(f"SPY matches the stored closes on {len(gap)} shared sessions\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
