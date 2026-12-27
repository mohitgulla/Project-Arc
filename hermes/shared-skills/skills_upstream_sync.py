"""Vendored third-party skills vs their upstream repos (PLAN D42). Run by the Arc Sentinel, not a cron.

Manifest: ~/.hermes/scripts/state/skills_upstream.json (pinned upstream SHAs, items, watches, tools).

  skills_upstream_sync.py --check
      Read-only (the Sentinel's pre-run gate calls this). For each upstream whose HEAD moved: rebuild
      every item with the same transform used when it was first vendored, rescan it with Hermes
      skills_guard, and print UPDATE / HOLD (a scan rule id not yet reviewed) / REVIEW (a `watch` file
      changed, e.g. upstream TDD that we merged by hand) lines plus outdated host CLIs. Writes nothing.
      Prints "skills: all vendored skills match upstream pins" when there is nothing to do.

  skills_upstream_sync.py --apply --repo-dir <Project-Arc worktree>
      Run by the kanban worker on the Sentinel's sync card. Applies every non-HOLD update to
      ~/.hermes/skills (backups in the state dir), writes the reviewer copies into
      <repo-dir>/hermes/shared-skills/ and bumps the pins in its README, advances the manifest pins,
      snapshots watch files, and upgrades host CLIs. The card's PR then goes through the normal
      review; the reviewer profiles change only after merge + install.sh.
"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path.home()
HERMES = HOME / ".hermes"
SKILLS = HERMES / "skills"
STATE_DIR = HERMES / "scripts" / "state"
MANIFEST = STATE_DIR / "skills_upstream.json"
BACKUPS = STATE_DIR / "skills_upstream_backups"
ARC_REPO = HOME / "GitHub" / "Project-Arc"
ARC_SHARED = "hermes/shared-skills"
REF_LINK = re.compile(r"(?:\.\./)+references/([a-z0-9-]+\.md)")


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 300, check: bool = True) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "VIRTUAL_ENV"))}
    tools = sorted((HERMES / "tools").glob("uv-*")) + sorted((HERMES / "tools").glob("node-*/bin"))
    env["PATH"] = os.pathsep.join([str(p) for p in tools] + [str(HOME / ".local/bin"), env.get("PATH", "")])
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:3])}… exit {r.returncode}: {(r.stderr or r.stdout)[-400:]}")
    return r.stdout.strip()


def remote_head(repo: str) -> str:
    return run(["git", "ls-remote", f"https://github.com/{repo}.git", "HEAD"]).split()[0]


def clone(repo: str, sha: str, dest: Path) -> Path:
    run(["git", "init", "-q", str(dest)])
    run(["git", "fetch", "-q", "--depth", "1", f"https://github.com/{repo}.git", sha], cwd=dest, timeout=600)
    run(["git", "checkout", "-q", "FETCH_HEAD"], cwd=dest)
    return dest


def tree_hash(path: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in path.rglob("*") if p.is_file()):
        h.update(str(f.relative_to(path)).encode())
        h.update(f.read_bytes())
    return h.hexdigest()


# ---------- transforms (must match how each item was first vendored) ----------

def build_refs(src_root: Path, item: dict, out: Path) -> None:
    """agent-skills: copy the skill, vendor `../../references/x.md` into the skill's own references/."""
    shutil.copytree(src_root / item["path"], out)
    needed: set[str] = set()
    for f in out.rglob("*.md"):
        text = f.read_text()
        refs = REF_LINK.findall(text)
        if refs:
            needed |= set(refs)
            prefix = "references/" if f.parent == out else ""
            f.write_text(REF_LINK.sub(lambda m: prefix + m.group(1), text))
    for name in needed:
        (out / "references").mkdir(exist_ok=True)
        if not (out / "references" / name).exists():
            shutil.copy(src_root / "references" / name, out / "references" / name)


