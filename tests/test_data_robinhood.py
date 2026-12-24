"""E29.3 (D142): Robinhood real-time option quotes behind ``MarketDataProvider``.

Offline: the recorded chains are served in Robinhood's wire shapes
(:mod:`tests.robinhood_recorded`), in-process and over HTTP through the E29.1 fake
MCP server. Nothing here reads the wall clock or touches ``~/.arc/``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from arc.config import ArcSettings
from arc.data.base import MarketDataProvider, OptionContract
from arc.data.recorded import MULTI_NAME_FIXTURES, SPY_CHAIN_FIXTURE, RecordedMarketData
from arc.data.robinhood import (
    QUOTE_BATCH,
    CallGuard,
    InstrumentMap,
    InstrumentRecord,
    RobinhoodMarketData,
    parse_rh_time,
    record_from_instrument,
)
from arc.pipeline.env import FIXTURE_NOW
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.structures.occ import format_occ, parse_occ
from arc.utils.calendar import ET
from tests.robinhood_recorded import RecordedRobinhood, uuid_of

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

NOW = FIXTURE_NOW  # 2026-09-25 16:00 ET, the recordings' stamp
SPY = RecordedMarketData.from_files(SPY_CHAIN_FIXTURE)


def _store() -> sqlite3.Connection:
    conn = connect(":memory:")
    migrate(conn)
    return conn


def _provider(
    fake: RecordedRobinhood | None = None, conn: sqlite3.Connection | None = None, **kw: Any
) -> tuple[RobinhoodMarketData, RecordedRobinhood]:
    fake = fake or RecordedRobinhood(SPY)
    md = RobinhoodMarketData(
        fake, now=lambda: NOW, instruments=InstrumentMap(conn), history=SPY, **kw
    )
    return md, fake


def _all(rec: RecordedMarketData, root: str) -> list[OptionContract]:
    return rec.recording(root).contracts


# ---------------------------------------------------------------------------
# protocol + parsing
# ---------------------------------------------------------------------------


def test_is_a_market_data_provider() -> None:
    md, _ = _provider()
    assert isinstance(md, MarketDataProvider)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("2026-12-23T21:14:59.126837373Z", dt.datetime(2026, 12, 23, 21, 14, 59, 126837, dt.UTC)),
        ("2026-12-24T07:00:07.159Z", dt.datetime(2026, 12, 24, 7, 0, 7, 159000, dt.UTC)),
        ("2027-01-04T20:45:00+00:00", dt.datetime(2027, 1, 4, 20, 45, tzinfo=dt.UTC)),
        ("2026-12-23T21:14:59", dt.datetime(2026, 12, 23, 21, 14, 59, tzinfo=dt.UTC)),
        ("", None),
        (None, None),
        ("not a time", None),
    ],
)
def test_parse_rh_time(raw: object, want: dt.datetime | None) -> None:
    assert parse_rh_time(raw) == want


# ---------------------------------------------------------------------------
# chain + quotes
# ---------------------------------------------------------------------------


def test_chain_matches_the_recording_field_for_field() -> None:
    md, _ = _provider()
    want = {c.symbol: c for c in _all(SPY, "SPY")}
    exps = sorted({c.expiration for c in want.values()})
    got = md.option_chain("spy", exps[0], exps[-1])
    assert {c.symbol for c in got} == set(want)
    for c in got:
        w = want[c.symbol]
        assert (c.bid, c.ask, c.open_interest, c.volume) == (
            w.bid,
            w.ask,
            w.open_interest,
            w.volume,
        )
        assert c.implied_volatility == w.implied_volatility
        assert c.greeks == w.greeks
        assert c.quote_timestamp == w.quote_timestamp
        assert c.mid == pytest.approx(w.mid)
        assert (c.strike, c.expiration, c.option_type, c.underlying) == (
            w.strike,
            w.expiration,
            w.option_type,
            w.underlying,
        )
        assert (c.quote_source, c.iv_source, c.greeks_source) == ("robinhood",) * 3
        assert c.oi_source == ("robinhood" if w.open_interest is not None else None)


def test_chain_window_filters_expiries_and_quotes_in_batches_of_20() -> None:
    md, fake = _provider()
    exps = sorted({c.expiration for c in _all(SPY, "SPY")})
    got = md.option_chain("SPY", exps[1], exps[1])
    assert got and {c.expiration for c in got} == {exps[1]}
    quote_calls = [a for n, a in fake.calls if n == "get_option_quotes"]
    assert all(len(a["instrument_ids"]) <= QUOTE_BATCH for a in quote_calls)
    assert sum(len(a["instrument_ids"]) for a in quote_calls) == len(got)
    # the instrument listing names only the expiries inside the window, and pages
    (listing,) = {a["expiration_dates"] for n, a in fake.calls if n == "get_option_instruments"}
    assert listing == exps[1].isoformat()
    assert sum(1 for n, _ in fake.calls if n == "get_option_instruments") > 1


def test_no_expiry_in_window_or_unknown_ticker_is_empty() -> None:
    md, fake = _provider()
    assert md.option_chain("SPY", dt.date(2030, 1, 1), dt.date(2030, 2, 1)) == []
    assert md.option_chain("ZZZZ", dt.date(2026, 1, 1), dt.date(2030, 1, 1)) == []
    assert not any(n == "get_option_quotes" for n, _ in fake.calls)


def test_missing_quote_is_a_per_contract_no_quote_not_an_error() -> None:
    """E29.2: a newly listed expiry off-hours is absent from ``results``."""
    contracts = _all(SPY, "SPY")
    gone = {contracts[0].symbol, contracts[5].symbol}
    md, _ = _provider(RecordedRobinhood(SPY, drop_quotes=gone))
    got = {c.symbol: c for c in md.option_chain("SPY", dt.date(2020, 1, 1), dt.date(2030, 1, 1))}
    assert len(got) == len(contracts)
    for sym in gone:
        c = got[sym]
        assert (c.bid, c.ask, c.mid, c.quote_timestamp, c.greeks) == (None, None, None, None, None)
        issues = {f.issue for f in c.quality_flags}
        assert {"stale_timestamp", "missing_greeks"} <= issues
        assert c.is_flagged
    assert sum(1 for c in got.values() if c.is_flagged) == len(gone)


def test_missing_quote_fails_pricing_closed() -> None:
    """A leg with no Robinhood quote can't be priced: ``price_structure`` refuses it."""
    from arc.models import LegIntent
    from arc.pipeline.market import price_structure

    c = _all(SPY, "SPY")[3]
    md, _ = _provider(RecordedRobinhood(SPY, drop_quotes={c.symbol}))
    with pytest.raises(LookupError, match="no usable quote"):
        price_structure(md, [(c.symbol, LegIntent.LONG, 1)], as_of=NOW.date(), r=0.04)
    md2, _ = _provider()
    priced = price_structure(md2, [(c.symbol, LegIntent.LONG, 1)], as_of=NOW.date(), r=0.04)
    assert priced is not None


