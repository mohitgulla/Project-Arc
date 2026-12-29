"""Options-trading data sources (E4.5, D30 §5). Free, no API key (D3).

Each source is a parser (pure, unit-tested on recorded payloads) plus a thin
fetcher. Handlers in :mod:`arc.routines.handlers` write the typed payloads as
context entries (kinds in :mod:`arc.context.kinds`); nothing here calls an LLM.

* :func:`fetch_vol_closes` — Cboe daily closes for VIX9D / VIX / VIX3M / VVIX
  (``cdn.cboe.com`` history CSVs), with FRED as the backup for VIX and VIX3M (E32.4).
* :func:`vol_term_payload` — one day's term structure from them. ``structure`` is
  ``contango`` when VIX3M/VIX >= 1 + ``band``, ``backwardation`` when <= 1 - ``band``,
  else flat.
* :func:`fetch_macro_calendar` — FOMC decision days (federalreserve.gov calendar
  page), CPI release dates (the BLS CPI page, then the BLS ICS), PPI / Employment
  Situation / JOLTS / ECI (the BLS release-schedule ICS), plus BEA GDP estimates and
  Personal Income and Outlays (PCE) from the BEA release-schedule ICS. FOMC and CPI
  are backed by a committed file (:mod:`arc.ingest.macro_dates`, E32.3).
* :func:`fetch_ex_dividends` — next cash dividend ex-date per ticker (Alpaca
  corporate actions): early-assignment risk on short calls.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import re
import time
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

import requests
import structlog

from arc.context.kinds import (
    ExDividendPayload,
    MacroCalendarPayload,
    MacroEvent,
    VolTermPayload,
)
from arc.ingest.macro_dates import DATES_FILE, load_macro_dates, reconcile
from arc.utils.calendar import ET

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path


log = structlog.get_logger()

__all__ = [
    "BROWSER_UA",
    "BLS_UA",
    "VolCloses",
    "fetch_ex_dividends",
    "fetch_macro_calendar",
    "fetch_vol_closes",
    "parse_bea_ics",
    "parse_bls_cpi_page",
    "parse_bls_ics",
    "parse_cboe_history",
    "parse_fomc_calendar",
    "parse_fred_csv",
    "vol_term_payload",
]

# Cboe and the Fed reset generic clients. BLS 403s any agent without a contact
# email (like SEC EDGAR), so callers pass ``settings.edgar_user_agent``; this is
# the fallback with the same shape.
BROWSER_UA = "Mozilla/5.0 (compatible; ProjectArc/0.1)"
BLS_UA = "ProjectArc/0.1 (arc@example.com)"

CBOE_HISTORY_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{index}_History.csv"
CBOE_DAILY_URL = "https://cdn.cboe.com/data/us/options/market_statistics/daily/{day}_daily_options"
FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
BLS_CPI_URL = "https://www.bls.gov/schedule/news_release/cpi.htm"
BLS_ICS_URL = "https://www.bls.gov/schedule/news_release/bls.ics"
BEA_ICS_URL = "https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics"

VOL_INDICES = ("VIX9D", "VIX", "VIX3M", "VVIX")

# E32.4: the backup, usually one session behind Cboe.
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
FRED_SERIES = {"VIX": "VIXCLS", "VIX3M": "VXVCLS"}
FRED_LOOKBACK = _dt.timedelta(days=30)


def http_get(
    url: str,
    user_agent: str,
    *,
    timeout: float = 20.0,
    retries: int = 0,
    backoff_s: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    max_bytes: int | None = None,
) -> bytes:
    """GET *url* with *user_agent*; raises on HTTP errors.

    ``retries`` (default 0) re-tries connection errors, timeouts and 5xx responses
    with a linear backoff (``backoff_s`` × attempt). A 4xx is never retried.
    ``max_bytes`` (E13.6): a body larger than this raises ``ValueError`` (size guard).
    """
    attempt = 0
    while True:
        try:
            resp = requests.get(url, headers={"User-Agent": user_agent}, timeout=timeout)
            resp.raise_for_status()
            if max_bytes is not None and len(resp.content) > max_bytes:
                msg = f"{url}: body {len(resp.content)} bytes > max_bytes {max_bytes}"
                raise ValueError(msg)
            return resp.content
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status < 500 or attempt >= retries:
                raise
        except (requests.ConnectionError, requests.Timeout):
            if attempt >= retries:
                raise
        attempt += 1
        sleep(backoff_s * attempt)


# ---------------------------------------------------------------------------
# VIX term structure
# ---------------------------------------------------------------------------


def parse_cboe_history(text: str) -> dict[_dt.date, float]:
    """Cboe ``*_History.csv`` -> ``{date: close}`` (``CLOSE``, or the index column)."""
    reader = csv.DictReader(io.StringIO(text))
    fields = [f.strip().upper() for f in reader.fieldnames or []]
    value_col = "CLOSE" if "CLOSE" in fields else (fields[-1] if fields else "")
    out: dict[_dt.date, float] = {}
    for row in reader:
        norm = {k.strip().upper(): (v or "").strip() for k, v in row.items() if k}
        try:
            day = _dt.datetime.strptime(norm["DATE"], "%m/%d/%Y").date()  # noqa: DTZ007 - a date
            val = float(norm[value_col])
        except (KeyError, ValueError):
            continue
        if val > 0:
            out[day] = val
    return out


def parse_fred_csv(text: str) -> dict[_dt.date, float]:
    """FRED ``fredgraph.csv`` (``observation_date,<series>``) -> ``{date: close}``.

    Holidays come as an empty value (older exports: ``.``) and are dropped.
    """
    out: dict[_dt.date, float] = {}
    for row in csv.reader(io.StringIO(text)):
        try:
            day, val = _dt.date.fromisoformat(row[0].strip()), float(row[1])
        except (IndexError, ValueError):
            continue
        if val > 0:
            out[day] = val
    return out


@dataclass(frozen=True)
class VolCloses:
    """Daily closes by index and date, per source."""

    cboe: dict[str, dict[_dt.date, float]]
    fred: dict[str, dict[_dt.date, float]]

    def at(self, index: str, day: _dt.date) -> tuple[float, str] | None:
        """``(close, source)`` of *index* on *day*: Cboe first, then FRED."""
        for name, closes in (("cboe", self.cboe), ("fred", self.fred)):
            val = closes.get(index, {}).get(day)
            if val is not None:
                return val, name
        return None

    def last_vix_day(self, until: _dt.date | None = None) -> _dt.date | None:
        """The newest day (at most *until*) with a VIX close in either source."""
        days = {*self.cboe.get("VIX", {}), *self.fred.get("VIX", {})}
        return max((d for d in days if until is None or d <= until), default=None)


def fetch_vol_closes(
    want: _dt.date | None = None,
    *,
    get: Callable[[str, str], bytes] | None = None,
    contact_ua: str = BLS_UA,
) -> VolCloses:
    """E32.4: every index from Cboe; VIX and VIX3M also from FRED when Cboe has no close
    for *want* (``None``: when Cboe has none at all). A source that fails is empty.

    *contact_ua*: FRED lets a browser User-Agent hang until the timeout.
    """
    fetch = get or partial(http_get, retries=2)

    def read(
        source: str, index: str, url: str, ua: str, parse: Callable[[str], dict[_dt.date, float]]
    ) -> dict[_dt.date, float]:
        try:
            return parse(fetch(url, ua).decode("utf-8", "replace"))
        except requests.RequestException as exc:
            log.warning("vol_term.fetch_error", source=source, index=index, error=str(exc)[:200])
            return {}

    cboe = {
        i: read("cboe", i, CBOE_HISTORY_URL.format(index=i), BROWSER_UA, parse_cboe_history)
        for i in VOL_INDICES
    }
    fred: dict[str, dict[_dt.date, float]] = {}
    for index, series in FRED_SERIES.items():
        if want in cboe[index] if want else cboe[index]:
            continue
        url = FRED_URL.format(series=series)
        if want:
            url += f"&cosd={want - FRED_LOOKBACK}"
        fred[index] = read("fred", index, url, contact_ua, parse_fred_csv)
    return VolCloses(cboe, fred)


def vol_term_payload(
    closes: VolCloses,
    *,
    until: _dt.date | None = None,
    band: float = 0.02,
    fetched_at: _dt.datetime | None = None,
) -> VolTermPayload | None:
    """Term structure on the newest day (at most *until*) with a VIX close, else ``None``.

    Every value is that day's: an index with no close that day is ``None``, never another
    day's close.
    """
    day = closes.last_vix_day(until)
    got = {i: closes.at(i, day) for i in VOL_INDICES} if day else {}
    if day is None or got["VIX"] is None:
        return None
    vals = {i: v[0] for i, v in got.items() if v is not None}
    sources = {i.lower(): v[1] for i, v in got.items() if v is not None}
    vix, vix3m, vix9d = vals["VIX"], vals.get("VIX3M"), vals.get("VIX9D")
    r3 = round(vix3m / vix, 4) if vix3m else None
    r9 = round(vix9d / vix, 4) if vix9d else None
    if r3 is None:
        structure = "flat"
    elif r3 >= 1 + band:
        structure = "contango"
    elif r3 <= 1 - band:
        structure = "backwardation"
    else:
        structure = "flat"
    return VolTermPayload(
        as_of=day.isoformat(),
        vix9d=vix9d,
        vix=vix,
        vix3m=vix3m,
        vvix=vals.get("VVIX"),
        ratio_3m_1m=r3,
        ratio_9d_1m=r9,
        structure=structure,  # type: ignore[arg-type]
        source="+".join(sorted(set(sources.values()))),
        sources=sources,
        fetched_at=fetched_at.isoformat() if fetched_at else None,
    )


def fetch_index_closes(
    index: str = "VIX", *, get: Callable[[str, str], bytes] | None = None
) -> dict[_dt.date, float]:
    """D120 (E25.9): one Cboe index's daily closes (``*_History.csv``, free per D3)."""
    if get is None:
        body = http_get(CBOE_HISTORY_URL.format(index=index), BROWSER_UA, retries=2)
    else:
        body = get(CBOE_HISTORY_URL.format(index=index), BROWSER_UA)
    return parse_cboe_history(body.decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# Macro calendar (FOMC + BLS + BEA)
# ---------------------------------------------------------------------------

_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"],
        start=1,
    )
}
_YEAR_HEAD = re.compile(r"(\d{4}) FOMC Meetings")
_MEETING = re.compile(
    r"fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>.*?"
    r"fomc-meeting__date[^>]*>([^<]+)</div>",
    re.DOTALL,
)
_NO_DECISION = re.compile(r"Monetary\s+Policy\s+Strategy\s+Meeting", re.IGNORECASE)


