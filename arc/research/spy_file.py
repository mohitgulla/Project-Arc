"""The free 2008-2025 end-of-day SPY option file: download, cut at 2024, load (card E33.3).

Source: release ``data-v1`` of ``lambdaclass/options_portfolio_backtester``. Its own origin is
undocumented, so rows stay under ``<data-dir>/`` and never go into git; see
``docs/RESEARCH/spy-history-2008-2019.md`` for the licence position.

**Holdout.** :func:`fetch` holds the download in memory, checks its published hash, and passes
it through :func:`rows_before_holdout`. Only that function sees the uncut file, so no row dated
2024-01-01 or later is ever written or returned. ``adjusted_close`` is dropped too: it is
adjusted backwards for dividends paid in 2024 and 2025.

:func:`load` turns the cut file into the one-file-per-session layout the studies read
(``options_eod/provider=lambdaclass/``). Fields whose meaning the source does not state (last
trade, open interest) are left empty there and stay in the cut file.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from arc.data.history.store import SCHEMA, ParquetHistoryStore
from arc.research.data import HOLDOUT_START
from arc.utils.calendar import sessions_between

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "FILE_PROVIDER",
    "RATES",
    "fetch",
    "last_sessions",
    "load",
    "read_closes",
    "rows_before_holdout",
    "to_quote_rows",
]

FILE_PROVIDER = "lambdaclass"
FOLDER = Path("vendor_files") / FILE_PROVIDER
#: 3-month T-bill rates for the same years (``date``, ``rate``), used to mark the quotes.
RATES = FOLDER / "treasury_3m.parquet"
RELEASE = "https://github.com/lambdaclass/options_portfolio_backtester/releases/download/data-v1/"
#: Published SHA-256 of the two files (``CANONICAL_HASHES`` in the source repository).
SHA256 = {
    "SPY_options.parquet": "a7152991b45b81f090f970e945bf88def8093b8ecb9b250e9891cb6d88041f0a",
    "SPY_underlying.parquet": "847e60a441eb10969d87cd4a6da604257b782d9076168f68d5730b84096c79db",
}
DROPPED_COLUMNS = ("adjusted_close",)


def _download(url: str) -> bytes:  # pragma: no cover - network
    with urllib.request.urlopen(url, timeout=120) as resp:  # noqa: S310 - fixed https URL
        body: bytes = resp.read()
        return body


def _first_day(group: pq.RowGroupMetaData) -> dt.date | None:
    """The earliest ``date`` of a row group from the file's footer, when it states one."""
    for i in range(group.num_columns):
        col = group.column(i)
        if col.path_in_schema == "date":
            stats = col.statistics
            if stats is None or not stats.has_min_max:
                return None
            return pd.Timestamp(stats.min).date()
    msg = "the file has no 'date' column"
    raise ValueError(msg)


def rows_before_holdout(raw: bytes) -> tuple[pa.Table, int]:
    """Rows dated before 2024-01-01, and how many others were dropped.

    A row group that starts in 2024 or later is not even decoded. A row without a date is
    dropped, because nobody can say which side it is on.
    """
    pf = pq.ParquetFile(pa.BufferReader(raw))
    kept: list[pa.Table] = []
    dropped = 0
    for i in range(pf.metadata.num_row_groups):
        group = pf.metadata.row_group(i)
        first = _first_day(group)
        if first is not None and first >= HOLDOUT_START:
            dropped += group.num_rows
            continue
        t = pf.read_row_group(i)
        day = t.column("date")
        if pa.types.is_string(day.type) or pa.types.is_large_string(day.type):
            day = pc.strptime(pc.utf8_slice_codeunits(day, 0, 10), "%Y-%m-%d", "s")
        t = t.set_column(t.schema.get_field_index("date"), "date", day.cast(pa.date32()))
        t = t.filter(pc.less(t.column("date"), pa.scalar(HOLDOUT_START)))  # null -> dropped
        dropped += group.num_rows - t.num_rows
        kept.append(t)
    if not kept:
        msg = "no row before the holdout"
        raise ValueError(msg)
    table = pa.concat_tables(kept)
    return table.drop_columns([c for c in DROPPED_COLUMNS if c in table.column_names]), dropped


def cut_path(data_dir: Path, name: str) -> Path:
    return data_dir / FOLDER / name.replace(".parquet", "_before_2024.parquet")


