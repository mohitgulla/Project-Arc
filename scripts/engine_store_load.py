"""Load check for the engine's database (E34.5): one-minute rule checks and a page reading them.

    PYTHONPATH=$PWD .venv/bin/python scripts/engine_store_load.py --out DIR [--sessions N]
        [--strategies 3] [--positions 4]

Writes simulated sessions (390 one-minute batches each) to a new database in DIR. Session 1
runs back to back, far faster than the engine will, while this process asks what a page asks.
Then it fills the other sessions and asks again. No market data, no live store.
"""

from __future__ import annotations

import argparse
import datetime as dt
import multiprocessing as mp
import statistics
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from arc.engine_store import repos as r
from arc.engine_store.files import init_engine_store, open_engine_ro, open_engine_store
from arc.engine_store.models import (
    InputSeen,
    Intent,
    Leg,
    LegQuote,
    Mark,
    Position,
    RuleEvent,
    Strategy,
    TradeKind,
)
from arc.models import LegIntent
from arc.store.db import connect
from arc.store.identity import write_store_env
from arc.store.migrate import migrate
from arc.utils.calendar import ET

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

ENTRY = ("spy_vs_sma200_pct", "vix_term_slope_pct", "iv_minus_rv_pts", "sessions_to_event")
TRACKED = ("adx_14", "mfi_14", "ema_8_21", "volume_shelf", "vix3m_prev_close")
EXIT = ("flat_by", "profit_target", "short_delta", "loss_limit")
MINUTES, SESSIONS_A_YEAR = 390, 252
START = dt.datetime(2027, 1, 4, 9, 30, tzinfo=ET)
MINUTE = dt.timedelta(minutes=1)


def _ids(s: int) -> dict[str, object]:
    return {
        "strategy_id": f"spy-put-spread-{s}",
        "strategy_version": 1,
        "strategy_hash": f"{s:064x}",
    }


def _seed(conn: sqlite3.Connection, strategies: int, positions: int) -> list[Position]:
    out = []
    legs = tuple(
        Leg(occ_symbol=f"SPY   270205P00{k}000", side=side)
        for k, side in ((640, LegIntent.SHORT), (635, LegIntent.LONG))
    )
    quotes = tuple(LegQuote(occ_symbol=x.occ_symbol, bid=1, ask=2, at=START) for x in legs)
    for s in range(strategies):
        r.StrategyRepo(conn).register(Strategy(**_ids(s), spec={}, registered_at=START))
        for p in range(positions):
            intent = Intent(
                **_ids(s), kind=TradeKind.SHADOW, action="open", window=f"w{p}", outcome="fired",
                legs=legs, quotes=quotes, qty=1, created_at=START,
            )  # fmt: skip
            r.IntentRepo(conn).add(intent)
            pos = Position(
                **_ids(s), kind=TradeKind.SHADOW, intent_id=intent.id, legs=legs, qty=1,
                entry_price="-0.85", settlement="flat_by", expiry=dt.date(2027, 2, 5),
                opened_at=START,
            )  # fmt: skip
            r.PositionRepo(conn).open(pos)
            out.append(pos)
    return out


def _batch(at: dt.datetime, strategies: int, positions: list[Position]) -> list[RuleEvent]:
    seen = tuple(
        InputSeen(name=n, value=688.1234, source="alpaca:iex", at=at, age_s=4.2)
        for n in ("spy_last", "spy_sma200")
    )
    roles = [("entry", x) for x in ENTRY] + [("tracked", x) for x in TRACKED]
    jobs = [(_ids(s), role, rule, None) for s in range(strategies) for role, rule in roles]
    jobs += [(p.model_dump(include={"strategy_id", "strategy_version", "strategy_hash"}), "exit",
              rule, p.id) for p in positions for rule in EXIT]  # fmt: skip
    return [
        RuleEvent(**ids, at=at, role=role, rule=rule, position_id=pid, result="pass",
                  value=1.2345, threshold=0.0, distance=1.2345, inputs=seen)
        for ids, role, rule, pid in jobs
    ]  # fmt: skip


def write_session(conn: sqlite3.Connection, n: int, strategies: int, positions: list[Position],
                  ms: list[float]) -> None:  # fmt: skip
    rules, marks = r.RuleRepo(conn), r.MarkRepo(conn)
    for i in range(MINUTES):
        at = START + dt.timedelta(days=n) + i * MINUTE
        batch = _batch(at, strategies, positions)
        t = time.perf_counter()
        with r.write_txn(conn):
            rules.log(batch)
            if i == MINUTES - 1:
                for p in positions:
                    marks.add(Mark(position_id=p.id, kind=TradeKind.SHADOW, at=at, daily=True,
                                   bid=1, ask=2, mid=1, pnl=5))  # fmt: skip
        ms.append((time.perf_counter() - t) * 1000)


