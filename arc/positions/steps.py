"""E6.4 intraday chain: ``positions.evaluate → exits.mandatory → broker.execute`` (D19, D56).

D56 (E13.15 cutover): discretionary exits (profit target, time-adjusted target,
remaining-EV floor) and close-to-reallocate swaps are managed by the Research chain
(``quant.exit`` → ``risk.exit`` → ``quant.propose``); this module keeps the marks and
the deterministic mandatory floor, plus the swap helpers ``quant.propose`` uses.

Every step reads and writes through the context store and the audit DB (D16):
no in-memory hand-offs. Nothing here submits an order: every close or swap
open is a normal proposal (gate + ``arc2`` token + approval card), and only the
Broker (:mod:`arc.broker.ladder_job`) submits, via ``arc.execution``, after
approval.

``positions.evaluate`` (deterministic)
    Marks every open structure, reviews it (:func:`arc.positions.evaluate.review_position`)
    and writes one ``position_review`` context entry per position.

``exits.mandatory`` (deterministic, E13.18)
    Turns mandatory review signals (stop, DTE exit, expiry) into close proposals via
    :func:`arc.execution.exits.propose_close`: limit at mid over the D24 band, one
    per structure per ET day, none while one is pending. Halted: nothing proposed.

Swap helpers (used by the ``quant.propose`` close branch): :func:`capacity_candidates`
(today's capacity-only rejections), :func:`_advance_swaps` (a swap whose close FILLED
gets its open proposal; a close that did not fill cancels the swap) and :func:`_cancel`.
"""

from __future__ import annotations

import datetime as _dt
import json
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import structlog

from arc.exits.position import OpenPosition, PositionMarks
from arc.jobs import JobResult
from arc.journal.reasons import Choice, JournalPersona, ReasonCode, Stage
from arc.live_inputs import missing_betas
from arc.models import LegIntent, Structure
from arc.positions.evaluate import ExitSignal, PositionReview, SignalKind, review_position
from arc.positions.reallocate import CapacityCandidate
from arc.utils.calendar import ET

if TYPE_CHECKING:
    import sqlite3

    from arc.book.pricing import PricedStructure
    from arc.exits import ExitConfig
    from arc.gate.halt import HaltSwitch
    from arc.gate.inputs import AccountSnapshot, Portfolio
    from arc.jobs import Handler, JobContext
    from arc.pipeline.env import PipelineEnv

__all__ = [
    "SIGNAL_CODES",
    "evaluate",
    "capacity_candidates",
    "evaluate_step",
    "exits_mandatory",
    "exits_mandatory_step",
    "position_handlers",
]

log = structlog.get_logger(__name__)

SIGNAL_CODES: dict[SignalKind, ReasonCode] = {
    SignalKind.STOP: ReasonCode.EXIT_STOP,
    SignalKind.PROFIT_LOCK: ReasonCode.EXIT_PROFIT_LOCK,
    SignalKind.PROFIT_TARGET: ReasonCode.EXIT_TAKE_PROFIT,
    SignalKind.TIME_ADJUSTED_TARGET: ReasonCode.EXIT_TIME_ADJUSTED,
    SignalKind.DTE_EXIT: ReasonCode.EXIT_DTE,
    SignalKind.EXPIRY: ReasonCode.EXIT_EXPIRY,
    SignalKind.REMAINING_EV_FLOOR: ReasonCode.EXIT_EV_FLOOR,
}

_CLOSE_FILLED = "filled"
_CLOSE_DEAD = ("cancelled", "rejected", "partially_filled")
_REQ_DEAD = ("rejected", "expired", "not_actionable")


# ---------------------------------------------------------------------------
# Shared plumbing
# ---------------------------------------------------------------------------


def _today(ctx: JobContext) -> _dt.date:
    return ctx.now.astimezone(ET).date()


def _eod(ctx: JobContext) -> bool:
    eod_from = _dt.time.fromisoformat(str(ctx.options.get("eod_marks_from", "15:30")))
    return ctx.now.astimezone(ET).time() >= eod_from


def _book(
    ctx: JobContext, env: PipelineEnv, *, closing: bool = False
) -> tuple[Any, AccountSnapshot, Portfolio, HaltSwitch]:
    """Account, gate account snapshot (halt stamped), portfolio, halt switch.

    *closing* (D218): the portfolio is the held legs only, with no market data. Never gate
    an open against it.
    """
    from arc.book.account import account_baseline, account_snapshot
    from arc.book.open_book import build_portfolio, held_portfolio
    from arc.book.order_budget import read_budget
    from arc.book.run import account_inputs
    from arc.gate.halt import HaltSwitch
    from arc.store.repos import HaltRepo

    settings = ctx.settings
    info, positions = account_inputs(ctx, env)
    portfolio = (
        held_portfolio(ctx.conn, positions, now=ctx.now)
        if closing
        else build_portfolio(
            ctx.conn,
            positions,
            env.market,
            now=ctx.now,
            wash_sale_days=settings.wash_sale_days,
            r=settings.scanner_risk_free_rate,
            spot_max_spread_pct=settings.spot_max_spread_pct,
        )
    )
    switch = HaltSwitch(HaltRepo(ctx.conn), now=ctx.now)
    # D32: closes are charged against the full daily cap (the gate's order_budget rule).
    budget = read_budget(ctx, env, settings, now=ctx.clock())
    # E10.2: the profile's day-trade limit on same-day closes (its own store's count).
    from arc.book.account import day_trades_used, live_gate_status, live_opens_today

    dt_rule = settings.profile.day_trades
    account = account_snapshot(
        info,
        ctx.now,
        baseline=account_baseline(ctx.conn, info, ctx.now),
        orders_used_today=budget.budget.used,
        day_trades_used=day_trades_used(
            ctx.conn, ctx.now.astimezone(ET).date(), dt_rule.window_sessions
        ),
        live_gate_met=live_gate_status(ctx.conn, settings, now=ctx.now),  # D70
        live_opens_today=live_opens_today(ctx.conn, settings, now=ctx.now),  # E29.5
    )
    return info, switch.apply(account), portfolio, switch


