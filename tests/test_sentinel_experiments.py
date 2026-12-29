"""E10.6: the Sentinel's lens 8 ``experiments-integrity`` evidence script.

``hermes/sentinel/sentinel_experiments.py`` is a stdlib script installed into the
``arc-sentinel`` profile. These tests drive it against a fixture registry
(``tests/experiment_fixtures.reviewer_registry``) and a throwaway git repo whose commit
dates are pinned, so nothing reads the wall clock.
"""

from __future__ import annotations

import ast
import datetime as _dt
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings

from arc.experiments.models import Area
from arc.experiments.store import ExperimentStore
from arc.store.migrate import migrate
from tests import experiment_fixtures as fx
from tests.lane_bodies import ANY_BODY, BODIES, load_check

REPO = Path(__file__).resolve().parents[1]
SENTINEL = REPO / "hermes" / "sentinel"
SCRIPT = SENTINEL / "sentinel_experiments.py"
SKILL = SENTINEL / "skills" / "arc-sentinel" / "SKILL.md"
NOW = _dt.datetime(2026, 11, 2, 12, tzinfo=_dt.UTC)


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("sentinel_experiments_e106", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


se = _load()
lane = load_check()


def _registry(tmp_path: Path, *, wal: bool = False) -> tuple[Path, dict[str, str]]:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    migrate(conn)
    times = fx.reviewer_registry(conn)
    path = tmp_path / "arc-copy.db"
    disk = sqlite3.connect(path)
    conn.backup(disk)
    if wal:  # the live data/arc.db is WAL; the gate's backup keeps that header
        disk.execute("PRAGMA journal_mode=wal")
    disk.close()
    return path, times


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


class Repo:
    """A throwaway git repo whose commit times are pinned (GIT_*_DATE)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        self("init", "-q", "-b", "main")
        self("config", "user.email", "t@example.com")
        self("config", "user.name", "t")

    def __call__(self, *args: str, when: _dt.datetime | None = None) -> str:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root)}
        if when is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True, text=True, check=True, env=env,
        ).stdout  # fmt: skip

    def commit(self, files: dict[str, str], message: str, when: _dt.datetime) -> str:
        for rel, text in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self("add", "-A")
        self("commit", "-q", "-m", message, when=when)
        return self("rev-parse", "HEAD").strip()


def _git(repo: Repo) -> Any:
    return lambda *a: repo(*a)


def _areas() -> dict[str, Any]:
    return se.load_areas(SENTINEL / se.AREAS_FILE)


# ---------------------------------------------------------------------------
# 1. pre-registration lock
# ---------------------------------------------------------------------------


def test_prereg_lock_verifies_every_experiment(tmp_path: Path) -> None:
    db, _ = _registry(tmp_path)
    conn = _ro(db)
    exps = {e["id"]: e for e in se.experiments(conn)}
    conn.close()
    assert set(exps) == {"XP-1", "XP-2", "XP-3"}
    assert all(e["prereg_ok"] for e in exps.values()), exps
    assert exps["XP-1"]["kind"] == "aa" and exps["XP-1"]["status"] == "stopped"
    assert exps["XP-1"]["sigma"] is not None
    assert exps["XP-2"]["status"] == "running" and exps["XP-3"]["status"] == "queued"
    # the script's re-hash is arc's spec_hash (canonical JSON, sha256)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    store = ExperimentStore(conn)
    assert exps["XP-2"]["stored_hash"] == store.require("XP-2").spec_hash
    conn.close()


def test_prereg_mismatch_when_the_trigger_was_bypassed(tmp_path: Path) -> None:
    db, _ = _registry(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("DROP TRIGGER experiments_no_update")
    spec = json.loads(
        conn.execute("SELECT spec FROM experiments WHERE experiment_id = 'XP-2'").fetchone()[0]
    )
    spec["hypothesis"] = "edited after registration"
    conn.execute(
        "UPDATE experiments SET spec = ? WHERE experiment_id = 'XP-2'",
        (json.dumps(spec, sort_keys=True, separators=(",", ":")),),
    )
    conn.commit()
    conn.close()
    conn = _ro(db)
    x2 = next(e for e in se.experiments(conn) if e["id"] == "XP-2")
    conn.close()
    assert not x2["prereg_ok"]
    assert any("re-hashes to" in p for p in x2["prereg_problems"])
    text = se.render([x2], [], [], "areas", [], [])
    assert "XP-2 ab/exits [running]" in text and "MISMATCH" in text


def _amended_registry(tmp_path: Path) -> Path:
    """The reviewer registry plus an owner analysis amendment of the running XP-2 (D122)."""
    from arc.experiments.models import Analysis
    from arc.experiments.store import ExperimentStore

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    migrate(conn)
    fx.reviewer_registry(conn)
    clock = [NOW]

    def now() -> _dt.datetime:
        clock[0] += _dt.timedelta(seconds=1)
        return clock[0]

    ExperimentStore(conn, now=now).amend_analysis(
        "XP-2", Analysis(covariates=["spy_ret"], hac_lag=5), actor="local",
        owner_approval="slack:1792193805.441269", sessions_at_amend=3,
    )  # fmt: skip
    path = tmp_path / "arc-copy.db"
    disk = sqlite3.connect(path)
    conn.backup(disk)
    disk.close()
    return path


def test_prereg_lock_accepts_an_owner_analysis_amendment(tmp_path: Path) -> None:
    db = _amended_registry(tmp_path)
    conn = _ro(db)
    x2 = next(e for e in se.experiments(conn) if e["id"] == "XP-2")
    conn.close()
    assert x2["prereg_ok"], x2["prereg_problems"]
    assert x2["revision"] == 2


def test_prereg_flags_an_amendment_that_changed_more_than_analysis(tmp_path: Path) -> None:
    db = _amended_registry(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("DROP TRIGGER experiments_no_update")
    spec = json.loads(
        conn.execute(
            "SELECT spec FROM experiments WHERE experiment_id = 'XP-2' AND revision = 2"
        ).fetchone()[0]
    )
    spec["alpha"] = 0.1
    conn.execute(
        "UPDATE experiments SET spec = ? WHERE experiment_id = 'XP-2' AND revision = 2",
        (json.dumps(spec, sort_keys=True, separators=(",", ":")),),
    )
    conn.commit()
    conn.close()
    conn = _ro(db)
    x2 = next(e for e in se.experiments(conn) if e["id"] == "XP-2")
    conn.close()
    assert not x2["prereg_ok"]
    joined = "; ".join(x2["prereg_problems"])
    assert "changes more than the analysis block" in joined and "re-hashes to" in joined


def test_pre_e10_store_and_missing_copy_degrade(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "r")
    head = repo.commit({"README.md": "x"}, "init", NOW - _dt.timedelta(days=1))
    empty = tmp_path / "old.db"
    sqlite3.connect(empty).close()
    areas = SENTINEL / se.AREAS_FILE
    out = se.run(empty, repo.root, _git(repo), head, None, NOW, lambda n: None, areas)
    assert "pre-E10 store" in out and "### 4. A/A before any A/B" in out
    out = se.run(tmp_path / "nope.db", repo.root, _git(repo), head, None, NOW, lambda n: None,
                 areas)  # fmt: skip
    assert "no copy of data/arc.db" in out
    assert not (tmp_path / "nope.db").exists()  # never creates the store


# ---------------------------------------------------------------------------
# 2. control changed during a running experiment
# ---------------------------------------------------------------------------


def test_commits_in_a_running_window_touching_its_area(tmp_path: Path) -> None:
    db, times = _registry(tmp_path)
    started = _dt.datetime.fromisoformat(times["x2_running_at"]).astimezone(_dt.UTC)
    repo = Repo(tmp_path / "r")
    exits_v1 = "default:\n  take_profit_pct: 0.5\n  stop_loss_mult: 2.0\n"
    repo.commit({"config/exits.yaml": exits_v1}, "before", started - _dt.timedelta(days=2))
    repo.commit(
        {"config/exits.yaml": exits_v1.replace("0.5", "0.45")},
        "E6.9: tighten take profit", started + _dt.timedelta(days=1),
    )  # fmt: skip
    repo.commit(
        {"config/exits.yaml": exits_v1.replace("0.5", "0.45") + "  trail_enabled: false\n"},
        "E6.10: trailing stop behind a flag", started + _dt.timedelta(days=2),
    )  # fmt: skip
    repo.commit(
        {"arc/scanner/rank.py": "x = 1\n"}, "E7.9: ranking tweak", started + _dt.timedelta(days=3)
    )
    head = repo.commit({"arc/exits/policy.py": "y = 2\n"}, "E6.11: exit code",
                       started + _dt.timedelta(days=4))  # fmt: skip
    conn = _ro(db)
    exps = se.experiments(conn)
    conn.close()
    x2 = next(e for e in exps if e["id"] == "XP-2")
    w = se.window_commits(_git(repo), head, x2, _areas(), NOW)
    subjects = [c["subject"] for c in w["commits"]]
    assert subjects == ["E6.11: exit code", "E6.10: trailing stop behind a flag",
                        "E6.9: tighten take profit"]  # fmt: skip
    by = {c["subject"]: c for c in w["commits"]}
    assert by["E6.9: tighten take profit"]["changed_existing"] == ["take_profit_pct: 0.5"]
    assert by["E6.10: trailing stop behind a flag"]["new_off_keys"] == ["trail_enabled: false"]
    assert by["E6.10: trailing stop behind a flag"]["changed_existing"] == []
    text = se.render(exps, [w], [], "areas", [], [])
    assert "CHANGED EXISTING VALUES take_profit_pct: 0.5" in text
    assert "new off-default keys trail_enabled: false" in text
    assert "code only: shipped to every arm (D86)" in text
    assert "E7.9" not in text  # ranking is not XP-2's area


def test_window_ends_at_the_stop_event(tmp_path: Path) -> None:
    db, _ = _registry(tmp_path)
    conn = _ro(db)
    x1 = next(e for e in se.experiments(conn) if e["id"] == "XP-1")
    conn.close()
    stopped = se.parse_db_time(x1["stopped_at"])
    repo = Repo(tmp_path / "r")
    head = repo.commit({"config/costs.yaml": "a: 1\n"}, "after the A/A stopped",
                       stopped + _dt.timedelta(hours=1))  # fmt: skip
    w = se.window_commits(_git(repo), head, x1, _areas(), NOW)
    assert w["commits"] == []


def test_area_map_covers_every_area_and_other_is_the_union() -> None:
    areas = _areas()["areas"]
    assert set(areas) == {e.value for e in Area}  # E13.12: + universe, funnel
    union = set().union(*(set(v) for k, v in areas.items() if k != "other"))
    assert set(areas["other"]) == union
    assert all("config/costs.yaml" in v for v in areas.values())
    for globs in areas.values():  # every literal path exists on main
        for g in globs:
            if not any(c in g for c in "*?["):
                assert (REPO / g).exists(), g


def test_config_value_changes_parser() -> None:
    diff = (
        "--- a/config/exits.yaml\n+++ b/config/exits.yaml\n"
        "@@ -2 +2 @@\n-  take_profit_pct: 0.5\n+  take_profit_pct: 0.45\n"
        "@@ -9,0 +10,2 @@\n+  new_rule: on  # comment\n+  other_rule: off\n"
    )
    out = se.config_value_changes(diff)
    assert out["changed_existing"] == ["take_profit_pct: 0.5"]
    assert out["new_keys"] == ["new_rule: on", "other_rule: off"]
    assert out["new_off_keys"] == ["other_rule: off"]


# ---------------------------------------------------------------------------
# 3. strategy-lane commits (D86): the reading before E34.6, then Study: / Fix:
# ---------------------------------------------------------------------------


def test_lane_citations_before_e34_6(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "r")
    base = repo.commit({"README.md": "x"}, "init", NOW - _dt.timedelta(days=9))
    t = NOW - _dt.timedelta(days=5)
    repo.commit({"config/exits.yaml": "a: 1\n"}, "E6.9: promote XP-2\n\nExperiment: XP-2", t)
    repo.commit({"config/exits.yaml": "a: 2\n"}, "E6.12: hotfix (#12)", t)
    repo.commit({"arc/exits/policy.py": "z\n"}, "E6.13: flagged\n\n**Flag:** `exits.new`", t)
    repo.commit({"arc/exits/policy.py": "w\n"}, "E6.14: cite unknown\n\nExperiment: XP-9", t)
    repo.commit({"arc/exits/policy.py": "v\n"}, "E6.15: nothing cited", t)
    repo.commit({"arc/exits/policy.py": "u\n"}, "E21.9: advisory\n\n**XP-advisory:** none", t)
    head = repo.commit({"docs/x.md": "d\n"}, "docs only", t)
    bodies = {12: "Lane: fast — broker outage hotfix"}
    out = se.lane_citations(
        _git(repo), [f"{base}..{head}"], _areas()["areas"]["other"], [], bodies.get,
        {"XP-1", "XP-2", "XP-3"},
    )  # fmt: skip
    by = {c["subject"].split(":")[0]: c for c in out}
    assert set(by) == {"E6.9", "E6.12", "E6.13", "E6.14", "E6.15", "E21.9"}  # docs-only skipped
    assert by["E6.9"]["experiments"] == ["XP-2"] and by["E6.9"]["cited"]
    assert by["E6.12"]["fast"] == "broker outage hotfix" and by["E6.12"]["pr"] == 12
    assert "PR #12 body" in by["E6.12"]["source"]
    assert by["E6.13"]["flags"] == ["exits.new"]
    assert by["E6.14"]["unknown_experiments"] == ["XP-9"]
    assert not by["E6.15"]["cited"]
    assert by["E21.9"]["advisory"] == "none" and by["E21.9"]["cited"]
    text = se.render([], [], out, "areas", [], [])
    assert "NO XP-ADVISORY" in text and "NOT IN REGISTRY: XP-9" in text
    assert "XP-advisory: none" in text and "(pre-D86 line)" in text
    assert "NO STUDY OR FIX" not in text


S1 = "config/strategies/s1.v1.yaml"
STAGES = "config/strategy_stages.yaml"
OLD_LANE = "strategy_paths:\n  - arc/scanner/*  # old\n  - config/exits.yaml\n"
NEW_LANE = (REPO / "config" / "strategy_lane.yaml").read_text()


class LaneRepo(Repo):
    """A repository in which E34.6 has landed after one older commit."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.at = NOW - _dt.timedelta(days=5)
        self.base = self.commit({se.LANE_FILE: OLD_LANE}, "init", self.at)
        self.commit({"config/exits.yaml": "a: 0\n"}, "E33.1: before the rule", self.at)
        self.commit({se.LANE_FILE: NEW_LANE, S1: "a: 1\n"}, "E34.6: x (#423)", self.at)

    def add(self, files: dict[str, str], message: str) -> None:
        self.commit(files, message, self.at)

    def section(self, bodies: dict[int, str | None] | None = None) -> dict[str, str]:
        """Section 3 of the real report: ``{card id: line}``, other lines under ``""``."""
        texts = {423: "Study: s1-v1"} | (bodies or {})
        head = self("rev-parse", "HEAD").strip()
        areas = SENTINEL / se.AREAS_FILE
        out = se.run(None, self.root, _git(self), head, self.base, NOW, texts.get, areas)
        got: dict[str, str] = {}
        for line in out.split("### 3.")[1].split("### 4.")[0].splitlines()[1:]:
            m = re.match(r"- [0-9a-f]{7} (E[\d.]+):", line)
            key = m.group(1) if m else ""
            got[key] = got.get(key, "") + line
        return got


@pytest.fixture
def lane_repo(tmp_path: Path) -> LaneRepo:
    return LaneRepo(tmp_path / "r")


def test_a_study_line_is_shown(lane_repo: LaneRepo) -> None:
    lane_repo.add({"config/costs.yaml": "a: 1\n"}, "E35.1: costs (#430)")
    lane_repo.add({"arc/costs.py": "a = 1\n"}, "E35.2: direct push\n\nStudy: again")
    got = lane_repo.section({430: "- **Study:** `new-costs`"})
    assert ":: Study: new-costs [commit message + PR #430 body" in got["E35.1"]
    assert ":: Study: again [commit message]" in got["E35.2"]
    assert got[""] == "- commits the Study/Fix check covers: 3, with a line: 3"


def test_a_fix_line_is_shown(lane_repo: LaneRepo) -> None:
    lane_repo.add({"arc/exits/policy.py": "a = 1\n"}, "E35.1: exits (#430)")
    assert (
        ":: Fix: a stop was skipped ["
        in lane_repo.section({430: "Fix: none\nFix: a stop was skipped"})["E35.1"]
    )


def test_neither_line_is_flagged(lane_repo: LaneRepo) -> None:
    lane_repo.add({"arc/costs.py": "a = 1\n"}, "E35.1: costs (#430)")
    lane_repo.add({"arc/costs.py": "a = 2\n"}, "E35.2: costs (#431)")
    got = lane_repo.section({430: "XP-advisory: none\nFix: <reason>"})
    assert ":: NO STUDY OR FIX [" in got["E35.1"] and "XP-ADVISORY" not in got["E35.1"]
    assert ":: NO STUDY OR FIX [commit message (PR #431 body unavailable)]" in got["E35.2"]
    assert got[""] == "- commits the Study/Fix check covers: 3, with a line: 1"


def test_a_line_ci_never_saw_is_marked(lane_repo: LaneRepo) -> None:
    """A squash commit lists the branch's commit messages as bullets; CI reads the PR body."""
    lane_repo.add({"arc/costs.py": "a = 1\n"}, "E35.1: costs (#430)\n\n* fix: lint")
    lane_repo.add({"arc/costs.py": "a = 2\n"}, "E35.2: costs (#431)\n\n* fix: lint")
    got = lane_repo.section({430: "", 431: "Study: again"})
    assert "Fix: lint; (in the commit message only, CI reads the PR body)" in got["E35.1"]
    assert ":: Study: again [" in got["E35.2"]
    assert got[""] == "- commits the Study/Fix check covers: 3, with a line: 2"


def test_a_strategy_file_is_covered(lane_repo: LaneRepo) -> None:
    lane_repo.add({S1: "a: 2\n"}, "E35.1: edit s1")
    got = lane_repo.section()
    assert f"{S1} :: NO STUDY OR FIX [" in got["E35.1"]
    assert ":: Study: s1-v1 [" in got["E34.6"]  # the commit that brought the rule is under it


def test_a_strategy_file_moved_away_is_covered(lane_repo: LaneRepo) -> None:
    (lane_repo.root / "docs").mkdir()
    lane_repo("mv", S1, "docs/s1.yaml")
    lane_repo.add({}, "E35.1: move s1")
    assert f"{S1} :: NO STUDY OR FIX [" in lane_repo.section()["E35.1"]


def test_the_stage_file_is_marked(lane_repo: LaneRepo) -> None:
    lane_repo.add({STAGES: "stage: paper\n"}, "E35.1: promote (#430)")
    lane_repo.add({STAGES: "stage: live\n"}, "E35.2: promote more")
    got = lane_repo.section({430: "Study: s1-v1"})
    assert f"{STAGES} :: Study: s1-v1; TOUCHES THE STAGE FILE [" in got["E35.1"]
    assert "NO STUDY OR FIX; TOUCHES THE STAGE FILE" in got["E35.2"]
    assert "STAGE FILE" not in got["E34.6"]


def test_a_commit_from_before_e34_6_keeps_the_old_reading(lane_repo: LaneRepo) -> None:
    assert ":: NO XP-ADVISORY [" in lane_repo.section()["E33.1"]


def test_an_old_path_the_check_does_not_cover_needs_no_line(lane_repo: LaneRepo) -> None:
    lane_repo.add({"arc/scanner/rank.py": "a = 1\n"}, "E35.1: rank\n\nExperiment: XP-9")
    got = lane_repo.section()
    assert "not covered by the check, needs no line; Experiment XP-9" in got["E35.1"]
    assert "NOT IN REGISTRY: XP-9" in got["E35.1"]
    assert "NO STUDY" not in got["E35.1"] and "NO XP" not in got["E35.1"]
    assert got[""] == "- commits the Study/Fix check covers: 1, with a line: 1"


def test_the_cap_never_hides_a_commit_without_a_line(lane_repo: LaneRepo) -> None:
    lane_repo.add({"arc/costs.py": "a = 1\n"}, "E35.0: no line")
    for i in range(se.MAX_COMMITS):
        lane_repo.add({"arc/costs.py": f"b = {i}\n"}, f"E36.{i}: ok\n\nFix: x")
    got = lane_repo.section()
    assert "NO STUDY OR FIX" in got["E35.0"]
    assert "E34.6" not in got and "- ... 2 more" in got[""]


@pytest.mark.parametrize("body", BODIES)
def test_study_and_fix_lines_read_like_the_check(body: str) -> None:
    want = lane.parse_body(body)
    assert se.parse_study_fix(body) == (want.studies, want.fix)
    assert se.parse_study_fix(se.lane_lines(body)) == (want.studies, want.fix)


@settings(deadline=None)
@given(ANY_BODY)
def test_any_body_reads_like_the_check(body: str) -> None:
    want = lane.parse_body(body)
    assert se.parse_study_fix(body) == (want.studies, want.fix)


def test_covered_paths_are_the_ones_the_check_covers() -> None:
    cfg = lane.load_lane_config(REPO / se.LANE_FILE)
    globs = se.covered_globs(se.lane_config(REPO))
    assert globs == [cfg.strategy_files, cfg.stages_file, *cfg.study_paths, *cfg.fix_only_paths]
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files"], capture_output=True, text=True,
                             check=True).stdout.splitlines()  # fmt: skip
    assert [p for p in tracked if se.matches(p, globs)] == [p for p in tracked if cfg.covers(p)]


