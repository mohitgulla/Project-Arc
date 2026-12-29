"""Index-track study harness (card E30.2, PLAN D146): fixed-dollar-width SPY/QQQ/IWM spreads.

Runs on real closing quotes (:func:`arc.research.quotes.quoted_marks`) and the shared
:class:`~arc.costs.CostModel`. It simulates and measures; it gives no verdict.

* **Entries**: the first exchange session of each ISO week, at the closing NBBO, or every
  session with ``entry_days: every_session``. ``weight`` scales the account figures only.
* **Expiry**: the listed expiry nearest the DTE target (within ``dte_tol``; tie: earlier).
  With ``expiry: nearest_built`` (E33.6), the nearest one in that window where the trade can be
  built. Only entry-day quotes decide that. A week without any keeps the nearest one's reason.
* **Quotes** (optional, ``quotes``): another option history, its spreads widened around the mid.
* **Width**: exact dollars. The anchor is the quoted strike nearest the target |delta|
  whose wing sits *exactly* ``width`` away; no other width is substituted.
* **Width as a share of price** (optional, ``width_shares``, E33.5): the wing is the listed
  strike nearest that share of the spot, at least $1 away. A share worth less than $1 is
  skipped (``width_under_1_dollar``): a $1 spread would be another trade. The anchor is the
  nearest one whose wing lands within :data:`WIDTH_ROOM` of the target, so a coarse grid gives
  a skipped week and not a much wider trade.
* **Fills**: every spec'd fraction x of the quoted spread per leg, plus fees. Which trades
  are taken never depends on x: the credit/debit and ``max_loss_cap`` checks use the
  largest x, so the fill levels compare the same trades.
* **Settlement**: raw close of the last session on/before expiry. ITM legs pay closing
  fees but no spread; early assignment and pin risk are ignored.
* **Early exits**: each :class:`ExitPolicy` in the spec is its own cell; the default holds
  to expiry. A policy sees each later session's closing mids and fills at that same close. A
  session where any leg lacks a two-sided quote is not marked (counted, never filled in).
  ``before_expiry`` closes at the last session before settlement. Without a quote for every
  leg that day, the trade settles at expiry; ``exit_reason`` tells the two apart.
* **Exit rules** (optional, E30.5): same as a policy, but the live evaluator
  (:func:`arc.rules.evaluate.decide`) decides at each close. Credit structures only.
* **Entry rules** (optional, :mod:`arc.research.entry`): each rule adds one filtered
  copy of every cell, next to the unfiltered one.

Deltas come from the parity-implied forward of the same expiry and session, discounted at
that session's T-bill rate, so dividends and quote timing do not bias them.

Per trade and fill level (dollars, one contract), with ``D`` = net entry delta x 100 shares:

=====================  ==========================================================
``pnl_mid``            at mid, no fees
``pnl_net``            at the fills, after fees
``cost``               ``pnl_mid - pnl_net``
``max_loss``           worst case at the entry fills, entry fees included
``pnl_delta_adj``      ``pnl_net - D x (S_exit - S_entry)``: the card's definition
``pnl_carry_adj``      same, but the shares also earn dividends and pay the T-bill rate
``bench_spy``          SPY shares with the same entry dollar delta, dividends included
``bench_tbill``        T-bill interest on ``max_loss`` as collateral over the hold
``marks``              ``pnl_mid`` at each close between entry and exit (NaN = unmarked)
=====================  ==========================================================

**Locked years** (D146, D200): :mod:`arc.research.data` refuses 2024+ data. A dev entry that
would expire in 2024 is therefore skipped and counted (``settles_in_holdout``).
"""

from __future__ import annotations

import datetime as dt
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

import numpy as np
import pandas as pd
import structlog
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from arc.research.data import HOLDOUT_START, ClosesFrom, IndexData, check_entry_window
from arc.research.legs import (
    CREDIT_KINDS,
    MULT,
    SINGLE_KINDS,
    StrategyKind,
    TradeLeg,
    intrinsic,
    max_loss,
)
from arc.research.quotes import quoted_marks
from arc.rules.backtest import BacktestRules
from arc.rules.evaluate import Outcome
from arc.rules.inputs import RawInputs, StructureState, close_point
from arc.rules.models import RuleBook  # noqa: TC001 - pydantic resolves it at runtime
from arc.strategies.files import EntryDays  # noqa: TC001 - pydantic resolves it at runtime
from arc.utils.calendar import sessions_between, weekly_entries
from arc.utils.hashing import document_hash
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from arc.costs import CostModel

log = structlog.get_logger()

