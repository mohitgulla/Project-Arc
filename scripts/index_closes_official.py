"""E33.9 (D219): official closes of SPY, QQQ and IWM next to the stored ones, and why they differ.

    .venv/bin/python scripts/index_closes_official.py fetch [--data-dir data]
    .venv/bin/python scripts/index_closes_official.py check [--data-dir data]
    .venv/bin/python scripts/index_closes_official.py tape SPY 2020-03-12 2020-03-18

``fetch`` writes ``<data-dir>/closes_official/``, which a study reads with ``closes: official``:

* ``underlying_daily/<ETF>.parquet``: **raw** closes, 2018-06 to 2023 (Yahoo ``close``).
* ``auctions/<ETF>.parquet``: every closing auction print of those days, per exchange (Alpaca).
* ``source.json``: addresses, time and row counts.

It never replaces that folder, and it does not touch the stored files. Nothing is written when a
session has no close or a split shows up.

``check`` compares stored, new and the auction of the exchange each ETF is listed on. That auction
sets the official close.

``tape`` reads the trades after the bell and finds the last one that may set the "last price" of
the consolidated tape. It prints how often that is the stored close.

Market data only, read with the ``ALPACA_TEST_*`` keys. No option price and no trade result.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arc.research.closes import UnderlyingStore, read_index_closes  # noqa: E402
from arc.research.data import HOLDOUT_START, OFFICIAL_CLOSES  # noqa: E402
from arc.research.input_check import differences  # noqa: E402
from arc.utils.calendar import ET, now_et, session_close, sessions_between  # noqa: E402
from scripts.index_inputs_2009 import YAHOO, _get, parse_yahoo  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

START, END = dt.date(2018, 6, 1), HOLDOUT_START - dt.timedelta(days=1)
#: The exchange each ETF is listed on, as the tape writes it (Arca; Nasdaq is T or Q).
LISTED_ON = {"SPY": "P", "QQQ": "TQ", "IWM": "P"}
#: Conditions that keep a trade from setting the tape's last price: out of hours, late, odd lot,
#: average or derived price and the like. "M", an exchange's official close, does not set it. "9",
#: the listing exchange's corrected close, does; SPY has it since 2021-04.
NOT_LAST = frozenset("BCHIMNPQRTUVWZ47")
ALPACA = "https://data.alpaca.markets/v2/stocks/"
PAUSE_S = 0.35  # 200 requests a minute
CENT = 0.0101
out = sys.stdout.write


def problems(closes: pd.Series) -> str:
    """Why *closes* may not be stored; empty when they may."""
    sessions = sessions_between(START, END)
    missing = sorted(set(sessions) - set(closes.index))
    extra = sorted(set(closes.index) - set(sessions))
    return f"{len(missing)} sessions missing, {len(extra)} extra" if missing or extra else ""


def closing_prints(auctions: list[dict[str, Any]]) -> pd.DataFrame:
    """One row per closing print, in time order."""
    rows = [
        (dt.date.fromisoformat(a["d"]), x["t"], x["x"], x["c"], float(x["p"]))
        for a in auctions
        for x in a["c"] or []
    ]
    got = pd.DataFrame(rows, columns=["date", "at", "exchange", "condition", "price"])
    return got.sort_values(["date", "at"], kind="stable").reset_index(drop=True)


def official_closes(prints: pd.DataFrame, ticker: str) -> pd.Series:
    """The listing exchange's official close (``M``), or its auction (``6``) where none is sent."""
    own = prints[[x in LISTED_ON[ticker] for x in prints["exchange"]]]
    by = {c: own[own["condition"] == c].groupby("date")["price"].last() for c in "M6"}
    return by["M"].combine_first(by["6"])


def last_price(trades: Iterable[dict[str, Any]]) -> float | None:
    """Price of the last trade that may set the consolidated last price."""
    last = None
    for t in trades:
        if not {c for c in t["c"] if c.strip()} & NOT_LAST:
            last = float(t["p"])
    return last


def stored_closes(data_dir: Path, ticker: str) -> pd.Series:
    """What the studies read so far; SPY before 2019-09 is in ``market_index/``."""
    s = UnderlyingStore(data_dir).read(ticker).dropna()
    before = read_index_closes(data_dir, ticker)
    if before is not None:
        s = pd.concat([before[pd.Index(before.index) < min(s.index)], s])
    return s[pd.Index(s.index) < HOLDOUT_START]


def _pages(path: str, query: dict[str, Any]) -> Iterator[dict[str, Any]]:  # pragma: no cover
    from dotenv import dotenv_values

    env = dotenv_values(Path.home() / ".hermes" / ".env")
    headers = {
        "APCA-API-KEY-ID": env["ALPACA_TEST_API_KEY"],
        "APCA-API-SECRET-KEY": env["ALPACA_TEST_SECRET_KEY"],
    }
    token: str | None = ""
    while token is not None:
        q = {**query, "limit": 10_000, "feed": "sip", **({"page_token": token} if token else {})}
        url = f"{ALPACA}{path}?{urllib.parse.urlencode(q)}"
        for wait in (5, 15, 45, None):
            time.sleep(PAUSE_S)
            try:
                req = urllib.request.Request(url, headers=headers)  # noqa: S310 - fixed https URL
                with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
                    got: dict[str, Any] = json.loads(resp.read())
                break
            except (urllib.error.URLError, TimeoutError):
                if wait is None:
                    raise
                time.sleep(wait)
        yield got
        token = got.get("next_page_token")


