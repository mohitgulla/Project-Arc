"""launchd runner for ``arc health check`` (E8.2, E32.5).

Runs OUTSIDE the Hermes gateway on purpose: the gateway hosts the cron ticker,
so a check scheduled as a Hermes cron would die with the thing it watches.
``install.sh`` installs this as a user LaunchAgent (every 5 min).

- cwd = the repo checkout; runs its ``.venv/bin/arc health check``.
- Passes ``SLACK_BOT_TOKEN`` and ``ARC_*`` from ``~/.hermes/.env`` (same rule as
  the routines tick script); secrets are never printed or logged.
- ``arc health check`` records the ``health`` heartbeat, dedupes alerts and
  posts new/resolved ones to #project-arc itself. This wrapper only appends
  its report to ``data/logs/health-check.log`` (rotated, 5 MB x 3).
- E32.5: then pings ``ARC_HEARTBEAT_URL`` (exit 0) or its ``/fail`` endpoint (any
  other end). The outside service alerts the owner's phone on ``/fail`` and on
  silence, which is all it hears when this Mac is off. The address is a secret: it
  is not passed to ``arc`` (only whether it is set) and never logged. A failed ping
  is logged and changes nothing else.
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(os.environ.get("ARC_REPO", Path.cwd()))
ARC = REPO / ".venv" / "bin" / "arc"
LOG = REPO / "data" / "logs" / "health-check.log"
HERMES_ENV = Path.home() / ".hermes" / ".env"
PASS_THROUGH = ("SLACK_BOT_TOKEN",)
PASS_PREFIXES = ("ARC_",)
HEARTBEAT_URL = "ARC_HEARTBEAT_URL"
HEARTBEAT_STATE = "ARC_HEARTBEAT_STATE"  # set | missing | invalid, for `arc health check`
# Check + pings stay under the 5 min interval, so a hung check cannot skip a slot.
TIMEOUT_S = 240
PING_TIMEOUT_S = 10
PING_TRIES = 2
LOG_MAX_BYTES = 5_000_000
LOG_KEEP = 3


def _dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key] = value
    return out


def _env() -> dict[str, str]:
    env = dict(os.environ)
    for key, value in _dotenv(HERMES_ENV).items():
        if (key in PASS_THROUGH or key.startswith(PASS_PREFIXES)) and not env.get(key):
            env[key] = value
    env.setdefault("ARC_ENV", "paper")
    env["ARC_CRON_JOB"] = "arc-health-check"
    local_bin = str(Path.home() / ".local" / "bin")  # `hermes` for the gateway check
    if local_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = os.pathsep.join([env.get("PATH", ""), local_bin]).strip(os.pathsep)
    return env


def _take_heartbeat_url(env: dict[str, str]) -> str | None:
    """Remove the address from *env*, leave its state there, return it when usable."""
    url = env.pop(HEARTBEAT_URL, "").strip().rstrip("/")
    try:
        parts = urlsplit(url)
        usable = parts.scheme == "https" and bool(parts.hostname) and not parts.query
    except ValueError:
        usable = False
    env[HEARTBEAT_STATE] = "set" if usable else "invalid" if url else "missing"
    return url if usable else None


def _ping(url: str | None, *, ok: bool) -> str:
    """Tell the outside service how the check ended. Returns a log line without the address."""
    if url is None:
        return "ping: OFF, no usable ARC_HEARTBEAT_URL"
    what = "success" if ok else "failure"
    error = ""
    for _ in range(PING_TRIES):
        try:
            with urllib.request.urlopen(  # noqa: S310 - https only, checked above
                url if ok else f"{url}/fail", timeout=PING_TIMEOUT_S
            ):
                return f"ping: {what} sent"
        except urllib.error.HTTPError as exc:
            error = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001 - a ping must never break the check
            error = type(exc).__name__  # the message could carry the address
    return f"ping: {what} NOT sent ({error})"


def _log(text: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if LOG.exists() and LOG.stat().st_size >= LOG_MAX_BYTES:
        for i in range(LOG_KEEP - 1, 0, -1):
            older = LOG.with_suffix(f".log.{i}")
            if older.exists():
                older.replace(LOG.with_suffix(f".log.{i + 1}"))
        LOG.replace(LOG.with_suffix(".log.1"))
    with LOG.open("a") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")


def _check(env: dict[str, str]) -> tuple[int, str]:
    """Run ``arc health check``: (exit code, report)."""
    if not ARC.is_file():
        return 2, f"{ARC} not found (run `uv sync` in {REPO})"
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [str(ARC), "health", "check"],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return 3, f"TIMEOUT after {TIMEOUT_S}s\n{exc.stdout or ''}{exc.stderr or ''}"
    except OSError as exc:
        return 2, f"{ARC} did not start ({type(exc).__name__})"
    return proc.returncode, f"exit={proc.returncode}\n{proc.stdout}{proc.stderr}"


def main() -> int:
    started = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    env = _env()
    url = _take_heartbeat_url(env)
    code, report = _check(env)
    # Ping before writing the log: a full disk must not silence a failure.
    ping = _ping(url, ok=code == 0)
    _log(f"=== {started} {report.rstrip()}\n{ping}")
    return code


if __name__ == "__main__":
    sys.exit(main())