def _gate_secret(ctx: JobContext, env: PipelineEnv) -> bytes | None:
    """The token secret for a live paper run; ``None`` for dry runs (never mint).

    E5.2b: a run that should mint but cannot raises before any proposal row is
    written, so it alerts instead of storing token-less PASSes nobody can execute.
    """
    if not env.mint_tokens:
        return None
    from arc.book.run import GateSecretMissingError
    from arc.gate.token import TokenError, gate_secret

    try:
        return gate_secret(ctx.settings)
    except TokenError as exc:
        msg = f"cannot mint a gate token: {exc} (set ARC_GATE_SECRET)"
        raise GateSecretMissingError(msg) from exc


def _theta_per_day(priced: PricedStructure, st: Structure, dte: int, r: float) -> float | None:
    """Position theta ($ per unit per calendar day) at current IVs; ``None`` without IVs."""
    from arc.structures import MarketInputs, net_greeks

    if priced.spot is None or dte < 1:
        return None
    ivs: dict[str, float] = {}
    for leg in st.legs:
        c = priced.contracts.get(leg.occ_symbol)
        iv = None if c is None else c.implied_volatility
        if not iv or not float(iv) > 0:
            return None
        ivs[leg.occ_symbol] = float(iv)
    g = net_greeks(st.legs, MarketInputs(spot=priced.spot, r=r, ivs=ivs), dte)
    return float(g.theta)


def _entry_managed_net_ev(conn: sqlite3.Connection, phash: str | None) -> float | None:
    """The open proposal's E2.4 managed Net EV ($ per unit), frozen in its market context."""
    if not phash:
        return None
    row = conn.execute(
        """SELECT json_extract(payload, '$.analytics.exit_model.managed.net_ev')
           FROM market_contexts WHERE proposal_hash = ?
           ORDER BY created_at DESC, rowid DESC LIMIT 1""",
        (phash,),
    ).fetchone()
    return None if row is None or row[0] is None else float(row[0])


def _minutes_since(opened_at: str | None, now: _dt.datetime) -> float | None:
    """Minutes from the open fill (``open_structures.opened_at``) to *now*."""
    if not opened_at:
        return None
    try:
        ts = _dt.datetime.fromisoformat(str(opened_at))
    except ValueError:
        return None
    ts = ts.replace(tzinfo=_dt.UTC) if ts.tzinfo is None else ts
    return max((now - ts).total_seconds() / 60.0, 0.0)


def _reviews(ctx: JobContext) -> dict[str, PositionReview]:
    """This chain's ``position_review`` entries by structure id (latest wins)."""
    out: dict[str, PositionReview] = {}
    for e in ctx.snapshot.of_kind("position_review"):
        r = PositionReview.model_validate(e.payload)
        out[r.structure_id] = r
    return out


# ---------------------------------------------------------------------------
# positions.evaluate
# ---------------------------------------------------------------------------


