"""``monitoring:`` section of ``config/routines.yaml`` (E8.2).

Every threshold is config; changing one is a YAML edit validated by
``arc routines validate``.
"""

from __future__ import annotations

import datetime as _dt
import enum
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from arc.utils.timestamps import parse_duration


def _dur(v: Any) -> Any:
    return parse_duration(v) if isinstance(v, str) else v


class AlertChannel(enum.StrEnum):
    """Where ops alerts go. ``project_arc`` is the ops/dev channel (same as cron failures)."""

    PROJECT_ARC = "project_arc"
    ARC_INVESTOR = "arc_investor"


class GatewayCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    hermes_bin: str = "hermes"
    timeout: _dt.timedelta = _dt.timedelta(seconds=30)
    alert_on_degraded: bool = False  # warnings (e.g. stale launchd plist) are recorded only

    @field_validator("timeout", mode="before")
    @classmethod
    def _timeout(cls, v: Any) -> Any:
        return _dur(v)


class RemoteAccessCheck(BaseModel):
    """E8.6: Hermes dashboard (:1994, basic auth) and tower (:4174) on the tailnet only.

    Probes: dashboard ``GET /api/status`` (auth required, ``basic``); tower v2
    ``GET /api/health`` (200 + ``status: ok``, D35); neither port open on a LAN IP.

    Off until the owner has installed Tailscale and the two LaunchAgents
    (``hermes/remote/install.sh``); then set ``enabled: true``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    dashboard_port: Annotated[int, Field(ge=1, le=65535)] = 1994
    tower_port: Annotated[int, Field(ge=1, le=65535)] = 4174
    timeout: _dt.timedelta = _dt.timedelta(seconds=5)

    @field_validator("timeout", mode="before")
    @classmethod
    def _timeout(cls, v: Any) -> Any:
        return _dur(v)


class WatcherCheck(BaseModel):
    """E31.2: the trigger watcher must heartbeat during market hours."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    stale_after: _dt.timedelta = _dt.timedelta(minutes=5)

    @field_validator("stale_after", mode="before")
    @classmethod
    def _stale_after(cls, v: Any) -> Any:
        return _dur(v)


class BackupSettings(BaseModel):
    """E32.5: the nightly database copies (:mod:`arc.store.backup`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    dir: Path = Path("~/arc-archive/nightly")
    # File names in the data directory. A listed file that does not exist fails the backup.
    databases: Annotated[list[str], Field(min_length=1)] = ["arc.db", "arc-live.db"]
    # E34.5: copied from the first night they exist (`arc engine init` makes them). Once a
    # kept backup holds one, a missing file fails the backup like any other.
    when_created: list[str] = ["engine-paper.db", "engine-live.db"]
    keep_daily: Annotated[int, Field(ge=1)] = 7
    keep_weekly: Annotated[int, Field(ge=0)] = 4
    # A backup that would leave less than this is refused; the health check warns below it.
    min_free_gb: Annotated[float, Field(ge=0)] = 30.0
    # The health check fails when the newest copy is older than this.
    stale_after: _dt.timedelta = _dt.timedelta(hours=30)

    @property
    def root(self) -> Path:
        return self.dir.expanduser()

    @field_validator("databases", "when_created")
    @classmethod
    def _plain_names(cls, v: list[str]) -> list[str]:
        for name in v:
            if Path(name).name != name or not name.endswith(".db"):
                msg = f"backup: {name!r} must be a plain *.db file name"
                raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _no_duplicates(self) -> BackupSettings:
        names = [*self.databases, *self.when_created]
        if len(set(names)) != len(names):
            msg = "backup: a database is listed twice"
            raise ValueError(msg)
        return self

    @field_validator("stale_after", mode="before")
    @classmethod
    def _stale_after(cls, v: Any) -> Any:
        return _dur(v)


class MacroDatesCheck(BaseModel):
    """E32.3: the CPI and Fed dates the event rule reads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    no_cpi_within: _dt.timedelta = _dt.timedelta(days=60)
    no_fomc_within: _dt.timedelta = _dt.timedelta(days=70)
    file_min_left: _dt.timedelta = _dt.timedelta(days=90)

    @field_validator("no_cpi_within", "no_fomc_within", "file_min_left", mode="before")
    @classmethod
    def _durations(cls, v: Any) -> Any:
        return _dur(v)


