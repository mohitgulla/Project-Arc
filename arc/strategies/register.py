"""Put the approved versions into the engine's store before it evaluates anything (E34.6)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from arc.engine_store.models import Stage, Strategy
from arc.engine_store.repos import StrategyRepo, write_txn
from arc.strategies.stages import Registry, StageLine, StrategyRefusedError

if TYPE_CHECKING:
    import datetime as dt
    import sqlite3

    from arc.strategies.files import StrategyFile

log = structlog.get_logger(__name__)

__all__ = ["register_strategies"]


def register_strategies(
    conn: sqlite3.Connection, registry: Registry, *, now: dt.datetime, live_block: str | None
) -> Registry:
    """Store each version and its stage; returns the registry less what the store refuses.

    A version the store knows under another hash is refused, whatever the stages file says.
    *live_block* is why live orders are off (``arc.broker.robinhood.live_orders_block``: the
    date lock and the owner's switch), or ``None``. While it is set, no version runs live.
    """
    ready, refused = dict(registry.ready), dict(registry.refused)
    for label, (strategy, line) in registry.ready.items():
        try:
            if line.stage is Stage.LIVE and live_block is not None:
                msg = f"stage live is locked: {live_block}"
                raise StrategyRefusedError(msg)
            _store(StrategyRepo(conn), strategy, line, now)
        except ValueError as exc:  # StrategyChangedError is one
            del ready[label]
            refused[label] = str(exc)
    for label, why in refused.items():
        log.error("strategies.refused", strategy=label, reason=why)
    return Registry(ready=ready, refused=refused)


def _store(repo: StrategyRepo, s: StrategyFile, line: StageLine, now: dt.datetime) -> None:
    ok = line.approval
    row = Strategy(
        **s.stamp,
        spec=s.document(),
        stage=line.stage,
        approved_by=ok.by if ok else None,
        approved_at=ok.at if ok else None,
        registered_at=now,
    )
    with write_txn(repo.conn):
        repo.register(row)
        stored = repo.get(s.id, s.version)
        if stored is not None and stored.stage is not line.stage:
            by = ok.by if ok else "config/strategy_stages.yaml"
            repo.set_stage(s.id, s.version, line.stage, approved_by=by, now=now)
