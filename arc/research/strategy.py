"""Run a strategy file (``config/strategies/``) in the index study harness (E34.6).

``arc research index --spec config/strategies/s1.v1.yaml`` tests what the file says. The
statistics use the fixed settings below. A sealed read (2010-2019, 2024+) still needs a study
spec, because that carries the owner's approval.

**What the harness cannot see.** It has one closing quote a day, so it stands for an entry
window in the last 15 minutes and for no other one.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pandas as pd

from arc.research.data import StudyRefusedError
from arc.research.simulate import IndexSpec, read_index_spec
from arc.rules.evaluate import Outcome
from arc.rules.models import AllOf, Freshness, Rule, RuleBook
from arc.strategies.files import StrategyFile, is_strategy, load_strategy
from arc.strategies.stages import StrategyRefusedError, check_hash, load_stages
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["ALL_RULES", "read_study", "stamp_trades", "strategy_spec"]

CLOSE_WINDOW = dt.time(15, 45)
#: The strategy's entry rules as one filter, so the study counts the strategy and not its parts.
ALL_RULES = "all_rules"
RESAMPLES = 200_000
BLOCK_MONTHS = 2
VERSION = "strategy_version"  # stays a whole number next to unstamped rows


def _together(book: RuleBook) -> RuleBook | None:
    """One rule that fires exactly when every rule of *book* does."""
    if not book.rules:
        return None
    leaves: list[Any] = []
    for rule in book.rules.values():
        leaves += rule.when.items if isinstance(rule.when, AllOf) else [rule.when]
    # The harness reads daily closes, so the limits on minute bars and quotes never apply.
    # Fixed values keep the same trade one version in the trial log.
    fresh = Freshness(
        daily_close_sessions=book.freshness.daily_close_sessions,
        minute_1=dt.timedelta(minutes=3),
        quote=dt.timedelta(minutes=1),
    )
    when = AllOf.model_validate({"all": leaves})
    rule = Rule(side="entry", description=f"All of: {', '.join(book.rules)}", when=when)
    return RuleBook(freshness=fresh, rules={ALL_RULES: rule})


def strategy_spec(s: StrategyFile) -> IndexSpec:
    """The study that tests *s*: its trade without rules, and with them."""
    if s.entry.window.at < CLOSE_WINDOW:
        msg = f"{s.label} enters at {s.entry.window.at:%H:%M}; the harness only has closing quotes"
        raise StudyRefusedError(msg)
    t = s.structure
    early = s.exit.close_by == "session_before_expiry"
    return IndexSpec.model_validate(
        {
            "name": s.label.replace(".", "-"),
            "question": s.description,
            "underlyings": [s.underlying],
            "structures": [{"kind": "bull_put", "delta": t.short_delta}],
            "widths": [t.width_usd],
            "dte_targets": [t.dte],
            "exits": [{"name": "daybefore", "before_expiry": True} if early else {"name": "hold"}],
            "entry_rules": _together(s.entry.rules),
            "entry_days": s.entry.window.days,
            "weight": s.weight,
            "dte_tol": t.dte_tol,
            "delta_tol": t.delta_tol,
            "fills": [s.costs.fill, s.costs.stress],
            "max_leg_spread_pct": t.max_leg_spread_pct,
            "max_loss_cap": t.max_loss_usd,
            "block_months": BLOCK_MONTHS,
            "resamples": RESAMPLES,
        }
    )


def read_study(path: Path, root: Path) -> tuple[IndexSpec, StrategyFile | None]:
    """The study in *path*: an index study spec, or a strategy file of the checkout *root*.

    A strategy file whose hash is not the registered one is refused.
    """
    if not is_strategy(safe_load(path.read_bytes())):
        return read_index_spec(path), None
    strategy = load_strategy(path)
    stages = root / "config" / "strategy_stages.yaml"
    try:
        check_hash(strategy, load_stages(stages) if stages.is_file() else {})
    except StrategyRefusedError as exc:
        raise StudyRefusedError(str(exc)) from exc
    return strategy_spec(strategy), strategy


def stamp_trades(
    trades: pd.DataFrame, decisions: pd.DataFrame, strategy: StrategyFile
) -> pd.DataFrame:
    """*trades* with the strategy's id, version and hash on the ones it takes.

    The others are the same trade on days its rules did not fire. They stay unstamped.
    """
    if trades.empty:
        return trades
    mine = [True] * len(trades)
    if strategy.entry.rules.rules:
        fired = set(decisions.loc[decisions["outcome"] == str(Outcome.FIRE), "entry_date"])
        mine = [d in fired for d in trades["entry_date"]]
    stamped = {
        k: pd.array([v if m else None for m in mine], dtype="Int64" if k == VERSION else "string")
        for k, v in strategy.stamp.items()
    }
    return trades.assign(**stamped)