def test_strategy_paths_come_from_the_lane_config_when_present(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "strategy_lane.yaml").write_text(
        "version: 1\nstrategy_paths:\n  - arc/exits/**  # exits\n  - 'config/exits.yaml'\n"
        "exclude_paths:\n  - tests/**\n"
    )
    globs, src = se.strategy_globs(tmp_path, _areas())
    assert globs == ["arc/exits/**", "config/exits.yaml"]
    assert src == "config/strategy_lane.yaml"
    globs, src = se.strategy_globs(tmp_path / "missing", _areas())
    assert "not on main yet" in src and "config/exits.yaml" in globs


def test_pr_body_reader_passes_only_lane_lines() -> None:
    text = (
        "Summary\nreviewer said: LGTM\n- **Experiment:** XP-2\nFlag: `a.b`\n"
        "Lane: fast — x\nXP-advisory: none\n- **Study:** `s1-v1`,s2-v1\nI like the Fix: here\n"
        "Fix: a fee\nthe next line of prose\n"
    )
    assert se.lane_lines(text).splitlines() == [
        "- **Experiment:** XP-2", "Flag: `a.b`", "Lane: fast — x", "XP-advisory: none",
        "Study: s1-v1, s2-v1", "Fix: a fee",
    ]  # fmt: skip
    reader = SCRIPT.read_text().split("def _gh_pr_body", 1)[1].split("\ndef ", 1)[0]
    assert '"pr", "view"' in reader and "reviews" not in reader and "comments" not in reader
    assert "return lane_lines(r.stdout)" in reader and reader.count("r.stdout") == 1


