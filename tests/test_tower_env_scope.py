"""E29.5a (D142): Tower ``?env=paper|live`` reads, defaulting to paper.

The paper store is the tests/test_tower.py fixture. The live store is written through the
real Robinhood client against ``tests.fake_robinhood_mcp``, so the redaction test covers
what the live routines would actually persist. No test reads ``~/.arc/live.env``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from decimal import Decimal as D
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from arc.broker.robinhood.intents import IntentRepo
from arc.config import ArcSettings
from arc.monitoring.store import HeartbeatRepo
from arc.store.db import connect
from arc.store.identity import write_store_env
from arc.store.migrate import migrate
from arc.store.repos import HaltRepo
from arc.tower.api import create_app
from arc.tower.routes.meta import mask_account
from arc.tower.serve import app_from_env
from tests.fake_robinhood_mcp import AGENTIC, FakeRobinhood
from tests.test_tower import NOW, db  # noqa: F401 - fixture re-export
from tests.tower_routes_golden import route_urls

if TYPE_CHECKING:
    from collections.abc import Callable

MASKED = "••••5678"
LIVE = {"env": "live"}


@pytest.fixture(autouse=True)
def _live_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live settings only need the owner's pin file to exist; CI has none."""
    monkeypatch.setattr("arc.config._LIVE_ENV_PATH", Path(__file__))


def _wrap(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps({"data": data})}],
        "structuredContent": {"data": data},
    }


@pytest.fixture
def live_db(tmp_path: Path) -> Path:
    """A live store: $5,000, Arc's own start-of-day reading, a halt and an order intent whose
    venue answer carried the account number in a URL."""
    from tests.test_robinhood_broker import _broker

    path = tmp_path / "live" / "arc-live.db"
    path.parent.mkdir()
    conn = connect(path)
    migrate(conn)
    write_store_env(conn, "live", NOW)
    url = f"https://robinhood.com/us/en/agentic/approvals/a-1?accountNumber={AGENTIC}"
    with FakeRobinhood() as fake:
        fake.tool_answers["get_portfolio"] = _wrap(
            {"total_value": "5000.00", "cash": "5000.00", "pending_deposits": "0"}
        )
        fake.tool_answers["get_trade_approvals"] = _wrap(
            {"approvals": [{"approval_id": "a-1", "approval_url": url}], "next": None}
        )
        broker, _, _ = _broker(fake, conn, tmp_path)
        info = broker.account()
        approvals = broker.client.call("get_trade_approvals", {})
    IntentRepo(conn).create(ref_id="r-1", mode="live", request={"echo": approvals}, now=NOW)
    HeartbeatRepo(conn).record(
        "monitor", "ok", at=NOW - dt.timedelta(minutes=5),
        detail={"valued": True, "positions": 0, "equity": 5010.0, "day_pnl": 10.0,
                "prev_close": 5000.0, "prev_close_source": "venue_sod",
                "account": info.account_id, "kill_switches": []},
    )  # fmt: skip
    HaltRepo(conn).halt(reason=f"approval pending {json.dumps(approvals)}", actor="arc:live-kill")
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def make(db: Path, tmp_path: Path) -> Callable[[Path | None], TestClient]:  # noqa: F811
    def _make(live: Path | None) -> TestClient:
        paper = ArcSettings(_env_file=None, env="paper")  # type: ignore[call-arg,arg-type]
        return TestClient(
            create_app(db, paper, static_dir=tmp_path, clock=lambda: NOW, live_db_path=live)
        )

    return _make


def _envs(body: dict[str, Any]) -> dict[str, bool]:
    return {e["env"]: e["available"] for e in body["envs"]}


# ---------------------------------------------------------------------------
# both environments
# ---------------------------------------------------------------------------


def test_default_and_explicit_paper_read_the_paper_store(
    make: Callable[..., TestClient],
    db: Path,  # noqa: F811
    live_db: Path,
) -> None:
    c = make(live_db)
    for params in ({}, {"env": "paper"}):
        meta = c.get("/api/meta", params=params).json()
        assert (meta["env"], meta["account"]) == ("paper", None)
        assert _envs(meta) == {"paper": True, "live": True}
        assert c.get("/api/health", params=params).json()["db"] == str(db.resolve())
        ov = c.get("/api/overview", params=params).json()
        assert D(ov["equity"]["value"]) == D(100500)


def test_live_reads_the_live_store_with_live_settings(
    make: Callable[..., TestClient], live_db: Path
) -> None:
    c = make(live_db)
    meta = c.get("/api/meta", params=LIVE).json()
    assert (meta["env"], meta["account"]) == ("live", MASKED)
    assert _envs(meta) == {"paper": True, "live": True}
    assert c.get("/api/health", params=LIVE).json()["db"] == str(live_db.resolve())
    ov = c.get("/api/overview", params=LIVE).json()
    assert D(ov["equity"]["value"]) == D(5010)
    assert ov["equity"]["start_source"] == "venue_sod"
    assert ov["day_pnl"]["prev_close_source"] == "venue_sod"
    assert c.get("/api/trades", params=LIVE).json()["items"] == []
    assert c.get("/api/ops/config", params=LIVE).json()["env"] == "live"


