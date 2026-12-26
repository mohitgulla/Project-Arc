"""``arc live-inputs sync``: copy paper's market data into a live store by hand (E29.6b)."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import argparse


def add_live_inputs_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("live-inputs", help="Live store: market data copied from paper (D142)")
    lsub = p.add_subparsers(dest="live_inputs_command", required=True)
    s = lsub.add_parser("sync", help="Copy now, judge freshness, set or clear the opens halt")
    s.add_argument("--db", default=None, help="Live store (default data/arc-live.db)")
    s.add_argument("--paper-db", default=None, help="Paper store, read-only (default data/arc.db)")
    s.add_argument("--now", default=None, help="ISO time, ET when naive (default: now)")


def run_live_inputs(args: argparse.Namespace) -> int:
    from arc.control.effective import effective_routines
    from arc.live_inputs import refresh_live_inputs
    from arc.routines.cli import _parse_now
    from arc.store.identity import is_live_store, open_store

    conn = open_store(args.db)
    if not is_live_store(conn):
        sys.stdout.write("refused: not a live store (run with ARC_ENV=live)\n")
        return 2
    rep = refresh_live_inputs(
        conn, effective_routines(conn), now=_parse_now(args.now), paper_db=args.paper_db
    )
    sys.stdout.write(json.dumps(rep.as_json(), indent=2) + "\n")
    return 1 if rep.problems else 0
