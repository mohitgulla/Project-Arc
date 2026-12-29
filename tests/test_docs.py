"""The main docs stay short, and no pointer leads to a missing file (E32.6)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
ARCHIVE = DOCS / "archive"
KB = 1000

# PLAN and DECISIONS are read in full by every agent. To make room, shorten; do not raise these.
LIMITS = {"PLAN.md": 12 * KB, "DECISIONS.md": 12 * KB}

CURRENT = [
    REPO / "AGENTS.md",
    *(DOCS / f for f in ("PLAN.md", "DECISIONS.md", "RUNBOOK.md", "LESSONS.md", "RESEARCH.md")),
    DOCS / "OPS.md",
    ARCHIVE / "2026-12" / "README.md",
]

_LINK = re.compile(r"\]\((?!https?://|mailto:|#)([^)#\s]+)(?:#[^)]*)?\)")
# A repo path to a doc, anywhere in a tracked text file: docs/PLAN.md, docs/RESEARCH/studies/x.json
_DOC_PATH = re.compile(r"(?<![\w/.-])docs/[\w./-]+\.(?:md|json|html|csv|png)\b")
# Tests build fake repos with made-up doc names; data and lock files hold no pointers.
_SKIP = ("tests/", "docs/archive/", "docs/RESEARCH/", "config/experiments/", "uv.lock")
# Owned by the reviewers (AGENTS.md): this repo's cards may not edit them.
_REVIEWERS = ("hermes/sentinel/", "hermes/analyst/")
_TEXT = {".py", ".md", ".yaml", ".yml", ".toml", ".sh", ".ts", ".tsx", ".css", ".html", ".sql", ""}


def too_big(sizes: dict[str, int]) -> list[str]:
    return [f"{n}: {sizes[n]} > {cap} bytes" for n, cap in LIMITS.items() if sizes[n] > cap]


def broken_links(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [t for t in _LINK.findall(text) if not (path.parent / t).exists()]


def missing_doc_paths(text: str, root: Path = REPO) -> list[str]:
    return [p for p in _DOC_PATH.findall(text) if not (root / p).exists()]


def _tracked() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, capture_output=True, text=True, check=True
    )
    return [f for f in out.stdout.split("\0") if f]


def test_plan_and_decisions_fit_their_limit() -> None:
    assert too_big({n: (DOCS / n).stat().st_size for n in LIMITS}) == []


def test_the_size_check_fails_one_byte_over() -> None:
    assert too_big(dict(LIMITS)) == []
    for name in LIMITS:
        assert len(too_big({**LIMITS, name: LIMITS[name] + 1})) == 1


@pytest.mark.parametrize("path", CURRENT, ids=lambda p: str(p.relative_to(REPO)))
def test_links_in_the_current_docs_resolve(path: Path) -> None:
    assert broken_links(path) == []


def test_no_tracked_file_points_to_a_missing_doc() -> None:
    bad = {}
    for name in _tracked():
        path = REPO / name
        if name.startswith((*_SKIP, *_REVIEWERS)) or path.suffix not in _TEXT:
            continue
        if path.is_file() and (gone := missing_doc_paths(path.read_text(errors="ignore"))):
            bad[name] = gone
    assert bad == {}


def test_the_link_checks_catch_a_missing_file(tmp_path: Path) -> None:
    (tmp_path / "here.md").write_text("x")
    page = tmp_path / "page.md"
    page.write_text("[a](here.md) [b](gone.md#top) [c](https://example.com/x.md) [d](#top)")
    assert broken_links(page) == ["gone.md"]
    assert missing_doc_paths("see docs/GONE.md and docs/PLAN.md §4.") == ["docs/GONE.md"]


def _ids(text: str) -> list[str]:
    return re.findall(r"\bD\d+[ab]?\b", text)


def test_every_old_decision_is_listed_exactly_once() -> None:
    old = re.findall(r"^\| (D\d+) \|", (ARCHIVE / "2026-12" / "PLAN.md").read_text(), re.M)
    text = (DOCS / "DECISIONS.md").read_text()
    tables, retired = text.split("## Carried over")[1].split("## Retired")
    listed = [i for cell in re.findall(r"^\| (D[^|]+) \|", tables, re.M) for i in _ids(cell)]
    listed += _ids(retired.split("D107 was never")[0])
    # D23 was used for two decisions: D23a and D23b
    assert sorted(i.rstrip("ab") for i in listed) == sorted(i for i in old if i != "D200")


def test_new_decision_ids_are_unique() -> None:
    text = (DOCS / "DECISIONS.md").read_text()
    ids = [i for c in re.findall(r"^\| (D[^|]+) \|", text, re.M) for i in _ids(c)]
    assert len(ids) == len(set(ids))
    assert {f"D{n}" for n in range(200, 216)} <= set(ids)