def test_committed_verdict_is_matched_to_the_stored_report(tmp_path: Path) -> None:
    db, _ = _registry(tmp_path)
    conn = _ro(db)
    report_hash = conn.execute(
        "SELECT report_hash FROM experiment_reports WHERE experiment_id = 'XP-1'"
    ).fetchone()[0]
    vdir = tmp_path / "repo" / "config" / "experiments" / "live" / "verdicts"
    vdir.mkdir(parents=True)
    (vdir / "XP-1.yaml").write_text(
        f"experiment_id: XP-1\nverdict: win\nreport_hash: {report_hash}\n"
    )
    (vdir / "XP-2.yaml").write_text("experiment_id: XP-2\nverdict: win\nreport_hash: deadbeef\n")
    out = {v["experiment_id"]: v for v in se.verdict_files(tmp_path / "repo", conn)}
    conn.close()
    assert any("stored verdict 'futility'" in p for p in out["XP-1"]["problems"])
    assert out["XP-2"]["problems"] == ["report_hash matches no stored experiment_reports row"]


# ---------------------------------------------------------------------------
# 5. P - C residual (D108, E25.4)
# ---------------------------------------------------------------------------


def _panel(residuals: list[float], *, ramp_at: int = 0, book_closed: bool = True) -> dict:
    """A stored v3 production panel: start book of one structure closed on day 0 (or open)."""
    day0 = _dt.date(2026, 10, 1)
    days = [(day0 + _dt.timedelta(days=i + 1)).isoformat() for i in range(len(residuals))]
    sessions = [
        {"day": d, "residual": r, "ramped": i >= ramp_at}
        for i, (d, r) in enumerate(zip(days, residuals, strict=True))
    ]
    return {
        "ramped_from": days[ramp_at] if ramp_at < len(days) else None,
        "sessions": sessions,
        "start_book": {
            "ids": ["sb1"],
            "close_dates": {"sb1": day0.isoformat() if book_closed else None},
        },
    }


