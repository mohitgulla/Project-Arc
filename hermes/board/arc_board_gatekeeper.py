"""Project Arc board gatekeeper (runs every minute as a no-agent Hermes cron job).

1. Thread-per-card: any card on the `project-arc` board without its own
   #project-arc thread gets one (":ticket: `id` *title*" parent message).
   The card's notifications are then subscribed to that thread only.
2. D17 build order: a todo/ready card whose parent cards have an OPEN PR is
   blocked with an `[awaiting-merge]` reason. When all those PRs have merged,
   the card is unblocked, so its worker starts from the latest main.

Stdout is delivered to Slack by cron; it stays empty unless something changed. The gateway
converts it from standard Markdown, so bold is `**text**` and links are `[text](url)` here,
while the direct chat.postMessage/chat.update texts use Slack's own `*text*` and `<url|text>`.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import time
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path.home()
DB = HOME / ".hermes/kanban/boards/project-arc/kanban.db"
REPO = HOME / "GitHub/Project-Arc"
STATE = HOME / ".hermes/scripts/state/arc_board_gatekeeper.json"
CHANNEL = "C0C4KBPN7T5"  # #project-arc
NOTIFIER_PROFILE = "arc"  # owns #project-arc (D147); other profiles' subscriptions there are not delivered
WORKSPACE_URL = "https://arc-4174.slack.com"
BOARD = "project-arc"
GATE_TAG = "[awaiting-merge]"
FRESH_RUN_SECONDS = 300
ACTIVE = ("todo", "ready", "blocked", "running", "scheduled", "triage", "review")


def _env(name: str) -> str:
    for line in (HOME / ".hermes/.env").read_text().splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get(name, "")


def _hermes(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["hermes", "kanban", "--board", BOARD, *args],
                          capture_output=True, text=True, timeout=60)


def _slack_post(token: str, text: str) -> str:
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps({"channel": CHANNEL, "text": text}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read())
    if not body.get("ok"):
        raise RuntimeError(f"slack: {body.get('error')}")
    return body["ts"]


def _slack_update(token: str, ts: str, text: str) -> None:
    req = urllib.request.Request(
        "https://slack.com/api/chat.update",
        data=json.dumps({"channel": CHANNEL, "ts": ts, "text": text}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read())
    if not body.get("ok"):
        raise RuntimeError(f"slack update: {body.get('error')}")


def _slack_reply(token: str, thread_ts: str, text: str) -> None:
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps({"channel": CHANNEL, "thread_ts": thread_ts, "text": text}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read())
    if not body.get("ok"):
        raise RuntimeError(f"slack reply: {body.get('error')}")


def _permalink(ts: str) -> str:
    return f"{WORKSPACE_URL}/archives/{CHANNEL}/p{ts.replace('.', '')}"


def _card(task_id: str, title: str) -> str:
    return f"`{task_id}` **{title}**"


def _pr_link(pr: dict) -> str:
    return f"[PR #{pr['number']}]({pr['url']})"


class GitHubUnavailable(RuntimeError):
    """Transient GitHub API failure (5xx, timeout, network). The next minute's run catches up."""


TRANSIENT_MARKERS = ("HTTP 5", "Gateway Timeout", "Bad Gateway", "Service Unavailable", "timed out", "timeout",
                     "connection reset", "connection refused", "could not resolve", "EOF", "TLS handshake")
GH_OUTAGE_ALERT_AFTER = 5  # consecutive skipped runs (~15 min at the 3-min schedule) before the cron surfaces a failure
_PR_CACHE: dict[str, list[dict]] = {}


