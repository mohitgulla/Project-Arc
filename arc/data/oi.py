"""Open interest for the scanner and the universe screen (E2.5 / E2.5c, D116).

Alpaca's contracts API dates its open interest two sessions back, so it is rarely
fresh enough. Cboe's delayed chain was the primary source until 2026-11-20, when its
CDN began to answer 403. Since E2.5c (owner decision 2026-12-24) the primary source is
Robinhood's read-only ``get_option_quotes``, on paper too.

:func:`merge_open_interest` is the pure rule, per OCC symbol:

1. **Robinhood** when it answered the contract with an OI value (primary);
2. else **Alpaca** when its ``open_interest_date`` is on or after the session before
   the scan's session;
3. else **unknown** (``None``): the filter fails it (fail closed).

:class:`RobinhoodOptionReader` does the reads: OCC symbol to instrument id, then quotes
in batches. :class:`RobinhoodOpenInterestMarket` wraps the live market-data provider for
one run and caches per run. A Robinhood failure (auth, drift, rate limit, network) never
fails the scan: that ticker falls back to Alpaca's OI and ``scanner.oi_source`` is
logged; after :data:`MAX_FAILURES` failures in a row the run stops asking. Each run's
coverage is stored by :func:`record_oi_health` for the monitor's ``oi_coverage`` check.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import Counter
from typing import TYPE_CHECKING, Any, Literal

import structlog
from pydantic import BaseModel, Field

from arc.utils.calendar import is_session, previous_session

if TYPE_CHECKING:
    import datetime as _dt
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from arc.config import ArcSettings
    from arc.data.base import HistoryBar, MarketDataProvider, OptionContract, UnderlyingQuote
    from arc.data.robinhood import CallGuard, InstrumentMap, RobinhoodCaller

__all__ = [
    "OI_HEALTH_KEY",
    "NoAnswerError",
    "OiCounts",
    "OiHealth",
    "OiSource",
    "RobinhoodOpenInterestMarket",
    "RobinhoodOptionReader",
    "alpaca_oi_cutoff",
    "apply_open_interest",
    "chain_without_oi",
    "find_oi_market",
    "merge_open_interest",
    "modal_date",
    "near_atm_contracts",
    "record_oi_health",
    "robinhood_reader",
    "stale_alpaca_oi",
]

log = structlog.get_logger(__name__)

OiSource = Literal["robinhood", "alpaca"]

#: Ids per ``get_option_quotes`` call (measured 2026-12-24: 200 answered in ~0.4 s, all
#: with OI; above 20 only the unused closes block is omitted).
OI_QUOTE_BATCH = 200
#: Up to this many distinct strikes are looked up one call each (all expiries at once);
#: more than that lists the whole expiries (MU: 27 pages, ~9 s, first time only).
MAX_STRIKE_LOOKUPS = 10
#: Failures in a row after which a run stops asking Robinhood.
MAX_FAILURES = 2
#: ``routine_state`` key prefix of the last coverage per scope (``screen`` / ``scan``).
OI_HEALTH_KEY = "oi_health:"


def _key(symbol: str) -> str:
    """Compact OCC key (padding is dropped)."""
    return symbol.replace(" ", "").upper()


def alpaca_oi_cutoff(as_of: _dt.date) -> _dt.date:
    """Oldest Alpaca ``open_interest_date`` still fresh for a scan on *as_of*.

    The session before the scan's session (*as_of* itself when it is a session,
    else the last session before it).
    """
    session = as_of if is_session(as_of) else previous_session(as_of)
    return previous_session(session)


def merge_open_interest(
    alpaca: Mapping[str, tuple[int | None, _dt.date | None]],
    primary: Mapping[str, int | None] | None,
    *,
    cutoff: _dt.date,
) -> dict[str, tuple[int | None, OiSource | None]]:
    """OCC symbol → ``(open interest, source)`` for every symbol in *alpaca*.

    *alpaca* maps each chain symbol to Alpaca's ``(open_interest, open_interest_date)``;
    *primary* maps symbols to Robinhood's OI (``None``: the read failed). Alpaca's
    value counts only when dated on or after *cutoff* (:func:`alpaca_oi_cutoff`).
    """
    first = {_key(k): v for k, v in (primary or {}).items()}
    out: dict[str, tuple[int | None, OiSource | None]] = {}
    for symbol, (oi, oi_date) in alpaca.items():
        c = first.get(_key(symbol))
        if c is not None:
            out[symbol] = (c, "robinhood")
        elif oi is not None and oi_date is not None and oi_date >= cutoff:
            out[symbol] = (oi, "alpaca")
        else:
            out[symbol] = (None, None)
    return out


class OiCounts(BaseModel):
    """How a chain's open interest was sourced (the ``scanner.scan`` log fields)."""

    oi_robinhood: int = 0
    oi_alpaca: int = 0
    oi_unknown: int = 0
    primary_ok: bool = True


