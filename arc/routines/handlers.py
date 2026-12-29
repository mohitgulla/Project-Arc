"""Handler contract for routine jobs and the built-in source/persona handlers.

A handler is ``Callable[[JobContext], JobResult]``. It reads what it needs from
``ctx.snapshot`` (already recorded on the run) and writes every output through
``ctx.write`` so the entry ids land in ``routine_runs.outputs``. Handlers never
hand results to each other in memory (D16).

Resolution order for a job/step name (see :func:`resolve_handler`):

1. ``handler: "package.module:function"`` in routines.yaml,
2. an exact entry in :data:`BUILTIN_HANDLERS`,
3. the name's first dotted segment (``youtube.stockedup`` -> ``youtube``), so a
   new channel is a YAML-only change,
4. otherwise :func:`not_implemented`, which records the run as ``skipped``
   (persona handlers owned by later cards).
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from arc.context.store import ContextEntry, ContextSnapshot, ContextStore
from arc.utils.calendar import ET

if TYPE_CHECKING:
    import datetime as _dt
    import sqlite3
    from collections.abc import Mapping

    from pydantic import BaseModel

    from arc.config import ArcSettings
    from arc.context.kinds import ScoutReadPayload
    from arc.context.ttl import Ttl
    from arc.data.base import MarketDataProvider
    from arc.ingest.earnings_check import DataReader
    from arc.ingest.llm import PersonaLLM
    from arc.ingest.scalp import ScalpRunResult
    from arc.models import RawDoc
    from arc.monitoring.alerts import OpsNotifier
    from arc.routines.config import JobKind, RoutinesConfig, StepSpec
    from arc.routines.manifest import ExternalInput
    from arc.routines.runs import RoutineEvent
    from arc.slack.blocks import CardView
    from arc.universe.guard import UniverseGuard
    from arc.universe.tiers import ActiveUniverse

log = structlog.get_logger(__name__)


class JobSkippedError(Exception):
    """Raised by a handler to record its run as ``skipped`` (not a failure).

    ``notice`` (optional) is posted to the day thread like :attr:`JobResult.notice`:
    for a skip a human must act on (E4.1d: no earnings API key), deduped by the handler.
    """

    def __init__(self, *args: object, notice: str = "", continue_chain: bool = False) -> None:
        super().__init__(*args)
        self.notice = notice
        # E13.9: an optional chain step (quant.revise) skipping itself does not stop
        # the chain; the next step runs as if it had succeeded.
        self.continue_chain = continue_chain


class ContractViolationError(RuntimeError):
    """A job wrote a context kind outside its declared ``writes`` (D27, fail-closed).

    Not caught by handlers: the dispatcher records the run as ``failed`` and alerts.
    """


@dataclass
class JobResult:
    """What a handler reports back. ``metrics`` feed trigger conditions.

    ``summary`` is the one-line heartbeat (and the notification fallback text);
    ``card`` is the optional E5.5 digest card posted under ``notify: card``.
    ``notice`` (optional) is posted to the day thread immediately, even for a
    quiet job: use it for things a human must see now (e.g. a daily-loss halt).
    """

    summary: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    card: CardView | None = None
    notice: str = ""
    # E5.9 (D33): an OK result that ends the chain here (e.g. Research found no trade:
    # no Quant/Risk LLM calls). Recorded as ``metrics["stop_chain"]`` for the audit trail.
    stop_chain: bool = False
    # E10.5 (D44): further cards posted to the day thread after this run's own post,
    # one message each (e.g. one stop card per stopped experiment).
    extra_cards: list[CardView] = field(default_factory=list)


@dataclass(frozen=True)
class RunEnv:
    """How this dispatcher process was started (D34: what a spawned Broker inherits).

    ``db_path`` / ``config_path`` / ``lock_dir`` are the CLI's ``--db`` /
    ``--config`` / ``--lock-dir`` (None = the defaults); ``slack`` is False under
    ``--no-slack`` or a dry run.
    """

    db_path: str | None = None
    config_path: str | None = None
    lock_dir: str | None = None
    slack: bool = False


@dataclass
class JobContext:
    """Everything a handler may use. Created by the dispatcher per run."""

    job: str
    kind: JobKind
    spec: StepSpec
    run_id: str
    chain_run_id: str | None
    scheduled_for: _dt.datetime
    now: _dt.datetime
    conn: sqlite3.Connection
    snapshot: ContextSnapshot
    routines: RoutinesConfig
    event: RoutineEvent | None = None
    settings_factory: Callable[[], ArcSettings] | None = None
    outputs: list[str] = field(default_factory=list)
    external_inputs: list[ExternalInput] = field(default_factory=list)
    _settings: ArcSettings | None = None
    # Wall clock for steps that judge data age (E5.2b). ``now`` is the tick/chain
    # start time and stays the idempotency key; ``clock()`` is "now, really".
    clock_fn: Callable[[], _dt.datetime] | None = None
    # D34: the process environment a handler needs to hand work to a subprocess.
    run_env: RunEnv = field(default_factory=RunEnv)
    # Why this run started: schedule | manual | manual:<what> | event:<name> | chain:<root>.
    reason: str = "schedule"
    # E11.2 (D72): "this run is still working" (a ladder calls it on every poll);
    # the dispatcher wires it to ``routine_runs.heartbeat_at``.
    heartbeat: Callable[[], None] = field(default=lambda: None)

    @property
    def is_loop_run(self) -> bool:
        """D31: a scheduled slot of the trading-loop persona (never a manual run)."""
        return self.reason == "schedule" and self.routines.is_loop(self.job)

    @property
    def clock(self) -> Callable[[], _dt.datetime]:
        """Fresh time source; defaults to the frozen ``now`` (tests, replays, ``--now``)."""
        if self.clock_fn is not None:
            return self.clock_fn
        return lambda: self.now

    @property
    def settings(self) -> ArcSettings:
        if self._settings is None:
            if self.settings_factory is not None:
                self._settings = self.settings_factory()
            else:
                from arc.control.effective import effective_settings

                self._settings = effective_settings(self.conn)  # D26 overrides
        return self._settings

    @property
    def options(self) -> dict[str, Any]:
        return self.spec.options

    def record_input(
        self,
        name: str,
        source: str,
        payload: object,
        *,
        as_of: _dt.datetime | None = None,
        count: int | None = None,
        digest: str | None = None,
    ) -> ExternalInput:
        """Record market/broker/DB data this run used (D27 run manifest).

        Only the sha256 of *payload*'s canonical JSON is kept, never the data.
        *digest* (E12.2) records a digest the caller computed instead, e.g. the
        sha256 of a fetched page's raw bytes.
        """
        from arc.routines.manifest import ExternalInput
        from arc.routines.manifest import digest as _digest

        item = ExternalInput(
            name=name,
            source=source,
            as_of=as_of,
            digest=digest or _digest(payload),
            count=count,
        )
        self.external_inputs.append(item)
        return item

    def write(
        self,
        kind: str,
        subject: str,
        payload: BaseModel | Mapping[str, object],
        *,
        valid_from: _dt.datetime | None = None,
        ttl: Ttl | None = None,
    ) -> ContextEntry:
        """Append a context entry using this job's TTL/supersede policy.

        *ttl* (D47) shortens the policy TTL for this one entry (e.g. a story built
        from 6h-fresh news); it can never lengthen it: the earlier expiry wins.

        Raises :class:`ContractViolationError` (nothing is written) when *kind*
        is not in the job's declared ``writes`` (D27, fail-closed).
        """
        declared = list(self.spec.writes or [])
        if kind not in declared:
            log.error("context.write_rejected", job=self.job, kind=kind, declared=declared)
            msg = f"job {self.job!r} wrote kind {kind!r} not in its declared writes {declared}"
            raise ContractViolationError(msg)
        policy = self.routines.context_policy(kind, self.job)
        eff = policy.ttl
        if ttl is not None:
            from arc.context.categories import earliest_ttl

            at = valid_from or self.now
            eff = earliest_ttl([t for t in (policy.ttl, ttl) if t is not None], at)
        entry = ContextStore(self.conn).write(
            kind=kind,
            subject=subject,
            payload=payload,
            produced_by=self.job,
            ttl=eff,
            supersede=policy.supersede,
            run_id=self.run_id,
            chain_run_id=self.chain_run_id,
            valid_from=valid_from,
            now=self.now,
        )
        self.outputs.append(entry.id)
        return entry


Handler = Callable[[JobContext], JobResult]


# ---------------------------------------------------------------------------
# Built-in handlers
# ---------------------------------------------------------------------------


def not_implemented(ctx: JobContext) -> JobResult:
    """Placeholder for persona steps whose runner lands in a later card."""
    msg = f"no handler registered for {ctx.job!r} yet"
    raise JobSkippedError(msg)


def _doc_refs(ctx: JobContext, docs: list[RawDoc]) -> int:
    from arc.context.kinds import RawDocRefPayload

    written = 0
    for doc in docs:
        row = ctx.conn.execute(
            "SELECT id FROM raw_docs WHERE content_hash = ?", (doc.content_hash,)
        ).fetchone()
        if row is None:  # pragma: no cover - fetchers return stored docs only
            continue
        # One subject per document: refs from the same job must not supersede
        # each other. The producing job is recorded in ``produced_by``.
        ctx.write(
            "raw_doc_ref",
            row["id"],
            RawDocRefPayload(
                doc_id=row["id"],
                source=doc.source,
                url=doc.url,
                published_at=doc.published_at.isoformat(),
            ),
        )
        written += 1
    return written


def _source_result(ctx: JobContext, docs: list[RawDoc]) -> JobResult:
    ctx.record_input(
        "raw_docs",
        ctx.job.split(".", 1)[0],  # upstream source (rss, edgar, youtube, ...)
        sorted(d.content_hash for d in docs),
        as_of=ctx.now,
        count=len(docs),
    )
    n = _doc_refs(ctx, docs)
    return JobResult(summary=f"{n} new doc{'s' if n != 1 else ''}", metrics={"new_docs": n})


def registry_label(ctx: JobContext, key: str) -> str:
    """Display label of registry source *key* (D55: retired keys keep their label)."""
    from arc.ingest.sources import SourceRegistry

    return SourceRegistry.from_routines(ctx.routines).spec_for(key).display


def rss_source(ctx: JobContext) -> JobResult:
    """RSS feeds; each feed is its own D30 source (``source_key`` on every doc).

    D47: entries older than their feed's category ``max_age`` are never stored.
    D55: entries a feed's ``title_exclude`` / ``title_include`` filters out are stored
    closed ``filtered`` (no ``raw_doc_ref``); per-feed ``new`` / ``filtered`` counts
    land in the run's metrics (``new_<feed>`` / ``filtered_<feed>``).
    """
    from arc.ingest.rss import fetch_rss_feeds
    from arc.ingest.sources import FeedSpec, SourceRegistry

    feeds = [FeedSpec.parse(f) for f in ctx.options.get("feeds") or []]
    keys: dict[str, str] = {}
    ages: dict[str, Ttl] = {}
    if feeds:
        keys = {f.url: f.key for f in feeds}
        reg = SourceRegistry.from_routines(ctx.routines)
        ages = {f.url: reg.max_age_for(f.key) for f in feeds if f.key in reg.sources}
    fetched = fetch_rss_feeds(
        ctx.conn,
        ctx.settings,
        feeds=[f.url for f in feeds],
        source_keys=keys,
        max_ages=ages,
        feed_specs={f.url: f for f in feeds},
        now=ctx.now,
    )
    res = _source_result(ctx, fetched.docs)
    n_filtered = sum(fetched.filtered.values())
    per_feed = [f"{k} {fetched.new[k]}" for k in keys.values() if fetched.new[k]]
    summary = res.summary
    if per_feed:
        summary += f" ({', '.join(per_feed)})"
    if n_filtered:
        summary += f", {n_filtered} filtered"
    metrics: dict[str, Any] = {**res.metrics, "filtered": n_filtered}
    metrics.update({f"new_{k}": n for k, n in fetched.new.items()})
    metrics.update({f"filtered_{k}": n for k, n in fetched.filtered.items()})
    return JobResult(summary=summary, metrics=metrics)


def _data_result(ctx: JobContext, name: str, source: str, payload: object, n: int) -> None:
    ctx.record_input(name, source, payload, as_of=ctx.now, count=n)


def _store_file(conn: sqlite3.Connection) -> Path | None:
    """The file behind the store connection (``main`` database); ``None`` in memory."""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main" and row[2]:
            return Path(row[2])
    return None


def _update_vix_history(ctx: JobContext, cboe: Mapping[str, Mapping[_dt.date, float]]) -> str:
    """E32.4: merge Cboe's VIX and VIX3M closes into ``market_index/`` next to the store."""
    from arc.ingest.options_data import FRED_SERIES
    from arc.research.closes import update_index_closes

    store = _store_file(ctx.conn)
    if store is None:
        return ""
    added = [
        f"{index} +{update_index_closes(store.parent, index, cboe[index])} to {max(cboe[index])}"
        for index in FRED_SERIES
        if cboe.get(index)
    ]
    return " · history " + ", ".join(added) if added else ""


def vol_term_source(ctx: JobContext, get: Callable[[str, str], bytes] | None = None) -> JobResult:
    """E4.5: VIX9D / VIX / VIX3M / VVIX closes -> one ``vol_term`` entry, and the VIX and
    VIX3M history files the research code reads (E32.4).

    E14.2 (D60): a slot wants one session (:func:`arc.utils.calendar.completed_session`).
    Cboe is read first, then FRED for VIX and VIX3M. When that session's VIX or VIX3M is
    still missing, the evening slot is skipped and the morning one fails, so it alerts.
    An older close newer than the stored one is still stored, under its own date; it does
    not count as the session's, so the next slot still runs.
    """
    from arc.ingest.options_data import fetch_vol_closes, vol_term_payload
    from arc.utils.calendar import completed_session

    slot = ctx.scheduled_for.astimezone(ET)
    cu = getattr(ctx.spec, "catch_up", None)  # chain steps (StepSpec) carry none
    want = completed_session(slot) if cu is not None and cu.per_session else None
    closes = fetch_vol_closes(want, get=get, contact_ua=ctx.settings.edgar_user_agent)
    payload = vol_term_payload(
        closes,
        until=want,
        band=float(ctx.options.get("flat_band", 0.02)),
        fetched_at=ctx.clock().astimezone(ET),
    )
    evening = want == slot.date()
    problem = ""
    if payload is None:
        problem = "Cboe and FRED have no VIX close"
    elif want and payload.as_of < want.isoformat():
        problem = f"VIX ends {payload.as_of} at Cboe and FRED"
    elif want and payload.vix3m is None:
        problem = f"no VIX3M close for {payload.as_of} at Cboe or FRED"

    if payload is not None:
        row = ctx.conn.execute(
            "SELECT MAX(json_extract(payload, '$.as_of')) FROM context_entries "
            "WHERE kind = 'vol_term'"
        ).fetchone()
        newer = payload.as_of > (row[0] or "")
        # An entry for the wanted day would cancel the morning slot, so VIX without VIX3M waits.
        wait = evening and want is not None and payload.as_of == want.isoformat()
        if not problem or (newer and not wait):
            _data_result(ctx, "vol_term", payload.source, payload.model_dump(mode="json"), 4)
            ctx.write("vol_term", "market", payload)
            if problem:
                problem += f"; stored the {payload.as_of} close ({payload.source}) as late"
    history = _update_vix_history(ctx, closes.cboe)  # last: a bad file must not cost the entry
    if problem or payload is None:
        if want is None or evening:
            msg = f"not published yet: {problem}" + (f", want {want}" if want else "")
            raise JobSkippedError(msg + history)
        msg = f"catch-up: {problem}, want {want}"
        raise RuntimeError(msg)
    return JobResult(
        summary=(
            f"VIX {payload.vix:.2f} · VIX3M/VIX {payload.ratio_3m_1m} ({payload.structure})"
            f" · as of {payload.as_of} · {payload.source}{history}"
        ),
        metrics={
            "vix": payload.vix,
            "ratio_3m_1m": payload.ratio_3m_1m or 0.0,
            "sources": payload.sources,
        },
    )


def _probe_sleep(seconds: float) -> None:  # pragma: no cover - patched in tests
    import time

    time.sleep(seconds)


def _options_slow_fetch(
    ctx: JobContext, fetch: Callable[[_dt.date], BaseModel]
) -> tuple[BaseModel, int]:
    """E13.5: fetch the session a slot reads -> ``(payload, probe wait in seconds)``.

    A not-yet-published session is a skip on the evening slot (the session is today)
    and a failure on the morning catch-up (the session is an earlier day: Cboe
    should have published hours ago). ``options_slow.publish_probe_minutes`` > 0
    (measurement only) re-probes an unpublished evening session once a minute for
    that long before skipping.
    """
    from arc.ingest.cboe_daily import NotPublishedError, session_date

    slot = ctx.scheduled_for.astimezone(ET)
    day = session_date(slot)
    evening = day == slot.date()
    probe = ctx.routines.options_slow.publish_probe_minutes if evening else 0
    waited = 0
    while True:
        try:
            return fetch(day), waited * 60
        except NotPublishedError as exc:
            if waited < probe:
                _probe_sleep(60)
                waited += 1
                continue
            if evening:
                msg = f"not published yet: {exc}"
                raise JobSkippedError(msg) from exc
            msg = f"catch-up: Cboe still has not published {day.isoformat()}: {exc}"
            raise RuntimeError(msg) from exc


def options_daily_source(ctx: JobContext) -> JobResult:
    """E13.5 (D56): Cboe daily options statistics -> one ``options_daily`` entry."""
    from arc.context.kinds import OptionsDailyPayload
    from arc.ingest.cboe_daily import fetch_daily_options

    payload, waited = _options_slow_fetch(ctx, lambda d: fetch_daily_options(d, now=ctx.clock()))
    assert isinstance(payload, OptionsDailyPayload)
    _data_result(ctx, "options_daily", "cboe", payload.model_dump(mode="json"), len(payload.ratios))
    ctx.write("options_daily", "market", payload)
    ratio = {r.segment: r.ratio for r in payload.ratios}
    parts = [f"{seg} {ratio[seg]:.2f}" for seg in ("total", "equity", "spx") if seg in ratio]
    metrics: dict[str, Any] = {f"pc_{k}": v for k, v in ratio.items()}
    metrics["probe_wait_s"] = waited
    return JobResult(
        summary=f"P/C {' · '.join(parts)} · {len(payload.open_interest)} OI rows · {payload.as_of}",
        metrics=metrics,
    )


