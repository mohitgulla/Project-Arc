"""One $5,000 account trading index study trades, next to the same money in SPY (E30.9, D146).

:func:`arc.research.report.pass_rule` judges a cell per trade. This describes the whole
account instead; nothing here can make a cell pass.

* **Strategy account**: one contract per trade, at most ``MAX_OPEN`` open over all legs
  together, first come first served (:func:`~arc.research.report.take_trades`). Marked at
  every close: open trades at mid less the entry slippage, an unmarked close at the last mark.
* **Interest**: all cash earns the T-bill rate, credit-spread collateral included. A debit
  paid is not cash until the trade ends. Fees are charged when a trade ends (cents).
* **SPY account**: fractional shares bought at the first close, dividends reinvested at the
  close of the ex-date.

Drawdown is measured from the running peak of the account value, for both accounts alike. The
pass rule divides by the starting $5,000 instead.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - used in runtime signatures of the tests
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from arc.research.legs import MULT
from arc.research.report import ACCOUNT_USD, MAX_OPEN, take_trades
from arc.utils.calendar import sessions_between

if TYPE_CHECKING:
    from arc.research.data import IndexData

__all__ = ["AccountStats", "account_stats", "spy_account", "strategy_account"]


class AccountStats(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    end_value: float
    annual_return_pct: float
    max_drawdown_pct: float
    worst_month_pct: float
    worst_month: str


def strategy_account(
    data: IndexData,
    trades: pd.DataFrame,
    start: dt.date,
    end: dt.date,
    *,
    interest: bool,
    max_open: int = MAX_OPEN,
) -> pd.DataFrame:
    """Per session: account ``value``, ``open`` trades and ``free`` cash.

    *trades* holds one fill level, and every trade must end by *end*. ``free`` is the cash left
    after setting aside the full width of every open credit spread; below 0 the broker would
    have refused an entry.
    """
    days = sessions_between(start, end)
    at = {d: i for i, d in enumerate(days)}
    cash = np.full(len(days), ACCOUNT_USD)
    position, held = np.zeros(len(days)), np.zeros(len(days))
    n_open = np.zeros(len(days), dtype=int)
    for tr in take_trades(trades, max_open):
        i, j = at[tr.entry_date], at[tr.exit_date]
        paid = tr.entry_net * MULT  # negative for a credit
        marks = pd.Series([0.0, *tr.marks]).ffill().to_numpy()
        cash[i:j] -= paid
        position[i:j] += tr.entry_net_mid * MULT + marks
        cash[j:] += tr.pnl_net
        n_open[i:j] += 1
        if paid < 0:
            held[i:j] += tr.width * MULT
    if interest:
        earned = np.zeros(len(days))
        for k in range(1, len(days)):
            years = (days[k] - days[k - 1]).days / 365.0
            base = cash[k - 1] + earned[k - 1]
            earned[k] = earned[k - 1] + base * data.rate(days[k - 1]) * years
        cash += earned
    return pd.DataFrame({"value": cash + position, "open": n_open, "free": cash - held}, index=days)


def spy_account(data: IndexData, start: dt.date, end: dt.date) -> pd.Series:
    """Value per session of ``ACCOUNT_USD`` put into SPY at the close of *start*."""
    days = sessions_between(start, end)
    shares, values = 0.0, []
    for k, day in enumerate(days):
        px = data.close("SPY", day)
        if px is None:
            msg = f"no SPY close on {day}"
            raise ValueError(msg)
        if k == 0:
            shares = ACCOUNT_USD / px
        else:
            shares *= 1.0 + data.dividends("SPY", days[k - 1], day) / px
        values.append(shares * px)
    return pd.Series(values, index=days)


def account_stats(value: pd.Series) -> AccountStats:
    """The first month runs from the first value, so it is a partial month."""
    v = value.to_numpy(dtype=float)
    peak = np.maximum.accumulate(v)
    years = (value.index[-1] - value.index[0]).days / 365.25
    ends = value.groupby([f"{d:%Y-%m}" for d in value.index]).last()
    change = ends / ends.shift(fill_value=v[0]) - 1.0
    return AccountStats(
        end_value=float(v[-1]),
        annual_return_pct=100.0 * float((v[-1] / v[0]) ** (1.0 / years) - 1.0),
        max_drawdown_pct=100.0 * float((1.0 - v / peak).max()),
        worst_month_pct=100.0 * float(change.min()),
        worst_month=str(change.idxmin()),
    )
