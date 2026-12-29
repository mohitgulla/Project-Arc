"""E34.8: the rule set for engine intents, ``arc.gate.intent_rules``.

Part of ``make test-gate`` (100% branch coverage on ``arc.gate``). ``RULES`` holds one accepted
and one refused case per rule for opens, each at its limit where there is one.

The trade is S1's: a $5-wide SPY put spread, 30 days out, sold for $0.45 on a $5,000 basis.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal as D
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from arc.config import ArcSettings
from arc.engine_store.models import Blocker, Intent, Leg, LegQuote, Position, Stage
from arc.gate import intent_rules as G
from arc.gate import rules as old
from arc.gate.band import PriceBand
from arc.gate.intent_token import issue_intent_token
from arc.gate.rules import RuleCode as C
from arc.models import GateDecision, Greeks, LegIntent
from arc.strategies.files import STRATEGIES_DIR, StrategyFile, load_strategy
from arc.strategies.stages import MAX_OPEN, StageLine, load_registry
from arc.structures import format_occ
from arc.utils.calendar import ET

NOW = dt.datetime(2027, 1, 4, 15, 45, tzinfo=ET)  # Monday, the week's first session
EXP = dt.date(2027, 2, 3)  # 30 days on
SEC, MIN, DAY = dt.timedelta(seconds=1), dt.timedelta(minutes=1), dt.timedelta(days=1)
SECRET = b"s" * 32
S1, S3, S5 = (load_strategy(STRATEGIES_DIR / f"{x}.v1.yaml") for x in ("s1", "s3", "s5"))
GREEKS = Greeks(delta=4.0, gamma=-0.5, vega=-900.0, theta=2.0)  # $2,760 of delta at SPY 690


def occ(strike: float, *, root: str = "SPY", exp: dt.date = EXP, kind: str = "put") -> str:
    return format_occ(root, exp, kind, strike)


def spread(short: float = 655, long: float = 650, **kw: Any) -> tuple[Leg, ...]:
    return (
        Leg(occ_symbol=occ(long, **kw), side=LegIntent.LONG),
        Leg(occ_symbol=occ(short, **kw), side=LegIntent.SHORT),
    )


def flip(legs: tuple[Leg, ...]) -> tuple[Leg, ...]:
    other = {LegIntent.LONG: LegIntent.SHORT, LegIntent.SHORT: LegIntent.LONG}
    return tuple(x.model_copy(update={"side": other[x.side]}) for x in legs)


def quotes(legs: tuple[Leg, ...], long: Any = ("1.56", "1.58"), short: Any = ("2.00", "2.04"),
           at: dt.datetime = NOW) -> tuple[LegQuote, ...]:  # fmt: skip
    return tuple(
        LegQuote(occ_symbol=leg.occ_symbol, at=at,
                 bid=None if b is None else D(b), ask=None if a is None else D(a))
        for leg, (b, a) in zip(legs, (long, short), strict=False)
    )  # fmt: skip


def band(lo: str, hi: str, steps: int = 2) -> PriceBand:
    return PriceBand(lo=D(lo), hi=D(hi), max_steps=steps)


def an_open(s: StrategyFile = S1, **kw: Any) -> Intent:
    legs = kw.pop("legs", None) or spread(root=s.underlying)
    base = {
        **s.stamp, "kind": "paper", "action": "open", "window": "2027-01-04", "outcome": "fired",
        "legs": legs, "quotes": quotes(legs), "qty": 1, "created_at": NOW - MIN,
        "band": band("-0.45", "-0.43"), "expires_at": NOW + 10 * MIN,
    }  # fmt: skip
    return Intent(**{**base, **kw})


def held(n: int = 1, **kw: Any) -> G.Held:
    base = {
        "intent_id": f"old-{n}", "strategy_id": "s1", "strategy_version": 1,
        "legs": spread(650 - n, 645 - n), "qty": 1, "price": D("-0.45"), "greeks": GREEKS,
        "spot": D(690),
    }  # fmt: skip
    return G.Held(**{**base, **kw})


def entry(**kw: Any) -> G.Entry:
    base = {"intent_id": "old", "strategy_id": "s1", "strategy_version": 1, "window": "2027-01-04"}
    return G.Entry(**{**base, **kw})


def account(**kw: Any) -> G.Account:
    base = {
        "halted": False, "opens_halted": False, "as_of": NOW, "equity": D(5000), "day_pnl": D(0),
        "buying_power": D(5000), "orders_today": 0, "live_opens_today": 0,
    }  # fmt: skip
    return G.Account(**{**base, **kw})


def line(s: StrategyFile = S1, stage: str = "paper", **limits: Any) -> StageLine:
    cap = {"shadow": 4, "paper": 2, "live": 1}[stage]
    base = {"account_usd": 5000, "max_loss_per_trade_usd": 500, "max_open": cap}
    return StageLine(
        hash=s.hash, stage=stage, limits={**base, **limits},
        account={"shadow": "none", "paper": "alpaca-paper", "live": "robinhood"}[stage],
        approval=None if stage == "shadow" else {"by": "owner", "at": NOW - DAY},
    )  # fmt: skip


def cfg(env: str = "paper", **kw: Any) -> ArcSettings:
    with mock.patch("arc.config._LIVE_ENV_PATH", Path(__file__)):
        return ArcSettings(_env_file=None, env=env, **kw)  # type: ignore[call-arg]


PAPER, LIVE = cfg(), cfg("live")


def judge(  # noqa: PLR0913 - one switch per input
    *,
    kind: str = "paper",
    s: StrategyFile = S1,
    at: StageLine | None = None,
    intent: dict[str, Any] | None = None,
    acct: dict[str, Any] | None = None,
    config: ArcSettings | None = None,
    now: dt.datetime = NOW,
    **inputs: Any,
) -> GateDecision:
    given_ = {"held": (), "entries": (), "greeks": GREEKS, "spot": D(690), **inputs}
    return G.evaluate_open(
        an_open(s, **{"kind": kind, **(intent or {})}),
        s,
        at or line(s, kind),
        G.OpenInputs(account=account(**(acct or {})), **given_),
        config or (LIVE if kind == "live" else PAPER),
        now=now,
    )


def codes(d: GateDecision) -> set[str]:
    return {v.split(":", 1)[0] for v in d.violations}


def legs_of(legs: tuple[Leg, ...], **kw: Any) -> dict[str, Any]:
    return {"legs": legs, "quotes": quotes(legs, **kw)}


XSP = {"s": S3, "kind": "shadow"}
FIFTH = {"s": S5, "kind": "shadow", "at": line(S5, "shadow", max_open=20)}
FIFTHS = tuple(held(n, strategy_id="s5", weight=0.2) for n in range(20))
FLAT_XSP = S3.model_copy(update={"exit": S1.exit})
HELD_SPY = S1.model_copy(update={"exit": S3.exit})
CLOSED_DAY = dt.date(2027, 2, 6)  # a Saturday
SMALL_DELTA, NO_IV = Greeks(delta=0.1, vega=-1.0), Greeks()
WIDE = spread(650, 644)  # $555 at risk
BIG_VEGA = Greeks(delta=1.0, vega=-5000.0)

#: rule, an accepted case, a refused case, the codes of the refusal
RULES: list[tuple[str, dict[str, Any], dict[str, Any], set[C]]] = [
    ("halt", {}, {"acct": {"halted": True}}, {C.HALTED}),
    ("opens halt", {}, {"acct": {"opens_halted": True}}, {C.HALTED}),
    ("venue", {"kind": "live"}, {"kind": "live", "config": PAPER},
     {C.STRATEGY_STAGE, C.LIVE_LIMITS}),
    ("stage", {"at": line(S1, "paper")}, {"at": line(S1, "shadow")}, {C.STRATEGY_STAGE}),
    ("live stage", {"kind": "live"}, {"kind": "live", "at": line(S1, "paper")}, {C.STRATEGY_STAGE}),
    ("approved hash", {}, {"intent": {"strategy_hash": "other"}}, {C.STRATEGY_STAGE}),
    ("structure", {}, {"intent": legs_of(spread(650, 655, kind="call"))},
     {C.STRUCTURE_NOT_ALLOWED}),
    ("symbol", {}, {"intent": legs_of(spread(root="QQQ"))}, {C.STRUCTURE_NOT_ALLOWED}),
    ("days to expiry", {"intent": legs_of(spread(exp=dt.date(2027, 2, 10)))},
     {"intent": legs_of(spread(exp=dt.date(2027, 2, 11)))}, {C.DTE_WINDOW}),
    ("exit: SPY is closed", {}, {"s": HELD_SPY}, {C.EXIT_PLAN}),
    ("exit: XSP may be held", XSP, {"intent": legs_of(spread(root="SPXW"))},
     {C.EXIT_PLAN, C.STRUCTURE_NOT_ALLOWED}),
    ("exit: expiry is a session", {}, {"intent": legs_of(spread(exp=CLOSED_DAY))}, {C.EXIT_PLAN}),
    ("one entry", {"entries": (entry(window="2026-12-28"),)}, {"entries": (entry(),)},
     {C.DUPLICATE_ENTRY}),
    ("one contract", {}, {"intent": {"qty": 2}}, {C.MAX_CONTRACTS, C.MAX_TRADE_LOSS}),
    ("loss per trade", {}, {"intent": legs_of(spread(656, 650))}, {C.MAX_TRADE_LOSS}),
    ("open spreads", {"held": (held(1),)}, {"held": (held(1), held(2))}, {C.MAX_POSITIONS}),
    ("open spreads, stage line", {"at": line(max_open=1)},
     {"at": line(max_open=1), "held": (held(1),)}, {C.MAX_POSITIONS}),
    ("open risk", {"kind": "shadow", "held": tuple(held(i, greeks=SMALL_DELTA) for i in range(3))},
     {"kind": "shadow", "held": tuple(held(i, legs=WIDE, greeks=SMALL_DELTA) for i in range(3))},
     {C.OPEN_RISK_CAP}),
    ("daily loss", {"acct": {"day_pnl": D("-499.99")}}, {"acct": {"day_pnl": D(-500)}},
     {C.DAILY_LOSS}),
    ("delta", {"held": (held(1, greeks=Greeks(delta=10.4, vega=-1.0)),)},
     {"held": (held(1, greeks=Greeks(delta=10.6, vega=-1.0)),)}, {C.DELTA_CAP}),
    ("vega", {"greeks": Greeks(delta=1.0, vega=-5000.0)},
     {"greeks": Greeks(delta=1.0, vega=-5001.0)},
     {C.VEGA_CAP}),
    ("Greeks", {}, {"greeks": NO_IV}, {C.MISSING_GREEKS}),
    ("buying power", {"acct": {"buying_power": D("457.10")}},
     {"acct": {"buying_power": D("457.09")}}, {C.ACCOUNT_BP}),
    ("orders today", {"acct": {"orders_today": 172}}, {"acct": {"orders_today": 173}},
     {C.ORDER_BUDGET}),
    ("account age", {"acct": {"as_of": NOW - 300 * SEC}}, {"acct": {"as_of": NOW - 301 * SEC}},
     {C.STALE_DATA}),
    ("order expiry", {"intent": {"expires_at": NOW + 20 * MIN}},
     {"intent": {"expires_at": NOW + 21 * MIN}}, {C.APPROVAL_TTL}),
    ("quote age", {"intent": {"quotes": quotes(spread(), at=NOW - 60 * SEC)}},
     {"intent": {"quotes": quotes(spread(), at=NOW - 61 * SEC)}}, {C.STALE_DATA}),
    ("quoted spread", {"intent": {"quotes": quotes(spread(), short=("1.98", "2.06"))}},
     {"intent": {"quotes": quotes(spread(), short=("1.85", "2.15"))}}, {C.SPREAD}),
    ("inside the market", {"intent": {"band": band("-0.48", "-0.42")}},
     {"intent": {"band": band("-0.49", "-0.42")}}, {C.LIMIT_OUTSIDE_NBBO}),
    ("price band", {"intent": {"band": band("-0.45", "-0.42")}},
     {"intent": {"band": band("-0.45", "-0.41")}}, {C.BAND}),
    ("band steps", {"intent": {"band": band("-0.45", "-0.42", 3)}},
     {"intent": {"band": band("-0.45", "-0.42", 4)}}, {C.BAND}),
    ("price grid", {"config": cfg(ticks={"mleg": "0.05"}),
                    "intent": {"band": band("-0.45", "-0.45", 0)}},
     {"config": cfg(ticks={"mleg": "0.05"}), "intent": {"band": band("-0.44", "-0.44", 0)}},
     {C.TICK, C.BAND}),
    ("a credit is left", {}, {"intent": {"quotes": quotes(spread(), short=("1.56", "1.58")),
                                         "band": band("0.00", "0.00", 0)}},
     {C.NO_MAX_GAIN, C.BAND}),
    ("live floor", {"kind": "live", "acct": {"equity": D(2000)}},
     {"kind": "live", "acct": {"equity": D("1999.99")}}, {C.LIVE_EQUITY_FLOOR}),
    ("live opens a day", {"kind": "live", "acct": {"live_opens_today": 1}},
     {"kind": "live", "acct": {"live_opens_today": 2}}, {C.LIVE_OPENS_PER_DAY}),
]  # fmt: skip


@pytest.mark.parametrize(("accept", "refuse", "want"), [r[1:] for r in RULES],
                         ids=[r[0] for r in RULES])  # fmt: skip
def test_each_rule_accepts_and_refuses(accept: Any, refuse: Any, want: set[C]) -> None:
    ok = judge(**accept)
    assert ok.passed, ok.violations
    no = judge(**refuse)
    assert not no.passed
    assert codes(no) == {c.value for c in want}, no.violations


# --- the owner's numbers -----------------------------------------------------------------------


def test_paper_first_second_and_third_open() -> None:
    """The third is refused for the count of spreads alone: 40% of $5,000 would hold four."""
    assert judge().passed
    assert judge(held=(held(1),)).passed
    assert codes(judge(held=(held(1), held(2)))) == {"max_open_positions"}


def test_an_open_the_day_after_a_loss_passes() -> None:
    """Wash sale is gone: only today's loss counts."""
    assert not judge(acct={"day_pnl": D(-520)}).passed
    assert judge(acct={"day_pnl": D(0), "equity": D(4480)}).passed


