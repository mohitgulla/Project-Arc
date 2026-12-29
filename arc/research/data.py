"""Read-only study inputs, and the locks on 2010-2019 and 2024+ data (D146, D200).

**Data years.** ``dev`` is 2020-2023, ``validation`` 2010-2019 and ``holdout`` 2024+. Data from
2024-01-01 on is not opened without ``years="holdout"``: not as an entry, a mark or a
settlement. Option quotes before 2020 need ``years="validation"``; closes do not, because the
rules of a 2020 entry read them.

**Two input sets, one layout** (E33.4). SPY closes, dividends and T-bill rates come from the data
dir itself for ``dev`` and ``holdout``, and from ``<data-dir>/inputs_2009_2023/`` for
``validation``, so adding 2010-2019 changed no input of a published study. VIX and VIX3M are one
file each for all years. Option quotes of 2010-2019 have no default source: the caller names one,
and may widen its bid-ask spreads around the same mid (``spread_times``, D217).

**Corrected closes** (E33.9, D219). Many stored ETF closes of 2018-2022 are a late trade and not
the official close. ``closes_from="official"`` reads ``<data-dir>/closes_official/`` instead. The
default stays ``stored``, so every study published before still reads what it read then.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from arc.data.history.store import ParquetHistoryStore
from arc.research.closes import UnderlyingStore, index_path, read_index_closes
from arc.research.quotes import quote_marks
from arc.utils.hashing import document_hash

__all__ = [
    "DEV_START",
    "HOLDOUT_START",
    "OFFICIAL_CLOSES",
    "VALIDATION_INPUTS",
    "VALIDATION_START",
    "ClosesFrom",
    "DataYears",
    "IndexData",
    "RateCurve",
    "StudyRefusedError",
    "check_entry_window",
]

DataYears = Literal["dev", "validation", "holdout"]
ClosesFrom = Literal["stored", "official"]

#: D146, D200: fixed in code, not spec fields, so no spec can move them.
VALIDATION_START = dt.date(2010, 1, 1)
DEV_START = dt.date(2020, 1, 1)
HOLDOUT_START = dt.date(2024, 1, 1)
PROVIDER = "thetadata"
#: Closes, dividends and rates for 2010-2019 entries: scripts/index_inputs_2009.py.
VALIDATION_INPUTS = Path("inputs_2009_2023")
#: SPY, QQQ and IWM closes of 2018-06 to 2023: scripts/index_closes_official.py.
OFFICIAL_CLOSES = Path("closes_official")
#: ``date``, ``rate`` as a decimal.
TREASURY_FILE = Path("rates") / "treasury_3m.parquet"
DIVIDENDS_FILE = Path("rates") / "dividends.json"
#: A T-bill quote older than this many days before the entry means the series has a hole.
MAX_RATE_AGE_DAYS = 10
#: Sessions of quotes kept in memory: more than the longest hold (45 + 7 calendar days).
QUOTE_CACHE_DAYS = 64


class StudyRefusedError(RuntimeError):
    """The protocol refuses this run (locked data, second holdout, too many variants)."""


class RateCurve:
    """Risk-free rate per session: the cached 3-month T-bill when present, else flat.

    ``rate_source: treasury`` reads ``<data-dir>/rates/treasury_3m.parquet`` (ThetaData's
    free daily treasury series, when a pull caches it) and uses the latest value dated
    on or before the session (never a later one). Sessions before the first cached
    value, or ``rate_source: flat``, use the flat rate.
    """

    def __init__(self, flat: float, series: pd.Series | None = None) -> None:
        self.flat = float(flat)
        self.series = None if series is None or series.empty else series.sort_index()

    @classmethod
    def load(
        cls, data_dir: Path | str, *, flat: float, source: Literal["flat", "treasury"]
    ) -> RateCurve:
        path = Path(data_dir) / TREASURY_FILE
        if source == "flat" or not path.is_file():
            return cls(flat)
        df = pd.read_parquet(path)
        s = pd.Series(df["rate"].to_numpy(dtype=float), index=list(df["date"]))
        return cls(flat, s)

    @property
    def source(self) -> str:
        return "flat" if self.series is None else "treasury"

    def rate(self, day: dt.date) -> float:
        if self.series is None:
            return self.flat
        past = self.series[pd.Index(self.series.index) <= day]
        return self.flat if past.empty else float(past.iloc[-1])


def check_entry_window(start: dt.date, end: dt.date, *, years: DataYears) -> None:
    """Refuse entries outside the data years they are declared for."""
    if years != "holdout" and end >= HOLDOUT_START:
        msg = f"entries up to {end} need the holdout flag: {HOLDOUT_START} on is locked (D146)"
        raise StudyRefusedError(msg)
    if years == "holdout" and start < HOLDOUT_START:
        msg = f"a holdout window starts on or after {HOLDOUT_START}, got {start}"
        raise StudyRefusedError(msg)
    if years == "dev" and start < DEV_START:
        msg = f"entries from {start} need the validation flag: dev starts {DEV_START} (D200)"
        raise StudyRefusedError(msg)
    if years == "validation" and not VALIDATION_START <= start <= end < DEV_START:
        msg = f"a validation window lies in 2010-2019, got {start} to {end}"
        raise StudyRefusedError(msg)


class IndexData:
    """Read-only inputs under one data dir; it never serves years locked for *years*.

    *quotes_from* is the option history to read (a provider under ``options_eod/``), and with it
    the source of implied volatility. *inputs_dir* replaces the default folder of closes,
    dividends and rates; it must lie inside *data_dir*. *closes_from* replaces the closes alone.
    *spread_times* multiplies every bid-ask spread, at entry and exit alike; mid prices stay.
    """

    def __init__(
        self,
        data_dir: Path | str,
        *,
        years: DataYears = "dev",
        quotes_from: str | None = None,
        inputs_dir: Path | None = None,
        closes_from: ClosesFrom = "stored",
        spread_times: float = 1.0,
    ) -> None:
        if closes_from == "official" and years != "dev":
            msg = f"the official closes are for 2020-2023 entries, not for {years}: leave them out"
            raise StudyRefusedError(msg)
        self.data_dir = Path(data_dir)
        self.spread_times = spread_times
        self.quotes_from = quotes_from or (None if years == "validation" else PROVIDER)
        default = self.data_dir / VALIDATION_INPUTS if years == "validation" else self.data_dir
        self.inputs_dir = inputs_dir or default
        self.years = years
        self.holdout = years == "holdout"
        self.store = ParquetHistoryStore(self.data_dir)
        official = self.data_dir / OFFICIAL_CLOSES
        self._underlying = UnderlyingStore(
            official if closes_from == "official" else self.inputs_dir
        )
        self._closes: dict[str, pd.Series] = {}
        self._hashes: dict[str, str] = {}
        self.quotes = lru_cache(maxsize=QUOTE_CACHE_DAYS)(self._quotes)
        self.rates = RateCurve.load(self.inputs_dir, flat=0.0, source="treasury")
        div = self.inputs_dir / DIVIDENDS_FILE
        if self.rates.series is None or not div.is_file():
            msg = (
                f"{self.inputs_dir}/rates needs treasury_3m.parquet and dividends.json: "
                "run scripts/fetch_index_inputs.py, or scripts/index_inputs_2009.py for 2010-2019"
            )
            raise FileNotFoundError(msg)
        self._dividends: dict[str, Any] = json.loads(div.read_text())
        self._note(div)
        self._note(self.inputs_dir / TREASURY_FILE)

    def _note(self, path: Path) -> None:
        key = str(path.relative_to(self.data_dir))
        if key not in self._hashes:
            self._hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()

    @property
    def inputs_sha256(self) -> str:
        """One hash over every file read so far (path + content)."""
        return document_hash(self._hashes)

    def _guard(self, day: dt.date) -> None:
        if day >= HOLDOUT_START and not self.holdout:
            msg = f"{day}: data from {HOLDOUT_START} on is locked without the holdout flag (D146)"
            raise StudyRefusedError(msg)

    def quotes_provider(self) -> str:
        """The option history in use, or a refusal: 2010-2019 has no default one."""
        if self.quotes_from is None:
            msg = f"name the option history for 2010-2019: {PROVIDER} starts on {DEV_START}"
            raise StudyRefusedError(msg)
        return self.quotes_from

    def raw_day(self, ticker: str, day: dt.date) -> pd.DataFrame:
        self._guard(day)
        provider = self.quotes_provider()
        if day < DEV_START and self.years != "validation":
            msg = f"{day}: option quotes before {DEV_START} are locked (D200)"
            raise StudyRefusedError(msg)
        path = self.store.path_for(provider, ticker, day)
        if path.is_file():
            self._note(path)
        return self.store.read(provider, ticker, day, day)

    def _quotes(self, ticker: str, day: dt.date) -> dict[str, tuple[float, float]]:
        """Symbol -> ``(mid, spread)`` of every two-sided closing quote; cached as ``quotes``."""
        marks = quote_marks(self.raw_day(ticker, day), self.closes(ticker), dte_max=10_000)
        if day not in marks:
            return {}
        m = marks[day]
        spread = m["spread"].astype(float) * self.spread_times
        pairs = zip(m["mid"].astype(float), spread, strict=True)
        return dict(zip(m["symbol"], pairs, strict=True))

    def closes(self, ticker: str) -> pd.Series:
        if ticker not in self._closes:
            s = self._underlying.read(ticker).dropna()
            if s.empty:
                msg = f"no underlying closes for {ticker} in {self._underlying.root}"
                raise FileNotFoundError(msg)
            self._note(self._underlying.path_for(ticker))
            if not self.holdout:
                s = s[pd.Index(s.index) < HOLDOUT_START]
            self._closes[ticker] = s
        return self._closes[ticker]

    def index_closes(self, index: str) -> pd.Series:
        """Closes from ``market_index/`` (inputs of the entry rules), 2024+ removed as above."""
        key = f"index:{index}"
        if key not in self._closes:
            s = read_index_closes(self.data_dir, index)
            if s is None:
                msg = (
                    f"no {index} closes in {self.data_dir}/market_index: run "
                    "scripts/fetch_vix_history.py and scripts/fetch_index_rule_inputs.py"
                )
                raise FileNotFoundError(msg)
            self._note(index_path(self.data_dir, index))
            if not self.holdout:
                s = s[pd.Index(s.index) < HOLDOUT_START]
            self._closes[key] = s
        return self._closes[key]

    def close(self, ticker: str, day: dt.date) -> float | None:
        self._guard(day)
        v = self.closes(ticker).get(day)
        return None if v is None else float(v)

    def rate(self, day: dt.date) -> float:
        s = self.rates.series
        assert s is not None  # noqa: S101 - checked in __init__
        past = [d for d in s.index if day - dt.timedelta(days=MAX_RATE_AGE_DAYS) <= d <= day]
        if not past:
            msg = f"no T-bill rate within {MAX_RATE_AGE_DAYS} days before {day}"
            raise ValueError(msg)
        return self.rates.rate(day)

    def ex_dates(self, ticker: str) -> list[dt.date]:
        """Every dividend date on file that *years* may see."""
        days = [dt.date.fromisoformat(ex) for ex, _ in self._dividends[ticker]["rows"]]
        return [d for d in days if self.holdout or d < HOLDOUT_START]

    def dividends(self, ticker: str, after: dt.date, through: dt.date) -> float:
        """Cash dividends per share with an ex-date in ``(after, through]``."""
        self._guard(through)
        d = self._dividends.get(ticker)
        if d is None or not (d["from"] <= after.isoformat() and through.isoformat() <= d["to"]):
            msg = f"dividends.json does not cover {ticker} {after} -> {through}"
            raise ValueError(msg)
        return sum(a for ex, a in d["rows"] if after.isoformat() < ex <= through.isoformat())
