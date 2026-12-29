"""E34.5: the engine's database: halts copied in, files kept apart, rows that cannot be edited."""

from __future__ import annotations

import datetime as dt
import multiprocessing as mp
import re
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from arc.cli import main
from arc.config import ArcSettings
from arc.engine_store import files
from arc.engine_store import models as m
from arc.engine_store import repos as r
from arc.gate.halt import HaltScope, HaltSwitch, ResumeNotAuthorizedError
from arc.models import ApprovalDecision, LegIntent, OrderState
from arc.store.db import connect
from arc.store.identity import StoreEnvMismatchError, write_store_env
from arc.store.migrate import WrongStoreError, migrate, split_statements
from arc.store.order_state import IllegalTransitionError
from arc.store.repos import HaltRepo
from arc.utils.calendar import ET

if TYPE_CHECKING:
    from collections.abc import Iterator

NOW = dt.datetime(2026, 12, 28, 15, 45, tzinfo=ET)
MIN = dt.timedelta(minutes=1)
SHADOW, PAPER, LIVE = m.TradeKind.SHADOW, m.TradeKind.PAPER, m.TradeKind.LIVE
SID: dict[str, Any] = {"strategy_id": "s1", "strategy_version": 1, "strategy_hash": "h1"}
TABLES = {
    "strategies", "daily_inputs", "rule_events", "rule_minutes", "intents", "gate_decisions",
    "approvals", "orders", "order_events", "fills", "positions", "marks", "ledger", "halts",
    "events",
}  # fmt: skip
ROWS = [c for c in m.Row.__subclasses__() for c in (c, *c.__subclasses__()) if "table" in vars(c)]


# --- files -----------------------------------------------------------------------------------


def _audit(path: Path, env: str = "paper", halts: tuple[tuple[str, str], ...] = ()) -> Path:
    conn = connect(path)
    migrate(conn)
    write_store_env(conn, env, NOW)
    for actor, scope in halts:
        HaltSwitch(HaltRepo(conn)).halt(
            actor=actor, reason=f"{actor} reason", now=NOW - 3 * MIN, scope=HaltScope(scope)
        )
    conn.close()
    return path


TWO = (("arc:expiry", "opens"), ("arc:reconcile", "all"))


@pytest.fixture
def audit(tmp_path: Path) -> Path:
    return _audit(tmp_path / "arc.db", halts=TWO)


def _init(tmp_path: Path, audit: Path, env: str = "paper") -> Path:
    db = tmp_path / f"engine-{env}.db"
    files.init_engine_store(env, now=NOW, db=db, audit_db=audit)
    return db


@pytest.fixture
def conn(tmp_path: Path, audit: Path) -> Iterator[sqlite3.Connection]:
    c = files.open_engine_store("paper", db=_init(tmp_path, audit), audit_db=audit)
    r.StrategyRepo(c).register(_strategy())
    yield c
    c.close()


def _strategy(**kw: Any) -> m.Strategy:
    return m.Strategy(**{**SID, "spec": {"symbol": "SPY"}, "registered_at": NOW, **kw})


