"""E29.11 (D143): Robinhood's earnings dates next to Finnhub's.

One ``earnings_dates`` context entry a day, never ``raw_docs``: ``next_earnings()`` reads
every ``raw_docs`` row of source ``earnings``, so a Robinhood row there would reach the
gate with its switch off. Entries are superseded, not deleted, so what each source said
on a given day can be replayed.
"""

from __future__ import annotations

import datetime as _dt
import json
from collections import Counter
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

from arc.context.kinds import EarningsDateRow, EarningsDatesPayload
from arc.universe.master import normalize_symbol
from arc.utils.calendar import ET, is_session

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable, Mapping, Sequence

    from arc.monitoring.alerts import OpsNotifier

KIND = "earnings_dates"
SUBJECT = "market"
TOOL = "get_earnings_calendar"
SUMMARY_AFTER = 20  # logged sessions before the one summary post (owner, D143)
TURN_ON = "!arc set earnings_robinhood_gate on"
ALERTED_KEY = "earnings_dates:alerted"
SUMMARY_KEY = "earnings_dates:summary_posted"
_MAX_LISTED = 8
_TIMING: Mapping[str, Literal["bmo", "amc"]] = {"am": "bmo", "pm": "amc"}


class DataReader(Protocol):
    """The part of :class:`~arc.broker.robinhood.mcp_client.McpClient` used here."""

    def list_tools(self) -> list[dict[str, Any]]: ...
    def call_data(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


class Report(NamedTuple):
    """One Robinhood calendar row."""

    day: _dt.date
    timing: Literal["bmo", "amc"] | None
    verified: bool


def parse_calendar(answer: Any, today: _dt.date) -> dict[str, Report]:
    """Ticker -> its earliest report on or after *today*.

    An answer of another shape raises ``ValueError``: it must never read as "no reports".
    """
    data = answer.get("data", answer) if isinstance(answer, dict) else None
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        msg = f"{TOOL}: answer has no results list"
        raise ValueError(msg)
    out: dict[str, Report] = {}
    for r in results:
        try:
            ticker = normalize_symbol(str(r["symbol"]))
            report = r["report"]
            day = _dt.date.fromisoformat(report["date"])
        except (KeyError, TypeError, ValueError) as exc:
            msg = f"{TOOL}: unreadable result ({type(exc).__name__})"
            raise ValueError(msg) from None
        if day < today or (ticker in out and out[ticker].day <= day):
            continue
        timing = _TIMING.get(str(report.get("timing")))
        out[ticker] = Report(day, timing, report.get("verified") is True)
    return out


def fetch_calendar(
    client: DataReader, tickers: Sequence[str], start: _dt.date, end: _dt.date
) -> dict[str, Report]:
    """Robinhood's reports for *tickers* in ``[start, end]``, after the data-schema check."""
    from arc.broker.robinhood.data_reads import require_data_schema

    require_data_schema(client.list_tools())
    args = {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "symbols": list(tickers),
    }
    return parse_calendar(client.call_data(TOOL, args), start)


def compare(
    asked: Iterable[str],
    robinhood: Mapping[str, Report],
    finnhub: Mapping[str, _dt.date | None],
    end: _dt.date,
) -> list[EarningsDateRow]:
    """One row per asked ticker with a date from either source on or before *end*."""
    rows: list[EarningsDateRow] = []
    for t in sorted(set(asked)):
        rh = robinhood.get(t)
        if rh is not None and rh.day > end:
            rh = None
        fh = finnhub.get(t)
        if rh is None and (fh is None or fh > end):
            continue
        status: Literal["agree", "differ", "robinhood_only", "finnhub_only"]
        if rh is None:
            status = "finnhub_only"
        elif fh is None:
            status = "robinhood_only"
        else:
            status = "agree" if rh.day == fh else "differ"
        rows.append(
            EarningsDateRow(
                ticker=t,
                status=status,
                robinhood=rh.day if rh else None,
                timing=rh.timing if rh else None,
                verified=rh.verified if rh else None,
                finnhub=fh,
            )
        )
    return rows


# ---------------------------------------------------------------------------
# The daily [Ops] line
# ---------------------------------------------------------------------------


def disagreements(rows: Iterable[EarningsDateRow]) -> dict[str, str]:
    """Ticker -> a signature of its disagreement (changes when either date does)."""
    return {r.ticker: f"{r.robinhood}|{r.finnhub}" for r in rows if r.status != "agree"}


def _day(d: _dt.date | None) -> str:
    return f"{d:%b} {d.day}" if d else "none"


def _describe(r: EarningsDateRow) -> str:
    rh = _day(r.robinhood)
    if r.robinhood:
        rh += {"bmo": " before open", "amc": " after close"}.get(r.timing or "", "")
        rh += "" if r.verified else " (unverified)"
    return f"{r.ticker} Robinhood {rh}, Finnhub {_day(r.finnhub)}"


def alert_text(rows: Iterable[EarningsDateRow], fresh: set[str], *, gate_on: bool) -> str:
    lines = [_describe(r) for r in rows if r.ticker in fresh]
    more = f"; +{len(lines) - _MAX_LISTED} more" if len(lines) > _MAX_LISTED else ""
    uses = "the earlier date" if gate_on else "Finnhub's dates only"
    return (
        f"[Ops] Earnings dates disagree: {'; '.join(lines[:_MAX_LISTED])}{more}. "
        f"The gate uses {uses}."
    )


# ---------------------------------------------------------------------------
# The one summary after SUMMARY_AFTER sessions
# ---------------------------------------------------------------------------


def logged_days(conn: sqlite3.Connection) -> list[EarningsDatesPayload]:
    """The last entry of each logged session, oldest first (weekend manual runs excluded)."""
    days: dict[_dt.date, EarningsDatesPayload] = {}
    for row in conn.execute(
        "SELECT payload FROM context_entries WHERE kind = ? ORDER BY created_at, rowid", (KIND,)
    ):
        p = EarningsDatesPayload.model_validate_json(row["payload"])
        if is_session(p.as_of):
            days[p.as_of] = p
    return [days[d] for d in sorted(days)]


def filed_reports(conn: sqlite3.Connection) -> dict[str, list[_dt.date]]:
    """Ticker -> ET dates of its stored 8-K Item 2.02 filings (results of operations)."""
    out: dict[str, list[_dt.date]] = {}
    for row in conn.execute(
        """SELECT published_at, tickers_hint FROM raw_docs
           WHERE source = 'edgar' AND title LIKE '8-K%' AND title LIKE '%2.02%'"""
    ):
        day = _dt.datetime.fromisoformat(row["published_at"]).astimezone(ET).date()
        for t in json.loads(row["tickers_hint"] or "[]"):
            out.setdefault(str(t).upper(), []).append(day)
    return {t: sorted(v) for t, v in out.items()}


def score(
    days: Iterable[EarningsDatesPayload], filed: Mapping[str, list[_dt.date]]
) -> Counter[str]:
    """Which source had the filing date, over every ticker-day the two disagreed on."""
    out: Counter[str] = Counter()
    for p in days:
        for r in p.rows:
            if r.status == "agree":
                continue
            out["disagree"] += 1
            real = next((d for d in filed.get(r.ticker, ()) if p.as_of <= d <= p.window_end), None)
            if real is None:
                out["unresolved"] += 1
            elif real == r.robinhood:
                out["robinhood"] += 1
            elif real == r.finnhub:
                out["finnhub"] += 1
            else:
                out["neither"] += 1
    return out


def would_block(conn: sqlite3.Connection, days: Sequence[EarningsDatesPayload]) -> list[str]:
    """Net-credit opens that passed the gate in the logged span although Robinhood put a
    report inside the trade (``"TICKER YYYY-MM-DD"``, one per proposal)."""
    from arc.structures import parse_occ

    by_day = {p.as_of: {r.ticker: r for r in p.rows} for p in days}
    out: dict[str, str] = {}
    for row in conn.execute(
        """SELECT p.proposal_hash, p.ticker, p.structure_json, g.decided_at
           FROM gate_decisions g JOIN proposals p ON p.proposal_hash = g.proposal_hash
           WHERE g.passed = 1 AND p.kind = 'open' ORDER BY g.decided_at"""
    ):
        st = json.loads(row["structure_json"])
        day = _dt.datetime.fromisoformat(row["decided_at"]).astimezone(ET).date()
        r = by_day.get(day, {}).get(row["ticker"])
        if r is None or r.robinhood is None or float(st["net_debit_credit"]) >= 0:
            continue
        expiry = min(parse_occ(leg["occ_symbol"]).expiration for leg in st["legs"])
        by_finnhub = r.finnhub is not None and day <= r.finnhub <= expiry  # passed as exempt
        if day <= r.robinhood <= expiry and not by_finnhub:
            out.setdefault(row["proposal_hash"], f"{row['ticker']} {day.isoformat()}")
    return list(out.values())


def summary_text(conn: sqlite3.Connection, days: Sequence[EarningsDatesPayload]) -> str:
    s = score(days, filed_reports(conn))
    pairs = sum(len(p.rows) for p in days)
    blocked = would_block(conn, days)
    names = f" ({', '.join(blocked[:_MAX_LISTED])})" if blocked else ""
    return (
        f"[Ops] Earnings dates, Robinhood vs Finnhub: {len(days)} sessions "
        f"({days[0].as_of} to {days[-1].as_of}), {pairs} ticker-days compared, "
        f"{s['disagree']} disagreed.\n"
        f"Against the company's 8-K filing date: Robinhood right {s['robinhood']}, Finnhub "
        f"right {s['finnhub']}, neither {s['neither']}, no filing seen {s['unresolved']}.\n"
        f"Short-premium opens that passed the gate and Robinhood's date would have blocked: "
        f"{len(blocked)}{names}.\n"
        f"To make the gate block on either date: `{TURN_ON}`"
    )


def post_updates(
    conn: sqlite3.Connection,
    payload: EarningsDatesPayload,
    notifier: OpsNotifier,
    *,
    gate_on: bool,
    now: _dt.datetime,
) -> None:
    """At most one line a day for new or changed disagreements, and the one summary.

    State moves only once Slack took the post, so a failed post is retried on the next run.
    """
    from arc.monitoring.store import AlertRepo
    from arc.routines.runs import RoutineStateRepo

    state, alerts = RoutineStateRepo(conn), AlertRepo(conn)
    current = disagreements(payload.rows)
    before = json.loads(state.get(ALERTED_KEY) or "{}")
    fresh = {t for t, sig in current.items() if before.get(t) != sig}
    key = f"data:earnings_dates:{payload.as_of.isoformat()}"
    if not fresh:
        state.set(ALERTED_KEY, json.dumps(current, sort_keys=True), now=now)
    elif not alerts.seen(key):
        text = alert_text(payload.rows, fresh, gate_on=gate_on)
        if ts := notifier.post(text):
            rec = alerts.open(key, "data:earnings_dates", text, at=now, resolved=True)
            alerts.set_posted([rec.id], ts)
            state.set(ALERTED_KEY, json.dumps(current, sort_keys=True), now=now)
    if state.get(SUMMARY_KEY) is None:
        days = logged_days(conn)
        if len(days) >= SUMMARY_AFTER and notifier.post(summary_text(conn, days)):
            state.set(SUMMARY_KEY, payload.as_of.isoformat(), now=now)
