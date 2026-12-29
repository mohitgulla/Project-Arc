"""E33.4: SPY closes, dividends and T-bill rates for the 2010-2019 test, and their checks.

    .venv/bin/python scripts/index_inputs_2009.py fetch [--data-dir data]
    .venv/bin/python scripts/index_inputs_2009.py check [--data-dir data] [--quotes-from NAME]

``fetch`` writes ``<data-dir>/inputs_2009_2023/`` in the layout the studies read:

* ``underlying_daily/SPY.parquet``: **raw** daily closes (Yahoo ``close``, which is adjusted for
  splits only, and SPY never had one). Yahoo's ``adjclose`` also takes dividends out and is not
  used: strikes are raw prices.
* ``rates/dividends.json``: cash dividends per share by ex-date, from the same answer.
* ``rates/treasury_3m.parquet``: FRED ``DTB3``, converted as in ``fetch_index_inputs.py``. Rates
  of zero and just below (2011, 2013, 2015) are real and kept.
* ``source.json``: addresses, time and row counts.

2020-2023 is there only to compare with the inputs those years already use. Nothing is written
when a session has no close, a year lacks its four dividends or a split shows up, and an existing
folder is not replaced without ``--replace``.

``check`` prints the comparison, the table per year and the weeks per year in which each entry
rule fires. It needs an option history for the volatility rule: ``--quotes-from`` names the
provider under ``options_eod/``; without it that rule reads "unknown". **No trade is priced.**
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import shutil
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arc.research.closes import UnderlyingStore, read_index_closes  # noqa: E402
from arc.research.data import (  # noqa: E402
    DEV_START,
    DIVIDENDS_FILE,
    HOLDOUT_START,
    TREASURY_FILE,
    VALIDATION_INPUTS,
    VALIDATION_START,
    IndexData,
)
from arc.research.entry import decide_entries  # noqa: E402
from arc.research.event_days import load_event_days  # noqa: E402
from arc.research.input_check import differences, rule_weeks, year_table  # noqa: E402
from arc.research.simulate import read_index_spec, weekly_entries  # noqa: E402
from arc.utils.calendar import ET, now_et, sessions_between  # noqa: E402
from scripts.fetch_index_inputs import FRED, investment_yield  # noqa: E402

START, END = dt.date(2009, 1, 1), HOLDOUT_START - dt.timedelta(days=1)
YAHOO = (
    "https://query2.finance.yahoo.com/v8/finance/chart/SPY"
    "?period1={start}&period2={end}&interval=1d&events=div%2Csplits"
)
RULES = ROOT / "config" / "index_studies" / "entry-rules.yaml"
ALL_RULES = "all_four"
DAY = dt.timedelta(days=1)
out = sys.stdout.write


def parse_yahoo(body: bytes) -> tuple[pd.Series, list[tuple[str, float]]]:
    """Raw closes by session before 2024, and ``(ex-date, amount)`` of each dividend."""
    got: dict[str, Any] = json.loads(body)["chart"]["result"][0]
    if got["events"].get("splits"):
        msg = "a split in the answer: 'close' is then not the price that traded"
        raise ValueError(msg)

    def day(stamp: int) -> dt.date:
        return dt.datetime.fromtimestamp(stamp, ET).date()

    # Prices come as 32-bit floats: 92.95999908 is 92.96.
    closes = {
        day(t): round(float(c), 4)
        for t, c in zip(got["timestamp"], got["indicators"]["quote"][0]["close"], strict=True)
        if c is not None and day(t) < HOLDOUT_START
    }
    paid = sorted((day(d["date"]), float(d["amount"])) for d in got["events"]["dividends"].values())
    dividends = [(d.isoformat(), a) for d, a in paid if d < HOLDOUT_START]
    return pd.Series(closes, dtype=float).sort_index(), dividends


def parse_rates(csv: str) -> pd.DataFrame:
    """``date`` and ``rate`` (decimal) of every day with a quote, zero and negative included."""
    df = pd.read_csv(io.StringIO(csv))
    df["DTB3"] = pd.to_numeric(df["DTB3"], errors="coerce")
    df = df.dropna()
    return pd.DataFrame(
        {
            "date": [dt.date.fromisoformat(d) for d in df["observation_date"]],
            "rate": [investment_yield(v) for v in df["DTB3"]],
        }
    )


def problems(closes: pd.Series, dividends: list[tuple[str, float]], rates: pd.DataFrame) -> str:
    """Why the fetched inputs may not be stored; empty when they may."""
    sessions = sessions_between(START, END)
    missing = sorted(set(sessions) - set(closes.index))
    extra = sorted(set(closes.index) - set(sessions))
    if missing or extra:
        return f"SPY closes: {len(missing)} sessions missing, {len(extra)} extra {missing[:3]}"
    per_year = {y: sum(d.startswith(str(y)) for d, _ in dividends) for y in range(2009, 2024)}
    if set(per_year.values()) != {4}:
        return f"SPY pays four dividends a year, got {per_year}"
    if rates.empty or rates["date"].min() > START + 5 * DAY or rates["date"].max() < END - 5 * DAY:
        return "the T-bill series does not cover the window"
    return ""


def _get(url: str) -> bytes:  # pragma: no cover - network
    req = urllib.request.Request(url)  # noqa: S310 - fixed https URLs
    if "yahoo" in url:  # turns Python's own name away; FRED turns browsers away
        req.add_header("User-Agent", "Mozilla/5.0")
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
        body: bytes = resp.read()
        return body


def fetch(data_dir: Path, *, replace: bool, now: dt.datetime) -> int:
    folder = data_dir / VALIDATION_INPUTS
    if folder.exists() and not replace:
        sys.stderr.write(f"{folder} exists; --replace overwrites it\n")
        return 1
    stamps = {
        k: int(dt.datetime.combine(d, dt.time(), ET).timestamp())
        for k, d in (("start", START), ("end", HOLDOUT_START))
    }
    urls = {"yahoo": YAHOO.format(**stamps), "fred": FRED.format(start=START, end=END)}
    closes, dividends = parse_yahoo(_get(urls["yahoo"]))
    rates = parse_rates(_get(urls["fred"]).decode())
    why = problems(closes, dividends, rates)
    if why:
        sys.stderr.write(f"nothing written: {why}\n")
        return 1
    if folder.exists():
        shutil.rmtree(folder)
    UnderlyingStore(folder).write("SPY", closes)
    (folder / "rates").mkdir()
    rates.to_parquet(folder / TREASURY_FILE, index=False)
    cover = {"from": START.isoformat(), "to": END.isoformat(), "rows": dividends}
    (folder / DIVIDENDS_FILE).write_text(json.dumps({"SPY": cover}, indent=1) + "\n")
    counts = {"closes": len(closes), "dividends": len(dividends), "rates": len(rates)}
    source = {"fetched_at": now.isoformat(), "urls": urls, "rows": counts}
    (folder / "source.json").write_text(json.dumps(source, indent=1) + "\n")
    out(f"{folder}: {counts}\n")
    return 0


def _show(name: str, new: pd.Series, old: pd.Series, *, over: float, digits: int) -> None:
    n, far = differences(new, old, over=over)
    if not n:
        out(f"\n{name}: no shared day\n")
        return
    out(f"\n{name}: {n} shared days, {len(far)} differ by more than {over}\n")
    if len(far):
        per_year = far.groupby([d.year for d in far.index]).size().to_dict()
        out(f"per year {per_year}\n{far.head(15).round(digits).to_string()}\n")


def compare(data_dir: Path) -> None:
    """The new inputs against what 2020-2023 already uses, and against the option file's."""
    new, old = data_dir / VALIDATION_INPUTS, data_dir
    spy = UnderlyingStore(new).read("SPY")
    stored = UnderlyingStore(old).read("SPY")
    before = read_index_closes(old, "SPY")
    if before is not None:
        stored = pd.concat([before[pd.Index(before.index) < min(stored.index)], stored])
    _show("SPY close, new against stored (Alpaca)", spy, stored, over=0.01, digits=3)
    paid = [
        pd.Series(dict(json.loads((d / DIVIDENDS_FILE).read_text())["SPY"]["rows"]), dtype=float)
        for d in (new, old)
    ]
    _show("SPY dividends, new against stored (Alpaca)", *paid_days(paid), over=0.0006, digits=5)
    rates = []
    for d in (new, old):
        df = pd.read_parquet(d / TREASURY_FILE)
        rates.append(pd.Series(df["rate"].to_numpy(), index=list(df["date"])))
    _show("T-bill rate, new against stored (both FRED)", *rates, over=0.0, digits=6)
    other = data_dir / "vendor_files" / "lambdaclass" / "SPY_underlying_before_2024.parquet"
    if other.is_file():
        df = pd.read_parquet(other).set_index("date")
        _show("SPY close, new against the option file's", spy, df["close"], over=0.01, digits=3)
        theirs = df["dividend_amount"][df["dividend_amount"] > 0]
        name = "SPY dividends, new against the option file's"
        _show(name, paid_days(paid)[0], theirs, over=0.0006, digits=5)


