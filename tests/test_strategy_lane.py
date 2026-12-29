"""E34.6: the strategy-lane CI check, one test per path.

A strategy, exit or cost change needs a committed study with a matching hash, or a ``Fix:``
line. Each test builds a small git repository and runs :func:`main` on it. No network.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from arc.strategies.assumptions import assumption_hashes, content_hash
from arc.strategies.files import load_strategy
from tests.research_log import commit, git

REPO = Path(__file__).resolve().parent.parent
COSTS = "config/costs.yaml"
STAGES = "config/strategy_stages.yaml"
LOG = "docs/RESEARCH/trials.jsonl"
S1 = "config/strategies/s1.v1.yaml"
S2 = "config/strategies/s1.v2.yaml"
APPROVED = {"by": "owner", "at": "2027-01-02T10:00:00-05:00"}


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, mod)
    spec.loader.exec_module(mod)
    return mod


lane = _load("strategy_lane_check", REPO / "scripts" / "strategy_lane_check.py")
CFG = lane.load_lane_config(REPO / "config" / "strategy_lane.yaml")


@pytest.fixture(autouse=True)
def _not_under_github_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """The covered files of this repository on ``main``, with an empty trial log."""
    root = tmp_path / "r"
    config = ("config/strategy_lane.yaml", STAGES, "config/exits.yaml", "config/rules.yaml")
    for rel in (*config, *CFG.study_paths, S1, "arc/exits/policy.py"):
        _write(root, rel, (REPO / rel).read_text())
    stages = yaml.safe_load((root / STAGES).read_text())
    _write(root, STAGES, {"strategies": {"s1.v1": stages["strategies"]["s1.v1"]}})
    _write(root, LOG, "")
    git(root, "init", "-q", "-b", "main")
    commit(root)
    git(root, "checkout", "-qb", "pr")
    return root


def _write(root: Path, rel: str, data: Any) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data if isinstance(data, str) else yaml.safe_dump(data))


def _edit(root: Path, rel: str, old: str, new: str) -> None:
    text = (root / rel).read_text()
    assert old in text
    _write(root, rel, text.replace(old, new))


def _new_version(root: Path) -> str:
    """Add s1.v2 with another delta; returns its hash."""
    _write(root, S2, (root / S1).read_text())
    _edit(root, S2, "version: 1\n", "version: 2\n")
    _edit(root, S2, "short_delta: 0.16", "short_delta: 0.20")
    return load_strategy(root / S2).hash


def _log(root: Path, study: str, strategy_hash: str | None, *, result: bool) -> None:
    """Append a study to the trial log, as ``arc research index`` does."""
    shared = {"study": study, "spec_hash": f"spec-{study}", "data_years": "dev"}
    shared |= {"at": "2026-12-28T18:00:00-05:00", "git_sha": "abc"}
    cell = {**shared, "kind": "cell", "cell": "SPY:x", "version": study, "corrected_for": 1}
    cell |= {"start": "2020-01-01", "end": "2023-12-29", "read": "x", "source": "x"}
    cell |= {"strategy_hash": strategy_hash}
    lines = [cell]
    if result:
        done = {**shared, "kind": "result", "inputs_sha256": "x", "result_sha256": "x"}
        lines.append({**done, "result_file": "x", "assumptions": assumption_hashes(root)})
    with (root / LOG).open("a") as fh:
        fh.writelines(json.dumps(x) + "\n" for x in lines)


def _promote(root: Path, label: str = "s1.v1", stage: str = "paper", **extra: Any) -> None:
    doc = yaml.safe_load((root / STAGES).read_text())
    account = {"paper": "alpaca-paper", "live": "robinhood"}[stage]
    limits = {"account_usd": 5000, "max_loss_per_trade_usd": 500, "max_open": 1}
    line = {"stage": stage, "account": account, "limits": limits, "approval": APPROVED, **extra}
    doc["strategies"].setdefault(label, {}).update(line)
    _write(root, STAGES, doc)


@pytest.fixture
def run(repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Any:
    def go(body: str = "") -> tuple[int, str]:
        commit(repo, merged=False)
        text = tmp_path / "body.md"
        text.write_text(body)
        args = ["--base", "main", "--head", "pr", "--body-file", str(text), "--repo", str(repo)]
        code = lane.main(args)
        got = capsys.readouterr()
        return code, got.out + got.err

    return go


# --- strategy files ---------------------------------------------------------------------------


def test_other_files_need_nothing(repo: Path, run: Any) -> None:
    _write(repo, "docs/x.md", "hi\n")
    assert run() == (0, "strategy-lane: PASS (no strategy, exit or cost file touched)\n")


def test_a_new_version_without_a_study_fails(repo: Path, run: Any) -> None:
    _new_version(repo)
    code, out = run("XP-advisory: none")
    assert code == 1 and "no named study is registered" in out and "`Study: s1-v2`" in out


def test_a_new_shadow_version_may_name_a_study_without_a_result(repo: Path, run: Any) -> None:
    _log(repo, "s1-v2", _new_version(repo), result=False)
    assert run("Summary\n\n- **Study:** `s1-v2`\n")[0] == 0


def test_the_study_must_have_the_same_hash(repo: Path, run: Any) -> None:
    _new_version(repo)
    _log(repo, "s1-v2", load_strategy(repo / S1).hash, result=True)
    code, out = run("Study: s1-v2")
    assert code == 1 and "registered with hash" in out


def test_an_unknown_study_fails(repo: Path, run: Any) -> None:
    _log(repo, "s1-v2", _new_version(repo), result=False)
    code, out = run("Study: s1-v2, nope")
    assert code == 1 and "nope is not in docs/RESEARCH/trials.jsonl" in out


def test_a_new_version_may_be_a_fix(repo: Path, run: Any) -> None:
    _new_version(repo)
    code, out = run("Fix: the delta was mistyped")
    assert code == 0 and "note: Fix: the delta was mistyped" in out


@pytest.mark.parametrize("line", ["Fix:", "Fix: none", "Fix: <reason>", "Fix: n/a", "a Fix: x"])
def test_a_fix_needs_a_reason(repo: Path, run: Any, line: str) -> None:
    _new_version(repo)
    assert run(line)[0] == 1


def test_an_existing_version_may_never_change(repo: Path, run: Any) -> None:
    _edit(repo, S1, "short_delta: 0.16", "short_delta: 0.20")
    _log(repo, "s1-v1", load_strategy(repo / S1).hash, result=True)
    code, out = run("Study: s1-v1\nFix: x is wrong")
    assert code == 1 and "s1.v1 is frozen" in out and "s1.v2.yaml" in out


def test_a_comment_in_an_existing_version_is_fine(repo: Path, run: Any) -> None:
    _edit(repo, S1, "# S1:", "# Strategy S1:")
    assert run()[0] == 0


def test_a_removed_or_renamed_version_fails(repo: Path, run: Any) -> None:
    git(repo, "mv", S1, "config/strategies/s9.v1.yaml")
    code, out = run("Fix: rename it")
    assert code == 1 and f"{S1}: keep the file" in out and "does not load" in out


# --- the stage file ---------------------------------------------------------------------------


def test_a_promotion_needs_a_result(repo: Path, run: Any) -> None:
    _promote(repo)
    _log(repo, "s1-v1", load_strategy(repo / S1).hash, result=False)
    code, out = run("Study: s1-v1\nFix: owner said so")
    assert code == 1 and "stage paper needs" in out


@pytest.mark.parametrize("stage", ["paper", "live"])
def test_a_promotion_with_a_result_passes(repo: Path, run: Any, stage: str) -> None:
    _promote(repo, stage=stage)
    _log(repo, "s1-v1", load_strategy(repo / S1).hash, result=True)
    assert run("Study: s1-v1")[0] == 0
    code, _ = run("no line")
    assert code == 1


def test_a_promotion_needs_a_result_on_todays_costs(repo: Path, run: Any) -> None:
    _log(repo, "s1-v1", load_strategy(repo / S1).hash, result=True)
    _edit(repo, "arc/costs.py", '"""', '"""New. ')
    _promote(repo)
    code, out = run("Study: s1-v1\nFix: a rounding bug")
    assert code == 1 and "today's cost and rule files" in out


def test_a_version_may_not_start_above_shadow_untested(repo: Path, run: Any) -> None:
    digest = _new_version(repo)
    _promote(repo, "s1.v2", hash=digest)
    _log(repo, "s1-v2", digest, result=False)
    code, out = run("Study: s1-v2")
    assert code == 1 and "s1.v2: stage paper" in out


def test_a_registered_hash_may_not_change(repo: Path, run: Any) -> None:
    doc = yaml.safe_load((repo / STAGES).read_text())
    doc["strategies"]["s1.v1"]["hash"] = "0" * 64
    _write(repo, STAGES, doc)
    code, out = run("Fix: typo in the hash")
    assert code == 1 and "registered hash may not change" in out


def test_limits_and_demotions_need_no_study(repo: Path, run: Any) -> None:
    _promote(repo)
    commit(repo)
    git(repo, "branch", "-f", "main", "pr")
    doc = yaml.safe_load((repo / STAGES).read_text())
    doc["strategies"]["s1.v1"].update(stage="shadow", account="none", approval=None)
    _write(repo, STAGES, doc)
    assert run()[0] == 0


# --- costs, rules and old exits ---------------------------------------------------------------


@pytest.mark.parametrize("path", CFG.study_paths)
def test_a_cost_or_rule_change_needs_a_study_that_ran_with_it(
    repo: Path, run: Any, path: str
) -> None:
    if path.endswith(".yaml"):
        doc = yaml.safe_load((repo / path).read_text())
        _write(repo, path, {**doc, "extra": 1})
    else:
        _write(repo, path, (repo / path).read_text() + "\nX = 1\n")
    code, out = run()
    assert code == 1 and f"{path}: no named study" in out
    _log(repo, "again", None, result=True)
    assert run("Study: again")[0] == 0


def test_an_old_result_does_not_cover_a_new_cost(repo: Path, run: Any) -> None:
    _log(repo, "before", None, result=True)
    _write(repo, COSTS, {**yaml.safe_load((repo / COSTS).read_text()), "extra": 1})
    assert run("Study: before")[0] == 1
    assert run("Fix: the OCC fee changed on 2027-01-01")[0] == 0


def test_a_comment_in_the_cost_file_is_fine(repo: Path, run: Any) -> None:
    _write(repo, COSTS, "# hello\n" + (repo / COSTS).read_text())
    assert run()[0] == 0


@pytest.mark.parametrize("path", ["arc/exits/policy.py", "config/exits.yaml", "config/rules.yaml"])
def test_old_exit_rules_take_only_a_fix(repo: Path, run: Any, path: str) -> None:
    _write(repo, path, (repo / path).read_text() + "\n# x\n")
    _log(repo, "again", None, result=True)
    code, out = run("Study: again")
    assert code == 1 and f"{path}: no study runs this" in out
    assert run("Fix: a stop was skipped")[0] == 0


# --- the script and its config ----------------------------------------------------------------


def test_github_gets_one_error_per_problem(
    repo: Path, run: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _new_version(repo)
    code, out = run()
    assert code == 1 and out.count("::error title=strategy-lane::") == 1
    assert "FAIL" in summary.read_text()


def test_a_broken_config_or_log_is_a_config_error(repo: Path, run: Any) -> None:
    _write(repo, LOG, '{"kind": "cell"}\n')
    _new_version(repo)
    assert run()[0] == 2
    _write(repo, "config/strategy_lane.yaml", {"strategy_paths": ["a"], "bogus": 1})
    code, out = run()
    assert code == 2 and "needs exactly the keys" in out


def test_every_configured_path_exists() -> None:
    assert all((REPO / p).is_file() for p in (*CFG.study_paths, CFG.stages_file))
    for glob in (*CFG.strategy_paths, CFG.strategy_files, *CFG.fix_only_paths):
        assert any(REPO.glob(glob)), f"{glob} matches nothing in the repo"


def test_sentinel_still_reads_its_field() -> None:
    """hermes/sentinel is reviewer-owned: it must keep working on the new config file."""
    path = REPO / "hermes" / "sentinel" / "sentinel_experiments.py"
    globs, source = _load("sentinel_experiments_lane", path).strategy_globs(REPO, {})
    assert (tuple(globs), source) == (CFG.strategy_paths, "config/strategy_lane.yaml")


def test_yaml_hashes_ignore_comments_and_code_hashes_do_not() -> None:
    assert content_hash("a.yaml", b"b: 1\na: 2\n") == content_hash("a.yaml", b"# x\na: 2\nb: 1\n")
    assert content_hash("a.yaml", b"a: 1\n") != content_hash("a.yaml", b"a: 2\n")
    assert content_hash("a.py", b"a = 1\n") != content_hash("a.py", b"a = 1  # x\n")


def test_ci_runs_the_check_on_pull_requests() -> None:
    ci = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text())
    job = ci["jobs"]["strategy-lane"]
    assert job["if"] == "github.event_name == 'pull_request'"
    run = " ".join(str(s.get("run", "")) for s in job["steps"])
    assert "scripts/strategy_lane_check.py" in run and "gh pr view" in run
    checkout = job["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0  # the merge base must be reachable