def _pr_list(state: str) -> list[dict]:
    if state in _PR_CACHE:
        return _PR_CACHE[state]
    err = ""
    for attempt, delay in enumerate((0, 3, 8)):
        time.sleep(delay)
        try:
            out = subprocess.run(["gh", "pr", "list", "--state", state, "--json", "number,headRefName,url",
                                  "--limit", "200"], cwd=REPO, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            err = "gh pr list timed out"
            continue
        if out.returncode == 0:
            _PR_CACHE[state] = json.loads(out.stdout or "[]")
            return _PR_CACHE[state]
        err = out.stderr.strip()[:200]
        if not any(m.lower() in err.lower() for m in TRANSIENT_MARKERS):
            raise RuntimeError(f"gh pr list failed: {err}")
    raise GitHubUnavailable(f"gh pr list ({state}) failed after retries: {err}")


def _open_prs() -> list[dict]:
    return _pr_list("open")


def _load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {"threads": {}}


def _save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2, sort_keys=True))


def ensure_threads(conn: sqlite3.Connection, state: dict, token: str) -> list[str]:
    notes = []
    threads: dict[str, str] = state.setdefault("threads", {})
    rows = conn.execute(
        f"SELECT id, title FROM tasks WHERE status IN ({','.join('?' * len(ACTIVE))}) ORDER BY created_at",
        ACTIVE,
    ).fetchall()
    for task_id, title in rows:
        if task_id in threads:
            continue
        ts = _slack_post(token, f":ticket: `{task_id}` *{title}*\n_Thread for this card: worker progress, blockers, PR link, review verdict._")
        # Notifications for this card go to its own thread only.
        for (other,) in conn.execute(
            "SELECT thread_id FROM kanban_notify_subs WHERE task_id=? AND platform='slack'", (task_id,)
        ).fetchall():
            _hermes("notify-unsubscribe", task_id, "--platform", "slack", "--chat-id", CHANNEL, "--thread-id", other)
        r = _hermes("notify-subscribe", task_id, "--platform", "slack", "--chat-id", CHANNEL,
                    "--thread-id", ts, "--chat-type", "thread", "--parent-chat-id", CHANNEL,
                    "--notifier-profile", NOTIFIER_PROFILE)
        if r.returncode != 0:
            raise RuntimeError(f"notify-subscribe {task_id}: {r.stderr.strip()[:200]}")
        threads[task_id] = ts
        _save_state(state)  # persist per card so a later failure never double-posts
        notes.append(f"• :ticket: New card: {_card(task_id, title)} · [thread]({_permalink(ts)})")
        # Follow-up/fix card: point the parent's thread (where the issue was discussed) at the new thread.
        for (parent_id,) in conn.execute("SELECT parent_id FROM task_links WHERE child_id=?", (task_id,)).fetchall():
            parent_ts = threads.get(parent_id)
            if parent_ts and conn.execute("SELECT status FROM tasks WHERE id=?", (parent_id,)).fetchone()[0] == "done":
                _slack_reply(token, parent_ts, f":arrow_right_hook: Follow-up card `{task_id}` *{title}*. "
                             f"Continue the conversation in its thread: {_permalink(ts)}")
    # `kanban link` copies a parent's subscriptions to the child; keep each card in its own thread only.
    for task_id, thread_id in conn.execute(
        "SELECT task_id, thread_id FROM kanban_notify_subs WHERE platform='slack'"
    ).fetchall():
        own = threads.get(task_id)
        if own and thread_id != own:
            _hermes("notify-unsubscribe", task_id, "--platform", "slack", "--chat-id", CHANNEL, "--thread-id", thread_id)
    return notes


def mark_closed(conn: sqlite3.Connection, state: dict, token: str) -> list[str]:
    """✅ on a card's parent message once it is done AND its PR (if any) has merged."""
    notes = []
    threads: dict[str, str] = state.setdefault("threads", {})
    checked: list[str] = state.setdefault("checked", [])
    open_prs, merged = _open_prs(), _pr_list("merged")
    for task_id, title in conn.execute("SELECT id, title FROM tasks WHERE status='done'").fetchall():
        ts = threads.get(task_id)
        if not ts or task_id in checked or any(task_id in p["headRefName"] for p in open_prs):
            continue
        pr = next((p for p in merged if task_id in p["headRefName"]), None)
        suffix = f" · merged <{pr['url']}|#{pr['number']}>" if pr else ""
        _slack_update(token, ts, f":white_check_mark: `{task_id}` *{title}*{suffix}\n"
                      "_Closed. Issues found after merge: discuss here, then a follow-up card gets its own thread._")
        checked.append(task_id)
        _save_state(state)
        if pr:
            notes.append(f"• :twisted_rightwards_arrows: {_pr_link(pr)} is merged for {title}")
        notes.append(f"• :white_check_mark: Done: {_card(task_id, title)}")
    return notes