def test_shadow_holds_four_and_live_holds_one() -> None:
    three = tuple(held(n) for n in range(3))
    assert judge(kind="shadow", held=three).passed
    cheap = {"greeks": SMALL_DELTA}
    four = tuple(held(n, qty=1, price=D("-1.60"), **cheap) for n in range(4))  # $1,360 at risk
    assert codes(judge(kind="shadow", held=four)) == {"max_open_positions"}
    assert MAX_OPEN[Stage.LIVE] == 1
    assert "max_open_positions" in codes(judge(kind="live", held=(held(1),)))


def test_a_fifth_of_a_contract_counts_as_a_fifth() -> None:
    """S5 holds up to 20 small trades: the same size as four full ones."""
    assert judge(**FIFTH, held=FIFTHS[:19]).passed
    assert codes(judge(**FIFTH, held=FIFTHS)) == {"max_open_positions"}


def test_a_dear_contract_is_refused_even_at_a_fifth() -> None:
    wide = legs_of(spread(656, 650))
    assert codes(judge(**FIFTH, intent=wide)) == {"max_loss_per_trade"}


def test_the_stage_line_can_lower_the_loss_per_trade() -> None:
    assert codes(judge(at=line(max_loss_per_trade_usd=400))) == {"max_loss_per_trade"}


