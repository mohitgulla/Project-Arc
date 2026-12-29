"""The gate's rule set for the rules engine (E34.8).

:func:`arc.gate.rules.evaluate` judges a *proposal* of the old system and stays until E37.5.
The engine's order is an :class:`~arc.engine_store.models.Intent`, and only this module judges
one, so the engine cannot pick the old set.

* :func:`evaluate_open` reads the intent, its strategy file, the stage line the owner approved,
  the book and the account. A missing input refuses.
* :func:`evaluate_close` reads the intent, the position it reduces and the account (D218). It
  takes no strategy, book or market input, so none of them can hold up an exit: a retired
  strategy, a used-up day or an unknown balance does not matter to it.

The limits are constants here and in :mod:`arc.strategies.stages`, not settings: a change is a
reviewed PR. What describes the market or the broker (price grid, quote age, band steps, the
daily order count) still comes from ``ArcSettings``.

**Weight.** A strategy may enter with a part of a contract, in shadow only. Its trades count by
that weight in the number of open spreads, open risk, delta, vega and the loss per trade.

Pure, like the rest of the gate: every rule runs, and a rule that raises is a violation.
"""

from __future__ import annotations

import datetime as dt  # noqa: TC003 - pydantic field
from decimal import Decimal
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from arc.engine_store.models import Leg, TradeKind
from arc.gate.inputs import MarketSnapshot, Quote
from arc.gate.rules import (
    RuleCode,
    Violation,
    _close_price,
    _d,
    _max_gain,
    _run,
    _v,
    age_check,
    grid_for,
    live_cap_checks,
    price_ceiling,
    price_checks,
    ttl_check,
    worst_price_checks,
)
from arc.models import GateDecision, Greeks, LegIntent, StructureKind
from arc.models import Leg as PricedLeg
from arc.pricing.bs import OptionKind
from arc.strategies.files import PRODUCTS, Settlement
from arc.strategies.stages import MAX_LOSS_USD, MAX_OPEN
from arc.structures import classify, is_defined_risk, max_gain_loss, parse_occ
from arc.utils.calendar import ET, is_session, previous_session

if TYPE_CHECKING:
    from collections.abc import Sequence

    from arc.config import ArcSettings
    from arc.engine_store.models import Intent, LegQuote, Position
    from arc.strategies.files import StrategyFile
    from arc.strategies.stages import StageLine

__all__ = [
    "DAILY_LOSS_PCT",
    "DELTA_CAP_PCT",
    "MAX_CONTRACTS",
    "OPEN_RISK_PCT",
    "VEGA_CAP_PCT",
    "Account",
    "Entry",
    "Held",
    "OpenInputs",
    "evaluate_close",
    "evaluate_open",
    "max_loss_usd",
]

#: Shares of the account basis: $5,000 per strategy, live the lower of that and real equity.
OPEN_RISK_PCT = Decimal("0.40")
DAILY_LOSS_PCT = Decimal("0.10")
VEGA_CAP_PCT = Decimal("0.01")  # per volatility point
#: Net dollar delta. In a pricing model, SPY 600 to 800, two spreads need up to $8,200 and four
#: up to $22,500: most after a fall, when the older spreads are closer to the money.
DELTA_CAP_PCT = {
    TradeKind.SHADOW: Decimal(5),
    TradeKind.PAPER: Decimal(2),
    TradeKind.LIVE: Decimal(2),
}
MAX_CONTRACTS = 1

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)


