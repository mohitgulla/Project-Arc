"""E30.6 (D146): the index spread log, its job and its report. Offline, clock injected."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any

import pytest

from arc.cli import main
from arc.config import ArcSettings
from arc.context.store import ContextStore
from arc.data.base import OptionContract, OptionGreeks
from arc.data.quality import STALE_SECONDS
from arc.data.recorded import SPY_CHAIN_FIXTURE, RecordedMarketData
from arc.data.robinhood import RobinhoodMarketData
from arc.data.spread_log import (
    STRUCTURES,
    Record,
    SourceQuote,
    SpreadLogSettings,
    append_records,
    paired_dir,
    pick_expiration,
    pick_spread,
    read_records,
    sample,
    sample_paired,
    source_quote,
)
from arc.data.spread_report import bucket_of, full_sessions, render_report
from arc.routines.config import load_routines
from arc.routines.handlers import JobContext, JobSkippedError, index_spreads_source
from arc.routines.schedule import slots_between
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET
from tests.robinhood_recorded import RecordedRobinhood

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

NOW = dt.datetime(2026, 12, 28, 10, 0, tzinfo=ET)  # Monday
EXP = dt.date(2027, 1, 11)  # 14 DTE
EXPS = [EXP, dt.date(2027, 1, 27), dt.date(2027, 2, 11)]


def _c(
    right: str,
    strike: float,
    delta: float | None,
    *,
    exp: dt.date = EXP,
    bid: float | None = 1.0,
    ask: float | None = 1.04,
    at: dt.datetime | None = NOW,
    root: str = "SPY",
) -> OptionContract:
    return OptionContract(
        symbol=f"{root}{exp:%y%m%d}{right[0].upper()}{round(strike * 1000):08d}",
        underlying=root,
        expiration=exp,
        strike=strike,
        option_type=right,
        bid=bid,
        ask=ask,
        greeks=None if delta is None else OptionGreeks(delta=delta),
        quote_timestamp=at,
    )


def _chain(exp: dt.date, at: dt.datetime, root: str = "SPY") -> list[OptionContract]:
    puts = {690: -0.50, 670: -0.30, 665: -0.24, 650: -0.16, 645: -0.12}
    return [
        *(
            _c("put", k, d, exp=exp, bid=-d * 10, ask=-d * 10 + 0.04, at=at, root=root)
            for k, d in puts.items()
        ),
        _c("call", 690, 0.50, exp=exp, bid=9.0, ask=9.06, at=at, root=root),
        _c("call", 695, 0.40, exp=exp, bid=6.0, ask=6.06, at=at, root=root),
    ]


class Clock:
    def __init__(self, now: dt.datetime = NOW) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> dt.datetime:
        return self.now

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += dt.timedelta(seconds=s)


class Market:
    """Both sources: the chain above, stamped with the clock minus *age* seconds."""

    def __init__(self, clock: Clock, *, age: float = 1.0, fail: str = "") -> None:
        self.clock, self.age, self.fail = clock, age, fail
        self.chains: list[tuple[str, dt.date]] = []

    def _at(self) -> dt.datetime:
        return self.clock() - dt.timedelta(seconds=self.age)

    def _maybe_fail(self, what: str) -> None:
        if self.fail == what:
            msg = "down"
            raise RuntimeError(msg)

    def option_chain(
        self, underlying: str, exp_start: dt.date, exp_end: dt.date
    ) -> list[OptionContract]:
        assert underlying and exp_start == exp_end
        self._maybe_fail("chain")
        self._maybe_fail(f"chain:{underlying}")
        self.chains.append((underlying, exp_start))
        return _chain(exp_start, self._at(), "XSP" if underlying == "XSP" else "SPY")

    def expirations(self, underlying: str) -> list[dt.date]:
        assert underlying
        self._maybe_fail("expirations")
        return EXPS

    def option_quotes(self, occ_symbols: Iterable[str]) -> dict[str, OptionContract]:
        self._maybe_fail("quotes")
        by = {c.symbol: c for e in EXPS for c in _chain(e, self._at())}
        return {o: by[o] for o in occ_symbols}


def _sample(alpaca: Market, robinhood: Market, clock: Clock) -> list[Record]:
    return sample(
        alpaca, robinhood, tickers=["SPY"], dte_targets=[14, 30, 45], slot=NOW, clock=clock
    )


# -- picking -----------------------------------------------------------------


def test_pick_expiration_nearest_ties_earlier_and_tolerance() -> None:
    d = NOW.date()
    exps = [d + dt.timedelta(days=n) for n in (13, 15, 55)]
    assert pick_expiration(exps, d, 14) == exps[0]
    assert pick_expiration(exps, d, 45) is None


def test_pick_spread_short_and_long_legs() -> None:
    chain = _chain(EXP, NOW)
    want = {"put_16d": (650, 645), "put_30d": (670, 665), "call_debit_50d": (695, 690)}
    for s in STRUCTURES:
        got = pick_spread(chain, s)
        assert not isinstance(got, str)
        assert (got[0].strike, got[1].strike) == want[s]


def test_pick_spread_misses_and_next_anchor() -> None:
    assert pick_spread([_c("put", 650, None)], "put_16d") == "no_anchor_delta"
    assert pick_spread([_c("put", 650, -0.16)], "put_16d") == "width_not_listed"
    # the nearest delta has no $5 wing, so the next one within tolerance is used
    got = pick_spread(
        [_c("put", 651, -0.16), _c("put", 649, -0.15), _c("put", 644, None)], "put_16d"
    )
    assert not isinstance(got, str)
    assert got[0].strike == 649


# -- quotes ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kw", "status"),
    [
        ({}, "ok"),
        ({"at": NOW - dt.timedelta(seconds=STALE_SECONDS)}, "ok"),
        ({"at": NOW - dt.timedelta(seconds=STALE_SECONDS + 1)}, "stale"),
        ({"at": None}, "no_quote"),
        ({"bid": 0.0}, "no_quote"),
        ({"bid": 1.1, "ask": 1.0}, "no_quote"),
        ({"ask": None}, "no_quote"),
    ],
)
def test_source_quote_status(kw: dict[str, Any], status: str) -> None:
    q = source_quote(
        _c("put", 650, -0.16), _c("put", 645, -0.12, **kw), read_at=NOW, anchor_short=True
    )
    assert q.status == status
    assert (q.spread is None) == (status != "ok")


def test_spread_and_net_mid() -> None:
    q = SourceQuote(status="ok", short_bid=1.6, short_ask=1.64, long_bid=1.2, long_ask=1.26)
    assert q.spread == pytest.approx(0.10)
    assert q.net_mid == pytest.approx(0.39)


# -- sampling ----------------------------------------------------------------


def test_sample_records_both_sources() -> None:
    clock = Clock()
    got = _sample(Market(clock), Market(clock, age=3), clock)
    assert len(got) == 9
    assert all(r.miss is None for r in got)
    assert {r.dte for r in got} == {14, 30, 45}
    r = got[0]
    assert r.robinhood is not None
    assert r.alpaca is not None
    assert (r.robinhood.age_s, r.alpaca.age_s) == (3.0, 1.0)
    assert r.robinhood.anchor_delta == -0.16


def test_stale_prices_are_dropped_but_counted() -> None:
    clock = Clock()
    got = _sample(Market(clock), Market(clock, age=1000), clock)
    assert {r.robinhood.status for r in got if r.robinhood} == {"stale"}
    assert all(r.robinhood and r.robinhood.short_bid is None for r in got)
    assert all(r.alpaca and r.alpaca.status == "ok" for r in got)


def test_failures_become_misses_not_raises() -> None:
    clock = Clock()
    ok = Market(clock)
    chain = _sample(Market(clock, fail="chain"), ok, clock)
    assert [r.miss for r in chain] == ["alpaca_chain:RuntimeError"] * 9
    exps = _sample(ok, Market(clock, fail="expirations"), clock)
    assert [r.miss for r in exps] == ["robinhood_expirations:RuntimeError"] * 9
    quotes = _sample(ok, Market(clock, fail="quotes"), clock)
    assert all(r.robinhood and r.robinhood.status == "error" for r in quotes)
    assert all(r.alpaca and r.alpaca.status == "ok" for r in quotes)


def test_robinhood_provider_lists_expirations() -> None:
    rec = RecordedMarketData.from_files(SPY_CHAIN_FIXTURE)
    md = RobinhoodMarketData(RecordedRobinhood(rec), now=lambda: NOW)
    assert md.expirations("spy") == sorted({c.expiration for c in rec.recording("SPY").contracts})
    assert md.expirations("NOPE") == []


def test_log_round_trip_last_record_wins(tmp_path: Path) -> None:
    clock = Clock()
    first = _sample(Market(clock), Market(clock, age=1000), clock)
    second = _sample(Market(clock), Market(clock), clock)
    append_records(tmp_path, first)
    append_records(tmp_path, second)
    assert read_records(tmp_path) == second
    assert read_records(tmp_path, NOW.date() + dt.timedelta(days=1)) == []


# -- the job -----------------------------------------------------------------


def _ctx(tmp_path: Path, clock: Clock, **options: Any) -> JobContext:
    conn = connect(":memory:")
    migrate(conn)
    options = {"data_dir": str(tmp_path)} | options
    routines = load_routines(
        overrides={("sources", "index.spreads", k): v for k, v in options.items()}
    )
    kind, spec = routines.step("index.spreads")
    return JobContext(
        job="index.spreads", kind=kind, spec=spec, run_id="r", chain_run_id=None,
        scheduled_for=NOW, now=NOW, conn=conn, snapshot=ContextStore(conn).snapshot(NOW),
        routines=routines, settings_factory=ArcSettings, clock_fn=clock,
    )  # fmt: skip


def test_job_takes_two_samples_five_minutes_apart(tmp_path: Path) -> None:
    clock = Clock(NOW + dt.timedelta(seconds=20))
    res = index_spreads_source(_ctx(tmp_path, clock), Market(clock), Market(clock), clock.sleep)
    assert clock.slept == [280.0]
    assert res.metrics["samples"] == 2
    assert res.metrics["robinhood_ok"] == 54  # 3 names x 3 DTE x 3 spreads x 2 samples
    assert not res.notice
    assert {r.slot for r in read_records(tmp_path)} == {NOW, NOW + dt.timedelta(minutes=5)}


def test_job_stops_at_the_early_close(tmp_path: Path) -> None:
    clock = Clock(dt.datetime(2026, 12, 24, 13, 0, tzinfo=ET))
    with pytest.raises(JobSkippedError, match="market closed"):
        index_spreads_source(_ctx(tmp_path, clock), Market(clock), Market(clock), clock.sleep)
    assert not list(tmp_path.iterdir())


def test_job_outage_notifies_once_a_day(tmp_path: Path) -> None:
    clock = Clock()
    ctx = _ctx(tmp_path, clock)
    down = Market(clock, fail="expirations")
    notices = []
    for _ in range(2):
        with pytest.raises(JobSkippedError) as e:
            index_spreads_source(ctx, Market(clock), down, clock.sleep)
        notices.append(e.value.notice)
    assert "no usable quotes" in notices[0]
    assert notices[1] == ""


def test_shipped_job_covers_every_five_minutes() -> None:
    found = load_routines().job("index.spreads")
    assert found is not None
    spec = found[1]
    day = dt.datetime(2026, 12, 28, tzinfo=ET)
    slots = slots_between(spec, day, day + dt.timedelta(days=1))
    gap = dt.timedelta(seconds=spec.options["sample_gap_s"])
    grid = [s + i * gap for s in slots for i in range(spec.options["samples"])]
    start = NOW.replace(hour=9, minute=30)
    assert grid == [start + dt.timedelta(minutes=5 * i) for i in range(78)]
    assert spec.writes == []


# -- the report --------------------------------------------------------------


def _day(day: dt.date, n: int = 78, structure: Any = "put_30d") -> list[Record]:
    out = []
    for i in range(n):
        slot = dt.datetime.combine(day, dt.time(9, 30), tzinfo=ET) + dt.timedelta(minutes=5 * i)
        half = 0.02 if i < 6 else 0.01  # the first half hour is twice as wide
        s, lo = (2, 1) if structure == "put_30d" else (1, 3)  # $1 credit / $2 debit
        q = SourceQuote(
            status="ok", short_bid=s - half, short_ask=s + half,
            long_bid=lo - half, long_ask=lo + half, age_s=2,
        )  # fmt: skip
        out.append(
            Record(
                slot=slot,
                at=slot,
                underlying="SPY",
                dte_target=30,
                structure=structure,
                robinhood=q,
                alpaca=q,
            )  # fmt: skip
        )
    return out


def test_bucket() -> None:
    assert bucket_of(NOW.replace(hour=9, minute=55)) == "09:30"
    assert bucket_of(NOW) == "10:00"


def test_full_sessions_need_ninety_percent_and_know_early_closes() -> None:
    mon, tue, early = (dt.date(2026, 12, d) for d in (28, 29, 24))
    recs = _day(mon) + _day(tue, 60) + _day(early, 42)
    assert full_sessions(recs, ["SPY"]) == [early, mon]
    assert full_sessions(recs, ["SPY", "QQQ"]) == []


def test_report_numbers_and_incomplete_flag() -> None:
    recs = _day(NOW.date())
    text = render_report(recs, tickers=["SPY"], slippage_frac=0.25, min_sessions=10)
    assert "Full sessions: 1 of 10" in text
    assert "INCOMPLETE" in text
    # $1.00 credit, $4.00 max loss; both legs add to $0.08 at the open, $0.04 later
    assert "| 09:30 | 6 | $0.080 | $0.080 | 8.0% | 8.0% | 2.0% | 2.0% | 0.50% |" in text
    assert "| 12:00 | 6 | $0.040 | $0.040 | 4.0% | 4.0% | 1.0% | 1.0% | 0.25% |" in text
    assert "| 09:30 | 6 | 2.00 | 0.50 |" in text  # against the last half hour
    done = render_report(recs, tickers=["SPY"], slippage_frac=0.25, min_sessions=1)
    assert "INCOMPLETE" not in done


def test_debit_max_loss_is_the_debit() -> None:
    recs = _day(NOW.date(), structure="call_debit_50d")
    text = render_report(recs, tickers=["SPY"], slippage_frac=0.25, min_sessions=1)
    assert "| 12:00 | 6 | $0.040 | $0.040 | 2.0% | 2.0% | 2.0% | 2.0% | 0.50% |" in text


def test_report_cli(tmp_path: Path) -> None:
    args = ["data", "spread-report", "--dir", str(tmp_path)]
    assert main(args) == 1
    append_records(tmp_path, _day(NOW.date()))
    out = tmp_path / "r.md"
    assert main([*args, "--out", str(out)]) == 0
    # SPY alone is not a full session: QQQ and IWM are missing
    assert "Full sessions: 0 of 10" in out.read_text()


# -- XSP next to SPY (E38.1) -------------------------------------------------


def _paired(alpaca: Market, robinhood: Market, clock: Clock, **kw: Any) -> list[Record]:
    args: dict[str, Any] = {
        "partner_records": _sample(Market(clock), Market(clock), clock),
        "deadline": NOW + dt.timedelta(seconds=150),
    } | kw
    return sample_paired(
        alpaca, robinhood, ticker="XSP", partner="SPY",
        dte_targets=[14, 30, 45], slot=NOW, clock=clock, **args,
    )  # fmt: skip


def _xsp(records: list[Record]) -> list[Record]:
    return [r.model_copy(update={"underlying": "XSP"}) for r in records]


def test_paired_uses_the_partners_expiries_and_robinhood_deltas() -> None:
    clock = Clock()
    rh = Market(clock, age=3)
    got = _paired(Market(clock), rh, clock)
    assert rh.chains == [("XSP", e) for e in EXPS]
    assert len(got) == 9
    assert {r.underlying for r in got} == {"XSP"}
    assert all(r.miss is None and (r.short_occ or "").startswith("XSP") for r in got)
    assert got[0].robinhood is not None
    assert (got[0].robinhood.age_s, got[0].robinhood.anchor_delta) == (3.0, -0.16)


def test_paired_failures_become_misses() -> None:
    clock = Clock()
    ok = Market(clock)
    down = _paired(ok, Market(clock, fail="chain"), clock)
    assert [r.miss for r in down] == ["robinhood_chain:RuntimeError"] * 9
    assert [r.miss for r in _paired(ok, ok, clock, deadline=NOW)] == ["late"] * 9
    none = _paired(ok, ok, clock, partner_records=[])
    assert [r.miss for r in none] == ["no_partner_expiration"] * 9
    # Alpaca is only the comparison: without it Robinhood's quote is still recorded
    alone = _paired(Market(clock, fail="chain"), ok, clock)
    assert all(r.robinhood and r.robinhood.status == "ok" for r in alone)
    assert all(r.alpaca and r.alpaca.status == "error" for r in alone)


@pytest.mark.parametrize("fail", ["", "chain:XSP"])
def test_job_with_xsp_leaves_the_spy_log_unchanged(tmp_path: Path, fail: str) -> None:
    logs, metrics = [], []
    for name, pairs in (("without", {}), ("with", {"XSP": "SPY"})):
        clock = Clock(NOW + dt.timedelta(seconds=20))
        ctx = _ctx(tmp_path / name, clock, paired_tickers=pairs)
        res = index_spreads_source(ctx, Market(clock), Market(clock, fail=fail), clock.sleep)
        logs.append((tmp_path / name / "2026-12-28.jsonl").read_bytes())
        metrics.append({k: v for k, v in res.metrics.items() if not k.startswith("paired")})
    assert logs[0] == logs[1]
    assert metrics[0] == metrics[1]
    assert not paired_dir(tmp_path / "without", "XSP").exists()
    xsp = read_records(paired_dir(tmp_path / "with", "XSP"))
    assert len(xsp) == 18
    assert {r.underlying for r in xsp} == {"XSP"}
    assert all((r.miss is None) == (not fail) for r in xsp)


def test_an_xsp_crash_does_not_cost_spy_its_second_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> list[Record]:
        msg = "bug"
        raise ValueError(msg)

    monkeypatch.setattr("arc.data.spread_log.sample_paired", boom)
    clock = Clock(NOW + dt.timedelta(seconds=20))
    res = index_spreads_source(_ctx(tmp_path, clock), Market(clock), Market(clock), clock.sleep)
    assert (res.metrics["samples"], res.metrics["robinhood_ok"]) == (2, 54)
    assert res.metrics["paired_spreads"] == 0


def test_shipped_job_pairs_xsp_with_spy_and_keeps_the_study_tickers(tmp_path: Path) -> None:
    found = load_routines().job("index.spreads")
    assert found is not None
    options = found[1].options
    assert options["tickers"] == ["SPY", "QQQ", "IWM"]
    assert options["paired_tickers"] == {"XSP": "SPY"}
    for bad in ({"XSP": "DIA"}, {"QQQ": "SPY"}):
        with pytest.raises(ValueError, match="paired_tickers"):
            SpreadLogSettings(data_dir=tmp_path, paired_tickers=bad)


def test_xsp_rows_cannot_enter_the_spy_report(tmp_path: Path) -> None:
    spy = _day(NOW.date())
    # a second XSP-only day would add a session if it leaked
    xsp = _xsp(_day(NOW.date()) + _day(NOW.date() + dt.timedelta(days=1)))
    kw: dict[str, Any] = {"tickers": ["SPY"], "slippage_frac": 0.25, "min_sessions": 1}
    want = render_report(spy, **kw)
    assert render_report([*spy, *xsp], **kw) == want
    assert "XSP" not in want
    # on disk: the reader of the SPY folder never opens the XSP one
    append_records(tmp_path, spy)
    append_records(paired_dir(tmp_path, "XSP"), xsp)
    assert read_records(tmp_path) == spy
    out = tmp_path / "xsp.md"
    args = ["--dir", str(paired_dir(tmp_path, "XSP")), "--tickers", "xsp", "--out", str(out)]
    assert main(["data", "spread-report", *args]) == 0
    assert "Full sessions: 2 of 10" in out.read_text()
    assert "SPY" not in out.read_text()


def test_robinhood_chain_asks_no_equity_quote_for_an_index() -> None:
    class Client:
        def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
            msg = f"unexpected {name} {args}"
            raise AssertionError(msg)

    assert RobinhoodMarketData(Client(), now=lambda: NOW)._spot("XSP") is None