def test_live_uses_the_lower_of_5000_and_real_equity() -> None:
    small = {"equity": D(3000), "day_pnl": D(-300)}
    assert codes(judge(kind="live", acct=small)) == {"daily_loss_halt"}
    rich = {"equity": D(90_000), "day_pnl": D(-500)}
    assert codes(judge(kind="live", acct=rich)) == {"daily_loss_halt"}
    assert judge(acct={"equity": D(90_000), "day_pnl": D(-499)}).passed  # paper: always $5,000


def test_live_yaml_may_only_be_stricter() -> None:
    limits = LIVE.live_limits
    assert limits is not None
    strict = LIVE.model_copy(
        update={"live_limits": limits.model_copy(update={"daily_loss_halt_pct": D("0.05")})}
    )
    loose = LIVE.model_copy(
        update={"live_limits": limits.model_copy(update={"daily_loss_halt_pct": D("0.20")})}
    )
    assert codes(judge(kind="live", config=strict, acct={"day_pnl": D(-250)})) == {
        "daily_loss_halt"
    }
    assert codes(judge(kind="live", config=loose, acct={"day_pnl": D(-500)})) == {"daily_loss_halt"}


def test_no_setting_changes_a_limit() -> None:
    """The old set's knobs reach neither the 40% cap, the 10% halt, nor the counts."""
    loose = cfg(max_open_risk_pct=1.0, daily_loss_halt_pct=0.9, max_open_positions=10,
                portfolio_vega_cap_pct=1.0)  # fmt: skip
    d = judge(config=loose, held=(held(1, qty=4), held(2)), acct={"day_pnl": D(-500)},
              greeks=BIG_VEGA)  # fmt: skip
    assert codes(d) >= {
        "max_open_positions", "open_risk_cap", "daily_loss_halt", "portfolio_vega_cap"
    }  # fmt: skip


