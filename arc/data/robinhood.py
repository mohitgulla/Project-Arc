"""Robinhood ``MarketDataProvider``: real-time option quotes + the OCC ↔ UUID map (E29.3).

PLAN D142. Robinhood's MCP serves real-time option quotes (bid/ask/sizes, mark, IV,
full greeks, OI, volume, ``updated_at``) keyed by Robinhood option instrument UUIDs.
This module puts them behind Arc's :class:`~arc.data.base.MarketDataProvider`
protocol so that

* the live venue prices on its own quotes (``ARC_ENV=live`` forces this source), and
* paper can use them as the real-time complement while Alpaca OPRA is on hold
  (``options_quote_source: robinhood``; default ``alpaca``, which builds exactly the
  pre-E29.3 provider).

Transport is :class:`arc.broker.robinhood.mcp_client.McpClient` (allow-listed reads
only; built by :func:`arc.broker.robinhood.data.market_data_client`, the only place
that touches ``~/.arc/robinhood/``). Data tools take no account number, so this
provider never holds the account pin. Tools used (all ``allow_read``):
``get_option_chains``, ``get_option_instruments``, ``get_option_quotes``,
``get_equity_quotes``, ``get_equity_historicals``.

Rules (E29.2 spike, ``docs/RESEARCH/robinhood-spike.md``):

* **OCC ↔ UUID** (:class:`InstrumentMap`): one ``get_option_instruments`` call per
  leg on a miss (``chain_symbol`` + ``expiration_dates`` + ``strike_price="%.4f"`` +
  ``type`` + ``state=active``), and every chain listing refreshes the map. Rows are
  cached in memory and, given a store, in ``robinhood_instruments`` (migration 042)
  with ``as_of``. No TTL: E29.2 saw no mapping change.
* **Quotes** batch at :data:`QUOTE_BATCH` = 20 ids per call (above 20 the closes block
  is dropped). A **missing id** in ``results`` (e.g. a newly listed expiry off-hours)
  is a per-contract no-quote, not a transport error: the contract comes back with no
  bid/ask/timestamp and a ``stale_timestamp`` flag, so the scanner drops it and the
  gate fails it closed (``stale_data``). Transport errors propagate (fail closed).
* **IV / greeks**: Robinhood's when present (``iv_source`` / ``greeks_source`` =
  ``robinhood``), else Arc's own BSM solve from the mid (:mod:`arc.pricing`, ``arc``).
  Greeks use the venue's units: vega and rho per 1 point, theta per calendar day.
* **Freshness** comes from ``updated_at`` (ns ISO); the shared
  :func:`arc.data.quality.check_quality` rules flag stale/zero-bid/missing greeks.
* **Rate guard** (:class:`CallGuard`): a client-side calls-per-minute cap
  (``robinhood_calls_per_minute``). E29.2 measured 2,349 calls/min with no limit hit;
  an Arc tick needs well under 50.

History bars come from *history* when one is given (the factory passes Alpaca, so
regime/VWAP reads keep their feed), else from ``get_equity_historicals``.

Deterministic: time and sleep are injected; nothing here reads the wall clock.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from collections import deque
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, Protocol

import structlog
from pydantic import BaseModel, ConfigDict

from arc.data.base import (
    DataQualityFlag,
    HistoryBar,
    MarketDataProvider,
    OptionContract,
    OptionGreeks,
    UnderlyingQuote,
)
from arc.data.quality import check_quality
from arc.pricing import BSMInputs, OptionKind, implied_volatility
from arc.pricing import greeks as bs_greeks
from arc.structures.occ import format_occ, parse_occ
from arc.utils.calendar import ET, is_session, session_close, session_open

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Iterable, Sequence

__all__ = [
    "QUOTE_BATCH",
    "CallGuard",
    "InstrumentMap",
    "InstrumentRecord",
    "RobinhoodCaller",
    "RobinhoodMarketData",
    "record_from_instrument",
]

log = structlog.get_logger(__name__)

#: ``get_option_quotes`` batch size: above 20 ids the closes block is omitted (E29.2).
QUOTE_BATCH = 20
#: Index option roots Arc reads; they have no equity quote.
INDEX_ROOTS = frozenset({"XSP"})
#: ``get_option_instruments`` pages followed per listing before giving up (fail closed).
MAX_INSTRUMENT_PAGES = 200  # RH pages 100 rows: 20,000 contracts
#: ``get_equity_historicals`` pages (``next_end_time``) followed per request.
MAX_HISTORY_PAGES = 20
_YEAR_SECONDS = 365.0 * 24 * 3600

_INTERVALS: dict[str, str] = {
    "1min": "minute",
    "5min": "5minute",
    "15min": "15minute",
    "1hour": "hour",
    "1day": "day",
    "1week": "week",
    "1month": "month",
}


class RobinhoodCaller(Protocol):
    """The slice of :class:`~arc.broker.robinhood.mcp_client.McpClient` used here."""

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


# ---------------------------------------------------------------------------
# Rate guard
# ---------------------------------------------------------------------------


class CallGuard:
    """In-process sliding-window cap: at most *per_minute* calls in any 60 s window.

    The MCP showed no rate limit in E29.2; this guard keeps a bug (a loop over a
    whole chain) from hammering it. *clock*/*sleep* are injected.
    """

    def __init__(
        self,
        per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if per_minute < 1:
            msg = f"per_minute must be >= 1, got {per_minute}"
            raise ValueError(msg)
        self.per_minute = per_minute
        self._clock = clock
        self._sleep = sleep
        self._stamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Take one slot; return the seconds slept for it."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                while self._stamps and now - self._stamps[0] >= 60.0:
                    self._stamps.popleft()
                if len(self._stamps) < self.per_minute:
                    self._stamps.append(now)
                    return waited
                wait = 60.0 - (now - self._stamps[0])
            self._sleep(wait)
            waited += wait


# ---------------------------------------------------------------------------
# OCC <-> UUID map
# ---------------------------------------------------------------------------


class InstrumentRecord(BaseModel):
    """One Robinhood option instrument keyed by its compact OCC symbol."""

    model_config = ConfigDict(frozen=True)

    occ_symbol: str
    instrument_id: str
    chain_id: str
    chain_symbol: str
    expiration: dt.date
    strike: str
    option_type: Literal["call", "put"]
    min_ticks: dict[str, str] | None = None
    sellout_datetime: str | None = None
    tradability: str | None = None
    state: str | None = None
    as_of: dt.datetime

    @property
    def penny_program(self) -> bool | None:
        """Penny Program class from the tick rule: $0.01 below the cutoff = penny."""
        below = (self.min_ticks or {}).get("below_tick")
        if below is None:
            return None
        try:
            return Decimal(below) == Decimal("0.01")
        except InvalidOperation:
            return None


def record_from_instrument(row: dict[str, Any], as_of: dt.datetime) -> InstrumentRecord:
    """A ``get_option_instruments`` row as an :class:`InstrumentRecord` (raises if malformed)."""
    expiration = dt.date.fromisoformat(str(row["expiration_date"])[:10])
    kind = str(row["type"])
    occ = format_occ(str(row["chain_symbol"]), expiration, kind, Decimal(str(row["strike_price"])))
    ticks = row.get("min_ticks")
    return InstrumentRecord(
        occ_symbol=occ,
        instrument_id=str(row["id"]),
        chain_id=str(row["chain_id"]),
        chain_symbol=str(row["chain_symbol"]),
        expiration=expiration,
        strike=str(row["strike_price"]),
        option_type="call" if kind == "call" else "put",
        min_ticks={k: str(v) for k, v in ticks.items()} if isinstance(ticks, dict) else None,
        sellout_datetime=row.get("sellout_datetime"),
        tradability=row.get("tradability"),
        state=row.get("state"),
        as_of=as_of,
    )


class InstrumentMap:
    """OCC symbol ↔ Robinhood instrument UUID, in memory and (given *conn*) in the store.

    Writes go to ``robinhood_instruments`` in their own transaction. A UUID now
    attached to a different OCC (never observed) replaces the old pairing.
    """

    def __init__(self, conn: sqlite3.Connection | None = None) -> None:
        self.conn = conn
        self._by_occ: dict[str, InstrumentRecord] = {}
        self._by_uuid: dict[str, str] = {}

    @staticmethod
    def _key(occ: str) -> str:
        return parse_occ(occ).format()

    def _remember(self, rec: InstrumentRecord) -> None:
        old = self._by_occ.get(rec.occ_symbol)
        if old is not None and old.instrument_id != rec.instrument_id:
            self._by_uuid.pop(old.instrument_id, None)
        stale_occ = self._by_uuid.get(rec.instrument_id)
        if stale_occ is not None and stale_occ != rec.occ_symbol:
            self._by_occ.pop(stale_occ, None)
        self._by_occ[rec.occ_symbol] = rec
        self._by_uuid[rec.instrument_id] = rec.occ_symbol

    def put(self, records: Iterable[InstrumentRecord]) -> int:
        """Remember *records* (and persist them); returns how many."""
        recs = list(records)
        for rec in recs:
            self._remember(rec)
        if self.conn is not None and recs:
            with self.conn:
                for rec in recs:
                    self.conn.execute(
                        "DELETE FROM robinhood_instruments WHERE instrument_id = ? "
                        "AND occ_symbol != ?",
                        (rec.instrument_id, rec.occ_symbol),
                    )
                    self.conn.execute(
                        """INSERT INTO robinhood_instruments (occ_symbol, instrument_id,
                               chain_id, chain_symbol, expiration, strike, option_type,
                               min_ticks_json, sellout_datetime, tradability, state, as_of)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(occ_symbol) DO UPDATE SET
                             instrument_id = excluded.instrument_id,
                             chain_id = excluded.chain_id,
                             chain_symbol = excluded.chain_symbol,
                             expiration = excluded.expiration, strike = excluded.strike,
                             option_type = excluded.option_type,
                             min_ticks_json = excluded.min_ticks_json,
                             sellout_datetime = excluded.sellout_datetime,
                             tradability = excluded.tradability, state = excluded.state,
                             as_of = excluded.as_of""",
                        (
                            rec.occ_symbol,
                            rec.instrument_id,
                            rec.chain_id,
                            rec.chain_symbol,
                            rec.expiration.isoformat(),
                            rec.strike,
                            rec.option_type,
                            None if rec.min_ticks is None else json.dumps(rec.min_ticks),
                            rec.sellout_datetime,
                            rec.tradability,
                            rec.state,
                            rec.as_of.isoformat(),
                        ),
                    )
        return len(recs)

    def _load(self, where: str, value: str) -> InstrumentRecord | None:
        if self.conn is None:
            return None
        row = self.conn.execute(
            "SELECT occ_symbol, instrument_id, chain_id, chain_symbol, expiration, strike, "
            "option_type, min_ticks_json, sellout_datetime, tradability, state, as_of "
            f"FROM robinhood_instruments WHERE {where} = ?",  # noqa: S608 - fixed column names
            (value,),
        ).fetchone()
        if row is None:
            return None
        rec = InstrumentRecord(
            occ_symbol=row[0],
            instrument_id=row[1],
            chain_id=row[2],
            chain_symbol=row[3],
            expiration=dt.date.fromisoformat(row[4]),
            strike=row[5],
            option_type=row[6],
            min_ticks=None if row[7] is None else json.loads(row[7]),
            sellout_datetime=row[8],
            tradability=row[9],
            state=row[10],
            as_of=dt.datetime.fromisoformat(row[11]),
        )
        self._remember(rec)
        return rec

    def get(self, occ: str) -> InstrumentRecord | None:
        """The cached record for *occ* (memory, then store), else ``None``."""
        key = self._key(occ)
        return self._by_occ.get(key) or self._load("occ_symbol", key)

    def by_uuid(self, instrument_id: str) -> InstrumentRecord | None:
        """The cached record for a Robinhood instrument UUID, else ``None``."""
        occ = self._by_uuid.get(instrument_id)
        if occ is not None:
            return self._by_occ.get(occ)
        return self._load("instrument_id", instrument_id)

    def uuid_of(self, occ: str) -> str | None:
        rec = self.get(occ)
        return None if rec is None else rec.instrument_id

    def occ_of(self, instrument_id: str) -> str | None:
        rec = self.by_uuid(instrument_id)
        return None if rec is None else rec.occ_symbol


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _f(v: object) -> float | None:
    """A Robinhood decimal string (or number) as a float; ``None`` when absent/bad."""
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _i(v: object) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None


def parse_rh_time(v: object) -> dt.datetime | None:
    """An RH ISO timestamp (ns precision, ``Z``) as an aware datetime; ``None`` if bad."""
    if not isinstance(v, str) or not v:
        return None
    s = v.strip().replace("Z", "+00:00")
    # Python parses at most 6 fractional digits: trim nanoseconds.
    if "." in s:
        head, _, rest = s.partition(".")
        digits = "".join(ch for ch in rest if ch.isdigit())
        tail = rest[len(digits) :]
        s = f"{head}.{digits[:6]}{tail}" if digits else f"{head}{tail}"
    try:
        out = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return out if out.tzinfo is not None else out.replace(tzinfo=dt.UTC)


def _data(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        inner = payload.get("data", payload)
        if isinstance(inner, dict):
            return inner
    return {}


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


class RobinhoodMarketData:
    """:class:`~arc.data.base.MarketDataProvider` over the Robinhood MCP (module doc).

    *caller*: an allow-listed MCP client. *instruments*: the OCC ↔ UUID map (default:
    memory only). *now*: the clock for freshness and time to expiry (ET). *history*:
    the provider for :meth:`history_bars` (``None`` = Robinhood's own bars).
    *risk_free_rate*: for Arc's IV/greeks fallback. *compute_missing*: solve IV and
    greeks with :mod:`arc.pricing` when Robinhood leaves them null.
    """

    def __init__(
        self,
        caller: RobinhoodCaller,
        *,
        now: Callable[[], dt.datetime],
        instruments: InstrumentMap | None = None,
        history: MarketDataProvider | None = None,
        guard: CallGuard | None = None,
        risk_free_rate: float = 0.04,
        compute_missing: bool = True,
    ) -> None:
        self.caller = caller
        self.now = now
        self.instruments = instruments or InstrumentMap()
        self.history = history
        self.guard = guard
        self.risk_free_rate = risk_free_rate
        self.compute_missing = compute_missing
        self.calls = 0

    # -- transport -------------------------------------------------------------

    def _call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.guard is not None:
            self.guard.acquire()
        self.calls += 1
        return _data(self.caller.call(name, args))

    # -- instruments -------------------------------------------------------------

    def _chain(self, underlying: str) -> dict[str, Any] | None:
        """The chain whose ticker is *underlying* (the standard, non-adjusted chain)."""
        chains = self._call("get_option_chains", {"underlying_symbol": underlying}).get("chains")
        rows = [c for c in chains or [] if isinstance(c, dict)]
        exact = [c for c in rows if str(c.get("symbol", "")).upper() == underlying.upper()]
        for c in exact:
            if c.get("can_open_position", True):
                return c
        return exact[0] if exact else None

    def expirations(self, underlying: str) -> list[dt.date]:
        """Listed expiries of *underlying*'s standard chain, ascending (one call)."""
        chain = self._chain(underlying.upper()) or {}
        return sorted(
            dt.date.fromisoformat(e[:10])
            for e in chain.get("expiration_dates") or []
            if isinstance(e, str)
        )

    def _list_instruments(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_INSTRUMENT_PAGES):
            page = self._call(
                "get_option_instruments", {**args, "cursor": cursor} if cursor else args
            )
            rows += [r for r in page.get("instruments") or [] if isinstance(r, dict)]
            cursor = page.get("next") or None
            if not cursor:
                return rows
        msg = f"get_option_instruments did not finish within {MAX_INSTRUMENT_PAGES} pages"
        raise RuntimeError(msg)

    def _records(self, rows: Iterable[dict[str, Any]]) -> list[InstrumentRecord]:
        at = self.now()
        out: list[InstrumentRecord] = []
        for r in rows:
            try:
                out.append(record_from_instrument(r, at))
            except (KeyError, ValueError, TypeError) as exc:
                log.warning("robinhood.data.bad_instrument", error=type(exc).__name__)
        return out

    def resolve(self, occ: str) -> InstrumentRecord | None:
        """The instrument for *occ*: the map first, else one ``get_option_instruments`` call."""
        cached = self.instruments.get(occ)
        if cached is not None:
            return cached
        leg = parse_occ(occ)
        rows = self._list_instruments(
            {
                "chain_symbol": leg.root,
                "expiration_dates": leg.expiration.isoformat(),
                "strike_price": f"{leg.strike:.4f}",
                "type": "call" if leg.kind.value == "c" else "put",
                "state": "active",
            }
        )
        recs = [r for r in self._records(rows) if r.occ_symbol == leg.format()]
        self.instruments.put(recs)
        if not recs:
            log.info("robinhood.data.occ_unresolved", occ=leg.format())
        return recs[0] if recs else None

    # -- quotes ----------------------------------------------------------------

    def _quotes(self, ids: Sequence[str], *, batch: int = QUOTE_BATCH) -> dict[str, dict[str, Any]]:
        """Instrument UUID → quote dict; ids Robinhood did not answer are absent."""
        got: dict[str, dict[str, Any]] = {}
        for i in range(0, len(ids), batch):
            part = list(ids[i : i + batch])
            for r in self._call("get_option_quotes", {"instrument_ids": part}).get("results") or []:
                q = r.get("quote") if isinstance(r, dict) else None
                if isinstance(q, dict) and q.get("instrument_id"):
                    got[str(q["instrument_id"])] = q
        return got

    def _contract(
        self,
        rec: InstrumentRecord,
        q: dict[str, Any] | None,
        *,
        now: dt.datetime,
        spot: Callable[[], float | None],
    ) -> OptionContract:
        occ = rec.occ_symbol
        base: dict[str, Any] = {
            "symbol": occ,
            "underlying": rec.chain_symbol,
            "expiration": rec.expiration,
            "strike": float(Decimal(rec.strike)),
            "option_type": rec.option_type,
            "penny_program": rec.penny_program,
            "quote_source": "robinhood",
        }
        if q is None:
            # Missing from results (e.g. a new expiry off-hours): no quote, fail closed.
            return OptionContract(
                **base,
                quality_flags=[
                    *check_quality(occ, None, None, None, now),
                    DataQualityFlag(
                        symbol=occ, issue="stale_timestamp", detail="no quote from robinhood"
                    ),
                ],
            )
        bid, ask = _f(q.get("bid_price")), _f(q.get("ask_price"))
        mid = (bid + ask) / 2.0 if bid is not None and ask is not None else None
        ts = parse_rh_time(q.get("updated_at"))
        iv = _f(q.get("implied_volatility"))
        iv_source: Literal["robinhood", "arc"] | None = "robinhood" if iv else None
        greeks: OptionGreeks | None = None
        greeks_source: Literal["robinhood", "arc"] | None = None
        if _f(q.get("delta")) is not None:
            greeks = OptionGreeks(
                delta=_f(q.get("delta")),
                gamma=_f(q.get("gamma")),
                theta=_f(q.get("theta")),
                vega=_f(q.get("vega")),
                rho=_f(q.get("rho")),
            )
            greeks_source = "robinhood"
        if self.compute_missing and (not iv or greeks is None):
            iv, iv_source, greeks, greeks_source = self._fill(
                rec, mid, iv, iv_source, greeks, greeks_source, now=now, spot=spot
            )
        return OptionContract(
            **base,
            bid=bid,
            ask=ask,
            mid=mid,
            bid_size=_f(q.get("bid_size")),
            ask_size=_f(q.get("ask_size")),
            open_interest=_i(q.get("open_interest")),
            oi_source="robinhood" if _i(q.get("open_interest")) is not None else None,
            volume=_i(q.get("volume")),
            volume_source=_volume_source(now) if _i(q.get("volume")) is not None else None,
            implied_volatility=iv or None,
            greeks=greeks,
            iv_source=iv_source if iv else None,
            greeks_source=greeks_source,
            quote_timestamp=ts,
            quality_flags=check_quality(occ, bid, greeks, ts, now),
        )

    def _fill(
        self,
        rec: InstrumentRecord,
        mid: float | None,
        iv: float | None,
        iv_source: Literal["robinhood", "arc"] | None,
        greeks: OptionGreeks | None,
        greeks_source: Literal["robinhood", "arc"] | None,
        *,
        now: dt.datetime,
        spot: Callable[[], float | None],
    ) -> tuple[
        float | None,
        Literal["robinhood", "arc"] | None,
        OptionGreeks | None,
        Literal["robinhood", "arc"] | None,
    ]:
        """Arc's own BSM IV (from the mid) and/or greeks for a contract RH left null."""
        s = spot()
        if is_session(rec.expiration):
            expiry = session_close(rec.expiration)
        else:
            expiry = dt.datetime.combine(rec.expiration, dt.time(16, 0), tzinfo=ET)
        t = (expiry - now).total_seconds() / _YEAR_SECONDS
        if s is None or s <= 0 or t <= 0:
            return iv, iv_source, greeks, greeks_source
        k = float(Decimal(rec.strike))
        flag = OptionKind.CALL if rec.option_type == "call" else OptionKind.PUT
        if not iv:
            if mid is None or mid <= 0:
                return iv, iv_source, greeks, greeks_source
            try:
                iv = implied_volatility(mid, s, k, t, self.risk_free_rate, 0.0, flag)
            except ValueError:
                return None, None, greeks, greeks_source
            if not iv or iv <= 0:
                return None, None, greeks, greeks_source
            iv_source = "arc"
        if greeks is None:
            g = bs_greeks(
                BSMInputs(S=s, K=k, t=t, r=self.risk_free_rate, q=0.0, sigma=iv, flag=flag)
            )
            # Venue units: vega / rho per 1 point, theta per calendar day.
            greeks = OptionGreeks(
                delta=g.delta, gamma=g.gamma, theta=g.theta, vega=g.vega / 100, rho=g.rho / 100
            )
            greeks_source = "arc"
        return iv, iv_source, greeks, greeks_source

    def option_quotes(self, occ_symbols: Iterable[str]) -> dict[str, OptionContract]:
        """OCC symbol → a quoted contract for each resolvable symbol (unresolved: absent)."""
        recs = [r for r in (self.resolve(o) for o in occ_symbols) if r is not None]
        return self._build(recs)

    def _build(self, recs: Sequence[InstrumentRecord]) -> dict[str, OptionContract]:
        now = self.now()
        quotes = self._quotes([r.instrument_id for r in recs])
        spots: dict[str, float | None] = {}

        def spot_of(root: str) -> Callable[[], float | None]:
            def get() -> float | None:
                if root not in spots:
                    try:
                        spots[root] = self._spot(root)
                    except Exception as exc:  # noqa: BLE001 - no spot = no fallback greeks
                        log.warning("robinhood.data.no_spot", ticker=root, error=str(exc)[:200])
                        spots[root] = None
                return spots[root]

            return get

        out = {
            r.occ_symbol: self._contract(
                r, quotes.get(r.instrument_id), now=now, spot=spot_of(r.chain_symbol)
            )
            for r in recs
        }
        missing = sum(1 for r in recs if r.instrument_id not in quotes)
        if missing:
            log.info("robinhood.data.no_quote", contracts=missing, asked=len(recs))
        return out

    def _spot(self, symbol: str) -> float | None:
        if symbol in INDEX_ROOTS:  # E38.1: get_equity_quotes answers 404 for an index
            return None
        q = self.underlying_quote(symbol)
        if q.bid > 0 and q.ask > 0:
            return q.mid
        return None

    # -- MarketDataProvider --------------------------------------------------------

    def option_chain(
        self, underlying: str, exp_start: dt.date, exp_end: dt.date
    ) -> list[OptionContract]:
        underlying = underlying.upper()
        chain = self._chain(underlying)
        if chain is None:
            log.info("robinhood.data.no_chain", underlying=underlying)
            return []
        exps = sorted(
            e
            for e in (chain.get("expiration_dates") or [])
            if isinstance(e, str) and exp_start <= dt.date.fromisoformat(e[:10]) <= exp_end
        )
        if not exps:
            return []
        rows = self._list_instruments(
            {"chain_id": str(chain["id"]), "expiration_dates": ",".join(exps), "state": "active"}
        )
        recs = [
            r
            for r in self._records(rows)
            if r.tradability in (None, "tradable") and exp_start <= r.expiration <= exp_end
        ]
        self.instruments.put(recs)
        contracts = sorted(
            self._build(recs).values(), key=lambda c: (c.expiration, c.option_type, c.strike)
        )
        log.info(
            "option_chain_fetched",
            underlying=underlying,
            contracts=len(contracts),
            flagged=sum(1 for c in contracts if c.is_flagged),
            source="robinhood",
        )
        return contracts

    def underlying_quote(self, symbol: str) -> UnderlyingQuote:
        data = self._call("get_equity_quotes", {"symbols": [symbol.upper()]})
        for r in data.get("results") or []:
            q = r.get("quote") if isinstance(r, dict) else None
            if isinstance(q, dict) and str(q.get("symbol", "")).upper() == symbol.upper():
                bid, ask = _f(q.get("bid_price")) or 0.0, _f(q.get("ask_price")) or 0.0
                stamps = [
                    t
                    for t in (
                        parse_rh_time(q.get("venue_bid_time")),
                        parse_rh_time(q.get("venue_ask_time")),
                    )
                    if t is not None
                ]
                ts = max(stamps) if stamps else parse_rh_time(q.get("venue_last_trade_time"))
                if ts is None:
                    msg = f"No quote timestamp returned for {symbol}"
                    raise ValueError(msg)
                return UnderlyingQuote(
                    symbol=symbol.upper(),
                    bid=bid,
                    ask=ask,
                    mid=(bid + ask) / 2.0,
                    timestamp=ts,
                )
        msg = f"No quote returned for {symbol}"
        raise ValueError(msg)

    def history_bars(
        self,
        symbol: str,
        start: dt.date,
        end: dt.date,
        timeframe: str = "1Day",
        *,
        feed: str | None = None,
    ) -> list[HistoryBar]:
        if self.history is not None:
            if feed is None:
                return self.history.history_bars(symbol, start, end, timeframe)
            return self.history.history_bars(symbol, start, end, timeframe, feed=feed)
        key = timeframe.lower().replace(" ", "")
        interval = _INTERVALS.get(key)
        if interval is None:
            msg = f"Unknown timeframe {timeframe!r}. Valid: {sorted(_INTERVALS)}"
            raise ValueError(msg)
        daily = interval in ("day", "week", "month")
        args: dict[str, Any] = {
            "symbols": [symbol.upper()],
            "start_time": start.isoformat(),
            "end_time": (end + dt.timedelta(days=1)).isoformat(),
            "interval": interval,
            "bounds": "regular",
            "adjustment_type": "none",  # raw, like Alpaca's default (strikes are raw)
        }
        bars: dict[dt.datetime, HistoryBar] = {}
        for _ in range(MAX_HISTORY_PAGES):
            data = self._call("get_equity_historicals", args)
            for res in data.get("results") or []:
                for b in res.get("bars") or [] if isinstance(res, dict) else []:
                    bar = _bar(b, daily=daily)
                    if bar is not None and start <= bar.timestamp.astimezone(ET).date() <= end:
                        bars[bar.timestamp] = bar
            nxt = data.get("next_end_time")
            if not nxt:
                break
            args = {**args, "end_time": nxt}
        return [bars[k] for k in sorted(bars)]


def _bar(b: object, *, daily: bool) -> HistoryBar | None:
    if not isinstance(b, dict) or b.get("interpolated"):
        return None
    ts = parse_rh_time(b.get("begins_at"))
    o, h, lo, c = (_f(b.get(k)) for k in ("open_price", "high_price", "low_price", "close_price"))
    if ts is None or o is None or h is None or lo is None or c is None:
        return None
    if daily:  # label a session bar by its date at 00:00 ET, like Alpaca's daily bars
        ts = dt.datetime.combine(ts.astimezone(dt.UTC).date(), dt.time(0, 0), tzinfo=ET)
    return HistoryBar(
        timestamp=ts, open=o, high=h, low=lo, close=c, volume=float(b.get("volume") or 0)
    )


def _volume_source(now: dt.datetime) -> Literal["today"] | None:
    """RH ``volume`` is the current session's: ``today`` once a session has opened.

    Before the open (or on a non-session day) the number is not a full session's
    volume of any day, so it is left unlabelled (``None``); the scanner then applies
    the full ``min_volume`` (fail closed), never the today pro-rating.
    """
    at = now.astimezone(ET)
    if is_session(at.date()) and at >= session_open(at.date()):
        return "today"
    return None
