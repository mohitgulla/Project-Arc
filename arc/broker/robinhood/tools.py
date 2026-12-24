"""The Robinhood MCP tool allow-list and argument models (E29.1, D142).

Only tools named in :data:`ALLOWED_TOOLS` can be called, and every call is checked
here **before any network I/O** (before a token is even fetched):

* an unknown or forbidden tool name raises :class:`ToolNotAllowed`;
* arguments are validated by the tool's pydantic model (``extra="forbid"``), so a
  field the model does not know never reaches Robinhood;
* a tool with an ``account_number`` argument gets it from the account pin
  (``~/.arc/live.env``); a caller-supplied different number raises
  :class:`~arc.broker.robinhood.account.AccountPinError`.

v1 was read + simulate. E29.4 adds exactly three ``gated_write`` tools
(``place_option_order``, ``cancel_option_order``, ``decline_trade_approval``,
:data:`GATED_WRITES`); :class:`~arc.broker.robinhood.mcp_client.McpClient` sends them
only through ``call_write``, which refuses a place before
:data:`~arc.broker.robinhood.LIVE_ORDERS_NOT_BEFORE` and while the owner switch is off.
:data:`NEVER_ALLOWED` lists tools no Arc version may ever call (exercise, replace,
equity and crypto orders, advanced orders, watchlist/alert/scan writes).

Argument names follow the live ``tools/list`` snapshot (E29.2, 2026-12-23,
``tests/fixtures/robinhood/tools_list.json``); :func:`check_models_against` reports
any model/schema drift.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from arc.broker.robinhood.account import AccountPin, AccountPinError

__all__ = [
    "ALLOWED_TOOLS",
    "GATED_WRITES",
    "NEVER_ALLOWED",
    "ToolArgumentsError",
    "ToolNotAllowed",
    "ToolSpec",
    "check_models_against",
    "prepare_call",
]


class ToolNotAllowed(PermissionError):
    """The tool is not on Arc's Robinhood allow-list (refused before the network)."""


class ToolArgumentsError(ValueError):
    """The arguments do not fit the tool's model (refused before the network)."""


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _AccountArgs(_Args):
    #: Injected from the pin; a caller may pass it only if it equals the pin.
    account_number: str | None = None


# -- account / portfolio -----------------------------------------------------


class GetAccounts(_Args):
    pass


class GetPortfolio(_AccountArgs):
    pass


class GetEquityPositions(_AccountArgs):
    nonzero: bool | None = None
    cursor: str | None = None


class GetEquityOrders(_AccountArgs):
    order_id: str | None = None
    states: list[str] | None = None
    state_group: Literal["open", "closed"] | None = None
    side: str | None = None
    symbol: str | None = None
    created_at_gte: str | None = None
    updated_at_gte: str | None = None
    placed_agent: str | None = None
    agent_initiated: bool | None = None
    limit: int | None = Field(default=None, ge=1, le=200)
    cursor: str | None = None


class GetTradeApprovals(_AccountArgs):
    """Pending approvals, or exactly ``approval_ids`` (≤ 100) in any state (E29.2)."""

    approval_ids: list[str] | None = Field(default=None, max_length=100)
    asset_class: (
        Literal["ASSET_CLASS_EQUITY", "ASSET_CLASS_OPTION", "ASSET_CLASS_CRYPTO"] | None
    ) = None
    cursor: str | None = None


class GetTradeApprovalSetting(_AccountArgs):
    """Answer: ``data.setting.{account_number, human_must_approve_trades, updated_at}``."""


# -- equity market data ------------------------------------------------------


class GetEquityQuotes(_Args):
    symbols: list[str] = Field(min_length=1, max_length=20)


class GetEquityHistoricals(_Args):
    symbols: list[str] = Field(min_length=1)
    start_time: str
    end_time: str | None = None
    interval: str | None = None
    bounds: str | None = None
    adjustment_type: str | None = None


# -- options market data -----------------------------------------------------


class GetOptionChains(_Args):
    ids: str | None = None
    underlying_symbol: str | None = None


class GetOptionInstruments(_Args):
    chain_id: str | None = None
    chain_symbol: str | None = None
    expiration_dates: str | None = None
    strike_price: str | None = None
    type: Literal["call", "put"] | None = None
    state: str | None = None
    tradability: str | None = None
    ids: str | None = None
    cursor: str | None = None


