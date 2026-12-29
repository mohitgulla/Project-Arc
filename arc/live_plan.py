"""What the live store runs and what it copies from paper (E29.6b, D142).

``config/live_inputs.yaml`` classifies every routine job and context kind; the store's
tables are classified here. Pure config: :mod:`arc.live_inputs` does the copying.
"""

from __future__ import annotations

import datetime as _dt  # noqa: TC003 - pydantic reads it at runtime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from arc.config import ArcSettings

__all__ = [
    "COPIED_TABLES",
    "DEFAULT_LIVE_INPUTS_PATH",
    "LIVE_LOG_PATH",
    "OWN_TABLES",
    "UNUSED_TABLES",
    "LiveInputs",
    "live_rate_limits",
    "load_live_inputs",
]

DEFAULT_LIVE_INPUTS_PATH = Path(__file__).resolve().parent.parent / "config" / "live_inputs.yaml"

#: The live process's own rotated JSON log (two processes must not rotate one file).
LIVE_LOG_PATH = "logs/arc-live.jsonl"
COPIED_TABLES: frozenset[str] = frozenset(
    {
        "betas",
        "context_entries",  # by kind and producer (config/live_inputs.yaml)
        "correlations",
        "iv_daily",
        "iv_skips",
        "raw_docs",  # arrive Scalp-unread
    }
)
"""Tables with rows copied from paper."""

OWN_TABLES: frozenset[str] = frozenset(
    {
        "approval_requests",
        "approvals",
        "arm_identity",
        "arm_pairs",
        "assignment_shares",
        "candidates",
        "config_changes",
        "config_pending",
        "context_snapshots",
        "decision_review_citations",
        "decision_reviews",
        "decisions",
        "executions",
        "experiment_events",
        "experiment_reports",
        "experiments",
        "fills",
        "gate_decisions",
        "halt_positions",
        "halts",
        "heartbeats",
        "ingest_cursors",
        "market_contexts",
        "open_structures",
        "ops_alerts",
        "order_events",
        "orders",
        "outcomes",
        "persona_calls",
        "pnl_snapshots",
        "positions_snapshots",
        "proposals",
        "robinhood_instruments",
        "robinhood_order_intents",
        "routine_events",
        "routine_runs",
        "routine_state",
        "run_manifests",
        "scalp_batches",
        "schema_version",
        "store_identity",
        "swaps",
        "tax_lots",
        "virtual_ledger",
    }
)
"""The live store's own rows: its book, audit trail, runs, config and halts. Never copied."""

UNUSED_TABLES: frozenset[str] = frozenset(
    {"channel_briefs", "market_tape", "options_volume_daily", "rule_events"}
)
"""Paper data no live job reads from the table (the ``channel_brief`` and tape context
kinds are copied instead; ``market_tape`` feeds experiment replays only; ``rule_events`` is
the paper-only trigger watcher's log)."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LiveJobs(_Model):
    copy_: tuple[str, ...] = Field(alias="copy")
    fill: dict[str, dict[str, Any]]
    run: dict[str, dict[str, Any]]
    never: tuple[str, ...]

    @property
    def planned(self) -> frozenset[str]:
        """Jobs the live store runs."""
        return frozenset(self.run) | frozenset(self.fill)

    @property
    def producers(self) -> frozenset[str]:
        """Paper jobs whose context rows may be copied."""
        return frozenset(self.copy_) | frozenset(self.fill)


class LiveKinds(_Model):
    copy_: tuple[str, ...] = Field(alias="copy")
    own: tuple[str, ...]


class Freshness(_Model):
    judge_from: _dt.time
    raw_docs_max_age_minutes: int = Field(ge=1)
    today: tuple[str, ...]
    last_session: tuple[str, ...]
    kinds: tuple[str, ...]


class RateLimits(_Model):
    alpaca_data_calls_per_minute: int = Field(ge=1)
    finnhub_calls_per_minute: int = Field(ge=1)


class LiveInputs(_Model):
    """``config/live_inputs.yaml``."""

    paper_db: Path | None = None
    jobs: LiveJobs
    kinds: LiveKinds
    freshness: Freshness
    rate_limits: RateLimits

    @model_validator(mode="after")
    def _one_class_each(self) -> LiveInputs:
        j, k = self.jobs, self.kinds
        for what, names in (
            ("job", [*j.copy_, *j.fill, *j.run, *j.never]),
            ("kind", [*k.copy_, *k.own]),
        ):
            twice = sorted({n for n in names if names.count(n) > 1})
            if twice:
                msg = f"live_inputs: {what} listed more than once: {', '.join(twice)}"
                raise ValueError(msg)
        f = self.freshness
        bad = [*(set(f.today) | set(f.last_session)) - COPIED_TABLES, *set(f.kinds) - set(k.copy_)]
        if bad:
            msg = f"live_inputs.freshness: not copied from paper: {', '.join(sorted(bad))}"
            raise ValueError(msg)
        return self

    def routine_overrides(self, path: Path | str | None = None) -> dict[tuple[str, ...], Any]:
        """``routines.yaml`` patches for the live plan (path -> value)."""
        out: dict[tuple[str, ...], Any] = {("monitoring", "log", "path"): LIVE_LOG_PATH}
        from arc.routines.config import load_routines

        base = load_routines(path)
        for job, patch in (*self.jobs.fill.items(), *self.jobs.run.items()):
            section = "sources" if job in base.sources else "personas"
            for key, value in patch.items():
                out[(section, job, key)] = value
        return out


def load_live_inputs(path: Path | str | None = None) -> LiveInputs:
    from arc.utils.yamlload import safe_load

    p = Path(path) if path is not None else DEFAULT_LIVE_INPUTS_PATH
    return LiveInputs.model_validate(safe_load(p.read_text()))


def live_rate_limits(settings: ArcSettings, cfg: LiveInputs | None = None) -> ArcSettings:
    """*settings* with live's share of the vendor budgets it shares with paper."""
    limits = (cfg or load_live_inputs()).rate_limits.model_dump()
    return settings.model_copy(
        update={k: min(int(getattr(settings, k)), v) for k, v in limits.items()}
    )