def evaluate(ctx: JobContext, env: PipelineEnv, *, exit_cfg: ExitConfig | None = None) -> JobResult:
    """Review every open structure; write one ``position_review`` per position."""
    from arc.book.exit_ev import regime_realized_vol
    from arc.control.effective import cost_model, exit_config
    from arc.execution.exits import (
        clear_quote_block,
        close_allowed,
        close_unpriced,
        exit_pending,
        price_close,
    )
    from arc.positions.exit_case import MANDATORY_KINDS
    from arc.positions.marks import stored_peak_pnl
    from arc.store.execution import OpenStructureRepo
    from arc.store.repos import HaltRepo

    settings = ctx.settings
    # D26: exits.yaml / costs.yaml + control-panel overrides carried by the settings
    cfg = exit_cfg or exit_config(settings)
    cost = cost_model(settings)
    today = _today(ctx)
    rows = OpenStructureRepo(ctx.conn).list_open()
    frozen = HaltRepo(ctx.conn).frozen()
    lines: list[str] = []
    errors: list[str] = []
    alerts: list[str] = []
    signals: Counter[str] = Counter()
    reviewed = 0
    for row in rows:
        t = str(row["ticker"])
        st = Structure.model_validate_json(row["structure_json"])
        try:
            priced = price_close(env.market, st, as_of=today)
            mids = {k: float(c.mid) for k, c in priced.contracts.items() if c.mid is not None}
            review = review_position(
                structure_id=str(row["id"]),
                ticker=t,
                position=OpenPosition(
                    structure=st, entry_net=float(row["entry_net"]), contracts=row["contracts"]
                ),
                marks=PositionMarks(
                    as_of=today,
                    leg_mids=mids,
                    leg_spreads=priced.leg_spreads(),
                    spot=priced.spot,
                    iv=priced.atm_iv,
                    r=settings.scanner_risk_free_rate,
                    realized_vol=regime_realized_vol(ctx.snapshot, t),
                    end_of_day=_eod(ctx),
                ),
                exits=cfg,
                cost=cost,
                theta_per_day=_theta(priced, st, today, settings.scanner_risk_free_rate),
                exit_pending=exit_pending(ctx.conn, row),
                entry_managed_net_ev=_entry_managed_net_ev(ctx.conn, row["open_proposal_hash"]),
                minutes_since_fill=_minutes_since(row.get("opened_at"), ctx.now),
                peak_pnl=_peak(
                    stored_peak_pnl(ctx.conn, str(row["id"]), opened_at=row.get("opened_at"))
                ),
                exit_block=settings.exit_block_of(st, row.get("opened_at")),
            )
        except (LookupError, ValueError) as exc:
            errors.append(f"{t}: cannot review ({exc})")
            log.warning("positions.review_failed", ticker=t, structure_id=row["id"], error=str(exc))
            # D218: no quote, so no exit rule can run. Count it like a blocked close: the
            # alert is throttled there and exits.mandatory starts the one-minute retry.
            allowed, _window = close_allowed(row, cfg.positions.expiry_guard, ctx.clock())
            allowed = allowed and str(row["id"]) not in frozen  # E34.4: no retry would close it
            if isinstance(exc, LookupError) and allowed and not exit_pending(ctx.conn, row):
                blocked = close_unpriced(
                    ctx.conn,
                    row=row,
                    error=exc,
                    settings=settings,
                    now=ctx.clock(),
                    persona=JournalPersona.QUANT,
                    run_id=ctx.run_id,
                    fired="review",
                )
                if blocked.alert:
                    alerts.append(blocked.alert)
            else:
                alerts.append(errors[-1])
            continue
        ctx.record_input(
            f"marks:{row['id']}",
            "fixture" if env.offline else "alpaca",
            {"mids": mids, "spot": priced.spot, "atm_iv": priced.atm_iv},
            as_of=priced.spot_as_of or ctx.now,
            count=len(mids),
        )
        with ctx.conn:
            ctx.write("position_review", str(row["id"]), review)
        reviewed += 1
        sig = review.signal
        if not any(s.kind in MANDATORY_KINDS for s in review.signals):
            # Priced, and no required close: end any one-minute retry of this position.
            clear_quote_block(ctx.conn, str(row["id"]))
        if sig is not None:
            signals[sig.kind.value] += 1
        lines.append(
            f"{t} {review.kind or 'structure'} {review.dte} DTE P&L ${review.pnl_total:+,.0f}"
            + (f" -> {sig.kind.value}" if sig else "")
        )
    summary = "; ".join(lines) or "no open positions"
    if errors:
        summary += "; " + "; ".join(errors)
    return JobResult(
        summary=summary,
        metrics={
            "positions": len(rows),
            "reviewed": reviewed,
            "signals": sum(signals.values()),
            **{f"signal_{k}": v for k, v in signals.items()},
            "errors": len(errors),
        },
        notice="; ".join(alerts),
    )


def _peak(p: Decimal | None) -> float | None:
    return None if p is None else float(p)


def _theta(priced: PricedStructure, st: Structure, today: _dt.date, r: float) -> float | None:
    from arc.structures import parse_occ
    from arc.utils.calendar import dte_calendar

    dte = dte_calendar(today, parse_occ(st.legs[0].occ_symbol).expiration)
    try:
        return _theta_per_day(priced, st, dte, r)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# exits.mandatory: the close path
# ---------------------------------------------------------------------------


