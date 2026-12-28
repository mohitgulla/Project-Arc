"""Research command line: ``arc research`` or ``python -m arc.research.cli``.

The second form loads neither the rest of ``arc`` nor the old backtester. Offline: a study
writes under ``--out`` only.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from arc.costs import load_cost_model
from arc.research import two_way
from arc.research.data import StudyRefusedError
from arc.research.report import run_index_study
from arc.research.simulate import read_index_spec
from arc.utils.calendar import now_et

__all__ = ["add_index_args", "add_research_parser", "main", "run_index", "run_research"]


def add_index_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--spec", type=Path, required=True, help="config/index_studies/<name>.yaml")
    p.add_argument("--data-dir", type=Path, default=Path("data"))
    p.add_argument("--out", type=Path, default=Path("data/backtest/index"))
    p.add_argument(
        "--holdout",
        action="store_true",
        help="Read 2024+ entries: once for the whole index track (E30.7 only)",
    )


def _add_commands(p: argparse.ArgumentParser) -> None:
    sub = p.add_subparsers(dest="research_command", required=True)
    add_index_args(
        sub.add_parser("index", help="One fixed-width SPY/QQQ/IWM spread study (E30.2, D146)")
    )
    two_way.add_args(
        sub.add_parser("two-way", help="Counts and detail of the both-directions study (E30.9)")
    )


def add_research_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    _add_commands(sub.add_parser("research", help="Offline index spread studies (E33.1)"))


def run_index(args: argparse.Namespace) -> int:
    try:
        run_dir = run_index_study(
            read_index_spec(args.spec),
            args.data_dir,
            args.out,
            cost=load_cost_model(),
            now=now_et(),
            git_sha=_git_sha(),
            holdout=args.holdout,
        )
    except StudyRefusedError as exc:
        sys.stderr.write(f"arc research index: {exc}\n")
        return 2
    sys.stdout.write(f"report: {run_dir / 'report.md'}\n")
    return 0


def _git_sha() -> str:
    try:
        return subprocess.run(  # noqa: S603 - fixed argv
            ["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def run_research(args: argparse.Namespace) -> int:
    return run_index(args) if args.research_command == "index" else two_way.run(args)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="arc research", description="Offline index spread studies")
    _add_commands(ap)
    return run_research(ap.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