def enforce_merge_order(conn: sqlite3.Connection) -> list[str]:
    notes = []
    open_prs = _open_prs()

    links = {p["number"]: _pr_link(p) for p in open_prs}

    def open_pr_for(task_id: str) -> int | None:
        return next((p["number"] for p in open_prs if task_id in p["headRefName"]), None)

    parents: dict[str, list[str]] = {}
    for p, c in conn.execute("SELECT parent_id, child_id FROM task_links"):
        parents.setdefault(c, []).append(p)

    now = time.time()
    for task_id, status, title, block_reason, started, pid in conn.execute(
        "SELECT t.id, t.status, t.title, (SELECT payload FROM task_events e WHERE e.task_id=t.id "
        " AND e.kind='blocked' ORDER BY e.id DESC LIMIT 1), t.started_at, t.worker_pid FROM tasks t "
        "WHERE t.status IN ('todo','ready','blocked','running')"
    ).fetchall():
        waiting = sorted({n for p in parents.get(task_id, []) if (n := open_pr_for(p))})
        gated = status == "blocked" and GATE_TAG in (block_reason or "")
        # The dispatcher can claim a ready card before this 1-min job sees it.
        # Catch a run that started in the last few minutes and stop it before it builds on a stale base.
        fresh_run = status == "running" and started and now - float(started) < FRESH_RUN_SECONDS
        if status in ("todo", "ready") or fresh_run:
            if status == "todo" or not waiting:
                continue  # an unfinished parent already holds it; re-checked when it turns ready
            reason = (f"{GATE_TAG} D17: waiting for parent PRs {', '.join(f'#{n}' for n in waiting)} to merge. "
                      "Auto-unblocks after merge; start with `git fetch origin && git rebase origin/main`.")
            if _hermes("block", task_id, "--kind", "needs_input", reason).returncode == 0:
                if fresh_run and pid:
                    try:
                        os.kill(int(pid), signal.SIGTERM)
                    except (ProcessLookupError, ValueError):
                        pass
                notes.append(f"• :hourglass_flowing_sand: On hold: {_card(task_id, title)} · "
                             f"waiting for {', '.join(links[n] for n in waiting)} to merge")
        elif gated and not waiting:
            if _hermes("unblock", task_id).returncode == 0:
                _hermes("comment", task_id, "D17 gate cleared: all parent PRs merged. Rebase on origin/main before continuing.")
                notes.append(f"• :arrow_forward: Released: {_card(task_id, title)} · parent PRs merged")
    return notes


def main() -> None:
    token = _env("SLACK_BOT_TOKEN")
    state = _load_state()
    conn = sqlite3.connect(DB, timeout=30)
    try:
        notes = ensure_threads(conn, state, token)
        try:
            notes += enforce_merge_order(conn)  # keep its notes even if mark_closed hits an outage
            notes += mark_closed(conn, state, token)
            state["gh_failures"] = 0
        except GitHubUnavailable as exc:
            # Skip the GitHub-dependent steps this run (no block/unblock/close decisions made on stale data).
            state["gh_failures"] = state.get("gh_failures", 0) + 1
            if state["gh_failures"] >= GH_OUTAGE_ALERT_AFTER:
                state["gh_failures"] = 0  # alert once per ~10-run streak, not every minute
                _save_state(state)
                raise RuntimeError(f"GitHub unavailable for {GH_OUTAGE_ALERT_AFTER} consecutive runs: {exc}") from exc
        _save_state(state)
    finally:
        conn.close()
    if notes:
        print("**Arc board**\n" + "\n".join(notes))


if __name__ == "__main__":
    main()
