"""D218: what the gate asks of a close (E34.3).

Part of ``make test-gate`` (100% branch coverage on ``arc.gate``). A close may cost up to
the spread width plus one price increment per leg; a wide quote and an old account read
warn; old leg quotes still fail. Opens keep every old rule.

The structure is the baseline SPY 570/565 bull put ($5 wide), closed by buying the 570 put
and selling the 565 put.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st

from arc.config import TickRules
from arc.gate import Portfolio, RuleCode
from arc.gate import rules as R
from arc.gate.band import PriceBand
from arc.models import Leg, LegIntent
from arc.structures import analyze
from tests import test_gate as G

NOW = G.NOW
TICK = D("0.01")
CAP = D("5.02")  # $5 width + one $0.01 net-price tick per leg
HELD = Portfolio(legs={G.SP: -2, G.LP: 2})
#: Deep in the money with wide quotes: the closing combo's mid is 5.05, above the width.
DEEP = {G.SP: G.quote("20.00", "22.10"), G.LP: G.quote("15.00", "17.00")}


def flip(side: LegIntent) -> LegIntent:
    return LegIntent.SHORT if side == LegIntent.LONG else LegIntent.LONG


def closing_legs() -> list[Leg]:
    return [
        leg.model_copy(update={"side": flip(leg.side), "premium": D("1")})
        for leg in G.bull_put().legs
    ]


def closing(limit: str):  # noqa: ANN201 - the test proposal
    legs = closing_legs()
    return G.make_proposal(
        structure=analyze(legs, as_of=G.AS_OF),
        limit_price=D(limit),
        sizing=G.Sizing(contracts=2, notional=abs(D(limit)) * 200, pct_equity=0.0),
    )


def gate(limit: str, quotes=None, *, is_close: bool = True, band=None, acct=None):  # noqa: ANN001, ANN201
    return R.evaluate(
        closing(limit),
        acct or G.acct(),
        HELD,
        G.cfg(),
        market=G.mkt(quotes=quotes or DEEP),
        now=NOW,
        closing=is_close,
        band=band,
    )


# ---------------------------------------------------------------------------
# The price cap
# ---------------------------------------------------------------------------


def test_cap_is_the_width_plus_one_tick_per_leg() -> None:
    legs = closing_legs()
    assert R.price_ceiling(legs) == D("5")
    assert R.close_price_cap(legs, TICK) == CAP
    assert R.close_price_cap(legs, D("0.05")) == D("5.10")


def test_cap_of_a_debit_spread_sold_is_a_tick_per_leg_paid() -> None:
    """Selling a worthless debit spread may cost a cent a leg, never more."""
    sold = [leg.model_copy(update={"side": flip(leg.side)}) for leg in closing_legs()]
    assert R.close_price_cap(sold, TICK) == D("0.02")


def test_cap_of_a_single_leg() -> None:
    one = closing_legs()
    sell = [x for x in one if x.side == LegIntent.SHORT]
    buy = [x.model_copy(update={"occ_symbol": x.occ_symbol.replace("P0", "C0")})
           for x in one if x.side == LegIntent.LONG]  # fmt: skip
    assert R.close_price_cap(sell, TICK) == D("-0.01")  # an order to sell needs a price
    assert R.close_price_cap(buy, TICK) is None  # a naked short call has no bound
    assert R.close_limit(D("40"), buy, TICK) == D("40")


def test_a_limit_at_the_width_passes_and_above_the_cap_fails() -> None:
    """Defect 3: the gate refused any close priced at or above the width."""
    at_width = gate("5.00")
    assert at_width.passed, at_width.violations
    assert gate("5.02").passed
    over = gate("5.03")
    assert not over.passed and G.codes(over) == [RuleCode.NO_MAX_GAIN.value]
    assert "5.02" in over.violations[0]


def test_the_same_price_still_fails_as_an_open() -> None:
    d = gate("5.00", is_close=False)
    assert RuleCode.NO_MAX_GAIN.value in G.codes(d)


def test_a_mid_above_the_cap_is_worked_at_the_cap() -> None:
    """Every quote puts the combo above the cap: the limit sits below its low, and passes."""
    rich = {G.SP: G.quote("20.00", "20.10"), G.LP: G.quote("14.00", "14.10")}  # combo 5.90-6.10
    legs = closing_legs()
    assert R.close_limit(D("6.00"), legs, TICK) == CAP
    d = gate(str(CAP), rich)
    assert d.passed, d.violations
    low = gate("4.90", rich)  # below the cap and below the market: still outside the NBBO
    assert G.codes(low) == [RuleCode.LIMIT_OUTSIDE_NBBO.value]


# ---------------------------------------------------------------------------
# The band: mid to the full spread, up to the cap
# ---------------------------------------------------------------------------


def test_band_reaches_the_full_spread_whatever_the_open_reach_is() -> None:
    """Point 4. An open keeps ``execution_band_reach``; a close always goes to the far touch."""
    q = {G.SP: G.quote("2.00", "2.60"), G.LP: G.quote("1.00", "1.40")}  # combo 0.60-1.60
    c = G.cfg(execution_band_reach=0.5)
    legs = closing_legs()
    full = R.price_band(legs, D("1.10"), G.mkt(quotes=q), c, closing=True)
    assert (full.lo, full.hi) == (D("1.10"), D("1.60"))
    assert R.price_band(legs, D("1.10"), G.mkt(quotes=q), c).hi == D("1.35")


def test_band_stops_at_the_cap() -> None:
    band = R.price_band(closing_legs(), D("4.80"), G.mkt(quotes=DEEP), G.cfg(), closing=True)
    assert band.hi == CAP  # the far touch is 7.10
    d = gate("4.80", band=band)
    assert d.passed, d.violations


def test_a_band_above_the_cap_fails() -> None:
    bad = PriceBand(lo=D("4.80"), hi=D("5.03"), max_steps=2)
    d = gate("4.80", band=bad)
    assert not d.passed and G.codes(d) == [RuleCode.BAND.value]
    assert "worst price" in d.violations[0] and "5.02" in d.violations[0]


# ---------------------------------------------------------------------------
# Warnings
# ---------------------------------------------------------------------------


def test_a_wide_quote_warns_on_a_close_and_fails_an_open() -> None:
    """Defect 1, at the gate."""
    d = gate("5.00")
    assert d.passed
    assert {w.split(":", 1)[0] for w in d.warnings} == {RuleCode.SPREAD.value}
    o = gate("5.00", is_close=False)
    assert RuleCode.SPREAD.value in G.codes(o) and o.warnings == []


def test_an_old_account_read_warns_on_a_close_and_fails_an_open() -> None:
    old = G.acct(as_of=NOW - dt.timedelta(hours=3))
    d = gate("5.00", acct=old)
    assert d.passed, d.violations
    assert any("account snapshot" in w for w in d.warnings)
    o = gate("5.00", acct=old, is_close=False)
    assert RuleCode.STALE_DATA.value in G.codes(o)


def test_an_old_leg_quote_still_fails_a_close() -> None:
    old = {"as_of": NOW - dt.timedelta(hours=1)}
    stale = {k: q.model_copy(update=old) for k, q in DEEP.items()}
    d = gate("5.00", stale)
    assert not d.passed and RuleCode.STALE_DATA.value in G.codes(d)


def test_the_checks_work_without_a_warning_list() -> None:
    """The rules are public functions: a caller that wants no warnings passes none."""
    p, m, c = closing("5.00"), G.mkt(quotes=DEEP), G.cfg()
    assert R.check_spread_tick(p, R.derive(p), m, c, closing=True) == []
    old = G.acct(as_of=NOW - dt.timedelta(hours=3))
    assert R.check_data_freshness(p, old, m, c, NOW, closing=True) == []


# ---------------------------------------------------------------------------
# Property: nothing above width + tolerance ever passes
# ---------------------------------------------------------------------------


@given(
    limit_c=st.integers(-700, 1500),
    extra_c=st.integers(0, 800),
    short_bid=st.integers(0, 3000),
    short_w=st.integers(0, 600),
    long_bid=st.integers(0, 3000),
    long_w=st.integers(0, 600),
    steps=st.integers(0, 4),
)
def test_property_no_close_above_width_plus_tolerance_passes(
    limit_c: int, extra_c: int, short_bid: int, short_w: int, long_bid: int, long_w: int, steps: int
) -> None:
    def q(bid: int, width: int):  # noqa: ANN202
        return G.quote(str(D(bid) / 100), str(D(bid + width) / 100))

    quotes = {G.SP: q(short_bid, short_w), G.LP: q(long_bid, long_w)}
    lo = D(limit_c) / 100
    band = PriceBand(lo=lo, hi=lo + D(extra_c) / 100, max_steps=steps)
    d = gate(str(lo), quotes, band=band)
    if d.passed:
        assert lo <= CAP and band.hi <= CAP
    # and the band Arc builds itself never crosses the cap
    legs = closing_legs()
    start = R.close_limit(lo, legs, TICK)
    built = R.price_band(legs, start, G.mkt(quotes=quotes), G.cfg(), closing=True)
    assert max(built.ladder(TICK)) <= CAP


@pytest.mark.parametrize("tick", ["0.01", "0.05"])
def test_the_configured_tick_sets_the_tolerance(tick: str) -> None:
    c = G.cfg(ticks=TickRules(mleg=D(tick)))
    legs = closing_legs()
    grid = R.grid_for(legs, G.mkt(quotes=DEEP), c)
    assert R.close_price_cap(legs, grid) == D("5") + 2 * D(tick)
