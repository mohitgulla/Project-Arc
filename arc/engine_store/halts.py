"""Stop, resume and status over both databases of one environment (E34.4, D221).

Until the old audit store is retired, a halt lives in two files: ``data/arc.db`` and
``data/engine-paper.db`` (or the two live ones). The owner has one command for both:

* **stop** writes the halt to both. The engine's row carries the old row's id in
  ``origin_id``, so ``arc engine init`` does not copy it again and the start check passes.
* **resume** clears both, through :meth:`HaltSwitch.resume` and its owner check.
* **status** lists both and names every difference.

A failure in one file never stops the work on the other; it is returned in
:attr:`StoreResult.error`, so the reply can say which file was not changed. The engine's
file is never created here: no file means there is no engine yet.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from arc.engine_store.files import engine_db_path, open_engine_halts, open_engine_ro
from arc.gate.halt import HaltScope, HaltSwitch
from arc.store.identity import default_db_path, open_store, store_path
from arc.store.repos import HaltRepo

if TYPE_CHECKING:
    import datetime as dt
    import sqlite3
    from collections.abc import Callable

    from arc.config import ArcSettings
    from arc.gate.halt import HaltRecord, HaltState

log = structlog.get_logger(__name__)

__all__ = ["AUDIT", "ENGINE", "BothResult", "BothStores", "StoreResult", "describe_halt"]

AUDIT, ENGINE = "old database", "engine database"
_BUSY_MS = 5_000  # a locked file must not hold up the reply about the other one


@dataclass(frozen=True, slots=True)
class StoreResult:
    """One database after a command.

    ``state`` is what it holds now, or None when ``skipped`` (not there, or not covered)
    or ``error`` is set. ``changed``: the halts this command raised or cleared here.
    """

    label: str
    file: str
    state: HaltState | None = None
    changed: tuple[HaltRecord, ...] = ()
    frozen: dict[str, str] = field(default_factory=dict)
    origins: dict[str, str | None] = field(default_factory=dict)
    skipped: str = ""
    error: str = ""

    @property
    def name(self) -> str:
        return f"{self.label} ({self.file})"

    @property
    def effect(self) -> str:
        """What this database stops now, in words."""
        if self.state is None:
            return self.skipped or f"UNKNOWN: {self.error}"
        if self.state.halted:
            return "new trades and exits are stopped"
        if not self.state.opens_only:
            return "trading allowed"
        held = f", except {len(self.frozen)} frozen position(s)" if self.frozen else ""
        return f"new trades are stopped, exits still run{held}"


@dataclass(frozen=True, slots=True)
class BothResult:
    audit: StoreResult
    engine: StoreResult

    @property
    def stores(self) -> tuple[StoreResult, StoreResult]:
        return self.audit, self.engine

    @property
    def failed(self) -> list[StoreResult]:
        return [s for s in self.stores if s.error]

    @property
    def exits_stopped(self) -> list[StoreResult]:
        return [s for s in self.stores if s.state is not None and s.state.halted]

    @property
    def blocked(self) -> bool:
        """New trades are stopped, or may be, in at least one database."""
        return any(s.error or (s.state is not None and s.state.opens_blocked) for s in self.stores)

    def differences(self) -> list[str]:
        """Active halts that the two databases do not agree on; empty without an engine."""
        old, new = self.audit.state, self.engine.state
        if old is None or new is None:
            return []
        old_ids = {h.id for h in old.active}
        active = {self.engine.origins.get(h.id) for h in new.active}
        known = set(self.engine.origins.values())
        out = []
        for h in old.active:
            if h.id not in known:
                out.append(f"only in the {AUDIT}: {h.reason} (run `arc engine init` to copy it)")
            elif h.id not in active:
                out.append(f"active in the {AUDIT}, already cleared in the {ENGINE}: {h.reason}")
        for h in new.active:
            origin = self.engine.origins.get(h.id)
            if origin is None:
                out.append(f"only in the {ENGINE}: {h.reason}")
            elif origin not in old_ids:
                out.append(f"active in the {ENGINE}, not active in the {AUDIT}: {h.reason}")
        return out


def describe_halt(h: HaltRecord) -> str:
    """One active halt with its scope, date, who raised it and why."""
    scope = "ALL (exits stopped too)" if h.scope is HaltScope.ALL else "OPENS (exits still run)"
    return f"{scope} since {h.at:%Y-%m-%d %H:%M} ET by {h.actor}: {h.reason}"


class BothStores:
    """The halts of one environment, wherever they are stored.

    *db* and *engine_db* name the files (scratch copies, tests). With an audit store that
    is not the environment's default one (``ARC_DB_PATH``) and no *engine_db*, the engine
    is left alone: a command on a copy must never reach the real engine file.
    """

    def __init__(
        self,
        settings: ArcSettings,
        *,
        db: Path | str | None = None,
        engine_db: Path | None = None,
        clock: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self.settings, self.clock = settings, clock
        self.db = store_path(settings, db)
        default = default_db_path(settings.env)
        is_default = Path(self.db).expanduser().resolve() == Path(default).resolve()
        self.engine_db = engine_db or (engine_db_path(settings.env) if is_default else None)

    def stop(self, *, actor: str, reason: str, scope: HaltScope, now: dt.datetime) -> BothResult:
        """Raise the halt in both databases; a failure in one does not stop the other."""

        def halt(switch: HaltSwitch, origin: str | None = None) -> list[HaltRecord]:
            return [switch.halt(actor=actor, reason=reason, now=now, scope=scope, origin_id=origin)]

        audit = self._audit(halt)
        origin = audit.changed[0].id if audit.changed else None
        return BothResult(audit, self._engine(lambda s: halt(s, origin)))

    def resume(self, *, actor: str, now: dt.datetime) -> BothResult:
        """Clear both. Raises ``ResumeNotAuthorizedError`` before either file is opened."""
        HaltSwitch.require_owner(actor, self.settings)

        def clear(switch: HaltSwitch) -> list[HaltRecord]:
            return switch.resume(actor=actor, config=self.settings, now=now)

        return BothResult(self._audit(clear), self._engine(clear))

    def status(self) -> BothResult:
        return BothResult(self._audit(None), self._engine(None))

    # -- one file ----------------------------------------------------------------

    def _audit(self, act: Callable[[HaltSwitch], list[HaltRecord]] | None) -> StoreResult:
        return self._run(
            AUDIT, Path(self.db).name, lambda: open_store(self.db, settings=self.settings), act
        )

    def _engine(self, act: Callable[[HaltSwitch], list[HaltRecord]] | None) -> StoreResult:
        path, env = self.engine_db, self.settings.env
        if path is None:
            why = f"not covered: {self.db} is not the default database; name one with --engine-db"
            return StoreResult(ENGINE, "none", skipped=why)
        if not path.exists():
            return StoreResult(ENGINE, path.name, skipped="does not exist yet, nothing to do")
        opener = open_engine_ro if act is None else open_engine_halts
        return self._run(ENGINE, path.name, lambda: opener(env, db=path), act)

    def _run(
        self,
        label: str,
        file: str,
        open_: Callable[[], sqlite3.Connection],
        act: Callable[[HaltSwitch], list[HaltRecord]] | None,
    ) -> StoreResult:
        try:
            with contextlib.closing(open_()) as conn:
                conn.execute(f"PRAGMA busy_timeout = {_BUSY_MS}")
                repo = HaltRepo(conn)
                switch = HaltSwitch(repo, now=self.clock)
                changed = tuple(act(switch)) if act is not None else ()
                state = switch.state()
                if state.error:
                    return StoreResult(label, file, changed=changed, error=state.error)
                origins = repo.origins() if label == ENGINE else {}
                return StoreResult(label, file, state, changed, repo.frozen(), origins)
        except Exception as exc:  # noqa: BLE001 - the other database must still be handled
            log.error("halt.store_failed", store=label, file=file, error=str(exc))
            return StoreResult(label, file, error=f"{type(exc).__name__}: {exc}")