class LogSettings(BaseModel):
    """Structured JSON-lines log written by unattended commands (tick, health)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Relative paths resolve against the DB's directory (data/ by default), so a
    # scratch --db keeps its logs next to it.
    path: Path = Path("logs/arc.jsonl")
    max_bytes: Annotated[int, Field(ge=10_000)] = 5_000_000
    backups: Annotated[int, Field(ge=1, le=50)] = 5


class MonitoringSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # No tick heartbeat for this long -> `tick_stale` alert (3 missed 5-min ticks).
    tick_stale_after: _dt.timedelta = _dt.timedelta(minutes=15)
    # A slot is only judged after its catch-up deadline + this grace.
    miss_grace: _dt.timedelta = _dt.timedelta(minutes=10)
    # How far back the watchdog looks for missed slots.
    miss_lookback: _dt.timedelta = _dt.timedelta(days=1)
    # A routine_runs row still `running` after this long is reported as stuck.
    stuck_after: _dt.timedelta = _dt.timedelta(minutes=70)
    # Per-job override of ``stuck_after`` (E5.3a: ``monitor: 10m`` at a 5-min
    # cadence). Keys are job or chain-step names, checked by RoutinesConfig.
    stuck_after_jobs: dict[str, _dt.timedelta] = Field(default_factory=dict)
    # E8.2a: a job whose slots are at least this far apart gets one `missed_window`
    # alert per missed slot; faster jobs get the `coverage:<job>` condition instead.
    per_slot_min_interval: _dt.timedelta = _dt.timedelta(minutes=60)
    # E8.2a: rolling window for `coverage:<job>` (slots judged in it) and `tick_slow`.
    coverage_window: _dt.timedelta = _dt.timedelta(minutes=60)
    # E8.2a: `coverage:<job>` fails below this share of judged slots that ran.
    coverage_min: Annotated[float, Field(gt=0, le=1)] = 0.8
    # E8.2a: `tick_slow` fails when this many ticks in the window took > tick_slow_after.
    tick_slow_count: Annotated[int, Field(ge=1, le=100)] = 2
    tick_slow_after: _dt.timedelta = _dt.timedelta(minutes=8)
    # E4.1d: `coverage:earnings` when no earnings doc was ingested for this long while
    # the universe has a non-ETF ticker (the gate's earnings blackout needs the dates).
    earnings_stale_after: _dt.timedelta = _dt.timedelta(days=7)
    alert_channel: AlertChannel = AlertChannel.PROJECT_ARC
    gateway: GatewayCheck = Field(default_factory=GatewayCheck)
    remote_access: RemoteAccessCheck = Field(default_factory=RemoteAccessCheck)
    watcher: WatcherCheck = Field(default_factory=WatcherCheck)
    backup: BackupSettings = Field(default_factory=BackupSettings)
    macro_dates: MacroDatesCheck = Field(default_factory=MacroDatesCheck)
    log: LogSettings = Field(default_factory=LogSettings)

    @field_validator(
        "tick_stale_after",
        "miss_grace",
        "miss_lookback",
        "stuck_after",
        "per_slot_min_interval",
        "coverage_window",
        "tick_slow_after",
        "earnings_stale_after",
        mode="before",
    )
    @classmethod
    def _durations(cls, v: Any) -> Any:
        return _dur(v)

    @field_validator("stuck_after_jobs", mode="before")
    @classmethod
    def _job_durations(cls, v: Any) -> Any:
        if v is None:
            return {}
        if isinstance(v, dict):
            return {k: _dur(d) for k, d in v.items()}
        return v

    @field_validator("stuck_after_jobs")
    @classmethod
    def _positive(cls, v: dict[str, _dt.timedelta]) -> dict[str, _dt.timedelta]:
        for job, d in v.items():
            if d <= _dt.timedelta(0):
                msg = f"stuck_after_jobs.{job} must be positive"
                raise ValueError(msg)
        return v

    def stuck_after_for(self, job: str) -> _dt.timedelta:
        """``stuck_after`` for *job*: its per-job override, else the global value."""
        return self.stuck_after_jobs.get(job, self.stuck_after)