def parse_fomc_calendar(html_text: str) -> list[MacroEvent]:
    """Scheduled FOMC **decision** days (the last day of each meeting, 14:00 ET).

    Notation votes, unscheduled meetings and strategy meetings (no rate decision, e.g.
    October 2027) are skipped; ``*`` (SEP meeting) kept.
    Raises ``ValueError`` when the page lists no meeting at all (its layout changed).
    """
    events: list[MacroEvent] = []
    heads = list(_YEAR_HEAD.finditer(html_text))
    for i, head in enumerate(heads):
        year = int(head.group(1))
        end = heads[i + 1].start() if i + 1 < len(heads) else len(html_text)
        rows = list(_MEETING.finditer(html_text, head.end(), end))
        for n, m in enumerate(rows):
            row_end = rows[n + 1].start() if n + 1 < len(rows) else end
            if _NO_DECISION.search(html_text, m.end(), row_end):
                continue
            month_raw = m.group(1).strip().lower()
            dates = m.group(2).strip()
            if "notation" in dates.lower() or "unscheduled" in dates.lower():
                continue
            months = [p.strip()[:3] for p in re.split(r"[/\-]", month_raw)]
            months = [p for p in months if p in _MONTHS]
            days = [int(x) for x in re.findall(r"\d+", dates)]
            if not months or not days:
                continue
            last_day = days[-1]
            month = _MONTHS[months[-1]]
            if len(months) == 1 and len(days) == 2 and days[1] < days[0]:
                month = month % 12 + 1  # "Apr/May 30-1" style without a second month
            yr = year + (1 if month < _MONTHS[months[0]] else 0)
            try:
                day = _dt.date(yr, month, last_day)
            except ValueError:
                continue
            sep = "*" in dates
            events.append(
                MacroEvent(
                    date=day.isoformat(),
                    time="14:00",
                    kind="fomc",
                    name="FOMC rate decision" + (" + projections" if sep else ""),
                    source="federalreserve.gov",
                )
            )
    if not events:
        msg = "Fed calendar page: no meeting found"
        raise ValueError(msg)
    return sorted(events, key=lambda e: e.date)