# --- what counts for whom ----------------------------------------------------------------------

V2 = {"strategy_version": 2}
OTHER = {"strategy_id": "s4"}


@pytest.mark.parametrize(
    ("kind", "other", "counts"),
    [
        ("shadow", OTHER, False),
        ("shadow", V2, False),
        ("paper", OTHER, False),
        ("paper", V2, True),
        ("live", OTHER, True),
        ("live", V2, True),
    ],
)
def test_whose_trades_use_up_the_limits(kind: str, other: dict[str, Any], counts: bool) -> None:
    n = MAX_OPEN[Stage(kind)]
    full = judge(kind=kind, held=tuple(held(i, **other) for i in range(n)))
    assert ("max_open_positions" in codes(full)) is counts
    again = judge(kind=kind, entries=(entry(**other),))
    assert ("duplicate_entry" in codes(again)) is counts


def test_the_judged_intent_is_not_its_own_duplicate() -> None:
    mine = {"id": "me"}
    assert judge(intent=mine, entries=(entry(intent_id="me"),)).passed
    traded = judge(intent=mine, entries=(entry(intent_id="me"),), held=(held(1, intent_id="me"),))
    assert codes(traded) == {"duplicate_entry"}


def test_a_strategy_on_paper_keeps_its_full_shadow_book() -> None:
    three = tuple(held(n) for n in range(3))
    assert judge(kind="shadow", at=line(S1, "paper"), held=three).passed


# --- missing inputs ----------------------------------------------------------------------------

