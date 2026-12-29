"""Arc CLI — entry point for the `arc` command."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from arc.data.base import MarketDataProvider
    from arc.scanner import ScanCandidate, ScanInputs

logger = structlog.get_logger()

COMMANDS = (
    "scan",
    "chains",
    "ingest",
    "brief",
    "propose",
    "gate",
    "approve",
    "execute",
    "reconcile",
    "report",
)
HALT_COMMANDS = ("halt", "resume", "halt-status", "slack-command")


class _StderrProxy:
    """File-like object that always writes to the *current* ``sys.stderr``."""

    def write(self, s: str) -> int:
        return sys.stderr.write(s)

    def flush(self) -> None:
        sys.stderr.flush()


def _log_to_stderr() -> None:
    """stdout carries JSON reports; structured logs go to stderr."""
    structlog.configure(
        logger_factory=structlog.PrintLoggerFactory(file=_StderrProxy())  # type: ignore[arg-type]
    )


def _dte_range(text: str) -> tuple[int, int]:
    """Parse ``30-45`` (or a single ``35``) into (min, max) DTE."""
    lo, sep, hi = text.partition("-")
    try:
        a = int(lo)
        b = int(hi) if sep else a
    except ValueError:
        msg = f"invalid DTE range {text!r}; expected e.g. 30-45"
        raise argparse.ArgumentTypeError(msg) from None
    if a < 1 or b < a:
        msg = f"invalid DTE range {text!r}; need 1 <= min <= max"
        raise argparse.ArgumentTypeError(msg)
    return a, b


def _delta(text: str) -> float:
    """Parse a target delta given as ``20`` (delta points) or ``0.20``."""
    try:
        v = float(text)
    except ValueError:
        msg = f"invalid delta {text!r}"
        raise argparse.ArgumentTypeError(msg) from None
    v = v / 100.0 if v >= 1 else v
    if not 0 < v < 1:
        msg = f"delta {text!r} out of range; use 1-99 or 0.01-0.99"
        raise argparse.ArgumentTypeError(msg)
    return v


# E7.5b (D79): --rank-by values that rank the pool on a managed-model key (arc.scanner.menu)
_MENU_MEASURES = ("managed_net_ev_full", "rorc_day_full", "rorc_day_tilted")


def _add_scan_args(p: argparse.ArgumentParser) -> None:
    from arc.scanner import RankBy, ScanStrategy

    p.add_argument("tickers", nargs="+", metavar="TICKER", help="Underlyings, e.g. SPY QQQ")
    p.add_argument("--dte", type=_dte_range, default=None, help="DTE window, e.g. 30-45")
    p.add_argument("--delta", type=_delta, default=None, help="Target short |delta|: 20 or 0.20")
    p.add_argument("--width", type=float, default=None, help="Wing width in dollars")
    p.add_argument(
        "--wing-mode",
        choices=["pct_spot", "dollars"],
        default=None,
        help="D131: credit wing mode (default scanner_wing_mode). pct_spot = the widest strike "
        "gap <= --wing-pct of spot whose 1-lot max loss fits the cap; dollars = --width",
    )
    p.add_argument(
        "--wing-pct",
        type=float,
        default=None,
        help="D131: pct_spot wing as a share of spot, 0.01-0.10 (default scanner_wing_pct_spot)",
    )
    p.add_argument(
        "--min-credit-width",
        type=float,
        default=None,
        help="D131: drop credit structures with credit/width below this, 0-0.40; 0 = off "
        "(default scanner_min_credit_width)",
    )
    p.add_argument(
        "--equity",
        type=float,
        default=None,
        help="D131: account equity for the pct_spot wing's cap (the per-underlying cap of an "
        "empty book: max_alloc_pct x equity); none = no cap fit",
    )
    p.add_argument(
        "--cap-dollars",
        type=float,
        default=None,
        help="D131: per-underlying cap in $ for the pct_spot wing (overrides --equity)",
    )
    p.add_argument(
        "--strategy",
        action="append",
        choices=[s.value for s in ScanStrategy],
        default=None,
        help="Restrict to a structure (repeatable). Default: all.",
    )
    p.add_argument(
        "--rank-by",
        choices=["scanner", *(r.value for r in RankBy), *_MENU_MEASURES],
        default=None,
        help="Primary sort key (scanner = the scanner's default order, the pipeline's "
        "control menu). E7.5b (D79): managed_net_ev_full | rorc_day_full | "
        "rorc_day_tilted rank credit and debit kinds on ONE managed-model key over a pool "
        "of --pool scanner candidates, then keep --top",
    )
    p.add_argument("--top", type=int, default=10, help="Candidates kept per ticker")
    p.add_argument(
        "--tilt",
        type=float,
        default=None,
        help="rorc_day_tilted: fraction of a 1-sigma hold move in the stance's direction "
        "(default exits.yaml pipeline.direction_tilt)",
    )
    p.add_argument(
        "--stance",
        choices=["bullish", "bearish", "neutral"],
        default=None,
        help="Research stance for --rank-by rorc_day_tilted (also limits the default "
        "strategies to the profile's stance_strategies)",
    )
    p.add_argument(
        "--pool",
        type=int,
        default=None,
        help="Scanner candidates scored before the cut under a *_full / *_tilted --rank-by "
        "(default exits.yaml pipeline.menu_pool_max)",
    )
    p.add_argument(
        "--max-be-atr",
        type=float,
        default=None,
        help="E16.5: drop debit structures whose directional breakeven is more than this many "
        "ATR14 x sqrt(DTE) from spot, before ranking (the pipeline's scanner.max_be_atr; "
        "default off). ATR14 is read from --db's latest regime entry; none = nothing dropped",
    )
    p.add_argument(
        "--profile",
        default=None,
        help="Account profile (margin | cash_debit | cash_long_only); default ARC_ACCOUNT_PROFILE. "
        "Sets the default strategies and DTE window (D25).",
    )
    p.add_argument(
        "--fixture",
        action="append",
        default=None,
        metavar="PATH",
        help="Recorded chain JSON (offline). 'spy' = the bundled SPY recording.",
    )
    p.add_argument("--as-of", type=dt.date.fromisoformat, default=None, help="YYYY-MM-DD")
    p.add_argument(
        "--db",
        default=None,
        help="Audit DB for IV history (iv_daily, E4.12); default data/arc.db when it exists",
    )
    p.add_argument(
        "--record-iv",
        action="store_true",
        help="Upsert today's 30-DTE IV (alpaca_cm30) into iv_daily (needs a store)",
    )
    p.add_argument("--json", action="store_true", help="Emit the full result as JSON")
    p.add_argument(
        "--liquidity-rank",
        choices=["config", "on", "off"],
        default="config",
        help="E2.6 (D116): liquidity-aware strike / expiry choice inside the delta bands. "
        "config (default) = config/strategy.yaml scanner.liquidity_rank (with --db's "
        "overrides); on / off force it (off = the pre-E2.6 selection)",
    )


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arc",
        description="Arc — agentic options trading system CLI.",
    )
    sub = parser.add_subparsers(dest="command", help="Available commands")

    for cmd in COMMANDS:
        if cmd == "scan":
            p = sub.add_parser(cmd, help="Scan: summarise ingested docs into Candidates (Scalp)")
            p.add_argument(
                "--dry-run",
                action="store_true",
                help="Fixture docs + canned Scalp responses in an in-memory DB (no network).",
            )
            p.add_argument("--db", default=None, help="SQLite path (default: data/arc.db)")
        elif cmd == "chains":
            _add_scan_args(
                sub.add_parser(cmd, help="Scan option chains for ranked option structures")
            )
        elif cmd == "ingest":
            p = sub.add_parser(cmd, help="Ingest source documents")
            p.add_argument("source", choices=["youtube"], help="Connector to run")
            p.add_argument(
                "--process",
                action="store_true",
                help="Run each channel processor on new transcripts and store ChannelBriefs.",
            )
            p.add_argument(
                "--dry-run",
                action="store_true",
                help="Fixture transcript + canned LLM reply in an in-memory DB (no network).",
            )
            p.add_argument(
                "--no-prices",
                action="store_true",
                help="Skip the market-data price check (levels are flagged unverified_price).",
            )
            p.add_argument(
                "--force-audio",
                action="store_true",
                help="Skip captions and transcribe audio locally (ignores grace period, E4.1b).",
            )
            p.add_argument("--max-videos", type=int, default=5, help="Videos per channel.")
            p.add_argument("--db", default=None, help="SQLite path (default: data/arc.db)")
        elif cmd == "brief":
            p = sub.add_parser(cmd, help="Channel briefs (E4.4)")
            bsub = p.add_subparsers(dest="brief_command", required=True)
            show = bsub.add_parser("show", help="Print the active brief(s) as JSON")
            show.add_argument("--channel", default=None, help="Channel slug, e.g. stockedup")
            show.add_argument("--db", default=None, help="SQLite path (default: data/arc.db)")
        elif cmd == "propose":
            p = sub.add_parser(
                cmd, help="Run Scalp → Research → Quant → Risk → propose (+ gate) now (E5.2)"
            )
            mode = p.add_mutually_exclusive_group()
            mode.add_argument(
                "--dry-run",
                action="store_true",
                help="No Slack, no broker; in-memory copy of the DB unless --db is given.",
            )
            mode.add_argument(
                "--fixtures",
                action="store_true",
                help="Fully offline: recorded SPY chain + canned persona replies, in-memory DB.",
            )
            p.add_argument(
                "--fixture-set",
                choices=["neutral", "bullish"],
                default="neutral",
                help="Canned persona replies for --fixtures: neutral (SPY condor) or bullish "
                "(SPY bull call debit).",
            )
            p.add_argument(
                "--fixture-offset-minutes",
                type=int,
                default=0,
                help="With --fixtures: run the clock this many minutes after the recording "
                "(a second run on the same --db then exercises the E5.9 idea dedupe).",
            )
            p.add_argument(
                "--profile",
                default=None,
                help="Account profile for this run (overrides ARC_ACCOUNT_PROFILE; D25).",
            )
            p.add_argument("--no-scalp", action="store_true", help="Skip the Scalp job.")
            p.add_argument("--no-slack", action="store_true", help="Log heartbeats only.")
            p.add_argument("--json", action="store_true", help="Print the report as JSON.")
            p.add_argument("--db", default=None, help="SQLite path (default: data/arc.db)")
            p.add_argument("--routines", default=None, help="routines.yaml path")
            p.add_argument("--lock-dir", default="data/locks")
        elif cmd == "approve":
            from arc.approvals.cli import add_approve_parser

            add_approve_parser(sub)
        elif cmd == "execute":
            from arc.execution.cli import add_execute_parser

            add_execute_parser(sub)
            from arc.execution.cli import add_reattach_parser

            add_reattach_parser(sub)
        elif cmd == "reconcile":
            from arc.reconcile.cli import add_reconcile_parser

            add_reconcile_parser(sub)
        else:
            sub.add_parser(cmd, help=f"{cmd.capitalize()} (stub)")

    from arc.data.history.cli import add_history_parser
    from arc.journal.cli import add_funnel_parser, add_journal_parser, add_scorecard_parser
    from arc.routines.cli import add_context_parser, add_routines_parser

    add_history_parser(sub)
    add_journal_parser(sub)
    add_scorecard_parser(sub)
    add_funnel_parser(sub)
    add_routines_parser(sub)
    add_context_parser(sub)

    from arc.monitoring.cli import add_health_parser

    add_health_parser(sub)

    from arc.watcher.cli import add_watch_parser

    add_watch_parser(sub)

    from arc.slack.render_cli import add_slack_parser

    add_slack_parser(sub)

    from arc.backtest.cli import add_backtest_parser

    add_backtest_parser(sub)

    from arc.research.cli import add_research_parser

    add_research_parser(sub)

    from arc.exits.cli import add_exits_parser

    add_exits_parser(sub)

    from arc.positions.cli import add_positions_parser

    add_positions_parser(sub)

    from arc.budget.cli import add_budget_parser

    add_budget_parser(sub)

    from arc.tower.cli import add_tower_parser

    add_tower_parser(sub)

    from arc.control.cli import add_config_parser

    add_config_parser(sub)

    from arc.experiments.cli import add_experiment_parser

    add_experiment_parser(sub)

    from arc.universe.cli import add_universe_parser

    add_universe_parser(sub)

    from arc.iv.cli import add_iv_parser

    add_iv_parser(sub)

    from arc.betas.cli import add_betas_parser

    add_betas_parser(sub)
    from arc.live_inputs_cli import add_live_inputs_parser

    add_live_inputs_parser(sub)

    from arc.betas.corr_cli import add_correlations_parser

    add_correlations_parser(sub)

    from arc.ml.cli import add_ml_parser

    add_ml_parser(sub)

    from arc.ingest.market_health_cli import add_market_health_parser

    add_market_health_parser(sub)

    from arc.remote.cli import add_remote_parser

    add_remote_parser(sub)

    from arc.store.identity_cli import add_store_parser

    add_store_parser(sub)

    from arc.engine_store.cli import add_engine_parser

    add_engine_parser(sub)

    from arc.broker.robinhood.cli import add_robinhood_parser

    add_robinhood_parser(sub)

    from arc.data.quotes_cli import add_data_parser

    add_data_parser(sub)

    # -- kill switch (E3.3; both databases since E34.4) -----------------------
    files = argparse.ArgumentParser(add_help=False)
    files.add_argument("--db", type=Path, help="Audit store (default: ARC_DB_PATH or env's)")
    files.add_argument("--engine-db", type=Path, help="Engine database (default: the env's)")

    halt = sub.add_parser("halt", help="Halt trading now (kill switch)", parents=[files])
    halt.add_argument("--actor", required=True, help="Who is halting (Slack user id or name)")
    halt.add_argument("--reason", default="manual halt", help="Why")
    halt.add_argument(
        "--scope",
        choices=("all", "opens"),
        default="all",
        help="all = stop opens and closes (default); opens = stop new opens only (E11.4)",
    )

    resume = sub.add_parser("resume", help="Clear all halts (owner only)", parents=[files])
    resume.add_argument("--actor", required=True, help="Slack user id; must be the owner")

    sub.add_parser(
        "halt-status", help="Show active halts (exit 1 when halted or unreadable)", parents=[files]
    )

    slack_cmd = sub.add_parser(
        "slack-command",
        help="Apply a Slack `!stop opens`/`!stop all`/`!halt`/`!resume` message (gateway plugin)",
        parents=[files],
    )
    slack_cmd.add_argument("--user", required=True, help="Sender's Slack user id")
    slack_cmd.add_argument("--text", required=True, help="Raw message text")

    return parser


def _out(text: str) -> None:
    sys.stdout.write(text + "\n")


def _run_halt_command(args: argparse.Namespace) -> int:
    """The stop, resume and status commands, over both databases (E34.4)."""
    from arc.config import get_settings
    from arc.engine_store.halts import BothStores
    from arc.gate.halt import HaltScope, ResumeNotAuthorizedError
    from arc.slack.commands import CommandVerb, parse_command
    from arc.slack.halt import handle_command, resume_reply, status_reply, stop_reply
    from arc.utils.calendar import now_et

    # E3.9a (D137): last session's daily-loss halt no longer counts (read side).
    stores = BothStores(get_settings(), db=args.db, engine_db=args.engine_db, clock=now_et)
    if args.command == "halt":
        scope = HaltScope(args.scope)
        result = stores.stop(actor=args.actor, reason=args.reason, scope=scope, now=now_et())
        _out(stop_reply(result, scope=scope, by=args.actor, reason=args.reason))
        if line := _cancel_live_orders(opens_only=scope is HaltScope.OPENS):
            _out(line)
        return 1 if result.failed else 0
    if args.command == "resume":
        try:
            result = stores.resume(actor=args.actor, now=now_et())
        except ResumeNotAuthorizedError as exc:
            _out(f"DENIED: {exc}")
            return 2
        _out(resume_reply(result, by=args.actor))
        return 1 if result.blocked else 0
    if args.command == "halt-status":
        result = stores.status()
        _out(status_reply(result))
        return 1 if result.blocked else 0
    # slack-command: a failed database is in the reply, so the plugin must show it (exit 0)
    reply = handle_command(args.text, user=args.user, stores=stores, now=now_et())
    if reply is None:
        return 3
    _out(reply)
    cmd = parse_command(args.text, slack_user=args.user)
    if cmd is not None and cmd.verb is not CommandVerb.RESUME:
        line = _cancel_live_orders(opens_only=cmd.verb is CommandVerb.STOP_OPENS)
        if line:
            _out(line)
    return 0


def _cancel_live_orders(*, opens_only: bool) -> str:
    """E29.5 (D142): after a live halt, cancel Arc's Robinhood orders (``""`` in paper).

    *opens_only* (E34.4): closing orders stay, because exits still run.
    The halt row is already written; a venue failure is reported, never raised.
    """
    from arc.config import ArcEnv, get_settings

    if get_settings().env is not ArcEnv.LIVE:
        return ""
    from arc.broker.registry import resolve_broker
    from arc.live_safety import cancel_venue_orders

    try:
        broker = resolve_broker(get_settings())
    except Exception as exc:  # noqa: BLE001 - halt stands; tell the owner to use the app
        return (
            f"Robinhood unreachable ({type(exc).__name__}); cancel open orders in the Robinhood app"
        )
    return cancel_venue_orders(broker, opens_only=opens_only)


def _fmt_candidate(c: ScanCandidate) -> str:
    from arc.structures import parse_occ

    strikes = "/".join(
        f"{parse_occ(leg.occ_symbol).strike.normalize():f}" for leg in c.structure.legs
    )
    head = f"{c.rank:>3}  {c.strategy.value:<15} {c.expiration} {c.dte:>3}d  {strikes:<16} "
    tail = f"PoP {c.pop:.2f}  EV {c.ev_proxy:>7.2f}  maxL {c.structure.max_loss:.2f}"
    liq = c.structure.liquidity
    if liq.score is not None:  # E2.6 (D116): only with scanner.liquidity_rank on
        tail += (
            f"  liq {liq.score:.2f} (OI {liq.open_interest:,} vol {liq.volume:,} "
            f"spr {liq.spread_pct:.1%}"
            + ("" if not c.expiry_bonus else f" exp+{c.expiry_bonus:.3f}")
            + ")"
        )
    if c.credit_width is None:  # debit structure (D25): long Δ / short Δ, debit, EV/maxL
        longs = "/".join(f"{d * 100:.0f}" for d in c.long_deltas)
        shorts = "/".join(f"{d * 100:.0f}" for d in c.short_deltas) or "-"
        width = "-" if c.width is None else f"{c.width:g}"
        ratio = "n/a" if c.ev_ratio is None else f"{c.ev_ratio:.3f}"
        return (
            f"{head}Δ+{longs}/-{shorts:<5} w{width:<4} db {-c.credit:>5.2f} "
            f"nat {-c.natural_credit:>5.2f}  ev/L {ratio}  {tail}"
        )
    deltas = "/".join(f"{d * 100:.0f}" for d in c.short_deltas)
    return (
        f"{head}Δ{deltas:<6} w{c.width:<4g} cr {c.credit:>5.2f} nat {c.natural_credit:>5.2f}  "
        f"cr/w {c.credit_width:.3f}  {tail}"
    )


def _fmt_key(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.6g}"


def _tilt(args: argparse.Namespace, exits: Any) -> float:
    return float(args.tilt if args.tilt is not None else exits.pipeline.direction_tilt)


def _measure_menu(
    res: Any,
    measure: str,
    args: argparse.Namespace,
    settings: Any,
    exits: Any,
    conn: sqlite3.Connection | None,
) -> tuple[Any, dict[tuple[str, int], float | None]]:
    """E7.5b: re-rank a scan's pool on one managed-model key (the pipeline's
    :func:`arc.scanner.menu.rank_menu`), keep ``--top``, renumber ranks.

    The realised-vol forecast comes from the store's latest ``regime`` entry for the
    ticker when ``--db`` has one (as in the pipeline), else the paths move at IV.
    """
    from arc.scanner.menu import candidate_model, rank_menu

    rv = _regime_rv(conn, res.ticker)
    r = settings.scanner_risk_free_rate
    pool = list(res.candidates)
    models = {}
    for c in pool:
        m = candidate_model(
            c, res.spot, exits, r, rv, exit_block=settings.exit_block_for_dte(c.dte)
        )
        if m is not None:
            models[id(c)] = m
    kept, keys = rank_menu(
        pool,
        models,
        measure=measure,
        top=args.top,
        stance=args.stance or "neutral",
        tilt=_tilt(args, exits),
        spot=res.spot,
        exits=exits,
        r=r,
        realized_vol=rv,
        exit_block_for=settings.exit_block_for_dte,
    )
    out = [c.model_copy(update={"rank": i}) for i, c in enumerate(kept, start=1)]
    vals = {(res.ticker, i): keys[id(c)].value for i, c in enumerate(kept, start=1)}
    return res.model_copy(update={"candidates": out}), vals


def _fmt_be(key: tuple[str, int], vals: dict[tuple[str, int], float | None]) -> str:
    """E16.5: ``  BE 1.4 ATR√t`` for a debit row when ATR14 is known; else nothing."""
    v = vals.get(key)
    return "" if v is None else f"  BE {v:.1f} ATR√t"


def _be_filter_scan(
    res: Any, atr14: float | None, max_be: float, *, cut: int | None
) -> tuple[Any, str]:
    """E16.5: the pipeline's breakeven-realism filter on one scan (then ``--top`` when
    no measure re-ranks it), ranks renumbered; returns the result and a summary line."""
    from arc.scanner.be_atr import filter_menu

    if atr14 is None:
        return res, f"max_be_atr {max_be:g}: no ATR14 in --db's regime entry, nothing dropped"
    out = filter_menu(res.candidates, spot=res.spot, atr14=atr14, max_be_atr=max_be)
    kept = out.kept[:cut] if cut else out.kept
    ranked = [c.model_copy(update={"rank": i}) for i, c in enumerate(kept, start=1)]
    note = (
        f"max_be_atr {max_be:g} (ATR14 {atr14:.2f}): dropped {len(out.dropped)} of "
        f"{len(res.candidates)} candidates as be_unrealistic"
    )
    return res.model_copy(update={"candidates": ranked}), note


def _regime_atr14(conn: sqlite3.Connection | None, ticker: str) -> float | None:
    """E16.5: ATR14 from the latest ``regime`` entry's E16.2 technicals, if any."""
    if conn is None:
        return None
    from arc.pipeline.analytics import regime_atr14

    try:
        row = conn.execute(
            "select payload from context_entries where kind='regime' and subject=? "
            "order by valid_from desc limit 1",
            (ticker.upper(),),
        ).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else regime_atr14(json.loads(row[0]))