class GetOptionQuotes(_Args):
    instrument_ids: list[str] = Field(min_length=1)


class GetOptionHistoricals(_Args):
    instrument_ids: list[str] = Field(min_length=1)
    start_time: str
    end_time: str | None = None
    interval: str | None = None
    bounds: str | None = None


class GetOptionPositions(_AccountArgs):
    nonzero: bool | None = None
    chain_ids: str | None = None
    option_ids: str | None = None
    type: str | None = None
    option_type: str | None = None
    expiration_date: str | None = None
    expiration_date_lte: str | None = None
    expiration_date_gte: str | None = None
    cursor: str | None = None


class GetOptionOrders(_AccountArgs):
    order_id: str | None = None
    states: list[str] | None = None
    state_group: Literal["open", "closed"] | None = None
    created_at_gte: str | None = None
    updated_at_gte: str | None = None
    chain_ids: str | None = None
    underlying_type: str | None = None
    placed_agent: str | None = None
    agent_initiated: bool | None = None
    limit: int | None = Field(default=None, ge=1, le=200)
    cursor: str | None = None


# -- simulate ----------------------------------------------------------------


class OptionLeg(_Args):
    option_id: str = Field(min_length=1)  # Robinhood instrument UUID, not OCC
    side: Literal["buy", "sell"]
    position_effect: Literal["open", "close"]
    ratio_quantity: int | None = Field(default=None, ge=1)


class ReviewOptionOrder(_AccountArgs):
    """Simulate only: ``review_option_order`` places nothing.

    The live schema also lists ``chain_symbol``, ``underlying_type`` (both "Do not
    send. Ignored") and ``stop_price`` (stop orders only); Arc sends none of them.
    """

    legs: list[OptionLeg] = Field(min_length=1, max_length=4)
    direction: Literal["debit", "credit"] | None = None  # required by RH with ≥ 2 legs
    type: Literal["limit"] = "limit"  # Arc only ever prices limit orders
    quantity: str
    price: str | None = None
    time_in_force: Literal["gfd", "gtc"] | None = None
    market_hours: Literal["regular_hours"] | None = None


