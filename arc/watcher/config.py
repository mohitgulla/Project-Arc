"""``config/watcher.yaml`` (E31.2, D146)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from arc.rules.models import Duration, Rule, RuleBook
from arc.utils.yamlload import safe_load

__all__ = ["DEFAULT_WATCHER_PATH", "WatcherConfig", "load_watcher"]

DEFAULT_WATCHER_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "watcher.yaml"

Symbol = Annotated[str, StringConstraints(pattern=r"^[A-Z]{1,6}$")]


class WatcherConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbols: tuple[Symbol, ...] = Field(..., min_length=1, max_length=30)
    feed_url: str = Field(..., pattern=r"^wss?://")
    start_before_open: Duration
    silence_after: Duration
    reconnect_min: Duration
    reconnect_max: Duration
    legs_every: Duration
    inputs_every: Duration
    heartbeat_every: Duration
    poll: Duration = Field(dt.timedelta(seconds=1), description="Longest wait for one message")
    probes: dict[str, Rule] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _backoff_order(self) -> WatcherConfig:
        if self.reconnect_max < self.reconnect_min:
            msg = "reconnect_max is below reconnect_min"
            raise ValueError(msg)
        return self

    def probe_book(self, book: RuleBook) -> RuleBook:
        """The probes as a rule book, judged with *book*'s freshness limits."""
        clash = sorted(self.probes.keys() & book.rules.keys())
        if clash:
            msg = f"probe and rule share a name: {', '.join(clash)}"
            raise ValueError(msg)
        return RuleBook(freshness=book.freshness, rules=self.probes)


def load_watcher(path: Path | str = DEFAULT_WATCHER_PATH) -> WatcherConfig:
    return WatcherConfig.model_validate(safe_load(Path(path).read_text()))