__all__ = [
    "Cell",
    "ExitPolicy",
    "IndexSpec",
    "IndexStructure",
    "EntryPick",
    "HistoryGate",
    "QuoteHistory",
    "SealedRead",
    "pick_entry",
    "implied_forward",
    "read_index_spec",
    "pick_expiry",
    "pick_spread",
    "simulate",
    "spec_doc",
    "spec_hash",
    "weekly_entries",
]

_FORBID = ConfigDict(extra="forbid", frozen=True)

MAX_FORWARD_GAP = 0.05
Underlying = Literal["SPY", "QQQ", "IWM", "XSP"]
#: A width given as a share of price: the least it can be, and how far a strike may be off it.
MIN_WIDTH, WIDTH_ROOM = 1.0, 0.5
#: Marks an entry rule read at the previous close, as in the trial log's cell names.
PREVIOUS_CLOSE = "@previous-close"


class IndexStructure(BaseModel):
    """One structure x |delta| target. ``anchor`` is the leg the delta target applies to."""

    model_config = _FORBID

    kind: StrategyKind
    delta: float = Field(..., gt=0.0, lt=1.0)
    anchor: Literal["short", "long"] = "short"

    @model_validator(mode="after")
    def _supported(self) -> IndexStructure:
        if self.kind in SINGLE_KINDS:
            msg = f"{self.kind}: the index study covers fixed-width spreads only"
            raise ValueError(msg)
        return self


class ExitPolicy(BaseModel):
    """When a trade is closed before expiry. No limits set = held to expiry.

    The first session that meets either limit closes the trade; when one close meets both,
    the reason is ``take_profit``.
    """

    model_config = _FORBID

    name: str = Field("hold", pattern=r"^[a-z0-9]+$")
    take_profit: float | None = Field(
        None, gt=0.0, description="Mid P&L as a fraction of the credit received or debit paid"
    )
    exit_dte: dict[int, int] = Field(
        default_factory=dict, description="DTE target -> close at this many days to expiry"
    )
    before_expiry: bool = Field(False, description="Close at the last session before settlement")

    @model_validator(mode="after")
    def _named(self) -> ExitPolicy:
        no_limit = self.take_profit is None and not self.exit_dte and not self.before_expiry
        if (self.name == "hold") != no_limit:
            msg = "'hold' is the policy without limits, and only that one"
            raise ValueError(msg)
        return self

    def reason(
        self, *, target: int, dte: int, entry_net: float, pnl: float, last: bool = False
    ) -> str | None:
        """*entry_net* and *pnl* are per share at mid; quotes are in cents, so ties happen.

        *last*: this is the last session before settlement.
        """
        if self.take_profit is not None and pnl >= self.take_profit * abs(entry_net) - 1e-9:
            return "take_profit"
        if self.exit_dte and dte <= self.exit_dte[target]:
            return "exit_dte"
        return "before_expiry" if self.before_expiry and last else None


#: What an exit rule may read here: nothing else is simulated after the entry.
EXIT_RULE_INPUTS = frozenset({"structure_pnl_pct_credit", "dte"})


class Cell(BaseModel):
    """One simulated combination on one underlying.

    ``exit_rule`` replaces ``exit``. *width* is dollars, or a share of the price when *pct*.
    """

    model_config = _FORBID

    underlying: str
    structure: IndexStructure
    width: float
    pct: bool = False
    dte: int
    exit: ExitPolicy = ExitPolicy()
    exit_rule: str | None = None

    @property
    def strategy(self) -> str:
        s = self.structure
        side = "" if s.anchor == "short" else "L"
        wide = f"{self.width * 100:g}pct" if self.pct else f"{self.width:g}"
        name = self.exit_rule or self.exit.name
        tail = "" if name == "hold" else f"_{name}"
        return f"{s.kind}_{side}d{s.delta * 100:g}_w{wide}_dte{self.dte}{tail}"


class SealedRead(BaseModel):
    """The owner's approval to read 2010-2019 or 2024+ once (D200, :mod:`arc.research.trials`)."""

    model_config = _FORBID

    years: Literal["validation", "holdout"]
    strategy: str = Field(..., pattern=r"^[a-z0-9][a-z0-9.-]*$", description="e.g. s1.v1")
    approval: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10)] = Field(
        ..., description="Where the owner approved it: date and card, thread or PR"
    )
    descriptive: bool = Field(
        False, description="Counted, but cannot pass and takes none of the three reads"
    )

    @model_validator(mode="after")
    def _one_holdout(self) -> SealedRead:
        if self.descriptive and self.years == "holdout":
            msg = "the one holdout read cannot be descriptive"
            raise ValueError(msg)
        return self


class QuoteHistory(BaseModel):
    """The option history a study reads, when it is not the default one (D217)."""

    model_config = _FORBID

    provider: str = Field(..., pattern=r"^[a-z0-9]+$", description="Folder under options_eod/")
    spread_times: float = Field(
        1.0, ge=1.0, description="Every bid-ask spread times this, around the same mid"
    )