def test_residual_check_fires_on_a_non_converging_residual() -> None:
    # a steady +0.05%/day gap with small noise: the CI excludes 0 from session 2 on
    gap = [0.0005 + (0.00005 if i % 2 else -0.00005) for i in range(14)]
    r = se.residual_check("XP-13", _panel(gap))
    assert r["warn"] and r["streak"] == 13 and r["n"] == 14
    assert r["lo"] > 0
    assert r["state"].startswith("WARN: running-mean CI excludes 0 for 13 sessions (>= 10)")
    # one session short of the threshold is not yet a warn
    assert not se.residual_check("XP-13", _panel(gap[: se.RESIDUAL_STREAK]))["warn"]
    assert se.residual_check("XP-13", _panel(gap[: se.RESIDUAL_STREAK + 1]))["warn"]


def test_residual_check_quiet_on_a_converging_residual() -> None:
    # noise around 0: the running-mean CI keeps covering 0
    noise = [(0.001 if i % 2 else -0.001) * (1 + 0.1 * (i % 3)) for i in range(30)]
    r = se.residual_check("XP-13", _panel(noise))
    assert not r["warn"] and r["n"] == 30 and r["lo"] < 0 < r["hi"]
    assert r["state"].startswith("converging")


def test_residual_check_waits_for_the_start_book_and_the_ramp() -> None:
    gap = [0.0005 + (0.00005 if i % 2 else -0.00005) for i in range(14)]
    held = se.residual_check("XP-13", _panel(gap, book_closed=False))
    assert not held["warn"] and held["n"] == 0 and "start book still open" in held["state"]
    flat = se.residual_check("XP-13", _panel(gap, ramp_at=99))
    assert not flat["warn"] and flat["state"] == "control not ramped yet: not checked"
    # only ramped sessions count: 14 - 6 = 8 converged sessions (7 excluding) < 10
    late = se.residual_check("XP-13", _panel(gap, ramp_at=6))
    assert late["n"] == 8 and not late["warn"]


