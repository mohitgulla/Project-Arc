"""Market inputs of the live store, copied from the paper store (E29.6b, D142).

The live process (``ARC_ENV=live``, ``data/arc-live.db``) runs its own personas and
trading loop, but not the fetch-only sources: those keep running once, on the paper
store, and :func:`sync_live_inputs` copies what they wrote at the start of every live
tick. ``config/live_inputs.yaml`` puts every job and context kind in one class:

* **copy** - paper runs the job, live copies its rows (same ids, original timestamps);
* **fill** - copied too, and live also runs the job for the names paper does not cover;
* **run** - live's own personas, loop and book jobs;
* **never** - research work that stays on paper.

A context row is copied only when its kind is a ``copy`` kind **and** a copy/fill job
wrote it, so nothing a paper persona wrote can cross. Tables are classified in
:mod:`arc.live_plan`.

Missing or stale paper data raises one opens-only halt (:data:`ACTOR`), cleared by the
next healthy check; exits, monitor and reconcile keep running. Paper's own halts are
never read. The paper store is opened ``mode=ro``.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from arc.live_plan import LiveInputs, load_live_inputs
from arc.utils.calendar import ET, is_session, previous_session, session_close

if TYPE_CHECKING:
    from collections.abc import Iterable

    from arc.routines.config import RoutinesConfig

__all__ = [
    "ACTOR",
    "LiveInputsError",
    "SyncReport",
    "apply_opens_halt",
    "freshness_problems",
    "missing_betas",
    "notice_due",
    "open_paper",
    "refresh_live_inputs",
    "sync_live_inputs",
    "uncovered_betas",
    "uncovered_subjects",
]

log = structlog.get_logger(__name__)

#: ``halts.actor`` of the opens-only halt this module raises (and alone may clear).
ACTOR = "arc:live-inputs"
#: ``routine_state`` key: the ET day the last ``[Ops]`` stale-data notice was posted.
NOTICE_KEY = "live_inputs:notice_day"


class LiveInputsError(RuntimeError):
    """The paper store cannot be used as a source (missing, unreadable or not paper)."""


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


@dataclass
class SyncReport:
    """What one sync wrote (rows per table and per context kind) and what is wrong."""

    tables: dict[str, int] = field(default_factory=dict)
    kinds: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0
    problems: list[str] = field(default_factory=list)

    @property
    def written(self) -> int:
        return sum(self.tables.values()) + sum(self.kinds.values())

    def as_json(self) -> dict[str, Any]:
        return {
            "written": self.written,
            "tables": self.tables,
            "kinds": self.kinds,
            "seconds": round(self.seconds, 3),
            "problems": self.problems,
        }


def open_paper(path: Path | str) -> sqlite3.Connection:
    """The paper store, read-only; refuses a store not stamped ``paper`` (D70)."""
    from arc.store.identity import read_store_env

    p = Path(path)
    if not p.is_file():
        msg = f"paper store {p.name} not found"
        raise LiveInputsError(msg)
    try:
        conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        ident = read_store_env(conn)
    except sqlite3.Error as exc:
        msg = f"paper store {p.name} unreadable ({exc})"
        raise LiveInputsError(msg) from exc
    if ident is None or ident.env != "paper":
        conn.close()
        msg = f"{p.name} is not a paper store"
        raise LiveInputsError(msg)
    return conn


def _context_rows(
    paper: sqlite3.Connection, live: sqlite3.Connection, cfg: LiveInputs, now: _dt.datetime
) -> dict[str, list[sqlite3.Row]]:
    """Paper's active, unexpired rows of the copied kinds written by a copied job, minus
    rows live holds already and rows older than live's own entry for the subject."""
    from arc.utils.timestamps import to_db

    at = to_db(now)
    kinds, producers = sorted(cfg.kinds.copy_), sorted(cfg.jobs.producers)
    marks_k, marks_p = ",".join("?" * len(kinds)), ",".join("?" * len(producers))
    have = {
        r[0]
        for r in live.execute(
            f"SELECT id FROM context_entries WHERE kind IN ({marks_k})",  # noqa: S608
            kinds,
        )
    }
    current = {
        (r[0], r[1]): r[2]
        for r in live.execute(
            f"""SELECT kind, subject, max(valid_from) FROM context_entries
                WHERE status = 'active' AND kind IN ({marks_k}) GROUP BY kind, subject""",  # noqa: S608
            kinds,
        )
    }
    out: dict[str, list[sqlite3.Row]] = {}
    for r in paper.execute(
        f"""SELECT * FROM context_entries
            WHERE status = 'active' AND kind IN ({marks_k}) AND produced_by IN ({marks_p})
              AND valid_from <= ? AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY valid_from, created_at, rowid""",  # noqa: S608 - placeholders only
        (*kinds, *producers, at, at),
    ):
        if r["id"] in have or r["valid_from"] < current.get((r["kind"], r["subject"]), ""):
            continue
        out.setdefault(r["kind"], []).append(r)
    return out