def build_agent_reach(src_root: Path, item: dict, out: Path) -> None:
    """agent-reach: English SKILL_en.md, narrowed description so it doesn't override web tools."""
    src = src_root / item["path"]
    out.mkdir(parents=True)
    shutil.copytree(src / "references", out / "references")
    text = (src / "SKILL_en.md").read_text()
    desc = ('description: "Use when Hermes web tools can\'t reach a source: Exa search, Reddit, X, '
            'YouTube subtitles, RSS, GitHub."\nmetadata:\n  homepage: https://github.com/Panniantong/Agent-Reach\n'
            f'  local_note: "Vendored from Panniantong/agent-reach (SKILL_en.md). Description narrowed so it '
            'complements web_search/web_extract instead of overriding them."\n---')
    text = re.sub(r"^description: >.*?^---", desc, text, count=1, flags=re.S | re.M)
    text = text.replace("5. **Watch versions for the user**", "5. **Version check (optional)**")
    text = text.replace("**Never create files in the agent workspace.** Use `/tmp/`",
                        "**Never create files in the agent workspace.** Use `$TMPDIR`")
    (out / "SKILL.md").write_text(text)


def build_plain(src_root: Path, item: dict, out: Path) -> None:
    shutil.copytree(src_root / item["path"], out)


TRANSFORMS = {"refs": build_refs, "agent_reach": build_agent_reach, "plain": build_plain}


def scan(path: Path) -> tuple[str, list[str]]:
    """Hermes skills_guard verdict + 'rule@file:line' list. ('unavailable', []) if the guard can't load."""
    sys.path.insert(0, str(HERMES / "hermes-agent"))
    try:
        from tools.skills_guard import scan_skill  # type: ignore
    except Exception as e:  # pragma: no cover - environment dependent
        return "unavailable", [f"skills_guard import failed: {e}"]
    res = scan_skill(path, source="community")
    return res.verdict, [f"{f.pattern_id}@{f.file}:{f.line}" for f in res.findings]


def finding_rules(findings: list[str]) -> set[str]:
    return {f.split("@", 1)[0] for f in findings}


# ---------- main ----------

def sync(dry: bool, repo_dir: Path | None = None) -> list[str]:
    m = json.loads(MANIFEST.read_text())
    report: list[str] = []
    repo_updates: dict[str, Path] = {}  # name -> rebuilt dir, for the Project-Arc PR
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    with tempfile.TemporaryDirectory(prefix="skills-sync-", dir=os.environ.get("TMPDIR")) as tmp:
        tmpd = Path(tmp)
        for src_name, src in m["sources"].items():
            head = remote_head(src["repo"])
            if head == src["sha"]:
                continue
            root = clone(src["repo"], head, tmpd / src_name)
            moved = run(["git", "log", "--oneline", "-1"], cwd=root)
            report.append(f"*{src['repo']}* {src['sha'][:7]} → {head[:7]} ({moved[8:70]})")
            all_ok = True
            for item in [i for i in m["items"] if i["source"] == src_name]:
                out = tmpd / "build" / item["name"]
                try:
                    TRANSFORMS[item.get("transform", "plain")](root, item, out)
                except Exception as e:
                    all_ok = False
                    report.append(f"  • HOLD `{item['name']}`: rebuild failed ({e})")
                    continue
                dest = SKILLS / item["dest"]
                if dest.exists() and tree_hash(dest) == tree_hash(out):
                    continue
                verdict, findings = scan(out)
                extra = finding_rules(findings) - set(item.get("accepted", []))
                if verdict != "safe" and extra:
                    all_ok = False
                    report.append(f"  • HOLD `{item['name']}`: scan {verdict}, unreviewed findings "
                                  f"{', '.join(f for f in findings if f.split('@')[0] in extra)[:400]}")
                    continue
                if not dry:
                    if dest.exists():
                        BACKUPS.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(dest), BACKUPS / f"{item['name']}-{stamp}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(out, dest)
                report.append(f"  • {'UPDATE' if dry else 'updated'} `{item['name']}` (scan {verdict})"
                              + (" [also reviewer copy in hermes/shared-skills]" if item.get("repo_copy") else ""))
                if item.get("repo_copy"):
                    repo_updates[item["name"]] = out
            for w in [w for w in m.get("watch", []) if w["source"] == src_name]:
                f = root / w["path"]
                new = f.read_text() if f.exists() else ""
                new_hash = hashlib.sha256(new.encode()).hexdigest()
                if new_hash != w.get("hash"):
                    old = w.get("snapshot", "")
                    diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0))
                    report.append(f"  • REVIEW `{w['path']}` changed upstream ({len(diff)} diff lines). "
                                  f"{w['note']}")
                    if not dry:
                        w["hash"], w["snapshot"] = new_hash, new
            if all_ok and not dry:
                src["sha"] = head
            elif not all_ok:
                report.append(f"  pin for {src['repo']} stays at {src['sha'][:7]} until the HOLDs are cleared")
            if all_ok and "tool" in src:
                report.extend(upgrade_tool(src["tool"], dry))
        if repo_updates and not dry:
            report.append(write_repo_copies(repo_updates, m, repo_dir))
    report.extend(upgrade_npm(m.get("npm_tools", []), dry))
    if not dry:
        MANIFEST.write_text(json.dumps(m, indent=2) + "\n")
    return report


