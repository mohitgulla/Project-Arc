"""E29.5a Tower fixture: a small live store (``?env=live``) for the Playwright run.

``python scripts/tower_fixture_live.py <out.db>``: a $5,000 Robinhood account (fake last 4)
with a morning of monitor marks on Arc's own start-of-day reading. Test-only data; refuses
to touch an existing file, so it can never write a real store.
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

from arc.monitoring.store import HeartbeatRepo
from arc.store.db import connect
from arc.store.identity import write_store_env
from arc.store.migrate import migrate
from arc.utils.calendar import now_et

ACCOUNT = "••••5678"
EQUITY = (5000.0, 5004.5, 5012.0, 5009.25, 5018.75)


def build(out: Path, now: dt.datetime) -> None:
    if out.exists():
        msg = f"{out} already exists"
        raise FileExistsError(msg)
    conn = connect(out)
    migrate(conn)
    write_store_env(conn, "live", now)
    beats = HeartbeatRepo(conn)
    for i, equity in enumerate(EQUITY):
        at = now - dt.timedelta(minutes=10 * (len(EQUITY) - 1 - i))
        beats.record(
            "monitor",
            "ok",
            at=at,
            detail={
                "valued": True, "positions": 0, "equity": equity, "day_pnl": equity - EQUITY[0],
                "prev_close": EQUITY[0], "prev_close_source": "venue_sod",
                "account": ACCOUNT, "kill_switches": [], "legs": [],
            },
        )  # fmt: skip
    beats.record("tick", "ok", at=now)
    conn.commit()
    conn.close()


if __name__ == "__main__":
    build(Path(sys.argv[1]), now_et())
