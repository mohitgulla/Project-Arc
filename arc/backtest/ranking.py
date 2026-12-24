"""Ranking backtest (PLAN D25; card E7.5): which candidate should the scanner pick?

The only variable between runs is the **ranker** (:mod:`arc.scanner.rank`). For
each ticker and each daily decision session the same *menu* of candidate
structures is built once; every ranker then picks its top-1 from that menu
(after the same hard filters), and the picked trades go through the same
sizing (D18), cost model (``config/costs.yaml``), exit policy
(``config/exits.yaml``, E2.4 relaxed stops) and simulated portfolio caps.

No look-ahead
-------------
:func:`build_menu` sees only the session's EOD chain and the underlying's closes
up to and including that session (it truncates the series it is given). ATM IV
comes from that chain; the realised-vol forecast is mean(HV20, HV60) of those
closes, the same forecast the live pipeline passes to the exit model. Future
sessions are only read by :func:`simulate_outcome`, which plays a trade that has
already been chosen forward to its exit.

Menu
----
Per account profile (``config/ranking.yaml`` → ``backtest.menus``): each strategy
kind × anchor |Δ| in the profile's list, on the one expiration nearest the middle
of the profile's DTE window (:class:`arc.backtest.strategies.StrategySpec`), every
leg with session volume ≥ ``min_volume``. E7.5b: ``expiry_mode: all`` on a menu
spec builds it on every expiration in the window (the live scanner's shape); the
default ``nearest`` keeps the E7.5 numbers reproducible. Each candidate gets the scanner-style
``ev_proxy`` (flat ATM-IV BSM value after entry costs) and the E2.4 managed-exit
Monte Carlo (Net EV, PoP, expected days held, ``rorc_day``, ``vrp``). With
``backtest.direction_tilt`` > 0 a directional candidate also gets the managed model
under the stance-tilted drift (D79), read only by the ``*_tilted`` rankers; the
stance is the session's trend label, known at its close.

Portfolio
---------
Sessions are processed in date order; on each session positions whose exit date
has come are closed first, then tickers are visited in a fixed order. Contracts =
D18 ``min(suggestion, floor(cap × equity / max loss))`` (cap: the D116 tier of the held
book) with no Risk
persona, so the suggestion is the cap. The pure gate rules
:func:`arc.gate.rules.check_per_underlying` and
:func:`arc.gate.rules.check_max_open_positions` are applied, and a cash-settled
profile must fit the debit (+ fees) in cash not already tied up in open debits.
Equity is marked to market daily at mid.
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator

from arc.account_profiles import BuyingPower, load_account_profiles
from arc.backtest.data import DataSettings
from arc.backtest.engine import (
    MULT,
    STRUCTURE_KIND,
    Trade,
    close_early,
    open_trade,
    settle,
)
from arc.backtest.entry_filter import EntryFilterRule
from arc.backtest.marks import (  # E7.10: moved to arc.backtest.marks, re-exported here
    clean_chains,
    remark_chains,
    smile_deviation,
    smile_marks,
)
from arc.backtest.menucache import MenuCache, MenuCacheContext, config_hash, frame_hash
from arc.backtest.ml_config import MlFilter, MlRanker, MlSize, ml_versions_ok
from arc.backtest.regime import BacktestRegimeModel, regime_labels
from arc.backtest.sim_config import SimSettings
from arc.backtest.strategies import (
    CREDIT_KINDS,
    ExpiryMode,
    LegPick,
    StrategyKind,
    StrategySpec,
    WingFit,
    pick_expirations,
    select_legs,
)
from arc.backtest.universe import UniverseConfig
from arc.exits.model import model_exits, realized_vol_forecast
from arc.exits.policy import ExitReason, check_rules, resolve_rules
from arc.features.technicals import AntiChaseRule
from arc.gate.caps import alloc_pct_for
from arc.gate.inputs import AccountSnapshot, Portfolio, Position
from arc.gate.rules import Derived, check_max_open_positions, check_per_underlying
from arc.models import Leg, LegIntent, StructureKind
from arc.pricing.bs import OptionKind, price_vectorized
from arc.scanner.be_atr import BE_ATR_MAX, BE_ATR_MIN, ScannerFilters
from arc.scanner.rank import (
    Ranker,
    RankFilters,
    RankingConfig,
    RankInputs,
    applicable,
    incumbent_for,
    rank,
    stance_sign,
    tilted_drift,
)
from arc.sizing import size_contracts
from arc.structures import analyze, format_occ
from arc.utils.calendar import ET
from arc.utils.yamlload import safe_load
from arc.utils.yamlpatch import deep_merge, overlay_body

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from arc.backtest.costs import CostModel
    from arc.config import ArcSettings
    from arc.exits.policy import ExitConfig, ExitModelConfig

log = structlog.get_logger()

__all__ = [
    "BacktestSettings",
    "Candidate",
    "DecisionRule",
    "MenuSpec",
    "Outcome",
    "RankRun",
    "RankingFile",
    "atm_iv",
    "block_bootstrap_ci",
    "build_menu",
    "build_menus",
    "build_menus_by_kind",
    "challenge",
    "clean_chains",
    "decide",
    "kind_costs",
    "load_ranking_file",
    "remark_chains",
    "slippage_from_scorecard",
    "smile_deviation",
    "smile_marks",
    "run_portfolio",
    "simulate_outcome",
    "summarize",
]

DEFAULT_RANKING_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "ranking.yaml"
_FORBID = ConfigDict(extra="forbid", frozen=True)
_HV_SHORT = 20
_HV_LONG = 60
_TRADING_DAYS = 252.0


# ---------------------------------------------------------------------------
# Config (config/ranking.yaml)
# ---------------------------------------------------------------------------


class MenuSpec(BaseModel):
    """Which structures one account profile's menu offers each session."""

    model_config = _FORBID

    kinds: list[StrategyKind]
    deltas: list[float] = Field(..., min_length=1, description="Anchor |Δ| values tried")
    width_pct: float = Field(0.02, gt=0.0, description="Vertical width as a fraction of spot")
    delta_tol: float = Field(0.04, ge=0.0)
    min_volume: float = Field(1.0, ge=0.0)
    expiry_mode: ExpiryMode = Field(
        ExpiryMode.NEAREST,
        description="nearest = one expiration nearest the window middle (E7.5); all = every "
        "expiration in the DTE window, like the live scanner (E7.5b)",
    )
    max_expiries_per_sleeve: int | None = Field(
        None,
        ge=1,
        description="E7.19 (D125): with expiry_mode all, at most this many expirations per "
        "DTE window (one sleeve): the ones nearest the window's low end, middle and high end "
        "for 3 (arc.backtest.strategies.capped_expirations); None = every expiration",
    )
    # D131 (E28.1): the live pct_spot credit wing + credit/width floor (credit kinds only;
    # defaults = the pre-D131 sim). See StrategySpec.
    wing_fit: WingFit = "nearest"
    wing_cap: float | None = Field(None, gt=0.0)
    min_credit_width: float = Field(0.0, ge=0.0, le=0.40)
    wing_dollars: float | None = Field(None, gt=0.0, description="E28.6: dollars wing mode")

    def specs(
        self, dte_min: int, dte_max: int, exit_block: str | None = None
    ) -> list[StrategySpec]:
        return [
            StrategySpec(
                kind=k,
                dte_min=dte_min,
                dte_max=dte_max,
                delta=d,
                delta_tol=self.delta_tol,
                width_pct=self.width_pct,
                min_volume=self.min_volume,
                expiry_mode=self.expiry_mode,
                max_expiries=self.max_expiries_per_sleeve,
                exit_block=exit_block,
                wing_fit=self.wing_fit,
                wing_cap=self.wing_cap,
                min_credit_width=self.min_credit_width,
                wing_dollars=self.wing_dollars,
            )
            for k in self.kinds
            for d in self.deltas
        ]