MISSING: list[tuple[dict[str, Any], set[str]]] = [
    ({"held": None}, {"max_open_positions", "open_risk_cap", "missing_greeks"}),
    ({"held": (held(1, greeks=None),)}, {"missing_greeks"}),
    ({"held": (held(1, spot=None),)}, {"missing_greeks"}),
    ({"entries": None}, {"duplicate_entry"}),
    ({"greeks": None}, {"missing_greeks"}),
    ({"spot": None}, {"missing_spot"}),
    ({"acct": {"as_of": None}}, {"stale_data"}),
    ({"acct": {"day_pnl": None}}, {"daily_loss_halt"}),
    ({"acct": {"buying_power": None}}, {"account_profile_buying_power"}),
    ({"acct": {"orders_today": None}}, {"order_budget"}),
    ({"intent": {"outcome": "blocked", "blockers": (Blocker(source="rule", code="uptrend"),),
                 "band": None}}, {"price_band"}),
    ({"intent": {"outcome": "blocked", "blockers": (Blocker(source="rule", code="uptrend"),),
                 "expires_at": None}}, {"approval_ttl"}),
    ({"kind": "live", "acct": {"live_opens_today": None}}, {"live_max_opens_per_day"}),
    ({"kind": "live", "acct": {"equity": None}},
     {"live_equity_floor", "open_risk_cap", "daily_loss_halt", "missing_greeks"}),
]  # fmt: skip


@pytest.mark.parametrize(("case", "want"), MISSING)
def test_a_missing_input_refuses_an_open(case: dict[str, Any], want: set[str]) -> None:
    assert codes(judge(**case)) == want


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("quote", [(None, "1.58"), ("1.56", None)])
def test_an_open_needs_both_sides_of_both_legs(side: str, quote: Any) -> None:
    d = judge(intent={"quotes": quotes(spread(), **{side: quote})})
    assert "stale_data" in codes(d)


def test_shadow_needs_no_broker_account() -> None:
    none = {"equity": None, "buying_power": None, "orders_today": None, "live_opens_today": None}
    assert judge(kind="shadow", acct=none, intent={"expires_at": None}).passed


def test_live_without_its_limits_file_is_refused() -> None:
    bare = LIVE.model_copy(update={"live_limits": None})
    assert codes(judge(kind="live", config=bare)) == {"live_limits"}


# --- structure and exit ------------------------------------------------------------------------


def test_an_uncovered_short_is_refused_whatever_the_account_profile() -> None:
    """The margin profile's ``allow_short_legs: any`` skips the old check."""
    one = (Leg(occ_symbol=occ(655), side=LegIntent.SHORT),)
    qs = quotes(one, long=("2.00", "2.04"))
    d = judge(intent={"legs": one, "quotes": qs}, config=cfg(account_profile="margin"))
    assert codes(d) >= {"account_profile_short_leg", "structure_not_allowed", "max_loss_per_trade"}


def test_an_unbounded_loss_is_refused() -> None:
    call = (Leg(occ_symbol=occ(720, kind="call"), side=LegIntent.SHORT),)
    d = judge(intent={"legs": call, "quotes": quotes(call, long=("2.00", "2.04"))})
    assert not d.passed and any("unbounded" in v for v in d.violations)


def test_legs_of_two_expiries_are_not_judged_further() -> None:
    legs = (spread()[0], spread(exp=dt.date(2027, 2, 5))[1])
    d = judge(intent=legs_of(legs), acct={"halted": True})
    assert codes(d) == {"structure_invalid", "halted"}


def test_the_exit_day_must_be_ahead() -> None:
    """On the session before expiry a SPY spread would have to close the moment it opens."""
    soon = S1.model_copy(
        update={"structure": S1.structure.model_copy(update={"dte": 1, "dte_tol": 1})}
    )
    tomorrow, day_after = legs_of(spread(exp=NOW.date() + DAY)), NOW.date() + 2 * DAY
    assert codes(judge(s=soon, intent=tomorrow)) == {"exit_plan"}
    assert judge(s=soon, intent=legs_of(spread(exp=day_after))).passed


def test_xsp_may_also_be_closed_early() -> None:
    assert judge(s=FLAT_XSP, kind="shadow").passed


# --- the decision ------------------------------------------------------------------------------


def test_a_pass_gets_its_token_and_a_blocked_intent_never_does() -> None:
    i = an_open()
    inputs = G.OpenInputs(account=account(), held=(), entries=(), greeks=GREEKS, spot=D(690))
    d = G.evaluate_open(i, S1, line(), inputs, PAPER, now=NOW)
    assert d.passed and d.token is None and d.proposal_hash == i.payload_hash
    assert d.account_snapshot["day_pnl"] == "0"
    assert issue_intent_token(d, i, secret=SECRET, now=NOW).token


def test_every_violation_is_listed() -> None:
    d = judge(
        acct={"halted": True, "day_pnl": D(-900)}, held=(held(1), held(2)), entries=(entry(),)
    )
    assert codes(d) == {"halted", "daily_loss_halt", "max_open_positions", "duplicate_entry"}


def test_a_rule_that_raises_refuses() -> None:
    with mock.patch.object(G, "is_session", side_effect=RuntimeError("calendar")):
        assert codes(judge()) == {"rule_error"}