def _close_on_signals(ctx: JobContext, env: PipelineEnv, kinds: frozenset[SignalKind]) -> JobResult:
    """Propose closes (gate + token + approval card) for positions with a signal in *kinds*.

    The first signal of a review inside *kinds* is the one closed on.
    """
    from arc.control.effective import exit_config
    from arc.execution.exits import (
        close_allowed,
        close_unpriced,
        exit_pending,
        price_close,
        propose_close,
    )
    from arc.store.execution import OpenStructureRepo

    settings = ctx.settings
    guard = exit_config(settings).positions.expiry_guard
    reviews = _reviews(ctx)
    fired: dict[str, ExitSignal] = {}
    for r in reviews.values():
        sig = next((s for s in r.signals if s.kind in kinds), None)
        if sig is not None:
            fired[r.structure_id] = sig
    flagged = [r for r in reviews.values() if r.structure_id in fired]
    if not flagged:
        return JobResult(summary="no exit signals", metrics={"signals": 0, "proposed": 0})
    secret = _gate_secret(ctx, env)
    info, account, portfolio, switch = _book(ctx, env, closing=True)
    if switch.is_halted():
        return JobResult(
            summary=f"halted: {len(flagged)} exit signal(s) not proposed",
            metrics={"signals": len(flagged), "proposed": 0, "halted": True},
        )
    repo = OpenStructureRepo(ctx.conn)
    now = ctx.clock()
    lines: list[str] = []
    errors: list[str] = []
    alerts: list[str] = []
    proposed = passed = quote_blocked = held_back = 0
    closes: list[list[str]] = []
    for rv in flagged:
        row = repo.get(rv.structure_id)
        if row is None or row["status"] != "open":
            continue
        # E11.4 (D73): one close a day outside the expiry guard's closing window, up
        # to attempts_per_day inside it; none for an expired structure or after the
        # expiry-day cutoff (the reconcile settles it).
        allowed, window = close_allowed(row, guard, now)
        if exit_pending(ctx.conn, row) or not allowed:
            continue
        sig = fired[rv.structure_id]
        frozen = switch.frozen_reason(rv.structure_id)
        if frozen is not None:  # E34.4: before any quote work, so no retry starts for it
            held_back += 1
            errors.append(f"{rv.ticker} exit {sig.kind.value} frozen until !resume ({frozen})")
            continue
        st = Structure.model_validate_json(row["structure_json"])
        try:
            priced = price_close(env.market, st, as_of=_today(ctx))
        except (LookupError, ValueError) as exc:
            blocked = close_unpriced(
                ctx.conn,
                row=row,
                error=exc,
                settings=settings,
                now=now,
                persona=JournalPersona.QUANT,
                run_id=ctx.run_id,
                fired=sig.kind.value,
            )
            quote_blocked += 1
            errors.append(blocked.line)
            if blocked.alert:
                alerts.append(blocked.alert)
            continue
        res = propose_close(
            ctx.conn,
            row=row,
            priced=priced,
            thesis=f"Exit ({sig.kind.value}): {sig.detail}; structure {row['id']}",
            reason=sig.kind.value,
            reason_code=SIGNAL_CODES[sig.kind],
            persona=JournalPersona.QUANT,
            close_now_net=rv.close_now_net,
            settings=settings,
            account=account,
            portfolio=portfolio,
            switch=switch,
            now=ctx.clock(),  # E5.2b: quotes were just fetched
            run_id=ctx.run_id,
            write_context=ctx.write,
            secret=secret,
            payload={"review": rv.model_dump(mode="json", exclude={"structure"})},
            close_max_steps=guard.steps if window.in_window else None,
        )
        if res.alert:
            alerts.append(res.alert)
        if res.proposal_hash is None:  # E6.2a: quotes unusable; retried in a minute (D218)
            quote_blocked += 1
            errors.append(res.line)
            continue
        proposed += 1
        passed += res.passed
        lines.append(f"{res.line} ({sig.detail})")
        closes.append([rv.ticker, sig.kind.value, res.proposal_hash])
    notices = [f"exit proposed: {line}" for line in lines if "gate PASS" in line] + alerts
    return JobResult(
        summary="; ".join(lines + errors) or "no exits proposed",
        metrics={
            "signals": len(flagged),
            "proposed": proposed,
            "gate_passed": passed,
            "quote_blocked": quote_blocked,
            **({"frozen": held_back} if held_back else {}),
            "closes": closes,  # E13.13: [ticker, signal, proposal hash] per proposed close
        },
        notice="; ".join(notices),
    )


# ---------------------------------------------------------------------------
# Close-to-reallocate swaps (D19; driven by the quant.propose close branch)
# ---------------------------------------------------------------------------


def capacity_candidates(
    conn: sqlite3.Connection, day: str, *, taken: set[str]
) -> tuple[list[CapacityCandidate], dict[str, dict[str, Any]]]:
    """Today's entries blocked for capacity only, with what re-proposing them needs.

    Two sources, both already in the audit store (no new table):
    ``sizing:budget_exhausted`` journal rows (existing exposure used the budget up;
    they carry ``realloc_source``), and open proposals whose gate decision failed
    only capacity rules (:func:`arc.gate.rules.capacity_rejection`).
    """
    from arc.gate.rules import CapacityRejection, RuleCode, capacity_rejection

    out: list[CapacityCandidate] = []
    sources: dict[str, dict[str, Any]] = {}
    from arc.utils.timestamps import to_db

    start = _dt.datetime.combine(_dt.date.fromisoformat(day), _dt.time(0), tzinfo=ET)
    lo, hi = to_db(start), to_db(start + _dt.timedelta(days=1))
    rows = conn.execute(
        """SELECT id, subject, payload FROM decisions
           WHERE reason_code = ? AND at >= ? AND at < ? ORDER BY at, id""",
        (ReasonCode.SIZING_BUDGET_EXHAUSTED.value, lo, hi),
    ).fetchall()
    for r in rows:
        src = json.loads(r["payload"]).get("realloc_source")
        ref = str(r["id"])
        if not src or ref in taken or not src.get("net_ev") or not src.get("buying_power"):
            continue
        cand = CapacityCandidate(
            source_ref=ref,
            ticker=str(r["subject"]),
            kind=src.get("kind"),
            rejected_for=CapacityRejection.BUYING_POWER,
            violation_codes=[RuleCode.PER_UNDERLYING.value],
            net_ev=float(src["net_ev"]),
            pop=float(src["pop"]),
            buying_power=float(src["buying_power"]),
        )
        out.append(cand)
        sources[ref] = src
    prows = conn.execute(
        """SELECT p.proposal_hash, p.ticker, g.violations_json,
                  (SELECT c.payload FROM context_entries c
                    WHERE c.kind = 'proposal' AND c.run_id = p.run_id AND c.subject = p.ticker
                    ORDER BY c.created_at DESC, c.rowid DESC LIMIT 1) AS ctx
           FROM proposals p JOIN gate_decisions g ON g.proposal_hash = p.proposal_hash
           WHERE p.day = ? AND p.kind = 'open' AND p.swap_id IS NULL AND g.passed = 0
           ORDER BY p.created_at, p.rowid""",
        (day,),
    ).fetchall()
    for r in prows:
        ref = str(r["proposal_hash"])
        why = capacity_rejection(json.loads(r["violations_json"] or "[]"))
        if why is None or ref in taken or r["ctx"] is None:
            continue
        payload = json.loads(r["ctx"])
        model = payload.get("exit_model") or {}
        managed = model.get("managed") or {}
        st = payload["structure"]
        bp = st.get("buying_power") or st.get("max_loss")
        if managed.get("net_ev") is None or not bp:
            continue
        codes = sorted({v.split(":", 1)[0].strip() for v in json.loads(r["violations_json"])})
        out.append(
            CapacityCandidate(
                source_ref=ref,
                ticker=str(r["ticker"]),
                kind=st.get("kind"),
                rejected_for=why,
                violation_codes=codes,
                net_ev=float(managed["net_ev"]),
                pop=float(managed["pop"]),
                buying_power=float(bp),
            )
        )
        sources[ref] = {
            "candidate_id": payload["candidate_id"],
            "thesis": payload["thesis"],
            "quant": payload["quant"],
            "risk_narrative": payload.get("risk_narrative", ""),
            "suggestion": int(payload["sizing"]["contracts"]),
            "kind": st.get("kind"),
            "legs": [[leg["occ_symbol"], leg["side"], leg["ratio"]] for leg in st["legs"]],
        }
    return out, sources


