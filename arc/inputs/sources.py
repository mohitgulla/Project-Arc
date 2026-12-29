"""Where the daily inputs come from (E34.9): each function reads one source into rows.

| Input | Main source | Backup |
|---|---|---|
| SPY, QQQ, IWM closes | Alpaca, full-market bars | Robinhood |
| SPY high, low, volume (tracked indicators only) | Alpaca, full-market bars | none |
| VIX and VIX3M closes | Cboe | FRED, usually a day late |
| 30-day IV | ``iv_daily``: the 15:50 Alpaca chain | the same row's Robinhood value |
| Next Fed and CPI day | the official pages | the dates kept in the repo |
| SPY dividends, last and next | Alpaca | none |
| 3-month T-bill | FRED | none |

Robinhood's closes and IV are stored every day, so a disagreement shows. FRED is asked only
for a close that Cboe lacks.
"""

from __future__ import annotations

import datetime as dt
import json
import statistics
from functools import partial
from typing import TYPE_CHECKING, Protocol

import structlog

from arc.data.fetch import http_get
from arc.engine_store.models import DailyInput
from arc.ingest.options_data import (
    BLS_UA,
    FRED_URL,
    fetch_ex_dividends,
    fetch_macro_calendar,
    fetch_vol_closes,
    parse_fred_csv,
)
from arc.inputs.build import TREND_SYMBOL
from arc.inputs.daily import BARS, LOOKBACK, NEXT_EVENT
from arc.iv.store import FORWARD
from arc.rules.inputs import last_completed_session
from arc.utils.calendar import ET, session_close
from arc.utils.timestamps import from_db

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Mapping

    from arc.context.kinds import ExDividendPayload
    from arc.data.base import HistoryBar

    Get = Callable[[str, str], bytes]

__all__ = ["SYMBOLS", "daily_reads", "investment_yield"]

log = structlog.get_logger(__name__)

SYMBOLS = ("SPY", "QQQ", "IWM")
#: A daily bar asked for sooner after the close may still be growing.
SETTLE = dt.timedelta(minutes=30)
#: How far back the sources with a long file, and the backup closes, are read each time.
RECENT = dt.timedelta(days=14)
CALENDAR_DAYS = 75  # Fed decisions are up to eight weeks apart
DIVIDENDS = dt.timedelta(days=100)  # SPY pays every quarter
#: One exchange's volume is a few percent of the market's; the quietest full day is not.
MIN_VOLUME_SHARE = 0.1


class BarReads(Protocol):
    def history_bars(
        self,
        symbol: str,
        start: dt.date,
        end: dt.date,
        timeframe: str = "1Day",
        *,
        feed: str | None = None,
    ) -> list[HistoryBar]: ...


def investment_yield(discount_pct: float, days: int = 91) -> float:
    """FRED's DTB3 is a bank-discount rate; this is the simple 365-day yield, a decimal."""
    d = discount_pct / 100.0
    return 365.0 * d / (360.0 - days * d)


def bar_rows(
    market: BarReads, source: str, now: dt.datetime, *, back: dt.timedelta, feed: str | None
) -> list[DailyInput]:
    """Closes of the three ETFs; for SPY from the full-market feed also high, low, volume."""
    settled = last_completed_session(now - SETTLE)
    out: list[DailyInput] = []
    for symbol in SYMBOLS:
        full = symbol == TREND_SYMBOL and feed == "sip"
        bars = [
            (day, b)
            for b in market.history_bars(symbol, settled - back, settled, "1Day", feed=feed)
            if (day := b.timestamp.astimezone(ET).date()) <= settled
        ]
        if not bars:
            msg = f"{source} has no {symbol} bars up to {settled}"
            raise LookupError(msg)
        if full:
            usual = statistics.median(b.volume for _, b in bars)
            thin = [day for day, b in bars if b.volume < MIN_VOLUME_SHARE * usual]
            if thin:
                msg = f"{symbol} volume on {thin[-1]} is not the full market's"
                raise ValueError(msg)
        out += [
            DailyInput(
                name=name,
                symbol=symbol,
                value=float(getattr(b, name)),
                source=source,
                data_at=session_close(day),
                fetched_at=now,
            )
            for day, b in bars
            for name in (BARS if full else ("close",))
        ]
    return out


def vol_rows(now: dt.datetime, *, get: Get | None, contact_ua: str) -> list[DailyInput]:
    done = last_completed_session(now)
    closes = fetch_vol_closes(done, get=get, contact_ua=contact_ua)
    out = [
        DailyInput(
            name="close",
            symbol=index,
            value=value,
            source=source,
            data_at=session_close(day),
            fetched_at=now,
        )
        for source, by_index in (("cboe", closes.cboe), ("fred", closes.fred))
        for index in ("VIX", "VIX3M")
        for day, value in sorted(by_index.get(index, {}).items())
        if done - RECENT <= day <= done
    ]
    if not out:
        msg = f"no VIX close since {done - RECENT} at Cboe or FRED"
        raise LookupError(msg)
    return out


