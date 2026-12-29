"""E33.3: the free 2008-2023 SPY option file. Get it, load it, check it. Quotes only.

    .venv/bin/python scripts/spy_history.py fetch [--data-dir data]   # download, cut at 2024, load
    .venv/bin/python scripts/spy_history.py check [--data-dir data]   # against the limits

``check`` refuses to run until ``config/data_checks/spy-history.yaml`` and the code are
committed. It prints Markdown tables of totals: no trade, and no trade result.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LIMITS = ROOT / "config" / "data_checks" / "spy-history.yaml"
FIRST, LAST = dt.date(2007, 12, 1), dt.date(2023, 12, 31)
COMPARED = (dt.date(2020, 1, 1), LAST)


def _fetch(data_dir: Path) -> int:
    from arc.research import spy_file
    from arc.utils.calendar import now_et
    from scripts.fetch_index_inputs import treasury_rates

    got = spy_file.fetch(data_dir, now=now_et())
    rates = treasury_rates(FIRST, LAST)
    rates.to_parquet(data_dir / spy_file.RATES, index=False)
    counts = spy_file.load(data_dir)
    sys.stdout.write(json.dumps({"files": got, "rates": len(rates), "loaded": counts}, indent=1))
    sys.stdout.write("\n")
    return 0


def _table(rows: list[dict[str, object]]) -> str:
    def cell(v: object) -> str:
        return f"{v:.4g}" if isinstance(v, float) else str(v)

    head = list(rows[0])
    lines = [head, ["---"] * len(head), *([cell(r[h]) for h in head] for r in rows)]
    return "\n".join("| " + " | ".join(x) + " |" for x in lines) + "\n"


def _check(data_dir: Path) -> int:
    import pandas as pd

    from arc.research import history_check as hc
    from arc.research import spy_file
    from arc.research.closes import UnderlyingStore
    from arc.research.data import PROVIDER, RateCurve
    from arc.research.trials import TrialLog

    log = TrialLog(ROOT)
    log.committed_spec(LIMITS, merged=False)
    limits = hc.read_limits(LIMITS)
    theirs = spy_file.read_closes(data_dir)
    r = pd.read_parquet(data_dir / spy_file.RATES)
    rates = RateCurve(0.0, pd.Series(r["rate"].to_numpy(), index=list(r["date"])))
    closes = UnderlyingStore(data_dir).read("SPY")
    closes = closes[pd.Index(closes.index) <= LAST]

    ours = hc.QuoteSource(data_dir, PROVIDER, closes, rates)
    # The same close for both, so that a difference comes from the quotes alone.
    file = hc.QuoteSource(data_dir, spy_file.FILE_PROVIDER, closes, rates)
    compared = hc.compare(ours, file, theirs, *COMPARED)
    alone = hc.QuoteSource(data_dir, spy_file.FILE_PROVIDER, theirs["close"], rates)
    years = hc.coverage(alone, range(2008, 2024))
    result = hc.verdict(limits, compared, years)
    own = hc.coverage(ours, range(2020, 2024))

    failed = result[~result["ok"]]
    say = sys.stdout.write
    say(f"Limits and code at commit {log.git_sha()[:12]}\n\n")
    say(f"**{'Rejected' if len(failed) else 'Accepted'}**: ")
    say(f"{len(result) - len(failed)} of {len(result)} limits hold\n\n")
    say(_table([{"figure": k, "value": v} for k, v in compared.items()]) + "\n")
    say("The file, year by year\n\n" + _table(years.to_dict("records")) + "\n")
    say("Our own quotes, for scale (not judged)\n\n" + _table(own.to_dict("records")) + "\n")
    say(_table(result[result["where"].str.contains("-")].to_dict("records")) + "\n")
    if len(failed):
        say("Failed:\n\n" + _table(failed.to_dict("records")))
    return 1 if len(failed) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The free 2008-2023 SPY option file (E33.3)")
    ap.add_argument("command", choices=("fetch", "check"))
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    args = ap.parse_args(argv)
    return (_fetch if args.command == "fetch" else _check)(args.data_dir)


if __name__ == "__main__":
    raise SystemExit(main())