class CreditWings(BaseModel):
    """``backtest.credit_wings`` (E28.6, D131): the E28.1 wing rule for a study arm.

    Applied by :meth:`BacktestSettings.specs_for` to every menu block that offers a
    credit kind (``bull_put`` / ``bear_call`` / ``iron_condor``); ``None`` fields keep
    the block as written in ``backtest.menus`` (the shipped D131 rule on margin: 5 %
    widest fit to $3,750, floor 0.10), so the base config is unchanged and an arm is
    one line, e.g. ``credit_wings: {min_credit_width: 0.20}``. A changed field changes
    the menu-cache key (the arm rebuilds its credit menus).
    """

    model_config = _FORBID

    mode: Literal["pct_spot", "pct_nearest", "dollars"] | None = Field(
        None,
        description="pct_spot = the widest gap <= pct x spot whose 1-lot max loss fits cap "
        "(live D131, scanner_wing_mode pct_spot); pct_nearest = the strike nearest pct x "
        "spot, within [0.5, 2]x, no cap fit (the pre-D131 sim menu); dollars = the strike "
        "nearest `dollars` beyond the short (the live rollback scanner_wing_mode dollars)",
    )
    pct: float | None = Field(None, ge=0.01, le=0.10, description="pct modes: share of spot")
    dollars: float | None = Field(
        None, gt=0.0, description="dollars mode: wing width ($; None = the live $5)"
    )
    cap: float | None = Field(
        None, gt=0.0, description="pct_spot: 1-contract max-loss cap ($); None = as written"
    )
    min_credit_width: float | None = Field(None, ge=0.0, le=0.40, description="Floor (0 = off)")

    def apply(self, m: MenuSpec) -> MenuSpec:
        """*m* with the set fields applied when it offers a credit kind (else *m*)."""
        if not any(k in CREDIT_KINDS for k in m.kinds):
            return m
        upd: dict[str, Any] = {}
        if self.mode == "dollars":
            upd["wing_dollars"] = self.dollars if self.dollars is not None else 5.0
        elif self.mode == "pct_nearest":
            upd |= {"wing_fit": "nearest", "wing_cap": None, "wing_dollars": None}
        elif self.mode == "pct_spot":
            upd |= {"wing_fit": "widest", "wing_dollars": None}
        if self.pct is not None:
            upd["width_pct"] = self.pct
        if self.cap is not None:
            upd["wing_cap"] = self.cap
        if self.min_credit_width is not None:
            upd["min_credit_width"] = self.min_credit_width
        return m.model_copy(update=upd) if upd else m


class BootstrapSpec(BaseModel):
    model_config = _FORBID

    resamples: int = Field(2000, ge=100)
    block_days: int = Field(20, ge=1, description="Moving-block length in sessions")
    ci: float = Field(0.90, gt=0.0, lt=1.0)
    seed: int = 7


class DecisionRule(BaseModel):
    """D25 switch rule, fixed before the run."""

    model_config = _FORBID

    min_subperiod_wins: int = Field(2, ge=1, description="Sub-periods won on P&L and max DD")
    subperiods: list[str] = Field(
        default_factory=lambda: ["bear", "sideways", "bull"],
        description="Trend-regime labels at entry (E4.3 rule)",
    )

    def text(self, ci: float) -> str:
        return (
            f"Switch the default to a challenger only if it beats the incumbent on net P&L "
            f"(higher) **and** max drawdown (not larger) in ≥ {self.min_subperiod_wins} of "
            f"{len(self.subperiods)} sub-periods ({', '.join(self.subperiods)} trend regime at "
            f"entry), **and** the {ci:.0%} block-bootstrap CI of its daily P&L difference vs the "
            f"incumbent excludes 0 (lower bound > 0). Otherwise keep the incumbent and report "
            f"the closest challenger."
        )