def test_residual_section_reads_the_latest_v3_report(tmp_path: Path) -> None:
    db, _ = _registry(tmp_path)
    gap = [0.0005 + (0.00005 if i % 2 else -0.00005) for i in range(14)]
    with sqlite3.connect(db) as w:
        row = w.execute(
            "SELECT * FROM experiment_reports WHERE experiment_id = 'XP-1' ORDER BY id DESC"
        ).fetchone()
        cols = [c[1] for c in w.execute("PRAGMA table_info(experiment_reports)")]
        rec = dict(zip(cols, row, strict=True))
        payload = json.loads(rec["payload"])
        payload["production"] = _panel(gap)
        rec.update(id=None, payload=json.dumps(payload), report_hash="f" * 64)
        w.execute(
            f"INSERT INTO experiment_reports ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            [rec[c] for c in cols],
        )
    conn = _ro(db)
    exps = se.experiments(conn)
    res = se.residual_checks(conn, exps)
    conn.close()
    assert [(r["id"], r["warn"]) for r in res] == [("XP-1", True)]
    text = se.render(exps, [], [], "x", [], [], residuals=res)
    assert "### 5. P - C residual (D108" in text
    assert "- XP-1: start book 0 open (last close 2026-10-01), ramped from 2026-10-02" in text
    assert "WARN: running-mean CI excludes 0" in text
    assert "no stored report with a production panel" in se.render(exps, [], [], "x", [], [])


