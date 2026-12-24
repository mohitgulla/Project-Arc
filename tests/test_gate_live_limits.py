"""E29.5 (D142): the live-only gate caps of ``config/live.yaml`` (pure rules)."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from hypothesis import given
from hypothesis import strategies as st

from arc.config import ArcSettings
from arc.gate import rules as R
from arc.gate.rules import RuleCode, check_live_limits, daily_loss_threshold, max_open_positions
from arc.live_limits import load_live_limits
from arc.models import Proposal, Sizing
from tests.test_gate import acct, codes, make_proposal, run

_FAKE_LIVE = Path(__file__)
LIMITS = load_live_limits()  # the committed owner caps


def live_cfg(**kw: object) -> ArcSettings:
    with mock.patch("arc.config._LIVE_ENV_PATH", _FAKE_LIVE):
        return ArcSettings(  # type: ignore[call-arg]
            _env_file=None, env="live", account_profile="margin", **kw
        )


def paper_cfg(**kw: object) -> ArcSettings:
    return ArcSettings(_env_file=None, account_profile="margin", **kw)  # type: ignore[call-arg]


def one() -> Proposal:
    """One contract of the default bull put (5-wide, ~$415 max loss)."""
    return make_proposal(sizing=Sizing(contracts=1, notional=D(415), pct_equity=0.083))


def live_acct(**kw: object):
    base: dict[str, object] = {
        "equity": D(5000),
        "last_equity": D(5000),
        "options_buying_power": D(5000),
        "live_gate_met": False,
        "live_opens_today": 0,
    }
    base.update(kw)
    return acct(**base)


LIVE = {
    RuleCode.LIVE_LIMITS.value,
    RuleCode.LIVE_MAX_LOSS.value,
    RuleCode.LIVE_MAX_CONTRACTS.value,
    RuleCode.LIVE_OPENS_PER_DAY.value,
    RuleCode.LIVE_EQUITY_FLOOR.value,
}


def _live(decision) -> set[str]:
    return set(codes(decision)) & LIVE


def test_live_loads_the_committed_caps() -> None:
    c = live_cfg()
    assert c.live_limits == LIMITS
    assert paper_cfg().live_limits is None


def test_baseline_live_open_passes_the_live_caps() -> None:
    assert _live(run(one(), live_acct(), config=live_cfg())) == set()


def test_paper_never_checked() -> None:
    d = run(make_proposal(), acct(live_opens_today=None), config=paper_cfg())
    assert _live(d) == set()
    assert check_live_limits(make_proposal(), None, acct(), paper_cfg()) == []


def test_live_without_limits_fails_closed() -> None:
    c = live_cfg().model_copy(update={"live_limits": None})
    assert _live(run(one(), live_acct(), config=c)) == {RuleCode.LIVE_LIMITS.value}


def test_max_loss_above_cap_rejected() -> None:
    # 2 contracts of a ~$415 max-loss spread = ~$830 > $500.
    two = make_proposal(sizing=Sizing(contracts=2, notional=D(830), pct_equity=0.17))
    d = run(two, live_acct(), config=live_cfg())
    assert RuleCode.LIVE_MAX_LOSS.value in _live(d)
    assert "live per-trade cap $500.00" in str(d.violations)


def test_unknown_max_loss_fails_closed() -> None:
    v = check_live_limits(one(), None, live_acct(), live_cfg())
    assert [x.code for x in v] == [RuleCode.LIVE_MAX_LOSS]
    assert "unknown or unbounded" in v[0].detail


def test_contracts_above_live_max_rejected() -> None:
    lim = LIMITS.model_copy(update={"per_trade_max_loss": D(1000)})
    two = make_proposal(sizing=Sizing(contracts=2, notional=D(830), pct_equity=0.17))
    d = run(two, live_acct(), config=live_cfg(live_limits=lim))
    assert RuleCode.LIVE_MAX_CONTRACTS.value in _live(d)
    assert RuleCode.LIVE_MAX_LOSS.value not in _live(d)


def test_opens_per_day_used_up_rejected() -> None:
    d = run(one(), live_acct(live_opens_today=LIMITS.max_opens_per_day), config=live_cfg())
    assert _live(d) == {RuleCode.LIVE_OPENS_PER_DAY.value}
    under = run(one(), live_acct(live_opens_today=LIMITS.max_opens_per_day - 1), config=live_cfg())
    assert _live(under) == set()


def test_uncounted_opens_fail_closed() -> None:
    d = run(one(), live_acct(live_opens_today=None), config=live_cfg())
    assert _live(d) == {RuleCode.LIVE_OPENS_PER_DAY.value}
    assert "not counted" in str(d.violations)


def test_equity_below_floor_rejected() -> None:
    d = run(one(), live_acct(equity=D(1999), last_equity=D(1999)), config=live_cfg())
    assert RuleCode.LIVE_EQUITY_FLOOR.value in _live(d)


def test_closes_never_checked() -> None:
    from arc.gate.inputs import Portfolio
    from tests.test_gate import NOW, mkt

    five = make_proposal(sizing=Sizing(contracts=5, notional=D(2075), pct_equity=0.4))
    broke = live_acct(equity=D(100), last_equity=D(5000), live_opens_today=None)
    c = live_cfg()
    d = R.evaluate(five, broke, Portfolio(), c, market=mkt(), now=NOW, closing=True)
    assert _live(d) == set()


def test_daily_loss_threshold_and_position_cap_per_env() -> None:
    assert daily_loss_threshold(paper_cfg()) == D(str(paper_cfg().daily_loss_halt_pct))
    assert daily_loss_threshold(live_cfg()) == LIMITS.daily_loss_halt_pct
    assert max_open_positions(paper_cfg()) == paper_cfg().max_open_positions
    assert max_open_positions(live_cfg()) == min(
        live_cfg().max_open_positions, LIMITS.max_open_positions
    )
    bare = live_cfg().model_copy(update={"live_limits": None})
    assert daily_loss_threshold(bare) == D(str(bare.daily_loss_halt_pct))
    assert max_open_positions(bare) == bare.max_open_positions


def test_live_daily_loss_uses_live_threshold() -> None:
    # 9% down: under paper's knob? Use live's 10%: 11% down breaches.
    d = run(one(), live_acct(equity=D(4450), last_equity=D(5000)), config=live_cfg())
    assert RuleCode.DAILY_LOSS.value in codes(d)
    ok = run(one(), live_acct(equity=D(4600), last_equity=D(5000)), config=live_cfg())
    assert RuleCode.DAILY_LOSS.value not in codes(ok)


@given(used=st.integers(min_value=0, max_value=10), n=st.integers(min_value=1, max_value=4))
def test_property_live_caps_monotone(used: int, n: int) -> None:
    p = make_proposal(sizing=Sizing(contracts=n, notional=D(415) * n, pct_equity=0.08 * n))
    got = _live(run(p, live_acct(live_opens_today=used), config=live_cfg()))
    assert (RuleCode.LIVE_OPENS_PER_DAY.value in got) == (used >= LIMITS.max_opens_per_day)
    assert (RuleCode.LIVE_MAX_CONTRACTS.value in got) == (n > LIMITS.max_contracts)
