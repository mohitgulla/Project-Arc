"""``arc backtest`` CLI: run the baseline + D4 report on cached EOD history."""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from arc.backtest.costs import load_cost_model
from arc.backtest.report import DEFAULT_R, closes_for, label_closes_for, run_report
from arc.data.history.store import ParquetHistoryStore

if TYPE_CHECKING:
    import argparse

    from arc.models import StructureKind


def _date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def add_backtest_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("backtest", help="Cost-aware baseline + D4 backtest report (offline)")
    p.add_argument("--tickers", default="SPY", help="Comma-separated underlyings")
    p.add_argument("--start", type=_date, default=None, help="First entry session (required)")
    p.add_argument("--end", type=_date, default=None, help="Last entry session (required)")
    p.add_argument("--provider", default="alpaca", help="History provider partition")
    p.add_argument("--data-dir", type=Path, default=Path("data"))
    p.add_argument("--out", type=Path, default=Path("data/backtest"))
    p.add_argument(
        "--slippage", type=float, default=None, help="x in mid ± x·spread (default: costs.yaml)"
    )
    p.add_argument(
        "--fee",
        type=float,
        default=None,
        help="Commission $ per contract per side (default: config/costs.yaml)",
    )
    p.add_argument("--spread-pct", type=float, default=None, help="Est. spread / mid (no quote)")
    p.add_argument("--spread-min", type=float, default=None, help="Est. spread floor $/share")
    p.add_argument("--rate", type=float, default=DEFAULT_R, help="Flat risk-free rate")
    p.add_argument("--train-months", type=int, default=6)
    p.add_argument("--test-months", type=int, default=2)
    p.add_argument("--no-sensitivity", action="store_true")
    p.add_argument(
        "--offline", action="store_true", help="Use cached underlying closes only (no Alpaca)"
    )
    p.add_argument(
        "--exit-policy",
        choices=["hold_to_expiry", "policy", "d19_rules"],
        default="hold_to_expiry",
        help="hold_to_expiry (default) or policy / d19_rules (same thing) = config/exits.yaml "
        "rules (E2.4, D19, D23)",
    )
    p.add_argument(
        "--regime-model",
        choices=["v1", "v2"],
        default="v1",
        help="E17.3: trend/vol labels for the by-regime tables (default v1)",
    )
    p.add_argument(
        "--label-history-days",
        type=int,
        default=0,
        help="E17.3: label regimes on raw closes from this many days before --start "
        "(0 = the trading closes)",
    )
    p.add_argument(
        "--label-adjusted",
        action="store_true",
        help="E17.3: with --label-history-days, label on split-adjusted closes",
    )
    bs = p.add_subparsers(dest="backtest_command", required=False)
    rk = bs.add_parser(
        "rank",
        help="E7.5 ranking backtest: every ranker per account profile (config/ranking.yaml)",
    )
    rk.add_argument(
        "--profile",
        action="append",
        choices=["margin", "cash_debit", "cash_long_only"],
        help="Account profile (repeatable; default: margin and cash_debit)",
    )
    rk.add_argument(
        "--rankers",
        default=None,
        help="Comma-separated rankers (default: config/ranking.yaml); the incumbent always runs",
    )
    rk.add_argument("--from", dest="start", type=_date, required=True, help="First entry session")
    rk.add_argument("--to", dest="end", type=_date, required=True, help="Last entry session")
    rk.add_argument("--tickers", default=None, help="Comma-separated (default: ranking.yaml)")
    rk.add_argument("--provider", default="alpaca", help="History provider partition")
    rk.add_argument("--data-dir", type=Path, default=Path("data"))
    rk.add_argument("--out", type=Path, default=Path("data/backtest/rank"))
    rk.add_argument("--config", type=Path, default=None, help="Ranking config file")
    rk.add_argument(
        "--experiment",
        type=Path,
        action="append",
        default=[],
        help="E7.5a: partial ranking file deep-merged over --config (repeatable), "
        "e.g. config/experiments/backtest/e75a_regime_menu.yaml",
    )
    rk.add_argument(
        "--slippage-from-scorecard",
        type=Path,
        default=None,
        metavar="DB",
        help="E7.5a: use the realised entry slippage per structure kind measured by the "
        "E7.3 scorecard in this audit DB (opened read-only) for the base run",
    )
    rk.add_argument(
        "--scorecard-days",
        type=int,
        default=90,
        help="Scorecard window for --slippage-from-scorecard, days back from now",
    )
    rk.add_argument(
        "--scorecard-min-fills",
        type=int,
        default=5,
        help="Fills a structure kind needs before its measured slippage is used",
    )
    rk.add_argument(
        "--entry-filter",
        choices=["none", "anti_chase", "anti_chase_vwap"],
        default=None,
        help="E16.3: override backtest.entry_filter (default: config/ranking.yaml, none). "
        "A filter needs split-adjusted daily OHLC (cached in <data-dir>/underlying_ohlc/, "
        "fetched from Alpaca unless --offline)",
    )
    rk.add_argument(
        "--max-be-atr",
        type=float,
        default=None,
        help="E16.5: override backtest.max_be_atr (default: config/ranking.yaml, off): drop "
        "debit candidates whose directional breakeven is > this many ATR14 x sqrt(DTE) "
        "from the close. Needs the same split-adjusted daily OHLC as --entry-filter",
    )
    rk.add_argument("--workers", type=int, default=1, help="Parallel ticker processes")
    rk.add_argument(
        "--regime-model",
        choices=["v1", "v2"],
        default=None,
        help="E17.3: override backtest.regime_model (labels for the stance menu, the "
        "sub-periods and trade rows; default: config/ranking.yaml, v1)",
    )
    rk.add_argument(
        "--label-history-days",
        type=int,
        default=0,
        help="E17.3: label regimes on raw closes from this many calendar days before "
        "--from (v2 needs ~470 for a full vol-percentile window, like the live step); "
        "0 = label on the trading closes (from - 60d)",
    )
    rk.add_argument(
        "--label-adjusted",
        action="store_true",
        help="E17.3: with --label-history-days, label on split-adjusted closes "
        "(<data-dir>/underlying_ohlc/) so a split is not a crash day",
    )
    rk.add_argument("--no-charts", action="store_true")
    rk.add_argument(
        "--offline", action="store_true", help="Use cached underlying closes only (no Alpaca)"
    )
    rk.add_argument(
        "--no-cache",
        action="store_true",
        help="E7.10: bypass the menu cache (<data-dir>/backtest_cache/menus/)",
    )
    from arc.backtest.data_cli import add_cache_parser, add_data_parser

    add_data_parser(bs)
    add_cache_parser(bs)
    from arc.backtest.ohlc_refresh import add_ohlc_parser

    add_ohlc_parser(bs)
    sm = bs.add_parser(
        "sim",
        help="E7.11: live-shaped portfolio simulator (daily cross-name funnel, D80 account)",
    )
    sm.add_argument("--universe", default="c125", choices=["c125", "c250", "c500"])
    sm.add_argument("--from", dest="start", type=_date, required=True, help="First decision")
    sm.add_argument("--to", dest="end", type=_date, required=True, help="Last decision session")
    sm.add_argument(
        "--data-end",
        type=_date,
        default=None,
        help="Last session read, so exits after --to can settle (default: --to)",
    )
    sm.add_argument(
        "--profile",
        action="append",
        choices=["margin", "cash_debit", "cash_long_only"],
        help="Account profile (repeatable; default: margin and cash_debit)",
    )
    sm.add_argument(
        "--rankers",
        default="",
        help="Comma-separated extra rankers (the profile's incumbent always runs)",
    )
    sm.add_argument("--tickers", default=None, help="Comma list (default: the checkpoint)")
    sm.add_argument("--equity", type=float, default=None, help="Override backtest.sim.equity")
    sm.add_argument(
        "--selection",
        choices=["cross_name", "per_ticker"],
        default=None,
        help="Override backtest.sim.selection (per_ticker = the E7.5 walk)",
    )
    sm.add_argument("--active-cap", type=int, default=None, help="Override backtest.sim.active_cap")
    sm.add_argument(
        "--intraday-proxy",
        choices=["none", "range"],
        default=None,
        help="E7.19: override backtest.sim.intraday_proxy (range = daily high/low check of "
        "intraday-flagged exit rules)",
    )
    sm.add_argument(
        "--slippage-from-scorecard",
        type=Path,
        default=None,
        metavar="DB",
        help="Fill x per structure kind from the E7.3 scorecard in this DB (read-only)",
    )
    sm.add_argument("--scorecard-days", type=int, default=90)
    sm.add_argument("--scorecard-min-fills", type=int, default=5)
    sm.add_argument("--data-dir", type=Path, default=Path("data"))
    sm.add_argument("--out", type=Path, default=Path("data/backtest/sim"))
    sm.add_argument("--config", type=Path, default=None, help="Ranking config file")
    sm.add_argument(
        "--experiment", type=Path, action="append", default=[], help="Partial ranking overlay"
    )
    sm.add_argument("--provider", default=None, help="Override backtest.data.provider")
    sm.add_argument("--workers", type=int, default=1, help="Parallel ticker processes")
    sm.add_argument("--no-cache", action="store_true", help="Bypass the menu cache")
    sm.add_argument(
        "--cache-dir", type=Path, default=None, help="Menu cache root (default: --data-dir)"
    )
    from arc.backtest.study_cli import add_study_parser

    add_study_parser(bs)
    ix = bs.add_parser(
        "index",
        help="E30.2: fixed-width SPY/QQQ/IWM spread study (delta-adjusted, benchmarks, D146)",
    )
    ix.add_argument("--spec", type=Path, required=True, help="config/index_studies/<name>.yaml")
    ix.add_argument("--data-dir", type=Path, default=Path("data"))
    ix.add_argument("--out", type=Path, default=Path("data/backtest/index"))
    ix.add_argument(
        "--holdout",
        action="store_true",
        help="Read 2024+ entries: once for the whole index track (E30.7 only)",
    )
    rc = bs.add_parser(
        "recon",
        help="E7.22: replay live fills/proposals/exits/stances through the sim (read-only)",
    )
    rc.add_argument("--db", type=Path, default=None, help="Live audit store (default: ARC_DB)")
    rc.add_argument("--since", type=_date, default=None, help="First live day (default: all)")
    rc.add_argument("--arm", choices=["control", "all"], default="control")
    rc.add_argument("--data-dir", type=Path, default=Path("data"))
    rc.add_argument("--out", type=Path, default=Path("data/backtest/recon"))
    rc.add_argument("--report", type=Path, default=Path("docs/RESEARCH/live-sim-recon.md"))
    rc.add_argument(
        "--reconciliation",
        type=Path,
        default=Path("docs/RESEARCH/studies/reconciliation.json"),
        help="The Analyst's drift slot (E7.14/E7.15) the summary is written to",
    )
    rc.add_argument("--config", type=Path, default=None, help="Ranking config file")
    cmp_ = bs.add_parser(
        "rank-compare",
        help="E7.5a: experiment vs baseline `backtest rank` output, same ranker, D25 rule",
    )
    cmp_.add_argument("--baseline", type=Path, required=True, help="Baseline --out dir")
    cmp_.add_argument(
        "--experiment", type=Path, action="append", required=True, help="Experiment --out dir"
    )
    cmp_.add_argument("--config", type=Path, default=None, help="Ranking config (rule, seed)")
    cmp_.add_argument("--out", type=Path, default=None, help="Write compare.csv + compare.md here")