class HistoryGate(BaseModel):
    """The 2010-2019 pass rule (gate G2). Formulas: :mod:`arc.research.gate`."""

    model_config = _FORBID

    width_share: float = Field(..., gt=0.0, description="The width that decides")
    read_at: Literal["close", "previous_close"] = Field(
        ..., description="The reading of the entry rules that decides"
    )
    live_width_share: float = Field(
        ..., gt=0.0, description="Today's width: a loss here and a pass does not count for live"
    )
    test_level: float = Field(..., gt=0.0, le=0.05, description="One-sided, full-loss rate")
    full_loss: float = Field(
        ..., gt=0.0, le=1.0, description="A net loss of this share of max loss is a full loss"
    )
    max_open: int = Field(..., ge=1, description="Open trades in the drawdown test")
    max_drawdown_pct: float = Field(..., gt=0.0, lt=100.0)


class IndexSpec(BaseModel):
    """``config/index_studies/<name>.yaml``; hash-locked by :func:`spec_hash`."""

    model_config = _FORBID

    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]*$")
    question: str = Field(..., min_length=1)
    underlyings: list[Underlying] = Field(..., min_length=1)
    structures: list[IndexStructure] = Field(..., min_length=1)
    widths: list[float] = Field(default_factory=lambda: [5.0], description="Dollars")
    width_shares: list[Annotated[float, Field(gt=0.0, lt=0.1)]] = Field(
        default_factory=list, description="Shares of the price; ``widths: []`` for these alone"
    )
    dte_targets: list[int] = Field(default_factory=lambda: [14, 30, 45], min_length=1)
    exits: list[ExitPolicy] = Field(default_factory=lambda: [ExitPolicy()], min_length=1)
    entry_rules: RuleBook | None = Field(
        None, description="Each rule is tested as a filter on every cell (E30.4)"
    )
    previous_close: bool = Field(
        False, description="Test each entry rule a second time, read at the entry day's open"
    )
    exit_rules: RuleBook | None = Field(
        None, description="Each rule is one more exit, next to ``exits`` (E30.5)"
    )
    entry_days: EntryDays = "first_session_of_week"
    weight: float = Field(1.0, gt=0.0, le=1.0, description="Contracts per entry (E34.6)")
    dte_tol: int = Field(7, ge=0)
    delta_tol: float = Field(0.05, gt=0.0)
    fills: list[float] = Field(default_factory=lambda: [0.25, 0.5], min_length=1)
    max_leg_spread_pct: float = Field(0.35, gt=0.0, description="Per leg, spread / mid")
    max_loss_cap: float | None = Field(500.0, gt=0.0, description="$ per contract (live cap)")
    dev_start: dt.date = dt.date(2020, 1, 1)
    dev_end: dt.date = dt.date(2023, 12, 31)
    holdout_end: dt.date | None = Field(None, description="Required for a holdout read")
    ci: float = Field(0.90, gt=0.0, lt=1.0)
    resamples: int = Field(50_000, ge=100)
    block_months: int = Field(1, ge=1, description="Consecutive entry months per block")
    seed: int = 7
    prior_cells: int = Field(
        0, ge=0, description="Old specs only: the count now comes from the trial log (E33.2)"
    )
    min_trades: int | None = Field(
        None, ge=1, description="Pass rule: a cell with fewer trades cannot pass (E30.9)"
    )
    sealed_read: SealedRead | None = Field(None, description="Needed outside 2020-2023")
    closes: ClosesFrom = Field(
        "stored", description="'official': the corrected ETF closes of 2018-2023 (E33.9, D219)"
    )
    expiry: Literal["nearest", "nearest_built"] = Field(
        "nearest", description="nearest_built: the nearest one where the trade can be built"
    )
    quotes: QuoteHistory | None = Field(None, description="Another option history (D217)")
    gate: HistoryGate | None = Field(None, description="The 2010-2019 pass rule (E33.6)")

    @field_validator("underlyings", "widths", "width_shares", "dte_targets", "fills", "structures")
    @classmethod
    def _unique(cls, v: list[Any]) -> list[Any]:
        if any(x in v[:i] for i, x in enumerate(v)):
            msg = "duplicate entries would count one cell twice"
            raise ValueError(msg)
        return v

    @field_validator("widths", "dte_targets")
    @classmethod
    def _positive(cls, v: list[Any]) -> list[Any]:
        if any(x <= 0 for x in v):
            msg = "must be > 0"
            raise ValueError(msg)
        return v

    @field_validator("fills")
    @classmethod
    def _fraction(cls, v: list[float]) -> list[float]:
        if any(not 0.0 <= x <= 1.0 for x in v):
            msg = "fills are fractions of the quoted spread in [0, 1]"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _window(self) -> IndexSpec:
        if self.dev_start > self.dev_end:
            msg = "dev_start is after dev_end"
            raise ValueError(msg)
        if not self.widths and not self.width_shares:
            msg = "a study needs at least one width"
            raise ValueError(msg)
        if self.previous_close and self.entry_rules is None:
            msg = "previous_close needs entry_rules"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _exits(self) -> IndexSpec:
        if len({p.name for p in self.exits}) < len(self.exits):
            msg = "exit policies need distinct names"
            raise ValueError(msg)
        for p in self.exits:
            if p.exit_dte and set(p.exit_dte) != set(self.dte_targets):
                msg = f"exit policy {p.name!r}: exit_dte must name every DTE target"
                raise ValueError(msg)
            if any(d >= t - self.dte_tol for t, d in p.exit_dte.items()):
                msg = f"exit policy {p.name!r}: exit_dte would close a trade on entry"
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _entry_rules(self) -> IndexSpec:
        if self.entry_rules is not None:
            bad = [n for n, rule in self.entry_rules.rules.items() if rule.side != "entry"]
            if bad or not self.entry_rules.rules:
                msg = f"entry_rules needs entry rules only, got {bad or 'none'}"
                raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _gate(self) -> IndexSpec:
        g = self.gate
        if g is None:
            return self
        one = (self.underlyings, self.structures, self.dte_targets, self.exits)
        if any(len(x) != 1 for x in one) or self.exit_rules is not None:
            msg = "gate judges one trade: one underlying, structure, DTE target and exit"
            raise ValueError(msg)
        if self.entry_rules is None or len(self.entry_rules.rules) != 1:
            msg = "gate needs exactly one entry rule, the whole strategy"
            raise ValueError(msg)
        if not {g.width_share, g.live_width_share} <= set(self.width_shares):
            msg = "gate names a width that is not in width_shares"
            raise ValueError(msg)
        if g.read_at == "previous_close" and not self.previous_close:
            msg = "gate reads the rules at the previous close: set previous_close"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _exit_rules(self) -> IndexSpec:
        if self.exit_rules is None:
            return self
        rules = self.exit_rules.rules
        if not rules or any(r.side != "exit" for r in rules.values()):
            msg = "exit_rules needs exit rules only, and at least one"
            raise ValueError(msg)
        unknown = {i for r in rules.values() for i in r.inputs} - EXIT_RULE_INPUTS
        if unknown:
            msg = f"exit_rules can read {sorted(EXIT_RULE_INPUTS)} only, got {sorted(unknown)}"
            raise ValueError(msg)
        if any("_" in n for n in rules) or rules.keys() & {"hold", *(p.name for p in self.exits)}:
            msg = "exit rules need names without '_' that no exit policy uses"
            raise ValueError(msg)
        if any(s.kind not in CREDIT_KINDS for s in self.structures):
            msg = "exit_rules measure P&L against the credit: credit structures only"
            raise ValueError(msg)
        return self

    def readings(self) -> tuple[str, ...]:
        """When the entry rules are read, as the tail of the filtered copy's name."""
        return ("", PREVIOUS_CLOSE) if self.previous_close else ("",)

    def cells(self) -> list[Cell]:
        exits: list[dict[str, Any]] = [{"exit": p} for p in self.exits]
        exits += [{"exit_rule": n} for n in (self.exit_rules.rules if self.exit_rules else ())]
        widths = [(w, False) for w in self.widths] + [(w, True) for w in self.width_shares]
        return [
            Cell(underlying=u, structure=s, width=w, pct=pct, dte=d, **e)
            for u in self.underlyings
            for s in self.structures
            for w, pct in widths
            for d in self.dte_targets
            for e in exits
        ]


