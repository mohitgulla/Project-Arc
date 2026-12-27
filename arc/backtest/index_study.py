"""Index-track study harness (card E30.2, PLAN D146): fixed-dollar-width SPY/QQQ/IWM spreads.

What the E7.x backtests lack for the index question, on top of their quoted marks
(:func:`arc.backtest.marks.quoted_marks`), :class:`~arc.backtest.costs.CostModel` and
holdout discipline. It simulates and measures; it gives no verdict.

* **Entries**: the first exchange session of each ISO week, at the closing NBBO.
* **Expiry**: the listed expiry nearest the DTE target (within ``dte_tol``; tie: earlier).
* **Width**: exact dollars. The anchor is the quoted strike nearest the target |delta|
  whose wing sits *exactly* ``width`` away; no other width is substituted.
* **Fills**: every spec'd fraction x of the quoted spread per leg, plus fees. Which trades
  are taken never depends on x: the credit/debit and ``max_loss_cap`` checks use the
  largest x, so the fill levels compare the same trades.
* **Settlement**: raw close of the last session on/before expiry. ITM legs pay closing
  fees but no spread; early assignment and pin risk are ignored.
* **Early exits**: each :class:`ExitPolicy` in the spec is its own cell; the default holds
  to expiry. A policy sees each later session's closing mids and fills at that same close. A
  session where any leg lacks a two-sided quote is not marked (counted, never filled in).
* **Exit rules** (optional, E30.5): same as a policy, but the live evaluator
  (:func:`arc.rules.evaluate.decide`) decides at each close. Credit structures only.
* **Entry rules** (optional, :mod:`arc.backtest.index_entry`): each rule adds one filtered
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

**Holdout guard** (D146). Data from 2024-01-01 on is not opened without ``holdout=True``:
not as an entry, a mark or a settlement. A dev entry that would expire in 2024 is
therefore skipped and counted (``settles_in_holdout``).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from arc.backtest.engine import MULT, TradeLeg, _intrinsic, _max_loss
from arc.backtest.market_index import index_path, read_index_closes
from arc.backtest.marks import RateCurve, quoted_marks
from arc.backtest.sim import quote_marks
from arc.backtest.strategies import CREDIT_KINDS, SINGLE_KINDS, StrategyKind
from arc.backtest.study import StudyRefusedError
from arc.backtest.underlying import UnderlyingStore
from arc.data.history.store import ParquetHistoryStore
from arc.experiments.models import document_hash
from arc.rules.adapters import BacktestRules
from arc.rules.evaluate import Outcome
from arc.rules.inputs import RawInputs, StructureState, close_point
from arc.rules.models import RuleBook  # noqa: TC001 - pydantic resolves it at runtime
from arc.utils.calendar import sessions_between
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from arc.backtest.costs import CostModel

log = structlog.get_logger()

__all__ = [
    "HOLDOUT_START",
    "Cell",
    "ExitPolicy",
    "IndexData",
    "IndexSpec",
    "IndexStructure",
    "check_entry_window",
    "implied_forward",
    "read_index_spec",
    "pick_expiry",
    "pick_spread",
    "simulate",
    "spec_hash",
    "weekly_entries",
]

_FORBID = ConfigDict(extra="forbid", frozen=True)

#: D146: fixed in code, not a spec field, so no spec can move it.
HOLDOUT_START = dt.date(2024, 1, 1)
PROVIDER = "thetadata"
DIVIDENDS_FILE = Path("rates") / "dividends.json"
#: A T-bill quote older than this many days before the entry means the series has a hole.
MAX_RATE_AGE_DAYS = 10
MAX_FORWARD_GAP = 0.05
#: Sessions of quotes kept in memory: more than the longest hold (45 + 7 calendar days).
QUOTE_CACHE_DAYS = 64

Underlying = Literal["SPY", "QQQ", "IWM"]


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

    @model_validator(mode="after")
    def _named(self) -> ExitPolicy:
        if (self.name == "hold") != (self.take_profit is None and not self.exit_dte):
            msg = "'hold' is the policy without limits, and only that one"
            raise ValueError(msg)
        return self

    def reason(self, *, target: int, dte: int, entry_net: float, pnl: float) -> str | None:
        """*entry_net* and *pnl* are per share at mid; quotes are in cents, so ties happen."""
        if self.take_profit is not None and pnl >= self.take_profit * abs(entry_net) - 1e-9:
            return "take_profit"
        if self.exit_dte and dte <= self.exit_dte[target]:
            return "exit_dte"
        return None


#: What an exit rule may read here: nothing else is simulated after the entry.
EXIT_RULE_INPUTS = frozenset({"structure_pnl_pct_credit", "dte"})


class Cell(BaseModel):
    """One simulated combination on one underlying. ``exit_rule`` replaces ``exit``."""

    model_config = _FORBID

    underlying: str
    structure: IndexStructure
    width: float
    dte: int
    exit: ExitPolicy = ExitPolicy()
    exit_rule: str | None = None

    @property
    def strategy(self) -> str:
        s = self.structure
        side = "" if s.anchor == "short" else "L"
        name = self.exit_rule or self.exit.name
        tail = "" if name == "hold" else f"_{name}"
        return f"{s.kind}_{side}d{s.delta * 100:g}_w{self.width:g}_dte{self.dte}{tail}"


class IndexSpec(BaseModel):
    """``config/index_studies/<name>.yaml``; hash-locked by :func:`spec_hash`."""

    model_config = _FORBID

    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]*$")
    question: str = Field(..., min_length=1)
    underlyings: list[Underlying] = Field(..., min_length=1)
    structures: list[IndexStructure] = Field(..., min_length=1)
    widths: list[float] = Field(default_factory=lambda: [5.0], min_length=1)
    dte_targets: list[int] = Field(default_factory=lambda: [14, 30, 45], min_length=1)
    exits: list[ExitPolicy] = Field(default_factory=lambda: [ExitPolicy()], min_length=1)
    entry_rules: RuleBook | None = Field(
        None, description="Each rule is tested as a filter on every cell (E30.4)"
    )
    exit_rules: RuleBook | None = Field(
        None, description="Each rule is one more exit, next to ``exits`` (E30.5)"
    )
    dte_tol: int = Field(7, ge=0)
    delta_tol: float = Field(0.05, gt=0.0)
    fills: list[float] = Field(default_factory=lambda: [0.25, 0.5], min_length=1)
    max_leg_spread_pct: float = Field(0.35, gt=0.0, description="Per leg, spread / mid")
    max_loss_cap: float | None = Field(500.0, gt=0.0, description="$ per contract (live cap)")
    dev_start: dt.date = dt.date(2020, 1, 1)
    dev_end: dt.date = dt.date(2023, 12, 31)
    holdout_end: dt.date | None = Field(None, description="None = last settled session")
    ci: float = Field(0.90, gt=0.0, lt=1.0)
    resamples: int = Field(50_000, ge=100)
    block_months: int = Field(1, ge=1, description="Consecutive entry months per block")
    seed: int = 7
    prior_cells: int = Field(
        0, ge=0, description="Cells already viewed in earlier runs, added to the correction"
    )
    min_trades: int | None = Field(
        None, ge=1, description="Pass rule: a cell with fewer trades cannot pass (E30.9)"
    )

    @field_validator("underlyings", "widths", "dte_targets", "fills", "structures")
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

    def cells(self) -> list[Cell]:
        exits: list[dict[str, Any]] = [{"exit": p} for p in self.exits]
        exits += [{"exit_rule": n} for n in (self.exit_rules.rules if self.exit_rules else ())]
        return [
            Cell(underlying=u, structure=s, width=w, dte=d, **e)
            for u in self.underlyings
            for s in self.structures
            for w in self.widths
            for d in self.dte_targets
            for e in exits
        ]


def read_index_spec(path: Path | str) -> IndexSpec:
    return IndexSpec.model_validate(safe_load(Path(path).read_text()))


def spec_hash(spec: IndexSpec) -> str:
    doc = spec.model_dump(mode="json", by_alias=True)
    # Fields added later are left out when unset, so older specs keep their hash.
    for key in ("entry_rules", "exit_rules", "min_trades"):
        if doc[key] is None:
            del doc[key]
    return document_hash(doc)


# ---------------------------------------------------------------------------
# Holdout guard + data
# ---------------------------------------------------------------------------


def check_entry_window(start: dt.date, end: dt.date, *, holdout: bool) -> None:
    """Refuse a dev window that reaches 2024, or a holdout window that starts before it."""
    if not holdout and end >= HOLDOUT_START:
        msg = f"entries up to {end} need the holdout flag: {HOLDOUT_START} on is locked (D146)"
        raise StudyRefusedError(msg)
    if holdout and start < HOLDOUT_START:
        msg = f"a holdout window starts on or after {HOLDOUT_START}, got {start}"
        raise StudyRefusedError(msg)


class IndexData:
    """Read-only inputs under one data dir; without *holdout* it never serves 2024+."""

    def __init__(self, data_dir: Path | str, *, holdout: bool = False) -> None:
        self.data_dir = Path(data_dir)
        self.holdout = holdout
        self.store = ParquetHistoryStore(self.data_dir)
        self._underlying = UnderlyingStore(self.data_dir)
        self._closes: dict[str, pd.Series] = {}
        self._hashes: dict[str, str] = {}
        self.quotes = lru_cache(maxsize=QUOTE_CACHE_DAYS)(self._quotes)
        self.rates = RateCurve.load(self.data_dir, flat=0.0, source="treasury")
        div = self.data_dir / DIVIDENDS_FILE
        if self.rates.series is None or not div.is_file():
            msg = (
                f"{self.data_dir}/rates needs treasury_3m.parquet and dividends.json: "
                "run scripts/fetch_index_inputs.py"
            )
            raise FileNotFoundError(msg)
        self._dividends: dict[str, Any] = json.loads(div.read_text())
        self._note(div)
        self._note(self.data_dir / "rates" / "treasury_3m.parquet")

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

    def raw_day(self, ticker: str, day: dt.date) -> pd.DataFrame:
        self._guard(day)
        path = self.store.path_for(PROVIDER, ticker, day)
        if path.is_file():
            self._note(path)
        return self.store.read(PROVIDER, ticker, day, day)

    def _quotes(self, ticker: str, day: dt.date) -> dict[str, tuple[float, float]]:
        """Symbol -> ``(mid, spread)`` of every two-sided closing quote; cached as ``quotes``."""
        marks = quote_marks(self.raw_day(ticker, day), self.closes(ticker), dte_max=10_000)
        if day not in marks:
            return {}
        m = marks[day]
        pairs = zip(m["mid"].astype(float), m["spread"].astype(float), strict=True)
        return dict(zip(m["symbol"], pairs, strict=True))

    def closes(self, ticker: str) -> pd.Series:
        if ticker not in self._closes:
            s = self._underlying.read(ticker).dropna()
            if s.empty:
                msg = f"no underlying closes for {ticker} in {self.data_dir}"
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

    def dividends(self, ticker: str, after: dt.date, through: dt.date) -> float:
        """Cash dividends per share with an ex-date in ``(after, through]``."""
        self._guard(through)
        d = self._dividends.get(ticker)
        if d is None or not (d["from"] <= after.isoformat() and through.isoformat() <= d["to"]):
            msg = f"dividends.json does not cover {ticker} {after} -> {through}"
            raise ValueError(msg)
        return sum(a for ex, a in d["rows"] if after.isoformat() < ex <= through.isoformat())


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def weekly_entries(start: dt.date, end: dt.date) -> list[dt.date]:
    """The first exchange session of each ISO week, kept when it falls in [start, end]."""
    first: dict[tuple[int, int], dt.date] = {}
    for d in sessions_between(start - dt.timedelta(days=7), end):
        iso = d.isocalendar()
        first.setdefault((iso.year, iso.week), d)
    return [d for d in first.values() if d >= start]


def pick_expiry(expiries: Iterable[dt.date], day: dt.date, target: int, tol: int) -> dt.date | None:
    """The expiry nearest *target* calendar days out, within *tol*; a tie takes the earlier."""
    ok = [e for e in set(expiries) if e > day and abs((e - day).days - target) <= tol]
    return min(ok, key=lambda e: (abs((e - day).days - target), e), default=None)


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
    step = wing * width if s.anchor == "short" else -wing * width
    for _, k in anchors:
        other = rows.get(round(k + step, 3))
        if other is None or (s.anchor == "long" and not bool(other["sellable"])):
            continue
        a = rows[k]
        return [other, a] if s.anchor == "short" else [a, other]
    strikes = {round(float(k), 3) for k in listed["strike"][listed["right"].astype(str) == right]}
    if any(round(k + step, 3) in strikes for _, k in anchors):
        return "leg_not_quoted"
    return "width_not_listed"


def pick_spread(
    chain: pd.DataFrame,
    listed: pd.DataFrame,
    structure: IndexStructure,
    width: float,
    delta_tol: float,
) -> list[pd.Series] | str:
    """Leg rows (long before short per vertical) for one expiry, or the skip reason.

    *chain* holds the usable quotes (:func:`quoted_marks`), *listed* every raw row, which
    tells an unlisted width (``width_not_listed``) from a missing quote (``leg_not_quoted``).
    """
    legs: list[pd.Series] = []
    for right, wing in _VERTICALS[structure.kind]:
        got = _pick_vertical(chain, listed, right, wing, structure, width, delta_tol)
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
) -> str | None:
    """Why *cell* closes at *day*'s close; *entry_net* and *pnl* are per share at mid."""
    if cell.exit_rule is None:
        dte = (expiry - day).days
        return cell.exit.reason(target=cell.dte, dte=dte, entry_net=entry_net, pnl=pnl)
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
    for day in sessions_between(entry + dt.timedelta(days=1), settle_day):
        if day >= settle_day:
            break
        spot, quotes = data.close(t, day), data.quotes(t, day)
        if spot is None or any(lg.symbol not in quotes for lg in legs):
            marks.append(math.nan)
            continue
        pnl = sum(lg.side * quotes[lg.symbol][0] for lg in legs) - net
        reason = _exit_reason(
            cell, rules, entry=entry, day=day, expiry=expiry, entry_net=net, pnl=pnl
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
        values=[(_intrinsic(lg.right, lg.strike, settle_spot), 0.0) for lg in legs],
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
                marked, _ = quoted_marks(
                    rows,
                    fwd * math.exp(-self.rate * t),
                    r=self.rate,
                    max_spread_pct=self.spec.max_leg_spread_pct,
                )
                self._chains[exp] = (marked, rows, fwd)
        return self._chains[exp]


def _simulate_entry(
    data: IndexData,
    ed: _EntryDay,
    cell: Cell,
    spec: IndexSpec,
    cost: CostModel,
    rules: BacktestRules | None,
) -> list[dict[str, Any]] | str:
    """Trade rows (one per fill level) for one cell on one entry day, or the skip reason."""
    t, day = cell.underlying, ed.day
    exp = pick_expiry(ed.expiries, day, cell.dte, spec.dte_tol)
    if exp is None:
        return "no_expiry"
    if exp >= HOLDOUT_START and not data.holdout:
        return "settles_in_holdout"
    got = ed.chain(exp)
    if got is None:
        return "no_forward"
    chain, listed, fwd = got
    picks = pick_spread(chain, listed, cell.structure, cell.width, spec.delta_tol)
    if isinstance(picks, str):
        return picks

    worst = _legs_at(picks, max(spec.fills), cost)
    net = sum(lg.side * lg.fill for lg in worst)
    if (net >= 0) if cell.structure.kind in CREDIT_KINDS else not 0 < net < cell.width:
        return "bad_net_price"
    legs_x = {x: _legs_at(picks, x, cost) for x in spec.fills}
    risk: dict[float, float] = {}
    for x, legs in legs_x.items():
        ml = _max_loss(legs, t, exp)
        if ml is None:  # pragma: no cover - every supported kind is defined-risk
            msg = f"{cell.strategy}: legs are not defined-risk"
            raise ValueError(msg)
        risk[x] = ml + _entry_fees(legs, cost)
    if min(risk.values()) <= 0:
        return "bad_net_price"
    if spec.max_loss_cap is not None and max(risk.values()) > spec.max_loss_cap:
        return "over_max_loss_cap"

    settle_day = sessions_between(exp - dt.timedelta(days=7), exp)[-1]
    settle_spot = data.close(t, settle_day)
    if settle_spot is None:
        return "no_settlement_close"
    spot = ed.spot
    assert spot is not None  # noqa: S101 - simulate() skips spot-less days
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
        "width": cell.width,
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
        "forward": fwd,
        "rate": ed.rate,
        "entry_delta": delta,
    }
    rows = []
    for x, legs in legs_x.items():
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
        check_entry_window(min(entries), max(entries), holdout=data.holdout)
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