def test_init_makes_15_tables_and_copies_both_halts(tmp_path: Path, audit: Path) -> None:
    db = _init(tmp_path, audit)
    conn = files.open_engine_store("paper", db=db, audit_db=audit)
    names = {n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert names == TABLES | {"store_identity", "schema_version"}
    old = connect(audit)
    before = [dict(h) for h in old.execute("SELECT * FROM halts ORDER BY rowid")]
    old.close()
    after = [dict(h) for h in conn.execute("SELECT * FROM halts ORDER BY rowid")]
    for b, a in zip(before, after, strict=True):
        assert a["origin_id"] == b["id"]
        assert {k: a[k] for k in b if k != "id"} == {k: b[k] for k in b if k != "id"}
    state = HaltSwitch(HaltRepo(conn), now=NOW).state()
    assert state.halted and len(state.active) == 2
    conn.close()


def test_only_the_owner_clears_a_copied_halt(conn: sqlite3.Connection) -> None:
    cfg = ArcSettings(_env_file=None, owner_slack_user_id="UOWNER")
    switch = HaltSwitch(HaltRepo(conn), now=NOW)
    with pytest.raises(ResumeNotAuthorizedError):
        switch.resume(actor="U-someone", config=cfg, now=NOW)
    assert len(switch.state().active) == 2
    assert len(switch.resume(actor="UOWNER", config=cfg, now=NOW)) == 2
    assert not switch.state().opens_blocked


def test_init_again_adds_only_what_is_missing(tmp_path: Path, audit: Path) -> None:
    db = _init(tmp_path, audit)
    assert files.init_engine_store("paper", now=NOW, db=db, audit_db=audit) == []
    old = connect(audit)
    HaltSwitch(HaltRepo(old)).halt(actor="U1", reason="new one", now=NOW)
    old.close()
    with pytest.raises(files.EngineStoreError, match="new one"):
        files.open_engine_store("paper", db=db, audit_db=audit)
    copied = files.init_engine_store("paper", now=NOW, db=db, audit_db=audit)
    assert [h.reason for h in copied] == ["new one"]
    files.open_engine_store("paper", db=db, audit_db=audit).close()


def test_a_halt_cleared_here_does_not_come_back(tmp_path: Path, audit: Path) -> None:
    db = _init(tmp_path, audit)
    conn = connect(db)
    HaltRepo(conn).clear_all(actor="owner")  # what HaltSwitch does after its owner check
    conn.close()
    assert files.init_engine_store("paper", now=NOW, db=db, audit_db=audit) == []
    files.open_engine_store("paper", db=db, audit_db=audit).close()


def test_a_failed_init_leaves_nothing_usable(
    tmp_path: Path, audit: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("killed")

    monkeypatch.setattr(files, "insert", boom)
    with pytest.raises(RuntimeError, match="killed"):
        _init(tmp_path, audit)
    raw = sqlite3.connect(tmp_path / "engine-paper.db")
    assert raw.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    raw.close()
    with pytest.raises(WrongStoreError):
        files.open_engine_store("paper", db=tmp_path / "engine-paper.db", audit_db=audit)
    monkeypatch.undo()
    assert files.open_engine_store("paper", db=_init(tmp_path, audit), audit_db=audit)


def test_start_is_refused_without_the_init_step(tmp_path: Path, audit: Path) -> None:
    db = tmp_path / "engine-paper.db"
    with pytest.raises(files.EngineStoreError, match="arc engine init"):
        files.open_engine_store("paper", db=db, audit_db=audit)
    assert not db.exists()
    # A database made by hand, with the schema and the stamp but no copy step.
    conn = connect(db)
    with r.write_txn(conn):
        files.migrate_in_transaction(conn, files.SCHEMA_DIR)
        files.insert_store_env(conn, "paper", NOW)
    conn.close()
    with pytest.raises(files.EngineStoreError, match="never copied"):
        files.open_engine_store("paper", db=db, audit_db=audit)


def test_an_unreadable_audit_store_blocks_init_and_start(tmp_path: Path, audit: Path) -> None:
    db = tmp_path / "engine-paper.db"
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 500)
    unstamped = connect(tmp_path / "unstamped.db")
    migrate(unstamped)
    unstamped.close()
    for source in (tmp_path / "gone.db", bad, tmp_path / "unstamped.db"):
        with pytest.raises(files.EngineStoreError):
            files.init_engine_store("paper", now=NOW, db=db, audit_db=source)
        assert not db.exists()
    _init(tmp_path, audit)
    for source in (tmp_path / "gone.db", bad, db):
        with pytest.raises(files.EngineStoreError):
            files.open_engine_store("paper", db=db, audit_db=source)


def test_the_wrong_environment_is_refused(tmp_path: Path, audit: Path) -> None:
    live_audit = _audit(tmp_path / "arc-live.db", "live")
    db = _init(tmp_path, audit)
    with pytest.raises(StoreEnvMismatchError):  # live engine, paper file
        files.open_engine_store("live", db=db, audit_db=live_audit)
    with pytest.raises(StoreEnvMismatchError):
        files.open_engine_ro("live", db=db)
    with pytest.raises(StoreEnvMismatchError):
        files.init_engine_store("live", now=NOW, db=db, audit_db=live_audit)
    with pytest.raises(StoreEnvMismatchError):  # paper engine, halts of the live store
        files.init_engine_store("paper", now=NOW, db=tmp_path / "x.db", audit_db=live_audit)
    assert not (tmp_path / "x.db").exists()
    with pytest.raises(files.EngineStoreError):
        files.open_engine_store("paper", db=db, audit_db=live_audit)
    assert files.engine_db_path("paper").name == "engine-paper.db"
    assert files.engine_db_path("live").name == "engine-live.db"
    with pytest.raises(ValueError, match="unknown environment"):
        files.engine_db_path("staging")


def test_old_and_new_stores_cannot_be_swapped(tmp_path: Path, audit: Path) -> None:
    conn = connect(_init(tmp_path, audit))
    with pytest.raises(WrongStoreError):
        migrate(conn)  # what every old command does first
    conn.close()
    with pytest.raises(WrongStoreError):
        files.init_engine_store("paper", now=NOW, db=audit, audit_db=audit)


def test_cli_init_and_status(
    tmp_path: Path, audit: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARC_ENV", "paper")
    paths = ["--db", str(tmp_path / "e.db"), "--audit-db", str(audit)]
    assert main(["engine", "status", *paths]) == 1
    assert "REFUSED" in capsys.readouterr().out and not (tmp_path / "e.db").exists()
    assert main(["engine", "init", *paths]) == 0
    out = capsys.readouterr().out
    assert "2 active halt(s) copied" in out and "may start: yes" in out
    assert "scope opens  arc:expiry" in out and "scope all  arc:reconcile" in out
    old = connect(audit)
    HaltSwitch(HaltRepo(old)).halt(actor="U1", reason="later", now=NOW)
    old.close()
    assert main(["engine", "status", *paths]) == 1
    assert "may start: no" in capsys.readouterr().out


def test_split_statements_keeps_triggers_whole() -> None:
    sql = "-- a; b\nCREATE TABLE t (x);\nCREATE TRIGGER g BEFORE DELETE ON t\n"
    sql += "BEGIN\n  SELECT 1;\nEND;\n"
    assert len(list(split_statements(sql))) == 2
    with pytest.raises(ValueError, match="unfinished"):
        list(split_statements("CREATE TABLE t (x)"))


# --- models ----------------------------------------------------------------------------------


def test_every_table_has_one_model_with_the_same_columns(conn: sqlite3.Connection) -> None:
    assert {c.table for c in ROWS} == TABLES and len(ROWS) == 15
    for model in ROWS:
        columns = {c[1] for c in conn.execute(f"PRAGMA table_info({model.table})")}
        fields = {f"{f}_json" if f in model.json_fields else f for f in model.model_fields}
        assert fields == columns, model.table
        assert model.model_config["extra"] == "forbid"


def test_models_refuse_bad_rows() -> None:
    with pytest.raises(ValidationError, match="extra"):
        m.Event(at=NOW, type="x", surprise=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="aware"):
        m.Event(at=NOW.replace(tzinfo=None), type="x")
    with pytest.raises(ValidationError, match="needs an approval"):
        _strategy(stage="paper")
    with pytest.raises(ValidationError, match="needs a reason"):
        _check(result="unknown")
    with pytest.raises(ValidationError, match="only blocker"):
        _check(result="pass", only_blocker=True)
    with pytest.raises(ValidationError, match="exactly one"):
        m.DailyInput(name="cpi", source="bls", data_at=NOW, fetched_at=NOW)
    with pytest.raises(ValidationError, match="token"):
        _gate("i", SHADOW, token="t")
    with pytest.raises(ValidationError, match="all three prices"):
        m.Fill(intent_id="i", kind=SHADOW, occ_symbol="A", side="buy", qty=1, price=1, at=NOW)
    with pytest.raises(ValidationError):
        _order("i", "g", "a", kind=SHADOW)


# --- the trade trail -------------------------------------------------------------------------

LEGS = (
    m.Leg(occ_symbol="SPY1P", side=LegIntent.SHORT),
    m.Leg(occ_symbol="SPY2P", side=LegIntent.LONG),
)
QUOTES = tuple(
    m.LegQuote(occ_symbol=x.occ_symbol, bid=Decimal("1.10"), ask=Decimal("1.20"), at=NOW)
    for x in LEGS
)


def _check(**kw: Any) -> m.RuleEvent:
    return m.RuleEvent(**{**SID, "at": NOW, "role": "entry", "rule": "vix", "result": "pass", **kw})


def _intent(kind: m.TradeKind, window: str = "2026-W53", **kw: Any) -> m.Intent:
    base = {**SID, "kind": kind, "action": "open", "window": window, "outcome": "fired",
            "legs": LEGS, "quotes": QUOTES, "qty": 1, "created_at": NOW, "expires_at": NOW + MIN,
            "band": {"lo": "-0.85", "hi": "-0.80", "max_steps": 2}}  # fmt: skip
    return m.Intent(**{**base, **kw})


def _gate(intent_id: str, kind: m.TradeKind, **kw: Any) -> m.GateResult:
    base = {"intent_id": intent_id, "kind": kind, "payload_hash": "p", "passed": True, "at": NOW}
    return m.GateResult(**{**base, **kw})


def _approval(intent_id: str, **kw: Any) -> m.Approval:
    base = {"intent_id": intent_id, "kind": PAPER, "payload_hash": "p", "decision": "approved",
            "approver": "s1 v1", "via": "standing", "at": NOW}  # fmt: skip
    return m.Approval(**{**base, **kw})


def _order(intent_id: str, gate: str, approval: str, **kw: Any) -> m.Order:
    base = {**SID, "kind": PAPER, "intent_id": intent_id, "gate_decision_id": gate,
            "approval_id": approval, "payload_hash": "p", "client_order_id": "c1",
            "limit_price": Decimal("-0.85"), "qty": 1, "created_at": NOW,
            "updated_at": NOW}  # fmt: skip
    return m.Order(**{**base, **kw})


def _position(intent_id: str, kind: m.TradeKind, **kw: Any) -> m.Position:
    base = {**SID, "kind": kind, "intent_id": intent_id, "legs": LEGS, "qty": 2,
            "entry_price": Decimal("-0.85"), "settlement": "flat_by",
            "expiry": dt.date(2027, 1, 27), "opened_at": NOW}  # fmt: skip
    return m.Position(**{**base, **kw})


def _shadow_fill(intent_id: str) -> m.Fill:
    return m.Fill(
        intent_id=intent_id, kind=SHADOW, occ_symbol="SPY1P", side="sell", qty=1,
        price=Decimal("1.12"), price_mid=Decimal("1.15"), price_25=Decimal("1.12"),
        price_50=Decimal("1.10"), quote=QUOTES[0], at=NOW,
    )  # fmt: skip


def _paper_order(conn: sqlite3.Connection, **kw: Any) -> m.Order:
    intent = _intent(PAPER)
    gate, ok = _gate(intent.id, PAPER, token="t"), _approval(intent.id)
    r.IntentRepo(conn).add(intent)
    r.GateResultRepo(conn).add(gate)
    r.ApprovalRepo(conn).add(ok)
    return r.OrderRepo(conn).create(_order(intent.id, gate.id, ok.id, **kw))


def _full_trade(conn: sqlite3.Connection) -> None:
    """At least one row in every table."""
    order = _paper_order(conn)
    orders = r.OrderRepo(conn)
    orders.transition(order.id, OrderState.SUBMITTED, actor="engine", now=NOW, broker_order_id="b1")
    orders.transition(order.id, OrderState.FILLED, actor="engine", now=NOW + MIN)
    fill = m.Fill(intent_id=order.intent_id, kind=PAPER, order_id=order.id, broker_ref="f1",
                  occ_symbol="SPY1P", side="sell", qty=1, price="1.10", at=NOW)  # fmt: skip
    assert r.FillRepo(conn).add([fill, fill]) == 1
    pos = _position(order.intent_id, PAPER, id="pos-paper")
    r.PositionRepo(conn).open(pos)
    r.MarkRepo(conn).add(m.Mark(position_id=pos.id, kind=PAPER, at=NOW, bid=1, ask=2, mid=1, pnl=5))
    entry = {"entry": "trade", "cash": "110.00", "occ_symbol": "SPY1P", "contracts": -1}
    r.LedgerRepo(conn).add(m.LedgerEntry(**SID, **entry, kind=PAPER, ref="f1", at=NOW))
    r.RuleRepo(conn).log([_check()])
    r.DailyInputRepo(conn).add(
        m.DailyInput(name="vix", value=17.5, source="cboe", data_at=NOW, fetched_at=NOW)
    )
    r.EventRepo(conn).add(m.Event(at=NOW, type="heartbeat"))


def test_a_paper_trade_reads_back_as_written(conn: sqlite3.Connection) -> None:
    _full_trade(conn)
    (order,) = r.OrderRepo(conn).list(kind=PAPER)
    assert order.state is OrderState.FILLED and order.broker_order_id == "b1"
    assert (order.strategy_id, order.strategy_version, order.strategy_hash) == ("s1", 1, "h1")
    assert order.limit_price == Decimal("-0.85") and order.created_at == NOW
    assert [c.to_state for c in r.OrderRepo(conn).changes(order.id)] == ["submitted", "filled"]
    intent = r.IntentRepo(conn).get(order.intent_id)
    assert intent is not None and intent.legs == LEGS and intent.quotes == QUOTES
    assert r.LedgerRepo(conn).cash("s1", 1, kind=PAPER) == Decimal("110.00")
    assert r.LedgerRepo(conn).contracts(kind=PAPER) == {"SPY1P": -1}
    for model in ROWS:
        rows = conn.execute(f"SELECT * FROM {model.table}").fetchall()
        assert rows, model.table
        assert [model.from_row(x).to_row() for x in rows] == [dict(x) for x in rows]


APPEND_ONLY = TABLES - {"strategies", "rule_minutes", "orders", "positions", "halts"}


@pytest.mark.parametrize("table", sorted(TABLES | {"store_identity"}))
def test_no_row_is_deleted_and_history_is_not_edited(conn: sqlite3.Connection, table: str) -> None:
    _full_trade(conn)
    with pytest.raises(sqlite3.IntegrityError, match=table):
        conn.execute(f"DELETE FROM {table}")
    for column in [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]:
        if table in APPEND_ONLY | {"store_identity"}:
            with pytest.raises(sqlite3.IntegrityError, match="append-only|written once"):
                conn.execute(f"UPDATE {table} SET {column} = {column}")


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE strategies SET strategy_hash = 'h2'",
        "UPDATE strategies SET spec_json = '{}'",
        "UPDATE rule_minutes SET passed = 0",
        "UPDATE orders SET limit_price = '-0.10'",
        "UPDATE orders SET strategy_version = 2",
        "UPDATE orders SET broker_order_id = 'b2'",
        "UPDATE positions SET qty = 3",
        "UPDATE positions SET legs_json = '[]'",
        "UPDATE halts SET scope = 'opens' WHERE scope = 'all'",
        "UPDATE halts SET reason = ''",
        "INSERT OR REPLACE INTO events (id, at, type, severity, message, data_json) "
        "SELECT id, at, 'x', severity, message, data_json FROM events",
    ],
)
def test_frozen_columns_refuse_a_change(conn: sqlite3.Connection, sql: str) -> None:
    _full_trade(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql)