def read_index_spec(path: Path | str) -> IndexSpec:
    return IndexSpec.model_validate(safe_load(Path(path).read_text()))


def spec_doc(spec: IndexSpec) -> dict[str, Any]:
    doc = spec.model_dump(mode="json", by_alias=True)
    # Fields added later are left out when unset, so older specs keep their hash.
    for key in ("entry_rules", "exit_rules", "min_trades", "sealed_read", "quotes", "gate"):
        if doc[key] is None:
            del doc[key]
    for key in ("width_shares", "previous_close"):
        if not doc[key]:
            del doc[key]
    if spec.entry_days == "first_session_of_week":
        del doc["entry_days"]
    if spec.weight == 1.0:
        del doc["weight"]
    if spec.closes == "stored":
        del doc["closes"]
    if spec.expiry == "nearest":
        del doc["expiry"]
    for policy in doc["exits"]:
        if not policy["before_expiry"]:
            del policy["before_expiry"]
    return doc


def spec_hash(spec: IndexSpec) -> str:
    return document_hash(spec_doc(spec))


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def rank_expiries(
    expiries: Iterable[dt.date], day: dt.date, target: int, tol: int
) -> list[dt.date]:
    """Expiries within *tol* of *target* calendar days, nearest first; a tie takes the earlier."""
    ok = [e for e in set(expiries) if e > day and abs((e - day).days - target) <= tol]
    return sorted(ok, key=lambda e: (abs((e - day).days - target), e))