class BacktestSettings(BaseModel):
    model_config = _FORBID

    starting_equity: float = Field(100_000.0, gt=0.0)
    risk_free_rate: float = 0.045
    n_paths: int = Field(5000, ge=100, description="Managed-exit MC paths per candidate")
    max_leg_iv_dev: float | None = Field(
        0.15,
        gt=0.0,
        description="Drop a candidate when a leg's IV is off the median IV of its neighbouring "
        "strikes by more than this fraction (stale trade-close filter); None = off",
    )
    smile_window: int = Field(5, ge=3, description="Strikes in the centred neighbour window")
    marks: Literal["smile", "close"] = Field(
        "smile",
        description="smile = price every leg off a same-session fitted IV smile (default); "
        "close = raw last-trade closes",
    )
    stance: Literal["none", "trend"] = Field(
        "trend",
        description="none = every profile structure is on every menu; trend = a deterministic "
        "Research proxy: the 20-session trend label at the decision close (bull/bear/sideways) "
        "picks the profile's stance_strategies (bullish/bearish/neutral)",
    )
    slippage_grid: list[float] = Field(default_factory=lambda: [0.0, 0.25, 0.5])
    tickers: list[str] = Field(default_factory=lambda: ["SPY", "QQQ"])
    bootstrap: BootstrapSpec = Field(default_factory=lambda: BootstrapSpec())
    decision: DecisionRule = Field(default_factory=lambda: DecisionRule())
    menus: dict[str, list[MenuSpec]]
    # -- E7.5a experiment knobs (all default off: the E7.5 primary run is unchanged) --
    dte_windows: dict[str, tuple[int, int]] = Field(
        default_factory=dict,
        description="profile -> (dte_min, dte_max) entry window override (else the "
        "account profile's window). Experiment (b): shorter DTE with the D19 exits.",
    )
    stance_menus: dict[str, dict[str, list[StrategyKind]]] = Field(
        default_factory=dict,
        description="profile -> trend label (bull/bear/sideways) -> structures allowed "
        "(replaces the account profile's stance_strategies for stance=trend; a label "
        "missing here = no trade). Experiment (a): regime-conditional menu.",
    )
    direction_tilt: float = Field(
        0.0,
        ge=0.0,
        le=0.5,
        description="E7.5b (D79): the *_tilted rankers' drift, a fraction of a 1-sigma move "
        "over the expected hold in the trend stance's direction (0 = tilted == untilted)",
    )
    slippage_by_kind: dict[StructureKind, float] = Field(
        default_factory=dict,
        description="structure kind -> measured slippage x (mid +/- x*spread), e.g. from "
        "the E7.3 scorecard; replaces costs.yaml slippage_frac for that kind in the base "
        "run (the slippage_grid sensitivity rows keep their x).",
    )

    # -- E17.3 (D77): regime labels for the stance menu and the sub-period split --
    regime_model: Literal["v1", "v2"] = Field(
        "v1",
        description="Trend/vol labels for the stance proxy, the sub-period split and the "
        "trade rows: v1 = +/-5% 20-session return + fixed 12%/20% vol buckets (the E7.5 "
        "run); v2 = the live D77 labeller (vol-scaled trend z, per-ticker rv20 percentile)",
    )
    vol_gate: dict[str, dict[StrategyKind, list[Literal["low", "mid", "high"]]]] = Field(
        default_factory=dict,
        description="profile -> structure -> vol labels it may open in (after the stance "
        "menu; a structure not listed is ungated). E17.3 variant: margin iron_condor in "
        "low|mid vol only.",
    )

    # -- E16.3 (D76/D78): the anti-chase entry filter (default none: E7.5 run unchanged) --
    entry_filter: Literal["none", "anti_chase", "anti_chase_vwap"] = Field(
        "none",
        description="none = no entry filter; anti_chase = drop directional long-premium "
        "candidates on days their stance is stretched (arc.backtest.entry_filter, daily "
        "bars <= the decision day); anti_chase_vwap = also the close-vs-bar-VWAP stretch",
    )
    anti_chase: AntiChaseRule = Field(
        default_factory=lambda: AntiChaseRule(),
        description="Thresholds of the filter (defaults = the live D78 rule)",
    )
    entry_filter_rule: EntryFilterRule = Field(
        default_factory=lambda: EntryFilterRule(),
        description="E16.3 recommend-the-experiment rule, fixed before the run",
    )
    # -- E16.5 (D76): breakeven realism (default None: the E7.5 run unchanged) --
    max_be_atr: float | None = Field(
        None,
        ge=BE_ATR_MIN,
        le=BE_ATR_MAX,
        description="Drop debit candidates whose directional breakeven is more than this "
        "many ATR14 x sqrt(DTE) from the decision close (ATR14 from daily OHLC <= the "
        "decision day), before any ranker picks; None = off",
    )
    # -- E7.20 (D125): E7.18's spread-to-premium cap, backtest-only (default off) --
    max_spread_premium: float | None = Field(
        None,
        gt=0.0,
        le=5.0,
        description="Drop candidates whose quoted spread is more than this fraction of "
        "the structure's net mid premium (sum of leg spreads / |net mid|), before any "
        "ranker picks, so the next-ranked candidate refills the slot; None = off",
    )
    # -- E7.7 (D84): the point-in-time backtest universe (`arc history universe build`) --
    universe: UniverseConfig = Field(
        default_factory=lambda: UniverseConfig(),
        description="Point-in-time pull list: exactly target_size names, checkpoints nested",
    )
    # -- E7.10 (D84): the point-in-time data layer (arc.backtest.data.HistoryView) --
    data: DataSettings = Field(
        default_factory=lambda: DataSettings(),
        description="Quoted marks, eligibility, IV rank and detected earnings per ticker-day",
    )
    # -- E7.11 (D84): the live-shaped portfolio simulator (`arc backtest sim`) --
    sim: SimSettings = Field(
        default_factory=lambda: SimSettings(),
        description="Daily cross-name funnel on the D80 account, fill model, capacity",
    )
    # -- E28.6 (D131): the E28.1 credit-wing rule for a study arm (None = as written) --
    credit_wings: CreditWings = Field(
        default_factory=lambda: CreditWings(),
        description="Overrides of every credit menu block's wing mode / pct / cap / floor",
    )
    # -- E27.5 (D126): backtest-only ML arm options (default off; omitted from dumps at
    # their defaults so existing config/study hashes and menu-cache keys are unchanged) --
    ml_ranker: MlRanker = Field(
        "incumbent",
        exclude_if=lambda v: v == "incumbent",
        description="incumbent = the arm's ranker; ml_er = sort the cross-name pool by the "
        "point-in-time M2 e_r (model_asof), then the incumbent's tie-breaks",
    )
    ml_filter: MlFilter = Field(
        default_factory=lambda: MlFilter(),
        exclude_if=lambda v: v.off,
        description="Drop candidates by M2 e_r / p_stop (null legs = off)",
    )
    ml_size: MlSize = Field(
        default_factory=lambda: MlSize(),
        exclude_if=lambda v: v.is_default,
        description="shrink = D18 contracts x clip(e_r / median positive e_r, floor, cap)",
    )
    ml_versions: dict[str, str] = Field(
        default_factory=dict,
        exclude_if=lambda v: not v,
        description="family (m1 / credit / debit) -> pinned model version; unset = newest",
    )

    @field_validator("ml_versions")
    @classmethod
    def _ml_versions(cls, v: dict[str, str]) -> dict[str, str]:
        return ml_versions_ok(v)

    @property
    def uses_m2(self) -> bool:
        return self.ml_ranker == "ml_er" or not self.ml_filter.off or self.ml_size.mode != "off"

    def window_for(self, profile: str, default: tuple[int, int]) -> tuple[int, int]:
        lo, hi = self.dte_windows.get(profile, default)
        return int(lo), int(hi)

    def specs_for(
        self, profile: str, dte_min: int, dte_max: int, exit_block: str | None = None
    ) -> list[StrategySpec]:
        """*profile*'s menu on one DTE window; *exit_block* (E7.19) = that sleeve's exits."""
        if profile not in self.menus:
            msg = f"no backtest menu for profile {profile!r} in config/ranking.yaml"
            raise KeyError(msg)
        return [
            s
            for m in self.menus[profile]
            for s in self.credit_wings.apply(m).specs(dte_min, dte_max, exit_block)
        ]


class RankingFile(BaseModel):
    model_config = _FORBID

    ranking: RankingConfig = Field(default_factory=lambda: RankingConfig())
    # E16.5 (D76): the live Quant-menu breakeven-realism filter (scanner.max_be_atr)
    scanner: ScannerFilters = Field(default_factory=lambda: ScannerFilters())
    backtest: BacktestSettings


def load_ranking_file(
    path: Path | str | None = None, overlays: Sequence[Path | str] = ()
) -> RankingFile:
    """``config/ranking.yaml`` (or *path*) with each experiment overlay deep-merged on top.

    An overlay is a partial ranking file (``config/experiments/*.yaml``): mappings merge
    key by key, any other value (list, scalar) replaces the base value. Keys a
    ranking file does not know fail validation (``extra="forbid"``).
    """
    p = Path(path) if path is not None else DEFAULT_RANKING_PATH
    data: dict[str, Any] = safe_load(p.read_text()) or {}
    for o in overlays:
        # The free-text `experiment:` header says what the overlay tests; not config.
        data = deep_merge(data, overlay_body(safe_load(Path(o).read_text())))
    return RankingFile.model_validate(data)


def slippage_from_scorecard(
    by_kind: Mapping[str, Any], *, min_fills: int
) -> dict[StructureKind, float]:
    """E7.5a: measured slippage x per structure kind from the E7.3 scorecard.

    *by_kind* is ``Scorecard.slippage.by_kind`` (structure kind → ``KindSlippage``).
    Kinds with fewer than *min_fills* fills, an unknown kind or no spread keep the
    cost model's x (not returned). Negative realised slippage (price improvement)
    clamps to 0: the backtest fill model has no improvement branch.
    """
    out: dict[StructureKind, float] = {}
    for k, v in by_kind.items():
        frac = v.frac
        if v.fills < min_fills or frac is None or k not in StructureKind.__members__.values():
            continue
        out[StructureKind(k)] = round(max(float(frac), 0.0), 4)
    return out


# ---------------------------------------------------------------------------
# Menu (decision-time only)
# ---------------------------------------------------------------------------


class Candidate(BaseModel):
    """One menu entry: the legs, the ranker inputs, and what the models said."""

    model_config = _FORBID

    underlying: str
    day: dt.date
    spec: str
    kind: str
    picks: list[LegPick]
    inputs: RankInputs
    static_pop: float
    static_net_ev: float
    expected_days_held: float
    max_loss_mid: float = Field(..., description="$ per unit at mid")
    atm_iv: float
    rv_forecast: float | None


def atm_iv(chain: pd.DataFrame, expiration: dt.date, spot: float) -> float | None:
    """Mean call/put IV at the strike nearest *spot* on *expiration* (None if unsolved)."""
    c = chain[(chain["expiration"] == expiration) & np.isfinite(chain["iv"])]
    if c.empty:
        return None
    k = c.loc[(c["strike"] - spot).abs().idxmin(), "strike"]
    ivs = c[c["strike"] == k]["iv"].astype(float)
    v = float(ivs.mean())
    return v if v > 0 and math.isfinite(v) else None


