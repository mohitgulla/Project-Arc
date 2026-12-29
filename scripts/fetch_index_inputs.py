"""E30.2 (D146): fetch the index study's two free side inputs into ``<data-dir>/rates/``.

    .venv/bin/python scripts/fetch_index_inputs.py [--data-dir data] [--start 2019-12-01]

* ``treasury_3m.parquet`` (``date``, ``rate``): FRED ``DTB3``, the 3-month T-bill
  secondary-market rate. DTB3 is a bank-discount rate, so it is converted to the simple
  365-day investment yield ``365 d / (360 - 91 d)`` and stored as a decimal.
* ``dividends.json``: SPY/QQQ/IWM cash dividends per share by ex-date (Alpaca corporate
  actions) with the date range fetched, so the study can refuse an uncovered window.

These are reference inputs, not option outcomes. Re-running overwrites both files.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TICKERS = ("SPY", "QQQ", "IWM")
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DTB3&cosd={start}&coed={end}"


def investment_yield(discount_pct: float, days: int = 91) -> float:
    d = discount_pct / 100.0
    return 365.0 * d / (360.0 - days * d)


def treasury_rates(start: dt.date, end: dt.date) -> pd.DataFrame:
    """``date`` and ``rate`` of the 3-month T-bill, as described above."""
    import pandas as pd

    with urllib.request.urlopen(FRED.format(start=start, end=end), timeout=60) as resp:
        csv = pd.read_csv(io.StringIO(resp.read().decode()))
    csv["DTB3"] = pd.to_numeric(csv["DTB3"], errors="coerce")
    csv = csv.dropna()
    return pd.DataFrame(
        {
            "date": [dt.date.fromisoformat(d) for d in csv["observation_date"]],
            "rate": [investment_yield(v) for v in csv["DTB3"]],
        }
    )


def main(argv: list[str] | None = None) -> int:
    from alpaca.data.enums import CorporateActionsType
    from alpaca.data.historical.corporate_actions import CorporateActionsClient
    from alpaca.data.requests import CorporateActionsRequest

    from arc.data.history.cli import _load_alpaca_env
    from arc.utils.calendar import now_et

    ap = argparse.ArgumentParser(description="Fetch T-bill rates and ETF dividends (E30.2)")
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    ap.add_argument("--start", type=dt.date.fromisoformat, default=dt.date(2019, 12, 1))
    ap.add_argument("--end", type=dt.date.fromisoformat, default=None, help="Default: yesterday")
    args = ap.parse_args(argv)
    end = args.end or now_et().date() - dt.timedelta(days=1)
    out = args.data_dir / "rates"

    rates = treasury_rates(args.start, end)

    _load_alpaca_env()
    client = CorporateActionsClient(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_SECRET_KEY"])
    dividends = {}
    for t in TICKERS:
        got = client.get_corporate_actions(
            CorporateActionsRequest(
                symbols=[t],
                types=[CorporateActionsType.CASH_DIVIDEND],
                start=args.start,
                end=end,
            )
        )
        rows = sorted((a.ex_date.isoformat(), float(a.rate)) for v in got.data.values() for a in v)
        if rates.empty or not rows:
            sys.stderr.write(f"nothing fetched for rates or {t} dividends; files unchanged\n")
            return 1
        dividends[t] = {"from": args.start.isoformat(), "to": end.isoformat(), "rows": rows}

    out.mkdir(parents=True, exist_ok=True)
    rates.to_parquet(out / "treasury_3m.parquet", index=False)
    (out / "dividends.json").write_text(json.dumps(dividends, indent=1) + "\n")
    sys.stdout.write(f"{out}: {len(rates)} rates {rates.date.min()} -> {rates.date.max()}; ")
    sys.stdout.write(", ".join(f"{t} {len(d['rows'])}" for t, d in dividends.items()))
    sys.stdout.write(" dividends\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
