"""Checks of the study inputs, year by year (E33.4). Reads inputs and quotes, never a trade."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pandas as pd

from arc.research.data import MAX_RATE_AGE_DAYS
from arc.rules.inputs import SMA_SESSIONS
from arc.utils.calendar import sessions_between

if TYPE_CHECKING:
    import datetime as dt

    from arc.research.data import IndexData
    from arc.research.event_days import EventDays

__all__ = ["differences", "rule_weeks", "year_table"]


def differences(new: pd.Series, old: pd.Series, *, over: float) -> tuple[int, pd.DataFrame]:
    """Shared days, and the ones where the two series differ by more than *over*, worst first."""
    both = pd.DataFrame({"new": new, "old": old}).dropna()
    both["gap"] = both["new"] - both["old"]
    # A cent apart is stored as 0.0100000000002.
    far = both[both["gap"].abs() > over + 1e-9]
    return len(both), far.sort_values("gap", key=lambda g: -g.abs(), kind="stable")


def year_table(data: IndexData, events: EventDays, start: dt.date, end: dt.date) -> pd.DataFrame:
    """One row per year: sessions, sessions without each input, and the number of events.

    ``no_rate`` counts sessions without a T-bill quote of their own (bond holidays), which use
    the one before; ``old_rate`` those where even that is too old to use. ``no_sma200`` counts
    sessions with fewer than 200 closes behind them.
    """
    sessions = sessions_between(start, end)
    spy = data.closes("SPY")
    have = {
        "no_spy": set(spy.index),
        "no_vix": set(data.index_closes("VIX").index),
        "no_vix3m": set(data.index_closes("VIX3M").index),
    }
    assert data.rates.series is not None  # noqa: S101 - IndexData refuses to load without it
    quoted = sorted(data.rates.series.index)
    have["no_rate"] = set(quoted)
    seen = pd.Series(1, index=list(spy.index)).cumsum()
    enough = set(seen.index[seen >= SMA_SESSIONS])
    rows = []
    for year in range(start.year, end.year + 1):
        days = [d for d in sessions if d.year == year]
        last = [max((q for q in quoted if q <= d), default=None) for d in days]
        rows.append(
            {
                "year": year,
                "sessions": len(days),
                **{k: sum(d not in v for d in days) for k, v in have.items()},
                "old_rate": sum(
                    q is None or (d - q).days > MAX_RATE_AGE_DAYS
                    for d, q in zip(days, last, strict=True)
                ),
                "no_sma200": sum(d not in enough for d in days),
                "dividends": sum(d.year == year for d in data.ex_dates("SPY")),
                "fed": sum(d.year == year for d in events.fomc),
                "fed_unscheduled": sum(u.date.year == year for u in events.fomc_unscheduled),
                "cpi": sum(d.year == year for d in events.cpi),
            }
        )
    return pd.DataFrame(rows).set_index("year")


def rule_weeks(decisions: pd.DataFrame, *, all_rules: str) -> pd.DataFrame:
    """Entry weeks per year in which each rule fired.

    ``unknown`` counts weeks where *all_rules* could not be read for lack of an input.
    """
    year = [d.year for d in decisions["entry_date"]]
    fired = (decisions["outcome"] == "fire").groupby([year, decisions["rule"]]).sum().unstack()
    fired = fired[list(dict.fromkeys(decisions["rule"]))]
    mine = decisions["rule"] == all_rules
    unknown = mine & (decisions["outcome"] == "unknown")
    out = pd.DataFrame({"weeks": mine.groupby(year).sum(), "unknown": unknown.groupby(year).sum()})
    return out.join(fired).rename_axis("year")
