"""Hermes cron script: say so in #project-arc when CI on main is red (D145).

Installed by ``hermes/ci/install.sh`` as ``arc-ci-watch`` (``--no-agent``, hourly). Hermes
posts whatever this prints; no output means no post.

For each watched workflow it reads main's recent runs through ``gh`` and prints one line
when the newest finished run is red (once per run), when it is green again, and when no
nightly run has started for ``STALE_H`` hours (GitHub disables schedules on quiet repos).
Runs under the host's system python3, so standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO = "mohitgulla/Project-Arc"
WORKFLOWS = {"ci.yml": "CI", "future-clock.yml": "Future clock (+60 days)"}
STALE_H = 30
STATE = Path.home() / ".hermes" / "scripts" / "state" / "arc_ci_watch.json"
IGNORED = ("cancelled", "skipped")  # neither red nor green


def _gh(args: list[str]) -> list[dict[str, Any]]:
    err = ""
    for attempt in range(3):
        if attempt:
            time.sleep(10)
        try:
            p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            err = "timed out"
            continue
        if p.returncode == 0:
            return json.loads(p.stdout)
        err = p.stderr.strip()
    raise RuntimeError(f"gh {' '.join(args[:4])}: {err[-300:]}")


def fetch(workflow: str, event: str | None = None) -> list[dict[str, Any]]:
    """Main's runs of one workflow, newest first."""
    args = ["run", "list", "--repo", REPO, "--workflow", workflow, "--branch", "main"]
    args += ["--limit", "20", "--json", "databaseId,status,conclusion,createdAt,url,displayTitle"]
    return _gh(args + (["--event", event] if event else []))


def assess(
    name: str,
    runs: list[dict[str, Any]],
    nightly: list[dict[str, Any]],
    prev: dict[str, Any],
    now: dt.datetime,
) -> tuple[list[str], dict[str, Any]]:
    """(lines to post, new state) for one workflow. Pure."""
    out: list[str] = []
    new = {"red": prev.get("red"), "stale": False, "since": prev.get("since") or now.isoformat()}
    done = [r for r in runs if r["status"] == "completed" and r["conclusion"] not in IGNORED]
    if done:
        r = done[0]
        if r["conclusion"] == "success":
            if prev.get("red"):
                out.append(f":white_check_mark: {name} on main is green again: {r['url']}")
            new["red"] = None
        elif r["databaseId"] != prev.get("red"):
            title = r["displayTitle"][:90]
            out.append(f":x: {name} on main is red ({r['conclusion']}): {title} {r['url']}")
            new["red"] = r["databaseId"]
    # With no nightly run yet, count from when this watch first ran.
    last = nightly[0]["createdAt"] if nightly else new["since"]
    age = now - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))
    if age > dt.timedelta(hours=STALE_H):
        new["stale"] = True
        if not prev.get("stale"):
            hours = int(age.total_seconds() // 3600)
            out.append(f":warning: {name}: no nightly run on main for {hours} h")
    return out, new


def main() -> int:
    state = json.loads(STATE.read_text()) if STATE.is_file() else {}
    now = dt.datetime.now(dt.timezone.utc)
    lines: list[str] = []
    for workflow, name in WORKFLOWS.items():
        runs, nightly = fetch(workflow), fetch(workflow, "schedule")
        out, state[workflow] = assess(name, runs, nightly, state.get(workflow, {}), now)
        lines += out
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE)
    if lines:
        sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