def test_kind_is_required_in_every_list() -> None:
    of_kind = [r.IntentRepo, r.GateResultRepo, r.ApprovalRepo, r.OrderRepo, r.FillRepo,
               r.PositionRepo, r.LedgerRepo]  # fmt: skip
    for repo in of_kind:
        args = ("s1", 1) if repo is r.LedgerRepo else ()
        with pytest.raises(TypeError, match="kind"):
            repo(None).list(*args)  # type: ignore[arg-type,call-arg]
    with pytest.raises(TypeError, match="kind"):
        r.LedgerRepo(None).cash("s1", 1)  # type: ignore[arg-type,call-arg]


def test_shadow_and_paper_rows_stay_apart(conn: sqlite3.Connection) -> None:
    _full_trade(conn)
    shadow = _intent(SHADOW)
    r.IntentRepo(conn).add(shadow)
    r.FillRepo(conn).add([_shadow_fill(shadow.id)])
    r.PositionRepo(conn).open(_position(shadow.id, SHADOW))
    for repo in (r.IntentRepo(conn), r.FillRepo(conn), r.PositionRepo(conn)):
        assert [x.kind for x in repo.list(kind=PAPER)] == [PAPER]
        assert [x.kind for x in repo.list(kind=SHADOW)] == [SHADOW]
        assert repo.list(kind=LIVE) == []
    # a row cannot claim another kind than its intent
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        r.GateResultRepo(conn).add(_gate(shadow.id, PAPER))
    # and a paper file takes no live row
    with pytest.raises(sqlite3.IntegrityError, match="other environment"):
        r.IntentRepo(conn).add(_intent(LIVE))
    with pytest.raises(sqlite3.IntegrityError, match="other environment"):
        r.LedgerRepo(conn).add(m.LedgerEntry(**SID, kind=LIVE, entry="deposit", ref="d", at=NOW))


