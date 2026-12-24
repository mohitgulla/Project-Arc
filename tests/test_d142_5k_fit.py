"""E29.7 (D142): the $5K fit-check script prices 1 lot at Robinhood fees, read-only."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from arc.backtest.costs import load_cost_model
from arc.backtest.strategies import LegPick
from arc.config import ArcSettings
from arc.store.db import connect, connect_ro
from arc.store.migrate import migrate

REPO = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


fit = _load("d142_5k_fit", REPO / "scripts" / "d142_5k_fit.py")

EXP = dt.date(2027, 1, 15)
DAY = dt.date(2026, 12, 18)
RH = fit.robinhood_cost(load_cost_model())


def _pick(strike: float, side: int, mid: float, spread: float = 0.0, right: str = "C") -> Any:
    return LegPick(
        symbol=f"X{strike}",
        right=right,
        strike=strike,
        expiration=EXP,
        side=side,
        mid=mid,
        spread=spread,
        delta=0.5 if side > 0 else 0.3,
        iv=0.3,
    )


def test_robinhood_fees_match_the_published_page() -> None:
    # $0.04 ORF+OCC per contract each side, CAT $0.0003, TAF $0.00329 on sells only.
    assert RH.commission_per_contract == 0.0
    assert RH.orf_per_contract + RH.occ_per_contract == pytest.approx(0.04)
    buy = RH.trade_fees(1, 1, 3.0)
    sell = RH.trade_fees(1, -1, 3.0)
    assert buy == pytest.approx(0.04 + 0.0003)
    assert sell == pytest.approx(0.04 + 0.0003 + 0.00329 + 300 * 0.0000206)


def test_debit_vertical_cost_is_fill_premium_plus_fees() -> None:
    picks = [_pick(100, 1, 4.0, spread=0.2), _pick(105, -1, 2.0, spread=0.2)]
    cost, net_mid, width = fit.lot_cost(picks, RH)
    # fill: 4.0 + 0.25*0.2 = 4.05 paid, 2.0 - 0.05 = 1.95 received -> 2.10 x 100
    fees = fit.round_trip_fees(RH, [(1, 4.05), (-1, 1.95)])
    assert cost == pytest.approx(210.0 + fees)
    assert net_mid == pytest.approx(2.0)
    assert width == 5.0


def test_credit_vertical_cost_is_width_minus_credit_plus_fees() -> None:
    picks = [_pick(95, -1, 2.0, right="P"), _pick(90, 1, 1.0, right="P")]
    cost, net_mid, width = fit.lot_cost(picks, RH)
    fees = fit.round_trip_fees(RH, [(-1, 2.0), (1, 1.0)])
    assert width == 5.0
    assert net_mid == pytest.approx(-1.0)
    assert cost == pytest.approx(400.0 + fees)


def test_iron_condor_cost_uses_one_side_width() -> None:
    picks = [
        _pick(95, -1, 2.0, right="P"),
        _pick(90, 1, 1.0, right="P"),
        _pick(105, -1, 2.0),
        _pick(110, 1, 1.0),
    ]
    cost, net_mid, width = fit.lot_cost(picks, RH)
    assert width == 5.0
    assert net_mid == pytest.approx(-2.0)
    assert cost == pytest.approx(300.0 + fit.round_trip_fees(RH, [(-1, 2), (1, 1)] * 2))


def test_long_single_cost_is_premium() -> None:
    cost, _, width = fit.lot_cost([_pick(100, 1, 3.0)], RH)
    assert width is None
    assert cost == pytest.approx(300.0 + fit.round_trip_fees(RH, [(1, 3.0)]))


def test_greek_caps_pass_one_cheap_lot_on_an_empty_5k_book() -> None:
    picks = [_pick(100, 1, 4.0), _pick(105, -1, 2.0)]
    blocks = fit.greek_blocks(
        picks,
        ticker="XOM",
        day=DAY,
        spot=102.0,
        r=0.04,
        beta=1.0,
        settings=ArcSettings(),
        equity=Decimal(5000),
    )
    assert blocks == []


def _slot(ticker: str, group: str, cost: float, cap: float | None, day: str = "2026-12-18") -> Any:
    return fit.Slot(
        ticker=ticker,
        day=day,
        tier="core",
        group=group,
        kind="x",
        spec="s",
        cap=cap,
        cost=cost,
        premium=1.0,
        width=5.0,
        spot=100.0,
        greek_blocks=[],
    )


def test_fit_shares_count_credit_slots_only_at_their_own_cap() -> None:
    caps = [250.0, 500.0]
    slots = [
        _slot("A", "debit vertical", 200, None),
        _slot("B", "debit vertical", 400, None),
        _slot("A", "credit vertical", 800, None),  # uncapped wing: the denominator
        _slot("A", "credit vertical", 240, 250.0),
        _slot("A", "credit vertical", 480, 500.0),
        _slot("B", "credit vertical", 900, None),
        _slot("B", "credit vertical", 300, 250.0),  # over its own cap: no fit
    ]
    by = fit.name_day_share(slots, caps, lambda s: s.group)
    assert by["debit vertical"] == (2, {250.0: 1, 500.0: 2})
    assert by["credit vertical"] == (2, {250.0: 1, 500.0: 1})
    assert fit.slot_share(slots, caps, "credit vertical") == (2, {250.0: 1, 500.0: 1})


def _store(tmp_path: Path) -> Path:
    db = tmp_path / "arc.db"
    conn = connect(db)
    migrate(conn)
    members = [{"ticker": "XOM", "tier": "core"}, {"ticker": "CAT", "tier": "momentum"}]
    conn.execute(
        "INSERT INTO context_entries (id, kind, subject, payload, schema_version, produced_by,"
        " created_at, valid_from) VALUES ('u1','active_universe','market',?,1,'t',?,?)",
        (json.dumps({"as_of": "2026-12-01", "members": members}), DAY.isoformat(), DAY.isoformat()),
    )
    conn.commit()
    conn.close()
    return db


def test_active_lists_and_list_on_read_the_newest_list(tmp_path: Path) -> None:
    conn = connect_ro(_store(tmp_path))
    try:
        lists = fit.active_lists(conn)
        assert lists == [(dt.date(2026, 12, 1), {"XOM": "core", "CAT": "momentum"})]
        assert fit.list_on(lists, dt.date(2026, 12, 18))["CAT"] == "momentum"
        assert fit.list_on(lists, dt.date(2026, 11, 1))["XOM"] == "core"  # before any list
        with pytest.raises(sqlite3.OperationalError):  # the store open is read-only
            conn.execute("DELETE FROM context_entries")
    finally:
        conn.close()


def test_render_reports_every_section_and_changes_nothing(tmp_path: Path) -> None:
    db = _store(tmp_path)
    before = db.read_bytes()
    caps = [250.0, 500.0, 750.0, 1000.0]
    conn = connect_ro(db)
    try:
        lists = fit.active_lists(conn)
        res = {
            "settings": ArcSettings(max_open_risk_pct=0.4, max_alloc_pct=0.15),
            "equity": Decimal(5000),
            "caps": caps,
            "window": [DAY],
            "lists": lists,
            "per_ticker": {"XOM": {DAY.isoformat(): "core"}, "MU": {DAY.isoformat(): "core"}},
            "no_history": [],
            "seen": {"XOM": 1, "MU": 1},
            "slots": [
                _slot("XOM", "debit vertical", 180, None),
                _slot("XOM", "long single", 300, None),
                _slot("MU", "long single", 2500, None),
            ],
            "store": fit.store_rows(conn, RH, lists),
            "base_cost": load_cost_model(),
            "rh_cost": RH,
            "ex_days": [1, 2],
            "pr_days": [3],
            "peak": 2,
            "n_specs": 2,
            "cw_floor": 0.1,
        }
        md = fit.render(res)
    finally:
        conn.close()
    assert db.read_bytes() == before
    for head in ("## 1.", "## 2.", "## 3.", "## 4.", "## 5.", "## 7."):
        assert head in md
    assert "**Never fit at any cap (≤ $1,000) on any session (1):** MU." in md
    assert "$2,000" in md  # 40% open-risk budget on $5,000
    assert "| $250 | $250 | 8 |" in md  # 8 positions at the full $250 cap
    assert "| $1,000 | $750 | 2 |" in md  # clamped to the 15% per-underlying cap
    assert "$0.04 / contract" in md