def _hv(closes: pd.Series, window: int) -> float | None:
    s = closes.astype(float)
    if len(s) < window + 1 or (s <= 0).any():
        return None
    r = np.log(s / s.shift(1)).dropna().iloc[-window:]
    return float(r.std(ddof=1) * math.sqrt(_TRADING_DAYS))


def _legs(picks: Sequence[LegPick], underlying: str, price: str = "mid") -> list[Leg]:
    return [
        Leg(
            occ_symbol=format_occ(
                underlying,
                p.expiration,
                OptionKind.CALL if p.right == "call" else OptionKind.PUT,
                Decimal(str(p.strike)),
            ),
            side=LegIntent.LONG if p.side > 0 else LegIntent.SHORT,
            premium=Decimal(str(round(getattr(p, price), 6))),
        )
        for p in picks
    ]


def _width(picks: Sequence[LegPick]) -> float | None:
    by: dict[str, list[float]] = {}
    for p in picks:
        by.setdefault(p.right, []).append(p.strike)
    w = max((max(v) - min(v) for v in by.values()), default=0.0)
    return w or None


def _ev_proxy(
    picks: Sequence[LegPick], spot: float, sigma: float, r: float, dte: int, cost: CostModel
) -> float:
    """Scanner-style ``ev_proxy``: flat-vol BSM value at *sigma* − mid entry, − entry costs."""
    t = dte / 365.0
    value = 0.0
    entry_cost = 0.0
    for p in picks:
        flag = np.asarray("c" if p.right == "call" else "p")
        value += p.side * float(price_vectorized(flag, spot, p.strike, t, r, sigma))
        fill = cost.fill(p.mid, p.spread, p.side)
        entry_cost += abs(fill - p.mid) * MULT + cost.trade_fees(1, p.side, fill)
    entry_mid = sum(p.side * p.mid for p in picks)
    return (value - entry_mid) * MULT - entry_cost


def build_menu(
    chain: pd.DataFrame,
    closes: pd.Series,
    *,
    day: dt.date,
    underlying: str,
    specs: Sequence[StrategySpec],
    cost: CostModel,
    exits: ExitConfig,
    mc: ExitModelConfig,
    r: float,
    stance: str | None = None,
    tilt: float = 0.0,
    m1_row: Mapping[str, float] | None = None,
) -> list[Candidate]:
    """Every candidate for one session from information known at its close.

    *closes* is truncated to ``<= day`` here, so a caller cannot leak a future
    close into IV, the realised-vol forecast or the model. *stance* (bullish /
    bearish / neutral, from the trend label at this close) and *tilt* feed only the
    ``*_tilted`` ranker keys; without a tilt they equal the untilted keys.
    *m1_row* (E27.5): the session's point-in-time M1 outputs for this name; with
    ``mc.path_vol: m1`` the managed-exit paths move at M1's vol / tails
    (:func:`arc.ml.m1.predict.path_params`), else (or without a row) unchanged.
    """
    past = closes[pd.Index(closes.index) <= day]
    if day not in past.index:
        return []
    spot = float(past[day])
    rv = realized_vol_forecast(_hv(past, _HV_SHORT), _hv(past, _HV_LONG))
    out: list[Candidate] = []
    seen: set[str] = set()
    for spec in specs:
        for exp in pick_expirations(chain, spec):
            picks = select_legs(chain, spec, spot, exp)
            if picks is None:
                continue
            key = f"{spec.kind}|" + ",".join(f"{p.side:+d}{p.symbol}" for p in picks)
            if key in seen:  # two deltas can land on the same strikes
                continue
            seen.add(key)
            iv = atm_iv(chain, exp, spot)
            if iv is None:
                continue
            try:
                structure = analyze(_legs(picks, underlying), as_of=day)
            except ValueError:
                continue
            if structure.max_loss is None or structure.max_loss <= 0:
                continue
            policy = exits.policy_for(STRUCTURE_KIND[spec.kind], spec.exit_block)
            m1 = _m1_params(m1_row, structure.dte) if mc.path_vol == "m1" else None
            res = model_exits(
                structure,
                policy,
                spot=spot,
                iv=iv,
                r=r,
                cost=cost,
                cfg=mc,
                spreads={_legs([p], underlying)[0].occ_symbol: p.spread for p in picks},
                realized_vol=rv,
                m1=m1,
            )
            t_ev, t_rorc = res.managed.net_ev, res.rorc_day
            kind = STRUCTURE_KIND[spec.kind]
            mu = tilted_drift(
                r=r,
                sign=stance_sign(stance, kind.value),
                tilt=tilt,
                sigma=res.path_vol,
                hold_years=res.managed.expected_days_held / 365.0,
            )
            if mu != r:
                tres = model_exits(
                    structure,
                    policy,
                    spot=spot,
                    iv=iv,
                    r=r,
                    cost=cost,
                    cfg=mc,
                    spreads={_legs([p], underlying)[0].occ_symbol: p.spread for p in picks},
                    realized_vol=rv,
                    drift=mu,
                    m1=m1,
                )
                t_ev, t_rorc = tres.managed.net_ev, tres.rorc_day
            entry_mid = sum(p.side * p.mid for p in picks)
            width = _width(picks)
            ml = float(structure.max_loss)
            evp = _ev_proxy(picks, spot, iv, r, structure.dte, cost)
            credit = entry_mid < 0
            cw = (-entry_mid / width) if credit and width else None
            if cw is not None and spec.min_credit_width > 0 and cw < spec.min_credit_width:
                continue  # D131 (E28.1): the scanner's credit/width floor
            out.append(
                Candidate(
                    underlying=underlying,
                    day=day,
                    spec=spec.label,
                    kind=str(spec.kind),
                    picks=list(picks),
                    inputs=RankInputs(
                        key=key,
                        credit=credit,
                        vertical=len(picks) == 2,
                        credit_width=cw,
                        debit_width=(width / entry_mid)
                        if (not credit) and width and len(picks) == 2 and entry_mid > 0
                        else None,
                        ev_proxy=round(evp, 4),
                        ev_ratio=round(evp / ml, 6),
                        managed_net_ev=res.managed.net_ev,
                        managed_pop=res.managed.pop,
                        rorc_day=res.rorc_day,
                        vrp=res.vrp,
                        managed_net_ev_tilted=t_ev,
                        rorc_day_tilted=t_rorc,
                        est_cost=round(res.managed.costs.total, 4)
                        if res.managed.costs is not None
                        else None,
                    ),
                    static_pop=res.static.pop,
                    static_net_ev=res.static.net_ev,
                    expected_days_held=res.managed.expected_days_held,
                    max_loss_mid=ml,
                    atm_iv=iv,
                    rv_forecast=rv,
                )
            )
    return out


def _m1_params(row: Mapping[str, float] | None, dte: int) -> Any:
    """E27.5: :class:`arc.exits.model.M1PathParams` from one M1 output row, or None when
    the row is missing or incomplete (the paths then fall back to the HV forecast)."""
    if row is None:
        return None
    from arc.ml.m1.predict import path_params

    try:
        p = path_params(pd.Series(dict(row)), dte)
    except (KeyError, ValueError, TypeError):
        return None
    vals = (p.sigma, p.drift, p.nu)
    return p if all(math.isfinite(v) for v in vals) and p.sigma > 0 else None