# ---------------------------------------------------------------------------
# 4. A/A before A/B
# ---------------------------------------------------------------------------


def test_aa_before_ab(tmp_path: Path) -> None:
    db, _ = _registry(tmp_path)
    conn = _ro(db)
    rows = se.aa_before_ab(se.experiments(conn))
    conn.close()
    assert [(r["id"], r["aa"], r["ok"]) for r in rows] == [("XP-2", ["XP-1"], True)]
    # an ab started with no A/A on record goes through the owner override (fx.start)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    migrate(conn)
    fx.start(conn, fx.spec("XP-2"))
    rows = se.aa_before_ab(se.experiments(conn))
    assert rows[0]["ok"] is False and rows[0]["aa_override"] is True
    assert "owner aa_override" in se.render([], [], [], "areas", rows, [])


# ---------------------------------------------------------------------------
# CLI, install, skill text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wal", [False, True])
def test_cli_writes_experiments_md(tmp_path: Path, wal: bool) -> None:
    # wal=True: only the main file is copied into RUN_DIR (no -shm/-wal), as with the live DB.
    db, _ = _registry(tmp_path, wal=wal)
    root = tmp_path / "sentinel"
    repo = Repo(root / "repo")
    head = repo.commit({"config/exits.yaml": "a: 1\n"}, "E6.9: x", NOW - _dt.timedelta(days=1))
    (root / "state.json").write_text(json.dumps({"last_reviewed_sha": head}))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "arc-copy.db").write_bytes(db.read_bytes())
    if wal:
        # No -shm can be created beside the copy: python3.9's SQLite hits exactly this on the
        # gate's real copy, so the open must not need one (mode=ro&immutable=1).
        (run_dir / "experiments.md").write_text("")
        (run_dir / "arc-copy.db").chmod(0o444)
        run_dir.chmod(0o555)
        (run_dir / "experiments.md").chmod(0o666)
    r = subprocess.run(
        [sys.executable, str(SCRIPT), str(run_dir)],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "ARC_SENTINEL_ROOT": str(root)},
    )  # fmt: skip
    run_dir.chmod(0o755)
    assert r.returncode == 0, r.stderr
    text = (run_dir / "experiments.md").read_text()
    assert text.startswith("## Experiments integrity")
    assert "XP-2 ab/exits [running]" in text and ": OK" in text
    assert "after A/A XP-1" in text