def iv_rows(audit: sqlite3.Connection, now: dt.datetime) -> list[DailyInput]:
    """The recorded 30-day IVs, and Robinhood's for the same contracts where it was read."""
    out = []
    for symbol, day, iv30, detail, created in audit.execute(
        f"""SELECT ticker, day, iv30, detail, created_at FROM iv_daily
            WHERE ticker IN ({", ".join("?" * len(SYMBOLS))}) AND source = ? AND day >= ?
            ORDER BY day""",  # noqa: S608 - only question marks are added
        (*SYMBOLS, FORWARD, (now - LOOKBACK).date().isoformat()),
    ):
        close = session_close(dt.date.fromisoformat(day))
        values = {"alpaca": iv30, "robinhood": json.loads(detail).get("ref_iv30")}
        out += [
            DailyInput(
                name="iv30",
                symbol=symbol,
                value=float(value),
                source=source,
                data_at=min(from_db(created), close),
                fetched_at=now,
            )
            for source, value in values.items()
            if value
        ]
    return out


def calendar_rows(now: dt.datetime, *, get: Get | None, contact_ua: str) -> list[DailyInput]:
    """The next Fed and CPI day. When sources disagree the earliest counts (E32.3), and the
    source says so."""
    today = now.astimezone(ET).date()
    calendar, _ = fetch_macro_calendar(today, CALENDAR_DAYS, get=get, contact_ua=contact_ua)
    out = []
    for kind, name in NEXT_EVENT.items():
        event = next((e for e in calendar.events if e.kind == kind), None)
        if event is None:
            log.warning("inputs.no_event", kind=kind, days=CALENDAR_DAYS)
            continue
        said = ", ".join(f"{s.source} {s.date or 'none'}" for s in event.dispute)
        out.append(
            DailyInput(
                name=name,
                value_date=dt.date.fromisoformat(event.date),
                source=f"earliest of: {said}" if said else event.source,
                data_at=now,
                fetched_at=now,
            )
        )
    if not out:
        msg = f"no Fed or CPI day in the next {CALENDAR_DAYS} days"
        raise LookupError(msg)
    return out


def dividend_rows(
    now: dt.datetime, *, fetch: Callable[..., Mapping[str, ExDividendPayload]]
) -> list[DailyInput]:
    """SPY's dividends of the last quarter, each dated by its ex-date, and the next one once
    it is announced (``next_ex_dividend`` and ``next_dividend_usd``)."""
    today = now.astimezone(ET).date()
    row = partial(DailyInput, symbol=TREND_SYMBOL, source="alpaca", fetched_at=now)
    out: list[DailyInput] = []
    day, last = today - DIVIDENDS, today + DIVIDENDS
    # The reader returns the first ex-date from *day* on.
    while day <= last and (d := fetch([TREND_SYMBOL], day, (last - day).days).get(TREND_SYMBOL)):
        ex = dt.date.fromisoformat(d.ex_date)
        if ex > today:
            out.append(row(name="next_ex_dividend", value_date=ex, data_at=now))
            if d.amount is not None:
                out.append(row(name="next_dividend_usd", value=d.amount, data_at=now))
            break
        if d.amount is not None:
            at = dt.datetime.combine(ex, dt.time(0), tzinfo=ET)
            out.append(row(name="dividend_usd", value=d.amount, data_at=at))
        day = ex + dt.timedelta(days=1)
    if not out:
        msg = f"no SPY dividend from {today - DIVIDENDS} on"
        raise LookupError(msg)
    return out


def tbill_rows(now: dt.datetime, *, get: Get | None, contact_ua: str) -> list[DailyInput]:
    since = now.astimezone(ET).date() - RECENT
    url = FRED_URL.format(series="DTB3") + f"&cosd={since}"
    rates = parse_fred_csv((get or partial(http_get, retries=2))(url, contact_ua).decode())
    if not rates:
        msg = f"FRED has no 3-month T-bill rate since {since}"
        raise LookupError(msg)
    return [
        DailyInput(
            name="tbill_3m",
            value=investment_yield(pct),
            source="fred",
            # The bond market trades on days the stock exchange is closed.
            data_at=dt.datetime.combine(day, dt.time(16), tzinfo=ET),
            fetched_at=now,
        )
        for day, pct in sorted(rates.items())
    ]


def daily_reads(
    now: dt.datetime,
    *,
    alpaca: BarReads,
    robinhood: BarReads,
    audit: sqlite3.Connection,
    contact_ua: str = BLS_UA,
    get: Get | None = None,
    dividends: Callable[..., Mapping[str, ExDividendPayload]] = fetch_ex_dividends,
) -> dict[str, Callable[[], list[DailyInput]]]:
    """Every read of the daily job, by the name its report uses."""
    web = {"get": get, "contact_ua": contact_ua}
    return {
        "bars": lambda: bar_rows(alpaca, "alpaca", now, back=LOOKBACK, feed="sip"),
        "backup closes": lambda: bar_rows(robinhood, "robinhood", now, back=RECENT, feed=None),
        "vix": lambda: vol_rows(now, **web),
        "iv": lambda: iv_rows(audit, now),
        "calendar": lambda: calendar_rows(now, **web),
        "dividend": lambda: dividend_rows(now, fetch=dividends),
        "t-bill": lambda: tbill_rows(now, **web),
    }