def kind_costs(
    specs: Sequence[StrategySpec], cost: CostModel, by_kind: Mapping[StructureKind, float]
) -> dict[str, CostModel]:
    """StrategyKind value → *cost* with the measured slippage x of its structure kind."""
    out: dict[str, CostModel] = {}
    for s in specs:
        x = by_kind.get(STRUCTURE_KIND[s.kind])
        if x is not None:
            out[str(s.kind)] = cost.model_copy(update={"slippage_frac": float(x)})
    return out


def build_menus_by_kind(
    chains: Mapping[dt.date, pd.DataFrame],
    closes: pd.Series,
    *,
    days: Sequence[dt.date],
    underlying: str,
    specs: Sequence[StrategySpec],
    cost: CostModel,
    cost_by_kind: Mapping[str, CostModel],
    exits: ExitConfig,
    mc: ExitModelConfig,
    r: float,
    stances: Mapping[dt.date, str] | None = None,
    tilt: float = 0.0,
    cache: MenuCache | None = None,
    cache_ctx: MenuCacheContext | None = None,
    m1_rows: Mapping[dt.date, Mapping[str, float]] | None = None,
) -> dict[dt.date, list[Candidate]]:
    """:func:`build_menus` with each structure priced at its own cost model.

    Specs sharing a cost model are built together; menus merge per day in spec order.
    """
    groups: dict[str, list[StrategySpec]] = {}
    for s in specs:
        groups.setdefault(str(s.kind) if str(s.kind) in cost_by_kind else "", []).append(s)
    parts = {
        g: build_menus(
            chains,
            closes,
            days=days,
            underlying=underlying,
            specs=ss,
            cost=cost_by_kind.get(g, cost),
            exits=exits,
            mc=mc,
            r=r,
            stances=stances,
            tilt=tilt,
            cache=cache,
            cache_ctx=cache_ctx,
            m1_rows=m1_rows,
        )
        for g, ss in groups.items()
    }
    order = {str(s.kind): i for i, s in enumerate(specs)}
    out: dict[dt.date, list[Candidate]] = {}
    for d in sorted({d for m in parts.values() for d in m}):
        merged = [c for m in parts.values() for c in m.get(d, [])]
        out[d] = sorted(merged, key=lambda c: order.get(c.kind, 0))
    return out


def build_menus(
    chains: Mapping[dt.date, pd.DataFrame],
    closes: pd.Series,
    *,
    days: Sequence[dt.date],
    underlying: str,
    specs: Sequence[StrategySpec],
    cost: CostModel,
    exits: ExitConfig,
    mc: ExitModelConfig,
    r: float,
    stances: Mapping[dt.date, str] | None = None,
    tilt: float = 0.0,
    cache: MenuCache | None = None,
    cache_ctx: MenuCacheContext | None = None,
    m1_rows: Mapping[dt.date, Mapping[str, float]] | None = None,
) -> dict[dt.date, list[Candidate]]:
    """:func:`build_menu` per session; *stances* (day → stance) feed the tilted keys.

    E7.10: with *cache* + *cache_ctx* each day's menu is read from / written to the
    menu cache under a key of everything the menu depends on (specs, costs, rate,
    the day's stance, tilt, marks, exits, MC paths/seed, provider) plus a hash of the
    day's marked chain and the trailing closes its HV forecast reads, so refreshed
    history or a different ``--from`` can never be served a stale menu.
    E27.5: *m1_rows* (session → M1 outputs) feed ``mc.path_vol: m1``; only then does
    the day's M1 row join the cache key (every other menu keeps its key).
    """
    closes = closes.sort_index()
    out: dict[dt.date, list[Candidate]] = {}
    for d in days:
        if d not in chains:
            continue
        stance = (stances or {}).get(d)
        m1_row = None
        if m1_rows is not None and mc.path_vol == "m1":
            m1_row = m1_rows.get(d)
        key = None
        if cache is not None and cache_ctx is not None:
            past = closes[pd.Index(closes.index) <= d].iloc[-(_HV_LONG + 1) :]
            data = frame_hash(chains[d]) + frame_hash(past.to_frame())
            if m1_row is not None:
                data += config_hash(sorted(m1_row.items()))
            key = cache_ctx.key(
                underlying, d, menu_hash=config_hash(list(specs), cost, r, stance, tilt, data)
            )
            hit = cache.get(key)
            if hit is not None:
                out[d] = hit
                continue
        menu = build_menu(
            chains[d],
            closes,
            day=d,
            underlying=underlying,
            specs=specs,
            cost=cost,
            exits=exits,
            mc=mc,
            r=r,
            stance=stance,
            tilt=tilt,
            m1_row=m1_row,
        )
        if key is not None and cache is not None:
            cache.put(key, menu)
        out[d] = menu
    return out


# ---------------------------------------------------------------------------
# Outcome of one chosen candidate (reads the future: only after the pick)
# ---------------------------------------------------------------------------


class Outcome(BaseModel):
    """What one unit of a picked candidate did. Money in $ per unit."""

    model_config = ConfigDict(frozen=True)

    trade: Trade
    exit_day: dt.date
    marks: dict[dt.date, float] = Field(
        default_factory=dict, description="Unrealised net P&L at each session's mid, while open"
    )
    hold_to_expiry_pnl: float
    entry_debit: float = Field(..., description="Per-share entry fill, + debit / − credit")
    open_fees: float


def _spot_at_or_before(closes: pd.Series, day: dt.date) -> float | None:
    s = closes[pd.Index(closes.index) <= day]
    return None if s.empty else float(s.iloc[-1])


class PickPath(BaseModel):
    """One picked candidate's session marks from entry to expiry (E18.3).

    Everything :func:`exit_on_path` needs to play the pick out under any exit
    policy without re-reading the chains: the open trade, its structure and, per
    session before expiry, the legs' ``symbol → (mid, spread)`` marks.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    open_: Any
    structure: Any
    kind: StructureKind
    sessions: list[tuple[dt.date, dict[str, tuple[float, float]], float]] = Field(
        default_factory=list, description="(day, leg marks, underlying close), oldest first"
    )
    held: Trade


def pick_path(
    c: Candidate,
    *,
    chains: Mapping[dt.date, pd.DataFrame],
    days: Sequence[dt.date],
    closes: pd.Series,
    cost: CostModel,
) -> PickPath | None:
    """The marks of *c* from entry to expiry; ``None`` if it cannot be filled or settled."""
    spec_kind = StrategyKind(c.kind)
    o = open_trade(
        c.picks,
        spec=StrategySpec(kind=spec_kind),
        underlying=c.underlying,
        entry_date=c.day,
        spot=float(closes[c.day]),
        cost=cost,
    )
    if o is None:
        return None
    last_close = max(closes.index)
    if o.expiration > last_close:
        return None
    spot_exp = _spot_at_or_before(closes, o.expiration)
    if spot_exp is None:
        return None
    structure = analyze(_legs(c.picks, c.underlying), as_of=c.day)
    symbols = [lg.symbol for lg in o.legs]
    sessions: list[tuple[dt.date, dict[str, tuple[float, float]], float]] = []
    for day in days:
        if day <= c.day:
            continue
        if day >= o.expiration:
            break
        ch = chains.get(day)
        if ch is None:
            continue
        rows = ch[ch["symbol"].isin(symbols)]
        m = {str(x.symbol): (float(x.mid), float(x.spread)) for x in rows.itertuples()}
        if len(m) != len(set(symbols)):
            continue
        sessions.append((day, m, float(closes[day])))
    return PickPath(
        open_=o,
        structure=structure,
        kind=STRUCTURE_KIND[spec_kind],
        sessions=sessions,
        held=settle(o, spot_exp, cost),
    )


def exit_on_path(path: PickPath, *, exits: ExitConfig, cost: CostModel) -> Outcome:
    """Play *path* out under *exits* (stop → profit lock → take profit → DTE on EOD marks)."""
    o = path.open_
    rules = resolve_rules(path.structure, exits.policy_for(path.kind))
    entry_fill = sum(lg.side * lg.fill for lg in o.legs)
    marks: dict[dt.date, float] = {}
    trade: Trade | None = None
    peak: float | None = None  # E18.1: peak P&L of the earlier session marks
    for day, m, spot in path.sessions:
        value_mid = sum(lg.side * m[lg.symbol][0] for lg in o.legs)
        marks[day] = (value_mid - entry_fill) * MULT - o.open_fees
        pnl = value_mid - rules.entry_net
        reason = check_rules(rules, pnl=pnl, dte=(o.expiration - day).days, peak_pnl=peak)
        peak = pnl if peak is None else max(peak, pnl)
        if reason is not None:
            trade = close_early(o, day=day, marks=m, spot=spot, reason=reason, cost=cost)
            break
    held = path.held
    if trade is None:
        trade = held
    exit_day = trade.exit_date or trade.expiration
    marks = {d: v for d, v in marks.items() if d < exit_day}
    return Outcome(
        trade=trade,
        exit_day=exit_day,
        marks=marks,
        hold_to_expiry_pnl=held.pnl,
        entry_debit=entry_fill,
        open_fees=o.open_fees,
    )


def simulate_outcome(
    c: Candidate,
    *,
    chains: Mapping[dt.date, pd.DataFrame],
    days: Sequence[dt.date],
    closes: pd.Series,
    cost: CostModel,
    exits: ExitConfig,
) -> Outcome | None:
    """Play *c* forward under the exit policy; ``None`` if it cannot be filled or settled."""
    path = pick_path(c, chains=chains, days=days, closes=closes, cost=cost)
    return None if path is None else exit_on_path(path, exits=exits, cost=cost)


# ---------------------------------------------------------------------------
# Portfolio simulation, one ranker
# ---------------------------------------------------------------------------


class RankRun(BaseModel):
    """One ranker × profile × cost run."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    ranker: str
    profile: str
    slippage: float
    trades: pd.DataFrame
    equity: pd.Series
    skipped: dict[str, int]


