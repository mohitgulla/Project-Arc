"""The Robinhood MCP account pin (E29.1, D142).

The MCP connection can read every one of the owner's Robinhood accounts, but Arc
trades (and stores data for) exactly one: the dedicated agentic "MCP account". Its
number lives only in ``~/.arc/live.env`` as ``ARC_ROBINHOOD_ACCOUNT=<number>``,
written there by the owner (E29.0). It never goes into the repo, Slack, logs or a
store; everything that shows it uses :func:`mask` (last 4).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, SecretStr

__all__ = [
    "ACCOUNT_ENV_KEY",
    "DEFAULT_LIVE_ENV",
    "AccountPin",
    "AccountPinError",
    "PinnedAccount",
    "load_account_pin",
    "mask",
    "pinned_account",
]

ACCOUNT_ENV_KEY = "ARC_ROBINHOOD_ACCOUNT"
DEFAULT_LIVE_ENV = Path.home() / ".arc" / "live.env"

_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9]{4,32}$")


class AccountPinError(ValueError):
    """The pin is missing or malformed, or a call/answer disagrees with it."""


def mask(number: str) -> str:
    """``••••1234``: the only form an account number is ever shown in."""
    tail = number[-4:] if len(number) >= 4 else "?"
    return f"••••{tail}"


class AccountPin(BaseModel):
    """The one account number Arc may use on Robinhood; repr never shows it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    number: SecretStr

    @property
    def last4(self) -> str:
        return self.number.get_secret_value()[-4:]

    @property
    def masked(self) -> str:
        return mask(self.number.get_secret_value())

    def matches(self, number: object) -> bool:
        return isinstance(number, str) and number == self.number.get_secret_value()

    @classmethod
    def of(cls, number: str) -> AccountPin:
        if not _ACCOUNT_RE.match(number):
            msg = f"{ACCOUNT_ENV_KEY} must be 4-32 letters/digits (got {mask(number)})"
            raise AccountPinError(msg)
        return cls(number=SecretStr(number))


def _parse_env_line(line: str) -> tuple[str, str] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[len("export ") :].lstrip()
    key, sep, value = line.partition("=")
    if not sep:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return key.strip(), value


def load_account_pin(path: Path | None = None) -> AccountPin | None:
    """The pin from *path* (default ``~/.arc/live.env``); None when unset.

    Only :data:`ACCOUNT_ENV_KEY` is read; every other line is ignored unread.
    """
    path = path or DEFAULT_LIVE_ENV
    if not path.is_file():
        return None
    for raw in path.read_text().splitlines():
        parsed = _parse_env_line(raw)
        if parsed is not None and parsed[0] == ACCOUNT_ENV_KEY and parsed[1]:
            return AccountPin.of(parsed[1])
    return None


class PinnedAccount(BaseModel):
    """What Arc keeps from ``get_accounts``: the pinned row only, number masked."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    masked: str
    agentic_allowed: bool
    type: str | None = None
    option_level: str | None = None
    brokerage_account_type: str | None = None


def _accounts(payload: Any) -> list[dict[str, Any]]:
    data = payload.get("data", payload) if isinstance(payload, dict) else {}
    rows = data.get("accounts") if isinstance(data, dict) else None
    return [r for r in rows or [] if isinstance(r, dict)]


def pinned_account(payload: Any, pin: AccountPin) -> PinnedAccount:
    """The pinned account's row from a ``get_accounts`` answer; every other row dropped.

    Raises :class:`AccountPinError` when the pin is not among the accounts or is not
    ``agentic_allowed`` (Robinhood rejects review/place on such accounts).
    """
    for row in _accounts(payload):
        if pin.matches(row.get("account_number")):
            acct = PinnedAccount(
                masked=pin.masked,
                agentic_allowed=row.get("agentic_allowed") is True,
                type=row.get("type"),
                option_level=row.get("option_level"),
                brokerage_account_type=row.get("brokerage_account_type"),
            )
            if not acct.agentic_allowed:
                msg = f"pinned account {pin.masked} is not agentic_allowed"
                raise AccountPinError(msg)
            return acct
    msg = f"pinned account {pin.masked} not in get_accounts"
    raise AccountPinError(msg)