def fetch(data_dir: Path) -> int:  # pragma: no cover - network
    folder = data_dir / OFFICIAL_CLOSES
    if folder.exists():
        sys.stderr.write(f"{folder} exists and is never replaced\n")
        return 1
    start, end = (int(dt.datetime.combine(d, dt.time(), ET).timestamp()) for d in (START, END))
    closes, prints, urls = {}, {}, {}
    for t in LISTED_ON:
        urls[t] = YAHOO.format(start=start, end=end + 86_400).replace("/SPY?", f"/{t}?")
        closes[t], _ = parse_yahoo(_get(urls[t]))
        if why := problems(closes[t]):
            sys.stderr.write(f"nothing written: {t}: {why}\n")
            return 1
        query = {"symbols": t, "start": START.isoformat(), "end": END.isoformat()}
        prints[t] = closing_prints(
            [a for page in _pages("auctions", query) for a in page["auctions"].get(t, [])]
        )
    (folder / "auctions").mkdir(parents=True)
    for t in LISTED_ON:
        UnderlyingStore(folder).write(t, closes[t])
        prints[t].to_parquet(folder / "auctions" / f"{t}.parquet", index=False)
    source = {
        "fetched_at": now_et().isoformat(),
        "closes": urls,
        "auctions": f"{ALPACA}auctions",
        "rows": {t: len(closes[t]) for t in LISTED_ON},
    }
    (folder / "source.json").write_text(json.dumps(source, indent=1) + "\n")
    out(f"{folder}: {source['rows']}\n")
    return 0


def check(data_dir: Path) -> int:
    folder = data_dir / OFFICIAL_CLOSES
    for t in LISTED_ON:
        new, stored = UnderlyingStore(folder).read(t), stored_closes(data_dir, t)
        prints = pd.read_parquet(folder / "auctions" / f"{t}.parquet")
        official = official_closes(prints, t)
        n, off = differences(new, official, over=CENT)
        out(f"\n{t}: new closes against the official close: {n} days, {len(off)} differ\n")
        if len(off):
            out(f"{off.to_string()}\n")
        n, far = differences(new, stored, over=CENT)
        # The last auction print of the day from any exchange, not only the listing one.
        late = prints[prints["condition"] == "6"].groupby("date")["price"].last()
        other = (late.reindex(far.index) - stored.reindex(far.index)).abs() < CENT / 2
        out(f"{t}: new against stored: {n} days, {len(far)} differ by more than a cent; ")
        out(f"on {int(other.sum())} of them stored is another exchange's later auction\n")
        year = [d.year for d in far.index]
        worst = far["gap"].abs().groupby(year).agg(["size", "median", "max"])
        out(f"{worst.round(3).to_string()}\n{far.head(8).round(3).to_string()}\n")
    return 0


def tape(data_dir: Path, ticker: str, start: dt.date, end: dt.date) -> int:  # pragma: no cover
    stored = stored_closes(data_dir, ticker)
    new = UnderlyingStore(data_dir / OFFICIAL_CLOSES).read(ticker)
    count = {True: [0, 0], False: [0, 0]}
    for day in sessions_between(start, min(end, END)):
        bell = session_close(day) - dt.timedelta(seconds=1)
        night = dt.datetime.combine(day, dt.time(20, 0, 10), ET)
        query = {"start": bell.isoformat(), "end": night.isoformat()}
        got = last_price(
            t for page in _pages(f"{ticker}/trades", query) for t in page.get("trades") or []
        )
        tally = count[abs(new[day] - stored[day]) > CENT]
        tally[0] += 1
        tally[1] += got is not None and abs(got - stored[day]) < CENT / 2
        out(f"{day} new {new[day]:.2f} stored {stored[day]:.2f} last on the tape {got}\n")
    for wrong, (n, hit) in count.items():
        out(f"stored close {'wrong' if wrong else 'right'}: {n} days, tape's last on {hit}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Official ETF closes, 2018-06 to 2023 (E33.9)")
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("fetch", "check", "tape"):
        sub.add_parser(name).add_argument("--data-dir", type=Path, default=Path("data"))
    sub.choices["tape"].add_argument("ticker", choices=LISTED_ON)
    for name in ("start", "end"):
        sub.choices["tape"].add_argument(name, type=dt.date.fromisoformat)
    args = ap.parse_args(argv)
    if args.command == "fetch":
        return fetch(args.data_dir)
    if args.command == "check":
        return check(args.data_dir)
    return tape(args.data_dir, args.ticker, args.start, args.end)


if __name__ == "__main__":
    raise SystemExit(main())