def fetch(
    data_dir: Path,
    *,
    now: dt.datetime,
    download: Callable[[str], bytes] = _download,
    sha256: dict[str, str] | None = None,
) -> dict[str, dict[str, object]]:
    """Download both files, drop 2024 and later in memory, write the rest under *data_dir*."""
    out: dict[str, dict[str, object]] = {}
    for name, want in (sha256 or SHA256).items():
        raw = download(RELEASE + name)
        got = hashlib.sha256(raw).hexdigest()
        if got != want:
            msg = f"{name}: the download's hash is {got}, the published one is {want}"
            raise ValueError(msg)
        table, dropped = rows_before_holdout(raw)
        del raw
        path = cut_path(data_dir, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        pq.write_table(table, tmp, compression="zstd")
        tmp.replace(path)
        days = pc.min_max(table.column("date")).as_py()
        out[name] = {
            "url": RELEASE + name,
            "sha256_of_download": want,
            "fetched_at": now.isoformat(),
            "rows_kept": table.num_rows,
            "rows_dropped": dropped,
            "first": str(days["min"]),
            "last": str(days["max"]),
        }
    (data_dir / FOLDER / "source.json").write_text(json.dumps(out, indent=1) + "\n")
    return out


def last_sessions(expirations: pd.Series) -> pd.Series:
    """Each expiry as the last session it traded on.

    Until 2015 monthly options formally expired on a Saturday, and their last session was the
    Friday. The studies count sessions before expiry, so with the Saturday date "close the
    session before expiry" would mean closing on the last day itself.
    """
    days = pd.to_datetime(expirations).dt.date
    last = {d: sessions_between(d - dt.timedelta(days=7), d)[-1] for d in sorted(set(days))}
    return days.map(last)


def _occ_symbols(expiration: pd.Series, strike: pd.Series, right: pd.Series) -> pd.Series:
    """Vectorised :func:`arc.data.history.base.occ_symbol` for SPY."""
    milli = (strike * 1000).round().astype("int64").astype(str).str.zfill(8)
    cp = pd.Series(np.where(right == "call", "C", "P"), index=right.index)
    return "SPY" + pd.to_datetime(expiration).dt.strftime("%y%m%d") + cp + milli


def to_quote_rows(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """Source rows as :data:`arc.data.history.store.SCHEMA` rows, and a count of the bad ones.

    Dropped: a strike or expiry that is missing or impossible, and a second row for the same
    contract and day. ``other_symbol`` counts rows whose own contract id does not match their
    expiry, type and strike. ``moved_expiry`` counts rows whose expiry was not a session
    (:func:`last_sessions`). Every row gets the id of its final expiry, type and strike.
    """
    bad = df["strike"].isna() | (df["strike"] <= 0) | df["expiration"].isna()
    expired = ~bad & (pd.to_datetime(df["expiration"]) < pd.to_datetime(df["date"]))
    keep = df[~bad & ~expired].copy()
    right = keep["type"].astype(str).str.lower()
    own_id = _occ_symbols(keep["expiration"], keep["strike"], right)
    last = last_sessions(keep["expiration"])
    out = pd.DataFrame(
        {
            "provider": FILE_PROVIDER,
            "underlying": "SPY",
            "date": keep["date"],
            "symbol": _occ_symbols(last, keep["strike"], right),
            "expiration": last,
            "strike": keep["strike"].astype(float),
            "right": right,
            "volume": keep["volume"].astype(float),
            "bid": keep["bid"].astype(float),
            "ask": keep["ask"].astype(float),
            "bid_size": keep["bid_size"].astype(float),
            "ask_size": keep["ask_size"].astype(float),
        }
    )
    twice = out.duplicated(["date", "symbol"], keep="first")
    counts = {
        "rows": len(df),
        "bad_strike_or_expiry": int(bad.sum()),
        "expired_before_quote": int(expired.sum()),
        "duplicates": int(twice.sum()),
        "other_symbol": int((own_id != keep["contract_id"].astype(str)).sum()),
        "moved_expiry": int((pd.to_datetime(keep["expiration"]).dt.date != last).sum()),
    }
    out = out[~twice].reset_index(drop=True)
    for name in set(SCHEMA.names) - set(out.columns):
        out[name] = None
    return out[SCHEMA.names], counts


def load(data_dir: Path) -> dict[str, int]:
    """Write the cut option file as one file per session; returns the summed counts."""
    store = ParquetHistoryStore(data_dir)
    source = cut_path(data_dir, "SPY_options.parquet")
    days = sorted(set(pq.read_table(source, columns=["date"]).column("date").to_pylist()))
    if days[-1] >= HOLDOUT_START:
        msg = f"the cut file holds {days[-1]}: rows from {HOLDOUT_START} on are locked"
        raise ValueError(msg)
    total: dict[str, int] = {"sessions": len(days)}
    for year in sorted({d.year for d in days}):
        span = [("date", ">=", dt.date(year, 1, 1)), ("date", "<=", dt.date(year, 12, 31))]
        rows, counts = to_quote_rows(pq.read_table(source, filters=span).to_pandas())
        for k, v in counts.items():
            total[k] = total.get(k, 0) + v
        for day, g in rows.groupby("date", sort=True):
            path = store.path_for(FILE_PROVIDER, "SPY", day)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".parquet.tmp")
            pq.write_table(pa.Table.from_pandas(g, schema=SCHEMA, preserve_index=False), tmp)
            tmp.replace(path)
    return total


def read_closes(data_dir: Path) -> pd.DataFrame:
    """The source's raw SPY closes before 2024: ``close``, ``dividend_amount`` and
    ``split_coefficient`` by date."""
    df = pq.read_table(cut_path(data_dir, "SPY_underlying.parquet")).to_pandas()
    return df.set_index("date")[["close", "dividend_amount", "split_coefficient"]].sort_index()
