"""The Robinhood MCP tool allow-list and argument models (E29.1, D142).

Only tools named in :data:`ALLOWED_TOOLS` can be called, and every call is checked
here **before any network I/O** (before a token is even fetched):

* an unknown or forbidden tool name raises :class:`ToolNotAllowed`;
* arguments are validated by the tool's pydantic model (``extra="forbid"``), so a
  field the model does not know never reaches Robinhood;
* a tool with an ``account_number`` argument gets it from the account pin
  (``~/.arc/live.env``); a caller-supplied different number raises
  :class:`~arc.broker.robinhood.account.AccountPinError`.

v1 is read + simulate. ``place_option_order`` is deliberately absent (E29.4 adds it
behind :data:`~arc.broker.robinhood.LIVE_ORDERS_NOT_BEFORE` and the owner switch);
:data:`NEVER_ALLOWED` lists tools no Arc version may ever call (exercise, equity and
crypto orders, watchlist/alert/scan writes, approval declines).

Argument names come from the third-party capture of the server's ``tools/list``
(2026-10-12) plus Robinhood's public tool table; E29.2 replaces the fixture with the
real snapshot, and :func:`check_models_against` reports any model/schema drift.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from arc.broker.robinhood.account import AccountPin, AccountPinError

__all__ = [
    "ALLOWED_TOOLS",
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
    cursor: str | None = None


class GetEquityOrders(_AccountArgs):
    order_id: str | None = None
    state: str | None = None
    symbol: str | None = None
    created_at_gte: str | None = None
    placed_agent: str | None = None
    agent_initiated: bool | None = None
    cursor: str | None = None


class GetTradeApprovals(_AccountArgs):
    """Hand-built (not in the 3p capture); E29.2 confirms the real arguments."""


class GetTradeApprovalSetting(_AccountArgs):
    """Answer carries ``data.setting.human_must_approve_trades`` (3p)."""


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
    state: str | None = None
    created_at_gte: str | None = None
    chain_ids: str | None = None
    underlying_type: str | None = None
    placed_agent: str | None = None
    agent_initiated: bool | None = None
    cursor: str | None = None


# -- simulate ----------------------------------------------------------------


class OptionLeg(_Args):
    option_id: str = Field(min_length=1)  # Robinhood instrument UUID, not OCC
    side: Literal["buy", "sell"]
    position_effect: Literal["open", "close"]
    ratio_quantity: int | None = Field(default=None, ge=1)


class ReviewOptionOrder(_AccountArgs):
    """Simulate only: ``review_option_order`` places nothing."""

    legs: list[OptionLeg] = Field(min_length=1, max_length=4)
    direction: Literal["debit", "credit"] | None = None
    type: Literal["limit"] = "limit"  # Arc only ever prices limit orders
    quantity: str
    price: str | None = None
    time_in_force: Literal["gfd", "gtc"] | None = None
    market_hours: str | None = None
    chain_symbol: str | None = None
    underlying_type: str | None = None


class ToolSpec(BaseModel):
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    name: str
    args: type[_Args]
    kind: Literal["read", "simulate"]

    @property
    def takes_account(self) -> bool:
        return "account_number" in self.args.model_fields

    @property
    def retryable(self) -> bool:
        """Only reads are retried on a transport failure (D142: never a write)."""
        return self.kind == "read"


def _spec(name: str, args: type[_Args], kind: Literal["read", "simulate"] = "read") -> ToolSpec:
    return ToolSpec(name=name, args=args, kind=kind)


#: v1 allow-list: reads + ``review_option_order`` (simulate). Nothing else exists.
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
    )
}

#: Never callable by any Arc version (D142 rails). ``place_option_order`` and
#: ``cancel_option_order`` are not here: E29.4 adds them behind the date lock.
NEVER_ALLOWED: frozenset[str] = frozenset(
    {
        "exercise_option",
        "cancel_option_exercise",
        "place_equity_order",
        "review_equity_order",
        "cancel_equity_order",
        "place_crypto_order",
        "preview_crypto_order",
        "cancel_crypto_order",
        "place_advanced_order",
        "cancel_advanced_order",
        "review_advanced_order",
        "decline_trade_approval",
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
