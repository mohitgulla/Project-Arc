"""arc-approvals — Approve / Reject buttons on Arc proposal cards (E6.1, D22).

Arc posts each proposal as a Block Kit card in the #arc-investor day thread with
two buttons: ``arc_approve`` / ``arc_reject``, whose ``value`` is the proposal
hash. This plugin registers Slack action handlers for those ids and hands the
click to the project's ``arc approve decide`` CLI (project venv).

The CLI owns every rule: allowed approver ids, the TTL, resolve-once, the
ApprovalRecord row, the decision journal, and rewriting the card. The clicker's
id comes from the Slack interaction payload (``body.user.id``), never from
message text. The plugin itself only acks within Slack's 3 s window and runs
the CLI off the event loop.

Live cards (E29.6a, D142) carry ``arc_approve_live`` / ``arc_reject_live``. Those
clicks run the CLI with ``ARC_ENV=live`` and without the gateway's ``ARC_DB_PATH``, so
they reach the live store (D70); paper clicks keep the gateway's env. The action id
alone picks the store: a click that fails in one is never retried in the other.

Optional reject reason (D22): a Reject click also opens a modal
(``views.open`` with the click's ``trigger_id``) holding one optional multiline
"Reason" field. The rejection is recorded on the click regardless, so closing
the modal changes nothing. Submitting it runs ``arc approve reason <hash>
--user <id> --text ...``, which journals the reason (allowed approvers only).
The modal's ``private_metadata`` is the proposal hash, prefixed ``live:`` for a live
card, so the reason lands in the store that holds the rejection.
The modal needs the Slack web client, which a ``register_platform_handler``
factory takes from the AsyncApp; the same factory registers the
``view_submission`` handler. ``views.open`` needs no OAuth scope beyond the
interactivity the buttons already use.

Install: ``cp -r hermes/plugins/arc-approvals ~/.hermes/plugins/ &&
hermes plugins enable arc-approvals`` (gateway picks up Slack handlers on
connect; restart the gateway once). Override the repo with ``ARC_REPO_DIR``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REPO_DIR = Path(os.environ.get("ARC_REPO_DIR", str(Path.home() / "GitHub" / "Project-Arc")))
TIMEOUT_S = 30
PAPER, LIVE = "paper", "live"
#: action id -> (approve?, env). The ids are set where the card is built (E29.6a).
ACTIONS = {
    "arc_approve": (True, PAPER),
    "arc_reject": (False, PAPER),
    "arc_approve_live": (True, LIVE),
    "arc_reject_live": (False, LIVE),
}
REASON_CALLBACK_ID = "arc_reject_reason"
REASON_BLOCK_ID = "arc_reason"
REASON_ACTION_ID = "reason"
REASON_MAX_CHARS = 2000
_HASH_RE = re.compile(r"[0-9a-f]{64}")
# A bare hash is a paper card's modal (also every modal opened before E29.6a).
_METADATA_RE = re.compile(r"(live:)?([0-9a-f]{64})")


class _Slack:
    """The Slack web client of the live AsyncApp, set when the gateway connects."""

    def __init__(self) -> None:
        self.client: Any = None


SLACK = _Slack()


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


def _env_for(env: str) -> dict[str, str]:
    """The CLI's env: the gateway's for paper; ``ARC_ENV=live`` on its own store for live."""
    out = _arc_env()
    if env == LIVE:
        out.pop("ARC_DB_PATH", None)  # D70: the live process uses its default store
        out["ARC_ENV"] = LIVE
    return out


def parse_click(body: dict, action: dict) -> tuple[str, bool, str, str, str] | None:
    """``(proposal_hash, approve, user_id, message_ts, env)`` for an Arc card click, else None."""
    action_id = (action or {}).get("action_id")
    if action_id not in ACTIONS:
        return None
    value = str((action or {}).get("value") or "")
    if not _HASH_RE.fullmatch(value):
        return None
    user = str(((body or {}).get("user") or {}).get("id") or "")
    if not user:
        return None
    msg_ts = str(((body or {}).get("container") or {}).get("message_ts") or "")
    approve, env = ACTIONS[action_id]
    return value, approve, user, msg_ts, env


def build_reason_modal(proposal_hash: str, env: str = PAPER) -> dict[str, Any]:
    """The optional-reason modal (the ``view`` of ``views.open``) for a rejected proposal."""
    live = env == LIVE
    return {
        "type": "modal",
        "callback_id": REASON_CALLBACK_ID,
        "private_metadata": f"live:{proposal_hash}" if live else proposal_hash,
        "title": {"type": "plain_text", "text": "Rejected"},
        "submit": {"type": "plain_text", "text": "Submit"},
        "close": {"type": "plain_text", "text": "Skip"},
        "blocks": [
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": ("*🔴 LIVE* · " if live else "")
                        + f"The rejection of `{proposal_hash[:12]}` is already recorded. "
                        "A reason is optional; it goes to the decision journal.",
                    }
                ],
            },
            {
                "type": "input",
                "block_id": REASON_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Reason"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": REASON_ACTION_ID,
                    "multiline": True,
                    "max_length": REASON_MAX_CHARS,
                },
            },
        ],
    }


def parse_submission(body: dict, view: dict) -> tuple[str, str, str, str] | None:
    """``(proposal_hash, user_id, reason, env)`` for an Arc reason-modal submission, else None."""
    view = view or {}
    if view.get("callback_id") != REASON_CALLBACK_ID:
        return None
    meta = _METADATA_RE.fullmatch(str(view.get("private_metadata") or ""))
    if meta is None:
        return None
    env, phash = (LIVE if meta[1] else PAPER), meta[2]
    user = str(((body or {}).get("user") or {}).get("id") or "")
    if not user:
        return None
    values = ((view.get("state") or {}).get("values") or {}).get(REASON_BLOCK_ID) or {}
    text = str((values.get(REASON_ACTION_ID) or {}).get("value") or "")
    return phash, user, text[:REASON_MAX_CHARS], env


def _run(cmd: list[str], what: str, env: str) -> dict:
    try:
        out = subprocess.run(
            cmd,
            cwd=REPO_DIR,
            env=_env_for(env),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("arc-approvals: [%s] arc CLI failed: %s", env, exc)
        return {"outcome": "error", "message": str(exc)}
    try:
        result = json.loads(out.stdout)
    except json.JSONDecodeError:
        logger.error(
            "arc-approvals: [%s] arc exited %s: %s", env, out.returncode, out.stderr[-500:]
        )
        return {"outcome": "error", "message": f"exit {out.returncode}"}
    logger.info("arc-approvals: [%s] %s -> %s", env, what, result.get("outcome", "unknown"))
    return result


def run_decide(proposal: str, approve: bool, user: str, msg_ts: str, env: str = PAPER) -> dict:
    """Run ``arc approve decide``; return its JSON result (or an error dict)."""
    cmd = [
        str(_arc_bin()),
        "approve",
        "decide",
        "--proposal",
        proposal,
        "--user",
        user,
        "--approve" if approve else "--reject",
    ]
    if msg_ts:
        cmd += ["--slack-ts", msg_ts]
    return _run(cmd, f"{proposal[:12]} by {user}", env)


def run_reason(proposal: str, user: str, text: str, env: str = PAPER) -> dict:
    """Run ``arc approve reason``; return its JSON result (or an error dict)."""
    cmd = [str(_arc_bin()), "approve", "reason", proposal, "--user", user, "--text", text]
    return _run(cmd, f"reason {proposal[:12]} by {user}", env)


async def open_reason_modal(trigger_id: str, proposal_hash: str, env: str = PAPER) -> bool:
    """Open the optional-reason modal. Best effort: the rejection never depends on it."""
    if SLACK.client is None or not trigger_id:
        logger.warning("arc-approvals: no Slack client or trigger_id; reason modal skipped")
        return False
    try:
        await SLACK.client.views_open(
            trigger_id=trigger_id, view=build_reason_modal(proposal_hash, env)
        )
    except Exception as exc:  # noqa: BLE001 - never block the click on the modal
        logger.warning("arc-approvals: views.open failed: %s", exc)
        return False
    return True


async def on_action(ack, body, action) -> None:
    await ack()
    click = parse_click(body, action)
    if click is None:
        logger.warning("arc-approvals: ignored malformed click: %r", (action or {}).get("value"))
        return
    phash, approve, _user, _ts, env = click
    if not approve:  # Reject: a trigger_id is valid for 3 s, so open the modal first
        await open_reason_modal(str((body or {}).get("trigger_id") or ""), phash, env)
    await asyncio.to_thread(run_decide, *click)


async def on_reason_submit(ack, body, view) -> None:
    await ack()  # closes the modal; a blank reason is fine
    sub = parse_submission(body, view)
    if sub is None:
        logger.warning("arc-approvals: ignored malformed reason submission")
        return
    await asyncio.to_thread(run_reason, *sub)


def slack_handlers(app: Any, adapter: Any = None) -> None:
    """``register_platform_handler("slack", ...)`` factory: keep the client, add the view."""
    SLACK.client = getattr(app, "client", None)
    app.view(REASON_CALLBACK_ID)(on_reason_submit)


def register(ctx) -> None:
    for action_id in ACTIONS:
        ctx.register_slack_action_handler(action_id, on_action)
    register_platform = getattr(ctx, "register_platform_handler", None)
    if register_platform is not None:
        register_platform("slack", slack_handlers)