def market_health_source(
    ctx: JobContext,
    fetch_index: Callable[[str], Any] | None = None,
) -> JobResult:
    """E16.4 (D76): the daily market-health read -> one ``market_health`` entry.

    Fetches Cboe's VIX / VVIX history CSVs (stored as ``index_history``, subject =
    index), refreshes the ``pc_history`` series from ``options_daily``, reads the newest
    ``vol_term`` and each active name's ``regime.technicals`` (breadth), and writes
    :func:`arc.features.market_health.compute_market_health` for the session the slot
    reads (:func:`arc.utils.calendar.completed_session`). A stale input is ``None`` +
    named in ``missing``, never carried forward. Context only; never a gate input.

    The evening slot skips while Cboe's VIX CSV does not reach the session yet; the
    morning catch-up writes whatever is fresh (the rest listed in ``missing``).
    """
    from arc.features.market_health import (
        HISTORY_KEEP,
        IndexHistoryPayload,
        PcHistoryPayload,
        compute_market_health,
        market_health_line,
    )
    from arc.ingest.market_health import (
        HEALTH_INDICES,
        PC_SUBJECT,
        fetch_index_history,
        gather_inputs,
        latest_payload,
        session_lag,
    )
    from arc.universe.tiers import active_tickers
    from arc.utils.calendar import completed_session

    th = ctx.routines.market_health
    slot = ctx.scheduled_for.astimezone(ET)
    day = completed_session(slot)
    fetch = fetch_index or fetch_index_history
    series: dict[str, list[tuple[_dt.date, float]]] = {}
    fetch_errors: list[str] = []
    for idx in HEALTH_INDICES:
        hist: IndexHistoryPayload | None = None
        try:
            hist = fetch(idx)
        except Exception as exc:  # noqa: BLE001 - one index never stops the read
            fetch_errors.append(f"{idx}: {type(exc).__name__}")
            log.warning("market_health.index_fetch_failed", index=idx, error=str(exc)[:200])
        if hist is not None:
            if idx == "VIX" and hist.as_of < day and day == slot.date():
                msg = f"not published yet: Cboe VIX history ends {hist.as_of}, want {day}"
                raise JobSkippedError(msg)
            _data_result(
                ctx, f"index_history:{idx}", "cboe", hist.model_dump(mode="json"), len(hist.closes)
            )
            ctx.write("index_history", idx, hist)
        else:
            raw = latest_payload(ctx.conn, "index_history", idx)
            hist = IndexHistoryPayload.model_validate(raw) if raw else None
        if hist is not None:
            series[idx] = [(c.day, c.close) for c in hist.closes]

    tickers = active_tickers(ctx.conn, ctx.settings, ctx.now)
    inp = gather_inputs(ctx.conn, as_of=day, tickers=tickers, max_lag_sessions=th.max_lag_sessions)
    if inp.pc:
        points = inp.pc[-HISTORY_KEEP:]
        ctx.write("pc_history", PC_SUBJECT, PcHistoryPayload(as_of=points[-1].day, points=points))
    payload = compute_market_health(
        as_of=day,
        vix=series.get("VIX", ()),
        vvix=series.get("VVIX", ()),
        pc=inp.pc,
        term=inp.term,
        technicals=inp.technicals,
        technicals_as_of=inp.technicals_as_of,
        lag=session_lag,
        thresholds=th,
    )
    payload.missing.extend(f"fetch {e}" for e in fetch_errors)
    _data_result(ctx, "market_health", "derived", payload.model_dump(mode="json"), len(inp.pc))
    ctx.write("market_health", PC_SUBJECT, payload)
    line = market_health_line(payload.model_dump(mode="json"))
    if payload.missing:
        line += f" · missing {len(payload.missing)}"
    return JobResult(
        summary=line,
        metrics={
            "vix": payload.vix,
            "vix_pct_1y": payload.vix_pct_1y,
            "pc_equity_5d_pct_1y": payload.pc_equity_5d_pct_1y,
            "breadth_n": payload.breadth_n,
            "pc_sessions": len(inp.pc),
            "missing": len(payload.missing),
            "labels": ",".join(payload.labels),
        },
    )


def vix_futures_source(ctx: JobContext) -> JobResult:
    """E13.5 (D56): CFE VX futures settlements -> one ``vx_curve`` entry."""
    from arc.context.kinds import VxCurvePayload
    from arc.ingest.cboe_daily import fetch_vx_settlements

    band = ctx.routines.options_slow.vx_flat_band
    payload, waited = _options_slow_fetch(
        ctx, lambda d: fetch_vx_settlements(d, now=ctx.clock(), flat_band=band)
    )
    assert isinstance(payload, VxCurvePayload)
    _data_result(ctx, "vx_curve", "cboe_cfe", payload.model_dump(mode="json"), len(payload.points))
    ctx.write("vx_curve", "market", payload)
    return JobResult(
        summary=(
            f"VX {payload.front:.2f} / {payload.second:.2f} … {payload.back:.2f} · "
            f"{payload.slope_1_2_pct:+.2f}% ({payload.shape}) · {payload.as_of}"
        ),
        metrics={
            "front": payload.front,
            "slope_1_2_pct": payload.slope_1_2_pct,
            "probe_wait_s": waited,
        },
    )


def _options_fast_tickers(ctx: JobContext, cap: int) -> list[str]:
    """E13.6: active list (D51/D56) ∪ open underlyings, active first, capped at *cap*.

    ``tickers:`` option ``active_list`` (default) or an explicit list (tests, probes).
    """
    from arc.universe.tiers import active_tickers, open_underlyings

    opt = ctx.options.get("tickers", "active_list")
    base = (
        active_tickers(ctx.conn, ctx.settings, ctx.now)
        if opt in (None, "active_list")
        else [str(t) for t in opt]
    )
    names = [t.strip().upper() for t in [*base, *open_underlyings(ctx.conn)] if t.strip()]
    return list(dict.fromkeys(names))[:cap]


def _cboe_get(max_bytes: int | None = None) -> Callable[[str], bytes]:  # pragma: no cover - live
    from arc.ingest.options_data import http_get

    def get(url: str) -> bytes:
        return http_get(
            url, "Mozilla/5.0 (Project Arc)", timeout=20.0, retries=1, max_bytes=max_bytes
        )

    return get


