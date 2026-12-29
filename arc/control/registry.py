"""Tunable registry for the D26 control panel: one source of truth, pure.

Every key the owner may change from Slack (``!arc set``) or the CLI
(``arc config set``) has exactly one :class:`Tunable` here: its type, bounds or
choices, unit, group, description, which direction is *riskier*, and a
``hard_ceiling``: a code constant on the riskier side that no runtime change may
cross (changing it needs a PR).

A tunable targets either an :class:`arc.config.ArcSettings` field
(:attr:`Target.SETTINGS`) or a path in one of the YAML configs
(``config/exits.yaml``, ``costs.yaml``, ``account_profiles.yaml``,
``routines.yaml``, ``strategy.yaml``). YAML overrides patch the file data before the
file's own pydantic model validates it, so an override passes the same checks as the
file.

Never tunable: ``ARC_ENV``, anything under ``arc/gate/`` (code), secrets
(gate secret, API keys, tokens) and paths. :data:`NEVER_TUNABLE` lists the
settings fields that are refused by name.

Pure: no I/O, no clock, no DB. Callers pass the current value where parsing
needs it (``+NVDA`` adds to the current universe).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from arc.utils.timestamps import parse_duration

__all__ = [
    "EXIT_KINDS",
    "NEVER_TUNABLE",
    "NEVER_TUNABLE_PATHS",
    "NOT_EXPOSED",
    "NOT_EXPOSED_PATHS",
    "NOT_EXPOSED_RANKING_SECTIONS",
    "REGISTRY",
    "Direction",
    "Group",
    "Risk",
    "Target",
    "Tunable",
    "TunableError",
    "ValueType",
    "direction",
    "format_value",
    "keys_in_group",
    "lookup",
    "parse_value",
]


class TunableError(ValueError):
    """A key or value the registry refuses (unknown key, bad type, out of bounds)."""


class Group(StrEnum):
    ACCOUNT = "account"
    UNIVERSE = "universe"
    RISK = "risk"
    ENTRIES = "entries"
    EXITS = "exits"
    POSITIONS = "positions"
    EXECUTION = "execution"
    COSTS = "costs"
    APPROVALS = "approvals"
    ROUTINES = "routines"
    EXPERIMENTS = "experiments"


class Target(StrEnum):
    """Where the effective value lives."""

    SETTINGS = "settings"  # an ArcSettings field
    EXITS = "exits"  # config/exits.yaml
    COSTS = "costs"  # config/costs.yaml
    PROFILES = "account_profiles"  # config/account_profiles.yaml
    ROUTINES = "routines"  # config/routines.yaml
    STRATEGY = "strategy"  # config/strategy.yaml (E20.3, D85: persona switches + knobs)
    RANKING = "ranking"  # config/ranking.yaml (E6.4a: live Net EV floor)
    EXPERIMENTS = "experiments"  # config/experiments.yaml (E10.1: forward A/B defaults)
    UNIVERSE = "universe"  # config/universe.yaml (liquidity screens, D56)
    LIVE = "live"  # config/live.yaml (E29.5, D142: live-only hard caps)


class ValueType(StrEnum):
    FLOAT = "float"
    INT = "int"
    BOOL = "bool"
    CHOICE = "choice"
    TICKERS = "tickers"  # list of symbols; "+NVDA,-TSLA" edits the current list
    USER_IDS = "user_ids"  # list of Slack user ids; subset of the base list only
    FLOAT_OR_NONE = "float_or_none"  # "none" clears (e.g. no stop)
    CADENCE = "cadence"  # "every 30m [HH:MM-HH:MM]" | "at HH:MM[,HH:MM...]"
    TARGETS = "targets"  # time-adjusted take-profit targets "14:0.35,7:0.25" | "none"
    PROFIT_LOCK = "profit_lock"  # E18.1 (D78): "<arm>:<floor>[:eod]" | "none"


class Risk(StrEnum):
    """Which way a change is riskier (drives the confirm step)."""

    UP = "up"  # a higher value is riskier (None = +inf)
    DOWN = "down"  # a lower value is riskier
    ORDER = "order"  # choices are listed safest -> riskiest
    TRUE = "true"  # turning it on is riskier
    FALSE = "false"  # turning it off is riskier
    GROW = "grow"  # adding list members is riskier, removing is safer
    ANY = "any"  # direction unclear: every change needs a confirm
    NONE = "none"  # no risk direction: applies immediately


class Direction(StrEnum):
    SAFER = "safer"
    RISKIER = "riskier"
    NEUTRAL = "neutral"
    UNCHANGED = "unchanged"


@dataclass(frozen=True)
class Tunable:
    """One declarative registry entry."""

    key: str
    group: Group
    type: ValueType
    description: str
    target: Target
    risk: Risk
    unit: str = ""
    # ArcSettings field (Target.SETTINGS) or the YAML path (other targets).
    field: str | None = None
    path: tuple[str, ...] = ()
    min: float | None = None
    max: float | None = None
    # Code constant on the riskier side (a ceiling for UP keys, a floor for DOWN).
    hard_ceiling: float | None = None
    choices: tuple[str, ...] = ()
    # Only applies when ARC_ENV equals this (per-env switches such as auto_approve.live).
    env: str | None = None
    max_items: int | None = None
    aliases: tuple[str, ...] = ()
    # D122 (E8.9): plan/card provenance for devs (e.g. "D116"). Never served or rendered:
    # ``description`` is owner-facing text and carries no D#/card ids.
    ref: str = ""

    @property
    def bounds(self) -> str:
        """Human bounds text: ``0.5%–10%`` / ``a | b | c`` / ``on | off``."""
        if self.choices:
            return " | ".join(self.choices)
        if self.type is ValueType.BOOL:
            return "on | off"
        if self.min is None and self.max is None:
            return "-"
        lo = "-inf" if self.min is None else format_value(self, self.min)
        hi = "+inf" if self.max is None else format_value(self, self.max)
        return f"{lo} – {hi}"


# ---------------------------------------------------------------------------
# Settings fields that are never tunable (refused by name, even via alias)
# ---------------------------------------------------------------------------

NEVER_TUNABLE: frozenset[str] = frozenset(
    {
        "env",
        "arc_env",
        "gate_secret",
        "finnhub_api_key",
        "edgar_user_agent",
        "db_path",
        "account_profiles_file",
        "account_profile_spec",
        "llm_routing_file",
        "universe_config_file",
        "owner_slack_user_id",
        "config_version",
        "yaml_overrides",
        "scalp_hermes_bin",
        "ffmpeg_bin",
        # E13.11 (D56): process topology; change by env var + PR, never at runtime.
        "broker_venue",
        "broker_transport",
        # D70 (E11.3): owner decision; live auto-approve always waits for the live gate.
        "live_auto_approve_requires_gate",
        # D69 (E15.3) / D108: derived on a shared arm's effective settings (arms on the
        # account x order_budget_daily_max), never set by hand.
        "order_budget_account_max",
        "alpaca_rate_lock_dir",
        # D142 (E29.4): a code constant, arc.broker.robinhood.LIVE_ORDERS_NOT_BEFORE;
        # named here so no key that looks like it can ever be registered.
        "live_orders_not_before",
        # E29.5 (D142): the live caps file + its resolved model; the keys are live.*.
        "live_limits_file",
        "live_limits",
    }
)

# Settings fields that are deliberately NOT runtime-tunable (plumbing, data feeds,
# ingestion, model internals). tests/test_control.py fails when a new ArcSettings
# field is in neither REGISTRY, NEVER_TUNABLE nor here, so every new knob a card
# adds gets an explicit exposed / not-exposed decision.
NOT_EXPOSED: dict[str, str] = {
    "wash_sale_days": "tax rule, not a strategy knob",
    "quote_max_age_seconds": "data freshness guard (gate); change by PR",
    "account_max_age_seconds": "data freshness guard (gate); change by PR",
    "gate_fee_per_leg_contract": "gate fee assumption; broker schedule",
    "ticks": "exchange tick size",
    "execution_poll_seconds": "broker polling plumbing",
    "execution_cancel_confirm_seconds": "broker cancel plumbing",
    # E11.1 (D71): broker HTTP plumbing; read-only in this card, change by PR.
    "execution_broker_connect_timeout_s": "broker HTTP connect timeout (D71); change by PR",
    "execution_broker_read_timeout_s": "broker HTTP read timeout (D71); change by PR",
    "execution_unknown_submit_lookups": "client-id lookups after a submit error (D71)",
    "execution_intraday_reconcile": "safety: reconcile an unconfirmed ladder at once (D71)",
    # E11.2 (D72): ladder liveness / re-attach safety plumbing; change by PR.
    "execution_reattach": "safety: adopt a dead ladder's working order (D72)",
    "execution_reattach_stale_s": "ladder heartbeat staleness (D72); change by PR",
    "execution_reattach_kill_after_s": "wedged-ladder SIGTERM threshold (D72); change by PR",
    "alpaca_data_feed": "data subscription tier",
    "alpaca_options_feed": "data subscription tier",
    "robinhood_calls_per_minute": "client-side MCP rate guard (E29.3, D142); change by PR",
    "scanner_target_delta": "target inside the tunable short band",
    "scanner_long_target_delta": "target inside the tunable long band",
    "scanner_debit_short_target_delta": "target inside the tunable debit-short band",
    "scanner_risk_free_rate": "pricing input",
    "scanner_iv_lookback": "IV-rank statistics window",
    "scanner_iv_history_dir": "path",
    "ml_data_dir": "path (E27.4 ML artefacts root)",
    "iv_min_obs_rank": "IV-rank statistics guard (D55); change by PR",
    "iv_series_sources": "IV series source precedence (E7.13, D84; data provenance); change by PR",
    "iv_crosscheck_max_pts": "data-quality alert threshold (context data only)",
    "iv_crosscheck_max_names": "data-quality alert plumbing",
    "iv_ext_max_age_days": "context freshness (never a gate input)",
    "iv_dividend_yields": "pricing input for the IV backfill",
    "spot_max_spread_pct": "data-quality guard on spot; change by PR",
    "alpaca_data_calls_per_minute": "data API plumbing",
    # D114: transient market-data read retry; plumbing, change by PR.
    "alpaca_read_retries": "data API plumbing (D114); change by PR",
    "alpaca_read_retry_base_s": "data API plumbing (D114); change by PR",
    "alpaca_read_retry_budget_s": "data API plumbing (D114); change by PR",
    "ingest_rss_timeout_seconds": "network plumbing",
    "yt_caption_grace_minutes": "ingestion plumbing",
    "yt_max_audio_minutes": "ingestion plumbing",
    "yt_max_audio_per_run": "ingestion plumbing",
    "yt_max_audio_per_slot": "ingestion plumbing",
    "yt_caption_sleep_seconds": "ingestion plumbing",
    "yt_caption_cooldown_base_minutes": "ingestion plumbing",
    "yt_caption_cooldown_max_minutes": "ingestion plumbing",
    "yt_caption_cooldown_jitter": "ingestion plumbing",
    "whisper_model": "ingestion model",
    "scalp_timeout_seconds": "LLM plumbing",
    "scout_video_chars": "LLM plumbing",
    "scout_timeout_seconds": "LLM plumbing",
    "scout_max_calls": "LLM plumbing",
    "scalp_batch_size": "LLM plumbing",
    "scalp_max_doc_chars": "LLM plumbing",
    "scalp_story_threshold": "D30 clustering internals",
    "scalp_story_window_hours": "D30 clustering internals",
    "scalp_story_batch_size": "LLM plumbing",
    "scalp_story_doc_chars": "LLM plumbing",
    "scalp_tape_max_chars": "E13.10 prompt size (the tape is capped at 1500 chars)",
    "scalp_tape_pc_bull": "E13.10 tape direction threshold; change by PR (strategy lane)",
    "scalp_tape_pc_bear": "E13.10 tape direction threshold; change by PR (strategy lane)",
    "finnhub_insider_window_days": "D46 insider detector internals (context data only)",
    "finnhub_cluster_buyers": "D46 insider detector internals (context data only)",
    "finnhub_cluster_days": "D46 insider detector internals (context data only)",
    "persona_timeout_seconds": "LLM plumbing",
    "research_prompt_max_chars": "LLM plumbing",
    "exit_block_max_chars_per_position": "LLM plumbing",
    "quant_exit_max_cases": "LLM plumbing",
    "quant_exit_case_max_chars": "LLM plumbing",
    "exit_steps_min_remaining_s": "loop plumbing",
    "pipeline_max_context_notes": "LLM context size",
}

# routines.yaml paths deliberately NOT runtime-tunable, with the reason (the YAML
# counterpart of NOT_EXPOSED; ``lookup`` refuses them like any unknown key).
NOT_EXPOSED_PATHS: dict[str, str] = {
    # D55 (E4.11): per-feed regex lists live inside the `feeds:` list (no list-index
    # paths) and there is no regex-list value type yet; a bad pattern would fail the
    # whole rss job's config load. Changed by PR (strategy lane: `Lane: fast`).
    "sources.rss.feeds[].title_exclude": "regex list inside the feeds list; change by PR",
    "sources.rss.feeds[].title_include": "regex list inside the feeds list; change by PR",
    # D56 (E13.3): the budget splits are fixed by the decision, not tunable.
    "funnel.scalp.doc_budget_split": "fixed by D56 (equal split)",
    "funnel.scout.video_budget_split": "fixed by D56 (equal split)",
    # E13.9: the quant.revise cost guard (seconds of loop budget it needs to start).
    "steps.quant.revise.min_remaining_s": "loop plumbing",
    # E13.5: measures the Cboe publish time; not a behaviour knob.
    "options_slow.publish_probe_minutes": "measurement only (Cboe publish-time probe)",
    # E13.6: options_fast plumbing (request volume, label thresholds, size guard).
    "sources.options_fast.symbol_data_markets": "request volume (one CSV per market)",
    "sources.options_fast.strikes": "tape shape (3 strikes x call/put = the BookLevel cap)",
    "options_fast.vix_flags.vix_gt_25": "tape label only (the gate's no_trade_vix_max rules)",
    "options_fast.vix_flags.vix_gt_35": "tape label only (the gate's no_trade_vix_max rules)",
    # E16.1 (D76): no date value type; the backfill start is a data-range choice.
    "iv_backfill.since": "backfill start date (data range); change by PR",
    # D119 (E25.7): the adopt-time pre-registered analysis block (a structured value
    # hash-locked into each new spec); a method change goes through a PR + D# row.
    "experiments.defaults.analysis.covariates": "pre-registered analysis; change by PR",
    "experiments.defaults.analysis.hac_lag": "pre-registered analysis; change by PR",
}

# config/ranking.yaml ``backtest.*`` sections that are deliberately NOT runtime-tunable:
# offline backtest/data infra (D84) that nothing live reads; change by PR. ``lookup``
# refuses their leaves like any unknown key.
NOT_EXPOSED_RANKING_SECTIONS: dict[str, str] = {
    "backtest.universe": "E7.7 point-in-time pull list (offline backtest infra); change by PR",
    "backtest.data": "E7.10 backtest data layer (offline, read by backtests only); change by PR",
    "backtest.sim": "E7.11 live-shaped portfolio simulator (offline backtest only); change by PR",
}

# routines.yaml paths that are never runtime-tunable (path/limit guards; change by PR).
NEVER_TUNABLE_PATHS: frozenset[str] = frozenset({"options_fast.max_csv_bytes"})

EXIT_KINDS: tuple[str, ...] = (
    "vertical_credit",
    "iron_condor",
    "vertical_debit",
    "long_call",
    "long_put",
)
_CREDIT_EXIT_KINDS = frozenset({"vertical_credit", "iron_condor"})

PROFILE_ORDER: tuple[str, ...] = ("cash_long_only", "cash_debit", "margin")  # safest first
RANK_MENU_BY: tuple[str, ...] = ("scanner", "managed_net_ev", "rorc_day", "vrp")
MENU_MEASURE: tuple[str, ...] = (
    "control",
    "managed_net_ev_full",
    "rorc_day_full",
    "rorc_day_tilted",
)
STOP_BASES: tuple[str, ...] = ("pct_max_loss", "pct_debit", "credit_multiple")

MAX_UNIVERSE = 25  # D58: hard ceiling on the core list (arc.universe.tiers.MAX_CORE)
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
_USER_RE = re.compile(r"^[UW][A-Z0-9]{6,20}$")
# Only `enabled` and `cadence` of a routine are tunable at runtime. `lane` (D39) and
# `tick.after_sources_wait` are process topology, edited in routines.yaml only.
_ROUTINE_KEY_RE = re.compile(r"^routines\.(?P<job>[a-z0-9_.]+)\.(?P<attr>enabled|cadence)$")
_PROFILE_KEY_RE = re.compile(r"^profiles\.(?P<name>[a-z0-9_]+)\.(?P<attr>dte_min|dte_max)$")
# E22.1 (D97): one named entry-DTE sleeve of a profile (config/account_profiles.yaml).
_SLEEVE_KEY_RE = re.compile(
    r"^profiles\.(?P<name>[a-z0-9_]+)\.sleeves\.(?P<sleeve>[a-z][a-z0-9_]*)"
    r"\.(?P<attr>dte_min|dte_max|max_positions)$"
)


def _s(key: str, group: Group, typ: ValueType, desc: str, risk: Risk, **kw: Any) -> Tunable:
    return Tunable(
        key=key,
        group=group,
        type=typ,
        description=desc,
        target=Target.SETTINGS,
        risk=risk,
        field=kw.pop("field", key),
        **kw,
    )


_F, _I, _B = ValueType.FLOAT, ValueType.INT, ValueType.BOOL


def _live(name: str, typ: ValueType, desc: str, risk: Risk, **kw: Any) -> Tunable:
    """E29.5 (D142): a ``config/live.yaml`` key ``live.<name>`` (live-only hard caps)."""
    return Tunable(
        key=f"live.{name}",
        group=Group.ACCOUNT,
        type=typ,
        description=desc,
        target=Target.LIVE,
        risk=risk,
        path=(name,),
        ref="D142",
        **kw,
    )


_STATIC: tuple[Tunable, ...] = (
    # -- account ---------------------------------------------------------------
    _s(
        "account_profile",
        Group.ACCOUNT,
        ValueType.CHOICE,
        "Account profile: which structures, net debit/credit and buying power the gate allows; "
        "also sets the scanner strategies and entry DTE window.",
        Risk.ORDER,
        choices=PROFILE_ORDER,
        aliases=("profile",),
        ref="D25",
    ),
    # D34 (revised 2026-09-28): one switch per environment; both riskier-direction, so
    # turning either on always needs the confirm code. Only the key for the running
    # ARC_ENV reaches ArcSettings.auto_approve (see arc.control.effective).
    _s(
        "auto_approve.paper",
        Group.ACCOUNT,
        _B,
        "Auto-approve gate-passed proposals when ARC_ENV=paper (gate, budget, halts and "
        "token+approval still apply).",
        Risk.TRUE,
        field="auto_approve",
        env="paper",
        ref="D34",
    ),
    _s(
        "auto_approve.live",
        Group.ACCOUNT,
        _B,
        "Auto-approve gate-passed proposals when ARC_ENV=live; turning it on needs the one-time "
        "confirm code.",
        Risk.TRUE,
        field="auto_approve",
        env="live",
        ref="D34",
    ),
    # E7.5a: the scorecard gate in front of D34 auto-approve (opens only). D70: the
    # opt-out is paper-only; a live process forces the gate on (ArcSettings validator).
    _s(
        "auto_approve.scorecard_gate",
        Group.ACCOUNT,
        _B,
        "Auto-approve opens only when the scorecard shows enough closed trades, realised net EV >= "
        "0 and slippage within tolerance. Off = explicit opt-out (paper only; live always runs the "
        "gate).",
        Risk.FALSE,
        field="auto_approve_scorecard_gate",
        aliases=("scorecard_gate",),
        env="paper",
        ref="E7.5a/D70",
    ),
    _s(
        "auto_approve.min_closed_trades",
        Group.ACCOUNT,
        _I,
        "Closed trades the scorecard gate needs before auto-approving opens (paper; live uses "
        "auto_approve.live_min_closed_trades).",
        Risk.DOWN,
        field="auto_approve_min_closed_trades",
        min=10,
        max=500,
        hard_ceiling=10,
        ref="E7.5a",
    ),
    # D70 (E11.3): the live collection phase. Live-only keys; the riskier direction
    # (a lower threshold / a higher cap) needs the confirm code.
    _s(
        "auto_approve.live_min_closed_trades",
        Group.ACCOUNT,
        _I,
        "LIVE closed trades (live store only) before live auto-approve is effective and the live "
        "size cap lifts.",
        Risk.DOWN,
        field="auto_approve_live_min_closed_trades",
        min=10,
        max=500,
        hard_ceiling=10,
        env="live",
        ref="D70",
    ),
    _s(
        "live.orders_enabled",
        Group.ACCOUNT,
        _B,
        "Send real orders to the live venue (Robinhood). Off: every live order is only "
        "simulated (a shadow review, nothing placed). No real order is ever sent before "
        "2027-01-04 whatever this says. Turning it on needs the one-time confirm code.",
        Risk.TRUE,
        field="live_orders_enabled",
        env="live",
        ref="D142",
    ),
    _s(
        "live.max_contracts_until_gate",
        Group.ACCOUNT,
        _I,
        "Contracts per live open until the live scorecard gate is met (sizing clamp + gate rule "
        "live_size_cap). Lifts itself when the gate is met.",
        Risk.UP,
        field="live_max_contracts_until_gate",
        min=1,
        max=5,
        hard_ceiling=5,
        unit="contracts",
        env="live",
        ref="D70",
    ),
    _s(
        "live.gate_met",
        Group.ACCOUNT,
        _B,
        "The live scorecard gate was met (sticky). Turned on only by Arc (arc:live-gate) the first "
        "sweep that finds it met; lifts the live size cap and lets auto_approve.live take effect. "
        "The owner may turn it off (re-imposes the cap), never on.",
        Risk.TRUE,
        field="live_gate_met",
        env="live",
        ref="D70",
    ),
    # E29.5 (D142): live-only hard caps, config/live.yaml. Read only by ARC_ENV=live;
    # the hard ceilings mirror arc.live_limits.HARD_LIMITS (pinned by a test).
    _live(
        "per_trade_max_loss",
        _F,
        "Worst-case max loss one live open may carry; sizing clamps to it and the gate "
        "rejects anything above.",
        Risk.UP,
        unit="$",
        min=50.0,
        max=1000.0,
        hard_ceiling=1000.0,
    ),
    _live(
        "max_open_positions",
        _I,
        "Simultaneous live positions (the new open included).",
        Risk.UP,
        unit="positions",
        min=1,
        max=6,
        hard_ceiling=6,
    ),
    _live(
        "max_opens_per_day",
        _I,
        "Live open orders Arc may start per ET day (closes never count).",
        Risk.UP,
        unit="opens",
        min=1,
        max=5,
        hard_ceiling=5,
    ),
    _live(
        "max_contracts",
        _I,
        "Absolute contracts per live open (the cap live.max_contracts_until_gate "
        "still applies on top until the live gate is met).",
        Risk.UP,
        unit="contracts",
        min=1,
        max=5,
        hard_ceiling=5,
    ),
    _live(
        "daily_loss_halt_pct",
        _F,
        "Live daily-loss halt: new opens stop when the day loss reaches this share of "
        "start-of-day equity (paper keeps daily_loss_halt_pct).",
        Risk.UP,
        unit="pct",
        min=0.01,
        max=0.20,
        hard_ceiling=0.20,
    ),
    _live(
        "equity_floor",
        _F,
        "Below this live equity no new open is allowed and [Ops] is told (closes never blocked).",
        Risk.DOWN,
        unit="$",
        min=1000.0,
        max=5000.0,
        hard_ceiling=1000.0,
    ),
    _live(
        "expect_trade_approvals",
        _B,
        "The Robinhood 'Trade approvals' setting this stage expects (on = every order waits for "
        "the owner in the app). A different setting at Robinhood halts new opens.",
        Risk.FALSE,
    ),
    _live(
        "approval_wait_seconds",
        _I,
        "Seconds an order waits for the owner's approval in the Robinhood app before Arc declines "
        "it and stops (never past the proposal's own expiry).",
        Risk.NONE,
        unit="s",
        min=60,
        max=1200,
    ),
    _s(
        "auto_approve.slippage_tolerance",
        Group.ACCOUNT,
        _F,
        "Realised entry slippage may be at most modelled half-spread x this.",
        Risk.UP,
        field="auto_approve_slippage_tolerance",
        min=0.5,
        max=3.0,
        hard_ceiling=3.0,
        ref="E7.5a",
    ),
    _s(
        "approver_ids",
        Group.ACCOUNT,
        ValueType.USER_IDS,
        "Slack users whose Approve/Reject clicks count. Can only narrow the ARC_APPROVER_SLACK_"
        "USER_IDS list (never add a new id from Slack).",
        Risk.GROW,
        field="approver_slack_user_ids",
        max_items=10,
    ),
    # -- universe --------------------------------------------------------------
    _s(
        "universe",
        Group.UNIVERSE,
        ValueType.TICKERS,
        "Core tier (20 names, no ETFs): always scanned and accepted, no liquidity screen. The "
        "active list adds momentum and discovery (cap universe_active_max). '+NVDA,-TSLA' edits "
        "the list; added tickers must be optionable.",
        Risk.GROW,
        max_items=MAX_UNIVERSE,
        ref="D56",
    ),
    Tunable(
        key="universe_active_max",
        group=Group.UNIVERSE,
        type=_I,
        description="The deduped active list (core > momentum > discovery) is capped at this many "
        "names; the rest are journaled universe:over_active_cap.",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_active_max
        risk=Risk.UP,
        path=("active_max",),
        min=1,
        max=60,
        hard_ceiling=60,
        ref="D56",
    ),
    Tunable(
        key="universe_momentum_size",
        group=Group.UNIVERSE,
        type=_I,
        description="Momentum tier size (top N of the 25-row momentum feed).",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_momentum_size
        risk=Risk.UP,
        path=("sizes", "momentum"),
        min=0,
        max=50,
        hard_ceiling=50,
        aliases=("universe_momentum_size_d56",),  # E20.2 (D85): the pre-rename key
        ref="D56",
    ),
    Tunable(
        key="universe_discovery_size",
        group=Group.UNIVERSE,
        type=_I,
        description="Discovery tier size (the Scout's YouTube calls, ranked).",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_discovery_size
        risk=Risk.UP,
        path=("sizes", "discovery"),
        min=0,
        max=25,
        hard_ceiling=25,
        ref="D58",
    ),
    Tunable(
        key="universe_trending_size",
        group=Group.UNIVERSE,
        type=_I,
        description="Trending tier size (the daily Reddit + Stocktwits ranking).",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_trending_size
        risk=Risk.UP,
        path=("sizes", "trending"),
        min=0,
        max=25,
        hard_ceiling=25,
        ref="D58",
    ),
    Tunable(
        key="universe_floor_core",
        group=Group.UNIVERSE,
        type=_F,
        description="Min Scalp confidence for a core name's candidate.",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_floor_core
        risk=Risk.DOWN,
        path=("floors", "core"),
        min=0.30,
        max=0.95,
        hard_ceiling=0.30,
        # E13.15: the single D51 Scalp floor (and its pre-rename keys) became per tier
        aliases=("scalp_min_confidence", "sweep_min_confidence", "scout_min_confidence"),
        ref="D56",
    ),
    Tunable(
        key="universe_floor_momentum",
        group=Group.UNIVERSE,
        type=_F,
        description="Min Scalp confidence for a momentum name's candidate.",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_floor_momentum
        risk=Risk.DOWN,
        path=("floors", "momentum"),
        min=0.30,
        max=0.95,
        hard_ceiling=0.30,
        ref="D56",
    ),
    Tunable(
        key="universe_floor_discovery",
        group=Group.UNIVERSE,
        type=_F,
        description="Min Scalp confidence for a discovery name's candidate (owner: >= 0.6).",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_floor_discovery
        risk=Risk.DOWN,
        path=("floors", "discovery"),
        min=0.30,
        max=0.95,
        hard_ceiling=0.30,
        ref="D56",
    ),
    Tunable(
        key="universe_floor_trending",
        group=Group.UNIVERSE,
        type=_F,
        description="Min Scalp confidence for a trending name's candidate.",
        target=Target.UNIVERSE,  # E20.4 (D85): was ArcSettings.universe_floor_trending
        risk=Risk.DOWN,
        path=("floors", "trending"),
        min=0.30,
        max=0.95,
        hard_ceiling=0.30,
        ref="D58",
    ),
    _s(
        "universe_mode",
        Group.UNIVERSE,
        ValueType.CHOICE,
        "strict = only the active list; seed = also any listed optionable name in a tier (core / "
        "momentum / discovery) that passes its screen (config/universe.yaml).",
        Risk.ORDER,
        choices=("strict", "seed"),
        ref="D28",
    ),
    _s(
        "scalp_doc_budget",
        Group.UNIVERSE,
        _I,
        "Docs the Scalp reads per run, shared equally across sources (round-robin); higher = more "
        "LLM tokens, never more trades.",
        Risk.NONE,
        min=20,
        max=400,
        hard_ceiling=400,
        aliases=("sweep_doc_budget", "scout_doc_budget"),  # D56: was sweep_*; D54: was scout_*
        ref="D30",
    ),
    # D56 (E13.4): standard (momentum) + loose (discovery) liquidity screens. Lower
    # floors / a wider spread admit more names to be looked at; the gate's spread
    # check and the scanner's contract filters still protect every order.
    Tunable(
        key="universe_screen_standard_min_price",
        group=Group.UNIVERSE,
        type=_F,
        description="Standard screen (momentum tier): min underlying price.",
        target=Target.UNIVERSE,
        risk=Risk.DOWN,
        path=("liquidity_screen", "standard", "min_price"),
        unit="$",
        min=1.0,
        max=100.0,
        hard_ceiling=1.0,
        ref="D56",
    ),
    Tunable(
        key="universe_screen_standard_min_adv_shares",
        group=Group.UNIVERSE,
        type=_F,
        description="Standard screen: min mean daily share volume (last adv_days sessions).",
        target=Target.UNIVERSE,
        risk=Risk.DOWN,
        path=("liquidity_screen", "standard", "min_adv_shares"),
        min=100_000,
        max=10_000_000,
        hard_ceiling=100_000,
        ref="D56",
    ),
    Tunable(
        key="universe_screen_standard_min_atm_open_interest",
        group=Group.UNIVERSE,
        type=_I,
        description="Standard screen: min call + put open interest over the 3 strikes nearest spot "
        "(expiry nearest 30 DTE).",
        target=Target.UNIVERSE,
        risk=Risk.DOWN,
        path=("liquidity_screen", "standard", "min_atm_open_interest"),
        min=25,
        max=5000,
        hard_ceiling=25,
        ref="D56",
    ),
    Tunable(
        key="universe_screen_standard_max_atm_spread_pct",
        group=Group.UNIVERSE,
        type=_F,
        description="Standard screen: max ATM (ask - bid) / mid, call and put averaged.",
        target=Target.UNIVERSE,
        risk=Risk.UP,
        path=("liquidity_screen", "standard", "max_atm_spread_pct"),
        unit="pct",
        min=0.02,
        max=0.40,
        hard_ceiling=0.40,
        ref="D56",
    ),
    Tunable(
        key="universe_screen_loose_min_price",
        group=Group.UNIVERSE,
        type=_F,
        description="Loose screen (discovery tier): min underlying price.",
        target=Target.UNIVERSE,
        risk=Risk.DOWN,
        path=("liquidity_screen", "loose", "min_price"),
        unit="$",
        min=1.0,
        max=100.0,
        hard_ceiling=1.0,
        ref="D56",
    ),
    Tunable(
        key="universe_screen_loose_min_adv_shares",
        group=Group.UNIVERSE,
        type=_F,
        description="Loose screen: min mean daily share volume (last adv_days sessions).",
        target=Target.UNIVERSE,
        risk=Risk.DOWN,
        path=("liquidity_screen", "loose", "min_adv_shares"),
        min=100_000,
        max=10_000_000,
        hard_ceiling=100_000,
        ref="D56",
    ),
    Tunable(
        key="universe_screen_loose_min_atm_open_interest",
        group=Group.UNIVERSE,
        type=_I,
        description="Loose screen: min call + put open interest over the 3 strikes nearest spot "
        "(expiry nearest 30 DTE).",
        target=Target.UNIVERSE,
        risk=Risk.DOWN,
        path=("liquidity_screen", "loose", "min_atm_open_interest"),
        min=25,
        max=5000,
        hard_ceiling=25,
        ref="D56",
    ),
    Tunable(
        key="universe_screen_loose_max_atm_spread_pct",
        group=Group.UNIVERSE,
        type=_F,
        description="Loose screen: max ATM (ask - bid) / mid, call and put averaged.",
        target=Target.UNIVERSE,
        risk=Risk.UP,
        path=("liquidity_screen", "loose", "max_atm_spread_pct"),
        unit="pct",
        min=0.02,
        max=0.40,
        hard_ceiling=0.40,
        ref="D56",
    ),
    # D67 (E14.9): how discovery + trending share the active slots after core + momentum.
    # Owner decision, on by default (not an experiment); precedence = the D58 cut.
    Tunable(
        key="universe.active_fill",
        group=Group.UNIVERSE,
        type=ValueType.CHOICE,
        description="The active-list slots left after core + momentum go to discovery and trending "
        "by round robin, discovery first, a tier that runs out spills to the other (round_robin); "
        "or all of discovery before any trending (precedence).",
        target=Target.UNIVERSE,
        risk=Risk.ANY,
        path=("active_fill",),
        choices=("round_robin", "precedence"),
        aliases=("universe_active_fill", "active_fill"),
        ref="D67/D58",
    ),
    # E4.8 / D46: Finnhub per-ticker context (data only; the gate never reads it).
    _s(
        "finnhub_calls_per_minute",
        Group.UNIVERSE,
        _I,
        "Finnhub calls per minute shared by every Finnhub job across processes (earnings calendar "
        "included). The free key allows 60; above that Finnhub 429s.",
        Risk.UP,
        min=1,
        max=60,
        hard_ceiling=60,
        ref="D46",
    ),
    _s(
        "finnhub_max_tickers",
        Group.UNIVERSE,
        _I,
        "Tickers per Finnhub context run (open-position underlyings first, then today's "
        "candidates, core, momentum, discovery). Each ticker is one call per job, against the "
        "per-minute budget.",
        Risk.NONE,
        min=1,
        max=200,
        hard_ceiling=200,
        ref="D46/D51",
    ),
    # -- risk --------------------------------------------------------------------
    _s(
        "max_alloc_pct",
        Group.RISK,
        _F,
        "Base tier of the per-underlying cap: max loss per underlying (existing + new) as a share "
        "of equity while deployed max loss (open + in-flight opens) is below "
        "alloc_tier_threshold_pct; also the sizing cap. Gate rule per_underlying_limit.",
        Risk.UP,
        unit="pct",
        min=0.005,
        max=0.20,
        hard_ceiling=0.20,
        aliases=("per_underlying_cap",),
        ref="D116/D18",
    ),
    _s(
        "max_alloc_pct_reduced",
        Group.RISK,
        _F,
        "Reduced tier: the per-underlying cap once deployed max loss is at or above "
        "alloc_tier_threshold_pct of equity (never above max_alloc_pct).",
        Risk.UP,
        unit="pct",
        min=0.005,
        max=0.20,
        hard_ceiling=0.20,
        aliases=("per_underlying_cap_reduced",),
        ref="D116",
    ),
    # D131 (E28.3): portfolio open-risk cap.
    _s(
        "max_open_risk_pct",
        Group.RISK,
        _F,
        "Portfolio open-risk cap: deployed max loss (open + in-flight opens) plus the new "
        "open's max loss as a share of equity. Gate rule open_risk_cap; also the sizing "
        "headroom. 100% = effectively off.",
        Risk.UP,
        unit="pct",
        min=0.10,
        max=1.0,
        hard_ceiling=1.0,
        ref="D131",
    ),
    # D131 (E28.5): correlation cluster cap.
    _s(
        "cluster_cap_enabled",
        Group.RISK,
        _B,
        "Gate rule cluster_cap: no new open that would be the 3rd name of a correlation "
        "cluster (60-session return correlation above the threshold; a missing pair counts). "
        "Off = the gate without this rule.",
        Risk.FALSE,
        ref="D131",
    ),
    _s(
        "cluster_cap_corr_threshold",
        Group.RISK,
        _F,
        "cluster_cap: two names whose 60-session return correlation is above this share a "
        "cluster. Higher = fewer clusters (riskier).",
        Risk.UP,
        min=0.5,
        max=0.95,
        ref="D131",
    ),
    _s(
        "cluster_cap_max_names",
        Group.RISK,
        _I,
        "cluster_cap: the most open names one correlation cluster may hold.",
        Risk.UP,
        unit="names",
        min=1,
        max=10,
        ref="D131",
    ),
    _s(
        "alloc_tier_threshold_pct",
        Group.RISK,
        _F,
        "Deployed max loss (open + in-flight opens, pre-trade) as a share of equity at which the "
        "per-underlying cap drops from max_alloc_pct to max_alloc_pct_reduced.",
        Risk.UP,
        unit="pct",
        min=0.10,
        max=1.0,
        hard_ceiling=1.0,
        ref="D116",
    ),
    _s(
        "daily_loss_halt_pct",
        Group.RISK,
        _F,
        "Day loss vs previous close that blocks new entries and halts (gate rule daily_loss).",
        Risk.UP,
        unit="pct",
        min=0.005,
        max=0.05,
        hard_ceiling=0.05,
    ),
    _s(
        "daily_loss_confirm_ticks",
        Group.RISK,
        _I,
        "Consecutive monitor ticks at or over the daily-loss threshold before the opens-only "
        "daily-loss halt is raised (1 = the first breach halts; exits always keep running).",
        Risk.UP,
        min=1,
        max=6,
        hard_ceiling=6,
    ),
    _s(
        "max_open_positions",
        Group.RISK,
        _I,
        "Max simultaneous open positions (gate rule max_open_positions).",
        Risk.UP,
        min=1,
        max=20,
        hard_ceiling=20,
    ),
    _s(
        "portfolio_dollar_delta_cap_pct",
        Group.RISK,
        _F,
        "|net dollar delta| (Σ Δ share-eq × spot; debit verticals and long options at sign(Δ) × "
        "max loss) cap as a share of equity (gate rule greek_caps).",
        Risk.UP,
        unit="pct",
        min=0.10,
        max=2.00,
        hard_ceiling=2.00,
        ref="D57/D62/D116",
    ),
    _s(
        "portfolio_beta_delta_cap_pct",
        Group.RISK,
        _F,
        "|beta-weighted net dollar delta| (Σ Δ share-eq × spot × max(β vs SPY, 1); debit verticals "
        "and long options at sign(Δ) × max loss × max(β, 1)) cap as a share of equity (gate rule "
        "greek_caps).",
        Risk.UP,
        unit="pct",
        min=0.25,
        max=4.00,
        hard_ceiling=4.00,
        ref="D62/D116",
    ),
    _s(
        "portfolio_vega_cap_pct",
        Group.RISK,
        _F,
        "|net vega| cap per vol point as a share of equity (gate rule greek_caps).",
        Risk.UP,
        unit="pct",
        min=0.001,
        max=0.02,
        hard_ceiling=0.02,
    ),
    _s(
        "earnings_blackout",
        Group.RISK,
        _B,
        "Gate rule earnings_blackout: no new debit entries spanning the next earnings date.",
        Risk.FALSE,
    ),
    _s(
        "earnings_robinhood_gate",
        Group.RISK,
        _B,
        "earnings_blackout also blocks short premium when Robinhood's report date is inside "
        "the trade. Only ever blocks more; Finnhub's dates still apply. Off = Finnhub alone.",
        Risk.FALSE,
        ref="D143",
    ),
    # D131 (E28.2): short-premium regime gate (SPY close vs its SMA).
    _s(
        "regime_gate_enabled",
        Group.RISK,
        _B,
        "Gate rule short_premium_regime: no new bull puts / iron condors while SPY closes "
        "below its moving average (missing or stale SPY input blocks them too). Off = the "
        "gate without this rule.",
        Risk.FALSE,
        ref="D131",
    ),
    _s(
        "regime_gate_ma",
        Group.RISK,
        _I,
        "short_premium_regime: the SPY simple moving average length in sessions (50, 100 or 200).",
        Risk.ANY,
        unit="sessions",
        min=50,
        max=200,
        ref="D131",
    ),
    _s(
        "regime_gate_buffer_pct",
        Group.RISK,
        _F,
        "short_premium_regime: threshold = SMA x (1 + buffer). Above 0 blocks while SPY is "
        "within that share above the SMA; below 0 lets SPY dip that far under it first.",
        Risk.DOWN,
        unit="pct",
        min=-0.05,
        max=0.05,
        ref="D131",
    ),
    _s(
        "regime_gate_blocked_kinds",
        Group.RISK,
        ValueType.CHOICE,
        "short_premium_regime: which credit structures it blocks below the SMA.",
        Risk.ORDER,
        choices=("bull_put,iron_condor", "bull_put", "iron_condor"),
        ref="D131",
    ),
    # -- entries -----------------------------------------------------------------
    _s(
        "data.alpaca_history_feed",
        Group.ENTRIES,
        ValueType.CHOICE,
        "Stock feed for volume-weighted history reads (regime technicals' daily bars, the "
        "anti-chase session VWAP). sip = consolidated tape, delayed 16 min intraday (free tier); "
        "iex = one exchange (~5% of volume), the rollback. Live quotes always stay on IEX.",
        Risk.NONE,
        field="alpaca_history_feed",
        choices=("sip", "iex"),
        ref="E23.0a/D98",
    ),
    _s(
        "dte_min",
        Group.ENTRIES,
        _I,
        "Global entry DTE floor (used when the account profile sets no window; margin).",
        Risk.DOWN,
        min=7,
        max=120,
        hard_ceiling=7,
    ),
    _s(
        "dte_max",
        Group.ENTRIES,
        _I,
        "Global entry DTE cap (used when the account profile sets no window; margin).",
        Risk.NONE,
        min=7,
        max=120,
    ),
    _s(
        "short_delta_min",
        Group.ENTRIES,
        _F,
        "Credit short-strike |delta| band, lower bound.",
        Risk.UP,
        field="scanner_short_delta_min",
        min=0.05,
        max=0.45,
        hard_ceiling=0.45,
    ),
    _s(
        "short_delta_max",
        Group.ENTRIES,
        _F,
        "Credit short-strike |delta| band, upper bound.",
        Risk.UP,
        field="scanner_short_delta_max",
        min=0.05,
        max=0.45,
        hard_ceiling=0.45,
    ),
    _s(
        "long_delta_min",
        Group.ENTRIES,
        _F,
        "Debit long-leg |delta| band, lower bound (lower = further OTM).",
        Risk.DOWN,
        field="scanner_long_delta_min",
        min=0.15,
        max=0.90,
        hard_ceiling=0.15,
    ),
    _s(
        "long_delta_max",
        Group.ENTRIES,
        _F,
        "Debit long-leg |delta| band, upper bound.",
        Risk.NONE,
        field="scanner_long_delta_max",
        min=0.15,
        max=0.95,
    ),
    _s(
        "wing_width",
        Group.ENTRIES,
        _F,
        "Target credit wing width in dollars (wider = larger max loss per contract).",
        Risk.UP,
        field="scanner_wing_width",
        unit="$",
        min=1.0,
        max=25.0,
        hard_ceiling=25.0,
    ),
    _s(
        "wing_mode",
        Group.ENTRIES,
        ValueType.CHOICE,
        "Credit wing selection: pct_spot = the widest strike gap up to wing_pct_spot of spot whose "
        "1-contract max loss fits the per-underlying cap; dollars = the fixed wing_width.",
        Risk.ANY,
        field="scanner_wing_mode",
        choices=("pct_spot", "dollars"),
        ref="D131",
    ),
    _s(
        "wing_pct_spot",
        Group.ENTRIES,
        _F,
        "pct_spot wing mode: the widest credit wing as a share of spot (wider = larger max loss "
        "per contract, still within the per-underlying cap).",
        Risk.UP,
        field="scanner_wing_pct_spot",
        unit="pct",
        min=0.01,
        max=0.10,
        hard_ceiling=0.10,
        ref="D131",
    ),
    _s(
        "min_credit_width",
        Group.ENTRIES,
        _F,
        "Credit-quality floor: drop credit spreads and condors whose credit / width is below "
        "this (0 = off).",
        Risk.DOWN,
        field="scanner_min_credit_width",
        min=0.0,
        max=0.40,
        ref="D131",
    ),
    _s(
        "pipeline_scan_top",
        Group.ENTRIES,
        _I,
        "Scanner candidates per ticker offered to the Quant.",
        Risk.NONE,
        min=1,
        max=20,
    ),
    _s(
        "debit_short_delta_min",
        Group.ENTRIES,
        _F,
        "Debit-vertical short-leg |delta| band, lower bound (cash_debit).",
        Risk.NONE,
        field="scanner_debit_short_delta_min",
        min=0.05,
        max=0.60,
        ref="E3.4",
    ),
    _s(
        "debit_short_delta_max",
        Group.ENTRIES,
        _F,
        "Debit-vertical short-leg |delta| band, upper bound (cash_debit).",
        Risk.NONE,
        field="scanner_debit_short_delta_max",
        min=0.05,
        max=0.60,
        ref="E3.4",
    ),
    _s(
        "debit_width",
        Group.ENTRIES,
        ValueType.FLOAT_OR_NONE,
        "Target debit-vertical width in dollars; 'none' = pick the short leg by delta only.",
        Risk.ANY,
        field="scanner_debit_width",
        unit="$",
        min=1.0,
        max=25.0,
    ),
    _s(
        "spread_max_pct",
        Group.ENTRIES,
        _F,
        "Liquidity: max leg bid-ask spread as a share of mid (scanner filter + gate rule \
liquidity; a leg passes if within this OR spread_max_abs).",
        Risk.UP,
        unit="pct",
        min=0.02,
        max=0.25,
        hard_ceiling=0.25,
    ),
    _s(
        "spread_max_abs",
        Group.ENTRIES,
        _F,
        "Liquidity: max leg bid-ask spread in dollars (OR with spread_max_pct).",
        Risk.UP,
        unit="$",
        min=0.01,
        max=0.50,
        hard_ceiling=0.50,
    ),
    _s(
        "min_open_interest",
        Group.ENTRIES,
        _I,
        "Liquidity: scanner drops contracts with open interest below this.",
        Risk.DOWN,
        field="scanner_min_open_interest",
        min=10,
        max=5000,
        hard_ceiling=10,
    ),
    _s(
        "min_volume",
        Group.ENTRIES,
        _I,
        "Liquidity: scanner drops contracts with day volume below this.",
        Risk.DOWN,
        field="scanner_min_volume",
        min=1,
        max=1000,
        hard_ceiling=1,
    ),
    _s(
        "max_shortlist",
        Group.ENTRIES,
        _I,
        "Quant/Risk budget: the first N Research-ranked tickers get a structure.",
        Risk.UP,
        field="pipeline_max_shortlist",
        min=1,
        max=10,
        hard_ceiling=10,
        ref="D28",
    ),
    _s(
        "research.min_ranked",
        Group.ENTRIES,
        _I,
        "Research is asked to rank at least min(N, free slots x 2, pool) names while slots are "
        "free (0 = off, the earlier prompt). Never forces a trade.",
        Risk.UP,
        field="research_min_ranked",
        min=0,
        max=10,
        hard_ceiling=10,
        ref="E22.3/D97",
    ),
    Tunable(
        key="rank_by",
        group=Group.ENTRIES,
        type=ValueType.CHOICE,
        description="Quant menu order (exits.yaml pipeline.rank_menu_by; the backtest kept "
        "'scanner').",
        target=Target.EXITS,
        risk=Risk.NONE,
        path=("pipeline", "rank_menu_by"),
        choices=RANK_MENU_BY,
        ref="E7.5",
    ),
    # -- E7.5b (D79): one menu measure for credit + debit, ranked before the cut --------
    Tunable(
        key="menu_measure",
        group=Group.ENTRIES,
        type=ValueType.CHOICE,
        description="control = scanner menu; managed_net_ev_full / rorc_day_full / rorc_day_tilted "
        "rank up to menu_pool_max candidates (credit and debit on one key) before the cut to "
        "pipeline_scan_top (exits.yaml pipeline.menu_measure).",
        target=Target.EXITS,
        risk=Risk.NONE,
        path=("pipeline", "menu_measure"),
        choices=MENU_MEASURE,
        ref="E7.5b",
    ),
    Tunable(
        key="menu_direction_tilt",
        group=Group.ENTRIES,
        type=ValueType.FLOAT,
        description="rorc_day_tilted drift, a fraction of a 1-sigma move over the expected hold in "
        "the stance's direction (0 = off). Ranking key only.",
        target=Target.EXITS,
        risk=Risk.ANY,
        path=("pipeline", "direction_tilt"),
        min=0.0,
        max=0.5,
        ref="E7.5b",
    ),
    Tunable(
        key="menu_pool_max",
        group=Group.ENTRIES,
        type=ValueType.INT,
        description="Scanner candidates per ticker scored by the managed model before the menu is "
        "cut (only under a *_full / *_tilted menu_measure).",
        target=Target.EXITS,
        risk=Risk.ANY,
        path=("pipeline", "menu_pool_max"),
        min=5,
        max=40,
        ref="E7.5b",
    ),
    # -- positions (E6.4, D19): early exits + close-to-reallocate -----------------
    Tunable(
        key="positions.remaining_ev_floor",
        group=Group.POSITIONS,
        type=ValueType.FLOAT_OR_NONE,
        description="Suggest closing once remaining net EV per $ of buying power held drops "
        "below this (-0.01 = expected to lose >1% of that BP vs closing now); 'none' = off.",
        target=Target.EXITS,
        risk=Risk.ANY,
        path=("positions", "remaining_ev_floor_per_bp"),
        unit="pct",
        min=-0.10,
        max=0.05,
    ),
    Tunable(
        key="positions.remaining_ev_floor_eval",
        group=Group.POSITIONS,
        type=ValueType.CHOICE,
        description="Evaluate the remaining-EV floor on end-of-day marks only (eod, never on the "
        "fill day's intraday reviews) or on every review (intraday).",
        target=Target.EXITS,
        risk=Risk.ORDER,
        path=("positions", "remaining_ev_floor_eod_only"),
        choices=("intraday", "eod"),  # eod (relaxed, like the D23 stop) is the riskier side
        ref="E6.4a",
    ),
    Tunable(
        key="positions.fill_day_guard",
        group=Group.POSITIONS,
        type=ValueType.CHOICE,
        description="On = no discretionary close (Research review with the thesis intact/weakened, "
        "swap close, remaining-EV floor) in the sessions after the fill unless the thesis is "
        "broken; off = rollback (closes as before the guard).",
        target=Target.EXITS,
        risk=Risk.ANY,
        path=("positions", "fill_day_guard"),
        choices=("on", "off"),
        ref="E18.2/D78",
    ),
    Tunable(
        key="positions.fill_day_guard_sessions",
        group=Group.POSITIONS,
        type=ValueType.INT,
        description="Trading sessions the fill-day guard covers, counting the fill day (1 = the "
        "fill day only; 0 = off).",
        target=Target.EXITS,
        risk=Risk.ANY,
        path=("positions", "fill_day_guard_sessions"),
        min=0,
        max=3,
        ref="E18.2",
    ),
    # -- expiry guard (E11.4, D73) ------------------------------------------------
    Tunable(
        key="expiry_guard.flat_by_dte",
        group=Group.POSITIONS,
        type=ValueType.INT,
        description="Every structure must be closed by the end of the session this many calendar "
        "days before expiry (1 = the day before); lowering it is riskier.",
        target=Target.EXITS,
        risk=Risk.DOWN,
        path=("positions", "expiry_guard", "flat_by_dte"),
        unit="d",
        min=0,
        max=5,
        ref="E11.4",
    ),
    Tunable(
        key="expiry_guard.attempts_per_day",
        group=Group.POSITIONS,
        type=ValueType.INT,
        description="Close proposals per structure per ET day inside the closing window (DTE <= "
        "flat_by_dte + 1); outside it, one a day.",
        target=Target.EXITS,
        risk=Risk.DOWN,
        path=("positions", "expiry_guard", "attempts_per_day"),
        min=1,
        max=8,
        ref="E11.4",
    ),
    Tunable(
        key="expiry_guard.dne",
        group=Group.POSITIONS,
        type=ValueType.CHOICE,
        description="Do-not-exercise at the expiry-day cutoff (paper only): never, near_money "
        "(|spot - strike| <= pin_band) or all_longs.",
        target=Target.EXITS,
        risk=Risk.ANY,
        path=("positions", "expiry_guard", "dne"),
        choices=("never", "near_money", "all_longs"),
        ref="E11.4",
    ),
    Tunable(
        key="expiry_guard.pin_band",
        group=Group.POSITIONS,
        type=ValueType.FLOAT,
        description="near_money DNE band, $ per share around the strike.",
        target=Target.EXITS,
        risk=Risk.ANY,
        path=("positions", "expiry_guard", "pin_band"),
        unit="$",
        min=0.0,
        max=5.0,
        ref="E11.4",
    ),
    Tunable(
        key="entries.min_managed_net_ev",
        group=Group.ENTRIES,
        type=ValueType.FLOAT,
        description="The live propose step rejects a structure whose managed Net EV (managed "
        "exits, after all costs, $ per unit) is <= this (lower = more trades).",
        target=Target.RANKING,
        risk=Risk.DOWN,
        path=("ranking", "filters", "min_managed_net_ev"),
        unit="$",
        min=-50.0,
        max=500.0,
        hard_ceiling=-50.0,
        ref="E6.4a/E2.4",
    ),
    Tunable(
        key="entries.net_ev_floor_live",
        group=Group.ENTRIES,
        type=ValueType.BOOL,
        description="Apply entries.min_managed_net_ev in the live propose step. Off = the floor is "
        "backtest-only and a negative-EV structure can be proposed.",
        target=Target.RANKING,
        risk=Risk.FALSE,
        path=("ranking", "filters", "live"),
        ref="E6.4a",
    ),
    # E16.5 (D76): the breakeven-realism filter. Strategy lane, ships off (none);
    # promotion only through an experiment verdict (D44). Higher / none = fewer drops.
    Tunable(
        key="scanner.max_be_atr",
        group=Group.ENTRIES,
        type=ValueType.FLOAT_OR_NONE,
        description="Drop debit structures whose breakeven (in the trade's direction) is more than "
        "this many ATR14 x sqrt(DTE) from spot, before Quant's menu is ranked (journaled "
        "be_unrealistic). Credit structures untouched; 'none' = off (default).",
        target=Target.RANKING,
        risk=Risk.UP,
        path=("scanner", "max_be_atr"),
        min=0.5,
        max=5.0,
        aliases=("max_be_atr",),
        ref="E16.5",
    ),
    _s(
        "realloc_min_edge",
        Group.POSITIONS,
        _F,
        "Close-to-reallocate: a swap needs net edge (EV per $ BP, after switching costs) of "
        "at least this share of the larger |EV per BP| (lower = more swaps).",
        Risk.DOWN,
        unit="pct",
        min=0.05,
        max=2.0,
        hard_ceiling=0.05,
    ),
    _s(
        "realloc_pop_tolerance",
        Group.POSITIONS,
        _F,
        "Close-to-reallocate: the new trade's PoP may be this much below the open's remaining PoP.",
        Risk.UP,
        unit="pct",
        min=0.0,
        max=0.20,
        hard_ceiling=0.20,
    ),
    _s(
        "realloc_max_swaps_per_day",
        Group.POSITIONS,
        _I,
        "Churn limit: swaps suggested per ET day, all tickers (0 = reallocation off).",
        Risk.UP,
        min=0,
        max=10,
        hard_ceiling=10,
    ),
    _s(
        "realloc_max_swaps_per_ticker_per_day",
        Group.POSITIONS,
        _I,
        "Churn limit: swaps per ticker (closed or opened) per ET day.",
        Risk.UP,
        min=0,
        max=3,
        hard_ceiling=3,
    ),
    # E13.18 (D56): Risk exit review
    _s(
        "exit_review_max_consecutive_holds",
        Group.POSITIONS,
        _I,
        "Research exit path: a Risk `hold` on a profit-target / EV-floor signal is honoured "
        "for at most this many consecutive reviews; the next review closes it.",
        Risk.UP,
        min=1,
        max=10,
        hard_ceiling=10,
    ),
    # -- execution (D24, E6.2) ---------------------------------------------------
    _s(
        "options_quote_source",
        Group.EXECUTION,
        ValueType.CHOICE,
        "Option chain/quote source: alpaca = Alpaca indicative (default); robinhood = "
        "real-time Robinhood MCP quotes (read-only). ARC_ENV=live always uses robinhood.",
        Risk.ANY,
        choices=("alpaca", "robinhood"),
        ref="D142",
    ),
    _s(
        "improvement_steps",
        Group.EXECUTION,
        _I,
        "Price-improvement steps after the mid attempt (more = more concession).",
        Risk.UP,
        field="execution_improvement_steps",
        min=0,
        max=6,
        hard_ceiling=6,
    ),
    _s(
        "step_seconds",
        Group.EXECUTION,
        _I,
        "Seconds each ladder attempt works before it is cancelled.",
        Risk.NONE,
        field="execution_step_seconds",
        unit="s",
        min=10,
        max=300,
    ),
    _s(
        "band_reach",
        Group.EXECUTION,
        _F,
        "How far toward the far touch the band's worst price may go (1.0 = far touch).",
        Risk.UP,
        field="execution_band_reach",
        min=0.0,
        max=1.0,
        hard_ceiling=1.0,
    ),
    _s(
        "max_quote_age",
        Group.EXECUTION,
        _I,
        "Seconds between the proposal's pricing and the ladder's first attempt after which the "
        "Broker re-prices at mid (a mid outside the gate band is not sent).",
        Risk.UP,
        field="execution_max_quote_age_seconds",
        unit="s",
        min=0,
        max=600,
        hard_ceiling=600,
        aliases=("execute.max_quote_age",),
        ref="D34",
    ),
    # -- D101 (E24.1): re-gate on band move ------------------------------------------
    _s(
        "regate_max",
        Group.EXECUTION,
        _I,
        "Re-gates per ladder when the market moves past its band (full gate at the fresh mid, new "
        "band and token). 0 = no between-step check (rollback).",
        Risk.UP,
        field="execution_regate_max",
        min=0,
        max=3,
        hard_ceiling=3,
        aliases=("execution.regate_max",),
        ref="D101",
    ),
    _s(
        "regate_max_move_pct",
        Group.EXECUTION,
        _F,
        "A re-gate is refused when the new band's worst price is more than this share of the "
        "original mid above the original worst price.",
        Risk.UP,
        field="execution_regate_max_move_pct",
        unit="pct",
        min=0.0,
        max=0.20,
        hard_ceiling=0.20,
        aliases=("execution.regate_max_move_pct",),
        ref="D101",
    ),
    # -- close quote check (E6.2a) -------------------------------------------------
    _s(
        "close_quote.max_age_seconds",
        Group.EXECUTION,
        _I,
        "Close legs: max quote age, from the quote's own timestamp (older = no close).",
        Risk.UP,
        field="close_quote_max_age_seconds",
        unit="s",
        min=5,
        max=300,
        hard_ceiling=300,
    ),
    _s(
        "close_quote.max_skew_seconds",
        Group.EXECUTION,
        _I,
        "Close legs: max gap between the legs' quote timestamps.",
        Risk.UP,
        field="close_quote_max_skew_seconds",
        unit="s",
        min=0,
        max=300,
        hard_ceiling=300,
    ),
    _s(
        "close_quote.max_spread_pct",
        Group.EXECUTION,
        _F,
        "Close legs: max bid-ask spread as % of mid (a leg also passes under the $ cap).",
        Risk.UP,
        field="close_quote_max_spread_pct",
        unit="pct",
        min=0.01,
        max=0.50,
        hard_ceiling=0.50,
    ),
    _s(
        "close_quote.max_spread_abs",
        Group.EXECUTION,
        _F,
        "Close legs: max bid-ask spread in $ (OR with the % cap).",
        Risk.UP,
        field="close_quote_max_spread_abs",
        unit="$",
        min=0.0,
        max=0.50,
        hard_ceiling=0.50,
    ),
    _s(
        "close_quote.max_curve_dev",
        Group.EXECUTION,
        _F,
        "Close: max $/share gap between the combo mid and the strike-curve value "
        "(indicative-feed jitter guard).",
        Risk.UP,
        field="close_quote_max_curve_dev",
        unit="$",
        min=0.01,
        max=0.50,
        hard_ceiling=0.50,
    ),
    _s(
        "close_quote.alert_after",
        Group.EXECUTION,
        _I,
        "Alert #arc-investor after this many consecutive unusable-quote close tries.",
        Risk.NONE,
        field="close_quote_alert_after",
        min=1,
        max=20,
    ),
    # -- daily options order budget (E6.5, D32) --------------------------------
    _s(
        "order_budget.daily_max",
        Group.EXECUTION,
        _I,
        "Hard cap on broker option orders per ET day (ladder attempts, opens and closes).",
        Risk.UP,
        field="order_budget_daily_max",
        min=1,
        max=200,
        hard_ceiling=200,
        aliases=("order_budget", "daily_order_max"),
    ),
    _s(
        "order_budget.restrict_at",
        Group.EXECUTION,
        _I,
        "Orders used at which selection turns restrictive.",
        Risk.UP,
        field="order_budget_restrict_at",
        min=0,
        max=200,
        hard_ceiling=200,
    ),
    _s(
        "order_budget.close_reserve",
        Group.EXECUTION,
        _I,
        "Orders kept for closes: opens stop at daily_max - reserve.",
        Risk.DOWN,
        field="order_budget_close_reserve",
        min=0,
        max=199,
        hard_ceiling=0,
    ),
    # D69 (E15.3): shared experiment account limits. D108 removed order_budget.per_arm:
    # every arm gets the full order_budget.* budget; the account guard is derived.
    _s(
        "alpaca_rate_per_min",
        Group.EXECUTION,
        _I,
        "Alpaca requests per minute per account (token bucket shared by every arm).",
        Risk.UP,
        field="alpaca_rate_per_min",
        min=1,
        max=200,
        hard_ceiling=200,
    ),
    _s(
        "order_budget.restrictive.research_max_shortlist",
        Group.EXECUTION,
        _I,
        "Restrictive tier: Research shortlist cap.",
        Risk.UP,
        field="order_budget_restrictive_research_max_shortlist",
        min=0,
        max=10,
        hard_ceiling=10,
        aliases=("order_budget.restrictive.director_max_shortlist",),  # D56: was director_*
    ),
    _s(
        "order_budget.restrictive.max_new_opens_per_loop",
        Group.EXECUTION,
        _I,
        "Restrictive tier: new open proposals per pipeline run.",
        Risk.UP,
        field="order_budget_restrictive_max_new_opens_per_loop",
        min=0,
        max=10,
        hard_ceiling=10,
    ),
    _s(
        "order_budget.restrictive.min_net_ev_multiplier",
        Group.EXECUTION,
        _F,
        "Restrictive tier: managed Net EV must clear this x max(base floor, round-trip cost).",
        Risk.DOWN,
        field="order_budget_restrictive_min_net_ev_multiplier",
        min=1.0,
        max=10.0,
        hard_ceiling=1.0,
    ),
    _s(
        "order_budget.restrictive.min_pop_delta_pp",
        Group.EXECUTION,
        _F,
        "Restrictive tier: managed PoP must clear the breakeven PoP by this many points.",
        Risk.DOWN,
        field="order_budget_restrictive_min_pop_delta_pp",
        unit="pp",
        min=0.0,
        max=50.0,
        hard_ceiling=0.0,
    ),
    _s(
        "order_budget.restrictive.max_improvement_steps",
        Group.EXECUTION,
        _I,
        "Restrictive tier: ladder improvement-step cap.",
        Risk.UP,
        field="order_budget_restrictive_max_improvement_steps",
        min=0,
        max=6,
        hard_ceiling=6,
    ),
    _s(
        "order_budget.restrictive.dedupe_cooldown_multiplier",
        Group.EXECUTION,
        _F,
        "Restrictive tier: dedupe cooldown multiplier.",
        Risk.DOWN,
        field="order_budget_restrictive_dedupe_cooldown_multiplier",
        min=1.0,
        max=10.0,
        hard_ceiling=1.0,
        ref="E5.9",
    ),
    # -- portfolio-aware Research, dedupe, no-trade guard (E5.9, D33) ----------
    _s(
        "dedupe.executed_cooldown",
        Group.ENTRIES,
        _I,
        "Sessions an executed idea (open, or closed this recently) stays suppressed.",
        Risk.DOWN,
        field="dedupe_executed_cooldown_sessions",
        unit="sessions",
        min=0,
        max=60,
        hard_ceiling=0,
        ref="D33",
    ),
    _s(
        "dedupe.proposed_cooldown",
        Group.ENTRIES,
        _I,
        "Sessions a proposed (pending / expired) idea stays suppressed.",
        Risk.DOWN,
        field="dedupe_proposed_cooldown_sessions",
        unit="sessions",
        min=0,
        max=60,
        hard_ceiling=0,
        ref="D33",
    ),
    _s(
        "dedupe.rejected_cooldown",
        Group.ENTRIES,
        _I,
        "Sessions an owner-rejected idea stays suppressed.",
        Risk.DOWN,
        field="dedupe_rejected_cooldown_sessions",
        unit="sessions",
        min=0,
        max=60,
        hard_ceiling=0,
        ref="D33",
    ),
    _s(
        "dedupe.reprice_move_pct",
        Group.ENTRIES,
        _F,
        "Spot move (fraction) since the last idea that re-admits a suppressed one.",
        Risk.DOWN,
        field="dedupe_reprice_move_pct",
        min=0.0,
        max=1.0,
        hard_ceiling=0.0,
        ref="D33",
    ),
    _s(
        "dedupe.missed_retry_after",
        Group.ENTRIES,
        _I,
        "Minutes a missed open (no fill) waits before its same-day retry.",
        Risk.DOWN,
        field="dedupe_missed_retry_after_minutes",
        unit="m",
        min=5,
        max=240,
        hard_ceiling=5,
        ref="E24.2/D101",
    ),
    _s(
        "dedupe.missed_retry_max",
        Group.ENTRIES,
        _I,
        "Same-day retries of a missed open (0 = off, no retries).",
        Risk.UP,
        field="dedupe_missed_retry_max",
        min=0,
        max=3,
        hard_ceiling=3,
        ref="E24.2/D101",
    ),
    _s(
        "portfolio.sector_max_pct",
        Group.RISK,
        _F,
        "Sector share of open max loss that flags over_concentrated_sector.",
        Risk.UP,
        field="portfolio_sector_max_pct",
        min=0.05,
        max=1.0,
        hard_ceiling=1.0,
        ref="D33",
    ),
    _s(
        "portfolio.stance_max_pct",
        Group.RISK,
        _F,
        "Stance share of open max loss that flags stance_skew.",
        Risk.UP,
        field="portfolio_stance_max_pct",
        min=0.05,
        max=1.0,
        hard_ceiling=1.0,
        ref="D33",
    ),
    _s(
        "portfolio.expiry_max_pct",
        Group.RISK,
        _F,
        "Expiry-bucket share of open max loss that flags expiry_cluster.",
        Risk.UP,
        field="portfolio_expiry_max_pct",
        min=0.05,
        max=1.0,
        hard_ceiling=1.0,
        ref="D33",
    ),
    _s(
        "portfolio.greek_near_cap_pct",
        Group.RISK,
        _F,
        "|$delta| / |beta $delta| / |vega| cap usage that flags *_near_cap.",
        Risk.UP,
        field="portfolio_greek_near_cap_pct",
        min=0.05,
        max=1.0,
        hard_ceiling=1.0,
        ref="D33/D62",
    ),
    _s(
        "portfolio.context_max_positions",
        Group.ENTRIES,
        _I,
        "Open positions rendered in full for Research (largest first).",
        Risk.NONE,
        field="portfolio_context_max_positions",
        min=1,
        max=50,
        ref="D33",
    ),
    _s(
        "no_trade.vix_max",
        Group.ENTRIES,
        _F,
        "VIX at or above this blocks new opens (market_unclear); exits unaffected.",
        Risk.UP,
        field="no_trade_vix_max",
        min=5.0,
        max=200.0,
        hard_ceiling=200.0,
        ref="D33",
    ),
    _s(
        "no_trade.on_backwardation",
        Group.ENTRIES,
        _B,
        "VIX term structure in backwardation blocks new opens.",
        Risk.FALSE,
        field="no_trade_on_backwardation",
        ref="D33",
    ),
    _s(
        "no_trade.transitional_min_confidence",
        Group.ENTRIES,
        _F,
        "Legacy path (entries without run_length / margin_z): SPY regime stickiness below this = "
        "transitional regime, no new opens.",
        Risk.DOWN,
        field="no_trade_transitional_min_confidence",
        min=0.0,
        max=1.0,
        hard_ceiling=0.0,
        ref="D33",
    ),
    _s(
        "no_trade.require_vix",
        Group.ENTRIES,
        _B,
        "No VIX reading = no new opens (market_data_missing, fail closed).",
        Risk.FALSE,
        field="no_trade_require_vix",
        ref="D33",
    ),
    # -- regime model (E17.1, D77): context + Research/backtest input, never a gate input
    _s(
        "regime.model",
        Group.ENTRIES,
        ValueType.CHOICE,
        "Per-ticker regime model; v2 = vol-scaled trend z + vol state (default), v1 = old +/-5% "
        "trailing return (rollback switch only).",
        Risk.ANY,
        field="regime_model",
        choices=("v1", "v2"),
        ref="D77",
    ),
    _s(
        "regime.trend_z",
        Group.ENTRIES,
        _F,
        "Regime v2: |z| (20-day return in 60-day sigma units) at or above this = bull / bear.",
        Risk.ANY,
        field="regime_trend_z",
        min=0.25,
        max=3.0,
        ref="D77",
    ),
    _s(
        "regime.vol_scale_window",
        Group.ENTRIES,
        _I,
        "Regime v2: sessions of daily returns behind sigma in the trend z.",
        Risk.ANY,
        field="regime_vol_scale_window",
        unit="d",
        min=20,
        max=250,
        ref="D77",
    ),
    _s(
        "regime.vol_rank_window",
        Group.ENTRIES,
        _I,
        "Regime v2: sessions of the ticker's own rv20 history behind the vol percentile.",
        Risk.ANY,
        field="regime_vol_rank_window",
        unit="d",
        min=60,
        max=504,
        ref="D77",
    ),
    _s(
        "regime.fit_window",
        Group.ENTRIES,
        _I,
        "Regime v2: most recent labels the trend and vol transition matrices are fit on.",
        Risk.ANY,
        field="regime_fit_window",
        unit="d",
        min=20,
        max=1000,
        ref="D77",
    ),
    _s(
        "regime.alpha",
        Group.ENTRIES,
        _F,
        "Regime v2: Laplace pseudo-count per transition-matrix cell.",
        Risk.ANY,
        field="regime_alpha",
        min=0.0,
        max=5.0,
        ref="D77",
    ),
    # D77 (E17.2): the D33 transitional check on SPY confirmation; raising = safer.
    # Shipped off: the defaults (run 1 / margin z 0.0) never block; reference 3 / 0.10.
    _s(
        "regime.guard_min_run",
        Group.ENTRIES,
        _I,
        "SPY trend label held fewer sessions than this = transitional, no new opens. Default 1 = "
        "off (never blocks); reference setting 3.",
        Risk.DOWN,
        field="regime_guard_min_run",
        unit="d",
        min=1,
        max=10,
        hard_ceiling=1,
        ref="D77",
    ),
    _s(
        "regime.guard_min_margin_z",
        Group.ENTRIES,
        _F,
        "SPY trend z closer than this to a bull/bear threshold = transitional, no new opens. "
        "Default 0.0 = off (never blocks); reference setting 0.10.",
        Risk.DOWN,
        field="regime_guard_min_margin_z",
        min=0.0,
        max=1.0,
        hard_ceiling=0.0,
        ref="D77",
    ),
    # -- costs (E6.1a); fees are read-only (broker schedule) --------------------
    Tunable(
        key="slippage_frac",
        group=Group.COSTS,
        type=_F,
        description="Assumed fill: mid ± this × spread (lower = more optimistic Net EV).",
        target=Target.COSTS,
        risk=Risk.DOWN,
        path=("costs", "slippage_frac"),
        min=0.0,
        max=1.0,
        hard_ceiling=0.0,
    ),
    Tunable(
        key="commission",
        group=Group.COSTS,
        type=_F,
        description="Commission per contract assumed by the cost model ($).",
        target=Target.COSTS,
        risk=Risk.DOWN,
        path=("costs", "commission_per_contract"),
        unit="$",
        min=0.0,
        max=5.0,
        hard_ceiling=0.0,
    ),
    # -- approvals ---------------------------------------------------------------
    _s(
        "approval_ttl_seconds",
        Group.APPROVALS,
        _I,
        "How long an approval card stays actionable (gate rule approval_ttl).",
        Risk.UP,
        unit="s",
        min=60,
        max=3600,
        hard_ceiling=3600,
        aliases=("approval_ttl",),
    ),
    # D34: per-env like auto_approve; the env var only sets the paper value.
    _s(
        "auto_exit_defined_risk.paper",
        Group.APPROVALS,
        _B,
        "Fired exits on defined-risk positions skip the Slack approval when ARC_ENV=paper (gate "
        "still applies). Off = every exit needs an approval.",
        Risk.TRUE,
        field="auto_exit_defined_risk",
        env="paper",
        aliases=("auto_exit_defined_risk",),
        ref="D24",
    ),
    _s(
        "auto_exit_defined_risk.live",
        Group.APPROVALS,
        _B,
        "Fired exits on defined-risk positions skip the Slack approval when ARC_ENV=live; turning "
        "it on needs the one-time confirm code.",
        Risk.TRUE,
        field="auto_exit_defined_risk",
        env="live",
        ref="D24",
    ),
    # -- ML shadow scoring (E27.4, D126): context only, never a decision input -----------
    _s(
        "ml.shadow",
        Group.ROUTINES,
        _B,
        "Shadow-score every Quant menu item with the registered M2 model (`ml_scores` context, "
        "journal links, outcome copies). Never a gate, sizing, ranking or prompt input.",
        Risk.NONE,
        field="ml_shadow",
        ref="D126",
    ),
    _s(
        "ml.card_line",
        Group.APPROVALS,
        _B,
        "Display only: the `ML (shadow): p_win · E[R] · p_stop` line on Quant proposal cards.",
        Risk.NONE,
        field="ml_card_line",
        ref="D126",
    ),
)


def _exit_tunables() -> tuple[Tunable, ...]:
    out: list[Tunable] = []
    for kind in EXIT_KINDS:
        credit = kind in _CREDIT_EXIT_KINDS
        base = ("kinds", kind)
        tp_field = "take_profit_pct_of_max_gain" if credit else "take_profit_pct_of_debit"
        tp_desc = "share of max gain" if credit else "multiple of the debit paid"
        out += [
            Tunable(
                key=f"exits.{kind}.take_profit",
                group=Group.EXITS,
                type=_F,
                description=f"{kind}: take profit at this {tp_desc} (higher = held longer).",
                target=Target.EXITS,
                risk=Risk.UP,
                path=(*base, tp_field),
                unit="pct",
                min=0.10 if credit else 0.20,  # E18.1 (D78): debit rollback bounds 0.2-2.0
                max=1.0 if credit else 2.0,
                hard_ceiling=1.0 if credit else 2.0,
                aliases=(f"exits.kinds.{kind}.{tp_field}",),  # E18.1 (D78) rollback name
            ),
            Tunable(
                key=f"exits.{kind}.profit_lock",
                group=Group.EXITS,
                type=ValueType.PROFIT_LOCK,
                description=f"{kind}: profit lock '<arm>:<floor>[:eod]' as fractions "
                f"of the {'max gain' if credit else 'debit'}: once the peak P&L reaches "
                "arm, close when P&L falls to floor; 'none' = off (rollback).",
                target=Target.EXITS,
                risk=Risk.ANY,
                path=(*base, "profit_lock"),
                aliases=(f"exits.kinds.{kind}.profit_lock",),
                ref="D78",
            ),
            Tunable(
                key=f"exits.{kind}.stop_value",
                group=Group.EXITS,
                type=ValueType.FLOAT_OR_NONE,
                description=f"{kind}: stop level in units of the stop basis; 'none' = no stop.",
                target=Target.EXITS,
                risk=Risk.UP,
                path=(*base, "stop", "value"),
                min=0.10,
                max=3.0 if credit else 1.0,
                hard_ceiling=3.0 if credit else 1.0,
            ),
            Tunable(
                key=f"exits.{kind}.stop_basis",
                group=Group.EXITS,
                type=ValueType.CHOICE,
                description=f"{kind}: what the stop value multiplies.",
                target=Target.EXITS,
                risk=Risk.ANY,
                path=(*base, "stop", "basis"),
                choices=("pct_max_loss", "credit_multiple") if credit else ("pct_debit",),
            ),
            Tunable(
                key=f"exits.{kind}.stop_eval",
                group=Group.EXITS,
                type=ValueType.CHOICE,
                description=f"{kind}: evaluate the stop on end-of-day marks or intraday.",
                target=Target.EXITS,
                risk=Risk.ORDER,
                path=(*base, "stop_eod_only"),
                choices=("intraday", "eod"),  # eod (relaxed, D23) is the riskier side
            ),
            Tunable(
                key=f"exits.{kind}.close_at_dte",
                group=Group.EXITS,
                type=_I,
                description=f"{kind}: close once DTE <= this (lower = held closer to expiry).",
                target=Target.EXITS,
                risk=Risk.DOWN,
                path=(*base, "close_at_dte"),
                unit="d",
                min=0,
                max=60,
                hard_ceiling=0,
            ),
            Tunable(
                key=f"exits.{kind}.time_targets",
                group=Group.EXITS,
                type=ValueType.TARGETS,
                description=f"{kind}: time-adjusted take-profit '<dte>:<pct>,...'; 'none' clears.",
                target=Target.EXITS,
                risk=Risk.ANY,
                path=(*base, "time_adjusted_targets"),
                max_items=6,
                ref="D19",
            ),
        ]
    return tuple(out)


# D31 / D36: the trading loop's knobs live under `loop:` in routines.yaml (not per
# job), so they get plain-path tunables. Durations are minutes in the registry and
# `"<n>m"` strings in the file (write_raw / read_raw convert).
_LOOP_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="loop.max_idle",
        group=Group.ROUTINES,
        type=_I,
        description="Minutes of unchanged inputs after which the loop runs the LLM steps again "
        "anyway (a higher value = fewer full runs).",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("loop", "max_idle"),
        unit="m",
        min=5,
        max=240,
        hard_ceiling=240,
        ref="D31",
    ),
    Tunable(
        key="loop.max_idle_with_free_slots",
        group=Group.ROUTINES,
        type=_I,
        description="With a free slot in any sleeve and a sleeve with no opens today, an unchanged "
        "loop still runs in full after this many minutes (else max_idle).",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("loop", "max_idle_with_free_slots"),
        unit="m",
        min=5,
        max=240,
        hard_ceiling=240,
        ref="E22.3/D97",
    ),
    Tunable(
        key="loop.max_runtime",
        group=Group.ROUTINES,
        type=_I,
        description="Minutes a loop chain may run before later steps are skipped (must stay under "
        "the 10-min slot; default 7m, ceiling 8m).",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("loop", "max_runtime"),
        unit="m",
        min=1,
        max=8,
        hard_ceiling=8,
        ref="D31/D61",
    ),
    Tunable(
        key="loop.pnl_bucket_pct",
        group=Group.ROUTINES,
        type=_F,
        description="Day P&L step (% of equity) that counts as a change for the no-change digest.",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("loop", "pnl_bucket_pct"),
        unit="%",
        min=0.05,
        max=10,
        hard_ceiling=10,
        ref="D31",
    ),
    Tunable(
        key="loop.post_hold_roots",
        group=Group.ROUTINES,
        type=_B,
        description="Post a HOLD root line for skipped loop slots too.",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("loop", "post_hold_roots"),
        ref="D36",
    ),
    Tunable(
        key="loop.slack_layout",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="One root line per loop slot in #arc-investor (root_per_loop) or everything in "
        "the day thread (day_thread, the rollback).",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("loop", "slack_layout"),
        choices=("root_per_loop", "day_thread"),
        ref="D36",
    ),
    # E4.8a (D46/D44): Finnhub facts in the Scalp/Research prompts. D85: shipped on
    # without an experiment (XP-2 draft retired); off = rollback.
    Tunable(
        key="personas.finnhub_context",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Show the Finnhub per-ticker facts (earnings surprises, insider, analyst recs, "
        "fundamentals) to the Scalp and Research. Default on; off = rollback.",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("finnhub_context", "enabled"),
        choices=("off", "on"),
        aliases=("routines.personas.finnhub_context", "finnhub_context"),
        ref="E4.8a/D85",
    ),
    # E14.3 (D60/D44): Alpaca movers + most-actives as a "Tape movers" block in the
    # Scalp prompt. Context only; default off (D86: an Analyst idea-seed lead, not a draft XP).
    Tunable(
        key="personas.scalp_movers_context",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Show the Scalp a 'Tape movers' block (Alpaca movers + most-actives, only "
        "active-list names and names a story mentions, at most 10 lines). Context only, never a "
        "discovery input. Needs the market_movers job: set routines.market_movers.enabled on "
        "first.",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("scalp_movers_context", "enabled"),
        choices=("off", "on"),
        aliases=("routines.personas.scalp_movers_context", "scalp_movers_context"),
        ref="E14.3",
    ),
    # E12.5 (D51/D44): Research diversification. strict = the E5.9 behaviour; relaxed
    # lets two same-industry names rank and loosens the drops. D85: relaxed is the
    # shipped default without an experiment (XP-3 draft retired); strict = rollback.
    Tunable(
        key="personas.director_diversification",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="How strictly Research diversifies. strict = the original concentration drops; "
        "relaxed = two names per industry may rank, adds_concentration drops only on a flagged "
        "sector once the industry holds director_diversification.max_names_per_industry names, "
        "looser flag thresholds. Default relaxed.",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("director_diversification", "mode"),
        choices=("strict", "relaxed"),
        aliases=("routines.personas.director_diversification", "director_diversification"),
        ref="E12.5/E5.9/D85",
    ),
    # E14.5 (D60/D44): Reddit mention velocity in the Scout's retail-buzz section.
    # Strategy lane (a Scout prompt change): default off.
    Tunable(
        key="personas.scout_buzz_velocity",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Show each Reddit name's code-computed mention velocity ((m + k) / (m24 + k)) "
        "and a 'Fastest risers' line in the Scout's retail-buzz section. Context only; the "
        "trending tier is unchanged.",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("scout_buzz_velocity", "enabled"),
        choices=("off", "on"),
        aliases=("routines.personas.scout_buzz_velocity", "scout_buzz_velocity"),
        ref="E14.5",
    ),
    # E14.6 (D60/D44): Stocktwits per-ticker sentiment in the Scout and Research
    # prompts. Strategy (a prompt change): default off (D86: an Analyst idea-seed lead).
    Tunable(
        key="personas.retail_sentiment_context",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Add the code-computed Stocktwits bull/bear ratio (user-tagged messages, min 5 "
        "tagged) as a 'Retail sentiment' block in the Scout prompt and one fact per Research pool "
        "line. Context only; never a gate or ranking input. Needs the retail_sentiment job: set "
        "routines.retail_sentiment.enabled on first.",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("retail_sentiment_context", "enabled"),
        choices=("off", "on"),
        aliases=("routines.personas.retail_sentiment_context", "retail_sentiment_context"),
        ref="E14.6",
    ),
    # E16.2 (D76/D78): the code-rendered `tech …` segment on Research's regime lines.
    # D78 ships it on without an experiment; `off` is the rollback switch only
    # (Research prompt byte-identical to before E16.2).
    Tunable(
        key="personas.research_technicals",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Show Research one code-computed 'tech …' segment per regime line (RSI14, ATR "
        "stretch vs SMA20, 50>200, 20-day high distance, RS vs SPY, squeeze, prior-day range, "
        "implied/ATR move). Context only; never a gate input. off = rollback (prompt without it).",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("research_technicals", "enabled"),
        choices=("off", "on"),
        aliases=("routines.personas.research_technicals", "research_technicals"),
        ref="E16.2",
    ),
    # E16.3 (D76/D78): the anti-chase entry filter. D78 ships it on without an
    # experiment; `off` is the rollback switch only (pipeline as before E16.3).
    # Choices listed safest -> riskiest: the filter off lets stretched entries through.
    Tunable(
        key="personas.anti_chase",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Drop a bullish/bearish long-premium idea before Quant when its move is "
        "already stretched (anti_chase.* thresholds; journaled stretched_entry). Deterministic, "
        "never a gate input. off = rollback (pipeline without it).",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("anti_chase", "enabled"),
        choices=("on", "off"),
        aliases=("routines.personas.anti_chase", "anti_chase"),
        ref="E16.3",
    ),
    # E16.4 (D76/D44): the code-rendered `Market health (…)` line for Research.
    # D83: ships on without an experiment (owner); off = rollback, prompt byte-identical.
    Tunable(
        key="personas.market_health_context",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Add one code-rendered 'Market health' line to Research's market block (VIX vs "
        "50d + 1y percentile, VVIX, put/call 5d percentile, active-list breadth). Context only; "
        "never a gate input. off = prompt unchanged.",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("market_health_context", "enabled"),
        choices=("off", "on"),
        aliases=("routines.personas.market_health_context", "market_health_context"),
        ref="E16.4",
    ),
)

# E8.2a: ops-alert thresholds under `monitoring:` in routines.yaml. They only shape
# #project-arc alerts (never trading), so most apply immediately; making an alert
# quieter (lower coverage bar, more slow ticks tolerated) needs a confirm.
_MONITORING_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="monitoring.per_slot_min_interval",
        group=Group.ROUTINES,
        type=_I,
        description="Jobs whose slots are at least this many minutes apart get one missed-window "
        "alert per slot; faster jobs get one slot-coverage alert per job (5 = every job per slot, "
        "the old behaviour).",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("monitoring", "per_slot_min_interval"),
        unit="m",
        min=5,
        max=1440,
        ref="E8.2a",
    ),
    Tunable(
        key="monitoring.coverage_window",
        group=Group.ROUTINES,
        type=_I,
        description="Rolling window (minutes) for slot coverage and slow ticks.",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("monitoring", "coverage_window"),
        unit="m",
        min=15,
        max=240,
        ref="E8.2a",
    ),
    Tunable(
        key="monitoring.coverage_min",
        group=Group.ROUTINES,
        type=_F,
        description="A fast job alerts when it ran fewer than this share of its slots in the "
        "coverage window.",
        target=Target.ROUTINES,
        risk=Risk.DOWN,
        path=("monitoring", "coverage_min"),
        unit="pct",
        min=0.1,
        max=1.0,
        hard_ceiling=0.1,
        ref="E8.2a",
    ),
    Tunable(
        key="monitoring.tick_slow_count",
        group=Group.ROUTINES,
        type=_I,
        description="Slow ticks in the coverage window that open a tick_slow alert.",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("monitoring", "tick_slow_count"),
        min=1,
        max=20,
        hard_ceiling=20,
        ref="E8.2a",
    ),
    Tunable(
        key="monitoring.tick_slow_after",
        group=Group.ROUTINES,
        type=_I,
        description="A tick taking longer than this many minutes counts as slow.",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("monitoring", "tick_slow_after"),
        unit="m",
        min=1,
        max=30,
        hard_ceiling=30,
        ref="E8.2a",
    ),
    Tunable(
        key="monitoring.earnings_stale_after",
        group=Group.ROUTINES,
        type=_I,
        description="coverage:earnings alerts when no earnings-calendar doc was stored for this "
        "many days while the universe has a stock (blackout dates).",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("monitoring", "earnings_stale_after"),
        unit="d",
        min=1,
        max=30,
        hard_ceiling=30,
        ref="E4.1d",
    ),
)

# E8.8b (D48): Arc Tower display knobs under `tower:` in routines.yaml. Display only (the
# tower is read-only and no trading code reads them), so a change applies immediately.
_TOWER_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="tower.overview.activity_hours",
        group=Group.ROUTINES,
        type=_I,
        description="The Overview's Recent Activity shows this many rolling hours.",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("tower", "overview", "activity_hours"),
        unit="h",
        min=1,
        max=168,
        ref="E8.8b",
    ),
    Tunable(
        key="tower.overview.greek_advisory.theta.med_pct",
        group=Group.ROUTINES,
        type=_F,
        description=("Tower-only Med band for Θ $/day, share of equity (info label, no gate)."),
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("tower", "overview", "greek_advisory", "theta", "med_pct"),
        min=0.0001,
        max=1.0,
        ref="D87",
    ),
    Tunable(
        key="tower.overview.greek_advisory.theta.high_pct",
        group=Group.ROUTINES,
        type=_F,
        description=("Tower-only High band for Θ $/day, share of equity (info label, no gate)."),
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("tower", "overview", "greek_advisory", "theta", "high_pct"),
        min=0.0001,
        max=1.0,
        ref="D87",
    ),
    Tunable(
        key="tower.overview.greek_advisory.gamma.med_pct",
        group=Group.ROUTINES,
        type=_F,
        description=(
            "Tower-only Med band for dollar Γ per 1% move, share of equity (info label, no gate)."
        ),
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("tower", "overview", "greek_advisory", "gamma", "med_pct"),
        min=0.0001,
        max=1.0,
        ref="D87",
    ),
    Tunable(
        key="tower.overview.greek_advisory.gamma.high_pct",
        group=Group.ROUTINES,
        type=_F,
        description=(
            "Tower-only High band for dollar Γ per 1% move, share of equity (info label, no gate)."
        ),
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("tower", "overview", "greek_advisory", "gamma", "high_pct"),
        min=0.0001,
        max=1.0,
        ref="D87",
    ),
)


def _category_tunables() -> tuple[Tunable, ...]:
    """D47/D49/D56 (E4.7, E4.9, E13.3): each source category's weight and freshness window.

    Every category has a duration window (D56: options_fast 30m, options_slow 24h).
    """
    from arc.context.categories import SourceCategory

    out: list[Tunable] = []
    for c in SourceCategory:
        out.append(
            Tunable(
                key=f"categories.{c.value}.weight",
                group=Group.ROUTINES,
                type=_F,
                description=f"{c.value} share relative to the other categories (all 1 = "
                "equal; 0 = never read). Sources (or YouTube channels) split it.",
                target=Target.ROUTINES,
                risk=Risk.ANY,
                path=("categories", c.value, "weight"),
                ref="D49",
                min=0,
                max=5,
                hard_ceiling=5,
            )
        )
        out.append(
            Tunable(
                key=f"categories.{c.value}.max_age",
                group=Group.ROUTINES,
                type=_I,
                description=f"{c.value} freshness window (minutes). Older docs are "
                "never stored or read (skipped_stale); older typed context shows as stale.",
                target=Target.ROUTINES,
                risk=Risk.UP,
                path=("categories", c.value, "max_age"),
                ref="D49",
                unit="m",
                min=30,
                max=10_080,
                hard_ceiling=10_080,
            )
        )
    return tuple(out)


# D56 (E13.3, folds E5.14's config half): the `funnel:` block in strategy.yaml. Read
# by the Scout (E13.7), the coverage:scout alert and the Tower funnel report (E13.14).
_FUNNEL_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="funnel.scout.max_discovery",
        group=Group.ROUTINES,
        type=_I,
        description="Most names the Scout may admit to the discovery tier per day.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("funnel", "scout", "max_discovery"),
        min=0,
        max=25,
        hard_ceiling=25,
        ref="D56",
    ),
    Tunable(
        key="funnel.scout.min_discovery_alert",
        group=Group.ROUTINES,
        type=_I,
        description="The coverage:scout ops alert fires when the Scout admits fewer discovery "
        "names than this.",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("funnel", "scout", "min_discovery_alert"),
        min=0,
        max=20,
        ref="D56",
    ),
    Tunable(
        key="funnel.research.max_scout_only_ideas",
        group=Group.ROUTINES,
        type=_I,
        description="Most Scout-only ideas (no Scalp story) Research weighs per loop.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("funnel", "research", "max_scout_only_ideas"),
        min=0,
        max=50,
        hard_ceiling=50,
        ref="D56",
    ),
)

# E13.5 (D56): the `options_slow:` block in routines.yaml (Cboe daily stats + VX curve).
_OPTIONS_SLOW_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="options_slow.vx_flat_band",
        group=Group.ROUTINES,
        type=_F,
        description="The VX futures curve reads 'flat' when the month1 -> month2 slope is within "
        "this many percent (context data only, never a gate input).",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("options_slow", "vx_flat_band"),
        min=0.0,
        max=10.0,
        ref="E13.5",
    ),
)

# E16.1 (D76): the `iv_backfill:` block (pre-market IV-history top-up, D81; context data only).
_IV_BACKFILL_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="iv_backfill.max_tickers_per_run",
        group=Group.ROUTINES,
        type=_I,
        description="Most names short of IV rank history that one pre-market iv.backfill run fills "
        "(open underlyings first, then the active list).",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("iv_backfill", "max_tickers_per_run"),
        min=1,
        max=60,
        hard_ceiling=60,
        ref="E16.1",
    ),
    Tunable(
        key="iv_backfill.max_runtime_s",
        group=Group.ROUTINES,
        type=_I,
        description="Seconds after which iv.backfill starts no new ticker (the next run resumes); "
        "bounds its share of the Alpaca data budget.",
        target=Target.ROUTINES,
        risk=Risk.UP,
        path=("iv_backfill", "max_runtime_s"),
        unit="s",
        min=60,
        max=3600,
        hard_ceiling=3600,
        ref="E16.1",
    ),
)

# E16.4 (D76): the label thresholds, `market_health_context.thresholds` in strategy.yaml
# (E20.3; keys keep the `market_health.` prefix). They only label a context line
# (never a gate or pipeline input), so no direction is riskier.
_MARKET_HEALTH_TUNABLES: tuple[Tunable, ...] = tuple(
    Tunable(
        key=f"market_health.{name}",
        group=Group.ROUTINES,
        type=typ,
        description=desc[0].upper() + desc[1:],
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("market_health_context", "thresholds", name),
        ref="E16.4",
        min=lo,
        max=hi,
    )
    for name, typ, lo, hi, desc in (
        (
            "vix_stretched_ratio",
            _F,
            1.05,
            3.0,
            "label vix_stretched_high when VIX >= this x its 50-day mean (labels only).",
        ),
        (
            "vix_stretched_pct",
            _F,
            0.5,
            1.0,
            "label vix_stretched_high when VIX's 1y percentile >= this (labels only).",
        ),
        (
            "vix_compressed_pct",
            _F,
            0.0,
            0.5,
            "label vix_compressed when VIX's 1y percentile <= this (labels only).",
        ),
        (
            "pc_fear_pct",
            _F,
            0.5,
            1.0,
            "label pc_extreme_fear when the equity put/call 5d mean's 1y percentile >= this.",
        ),
        (
            "pc_greed_pct",
            _F,
            0.0,
            0.5,
            "label pc_extreme_greed when the equity put/call 5d mean's 1y percentile <= this.",
        ),
        (
            "breadth_weak",
            _F,
            0.0,
            1.0,
            "label breadth_weak when the active list's share above SMA50 is below this.",
        ),
        (
            "breadth_strong",
            _F,
            0.0,
            1.0,
            "label breadth_strong when the active list's share above SMA50 is above this.",
        ),
        (
            "max_lag_sessions",
            _I,
            0,
            10,
            "an input whose last value is more sessions old "
            "than this is stale (its fields None, named in missing).",
        ),
    )
)

# E16.3 (D76/D78): the `anti_chase:` thresholds in strategy.yaml (a higher stretch/RSI bar, a lower
# oversold bar or a tighter 20-day-extreme band drops fewer entries: riskier).
_ANTI_CHASE_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="anti_chase.combine",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="all = stretch AND RSI; any = stretch OR (RSI and near the 20-day extreme) "
        "(the original card rule, drops more).",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("anti_chase", "combine"),
        choices=("any", "all"),
        ref="E16.3/D78/D76",
    ),
    Tunable(
        key="anti_chase.max_stretch_atr",
        group=Group.ROUTINES,
        type=_F,
        description="(close - SMA20) / ATR14 at or above which a bullish idea is stretched (bears "
        "mirror).",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("anti_chase", "max_stretch_atr"),
        unit="ATR",
        min=1.0,
        max=5.0,
        hard_ceiling=5.0,
        ref="E16.3",
    ),
    Tunable(
        key="anti_chase.rsi_overbought",
        group=Group.ROUTINES,
        type=_F,
        description="RSI14 at or above which a bullish idea counts as overbought.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("anti_chase", "rsi_overbought"),
        min=60.0,
        max=95.0,
        hard_ceiling=95.0,
        ref="E16.3",
    ),
    Tunable(
        key="anti_chase.rsi_oversold",
        group=Group.ROUTINES,
        type=_F,
        description="RSI14 at or below which a bearish idea counts as oversold.",
        target=Target.STRATEGY,
        risk=Risk.DOWN,
        path=("anti_chase", "rsi_oversold"),
        min=5.0,
        max=40.0,
        hard_ceiling=5.0,
        ref="E16.3",
    ),
    Tunable(
        key="anti_chase.max_dist_high20_atr",
        group=Group.ROUTINES,
        type=_F,
        description="With combine any: within this many ATR of the 20-day high (bears: low) counts "
        "as near the extreme.",
        target=Target.STRATEGY,
        risk=Risk.DOWN,
        path=("anti_chase", "max_dist_high20_atr"),
        unit="ATR",
        min=0.0,
        max=2.0,
        ref="E16.3",
    ),
    Tunable(
        key="anti_chase.vwap",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Also drop when (spot - session VWAP) / ATR14 >= "
        "anti_chase.max_vwap_stretch_atr (one 5-min bars request per directional idea, shared "
        "Alpaca data budget). off = daily rule only.",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("anti_chase", "vwap"),
        choices=("on", "off"),
        ref="E16.3",
    ),
    Tunable(
        key="anti_chase.max_vwap_stretch_atr",
        group=Group.ROUTINES,
        type=_F,
        description="VWAP stretch in ATR14 at or above which a bullish idea is stretched (bears "
        "mirror); used only with anti_chase.vwap on.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("anti_chase", "max_vwap_stretch_atr"),
        unit="ATR",
        min=0.25,
        max=3.0,
        hard_ceiling=3.0,
        ref="E16.3",
    ),
)

# E13.6 (D56): source-job options that are runtime-tunable (plain YAML paths under a
# `sources:` job; read and written as is, not as a cadence).
_SOURCE_OPTION_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("sources", "options_fast", "max_tickers"),
    }
)
_OPTIONS_FAST_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="sources.options_fast.max_tickers",
        group=Group.ROUTINES,
        type=_I,
        description="Most tickers (active list, then open underlyings) whose Cboe delayed chain "
        "the 30-min options tape snapshots (one request each).",
        target=Target.ROUTINES,
        risk=Risk.NONE,
        path=("sources", "options_fast", "max_tickers"),
        min=1,
        max=60,
        hard_ceiling=60,
        ref="E13.6",
    ),
    # E14.5 (D60/D44): the trending ranker's Reddit scoring. Strategy (a selection
    # change): rank_gain is the default (D86: velocity is an Analyst idea-seed lead).
    # E20.4 (D85): universe.yaml `trending.scoring` (was the universe.trending job option).
    Tunable(
        key="universe.trending.scoring",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="How the trending tier scores Reddit: mentions plus the 24 h rank gain "
        "(rank_gain) or plus the mention velocity (m + k) / (m24 + k) (velocity).",
        target=Target.UNIVERSE,
        risk=Risk.ORDER,
        path=("trending", "scoring"),
        choices=("rank_gain", "velocity"),
        aliases=(
            "routines.universe.trending.scoring",
            "sources.universe.trending.scoring",
            "routines.sources.universe.trending.scoring",
        ),
        ref="E14.5",
    ),
)


# D64 (E14.7): the `carryover:` block in universe.yaml (E20.4; was routines.yaml
# `universe: carryover:`; discovery + trending two-run merge). On by default (owner
# decision, not an experiment).
_CARRYOVER_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="universe.carryover.enabled",
        group=Group.UNIVERSE,
        type=_B,
        description="Discovery + trending entries merge the previous run's names (previous "
        "trading session, 0.6 x today + 0.4 x previous). Off = each run's list only.",
        target=Target.UNIVERSE,
        risk=Risk.TRUE,
        path=("carryover", "enabled"),
        aliases=("routines.universe.carryover.enabled", "carryover.enabled"),
        ref="D64",
    ),
    Tunable(
        key="universe.carryover.window_h",
        group=Group.UNIVERSE,
        type=_I,
        description="The previous run is merged only when written this many hours before the new "
        "run (strict clock hours; Monday's run has no previous run at 48). Used only when "
        "window_sessions is 0 (off).",
        target=Target.UNIVERSE,
        risk=Risk.UP,
        unit="h",
        path=("carryover", "window_h"),
        min=24,
        max=96,
        hard_ceiling=96,
        aliases=("routines.universe.carryover.window_h", "carryover.window_h"),
        ref="D64",
    ),
    Tunable(
        key="universe.carryover.window_sessions",
        group=Group.UNIVERSE,
        type=_I,
        description="The previous run is merged only when written in the last this many trading "
        "sessions (1 = the previous session, so Monday merges Friday). 0 = off: the clock-hour "
        "window_h rule.",
        target=Target.UNIVERSE,
        risk=Risk.UP,
        path=("carryover", "window_sessions"),
        min=0,
        max=3,
        hard_ceiling=3,
        aliases=("carryover.window_sessions",),
        ref="D138",
    ),
    Tunable(
        key="universe.carryover.w_today",
        group=Group.UNIVERSE,
        type=_F,
        description="Weight of this run's score in the combined score (the previous run gets 1 - "
        "w_today).",
        target=Target.UNIVERSE,
        risk=Risk.DOWN,
        path=("carryover", "w_today"),
        min=0.5,
        max=1.0,
        hard_ceiling=0.5,
        aliases=("routines.universe.carryover.w_today", "carryover.w_today"),
        ref="D64",
    ),
)


def _exp(key: str, desc: str, risk: Risk, path: tuple[str, ...], **kw: Any) -> Tunable:
    """A ``config/experiments.yaml`` default (E10.1, D44): copied into new specs only."""
    return Tunable(
        key=f"experiments.{key}",
        group=Group.EXPERIMENTS,
        type=kw.pop("type", _F),
        description=f"Forward experiments: {desc} Default for new specs; a registered "
        "(hash-locked) experiment keeps the value it was registered with.",
        target=Target.EXPERIMENTS,
        risk=risk,
        path=("experiments", "defaults", *path),
        ref="D44",
        **kw,
    )


# E10.1 (D44): forward A/B experiment defaults. Riskier = a verdict on less evidence
# (higher alpha, lower power, fewer sessions).
_EXPERIMENT_TUNABLES: tuple[Tunable, ...] = (
    _exp(
        "alpha",
        "two-sided significance level of the always-valid (mSPRT) CI.",
        Risk.UP,
        ("alpha",),
        min=0.001,
        max=0.2,
        hard_ceiling=0.2,
    ),
    _exp(
        "power",
        "power the MDE is sized for.",
        Risk.DOWN,
        ("power",),
        min=0.5,
        max=0.99,
        hard_ceiling=0.5,
    ),
    _exp(
        "min_sessions",
        "no win/futility verdict before this many paired sessions.",
        Risk.DOWN,
        ("min_sessions",),
        type=_I,
        min=5,
        max=250,
        hard_ceiling=5,
    ),
    _exp(
        "max_sessions",
        "futility stop after this many paired sessions.",
        Risk.ANY,
        ("max_sessions",),
        type=_I,
        min=5,
        max=250,
    ),
    _exp(
        "aa_sessions",
        "length of an A/A run (sessions) that measures sigma and the MDE.",
        Risk.DOWN,
        ("aa_sessions",),
        type=_I,
        min=5,
        max=60,
        hard_ceiling=5,
    ),
    # E10.3: how the daily evaluation computes its numbers (not copied into specs).
    Tunable(
        key="experiments.stats.sigma_upper_q",
        group=Group.EXPERIMENTS,
        type=_F,
        description="Experiment evaluation: with no A/A sigma on record, the running sd of the "
        "daily difference is inflated to its (1 - q) upper chi-square bound (larger q = narrower "
        "CI).",
        target=Target.EXPERIMENTS,
        risk=Risk.UP,
        path=("experiments", "stats", "sigma_upper_q"),
        min=0.01,
        max=0.25,
        hard_ceiling=0.25,
        ref="D44",
    ),
    Tunable(
        key="experiments.stats.bootstrap_resamples",
        group=Group.EXPERIMENTS,
        type=_I,
        description="Experiment evaluation: paired bootstrap resamples for the Sortino "
        "non-inferiority CI (seeded, deterministic).",
        target=Target.EXPERIMENTS,
        risk=Risk.DOWN,
        path=("experiments", "stats", "bootstrap_resamples"),
        min=200,
        max=20000,
        hard_ceiling=200,
        ref="D44",
    ),
    # D119 (E25.7): the HAC long-run sigma of the primary (a spec's own hac_lag wins).
    Tunable(
        key="experiments.stats.hac_lag",
        group=Group.EXPERIMENTS,
        type=_I,
        description="Experiment evaluation: Newey-West/Bartlett lag (sessions) of the long-run "
        "sigma for specs without `analysis` (descriptive) and the 2L+2 small-n rule.",
        target=Target.EXPERIMENTS,
        risk=Risk.ANY,
        path=("experiments", "stats", "hac_lag"),
        min=1,
        max=20,
        ref="D119",
    ),
    Tunable(
        key="experiments.stats.hac_max_factor",
        group=Group.EXPERIMENTS,
        type=_F,
        description="Experiment evaluation: long-run variance factor used below 2L+2 sessions when "
        "no A/A factor is on record (lower = narrower early CI).",
        target=Target.EXPERIMENTS,
        risk=Risk.DOWN,
        path=("experiments", "stats", "hac_max_factor"),
        min=1.0,
        max=20.0,
        hard_ceiling=1.0,
        ref="D119",
    ),
)


def _runner(key: str, desc: str, risk: Risk, **kw: Any) -> Tunable:
    """``experiments.runner.*`` (E10.2, D44): how arms pair with control's loop.

    The arm list itself (keys, store, spec arm), ``arm_jobs`` and ``arm_personas``
    (E13.12: which personas an arm runs itself) are experiment topology, never
    tunable: an arm's broker keys, store or persona set must not change from Slack.
    """
    return Tunable(
        key=f"experiments.runner.{key}",
        group=Group.EXPERIMENTS,
        type=kw.pop("type", _I),
        description=f"Experiment arm runner: {desc}",
        target=Target.EXPERIMENTS,
        risk=risk,
        path=("experiments", "runner", key),
        ref="D44",
        **kw,
    )


_EXPERIMENT_TUNABLES += (
    _runner(
        "enabled",
        "run the configured arms paired with control's trading loop while an experiment "
        "is running (off = the arms stop trading; control is unaffected).",
        Risk.TRUE,
        type=_B,
    ),
    _runner(
        "max_lag_seconds",
        "skip pairing a control loop chain older than this (its market inputs are stale).",
        Risk.UP,
        unit="s",
        min=30,
        max=1800,
        hard_ceiling=1800,
    ),
    _runner(
        "tape_keep_days",
        "days of the control loop's recorded market reads kept for pairing and audit.",
        Risk.NONE,
        min=1,
        max=30,
    ),
    # D69 (E15.1): multi-arm capacity. account_mode is topology (never tunable).
    _runner(
        "max_parallel_arms",
        "experiment arms registered or running at once, across every experiment "
        "(each arm is one more loop, LLM chain and order stream).",
        Risk.UP,
        min=1,
        max=16,
        hard_ceiling=16,
    ),
    _runner(
        "shared_capacity_frac",
        "shared account mode: the arms' virtual t0 equity on one paper account must fit "
        "in broker equity times this when an experiment starts.",
        Risk.UP,
        type=_F,
        min=0.1,
        max=1.0,
        hard_ceiling=1.0,
    ),
)


# E23.0 (D98): levels on regime technicals (strategy.yaml `volume_profile:` / `oi_walls:`).
# Context only, never a gate input: no risk direction. Shipped on (D86); off = rollback.
_LEVELS_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="volume_profile.enabled",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="The pre-market 20-session SIP volume profile (POC, value area, HVNs, vp_pos) "
        "on regime technicals and Research's tech segment. Context only. off = rollback (nothing "
        "computed, prompt as before).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("volume_profile", "enabled"),
        choices=("on", "off"),
        ref="E23.0",
    ),
    Tunable(
        key="volume_profile.sessions",
        group=Group.ROUTINES,
        type=_I,
        description="Completed sessions in the composite volume profile.",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("volume_profile", "sessions"),
        min=5,
        max=60,
        ref="E23.0",
    ),
    Tunable(
        key="volume_profile.bar",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Intraday bar of the volume profile (regular hours only).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("volume_profile", "bar"),
        choices=("5Min", "15Min", "1Hour"),
        ref="E23.0",
    ),
    Tunable(
        key="volume_profile.value_area",
        group=Group.ROUTINES,
        type=_F,
        description="Share of the profile's volume inside the value area.",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("volume_profile", "value_area"),
        min=0.5,
        max=0.95,
        ref="E23.0",
    ),
    Tunable(
        key="volume_profile.bin_atr",
        group=Group.ROUTINES,
        type=_F,
        description="Profile bin width in ATR14 units (floor $0.01).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("volume_profile", "bin_atr"),
        unit="ATR",
        min=0.01,
        max=1.0,
        ref="E23.0",
    ),
    Tunable(
        key="volume_profile.hvn_min_share",
        group=Group.ROUTINES,
        type=_F,
        description="Smallest smoothed volume share of a high-volume node.",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("volume_profile", "hvn_min_share"),
        min=0.005,
        max=0.5,
        ref="E23.0",
    ),
    Tunable(
        key="oi_walls.enabled",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Options OI walls (max call OI above / put OI below spot, swing-sleeve "
        "expiries) on regime technicals and Research's tech segment. Context only. off = rollback "
        "(no chain call, prompt as before).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("oi_walls", "enabled"),
        choices=("on", "off"),
        ref="E23.0",
    ),
    Tunable(
        key="oi_walls.min_oi",
        group=Group.ROUTINES,
        type=_I,
        description="A strike whose summed open interest is below this is never a wall.",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("oi_walls", "min_oi"),
        min=0,
        max=100_000,
        ref="E23.0",
    ),
)

# E23.1 (D98): the range-edge entry filter (strategy.yaml `range_edges:`). Shipped on
# (D86); off = rollback. A higher bull bar, a lower bear bar or a wider minimum range
# keeps more mid-range entries: riskier.
_RANGE_EDGES_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="personas.range_edges",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="In a sideways regime, drop a bullish/bearish long-premium idea that starts "
        "mid-range (bullish kept near the range bottom, bearish near the top; range_edges.* "
        "thresholds; journaled mid_range_entry). Deterministic, never a gate input. off = rollback "
        "(pipeline without it).",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("range_edges", "enabled"),
        choices=("on", "off"),
        aliases=("range_edges",),
        ref="E23.1",
    ),
    Tunable(
        key="range_edges.levels",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="The range the position is read in: value_area = the volume profile VAL..VAH "
        "(vp_pos; falls back to high_low when missing), high_low = the 20-session low..high "
        "(range_pos_20d).",
        target=Target.STRATEGY,
        risk=Risk.ANY,
        path=("range_edges", "levels"),
        choices=("value_area", "high_low"),
        ref="E23.1/E23.0",
    ),
    Tunable(
        key="range_edges.bull_max_pos",
        group=Group.ROUTINES,
        type=_F,
        description="A bullish idea is kept only at or below this position in its range (0 = the "
        "low edge).",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("range_edges", "bull_max_pos"),
        min=0.1,
        max=0.5,
        hard_ceiling=0.5,
        ref="E23.1",
    ),
    Tunable(
        key="range_edges.bear_min_pos",
        group=Group.ROUTINES,
        type=_F,
        description="A bearish idea is kept only at or above this position in its range (1 = the "
        "high edge).",
        target=Target.STRATEGY,
        risk=Risk.DOWN,
        path=("range_edges", "bear_min_pos"),
        min=0.5,
        max=0.9,
        hard_ceiling=0.5,
        ref="E23.1",
    ),
    Tunable(
        key="range_edges.min_range_atr",
        group=Group.ROUTINES,
        type=_F,
        description="A range narrower than this many ATR14 is noise: the rule is skipped and the "
        "idea kept.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("range_edges", "min_range_atr"),
        unit="ATR",
        min=0.5,
        max=5.0,
        hard_ceiling=5.0,
        ref="E23.1",
    ),
)

# E23.2 (D98): the pullback watch for anti-chase drops (strategy.yaml `pullback_watch:`).
# Shipped on (D86); off = rollback. A longer watch, a looser re-arm bar or a deeper
# invalidation line re-surfaces more chased ideas: riskier.
_PULLBACK_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="personas.pullback_watch",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Keep each stretched_entry drop on watch and re-surface it to Research (one "
        "code-built line) once price pulls back to its level (pullback_watch.* thresholds); "
        "anti-chase and range edges still apply. Deterministic, never a gate input. off = rollback "
        "(no writes, prompt as before).",
        target=Target.STRATEGY,
        risk=Risk.ORDER,
        path=("pullback_watch", "enabled"),
        choices=("on", "off"),
        aliases=("pullback_watch",),
        ref="E23.2",
    ),
    Tunable(
        key="pullback_watch.target",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="What 'pulled back' means: value = within rearm_level_atr of the nearest "
        "volume-profile support (POC/VAH/HVN; bears mirror; SMA20 when missing), sma20 = SMA20 "
        "stretch <= rearm_stretch_atr.",
        target=Target.STRATEGY,
        risk=Risk.ANY,
        path=("pullback_watch", "target"),
        choices=("value", "sma20"),
        ref="E23.2",
    ),
    Tunable(
        key="pullback_watch.ttl_sessions",
        group=Group.ROUTINES,
        type=_I,
        description="Trading sessions after the drop session a dropped idea is watched.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("pullback_watch", "ttl_sessions"),
        unit="sessions",
        min=1,
        max=5,
        hard_ceiling=5,
        ref="E23.2",
    ),
    Tunable(
        key="pullback_watch.rearm_stretch_atr",
        group=Group.ROUTINES,
        type=_F,
        description="With target sma20: ready when the stance-signed (spot - SMA20) / ATR14 is at "
        "or below this.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("pullback_watch", "rearm_stretch_atr"),
        unit="ATR",
        min=0.0,
        max=2.5,
        hard_ceiling=2.5,
        ref="E23.2",
    ),
    Tunable(
        key="pullback_watch.rearm_level_atr",
        group=Group.ROUTINES,
        type=_F,
        description="With target value: ready when spot is within this many ATR14 of the nearest "
        "support level (or past it).",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("pullback_watch", "rearm_level_atr"),
        unit="ATR",
        min=0.0,
        max=2.0,
        hard_ceiling=2.0,
        ref="E23.2",
    ),
    Tunable(
        key="pullback_watch.rearm_vwap_atr",
        group=Group.ROUTINES,
        type=_F,
        description="With anti_chase.vwap on: also need the stance-signed session VWAP stretch at "
        "or below this.",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("pullback_watch", "rearm_vwap_atr"),
        unit="ATR",
        min=0.0,
        max=1.0,
        hard_ceiling=1.0,
        ref="E23.2",
    ),
    Tunable(
        key="pullback_watch.invalidate_below_sma20_atr",
        group=Group.ROUTINES,
        type=_F,
        description="The stance-signed (spot - SMA20) / ATR14 below this ends the watch (a "
        "pullback that became a reversal is not bought).",
        target=Target.STRATEGY,
        risk=Risk.DOWN,
        path=("pullback_watch", "invalidate_below_sma20_atr"),
        unit="ATR",
        min=-5.0,
        max=0.0,
        hard_ceiling=-5.0,
        ref="E23.2",
    ),
    Tunable(
        key="pullback_watch.max_ready_in_prompt",
        group=Group.ROUTINES,
        type=_I,
        description="Ready pullback lines shown to Research (highest confidence first).",
        target=Target.STRATEGY,
        risk=Risk.UP,
        path=("pullback_watch", "max_ready_in_prompt"),
        min=0,
        max=10,
        hard_ceiling=10,
        ref="E23.2",
    ),
)

# E23.3 (D98): strike vs level context (strategy.yaml `strike_levels:`). Context only
# (no filter, no ranking change, never a gate input): no risk direction.
_STRIKE_LEVELS_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="strike_levels.enabled",
        group=Group.ROUTINES,
        type=ValueType.CHOICE,
        description="Say on each Quant menu item and trade card whether the short strike / "
        "breakeven sits before, at or beyond the first volume-profile / OI-wall level toward it. "
        "Context only. off = rollback (menu and card as before).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("strike_levels", "enabled"),
        choices=("on", "off"),
        aliases=("strike_levels",),
        ref="E23.3",
    ),
)

# E2.6 (D116): liquidity-aware strike / expiry choice (strategy.yaml `scanner.liquidity_rank`).
# Selection inside the unchanged delta bands only: no band, size, cap or gate input moves,
# so no risk direction (applies at once).
_LIQUIDITY_RANK_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="scanner.liquidity_rank.enabled",
        group=Group.ENTRIES,
        type=ValueType.CHOICE,
        description="Pick strikes inside the delta bands by delta fit minus lambda x a liquidity "
        "score (OI, volume, spread; a vertical by its thinner leg) and give the expiry with most "
        "near-spot volume in a sleeve a rank bonus. off = rollback (selection and menus as "
        "before).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("scanner", "liquidity_rank", "enabled"),
        choices=("on", "off"),
        aliases=("liquidity_rank",),
        ref="E2.6",
    ),
    *(
        Tunable(
            key=f"scanner.liquidity_rank.weights.{term}",
            group=Group.ENTRIES,
            type=_F,
            description=f"Weight of the {label} term in the liquidity score "
            "(the three weights are normalised by their sum).",
            target=Target.STRATEGY,
            risk=Risk.NONE,
            path=("scanner", "liquidity_rank", "weights", term),
            ref="E2.6",
            min=0.0,
            max=1.0,
        )
        for term, label in (
            ("oi", "log open interest"),
            ("volume", "log volume"),
            ("spread", "tight spread"),
        )
    ),
    Tunable(
        key="scanner.liquidity_rank.lambda",
        group=Group.ENTRIES,
        type=_F,
        description="How much liquidity score offsets delta fit (fit is in band half-widths); 0 = "
        "delta fit only.",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("scanner", "liquidity_rank", "lambda"),
        min=0.0,
        max=2.0,
        ref="E2.6",
    ),
    Tunable(
        key="scanner.liquidity_rank.expiry_mu",
        group=Group.ENTRIES,
        type=_F,
        description="Scanner rank bonus per unit of an expiry's share of its sleeve's near-spot "
        "volume (reorders only).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("scanner", "liquidity_rank", "expiry_mu"),
        min=0.0,
        max=1.0,
        ref="E2.6",
    ),
)

# E5.16 (D116): the stale-pick cooldown (strategy.yaml `research.stale_pick:`). It only
# narrows the idea pool Research sees (never a gate input): no risk direction.
_STALE_PICK_TUNABLES: tuple[Tunable, ...] = (
    Tunable(
        key="stale_pick_after_loops",
        group=Group.ENTRIES,
        type=_I,
        description="A ticker|stance Research ranked in this many consecutive full loops without a "
        "tradeable structure (sized >= 1 and gate pass) is suppressed (0 = off, prompt unchanged).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("research", "stale_pick", "after_loops"),
        unit="loops",
        min=0,
        max=20,
        hard_ceiling=20,
        aliases=("research.stale_pick.after_loops",),
        ref="E5.16",
    ),
    Tunable(
        key="stale_pick_suppress_loops",
        group=Group.ENTRIES,
        type=_I,
        description="Research runs a stale pick stays out of the idea pool before it is eligible "
        "again (streak reset).",
        target=Target.STRATEGY,
        risk=Risk.NONE,
        path=("research", "stale_pick", "suppress_loops"),
        unit="loops",
        min=1,
        max=40,
        hard_ceiling=40,
        aliases=("research.stale_pick.suppress_loops",),
        ref="E5.16",
    ),
)

REGISTRY: dict[str, Tunable] = {
    t.key: t
    for t in (
        *_STATIC,
        *_exit_tunables(),
        *_LOOP_TUNABLES,
        *_MONITORING_TUNABLES,
        *_TOWER_TUNABLES,
        *_category_tunables(),
        *_FUNNEL_TUNABLES,
        *_OPTIONS_SLOW_TUNABLES,
        *_IV_BACKFILL_TUNABLES,
        *_ANTI_CHASE_TUNABLES,
        *_LEVELS_TUNABLES,
        *_RANGE_EDGES_TUNABLES,
        *_PULLBACK_TUNABLES,
        *_STRIKE_LEVELS_TUNABLES,
        *_LIQUIDITY_RANK_TUNABLES,
        *_STALE_PICK_TUNABLES,
        *_MARKET_HEALTH_TUNABLES,
        *_OPTIONS_FAST_TUNABLES,
        *_CARRYOVER_TUNABLES,
        *_EXPERIMENT_TUNABLES,
    )
}
_ALIASES: dict[str, str] = {a: t.key for t in REGISTRY.values() for a in t.aliases}


def _pattern_tunable(key: str) -> Tunable | None:
    """Keys whose name carries a routine job or a profile (validated by the caller)."""
    m = _ROUTINE_KEY_RE.match(key)
    if m:
        job, attr = m.group("job"), m.group("attr")
        if attr == "enabled":
            return Tunable(
                key=key,
                group=Group.ROUTINES,
                type=_B,
                description=f"Routine {job}: enabled.",
                target=Target.ROUTINES,
                risk=Risk.ANY,
                path=(job, "enabled"),
            )
        return Tunable(
            key=key,
            group=Group.ROUTINES,
            type=ValueType.CADENCE,
            description=f"Routine {job}: cadence ('every 30m 09:30-16:00' or 'at 09:30,12:00').",
            target=Target.ROUTINES,
            risk=Risk.ANY,
            path=(job,),
        )
    m = _PROFILE_KEY_RE.match(key)
    if m:
        name, attr = m.group("name"), m.group("attr")
        return Tunable(
            key=key,
            group=Group.ENTRIES,
            type=_I,
            description=f"Account profile {name}: entry DTE window, {attr[4:]} bound.",
            target=Target.PROFILES,
            risk=Risk.DOWN if attr == "dte_min" else Risk.NONE,
            path=("profiles", name, attr),
            min=7,
            max=120,
            hard_ceiling=7 if attr == "dte_min" else None,
        )
    m = _SLEEVE_KEY_RE.match(key)
    if m:
        name, sleeve, attr = m.group("name"), m.group("sleeve"), m.group("attr")
        path = ("profiles", name, "sleeves", sleeve, attr)
        if attr == "max_positions":
            return Tunable(
                key=key,
                group=Group.ENTRIES,
                type=_I,
                description=(
                    f"Account profile {name}, DTE sleeve {sleeve}: max open positions "
                    "(by entry DTE; gate rule sleeve_max_positions; 0 closes the sleeve)."
                ),
                target=Target.PROFILES,
                risk=Risk.UP,
                path=path,
                min=0,
                max=20,
            )
        return Tunable(
            key=key,
            group=Group.ENTRIES,
            type=_I,
            description=f"Account profile {name}, DTE sleeve {sleeve}: entry DTE {attr[4:]} bound.",
            target=Target.PROFILES,
            risk=Risk.DOWN if attr == "dte_min" else Risk.NONE,
            path=path,
            min=7,
            max=120,
            hard_ceiling=7 if attr == "dte_min" else None,
        )
    return None


def lookup(key: str) -> Tunable:
    """The registry entry for *key* (or an alias); raises :class:`TunableError`."""
    k = key.strip()
    lowered = k.lower()
    if (
        lowered in NEVER_TUNABLE
        or lowered in NEVER_TUNABLE_PATHS
        or lowered.startswith(("arc_", "gate", "secret"))
    ):
        msg = f"{k!r} is never tunable (ARC_ENV, gate code and secrets are fixed)"
        raise TunableError(msg)
    k = _ALIASES.get(lowered, lowered)
    if k in REGISTRY:
        return REGISTRY[k]
    pat = _pattern_tunable(k)
    if pat is not None:
        return pat
    msg = f"unknown key {key!r}; see `!arc config` for the tunable keys"
    raise TunableError(msg)


def is_alias(key: str) -> bool:
    """True for an alias of a registry key (e.g. a renamed ``universe_momentum_size_d56``)."""
    lowered = key.strip().lower()
    return lowered in _ALIASES


def keys_in_group(group: Group) -> list[Tunable]:
    return [t for t in REGISTRY.values() if t.group is group]


# ---------------------------------------------------------------------------
# Parsing + validation
# ---------------------------------------------------------------------------

_TRUE = {"on", "true", "yes", "1", "enable", "enabled"}
_FALSE = {"off", "false", "no", "0", "disable", "disabled"}


def _num(t: Tunable, raw: str) -> float:
    text = raw.strip().replace(",", "").replace("$", "")
    pct = text.endswith("%")
    if pct:
        text = text[:-1]
    if text.endswith(t.unit) and t.unit in {"s", "d", "h"}:
        text = text[: -len(t.unit)]
    try:
        v = float(text)
    except ValueError:
        msg = f"{t.key}: {raw!r} is not a number"
        raise TunableError(msg) from None
    if not math.isfinite(v):
        msg = f"{t.key}: {raw!r} is not a finite number"
        raise TunableError(msg)
    if pct:
        if t.unit != "pct":
            msg = f"{t.key}: '%' only applies to percentage keys"
            raise TunableError(msg)
        v /= 100.0
    return v


def _check_bounds(t: Tunable, v: float) -> None:
    if t.hard_ceiling is not None:
        over = v > t.hard_ceiling if t.risk is Risk.UP else v < t.hard_ceiling
        if t.risk in (Risk.UP, Risk.DOWN) and over:
            side = "above" if t.risk is Risk.UP else "below"
            msg = (
                f"{t.key}: {format_value(t, v)} is {side} the hard ceiling "
                f"{format_value(t, t.hard_ceiling)} (a code constant; changing it needs a PR)"
            )
            raise TunableError(msg)
    if (t.min is not None and v < t.min) or (t.max is not None and v > t.max):
        msg = f"{t.key}: {format_value(t, v)} is outside {t.bounds}"
        raise TunableError(msg)


def _list_edit(t: Tunable, raw: str, current: list[str], norm: Any) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,\s]+", raw.strip()) if p.strip()]
    if not parts:
        msg = f"{t.key}: empty value"
        raise TunableError(msg)
    edits = all(p[0] in "+-" for p in parts)
    if any(p[0] in "+-" for p in parts) and not edits:
        msg = f"{t.key}: mix of edits (+X/-X) and plain values; use one form"
        raise TunableError(msg)
    if edits:
        out = list(current)
        for p in parts:
            item = norm(p[1:])
            if p[0] == "+" and item not in out:
                out.append(item)
            elif p[0] == "-":
                if item not in out:
                    msg = f"{t.key}: {item} is not in the current list"
                    raise TunableError(msg)
                out.remove(item)
    else:
        out = []
        for p in parts:
            item = norm(p)
            if item not in out:
                out.append(item)
    if not out:
        msg = f"{t.key}: the list may not be empty"
        raise TunableError(msg)
    if t.max_items is not None and len(out) > t.max_items:
        msg = f"{t.key}: {len(out)} items > hard ceiling {t.max_items}"
        raise TunableError(msg)
    return out


def _ticker(s: str) -> str:
    sym = s.strip().upper()
    if not _TICKER_RE.match(sym):
        msg = f"universe: {s!r} is not a ticker symbol"
        raise TunableError(msg)
    return sym


def _user(s: str) -> str:
    uid = s.strip().strip("<@>").upper()
    if not _USER_RE.match(uid):
        msg = f"approver_ids: {s!r} is not a Slack user id"
        raise TunableError(msg)
    return uid


_EVERY_RE = re.compile(r"^every\s+(\d+[smhd])(?:\s+(\d{2}:\d{2}-\d{2}:\d{2}))?$")
_AT_RE = re.compile(r"^at\s+(\d{2}:\d{2}(?:\s*,\s*\d{2}:\d{2})*)$")


def _cadence(t: Tunable, raw: str) -> str:
    text = " ".join(raw.strip().lower().split())
    m = _EVERY_RE.match(text)
    if m:
        return f"every {m.group(1)}" + (f" {m.group(2)}" if m.group(2) else "")
    m = _AT_RE.match(text)
    if m:
        times = [x.strip() for x in m.group(1).split(",")]
        for hhmm in times:
            h, mi = (int(x) for x in hhmm.split(":"))
            if h > 23 or mi > 59:
                msg = f"{t.key}: invalid time {hhmm!r}"
                raise TunableError(msg)
        return "at " + ",".join(times)
    msg = f"{t.key}: {raw!r}; use 'every 30m [09:30-16:00]' or 'at 09:30,12:00' (ET)"
    raise TunableError(msg)


def _targets(t: Tunable, raw: str) -> list[dict[str, float | int]]:
    text = raw.strip().lower()
    if text in {"none", "off", "clear", "[]"}:
        return []
    out: list[dict[str, float | int]] = []
    for part in [p for p in re.split(r"[,\s]+", text) if p]:
        dte_s, sep, pct_s = part.partition(":")
        if not sep:
            msg = f"{t.key}: {part!r}; expected '<dte>:<pct>', e.g. 14:0.35 or 14:35%"
            raise TunableError(msg)
        try:
            dte = int(dte_s)
            pct = float(pct_s.rstrip("%")) / (100.0 if pct_s.endswith("%") else 1.0)
        except ValueError:
            msg = f"{t.key}: {part!r} is not '<dte>:<pct>'"
            raise TunableError(msg) from None
        if not (0 <= dte <= 60) or not (0.0 < pct <= 3.0):
            msg = f"{t.key}: {part!r} out of range (dte 0-60, pct 0-300%)"
            raise TunableError(msg)
        out.append({"dte_lte": dte, "take_profit_pct": pct})
    if len({o["dte_lte"] for o in out}) != len(out):
        msg = f"{t.key}: duplicate dte buckets"
        raise TunableError(msg)
    if t.max_items is not None and len(out) > t.max_items:
        msg = f"{t.key}: {len(out)} targets > hard ceiling {t.max_items}"
        raise TunableError(msg)
    return sorted(out, key=lambda o: o["dte_lte"])


def _profit_lock(t: Tunable, raw: str) -> dict[str, float | bool] | None:
    """``"0.5:0.2"`` / ``"50%:20%:eod"`` → the ``profit_lock`` block; ``none`` → ``None``."""
    text = raw.strip().lower()
    if text in {"none", "off", "null", "clear"}:
        return None
    parts = [p.strip() for p in text.split(":")]
    if len(parts) not in (2, 3) or (len(parts) == 3 and parts[2] not in {"eod", "intraday"}):  # noqa: PLR2004
        msg = f"{t.key}: {raw!r}; expected '<arm>:<floor>[:eod]', e.g. 0.5:0.2 or 50%:20%"
        raise TunableError(msg)
    try:
        arm, floor = (float(p.rstrip("%")) / (100.0 if p.endswith("%") else 1.0) for p in parts[:2])
    except ValueError:
        msg = f"{t.key}: {raw!r} is not '<arm>:<floor>[:eod]'"
        raise TunableError(msg) from None
    if not (0.0 < floor < arm <= 3.0):  # noqa: PLR2004
        msg = f"{t.key}: {raw!r} needs 0 < floor < arm <= 300%"
        raise TunableError(msg)
    return {"arm_pct": arm, "floor_pct": floor, "eod_only": len(parts) == 3 and parts[2] == "eod"}  # noqa: PLR2004


def parse_value(
    t: Tunable, raw: str, *, current: Any = None, base_list: list[str] | None = None
) -> Any:
    """Parse and validate *raw* for *t*; the canonical stored value.

    *current* is the effective value (for ``+X``/``-X`` list edits); *base_list*
    is the env/code list a :attr:`ValueType.USER_IDS` value must stay inside.
    """
    typ = t.type
    if typ is ValueType.BOOL:
        v = raw.strip().lower()
        if v in _TRUE:
            return True
        if v in _FALSE:
            return False
        msg = f"{t.key}: {raw!r}; use on/off"
        raise TunableError(msg)
    if typ is ValueType.CHOICE:
        v = raw.strip().lower()
        if v not in t.choices:
            msg = f"{t.key}: {raw!r} is not one of {t.bounds}"
            raise TunableError(msg)
        return v
    if typ is ValueType.INT:
        f = _num(t, raw)
        if f != int(f):
            msg = f"{t.key}: {raw!r} is not a whole number"
            raise TunableError(msg)
        _check_bounds(t, f)
        return int(f)
    if typ is ValueType.FLOAT:
        f = _num(t, raw)
        _check_bounds(t, f)
        return f
    if typ is ValueType.FLOAT_OR_NONE:
        if raw.strip().lower() in {"none", "off", "null"}:
            return None  # no stop: the riskiest side (direction() treats None as +inf)
        f = _num(t, raw)
        _check_bounds(t, f)
        return f
    if typ is ValueType.TICKERS:
        return _list_edit(t, raw, list(current or []), _ticker)
    if typ is ValueType.USER_IDS:
        out = _list_edit(t, raw, list(current or []), _user)
        allowed = set(base_list or [])
        extra = [u for u in out if u not in allowed]
        if extra:
            msg = (
                f"{t.key}: {', '.join(extra)} not in ARC_APPROVER_SLACK_USER_IDS; Slack can only "
                "narrow the approver list (hard ceiling)"
            )
            raise TunableError(msg)
        return out
    if typ is ValueType.CADENCE:
        return _cadence(t, raw)
    if typ is ValueType.TARGETS:
        return _targets(t, raw)
    if typ is ValueType.PROFIT_LOCK:
        return _profit_lock(t, raw)
    raise TunableError(f"{t.key}: unsupported type {typ}")  # pragma: no cover


# ---------------------------------------------------------------------------
# Risk direction
# ---------------------------------------------------------------------------


def _as_num(v: Any) -> float:
    return math.inf if v is None else float(v)


def direction(t: Tunable, old: Any, new: Any) -> Direction:
    """Is ``old -> new`` safer, riskier or neutral for *t*?"""
    if old == new:
        return Direction.UNCHANGED
    r = t.risk
    if r is Risk.NONE:
        return Direction.NEUTRAL
    if r is Risk.ANY:
        return Direction.RISKIER
    if r in (Risk.UP, Risk.DOWN):
        a, b = _as_num(old), _as_num(new)
        up = b > a
        riskier = up if r is Risk.UP else not up
        return Direction.RISKIER if riskier else Direction.SAFER
    if r is Risk.ORDER:
        order = list(t.choices)
        try:
            up = order.index(str(new)) > order.index(str(old))
        except ValueError:
            return Direction.RISKIER  # unknown old value: be conservative
        return Direction.RISKIER if up else Direction.SAFER
    if r is Risk.TRUE:
        return Direction.RISKIER if bool(new) else Direction.SAFER
    if r is Risk.FALSE:
        return Direction.SAFER if bool(new) else Direction.RISKIER
    if r is Risk.GROW:
        added = set(new or []) - set(old or [])
        return Direction.RISKIER if added else Direction.SAFER
    return Direction.RISKIER  # pragma: no cover - every Risk is handled above


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


def format_value(t: Tunable, v: Any) -> str:
    """Owner-facing text for a value of *t* (``5%``, ``on``, ``SPY, QQQ``, ``none``)."""
    if v is None:
        return "none"
    if t.type is ValueType.PROFIT_LOCK and isinstance(v, dict):
        eod = " (eod)" if v.get("eod_only") else ""
        return f"{float(v['arm_pct']):.0%} -> {float(v['floor_pct']):.0%}{eod}"
    if t.type is ValueType.BOOL or isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, list):
        if not v:
            return "none"
        if isinstance(v[0], dict):
            return ", ".join(f"{d['dte_lte']}d:{float(d['take_profit_pct']):.0%}" for d in v)
        return ", ".join(str(x) for x in v)
    if isinstance(v, float | int) and t.unit == "pct":
        return f"{float(v) * 100:.4g}%"
    if isinstance(v, float) and t.unit == "$":
        return f"${v:,.2f}"
    if isinstance(v, int | float) and t.unit in {"s", "d", "h"}:
        return f"{v:g}{t.unit}"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


# ---------------------------------------------------------------------------
# YAML targets: read the current value from, and write a value into, raw file data
# ---------------------------------------------------------------------------

DEFAULT_STOP_VALUE = 0.75  # D23 relaxed stop, used when a stop is created from 'none'
_SECTIONS = ("sources", "personas")
# Top-level routines.yaml sections whose tunables are plain paths (not per job).
_PLAIN_ROUTINE_SECTIONS = (
    ("loop",),
    ("monitoring",),
    ("categories",),
    ("tower",),
    ("funnel",),
    ("options_slow",),  # E13.5
    ("iv_backfill",),  # E16.1 (D76)
)
# E20.3 (D85): feature switches in strategy.yaml, `<block>.enabled` (a YAML bool), shown
# and set as `on | off` under their pre-E20.3 keys (`personas.<block>`).
_STRATEGY_SWITCHES = frozenset(
    {
        ("finnhub_context", "enabled"),
        ("scout_buzz_velocity", "enabled"),  # E14.5
        ("scalp_movers_context", "enabled"),  # E14.3
        ("retail_sentiment_context", "enabled"),  # E14.6
        ("research_technicals", "enabled"),  # E16.2
        ("anti_chase", "enabled"),  # E16.3
        ("market_health_context", "enabled"),  # E16.4
        ("volume_profile", "enabled"),  # E23.0 (D98)
        ("oi_walls", "enabled"),  # E23.0 (D98)
        ("range_edges", "enabled"),  # E23.1 (D98)
        ("pullback_watch", "enabled"),  # E23.2 (D98)
        ("strike_levels", "enabled"),  # E23.3 (D98)
        ("scanner", "liquidity_rank", "enabled"),  # E2.6 (D116)
    }
)
# E20.3: choice switches in strategy.yaml (E12.5) -> the control value when absent.
_STRATEGY_CHOICE_SWITCHES: dict[tuple[str, ...], str] = {
    ("director_diversification", "mode"): "strict",
}


def _get(data: Any, path: tuple[str, ...]) -> Any:
    node = data
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _routine(t: Tunable, raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    job = t.path[0]
    for section in _SECTIONS:
        spec = (raw.get(section) or {}).get(job)
        if isinstance(spec, dict):
            return section, spec
    msg = f"{t.key}: no source or persona job {job!r} in routines.yaml"
    raise TunableError(msg)


def _cadence_text(spec: dict[str, Any]) -> str:
    if spec.get("trigger"):
        return f"on {spec['trigger']}"
    if spec.get("every"):
        window = f" {spec['window']}" if spec.get("window") else ""
        return f"every {spec['every']}{window}"
    sched = spec.get("schedule") or []
    sched = [sched] if isinstance(sched, str) else sched
    return "at " + ",".join(str(s) for s in sched)


def _minutes(text: str) -> int:
    """``"30m"`` / ``"2h"`` / ``"90s"`` → whole minutes (the loop's duration strings)."""
    t = text.strip().lower()
    n, unit = float(t[:-1]), t[-1]
    secs = n * {"s": 1, "m": 60, "h": 3600}[unit]
    return int(round(secs / 60))


def read_raw(t: Tunable, raw: dict[str, Any]) -> Any:
    """The value of YAML-targeted *t* in *raw* file data, in registry form."""
    if t.target is Target.STRATEGY and t.path in _STRATEGY_SWITCHES:
        v = _get(raw, t.path)
        if v is None:
            return "off"  # an absent switch is off (the control behaviour)
        if isinstance(v, bool):  # YAML 1.1 reads a bare on/off as a boolean
            return "on" if v else "off"
        return str(v).strip().lower()
    if t.target is Target.STRATEGY and t.path in _STRATEGY_CHOICE_SWITCHES:
        v = _get(raw, t.path)
        return _STRATEGY_CHOICE_SWITCHES[t.path] if v is None else str(v).strip().lower()
    if t.target is Target.ROUTINES and t.path[:1] in _PLAIN_ROUTINE_SECTIONS:
        v = _get(raw, t.path)
        if v is None:
            return None
        if t.unit == "m":
            if t.path[:1] == ("categories",):  # D47 Ttl text ("6h", "1 session")
                from arc.context.ttl import Ttl

                d = Ttl.model_validate(v).duration
                return None if d is None else int(round(d.total_seconds() / 60))
            return _minutes(str(v))
        if t.unit == "d" and isinstance(v, str):  # a monitoring duration ("7d")
            return int(round(parse_duration(v).total_seconds() / 86_400))
        return v
    if t.target is Target.ROUTINES and t.path in _SOURCE_OPTION_PATHS:  # E13.6
        return _get(raw, t.path)
    if t.target is Target.ROUTINES:
        _, spec = _routine(t, raw)
        if t.type is ValueType.BOOL:
            return bool(spec.get("enabled", True))
        return _cadence_text(spec)
    if t.path == ("positions", "remaining_ev_floor_eod_only"):
        v = _get(raw, t.path)
        return "eod" if (True if v is None else bool(v)) else "intraday"
    if t.path == ("positions", "fill_day_guard"):  # E18.2: YAML bool shown as on | off
        v = _get(raw, t.path)
        return "on" if (True if v is None else bool(v)) else "off"
    if t.target is Target.EXITS and t.path[:1] == ("kinds",):
        kind_data = _get(raw, t.path[:2])
        rel = t.path[2:]
        if kind_data is None:
            kind_data = raw.get("default") or {}
        if rel == ("stop", "value") or rel == ("stop", "basis"):
            stop = kind_data.get("stop")
            return None if stop is None else stop.get(rel[1])
        v = kind_data.get(rel[0])
        if rel == ("stop_eod_only",):
            return "eod" if (True if v is None else bool(v)) else "intraday"
        if rel == ("time_adjusted_targets",):
            return list(v or [])
        return v
    return _get(raw, t.path)


def write_raw(t: Tunable, value: Any, raw: dict[str, Any]) -> list[tuple[tuple[str, ...], Any]]:
    """``(path, value)`` pairs that set *t* to *value* in *raw* (not modified).

    Pure helper for :mod:`arc.control.effective`; the pairs are applied in order.
    """
    if t.target is Target.STRATEGY and t.path in _STRATEGY_SWITCHES:
        return [(t.path, value == "on")]
    if t.target is Target.STRATEGY and t.path in _STRATEGY_CHOICE_SWITCHES:
        return [(t.path, str(value))]
    if t.target is Target.ROUTINES and t.path[:1] in _PLAIN_ROUTINE_SECTIONS:
        if t.unit == "m":
            return [(t.path, f"{int(value)}m")]
        if t.unit == "d":
            return [(t.path, f"{int(value)}d")]
        return [(t.path, value)]
    if t.target is Target.ROUTINES and t.path in _SOURCE_OPTION_PATHS:  # E13.6
        return [(t.path, value)]
    if t.target is Target.ROUTINES:
        section, spec = _routine(t, raw)
        base = (section, t.path[0])
        if t.type is ValueType.BOOL:
            return [((*base, "enabled"), bool(value))]
        if spec.get("trigger"):
            msg = f"{t.key}: a triggered job has no cadence to change"
            raise TunableError(msg)
        text = str(value)
        if text.startswith("every "):
            parts = text.split()
            window = parts[2] if len(parts) > 2 else None  # noqa: PLR2004
            return [
                ((*base, "schedule"), []),
                ((*base, "every"), parts[1]),
                ((*base, "window"), window),
            ]
        times = text[len("at ") :].split(",")
        return [((*base, "schedule"), times), ((*base, "every"), None), ((*base, "window"), None)]
    if t.path == ("positions", "remaining_ev_floor_eod_only"):
        return [(t.path, value == "eod")]
    if t.path == ("positions", "fill_day_guard"):
        return [(t.path, value == "on")]
    if t.target is Target.EXITS and t.path[:1] == ("kinds",):
        rel = t.path[2:]
        kind_path = t.path[:2]
        if rel in (("stop", "value"), ("stop", "basis")):
            stop = _get(raw, (*kind_path, "stop"))
            if rel[1] == "value" and value is None:
                return [((*kind_path, "stop"), None)]
            if stop is None:
                credit = t.path[1] in _CREDIT_EXIT_KINDS
                new_stop = {
                    "basis": "pct_max_loss" if credit else "pct_debit",
                    "value": DEFAULT_STOP_VALUE,
                    rel[1]: value,
                }
                return [((*kind_path, "stop"), new_stop)]
            return [(t.path, value)]
        if rel == ("stop_eod_only",):
            return [(t.path, value == "eod")]
        return [(t.path, value)]
    return [(t.path, value)]