def sync_live_inputs(
    paper: sqlite3.Connection,
    live: sqlite3.Connection,
    routines: RoutinesConfig,
    *,
    now: _dt.datetime,
    cfg: LiveInputs | None = None,
) -> SyncReport:
    """Copy paper's market data into *live* (idempotent; never writes *paper*).

    The first run copies the whole beta / correlation / IV history and the earnings
    calendar, but only two days of other documents, so the Scalp gets no backlog.
    """
    from arc.experiments.reference import sync_reference_tables
    from arc.store.copy import copy_entries, copy_raw_docs, sync_raw_docs

    cfg = cfg or load_live_inputs()
    t0 = time.perf_counter()
    rep = SyncReport()
    paper.execute("BEGIN")  # one consistent read snapshot while paper's tick writes
    try:
        rep.tables = sync_reference_tables(paper, live, as_of=now)
        rows = _context_rows(paper, live, cfg, now)
        docs = sync_raw_docs(paper, live, as_of=now)
        docs += copy_raw_docs(paper, live, [r["subject"] for r in rows.get("raw_doc_ref", [])])
        rep.tables["raw_docs"] = rep.tables.get("raw_docs", 0) + docs
        rep.kinds = {
            k: copy_entries(paper, live, rows.get(k, []), routines) for k in cfg.kinds.copy_
        }
    finally:
        paper.rollback()
    rep.seconds = time.perf_counter() - t0
    log.info("live_inputs.synced", written=rep.written, seconds=round(rep.seconds, 3))
    return rep


# ---------------------------------------------------------------------------
# freshness -> opens-only halt
# ---------------------------------------------------------------------------


def _judged(cfg: LiveInputs, now: _dt.datetime) -> bool:
    et = now.astimezone(ET)
    if not is_session(et.date()) or et.time() < cfg.freshness.judge_from:
        return False
    return et < session_close(et.date())  # the day's entries expire at the close


def freshness_problems(conn: sqlite3.Connection, cfg: LiveInputs, now: _dt.datetime) -> list[str]:
    """What the live store's copied data lacks right now (empty = fresh enough to open)."""
    from arc.utils.timestamps import to_db

    f = cfg.freshness
    today = now.astimezone(ET).date()
    out: list[str] = []
    prior = previous_session(today)
    for tables, floor in ((f.today, today), (f.last_session, prior)):
        for table in tables:
            row = conn.execute(
                f"SELECT max(day) FROM {table} WHERE day <= ?",  # noqa: S608 - validated names
                (today.isoformat(),),
            ).fetchone()
            newest = row[0]
            if newest is None or newest < floor.isoformat():
                out.append(f"{table} newest {newest or 'none'}, need {floor}")
    newest = conn.execute(
        "SELECT max(ingested_at) FROM raw_docs WHERE ingested_at <= ?",
        (now.astimezone(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),),
    ).fetchone()[0]
    if newest is None:
        out.append("no documents")
    else:
        age = now - _dt.datetime.fromisoformat(newest)
        if age > _dt.timedelta(minutes=f.raw_docs_max_age_minutes):
            out.append(f"newest document {age.total_seconds() / 3600:.1f} h old")
    at = to_db(now)
    for kind in f.kinds:
        if not conn.execute(
            """SELECT 1 FROM context_entries WHERE kind = ? AND status = 'active'
               AND valid_from <= ? AND (expires_at IS NULL OR expires_at > ?) LIMIT 1""",
            (kind, at, at),
        ).fetchone():
            out.append(f"no current {kind}")
    return out