_CPI_HEAD = re.compile(
    r"Reference Month\s*</th>\s*<th[^>]*>\s*Release Date\s*</th>"
    r"\s*<th[^>]*>\s*Release Time\s*</th>(.*?)</table>",
    re.DOTALL | re.IGNORECASE,
)
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_CELL = re.compile(r"<td[^>]*>\s*(.*?)\s*</td>", re.DOTALL | re.IGNORECASE)
_BLS_DATE = re.compile(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),\s+(\d{4})")
_BLS_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*([AP])\.?M\.?", re.IGNORECASE)


def parse_bls_cpi_page(html_text: str) -> list[MacroEvent]:
    """The BLS "Schedule of Releases for the Consumer Price Index" table -> CPI dates.

    Raises ``ValueError`` when the table is gone or a row is unreadable: the row skipped
    could be the next release, so the caller falls back to the other sources.
    """
    table = _CPI_HEAD.search(html_text)
    rows = [_CELL.findall(r) for r in _ROW.findall(table.group(1))] if table else []
    events: list[MacroEvent] = []
    for cells in filter(None, rows):
        day = _BLS_DATE.fullmatch(cells[1]) if len(cells) == 3 else None
        month = _MONTHS.get(day.group(1).lower()) if day else None
        if day is None or month is None:
            msg = f"BLS CPI page: unreadable row {cells!r}"
            raise ValueError(msg)
        at = _BLS_TIME.fullmatch(cells[2])
        time = None
        if at:
            hour = int(at.group(1)) % 12 + (12 if at.group(3).upper() == "P" else 0)
            time = f"{hour:02d}:{at.group(2)}"
        events.append(
            MacroEvent(
                date=_dt.date(int(day.group(3)), month, int(day.group(2))).isoformat(),
                time=time,
                kind="cpi",
                name=f"Consumer Price Index ({cells[0]})"[:120],
                source="bls.gov/cpi.htm",
            )
        )
    if not events:
        msg = "BLS CPI page: release table not found"
        raise ValueError(msg)
    return sorted(events, key=lambda e: e.date)