class _Input(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Account(_Input):
    """The account an order goes to; in shadow, the strategy's own ledger.

    The halts must be named. Every other value may be ``None`` = unknown: that refuses an open
    and never a close.
    """

    halted: bool = Field(..., description="A full stop, or the halts could not be read")
    opens_halted: bool = Field(..., description="Any halt that stops new trades")
    as_of: dt.datetime | None = None
    equity: Decimal | None = Field(None, description="Real equity. Only live limits use it")
    day_pnl: Decimal | None = Field(
        None, description="Today's gain or loss, open trades included: this strategy's, live: all"
    )
    buying_power: Decimal | None = Field(None, description="For options, at the broker")
    orders_today: int | None = Field(None, ge=0, description="Broker orders sent today, all kinds")
    live_opens_today: int | None = Field(None, ge=0)


class Held(_Input):
    """An open spread, or an open order that may still fill, in the same kind of trade."""

    intent_id: str
    strategy_id: str
    strategy_version: int
    weight: float = Field(1.0, gt=0.0, le=1.0)
    legs: tuple[Leg, ...] = Field(..., min_length=1)
    qty: int = Field(..., ge=1)
    price: Decimal = Field(..., description="Per share; a credit is negative. Working: the worst")
    greeks: Greeks | None = Field(None, description="Of one unit now, in shares")
    spot: Decimal | None = Field(None, gt=0)


class Entry(_Input):
    """An open intent already stored for an entry window, whatever became of it."""

    intent_id: str
    strategy_id: str
    strategy_version: int
    window: str


class OpenInputs(_Input):
    """What an open is judged against. ``None`` = could not be read, which refuses.

    ``held`` and ``entries`` list the whole kind (shadow, paper or live). The gate picks what
    counts for this strategy (:func:`_counts`).
    """

    account: Account
    held: tuple[Held, ...] | None
    entries: tuple[Entry, ...] | None
    greeks: Greeks | None = Field(..., description="Of one unit of the new trade, in shares")
    spot: Decimal | None = Field(..., gt=0)


# ---------------------------------------------------------------------------
# Facts from the legs and quotes
# ---------------------------------------------------------------------------


def _priced(legs: Sequence[Leg]) -> list[PricedLeg]:
    # Premium 0: the strikes alone give the ceiling, and the loss at any price (max_loss_usd).
    return [
        PricedLeg(occ_symbol=x.occ_symbol, side=x.side, ratio=x.ratio, premium=_ZERO) for x in legs
    ]


def max_loss_usd(legs: Sequence[Leg], price: Decimal) -> Decimal:
    """The most one unit can lose when traded at *price* (per share, a credit is negative)."""
    loss = max_gain_loss(_priced(legs))[1]
    if loss is None:
        msg = "max loss is unbounded"
        raise ValueError(msg)
    return max(loss + price * _HUNDRED, _ZERO)


def _quote(q: LegQuote, side: LegIntent, *, closing: bool) -> Quote | None:
    """*q* as the price rules read it, ``None`` when it cannot be traded on.

    An open needs both sides. For a close (D218) no bid counts as zero, and a leg that is sold
    needs no ask. Providers report a missing side as ``None`` or 0.
    """
    bid, ask = q.bid or None, q.ask or None
    if closing:
        bid = _ZERO if bid is None else bid
        if ask is None and side is LegIntent.SHORT:
            ask = bid
    return None if bid is None or ask is None else Quote(bid=bid, ask=ask, as_of=q.at)


def _market(intent: Intent) -> MarketSnapshot:
    """The quotes the intent carries, which its hash covers."""
    sides = {leg.occ_symbol: leg.side for leg in intent.legs}
    closing = intent.action == "close"
    quotes = {
        q.occ_symbol: got
        for q in intent.quotes
        if q.occ_symbol in sides
        and (got := _quote(q, sides[q.occ_symbol], closing=closing)) is not None
    }
    return MarketSnapshot(quotes=quotes)


# ---------------------------------------------------------------------------
# Rules for opens and closes
# ---------------------------------------------------------------------------


def _check_venue(kind: TradeKind, config: ArcSettings) -> list[Violation]:
    """A paper order in the paper environment, a live one in live. Shadow sends none."""
    if kind is TradeKind.SHADOW or kind.value == config.env.value:
        return []
    return _v(RuleCode.STRATEGY_STAGE, f"a {kind.value} order in {config.env.value}")


def _check_ttl(intent: Intent, config: ArcSettings, now: dt.datetime) -> list[Violation]:
    if intent.expires_at is not None:
        # A close is not refused for a late expiry, only once it has passed.
        far = intent.action == "close" and intent.expires_at.timestamp() > now.timestamp()
        return [] if far else ttl_check(intent.expires_at, config, now)
    if intent.kind is TradeKind.SHADOW:
        return []
    return _v(RuleCode.APPROVAL_TTL, "the order has no expiry")


def _check_quotes(
    intent: Intent, market: MarketSnapshot, config: ArcSettings, now: dt.datetime
) -> list[Violation]:
    out: list[Violation] = []
    for leg in intent.legs:
        q = market.quotes.get(leg.occ_symbol)
        if q is None:
            out += _v(RuleCode.STALE_DATA, f"no usable quote for {leg.occ_symbol}")
        else:
            label = f"quote {leg.occ_symbol}"
            out += age_check(label, q.as_of, config.quote_max_age_seconds, now)
    return out


def _check_price(
    intent: Intent, market: MarketSnapshot, config: ArcSettings, warnings: list[Violation]
) -> list[Violation]:
    """Quoted spread, best bid and offer, price grid and price limit, at both ends of the band.

    A close may use every step a band can have. An open keeps ``execution_improvement_steps``.
    """
    band, closing = intent.band, intent.action == "close"
    if band is None:
        return _v(RuleCode.BAND, "no price band")
    legs = _priced(intent.legs)
    out = price_checks(legs, band.lo, market, config, closing=closing, warnings=warnings)
    if closing:
        out += _close_price(band.lo, legs, grid_for(legs, market, config))
    else:
        out += _max_gain(band.lo, price_ceiling(legs))
        if band.max_steps > config.execution_improvement_steps:
            steps = config.execution_improvement_steps
            out += _v(RuleCode.BAND, f"{band.max_steps} steps > max {steps}")
    return out + worst_price_checks(legs, band.hi, market, config, closing=closing)


# ---------------------------------------------------------------------------
# Rules for opens only
# ---------------------------------------------------------------------------


class _Open:
    """One open and what it is judged against. Each method is a rule."""

    def __init__(
        self,
        intent: Intent,
        strategy: StrategyFile,
        line: StageLine,
        inputs: OpenInputs,
        config: ArcSettings,
        now: dt.datetime,
    ) -> None:
        self.intent, self.strategy, self.line = intent, strategy, line
        self.inputs, self.account = inputs, inputs.account
        self.config, self.now = config, now
        self.kind = intent.kind
        self.qty = intent.qty or 0
        self.weight = _d(strategy.weight)
        # config/live.yaml may be stricter than the limits here. Missing: see live().
        self.live_limits = config.live_limits if self.kind is TradeKind.LIVE else None

    # -- shared numbers ----------------------------------------------------------

    def _counts(self, strategy_id: str, version: int) -> bool:
        """Does a trade of this strategy version use up the same limits?

        Shadow: each version has its own book, so versions can run side by side. Paper: every
        version of the strategy. Live: everything, because it is one account of real money.
        """
        if self.kind is TradeKind.LIVE:
            return True
        same = strategy_id == self.strategy.id
        return same and (self.kind is TradeKind.PAPER or version == self.strategy.version)

    def _held(self) -> list[Held] | None:
        held = self.inputs.held
        if held is None:
            return None
        return [h for h in held if self._counts(h.strategy_id, h.strategy_version)]

    def _unit_loss(self) -> Decimal:
        """Max loss of one contract at the band's worst price; without a band, for no credit."""
        band = self.intent.band
        return max_loss_usd(self.intent.legs, _ZERO if band is None else band.hi)

    def _new_loss(self) -> Decimal:
        return self._unit_loss() * self.qty

    def _basis(self) -> Decimal | None:
        """What the percentages are taken of; ``None`` when live equity is unknown."""
        own = _d(self.line.limits.account_usd)
        if self.kind is not TradeKind.LIVE:
            return own
        return None if self.account.equity is None else min(own, self.account.equity)

    # -- rules -------------------------------------------------------------------

    def halt(self) -> list[Violation]:
        if self.account.halted or self.account.opens_halted:
            return _v(RuleCode.HALTED, "new trades are stopped")
        return []

    def stage(self) -> list[Violation]:
        """The strategy is the version the owner approved, for this kind of trade.

        Every registered version is also traded in shadow, whatever its stage.
        """
        out: list[Violation] = []
        stamp = (self.intent.strategy_id, self.intent.strategy_version, self.intent.strategy_hash)
        own = self.strategy.hash
        if stamp != (self.strategy.id, self.strategy.version, own) or self.line.hash != own:
            out += _v(
                RuleCode.STRATEGY_STAGE,
                f"{self.intent.strategy_code} is not the approved {self.strategy.label}",
            )
        if self.kind is not TradeKind.SHADOW and self.kind is not self.line.stage:
            out += _v(
                RuleCode.STRATEGY_STAGE,
                f"{self.strategy.label} is at stage {self.line.stage.value}, not {self.kind.value}",
            )
        if self.kind is not TradeKind.SHADOW and self.weight != 1:
            out += _v(RuleCode.STRATEGY_STAGE, f"weight {self.weight} may only trade in shadow")
        return out

    def structure(self) -> list[Violation]:
        """Only a put credit spread on the strategy's own symbol, with no uncovered short."""
        legs = _priced(self.intent.legs)
        kind = classify(legs)
        occ = parse_occ(legs[0].occ_symbol)
        out: list[Violation] = []
        if kind is not StructureKind.VERTICAL_CREDIT or occ.kind is not OptionKind.PUT:
            out += _v(RuleCode.STRUCTURE_NOT_ALLOWED, f"{kind.value} is not a put credit spread")
        if occ.root != self.strategy.underlying:
            out += _v(
                RuleCode.STRUCTURE_NOT_ALLOWED,
                f"{occ.root} is not {self.strategy.underlying}, which the strategy trades",
            )
        if any(leg.ratio != 1 for leg in legs):  # else a ratio of 2 is a second contract
            out += _v(RuleCode.MAX_CONTRACTS, "a leg's ratio is not 1")
        if not is_defined_risk(legs):
            out += _v(RuleCode.ACCOUNT_SHORT_LEG, "a short leg is not covered")
        return out

    def dte(self) -> list[Violation]:
        """Days to expiry as the strategy file sets them, never the same day."""
        s = self.strategy.structure
        expiry = parse_occ(self.intent.legs[0].occ_symbol).expiration
        days = (expiry - self.now.astimezone(ET).date()).days
        lo, hi = max(s.dte - s.dte_tol, 1), s.dte + s.dte_tol
        if lo <= days <= hi:
            return []
        return _v(RuleCode.DTE_WINDOW, f"{days} days to expiry, outside {lo} to {hi}")

    def exit_plan(self) -> list[Violation]:
        """The planned exit fits how the product settles, and is still ahead.

        SPY delivers shares: it is closed the session before expiry. XSP pays cash, so it may
        be held to settlement.
        """
        occ = parse_occ(self.intent.legs[0].occ_symbol)
        settles = PRODUCTS.get(occ.root)
        plan = self.strategy.exit.close_by
        if settles is None:
            return _v(RuleCode.EXIT_PLAN, f"it is not known how {occ.root} settles")
        if not is_session(occ.expiration):
            return _v(RuleCode.EXIT_PLAN, f"no session on the expiry day {occ.expiration}")
        if plan == "cash_settlement":
            if settles is not Settlement.CASH_SETTLE:
                return _v(RuleCode.EXIT_PLAN, f"{occ.root} delivers shares: it cannot be held")
            last = occ.expiration
        else:
            last = previous_session(occ.expiration)
        if last <= self.now.astimezone(ET).date():
            return _v(RuleCode.EXIT_PLAN, f"the exit day {last} is not after today")
        return []

    def one_entry(self) -> list[Violation]:
        """One entry per strategy per window. The stored intent itself does not count."""
        me = self.intent.id
        entries = self.inputs.entries
        if entries is None:
            return _v(RuleCode.DUPLICATE_ENTRY, "earlier entries of this window are unknown")
        if any(h.intent_id == me for h in self.inputs.held or ()):
            return _v(RuleCode.DUPLICATE_ENTRY, "this intent was already traded")
        if any(
            e.window == self.intent.window
            and e.intent_id != me
            and self._counts(e.strategy_id, e.strategy_version)
            for e in entries
        ):
            return _v(RuleCode.DUPLICATE_ENTRY, f"already entered in {self.intent.window}")
        return []

    def contracts(self) -> list[Violation]:
        if self.qty > MAX_CONTRACTS:
            return _v(RuleCode.MAX_CONTRACTS, f"{self.qty} contracts > max {MAX_CONTRACTS}")
        return []

    def trade_loss(self) -> list[Violation]:
        """One contract within the strategy file's limit, the trade within the stage line's."""
        unit, per_unit = self._unit_loss(), _d(self.strategy.structure.max_loss_usd)
        total = self._new_loss() * self.weight
        cap = _d(min(self.line.limits.max_loss_per_trade_usd, MAX_LOSS_USD))
        out: list[Violation] = []
        if unit <= 0:
            out += _v(RuleCode.MAX_TRADE_LOSS, "no possible loss: the price cannot be right")
        if unit > per_unit:
            out += _v(RuleCode.MAX_TRADE_LOSS, f"max loss ${unit} a contract > ${per_unit}")
        if total > cap:
            out += _v(RuleCode.MAX_TRADE_LOSS, f"max loss ${total} > ${cap} a trade")
        return out

    def positions(self) -> list[Violation]:
        """Open spreads, this one included, in full-size spreads and as the stage line counts."""
        held = self._held()
        if held is None:
            return _v(RuleCode.MAX_POSITIONS, "open trades are unknown")
        out: list[Violation] = []
        size = sum((_d(h.weight) * h.qty for h in held), self.weight * self.qty)
        cap = MAX_OPEN[self.kind]
        if self.live_limits is not None:
            cap = min(cap, self.live_limits.max_open_positions)
        if size > cap:
            out += _v(RuleCode.MAX_POSITIONS, f"{size:f} full-size spreads > max {cap}")
        # A strategy on paper keeps its full shadow book: the line's number is for its stage.
        own = self.line.limits.max_open
        if self.kind is self.line.stage and len(held) + 1 > own:
            out += _v(RuleCode.MAX_POSITIONS, f"{len(held) + 1} open spreads > the stage's {own}")
        return out

    def open_risk(self) -> list[Violation]:
        """Max loss of all open trades and this one: at most 40% of the basis."""
        held, basis = self._held(), self._basis()
        if held is None or basis is None:
            return _v(RuleCode.OPEN_RISK_CAP, "open trades or equity are unknown")
        deployed = sum((max_loss_usd(h.legs, h.price) * h.qty * _d(h.weight) for h in held), _ZERO)
        total, cap = deployed + self._new_loss() * self.weight, OPEN_RISK_PCT * basis
        if total > cap:
            return _v(
                RuleCode.OPEN_RISK_CAP,
                f"open risk ${total:.2f} (${deployed:.2f} before) > ${cap:.2f}, "
                f"{OPEN_RISK_PCT:.0%} of ${basis}",
            )
        return []

    def daily_loss(self) -> list[Violation]:
        """Today's loss is below 10% of the basis. Tomorrow starts at zero."""
        pnl, basis = self.account.day_pnl, self._basis()
        if pnl is None or basis is None:
            return _v(RuleCode.DAILY_LOSS, "today's result or equity is unknown")
        pct = DAILY_LOSS_PCT
        if self.live_limits is not None:
            pct = min(pct, self.live_limits.daily_loss_halt_pct)
        if -pnl >= pct * basis:
            return _v(RuleCode.DAILY_LOSS, f"lost ${-pnl:.2f} today, limit ${pct * basis:.2f}")
        return []

    def greeks(self) -> list[Violation]:
        """Net dollar delta and vega after the trade.

        A field left out reads 0.0, and an option without a volatility has all-zero Greeks. So a
        new trade needs both numbers. A held one may have one of them at zero near its expiry.
        """
        g, spot = self.inputs.greeks, self.inputs.spot
        held, basis = self._held(), self._basis()
        out: list[Violation] = []
        if g is None or g.delta == 0 or g.vega == 0:
            out += _v(RuleCode.MISSING_GREEKS, "the new trade has no Greeks")
        if spot is None:
            out += _v(RuleCode.MISSING_SPOT, f"no price for {self.strategy.underlying}")
        if held is None or basis is None:
            out += _v(RuleCode.MISSING_GREEKS, "open trades or equity are unknown")
        if out or g is None or spot is None or held is None or basis is None:
            return out
        size = self.weight * self.qty
        delta, vega = _d(g.delta) * spot * size, _d(g.vega) * size
        for h in held:
            if h.greeks is None or h.spot is None or h.greeks.delta == h.greeks.vega == 0:
                return _v(RuleCode.MISSING_GREEKS, f"open trade {h.intent_id} has no Greeks")
            size = _d(h.weight) * h.qty
            delta += _d(h.greeks.delta) * h.spot * size
            vega += _d(h.greeks.vega) * size
        vega /= _HUNDRED  # per 1.00 of volatility -> per point
        delta_cap, vega_cap = DELTA_CAP_PCT[self.kind] * basis, VEGA_CAP_PCT * basis
        if abs(delta) > delta_cap:
            out += _v(RuleCode.DELTA_CAP, f"net delta ${abs(delta):.0f} > ${delta_cap:.0f}")
        if abs(vega) > vega_cap:
            out += _v(RuleCode.VEGA_CAP, f"net vega ${abs(vega):.2f} a point > ${vega_cap:.2f}")
        return out

    def account_age(self) -> list[Violation]:
        return _account_age(self.account, self.config, self.now)

    def orders(self) -> list[Violation]:
        """The day's order count leaves room for this ladder and for the closes' reserve."""
        if self.kind is TradeKind.SHADOW:
            return []
        used, band = self.account.orders_today, self.intent.band
        if used is None:
            return _v(RuleCode.ORDER_BUDGET, "today's orders are not counted")
        c = self.config
        cap = c.order_budget_daily_max - c.order_budget_close_reserve
        need = 1 if band is None else band.attempts
        if used + need > cap:
            return _v(RuleCode.ORDER_BUDGET, f"needs {need} order(s), {used} of {cap} are used")
        return []

    def buying_power(self) -> list[Violation]:
        if self.kind is TradeKind.SHADOW:
            return []
        have = self.account.buying_power
        if have is None:
            return _v(RuleCode.ACCOUNT_BP, "options buying power is unknown")
        units = sum(leg.ratio for leg in self.intent.legs) * self.qty
        need = self._new_loss() + _d(self.config.gate_fee_per_leg_contract) * units
        if need > have:
            return _v(RuleCode.ACCOUNT_BP, f"needs ${need:.2f}, options buying power is ${have}")
        return []

    def live(self) -> list[Violation]:
        if self.kind is not TradeKind.LIVE:
            return []
        return live_cap_checks(
            contracts=self.qty,
            max_loss=self._new_loss(),
            equity=self.account.equity,
            opens_today=self.account.live_opens_today,
            config=self.config,
        )


def _account_age(account: Account, config: ArcSettings, now: dt.datetime) -> list[Violation]:
    if account.as_of is None:
        return _v(RuleCode.STALE_DATA, "the account was not read")
    return age_check("account", account.as_of, config.account_max_age_seconds, now)


# ---------------------------------------------------------------------------
# evaluate
# ---------------------------------------------------------------------------


def _require(intent: Intent, action: str, now: dt.datetime) -> None:
    if intent.action != action or intent.outcome == "skipped":
        msg = f"not an {action} to judge: {intent.outcome} {intent.action}"
        raise ValueError(msg)
    if now.tzinfo is None or now.utcoffset() is None:
        msg = "the gate needs a timezone-aware `now`"
        raise ValueError(msg)


def _decision(
    intent: Intent, violations: list[Violation], warnings: list[Violation], account: Account
) -> GateDecision:
    return GateDecision(
        proposal_hash=intent.payload_hash,
        passed=not violations,
        violations=[str(v) for v in violations],
        warnings=[str(v) for v in warnings],
        account_snapshot=account.model_dump(mode="json"),
    )


def evaluate_open(
    intent: Intent,
    strategy: StrategyFile,
    line: StageLine,
    inputs: OpenInputs,
    config: ArcSettings,
    *,
    now: dt.datetime,
) -> GateDecision:
    """Every rule for a new trade; the decision lists all violations.

    An intent a strategy rule already blocked is judged the same way: its record then shows
    what the gate would have said. No token is added
    (:func:`arc.gate.intent_token.issue_intent_token`).
    """
    _require(intent, "open", now)
    o = _Open(intent, strategy, line, inputs, config, now)
    out: list[Violation] = []
    try:
        market = _market(intent)
        classify(_priced(intent.legs))
    except Exception as exc:  # noqa: BLE001 - bad symbols or two expiries: fail closed
        out += _v(RuleCode.STRUCTURE_INVALID, f"{type(exc).__name__}: {exc}")
        out += _run("halt", o.halt) + _run("stage", o.stage)
        return _decision(intent, out, [], inputs.account)
    rules = (
        ("halt", o.halt),
        ("venue", lambda: _check_venue(intent.kind, config)),
        ("stage", o.stage),
        ("structure", o.structure),
        ("dte", o.dte),
        ("exit_plan", o.exit_plan),
        ("one_entry", o.one_entry),
        ("contracts", o.contracts),
        ("trade_loss", o.trade_loss),
        ("positions", o.positions),
        ("open_risk", o.open_risk),
        ("daily_loss", o.daily_loss),
        ("greeks", o.greeks),
        ("live", o.live),
        ("buying_power", o.buying_power),
        ("orders", o.orders),
        ("account_age", o.account_age),
        ("ttl", lambda: _check_ttl(intent, config, now)),
        ("quotes", lambda: _check_quotes(intent, market, config, now)),
        ("price", lambda: _check_price(intent, market, config, [])),
    )
    for name, rule in rules:
        out += _run(name, rule)
    return _decision(intent, out, [], inputs.account)


def evaluate_close(
    intent: Intent,
    position: Position,
    account: Account,
    config: ArcSettings,
    *,
    frozen: str | None,
    now: dt.datetime,
) -> GateDecision:
    """Every rule for a close (D218, D220).

    Refused by: a full stop, *frozen* holdings (``HaltSwitch.frozen_reason``), an order that
    does more than reduce *position*, a leg with no usable or only an old quote, and a price
    off the grid or past the limit. An old account read, a wide quote and a used-up order
    count are warnings.
    """
    _require(intent, "close", now)

    def halt() -> list[Violation]:
        return _v(RuleCode.HALTED, "all trading is stopped") if account.halted else []

    def in_doubt() -> list[Violation]:
        return [] if frozen is None else _v(RuleCode.HALTED, f"holdings in doubt: {frozen}")

    def reduces() -> list[Violation]:
        why = position.close_problem(intent)
        return [] if why is None else _v(RuleCode.CLOSE_MISMATCH, why)

    def orders() -> list[Violation]:
        used, cap = account.orders_today, config.order_budget_daily_max
        if intent.kind is TradeKind.SHADOW or (used is not None and used < cap):
            return []
        return _v(RuleCode.ORDER_BUDGET, f"{used} of {cap} orders are used today")

    warnings = _run("account_age", lambda: _account_age(account, config, now))
    warnings += _run("orders", orders)
    market = _market(intent)
    rules = (
        ("halt", halt),
        ("in_doubt", in_doubt),
        ("venue", lambda: _check_venue(intent.kind, config)),
        ("reduces", reduces),
        ("ttl", lambda: _check_ttl(intent, config, now)),
        ("quotes", lambda: _check_quotes(intent, market, config, now)),
        ("price", lambda: _check_price(intent, market, config, warnings)),
    )
    out: list[Violation] = []
    for name, rule in rules:
        out += _run(name, rule)
    return _decision(intent, out, warnings, account)
