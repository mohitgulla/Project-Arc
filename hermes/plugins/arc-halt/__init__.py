"""arc-halt: Slack `!stop opens`, `!stop all`, `!halt` and `!resume` for Project Arc (E3.3, E34.4).

Hooks ``pre_gateway_dispatch`` so the command is handled before auth, the agent
loop, and Hermes' built-in ``/stop`` and ``/resume`` (session commands with the same names):

- ``!stop opens`` stops new trades, exits still run (anyone);
- ``!stop all`` stops everything, exits included (anyone); ``!halt`` is the same;
- ``!resume`` clears every halt, owner only (``ARC_OWNER_SLACK_USER_ID``).

This plugin does not decide what a message means. It spots a message that starts with one
of these words and hands the whole text to the project's ``arc slack-command`` CLI
(project venv), which has the one parser (``arc/slack/commands.py``), writes the halt to
Arc's databases and returns the reply. The sender id comes from the platform event, never
from text.

A bare ``!stop`` is also how a Hermes user interrupts the agent. Arc reads it as
``!stop all`` and then lets Hermes handle it too, so both things stop.

Install: ``cp -r hermes/plugins/arc-halt ~/.hermes/plugins/ && hermes plugins enable arc-halt``.
Override the repo with ``ARC_REPO_DIR``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

REPO_DIR = Path(os.environ.get("ARC_REPO_DIR", str(Path.home() / "GitHub" / "Project-Arc")))
#: A locked database can hold the CLI for 30 s, and there are two of them.
TIMEOUT_S = 90

# Leading @mentions (``<@U123>``), then ``!`` and a word that starts like a command, or
# exactly ``/halt``, ``/stop``, ``/resume`` (Hermes turns ``!stop`` into ``/stop``).
_CMD_RE = re.compile(
    r"^(?:\s*<@[A-Z0-9]+>)*\s*(?:!((?:halt|stop|resume)[\w-]*)|/(halt|stop|resume)(?![\w-]))(.*)$",
    re.IGNORECASE | re.DOTALL,
)


def command_text(text: str | None) -> str | None:
    """The message as ``!word rest`` when it is for Arc, else None. Not a parser."""
    m = _CMD_RE.match(text or "")
    if not m:
        return None
    return f"!{m.group(1) or m.group(2)}{m.group(3)}".strip()


def _arc_bin() -> Path:
    return REPO_DIR / ".venv" / "bin" / "arc"


# The gateway runs on Hermes's own Python and exports PYTHONPATH/PYTHONHOME for it.
# Inherited by `arc`, they put Hermes's site-packages ahead of Arc's venv and the CLI
# dies importing a foreign pydantic_core (exit 1). Arc gets a clean env (as arc-status).
_PY_ENV_PREFIXES = ("PYTHON", "VIRTUAL_ENV", "CONDA_", "UV_", "PIP_", "__PYVENV")


def _arc_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """``os.environ`` minus Python/venv variables, with Arc's venv first on PATH."""
    env = {
        k: v
        for k, v in (os.environ if base is None else base).items()
        if not k.startswith(_PY_ENV_PREFIXES)
    }
    venv_bin = str(REPO_DIR / ".venv" / "bin")
    env["PATH"] = os.pathsep.join([venv_bin, env.get("PATH", "")]).rstrip(os.pathsep)
    return env


def run_arc(text: str, user: str) -> str:
    """Apply the command through the Arc CLI; return the reply text.

    E29.5 (D142): once the live store exists (``data/arc-live.db``), the same command
    also runs with ``ARC_ENV=live``, so a stop covers both books (and cancels Arc's
    Robinhood orders) and ``!resume`` clears both. Each side's reply is shown.
    """
    paper = _run_one(text, user, _arc_env())
    if not _LIVE_STORE.is_file():
        return paper
    live_env = {k: v for k, v in _arc_env().items() if k != "ARC_DB_PATH"}
    live_env["ARC_ENV"] = "live"
    live = _run_one(text, user, live_env)
    return f"{paper}\n🔴 LIVE: {live}"


#: D70: the live process's default store; only present once live has run.
_LIVE_STORE = REPO_DIR / "data" / "arc-live.db"


def _run_one(text: str, user: str, env: dict[str, str]) -> str:
    unknown = "It is not known what was changed: run `arc halt-status` on the host."
    try:
        out = subprocess.run(
            [str(_arc_bin()), "slack-command", "--user", user, "--text", text],
            cwd=REPO_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("arc-halt: arc CLI failed: %s", exc)
        return f"⚠️ `{text}` failed: {exc}. {unknown}"
    if out.returncode != 0:
        logger.error("arc-halt: arc exited %s: %s", out.returncode, out.stderr[-500:])
        return f"⚠️ `{text}` failed (exit {out.returncode}). {unknown}"
    return out.stdout.strip()


async def _reply(gateway, source, event, text: str) -> None:
    adapter = getattr(gateway, "adapters", {}).get(source.platform)
    if adapter is None:
        logger.warning("arc-halt: no adapter for %s; reply dropped: %s", source.platform, text)
        return
    metadata = {"thread_id": source.thread_id} if source.thread_id else None
    try:
        await adapter.send(source.chat_id, text, reply_to=event.message_id, metadata=metadata)
    except Exception:  # noqa: BLE001 — the halt is already persisted
        logger.exception("arc-halt: reply failed")


async def on_pre_gateway_dispatch(event=None, gateway=None, session_store=None, **_kw):
    source = getattr(event, "source", None)
    if source is None or getattr(getattr(source, "platform", None), "value", None) != "slack":
        return None
    text = command_text(getattr(event, "text", ""))
    if text is None:
        return None
    user = source.user_id or getattr(event, "user_id", None) or ""
    reply = await asyncio.to_thread(run_arc, text, user)
    await _reply(gateway, source, event, reply)
    if text.lower() == "!stop":
        return None  # Hermes interrupts its agent too
    return {"action": "skip", "reason": f"arc-halt handled {text.split()[0].lower()}"}


def register(ctx) -> None:
    ctx.register_hook("pre_gateway_dispatch", on_pre_gateway_dispatch)