_BLS_KINDS: tuple[tuple[str, str], ...] = (
    ("consumer price index", "cpi"),
    ("producer price index", "ppi"),
    ("employment situation", "nfp"),
    ("job openings and labor turnover survey", "jolts"),
    ("employment cost index", "eci"),
)


def _unfold_ics(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        if raw.startswith((" ", "\t")) and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def parse_bls_ics(text: str) -> list[MacroEvent]:
    """BLS release schedule (ICS) -> market-moving releases (CPI, PPI, NFP, JOLTS, ECI)."""
    events: list[MacroEvent] = []
    cur: dict[str, str] = {}
    for line in _unfold_ics(text):
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT":
            summary = cur.get("SUMMARY", "").strip()
            low = summary.lower()
            if low.startswith("state ") or low.startswith("metropolitan"):
                continue
            kind = next((k for needle, k in _BLS_KINDS if low.startswith(needle)), None)
            start = cur.get("DTSTART", "")
            m = re.match(r"(\d{8})(?:T(\d{2})(\d{2}))?", start)
            if kind is None or m is None:
                continue
            day = _dt.datetime.strptime(m.group(1), "%Y%m%d").date()  # noqa: DTZ007 - a date
            time = f"{m.group(2)}:{m.group(3)}" if m.group(2) else None
            events.append(
                MacroEvent(
                    date=day.isoformat(),
                    time=time,
                    kind=kind,  # type: ignore[arg-type]
                    name=summary[:120],
                    source="bls.gov/bls.ics",
                )
            )
        elif ":" in line:
            key, _, value = line.partition(":")
            cur[key.split(";", 1)[0].upper()] = value
    return sorted(events, key=lambda e: (e.date, e.kind))


def _ics_unescape(value: str) -> str:
    """RFC 5545 TEXT unescape (``\\,`` ``\\;`` ``\\n`` ``\\\\``)."""
    return re.sub(
        r"\\([\\,;nN])", lambda m: " " if m.group(1) in "nN" else m.group(1), value
    ).strip()


def _ics_vevents(text: str) -> list[dict[str, tuple[str, str]]]:
    """VEVENTs as ``{NAME: (params, value)}`` after unfolding (params keep ``TZID`` etc.)."""
    out: list[dict[str, tuple[str, str]]] = []
    cur: dict[str, tuple[str, str]] | None = None
    for line in _unfold_ics(text):
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT":
            if cur is not None:
                out.append(cur)
            cur = None
        elif cur is not None and ":" in line:
            key, _, value = line.partition(":")
            name, _, params = key.partition(";")
            cur[name.upper()] = (params, value)
    return out


def _ics_start_et(params: str, value: str) -> tuple[_dt.date, str | None] | None:
    """DTSTART -> (ET date, ``HH:MM`` ET or ``None`` for an all-day event).

    ``...Z`` is UTC and converted to ET; a floating/``TZID`` time is taken as ET
    (the BEA calendar declares ``America/New_York``).
    """
    m = re.fullmatch(r"(\d{8})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?", value.strip())
    if m is None:
        return None
    day = _dt.datetime.strptime(m.group(1), "%Y%m%d").date()  # noqa: DTZ007 - a date
    if m.group(2) is None:
        return day, None
    naive = _dt.datetime.combine(day, _dt.time(int(m.group(2)), int(m.group(3))))
    if m.group(5):
        at = naive.replace(tzinfo=_dt.UTC).astimezone(ET)
    else:
        tz = re.search(r"TZID=([^;:]+)", params)
        if tz and tz.group(1) not in ("America/New_York", "US/Eastern"):
            return None  # never guess another zone's offset
        at = naive.replace(tzinfo=ET)
    return at.date(), at.strftime("%H:%M")


# Whitelisted BEA headline releases. ``GDP (`` / ``Gross Domestic Product,`` are the
# national accounts (short and pre-2026 long title); "GDP by County", "Gross Domestic
# Product by State / for Puerto Rico" and "Real Personal Consumption Expenditures by
# State" fail these prefixes on purpose.
_BEA_GDP = re.compile(r"^(?:GDP \(|Gross Domestic Product, )")
_BEA_PCE = re.compile(r"^Personal Income and Outlays, (.+)$")
_BEA_QUARTER = re.compile(r"(\d)(?:st|nd|rd|th) Quarter(?: and Year)? (\d{4})", re.IGNORECASE)
_BEA_ESTIMATE = re.compile(r"\((\w+) Estimate\)", re.IGNORECASE)


def _bea_kind_name(summary: str) -> tuple[str, str] | None:
    if _BEA_GDP.match(summary):
        q = _BEA_QUARTER.search(summary)
        est = _BEA_ESTIMATE.search(summary)
        name = f"GDP Q{q.group(1)} {q.group(2)}" if q else "GDP"
        if est:
            name += f" ({est.group(1).lower()})"
        return "gdp", name
    pce = _BEA_PCE.match(summary)
    if pce:
        return "pce", f"PCE / Personal Income {pce.group(1).strip()}"[:120]
    return None


def parse_bea_ics(text: str) -> list[MacroEvent]:
    """BEA release schedule (ICS) -> GDP estimates and Personal Income and Outlays (PCE).

    Only the whitelisted headline releases are kept; every other BEA release
    (trade, international transactions, regional GDP/PCE, satellite accounts) is
    dropped, never typed ``other``. Times are converted from UTC to ET.
    """
    events: list[MacroEvent] = []
    for ev in _ics_vevents(text):
        summary = _ics_unescape(ev.get("SUMMARY", ("", ""))[1])
        typed = _bea_kind_name(summary)
        start = _ics_start_et(*ev.get("DTSTART", ("", "")))
        if typed is None or start is None:
            continue
        day, time = start
        events.append(
            MacroEvent(
                date=day.isoformat(),
                time=time,
                kind=typed[0],  # type: ignore[arg-type]
                name=typed[1],
                source="bea.gov",
            )
        )
    return sorted(events, key=lambda e: (e.date, e.kind))


def macro_calendar(
    events: Iterable[MacroEvent], today: _dt.date, horizon_days: int
) -> MacroCalendarPayload:
    """Events in ``[today, today + horizon_days]``, deduped on (date, kind, name)."""
    until = today + _dt.timedelta(days=horizon_days)
    seen: set[tuple[str, str, str]] = set()
    kept: list[MacroEvent] = []
    for e in sorted(events, key=lambda e: (e.date, e.kind)):
        d = _dt.date.fromisoformat(e.date)
        key = (e.date, e.kind, e.name)
        if today <= d <= until and key not in seen:
            seen.add(key)
            kept.append(e)
    return MacroCalendarPayload(as_of=today.isoformat(), horizon_days=horizon_days, events=kept)


def fetch_macro_calendar(
    today: _dt.date,
    horizon_days: int,
    *,
    get: Callable[[str, str], bytes] | None = None,
    contact_ua: str = BLS_UA,
    status: dict[str, str] | None = None,
    fetched_at: _dt.datetime | None = None,
    conflict_days: int = 45,
    dates_file: Path = DATES_FILE,
) -> tuple[MacroCalendarPayload, dict[str, int]]:
    """Merged FOMC + BLS + BEA calendar and per-source event counts (0 = fetch failed).

    One source failing (HTTP error or an unparseable payload) never drops the
    others; it is logged ``macro_calendar.source_failed`` and counted 0.
    *status*, when given, is filled per source with ``ok`` or ``failed:<ErrorClass>``
    (for the run manifest: an empty-but-healthy feed is not a failure).
    *contact_ua*: a User-Agent with a contact email; BLS answers 403 without one
    (sent to BEA too, same courtesy).

    E32.3: CPI is read from the BLS page, then the ICS, then *dates_file*; FOMC from the
    Fed page, then *dates_file*. Every source is read each time, so a disagreement inside
    *conflict_days* shows (:func:`arc.ingest.macro_dates.reconcile`).
    """
    fetch = get or http_get

    def page(
        url: str, ua: str, parse: Callable[[str], list[MacroEvent]]
    ) -> Callable[[], list[MacroEvent]]:
        return lambda: parse(fetch(url, ua).decode("utf-8", "replace"))

    def committed() -> list[MacroEvent]:
        dates = load_macro_dates(dates_file)
        return [*dates.events("fomc"), *dates.events("cpi")]

    got: dict[str, list[MacroEvent]] = {}
    status = {} if status is None else status
    for name, read in (
        ("fomc", page(FOMC_URL, BROWSER_UA, parse_fomc_calendar)),
        ("cpi", page(BLS_CPI_URL, contact_ua, parse_bls_cpi_page)),
        ("bls", page(BLS_ICS_URL, contact_ua, parse_bls_ics)),
        ("bea", page(BEA_ICS_URL, contact_ua, parse_bea_ics)),
        ("file", committed),
    ):
        try:
            got[name] = read()
            status[name] = "ok"
        except (requests.RequestException, ValueError) as exc:  # ValidationError is a ValueError
            log.warning(
                "macro_calendar.source_failed",
                source=name,
                error_class=type(exc).__name__,
                error=str(exc)[:300],
            )
            status[name] = f"failed:{type(exc).__name__}"
            got[name] = []

    def of(name: str, kind: str) -> list[MacroEvent]:
        return [e for e in got[name] if e.kind == kind]

    events = [
        *reconcile([got["fomc"], of("file", "fomc")], today, conflict_days),
        *reconcile([got["cpi"], of("bls", "cpi"), of("file", "cpi")], today, conflict_days),
        *(e for e in got["bls"] if e.kind != "cpi"),
        *got["bea"],
    ]
    if fetched_at is not None:
        stamp = fetched_at.isoformat()
        events = [e.model_copy(update={"fetched_at": stamp}) for e in events]
    counts = {name: len(found) for name, found in got.items()}
    return macro_calendar(events, today, horizon_days), counts


# ---------------------------------------------------------------------------
# Ex-dividend dates (Alpaca corporate actions)
# ---------------------------------------------------------------------------


def next_ex_dividends(
    actions: Iterable[Mapping[str, Any]], today: _dt.date, horizon_days: int
) -> dict[str, ExDividendPayload]:
    """Earliest upcoming cash-dividend ex-date per symbol within the horizon (pure)."""
    until = today + _dt.timedelta(days=horizon_days)
    best: dict[str, ExDividendPayload] = {}
    for a in actions:
        sym = str(a.get("symbol") or "").upper()
        raw = a.get("ex_date")
        if not sym or raw is None:
            continue
        ex = raw if isinstance(raw, _dt.date) else _dt.date.fromisoformat(str(raw)[:10])
        if not (today <= ex <= until):
            continue
        if sym in best and _dt.date.fromisoformat(best[sym].ex_date) <= ex:
            continue

        def iso(v: Any) -> str | None:
            return v.isoformat() if isinstance(v, _dt.date) else (str(v)[:10] if v else None)

        rate = a.get("rate")
        best[sym] = ExDividendPayload(
            ticker=sym,
            ex_date=ex.isoformat(),
            amount=float(rate) if rate is not None else None,
            record_date=iso(a.get("record_date")),
            payable_date=iso(a.get("payable_date")),
        )
    return best


#: Alpaca selects dividends by payment date, not ex-date. SPY pays about six weeks after
#: its ex-date, so the query runs this far past the horizon (E32.2).
EX_DIVIDEND_PAY_LAG = _dt.timedelta(days=75)


def fetch_ex_dividends(
    tickers: Sequence[str], today: _dt.date, horizon_days: int, client: Any | None = None
) -> dict[str, ExDividendPayload]:
    from alpaca.data.enums import CorporateActionsType
    from alpaca.data.requests import CorporateActionsRequest

    if client is None:  # pragma: no cover - live Alpaca call (integration)
        from alpaca.data.historical.corporate_actions import CorporateActionsClient

        from arc.data.alpaca import _get_keys

        key, secret = _get_keys()
        client = CorporateActionsClient(api_key=key, secret_key=secret)
    req = CorporateActionsRequest(
        symbols=list(tickers),
        types=[CorporateActionsType.CASH_DIVIDEND],
        start=today,
        end=today + _dt.timedelta(days=horizon_days) + EX_DIVIDEND_PAY_LAG,
    )
    resp = client.get_corporate_actions(req)
    data = getattr(resp, "data", {}) or {}
    rows: list[dict[str, Any]] = []
    for items in data.values():
        for item in items:
            rows.append(item.model_dump() if hasattr(item, "model_dump") else dict(item))
    return next_ex_dividends(rows, today, horizon_days)


def today_et(now: _dt.datetime) -> _dt.date:
    return now.astimezone(ET).date()
