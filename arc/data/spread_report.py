"""E30.6 (D146): tables for ``docs/RESEARCH/index-spread-cost.md`` from the spread log.

``spread`` is the sum of both legs' quoted bid/ask spreads. An order filled at mid
plus or minus ``x`` times each leg's spread costs ``x * spread`` one way, which is what
``slippage_frac`` in ``config/costs.yaml`` charges. Quotes show what crossing would
cost; they cannot show where an order fills, so this never claims a measured ``x``.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Literal

import numpy as np

from arc.data.quality import STALE_SECONDS
from arc.data.spread_log import WIDTH
from arc.utils.calendar import ET, is_session, session_close, session_open

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from arc.data.spread_log import Record, SourceQuote

__all__ = ["bucket_of", "full_sessions", "render_report"]

BUCKET_MIN = 30
GRID_MIN = 5
FULL_SHARE = 0.9  # a session counts when this share of its 5-minute slots has a usable quote
Source = Literal["robinhood", "alpaca"]


def bucket_of(t: dt.datetime) -> str:
    """The 30-minute bucket start (ET) of *t*, e.g. ``09:30``."""
    m = t.astimezone(ET)
    return f"{m.hour:02d}:{m.minute // BUCKET_MIN * BUCKET_MIN:02d}"


def _quote(r: Record, source: Source) -> SourceQuote | None:
    q = r.robinhood if source == "robinhood" else r.alpaca
    return q if q is not None and q.status == "ok" else None


def full_sessions(records: Iterable[Record], tickers: Sequence[str]) -> list[dt.date]:
    """Sessions where every ticker has a usable Robinhood quote in 90% of 5-minute slots."""
    slots: dict[tuple[dt.date, str], set[dt.datetime]] = defaultdict(set)
    for r in records:
        if _quote(r, "robinhood") is not None:
            slots[(r.slot.astimezone(ET).date(), r.underlying)].add(r.slot)
    out = []
    for day in sorted({d for d, _ in slots}):
        if not is_session(day):
            continue
        minutes = (session_close(day) - session_open(day)).total_seconds() / 60
        need = FULL_SHARE * minutes / GRID_MIN
        if all(len(slots.get((day, t), ())) >= need for t in tickers):
            out.append(day)
    return out


def _med(v: Sequence[float]) -> float:
    return float(np.median(v))


def _p90(v: Sequence[float]) -> float:
    return float(np.percentile(v, 90))


def _shares(q: SourceQuote) -> tuple[float, float, float] | None:
    """``(spread, spread / |credit or debit|, spread / max loss)`` at mid."""
    spread, net = q.spread, q.net_mid
    if spread is None or net is None:
        return None
    max_loss = WIDTH - net if net > 0 else -net
    if net == 0 or max_loss <= 0:
        return None
    return spread, spread / abs(net), spread / max_loss


def _table(
    records: Sequence[Record], key: Callable[[Record], str], head: str, frac: float
) -> list[str]:
    rows: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for r in records:
        q = _quote(r, "robinhood")
        s = _shares(q) if q is not None else None
        if s is not None:
            rows[key(r)].append(s)
    out = [
        f"| {head} | n | median spread | p90 spread | median, % of credit/debit "
        f"| p90, % of credit/debit | median, % of max loss | p90, % of max loss "
        f"| one-way cost at {frac:g} x, % of max loss |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in sorted(rows):
        spread, net, loss = (list(c) for c in zip(*rows[k], strict=True))
        out.append(
            f"| {k} | {len(spread)} | ${_med(spread):.3f} | ${_p90(spread):.3f} "
            f"| {_med(net):.1%} | {_p90(net):.1%} | {_med(loss):.1%} | {_p90(loss):.1%} "
            f"| {frac * _med(loss):.2%} |"
        )
    return out


def _vs_close(records: Sequence[Record], frac: float) -> list[str]:
    """Each bucket's spread relative to the same spread's last half hour that day.

    The backtest charges ``frac`` x the closing spread, so ``ratio * frac`` of the closing
    spread is what the same fill quality costs in that bucket.
    """
    close: dict[tuple[dt.date, str, int, str], list[float]] = defaultdict(list)
    rest: list[tuple[tuple[dt.date, str, int, str], str, float]] = []
    for r in records:
        q = _quote(r, "robinhood")
        if q is None or q.spread is None:
            continue
        day = r.slot.astimezone(ET).date()
        k = (day, r.underlying, r.dte_target, r.structure)
        last = session_close(day) - dt.timedelta(minutes=BUCKET_MIN)
        rest.append((k, bucket_of(r.slot), q.spread))
        if r.slot >= last:
            close[k].append(q.spread)
    ratios: dict[str, list[float]] = defaultdict(list)
    for k, bucket, spread in rest:
        base = _med(close[k]) if close.get(k) else 0.0
        if base > 0:
            ratios[bucket].append(spread / base)
    out = [
        f"| Bucket (ET) | n | median ratio to close | {frac:g} x here, as x of the close |",
        "|---|---:|---:|---:|",
    ]
    out += [
        f"| {b} | {len(v)} | {_med(v):.2f} | {frac * _med(v):.2f} |"
        for b, v in sorted(ratios.items())
    ]
    return out


def _sources(records: Sequence[Record]) -> list[str]:
    out = [
        f"| Source | read | usable | stale (> {STALE_SECONDS} s), dropped | no quote | error "
        "| median age | p90 age | older than 60 s |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    names: tuple[Source, ...] = ("robinhood", "alpaca")
    for name in names:
        quotes = [q for r in records if (q := getattr(r, name)) is not None]
        n = Counter(q.status for q in quotes)
        ages = [q.age_s for q in quotes if q.status == "ok" and q.age_s is not None]
        age = (
            f"{_med(ages):.0f} s | {_p90(ages):.0f} s | {sum(a > 60 for a in ages)}"
            if ages
            else "- | - | -"
        )
        out.append(
            f"| {name} | {len(quotes)} | {n['ok']} | {n['stale']} | {n['no_quote']} "
            f"| {n['error']} | {age} |"
        )
    pairs = [
        (a, b, c, d)
        for r in records
        if (rh := _quote(r, "robinhood")) is not None
        and (al := _quote(r, "alpaca")) is not None
        and (a := rh.spread) is not None
        and (b := al.spread) is not None
        and (c := rh.net_mid) is not None
        and (d := al.net_mid) is not None
    ]
    if pairs:
        out += [
            "",
            f"Both usable: {len(pairs)}. Median spread ${_med([p[0] for p in pairs]):.3f} "
            f"Robinhood, ${_med([p[1] for p in pairs]):.3f} Alpaca. Median absolute difference "
            f"in net mid: ${_med([abs(p[2] - p[3]) for p in pairs]):.3f}.",
        ]
    return out


def render_report(
    records: Sequence[Record], *, tickers: Sequence[str], slippage_frac: float, min_sessions: int
) -> str:
    """Markdown tables. Below *min_sessions* full sessions it says the data is incomplete.

    Rows of any other ticker are ignored (E38.1: XSP must not reach the SPY tables).
    """
    records = [r for r in records if r.underlying in tickers]
    days = full_sessions(records, tickers)
    used = [r for r in records if r.slot.astimezone(ET).date() in set(days)]
    lines = [
        "# Index spread cost by time of day (E30.6, D146)",
        "",
        f"Full sessions: {len(days)} of {min_sessions} needed"
        + (f" ({days[0]} to {days[-1]})." if days else "."),
        "",
    ]
    if len(days) < min_sessions:
        lines += ["**INCOMPLETE: too few full sessions. Draw no conclusion from this.**", ""]
    if not used:
        return "\n".join([*lines, "No full session recorded yet."]) + "\n"
    misses = Counter(r.miss for r in used if r.miss is not None)
    lines += [
        "Spread = both legs' bid/ask spreads added, $ per share, from Robinhood quotes on "
        "full sessions only. Credit, debit and max loss are at mid, before fees.",
        "",
        "## By time of day, credit put spreads",
        "",
        *_table(
            [r for r in used if r.structure != "call_debit_50d"],
            lambda r: bucket_of(r.slot),
            "Bucket (ET)",
            slippage_frac,
        ),
        "",
        "## By time of day, call debit spread",
        "",
        *_table(
            [r for r in used if r.structure == "call_debit_50d"],
            lambda r: bucket_of(r.slot),
            "Bucket (ET)",
            slippage_frac,
        ),
        "",
        "## By spread",
        "",
        *_table(
            used,
            lambda r: f"{r.underlying} {r.structure} {r.dte_target} DTE",
            "Spread",
            slippage_frac,
        ),
        "",
        f"## Is {slippage_frac:g} x spread a fair default?",
        "",
        "The backtest applies it to closing quotes. A ratio above 1 means the same fill "
        "quality costs more at that time than the backtest charges. Quotes cannot show the "
        "actual fill; that needs real fills on the live ladder.",
        "",
        *_vs_close(used, slippage_frac),
        "",
        "## Data quality",
        "",
        *_sources(used),
        "",
        "Not read: " + (", ".join(f"{k} {n}" for k, n in sorted(misses.items())) or "none") + ".",
    ]
    return "\n".join(lines) + "\n"