def options_fast_source(
    ctx: JobContext,
    get: Callable[[str], bytes] | None = None,
    sleep: Callable[[float], None] | None = None,
    market: MarketDataProvider | None = None,
    take: Callable[[], object] | None = None,
) -> JobResult:
    """E13.6 (D56): the 30-min options_fast tape, two isolated parts.

    1. ``chain_snapshot`` (subject = ticker): one whole chain per ticker in scope
       (active list ∪ open underlyings, ``max_tickers``), serial with ``pace_s`` pacing.
       E2.5c: Alpaca quotes, IV and today's volume (on the shared Alpaca data budget)
       with Robinhood OI for the snapshot's strikes; Cboe's chain JSON answers 403.
    2. ``exchange_volume`` (subject market): Cboe ``symbol_data`` CSV per market,
       aggregated per underlying (active names + top 10 others).

    ``index_vols`` is retired (E2.5c): Cboe's index quotes answer 403 as well and no
    allow-listed source has them. The daily VIX term structure (``vol_term``) is separate.

    A part that fails is listed in ``metrics.failed_parts``; the run is ``ok`` when at
    least one part wrote, and fails (both failed) otherwise. A part that writes nothing
    for a session raises the monitor's ``source_parts`` alert.
    """
    import time

    from arc.context.kinds import ExchangeVolumePayload
    from arc.ingest import cboe_fast as cf

    t0 = time.perf_counter()
    cfg = ctx.routines.options_fast
    csv_get = get or _cboe_get(cfg.max_csv_bytes)  # size guard while downloading
    sleep = sleep or time.sleep
    now = ctx.now.astimezone(ET)
    today = now.date()
    if market is None:  # pragma: no cover - live Alpaca + Robinhood
        from arc.data.alpaca import AlpacaMarketData
        from arc.data.oi import RobinhoodOpenInterestMarket, robinhood_reader
        from arc.ingest.finnhub import DbRateLimiter
        from arc.iv.alpaca_history import RATE_STATE_KEY

        market = RobinhoodOpenInterestMarket(
            AlpacaMarketData(),
            reader=robinhood_reader(ctx.settings, conn=ctx.conn),
            today=lambda: today,
        )
        take = DbRateLimiter(
            ctx.conn,
            calls_per_minute=ctx.settings.alpaca_data_calls_per_minute,
            key=RATE_STATE_KEY,
        ).acquire
    fetched_at = now.replace(microsecond=0).isoformat()
    max_tickers = int(ctx.options.get("max_tickers", 50))
    strikes = int(ctx.options.get("strikes", 3))
    pace = float(ctx.options.get("pace_s", 0.2))
    markets = [str(m) for m in ctx.options.get("symbol_data_markets") or ["opt"]]
    tickers = _options_fast_tickers(ctx, max_tickers)
    failed: dict[str, str] = {}
    metrics: dict[str, Any] = {"tickers_requested": len(tickers)}
    parts: list[str] = []

    # -- 1. chain snapshots ----------------------------------------------------
    dte_window = ctx.settings.entry_dte_window
    skipped: dict[str, str] = {}
    written: list[str] = []
    snaps_digest: dict[str, Any] = {}
    for i, ticker in enumerate(tickers):
        if i:
            sleep(pace)
        try:
            snap = cf.snapshot_from_market(
                market,
                ticker,
                today=today,
                dte_window=dte_window,
                fetched_at=fetched_at,
                strikes=strikes,
                max_spread_pct=ctx.settings.spot_max_spread_pct,
                take=take,
            )
        except cf.SnapshotSkipError as exc:
            skipped[ticker] = exc.reason
            continue
        except Exception as exc:  # noqa: BLE001 - one ticker never fails the part
            skipped[ticker] = f"fetch_error:{type(exc).__name__}"
            continue
        ctx.write("chain_snapshot", ticker, snap)
        written.append(ticker)
        snaps_digest[ticker] = [snap.call_volume_td, snap.put_volume_td, snap.expiry]
    ctx.record_input("chain_snapshot", "alpaca", snaps_digest, as_of=ctx.now, count=len(written))
    metrics["tickers_fetched"] = len(written)
    if skipped:
        metrics["tickers_skipped"] = skipped
    if tickers and not written:
        sample = ", ".join(f"{k} {v}" for k, v in list(skipped.items())[:3])
        failed["chain_snapshot"] = f"0/{len(tickers)} tickers ({sample})"
    elif not tickers:
        failed["chain_snapshot"] = "no tickers in scope"
    if written:
        parts.append(f"{len(written)}/{len(tickers)} chains")

    # -- 2. exchange symbol_data ----------------------------------------------
    rows = []
    total = 0
    market_errors: dict[str, str] = {}
    for mkt in markets:
        try:
            body = csv_get(cf.SYMBOL_DATA_URL.format(mkt=mkt))
            if len(body) > cfg.max_csv_bytes:
                msg = f"body {len(body)} bytes > max_csv_bytes {cfg.max_csv_bytes}"
                raise ValueError(msg)
            parsed = cf.parse_symbol_data_csv(body.decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 - per-market isolation
            market_errors[mkt] = f"{type(exc).__name__}: {str(exc)[:160]}"
            continue
        total += len(parsed)
        agg = cf.aggregate_by_underlying(parsed, mkt)
        rows.extend(cf.select_exchange_rows(agg, tickers))
    if markets and len(market_errors) == len(markets):
        failed["exchange_volume"] = "; ".join(f"{k}: {v}" for k, v in market_errors.items())
    else:
        ev = ExchangeVolumePayload(fetched_at=fetched_at, rows=rows[:60], total_rows_parsed=total)
        ctx.record_input(
            "exchange_volume",
            "cboe_symbol_data",
            [[r.market, r.underlying, r.volume] for r in ev.rows],
            as_of=ctx.now,
            count=total,
        )
        ctx.write("exchange_volume", "market", ev)
        parts.append(f"{total:,} exchange rows")
        metrics["exchange_rows_parsed"] = total
    if market_errors:
        metrics["exchange_market_errors"] = market_errors

    metrics["failed_parts"] = sorted(failed)
    metrics["parts_ok"] = 2 - len(failed)
    metrics["duration_s"] = round(time.perf_counter() - t0, 2)
    if len(failed) == 2:
        msg = "options_fast: all parts failed: " + "; ".join(f"{k}: {v}" for k, v in failed.items())
        raise RuntimeError(msg)
    summary = " · ".join(parts)
    if failed:
        summary += " · failed: " + ", ".join(sorted(failed))
    return JobResult(summary=summary, metrics=metrics)


def _symbol_names(ctx: JobContext) -> Callable[[str], str | None]:
    """Symbol-master name lookup (cached master, never fetched mid-run); no master ->
    every name ``None`` (the leveraged check then passes nothing through by name)."""
    from arc.universe import load_symbol_master, load_universe_config

    try:
        cfg = load_universe_config(ctx.settings.universe_config_file)
        master = load_symbol_master(
            cfg.symbol_master,
            user_agent=ctx.settings.edgar_user_agent,
            now=ctx.now,
            fetch_if_missing=False,
        )
    except Exception as exc:  # noqa: BLE001 - the filter degrades, the run continues
        log.warning("market_movers.symbol_master_unavailable", error=str(exc))
        master = None

    def name(sym: str) -> str | None:
        info = master.get(sym) if master is not None else None
        return info.name if info is not None else None

    return name


def market_movers_source(
    ctx: JobContext,
    *,
    alpaca_get: Any = "live",
    names: Callable[[str], str | None] | None = None,
) -> JobResult:
    """E14.3 (D60): Alpaca movers + most-actives → ``market_movers`` (subject market).

    Scalp context only (shown with ``personas.scalp_movers_context`` on); never a
    ``candidate`` / ``universe_tier`` / discovery input (D56). Rows under ``min_price``,
    warrants / units / rights and leveraged funds are dropped at write time. No key ->
    ``skipped`` (``no_api_key``); a failed screener call -> ``failed`` and nothing is
    written (the Scalp then reads ``Tape movers: no fresh info``).
    """
    from arc.ingest.market_movers import MoversFetchError, fetch_market_movers
    from arc.universe.tiers import active_tickers

    get = _alpaca_news_get(ctx) if alpaca_get == "live" else alpaca_get
    if get is None:
        msg = "no_api_key: market_movers needs the Alpaca key"
        raise JobSkippedError(msg)
    top = int(ctx.options.get("top", 20))
    min_price = float(ctx.options.get("min_price", 3.0))
    active = active_tickers(ctx.conn, ctx.settings, ctx.now)
    try:
        payload, metrics = fetch_market_movers(
            get,
            top=top,
            active=active,
            names=names or _symbol_names(ctx),
            now=ctx.now,
            min_price=min_price,
            timeout_s=float(ctx.options.get("timeout_s", 15)),
        )
    except MoversFetchError as exc:
        msg = f"market_movers {exc.reason}: {exc}"
        raise RuntimeError(msg) from exc
    ctx.record_input(
        "market_movers",
        "alpaca_screener",
        payload.model_dump(mode="json"),
        as_of=ctx.now,
        count=len(payload.gainers) + len(payload.losers) + len(payload.most_actives),
    )
    ctx.write("market_movers", "market", payload)
    rows = [*payload.gainers, *payload.losers, *payload.most_actives]
    in_active = sorted({r.symbol for r in rows if r.in_active})
    n_excl = sum(payload.excluded.values())
    summary = (
        f"{len(payload.gainers)} gainers, {len(payload.losers)} losers, "
        f"{len(payload.most_actives)} most-actives kept · {n_excl} excluded"
        f" · {len(in_active)} on the active list"
    )
    if in_active:
        summary += f" ({', '.join(in_active[:8])})"
    return JobResult(
        summary=summary,
        metrics={
            **metrics,
            "as_of": payload.as_of,
            "gainers": len(payload.gainers),
            "losers": len(payload.losers),
            "most_actives": len(payload.most_actives),
            "excluded": dict(payload.excluded),
            "in_active": in_active,
        },
    )


def macro_calendar_source(ctx: JobContext) -> JobResult:
    """E4.5/E4.10: FOMC + BLS (CPI/PPI/NFP/JOLTS/ECI) + BEA (GDP/PCE) -> ``macro_calendar``.

    E32.3: FOMC and CPI also come from a committed file; ``arc health check`` alerts on
    what this stores (:func:`arc.monitoring.checks.macro_dates`).
    """
    from arc.ingest.options_data import fetch_macro_calendar
    from arc.routines.config import horizon_days_option

    horizon = horizon_days_option(ctx.job, ctx.options)
    status: dict[str, str] = {}
    payload, counts = fetch_macro_calendar(
        ctx.now.astimezone(ET).date(),
        horizon,
        contact_ua=ctx.settings.edgar_user_agent,
        status=status,
        fetched_at=ctx.now,
        conflict_days=int(ctx.options.get("conflict_days", 45)),
    )
    if not any(counts.values()):
        msg = "FOMC, BLS and BEA calendars and the committed dates all unavailable"
        raise JobSkippedError(msg)
    _data_result(
        ctx,
        "macro_calendar",
        "fed+bls+bea+file",
        payload.model_dump(mode="json"),
        len(payload.events),
    )
    ctx.write("macro_calendar", "market", payload)
    nxt = payload.events[0] if payload.events else None
    by_kind = [[e for e in payload.events if e.kind == k] for k in ("cpi", "fomc")]
    firsts = [found[0] for found in by_kind if found]
    disputes = sum(bool(e.dispute) for e in payload.events)
    return JobResult(
        summary=(
            f"{len(payload.events)} events in {horizon}d"
            + (f" · next {nxt.kind.upper()} {nxt.date}" if nxt else "")
            + "".join(f" · {e.kind.upper()} {e.date} ({e.source})" for e in firsts)
            + (f" · {disputes} disputed" if disputes else "")
            + "".join(f" · {k} unavailable" for k, v in counts.items() if not v)
        ),
        metrics={
            "events": len(payload.events),
            "disputes": disputes,
            **{f"{k}_events": v for k, v in counts.items()},
            **{f"{k}_status": v for k, v in status.items()},
        },
    )


def _data_tickers(ctx: JobContext) -> list[str]:
    """Today's active list (D51) + open-position underlyings (E12.4) + today's
    candidates: what the chain may trade or must manage."""
    from arc.universe.tiers import active_tickers, open_underlyings

    tickers = [
        str(t).upper()
        for t in ctx.options.get("tickers") or active_tickers(ctx.conn, ctx.settings, ctx.now)
    ]
    rows = ctx.conn.execute(
        "SELECT DISTINCT ticker FROM candidates WHERE day = ?",
        (ctx.now.astimezone(ET).date().isoformat(),),
    ).fetchall()
    return list(dict.fromkeys([*tickers, *open_underlyings(ctx.conn), *(str(r[0]) for r in rows)]))


def _paper_covered(ctx: JobContext) -> bool:
    """E29.6b: *ctx.job* runs on the live store only for names paper's copy lacks."""
    from arc.live_plan import load_live_inputs
    from arc.store.identity import is_live_store

    return is_live_store(ctx.conn) and ctx.job in load_live_inputs().jobs.fill


def _covered_result() -> JobResult:
    return JobResult(summary="every name is covered by the paper copy", metrics={"tickers": 0})


def iv_record_source(
    ctx: JobContext,
    market: MarketDataProvider | None = None,
    reference: Callable[[Any], Any] | None = None,
) -> JobResult:
    """E4.12 (D55): today's 30-DTE IV per ticker -> ``iv_daily`` (``alpaca_cm30``),
    cross-checked against Robinhood's IV (E2.5c) for SPY, QQQ and a few pool names.

    E32.4: SPY, QQQ and IWM are always asked for. The later slots of the day ask only for
    names with no row since the first one; the last slot fails when one of the three still
    has none. Nothing is filled in here: the next ``iv.backfill`` rebuilds the day from
    bars, under its own source.

    No context kind is written (``writes: []``): the regime step reads ``iv_daily``.
    A cross-check breach is flagged on the row; the monitor's ``iv_crosscheck`` check
    opens the [Ops] alert. Diffs are in the run's ``metrics.crosscheck``.
    """
    from arc.context.ttl import to_db
    from arc.iv.record import record_day
    from arc.iv.store import FORWARD
    from arc.iv.topup import MARKET_REFERENCE

    s = ctx.settings
    slot = ctx.scheduled_for.astimezone(ET)
    day = ctx.now.astimezone(ET).date()
    times = sorted(getattr(ctx.spec, "schedule", None) or [slot.time()])
    first = slot.replace(hour=times[0].hour, minute=times[0].minute, second=0, microsecond=0)
    done = {
        str(r[0])
        for r in ctx.conn.execute(
            "SELECT ticker FROM iv_daily WHERE day = ? AND source = ? AND created_at >= ?",
            (day.isoformat(), FORWARD, to_db(first)),
        )
    }
    wanted = list(dict.fromkeys([*MARKET_REFERENCE, *_data_tickers(ctx)]))
    tickers = [t for t in wanted if t not in done]
    if not tickers:
        msg = f"already recorded today: {', '.join(wanted)}"
        raise JobSkippedError(msg)
    if market is None:  # pragma: no cover - live Alpaca (integration)
        from arc.data.alpaca import AlpacaMarketData

        market = AlpacaMarketData()
    if reference is None:  # pragma: no cover - live Robinhood
        from arc.data.oi import robinhood_reader

        reference = robinhood_reader(s, conn=ctx.conn).implied_vols

    res = record_day(
        ctx.conn,
        market,
        tickers,
        day,
        now=ctx.now,
        max_spread_pct=s.spot_max_spread_pct,
        reference=reference,
        crosscheck_max_pts=s.iv_crosscheck_max_pts,
        crosscheck_max_names=s.iv_crosscheck_max_names,
    )
    _data_result(
        ctx,
        "iv_daily",
        "alpaca",
        [{"ticker": r.ticker, "iv30": r.iv30, "spot": r.spot} for r in res.rows],
        len(res.rows),
    )
    left = [t for t in tickers if t in res.errors]
    later = next((t for t in times if t > slot.time()), None)
    gaps = ", ".join(f"{t} ({res.errors[t][:80]})" for t in left[:5])
    if left and later is None and (not res.rows or set(left) & set(MARKET_REFERENCE)):
        msg = f"no IV recorded today for {gaps}"
        raise RuntimeError(msg)
    if left and not res.rows:
        msg = f"no IV recorded for {gaps}; next try {later:%H:%M}"
        raise JobSkippedError(msg)
    checks = " · ".join(
        f"{c.ticker} {c.ours * 100:.1f}/{'n/a' if c.ref is None else f'{c.ref * 100:.1f}'}"
        for c in res.checks
    )
    return JobResult(
        summary=(
            f"{len(res.rows)} tickers recorded"
            + (f" · {len(left)} missing: {gaps}" if left else "")
            + (f"; next try {later:%H:%M}" if left and later else "")
            + (f" · ours/Robinhood iv30 {checks}" if checks else "")
            + (f" · BREACH {', '.join(c.ticker for c in res.breaches)}" if res.breaches else "")
        ),
        metrics=res.metrics(),
    )


def iv_backfill_source(
    ctx: JobContext,
    history_factory: Callable[[], Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> JobResult:
    """E16.1 (D76) / D81: pre-market (07:15 ET) top-up of the IV history for names short of IV rank.

    Picks open underlyings + today's active list + SPY/QQQ/IWM whose series has fewer
    than ``iv_min_obs_rank`` days in the 252-session lookback (and still has a gap
    the backfill has not tried), at most ``iv_backfill.max_tickers_per_run``, and runs
    the E4.12 backfill over ``iv_backfill.since`` .. the last completed session. No
    new ticker starts after ``iv_backfill.max_runtime_s``; the next run resumes. Every
    request takes a slot from the shared ``routine_state[alpaca_data:calls]`` budget.
    No Slack post unless it fails (the run's failure path).
    """
    import time as _time

    from arc.iv.topup import candidates, run_topup
    from arc.universe.tiers import active_tickers, open_underlyings
    from arc.utils.calendar import previous_session, sessions_between

    s = ctx.settings
    cfg = ctx.routines.iv_backfill
    today = ctx.now.astimezone(ET).date()
    until = previous_session(today)  # today's option bars are partial until after the close
    sessions = sessions_between(cfg.since, until)
    if not sessions:
        msg = f"no sessions between iv_backfill.since {cfg.since} and {until}"
        raise JobSkippedError(msg)
    lookback = sessions[-s.scanner_iv_lookback :]
    explicit = ctx.options.get("tickers")
    active = (
        [str(t).upper() for t in explicit] if explicit else active_tickers(ctx.conn, s, ctx.now)
    )
    names = candidates([] if explicit else open_underlyings(ctx.conn), active)
    if history_factory is None:  # pragma: no cover - live Alpaca (integration)
        from arc.ingest.finnhub import DbRateLimiter
        from arc.iv.alpaca_history import RATE_STATE_KEY, AlpacaOptionHistory

        def _alpaca_history() -> Any:
            limiter = DbRateLimiter(
                ctx.conn, calls_per_minute=s.alpaca_data_calls_per_minute, key=RATE_STATE_KEY
            )
            return AlpacaOptionHistory(limiter)

        history_factory = _alpaca_history

    res = run_topup(
        ctx.conn,
        history_factory,
        names,
        sessions=sessions,
        lookback=lookback,
        now=ctx.now,
        min_obs=s.iv_min_obs_rank,
        max_tickers=cfg.max_tickers_per_run,
        max_runtime_s=cfg.max_runtime_s,
        r=s.scanner_risk_free_rate,
        dividend_yields=s.iv_dividend_yields,
        clock=clock or _time.monotonic,
        series_sources=s.iv_series_sources,  # E7.13: theta_backfill counts too
    )
    rep = res.report
    if rep is not None and rep.tickers and not res.days_added:
        errors = [k for t in rep.tickers for k in t.skipped if k.startswith("error:")]
        if len(errors) == len(rep.tickers):  # every ticker raised: a data/API outage
            msg = f"IV backfill failed for every picked ticker (e.g. {errors[0]})"
            raise RuntimeError(msg)
    _data_result(ctx, "iv_backfill", "alpaca", res.metrics(), res.days_added)
    return JobResult(summary=res.summary(), metrics=res.metrics())


HISTORY_TOPUP_DOWN_DAY = "history_topup:terminal_down_notice"
_REPO_ROOT = Path(__file__).resolve().parents[2]


def history_topup_source(
    ctx: JobContext,
    provider_factory: Callable[[], Any] | None = None,
    bars: Any | None = None,
    terminal_check: Callable[[str], bool] | None = None,
    clock: Callable[[], float] | None = None,
) -> JobResult:
    """E7.13 (D84): nightly ThetaData free-tier top-up of the C500 option-history cache.

    Fetches each behind name's sessions through the last session before today ET
    (``servable_session``: the Terminal refuses current-day ``expiration=*``; behind-first,
    capped by ``history_topup.max_runtime_s``; the rest resume next run), refreshes their
    raw daily closes, then appends the new sessions' ``theta_backfill`` IV points for
    names whose series is already seeded. A Terminal that isn't listening is a skip
    (``terminal_down``) with one ``[Routines]`` notice per day, never a failure.
    """
    import time as _time

    from arc.backtest.history_topup import run_topup, servable_session, terminal_up
    from arc.backtest.universe import checkpoint_symbols, load_universe
    from arc.data.history.thetadata import ThetaTier, tier_earliest_date
    from arc.routines.runs import RoutineStateRepo

    cfg = ctx.routines.history_topup
    data_dir = Path(cfg.data_dir)
    if not data_dir.is_absolute():
        data_dir = _REPO_ROOT / data_dir
    up = terminal_check or terminal_up
    if not up(cfg.theta_url):
        state = RoutineStateRepo(ctx.conn)
        day = ctx.now.astimezone(ET).date().isoformat()
        notice = ""
        if state.get(HISTORY_TOPUP_DOWN_DAY) != day:
            state.set(HISTORY_TOPUP_DOWN_DAY, day, now=ctx.now)
            notice = (
                f"history top-up skipped: terminal_down (Theta Terminal not listening at "
                f"{cfg.theta_url}); the option-history cache resumes from its last session "
                "once it runs (OPS § E7.13)"
            )
        msg = f"terminal_down: Theta Terminal not listening at {cfg.theta_url}"
        raise JobSkippedError(msg, notice=notice)
    try:
        _, rows, _ = load_universe(data_dir, cfg.universe_version)
    except FileNotFoundError as exc:
        msg = f"no E7.7 universe under {data_dir}/backtest_universe ({exc})"
        raise JobSkippedError(msg) from exc
    names = checkpoint_symbols(rows, cfg.universe)
    end = servable_session(ctx.now)
    tier = ThetaTier(cfg.theta_tier)
    earliest = tier_earliest_date(tier, end)
    if provider_factory is None:  # pragma: no cover - live Terminal (integration)
        from arc.data.history.thetadata import ThetaDataEodProvider

        def _theta() -> Any:
            return ThetaDataEodProvider(
                base_url=cfg.theta_url, tier=tier, min_interval_s=cfg.request_interval_s
            )

        provider_factory = _theta

    if bars is None:  # pragma: no cover - live Alpaca (integration)
        from arc.backtest.universe import AlpacaDailyBarsBatch

        bars = AlpacaDailyBarsBatch()
    res = run_topup(
        data_dir=data_dir,
        names=names,
        end=end,
        earliest=earliest,
        provider_factory=provider_factory,
        bars=bars,
        max_runtime_s=cfg.max_runtime_s,
        need_oi=tier is not ThetaTier.FREE,
        conn=ctx.conn,
        now=ctx.now,
        iv_append=cfg.iv_append,
        clock=clock or _time.monotonic,
    )
    if res.results and len(res.errors) == len(res.results):
        msg = f"history top-up failed for every name (e.g. {res.errors[0].underlying}: "
        msg += f"{(res.errors[0].error or '')[:120]})"
        raise RuntimeError(msg)
    _data_result(ctx, "history_topup", "thetadata", res.metrics(), res.sessions_added)
    return JobResult(summary=res.summary(), metrics=res.metrics())


def store_backup_source(ctx: JobContext) -> JobResult:
    """E32.5: the nightly database copies. Only the main store's own tick makes them, so a
    scratch or worktree run never writes to (or rotates) the real backup folder."""
    from arc.store.backup import run_backup
    from arc.store.db import DEFAULT_DB_PATH

    cfg = ctx.routines.monitoring.backup
    if not cfg.enabled:
        msg = "monitoring.backup.enabled is off"
        raise JobSkippedError(msg)
    if _store_path(ctx.conn).resolve() != DEFAULT_DB_PATH.resolve():
        msg = "not the main store; `arc store backup --dir` copies a scratch one"
        raise JobSkippedError(msg)
    res = run_backup(cfg, data_dir=DEFAULT_DB_PATH.parent, now=ctx.now)
    return JobResult(
        summary=res.summary(),
        metrics={"bytes": res.backup.total_bytes, "removed": len(res.removed)},
    )


INDEX_SPREADS_DOWN_DAY = "index_spreads:down_notice"


def index_spreads_source(
    ctx: JobContext,
    alpaca: Any | None = None,
    robinhood: Any | None = None,
    sleep: Callable[[float], None] | None = None,
) -> JobResult:
    """E30.6 (D146): log quoted $5-wide SPY/QQQ/IWM spreads every 5 minutes. Never orders.

    One 10-minute slot takes ``samples`` samples ``sample_gap_s`` apart, each only while
    the market is open. A run that reads no spread at all is a skip with one notice per
    day (an expired Robinhood login would otherwise alert every 10 minutes).

    E38.1: after each sample is on disk, ``paired_tickers`` (XSP) are read on the same
    expiries into their own folder. Their result never changes this job's outcome.
    """
    import datetime as _dt
    import time as _time

    from arc.data.spread_log import (
        Record,
        SpreadLogSettings,
        append_records,
        paired_dir,
        sample,
        sample_paired,
    )
    from arc.routines.runs import RoutineStateRepo
    from arc.utils.calendar import is_open

    # The generic source keys share the block with this job's own options.
    cfg = SpreadLogSettings.model_validate(
        {k: v for k, v in ctx.options.items() if k not in ("label", "about", "reference")}
    )
    data_dir = cfg.data_dir if cfg.data_dir.is_absolute() else _REPO_ROOT / cfg.data_dir
    if not is_open(ctx.clock()):
        msg = "market closed"
        raise JobSkippedError(msg)
    if alpaca is None:  # pragma: no cover - live Alpaca keys
        from alpaca.data.historical.option import OptionHistoricalDataClient

        from arc.data.alpaca import AlpacaMarketData, _get_keys

        key, secret = _get_keys()
        # An injected option client turns off the open-interest and volume requests:
        # only the chain snapshot is read.
        alpaca = AlpacaMarketData(
            OptionHistoricalDataClient(api_key=key, secret_key=secret), options_feed="indicative"
        )
    if robinhood is None:  # pragma: no cover - live OAuth token store
        from arc.data.source import robinhood_market

        robinhood = robinhood_market(ctx.settings, conn=ctx.conn, now=ctx.clock)
    records: list[Record] = []
    paired: list[Record] = []
    taken = 0
    for i in range(cfg.samples):
        slot = ctx.scheduled_for + _dt.timedelta(seconds=i * cfg.sample_gap_s)
        wait = (slot - ctx.clock()).total_seconds()
        if wait > 0:
            (sleep or _time.sleep)(wait)
        if not is_open(ctx.clock()):
            break
        ctx.heartbeat()
        got = sample(
            alpaca,
            robinhood,
            tickers=cfg.tickers,
            dte_targets=cfg.dte_targets,
            slot=slot,
            clock=ctx.clock,
        )
        append_records(data_dir, got)
        records += got
        taken += 1
        for ticker, partner in cfg.paired_tickers.items():
            try:
                extra = sample_paired(
                    alpaca,
                    robinhood,
                    ticker=ticker,
                    partner=partner,
                    partner_records=got,
                    dte_targets=cfg.dte_targets,
                    slot=slot,
                    deadline=slot + _dt.timedelta(seconds=cfg.sample_gap_s / 2),
                    clock=ctx.clock,
                )
                append_records(paired_dir(data_dir, ticker), extra)
            except Exception as exc:  # noqa: BLE001 - must not cost SPY its next sample
                log.warning("index_spreads.paired_failed", ticker=ticker, error=str(exc)[:200])
            else:
                paired += extra
    rh = [r.robinhood.status if r.robinhood else "missed" for r in records]
    al = [r.alpaca.status if r.alpaca else "missed" for r in records]
    metrics = {
        "samples": taken,
        "spreads": len(records),
        "robinhood_ok": rh.count("ok"),
        "robinhood_stale": rh.count("stale"),
        "alpaca_ok": al.count("ok"),
        "alpaca_stale": al.count("stale"),
        "missed": rh.count("missed"),
        "paired_spreads": len(paired),
        "paired_ok": sum(r.robinhood is not None and r.robinhood.status == "ok" for r in paired),
    }
    if not metrics["robinhood_ok"]:
        why = next((r.miss for r in records if r.miss), "no usable Robinhood quote")
        state = RoutineStateRepo(ctx.conn)
        day = ctx.now.astimezone(ET).date().isoformat()
        notice = ""
        if state.get(INDEX_SPREADS_DOWN_DAY) != day:
            state.set(INDEX_SPREADS_DOWN_DAY, day, now=ctx.now)
            notice = f"index spread log has no usable quotes ({why}); today may not count"
        msg = f"no usable quotes: {why}"
        raise JobSkippedError(msg, notice=notice)
    ctx.record_input("index_spreads", "robinhood+alpaca", metrics, count=len(records))
    return JobResult(
        summary=(
            f"{taken} samples, {metrics['robinhood_ok']}/{len(records)} spreads quoted "
            f"({metrics['robinhood_stale']} stale)"
        ),
        metrics=metrics,
    )


def _topup_running(conn: sqlite3.Connection) -> bool:
    """A ``history.topup`` run still ``running`` with a live pid (E26.3 yields to it)."""
    from arc.routines.runs import pid_alive

    rows = conn.execute(
        "SELECT pid FROM routine_runs WHERE job = 'history.topup' AND status = 'running'"
    ).fetchall()
    return any(pid_alive(r[0]) is not False for r in rows)


def backtest_studies_source(
    ctx: JobContext,
    *,
    launcher: Callable[..., Any] | None = None,
    main: Any | None = None,
    post: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] | None = None,
    window_end: _dt.datetime | None = None,
    repo_root: Path | None = None,
) -> JobResult:
    """E26.3 (D121): the nightly study runner (:mod:`arc.backtest.runner`).

    Works the approved study queue one rung at a time until the night's window closes
    (``backtest_studies:`` block). A slot outside the window, or a ``history.topup``
    still running after ``topup_wait``, is a skip. Slack posts go to #arc-analyst (one
    per rung done / dev-fail stop / failure / holdout verdict) only when the run has
    Slack (not ``--no-slack``).
    """
    import time as _time

    from arc.backtest.runner import RunnerPaths, SkipNightError, popen_launcher, run_night

    cfg = ctx.routines.backtest_studies
    root = repo_root or _REPO_ROOT

    def _p(rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else root / p

    paths = RunnerPaths(
        queue=_p(cfg.queue),
        ledger=_p(cfg.ledger),
        runs_dir=_p(cfg.runs_dir),
        report_dir=_p(cfg.report_dir) if cfg.report_dir else None,
        data_dir=_p(cfg.data_dir),
        cwd=root,
    )
    if main is None:  # pragma: no cover - live git (exercised by the live evidence run)
        from arc.experiments.publish import GitMainView

        main = GitMainView(repo=root)
    if post is None:
        post = _analyst_poster(ctx)
    try:
        res = run_night(
            cfg=cfg,
            paths=paths,
            clock=ctx.clock,
            sleep=sleep or _time.sleep,
            main=main,
            launcher=launcher or popen_launcher,
            post=post,
            heartbeat=ctx.heartbeat,
            topup_running=lambda: _topup_running(ctx.conn),
            window_end=window_end,
        )
    except SkipNightError as exc:
        raise JobSkippedError(str(exc)) from exc
    return JobResult(summary=res.summary, metrics=res.metrics)


def _analyst_poster(ctx: JobContext) -> Callable[[str], None]:
    """Post to #arc-analyst when this run has Slack; else log the message only."""
    if not ctx.run_env.slack:
        return lambda text: log.info("backtest.runner.message", text=text, slack=False)
    from arc.slack.client import CHANNEL_ARC_ANALYST, ArcSlackClient

    client = ArcSlackClient()

    def post(text: str) -> None:
        client.post_thread_root(channel=CHANNEL_ARC_ANALYST, text=text)

    return post


def _ml_data_dir(ctx: JobContext, root: Path | None = None) -> Path:
    """``options.data_dir`` (repo-relative) else ``ArcSettings.ml_data_dir``."""
    raw = ctx.spec.options.get("data_dir")
    if raw is None:
        return Path(ctx.settings.ml_data_dir)
    p = Path(str(raw))
    return p if p.is_absolute() else (root or _REPO_ROOT) / p


def ml_refresh_source(
    ctx: JobContext,
    *,
    data_dir: Path | None = None,
    live_inputs_fn: Callable[..., Any] | None = None,
    history_inputs_fn: Callable[..., Any] | None = None,
) -> JobResult:
    """E27.4 (D126): the nightly ML refresh (:mod:`arc.ml.refresh`).

    After ``history.topup``: the day's live feature panel, the M1 next-day read,
    feature / score drift, parity on the newest overlapping session and the daily
    ``ml_health`` record. Fail-open per step; context only (never a gate, sizing,
    ranking or prompt input).
    """
    from arc.ml.refresh import refresh_tickers, run_refresh
    from arc.ml.serve import family_for_profile
    from arc.pipeline.market import ETF_UNDERLYINGS

    opts = ctx.spec.options
    out = data_dir or _ml_data_dir(ctx)
    day = ctx.now.astimezone(ET).date()
    names = refresh_tickers(ctx.conn, ctx.settings, ctx.now)
    res = run_refresh(
        ctx.conn,
        data_dir=out,
        day=day,
        tickers=names,
        family=family_for_profile(ctx.settings.account_profile),
        etfs=frozenset(ETF_UNDERLYINGS),
        universe=str(opts.get("universe") or "c500"),
        extend_store=bool(opts.get("extend_store", True)),
        live_inputs_fn=live_inputs_fn,
        history_inputs_fn=history_inputs_fn,
    )
    if res.health_path is None:
        msg = f"ml.refresh wrote no ml_health record ({res.errors})"
        raise RuntimeError(msg)
    _ml_parity_alert(ctx, (res.health or {}).get("parity") or {})
    return JobResult(summary=res.summary(), metrics=res.metrics())


def _ml_parity_alert(ctx: JobContext, parity: dict[str, Any]) -> None:
    """One informational ``ml:parity_breach:<day>`` ops alert per day on a parity
    breach, naming the features over tolerance. Never fails the run."""
    import sqlite3

    from arc.ml.refresh import parity_alert_message
    from arc.monitoring.store import AlertRepo

    msg = parity_alert_message(parity)
    if msg is None:
        return
    day = ctx.now.astimezone(ET).date().isoformat()
    key = f"ml:parity_breach:{day}"
    try:
        repo = AlertRepo(ctx.conn)
        if repo.seen(key):
            return
        repo.open(
            key,
            "ml:parity_breach",
            msg[:500],
            at=ctx.now,
            correlation={
                "session": day,
                "parity_day": parity.get("day"),
                "breached": list(parity.get("breached") or [])[:20],
            },
            resolved=True,
        )
    except sqlite3.Error as exc:
        log.warning("ml.parity_alert_failed", error=str(exc))


def ml_retrain_source(
    ctx: JobContext,
    *,
    data_dir: Path | None = None,
    post: Callable[[str], None] | None = None,
    extend: Callable[..., dict[str, Any]] | None = None,
    retrain: Callable[..., Any] | None = None,
) -> JobResult:
    """E27.4 (D140): the monthly rolling-holdout retrain (:mod:`arc.ml.retrain`).

    Extends the candidate ledger to the history cache's last session (resumable; stops
    at ``options.stop_at`` ET, before the E26.3 study window), then retrains M1 + M2
    and gates each family on the rolling 6-month holdout. Results register as
    ``candidate`` only; promotion stays the owner's ``arc ml promote``. One line goes
    to #arc-analyst.
    """
    import datetime as dtm
    import os

    from arc.backtest.cli import _git_sha
    from arc.ml import retrain as rt
    from arc.ml.refresh import history_cache_end

    opts = ctx.spec.options
    out = data_dir or _ml_data_dir(ctx)
    post = post or _analyst_poster(ctx)
    stop_at = dtm.time.fromisoformat(str(opts.get("stop_at") or "21:00"))
    deadline = dtm.datetime.combine(ctx.now.astimezone(ET).date(), stop_at, ET)

    def _stop() -> bool:
        ctx.heartbeat()
        return ctx.clock() >= deadline

    families = [str(f) for f in (opts.get("families") or ["credit", "debit"])]
    end = history_cache_end(out, ctx.now.astimezone(ET).date())
    if end is None:
        msg = f"no history cache under {out} (history.topup first)"
        raise JobSkippedError(msg)
    info = (extend or rt.extend_ledger)(
        out,
        data_end=end,
        ranking_file=_REPO_ROOT / "config" / "ranking.yaml",
        universe=str(opts.get("universe") or "c500"),
        workers=int(opts.get("workers") or 6),
        stop=_stop,
        say=lambda m: log.info("ml.retrain.ledger", msg=m),
    )
    if not info.get("complete"):
        text = (
            f"🧪 ml.retrain: ledger extension to {info.get('data_end')} paused with "
            f"{info.get('pending')} ticker(s) pending; resumes on the next run "
            "(`arc routines run ml.retrain`) — no retrain this time"
        )
        post(text)
        raise JobSkippedError(text, notice="")
    res = (retrain or rt.retrain_in_child)(
        repo=_REPO_ROOT,
        data_dir=out,
        code_sha=_git_sha(_REPO_ROOT),
        families=families,
        months=int(opts.get("holdout_months") or rt.HOLDOUT_MONTHS),
        min_gap_days=int(opts.get("min_gap_days") or rt.MIN_GAP_DAYS),
        env=dict(os.environ),
        timeout_s=float(opts.get("max_runtime_s") or 4 * 3600),
    )
    post("🧪 " + res.summary())
    metrics = {**res.metrics(), "ledger": info}
    errors = res.errors()
    if families and len(errors) == len(families):
        msg = "ml.retrain failed for every family: " + "; ".join(
            f"{k}: {v}" for k, v in sorted(errors.items())
        )
        raise RuntimeError(msg)
    return JobResult(summary=res.summary(), metrics=metrics)


def _store_path(conn: sqlite3.Connection) -> Path:
    if (path := _store_file(conn)) is not None:
        return path
    msg = "this job needs a file-backed audit store"
    raise RuntimeError(msg)


def backtest_recon_source(
    ctx: JobContext, *, repo_root: Path | None = None, view: Any | None = None
) -> JobResult:
    """E7.22 (D125): weekly live <-> sim reconciliation by replay (report only).

    Reads the audit store (and with ``arm: all`` the D69 arm stores) read-only, replays
    them through the sim on the EOD history and writes the report
    (``docs/RESEARCH/live-sim-recon.md``), the Analyst's drift slot
    (``docs/RESEARCH/studies/reconciliation.json``) and the per-row detail
    (``data/backtest/recon/``, gitignored). Never touches a config default.
    """
    from arc.backtest.cli import _git_sha
    from arc.backtest.recon import menu_measure_at, run_recon, write_outputs

    root = repo_root or _REPO_ROOT
    opts = ctx.spec.options

    def _p(key: str, default: str) -> Path:
        p = Path(str(opts.get(key) or default))
        return p if p.is_absolute() else root / p

    arm = str(opts.get("arm") or "control")
    if arm not in ("control", "all"):
        msg = f"backtest.recon: arm must be control or all, got {arm!r}"
        raise ValueError(msg)
    rep = run_recon(
        _store_path(ctx.conn),
        data_dir=_p("data_dir", "data"),
        now=ctx.now,
        arm="all" if arm == "all" else "control",
        view=view,
        settings=ctx.settings,
        menu_measure_for=menu_measure_at(root),
        git_sha=_git_sha(root),
    )
    write_outputs(
        rep,
        report_md=_p("report", "docs/RESEARCH/live-sim-recon.md"),
        reconciliation_json=_p("reconciliation", "docs/RESEARCH/studies/reconciliation.json"),
        out_dir=_p("out_dir", "data/backtest/recon"),
    )
    metrics = {
        "fills": len(rep.slippage),
        "proposals": len(rep.overlap),
        "closed": len(rep.exits),
        "stances": len(rep.stance),
        "stores": len(rep.stores),
    }
    summary = (
        f"recon: {metrics['fills']} fills, {metrics['proposals']} proposals, "
        f"{metrics['closed']} closed trades, {metrics['stances']} stances over "
        f"{metrics['stores']} store(s)"
    )
    return JobResult(summary=summary, metrics=metrics)


def betas_source(
    ctx: JobContext,
    market: MarketDataProvider | None = None,
    take: Callable[[], object] | None = None,
) -> JobResult:
    """E3.6 (D62): today's 1y daily beta vs SPY per ticker -> ``betas`` table.

    Covers the active list + open underlyings (+ today's candidates) and SPY/QQQ/IWM.
    No context kind is written (``writes: []``): the gate inputs, portfolio_context,
    the monitor and the Tower read the table through ``arc.betas.store.betas_used``.
    E28.4 (D131): the same closes give every pair's 60-session return correlation ->
    ``correlations`` (read through ``arc.betas.corr_store.corr_matrix``).
    """
    from arc.betas.refresh import BARS_ADJUSTMENT, refresh_betas, refresh_tickers

    day = ctx.now.astimezone(ET).date()
    names = _data_tickers(ctx)
    only: list[str] | None = None
    if _paper_covered(ctx):
        from arc.live_inputs import uncovered_betas

        only = uncovered_betas(ctx.conn, refresh_tickers(names), day)
        if not only:
            return _covered_result()
    if market is None:  # pragma: no cover - live Alpaca (integration)
        from arc.data.alpaca import AlpacaMarketData

        market = AlpacaMarketData(bars_adjustment=BARS_ADJUSTMENT)
    if take is None:  # pragma: no cover - live shared Alpaca data budget
        from arc.ingest.finnhub import DbRateLimiter
        from arc.iv.alpaca_history import RATE_STATE_KEY

        take = DbRateLimiter(
            ctx.conn,
            calls_per_minute=ctx.settings.alpaca_data_calls_per_minute,
            key=RATE_STATE_KEY,
        ).acquire
    res = refresh_betas(ctx.conn, market, names, day, now=ctx.now, take=take, only=only)
    _data_result(
        ctx,
        "betas",
        "alpaca",
        [{"ticker": r.ticker, "beta": r.beta, "n_days": r.n_days} for r in res.rows],
        len(res.rows),
    )
    if not res.rows and res.errors:
        msg = f"no betas computed ({len(res.errors)} errors, e.g. {next(iter(res.errors.items()))})"
        raise RuntimeError(msg)
    spy = next((r.beta for r in res.rows if r.ticker == "SPY"), None)
    few = [r.ticker for r in res.rows if r.beta is None]
    return JobResult(
        summary=(
            f"{len(res.rows)} betas vs SPY for {day}"
            + (f" · SPY {spy:.2f}" if spy is not None else "")
            + (f" · {len(few)} too few days ({', '.join(few[:5])})" if few else "")
            + (f" · {len(res.errors)} errors" if res.errors else "")
            + f" · {len(res.corr_rows)} pair correlations"
        ),
        metrics=res.metrics(),
    )


def levels_source(
    ctx: JobContext,
    market: MarketDataProvider | None = None,
    take: Callable[[], object] | None = None,
    clock: Callable[[], float] | None = None,
) -> JobResult:
    """E23.0 (D98): pre-market volume profile + options OI walls -> ``levels`` entries.

    Covers the active list + open underlyings (+ today's candidates) and SPY/QQQ/IWM.
    One ``levels`` entry per ticker (subject = ticker); the regime step merges today's
    entry into the technicals. Both ``volume_profile`` and ``oi_walls`` off = a skip
    (no request). Context only, never a gate input.
    """
    import time as _time

    from arc.levels.refresh import refresh_levels

    r = ctx.routines
    if not (r.volume_profile.enabled or r.oi_walls.enabled):
        msg = "volume_profile and oi_walls are off (strategy.yaml)"
        raise JobSkippedError(msg)
    names = _data_tickers(ctx)
    if _paper_covered(ctx):
        from arc.live_inputs import uncovered_subjects

        names = uncovered_subjects(ctx.conn, "levels", names, ctx.now)
        if not names:
            return _covered_result()
    if market is None:  # pragma: no cover - live Alpaca (integration)
        from arc.data.alpaca import AlpacaMarketData

        market = AlpacaMarketData()
    if take is None:  # pragma: no cover - live shared Alpaca data budget
        from arc.ingest.finnhub import DbRateLimiter
        from arc.iv.alpaca_history import RATE_STATE_KEY

        take = DbRateLimiter(
            ctx.conn,
            calls_per_minute=ctx.settings.alpaca_data_calls_per_minute,
            key=RATE_STATE_KEY,
        ).acquire
    day = ctx.now.astimezone(ET).date()
    res = refresh_levels(
        market,
        names,
        day,
        vp_cfg=r.volume_profile,
        oi_cfg=r.oi_walls,
        sleeves=ctx.settings.entry_sleeves,
        feed=ctx.settings.alpaca_history_feed,
        take=take,
        max_runtime_s=float(ctx.options.get("max_runtime_s", 900)),
        clock=clock or _time.monotonic,
    )
    _data_result(ctx, "levels", "alpaca", res.metrics(), len(res.payloads))
    if not res.payloads and res.errors:
        first = next(iter(res.errors.items()))
        msg = f"no levels computed ({len(res.errors)} errors, e.g. {first})"
        raise RuntimeError(msg)
    for payload in res.payloads:
        ctx.write("levels", payload.ticker, payload)
    return JobResult(summary=res.summary(), metrics=res.metrics())


def ex_dividend_source(ctx: JobContext) -> JobResult:
    """E4.5: next cash-dividend ex-date per ticker (Alpaca corporate actions)."""
    from arc.ingest.options_data import fetch_ex_dividends
    from arc.routines.config import horizon_days_option

    horizon = horizon_days_option(ctx.job, ctx.options)
    tickers = _data_tickers(ctx)
    if _paper_covered(ctx):
        from arc.live_inputs import uncovered_subjects

        tickers = uncovered_subjects(ctx.conn, "ex_dividend", tickers, ctx.now)
        if not tickers:
            return _covered_result()
    found = fetch_ex_dividends(tickers, ctx.now.astimezone(ET).date(), horizon)
    _data_result(
        ctx,
        "corporate_actions",
        "alpaca",
        {k: v.model_dump(mode="json") for k, v in found.items()},
        len(found),
    )
    for ticker, payload in sorted(found.items()):
        ctx.write("ex_dividend", ticker, payload)
    return JobResult(
        summary=f"{len(found)} ex-dividend dates within {horizon}d of {len(tickers)} tickers",
        metrics={"ex_dividends": len(found), "tickers": len(tickers)},
    )


def earnings_robinhood_source(
    ctx: JobContext, client: DataReader | None = None, notifier: OpsNotifier | None = None
) -> JobResult:
    """E29.11 (D143): Robinhood's report dates next to Finnhub's -> ``earnings_dates``.

    Schema drift, a lapsed login or an unreadable answer fails the run and writes
    nothing (the monitor's ``feed:earnings_robinhood`` alert). Posts per
    :func:`arc.ingest.earnings_check.post_updates`.
    """
    import datetime as dt
    from collections import Counter

    from arc.context.kinds import EarningsDatesPayload
    from arc.ingest import earnings_check as ec
    from arc.monitoring.alerts import LogOpsNotifier, SlackOpsNotifier
    from arc.pipeline.market import ETF_UNDERLYINGS, next_earnings
    from arc.routines.config import horizon_days_option
    from arc.universe.tiers import core_tickers

    today = ctx.now.astimezone(ET).date()
    end = today + dt.timedelta(days=horizon_days_option(ctx.job, ctx.options))
    asked = sorted({*_data_tickers(ctx), *core_tickers(ctx.settings)} - ETF_UNDERLYINGS)
    if not asked:
        msg = "no stocks to check"
        raise JobSkippedError(msg)
    if client is None:  # pragma: no cover - live OAuth token store + network
        from arc.broker.robinhood.data import market_data_client

        client = market_data_client(now=ctx.clock)
    found = ec.fetch_calendar(client, asked, today, end)
    rows = ec.compare(asked, found, next_earnings(ctx.conn, asked, today), end)
    payload = EarningsDatesPayload(
        as_of=today, window_end=end, fetched_at=ctx.clock(), asked=asked, rows=rows
    )
    _data_result(ctx, ec.TOOL, "robinhood", payload.model_dump(mode="json"), len(found))
    ctx.write(ec.KIND, ec.SUBJECT, payload)
    if notifier is None:
        slack = ctx.run_env.slack
        channel = ctx.routines.monitoring.alert_channel
        notifier = SlackOpsNotifier(channel) if slack else LogOpsNotifier()
    gate_on = ctx.settings.earnings_robinhood_gate
    ec.post_updates(ctx.conn, payload, notifier, gate_on=gate_on, now=ctx.now)
    n = Counter(r.status for r in rows)
    one = n["robinhood_only"] + n["finnhub_only"]
    return JobResult(
        summary=(
            f"{len(rows)} of {len(asked)} stocks report by {end}: {n['agree']} agree, "
            f"{n['differ']} differ, {one} in one source only"
        ),
        metrics={"asked": len(asked), "reports": len(rows), **n},
    )


def edgar_source(ctx: JobContext) -> JobResult:
    """SEC filings (D47: published = accepted time; older than ``max_age`` never stored)."""
    from arc.ingest.edgar import fetch_edgar
    from arc.ingest.sources import SourceRegistry

    tickers = ctx.options.get("tickers")
    reg = SourceRegistry.from_routines(ctx.routines)
    max_age = reg.max_age_for(ctx.job) if ctx.job in reg.sources else None
    return _source_result(
        ctx,
        fetch_edgar(
            ctx.conn,
            ctx.settings,
            now=ctx.now,
            max_age=max_age,
            tickers=[str(t).upper() for t in tickers] if tickers else None,
        ),
    )


EARNINGS_NO_KEY_DAY = "earnings:no_api_key_notice"


def _alpaca_news_get(ctx: JobContext) -> Any:  # pragma: no cover - live keys
    """The Alpaca news getter, or ``None`` when no Alpaca key is set (``no_api_key``)."""
    from arc.data.alpaca import _get_keys
    from arc.ingest.ticker_news import alpaca_getter

    try:
        key, secret = _get_keys()
    except RuntimeError:
        return None
    return alpaca_getter(key, secret)


def _finnhub_news_client(ctx: JobContext) -> Any:
    """Finnhub client on the shared 55/min budget, or ``None`` without a key."""
    from arc.ingest.finnhub import DbRateLimiter, FinnhubClient, FinnhubNoKey

    s = ctx.settings
    try:
        return FinnhubClient(
            s.finnhub_api_key,
            limiter=DbRateLimiter(ctx.conn, calls_per_minute=s.finnhub_calls_per_minute),
        )
    except FinnhubNoKey:
        return None


def ticker_news_source(
    ctx: JobContext,
    *,
    alpaca_get: Any = "live",
    finnhub_client: Any = "live",
    sleep: Callable[[float], None] | None = None,
) -> JobResult:
    """E14.1 (D60): ticker-tagged news (Alpaca/Benzinga, Finnhub fallback) for the scope.

    Scope = active list ∪ open underlyings (``tickers: active_list``, capped at
    ``max_tickers``). Outcomes: nothing answered and every reason ``no_api_key`` ->
    ``skipped`` (``no_api_key``); nothing answered otherwise -> ``failed``
    (``forbidden`` / ``rate_limited`` / ``error``); some tickers answered -> ``ok``
    with ``failed_tickers``. Never ``ok · 0`` for a run no provider answered.
    """
    import datetime as dt
    import time

    from arc.ingest.sources import SourceRegistry
    from arc.ingest.ticker_news import fetch_ticker_news, source_key
    from arc.ingest.ticker_news_config import TickerNewsConfig

    cfg = TickerNewsConfig.from_options(ctx.options)
    scope = _options_fast_tickers(ctx, int(ctx.options.get("max_tickers", 50)))
    if not scope:
        msg = "ticker_news: empty scope (no active list, no open underlyings)"
        raise JobSkippedError(msg)
    reg = SourceRegistry.from_routines(ctx.routines)
    keys = [source_key(n) for n in cfg.enabled if source_key(n) in reg.sources]
    window = reg.max_age_for(keys[0]) if keys else None
    max_age = (
        window.duration
        if window is not None and window.duration is not None
        else dt.timedelta(hours=12)
    )
    fetched = fetch_ticker_news(
        ctx.conn,
        cfg,
        scope,
        now=ctx.now,
        max_age=max_age,
        alpaca_get=_alpaca_news_get(ctx) if alpaca_get == "live" else alpaca_get,
        finnhub_client=(_finnhub_news_client(ctx) if finnhub_client == "live" else finnhub_client),
        sleep=sleep or time.sleep,
        run_id=ctx.run_id,
    )
    for name, run in fetched.inputs.items():
        ctx.record_input(
            f"ticker_news.{name}",
            run.type,
            {"tickers": run.tickers, "status": run.status},
            as_of=ctx.now,
            count=run.articles,
        )
    unresolved = fetched.unresolved
    answered = [t for t in fetched.scope if t not in unresolved]
    if not answered:
        # every input's reasons: a keyless fallback never hides the primary's 403/429
        reasons = {r for run in fetched.inputs.values() for r in run.failed.values()}
        detail = "; ".join(
            f"{n}: {r.status} ({'; '.join(r.errors[:2]) or ','.join(sorted(r.reasons))})"
            for n, r in fetched.inputs.items()
            if r.status != "not_needed"
        )
        if reasons <= {"no_api_key"}:
            msg = f"no_api_key: no ticker_news input has a key ({detail})"
            raise JobSkippedError(msg)
        reason = next((r for r in ("forbidden", "rate_limited", "error") if r in reasons), "error")
        msg = f"ticker_news {reason}: no input answered ({detail})"
        raise RuntimeError(msg)
    res = _source_result(ctx, fetched.docs)
    per_input = ", ".join(f"{n} {fetched.new[n]}" for n in fetched.inputs)
    n_filtered = sum(fetched.filtered.values())
    covered = sorted(fetched.seen_tickers)
    summary = f"{res.summary} ({per_input}), {n_filtered} filtered"
    summary += f" · {len(covered)}/{len(fetched.scope)} names"
    if unresolved:
        summary += f" · {len(unresolved)} failed ({', '.join(sorted(unresolved)[:5])})"
    metrics: dict[str, Any] = {
        **res.metrics,
        "filtered": n_filtered,
        "duplicates": fetched.duplicates,
        "stale": fetched.stale,
        "scope": len(fetched.scope),
        "covered": len(covered),
        "covered_tickers": covered,
        "per_ticker": dict(sorted(fetched.per_ticker.items())),
        "inputs": {n: r.status for n, r in fetched.inputs.items()},
        "calls": {n: r.calls for n, r in fetched.inputs.items()},
        "failed_tickers": dict(sorted(unresolved.items())),
    }
    metrics.update({f"new_{n}": fetched.new[n] for n in fetched.inputs})
    metrics.update({f"filtered_{n}": fetched.filtered[n] for n in fetched.inputs})
    return JobResult(summary=summary, metrics=metrics)


def earnings_source(ctx: JobContext) -> JobResult:
    """E4.1d: no key -> ``skipped`` (``no_api_key``, one notice per day); a fetch,
    HTTP, JSON, truncation or rate-limit error propagates -> ``failed`` + alert.

    Fetch knobs (``row_cap``, ``chunk_days``, ``rate_limit_per_min``, ...) are the
    job's options in ``config/routines.yaml``.
    """
    from arc.ingest.earnings import EarningsFetchConfig, EarningsNoKeyError, fetch_earnings
    from arc.routines.runs import RoutineStateRepo

    cfg = EarningsFetchConfig.from_options(ctx.options)
    try:
        docs = fetch_earnings(ctx.conn, ctx.settings, cfg=cfg, today=ctx.now.date())
    except EarningsNoKeyError as exc:
        state = RoutineStateRepo(ctx.conn)
        day = ctx.now.astimezone(ET).date().isoformat()
        notice = ""
        if state.get(EARNINGS_NO_KEY_DAY) != day:
            state.set(EARNINGS_NO_KEY_DAY, day, now=ctx.now)
            notice = (
                "earnings calendar skipped: no_api_key (set ARC_FINNHUB_API_KEY in "
                "~/.hermes/.env); next_earnings is empty, so short premium on stocks "
                "fails closed"
            )
        raise JobSkippedError(str(exc), notice=notice) from exc
    return _source_result(ctx, docs)


# ---------------------------------------------------------------------------
# E4.8 (D46): Finnhub per-ticker context jobs (typed kinds, never raw docs)
# ---------------------------------------------------------------------------

FINNHUB_NO_KEY_DAY = "finnhub:no_api_key_notice"
FINNHUB_MAX_FAILED_SHARE = 0.5  # more than half the tickers failed -> the run fails
FINNHUB_EARNINGS_FULL_KEY = "finnhub:earnings_history:last_full"


def _finnhub_run(ctx: JobContext, kind: str, *, recent_only: bool = False) -> JobResult:
    """Shared body of the four Finnhub context jobs (E4.1d outcome rules).

    No key -> ``skipped`` (``no_api_key``, one notice per day). 403 -> ``failed``
    (``forbidden``), 429 after one retry -> ``failed`` (``rate_limited``). All tickers
    failed, or more than half -> ``failed``; fewer -> ``ok`` with ``failed_tickers``.
    Job options: ``tickers`` (replaces the seed list), ``max_tickers``.
    """
    import time

    from arc.ingest.finnhub import DbRateLimiter, FinnhubClient, FinnhubError, FinnhubNoKey
    from arc.ingest.finnhub_context import (
        InsiderRules,
        fetch_per_ticker,
        recent_reporters,
        ticker_scope,
    )
    from arc.pipeline.market import ETF_UNDERLYINGS
    from arc.routines.runs import RoutineStateRepo
    from arc.universe.ingest import IngestUniverse

    started = time.monotonic()
    s = ctx.settings
    try:
        client = FinnhubClient(
            s.finnhub_api_key,
            limiter=DbRateLimiter(ctx.conn, calls_per_minute=s.finnhub_calls_per_minute),
        )
    except FinnhubNoKey as exc:
        state = RoutineStateRepo(ctx.conn)
        day = ctx.now.astimezone(ET).date().isoformat()
        notice = ""
        if state.get(FINNHUB_NO_KEY_DAY) != day:
            state.set(FINNHUB_NO_KEY_DAY, day, now=ctx.now)
            notice = (
                "Finnhub context skipped: no_api_key (set ARC_FINNHUB_API_KEY in "
                "~/.hermes/.env); earnings history, insider, analyst and fundamentals "
                "context is not refreshed"
            )
        raise JobSkippedError(str(exc), notice=notice) from exc

    today = ctx.now.astimezone(ET).date()
    from arc.universe.tiers import TIER_ORDER, active_by_tier

    universe = IngestUniverse.from_settings(s, now=ctx.now, conn=ctx.conn)
    # E12.4: open underlyings -> today's candidates -> core -> momentum -> discovery
    # (today's active list by tier); a `tickers` job option replaces the tier part.
    if ctx.options.get("tickers"):
        tiers: dict[str, list[str]] = {"tickers": list(ctx.options["tickers"])}
    else:
        by_tier = active_by_tier(ctx.conn, s, ctx.now)
        tiers = {t.value: by_tier.get(t, []) for t in TIER_ORDER}
    scope = ticker_scope(
        ctx.conn,
        tiers=tiers,
        now=ctx.now,
        max_tickers=int(ctx.options.get("max_tickers", s.finnhub_max_tickers)),
        master=universe.master,
        etfs=ETF_UNDERLYINGS,
    )
    tickers = scope.tickers
    if recent_only:
        lo, hi = (int(x) for x in ctx.options.get("recent_report_days", [1, 3]))
        tickers = recent_reporters(ctx.conn, tickers, today, lo, hi)
    if _paper_covered(ctx):
        from arc.live_inputs import uncovered_subjects

        tickers = uncovered_subjects(ctx.conn, kind, tickers, ctx.now)
        if not tickers:
            return _covered_result()
    rules = InsiderRules(
        window_days=s.finnhub_insider_window_days,
        cluster_buyers=s.finnhub_cluster_buyers,
        cluster_days=s.finnhub_cluster_days,
    )
    try:
        run = fetch_per_ticker(
            client,
            kind,  # type: ignore[arg-type]
            tickers,
            today=today,
            write=lambda t, p: ctx.write(kind, t, p),
            rules=rules,
        )
    finally:
        # D27: endpoints, call count and as_of in the run manifest (never the key).
        ctx.record_input(
            "finnhub:" + ",".join(sorted(client.endpoints)),
            "finnhub",
            {"endpoints": client.endpoints, "tickers": tickers},
            as_of=ctx.now,
            count=client.calls,
        )
    duration = round(time.monotonic() - started, 1)
    log.info(
        "finnhub.done",
        job=ctx.job,
        kind=kind,
        calls=client.calls,
        tickers=len(tickers),
        written=run.written,
        empty=len(run.empty),
        failed=len(run.failed),
        dropped=len(scope.dropped),
        etfs_skipped=len(scope.etfs_skipped),
        duration_s=duration,
    )
    metrics: dict[str, Any] = {
        "calls": client.calls,
        "tickers": len(tickers),
        "written": run.written,
        "empty_tickers": run.empty,
        "failed_tickers": sorted(run.failed),
        "duration_s": duration,
        "endpoints": dict(client.endpoints),
        "as_of": today.isoformat(),
        "scope": {**scope.sources, "dropped": len(scope.dropped), "etfs": len(scope.etfs_skipped)},
        "mode": "recent_reporters" if recent_only else "full",
    }
    if run.failed and (
        len(run.failed) == len(tickers) or len(run.failed) / len(tickers) > FINNHUB_MAX_FAILED_SHARE
    ):
        sample = "; ".join(f"{t}: {e}" for t, e in list(run.failed.items())[:3])
        msg = f"{len(run.failed)}/{len(tickers)} tickers failed ({sample})"
        raise FinnhubError(msg)
    summary = (
        f"{run.written} {kind} written · {len(tickers)} tickers · {client.calls} calls"
        + (
            f" · {len(run.failed)} failed ({', '.join(sorted(run.failed)[:5])})"
            if run.failed
            else ""
        )
        + (f" · {len(scope.dropped)} over cap" if scope.dropped else "")
    )
    return JobResult(summary=summary, metrics=metrics)


def finnhub_insider_source(ctx: JobContext) -> JobResult:
    """E4.8: open-market insider buys/sells per ticker -> ``insider_activity``."""
    return _finnhub_run(ctx, "insider_activity")


def finnhub_recs_source(ctx: JobContext) -> JobResult:
    """E4.8: monthly analyst recommendation trend per ticker -> ``analyst_recs``."""
    return _finnhub_run(ctx, "analyst_recs")


def finnhub_fundamentals_source(ctx: JobContext) -> JobResult:
    """E4.8: trimmed basic financials per ticker -> ``fundamentals``."""
    return _finnhub_run(ctx, "fundamentals")


def finnhub_earnings_history_source(ctx: JobContext) -> JobResult:
    """E4.8: EPS surprises per ticker -> ``earnings_history``.

    The whole scope once a week: on a ``full_days`` weekday (default Monday), or on
    any run when the last full run is ``full_every_days`` (default 7) or more days
    old (a Monday holiday still gets its weekly refresh on Tuesday). Other runs
    fetch only the tickers whose earnings date was ``recent_report_days`` (default
    1-3) days ago, so a fresh report lands the morning after.
    """
    from arc.routines.config import Weekday
    from arc.routines.runs import RoutineStateRepo

    today = ctx.now.astimezone(ET).date()
    full_days = {str(d).lower()[:3] for d in ctx.options.get("full_days", ["mon"])}
    full = any(Weekday(d).weekday_index == today.weekday() for d in full_days)
    state = RoutineStateRepo(ctx.conn)
    last = state.get(FINNHUB_EARNINGS_FULL_KEY)
    every = int(ctx.options.get("full_every_days", 7))
    if last is None or (today - _date_of(last)).days >= every:
        full = True
    result = _finnhub_run(ctx, "earnings_history", recent_only=not full)
    if full:
        state.set(FINNHUB_EARNINGS_FULL_KEY, today.isoformat(), now=ctx.now)
    return result


def _date_of(text: str) -> _dt.date:
    import datetime as dt

    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return dt.date.min


def resolve_universe(ctx: JobContext, *, write: Callable[..., Any] | None = None) -> ActiveUniverse:
    """D51: resolve today's active list (no network) and write ``active_universe``.

    Overflow past ``universe_active_max`` is journaled ``universe:over_active_cap``.
    *write* (E12.2) replaces ``ctx.write``, e.g. to cap the entry's TTL.
    """
    from arc.universe.tiers import build_active, record_active

    active, _ = build_active(ctx.conn, ctx.settings, ctx.now)
    ctx.record_input(
        "active_universe", "tiers", active.tickers, as_of=ctx.now, count=len(active.members)
    )
    record_active(
        ctx.conn,
        active,
        at=ctx.now,
        write=write or ctx.write,
        run_id=ctx.run_id,
        chain_run_id=ctx.chain_run_id,
    )
    return active


def symbols_source(ctx: JobContext) -> JobResult:
    """Pre-market universe job (E5.7 / D28, D51).

    Every trading day: resolves the D51 active list (``active_universe``, no
    network). On the ``refresh_days`` (Mondays), or when the cache is missing or
    older than ``symbol_master.refresh_days``: refreshes the symbol master (SEC
    tickers ∪ Alpaca optionable), the only scheduled writer of the cache that
    ingest and the Scalp read (they never fetch mid-run).
    """
    from arc.universe import load_symbol_master, load_universe_config, refresh_symbol_master

    cfg = load_universe_config(ctx.settings.universe_config_file)
    weekday = ctx.now.astimezone(ET).strftime("%a").lower()
    refresh_on = [str(d).lower() for d in ctx.options.get("refresh_days", ["mon"])]
    cached = load_symbol_master(
        cfg.symbol_master,
        user_agent=ctx.settings.edgar_user_agent,
        now=ctx.now,
        fetch_if_missing=False,
    )
    due = (
        weekday in refresh_on
        or cached is None
        or cached.is_stale(ctx.now, cfg.symbol_master.refresh_days)
        or not cached.broker_current  # E2.5c: the last refetch lost Alpaca, retry now
    )
    metrics: dict[str, Any] = {}
    parts: list[str] = []
    if due:
        master = refresh_symbol_master(
            cfg.symbol_master, user_agent=ctx.settings.edgar_user_agent, now=ctx.now
        )
        ctx.record_input(
            "symbol_master",
            "sec+alpaca",
            sorted(master.symbols),
            as_of=master.fetched_at,
            count=len(master.symbols),
        )
        optionable = master.optionable
        note = ""
        if not master.broker_current:  # E2.5c
            since = master.broker_date
            kept = "no broker flags" if since is None else f"flags kept from {since:%Y-%m-%d}"
            note = f"; Alpaca list unavailable, {kept}, retry next run"
        parts.append(f"{len(master.symbols)} symbols ({optionable} optionable{note})")
        metrics |= {"symbols": len(master.symbols), "optionable": optionable, **master.sources}
    active = resolve_universe(ctx)
    c = active.counts
    parts.append(
        f"active {len(active.members)} (core {c['core']} · momentum {c['momentum']} · "
        f"discovery {c['discovery']} · trending {c.get('trending', 0)})"
    )
    metrics |= {"active": len(active.members), **{f"tier_{k}": v for k, v in c.items()}}
    return JobResult(summary=" · ".join(parts), metrics=metrics)


def run_momentum(
    *,
    settings: ArcSettings,
    options: Mapping[str, Any],
    now: _dt.datetime,
    get: Callable[[str], bytes] | None = None,
) -> Any:
    """E12.2: fetch + select the momentum tier (no write). Returns a ``MomentumFetch``.

    Source order and feed size are universe.yaml ``momentum.source_order`` / ``size``
    (E20.4, D85); *options* ``source_order`` (the CLI's ``--source``) overrides the order.
    Raises :class:`arc.universe.momentum.MomentumError` when every source fails.
    """
    from arc.pipeline.market import ETF_UNDERLYINGS
    from arc.universe import load_symbol_master
    from arc.universe.config import universe_config
    from arc.universe.momentum import fetch_momentum

    cfg = universe_config(settings)
    master = load_symbol_master(
        cfg.symbol_master, user_agent=settings.edgar_user_agent, now=now, fetch_if_missing=False
    )
    order = [str(s) for s in options.get("source_order", cfg.momentum.source_order)]
    return fetch_momentum(
        cfg.momentum,
        source_order=order,
        size=cfg.momentum.size,
        user_agent=settings.edgar_user_agent,
        master=master,
        etfs=ETF_UNDERLYINGS | set(cfg.tiers.reference()),
        get=get,
    )


def universe_momentum_source(ctx: JobContext) -> JobResult:
    """E12.2 / D51: monthly S&P 500 Momentum top N (SPMO holdings) -> ``universe_tier``.

    Writes the ``momentum`` tier entry (TTL from the job's ``context:`` policy, 35d),
    records the fetched page's digest + URL + as-of in the run manifest (D27), posts
    the monthly diff as a notice, then re-resolves today's active list. Every source
    failing raises: the run is ``failed`` + alerted, nothing is written, and the
    previous entry stays valid until its TTL.
    """
    import datetime as dt

    from arc.universe.config import universe_config
    from arc.universe.momentum import (
        build_payload,
        is_stale,
        notice_line,
        previous_members,
        tier_diff,
    )

    fetch = run_momentum(settings=ctx.settings, options={}, now=ctx.now)
    today = ctx.now.astimezone(ET).date()
    cfg = universe_config(ctx.settings).momentum
    stale = is_stale(fetch.as_of, today, cfg.stale_after_days)
    as_of_dt = dt.datetime.combine(fetch.as_of, dt.time(), tzinfo=ET) if fetch.as_of else None
    ctx.record_input(
        "spmo_holdings", fetch.url, None, as_of=as_of_dt, count=len(fetch.rows), digest=fetch.digest
    )
    previous = previous_members(ctx.conn)
    order = cfg.source_order
    line = notice_line(fetch, previous, stale=stale, primary=order[0] if order else "")
    ctx.write("universe_tier", "momentum", build_payload(fetch, now=ctx.now))
    # The job's `context:` (35d) is for the tier entry; the active list keeps its own
    # `context_ttl` (1 session), so tomorrow's runs re-resolve it.
    active_ttl = ctx.routines.context_ttl.get("active_universe")

    def write_active(kind: str, subject: str, payload: Any, **kw: Any) -> Any:
        return ctx.write(kind, subject, payload, ttl=active_ttl.ttl if active_ttl else None, **kw)

    active = resolve_universe(ctx, write=write_active)
    added, removed = tier_diff(previous or [], fetch.tickers)
    return JobResult(
        summary=f"{line} · active {len(active.members)}",
        notice=line,
        metrics={
            "names": len(fetch.picks),
            "rows": len(fetch.rows),
            "source": fetch.source,
            "source_as_of": fetch.as_of.isoformat() if fetch.as_of else None,
            "stale": stale,
            "partial": fetch.partial,
            "added": added,
            "removed": removed,
            "dropped": [f"{s}:{r}" for s, r in fetch.dropped],
            "source_errors": fetch.errors,
            "active": len(active.members),
        },
    )


def retail_buzz_source(
    ctx: JobContext, *, get: Callable[[str, float, int], bytes] | None = None
) -> JobResult:
    """E13.19 (D58): daily Reddit (ApeWisdom) + Stocktwits pull -> one ``retail_buzz``
    entry (subject ``all``) with each input's raw rows. Inputs are independent: a
    failed one is recorded ``failed`` and contributes nothing; every input failing
    raises (``failed`` + alerted, nothing written)."""
    from arc.ingest.retail_buzz import fetch_retail_buzz, http_getter
    from arc.ingest.retail_buzz_config import RetailBuzzConfig

    cfg = RetailBuzzConfig.from_options(ctx.options)
    payload = fetch_retail_buzz(
        cfg, now=ctx.now, get=get or http_getter(ctx.settings.edgar_user_agent)
    )
    for name, inp in payload.inputs.items():
        ctx.record_input(
            f"retail_buzz.{name}",
            " ".join(inp.urls) or inp.type,
            None,
            as_of=ctx.now,
            count=len(inp.rows),
            digest=inp.digest or None,
        )
    live = payload.live
    if not live:
        detail = "; ".join(f"{n}: {i.error or i.status}" for n, i in payload.inputs.items())
        msg = f"retail_buzz: no input answered ({detail})"
        raise RuntimeError(msg)
    ctx.write("retail_buzz", "all", payload)
    counts = {n: len(i.rows) for n, i in payload.inputs.items()}
    failed = [n for n in payload.inputs if n not in live]
    summary = " · ".join(f"{n} {c}" for n, c in counts.items())
    if failed:
        summary += " · no data: " + ", ".join(failed)
    return JobResult(
        summary=summary,
        metrics={
            "inputs": {n: i.status for n, i in payload.inputs.items()},
            "rows": counts,
            "input_errors": {n: payload.inputs[n].error for n in failed},
        },
    )


def retail_sentiment_source(
    ctx: JobContext,
    *,
    get: Callable[[str, float, int], bytes] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> JobResult:
    """E14.6 (D60): Stocktwits per-symbol stream -> one ``retail_sentiment`` entry per
    ticker in scope (active list ∪ open underlyings, ``max_tickers``), serial with
    ``pace_s`` pacing. A 429 stops the run (``partial``) and keeps what was fetched;
    nothing fetched raises (``failed`` + alerted). Context only (never a gate input).
    """
    import time

    from arc.ingest.retail_sentiment import fetch_retail_sentiment, http_getter
    from arc.ingest.retail_sentiment_config import RetailSentimentConfig

    cfg = RetailSentimentConfig.from_options(ctx.options)
    scope = _options_fast_tickers(ctx, cfg.max_tickers)
    if not scope:
        msg = "retail_sentiment: empty scope (no active list, no open underlyings)"
        raise JobSkippedError(msg)
    fetched = fetch_retail_sentiment(
        cfg,
        scope,
        now=ctx.now,
        get=get or http_getter(ctx.settings.edgar_user_agent),
        sleep=sleep or time.sleep,
    )
    ctx.record_input(
        "retail_sentiment",
        cfg.url,
        {t: [r.tagged, r.bull_ratio] for t, r in fetched.readings.items()},
        as_of=ctx.now,
        count=len(fetched.readings),
    )
    if not fetched.readings:
        why = (
            "rate limited (429)"
            if fetched.rate_limited
            else "; ".join(f"{t} {r}" for t, r in list(fetched.skipped.items())[:3])
        )
        msg = f"retail_sentiment: no ticker answered ({why})"
        raise RuntimeError(msg)
    for ticker, payload in fetched.readings.items():
        ctx.write("retail_sentiment", ticker, payload)
    n, m = len(fetched.readings), len(fetched.with_ratio)
    summary = f"{n} tickers · {m} with ratio"
    if fetched.partial:
        why = "429" if fetched.rate_limited else "request cap"
        summary += f" · partial ({why}; {len(fetched.not_reached)} not reached)"
    if fetched.skipped:
        summary += f" · {len(fetched.skipped)} skipped"
    summary += f" · {fetched.requests} requests in {fetched.wall_s:.0f}s"
    return JobResult(
        summary=summary,
        metrics={
            "tickers_requested": len(scope),
            "tickers_fetched": n,
            "with_ratio": m,
            "requests": fetched.requests,
            "wall_s": fetched.wall_s,
            "partial": fetched.partial,
            "rate_limited": fetched.rate_limited,
            "not_reached": fetched.not_reached,
            "skipped": fetched.skipped,
        },
    )


def run_trending_tier(
    *,
    conn: sqlite3.Connection,
    settings: ArcSettings,
    routines: RoutinesConfig,
    options: Mapping[str, Any] | None = None,
    now: _dt.datetime,
    screen: bool = True,
    market_factory: Callable[[], Any] | None = None,
    record_health: bool = False,
) -> Any:
    """E13.19 (D58): rank the latest ``retail_buzz`` entry into the trending tier
    (no write). Returns a ``TrendingResult``; raises ``TrendingError`` when the tier
    cannot be built (0 live inputs, no symbol master).

    The ranker knobs are universe.yaml ``trending:`` (E20.4, D85) with the D26 overrides
    on *settings*; *options* (e.g. the CLI's ``--scoring``) patch them for this run."""
    from datetime import timedelta

    from arc.context.categories import SourceCategory
    from arc.ingest.retail_buzz_config import RetailBuzzConfig
    from arc.universe import load_symbol_master
    from arc.universe.config import universe_config
    from arc.universe.guard import UniverseGuard
    from arc.universe.tiers import Tier, market_reference, tier_membership
    from arc.universe.trending import (
        TrendingOptions,
        latest_buzz,
        normalise_exclusions,
        run_trending,
    )

    ucfg = universe_config(settings)
    opts = TrendingOptions.from_options({**ucfg.trending.model_dump(), **(options or {})})
    buzz_spec = routines.sources.get("retail_buzz")
    enabled = (
        list(RetailBuzzConfig.from_options(buzz_spec.options).enabled)
        if buzz_spec is not None
        else []
    )
    max_age = routines.source_max_age("retail_buzz", SourceCategory.RETAIL_BUZZ).duration
    buzz, stale = latest_buzz(conn, now=now, max_age=max_age or timedelta(hours=24))
    master = load_symbol_master(
        ucfg.symbol_master, user_agent=settings.edgar_user_agent, now=now, fetch_if_missing=False
    )
    exclude: dict[str, str] = {
        t: tier.value
        for t, tier in tier_membership(conn, settings, now).items()
        if tier in (Tier.CORE, Tier.MOMENTUM, Tier.DISCOVERY)
    }
    if opts.exclude_market_reference:
        for t in market_reference(settings):
            exclude.setdefault(t, "market_reference")
    exclude = normalise_exclusions(exclude, ucfg.momentum.share_class_aliases)
    guard_screen: Callable[[str], Any] | None = None
    guard: UniverseGuard | None = None
    if screen:
        guard = UniverseGuard.from_settings(
            settings,
            now=now,
            master=master,
            config=ucfg,
            conn=conn,
            market_factory=market_factory,
        )
        profile = ucfg.tier_screen("trending")
        if profile != "none":
            guard_screen = lambda sym: guard.screen(sym, profile)  # noqa: E731
    res = run_trending(
        buzz,
        enabled=enabled,
        stale=stale,
        opts=opts,
        now=now,
        master=master,
        size=ucfg.sizes.trending,
        exclude=exclude,
        screen=guard_screen,
    )
    if record_health and guard is not None:  # E2.5c: the job only, never a CLI dry run
        guard.record_oi_health(conn, now)
    return res


def universe_trending_source(ctx: JobContext) -> JobResult:
    """E13.19 (D58): daily trending tier from the ``retail_buzz`` pull -> ``universe_tier``
    (subject ``trending``), then re-resolve today's active list.

    Journals every admission / screen fail / leveraged drop and posts the daily diff as
    a notice. D64 (E14.7): the written list merges the previous run's entry (48 h,
    universe.yaml ``carryover``); carried names are journaled ``universe:carried_over``.
    0 live inputs raises: ``failed`` + alerted, nothing written, so the previous entry
    stays valid until its 48 h end.
    """
    from arc.universe.carryover import apply_carryover, journal_carried
    from arc.universe.config import universe_config
    from arc.universe.tiers import Tier
    from arc.universe.trending import (
        build_payload,
        journal_decisions,
        notice_line,
        previous_members,
    )

    ucfg = universe_config(ctx.settings)
    res = run_trending_tier(
        conn=ctx.conn,
        settings=ctx.settings,
        routines=ctx.routines,
        options={},
        now=ctx.now,
        record_health=True,
    )
    for i in res.inputs:
        ctx.record_input(
            f"trending.{i.name}",
            " ".join(i.urls) or i.type,
            sorted(i.raw),
            as_of=ctx.now,
            count=i.count,
            digest=i.digest or None,
        )
    previous = previous_members(ctx.conn)
    journaled = journal_decisions(
        ctx.conn, res, at=ctx.now, run_id=ctx.run_id, chain_run_id=ctx.chain_run_id
    )
    # D64 (E14.7): merge the previous run's entry (<= 48 h, earlier ET day) on top
    payload, merged = apply_carryover(
        ctx.conn,
        build_payload(res, now=ctx.now),
        now=ctx.now,
        cfg=ucfg.carryover,
        size=ucfg.sizes.trending,
        excluded=res.carry_excluded,
    )
    tickers = [m.ticker for m in payload.members]
    carried = [m.ticker for m in merged.carried]
    journaled["universe:carried_over"] = journal_carried(
        ctx.conn,
        merged,
        tier=Tier.TRENDING,
        at=ctx.now,
        run_id=ctx.run_id,
        chain_run_id=ctx.chain_run_id,
    )
    line = notice_line(res, previous, tickers=tickers, carried=carried)
    ctx.write("universe_tier", "trending", payload)
    active = resolve_universe(ctx)
    prev = set(previous or [])
    kept = sum(1 for m in active.members if m.tier.value == "trending")
    return JobResult(
        summary=f"{line} · active {len(active.members)} ({kept} trending)",
        notice=line,
        metrics={
            "names": len(tickers),
            "both_inputs": sum(1 for r in res.members if r.n_inputs >= 2),
            "tickers": tickers,
            "run_tickers": res.tickers,
            "carried": carried,
            "carry_excluded": merged.excluded,
            "merged_from": payload.merged_from,
            "added": [t for t in tickers if t not in prev],
            "removed": [t for t in (previous or []) if t not in set(tickers)],
            "ranked": len(res.ranked),
            "pool": len(res.pool),
            "screen_fail": sum(1 for r in res.pool if r.screen_passed is False),
            "excluded": len(res.excluded),
            "leveraged": [r.ticker for r in res.leveraged],
            "inputs": {i.name: i.status for i in res.inputs},
            "input_errors": res.failed_inputs,
            "journaled": journaled,
            "active": len(active.members),
            "active_trending": kept,
        },
    )


def youtube_url(channel: str) -> str:
    """Accept a full URL or a bare ``UC...`` channel id."""
    if channel.startswith(("http://", "https://")):
        return channel
    return f"https://www.youtube.com/channel/{channel}/videos"


def youtube_source(ctx: JobContext) -> JobResult:
    """One YouTube channel per job (``channel:`` option), else the configured list.

    The summary carries the run's caption outcome (ok / rate_limited / empty /
    error / skipped by breaker or cooldown), audio fallbacks with wall time, and
    the current ``youtube:captions_backoff`` cooldown, so every scheduled run
    shows how the E4.1c backoff behaved.
    """
    from arc.config import DEFAULT_YOUTUBE_CHANNELS
    from arc.ingest.youtube import YoutubeRunStats, fetch_youtube

    channel = ctx.options.get("channel")
    channels = [youtube_url(channel)] if channel else list(DEFAULT_YOUTUBE_CHANNELS)
    stats = YoutubeRunStats()
    result = _source_result(
        ctx, fetch_youtube(ctx.conn, ctx.settings, channels=channels, stats=stats)
    )
    result.summary = f"{result.summary} · {stats.summary()}"
    result.metrics.update(
        {
            "captions_ok": stats.captions.get("ok", 0),
            "captions_rate_limited": stats.captions.get("rate_limited", 0),
            "captions_skipped": stats.captions_skipped,
            "audio_fallbacks": stats.audio,
            "audio_wall_s": round(stats.audio_wall_s, 1),
            "captions_cooldown_active": stats.cooldown_until is not None,
        }
    )
    return result


_UNSET: Any = object()


def _market_price_lookup() -> Callable[[str], float | None] | None:
    """Reference underlying price for level sanity checks (market data, never the broker)."""
    try:
        from arc.data.alpaca import AlpacaMarketData
        from arc.data.base import reference_price
        from arc.utils.calendar import now_et

        md = AlpacaMarketData()
    except Exception as exc:  # noqa: BLE001 - no keys / no network -> unverified levels
        log.warning("brief.price_lookup_unavailable", error=str(exc))
        return None

    def lookup(symbol: str) -> float | None:
        return reference_price(md, symbol, today=now_et().date())

    return lookup


def youtube_briefs(
    ctx: JobContext,
    llm: PersonaLLM | None = None,
    *,
    session: Any = None,
    list_videos: Callable[[str, int], list[dict[str, Any]]] | None = None,
    fetch_info: Callable[[str], Mapping[str, Any]] | None = None,
    price_lookup: Any = _UNSET,
) -> JobResult:
    """E4.6 (D45): the daily 02:00 ET YouTube brief run, all channels in one job.

    Per channel: newest qualifying video in ``lookback`` -> transcript -> brief ->
    ``channel_brief`` context entry (subject ``youtube.<slug>``, supersede latest)
    plus a ``raw_doc_ref``. D60: the entry's ``valid_from`` is the video's publish
    time, so the job's ``context`` TTL and the category ``max_age`` both run from
    publish: a 47h-old video's brief is read and a 49h-old one's is not. The keyword
    arguments replace the network pieces in tests.
    """
    from pathlib import Path

    from arc.context.kinds import ChannelBriefPayload, RawDocRefPayload
    from arc.ingest.channels import CHANNELS_DIR, ChannelRegistry, default_registry
    from arc.ingest.channels.daily import DailyBriefConfig, run_daily_briefs
    from arc.ingest.llm import HermesScalpLLM
    from arc.ingest.youtube import TranscriptSession, _get_video_info, list_channel_videos
    from arc.universe.ingest import IngestUniverse

    settings = ctx.settings
    cfg = DailyBriefConfig.from_options(ctx.options)
    policy = ctx.routines.context_policy("channel_brief", ctx.job)
    ttl = policy.ttl.duration if policy.ttl is not None and policy.ttl.duration else None
    if ttl is None:
        msg = f"{ctx.job}: context.ttl must be a duration (e.g. 24h)"
        raise ValueError(msg)
    now = ctx.now.astimezone(ET)
    session = session or TranscriptSession.start(ctx.conn, settings, now=now)

    def write_brief(cr: Any) -> None:
        ctx.write(
            "channel_brief",
            cr.channel.source_key,
            ChannelBriefPayload.model_validate(cr.brief.model_dump()),
            valid_from=min(cr.brief.published_at, now),  # D60: ages run from publish
        )

    run = run_daily_briefs(
        ctx.conn,
        settings,
        cfg,
        llm=llm or HermesScalpLLM.from_settings(settings),
        session=session,
        now=now,
        ttl=ttl,
        universe=IngestUniverse.from_settings(settings, now=now, conn=ctx.conn),
        registry=(
            ChannelRegistry.load(CHANNELS_DIR, Path(str(ctx.options["profiles_dir"])))
            if ctx.options.get("profiles_dir")
            else default_registry()
        ),
        list_videos=list_videos or (lambda url, n: list_channel_videos(url, max_videos=n)),
        fetch_info=fetch_info or _get_video_info,
        write_brief=write_brief,
        price_lookup=_market_price_lookup() if price_lookup is _UNSET else price_lookup,
    )
    for cr in run.channels:  # raw_doc_ref for every transcript stored this run
        if cr.raw_doc_id and cr.pick.published_at is not None:
            ctx.write(
                "raw_doc_ref",
                cr.raw_doc_id,
                RawDocRefPayload(
                    doc_id=cr.raw_doc_id,
                    source="youtube",
                    url=f"https://www.youtube.com/watch?v={cr.pick.video_id}",
                    published_at=cr.pick.published_at.isoformat(),
                ),
            )
    stats = session.finish()
    ctx.record_input(
        "youtube_videos",
        "youtube",
        {c.channel.slug: c.pick.video_id for c in run.channels},
        as_of=now,
        count=sum(c.pick.scanned for c in run.channels),
    )
    summary = f"{run.summary()} · {stats.summary()}"
    errors = run.errors
    notice = ""
    if errors:
        notice = "YouTube briefs: " + "; ".join(
            f"{c.channel.display} failed ({c.error})" for c in errors
        )
    tokens_in = sum(c.input_tokens or 0 for c in run.channels)
    tokens_out = sum(c.output_tokens or 0 for c in run.channels)
    return JobResult(
        summary=summary,
        notice=notice,
        metrics={
            "briefs": run.present,
            "channels_total": len(run.channels),
            "channels_failed": len(errors),
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "captions_ok": stats.captions.get("ok", 0),
            "captions_rate_limited": stats.captions.get("rate_limited", 0),
            "captions_skipped": stats.captions_skipped,
            "audio_fallbacks": stats.audio,
            "audio_wall_s": round(stats.audio_wall_s, 1),
            "captions_cooldown_active": stats.cooldown_until is not None,
            "channels": {c.channel.slug: c.manifest() for c in run.channels},
        },
    )


_MENTIONS_LINE_CHARS = 300


def scalp_mentions_line(result: ScalpRunResult) -> str:
    """D56: ``Outside the universe: X (bullish, earnings), Y (bearish)`` (<= 300 chars)."""
    if not result.mentions:
        return ""
    parts = [
        f"{m.ticker} ({m.stance.value}"
        + (f", {m.catalyst_type.value})" if m.catalyst_type else ")")
        for m in result.mentions
    ]
    line = "Outside the universe: " + ", ".join(parts)
    while len(line) > _MENTIONS_LINE_CHARS and len(parts) > 1:
        parts.pop()  # drop whole items, never cut one in half
        line = "Outside the universe: " + ", ".join(parts) + ", …"
    return line[:_MENTIONS_LINE_CHARS]


def scalp_tape_line(result: ScalpRunResult) -> str:
    """E13.10: one line on the options tape this run read ("" with the flag off)."""
    tape = result.tape
    if tape is None:
        return ""
    if not tape.present:
        return tape.text  # "Options tape: no fresh info (age …)"
    vix = f"VIX {tape.vix:.1f}" if tape.vix is not None else ""  # E2.5c: no source any more
    ratio = f" · 9D/30D {tape.vix9d / tape.vix:.2f}" if tape.vix9d is not None and tape.vix else ""
    n = len(tape.tickers)
    head = f"{vix}{ratio} · " if vix else ""
    line = f"Options tape: {head}{n} ticker{'s' if n != 1 else ''}"
    if result.tape_corroborated:
        line += f" · corroborated {', '.join(sorted(result.tape_corroborated))}"
    return line


def _scalp_note(ctx: JobContext, result: ScalpRunResult, about: list[str]) -> None:
    """One ``observation`` note per scalp run from the batches' ``scan_summary`` (D27).

    E13.10: plus one options-tape line (flag on) and the D56 out-of-tier mentions line;
    ``facts["mentions"]`` carries the mention count.
    """
    from pydantic import ValidationError

    from arc.context.kinds import Evidence, NotePayload, NoteTopic

    if not result.summaries:
        return
    from arc.context.kinds import NOTE_SECTION_MAX, NoteSection

    urls = list(dict.fromkeys(result.summary_sources))[:20]
    # E13.13 (note v5): bold sections instead of one free-text body.
    pairs = [
        ("Summary", "\n\n".join(result.summaries)),
        ("Options sentiment", scalp_tape_line(result)),
        ("Themes", scalp_mentions_line(result)),
    ]
    sections = [
        NoteSection(label=label, text=text.strip()[:NOTE_SECTION_MAX])  # type: ignore[arg-type]
        for label, text in pairs
        if text and text.strip()
    ]
    facts: dict[str, str | float | int | bool] = {"docs": result.docs_scalped}
    if result.mentions:
        facts["mentions"] = len(result.mentions)
    if result.tape is not None:
        facts["tape_tickers"] = result.tape_tickers
        facts["tape_corroborated"] = len(result.tape_corroborated)
    try:
        payload = NotePayload(
            persona="scalp",
            topic=NoteTopic.OBSERVATION,
            title=f"Scan summary ({result.docs_scalped} docs)",
            sections=sections,
            about=about,
            evidence=[Evidence(ref=u) for u in urls],
            facts=facts,
        )
    except ValidationError as exc:
        log.warning("pipeline.note_invalid", persona="scalp", error=str(exc))
        return
    ctx.write("note", "market", payload)


def _journal_universe_rejects(ctx: JobContext, result: ScalpRunResult) -> int:
    """E7.4: one ``candidate``-stage decision per universe reject (D28). Returns the count."""
    from arc.journal.reasons import Choice, JournalPersona, ReasonCode, Stage
    from arc.journal.store import JournalStore

    codes = {
        "not_in_universe": ReasonCode.UNIVERSE_NOT_IN_UNIVERSE,
        "unknown_symbol": ReasonCode.UNIVERSE_UNKNOWN_SYMBOL,
        "illiquid": ReasonCode.UNIVERSE_ILLIQUID,
        "not_in_tier": ReasonCode.UNIVERSE_NOT_IN_TIER,  # D56: a mention, never a candidate
    }
    store = JournalStore(ctx.conn)
    n = 0
    for key, code in codes.items():
        for ticker in dict.fromkeys(result.rejected_items.get(key, [])):
            store.record(
                persona=JournalPersona.SCALP,
                stage=Stage.CANDIDATE,
                subject=ticker,
                choice=Choice.REJECTED,
                reason_code=code,
                reason_text=result.reject_details.get(ticker, ""),
                at=ctx.now,
                chain_run_id=ctx.chain_run_id,
                run_id=ctx.run_id,
            )
            n += 1
    return n


def _journal_tape_corroborations(ctx: JobContext, result: ScalpRunResult) -> int:
    """E13.10: one ``tape_corroborated`` decision per candidate the options tape
    corroborated, once per ticker per ET day. Returns the count."""
    if not result.tape_corroborated:
        return 0
    import datetime as dt

    from arc.context.ttl import to_db
    from arc.journal.reasons import Choice, JournalPersona, ReasonCode, Stage
    from arc.journal.store import JournalStore

    day = ctx.now.astimezone(ET).date()
    start = dt.datetime(day.year, day.month, day.day, tzinfo=ET)
    done = {
        r[0]
        for r in ctx.conn.execute(
            "SELECT subject FROM decisions WHERE reason_code = ? AND at >= ? AND at < ?",
            (
                ReasonCode.TAPE_CORROBORATED.value,
                to_db(start),
                to_db(start + dt.timedelta(days=1)),
            ),
        ).fetchall()
    }
    store = JournalStore(ctx.conn)
    tape = result.tape
    n = 0
    for ticker, pc in sorted(result.tape_corroborated.items()):
        if ticker in done or tape is None:
            continue
        t = tape.tickers[ticker]
        store.record(
            persona=JournalPersona.SCALP,
            stage=Stage.CANDIDATE,
            subject=ticker,
            choice=Choice.SELECTED,
            reason_code=ReasonCode.TAPE_CORROBORATED,
            reason_text=f"session P/C {pc:.2f} reads {t.direction}" if pc is not None else "",
            at=ctx.now,
            chain_run_id=ctx.chain_run_id,
            run_id=ctx.run_id,
            payload={
                "direction": t.direction,
                "pc_volume": pc,
                "atm_spread_pct": t.atm_spread_pct,
                "atm_oi": t.atm_oi,
                "tape_as_of": tape.as_of,
            },
        )
        n += 1
    return n


def _journal_floor_rejects(ctx: JobContext, result: ScalpRunResult) -> int:
    """D56 (E13.4): one rejected ``universe:below_tier_floor`` decision per idea below
    its tier's confidence floor (payload ``confidence_floor_skipped: tier=<t> floor=<f>``).

    Never written as a candidate. Once per ticker per ET day. Returns the count.
    """
    if not result.floor_rejected:
        return 0
    import datetime as dt

    from arc.context.ttl import to_db
    from arc.journal.reasons import Choice, JournalPersona, ReasonCode, Stage
    from arc.journal.store import JournalStore

    day = ctx.now.astimezone(ET).date()
    start = dt.datetime(day.year, day.month, day.day, tzinfo=ET)
    done = {
        r[0]
        for r in ctx.conn.execute(
            "SELECT subject FROM decisions WHERE reason_code = ? AND at >= ? AND at < ?",
            (
                ReasonCode.UNIVERSE_BELOW_TIER_FLOOR.value,
                to_db(start),
                to_db(start + dt.timedelta(days=1)),
            ),
        ).fetchall()
    }
    store = JournalStore(ctx.conn)
    n = 0
    for ticker, (tier, conf, floor) in sorted(result.floor_rejected.items()):
        if ticker in done:
            continue
        store.record(
            persona=JournalPersona.SCALP,
            stage=Stage.CANDIDATE,
            subject=ticker,
            choice=Choice.REJECTED,
            reason_code=ReasonCode.UNIVERSE_BELOW_TIER_FLOOR,
            reason_text=f"{tier} name below its tier floor ({conf:.2f} < {floor:.2f})",
            confidence=conf,
            at=ctx.now,
            chain_run_id=ctx.chain_run_id,
            run_id=ctx.run_id,
            payload={
                "confidence_floor_skipped": f"tier={tier} floor={floor:g}",
                "tier": tier,
                "confidence": conf,
                "floor": floor,
            },
        )
        n += 1
    return n


def scalp_persona(
    ctx: JobContext, llm: PersonaLLM | None = None, guard: UniverseGuard | None = None
) -> JobResult:
    """Scalp (E4.2): summarise unscalped docs; write each merged Candidate to context.

    *llm* overrides the Hermes backend and *guard* the D28 universe policy
    (``arc propose --fixtures``, tests).
    """
    from arc.context.kinds import CandidatePayload
    from arc.ingest.scalp import run_scalp

    kwargs: dict[str, Any] = {"now": ctx.now, "run_id": ctx.run_id, "routines": ctx.routines}
    if llm is not None:
        kwargs["llm"] = llm
    if guard is not None:
        kwargs["guard"] = guard
    write_stories = "story" in (ctx.spec.writes or [])  # D30 stage-1 digests
    if "active_universe" in (ctx.spec.writes or []):
        resolve_universe(ctx)  # D51: cheap, no network; the guard + prompt read it
    result = run_scalp(ctx.conn, ctx.settings, **kwargs)
    if write_stories:  # D47: each story expires at min(policy, freshest source max_age + 2h)
        for p in result.stories:
            ctx.write("story", p.story_id, p, ttl=result.story_ttls.get(p.story_id))
    _journal_universe_rejects(ctx, result)
    _journal_floor_rejects(ctx, result)
    _journal_tape_corroborations(ctx, result)
    if result.tape is not None:  # E13.10: the tape this run read (text + numbers)
        ctx.record_input(
            "options_tape",
            "options_fast",
            result.tape.model_dump(),
            as_of=ctx.now,
            count=result.tape_tickers,
        )
    if result.movers_blocks:  # E14.3: the Tape movers lines this run showed (flag on)
        ctx.record_input(
            "tape_movers",
            "market_movers",
            result.movers_blocks,
            as_of=ctx.now,
            count=len(result.movers_blocks),
        )
    written = [
        ctx.write(
            "candidate",
            cand.ticker,
            CandidatePayload.model_validate(cand.model_dump()),
            ttl=result.candidate_ttls.get(cand.ticker),
        ).id
        for cand in result.candidates
    ]
    _scalp_note(ctx, result, written)
    from arc.slack.digests import scalp_card

    return JobResult(
        summary=(
            f"{result.docs_scalped} docs ({len(result.stories)} stories) → "
            f"{result.accepted} accepted, {len(result.candidates)} candidates today"
            + (f", {result.over_budget} over budget" if result.over_budget else "")
            + (f", {result.filtered} filtered" if result.filtered else "")
            + (f", {result.failed_batches} failed batches" if result.failed_batches else "")
        ),
        metrics={
            "new_candidates": result.accepted,
            "candidates": len(result.candidates),
            "docs_scalped": result.docs_scalped,
            "stories": len(result.stories),
            "over_budget": result.over_budget,
            "skipped_budget": result.skipped_budget,
            "skipped_stale": result.skipped_stale,
            "slow_feed": result.slow_feed,
            "filtered": result.filtered,
            "digest_batches": result.digest_batches,
            "failed_digest_batches": result.failed_digest_batches,
            "failed_batches": result.failed_batches,
            "mentions": len(result.mentions),
            **(
                {
                    "tape_present": result.tape_present,
                    "tape_tickers": result.tape_tickers,
                    "tape_corroborated": len(result.tape_corroborated),
                }
                if result.tape is not None
                else {}
            ),
            **{f"source_{label}": read for label, read, _ in result.source_mix},
        },
        card=scalp_card(
            docs=result.docs_scalped,
            accepted=result.accepted,
            candidates=result.candidates,
            rejected=result.rejected,
            rejected_items=result.rejected_items,
            rationales=result.rationales,
            failed_batches=result.failed_batches,
            run_id=ctx.run_id,
            chain_run_id=ctx.chain_run_id,
            reject_details=result.reject_details,
            source_mix=result.source_mix,
            stories=len(result.stories),
            category_mix=result.category_mix,
            filtered={
                registry_label(ctx, k): n for k, n in sorted(result.filtered_by_source.items())
            },
            mentions=result.mentions,
            tape_line=scalp_tape_line(result),
        ),
    )


# ---------------------------------------------------------------------------
# E13.7 (D56): the daily Scout persona
# ---------------------------------------------------------------------------

SCOUT_JOB = "scout"


def scout_persona(
    ctx: JobContext, llm: PersonaLLM | None = None, guard: UniverseGuard | None = None
) -> JobResult:
    """Scout (E13.7, D56): snapshot → prompt → one cheap LLM call → code rules → writes.

    Writes the ``scout_read`` (subject ``session``), the ``discovery`` tier (only from the
    YouTube calls, ``loose`` screen, ≤ ``funnel.scout.max_discovery``), re-resolves the
    active list, then writes a ``candidate`` (``feed=scout``) per call at or above its
    tier's floor. *llm* / *guard* override the Hermes backend and the universe guard
    (tests). The persona call is recorded in ``persona_calls`` either way.
    """
    import time
    from collections import Counter

    from pydantic import ValidationError

    from arc.context.kinds import (
        CandidatePayload,
        ScoutCategoryPresence,
        ScoutInputsPresence,
        ScoutReadPayload,
    )
    from arc.ingest.channels.daily import JOB as BRIEFS_JOB
    from arc.ingest.channels.daily import configured_channels
    from arc.ingest.llm import HermesScalpLLM, ScalpLLMError
    from arc.ingest.scalp import extract_json_object, parse_catalyst_date, store_candidate
    from arc.journal.models import PersonaCallMeta
    from arc.models import Candidate
    from arc.personas.schemas import ScoutOutput
    from arc.personas.scout import (
        build_scout_prompt,
        category_max_ages,
        discovery_members,
        scout_input_from_context,
        scout_rules,
        validate_calls,
    )
    from arc.pipeline.market import ETF_UNDERLYINGS
    from arc.pipeline.steps import _with_constraints
    from arc.pipeline.store import PersonaCallRepo, sha256
    from arc.slack.digests import TrendingFact, scout_card
    from arc.store.repos import CandidateRepo
    from arc.universe.config import universe_config
    from arc.universe.guard import UniverseGuard
    from arc.universe.tiers import (
        Tier,
        TierMember,
        load_tier_inputs,
        market_reference,
        tier_floor,
        tier_membership,
    )

    funnel = ctx.routines.funnel.scout
    settings = ctx.settings
    found = ctx.routines.job(BRIEFS_JOB)
    channels = configured_channels(found[1].options if found else None)
    membership = tier_membership(ctx.conn, settings, ctx.now)
    higher = {t: tier.value for t, tier in membership.items() if tier in (Tier.CORE, Tier.MOMENTUM)}
    ucfg = universe_config(settings)  # E20.4 (D85): floors, sizes, carryover, trending
    floor = ucfg.floors.discovery
    # E13.20 (D58): today's trending tier (code-ranked, E13.19), read as context only
    trending = load_tier_inputs(ctx.conn, settings, ctx.now).trending
    trending_names = [m.ticker for m in sorted(trending, key=lambda m: m.rank)][
        : ucfg.sizes.trending
    ]
    buzz_velocity = None
    if ctx.routines.scout_buzz_velocity.enabled:  # E14.5 (D60), strategy lane, default off
        from arc.personas.scout import BuzzVelocity

        buzz_velocity = BuzzVelocity(
            options=ucfg.trending.velocity,
            stop_words=tuple(ucfg.extraction.stop_words),
        )
    inp = scout_input_from_context(
        ctx.snapshot,
        channels=channels,
        budget_chars=settings.scout_video_chars,
        max_age=category_max_ages(ctx.routines),
        max_discovery=funnel.max_discovery,
        discovery_floor=floor,
        higher_tier=sorted(higher),
        trending=trending_names,
        now=ctx.now,
        buzz_velocity=buzz_velocity,
        # E14.6 (D60): Stocktwits sentiment block, strategy lane, default off
        sentiment_top=(
            ctx.routines.retail_sentiment_context.scout_top
            if ctx.routines.retail_sentiment_context.enabled
            else None
        ),
    )
    rules = scout_rules(inp)
    prompt = _with_constraints(build_scout_prompt(inp), rules, ScoutOutput)
    inputs = {"scout_input": inp.model_dump(mode="json"), "rules": rules}
    ctx.record_input("scout_prompt", "context", prompt, as_of=ctx.now, count=len(inp.briefs))
    backend: PersonaLLM = llm or HermesScalpLLM.from_settings(
        settings, "scout", timeout_seconds=settings.scout_timeout_seconds
    )
    repo = PersonaCallRepo(ctx.conn)
    started = time.monotonic()
    model = str(getattr(backend, "model", "unknown"))
    try:
        reply = backend.complete(prompt)
    except ScalpLLMError as exc:
        repo.insert(
            run_id=ctx.run_id,
            persona="scout",
            model=model,
            snapshot_id=ctx.snapshot.id,
            prompt=prompt,
            raw_response=None,
            status="llm_error",
            error=str(exc),
            at=ctx.now,
            meta=PersonaCallMeta(
                prompt_text=prompt,
                prompt_inputs=inputs,
                latency_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        msg = f"scout LLM call failed: {exc}"
        raise RuntimeError(msg) from exc
    meta = PersonaCallMeta(
        prompt_text=prompt,
        prompt_inputs=inputs,
        input_tokens=reply.input_tokens,
        output_tokens=reply.output_tokens,
        latency_ms=int((time.monotonic() - started) * 1000),
        cost_usd=reply.cost_usd,
    )
    try:
        out = ScoutOutput.model_validate(extract_json_object(reply.text))
    except (ValueError, ValidationError) as exc:
        repo.insert(
            run_id=ctx.run_id,
            persona="scout",
            model=reply.model,
            snapshot_id=ctx.snapshot.id,
            prompt=prompt,
            raw_response=reply.text,
            status="parse_error",
            error=str(exc)[:2000],
            at=ctx.now,
            meta=meta,
        )
        msg = f"scout reply does not match ScoutOutput: {str(exc)[:300]}"
        raise RuntimeError(msg) from exc

    # -- code rules ---------------------------------------------------------
    calls, dropped_calls = validate_calls(out, inp.origins, max_calls=settings.scout_max_calls)
    if guard is None:
        guard = UniverseGuard.from_settings(settings, now=ctx.now, conn=ctx.conn)
    excluded = frozenset(ETF_UNDERLYINGS | set(market_reference(settings)))
    disc = discovery_members(
        out,
        calls,
        higher_tier=higher,
        excluded=excluded,
        floor=floor,
        max_discovery=funnel.max_discovery,
        screen=lambda sym: guard.screen(sym, "loose"),
    )
    guard.record_oi_health(ctx.conn, ctx.now)
    dropped: Counter[str] = Counter(r.split(":", 1)[0] for r in dropped_calls.values())
    dropped.update(r.split(":", 1)[0] for r in disc.screened_out.values())
    PersonaCallRepo(ctx.conn).insert(
        run_id=ctx.run_id,
        persona="scout",
        model=reply.model,
        snapshot_id=ctx.snapshot.id,
        prompt=prompt,
        raw_response=reply.text,
        status="ok",
        dropped=dict(dropped),
        at=ctx.now,
        meta=meta,
        commit=False,
    )

    def presence(cat: str) -> ScoutCategoryPresence:
        return ScoutCategoryPresence(
            present=len(inp.present.get(cat, [])),
            configured=inp.configured.get(cat, 0),
            missing=inp.missing.get(cat, []),
        )

    read = ScoutReadPayload(
        as_of=ctx.now.astimezone(ET).isoformat(),
        session=inp.session,
        regime=out.regime,
        options_sentiment=out.options_sentiment,
        themes=out.themes,
        risks=out.risks,
        ticker_calls=calls,
        inputs=ScoutInputsPresence(
            youtube_macro=presence("youtube_macro"),
            youtube_micro=presence("youtube_micro"),
            options_daily=inp.options_as_of.get("options_daily"),
            vx_curve=inp.options_as_of.get("vx_curve"),
            vol_term=inp.options_as_of.get("vol_term"),
            retail_buzz=inp.retail_buzz.as_of if inp.retail_buzz is not None else None,
        ),
        discovery=disc.tickers,
        discovery_fill=len(disc.tickers),
        screened_out=disc.screened_out,
        prompt_sha=sha256(prompt),
        model=reply.model,
    )
    read_entry = ctx.write("scout_read", "session", read)

    # -- discovery tier + active list --------------------------------------
    today = ctx.now.astimezone(ET).date()
    members = [
        TierMember(
            ticker=c.ticker,
            tier=Tier.DISCOVERY,
            rank=i,
            source="scout",
            reason=f"{c.stance.value} · {', '.join(c.origins)} · score {c.confidence:.2f}",
            as_of=today,
            score=round(c.confidence, 4),
            score_today=round(c.confidence, 4),
            runs=[today],
            stance=c.stance.value,
            origins=list(c.origins),
        )
        for i, c in enumerate(disc.members, 1)
    ]
    active = _write_discovery_tier(ctx, members, excluded=excluded)

    # -- candidates (feed=scout) -------------------------------------------
    membership = tier_membership(ctx.conn, settings, ctx.now)  # discovery now written
    cand_repo = CandidateRepo(ctx.conn)
    written: list[str] = []
    written_tickers: list[str] = []
    below: dict[str, tuple[str, float, float]] = {}
    for c in calls:
        tier = membership.get(c.ticker)
        if tier is None:
            continue  # in no tier: the Scout's call is a mention only (D56)
        tfloor = tier_floor(settings, tier) or floor
        if c.confidence < tfloor:
            below[c.ticker] = (tier.value, c.confidence, tfloor)
            continue
        cand = Candidate(
            ticker=c.ticker,
            stance=c.stance,
            catalyst_type=c.catalyst_type,
            catalyst_date=parse_catalyst_date(c.catalyst_date),
            confidence=c.confidence,
            sources=list(c.origins),
            created_at=ctx.now,
        )
        stored = store_candidate(
            cand_repo, cand, day=today.isoformat(), run_id=ctx.run_id, source_key_of=str
        )
        payload = CandidatePayload.model_validate(
            {**stored.model_dump(), "feed": "scout", "origins": list(c.origins)}
        )
        written.append(ctx.write("candidate", c.ticker, payload).id)
        written_tickers.append(c.ticker)
    _scout_journal(ctx, read_entry.id, disc, calls, below, written_tickers=written_tickers)
    _scout_note(ctx, read, inp.session, [read_entry.id, *written])
    under = read.discovery_fill < funnel.min_discovery_alert
    return JobResult(
        summary=(
            f"briefs macro {read.inputs.youtube_macro.present}/"
            f"{read.inputs.youtube_macro.configured} · micro "
            f"{read.inputs.youtube_micro.present}/{read.inputs.youtube_micro.configured} → "
            f"{len(calls)} calls, discovery {read.discovery_fill}/{funnel.max_discovery}, "
            f"{len(written)} candidates · active {len(active.members)}"
            + (f" · under-filled (< {funnel.min_discovery_alert})" if under else "")
        ),
        metrics={
            "ticker_calls": len(calls),
            "dropped_calls": len(dropped_calls),
            "discovery_fill": read.discovery_fill,
            "max_discovery": funnel.max_discovery,
            "min_discovery_alert": funnel.min_discovery_alert,
            "under_filled": under,
            "candidates": len(written),
            "below_floor": len(below),
            "briefs": len(inp.briefs),
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "cost_usd": reply.cost_usd,
            "active": len(active.members),
            "retail_buzz": inp.retail_buzz is not None,
            "trending": len(trending_names),
        },
        card=scout_card(
            read=read,
            max_discovery=funnel.max_discovery,
            min_discovery_alert=funnel.min_discovery_alert,
            candidates=len(written),
            dropped_calls=dropped_calls,
            run_id=ctx.run_id,
            chain_run_id=ctx.chain_run_id,
            trending=TrendingFact(
                names=len(trending_names),
                size=ucfg.sizes.trending,
                both=sum(
                    1 for m in trending if m.ticker in set(trending_names) and (m.inputs or 0) >= 2
                ),
                active=sum(1 for m in active.members if m.tier is Tier.TRENDING),
            ),
        ),
    )


def _scout_journal(
    ctx: JobContext,
    read_id: str,
    disc: Any,
    calls: list[Any],
    below: Mapping[str, tuple[str, float, float]],
    *,
    written_tickers: list[str],
) -> int:
    """E13.7: decisions for the Scout's discovery picks, screen drops, below-floor calls
    and candidates (``stage=candidate``, ``persona=scout``). Never commits."""
    from arc.journal.reasons import Choice, JournalPersona, ReasonCode, Stage
    from arc.journal.store import Recorder

    rec = Recorder(
        ctx.conn,
        at=ctx.now,
        chain_run_id=ctx.chain_run_id,
        run_id=ctx.run_id,
        inputs_snapshot_id=ctx.snapshot.id,
    )
    by = {c.ticker: c for c in calls}
    for rank, sym in enumerate(disc.tickers, 1):
        rec.add(
            JournalPersona.SCOUT,
            Stage.CANDIDATE,
            sym,
            Choice.SELECTED,
            ReasonCode.SCOUT_DISCOVERY,
            reason_text=f"discovery #{rank} · {', '.join(by[sym].origins)}",
            confidence=by[sym].confidence,
            payload={"rank": rank, "origins": list(by[sym].origins), "scout_read": read_id},
        )
    for sym, code, detail in disc.journal:
        rec.add(
            JournalPersona.SCOUT,
            Stage.CANDIDATE,
            sym,
            Choice.REJECTED,
            ReasonCode.SCOUT_DISCOVERY_SCREENED_OUT,
            reason_text=f"{code}: {detail}",
            payload={code: detail, "scout_read": read_id},
        )
    for sym, (tier, conf, tfloor) in sorted(below.items()):
        rec.add(
            JournalPersona.SCOUT,
            Stage.CANDIDATE,
            sym,
            Choice.REJECTED,
            ReasonCode.UNIVERSE_BELOW_TIER_FLOOR,
            reason_text=f"{tier} floor {tfloor:.2f}: confidence {conf:.2f}",
            confidence=conf,
            payload={"confidence_floor_skipped": f"tier={tier} floor={tfloor}", "feed": "scout"},
        )
    for sym in written_tickers:
        c = by[sym]
        rec.add(
            JournalPersona.SCOUT,
            Stage.CANDIDATE,
            sym,
            Choice.SELECTED,
            ReasonCode.SCOUT_CANDIDATE,
            reason_text=c.thesis,
            confidence=c.confidence,
            payload={"feed": "scout", "origins": list(c.origins), "horizon": c.horizon},
        )
    return len(rec.records)


def _scout_note(ctx: JobContext, out: ScoutReadPayload, session: str, about: list[str]) -> None:
    """One ``regime_view`` note with the Scout's read (D27), for Research to read back.

    E13.13 (note v5): the read's sections verbatim (Regime · Options sentiment · Themes
    · Risks) plus a ``discovery`` fact; no body.
    """
    from pydantic import ValidationError

    from arc.context.kinds import NOTE_SECTION_MAX, NotePayload, NoteSection, NoteTopic

    pairs = [
        ("Regime", out.regime),
        ("Options sentiment", out.options_sentiment),
        ("Themes", "\n".join(f"- {t}" for t in out.themes)),
        ("Risks", "\n".join(f"- {r}" for r in out.risks)),
    ]
    sections = [
        NoteSection(label=label, text=text.strip()[:NOTE_SECTION_MAX])  # type: ignore[arg-type]
        for label, text in pairs
        if text and text.strip()
    ]
    facts: dict[str, str | float | int | bool] = {"discovery": int(out.discovery_fill)}
    try:
        payload = NotePayload(
            persona="scout",
            topic=NoteTopic.REGIME_VIEW,
            title=f"Scout daily read {session}",
            sections=sections,
            facts=facts,
            about=about,
        )
    except ValidationError as exc:
        log.warning("pipeline.note_invalid", persona="scout", error=str(exc))
        return
    ctx.write("note", "market", payload)


def _write_discovery_tier(
    ctx: JobContext,
    members: list[Any],
    *,
    excluded: frozenset[str],
    ttl: Ttl | None = None,
) -> ActiveUniverse:
    """The one discovery-tier writer: the Scout (06:00) and ``scout.rescreen`` (D138).

    *members* are this run's own names (``score_today`` set, ranked). D64 (E14.7): the
    previous run's discovery entry (earlier ET day, inside the carry-over window) is
    merged in; carried names are re-checked against today's exclusions only (never
    re-screened) and get no candidate row (they are in the active list). Writes the
    ``universe_tier discovery`` entry (*ttl* can only shorten the job's policy, see
    :meth:`JobContext.write`) and re-resolves the active list.
    """
    from arc.pipeline.store import sha256
    from arc.universe.carryover import apply_carryover, journal_carried
    from arc.universe.config import universe_config
    from arc.universe.tiers import Tier, UniverseTierPayload

    ucfg = universe_config(ctx.settings)
    tier_payload, merged = apply_carryover(
        ctx.conn,
        UniverseTierPayload(
            tier=Tier.DISCOVERY,
            members=members,
            fetched_at=ctx.now,
            source="scout",
            digest=sha256(",".join(m.ticker for m in members)),
        ),
        now=ctx.now,
        cfg=ucfg.carryover,
        size=ucfg.sizes.discovery,
        excluded=lambda sym: "excluded" if sym in excluded else None,
    )
    journal_carried(
        ctx.conn,
        merged,
        tier=Tier.DISCOVERY,
        at=ctx.now,
        run_id=ctx.run_id,
        chain_run_id=ctx.chain_run_id,
    )
    ctx.write("universe_tier", Tier.DISCOVERY.value, tier_payload, ttl=ttl)
    return resolve_universe(ctx)


# ---------------------------------------------------------------------------
# E13.7c (D138): RTH re-screen of the Scout's 06:00 liquidity-screen drops
# ---------------------------------------------------------------------------

SCOUT_RESCREEN_JOB = "scout.rescreen"
#: ``reason_text`` prefix of a re-screen's ``scout_discovery_screened_out`` rows.
RESCREEN_PREFIX = "rescreen:"
#: Jobs whose same-day ``universe_tier discovery`` entry is today's Scout tier.
DISCOVERY_WRITERS: frozenset[str] = frozenset({SCOUT_JOB, SCOUT_RESCREEN_JOB})


def scout_rescreen(ctx: JobContext, guard: UniverseGuard | None = None) -> JobResult:
    """``scout.rescreen`` (E13.7c, D138): re-screen, in RTH, today's Scout discovery
    nominations the 06:00 run dropped **only** on the liquidity screen. No LLM.

    The candidate set is today's ``scout_read.screened_out`` names whose reason starts
    with ``screened_out:`` (nomination order) and that are not in today's discovery
    tier yet; nothing else is ever revived. Each goes through the Scout's own rules
    (:func:`arc.personas.scout.discovery_rules`: higher tier, exclusions, floor, the
    discovery cap counting today's own members) and the ``loose`` screen. Passed names
    are appended to today's own discovery members (score = the call's confidence) and
    written through :func:`_write_discovery_tier` (D64 carry-over, active list
    re-resolved) with the 06:00 entry's expiry. A screen that hits a data error (401
    etc.) admits nothing for that name and the summary says ``data error``. Journal
    rows are idempotent per ET day; ``scout_read`` is never changed. *guard* overrides
    the universe guard (tests).
    """
    import datetime as dt

    from arc.context.kinds import ScoutReadPayload
    from arc.context.ttl import Ttl as _Ttl
    from arc.personas.scout import DROP_SCREENED, discovery_rules
    from arc.pipeline.market import ETF_UNDERLYINGS
    from arc.universe.config import universe_config
    from arc.universe.guard import UniverseGuard
    from arc.universe.tiers import Tier, TierMember, market_reference, tier_membership

    today = ctx.now.astimezone(ET).date()
    read_entry = ctx.snapshot.latest("scout_read", "session")
    read = ScoutReadPayload.model_validate(read_entry.payload) if read_entry else None
    if read_entry is None or read is None or read.session != today.isoformat():
        raise JobSkippedError("no scout_read today")

    funnel = ctx.routines.funnel.scout
    # nomination order: the stored screened_out map is key-sorted (canonical JSON), so
    # order by the read's ticker_calls (the reply's own order), then by ticker
    call_rank = {c.ticker: i for i, c in enumerate(read.ticker_calls)}
    dropped = sorted(
        (s for s, why in read.screened_out.items() if why.startswith(f"{DROP_SCREENED}:")),
        key=lambda s: (call_rank.get(s, len(call_rank)), s),
    )
    tier_entry = next(
        (
            e
            for e in reversed(
                ContextStore(ctx.conn).query(
                    as_of=ctx.now, kinds=["universe_tier"], subjects=[Tier.DISCOVERY.value]
                )
            )
            if e.produced_by in DISCOVERY_WRITERS and e.valid_from.astimezone(ET).date() == today
        ),
        None,
    )
    current = (
        sorted(
            (TierMember.model_validate(m) for m in tier_entry.payload.get("members", [])),
            key=lambda m: m.rank,
        )
        if tier_entry is not None
        else []
    )
    own = [  # this day's own names; carried ones re-merge through the carry-over
        m.model_copy(update={"rank": i})
        for i, m in enumerate((m for m in current if m.score_today is not None), 1)
    ]
    todo = [s for s in dropped if s not in {m.ticker for m in current}]

    admitted: list[str] = []
    failed: dict[str, str] = {}
    data_errors: dict[str, str] = {}
    if todo:
        settings = ctx.settings
        membership = tier_membership(ctx.conn, settings, ctx.now)
        higher = {
            t: tier.value for t, tier in membership.items() if tier in (Tier.CORE, Tier.MOMENTUM)
        }
        excluded = frozenset(ETF_UNDERLYINGS | set(market_reference(settings)))
        if guard is None:
            guard = UniverseGuard.from_settings(settings, now=ctx.now, conn=ctx.conn)
        screener = guard

        def screen(sym: str) -> Any:
            res = screener.screen(sym, "loose")
            if res.metrics.error:
                data_errors[sym] = res.detail()
            return res

        rules = discovery_rules(
            todo,
            read.ticker_calls,
            higher_tier=higher,
            excluded=excluded,
            floor=universe_config(settings).floors.discovery,
            max_discovery=funnel.max_discovery,
            screen=screen,
            taken=len(own),
        )
        passed = [c for c in rules.members if c.ticker not in data_errors]
        admitted = [c.ticker for c in passed]
        failed = dict(rules.screened_out)  # rule reason, e.g. "screened_out: ATM spread …"
        _rescreen_journal(ctx, read_entry.id, passed, failed)
        if passed:
            stamp = f"{ctx.now.astimezone(ET):%H:%M}"
            new = [
                TierMember(
                    ticker=c.ticker,
                    tier=Tier.DISCOVERY,
                    rank=len(own) + i,
                    source="scout",
                    reason=(
                        f"{c.stance.value} · {', '.join(c.origins)} · rescreen {stamp} "
                        f"· score {c.confidence:.2f}"
                    ),
                    as_of=today,
                    score=round(c.confidence, 4),
                    score_today=round(c.confidence, 4),
                    runs=[today],
                    stance=c.stance.value,
                    origins=list(c.origins),
                )
                for i, c in enumerate(passed, 1)
            ]
            # a re-screened name expires with the 06:00 Scout entry (same TTL)
            ttl = None
            if tier_entry is not None and tier_entry.expires_at is not None:
                left = tier_entry.expires_at - ctx.now
                if left > dt.timedelta(0):
                    ttl = _Ttl(duration=left)
            _write_discovery_tier(ctx, [*own, *new], excluded=excluded, ttl=ttl)
            own = [*own, *new]
        if data_errors:
            log.warning("scout.rescreen_data_error", errors=data_errors)

    summary = (
        f"rescreen {len(dropped)} dropped → +{len(admitted)} admitted"
        + (f" ({', '.join(admitted)})" if admitted else "")
        + f" · discovery {len(own)}/{funnel.max_discovery}"
        + (f" · data error ({', '.join(sorted(data_errors))})" if data_errors else "")
    )
    return JobResult(
        summary=summary,
        metrics={
            "dropped": len(dropped),
            "rescreened": len(todo),
            "admitted": admitted,
            "failed": sorted(failed),
            "data_errors": sorted(data_errors),
            "warning": bool(data_errors),
            "discovery_fill": len(own),
            "max_discovery": funnel.max_discovery,
        },
    )


def _rescreen_journal(
    ctx: JobContext, read_id: str, passed: list[Any], failed: Mapping[str, str]
) -> int:
    """``scout_discovery_rescreened`` per admitted name, ``scout_discovery_screened_out``
    (``rescreen: <detail>``) per name still out: one row per (name, code) per ET day, so
    a manual re-run journals nothing twice. Never commits."""
    import datetime as dt

    from arc.context.ttl import to_db
    from arc.journal.reasons import Choice, JournalPersona, ReasonCode, Stage
    from arc.journal.store import Recorder

    local = ctx.now.astimezone(ET)
    start = dt.datetime(local.year, local.month, local.day, tzinfo=ET)
    seen = {
        (r[0], r[1])
        for r in ctx.conn.execute(
            "SELECT subject, reason_code FROM decisions WHERE at >= ? AND at < ? AND "
            "(reason_code = ? OR (reason_code = ? AND reason_text LIKE ?))",
            (
                to_db(start),
                to_db(start + dt.timedelta(days=1)),
                ReasonCode.SCOUT_DISCOVERY_RESCREENED.value,
                ReasonCode.SCOUT_DISCOVERY_SCREENED_OUT.value,
                f"{RESCREEN_PREFIX}%",
            ),
        ).fetchall()
    }
    rec = Recorder(
        ctx.conn,
        at=ctx.now,
        chain_run_id=ctx.chain_run_id,
        run_id=ctx.run_id,
        inputs_snapshot_id=ctx.snapshot.id,
    )
    for c in passed:
        if (c.ticker, ReasonCode.SCOUT_DISCOVERY_RESCREENED.value) in seen:
            continue
        rec.add(
            JournalPersona.SCOUT,
            Stage.CANDIDATE,
            c.ticker,
            Choice.SELECTED,
            ReasonCode.SCOUT_DISCOVERY_RESCREENED,
            reason_text=f"{RESCREEN_PREFIX} passed the loose screen · {', '.join(c.origins)}",
            confidence=c.confidence,
            payload={"origins": list(c.origins), "scout_read": read_id},
        )
    for sym, detail in failed.items():
        if (sym, ReasonCode.SCOUT_DISCOVERY_SCREENED_OUT.value) in seen:
            continue
        rec.add(
            JournalPersona.SCOUT,
            Stage.CANDIDATE,
            sym,
            Choice.REJECTED,
            ReasonCode.SCOUT_DISCOVERY_SCREENED_OUT,
            reason_text=f"{RESCREEN_PREFIX} {detail}",
            payload={"rescreen": detail, "scout_read": read_id},
        )
    return len(rec.records)


BUILTIN_HANDLERS: Mapping[str, str] = {
    "rss": "arc.routines.handlers:rss_source",
    "edgar": "arc.routines.handlers:edgar_source",
    "ticker_news": "arc.routines.handlers:ticker_news_source",  # E14.1 (D60)
    "earnings": "arc.routines.handlers:earnings_source",
    "symbols": "arc.routines.handlers:symbols_source",  # E5.7 weekly symbol master
    "universe.momentum": "arc.routines.handlers:universe_momentum_source",  # E12.2 monthly
    # E13.19 (D58): daily Reddit + Stocktwits pull, then the code-ranked trending tier
    "retail_buzz": "arc.routines.handlers:retail_buzz_source",
    "universe.trending": "arc.routines.handlers:universe_trending_source",
    "retail_sentiment": "arc.routines.handlers:retail_sentiment_source",  # E14.6 (D60)
    "youtube": "arc.routines.handlers:youtube_source",
    "youtube.briefs": "arc.routines.handlers:youtube_briefs",  # E4.6 daily briefs (D45)
    # E4.5 / D30 options-trading data (no LLM; typed context kinds)
    "vol_term": "arc.routines.handlers:vol_term_source",
    "options_daily": "arc.routines.handlers:options_daily_source",  # E13.5 (D56)
    "vix_futures": "arc.routines.handlers:vix_futures_source",
    "market_health": "arc.routines.handlers:market_health_source",  # E16.4 (D76)
    "options_fast": "arc.routines.handlers:options_fast_source",  # E13.6 (D56)
    "market_movers": "arc.routines.handlers:market_movers_source",  # E14.3 (D60)
    "macro_calendar": "arc.routines.handlers:macro_calendar_source",
    "ex_dividend": "arc.routines.handlers:ex_dividend_source",
    "earnings.robinhood": "arc.routines.handlers:earnings_robinhood_source",
    "iv.record": "arc.routines.handlers:iv_record_source",  # E4.12 (D55) daily 30-DTE IV
    "iv.backfill": "arc.routines.handlers:iv_backfill_source",  # E16.1 (D76) / D81 pre-market
    "history.topup": "arc.routines.handlers:history_topup_source",  # E7.13 (D84) nightly Theta
    "store.backup": "arc.routines.handlers:store_backup_source",  # E32.5 nightly copies
    "index.spreads": "arc.routines.handlers:index_spreads_source",  # E30.6 (D146) quotes only
    "backtest.studies": "arc.routines.handlers:backtest_studies_source",  # E26.3 (D121)
    "backtest.recon": "arc.routines.handlers:backtest_recon_source",  # E7.22 (D125) weekly
    "ml.refresh": "arc.routines.handlers:ml_refresh_source",  # E27.4 (D126) nightly
    "ml.retrain": "arc.routines.handlers:ml_retrain_source",  # E27.4 (D140) monthly
    "betas": "arc.routines.handlers:betas_source",  # E3.6 (D62) daily 1y beta vs SPY
    "levels": "arc.routines.handlers:levels_source",  # E23.0 (D98) volume profile + OI walls
    # E4.8 (D46): Finnhub per-ticker context (typed kinds, shared 55/min budget)
    "finnhub.insider": "arc.routines.handlers:finnhub_insider_source",
    "finnhub.recs": "arc.routines.handlers:finnhub_recs_source",
    "finnhub.fundamentals": "arc.routines.handlers:finnhub_fundamentals_source",
    "finnhub.earnings_history": "arc.routines.handlers:finnhub_earnings_history_source",
    "scalp": "arc.routines.handlers:scalp_persona",
    # E13.7 (D56): the daily Scout (YouTube + options_slow)
    "scout": "arc.routines.handlers:scout_persona",
    # E13.7c (D138): no-LLM RTH re-screen of the Scout's 06:00 liquidity-screen drops
    "scout.rescreen": "arc.routines.handlers:scout_rescreen",
    # E5.2 pipeline chain: research → quant.open → risk.open → [quant.revise] →
    # quant.propose (arc/pipeline/steps.py; E13.9 / D56 step names)
    "research": "arc.pipeline.steps:research_step",
    "quant.open": "arc.pipeline.steps:quant_open_step",
    "risk.open": "arc.pipeline.steps:risk_open_step",
    "quant.revise": "arc.pipeline.steps:quant_revise_step",
    "quant.propose": "arc.pipeline.steps:quant_propose_step",
    # E13.17 (D56): exit cases judged by Quant
    "quant.exit": "arc.pipeline.steps:quant_exit_step",
    # E13.18 (D56): Risk's close | hold review of the exit cases
    "risk.exit": "arc.pipeline.steps:risk_exit_step",
    # E5.3 intraday monitor (read-only: positions, Greeks, expiries, daily-loss halt)
    "monitor": "arc.routines.monitor:monitor_step",
    # E6.2 / D56 Broker: works an approved proposal through its D24 price band
    "broker": "arc.broker.ladder_job:broker_step",
    # D34 in-chain Execute: publish + auto-approve this chain's proposals, hand each
    # to a Broker subprocess (own lock, not the LLM lock); a no-op when auto is off
    "broker.execute": "arc.broker.ladder_job:execute_step",
    # E6.3 / D56 Broker reconcile: post-market broker vs local, snapshots, tax lots, card
    "broker.reconcile": "arc.broker.reconcile_job:broker_reconcile_step",
    # E11.1 (D71): event-driven reconcile of an unconfirmed ladder (never waits for 16:30)
    "reconcile.intraday": "arc.broker.reconcile_job:intraday_reconcile_step",
    # E11.2 (D72): adopt a dead ladder's working order (fills applied, rest cancelled)
    "broker.reattach": "arc.broker.reattach_job:reattach_step",
    # E6.4 position manager: marks -> mandatory exits (arc/positions/steps.py)
    "positions.evaluate": "arc.positions.steps:evaluate_step",
    # E13.18 (D56): the deterministic mandatory-exit floor (stop / DTE exit / expiry)
    "exits.mandatory": "arc.positions.steps:exits_mandatory_step",
    # E7.3 weekly paper scorecard (deterministic, from the audit store; posts as [Ops])
    "scorecard": "arc.routines.scorecard:scorecard_step",
    # E10.3 (D44): daily experiment evaluation after the EOD reconcile
    "experiments.evaluate": "arc.routines.experiments:experiments_evaluate_step",
}

#: E21.4: ``tick --dry-run`` previews (read-only) of what a planned job would decide,
#: appended to its ``planned`` reason. ``(conn, now) -> str``.
DRY_RUN_PREVIEWS: dict[str, str] = {}


def import_handler(path: str) -> Handler:
    """Import ``package.module:function``."""
    module_name, _, attr = path.partition(":")
    module = importlib.import_module(module_name)
    fn = getattr(module, attr)
    if not callable(fn):
        msg = f"handler {path!r} is not callable"
        raise TypeError(msg)
    return fn  # type: ignore[no-any-return]


def resolve_handler(
    name: str,
    spec: StepSpec,
    overrides: Mapping[str, Handler] | None = None,
) -> Handler:
    """Find the handler for job/step *name* (see module docstring for order)."""
    overrides = overrides or {}
    if name in overrides:
        return overrides[name]
    if spec.handler:
        return import_handler(spec.handler)
    prefix = name.split(".", 1)[0]
    for key in (name, prefix):
        if key in overrides:
            return overrides[key]
        if key in BUILTIN_HANDLERS:
            return import_handler(BUILTIN_HANDLERS[key])
    return not_implemented