def pick_expiry(expiries: Iterable[dt.date], day: dt.date, target: int, tol: int) -> dt.date | None:
    """The first of :func:`rank_expiries`."""
    return next(iter(rank_expiries(expiries, day, target, tol)), None)


def implied_forward(rows: pd.DataFrame, spot: float, r: float, t: float) -> float | None:
    """Put-call parity forward of one expiry: median over the 5 strikes nearest the money.

    ``None`` without a two-sided pair, or when it is over 5% from *spot* (bad quotes).
    """
    two_sided = rows[(rows["bid"] > 0) & (rows["ask"] > rows["bid"])]
    mid = (two_sided["bid"] + two_sided["ask"]) / 2.0
    is_call = two_sided["right"].astype(str) == "call"
    call = pd.Series(mid[is_call].to_numpy(), index=two_sided["strike"][is_call].to_numpy())
    put = pd.Series(mid[~is_call].to_numpy(), index=two_sided["strike"][~is_call].to_numpy())
    diff = (call - put).dropna()
    if diff.empty:
        return None
    near = diff[diff.abs().sort_values(kind="stable").index[:5]]
    fwd = float(np.median(near.index.to_numpy(dtype=float) + math.exp(r * t) * near.to_numpy()))
    return fwd if abs(fwd / spot - 1.0) <= MAX_FORWARD_GAP else None


#: kind -> (right, wing side) per vertical; the wing is the long leg, +1 = above the short.
_VERTICALS: dict[StrategyKind, tuple[tuple[str, int], ...]] = {
    StrategyKind.BULL_PUT: (("put", -1),),
    StrategyKind.BEAR_CALL: (("call", 1),),
    StrategyKind.BULL_CALL: (("call", -1),),
    StrategyKind.BEAR_PUT: (("put", 1),),
    StrategyKind.IRON_CONDOR: (("put", -1), ("call", 1)),
}


def _pick_vertical(
    chain: pd.DataFrame,
    listed: pd.DataFrame,
    right: str,
    wing: int,
    s: IndexStructure,
    width: float,
    delta_tol: float,
    room: float | None,
) -> list[pd.Series] | str:
    """``[long, short]`` rows, or the skip reason."""
    side = chain[(chain["right"].astype(str) == right) & np.isfinite(chain["delta"])]
    rows = {round(float(r["strike"]), 3): r for _, r in side.iterrows()}
    anchors = sorted(
        (abs(abs(float(r["delta"])) - s.delta), k)
        for k, r in rows.items()
        if s.anchor == "long" or bool(r["sellable"])
    )
    anchors = [(e, k) for e, k in anchors if e <= delta_tol + 1e-12]
    if not anchors:
        return "no_anchor_delta"
    sign = wing if s.anchor == "short" else -wing
    strikes = {round(float(k), 3) for k in listed["strike"][listed["right"].astype(str) == right]}

    def other_strike(k: float) -> float | None:
        if room is None:
            exact = round(k + sign * width, 3)
            return exact if exact in strikes else None
        apart = [sign * (o - k) for o in strikes if sign * (o - k) >= MIN_WIDTH]
        best = min(apart, key=lambda w: (abs(w - width), w), default=math.inf)
        return round(k + sign * best, 3) if abs(best - width) <= room + 1e-9 else None

    wings = [(k, other_strike(k)) for _, k in anchors]
    for k, at in wings:
        other = None if at is None else rows.get(at)
        if other is None or (s.anchor == "long" and not bool(other["sellable"])):
            continue
        a = rows[k]
        return [other, a] if s.anchor == "short" else [a, other]
    return "width_not_listed" if all(at is None for _, at in wings) else "leg_not_quoted"


def pick_spread(
    chain: pd.DataFrame,
    listed: pd.DataFrame,
    structure: IndexStructure,
    width: float,
    delta_tol: float,
    room: float | None = None,
) -> list[pd.Series] | str:
    """Leg rows (long before short per vertical) for one expiry, or the skip reason.

    The legs are exactly *width* apart, or with *room* as near to it as the strikes allow.

    *chain* holds the usable quotes (:func:`quoted_marks`), *listed* every raw row, which
    tells an unlisted width (``width_not_listed``) from a missing quote (``leg_not_quoted``).
    """
    legs: list[pd.Series] = []
    for right, wing in _VERTICALS[structure.kind]:
        got = _pick_vertical(chain, listed, right, wing, structure, width, delta_tol, room)
        if isinstance(got, str):
            return got
        legs += got
    if len(legs) == 4 and not legs[1]["strike"] < legs[3]["strike"]:
        return "short_strikes_cross"
    return legs


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------