def paid_days(paid: list[pd.Series]) -> list[pd.Series]:
    return [s.set_axis([dt.date.fromisoformat(d) for d in s.index]) for s in paid]


def check(data_dir: Path, quotes_from: str | None) -> int:
    compare(data_dir)
    data = IndexData(data_dir, years="validation", quotes_from=quotes_from or "none")
    last = DEV_START - DAY
    table = year_table(data, load_event_days(), START, last)
    out(f"\nInputs per year\n{table.to_string()}\n")
    spec = read_index_spec(RULES).model_copy(update={"underlyings": ("SPY",)})
    decisions = decide_entries(data, spec, weekly_entries(VALIDATION_START, last))
    weeks = rule_weeks(decisions, all_rules=ALL_RULES)
    weeks.loc["all"] = weeks.sum()
    out(f"\nEntry weeks per year in which each rule fires (option history: {quotes_from})\n")
    out(f"{weeks.to_string()}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Inputs for the 2010-2019 test (E33.4)")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("fetch", "check"):
        sub.add_parser(name).add_argument("--data-dir", type=Path, default=Path("data"))
    sub.choices["fetch"].add_argument("--replace", action="store_true")
    sub.choices["check"].add_argument("--quotes-from", help="e.g. lambdaclass (E33.3)")
    args = ap.parse_args(argv)
    if args.command == "fetch":
        return fetch(args.data_dir, replace=args.replace, now=now_et())
    return check(args.data_dir, args.quotes_from)


if __name__ == "__main__":
    raise SystemExit(main())