def test_the_two_rule_sets_do_not_mix() -> None:
    """The old set takes a proposal and cannot judge an intent, so the engine has one choice."""
    with pytest.raises(AttributeError):
        old.evaluate(an_open(), account(), None, PAPER, market=None, now=NOW)  # type: ignore[arg-type]
    from tests.test_gate import make_proposal

    with pytest.raises(AttributeError):
        inputs = G.OpenInputs(account=account(), held=(), entries=(), greeks=GREEKS, spot=D(690))
        G.evaluate_open(make_proposal(), S1, line(), inputs, PAPER, now=NOW)  # type: ignore[arg-type]


def test_only_an_open_with_an_aware_clock_is_judged() -> None:
    inputs = G.OpenInputs(account=account(), held=(), entries=(), greeks=GREEKS, spot=D(690))
    skipped = an_open(outcome="skipped", reason="no quote", band=None)
    for bad in (a_close(), skipped):
        with pytest.raises(ValueError, match="not an open"):
            G.evaluate_open(bad, S1, line(), inputs, PAPER, now=NOW)
    with pytest.raises(ValueError, match="timezone"):
        G.evaluate_open(an_open(), S1, line(), inputs, PAPER, now=NOW.replace(tzinfo=None))


def test_every_registered_strategy_passes_in_shadow() -> None:
    ready = load_registry().ready
    assert sorted(ready) == ["s1.v1", "s2.v1", "s3.v1", "s4.v1", "s5.v1"]
    for s, at in ready.values():
        d = judge(s=s, kind="shadow", at=at)
        assert d.passed, (s.label, d.violations)


# --- closes ------------------------------------------------------------------------------------


def pos(**kw: Any) -> Position:
    base = {
        **S1.stamp, "id": "p1", "kind": "paper", "intent_id": "old", "legs": spread(), "qty": 1,
        "entry_price": D("-0.45"), "settlement": "flat_by", "expiry": EXP, "opened_at": NOW - DAY,
    }  # fmt: skip
    return Position(**{**base, **kw})


def a_close(**kw: Any) -> Intent:
    legs = flip(spread())
    base: dict[str, Any] = {"action": "close", "window": None, "position_id": "p1", "legs": legs,
                            "quotes": quotes(legs), "band": band("0.45", "0.48", 9)}  # fmt: skip
    return an_open(**{**base, **kw})


def shut(
    *,
    position: Position | None = None,
    acct: G.Account | None = None,
    frozen: str | None = None,
    config: ArcSettings = PAPER,
    **kw: Any,
) -> GateDecision:
    return G.evaluate_close(
        a_close(**kw), position or pos(), acct or account(), config, frozen=frozen, now=NOW
    )


#: Nothing is known but the halts, and every limit for opens is used up.
BLANK = G.Account(halted=False, opens_halted=True)


def test_a_close_passes_when_nothing_else_is_known() -> None:
    d = shut(acct=BLANK)
    assert d.passed, d.violations
    assert {w.split(":", 1)[0] for w in d.warnings} == {"stale_data", "order_budget"}


@given(
    pnl=st.none() | st.integers(-9000, 0).map(D),
    equity=st.none() | st.integers(-100, 9000).map(D),
    power=st.none() | st.integers(0, 100).map(D),
    orders=st.none() | st.integers(0, 500),
    opens=st.none() | st.integers(0, 9),
    age=st.none() | st.integers(0, 90_000),
)
def test_no_account_value_refuses_a_close(  # noqa: PLR0913
    pnl: Any, equity: Any, power: Any, orders: Any, opens: Any, age: Any
) -> None:
    a = account(day_pnl=pnl, equity=equity, buying_power=power, orders_today=orders,
                live_opens_today=opens, opens_halted=True,
                as_of=None if age is None else NOW - age * SEC)  # fmt: skip
    assert shut(acct=a).passed


def test_a_close_after_a_loss_passes_at_the_full_width() -> None:
    """$0.45 was received, the spread is now worth its whole $5: it can still be closed."""
    legs = flip(spread())
    deep = quotes(legs, long=("18.00", "22.60"), short=("23.00", "27.70"))
    d = shut(quotes=deep, band=band("5.00", "5.02"), acct=account(day_pnl=D(-455)))
    assert d.passed, d.violations
    assert any("spread_too_wide" in w for w in d.warnings)
    over = shut(quotes=deep, band=band("5.00", "5.03"))
    assert codes(over) == {"price_band"}
    above = shut(quotes=deep, band=band("5.03", "5.03"))
    assert codes(above) == {"limit_no_max_gain", "price_band"}