class _Closed(BaseModel):
    """How the position ended: per leg a (mid, spread) mark, or an intrinsic value."""

    day: dt.date
    reason: str
    spot: float
    values: list[tuple[float, float]]
    settled: bool
    marks: list[float]  # mid P&L in dollars at each close between entry and exit


def _legs_at(picks: Sequence[pd.Series], x: float, cost: CostModel) -> list[TradeLeg]:
    out = []
    for i, p in enumerate(picks):
        side = 1 if i % 2 == 0 else -1  # pick_spread returns long, short per vertical
        mid, spread = float(p["mid"]), float(p["spread"])
        fill = cost.model_copy(update={"slippage_frac": x}).fill(mid, spread, side)
        out.append(
            TradeLeg(
                symbol=str(p["symbol"]),
                right=str(p["right"]),
                strike=float(p["strike"]),
                side=side,
                mid=mid,
                spread=spread,
                fill=fill,
                delta=float(p["delta"]),
                iv=float(p["iv"]),
            )
        )
    return out


def _entry_fees(legs: Sequence[TradeLeg], cost: CostModel) -> float:
    return sum(cost.trade_fees(1, lg.side, lg.fill) for lg in legs)


def _exit_reason(
    cell: Cell,
    rules: BacktestRules | None,
    *,
    entry: dt.date,
    day: dt.date,
    expiry: dt.date,
    entry_net: float,
    pnl: float,
    last: bool,
) -> str | None:
    """Why *cell* closes at *day*'s close; *entry_net* and *pnl* are per share at mid."""
    if cell.exit_rule is None:
        dte = (expiry - day).days
        return cell.exit.reason(target=cell.dte, dte=dte, entry_net=entry_net, pnl=pnl, last=last)
    assert rules is not None  # noqa: S101 - only spec.exit_rules makes such a cell
    state = StructureState(expiration=expiry, entry_credit=-entry_net, pnl=close_point(pnl, day))
    subject = f"{cell.underlying}|{entry}|{cell.strategy}"
    d = rules.decide(cell.exit_rule, RawInputs(structure=state), day, subject=subject)
    return " and ".join(d.decided_by) if d.outcome is Outcome.FIRE else None


def _find_close(
    data: IndexData,
    cell: Cell,
    legs: Sequence[TradeLeg],
    entry: dt.date,
    expiry: dt.date,
    settle_day: dt.date,
    settle_spot: float,
    rules: BacktestRules | None,
) -> _Closed:
    t = cell.underlying
    net = sum(lg.side * lg.mid for lg in legs)
    marks: list[float] = []
    later = sessions_between(entry + dt.timedelta(days=1), settle_day)
    before = [d for d in later if d < settle_day]
    for day in before:
        spot, quotes = data.close(t, day), data.quotes(t, day)
        if spot is None or any(lg.symbol not in quotes for lg in legs):
            marks.append(math.nan)
            continue
        pnl = sum(lg.side * quotes[lg.symbol][0] for lg in legs) - net
        last = day == before[-1]
        reason = _exit_reason(
            cell, rules, entry=entry, day=day, expiry=expiry, entry_net=net, pnl=pnl, last=last
        )
        if reason is not None:
            return _Closed(
                day=day,
                reason=reason,
                spot=spot,
                values=[quotes[lg.symbol] for lg in legs],
                settled=False,
                marks=marks,
            )
        marks.append(pnl * MULT)
    return _Closed(
        day=settle_day,
        reason="expiry",
        spot=settle_spot,
        values=[(intrinsic(lg.right, lg.strike, settle_spot), 0.0) for lg in legs],
        settled=True,
        marks=marks,
    )