class _Pos(BaseModel):
    model_config = ConfigDict(frozen=True)

    underlying: str
    exit_day: dt.date
    contracts: int
    max_loss: Decimal
    cash_used: float
    outcome: Outcome


def _derived(c: Candidate, contracts: int, max_loss_unit: float) -> Derived:
    structure = analyze(_legs(c.picks, c.underlying), as_of=c.day)
    assert structure.kind is not None
    return Derived(
        underlying=c.underlying,
        expiration=c.picks[0].expiration,
        kind=structure.kind,
        defined_risk=True,
        max_loss_total=Decimal(str(round(max_loss_unit, 2))) * contracts,
        net_price=structure.net_debit_credit,
        limit_price=structure.net_debit_credit,
    )


def picked_outcomes(
    menus: Mapping[dt.date, list[Candidate]],
    *,
    rankers: Sequence[Ranker],
    filters: RankFilters,
    vrp_threshold: float,
    chains: Mapping[dt.date, pd.DataFrame],
    closes: pd.Series,
    cost: CostModel,
    exits: ExitConfig,
    cost_by_kind: Mapping[str, CostModel] | None = None,
) -> dict[tuple[str, dt.date, str], Outcome | None]:
    """Outcomes of every candidate some ranker would pick (top-1 does not depend on the
    portfolio, so this is exactly the set :func:`run_portfolio` can ask for).

    *cost_by_kind* (StrategyKind value → cost model) overrides *cost* per structure,
    so a pick fills with the same slippage its menu entry was priced with.
    """
    closes = closes.sort_index()
    days = sorted(chains)
    out: dict[tuple[str, dt.date, str], Outcome | None] = {}
    for day, menu in sorted(menus.items()):
        if not menu:
            continue
        inputs = [c.inputs for c in menu]
        keys = set()
        for rk in rankers:
            ranked = rank(inputs, rk, filters=filters, vrp_threshold=vrp_threshold)
            if ranked:
                keys.add(ranked[0].key)
        for c in menu:
            if c.inputs.key in keys:
                ck = (cost_by_kind or {}).get(c.kind, cost)
                out[(c.underlying, day, c.inputs.key)] = simulate_outcome(
                    c, chains=chains, days=days, closes=closes, cost=ck, exits=exits
                )
    return out


def run_portfolio(
    menus: Mapping[str, Mapping[dt.date, list[Candidate]]],
    outcomes: Mapping[tuple[str, dt.date, str], Outcome | None],
    *,
    ranker: Ranker,
    profile: str,
    settings: ArcSettings,
    starting_equity: float,
    filters: RankFilters,
    vrp_threshold: float,
    sessions: Sequence[dt.date],
    slippage: float,
    trend: Mapping[str, pd.Series],
    vol: Mapping[str, pd.Series],
) -> RankRun:
    """Walk *sessions*; each ticker's top-ranked candidate is sized, gated and opened.

    *outcomes* maps ``(underlying, day, candidate key)`` → the pick's
    :class:`Outcome` (computed once, so every ranker sees the same outcome for the
    same pick). A missing key is treated like ``None`` (cannot be settled).
    """
    cash_settled = settings.profile.buying_power is BuyingPower.CASH_SETTLED
    realised = 0.0
    open_: list[_Pos] = []
    rows: list[dict[str, object]] = []
    eq: dict[dt.date, float] = {}
    skipped = {"no_candidate": 0, "unsettled": 0, "sizing": 0, "gate": 0, "cash": 0}
    tickers = sorted(menus)
    for day in sessions:
        still: list[_Pos] = []
        for p in open_:
            if p.exit_day <= day:
                realised += p.outcome.trade.pnl * p.contracts
            else:
                still.append(p)
        open_ = still
        equity = starting_equity + realised
        for t in tickers:
            menu = menus[t].get(day)
            if not menu:
                continue
            ranked = rank(
                [c.inputs for c in menu], ranker, filters=filters, vrp_threshold=vrp_threshold
            )
            if not ranked:
                skipped["no_candidate"] += 1
                continue
            best = next(c for c in menu if c.inputs.key == ranked[0].key)
            out = outcomes.get((t, day, best.inputs.key))
            if out is None:
                skipped["unsettled"] += 1
                continue
            ml_unit = out.trade.max_loss
            eq_d = Decimal(str(round(equity, 2)))
            # D116: the tiered cap, from the book's deployed max loss (as the gate does)
            deployed = sum((p.max_loss for p in open_), Decimal(0))
            size = size_contracts(
                suggestion=10**6,
                max_loss_per_contract=Decimal(str(round(ml_unit, 2))),
                equity=eq_d,
                cap_pct=alloc_pct_for(deployed, eq_d, settings),
            )
            if not size.trade:
                skipped["sizing"] += 1
                continue
            n = size.contracts
            d = _derived(best, n, ml_unit)
            account = AccountSnapshot(
                equity=Decimal(str(round(equity, 2))),
                last_equity=Decimal(str(round(equity, 2))),
                as_of=dt.datetime.combine(day, dt.time(16, 0), tzinfo=ET),
            )
            portfolio = Portfolio(
                positions=[Position(underlying=p.underlying, max_loss=p.max_loss) for p in open_]
            )
            if check_per_underlying(d, account, portfolio, settings) or check_max_open_positions(
                portfolio, settings
            ):
                skipped["gate"] += 1
                continue
            cash_used = max(out.entry_debit, 0.0) * MULT * n + out.open_fees * n
            if cash_settled and cash_used > equity - sum(p.cash_used for p in open_):
                skipped["cash"] += 1
                continue
            open_.append(
                _Pos(
                    underlying=t,
                    exit_day=out.exit_day,
                    contracts=n,
                    max_loss=Decimal(str(round(ml_unit, 2))) * n,
                    cash_used=cash_used,
                    outcome=out,
                )
            )
            tr = out.trade
            rows.append(
                {
                    "ranker": ranker.value,
                    "profile": profile,
                    "underlying": t,
                    "kind": tr.kind,
                    "spec": best.spec,
                    "entry_date": day,
                    "exit_date": out.exit_day,
                    "expiration": tr.expiration,
                    "contracts": n,
                    "pnl": tr.pnl * n,
                    "pnl_mid": tr.pnl_mid * n,
                    "pnl_unit": tr.pnl,
                    "max_loss_unit": ml_unit,
                    "entry_net": tr.entry_net,
                    "entry_net_mid": tr.entry_net_mid,
                    "fees": tr.fees * n,
                    "exit_reason": tr.exit_reason,
                    "days_held": (out.exit_day - day).days,
                    "hold_to_expiry_pnl": out.hold_to_expiry_pnl * n,
                    "managed_net_ev": (best.inputs.managed_net_ev or 0.0) * n,
                    "managed_net_ev_unit": best.inputs.managed_net_ev,
                    "managed_pop": best.inputs.managed_pop,
                    "static_pop": best.static_pop,
                    "static_net_ev_unit": best.static_net_ev,
                    "expected_days_held": best.expected_days_held,
                    "ev_proxy_unit": best.inputs.ev_proxy,
                    "rorc_day": best.inputs.rorc_day,
                    "vrp": best.inputs.vrp,
                    "atm_iv": best.atm_iv,
                    "rv_forecast": best.rv_forecast,
                    "credit_width": best.inputs.credit_width,
                    "debit_width": best.inputs.debit_width,
                    "spot_entry": tr.spot_entry,
                    "spot_exit": tr.spot_exit,
                    "trend": str(trend[t].get(day, "unknown")),
                    "vol": str(vol[t].get(day, "unknown")),
                    "legs": " ".join(f"{'+' if lg.side > 0 else '-'}{lg.symbol}" for lg in tr.legs),
                }
            )
        unreal = 0.0
        for p in open_:
            marks = p.outcome.marks
            if marks:
                past = [v for d, v in marks.items() if d <= day]
                if past:
                    unreal += past[-1] * p.contracts
        eq[day] = starting_equity + realised + unreal
    # Positions still open after the last session are booked at their exit, so the
    # caller should pass sessions that run past the last entry's exit.
    for p in open_:
        realised += p.outcome.trade.pnl * p.contracts
    trades = pd.DataFrame(rows)
    equity = pd.Series(eq, name="equity", dtype=float).sort_index()
    if open_ and len(equity):
        equity.iloc[-1] = starting_equity + realised
    log.info(
        "backtest.rank_run",
        ranker=ranker.value,
        profile=profile,
        slippage=slippage,
        trades=len(trades),
        **skipped,
    )
    return RankRun(
        ranker=ranker.value,
        profile=profile,
        slippage=slippage,
        trades=trades,
        equity=equity,
        skipped=skipped,
    )