def test_every_route_answers_in_live(make: Callable[..., TestClient], live_db: Path) -> None:
    c = make(live_db)
    for url in route_urls(c, "a" * 64):
        r = c.get(url, params=LIVE)
        missing = url.endswith(("/nope", "/XP-1", "a" * 64))
        assert r.status_code == (404 if missing else 200), (url, r.text[:300])


def test_paper_arm_is_unknown_in_live(make: Callable[..., TestClient], live_db: Path) -> None:
    r = make(live_db).get("/api/overview", params={"env": "live", "arm": "XP-2:treatment"})
    assert (r.status_code, r.json()["error"]) == (404, "unknown_arm")


# ---------------------------------------------------------------------------
# no live store, or not a live store
# ---------------------------------------------------------------------------


def test_missing_live_store_is_404_and_shows_up_later(
    make: Callable[..., TestClient], live_db: Path, tmp_path: Path
) -> None:
    path = tmp_path / "later.db"
    c = make(path)
    for url in route_urls(c, "a" * 64):
        r = c.get(url, params=LIVE)
        assert (r.status_code, r.json()["error"]) == (404, "env_unavailable"), url
    assert not path.exists()  # never created by a read
    assert _envs(c.get("/api/meta").json()) == {"paper": True, "live": False}
    live_db.rename(path)
    assert _envs(c.get("/api/meta").json()) == {"paper": True, "live": True}


def test_tower_without_a_live_path(make: Callable[..., TestClient]) -> None:
    r = make(None).get("/api/overview", params=LIVE)
    assert (r.status_code, r.json()["error"]) == (404, "env_unavailable")


@pytest.mark.parametrize("stamp", ["paper", None])
def test_a_store_not_stamped_live_is_never_shown_as_live(
    make: Callable[..., TestClient], tmp_path: Path, stamp: str | None
) -> None:
    path = tmp_path / "wrong.db"
    conn = connect(path)
    migrate(conn)
    if stamp:
        write_store_env(conn, stamp, NOW)
    conn.close()
    c = make(path)
    r = c.get("/api/overview", params=LIVE)
    assert (r.status_code, r.json()["error"]) == (503, "store_env_mismatch")
    assert _envs(c.get("/api/meta").json()) == {"paper": True, "live": False}


def test_a_corrupt_live_store_does_not_break_paper(
    make: Callable[..., TestClient], tmp_path: Path
) -> None:
    path = tmp_path / "junk.db"
    path.write_bytes(b"not a database" * 100)
    c = make(path)
    assert c.get("/api/overview", params=LIVE).status_code == 503
    assert c.get("/api/meta").status_code == 200


def test_invalid_live_settings_are_404_without_echoing_values(
    make: Callable[..., TestClient],
    live_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("arc.config._LIVE_ENV_PATH", tmp_path / "none.env")
    monkeypatch.setenv("ALPACA_API_KEY", "PKSECRETVALUE")
    r = make(live_db).get("/api/overview", params=LIVE)
    assert (r.status_code, r.json()["error"]) == (404, "env_unavailable")
    assert "PKSECRETVALUE" not in r.text


def test_unknown_env_is_422(make: Callable[..., TestClient], live_db: Path) -> None:
    assert make(live_db).get("/api/overview", params={"env": "prod"}).status_code == 422


# ---------------------------------------------------------------------------
# read-only, and no account number
# ---------------------------------------------------------------------------


def test_live_store_is_only_ever_opened_read_only(
    make: Callable[..., TestClient], live_db: Path
) -> None:
    before = hashlib.sha256(live_db.read_bytes()).hexdigest()
    real = sqlite3.connect
    opened: list[str] = []

    def spy(database: Any, *a: Any, **kw: Any) -> sqlite3.Connection:
        opened.append(str(database))
        return real(database, *a, **kw)

    c = make(live_db)
    with mock.patch("sqlite3.connect", spy):
        for url in route_urls(c, "a" * 64):
            c.get(url, params=LIVE)
    mine = [o for o in opened if live_db.name in o]
    assert mine and all("mode=ro" in o for o in mine), mine
    assert hashlib.sha256(live_db.read_bytes()).hexdigest() == before
    assert c.post("/api/overview", params=LIVE).status_code == 405


def test_no_response_carries_the_account_number(
    make: Callable[..., TestClient], live_db: Path
) -> None:
    c = make(live_db)
    seen = ""
    for url in route_urls(c, "a" * 64):
        for params in ({}, LIVE):
            seen += c.get(url, params=params).text
    assert AGENTIC not in seen
    assert "accountNumber=" in seen  # the halt text is served, with the number masked
    assert MASKED in seen


def test_mask_account_keeps_the_last_four_only() -> None:
    assert mask_account(AGENTIC) == MASKED  # even a store that held the full number
    assert mask_account(MASKED) == MASKED
    assert mask_account(None) is None and mask_account("12") is None


# ---------------------------------------------------------------------------
# serve wiring
# ---------------------------------------------------------------------------


def test_app_from_env_finds_the_live_store_next_to_the_paper_one(
    db: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ARC_TOWER_DB", str(db))
    monkeypatch.delenv("ARC_TOWER_LIVE_DB", raising=False)
    assert app_from_env().state.tower.live_db_path == db.resolve().with_name("arc-live.db")
    monkeypatch.setenv("ARC_TOWER_LIVE_DB", str(tmp_path / "x.db"))
    assert app_from_env().state.tower.live_db_path == (tmp_path / "x.db").resolve()