def test_an_order_needs_its_own_gate_pass_and_approval(conn: sqlite3.Connection) -> None:
    intent = _intent(PAPER)
    refusal = m.Blocker(source="limit", code="max_loss")
    good, bad = _gate(intent.id, PAPER), _gate(intent.id, PAPER, passed=False, violations=[refusal])
    yes, no = _approval(intent.id), _approval(intent.id, decision=ApprovalDecision.REJECTED)
    r.IntentRepo(conn).add(intent)
    for g in (good, bad):
        r.GateResultRepo(conn).add(g)
    for a in (yes, no):
        r.ApprovalRepo(conn).add(a)
    orders = r.OrderRepo(conn)
    wrong = [
        _order(intent.id, bad.id, yes.id),
        _order(intent.id, good.id, no.id),
        _order(intent.id, good.id, "none"),
        _order(intent.id, good.id, yes.id, payload_hash="other"),
        _order("none", good.id, yes.id),
        _order(intent.id, good.id, yes.id, strategy_hash="h2"),
    ]
    for order in wrong:
        with pytest.raises(sqlite3.IntegrityError):
            orders.create(order)
    first = orders.create(_order(intent.id, good.id, yes.id))
    assert orders.create(_order(intent.id, good.id, yes.id)) == first  # a retry
    with pytest.raises(ValueError, match="another order"):
        orders.create(_order(intent.id, good.id, yes.id, qty=2))