def _price(
    legs: Sequence[TradeLeg], end: _Closed, max_loss: float, x: float, cost: CostModel
) -> dict[str, float]:
    """Entry-to-exit dollars for one contract at fill fraction *x*."""
    c = cost.model_copy(update={"slippage_frac": x})
    entry_mid = sum(lg.side * lg.mid for lg in legs)
    entry_net = sum(lg.side * lg.fill for lg in legs)
    exit_mid = exit_net = 0.0
    fees = _entry_fees(legs, c)
    for lg, (mid, spread) in zip(legs, end.values, strict=True):
        px = mid if end.settled else c.fill(mid, spread, -lg.side)
        exit_mid += lg.side * mid
        exit_net += lg.side * px
        if not end.settled or mid > 0:  # an OTM leg at expiry lapses without a trade
            fees += c.trade_fees(1, -lg.side, px)
    pnl_mid = (exit_mid - entry_mid) * MULT
    pnl_net = (exit_net - entry_net) * MULT - fees
    return {
        "entry_net_mid": entry_mid,
        "entry_net": entry_net,
        "exit_net_mid": exit_mid,
        "exit_net": exit_net,
        "fees": fees,
        "pnl_mid": pnl_mid,
        "pnl_net": pnl_net,
        "cost": pnl_mid - pnl_net,
        "max_loss": max_loss,
    }


class _EntryDay:
    """One underlying's entry session: raw rows once, one marked chain per expiry."""

    def __init__(self, data: IndexData, ticker: str, day: dt.date, spec: IndexSpec) -> None:
        self.day, self.spec = day, spec
        self.spread_times = data.spread_times
        self.raw = data.raw_day(ticker, day)
        self.spot = data.close(ticker, day)
        self.rate = data.rate(day)
        self.expiries: list[dt.date] = sorted(set(self.raw["expiration"]))
        self._chains: dict[dt.date, tuple[pd.DataFrame, pd.DataFrame, float] | None] = {}

    def chain(self, exp: dt.date) -> tuple[pd.DataFrame, pd.DataFrame, float] | None:
        """``(usable quotes, listed rows, forward)``; ``None`` without a parity forward."""
        if exp not in self._chains:
            assert self.spot is not None  # noqa: S101 - simulate() skips spot-less days
            rows = self.raw[self.raw["expiration"] == exp]
            t = (exp - self.day).days / 365.0
            fwd = implied_forward(rows, self.spot, self.rate, t)
            if fwd is None:
                self._chains[exp] = None
            else:
                # Pricing off the discounted forward carries dividends without a yield guess.
                marked = quoted_marks(
                    rows,
                    fwd * math.exp(-self.rate * t),
                    r=self.rate,
                    max_spread_pct=self.spec.max_leg_spread_pct,
                    spread_times=self.spread_times,
                )
                self._chains[exp] = (marked, rows, fwd)
        return self._chains[exp]


@dataclass(frozen=True)
class EntryPick:
    """One trade as entered: everything here is known at the entry close."""

    expiration: dt.date
    forward: float
    width: float
    legs: dict[float, list[TradeLeg]]  # per fill level
    risk: dict[float, float]  # max loss in dollars per fill level, entry fees included

    @property
    def worst(self) -> list[TradeLeg]:
        return self.legs[max(self.legs)]


def pick_entry(
    ed: _EntryDay, cell: Cell, spec: IndexSpec, cost: CostModel, *, holdout: bool = False
) -> EntryPick | str:
    """The trade *cell* enters on one day, or the skip reason. Reads that day's quotes only."""
    near = rank_expiries(ed.expiries, ed.day, cell.dte, spec.dte_tol)
    if not near:
        return "no_expiry"
    if spec.expiry == "nearest":
        near = near[:1]
    first: str | None = None
    for exp in near:
        if exp >= HOLDOUT_START and not holdout:
            got: EntryPick | str = "settles_in_holdout"
        else:
            got = _pick_at(ed, exp, cell, spec, cost)
        if isinstance(got, EntryPick):
            return got
        first = first or got
    assert first is not None  # noqa: S101 - near is not empty
    return first


def _pick_at(
    ed: _EntryDay, exp: dt.date, cell: Cell, spec: IndexSpec, cost: CostModel
) -> EntryPick | str:
    got = ed.chain(exp)
    if got is None:
        return "no_forward"
    chain, listed, fwd = got
    spot = ed.spot
    assert spot is not None  # noqa: S101 - simulate() skips spot-less days
    target, room = cell.width, None
    if cell.pct:
        target, room = cell.width * spot, WIDTH_ROOM
        if target < MIN_WIDTH:
            return "width_under_1_dollar"
    picks = pick_spread(chain, listed, cell.structure, target, spec.delta_tol, room)
    if isinstance(picks, str):
        return picks
    pairs = zip(picks[::2], picks[1::2], strict=True)
    width = max(abs(float(a["strike"]) - float(b["strike"])) for a, b in pairs)

    worst = _legs_at(picks, max(spec.fills), cost)
    net = sum(lg.side * lg.fill for lg in worst)
    if (net >= 0) if cell.structure.kind in CREDIT_KINDS else not 0 < net < width:
        return "bad_net_price"
    legs_x = {x: _legs_at(picks, x, cost) for x in spec.fills}
    risk: dict[float, float] = {}
    for x, legs in legs_x.items():
        ml = max_loss(legs, cell.underlying, exp)
        if ml is None:  # pragma: no cover - every supported kind is defined-risk
            msg = f"{cell.strategy}: legs are not defined-risk"
            raise ValueError(msg)
        risk[x] = ml + _entry_fees(legs, cost)
    if min(risk.values()) <= 0:
        return "bad_net_price"
    if spec.max_loss_cap is not None and max(risk.values()) > spec.max_loss_cap:
        return "over_max_loss_cap"
    return EntryPick(expiration=exp, forward=fwd, width=width, legs=legs_x, risk=risk)