def test_script_is_stdlib_only_and_parses_under_python39() -> None:
    tree = ast.parse(SCRIPT.read_text(), feature_version=(3, 9))
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(a.name.split(".")[0] in stdlib for a in node.names), ast.dump(node)
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] in stdlib, node.module
        if isinstance(node, ast.Attribute) and node.attr == "UTC":
            raise AssertionError(f"datetime.UTC needs 3.11 (line {node.lineno})")
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "zip":
            assert not node.keywords


def test_install_dry_run_copies_the_lens_script(tmp_path: Path) -> None:
    out = subprocess.run(
        ["bash", str(SENTINEL / "install.sh"), "--dry-run"],
        env={"ARC_SENTINEL_PROFILE_HOME": str(tmp_path / "p"), "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    for f in ("sentinel_experiments.py", "experiment_areas.json"):
        assert f"{tmp_path / 'p'}/scripts/{f}" in out, f
    assert "arc_sentinel.py" not in out  # the gate stays profile-owned
    assert not (tmp_path / "p").exists()


@pytest.mark.parametrize(
    "phrase",
    [
        "8. **Experiments integrity (D44)**",
        "sentinel_experiments.py RUN_DIR",
        "Pre-registration lock",
        "Control changed mid-run",
        "Strategy-lane audit (D86, E34.6)",
        "`NO STUDY OR FIX`",
        "TOUCHES THE STAGE FILE",
        "a version is frozen",
        "Study/Fix line n/n",
        "A/A before A/B",
        "P − C residual (D108, E25.4)",
        "harness/account gap",
        "never PR review threads or comments",
        "Never run `arc experiment` write verbs",
        "🔬 **Experiments**",
    ],
)
def test_skill_documents_lens_8(phrase: str) -> None:
    assert phrase in SKILL.read_text()


def test_skill_drops_the_retired_rule() -> None:
    text = SKILL.read_text()
    assert "`XP-advisory` honesty" not in text and "XP-advisory n/n" not in text