def _regime_rv(conn: sqlite3.Connection | None, ticker: str) -> float | None:
    """Realised-vol forecast (mean HV20/HV60) from the latest ``regime`` entry, if any."""
    if conn is None:
        return None
    from arc.exits import realized_vol_forecast

    try:
        row = conn.execute(
            "select payload from context_entries where kind='regime' and subject=? "
            "order by valid_from desc limit 1",
            (ticker.upper(),),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    vol = json.loads(row[0]).get("vol")
    if not isinstance(vol, dict):
        return None
    return realized_vol_forecast(vol.get("hv20"), vol.get("hv60"))


def _chains_iv_conn(args: argparse.Namespace) -> sqlite3.Connection | None:
    """E4.12: the store holding iv_daily for ``arc chains`` (``None`` = no IV history).

    ``--record-iv`` opens it read-write (migrated); otherwise a read-only view of an
    existing store, never creating one.
    """
    from pathlib import Path

    from arc.config import get_settings
    from arc.store.db import connect_ro
    from arc.store.identity import check_store_env, open_store, store_path

    settings = get_settings()
    path = Path(store_path(settings, args.db))
    if args.record_iv:
        return open_store(path, settings=settings)
    if not path.is_file():
        return None
    try:
        conn = connect_ro(path)
    except (FileNotFoundError, sqlite3.Error):
        return None
    check_store_env(conn, settings.env, path=str(path))  # D70: never the other env's store
    return conn


def _chains_liquidity_rank(args: argparse.Namespace, conn: sqlite3.Connection | None) -> Any:
    """E2.6 (D116): the scanner's ``liquidity_rank`` for ``arc chains`` (``None`` = off)."""
    from arc.control.effective import effective_routines
    from arc.routines.config import LiquidityRankSettings
    from arc.scanner.liquidity import liquidity_rank_from

    if args.liquidity_rank == "off":
        return None
    old = conn.row_factory if conn is not None else None
    if conn is not None:
        conn.row_factory = sqlite3.Row
    try:
        cfg = effective_routines(conn).scanner.liquidity_rank
    finally:
        if conn is not None:
            conn.row_factory = old
    if args.liquidity_rank == "on" and not cfg.enabled:
        cfg = LiquidityRankSettings.model_validate({**cfg.model_dump(), "enabled": True})
    return liquidity_rank_from(cfg)


def _record_chain_iv(
    store: Any, provider: MarketDataProvider, ticker: str, as_of: Any, settings: Any
) -> None:
    from arc.iv.record import iv30_from_chain
    from arc.utils.calendar import now_et

    try:
        row = iv30_from_chain(provider, ticker, as_of, max_spread_pct=settings.spot_max_spread_pct)
    except LookupError as exc:
        sys.stderr.write(f"arc chains: {ticker}: IV not recorded ({exc})\n")
        return
    store.upsert([row], now=now_et())


def _chains(args: argparse.Namespace) -> int:
    from pathlib import Path

    from arc.config import get_settings
    from arc.scanner import ScanParams, ScanStrategy, scan
    from arc.utils.calendar import now_et

    # stdout carries the report; structured logs go to whatever sys.stderr is at write
    # time (a proxy, so a replaced/closed stream is never captured in global config).
    _log_to_stderr()
    settings = get_settings()
    if args.profile:
        try:
            settings = settings.with_profile(args.profile)
        except KeyError as exc:
            sys.stderr.write(f"arc chains: {exc.args[0]}\n")
            return 2

    provider: MarketDataProvider
    recorded = None
    if args.fixture:
        from arc.data.recorded import SPY_CHAIN_FIXTURE, RecordedMarketData

        paths = [SPY_CHAIN_FIXTURE if f.lower() == "spy" else Path(f) for f in args.fixture]
        provider = recorded = RecordedMarketData.from_files(*paths)
    else:
        from arc.data.alpaca import AlpacaMarketData
        from arc.data.oi import RobinhoodOpenInterestMarket, robinhood_reader

        try:
            # E2.5c: Robinhood's open interest first, Alpaca's as fallback.
            provider = RobinhoodOpenInterestMarket(
                AlpacaMarketData(), reader=robinhood_reader(settings)
            )
        except RuntimeError as exc:
            sys.stderr.write(f"arc chains: {exc} (or pass --fixture spy to run offline)\n")
            return 2

    dte = args.dte or (None, None)
    measure = args.rank_by if args.rank_by in _MENU_MEASURES else None
    max_be = args.max_be_atr
    if max_be is not None and not 0.5 <= max_be <= 5.0:
        sys.stderr.write("arc chains: --max-be-atr must be between 0.5 and 5\n")
        return 2
    exits = None
    pool = args.top
    if measure is not None or max_be is not None:
        from arc.control.effective import exit_config

        exits = exit_config(settings)
        pool = max(args.top, args.pool or exits.pipeline.menu_pool_max)
    strategies = [ScanStrategy(s) for s in args.strategy] if args.strategy else None
    if strategies is None and args.stance is not None:
        strategies = [ScanStrategy(s) for s in settings.profile.strategies_for(args.stance)]
        if not strategies:
            sys.stderr.write(
                f"arc chains: profile {settings.account_profile} has no structure for a "
                f"{args.stance} stance\n"
            )
            return 2
    iv_conn = _chains_iv_conn(args)
    cap = args.cap_dollars
    if cap is None and args.equity is not None:
        from decimal import Decimal

        from arc.gate.caps import alloc_pct_for

        eq = Decimal(str(args.equity))
        cap = float(alloc_pct_for(Decimal(0), eq, settings) * eq)  # empty book: base tier
    try:
        params = ScanParams.from_settings(
            settings,
            dte_min=dte[0],
            dte_max=dte[1],
            target_delta=args.delta,
            wing_width=args.width,
            wing_mode=args.wing_mode,
            wing_pct_spot=args.wing_pct,
            min_credit_width=args.min_credit_width,
            cap_dollars=cap,
            strategies=strategies,
            rank_by=None if measure or args.rank_by == "scanner" else args.rank_by,
            top=pool,
            liquidity_rank=_chains_liquidity_rank(args, iv_conn),
        )
    except ValueError as exc:
        sys.stderr.write(f"arc chains: {exc}\n")
        return 2

    results = []
    menu_keys: dict[tuple[str, int], float | None] = {}
    be_vals: dict[tuple[str, int], float | None] = {}  # E16.5: (ticker, rank) -> be_atr
    be_notes: dict[str, str] = {}
    for ticker in args.tickers:
        if args.as_of is not None:
            as_of = args.as_of
        elif recorded is not None:
            try:
                as_of = recorded.recording(ticker).as_of
            except KeyError as exc:
                sys.stderr.write(f"arc chains: {exc.args[0]}\n")
                return 2
        else:
            as_of = now_et().date()
        from arc.iv.store import IvStore

        store = (
            IvStore(iv_conn, series_sources=settings.iv_series_sources)
            if iv_conn is not None
            else None
        )
        history = store.series(ticker, until=as_of) if store is not None else {}
        # E2.5: a live scan pro-rates today's volume minimum on the wall clock.
        res = scan(
            provider,
            ticker,
            params,
            as_of=as_of,
            iv_history=history,
            now=now_et() if recorded is None and args.as_of is None else None,
        )
        if args.record_iv and store is not None:
            _record_chain_iv(store, provider, ticker, as_of, settings)
        atr14 = _regime_atr14(iv_conn, res.ticker)
        if max_be is not None:  # E16.5: before the measure ranking / the --top cut
            res, be_notes[res.ticker] = _be_filter_scan(
                res, atr14, max_be, cut=measure is None and args.top or None
            )
        if measure is not None and exits is not None:
            res, keys = _measure_menu(res, measure, args, settings, exits, iv_conn)
            menu_keys.update(keys)
        if atr14 is not None:
            from arc.scanner.be_atr import structure_be_atr

            be_vals.update(
                {
                    (res.ticker, c.rank): structure_be_atr(c.structure, res.spot, atr14)
                    for c in res.candidates
                }
            )
        results.append(res)

    if args.json:
        payload = [r.model_dump(mode="json") for r in results]
        if measure is not None:
            for r, d in zip(results, payload, strict=True):
                for c, row in zip(r.candidates, d["candidates"], strict=True):
                    k = menu_keys.get((r.ticker, c.rank))
                    row["rank_measure"], row["rank_key"] = measure, k
        for r, d in zip(results, payload, strict=True):
            for c, row in zip(r.candidates, d["candidates"], strict=True):
                if (r.ticker, c.rank) in be_vals:
                    row["be_atr"] = be_vals[(r.ticker, c.rank)]
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        return 0

    lines: list[str] = []
    for r in results:
        iv = r.iv
        ivr = "n/a" if iv.iv_rank is None else f"{iv.iv_rank * 100:.0f}"
        ivp = "n/a" if iv.iv_percentile is None else f"{iv.iv_percentile * 100:.0f}"
        atm = "n/a" if iv.atm_iv is None else f"{iv.atm_iv * 100:.1f}%"
        fr = r.filter_report
        exps = ", ".join(str(e) for e in r.expirations) or "none"
        lines.append(
            f"{r.ticker} spot {r.spot:.2f} ({r.spot_basis})  as_of {r.as_of}  expirations {exps}  "
            f"profile {settings.account_profile}"
        )
        lines.append(
            f"  ATM IV {atm}  IVR {ivr}  IVP {ivp}  ({iv.observations} obs, lookback {iv.lookback})"
        )
        lines.append(f"  contracts {fr.total} -> liquid {fr.kept}  rejected {fr.rejected}")
        lines.append("  " + _fmt_inputs(r.inputs))
        if r.dropped is not None:  # D131 (E28.1)
            p = r.params
            wing = (
                f"wing ≤ {p.wing_pct_spot:.0%} of spot (${p.wing_pct_spot * r.spot:.2f})"
                + ("" if p.cap_dollars is None else f", 1-lot max loss ≤ cap ${p.cap_dollars:,.0f}")
                if p.wing_mode == "pct_spot"
                else f"wing ${p.wing_width:g}"
            )
            lines.append(
                f"  credit rules: {wing}; floor cr/w ≥ {p.min_credit_width:g}  dropped: "
                f"wing_cap_unfit {r.dropped['wing_cap_unfit']} · "
                f"credit_width_floor {r.dropped['credit_width_floor']}"
            )
        if not r.candidates:
            lines.append("  no candidates")
        if measure is not None:
            tilt = (
                f" tilt {_tilt(args, exits):g} stance {args.stance or 'neutral'}"
                if (measure == "rorc_day_tilted")
                else ""
            )
            lines.append(f"  ranked by {measure}{tilt} (credit and debit on one key)")
        if r.ticker in be_notes:
            lines.append(f"  {be_notes[r.ticker]}")
        lines.extend(
            "  "
            + _fmt_candidate(c)
            + ("" if measure is None else f"  key {_fmt_key(menu_keys.get((r.ticker, c.rank)))}")
            + _fmt_be((r.ticker, c.rank), be_vals)
            for c in r.candidates
        )
        lines.append("")
    sys.stdout.write("\n".join(lines))
    return 0


def _fmt_inputs(inp: ScanInputs) -> str:
    """E2.5: ``open interest robinhood N · alpaca N · unknown N  volume today N (min M)``."""
    vol = " · ".join(f"{k} {n}" for k, n in inp.volume_source.items()) or "none"
    low = "" if inp.min_volume_today is None else f"  (volume minimum now {inp.min_volume_today})"
    return (
        f"open interest robinhood {inp.oi_robinhood} · alpaca {inp.oi_alpaca}"
        f" · unknown {inp.oi_unknown}"
        f"  volume {vol}{low}"
    )


def _scan(args: argparse.Namespace) -> int:
    from arc.config import get_settings
    from arc.ingest.scalp import load_fixture_docs, run_scalp
    from arc.store.identity import open_store

    # stdout carries the JSON report; keep structured logs on stderr.
    _log_to_stderr()
    settings = get_settings()
    conn = open_store(":memory:" if args.dry_run else args.db, settings=settings)
    if args.dry_run:
        load_fixture_docs(conn)

    if args.dry_run:
        # D47: fixture docs are fresh on the fixture clock, not the wall clock.
        from arc.pipeline.env import FIXTURE_NOW

        result = run_scalp(conn, settings, dry_run=True, now=FIXTURE_NOW)
    else:
        result = run_scalp(conn, settings, dry_run=False)
    report = {
        "run_id": result.run_id,
        "day": result.day,
        "dry_run": result.dry_run,
        "batches": result.batches,
        "failed_batches": result.failed_batches,
        "docs_scalped": result.docs_scalped,
        "accepted": result.accepted,
        "rejected": dict(result.rejected),
        "candidates": [c.model_dump(mode="json") for c in result.candidates],
    }
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 1 if result.failed_batches and not result.docs_scalped else 0


def _market_price_lookup():  # noqa: ANN202 — Callable[[str], float | None] | None
    """Reference underlying price from the market-data provider, or None if unavailable.

    Market data only: the processor never gets a broker handle (AGENTS.md).
    """
    try:
        from arc.data.alpaca import AlpacaMarketData
        from arc.data.base import reference_price
        from arc.utils.calendar import now_et

        md = AlpacaMarketData()
    except Exception as exc:  # noqa: BLE001 — no keys / no network → unverified levels
        logger.warning("brief.price_lookup_unavailable", error=str(exc))
        return None

    def lookup(symbol: str) -> float | None:
        return reference_price(md, symbol, today=now_et().date())

    return lookup


def _ingest(args: argparse.Namespace) -> int:
    from arc.config import DEFAULT_YOUTUBE_CHANNELS, get_settings
    from arc.ingest.channels import default_registry
    from arc.ingest.channels.briefs import (
        fixture_llm,
        load_channel_fixture,
        process_new_videos,
    )
    from arc.ingest.llm import HermesScalpLLM
    from arc.ingest.youtube import fetch_youtube
    from arc.store.identity import open_store

    _log_to_stderr()
    settings = get_settings()
    conn = open_store(":memory:" if args.dry_run else args.db, settings=settings)
    registry = default_registry()
    sources: list[object] = []

    if args.dry_run:
        proc = registry.for_slug("stockedup") or registry.default
        load_channel_fixture(conn, proc)
        new_docs = 1
        llm = fixture_llm(proc)
    else:
        docs = fetch_youtube(
            conn,
            settings,
            channels=DEFAULT_YOUTUBE_CHANNELS,
            force_audio=args.force_audio,
            max_videos=args.max_videos,
        )
        new_docs = len(docs)
        sources = [d.transcript_source for d in docs]
        llm = HermesScalpLLM.from_settings(settings)

    report: dict[str, object] = {"dry_run": args.dry_run, "new_videos": new_docs}
    if not args.dry_run:
        report["transcript_sources"] = [str(src) if src else None for src in sources]
    if args.process:
        lookup = None if (args.dry_run or args.no_prices) else _market_price_lookup()
        run = process_new_videos(conn, settings, llm, registry=registry, price_lookup=lookup)
        report.update(
            {
                "processed": run.processed,
                "stored": run.stored,
                "skipped": run.skipped,
                "failed": run.failed,
                "briefs": [
                    {
                        "brief": r.brief.model_dump(mode="json"),
                        "kept": r.kept,
                        "dropped": r.dropped_by_reason,
                        "dropped_items": [d.as_dict() for d in r.dropped],
                        "sponsor_sentences_removed": r.sponsor_sentences_removed,
                        "model": r.model,
                    }
                    for r in run.results
                ],
                "candidates": [c.model_dump(mode="json") for c in run.candidates],
            }
        )
    sys.stdout.write(json.dumps(report, indent=2, default=str) + "\n")
    return 1 if args.process and report.get("failed") and not report.get("processed") else 0


def _brief(args: argparse.Namespace) -> int:
    from arc.ingest.channels.briefs import active_briefs
    from arc.store.identity import open_store

    _log_to_stderr()
    conn = open_store(args.db)
    briefs = active_briefs(conn, channel_slug=args.channel)
    if args.channel:
        payload: object = briefs[0].model_dump(mode="json") if briefs else None
    else:
        payload = [b.model_dump(mode="json") for b in briefs]
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    return 0 if briefs else 1


def _propose(args: argparse.Namespace) -> int:
    """``arc propose``: one end-to-end pipeline pass now (E5.2). Never submits orders."""
    import json

    from arc.config import get_settings
    from arc.pipeline import PipelineEnv, run_propose
    from arc.pipeline.runner import fixture_run
    from arc.routines.heartbeat import LogNotifier, Notifier, SlackDayThreadNotifier
    from arc.routines.locks import LockManager, NullLocks
    from arc.store.identity import open_db
    from arc.utils.calendar import now_et

    _log_to_stderr()
    settings = get_settings()
    # D26: the same effective config (DB overrides) the routines tick uses. Read-only:
    # --fixtures without --db runs in memory, so no overrides apply there.
    from arc.control.effective import effective_from_path

    settings, routines = effective_from_path(
        ":memory:" if args.fixtures and not args.db else args.db,
        base=settings,
        routines_path=args.routines,
    )
    if args.profile:
        try:
            settings = settings.with_profile(args.profile)
        except KeyError as exc:
            sys.stderr.write(f"arc propose: {exc.args[0]}\n")
            return 2
    if not (args.fixtures or args.dry_run):
        from arc.gate.token import TokenError, gate_secret

        try:
            gate_secret(settings)
        except TokenError as exc:
            sys.stderr.write(
                f"arc propose: {exc}. Set ARC_GATE_SECRET in ~/.hermes/.env, "
                "or use --dry-run / --fixtures.\n"
            )
            return 2
    if args.fixtures:
        from arc.pipeline.env import FIXTURE_NOW

        conn, report = fixture_run(
            settings,
            routines,
            db=args.db,
            fixture_set=args.fixture_set,
            now=FIXTURE_NOW + dt.timedelta(minutes=args.fixture_offset_minutes),
        )
    else:
        conn = open_db(args.db, copy=args.dry_run and args.db is None, settings=settings)
        env = PipelineEnv.live(settings, broker=not args.dry_run, conn=conn)
        notifier: Notifier = (
            LogNotifier() if args.dry_run or args.no_slack else SlackDayThreadNotifier(conn)
        )
        report = run_propose(
            conn,
            settings,
            routines,
            env,
            now=now_et(),
            clock=now_et,  # E5.2b: quotes/gate/token/expiry judged at step time
            notifier=notifier,
            scalp=not args.no_scalp,
            locks=NullLocks() if args.dry_run else LockManager(args.lock_dir),
            mode="dry-run" if args.dry_run else "live",
        )
    # E6.1: a card per new proposal. Only a live run posts to Slack; dry runs and
    # fixtures log the card (their proposals carry no token, so it is info-only).
    # A live --no-slack run leaves the cards to the next `arc routines tick`.
    from arc.approvals.cli import make_service

    offline = args.fixtures or args.dry_run
    sweep = None
    if offline or not args.no_slack:
        svc = make_service(conn, settings, slack=not offline)
        sweep = svc.sweep(report.now, day=report.day)
    if args.json:
        payload = {**report.as_json(), "approvals": sweep.as_json() if sweep else None}
        _out(json.dumps(payload, indent=2))
    else:
        _out("\n".join(report.lines()))
        if sweep is not None:
            where = "log" if offline else "slack"
            _out(f"approval cards: {len(sweep.published)} posted ({where})")
    return 1 if report.failed else 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = _make_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    if args.command in HALT_COMMANDS:
        _log_to_stderr()  # the gateway plugin posts stdout to Slack as it is
        return _run_halt_command(args)
    if args.command == "scan":
        return _scan(args)
    if args.command == "chains":
        return _chains(args)
    if args.command == "ingest":
        return _ingest(args)
    if args.command == "brief":
        return _brief(args)
    if args.command == "propose":
        return _propose(args)
    if args.command == "approve":
        from arc.approvals.cli import run_approve

        _log_to_stderr()
        return run_approve(args)
    if args.command == "execute":
        from arc.execution.cli import run_execute

        _log_to_stderr()
        return run_execute(args)
    if args.command == "reattach":
        from arc.execution.cli import run_reattach

        _log_to_stderr()
        return run_reattach(args)
    if args.command == "reconcile":
        from arc.reconcile.cli import run_reconcile

        _log_to_stderr()
        return run_reconcile(args)
    if args.command == "universe":
        from arc.universe.cli import run_universe

        _log_to_stderr()
        return run_universe(args)
    if args.command == "journal":
        from arc.journal.cli import run_journal

        _log_to_stderr()
        return run_journal(args)
    if args.command == "scorecard":
        from arc.journal.cli import run_scorecard

        _log_to_stderr()
        return run_scorecard(args)
    if args.command == "funnel":
        from arc.journal.cli import run_funnel

        _log_to_stderr()
        return run_funnel(args)
    if args.command == "iv":
        _log_to_stderr()
        if args.iv_command == "backfill" and args.source == "theta":  # E7.13 (D84)
            from arc.backtest.theta_iv_cli import run_theta_backfill

            return run_theta_backfill(args)
        from arc.iv.cli import run_iv

        return run_iv(args)
    if args.command == "live-inputs":
        from arc.live_inputs_cli import run_live_inputs

        _log_to_stderr()
        return run_live_inputs(args)
    if args.command == "betas":
        from arc.betas.cli import run_betas

        _log_to_stderr()
        return run_betas(args)
    if args.command == "correlations":
        from arc.betas.corr_cli import run_correlations

        _log_to_stderr()
        return run_correlations(args)
    if args.command == "ml":
        from arc.ml.cli import run_ml

        _log_to_stderr()
        return run_ml(args)
    if args.command == "market-health":
        from arc.ingest.market_health_cli import run_market_health

        _log_to_stderr()
        return run_market_health(args)
    if args.command == "engine":
        from arc.engine_store.cli import run_engine

        _log_to_stderr()
        return run_engine(args)

    if args.command == "store":
        from arc.store.identity_cli import run_store

        _log_to_stderr()
        return run_store(args)
    if args.command == "robinhood":
        from arc.broker.robinhood.cli import run_robinhood

        _log_to_stderr()
        return run_robinhood(args)
    if args.command == "data":
        from arc.data.quotes_cli import run_data

        _log_to_stderr()
        return run_data(args)
    if args.command == "history":
        from arc.data.history.cli import run_history

        return run_history(args)

    if args.command == "routines":
        from arc.routines.cli import run_routines

        return run_routines(args)

    if args.command == "health":
        from arc.monitoring.cli import run_health

        return run_health(args)

    if args.command == "watch":
        from arc.watcher.cli import run_watch

        _log_to_stderr()
        return run_watch(args)

    if args.command == "context":
        from arc.routines.cli import run_context

        return run_context(args)

    if args.command == "slack":
        from arc.slack.render_cli import run_slack

        return run_slack(args)

    if args.command == "backtest":
        from arc.backtest.cli import run_backtest_cli

        return run_backtest_cli(args)

    if args.command == "research":
        from arc.research.cli import run_research

        return run_research(args)

    if args.command == "exits":
        from arc.exits.cli import run_exits

        _log_to_stderr()
        return run_exits(args)

    if args.command == "budget":
        from arc.budget.cli import run_budget

        _log_to_stderr()
        return run_budget(args)

    if args.command == "positions":
        from arc.positions.cli import run_positions

        _log_to_stderr()
        return run_positions(args)

    if args.command == "tower":
        from arc.tower.cli import run_tower

        _log_to_stderr()
        return run_tower(args)

    if args.command == "remote":
        from arc.remote.cli import run_remote

        _log_to_stderr()
        return run_remote(args)

    if args.command == "config":
        from arc.control.cli import run_config

        _log_to_stderr()
        return run_config(args)

    if args.command == "experiment":
        from arc.experiments.cli import run_experiment

        _log_to_stderr()
        return run_experiment(args)

    logger.info("command.stub", command=args.command)
    print(f"arc {args.command}: not yet implemented")
    return 0


if __name__ == "__main__":
    sys.exit(main())
