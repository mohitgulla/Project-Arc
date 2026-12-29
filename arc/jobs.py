"""What a job handler receives and returns: :class:`JobContext` and :class:`JobResult`.

Imports no job, persona or context code, so the Broker's jobs can use it on its own.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    import datetime as _dt
    import sqlite3
    from collections.abc import Mapping

    from pydantic import BaseModel

    from arc.config import ArcSettings
    from arc.context.store import ContextEntry, ContextSnapshot
    from arc.context.ttl import Ttl
    from arc.routines.config import JobKind, RoutinesConfig, StepSpec
    from arc.routines.manifest import ExternalInput
    from arc.routines.runs import RoutineEvent
    from arc.slack.blocks import CardView

__all__ = [
    "ContractViolationError",
    "Handler",
    "JobContext",
    "JobResult",
    "JobSkippedError",
    "RunEnv",
]

log = structlog.get_logger(__name__)


class JobSkippedError(Exception):
    """Raised by a handler to record its run as ``skipped`` (not a failure).

    ``notice`` (optional) is posted to the day thread like :attr:`JobResult.notice`:
    for a skip a human must act on (E4.1d: no earnings API key), deduped by the handler.
    """

    def __init__(self, *args: object, notice: str = "", continue_chain: bool = False) -> None:
        super().__init__(*args)
        self.notice = notice
        # E13.9: an optional chain step (quant.revise) skipping itself does not stop
        # the chain; the next step runs as if it had succeeded.
        self.continue_chain = continue_chain


class ContractViolationError(RuntimeError):
    """A job wrote a context kind outside its declared ``writes`` (D27, fail-closed).

    Not caught by handlers: the dispatcher records the run as ``failed`` and alerts.
    """


@dataclass
class JobResult:
    """What a handler reports back. ``metrics`` feed trigger conditions.

    ``summary`` is the one-line heartbeat (and the notification fallback text);
    ``card`` is the optional E5.5 digest card posted under ``notify: card``.
    ``notice`` (optional) is posted to the day thread immediately, even for a
    quiet job: use it for things a human must see now (e.g. a daily-loss halt).
    """

    summary: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    card: CardView | None = None
    notice: str = ""
    # E5.9 (D33): an OK result that ends the chain here (e.g. Research found no trade:
    # no Quant/Risk LLM calls). Recorded as ``metrics["stop_chain"]`` for the audit trail.
    stop_chain: bool = False
    # E10.5 (D44): further cards posted to the day thread after this run's own post,
    # one message each (e.g. one stop card per stopped experiment).
    extra_cards: list[CardView] = field(default_factory=list)


@dataclass(frozen=True)
class RunEnv:
    """How this dispatcher process was started (D34: what a spawned Broker inherits).

    ``db_path`` / ``config_path`` / ``lock_dir`` are the CLI's ``--db`` /
    ``--config`` / ``--lock-dir`` (None = the defaults); ``slack`` is False under
    ``--no-slack`` or a dry run.
    """

    db_path: str | None = None
    config_path: str | None = None
    lock_dir: str | None = None
    slack: bool = False


@dataclass
class JobContext:
    """Everything a handler may use. Created by the dispatcher per run."""

    job: str
    kind: JobKind
    spec: StepSpec
    run_id: str
    chain_run_id: str | None
    scheduled_for: _dt.datetime
    now: _dt.datetime
    conn: sqlite3.Connection
    snapshot: ContextSnapshot
    routines: RoutinesConfig
    event: RoutineEvent | None = None
    settings_factory: Callable[[], ArcSettings] | None = None
    outputs: list[str] = field(default_factory=list)
    external_inputs: list[ExternalInput] = field(default_factory=list)
    _settings: ArcSettings | None = None
    # Wall clock for steps that judge data age (E5.2b). ``now`` is the tick/chain
    # start time and stays the idempotency key; ``clock()`` is "now, really".
    clock_fn: Callable[[], _dt.datetime] | None = None
    # D34: the process environment a handler needs to hand work to a subprocess.
    run_env: RunEnv = field(default_factory=RunEnv)
    # Why this run started: schedule | manual | manual:<what> | event:<name> | chain:<root>.
    reason: str = "schedule"
    # E11.2 (D72): "this run is still working" (a ladder calls it on every poll);
    # the dispatcher wires it to ``routine_runs.heartbeat_at``.
    heartbeat: Callable[[], None] = field(default=lambda: None)

    @property
    def is_loop_run(self) -> bool:
        """D31: a scheduled slot of the trading-loop persona (never a manual run)."""
        return self.reason == "schedule" and self.routines.is_loop(self.job)

    @property
    def clock(self) -> Callable[[], _dt.datetime]:
        """Fresh time source; defaults to the frozen ``now`` (tests, replays, ``--now``)."""
        if self.clock_fn is not None:
            return self.clock_fn
        return lambda: self.now

    @property
    def settings(self) -> ArcSettings:
        if self._settings is None:
            if self.settings_factory is not None:
                self._settings = self.settings_factory()
            else:
                from arc.control.effective import effective_settings

                self._settings = effective_settings(self.conn)  # D26 overrides
        return self._settings

    @property
    def options(self) -> dict[str, Any]:
        return self.spec.options

    def record_input(
        self,
        name: str,
        source: str,
        payload: object,
        *,
        as_of: _dt.datetime | None = None,
        count: int | None = None,
        digest: str | None = None,
    ) -> ExternalInput:
        """Record market/broker/DB data this run used (D27 run manifest).

        Only the sha256 of *payload*'s canonical JSON is kept, never the data.
        *digest* (E12.2) records a digest the caller computed instead, e.g. the
        sha256 of a fetched page's raw bytes.
        """
        from arc.routines.manifest import ExternalInput
        from arc.routines.manifest import digest as _digest

        item = ExternalInput(
            name=name,
            source=source,
            as_of=as_of,
            digest=digest or _digest(payload),
            count=count,
        )
        self.external_inputs.append(item)
        return item

    def write(
        self,
        kind: str,
        subject: str,
        payload: BaseModel | Mapping[str, object],
        *,
        valid_from: _dt.datetime | None = None,
        ttl: Ttl | None = None,
    ) -> ContextEntry:
        """Append a context entry using this job's TTL/supersede policy.

        *ttl* (D47) shortens the policy TTL for this one entry (e.g. a story built
        from 6h-fresh news); it can never lengthen it: the earlier expiry wins.

        Raises :class:`ContractViolationError` (nothing is written) when *kind*
        is not in the job's declared ``writes`` (D27, fail-closed).
        """
        declared = list(self.spec.writes or [])
        if kind not in declared:
            log.error("context.write_rejected", job=self.job, kind=kind, declared=declared)
            msg = f"job {self.job!r} wrote kind {kind!r} not in its declared writes {declared}"
            raise ContractViolationError(msg)
        from arc.context.store import ContextStore

        policy = self.routines.context_policy(kind, self.job)
        eff = policy.ttl
        if ttl is not None:
            from arc.context.categories import earliest_ttl

            at = valid_from or self.now
            eff = earliest_ttl([t for t in (policy.ttl, ttl) if t is not None], at)
        entry = ContextStore(self.conn).write(
            kind=kind,
            subject=subject,
            payload=payload,
            produced_by=self.job,
            ttl=eff,
            supersede=policy.supersede,
            run_id=self.run_id,
            chain_run_id=self.chain_run_id,
            valid_from=valid_from,
            now=self.now,
        )
        self.outputs.append(entry.id)
        return entry


Handler = Callable[[JobContext], JobResult]