class ToolSpec(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    name: str
    args: type[_Args]
    kind: Literal["read", "simulate", "gated_write"]

    @property
    def takes_account(self) -> bool:
        return "account_number" in self.args.model_fields

    @property
    def retryable(self) -> bool:
        """Only reads are retried on a transport failure (D142: never a write)."""
        return self.kind == "read"


def _spec(
    name: str, args: type[_Args], kind: Literal["read", "simulate", "gated_write"] = "read"
) -> ToolSpec:
    return ToolSpec(name=name, args=args, kind=kind)


# -- gated writes (E29.4) ------------------------------------------------------


class PlaceOptionOrder(ReviewOptionOrder):
    """A real order. Only the Robinhood broker adapter sends it, through
    :meth:`~arc.broker.robinhood.mcp_client.McpClient.call_write`, which re-checks
    :data:`~arc.broker.robinhood.LIVE_ORDERS_NOT_BEFORE` and the owner switch.
    ``ref_id`` is Robinhood's idempotency key (Arc sends the attempt's client order id).
    """

    ref_id: str = Field(min_length=1, max_length=256)


class CancelOptionOrder(_AccountArgs):
    order_id: str = Field(min_length=1)


class DeclineTradeApproval(_AccountArgs):
    """Only for Arc's own pending approval requests (cancel of a pending order, halt cleanup)."""

    approval_id: str = Field(min_length=1)


#: The allow-list: reads + ``review_option_order`` (simulate) + three gated writes
#: (owner update on E29.4, D142: nothing else). Nothing else exists.
ALLOWED_TOOLS: dict[str, ToolSpec] = {
    s.name: s
    for s in (
        _spec("get_accounts", GetAccounts),
        _spec("get_portfolio", GetPortfolio),
        _spec("get_equity_positions", GetEquityPositions),
        _spec("get_equity_orders", GetEquityOrders),
        _spec("get_trade_approvals", GetTradeApprovals),
        _spec("get_trade_approval_setting", GetTradeApprovalSetting),
        _spec("get_equity_quotes", GetEquityQuotes),
        _spec("get_equity_historicals", GetEquityHistoricals),
        _spec("get_option_chains", GetOptionChains),
        _spec("get_option_instruments", GetOptionInstruments),
        _spec("get_option_quotes", GetOptionQuotes),
        _spec("get_option_historicals", GetOptionHistoricals),
        _spec("get_option_positions", GetOptionPositions),
        _spec("get_option_orders", GetOptionOrders),
        _spec("review_option_order", ReviewOptionOrder, "simulate"),
        _spec("place_option_order", PlaceOptionOrder, "gated_write"),
        _spec("cancel_option_order", CancelOptionOrder, "gated_write"),
        _spec("decline_trade_approval", DeclineTradeApproval, "gated_write"),
    )
}

#: The only tools of kind ``gated_write`` (pinned by a test).
GATED_WRITES: frozenset[str] = frozenset(
    n for n, s in ALLOWED_TOOLS.items() if s.kind == "gated_write"
)

#: Never callable by any Arc version (D142 rails).
NEVER_ALLOWED: frozenset[str] = frozenset(
    {
        "exercise_option",
        "cancel_option_exercise",
        "replace_option_order",
        "place_equity_order",
        "review_equity_order",
        "cancel_equity_order",
        "place_crypto_order",
        "preview_crypto_order",
        "cancel_crypto_order",
        "place_advanced_order",
        "cancel_advanced_order",
        "review_advanced_order",
        "create_watchlist",
        "update_watchlist",
        "follow_watchlist",
        "unfollow_watchlist",
        "add_to_watchlist",
        "remove_from_watchlist",
        "add_option_to_watchlist",
        "remove_option_from_watchlist",
        "create_alert",
        "update_alert",
        "delete_alert",
        "mark_alerts_read",
        "create_scan",
        "update_scan_filters",
        "update_scan_config",
    }
)

assert not (set(ALLOWED_TOOLS) & NEVER_ALLOWED)  # noqa: S101 - import-time invariant


def prepare_call(name: str, arguments: dict[str, Any] | None, pin: AccountPin | None) -> dict:
    """The exact ``arguments`` object to send for tool *name*, or raise.

    Pure: no network, no clock, no file I/O.
    """
    spec = ALLOWED_TOOLS.get(name)
    if spec is None:
        why = "never allowed" if name in NEVER_ALLOWED else "not on the allow-list"
        msg = f"Robinhood tool {name!r} refused: {why} (D142)"
        raise ToolNotAllowed(msg)
    args = dict(arguments or {})
    if spec.takes_account:
        if pin is None:
            msg = f"{name} needs the account pin (ARC_ROBINHOOD_ACCOUNT in ~/.arc/live.env)"
            raise AccountPinError(msg)
        given = args.get("account_number")
        if given is not None and not pin.matches(given):
            msg = f"{name}: account_number is not the pinned account {pin.masked}"
            raise AccountPinError(msg)
        args["account_number"] = pin.number.get_secret_value()
    elif "account_number" in args:
        msg = f"{name} takes no account_number"
        raise ToolArgumentsError(msg)
    try:
        model = spec.args.model_validate(args)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
        msg = f"{name}: invalid arguments {fields}"
        raise ToolArgumentsError(msg) from None
    return model.model_dump(mode="json", exclude_none=True)


def check_models_against(tools: list[dict[str, Any]]) -> list[str]:
    """Problems between the allow-list models and a ``tools/list`` answer ([] = fine).

    Each allowed tool must be listed, every model field must be a schema property,
    and every schema-required property must be a model field.
    """
    by_name = {t.get("name"): t for t in tools if isinstance(t, dict)}
    problems: list[str] = []
    for name, spec in sorted(ALLOWED_TOOLS.items()):
        tool = by_name.get(name)
        if tool is None:
            problems.append(f"{name}: not offered by the server")
            continue
        schema = tool.get("inputSchema") or {}
        props = set((schema.get("properties") or {}).keys())
        fields = set(spec.args.model_fields)
        if extra := sorted(fields - props):
            problems.append(f"{name}: model fields not in the schema {extra}")
        if missing := sorted(set(schema.get("required") or []) - fields):
            problems.append(f"{name}: schema requires fields the model lacks {missing}")
    return problems