REFUSED: list[tuple[str, dict[str, Any], set[str]]] = [
    ("full stop", {"acct": account(halted=True)}, {"halted"}),
    ("holdings in doubt", {"frozen": "not held in full"}, {"halted"}),
    ("another position", {"position": pos(id="p2")}, {"close_mismatch"}),
    ("already closed", {"position": pos(qty=0, closed_at=NOW)}, {"close_mismatch"}),
    ("other venue", {"config": LIVE}, {"strategy_stage"}),
    ("expired", {"expires_at": NOW - 30 * SEC}, {"approval_ttl"}),
    ("old quote", {"quotes": quotes(flip(spread()), at=NOW - 61 * SEC)}, {"stale_data"}),
    ("short leg has no ask", {"quotes": quotes(flip(spread()), short=("2.00", None))},
     {"stale_data", "spread_too_wide"}),
    ("outside the market", {"band": band("0.45", "0.49")}, {"price_band"}),
]  # fmt: skip


@pytest.mark.parametrize(("case", "want"), [r[1:] for r in REFUSED], ids=[r[0] for r in REFUSED])
def test_what_refuses_a_close(case: dict[str, Any], want: set[str]) -> None:
    assert codes(shut(**case)) == want


def test_a_worthless_long_leg_does_not_hold_up_a_close() -> None:
    legs = flip(spread())
    no_bid = quotes(legs, long=(None, "0.05"), short=("0.10", "0.14"))
    assert shut(quotes=no_bid, band=band("0.12", "0.14")).passed
    no_ask = quotes(legs, long=("0.03", None), short=("0.10", "0.14"))
    assert shut(quotes=no_ask, band=band("0.09", "0.11")).passed
    short_no_bid = quotes(legs, long=(None, "0.02"), short=(None, "0.02"))
    assert shut(quotes=short_no_bid, band=band("0.01", "0.02")).passed


def test_a_shadow_close_needs_no_order_count_or_expiry() -> None:
    d = shut(kind="shadow", expires_at=None, position=pos(kind="shadow"),
             acct=account(orders_today=None))  # fmt: skip
    assert d.passed and d.warnings == []


def test_only_a_close_is_judged_as_one() -> None:
    with pytest.raises(ValueError, match="not an? close"):
        G.evaluate_close(an_open(), pos(), account(), PAPER, frozen=None, now=NOW)


# --- properties --------------------------------------------------------------------------------


@given(st.integers(1, 499), st.integers(1, 40))
def test_max_loss_is_the_width_less_the_credit(cents: int, width: int) -> None:
    legs = spread(655, 655 - width)
    assert G.max_loss_usd(legs, D(-cents) / 100) == max(width * 100 - cents, 0)


@given(
    st.lists(st.tuples(st.integers(1, 499), st.sampled_from([0.2, 0.5, 1.0])), max_size=8),
    st.sampled_from(["shadow", "paper", "live"]),
)
def test_a_pass_never_exceeds_the_risk_limits(book: list[tuple[int, float]], kind: str) -> None:
    trades = tuple(
        held(n, price=D(-c) / 100, weight=w, greeks=SMALL_DELTA) for n, (c, w) in enumerate(book)
    )
    d = judge(kind=kind, held=trades)
    risk = sum((D(500 - c) * D(str(w)) for c, w in book), D(457))
    size = sum((D(str(w)) for _, w in book), D(1))
    # The stage line also counts trades, whatever their weight, against the same number.
    fits = risk <= 2000 and size <= MAX_OPEN[Stage(kind)] and len(book) < MAX_OPEN[Stage(kind)]
    assert d.passed is fits, (d.violations, risk, size)


# --- found in review ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["paper", "live"])
def test_a_leg_ratio_is_not_a_way_to_a_second_contract(kind: str) -> None:
    legs = tuple(x.model_copy(update={"ratio": 2}) for x in spread(655, 653))
    d = judge(kind=kind, intent={**legs_of(legs), "band": band("-0.45", "-0.43")})
    assert "max_contracts" in codes(d)


def test_held_contracts_count_as_spreads() -> None:
    assert codes(judge(held=(held(1, qty=2),))) == {"max_open_positions"}


@pytest.mark.parametrize("g", [Greeks(), Greeks(vega=-900.0), Greeks(delta=4.0)])
def test_greeks_left_out_are_missing_not_zero(g: Greeks) -> None:
    assert codes(judge(greeks=g)) == {"missing_greeks"}


def test_a_held_trade_without_greeks_is_not_riskless() -> None:
    assert codes(judge(held=(held(1, greeks=Greeks()),))) == {"missing_greeks"}


def test_a_quote_of_zero_is_a_missing_side() -> None:
    assert "stale_data" in codes(judge(intent={"quotes": quotes(spread(), long=("0", "0.05"))}))
    legs = flip(spread())
    no_ask = quotes(legs, long=("0.03", "0"), short=("0.10", "0.14"))
    assert shut(quotes=no_ask, band=band("0.09", "0.11")).passed
    assert "stale_data" in codes(shut(quotes=quotes(legs, short=("2.00", "0"))))