def apply_open_interest(
    chain: Iterable[OptionContract],
    primary: Mapping[str, int | None] | None,
    *,
    as_of: _dt.date,
) -> tuple[list[OptionContract], OiCounts]:
    """*chain* with ``open_interest`` / ``oi_source`` replaced by the merged values."""
    contracts = list(chain)
    merged = merge_open_interest(
        {c.symbol: (c.open_interest, c.open_interest_date) for c in contracts},
        primary,
        cutoff=alpaca_oi_cutoff(as_of),
    )
    counts = OiCounts(primary_ok=primary is not None)
    out: list[OptionContract] = []
    for c in contracts:
        oi, src = merged[c.symbol]
        if src == "robinhood":
            counts.oi_robinhood += 1
        elif src == "alpaca":
            counts.oi_alpaca += 1
        else:
            counts.oi_unknown += 1
        out.append(c.model_copy(update={"open_interest": oi, "oi_source": src}))
    return out, counts


def modal_date(dates: Counter[_dt.date | None]) -> _dt.date | None:
    """Most common non-null date (latest wins a tie), or None."""
    known = [(n, d) for d, n in dates.items() if d is not None]
    return max(known)[1] if known else None


def stale_alpaca_oi(dates: Counter[_dt.date | None], as_of: _dt.date) -> _dt.date | None:
    """Alpaca's modal OI date when older than the freshness cutoff, else None."""
    mode = modal_date(dates)
    if mode is None or mode >= alpaca_oi_cutoff(as_of):
        return None
    return mode


def near_atm_contracts(
    chain: Iterable[OptionContract], price: float, strikes: int
) -> list[OptionContract]:
    """Pure: per expiry, the contracts on the *strikes* strikes nearest *price*
    (the ones the liquidity screen counts; same order and ties as the screen)."""
    by_exp: dict[_dt.date, list[OptionContract]] = {}
    for c in chain:
        by_exp.setdefault(c.expiration, []).append(c)
    out: list[OptionContract] = []
    for rows in by_exp.values():
        near = sorted({c.strike for c in rows}, key=lambda k: (abs(k - price), k))[:strikes]
        out += [c for c in rows if c.strike in near]
    return out


def _two_sided(c: OptionContract) -> bool:
    """A contract the scanner's quote rules can pass; any other is dropped before the OI
    rule, so its OI is not worth a call."""
    return c.bid is not None and c.ask is not None and c.bid > 0 and c.ask >= c.bid


# ---------------------------------------------------------------------------
# Robinhood reads
# ---------------------------------------------------------------------------


class NoAnswerError(LookupError):
    """Robinhood answered, but with none of the contracts asked."""