def test_stale_quote_is_flagged_by_the_shared_rules() -> None:
    later = NOW + dt.timedelta(hours=1)
    fake = RecordedRobinhood(SPY)
    md = RobinhoodMarketData(fake, now=lambda: later, history=SPY)
    got = md.option_chain("SPY", dt.date(2020, 1, 1), dt.date(2030, 1, 1))
    assert got and all("stale_timestamp" in {f.issue for f in c.quality_flags} for c in got)


def test_null_iv_and_greeks_fall_back_to_arc_bsm() -> None:
    contracts = [c for c in _all(SPY, "SPY") if c.mid and c.greeks and c.greeks.delta]
    pick = contracts[len(contracts) // 2]
    md, _ = _provider(RecordedRobinhood(SPY, null_greeks={pick.symbol}))
    got = md.option_quotes([pick.symbol])[parse_occ(pick.symbol).format()]
    assert (got.iv_source, got.greeks_source) == ("arc", "arc")
    assert got.implied_volatility is not None and got.greeks is not None
    assert got.implied_volatility == pytest.approx(pick.implied_volatility, abs=0.05)
    assert got.greeks.delta == pytest.approx(pick.greeks.delta, abs=0.05)  # type: ignore[union-attr]
    assert not any(f.issue == "missing_greeks" for f in got.quality_flags)


def test_null_greeks_without_fallback_are_flagged_missing() -> None:
    pick = _all(SPY, "SPY")[10]
    md, _ = _provider(RecordedRobinhood(SPY, null_greeks={pick.symbol}), compute_missing=False)
    got = next(iter(md.option_quotes([pick.symbol]).values()))
    assert got.greeks is None and got.implied_volatility is None
    assert (got.iv_source, got.greeks_source) == (None, None)
    assert "missing_greeks" in {f.issue for f in got.quality_flags}


def test_min_ticks_set_the_penny_class() -> None:
    sym = _all(SPY, "SPY")[0].symbol
    for ticks, want in (
        ({"above_tick": "0.01", "below_tick": "0.01", "cutoff_price": "0.00"}, True),
        ({"above_tick": "0.10", "below_tick": "0.05", "cutoff_price": "3.00"}, False),
        (None, None),
    ):
        md, _ = _provider(RecordedRobinhood(SPY, min_ticks=ticks))
        assert next(iter(md.option_quotes([sym]).values())).penny_program is want


def test_underlying_quote_and_history() -> None:
    md, _ = _provider()
    q = md.underlying_quote("spy")
    w = SPY.recording("SPY").quote
    assert (q.symbol, q.bid, q.ask, q.timestamp) == ("SPY", w.bid, w.ask, w.timestamp)
    assert q.mid == pytest.approx(w.mid)
    start, end = dt.date(2026, 6, 1), dt.date(2026, 9, 25)
    assert md.history_bars("SPY", start, end) == SPY.history_bars("SPY", start, end)
    with pytest.raises(ValueError, match="No quote"):
        md.underlying_quote("ZZZZ")


def test_history_from_robinhood_bars_when_no_history_provider() -> None:
    class Bars:
        def __init__(self) -> None:
            self.args: list[dict[str, Any]] = []

        def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            assert name == "get_equity_historicals"
            self.args.append(dict(arguments or {}))
            if len(self.args) == 1:
                bars = [
                    {
                        "begins_at": "2026-09-24T13:30:00Z",
                        "open_price": "1.0",
                        "high_price": "2.0",
                        "low_price": "0.5",
                        "close_price": "1.5",
                        "volume": 100,
                        "interpolated": False,
                    },
                    {"begins_at": "2026-09-23T13:30:00Z", "interpolated": True},
                ]
                return {"data": {"results": [{"bars": bars}], "next_end_time": "2026-09-23"}}
            bars = [
                {
                    "begins_at": "2026-09-22T13:30:00Z",
                    "open_price": "1",
                    "high_price": "1",
                    "low_price": "1",
                    "close_price": "1",
                    "volume": 5,
                }
            ]
            return {"data": {"results": [{"bars": bars}]}}

    bars = Bars()
    md = RobinhoodMarketData(bars, now=lambda: NOW)
    got = md.history_bars("spy", dt.date(2026, 9, 1), dt.date(2026, 9, 25))
    assert [b.timestamp for b in got] == [
        dt.datetime(2026, 9, 22, tzinfo=ET),
        dt.datetime(2026, 9, 24, tzinfo=ET),
    ]
    assert got[1].close == 1.5 and got[1].volume == 100
    assert bars.args[0]["interval"] == "day" and bars.args[0]["adjustment_type"] == "none"
    assert bars.args[1]["end_time"] == "2026-09-23"
    with pytest.raises(ValueError, match="Unknown timeframe"):
        md.history_bars("SPY", dt.date(2026, 9, 1), dt.date(2026, 9, 25), "2day")


# ---------------------------------------------------------------------------
# OCC <-> UUID map
# ---------------------------------------------------------------------------


def test_resolve_is_one_call_per_leg_then_cached_in_the_store() -> None:
    conn = _store()
    sym = _all(SPY, "SPY")[7].symbol
    md, fake = _provider(conn=conn)
    rec = md.resolve(sym)
    assert rec is not None and rec.instrument_id == uuid_of(sym)
    (call,) = [a for n, a in fake.calls if n == "get_option_instruments"]
    leg = parse_occ(sym)
    assert call == {
        "chain_symbol": "SPY",
        "expiration_dates": leg.expiration.isoformat(),
        "strike_price": f"{leg.strike:.4f}",
        "type": "call" if leg.kind.value == "c" else "put",
        "state": "active",
    }
    assert md.resolve(sym) == rec  # memory hit: no second call
    # a new provider on the same store needs no instrument call at all
    md2, fake2 = _provider(conn=conn)
    assert md2.resolve(sym) == rec
    assert not [n for n, _ in fake2.calls if n == "get_option_instruments"]
    row = conn.execute(
        "SELECT instrument_id, chain_symbol, as_of FROM robinhood_instruments WHERE occ_symbol = ?",
        (leg.format(),),
    ).fetchone()
    assert tuple(row)[:2] == (uuid_of(sym), "SPY")
    assert dt.datetime.fromisoformat(row[2]) == NOW


def test_unresolvable_symbol_is_absent_from_quotes() -> None:
    md, _ = _provider()
    ghost = format_occ("SPY", dt.date(2026, 10, 2), "call", Decimal("9999"))
    known = _all(SPY, "SPY")[2].symbol
    got = md.option_quotes([ghost, known])
    assert list(got) == [parse_occ(known).format()]


def test_chain_listing_fills_the_map_and_survives_a_reopen(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    conn = connect(db)
    migrate(conn)
    md, _ = _provider(conn=conn)
    n = len(md.option_chain("SPY", dt.date(2020, 1, 1), dt.date(2030, 1, 1)))
    conn.close()
    again = connect(db)
    assert again.execute("SELECT COUNT(*) FROM robinhood_instruments").fetchone()[0] == n
    im = InstrumentMap(again)
    sym = _all(SPY, "SPY")[-1].symbol
    assert im.uuid_of(sym) == uuid_of(sym)
    assert im.occ_of(uuid_of(sym)) == parse_occ(sym).format()
    assert im.occ_of("not-a-uuid") is None and im.uuid_of("SPY261002C09999000") is None


def test_a_new_uuid_for_an_occ_replaces_the_old_pairing() -> None:
    conn = _store()
    im = InstrumentMap(conn)
    base = dict(
        chain_id="c",
        chain_symbol="AAPL",
        expiration=dt.date(2027, 1, 15),
        strike="200.0000",
        option_type="call",
        as_of=NOW,
    )
    occ = "AAPL270115C00200000"
    im.put([InstrumentRecord(occ_symbol=occ, instrument_id="u-1", **base)])  # type: ignore[arg-type]
    im.put([InstrumentRecord(occ_symbol=occ, instrument_id="u-2", **base)])  # type: ignore[arg-type]
    assert im.uuid_of(occ) == "u-2" and im.occ_of("u-1") is None
    assert InstrumentMap(conn).occ_of("u-1") is None
    assert conn.execute("SELECT COUNT(*) FROM robinhood_instruments").fetchone()[0] == 1
    # and a uuid moving to another OCC drops the old OCC row
    occ2 = "AAPL270115P00200000"
    im.put([InstrumentRecord(occ_symbol=occ2, instrument_id="u-2", **base)])  # type: ignore[arg-type]
    assert im.get(occ) is None and InstrumentMap(conn).get(occ) is None
    assert im.occ_of("u-2") == occ2


def test_malformed_instrument_rows_are_skipped() -> None:
    class Bad(RecordedRobinhood):
        def data(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            out = super().data(name, args)
            if name == "get_option_instruments" and not args.get("cursor"):
                out["instruments"] = [{"id": "x"}, *out["instruments"]]
            return out

    md, _ = _provider(Bad(SPY))
    exps = sorted({c.expiration for c in _all(SPY, "SPY")})
    got = md.option_chain("SPY", exps[0], exps[0])
    assert got and all(c.symbol for c in got)


_roots = st.from_regex(r"[A-Z]{1,5}", fullmatch=True)
_strikes = st.decimals(min_value=Decimal("0.5"), max_value=Decimal("9999.5"), places=3).map(
    lambda d: (d * 2).quantize(Decimal("1")) / 2  # half-dollar grid: exact in "%.4f"
)


@settings(max_examples=150, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    root=_roots,
    exp=st.dates(min_value=dt.date(2026, 1, 1), max_value=dt.date(2035, 12, 31)),
    kind=st.sampled_from(["call", "put"]),
    strike=_strikes,
    instrument_id=st.uuids().map(str),
)
def test_occ_uuid_round_trip_is_identity(
    root: str, exp: dt.date, kind: str, strike: Decimal, instrument_id: str
) -> None:
    """RH instrument row → OCC → UUID → OCC is the identity, in memory and in the store."""
    row = {
        "id": instrument_id,
        "chain_id": "chain",
        "chain_symbol": root,
        "expiration_date": exp.isoformat(),
        "strike_price": f"{strike:.4f}",
        "type": kind,
    }
    rec = record_from_instrument(row, NOW)
    assert rec.occ_symbol == format_occ(root, exp, kind, strike)
    leg = parse_occ(rec.occ_symbol)
    assert (leg.root, leg.expiration, leg.strike) == (root, exp, strike)
    conn = _store()
    im = InstrumentMap(conn)
    im.put([rec])
    for m in (im, InstrumentMap(conn)):  # memory, then a cold map on the store
        assert m.occ_of(m.uuid_of(rec.occ_symbol) or "") == rec.occ_symbol
        assert m.uuid_of(m.occ_of(instrument_id) or "") == instrument_id
        assert m.get(rec.occ_symbol) == rec


# ---------------------------------------------------------------------------
# rate guard
# ---------------------------------------------------------------------------


def test_call_guard_caps_calls_per_sliding_minute() -> None:
    t = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        t[0] += s

    g = CallGuard(3, clock=lambda: t[0], sleep=sleep)
    assert [g.acquire() for _ in range(3)] == [0.0, 0.0, 0.0]
    t[0] = 10.0
    assert g.acquire() == pytest.approx(50.0)  # waits for the t=0 stamps to age out
    assert t[0] == pytest.approx(60.0)
    with pytest.raises(ValueError, match="per_minute"):
        CallGuard(0)


def test_provider_goes_through_the_guard() -> None:
    took: list[int] = []

    class G(CallGuard):
        def acquire(self) -> float:
            took.append(1)
            return 0.0

    md, fake = _provider(guard=G(10))
    md.option_chain("SPY", dt.date(2020, 1, 1), dt.date(2030, 1, 1))
    assert len(took) == len(fake.calls) == md.calls


# ---------------------------------------------------------------------------
# over HTTP: the E29.1 client against the fake MCP server
# ---------------------------------------------------------------------------


def test_end_to_end_through_the_mcp_client(tmp_path: Path) -> None:
    from arc.broker.robinhood.data import DATA_TOOLS
    from arc.broker.robinhood.mcp_client import McpClient
    from arc.broker.robinhood.oauth import TokenProvider
    from tests.fake_robinhood_mcp import FakeRobinhood
    from tests.test_robinhood_client import _signed_in

    rec = RecordedRobinhood(SPY)
    with FakeRobinhood() as fake:
        for name in DATA_TOOLS - {"get_equity_historicals"}:
            fake.tool_answers[name] = lambda args, n=name: rec.answer(n, args)
        store = _signed_in(fake, tmp_path / "rh", now=lambda: NOW)
        client = McpClient(
            TokenProvider(store, endpoints=fake.endpoints, now=lambda: NOW),
            None,  # data reads never carry the account pin
            url=fake.mcp_url,
            sleep=lambda s: None,
        )
        md = RobinhoodMarketData(client, now=lambda: NOW, instruments=InstrumentMap(_store()))
        exps = sorted({c.expiration for c in _all(SPY, "SPY")})
        got = md.option_chain("SPY", exps[0], exps[0])
        spot = md.underlying_quote("SPY")
        calls = [m for m in fake.mcp_calls if m.get("method") == "tools/call"]
    want = {c.symbol: c for c in _all(SPY, "SPY") if c.expiration == exps[0]}
    assert {c.symbol for c in got} == set(want)
    assert all(c.bid == want[c.symbol].bid and c.ask == want[c.symbol].ask for c in got)
    assert spot.bid == SPY.recording("SPY").quote.bid
    assert {m["params"]["name"] for m in calls} <= DATA_TOOLS
    assert not any("account_number" in (m["params"].get("arguments") or {}) for m in calls)


def test_data_tools_are_allow_listed_reads_without_an_account() -> None:
    from arc.broker.robinhood.data import DATA_TOOLS
    from arc.broker.robinhood.tools import ALLOWED_TOOLS

    for name in DATA_TOOLS:
        spec = ALLOWED_TOOLS[name]
        assert spec.kind == "read" and not spec.takes_account


# ---------------------------------------------------------------------------
# config + source selection
# ---------------------------------------------------------------------------


def _settings(**kw: Any) -> ArcSettings:
    return ArcSettings(_env_file=None, **kw)  # type: ignore[call-arg]


def test_default_source_is_alpaca_and_registry_classifies_it() -> None:
    from arc.control.registry import NOT_EXPOSED, REGISTRY

    assert _settings().options_quote_source == "alpaca"
    t = REGISTRY["options_quote_source"]
    assert t.field == "options_quote_source" and set(t.choices or ()) == {"alpaca", "robinhood"}
    assert "robinhood_calls_per_minute" in NOT_EXPOSED


def test_live_forces_robinhood(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_live = tmp_path / "live.env"
    fake_live.write_text("")
    monkeypatch.setattr("arc.config._LIVE_ENV_PATH", fake_live)
    assert _settings(env="live").options_quote_source == "robinhood"
    assert _settings(env="live", options_quote_source="alpaca").options_quote_source == "robinhood"
    assert _settings(env="paper", options_quote_source="robinhood").options_quote_source == (
        "robinhood"
    )


def test_options_market_alpaca_merges_robinhood_oi() -> None:
    from arc.data.oi import RobinhoodOpenInterestMarket
    from arc.data.source import options_market

    inner = RecordedMarketData.from_files(SPY_CHAIN_FIXTURE)
    m = options_market(_settings(), alpaca=lambda: inner)
    assert type(m) is RobinhoodOpenInterestMarket and m.inner is inner
    assert options_market(_settings(), alpaca=lambda: inner, merge_oi=False) is inner


def test_options_market_robinhood_wires_map_guard_and_history() -> None:
    from arc.data.source import options_market

    conn = _store()
    fake = RecordedRobinhood(SPY)
    m = options_market(
        _settings(options_quote_source="robinhood", robinhood_calls_per_minute=77),
        conn=conn,
        now=lambda: NOW,
        alpaca=lambda: SPY,
        caller=fake,
    )
    assert isinstance(m, RobinhoodMarketData)
    assert m.history is SPY and m.instruments.conn is conn
    assert m.guard is not None and m.guard.per_minute == 77

    def no_keys() -> MarketDataProvider:
        raise RuntimeError("no Alpaca keys")

    m2 = options_market(
        _settings(options_quote_source="robinhood"), now=lambda: NOW, alpaca=no_keys, caller=fake
    )
    assert isinstance(m2, RobinhoodMarketData) and m2.history is None


# ---------------------------------------------------------------------------
# off-switch proof (in-process off vs on)
# ---------------------------------------------------------------------------


_SOURCE_KEYS = re.compile(r',?\s*"(quote_source|iv_source|greeks_source)":\s*"[a-z]+"')
# per-run random ids (context/run/chain/candidate ids, and the proposal hash that
# covers the candidate id): two equal runs differ only in these
_IDS = re.compile(r"\b(?:(?:ctx|run|chain)-)?(?:[0-9a-f]{64}|[0-9a-f]{12,32})\b")


def _norm(text: str) -> str:
    return _IDS.sub("<id>", _SOURCE_KEYS.sub("", text))


def _pipeline(monkeypatch: pytest.MonkeyPatch, market: MarketDataProvider | None, **kw: Any):  # noqa: ANN202
    """The recording fixture run (tests.test_pipeline), optionally on another market."""
    from arc.pipeline import env as env_mod
    from arc.routines.config import load_routines
    from tests import test_pipeline as tp

    monkeypatch.delenv("ARC_GATE_SECRET", raising=False)
    if market is not None:
        real = env_mod.PipelineEnv.fixtures.__func__  # type: ignore[attr-defined]

        def fixtures(cls, directory=None):  # noqa: ANN001, ANN202
            e = real(cls, directory)
            e.market = market
            return e

        monkeypatch.setattr(env_mod.PipelineEnv, "fixtures", classmethod(fixtures))
    return tp._recording_fixture_run(_settings(**kw), load_routines())


def _rows(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    q = "SELECT kind, subject, payload FROM context_entries ORDER BY rowid"
    return [(k, s, _norm(p)) for k, s, p in conn.execute(q)]


def test_alpaca_off_switch_leaves_prompts_and_payloads_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``alpaca`` (explicit) = the default run; Robinhood on the same quotes = same run.

    *off*: the shipped default. *alpaca*: ``options_quote_source="alpaca"`` set
    explicitly. *on*: the same recordings served as Robinhood answers through
    :class:`RobinhoodMarketData`. Off and alpaca are byte-identical; on differs only
    by the new per-field source keys, which are stripped before comparing.
    """
    off_conn, off_report, off_prompts = _pipeline(monkeypatch, None)
    al_conn, _, al_prompts = _pipeline(monkeypatch, None, options_quote_source="alpaca")
    assert not off_report.failed and off_prompts
    assert {k: _norm(v) for k, v in al_prompts.items()} == {
        k: _norm(v) for k, v in off_prompts.items()
    }
    assert _rows(al_conn) == _rows(off_conn)

    recorded = RecordedMarketData.from_files(*MULTI_NAME_FIXTURES)
    rh = RobinhoodMarketData(
        RecordedRobinhood(recorded), now=lambda: NOW, history=recorded, compute_missing=False
    )
    on_conn, on_report, on_prompts = _pipeline(monkeypatch, rh, options_quote_source="robinhood")
    assert not on_report.failed
    assert set(on_prompts) == set(off_prompts)
    assert not any("quote_source" in p for p in off_prompts.values())
    for persona, prompt in off_prompts.items():
        assert _norm(on_prompts[persona]) == _norm(prompt), persona
    assert _rows(on_conn) == _rows(off_conn)
    assert on_report.proposals and _norm(
        json.dumps(on_report.proposals, default=str, sort_keys=True)
    ) == _norm(json.dumps(off_report.proposals, default=str, sort_keys=True))
    q = "SELECT structure_json, quant_json, sizing_json, thesis FROM proposals ORDER BY rowid"
    assert [tuple(r) for r in on_conn.execute(q)] == [tuple(r) for r in off_conn.execute(q)]


def test_contract_dump_omits_source_fields_when_unset() -> None:
    c = _all(SPY, "SPY")[0]
    assert not {"quote_source", "iv_source", "greeks_source"} & set(json.loads(c.model_dump_json()))


@pytest.mark.parametrize(
    ("at", "want"),
    [
        (dt.datetime(2026, 9, 25, 9, 0, tzinfo=ET), None),  # before the open
        (dt.datetime(2026, 9, 25, 9, 30, tzinfo=ET), "today"),
        (dt.datetime(2026, 9, 25, 16, 0, tzinfo=ET), "today"),
        (dt.datetime(2026, 9, 26, 12, 0, tzinfo=ET), None),  # Saturday
    ],
)
def test_volume_is_labelled_today_only_once_the_session_opened(
    at: dt.datetime, want: str | None
) -> None:
    from arc.data.robinhood import _volume_source

    assert _volume_source(at) == want


# ---------------------------------------------------------------------------
# arc data quotes
# ---------------------------------------------------------------------------


def _args(**kw: Any) -> Any:
    import argparse

    base = {"data_command": "quotes", "source": "both", "tickers": "SPY,ZZZZ", "dte": 35}
    return argparse.Namespace(**(base | {"strikes": 1, "db": None, "json": False} | kw))


def test_data_quotes_side_by_side(capsys: pytest.CaptureFixture[str]) -> None:
    from arc.data.quotes_cli import quote_rows, run_data

    md, _ = _provider()
    providers = {"alpaca": SPY, "robinhood": md}
    rows = quote_rows(providers, ["SPY", "ZZZZ"], now=NOW, dte=35, strikes=1)
    good = [r for r in rows if "error" not in r]
    assert len(good) == 6  # 3 strikes x call/put
    assert {r["expiration"] for r in good} == {"2026-10-30"}
    for r in good:
        a, h = r["alpaca"], r["robinhood"]
        assert a["quoted"] and h["quoted"]
        assert (a["bid"], a["ask"], a["iv"]) == (h["bid"], h["ask"], h["iv"])
        assert (a["iv_source"], h["iv_source"]) == ("alpaca", "robinhood")
    assert [r["ticker"] for r in rows if "error" in r] == ["ZZZZ"]

    assert run_data(_args(), providers=providers, now=lambda: NOW) == 0
    out = capsys.readouterr().out
    assert "alpaca" in out and "robinhood" in out and "ZZZZ" in out
    assert run_data(_args(json=True), providers=providers, now=lambda: NOW) == 0
    out = capsys.readouterr().out  # structlog may share stdout in tests: decode the array
    assert len(json.JSONDecoder().raw_decode(out, out.index("[\n"))[0]) == 7
    # every ticker failing exits 1
    assert run_data(_args(tickers="ZZZZ"), providers=providers, now=lambda: NOW) == 1


def test_data_quotes_shows_a_failing_source_per_row() -> None:
    from arc.data.quotes_cli import quote_rows

    class Broken:
        def option_chain(self, *a: Any) -> list[OptionContract]:
            raise RuntimeError("not signed in to Robinhood")

    rows = quote_rows({"alpaca": SPY, "robinhood": Broken()}, ["SPY"], now=NOW, dte=35, strikes=0)  # type: ignore[dict-item]
    assert rows and all("not signed in" in r["robinhood"]["error"] for r in rows)