def test_a_credit_above_the_width_is_a_bad_price() -> None:
    qs = quotes(spread(), short=("8.60", "8.70"))
    d = judge(intent={"quotes": qs, "band": band("-7.05", "-7.05", 0)})
    assert codes(d) == {"max_loss_per_trade"}


def test_a_part_size_strategy_never_leaves_shadow() -> None:
    assert "strategy_stage" in codes(judge(s=S5, at=line(S5, "paper")))


def test_the_stage_line_must_name_the_same_file() -> None:
    other = line().model_copy(update={"hash": "other"})
    assert codes(judge(at=other)) == {"strategy_stage"}


def test_a_late_expiry_refuses_an_open_and_not_a_close() -> None:
    late = NOW + 21 * MIN
    assert codes(judge(intent={"expires_at": late})) == {"approval_ttl"}
    assert shut(expires_at=late).passed


@pytest.mark.parametrize(("days", "ok"), [(22, False), (23, True), (37, True), (38, False)])
def test_days_to_expiry_has_two_ends(days: int, ok: bool) -> None:
    exp = NOW.date() + days * DAY
    got = codes(judge(intent=legs_of(spread(exp=exp))))
    assert ("dte_window" not in got) is ok


def test_days_are_counted_in_new_york() -> None:
    """20:00 in New York is already the next day in UTC."""
    late = dt.datetime(2027, 1, 4, 20, tzinfo=ET)
    kw = {"created_at": late - MIN, "expires_at": late + MIN}

    def at(s: StrategyFile, exp: dt.date) -> set[str]:
        legs = spread(exp=exp)
        intent = {**kw, "legs": legs, "quotes": quotes(legs, at=late)}
        return codes(judge(s=s, now=late, acct={"as_of": late}, intent=intent))

    assert at(S1, NOW.date() + 38 * DAY) >= {"dte_window"}
    soon = S1.model_copy(
        update={"structure": S1.structure.model_copy(update={"dte": 2, "dte_tol": 1})}
    )
    assert at(soon, NOW.date() + 2 * DAY) == set()


@pytest.mark.parametrize(("kind", "times"), [("shadow", 5), ("paper", 2), ("live", 2)])
@pytest.mark.parametrize("sign", [1, -1])
def test_the_delta_cap_of_each_kind_in_both_directions(kind: str, times: int, sign: int) -> None:
    cap = times * 5000 / 690
    for part, ok in ((0.99, True), (1.01, False)):
        d = judge(kind=kind, greeks=Greeks(delta=sign * part * cap, vega=-1.0))
        assert codes(d) == (set() if ok else {"portfolio_delta_cap"})


def test_the_vega_cap_in_both_directions() -> None:
    assert codes(judge(greeks=Greeks(delta=1.0, vega=5001.0))) == {"portfolio_vega_cap"}


def test_greeks_scale_with_contracts_and_weight() -> None:
    six = Greeks(delta=6.0, vega=-1.0)
    assert "portfolio_delta_cap" in codes(judge(held=(held(1, qty=2, greeks=six),)))
    fifth = held(1, strategy_id="s5", weight=0.2, greeks=Greeks(delta=100.0, vega=-1.0))
    big = Greeks(delta=100.0, vega=-1.0)  # $69,000 whole, $13,800 at a fifth
    assert judge(**FIFTH, greeks=big).passed
    assert codes(judge(**FIFTH, greeks=big, held=(fifth,))) == {"portfolio_delta_cap"}


def test_small_live_equity_lowers_every_percentage() -> None:
    small = {"equity": D(2000)}
    d = judge(kind="live", acct=small, greeks=Greeks(delta=6.0, vega=-2500.0))
    assert codes(d) == {"portfolio_delta_cap", "portfolio_vega_cap"}
    d = judge(kind="live", acct=small, held=(held(1),))
    assert codes(d) == {"max_open_positions", "open_risk_cap", "portfolio_delta_cap"}


def test_the_live_caps_see_the_size_and_the_loss() -> None:
    two = judge(kind="live", intent={"qty": 2})
    assert codes(two) >= {"live_max_contracts", "live_per_trade_max_loss"}


def test_a_close_warns_when_the_order_count_is_used_up() -> None:
    d = shut(acct=account(orders_today=PAPER.order_budget_daily_max))
    assert d.passed and [w.split(":")[0] for w in d.warnings] == ["order_budget"]
    assert shut(acct=account(orders_today=PAPER.order_budget_daily_max - 1)).warnings == []


def test_a_close_needs_an_aware_clock() -> None:
    with pytest.raises(ValueError, match="timezone"):
        G.evaluate_close(
            a_close(), pos(), account(), PAPER, frozen=None, now=NOW.replace(tzinfo=None)
        )


def test_an_expiry_without_a_time_zone_is_refused() -> None:
    naive = (NOW + MIN).replace(tzinfo=None)
    assert [v.code for v in old.ttl_check(naive, PAPER, NOW)] == [C.APPROVAL_TTL]
