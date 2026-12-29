"""What a job step needs when it reads the account: typed inputs, recorded on its run.

The protocols name the few attributes used, so the book does not depend on the job runner
or on whoever built the environment.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    import datetime as _dt
    import sqlite3

    from arc.broker.base import AccountInfo, BrokerAdapter, BrokerPosition

__all__ = [
    "AccountEnv",
    "GateSecretMissingError",
    "RunContext",
    "account_inputs",
    "input_source",
]


class RunContext(Protocol):
    """The part of :class:`arc.jobs.JobContext` the book uses."""

    @property
    def conn(self) -> sqlite3.Connection: ...
    @property
    def now(self) -> _dt.datetime: ...
    @property
    def record_input(self) -> Any: ...


class AccountEnv(Protocol):
    """Where a step's account comes from (live, or a fixture)."""

    @property
    def offline(self) -> bool: ...
    @property
    def broker(self) -> BrokerAdapter | None: ...
    def account(self) -> AccountInfo: ...
    def positions(self) -> list[BrokerPosition]: ...


class GateSecretMissingError(RuntimeError):
    """A token-minting (live) propose run has no usable ``ARC_GATE_SECRET``."""


def input_source(env: AccountEnv) -> str:
    """Where a step's market/broker data came from (D27 run manifest)."""
    return "fixture" if env.offline else "alpaca"


def account_inputs(ctx: RunContext, env: AccountEnv) -> tuple[AccountInfo, list[BrokerPosition]]:
    """Fetch the account and positions, recording both on the run manifest."""
    info = env.account()
    positions = env.positions()
    ctx.record_input("account", input_source(env), info, as_of=ctx.now)
    ctx.record_input("positions", input_source(env), positions, as_of=ctx.now, count=len(positions))
    return info, positions