# ---------------------------------------------------------------------------
# Metrics, bootstrap, decision
# ---------------------------------------------------------------------------


def _max_dd(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    peak = equity.cummax()
    return float((peak - equity).max())


def _dd_of_pnl(pnl_by_exit: pd.DataFrame) -> float:
    if pnl_by_exit.empty:
        return 0.0
    s = pnl_by_exit.sort_values(["exit_date", "entry_date"])["pnl"].cumsum()
    s = pd.concat([pd.Series([0.0]), s], ignore_index=True)
    return float((s.cummax() - s).max())


def summarize(run: RankRun, starting_equity: float) -> dict[str, object]:
    """One row of report metrics for *run*."""
    t, eq = run.trades, run.equity
    n = len(t)
    rets = eq.pct_change().dropna() if len(eq) > 1 else pd.Series(dtype=float)
    sd = float(rets.std(ddof=1)) if len(rets) > 1 else math.nan
    dn = rets[rets < 0]
    sdd = float(np.sqrt((dn**2).mean())) if len(dn) else math.nan
    years = max((eq.index.max() - eq.index.min()).days / 365.25, 1e-9) if len(eq) else math.nan
    final = float(eq.iloc[-1]) if len(eq) else starting_equity
    gross = float(t["pnl_mid"].sum()) if n else 0.0
    pnl = float(t["pnl"].sum()) if n else 0.0
    return {
        "ranker": run.ranker,
        "profile": run.profile,
        "slippage": run.slippage,
        "trades": n,
        "net_pnl": pnl,
        "cagr": (final / starting_equity) ** (1 / years) - 1 if final > 0 and n else math.nan,
        "max_dd": _max_dd(eq),
        "max_dd_pct": float(((eq.cummax() - eq) / eq.cummax()).max()) if len(eq) else 0.0,
        "sharpe": float(rets.mean() / sd * math.sqrt(_TRADING_DAYS)) if sd and sd > 0 else math.nan,
        "sortino": float(rets.mean() / sdd * math.sqrt(_TRADING_DAYS))
        if sdd and sdd > 0
        else math.nan,
        "win_rate": float((t["pnl"] > 0).mean()) if n else math.nan,
        "mean_managed_pop": float(t["managed_pop"].mean()) if n else math.nan,
        "realised_net_ev_unit": float(t["pnl_unit"].mean()) if n else math.nan,
        "modelled_net_ev_unit": float(t["managed_net_ev_unit"].mean()) if n else math.nan,
        "avg_days_held": float(t["days_held"].mean()) if n else math.nan,
        "turnover_per_month": n / max(years * 12, 1e-9) if n else 0.0,
        "cost_share_of_gross": (gross - pnl) / abs(gross) if n and gross else math.nan,
        "hold_to_expiry_pnl": float(t["hold_to_expiry_pnl"].sum()) if n else 0.0,
    }


def block_bootstrap_ci(
    diff: np.ndarray, *, resamples: int, block: int, ci: float, seed: int
) -> tuple[float, float, float]:
    """(point, lo, hi) for Σ *diff* by a moving-block bootstrap (seeded, deterministic)."""
    x = np.asarray(diff, dtype=float)
    n = len(x)
    point = float(x.sum())
    if n == 0:
        return 0.0, 0.0, 0.0
    b = min(block, n)
    k = math.ceil(n / b)
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - b + 1, size=(resamples, k))
    idx = (starts[:, :, None] + np.arange(b)[None, None, :]).reshape(resamples, -1)[:, :n]
    sums = x[idx].sum(axis=1)
    a = (1 - ci) / 2
    return point, float(np.quantile(sums, a)), float(np.quantile(sums, 1 - a))


def subperiod_stats(run: RankRun, labels: Sequence[str]) -> dict[str, tuple[float, float, int]]:
    """label → (net P&L, max DD of that label's trades booked at exit, trades)."""
    out: dict[str, tuple[float, float, int]] = {}
    for lab in labels:
        t = run.trades[run.trades["trend"] == lab] if len(run.trades) else run.trades
        out[lab] = (float(t["pnl"].sum()) if len(t) else 0.0, _dd_of_pnl(t), len(t))
    return out


