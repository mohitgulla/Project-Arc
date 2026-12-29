"""Research command line: ``arc research`` or ``python -m arc.research.cli``.

The second form loads neither the rest of ``arc`` nor the old backtester. Offline: a study
writes under ``--out``, and one line per version to the trial log (``docs/RESEARCH``).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from arc.costs import load_cost_model
from arc.research import indicators, two_way
from arc.research.data import StudyRefusedError
from arc.research.report import expected_best, register_index_study, run_index_study
from arc.research.trials import MAX_VALIDATION_STRATEGIES, TrialCell, TrialLog
from arc.utils.calendar import now_et

__all__ = ["add_index_args", "add_research_parser", "main", "run_index", "run_research"]


def add_index_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--spec",
        type=Path,
        required=True,
        help="config/index_studies/<name>.yaml, or a strategy: config/strategies/<id>.v<n>.yaml",
    )
    p.add_argument("--data-dir", type=Path, default=Path("data"))
    p.add_argument("--out", type=Path, default=Path("data/backtest/index"))
    sealed = p.add_mutually_exclusive_group()
    sealed.add_argument(
        "--register-only",
        action="store_true",
        help="Count the study in the trial log without running it (E34.6)",
    )
    sealed.add_argument(
        "--validation",
        action="store_true",
        help="Read 2010-2019 entries: once per strategy, three strategies at most (D200)",
    )
    sealed.add_argument(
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
    indicators.add_args(
        sub.add_parser("indicators", help="The tracked chart indicators, a description (E33.8)")
    )
    sub.add_parser("trials", help="How many versions were looked at, and by which study (E33.2)")


def add_research_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    _add_commands(sub.add_parser("research", help="Offline index spread studies (E33.1)"))


def run_index(args: argparse.Namespace) -> int:
    try:
        if args.register_only:
            total = register_index_study(args.spec, now=now_et(), trials=TrialLog.default())
            sys.stdout.write(f"registered, not run. Versions counted: {total}\n")
            sys.stdout.write("Commit docs/RESEARCH/trials.jsonl.\n")
            return 0
        run_dir = run_index_study(
            args.spec,
            args.data_dir,
            args.out,
            cost=load_cost_model(),
            now=now_et(),
            trials=TrialLog.default(),
            years="holdout" if args.holdout else "validation" if args.validation else "dev",
        )
    except StudyRefusedError as exc:
        sys.stderr.write(f"arc research index: {exc}\n")
        return 2
    sys.stdout.write(f"report: {run_dir / 'report.md'}\n")
    sys.stdout.write("Commit docs/RESEARCH/trials.jsonl with the report.\n")
    return 0


def show_trials() -> int:
    trials = TrialLog.default().read()
    studies: dict[tuple[str, str], list[TrialCell]] = {}
    for c in trials.cells:
        studies.setdefault((c.study, c.data_years), []).append(c)
    sys.stdout.write(f"{'study':<24} {'years':<11} {'cells':>5} {'new':>5} {'total':>6}\n")
    so_far: list[TrialCell] = []
    for (study, years), cells in studies.items():
        before = trials.count(so_far)
        so_far += cells
        total = trials.count(so_far)
        sys.stdout.write(
            f"{study:<24} {years:<11} {len(cells):>5} {total - before:>5} {total:>6}\n"
        )
    used = trials.validation_strategies()
    sys.stdout.write(
        f"\nVersions counted: {trials.total}. Best expected from luck alone: "
        f"{expected_best(trials.total):.2f} standard errors above zero.\n"
        f"2010-2019 reads used: {len(used)} of {MAX_VALIDATION_STRATEGIES}"
        f"{' (' + ', '.join(used) + ')' if used else ''}.\n"
    )
    return 0


def run_research(args: argparse.Namespace) -> int:
    if args.research_command == "index":
        return run_index(args)
    if args.research_command == "indicators":
        return indicators.run(args)
    return show_trials() if args.research_command == "trials" else two_way.run(args)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="arc research", description="Offline index spread studies")
    _add_commands(ap)
    return run_research(ap.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
