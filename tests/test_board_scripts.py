"""The board gatekeeper's merge-order gate, the skills updater's helpers, and their installer."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from types import ModuleType

HERMES = Path(__file__).resolve().parent.parent / "hermes"
GATEKEEPER = HERMES / "board" / "arc_board_gatekeeper.py"
SYNC = HERMES / "shared-skills" / "skills_upstream_sync.py"


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, list[tuple[str, ...]]]:
    module = _load(GATEKEEPER)
    calls: list[tuple[str, ...]] = []

    def fake_hermes(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(module, "_hermes", fake_hermes)
    return module, calls


def _board(child_status: str, block_reason: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, started_at REAL, worker_pid INT);"
        "CREATE TABLE task_links (parent_id TEXT, child_id TEXT);"
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, payload TEXT);"
        "INSERT INTO tasks VALUES ('t_parent', 'P', 'done', NULL, NULL);"
        "INSERT INTO task_links VALUES ('t_parent', 't_child');"
    )
    conn.execute("INSERT INTO tasks VALUES ('t_child', 'C', ?, NULL, NULL)", (child_status,))
    if block_reason:
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload) VALUES ('t_child', 'blocked', ?)",
            (json.dumps({"reason": block_reason}),),
        )
    return conn


def _prs(module: ModuleType, monkeypatch: pytest.MonkeyPatch, prs: list[dict[str, Any]]) -> None:
    monkeypatch.setattr(module, "_open_prs", lambda: prs)


OPEN_PARENT = [{"number": 7, "headRefName": "project-arc/t_parent-x", "url": "u"}]


def test_ready_card_is_held_while_a_parent_pr_is_open(
    gate: tuple[ModuleType, list[tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    module, calls = gate
    _prs(module, monkeypatch, OPEN_PARENT)
    notes = module.enforce_merge_order(_board("ready"))
    assert notes == [
        "• :hourglass_flowing_sand: On hold: `t_child` **C** · waiting for [PR #7](u) to merge"
    ]
    assert calls[0][:2] == ("block", "t_child") and "[awaiting-merge]" in calls[0][-1]


def test_gated_card_is_released_once_the_parent_pr_merged(
    gate: tuple[ModuleType, list[tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    module, calls = gate
    _prs(module, monkeypatch, [])
    notes = module.enforce_merge_order(_board("blocked", "[awaiting-merge] D17: waiting"))
    assert notes == ["• :arrow_forward: Released: `t_child` **C** · parent PRs merged"]
    assert [c[0] for c in calls] == ["unblock", "comment"]


def test_card_blocked_for_another_reason_is_left_alone(
    gate: tuple[ModuleType, list[tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    module, calls = gate
    _prs(module, monkeypatch, [])
    assert module.enforce_merge_order(_board("blocked", "owner decision")) == []
    assert calls == []


def test_new_card_thread_is_subscribed_as_the_arc_profile(
    gate: tuple[ModuleType, list[tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    module, calls = gate
    monkeypatch.setattr(module, "_slack_post", lambda token, text: "1.2")
    monkeypatch.setattr(module, "_save_state", lambda state: None)
    conn = _board("blocked")
    conn.execute("ALTER TABLE tasks ADD COLUMN created_at REAL")
    conn.execute("CREATE TABLE kanban_notify_subs (task_id TEXT, platform TEXT, thread_id TEXT)")
    notes = module.ensure_threads(conn, {"threads": {}}, "token")
    assert notes == [f"• :ticket: New card: `t_child` **C** · [thread]({module._permalink('1.2')})"]
    subscribe = next(c for c in calls if c[0] == "notify-subscribe")
    assert subscribe[subscribe.index("--notifier-profile") + 1] == "arc"


@pytest.mark.parametrize("has_pr", [True, False])
def test_closed_card_lists_its_merged_pr_then_done(
    gate: tuple[ModuleType, list[tuple[str, ...]]], monkeypatch: pytest.MonkeyPatch, has_pr: bool
) -> None:
    module, _ = gate
    _prs(module, monkeypatch, [])
    monkeypatch.setattr(module, "_pr_list", lambda state: OPEN_PARENT if has_pr else [])
    monkeypatch.setattr(module, "_slack_update", lambda token, ts, text: None)
    monkeypatch.setattr(module, "_save_state", lambda state: None)
    notes = module.mark_closed(_board("todo"), {"threads": {"t_parent": "1.2"}}, "token")
    merged = ["• :twisted_rightwards_arrows: [PR #7](u) is merged for P"] if has_pr else []
    assert notes == [*merged, "• :white_check_mark: Done: `t_parent` **P**"]


def test_sync_vendors_shared_references_into_the_skill(tmp_path: Path) -> None:
    sync = _load(SYNC)
    skill = tmp_path / "src" / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("See ../../references/list.md\n")
    (tmp_path / "src" / "references").mkdir()
    (tmp_path / "src" / "references" / "list.md").write_text("items\n")
    out = tmp_path / "out"
    sync.build_refs(tmp_path / "src", {"path": "skills/demo"}, out)
    assert (out / "SKILL.md").read_text() == "See references/list.md\n"
    assert (out / "references" / "list.md").read_text() == "items\n"


def test_scripts_only_install_copies_both_and_leaves_cron_alone(tmp_path: Path) -> None:
    env = {**os.environ, "HERMES_HOME": str(tmp_path)}
    subprocess.run([str(HERMES / "board" / "install.sh"), "--scripts-only"], env=env, check=True)
    for src in (GATEKEEPER, SYNC):
        assert (tmp_path / "scripts" / src.name).read_bytes() == src.read_bytes()
    assert not (tmp_path / "cron").exists()