def test_order_moves_follow_the_state_table(conn: sqlite3.Connection) -> None:
    order, orders = _paper_order(conn), r.OrderRepo(conn)
    with pytest.raises(IllegalTransitionError):
        orders.transition(order.id, OrderState.FILLED, actor="x", now=NOW)
    assert orders.changes(order.id) == []
    for _ in range(2):  # the same move twice is one event
        orders.transition(order.id, OrderState.SUBMITTED, actor="x", now=NOW, broker_order_id="b")
    assert len(orders.changes(order.id)) == 1
    assert orders.list(kind=PAPER, states=[OrderState.SUBMITTED])[0].id == order.id
    assert orders.list(kind=PAPER, states=[OrderState.FILLED]) == []


def test_one_open_per_strategy_kind_and_window(conn: sqlite3.Connection) -> None:
    repo = r.IntentRepo(conn)
    blocked = _intent(SHADOW, outcome="blocked", blockers=[m.Blocker(source="rule", code="vix")])
    repo.add(blocked)
    with pytest.raises(sqlite3.IntegrityError):
        repo.add(_intent(SHADOW))
    repo.add(_intent(PAPER))
    repo.add(_intent(SHADOW, window="2027-W01"))
    found = repo.for_window("s1", 1, "2026-W53", kind=SHADOW)
    assert found == blocked and found.only_blocker == "vix"