def apply_opens_halt(conn: sqlite3.Connection, problems: list[str], now: _dt.datetime) -> None:
    """One opens-only halt while *problems* exist; this module's own halt is cleared after."""
    from arc.gate.halt import HaltScope, HaltSwitch
    from arc.store.repos import HaltRepo

    repo = HaltRepo(conn)
    mine = [h for h in repo.active() if h["actor"] == ACTOR]
    if problems and not mine:
        HaltSwitch(repo).halt(
            actor=ACTOR,
            reason=f"live market data: {'; '.join(problems)}"[:300],
            now=now,
            scope=HaltScope.OPENS,
        )
    elif not problems:
        for h in mine:
            repo.resume(h["id"], actor=ACTOR, at=now.astimezone(_dt.UTC).isoformat())


def notice_due(conn: sqlite3.Connection, now: _dt.datetime) -> bool:
    """True once per ET day (records the day)."""
    from arc.routines.runs import RoutineStateRepo

    state = RoutineStateRepo(conn)
    day = now.astimezone(ET).date().isoformat()
    if state.get(NOTICE_KEY) == day:
        return False
    state.set(NOTICE_KEY, day, now=now)
    return True


def refresh_live_inputs(
    live: sqlite3.Connection,
    routines: RoutinesConfig,
    *,
    now: _dt.datetime,
    cfg: LiveInputs | None = None,
    paper_db: Path | str | None = None,
) -> SyncReport:
    """The live tick's first step: sync, judge freshness, set or clear the opens halt.

    Never raises: a failed copy is a problem that stops opens, and the tick goes on.
    """
    from arc.store.db import DEFAULT_DB_PATH

    cfg = cfg or load_live_inputs()
    rep = SyncReport()
    failed: str | None = None
    try:
        paper = open_paper(paper_db or cfg.paper_db or DEFAULT_DB_PATH)
        try:
            rep = sync_live_inputs(paper, live, routines, now=now, cfg=cfg)
        finally:
            paper.close()
    except Exception as exc:  # noqa: BLE001 - fail closed for opens; exits must still run
        log.exception("live_inputs.sync_failed")
        failed = f"copy from paper failed ({type(exc).__name__}: {str(exc)[:120]})"
    if failed is not None:
        rep.problems = [failed]
        apply_opens_halt(live, rep.problems, now)
    elif _judged(cfg, now):
        rep.problems = freshness_problems(live, cfg, now)
        apply_opens_halt(live, rep.problems, now)
    return rep


# ---------------------------------------------------------------------------
# names paper does not cover
# ---------------------------------------------------------------------------


def uncovered_subjects(
    conn: sqlite3.Connection, kind: str, tickers: Iterable[str], now: _dt.datetime
) -> list[str]:
    """*tickers* with no current *kind* entry (what a ``fill`` job fetches on live)."""
    from arc.utils.timestamps import to_db

    at = to_db(now)
    have = {
        str(r[0]).upper()
        for r in conn.execute(
            """SELECT DISTINCT subject FROM context_entries WHERE kind = ? AND status = 'active'
               AND valid_from <= ? AND (expires_at IS NULL OR expires_at > ?)""",
            (kind, at, at),
        )
    }
    return [t for t in tickers if t.upper() not in have]


def uncovered_betas(conn: sqlite3.Connection, tickers: Iterable[str], day: _dt.date) -> list[str]:
    """*tickers* with no ``betas`` row dated *day*."""
    have = {r[0] for r in conn.execute("SELECT ticker FROM betas WHERE day = ?", (str(day),))}
    return [t for t in tickers if t.upper() not in have]


def missing_betas(
    conn: sqlite3.Connection | None, tickers: Iterable[str], today: _dt.date
) -> list[str]:
    """On a live store: the *tickers* whose caps would silently use beta 1.0 (missing,
    stale or too few days). Always empty on a paper store, which keeps that default (D62)."""
    from arc.betas.store import betas_used
    from arc.store.identity import is_live_store

    if conn is None or not is_live_store(conn):
        return []
    used = betas_used(conn, sorted({t.upper() for t in tickers}), today)
    return sorted(t for t, b in used.items() if b.source != "stored")
