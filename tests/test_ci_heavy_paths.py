"""D144, D145: when CI runs `heavy` and `audit`, and that skipping them can't hide a failure."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import ci_heavy_paths as chp

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def jobs() -> dict[str, Any]:
    return yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())["jobs"]


@pytest.mark.parametrize(
    "path",
    [
        "arc/backtest/sim.py",
        "arc/costs.py",
        "arc/research/quotes.py",
        "arc/pricing/bs.py",
        "arc/gate/rules.py",
        "config/ranking.yaml",
        "config/experiments/backtest/e75a_c_ev_cost.yaml",
        "tests/test_backtest_sim.py",
        "uv.lock",
        ".github/workflows/ci.yml",
    ],
)
def test_relevant_paths_need_the_heavy_tests(path: str) -> None:
    assert chp.matching(["README.md", path]) == [path]


def test_unrelated_paths_do_not() -> None:
    assert not chp.matching(
        ["docs/PLAN.md", "web/src/App.tsx", "arc/slack/client.py", "arc/broker/robinhood/broker.py"]
        + ["config/experiments/live/verdicts/XP-3.yaml", "tests/fixtures/robinhood/quotes.json"]
    )


def test_heavy_test_files_and_the_test_modules_they_import_trigger_the_run() -> None:
    marker = "@pytest.mark." + "heavy"
    todo = [p for p in (REPO / "tests").glob("*.py") if marker in p.read_text()]
    assert todo
    seen: set[Path] = set()
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        seen.add(p)
        mods = re.findall(r"^\s*(?:from|import) tests\.(\w+)", p.read_text(), re.M)
        mods += re.findall(r"^\s*from tests import (\w+)", p.read_text(), re.M)
        todo += [REPO / "tests" / f"{m}.py" for m in mods]
    files = sorted(str(p.relative_to(REPO)) for p in seen)
    assert [f for f in files if not chp.matching([f])] == []


def _git(repo: Path, *args: str) -> str:
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    cmd = ["git", *ident, *args]
    return subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_main_reads_the_diff_and_fails_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def commit(path: str) -> str:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(path)
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-qm", path)
        return _git(tmp_path, "rev-parse", "HEAD")

    def answer(base: str, head: str) -> str:
        assert chp.main(["--base", base, "--head", head]) == 0
        return capsys.readouterr().out

    _git(tmp_path, "init", "-q")
    a, b, c = commit("README.md"), commit("docs/x.md"), commit("arc/exits/model.py")
    _git(tmp_path, "mv", "arc/exits/model.py", "docs/model.md")
    _git(tmp_path, "commit", "-qm", "move out")
    d = _git(tmp_path, "rev-parse", "HEAD")
    monkeypatch.chdir(tmp_path)
    assert answer(a, b) == "heavy=false\naudit=false\n"
    assert answer(a, c) == "heavy=true\naudit=false\n"
    assert answer(c, d) == "heavy=true\naudit=false\n"  # moved out of a relevant path
    for base in ("", chp.NO_COMMIT, "deadbeef"):  # nightly, first push, unknown commit
        assert answer(base, d) == "heavy=true\naudit=true\n"
    e = commit("uv.lock")
    assert answer(d, e) == "heavy=true\naudit=true\n"


def _check(jobs: dict[str, Any], results: str, heavy: str, audit: str) -> int:
    script = jobs["check"]["steps"][0]["run"]
    env = {"PATH": "/usr/bin:/bin", "RESULTS": results, "HEAVY": heavy, "AUDIT": audit}
    # GitHub runs `run:` steps with `bash -e`.
    return subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True).returncode


def test_check_accepts_a_skipped_job_only_when_not_needed(jobs: dict[str, Any]) -> None:
    ok = "success success success success success"
    ran, skipped = "success true", "skipped false"
    for heavy in (ran, skipped):
        for audit in (ran, skipped):
            assert _check(jobs, ok, heavy, audit) == 0
    for bad in ("skipped true", "skipped ", "failure true", "cancelled true", " "):
        assert _check(jobs, ok, bad, ran) != 0
        assert _check(jobs, ok, ran, bad) != 0
    assert _check(jobs, ok.replace("success", "failure", 1), skipped, skipped) != 0


def test_shard_counts_match_the_matrix(jobs: dict[str, Any]) -> None:
    for name in ("tests", "heavy"):
        shards = jobs[name]["strategy"]["matrix"]["shard"]
        assert shards == list(range(1, len(shards) + 1))
        assert jobs[name]["env"]["ARC_TEST_SHARD"].endswith(f"}}}}/{len(shards)}")


def test_check_waits_for_every_part(jobs: dict[str, Any]) -> None:
    needs = set(jobs["check"]["needs"])
    assert needs == {"static", "tests", "gate", "slow", "audit", "changes", "heavy"}
    env = str(jobs["check"]["steps"][0]["env"])
    assert all(f"needs.{n}.result" in env for n in needs)