def test_a_quote_without_a_bid_reads_back(conn: sqlite3.Connection) -> None:
    """Nobody bids for a worthless long leg: normal for a close (D218)."""
    quotes = (QUOTES[0].model_copy(update={"bid": None}), QUOTES[1])
    i = _intent(PAPER, quotes=quotes)
    r.IntentRepo(conn).add(i)
    assert r.IntentRepo(conn).get(i.id) == i


def test_a_position_shrinks_and_closes_once(conn: sqlite3.Connection) -> None:
    intent, repo = _intent(SHADOW), r.PositionRepo(conn)
    r.IntentRepo(conn).add(intent)
    pos = _position(intent.id, SHADOW)
    repo.open(pos)
    with pytest.raises(ValueError, match="cannot close 3 of 2"):
        repo.reduce(pos.id, 3, reason="x", now=NOW)
    assert repo.reduce(pos.id, 1, reason="part", now=NOW).closed_at is None
    assert len(repo.list(kind=SHADOW, open_only=True)) == 1
    done = repo.reduce(pos.id, 1, reason="flat_by", now=NOW + MIN)
    assert (done.qty, done.exit_reason, done.closed_at) == (0, "flat_by", NOW + MIN)
    assert repo.list(kind=SHADOW, open_only=True) == []
    with pytest.raises(ValueError, match="no open position"):
        repo.reduce(pos.id, 1, reason="again", now=NOW)