def _advance_swaps(
    ctx: JobContext,
    env: PipelineEnv,
    book: tuple[Any, AccountSnapshot, Portfolio, HaltSwitch],
    secret: bytes | None,
) -> list[str]:
    """Move ``closing`` swaps on: close filled → propose the open; close dead → cancel."""
    from arc.store.swaps import SwapRepo

    repo = SwapRepo(ctx.conn)
    lines: list[str] = []
    for sw in repo.by_status("closing"):
        close_hash = sw["close_proposal_hash"]
        req = ctx.conn.execute(
            "SELECT status FROM approval_requests WHERE proposal_hash = ?", (close_hash,)
        ).fetchone()
        ex = ctx.conn.execute(
            "SELECT status FROM executions WHERE proposal_hash = ?", (close_hash,)
        ).fetchone()
        gate = ctx.conn.execute(
            """SELECT passed FROM gate_decisions WHERE proposal_hash = ?
               ORDER BY decided_at DESC, rowid DESC LIMIT 1""",
            (close_hash,),
        ).fetchone()
        why: str | None = None
        if gate is not None and not gate["passed"]:
            why = "close failed the gate"
        elif req is not None and req["status"] in _REQ_DEAD:
            why = f"close approval {req['status']}"
        elif ex is not None and ex["status"] in _CLOSE_DEAD:
            why = f"close {ex['status']}"
        elif ex is not None and ex["status"] == _CLOSE_FILLED:
            lines.append(_open_leg(ctx, env, sw, book, secret))
            continue
        elif sw["day"] != _today(ctx).isoformat():
            why = "close did not fill by the end of its day"
        if why is not None:
            _cancel(ctx, sw, why)
            lines.append(f"swap {sw['id']} cancelled: {why}")
    return lines


def _cancel(ctx: JobContext, sw: dict[str, Any], why: str) -> None:
    from arc.journal.store import JournalStore
    from arc.store.swaps import SwapRepo

    with ctx.conn:
        SwapRepo(ctx.conn).update(
            sw["id"], status="cancelled", now=ctx.now, detail=why, commit=False
        )
        JournalStore(ctx.conn).record(
            persona=JournalPersona.RISK,
            stage=Stage.REALLOCATE,
            subject=sw["open_ticker"],
            choice=Choice.CANCELLED,
            reason_code=ReasonCode.REALLOC_CANCELLED,
            reason_text=f"swap {sw['id']}: {why}; the open is not proposed",
            proposal_hash=sw["close_proposal_hash"],
            payload={"swap_id": sw["id"]},
            at=ctx.now,
            run_id=ctx.run_id,
            chain_run_id=ctx.chain_run_id,
        )
    log.info("positions.swap_cancelled", swap_id=sw["id"], why=why)