class RobinhoodOptionReader:
    """Robinhood option quotes (OI, IV) for the contracts asked, by OCC symbol.

    Read-only market data over the one shared MCP client (*caller*; no account number).
    Ids come from the ``robinhood_instruments`` map, then a lookup of the missing ones.
    :meth:`quotes` raises on failure; callers decide the fallback.
    """

    def __init__(
        self,
        caller: RobinhoodCaller | Callable[[], RobinhoodCaller],
        *,
        now: Callable[[], _dt.datetime],
        instruments: InstrumentMap | None = None,
        guard: CallGuard | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._caller = caller
        self._now = now
        self._instruments = instruments
        self._guard = guard
        self._clock = clock
        self._market: Any = None
        self._ids: dict[str, str] = {}
        self.seconds = 0.0

    @property
    def calls(self) -> int:
        """MCP calls made so far."""
        return 0 if self._market is None else int(self._market.calls)

    def _rh(self) -> Any:
        if self._market is None:
            from arc.data.robinhood import RobinhoodMarketData

            caller = self._caller if hasattr(self._caller, "call") else self._caller()  # type: ignore[operator]
            self._market = RobinhoodMarketData(
                caller, now=self._now, instruments=self._instruments, guard=self._guard
            )
        return self._market

    def _resolve(self, contracts: Sequence[OptionContract]) -> None:
        """Fill ``_ids`` for *contracts* (one underlying)."""
        from arc.structures.occ import parse_occ

        rh = self._rh()
        missing = []
        for c in contracts:
            occ = _key(c.symbol)
            if occ in self._ids:
                continue
            uid = rh.instruments.uuid_of(occ)
            if uid is None:
                missing.append(parse_occ(occ))
            else:
                self._ids[occ] = uid
        if not missing:
            return
        base = {
            "chain_symbol": missing[0].root,
            "expiration_dates": ",".join(sorted({o.expiration.isoformat() for o in missing})),
            "state": "active",
        }
        strikes = sorted({o.strike for o in missing})
        if len(strikes) <= MAX_STRIKE_LOOKUPS:
            queries = [{**base, "strike_price": f"{k:.4f}"} for k in strikes]
        else:
            queries = [base]
        records = rh._records([r for q in queries for r in rh._list_instruments(q)])  # noqa: SLF001
        try:
            rh.instruments.put(records)
        except sqlite3.Error as exc:  # the map is a cache: a locked store costs a re-read
            log.warning("scanner.oi_instruments_not_stored", error=str(exc)[:200])
        self._ids.update({r.occ_symbol: r.instrument_id for r in records})

    def quotes(self, contracts: Sequence[OptionContract]) -> dict[str, dict[str, Any]]:
        """OCC symbol → raw quote for *contracts* of one underlying. A contract
        Robinhood does not list or answer is absent; nothing answered at all raises."""
        if not contracts:
            return {}
        t0 = self._clock()
        try:
            self._resolve(contracts)
            ids = {self._ids[k]: k for c in contracts if (k := _key(c.symbol)) in self._ids}
            got = self._rh()._quotes(list(ids), batch=OI_QUOTE_BATCH) if ids else {}  # noqa: SLF001
        finally:
            self.seconds += self._clock() - t0
        if not got:
            msg = f"Robinhood answered none of {len(contracts)} contracts"
            raise NoAnswerError(msg)
        return {ids[uid]: q for uid, q in got.items() if uid in ids}

    def implied_vols(self, contracts: Sequence[OptionContract]) -> dict[str, float]:
        """Contract symbol → Robinhood's IV (decimal) for those it has a positive IV for."""
        got = self.quotes(contracts)
        return {
            c.symbol: iv
            for c in contracts
            if (iv := _positive(got.get(_key(c.symbol), {}).get("implied_volatility")))
        }


def _positive(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def robinhood_reader(
    settings: ArcSettings | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    now: Callable[[], _dt.datetime] | None = None,
    caller: RobinhoodCaller | None = None,
) -> RobinhoodOptionReader:
    """The production reader: the stored-token client (built on first use) and half of
    ``robinhood_calls_per_minute``, so order-path calls always have room."""
    from arc.config import get_settings
    from arc.data.robinhood import CallGuard, InstrumentMap
    from arc.utils.calendar import now_et

    settings = settings or get_settings()
    clock = now or now_et

    def client() -> RobinhoodCaller:  # pragma: no cover - live OAuth token store + network
        from arc.broker.robinhood.data import market_data_client

        return market_data_client(now=clock)

    return RobinhoodOptionReader(
        caller or client,
        now=clock,
        instruments=InstrumentMap(conn),
        guard=CallGuard(max(1, settings.robinhood_calls_per_minute // 2)),
    )


# ---------------------------------------------------------------------------
# Market wrapper
# ---------------------------------------------------------------------------


class OiHealth(BaseModel):
    """One run's OI coverage (stored per scope, read by the ``oi_coverage`` check)."""

    at: str
    known: dict[str, int] = Field(default_factory=dict, description="ticker → contracts with OI")
    asked: dict[str, int] = Field(default_factory=dict, description="ticker → contracts needed")
    calls: int = 0
    seconds: float = 0.0
    error: str | None = None

    @property
    def unknown_names(self) -> list[str]:
        """Names where at least half of the needed contracts have no OI."""
        return sorted(t for t, n in self.asked.items() if n and 2 * self.known.get(t, 0) <= n)


class RobinhoodOpenInterestMarket:
    """A :class:`~arc.data.base.MarketDataProvider` whose chains carry merged OI.

    ``option_chain`` reads Robinhood's OI for the contracts with a two-sided quote (the
    others never reach the OI rule); :meth:`near_atm_chain` only for the strikes the
    liquidity screen counts. Every other call goes straight to *inner*. Built once per
    run, so its cache is the in-run cache. It sits *inside* an experiment tape recorder,
    so a paired arm replays the merged chain control priced against.

    *today* gives the session date the Alpaca cutoff is measured from (default: ET now).
    """

    def __init__(
        self,
        inner: MarketDataProvider,
        *,
        reader: RobinhoodOptionReader,
        today: Callable[[], _dt.date] | None = None,
    ) -> None:
        self.inner = inner
        self.reader = reader
        self._today = today
        self._cache: dict[str, int | None] = {}
        self._failures = 0
        #: Set by :func:`chain_without_oi` for the length of one chain read
        self.skip_oi = False
        #: Last Robinhood failure of this run (the alert's reason)
        self.error: str | None = None
        self.known: dict[str, int] = {}
        self.asked: dict[str, int] = {}
        #: Alpaca ``open_interest_date`` per contract seen this run (stale-OI alert)
        self.alpaca_dates: Counter[_dt.date | None] = Counter()

    def __getattr__(self, name: str) -> Any:
        if name == "inner":  # not yet set (copy/unpickle): no recursion
            raise AttributeError(name)
        return getattr(self.inner, name)

    def _primary(self, ticker: str, wanted: Sequence[OptionContract]) -> dict[str, int | None]:
        """Robinhood OI for *wanted* (cached); on failure what the cache holds."""
        todo = [c for c in wanted if _key(c.symbol) not in self._cache]
        if todo and self._failures < MAX_FAILURES:
            try:
                got = self.reader.quotes(todo)
            except Exception as exc:  # noqa: BLE001 - OI enrichment never fails the scan
                # A name Robinhood does not list is not an outage: it never trips the stop.
                self._failures += not isinstance(exc, NoAnswerError)
                self.error = f"{type(exc).__name__}: {str(exc)[:200]}"
                log.warning(
                    "scanner.oi_source",
                    ticker=ticker,
                    oi_source="alpaca_fallback",
                    error=self.error,
                    gave_up=self._failures >= MAX_FAILURES,
                )
            else:
                self._failures = 0
                for c in todo:
                    oi = got.get(_key(c.symbol), {}).get("open_interest")
                    self._cache[_key(c.symbol)] = None if oi is None else int(oi)
        return {c.symbol: self._cache.get(_key(c.symbol)) for c in wanted}

    def fill(
        self, underlying: str, chain: Sequence[OptionContract], wanted: Sequence[OptionContract]
    ) -> list[OptionContract]:
        """*chain* with merged OI; Robinhood is asked for *wanted* only."""
        ticker = underlying.upper()
        self.alpaca_dates.update(c.open_interest_date for c in chain)
        if self._today is not None:
            today = self._today()
        else:  # pragma: no cover - live default; tests inject *today*
            from arc.utils.calendar import now_et

            today = now_et().date()
        merged, _ = apply_open_interest(chain, self._primary(ticker, wanted), as_of=today)
        need = {c.symbol for c in wanted}
        if need:
            self.asked[ticker] = len(need)
            self.known[ticker] = sum(
                1 for c in merged if c.symbol in need and c.open_interest is not None
            )
        return merged

    def option_chain(
        self, underlying: str, exp_start: _dt.date, exp_end: _dt.date
    ) -> list[OptionContract]:
        chain = self.inner.option_chain(underlying, exp_start, exp_end)
        wanted = [] if self.skip_oi else [c for c in chain if _two_sided(c)]
        return self.fill(underlying, chain, wanted)

    def near_atm_chain(
        self,
        underlying: str,
        exp_start: _dt.date,
        exp_end: _dt.date,
        *,
        price: float,
        strikes: int,
    ) -> list[OptionContract]:
        """The chain with OI read only for the *strikes* strikes nearest *price* per expiry."""
        chain = self.inner.option_chain(underlying, exp_start, exp_end)
        return self.fill(underlying, chain, near_atm_contracts(chain, price, strikes))

    def underlying_quote(self, symbol: str) -> UnderlyingQuote:
        return self.inner.underlying_quote(symbol)

    def history_bars(
        self,
        symbol: str,
        start: _dt.date,
        end: _dt.date,
        timeframe: str = "1Day",
        *,
        feed: str | None = None,
    ) -> list[HistoryBar]:
        if feed is None:
            return self.inner.history_bars(symbol, start, end, timeframe)
        return self.inner.history_bars(symbol, start, end, timeframe, feed=feed)

    def health(self, at: _dt.datetime) -> OiHealth:
        return OiHealth(
            at=at.isoformat(),
            known=dict(self.known),
            asked=dict(self.asked),
            calls=self.reader.calls,
            seconds=round(self.reader.seconds, 2),
            error=self.error,
        )


def find_oi_market(market: Any) -> RobinhoodOpenInterestMarket | None:
    """The OI wrapper in *market*'s ``inner`` chain (e.g. under a tape recorder)."""
    for _ in range(5):  # tape + data wrappers: never deeper
        if market is None or isinstance(market, RobinhoodOpenInterestMarket):
            return market
        market = getattr(market, "inner", None)
    return None


def chain_without_oi(
    market: MarketDataProvider, underlying: str, exp_start: _dt.date, exp_end: _dt.date
) -> list[OptionContract]:
    """``market.option_chain`` for a caller that reads quotes and IV only (portfolio marks,
    order re-pricing, exits): no Robinhood OI call, so the order path never waits for one."""
    oi = find_oi_market(market)
    if oi is None:
        return market.option_chain(underlying, exp_start, exp_end)
    oi.skip_oi = True
    try:
        return market.option_chain(underlying, exp_start, exp_end)
    finally:
        oi.skip_oi = False


def record_oi_health(
    conn: sqlite3.Connection, scope: str, market: Any, *, now: _dt.datetime
) -> OiHealth | None:
    """Store the run's OI coverage under ``oi_health:<scope>`` and log it. ``None`` (and
    nothing stored) when *market* has no OI wrapper or no contract needed OI. Never raises
    on a store error: it is monitoring data."""
    mkt = find_oi_market(market)
    if mkt is None or not mkt.asked:
        return None
    h = mkt.health(now)
    log.info(
        "scanner.oi_health",
        scope=scope,
        names=len(h.asked),
        unknown=h.unknown_names,
        robinhood_calls=h.calls,
        robinhood_seconds=h.seconds,
        error=h.error,
    )
    from arc.routines.runs import RoutineStateRepo

    try:
        RoutineStateRepo(conn).set(
            f"{OI_HEALTH_KEY}{scope}", json.dumps(h.model_dump(), sort_keys=True), now=now
        )
    except sqlite3.Error as exc:
        log.warning("scanner.oi_health_not_stored", error=str(exc)[:200])
    return h