def challenge(
    base: RankRun, run: RankRun, *, rule: DecisionRule, boot: BootstrapSpec
) -> dict[str, object]:
    """*run* vs *base* under the pre-registered D25 rule (one row of the decision table).

    Sub-period win = more net P&L *and* no larger max DD in that trend label; P&L
    diff CI = moving-block bootstrap of the daily equity-change difference.
    """
    base_sub = subperiod_stats(base, rule.subperiods)
    sub = subperiod_stats(run, rule.subperiods)
    wins = [
        lab
        for lab in rule.subperiods
        if sub[lab][0] > base_sub[lab][0] and sub[lab][1] <= base_sub[lab][1]
    ]
    idx = base.equity.index.union(run.equity.index)
    a = run.equity.reindex(idx).ffill().bfill()
    b = base.equity.reindex(idx).ffill().bfill()
    diff = (a.diff().fillna(0.0) - b.diff().fillna(0.0)).to_numpy()
    point, lo, hi = block_bootstrap_ci(
        diff, resamples=boot.resamples, block=boot.block_days, ci=boot.ci, seed=boot.seed
    )
    return {
        "subperiods_won": len(wins),
        "won": ",".join(wins) or "–",
        "pnl_diff": point,
        "ci_lo": lo,
        "ci_hi": hi,
        "switch": len(wins) >= rule.min_subperiod_wins and lo > 0,
    }


def decide(
    runs: Mapping[str, RankRun],
    *,
    allows_credit: bool,
    rule: DecisionRule,
    boot: BootstrapSpec,
) -> tuple[pd.DataFrame, str]:
    """Apply the pre-registered rule; return the per-challenger table and the verdict."""
    inc = incumbent_for(allows_credit=allows_credit).value
    if inc not in runs:
        return pd.DataFrame(), f"incumbent {inc} was not run; no decision"
    base = runs[inc]
    rows = [
        {"challenger": name, **challenge(base, run, rule=rule, boot=boot)}
        for name, run in runs.items()
        if name != inc
    ]
    table = pd.DataFrame(rows)
    if table.empty:
        return table, f"keep {inc}: no challengers"
    winners = table[table["switch"]]
    if len(winners):
        best = winners.sort_values("pnl_diff", ascending=False).iloc[0]
        return table, (
            f"switch candidate: {best['challenger']} (won {best['subperiods_won']} sub-periods, "
            f"CI [{best['ci_lo']:,.0f}, {best['ci_hi']:,.0f}])"
        )
    closest = table.sort_values(["subperiods_won", "ci_lo"], ascending=False).iloc[0]
    return table, (
        f"keep {inc}. Closest: {closest['challenger']} (won {closest['subperiods_won']} "
        f"sub-periods, P&L diff {closest['pnl_diff']:,.0f}, CI [{closest['ci_lo']:,.0f}, "
        f"{closest['ci_hi']:,.0f}])"
    )


def profile_allows_credit(profile: str, path: Path | str | None = None) -> bool:
    p = load_account_profiles(path).get(profile)
    return not p.require_net_debit


# account_profiles.yaml strategy names → backtest StrategyKind
_STRATEGY_KIND = {
    "bull_put": StrategyKind.BULL_PUT,
    "bear_call": StrategyKind.BEAR_CALL,
    "iron_condor": StrategyKind.IRON_CONDOR,
    "long_call": StrategyKind.LONG_CALL,
    "long_put": StrategyKind.LONG_PUT,
    "bull_call_debit": StrategyKind.BULL_CALL,
    "bear_put_debit": StrategyKind.BEAR_PUT,
}
_TREND_STANCE = {"bull": "bullish", "bear": "bearish", "sideways": "neutral"}


def stance_kinds(profile: str, path: Path | str | None = None) -> dict[str, frozenset[str]]:
    """Trend label → the profile's allowed StrategyKind values for that stance."""
    p = load_account_profiles(path).get(profile)
    return {
        lab: frozenset(str(_STRATEGY_KIND[s]) for s in p.strategies_for(stance))
        for lab, stance in _TREND_STANCE.items()
    }


def trend_stances(trend: pd.Series) -> dict[dt.date, str]:
    """Day → Research-proxy stance (bull → bullish, bear → bearish, else neutral)."""
    return {d: _TREND_STANCE.get(str(v), "neutral") for d, v in trend.items()}


def stance_hit_rate(
    closes: pd.Series, trend: pd.Series, *, horizon: int, start: dt.date, end: dt.date
) -> tuple[float | None, int]:
    """(share of bull/bear-labelled sessions whose close *horizon* sessions later moved
    the labelled way, sessions counted). Reads the future: a report diagnostic only,
    never a model input. Sideways sessions and sessions without a forward close are
    not counted."""
    c = closes.sort_index().astype(float)
    fwd = c.shift(-horizon) / c - 1.0
    hits = n = 0
    for d, lab in trend.items():
        if not start <= d <= end or lab not in ("bull", "bear"):
            continue
        r = fwd.get(d)
        if r is None or not math.isfinite(float(r)):
            continue
        n += 1
        hits += int((r > 0) if lab == "bull" else (r < 0))
    return (hits / n if n else None), n


def apply_stance(
    menus: Mapping[dt.date, list[Candidate]],
    trend: pd.Series,
    kinds_by_label: Mapping[str, frozenset[str]],
    *,
    vol: pd.Series | None = None,
    vol_gate: Mapping[str, frozenset[str]] | None = None,
) -> dict[dt.date, list[Candidate]]:
    """Keep only the candidates the day's trend stance allows (unknown label → no trade).

    *vol_gate* (E17.3): structure → vol labels it may open in; a gated structure on a
    day whose *vol* label is not listed (or unknown) is dropped. Ungated structures and
    ``vol_gate=None`` leave the stance menu unchanged.

    *trend* and *vol* must be computed from closes ≤ each day (``label_trend`` and the
    v2 labellers are), so this adds no look-ahead.
    """
    gate = vol_gate or {}
    out: dict[dt.date, list[Candidate]] = {}
    for d, menu in menus.items():
        allowed = kinds_by_label.get(str(trend.get(d, "unknown")), frozenset())
        keep = [c for c in menu if c.kind in allowed]
        if gate:
            v = str(vol.get(d, "unknown")) if vol is not None else "unknown"
            keep = [c for c in keep if c.kind not in gate or v in gate[c.kind]]
        out[d] = keep
    return out


def live_incumbent(menu_measure: str, *, allows_credit: bool) -> Ranker:
    """D128: the ranker of the live ``pipeline.menu_measure`` (``config/exits.yaml``).

    ``managed_net_ev_full`` (the live default since D128) is ``managed_net_ev``;
    ``control`` (the scanner menu) is the profile's width incumbent.
    """
    from arc.scanner.menu import MENU_MEASURE_RANKER

    return MENU_MEASURE_RANKER.get(menu_measure) or incumbent_for(allows_credit=allows_credit)


def rankers_for(
    requested: Sequence[Ranker], *, allows_credit: bool, incumbent: Ranker | None = None
) -> list[Ranker]:
    """Requested rankers that apply to the profile, incumbent always included (first).

    *incumbent* (E7.19, D128: :func:`live_incumbent`) replaces the width incumbent.
    """
    inc = incumbent or incumbent_for(allows_credit=allows_credit)
    out = [inc]
    out += [r for r in requested if r is not inc and applicable(r, allows_credit=allows_credit)]
    return out


def labels_for(closes: pd.Series, model: BacktestRegimeModel = "v1") -> tuple[pd.Series, pd.Series]:
    """(trend, vol) labels per date of *closes*; v1 = the E7.5 labels (unchanged)."""
    return regime_labels(closes, model)


def exit_reason_share(trades: pd.DataFrame) -> dict[str, float]:
    if trades.empty:
        return {}
    s = trades["exit_reason"].value_counts(normalize=True)
    return {str(k): float(v) for k, v in s.items() if k in {e.value for e in ExitReason}}