def _open_leg(
    ctx: JobContext,
    env: PipelineEnv,
    sw: dict[str, Any],
    book: tuple[Any, AccountSnapshot, Portfolio, HaltSwitch],
    secret: bytes | None,
) -> str:
    """The close filled: re-price, re-size (D18 + S-7), gate and card the swap's open."""
    from arc.book.account import live_loss_cap, live_size_cap
    from arc.book.gate_inputs import (
        cluster_correlations,
        cluster_matrix,
        gate_earnings,
        market_snapshot,
        market_trend,
        proposal_betas,
    )
    from arc.book.open_book import portfolio_names
    from arc.book.pricing import limit_price, price_structure
    from arc.gate.halt import evaluate_with_halt
    from arc.gate.rules import grid_for, proposal_hash
    from arc.gate.token import issue_token
    from arc.journal.store import JournalStore
    from arc.models import Proposal, QuantMetrics, Sizing
    from arc.sizing import (
        apply_live_cap,
        band_for,
        cash_fit_enabled,
        existing_max_loss,
        fit_available,
        fit_per_contract,
        portfolio_alloc_tier,
        portfolio_open_risk,
        size_contracts,
        worst_loss_per_contract,
    )
    from arc.store.repos import GateDecisionRepo, ProposalRepo
    from arc.store.swaps import SwapRepo

    settings = ctx.settings
    info, account, portfolio, switch = book
    src = json.loads(sw["suggestion_json"])["source"]
    t = sw["open_ticker"]
    # E29.6b: live never sizes a cap on the default beta 1.0
    if no_beta := missing_betas(ctx.conn, [t, *portfolio_names(portfolio)], _today(ctx)):
        why = f"no current beta for {', '.join(no_beta)}"
        _cancel(ctx, sw, why)
        return f"swap {sw['id']} cancelled: {why}"
    try:
        priced = price_structure(
            env.market,
            [(o, LegIntent(s), int(n)) for o, s, n in src["legs"]],
            as_of=_today(ctx),
            r=settings.scanner_risk_free_rate,
            spot_max_spread_pct=settings.spot_max_spread_pct,
        )
    except (LookupError, ValueError) as exc:
        _cancel(ctx, sw, f"open could not be re-priced ({exc})")
        return f"swap {sw['id']} cancelled: open could not be re-priced"
    st = priced.structure
    now = ctx.clock()  # E5.2b: judge quote age against a clock read after the fetch
    earnings = gate_earnings(ctx.conn, settings, [t], _today(ctx), now=now)
    market = market_snapshot(
        priced.contracts,
        earnings,
        {t: priced.spot},
        proposal_betas(ctx.conn, [t], _today(ctx)),
        quote_ref_time=priced.quote_ref_times(now),  # E10.2d: paired arm replay
        trend=market_trend(ctx.conn, settings, now=now),  # D131 (E28.2)
        correlations=cluster_correlations(  # D131 (E28.5)
            cluster_matrix(ctx.conn, settings, today=_today(ctx)), t, portfolio_names(portfolio)
        ),
    )
    limit = limit_price(st.net_debit_credit, grid_for(st.legs, market, settings))
    band = band_for(st, limit, market, settings)
    # E22.3 (D97) / D129: fit the open to settled cash (cash profiles) or options
    # buying power (margin); None per contract = unbounded max loss, no fit.
    per_fit = fit_per_contract(st, band, settings) if cash_fit_enabled(settings) else None
    tier = portfolio_alloc_tier(portfolio, info.equity, settings)
    risk = portfolio_open_risk(portfolio, info.equity, settings)  # D131 (E28.3)
    size = size_contracts(
        suggestion=int(src["suggestion"]),
        max_loss_per_contract=worst_loss_per_contract(st, band),
        equity=info.equity,
        cap_pct=tier.pct,  # D116: the gate's tier for this book
        existing_max_loss=existing_max_loss(portfolio, t),
        cap_label=tier.describe(),
        cash_available=fit_available(account, settings) if per_fit is not None else None,
        cash_per_contract=per_fit,
        open_risk_headroom=risk.headroom if risk.shown else None,
    )
    # D70: a live swap open is clamped like any live open (closes never are).
    size = apply_live_cap(
        size, live_size_cap(settings, account), info.equity, max_loss_cap=live_loss_cap(settings)
    )
    if not size.trade:
        _cancel(ctx, sw, f"open no longer fits after the close ({size.reason})")
        return f"swap {sw['id']} cancelled: {size.reason}"
    quant = QuantMetrics.model_validate(src["quant"])
    proposal = Proposal(
        candidate_id=str(src["candidate_id"]),
        structure=st,
        thesis=f"{src['thesis']} (swap {sw['id']}: reallocated from {sw['close_ticker']})",
        quant=quant,
        risk_narrative=str(src.get("risk_narrative", "")),
        sizing=Sizing(
            contracts=size.contracts,
            notional=size.max_loss_total,
            pct_equity=min(size.pct_equity, 1.0),
        ),
        expires_at=now + _dt.timedelta(seconds=settings.approval_ttl_seconds),
        limit_price=limit,
    )
    decision = evaluate_with_halt(
        switch, proposal, account, portfolio, settings, market=market, now=now, band=band
    )
    if secret is not None and decision.passed:
        decision = issue_token(decision, proposal, secret=secret, now=now, band=band)
    phash = proposal_hash(proposal)
    day = _today(ctx).isoformat()
    with ctx.conn:
        ProposalRepo(ctx.conn).insert(
            candidate_id=proposal.candidate_id,
            proposal_hash=phash,
            structure_json=st.model_dump_json(),
            thesis=proposal.thesis,
            quant_json=proposal.quant.model_dump_json(),
            risk_narrative=proposal.risk_narrative,
            sizing_json=proposal.sizing.model_dump_json(),
            expires_at=proposal.expires_at.isoformat(),
            created_at=now.isoformat(),
            run_id=ctx.run_id,
            day=day,
            ticker=t,
            kind="open",
            swap_id=sw["id"],
            commit=False,
        )
        GateDecisionRepo(ctx.conn).insert(
            proposal_hash=phash,
            passed=decision.passed,
            violations=decision.violations,
            token=decision.token,
            account_snapshot=decision.account_snapshot,
            ref_time=decision.ref_time,
            decided_at=now.isoformat(),
            run_id=ctx.run_id,
            commit=False,
        )
        SwapRepo(ctx.conn).update(
            sw["id"], status="open_proposed", now=ctx.now, open_proposal_hash=phash, commit=False
        )
        JournalStore(ctx.conn).record(
            persona=JournalPersona.RISK,
            stage=Stage.REALLOCATE,
            subject=t,
            choice=Choice.SELECTED if decision.passed else Choice.FAILED,
            reason_code=ReasonCode.REALLOC_OPEN_PROPOSED,
            reason_text=proposal.thesis
            + ("" if decision.passed else f"; gate: {'; '.join(decision.violations)}"),
            proposal_hash=phash,
            payload={
                "swap_id": sw["id"],
                "sizing": size.model_dump(mode="json"),
                "band": band.model_dump(mode="json"),
            },
            at=ctx.now,
            run_id=ctx.run_id,
            chain_run_id=ctx.chain_run_id,
        )
        ctx.write("proposal", t, proposal)
    verdict = "PASS" if decision.passed else f"FAIL ({'; '.join(decision.violations)})"
    log.info("positions.swap_open_proposed", swap_id=sw["id"], proposal_hash=phash)
    return f"swap {sw['id']} open {t} x{size.contracts} limit {limit:+} gate {verdict}"