def _simulate_entry(
    data: IndexData,
    ed: _EntryDay,
    cell: Cell,
    spec: IndexSpec,
    cost: CostModel,
    rules: BacktestRules | None,
) -> list[dict[str, Any]] | str:
    """Trade rows (one per fill level) for one cell on one entry day, or the skip reason."""
    t, day, spot = cell.underlying, ed.day, ed.spot
    assert spot is not None  # noqa: S101 - simulate() skips spot-less days
    pick = pick_entry(ed, cell, spec, cost, holdout=data.holdout)
    if isinstance(pick, str):
        return pick
    exp, worst, risk = pick.expiration, pick.worst, pick.risk

    settle_day = sessions_between(exp - dt.timedelta(days=7), exp)[-1]
    settle_spot = data.close(t, settle_day)
    if settle_spot is None:
        return "no_settlement_close"
    end = _find_close(data, cell, worst, day, exp, settle_day, settle_spot, rules)

    delta = sum(lg.side * lg.delta for lg in worst)
    shares = delta * MULT
    years = (end.day - day).days / 365.0
    div = data.dividends(t, day, end.day)
    spy0, spy1 = data.close("SPY", day), data.close("SPY", end.day)
    if spy0 is None or spy1 is None:
        return "no_spy_close"
    spy_total = spy1 - spy0 + data.dividends("SPY", day, end.day)
    base = {
        "trade_id": f"{t}|{day}|{cell.strategy}",
        "underlying": t,
        "strategy": cell.strategy,
        "width": pick.width,
        "entry_date": day,
        "expiration": exp,
        "dte": (exp - day).days,
        "exit_date": end.day,
        "exit_reason": end.reason,
        "unmarked_sessions": sum(math.isnan(m) for m in end.marks),
        "marks": end.marks,
        "legs": " ".join(f"{'+' if lg.side > 0 else '-'}{lg.symbol}" for lg in worst),
        "spot_entry": spot,
        "spot_exit": end.spot,
        "forward": pick.forward,
        "rate": ed.rate,
        "entry_delta": delta,
    }
    rows = []
    for x, legs in pick.legs.items():
        p = _price(legs, end, risk[x], x, cost)
        move = end.spot - spot
        p["pnl_delta_adj"] = p["pnl_net"] - shares * move
        p["pnl_carry_adj"] = p["pnl_net"] - shares * (move + div - spot * ed.rate * years)
        p["bench_spy"] = shares * spot / spy0 * spy_total
        p["bench_tbill"] = risk[x] * ed.rate * years
        rows.append({**base, "x": x, **p})
    return rows


def simulate(
    data: IndexData,
    spec: IndexSpec,
    entries: Sequence[dt.date],
    *,
    cost: CostModel,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Every cell on every entry day: ``(trades, skips)``.

    ``trades`` has one row per trade and fill level; ``skips`` counts, per cell, the entry
    days without a trade by reason. Entries plus skips always equal the entry days.
    """
    if entries:
        check_entry_window(min(entries), max(entries), years=data.years)
    rows: list[dict[str, Any]] = []
    skips: Counter[tuple[str, str, str]] = Counter()
    cells = spec.cells()
    rules = BacktestRules(spec.exit_rules) if spec.exit_rules else None
    for ticker in spec.underlyings:
        mine = [c for c in cells if c.underlying == ticker]
        for day in entries:
            ed = _EntryDay(data, ticker, day, spec)
            for c in mine:
                got: list[dict[str, Any]] | str
                if ed.raw.empty:
                    got = "no_option_data"
                elif ed.spot is None:
                    got = "no_spot"
                else:
                    got = _simulate_entry(data, ed, c, spec, cost, rules)
                if isinstance(got, str):
                    skips[ticker, c.strategy, got] += 1
                else:
                    rows += got
        log.info("index_study.simulated", ticker=ticker, entries=len(entries), cells=len(mine))
    skipped = [
        {"underlying": u, "strategy": s, "reason": r, "n": n}
        for (u, s, r), n in sorted(skips.items())
    ]
    return pd.DataFrame(rows), pd.DataFrame(
        skipped, columns=["underlying", "strategy", "reason", "n"]
    )