def upgrade_tool(tool: dict, dry: bool) -> list[str]:
    if dry:
        return [f"  • tool `{tool['name']}` will be reinstalled on --apply"]
    try:
        run(["uv", "tool", "install", "--force", "--reinstall", tool["spec"]], timeout=600)
        return [f"  • reinstalled tool `{tool['name']}` ({run([tool['name'], '--version'], check=False)})"]
    except Exception as e:
        return [f"  • tool `{tool['name']}` reinstall FAILED: {e}"]


def upgrade_npm(pkgs: list[str], dry: bool) -> list[str]:
    out: list[str] = []
    raw = run(["npm", "outdated", "-g", "--json", *pkgs], check=False) or "{}"
    for name, info in json.loads(raw).items():
        line = f"npm `{name}` {info.get('current')} → {info.get('latest')}"
        if not dry:
            run(["npm", "install", "-g", f"{name}@{info.get('latest')}"], timeout=600)
        out.append(("OUTDATED " if dry else "upgraded ") + line)
    try:
        run(["uv", "tool", "upgrade", "yt-dlp"], timeout=600) if not dry else None
    except Exception as e:
        out.append(f"uv tool upgrade yt-dlp FAILED: {e}")
    return out


def write_repo_copies(updates: dict[str, Path], m: dict, repo_dir: Path | None) -> str:
    names = ", ".join(sorted(updates))
    if repo_dir is None:
        return f"  • NOT written to Project-Arc (no --repo-dir): {names}"
    for name, built in updates.items():
        target = repo_dir / ARC_SHARED / name
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(built, target)
    readme = repo_dir / ARC_SHARED / "README.md"
    if readme.exists():
        text = readme.read_text()
        for src in m["sources"].values():
            text = re.sub(rf"{re.escape(src['repo'])}@[0-9a-f]{{7}}", f"{src['repo']}@{src['sha'][:7]}", text)
        readme.write_text(text)
    return f"  • wrote {repo_dir / ARC_SHARED}/{{{names}}} (commit them on the card branch)"


def main(argv: list[str]) -> int:
    if "--check" in argv:
        dry, repo_dir = True, None
    elif "--apply" in argv:
        dry = False
        repo_dir = Path(argv[argv.index("--repo-dir") + 1]).resolve() if "--repo-dir" in argv else None
        if repo_dir is None or not (repo_dir / ARC_SHARED).is_dir():
            print(f"--apply needs --repo-dir <Project-Arc worktree containing {ARC_SHARED}/>")
            return 64
    else:
        print(__doc__)
        return 64
    try:
        report = sync(dry, repo_dir)
    except Exception as e:
        print(f"skills: upstream check failed: {e}")
        return 1
    print("\n".join(report) if report else "skills: all vendored skills match upstream pins")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
