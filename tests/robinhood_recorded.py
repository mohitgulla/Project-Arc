"""Robinhood MCP answers built from Arc's recorded chains (E29.3 tests).

:class:`RecordedRobinhood` answers ``get_option_chains`` / ``get_option_instruments``
/ ``get_option_quotes`` / ``get_equity_quotes`` in the live wire shapes (captured
2026-12-23, ``docs/RESEARCH/robinhood-spike.md``): decimal strings, ns-precision
``updated_at`` with ``Z``, paged instruments with an opaque ``next`` cursor, and
results that silently omit an unknown id. Instrument UUIDs are ``uuid5(OCC)``, so
they are stable across runs.

Use it in-process (``.call``) or plug :meth:`answer` into
:class:`tests.fake_robinhood_mcp.FakeRobinhood` ``tool_answers`` to go over HTTP.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

from arc.structures.occ import parse_occ

if TYPE_CHECKING:
    import datetime as dt

    from arc.data.base import OptionContract
    from arc.data.recorded import RecordedMarketData

NS = uuid.UUID("6f1c4f8e-1d0b-4a4e-9a51-3c9a3f0e2a29")
PAGE = 25  # small, so paging is exercised (RH pages 100)


def uuid_of(occ: str) -> str:
    return str(uuid.uuid5(NS, parse_occ(occ).format()))


def chain_id_of(root: str) -> str:
    return str(uuid.uuid5(NS, f"chain:{root.upper()}"))


def _rh_time(t: dt.datetime) -> str:
    """``2026-09-25T19:59:50.000000000Z`` (RH sends ns precision in UTC)."""
    import datetime as _dt

    u = t.astimezone(_dt.UTC)
    return u.strftime("%Y-%m-%dT%H:%M:%S.") + f"{u.microsecond:06d}000Z"


def _s(v: float | None) -> str | None:
    """A decimal string like RH's; ``repr`` keeps the recorded float exact."""
    return None if v is None else repr(float(v))


class RecordedRobinhood:
    """Robinhood data tools answered from a :class:`RecordedMarketData` (module doc)."""

    def __init__(
        self,
        recorded: RecordedMarketData,
        *,
        drop_quotes: set[str] | None = None,
        null_greeks: set[str] | None = None,
        min_ticks: dict[str, str] | None = None,
    ) -> None:
        self.recorded = recorded
        self.drop_quotes = drop_quotes or set()  # OCC symbols with no quote in results
        self.null_greeks = null_greeks or set()  # OCC symbols with IV/greeks null
        self.min_ticks = min_ticks
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._by_uuid: dict[str, OptionContract] = {}
        for sym in recorded._by_symbol:  # noqa: SLF001 - test helper
            for c in recorded.recording(sym).contracts:
                self._by_uuid[uuid_of(c.symbol)] = c

    # -- shapes ----------------------------------------------------------------

    def _instrument(self, c: OptionContract) -> dict[str, Any]:
        row: dict[str, Any] = {
            "chain_id": chain_id_of(c.underlying),
            "chain_symbol": c.underlying,
            "expiration_date": c.expiration.isoformat(),
            "id": uuid_of(c.symbol),
            "sellout_datetime": f"{c.expiration.isoformat()}T20:45:00+00:00",
            "state": "active",
            "strike_price": f"{c.strike:.4f}",
            "tradability": "tradable",
            "trade_value_multiplier": "100.0000",
            "type": c.option_type,
            "underlying_type": "equity",
        }
        if self.min_ticks is not None:
            row["min_ticks"] = dict(self.min_ticks)
        return row

    def _quote(self, c: OptionContract) -> dict[str, Any]:
        g = c.greeks
        nulled = c.symbol in self.null_greeks
        return {
            "adjusted_mark_price": _s(c.mid),
            "ask_price": _s(c.ask),
            "ask_size": None if c.ask_size is None else int(c.ask_size),
            "bid_price": _s(c.bid),
            "bid_size": None if c.bid_size is None else int(c.bid_size),
            "delta": None if nulled or g is None else _s(g.delta),
            "gamma": None if nulled or g is None else _s(g.gamma),
            "implied_volatility": None if nulled else _s(c.implied_volatility),
            "instrument_id": uuid_of(c.symbol),
            "mark_price": _s(c.mid),
            "open_interest": c.open_interest,
            "rho": None if nulled or g is None else _s(g.rho),
            "theta": None if nulled or g is None else _s(g.theta),
            "updated_at": None if c.quote_timestamp is None else _rh_time(c.quote_timestamp),
            "vega": None if nulled or g is None else _s(g.vega),
            "volume": c.volume,
        }

    # -- tools -----------------------------------------------------------------

    def answer(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """The MCP ``tools/call`` result (``structuredContent`` + text)."""
        data = self.data(name, args)
        return {
            "content": [{"type": "text", "text": json.dumps({"data": data})}],
            "structuredContent": {"data": data},
        }

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """In-process stand-in for :meth:`McpClient.call` (structured answer)."""
        return {"data": self.data(name, dict(arguments or {}))}

    def data(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, args))
        if name == "get_option_chains":
            root = str(args["underlying_symbol"]).upper()
            try:
                rec = self.recorded.recording(root)
            except KeyError:
                return {"chains": []}
            exps = sorted({c.expiration.isoformat() for c in rec.contracts})
            return {
                "chains": [
                    {
                        "can_open_position": True,
                        "expiration_dates": exps,
                        "id": chain_id_of(root),
                        "symbol": root,
                    }
                ]
            }
        if name == "get_option_instruments":
            rows = self._instruments(args)
            start = int(args.get("cursor") or 0)
            page = rows[start : start + PAGE]
            nxt = str(start + PAGE) if start + PAGE < len(rows) else None
            return {"instruments": page, "next": nxt}
        if name == "get_option_quotes":
            ids = list(args["instrument_ids"])
            return {
                "results": [
                    {"quote": self._quote(self._by_uuid[i])}
                    for i in ids
                    if i in self._by_uuid and self._by_uuid[i].symbol not in self.drop_quotes
                ]
            }
        if name == "get_equity_quotes":
            out = []
            for sym in args["symbols"]:
                try:
                    q = self.recorded.recording(sym).quote
                except KeyError:
                    continue
                t = _rh_time(q.timestamp)
                out.append(
                    {
                        "quote": {
                            "ask_price": _s(q.ask),
                            "bid_price": _s(q.bid),
                            "symbol": q.symbol,
                            "venue_ask_time": t,
                            "venue_bid_time": t,
                        },
                        "symbol": q.symbol,
                    }
                )
            return {"results": out}
        msg = f"RecordedRobinhood does not serve {name}"
        raise AssertionError(msg)

    def _instruments(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        root = args.get("chain_symbol")
        if root is None:
            cid = args.get("chain_id")
            root = next(
                (s for s in self.recorded._by_symbol if chain_id_of(s) == cid),  # noqa: SLF001
                None,
            )
        if root is None:
            return []
        try:
            contracts = self.recorded.recording(str(root)).contracts
        except KeyError:
            return []
        exps = set(str(args.get("expiration_dates") or "").split(",")) - {""}
        strike = args.get("strike_price")
        kind = args.get("type")
        return [
            self._instrument(c)
            for c in contracts
            if (not exps or c.expiration.isoformat() in exps)
            and (strike is None or f"{c.strike:.4f}" == strike)
            and (kind is None or c.option_type == kind)
        ]
