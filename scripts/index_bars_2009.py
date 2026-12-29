"""E33.8: SPY's daily high, low and volume from 2009, for the chart indicators.

    .venv/bin/python scripts/index_bars_2009.py [--data-dir data]

Adds ``underlying_ohlc/SPY.parquet`` to the folder of ``scripts/index_inputs_2009.py``: raw daily
bars from the same Yahoo address the closes came from. Nothing is written when a session is
missing, a bar contradicts itself or a close differs from the stored one, and an existing file is
kept. ``index_inputs_2009.py fetch --replace`` removes this file with the folder: run this again.

Then it compares the bars with the option file's, and the volume with Alpaca's volume of all
exchanges (SIP) where we have it. No option and no trade is read.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import datetime as dt  # noqa: E402

from arc.research.closes import UnderlyingStore  # noqa: E402
from arc.research.data import HOLDOUT_START, VALIDATION_INPUTS  # noqa: E402
from arc.research.indicators import BARS_FILE  # noqa: E402
from arc.research.input_check import differences  # noqa: E402
from arc.utils.calendar import ET, sessions_between  # noqa: E402
from scripts import index_inputs_2009 as inputs  # noqa: E402

PRICES = ["open", "high", "low", "close"]
out = sys.stdout.write


def parse_bars(body: bytes) -> pd.DataFrame:
    """``date``, the four prices and ``volume`` of every day before 2024."""
    inputs.parse_yahoo(body)  # refuses an answer with a split
    got = json.loads(body)["chart"]["result"][0]
    quote = got["indicators"]["quote"][0]
    df = pd.DataFrame({k: quote[k] for k in [*PRICES, "volume"]}, dtype=float)
    df[PRICES] = df[PRICES].round(4)  # prices come as 32-bit floats
    df.insert(0, "date", [dt.datetime.fromtimestamp(t, ET).date() for t in got["timestamp"]])
    df = df[[d < HOLDOUT_START for d in df["date"]]].dropna()
    return df.sort_values("date").reset_index(drop=True)


def problems(bars: pd.DataFrame, closes: pd.Series) -> str:
    """Why *bars* may not be stored next to *closes*; empty when they may."""
    if list(bars["date"]) != sessions_between(inputs.START, inputs.END):
        return "the bars do not hold every session once"
    top, bottom = bars[["open", "close"]].max(axis=1), bars[["open", "close"]].min(axis=1)
    bad = (bars["high"] < top - 0.005) | (bars["low"] > bottom + 0.005) | (bars["volume"] <= 0)
    if bad.any():
        return f"{int(bad.sum())} bars contradict themselves, first on {bars['date'][bad].iloc[0]}"
    off = (bars.set_index("date")["close"] - closes).abs()
    if len(off) != len(bars) or not (off < 0.005).all():
        return "the closes differ from the stored ones"
    return ""


def _volume(name: str, mine: pd.Series, theirs: pd.Series) -> None:
    ratio = (mine / theirs).dropna()
    by_year = ratio.groupby([d.year for d in ratio.index]).agg(["size", "median", "min", "max"])
    out(f"\nSPY volume as a share of {name}\n{by_year.round(3).to_string()}\n")


def compare(data_dir: Path, bars: pd.DataFrame) -> None:
    other = data_dir / "vendor_files" / "lambdaclass" / "SPY_underlying_before_2024.parquet"
    if other.is_file():
        df = pd.read_parquet(other).set_index("date")
        for c in ("high", "low"):
            n, far = differences(bars[c], df[c], over=0.02)
            per_year = far.groupby([d.year for d in far.index]).size().to_dict()
            out(f"\nSPY {c} against the option file's: {n} shared days, ")
            out(f"{len(far)} differ by more than $0.02 {per_year}\n")
        _volume("the option file's", bars["volume"], df["volume"])
    sip = data_dir / "underlying_daily" / "SPY.parquet"
    if sip.is_file():
        theirs = pd.read_parquet(sip).set_index("date")["volume"]
        _volume("Alpaca's SIP volume", bars["volume"], theirs)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SPY daily bars from 2009 (E33.8)")
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    args = ap.parse_args(argv)
    folder = args.data_dir / VALIDATION_INPUTS
    path = folder / BARS_FILE
    if path.exists():
        out(f"{path} exists: kept\n")
    else:
        stamps = {
            k: int(dt.datetime.combine(d, dt.time(), ET).timestamp())
            for k, d in (("start", inputs.START), ("end", HOLDOUT_START))
        }
        bars = parse_bars(inputs._get(inputs.YAHOO.format(**stamps)))
        why = problems(bars, UnderlyingStore(folder).read("SPY"))
        if why:
            sys.stderr.write(f"nothing written: {why}\n")
            return 1
        path.parent.mkdir(exist_ok=True)
        bars.to_parquet(path, index=False)
        out(f"{path}: {len(bars)} bars\n")
    compare(args.data_dir, pd.read_parquet(path).set_index("date"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
