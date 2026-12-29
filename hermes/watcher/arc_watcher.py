"""launchd runner for ``arc watch run`` (E31.2). Runs from the repo; nothing is copied.

Builds the environment as the routines tick does (``~/.hermes/.env`` wins, so a rotated key
takes effect), then replaces itself with ``arc watch run``. launchd starts it every two
minutes: outside the session, or while another watcher holds the lock, it exits at once, so
a crashed watcher is back within two minutes. Secrets are never printed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ARC = REPO / ".venv" / "bin" / "arc"
HERMES_ENV = Path.home() / ".hermes" / ".env"
PASS_THROUGH = ("SLACK_BOT_TOKEN", "ALPACA_API_KEY", "ALPACA_SECRET_KEY")
PASS_PREFIXES = ("ARC_",)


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


def build_env() -> dict[str, str]:
    env = dict(os.environ)
    for key, value in _dotenv(HERMES_ENV).items():
        if value and (key in PASS_THROUGH or key.startswith(PASS_PREFIXES)):
            env[key] = value
    env["ARC_ENV"] = "paper"
    return env


def main() -> int:
    if not ARC.is_file():
        sys.stderr.write(f"{ARC} not found (run `uv sync` in {REPO})\n")
        return 2
    os.chdir(REPO)
    os.execve(ARC, [str(ARC), "watch", "run"], build_env())  # noqa: S606 - fixed argv


if __name__ == "__main__":
    sys.exit(main())