def measured_slippage(db: Path, *, days: int, min_fills: int) -> dict[StructureKind, float]:
    """Realised entry slippage x per structure kind from the E7.3 scorecard (read-only)."""
    import sqlite3

    from arc.backtest.ranking import slippage_from_scorecard
    from arc.journal.scorecard import slippage_since
    from arc.utils.calendar import now_et

    if not db.exists():
        msg = f"audit store not found: {db}"
        raise FileNotFoundError(msg)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        now = now_et()
        by_kind = slippage_since(conn, start=now - dt.timedelta(days=days), end=now)
    finally:
        conn.close()
    return slippage_from_scorecard(by_kind, min_fills=min_fills)


def run_rank_cli(args: argparse.Namespace) -> int:
    from arc.backtest.rank_report import run_rank_report
    from arc.backtest.ranking import load_ranking_file
    from arc.config import ArcSettings
    from arc.scanner.rank import Ranker

    cfg = load_ranking_file(args.config, args.experiment)
    if args.slippage_from_scorecard is not None:
        measured = measured_slippage(
            args.slippage_from_scorecard,
            days=args.scorecard_days,
            min_fills=args.scorecard_min_fills,
        )
        sys.stdout.write(
            "measured slippage x: "
            + (", ".join(f"{k} {v:g}" for k, v in measured.items()) or "none (too few fills)")
            + "\n"
        )
        bt = cfg.backtest
        merged = {**bt.slippage_by_kind, **measured}
        cfg = cfg.model_copy(
            update={"backtest": bt.model_copy(update={"slippage_by_kind": merged})}
        )
    tickers = (
        [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
        if args.tickers
        else list(cfg.backtest.tickers)
    )
    rankers = (
        [Ranker(r.strip()) for r in args.rankers.split(",") if r.strip()]
        if args.rankers
        else list(cfg.ranking.rankers)
    )
    source = None
    if not args.offline:  # pragma: no cover - network
        from arc.backtest.underlying import AlpacaBarsSource
        from arc.data.history.cli import _load_alpaca_env

        _load_alpaca_env()
        source = AlpacaBarsSource()
    if args.entry_filter is not None:
        bt = cfg.backtest
        cfg = cfg.model_copy(
            update={"backtest": bt.model_copy(update={"entry_filter": args.entry_filter})}
        )
    if args.max_be_atr is not None:
        bt = cfg.backtest
        cfg = cfg.model_copy(
            update={
                "backtest": bt.model_validate({**bt.model_dump(), "max_be_atr": args.max_be_atr})
            }
        )
    if getattr(args, "regime_model", None) is not None:
        bt = cfg.backtest
        cfg = cfg.model_copy(
            update={"backtest": bt.model_copy(update={"regime_model": args.regime_model})}
        )
    closes = closes_for(tickers, args.start, args.end, args.data_dir, source)
    label_closes = label_closes_for(
        tickers,
        args.start,
        args.end,
        args.data_dir,
        source,
        getattr(args, "label_history_days", 0),
        adjusted=getattr(args, "label_adjusted", False),
        offline=args.offline,
    )
    ohlc = None
    if cfg.backtest.entry_filter != "none" or cfg.backtest.max_be_atr is not None:
        ohlc = ohlc_for(tickers, args.start, args.end, args.data_dir, offline=args.offline)
    run_rank_report(
        store=ParquetHistoryStore(args.data_dir),
        closes_by_ticker=closes,
        tickers=tickers,
        start=args.start,
        end=args.end,
        profiles=args.profile or ["margin", "cash_debit"],
        rankers=rankers,
        out_dir=args.out,
        cfg=cfg,
        cost=load_cost_model(),
        settings=ArcSettings(),
        provider=args.provider,
        workers=args.workers,
        charts=not args.no_charts,
        ohlc_by_ticker=ohlc,
        label_closes_by_ticker=label_closes,
        cache_dir=None if getattr(args, "no_cache", False) else args.data_dir,
    )
    sys.stdout.write(f"report: {args.out / 'report.md'}\n")
    return 0


def ohlc_for(
    tickers: list[str], start: dt.date, end: dt.date, data_dir: Path, *, offline: bool
) -> dict[str, object]:
    """E16.3: split-adjusted daily OHLC from ``start - 60d`` (indicator warm-up) to *end*."""
    from arc.backtest.entry_filter import WARMUP_DAYS, OhlcStore, load_ohlc

    source = None
    if not offline:  # pragma: no cover - network
        from arc.backtest.entry_filter import AlpacaOhlcSource
        from arc.data.history.cli import _load_alpaca_env

        _load_alpaca_env()
        source = AlpacaOhlcSource()
    store = OhlcStore(data_dir)
    lo = start - dt.timedelta(days=WARMUP_DAYS * 2)
    return {t: load_ohlc(store, t, lo, end, source=source) for t in tickers}


def run_rank_compare_cli(args: argparse.Namespace) -> int:
    import pandas as pd

    from arc.backtest.experiments import compare_dirs
    from arc.backtest.ranking import load_ranking_file
    from arc.backtest.report import format_table

    cfg = load_ranking_file(args.config)
    df = pd.concat(
        [compare_dirs(args.baseline, e, cfg, name=e.name) for e in args.experiment],
        ignore_index=True,
    )
    md = format_table(df) if len(df) else "_no common (profile, ranker) runs_\n"
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        df.to_csv(args.out / "compare.csv", index=False)
        (args.out / "compare.md").write_text(md)
    sys.stdout.write(md)
    return 0


def run_sim_cli(args: argparse.Namespace) -> int:
    from arc.backtest.ranking import load_ranking_file
    from arc.backtest.sim_report import run_sim_report
    from arc.config import ArcSettings
    from arc.exits.policy import load_exit_config
    from arc.scanner.rank import Ranker

    cfg = load_ranking_file(args.config, args.experiment)
    bt = cfg.backtest
    upd: dict[str, object] = {}
    if args.equity is not None:
        upd["equity"] = args.equity
    if args.selection is not None:
        upd["selection"] = args.selection
    if args.active_cap is not None:
        upd["active_cap"] = args.active_cap
    if getattr(args, "intraday_proxy", None) is not None:
        upd["intraday_proxy"] = args.intraday_proxy
    sim = bt.sim.model_validate({**bt.sim.model_dump(), **upd})
    bt_upd: dict[str, object] = {"sim": sim}
    if args.provider:
        bt_upd["data"] = bt.data.model_copy(update={"provider": args.provider})
    if args.slippage_from_scorecard is not None:
        measured = measured_slippage(
            args.slippage_from_scorecard,
            days=args.scorecard_days,
            min_fills=args.scorecard_min_fills,
        )
        sys.stdout.write(
            "measured slippage x: "
            + (", ".join(f"{k} {v:g}" for k, v in measured.items()) or "none (too few fills)")
            + "\n"
        )
        bt_upd["slippage_by_kind"] = {**bt.slippage_by_kind, **measured}
    cfg = cfg.model_copy(update={"backtest": bt.model_copy(update=bt_upd)})
    tickers = (
        [t.strip().upper() for t in args.tickers.split(",") if t.strip()] if args.tickers else None
    )
    rankers = [Ranker(r.strip()) for r in args.rankers.split(",") if r.strip()]
    from arc.backtest.pull import CheckpointIncompleteError

    try:
        m = run_sim_report(
            data_dir=args.data_dir,
            universe=args.universe,
            start=args.start,
            end=args.end,
            data_end=args.data_end,
            profiles=args.profile or ["margin", "cash_debit"],
            rankers=rankers,
            out_dir=args.out,
            cfg=cfg,
            cost=load_cost_model(),
            exits=load_exit_config(),
            settings=ArcSettings(),
            tickers=tickers,
            workers=args.workers,
            cache=not args.no_cache,
            cache_dir=args.cache_dir,
        )
    except CheckpointIncompleteError as exc:
        sys.stderr.write(f"arc backtest sim: refused: {exc}\n")
        return 3
    sys.stdout.write((args.out / "report.md").read_text())
    sys.stdout.write(f"\nreport: {args.out / 'report.md'} (runtime {m.runtime_s} s)\n")
    return 0


def run_recon_cli(args: argparse.Namespace) -> int:
    from arc.backtest.ranking import load_ranking_file
    from arc.backtest.recon import menu_measure_at, run_recon, write_outputs
    from arc.config import ArcSettings
    from arc.utils.calendar import now_et

    settings = ArcSettings()
    db = Path(args.db or settings.db_path or "data/arc.db")
    if not db.exists():
        sys.stderr.write(f"arc backtest recon: audit store not found: {db}\n")
        return 2
    repo = Path(__file__).resolve().parents[2]
    rep = run_recon(
        db,
        data_dir=args.data_dir,
        now=now_et(),
        since=args.since,
        arm=args.arm,
        cfg=load_ranking_file(args.config),
        settings=settings,
        menu_measure_for=menu_measure_at(repo),
        git_sha=_git_sha(repo),
    )
    paths = write_outputs(
        rep, report_md=args.report, reconciliation_json=args.reconciliation, out_dir=args.out
    )
    sys.stdout.write(paths["report"].read_text())
    sys.stdout.write("\n" + "\n".join(f"{k}: {v}" for k, v in paths.items()) + "\n")
    return 0


def run_index_cli(args: argparse.Namespace) -> int:
    """E30.2: one index study run (offline; writes under ``--out`` only)."""
    from arc.backtest.index_report import run_index_study
    from arc.backtest.index_study import read_index_spec
    from arc.backtest.study import StudyRefusedError
    from arc.utils.calendar import now_et

    try:
        run_dir = run_index_study(
            read_index_spec(args.spec),
            args.data_dir,
            args.out,
            cost=load_cost_model(),
            now=now_et(),
            git_sha=_git_sha(Path(__file__).resolve().parent),
            holdout=args.holdout,
        )
    except StudyRefusedError as exc:
        sys.stderr.write(f"arc backtest index: {exc}\n")
        return 2
    sys.stdout.write(f"report: {run_dir / 'report.md'}\n")
    return 0


def _git_sha(repo: Path) -> str:
    import subprocess

    try:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(repo), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def run_backtest_cli(args: argparse.Namespace) -> int:
    if getattr(args, "backtest_command", None) == "sim":
        return run_sim_cli(args)
    if getattr(args, "backtest_command", None) == "recon":
        return run_recon_cli(args)
    if getattr(args, "backtest_command", None) == "study":
        from arc.backtest.study_cli import run_study_cli

        return run_study_cli(args)
    if getattr(args, "backtest_command", None) == "index":
        return run_index_cli(args)
    if getattr(args, "backtest_command", None) == "rank":
        return run_rank_cli(args)
    if getattr(args, "backtest_command", None) == "rank-compare":
        return run_rank_compare_cli(args)
    if getattr(args, "backtest_command", None) in ("data", "cache"):
        from arc.backtest.data_cli import run_cache_cli, run_data_cli

        return run_data_cli(args) if args.backtest_command == "data" else run_cache_cli(args)
    if getattr(args, "backtest_command", None) == "ohlc":
        from arc.backtest.ohlc_refresh import run_ohlc_cli

        return run_ohlc_cli(args)
    if args.start is None or args.end is None:
        sys.stderr.write("arc backtest: --start and --end are required\n")
        return 2
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    source = None
    if not args.offline:  # pragma: no cover - network
        from arc.backtest.underlying import AlpacaBarsSource
        from arc.data.history.cli import _load_alpaca_env

        _load_alpaca_env()
        source = AlpacaBarsSource()
    closes = closes_for(tickers, args.start, args.end, args.data_dir, source)
    # One cost model (D23): config/costs.yaml, with explicit CLI flags overriding it.
    overrides = {
        k: v
        for k, v in (
            ("slippage_frac", args.slippage),
            ("commission_per_contract", args.fee),
            ("spread_pct", args.spread_pct),
            ("spread_min", args.spread_min),
        )
        if v is not None
    }
    cost = load_cost_model().model_copy(update=overrides)
    run_report(
        store=ParquetHistoryStore(args.data_dir),
        closes_by_ticker=closes,
        tickers=tickers,
        start=args.start,
        end=args.end,
        out_dir=args.out,
        provider=args.provider,
        cost=cost,
        r=args.rate,
        train_months=args.train_months,
        test_months=args.test_months,
        sensitivity=not args.no_sensitivity,
        exit_policy=args.exit_policy,
        regime_model=args.regime_model,
        label_closes_by_ticker=label_closes_for(
            tickers,
            args.start,
            args.end,
            args.data_dir,
            source,
            args.label_history_days,
            adjusted=args.label_adjusted,
            offline=args.offline,
        ),
    )
    sys.stdout.write(f"report: {args.out / 'report.md'}\n")
    return 0
