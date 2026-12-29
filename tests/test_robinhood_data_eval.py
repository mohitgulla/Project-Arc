"""E29.10 (D143): the evaluation script can only reach read-only market-data tools."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from arc.broker.robinhood.account import AccountPin
from arc.broker.robinhood.tools import ALLOWED_TOOLS, NEVER_ALLOWED

REPO = Path(__file__).resolve().parents[1]
PIN = AccountPin.of("123456789")


def _load() -> Any:
    name = "robinhood_data_eval_e2910"
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts/robinhood_data_eval.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ev = _load()

PINNED = {
    "get_earnings_calendar",
    "get_earnings_results",
    "get_equity_analyst_ratings",
    "get_equity_fundamentals",
    "get_equity_price_book",
    "get_equity_technical_indicators",
    "get_financials",
    "get_index_historicals",
    "get_index_quotes",
    "get_indexes",
    "get_pnl_trade_history",
    "get_politician_trades",
    "get_popular_watchlists",
    "get_realized_pnl",
    "get_scanner_datapoints",
    "get_scanner_filter_specs",
    "get_sec_filing",
    "get_sec_filing_facts",
    "get_sec_filing_facts_catalog",
    "get_sec_filing_index",
    "get_watchlist_items",
    "preview_scan",
}


def _fixture() -> dict[str, dict[str, Any]]:
    raw = json.loads((REPO / "tests/fixtures/robinhood/tools_list.json").read_text())
    tools = raw if isinstance(raw, list) else raw.get("tools") or raw["result"]["tools"]
    return {t["name"]: t for t in tools}


class _Mcp:
    """Records what would reach the network."""

    def __init__(self, answer: dict[str, Any] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.answer = answer or {"structuredContent": {"data": {}}}

    def _ensure(self) -> None: ...

    def _rpc(self, method: str, params: dict[str, Any], *, retryable: bool) -> Any:
        self.sent.append((method, params))
        return self.answer

    def call(self, name: str, args: dict[str, Any]) -> Any:
        if name not in ALLOWED_TOOLS:
            raise PermissionError(name)
        self.sent.append((name, args))
        return {"data": {}}


def test_candidate_list_is_pinned() -> None:
    assert set(ev.CANDIDATE_READS) == PINNED


def test_every_candidate_is_read_only_in_the_fixture() -> None:
    fixture = _fixture()
    for name in ev.CANDIDATE_READS:
        assert fixture[name]["annotations"].get("readOnlyHint") is True, name


def test_no_write_banking_crypto_or_order_tool() -> None:
    words = ("order", "place", "cancel", "exercise", "create", "update", "delete", "crypto")
    words += ("bank", "credit", "legend", "alert", "follow", "add", "remove", "review")
    for name in ev.CANDIDATE_READS:
        # whole words: ``preview_scan`` saves nothing and is not a ``review_*`` tool
        assert not set(name.split("_")) & set(words), name
    assert not set(ev.CANDIDATE_READS) & NEVER_ALLOWED


def test_candidates_stay_out_of_the_live_allow_list() -> None:
    assert not set(ev.CANDIDATE_READS) & set(ALLOWED_TOOLS)


def test_argument_models_match_the_server_schema() -> None:
    fixture = _fixture()
    for name, model in ev.CANDIDATE_READS.items():
        schema = fixture[name]["inputSchema"]
        fields = set(model.model_fields)
        if model is ev.PinnedPnl:
            fields.add("account_number")
        assert fields <= set(schema.get("properties") or {}), name
        assert set(schema.get("required") or []) <= fields, name


def test_unknown_tool_is_refused_before_the_network() -> None:
    with pytest.raises(ev.CandidateRefusedError):
        ev.prepare("place_option_order", {}, PIN)
    mcp = _Mcp()
    assert ev.EvalClient(mcp, PIN).call("create_scan", {}) is None
    assert mcp.sent == []


def test_pnl_reads_take_only_the_pinned_account() -> None:
    assert ev.prepare("get_realized_pnl", {}, PIN)["account_number"] == "123456789"
    with pytest.raises(ValidationError):
        ev.prepare("get_realized_pnl", {"account_number": "999"}, PIN)


def test_answers_and_errors_are_masked() -> None:
    ok = _Mcp({"structuredContent": {"data": {"account_number": "123456789", "u": "x=123456789"}}})
    assert "123456789" not in json.dumps(ev.EvalClient(ok, PIN).call("get_realized_pnl"))
    bad = _Mcp({"isError": True, "content": [{"text": "no 123456789"}]})
    c = ev.EvalClient(bad, PIN)
    assert c.call("get_realized_pnl") is None
    assert c.log[0]["error"] and "123456789" not in c.log[0]["error"]


def test_helpers() -> None:
    assert ev.ymd("2.0270129e+07") == "2027-01-29"
    assert ev.ymd("") is None
    assert ev.nearest_gap("2026-10-14", ["2026-07-14", "2026-10-13"]) == 1
    assert ev.nearest_gap("2026-10-14", []) is None
    got = ev.agreement([(101, 100), (150, 100), (None, 1), ("", 2)], 0.02)
    assert (got["n"], got["within_tol_pct"], got["max_diff_pct"]) == (2, 50.0, 50.0)
    assert ev.agreement([], 0.1) == {"n": 0}


def test_known_date_uses_only_rows_ingested_by_then() -> None:
    rows = [("2026-10-01", "2026-10-27"), ("2026-10-20", "2026-10-28")]
    assert ev.known_date(rows, "2026-10-10") == "2026-10-27"
    assert ev.known_date(rows, "2026-10-28") == "2026-10-28"
    assert ev.known_date(rows, "2026-09-30") is None


def test_transient_server_error_is_retried_once_and_logged() -> None:
    mcp = _Mcp({"isError": True, "content": [{"text": "API error 503: upstream"}]})
    c = ev.EvalClient(mcp, PIN)
    assert c.call("get_indexes") is None
    assert len(mcp.sent) == 2 and len(c.log) == 2


def test_error_side() -> None:
    assert ev.error_side(None, "2026-10-27") == "unknown_fails_closed"
    assert ev.error_side("2026-10-27", "2026-10-27") == "right"
    assert ev.error_side("2026-10-26", "2026-10-27") == "early_overblocks"
    assert ev.error_side("2026-10-28", "2026-10-27") == "late_leaks"


def test_fundamentals_skips_null_rows(tmp_path: Path) -> None:
    """Robinhood returns ``null`` for a name it has no financials for (seen 2026-12-28)."""

    class Rh:
        def call(self, tool: str, args: dict[str, Any] | None = None) -> Any:
            if tool == "preview_scan":
                return {}
            return {"results": [{"symbol": "AAPL"}, None]}

    cap = ev.Capture.__new__(ev.Capture)
    cap.rh, cap.dir = Rh(), tmp_path
    cap.tickers = cap.stocks = ["AAPL", "OR"]
    cap.finnhub = lambda path, **params: {}
    out = cap.fundamentals()
    assert out["rh_coverage_pct"] == 50.0
    assert out["financials_coverage_pct"] == 0.0


def test_unchanged_finds_values_that_are_stuck() -> None:
    before = {"SPY": "0.15870236", "IWM": "0.1557", "NEW": None, "GONE": "0.2"}
    after = {"SPY": "0.15870236", "IWM": "0.1579", "NEW": "0.3"}
    assert ev.unchanged(before, after) == (["SPY"], 2)
    assert ev.unchanged({}, after) == ([], 0)


def test_summary_names_the_stuck_volatilities(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for day, spy, iwm in (("2026-12-28", "0.158", "0.155"), ("2026-12-29", "0.158", "0.157")):
        raw = tmp_path / day / "raw"
        raw.mkdir(parents=True)
        (tmp_path / day / "metrics.json").write_text("{}")
        rows = [
            {"ticker": t, "columns": {"Implied volatility": v}}
            for t, v in (("SPY", spy), ("IWM", iwm))
        ]
        (raw / "scan.json").write_text(json.dumps({"result": {"results": rows}}))
    assert ev.main(["summary", "--out", str(tmp_path)]) == 0
    assert "2026-12-28 -> 2026-12-29: 1 of 2: ['SPY']" in capsys.readouterr().out


def test_alpaca_reads_use_the_test_keys_only(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    sent: dict[str, Any] = {}

    class Answer:
        def raise_for_status(self) -> None: ...

        def json(self) -> dict[str, Any]:
            return {"bars": {"SPY": [{"t": "2026-12-28T05:00:00Z", "c": 1.0}]}}

    def get(url: str, **kw: Any) -> Answer:
        sent.update(kw["headers"], url=url)
        return Answer()

    monkeypatch.setattr(ev, "env_keys", lambda *n: asked.extend(n) or {k: k for k in n})
    monkeypatch.setattr(ev.requests, "get", get)
    assert ev.alpaca_bars(["SPY"], "2026-12-01", "sip")["SPY"]["2026-12-28"]["c"] == 1.0
    assert asked and all(k.startswith("ALPACA_TEST_") for k in asked)
    assert sent["url"].startswith("https://data.alpaca.markets/")
