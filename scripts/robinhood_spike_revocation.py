"""E29.2 Q2: is the previous access token revoked once a refresh grant rotates it?

Read-only (one get_accounts with the old token). Never reuses the old *refresh*
token: replaying a single-use refresh token can revoke the whole token family and
force a browser re-login. Prints only booleans / HTTP outcomes, never a token.

    .venv/bin/python scripts/robinhood_spike_revocation.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from robinhood_spike_common import client  # noqa: E402

from arc.broker.robinhood.mcp_client import McpClient  # noqa: E402


class _Fixed:
    """A token provider that always answers one fixed token (no refresh on 401)."""

    def __init__(self, token: str) -> None:
        self.token = token

    def access_token(self, *, rejected: str | None = None) -> str:
        if rejected is not None:
            msg = "old access token rejected (401)"
            raise PermissionError(msg)
        return self.token


def main() -> int:
    c, pin = client()
    store = c.tokens.store
    before = store.load()
    if before is None:
        raise SystemExit("not signed in")
    old = before.access_token.get_secret_value()
    c.tokens.access_token(rejected=old)  # forced refresh grant -> rotation
    after = store.load()
    assert after is not None
    print("rotated_access:", after.access_token.get_secret_value() != old)
    probe = McpClient(_Fixed(old), pin, retries=0)  # type: ignore[arg-type]
    try:
        probe.call("get_accounts")
        print("old access token after rotation: STILL ACCEPTED")
    except Exception as exc:  # noqa: BLE001 - the outcome is the evidence
        print(f"old access token after rotation: REJECTED ({type(exc).__name__}: {str(exc)[:160]})")
    c.call("get_accounts")
    print("new access token: accepted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