def test_a_strategy_version_is_frozen(conn: sqlite3.Connection) -> None:
    repo = r.StrategyRepo(conn)
    repo.register(_strategy())
    with pytest.raises(r.StrategyChangedError, match="new version"):
        repo.register(_strategy(strategy_hash="h2"))
    repo.set_stage("s1", 1, m.Stage.PAPER, approved_by="owner", now=NOW)
    got = repo.get("s1", 1)
    assert got is not None and (got.stage, got.approved_by) == (m.Stage.PAPER, "owner")
    note = r.EventRepo(conn).last("strategy.stage")
    assert note is not None and note.data == {"from": "shadow", "to": "paper", "by": "owner"}


def test_checks_are_counted_once_per_minute(conn: sqlite3.Connection) -> None:
    repo = r.RuleRepo(conn)
    batch = [
        _check(),
        _check(at=NOW + MIN, result="fail", only_blocker=True, changed=True, distance=-0.4),
        _check(at=NOW + 2 * MIN, result="unknown", reason="stale", only_blocker=True),
    ]
    assert repo.log(batch) == 3
    assert repo.log(batch) == 0  # a restart replays the same minutes
    (row,) = repo.minutes(NOW.date())
    assert (row.passed, row.failed, row.unknown, row.only_blocker) == (1, 1, 1, 2)
    assert repo.last("s1", 1, "vix") == batch[2].model_copy(update={"id": 3})
    assert len(repo.checks("s1", 1, "vix", since=NOW, until=NOW + MIN)) == 2


def test_a_replay_sees_only_what_was_known(conn: sqlite3.Connection) -> None:
    repo = r.DailyInputRepo(conn)
    day = dt.timedelta(days=1)
    for value, at in ((17.0, NOW - day), (18.0, NOW)):
        repo.add(m.DailyInput(name="vix", value=value, source="cboe", data_at=at, fetched_at=at))
    before, after = repo.latest("vix", as_of=NOW - MIN), repo.latest("vix", as_of=NOW)
    assert before is not None and before.value == 17.0
    assert after is not None and after.value == 18.0


def test_a_failed_batch_writes_nothing(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError), r.write_txn(conn):
        r.EventRepo(conn).add(m.Event(at=NOW, type="first"))
        r.IntentRepo(conn).add(_intent(LIVE))
    assert r.EventRepo(conn).last("first") is None


# --- two writers, one reader -----------------------------------------------------------------


def _write_minutes(db: str, audit: str, rule: str, n: int) -> None:
    conn = files.open_engine_store("paper", db=Path(db), audit_db=Path(audit))
    for i in range(n):
        r.RuleRepo(conn).log([_check(rule=rule, at=NOW + i * MIN)])
    conn.close()


def test_two_processes_write_while_one_reads(tmp_path: Path, audit: Path) -> None:
    db, n = _init(tmp_path, audit), 150
    conn = files.open_engine_store("paper", db=db, audit_db=audit)
    r.StrategyRepo(conn).register(_strategy())
    conn.close()
    ctx = mp.get_context("spawn")
    writers = [ctx.Process(target=_write_minutes, args=(str(db), str(audit), x, n)) for x in "ab"]
    for w in writers:
        w.start()
    reader = files.open_engine_ro("paper", db=db)
    while any(w.is_alive() for w in writers):
        with reader:  # one snapshot: the checks and their counts always agree
            reader.execute("BEGIN")
            events = reader.execute("SELECT count(*) FROM rule_events").fetchone()[0]
            counted = sum(x.passed for x in r.RuleRepo(reader).minutes(NOW.date()))
        assert events == counted
    for w in writers:
        w.join(60)
        assert w.exitcode == 0
    assert sum(x.passed for x in r.RuleRepo(reader).minutes(NOW.date())) == 2 * n
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        r.EventRepo(reader).add(m.Event(at=NOW, type="x"))
    reader.close()


def test_the_schema_file_names_every_append_only_table() -> None:
    sql = (files.SCHEMA_DIR / "001_engine.sql").read_text()
    stamp = {"store_identity"}
    assert set(re.findall(r"CREATE TRIGGER (\w+)_no_update", sql)) == APPEND_ONLY | stamp
    assert set(re.findall(r"CREATE TRIGGER (\w+)_no_delete", sql)) == TABLES | stamp
