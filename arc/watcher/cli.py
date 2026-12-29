"""``arc watch run|log`` (E31.2, D146). ``run`` is started by launchd (``hermes/watcher/``)."""

from __future__ import annotations

import datetime as dt
import json
import signal
import sys
import uuid
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    import argparse

log = structlog.get_logger(__name__)

LOCK = "trigger-watcher"


def add_watch_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    from arc.routines.cli import DEFAULT_LOCK_DIR

    p = sub.add_parser("watch", help="Trigger watcher: log would-be rule triggers (E31.2)")
    wsub = p.add_subparsers(dest="watch_command", required=True)

    r = wsub.add_parser("run", help="Watch until the close; exits at once outside the session")
    r.add_argument("--config", default=None, help="routines YAML (log file, alert channel)")
    r.add_argument("--watcher", default=None, help="watcher YAML (default: config/watcher.yaml)")
    r.add_argument("--rules", default=None, help="rules YAML (default: config/rules.yaml)")
    r.add_argument("--db", default=None, help="SQLite path (default: data/arc.db)")
    r.add_argument("--lock-dir", default=str(DEFAULT_LOCK_DIR))
    r.add_argument("--no-slack", action="store_true", help="Alerts to the log only")

    lg = wsub.add_parser("log", help="One session's rule events and feed statistics")
    lg.add_argument("--db", default=None, help="SQLite path (default: data/arc.db)")
    lg.add_argument("--day", default=None, help="YYYY-MM-DD (default: today ET)")
    lg.add_argument("--json", action="store_true")


def run_watch(args: argparse.Namespace) -> int:
    return _run(args) if args.watch_command == "run" else _log(args)


def _run(args: argparse.Namespace) -> int:
    from arc.config import ArcEnv, get_settings
    from arc.control.effective import routines_for_env
    from arc.data.alpaca import AlpacaMarketData, alpaca_keys
    from arc.monitoring.alerts import LogOpsNotifier, OpsNotifier, SlackOpsNotifier
    from arc.monitoring.cli import db_dir
    from arc.monitoring.logs import configure
    from arc.routines.locks import LockBusyError, LockManager
    from arc.rules.models import DEFAULT_RULES_PATH, load_rules
    from arc.store.identity import open_store
    from arc.utils.calendar import now_et
    from arc.watcher.config import DEFAULT_WATCHER_PATH, load_watcher
    from arc.watcher.feed import BarFeed
    from arc.watcher.inputs import LiveInputs
    from arc.watcher.service import Watcher, session_window

    settings = get_settings()
    if settings.env is not ArcEnv.PAPER:
        sys.stderr.write("arc watch run: paper only (ARC_ENV=paper)\n")
        return 2
    cfg = load_watcher(args.watcher or DEFAULT_WATCHER_PATH)
    book = load_rules(args.rules or DEFAULT_RULES_PATH)
    cfg.probe_book(book)  # a bad config fails on any day, not only in a session
    if session_window(now_et(), cfg.start_before_open) is None:
        return 0
    monitoring = routines_for_env(args.config, settings).monitoring
    # Its own file: two processes rotating arc.jsonl would lose lines.
    logs = monitoring.log.model_copy(
        update={"path": monitoring.log.path.with_name("watcher.jsonl")}
    )
    configure(logs, base_dir=db_dir(args.db))
    try:
        with LockManager(args.lock_dir).hold(LOCK):
            conn = open_store(args.db)
            key, secret = alpaca_keys()
            notifier: OpsNotifier = (
                LogOpsNotifier() if args.no_slack else SlackOpsNotifier(monitoring.alert_channel)
            )
            watcher = Watcher(
                conn,
                cfg,
                book,
                feed=BarFeed(
                    cfg.feed_url,
                    key=key,
                    secret=secret,
                    symbols=cfg.symbols,
                    clock=now_et,
                    backoff_min=cfg.reconnect_min,
                    backoff_max=cfg.reconnect_max,
                ),
                inputs=LiveInputs(conn, AlpacaMarketData(), cfg.symbols),
                notifier=notifier,
                clock=now_et,
                run_id=f"watch-{uuid.uuid4().hex[:12]}",
            )
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda n, _f: watcher.stop(signal.Signals(n).name))
            log.info("watcher.started", run_id=watcher.run_id, close=str(watcher.close_at))
            watcher.run()
            log.info("watcher.stopped", run_id=watcher.run_id, reason=watcher.stopping)
    except LockBusyError:
        log.info("watcher.already_running")
    return 0


def _log(args: argparse.Namespace) -> int:
    from arc.monitoring.store import HeartbeatRepo
    from arc.store.db import connect_ro
    from arc.utils.calendar import ET, now_et
    from arc.watcher.service import COMPONENT
    from arc.watcher.store import RuleEventRepo

    day = dt.date.fromisoformat(args.day) if args.day else now_et().date()
    conn = connect_ro(args.db)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'rule_events'").fetchone():
        sys.stderr.write("arc watch log: no rule_events table; the watcher has not run here\n")
        return 1
    events = RuleEventRepo(conn).of_session(day)
    start = dt.datetime.combine(day, dt.time.min, tzinfo=ET)
    beats = HeartbeatRepo(conn).between(COMPONENT, start, start + dt.timedelta(days=1))
    runs = list({b.correlation.get("watcher_run"): b for b in beats}.values())  # last per run
    if args.json:
        out = {
            "session": day.isoformat(),
            "heartbeats": len(beats),
            "runs": [b.model_dump(mode="json") for b in runs],
            "events": [e.model_dump(mode="json") for e in events],
        }
        sys.stdout.write(json.dumps(out, indent=2) + "\n")
        return 0
    lines = [f"watcher {day}: {len(runs)} run(s), {len(beats)} heartbeats, {len(events)} events"]
    for b in runs:
        d = b.detail
        lines.append(
            f"  {b.correlation.get('watcher_run')} last {b.at.astimezone(ET):%H:%M:%S} {b.status}"
            f" · connects {d['connects']} · evaluations {d['evaluations']}"
            f" · triggers {d['triggers']} · stopped: {d.get('stopped', 'no')}"
            f" · last error: {d['last_error'] or 'none'}"
        )
        for sym, s in d["symbols"].items():
            lines.append(
                f"    {sym}: {s['bars']} bars, {s['duplicate']} duplicate, {s['late']} late,"
                f" {s['ahead']} ahead; delay s {s['delay_s']}"
            )
        lines.append(f"    {d['structures']} structures; leg quote age s {d['leg_quote_age_s']}")
    for e in events:
        mark = "TRIGGER" if e.triggered else e.outcome.value
        why = f" held_by={e.held_by}" if e.held_by else ""
        why += "".join(f" {n}={s}" for n, s in e.unusable)
        data = f"{e.data_at.astimezone(ET):%H:%M:%S}" if e.data_at else "-"
        lines.append(
            f"  {e.detected_at.astimezone(ET):%H:%M:%S.%f} data {data} {e.wake:<7} {mark:<8}"
            f" {e.rule} {e.subject}{why}"
        )
    sys.stdout.write("\n".join(lines) + "\n")
    return 0