def _writer(db: Path, audit: Path, strategies: int, q: mp.Queue[list[float]]) -> None:
    _quiet()
    conn = open_engine_store("paper", db=db, audit_db=audit)
    ms: list[float] = []
    write_session(conn, 0, strategies, r.PositionRepo(conn).list(kind=TradeKind.SHADOW), ms)
    conn.close()
    q.put(ms)


def _reads(conn: sqlite3.Connection, day: dt.datetime) -> dict[str, Callable[[], object]]:
    rules = r.RuleRepo(conn)
    sid = str(_ids(0)["strategy_id"])
    return {
        "all rules now": lambda: [rules.last(sid, 1, x) for x in (*ENTRY, *TRACKED)],
        "one rule, one day": lambda: rules.checks(
            sid, 1, ENTRY[0], since=day, until=day + dt.timedelta(hours=7)
        ),
        "day summary": lambda: rules.minutes(day.date()),
    }


def _line(name: str, ms: list[float]) -> str:
    p99 = sorted(ms)[int(len(ms) * 0.99)] if len(ms) > 1 else ms[0]
    mid = statistics.median(ms)
    return f"{name:18} n={len(ms):5}  median {mid:6.2f} ms  p99 {p99:6.2f}  max {max(ms):6.2f}"


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _quiet() -> None:
    structlog.configure(logger_factory=structlog.ReturnLoggerFactory())


def _time(call: Callable[[], object], ms: list[float]) -> None:
    t = time.perf_counter()
    call()
    ms.append((time.perf_counter() - t) * 1000)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--sessions", type=int, default=20)
    ap.add_argument("--strategies", type=int, default=3)
    ap.add_argument("--positions", type=int, default=4, help="open positions per strategy")
    a = ap.parse_args()
    _quiet()
    a.out.mkdir(parents=True)  # a new folder only: never an existing database
    audit, db = a.out / "audit.db", a.out / "engine-paper.db"
    old = connect(audit)
    migrate(old)
    write_store_env(old, "paper", START)
    old.close()
    init_engine_store("paper", now=START, db=db, audit_db=audit)
    conn = open_engine_store("paper", db=db, audit_db=audit)
    positions = _seed(conn, a.strategies, a.positions)
    per_minute = len(_batch(START, a.strategies, positions))
    _say(f"{a.strategies} strategies, {len(positions)} positions: {per_minute} checks a minute")

    ctx = mp.get_context("spawn")
    q: mp.Queue[list[float]] = ctx.Queue()
    w = ctx.Process(target=_writer, args=(db, audit, a.strategies, q))
    ro = open_engine_ro("paper", db=db)
    busy: dict[str, list[float]] = {}
    w.start()
    while w.is_alive() and ro.execute("SELECT 1 FROM rule_events LIMIT 1").fetchone() is None:
        time.sleep(0.001)  # time no read of an empty table
    while w.is_alive() and q.empty():
        for name, call in _reads(ro, START).items():
            _time(call, busy.setdefault(name, []))
    write_ms = q.get()
    w.join()
    _say("session 1, written back to back with a reader:")
    _say("  " + _line("write one minute", write_ms))
    for name, ms in busy.items():
        _say("  read " + _line(name, ms))

    def size() -> int:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return db.stat().st_size

    first, later = size(), []
    for n in range(1, a.sessions):
        write_session(conn, n, a.strategies, positions, later)
    total = size()
    checks = conn.execute("SELECT count(*) FROM rule_events").fetchone()[0]
    _say(f"after {a.sessions} sessions ({checks} checks):")
    if later:
        _say("  " + _line("write one minute", later))
        grow = (total - first) / (a.sessions - 1)
        _say(f"  size {total / 1e6:.0f} MB, {grow / 1e6:.2f} MB a session, "
             f"{grow * SESSIONS_A_YEAR / 1e9:.2f} GB a year")  # fmt: skip
    for name, call in _reads(ro, START + dt.timedelta(days=a.sessions // 2)).items():
        ms = []
        for _ in range(200):
            _time(call, ms)
        _say("  read " + _line(name, ms))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