# ---------------------------------------------------------------------------
# Handler entry points
# ---------------------------------------------------------------------------


def _env(ctx: JobContext) -> PipelineEnv:
    from arc.pipeline.env import LazyEnv

    return cast("PipelineEnv", LazyEnv(ctx))


def evaluate_step(ctx: JobContext) -> JobResult:
    return evaluate(ctx, _env(ctx))


# ---------------------------------------------------------------------------
# Expiry guard (E11.4, D73): not flat by DTE 1, the expiry-day cutoff
# ---------------------------------------------------------------------------

EXPIRY_ACTOR = "arc:expiry"


@dataclass
class ExpirySweep:
    lines: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


def _once(ctx: JobContext, key: str) -> bool:
    """True the first time *key* is seen (``routine_state``); records it."""
    from arc.routines.runs import RoutineStateRepo

    state = RoutineStateRepo(ctx.conn)
    if state.get(key) is not None:
        return False
    state.set(key, "1", now=ctx.clock())
    return True


def _leg_lines(st: Structure, spot: float | None, dne: set[str]) -> list[str]:
    """Per still-held leg: moneyness vs spot and what Alpaca is expected to do."""
    from arc.exits.expiry import intrinsic
    from arc.structures import parse_occ

    out: list[str] = []
    for leg in st.legs:
        occ = parse_occ(leg.occ_symbol)
        side = "long" if leg.side == LegIntent.LONG else "short"
        if spot is None:
            out.append(f"{side} {occ.format()}: no spot (moneyness unknown)")
            continue
        itm = intrinsic(occ.kind, occ.strike, Decimal(str(spot))) > 0
        if occ.format() in dne:
            action = "DNE requested: should expire unexercised"
        elif side == "long":
            action = (
                "ITM: Alpaca auto-exercises (or sells out if buying power is short)"
                if itm
                else "OTM: expires worthless"
            )
        else:
            action = "ITM: expect assignment" if itm else "OTM: expected to expire"
        out.append(
            f"{side} {occ.format()} vs spot {spot:.2f} ({'ITM' if itm else 'OTM'}): {action}"
        )
    return out


def expiry_sweep(ctx: JobContext, env: PipelineEnv) -> ExpirySweep:
    """E11.4 (D73) rules 3 and 4, run by ``exits.mandatory`` every tick.

    - Rule 3: a structure still open from ``session_close(flat_by) - 15 min`` on
      -> journal ``exit:expiry_guard``, owner alert and an opens-only halt (actor
      ``arc:expiry``), once per structure per ET session.
    - Rule 4: the first tick at/after the expiry-day cutoff -> per-leg alert
      (moneyness, expected Alpaca action) and a do-not-exercise instruction for
      the long legs ``dne_candidates`` picks (paper only, never on a dry run),
      once per structure.

    Never proposes, never prices a chain; reads only spot for the cutoff lines.
    """
    from arc.control.effective import exit_config
    from arc.data.base import market_spot
    from arc.execution.exits import structure_expiry
    from arc.execution.instructions import do_not_exercise
    from arc.exits.expiry import closing_window, dne_candidates, not_flat
    from arc.gate.halt import HaltSwitch
    from arc.journal.store import JournalStore
    from arc.store.execution import OpenStructureRepo
    from arc.store.repos import HaltRepo

    out = ExpirySweep(metrics={"not_flat": 0, "cutoff": 0, "dne_sent": 0, "halts": 0})
    guard = exit_config(ctx.settings).positions.expiry_guard
    now = ctx.clock()
    today = now.astimezone(ET).date()
    day = today.isoformat()
    switch = HaltSwitch(HaltRepo(ctx.conn), now=now)
    journal = JournalStore(ctx.conn)
    for row in OpenStructureRepo(ctx.conn).list_open():
        sid, ticker = str(row["id"]), str(row["ticker"])
        st = Structure.model_validate_json(row["structure_json"])
        window = closing_window(structure_expiry(st), today, guard)
        if not window.in_window or window.dte < 0:
            continue
        if not_flat(window, now) and _once(ctx, f"expiry_guard:not_flat:{sid}:{day}"):
            out.metrics["not_flat"] += 1
            why = (
                f"{ticker} not flat: expires {window.expiry} (DTE {window.dte}), "
                f"flat-by {window.flat_by} (structure {sid[:8]})"
            )
            with ctx.conn:
                journal.record(
                    persona=JournalPersona.QUANT,
                    stage=Stage.EXIT,
                    subject=ticker,
                    choice=Choice.NOTED,
                    reason_code=ReasonCode.EXIT_EXPIRY_GUARD,
                    reason_text=why,
                    payload={"structure_id": sid, "window": window.model_dump(mode="json")},
                    at=now,
                    run_id=ctx.run_id,
                )
            halt = switch.halt_opens_once(
                actor=EXPIRY_ACTOR, reason=f"expiry guard: {why}", now=now, run_id=ctx.run_id
            )
            out.metrics["halts"] += halt is not None
            out.lines.append(f"expiry guard: {why}")
            out.alerts.append(
                f"NOT FLAT: {why}. New opens halted (opens-only, {EXPIRY_ACTOR}); exits keep "
                "running; close it or `!resume` once it is flat"
            )
        if (
            window.cutoff is not None
            and now.astimezone(ET) >= window.cutoff
            and _once(ctx, f"expiry_guard:cutoff:{sid}:{day}")
        ):
            out.metrics["cutoff"] += 1
            try:
                spot = market_spot(env.market, ticker, today).price
            except Exception as exc:  # noqa: BLE001 - no spot: no DNE (fail safe), still alert
                log.warning("expiry_guard.spot_failed", ticker=ticker, error=str(exc))
                spot = None
            occs = dne_candidates(st, None if spot is None else Decimal(str(spot)), guard)
            sent: set[str] = set()
            for occ in occs:
                res = do_not_exercise(
                    ctx.conn,
                    env.broker,
                    occ=occ,
                    ticker=ticker,
                    structure_id=sid,
                    settings=ctx.settings,
                    now=now,
                    expiry_day=window.expiry,
                    cutoff=window.cutoff,
                    held_long=True,  # a long leg of an open structure (dne_candidates)
                    dry_run=not env.mint_tokens,
                    run_id=ctx.run_id,
                )
                if res.sent:
                    sent.add(occ)
            out.metrics["dne_sent"] += len(sent)
            legs = _leg_lines(st, spot, sent)
            text = (
                f"{ticker} expiry-day cutoff {window.cutoff:%H:%M} ET passed, still open "
                f"(structure {sid[:8]}): no more close proposals; " + "; ".join(legs)
            )
            with ctx.conn:
                journal.record(
                    persona=JournalPersona.QUANT,
                    stage=Stage.EXIT,
                    subject=ticker,
                    choice=Choice.NOTED,
                    reason_code=ReasonCode.EXIT_EXPIRY_GUARD,
                    reason_text=text,
                    payload={
                        "structure_id": sid,
                        "spot": spot,
                        "dne_candidates": occs,
                        "dne_sent": sorted(sent),
                        "legs": legs,
                    },
                    at=now,
                    run_id=ctx.run_id,
                )
            out.lines.append(f"expiry cutoff: {ticker} {sid[:8]}")
            out.alerts.append(text)
    return out


def exits_mandatory(ctx: JobContext, env: PipelineEnv) -> JobResult:
    """``exits.mandatory`` (E13.18, D56): the deterministic safety floor.

    Closes on mandatory signals only (stop, DTE exit, expiry), before any LLM step,
    whatever Research / Quant / Risk say or whether they run. Discretionary signals
    (profit target, time-adjusted target, remaining-EV floor) are left to the
    Research exit path. Gate ``closing=True``, band, token, approval card, one
    attempt per structure per ET day, nothing while an exit is pending: running it
    in both the 10-min and the 30-min chain is idempotent. An opens-only halt changes
    nothing here; under a full stop nothing is proposed.

    D218: a position without a usable quote starts the one-minute retry
    (:func:`arc.positions.retry.start_retry`).
    """
    from arc.execution.exits import quote_blocked
    from arc.positions.exit_case import MANDATORY_KINDS
    from arc.positions.retry import start_retry
    from arc.slack.digests import exits_mandatory_summary

    res = _close_on_signals(ctx, env, MANDATORY_KINDS)
    res.metrics["mandatory"] = True
    if res.summary == "no exit signals":
        res.summary = exits_mandatory_summary([])
    elif res.metrics.get("closes"):
        # E13.13: ticker · signal · proposal id per proposed close (gate detail: journal)
        res.summary = exits_mandatory_summary([tuple(c) for c in res.metrics["closes"]])
    else:
        res.summary = f"mandatory exits: {res.summary}"
    # E11.4 (D73): the expiry guard's not-flat alert / opens-only halt and the
    # expiry-day cutoff (DNE, per-leg alert), after this tick's close proposals.
    sweep = expiry_sweep(ctx, env)
    if sweep.lines:
        res.summary += "; " + "; ".join(sweep.lines)
    if sweep.alerts:
        res.notice = "; ".join([n for n in (res.notice, *sweep.alerts) if n])
    if any(sweep.metrics.values()):
        res.metrics["expiry_guard"] = sweep.metrics
    if env.mint_tokens and quote_blocked(ctx.conn):
        res.metrics["quote_retry"] = start_retry(ctx)
    return res


def exits_mandatory_step(ctx: JobContext) -> JobResult:
    return exits_mandatory(ctx, _env(ctx))


def position_handlers(env: PipelineEnv) -> dict[str, Handler]:
    """Dispatcher overrides binding the E6.4 chain to one *env* (fixtures / dry runs)."""
    return {
        "positions.evaluate": lambda ctx: evaluate(ctx, env),
        "exits.mandatory": lambda ctx: exits_mandatory(ctx, env),
    }
