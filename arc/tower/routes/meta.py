"""``GET /api/health`` and ``GET /api/meta`` (E8.7): shell data for every page."""

from __future__ import annotations

import functools
import importlib.metadata
import sqlite3
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request

from arc.tower.api import TowerError
from arc.tower.catalogue import category_catalogue, persona_catalogue
from arc.tower.data import _json, _latest_heartbeat, connect_ro
from arc.tower.data_sleeves import sleeve_meta
from arc.tower.routes.deps import Conn, ControlTower, Scope, Tower, effective, env_list
from arc.tower.schemas import (
    STALE_FACTOR,
    AppInfo,
    Cadence,
    ErrorResponse,
    GateCaps,
    HealthResponse,
    MetaResponse,
)
from arc.tower.scope import ArmMeta, list_arms

if TYPE_CHECKING:
    import datetime as _dt

    from arc.routines.config import JobSpec, RoutinesConfig

__all__ = ["cadences", "router"]

router = APIRouter(tags=["meta"], responses={503: {"model": ErrorResponse}})

REPO_ROOT = Path(__file__).resolve().parents[3]
CADENCE_JOBS = ("monitor", "broker.reconcile")
_DAY = 86_400


@functools.cache
def _git_sha() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],  # noqa: S607 - git on PATH, fixed argv
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


@functools.cache
def _version() -> str:
    try:
        return importlib.metadata.version("arc")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover - always installed
        return "unknown"


def _every_s(spec: JobSpec) -> int:
    """Nominal seconds between runs: ``every``, or the smallest gap between schedule times."""
    if spec.every is not None:
        return int(spec.every.total_seconds())
    if spec.schedule:
        secs = sorted(t.hour * 3600 + t.minute * 60 + t.second for t in spec.schedule)
        gaps = [b - a for a, b in zip(secs, secs[1:], strict=False)]
        gaps.append(_DAY - secs[-1] + secs[0])  # wrap to the next day
        return min(gaps)
    return _DAY  # event-driven: no cadence to be late against; a day is the loosest bound


def cadences(routines: RoutinesConfig) -> dict[str, Cadence]:
    """``monitor``, ``broker.reconcile`` and ``tick`` cadences with stale = 3 x cadence (§3, §7)."""
    out: dict[str, Cadence] = {}
    for name in CADENCE_JOBS:
        found = routines.job(name)
        if found is None:
            continue
        spec = found[1]
        every = _every_s(spec)
        out[name] = Cadence(
            job=name,
            label=spec.cadence,
            every_s=every,
            stale_after_s=STALE_FACTOR * every,
            window=str(spec.window) if spec.window else None,
            days=spec.days_label,
        )
    tick = int(routines.tick.interval.total_seconds())
    out["tick"] = Cadence(
        job="tick",
        label=f"every {tick // 60}m (Hermes cron)",
        every_s=tick,
        stale_after_s=STALE_FACTOR * tick,
    )
    # E8.8b: the Overview status row judges the health heartbeat like Ops does.
    from arc.tower.routes.ops import HEALTH_INTERVAL_S

    out["health"] = Cadence(
        job="health",
        label=f"every {HEALTH_INTERVAL_S // 60}m (LaunchAgent)",
        every_s=HEALTH_INTERVAL_S,
        stale_after_s=STALE_FACTOR * HEALTH_INTERVAL_S,
    )
    return out


def _now(cfg: Tower) -> _dt.datetime:
    return cfg.clock()


@router.get("/health", response_model=HealthResponse)
def health(cfg: Tower, conn: Conn, scope: Scope) -> HealthResponse:
    """200 when the (scoped) audit store opens read-only and answers a query."""
    try:
        conn.execute("SELECT 1").fetchone()
    except Exception as exc:  # pragma: no cover - db_conn already maps open failures
        raise TowerError(503, "db_error", str(exc)) from exc
    return HealthResponse(status="ok", db=str(cfg.db_path), as_of=_now(cfg), scope=scope.info())


def mask_account(value: object) -> str | None:
    """``••••1234`` from any account id: the last 4 only, already masked or not (D142)."""
    tail = "".join(c for c in str(value or "") if c.isalnum())[-4:]
    return f"••••{tail}" if len(tail) == 4 else None  # noqa: PLR2004 - last four


def _live_account(control: ControlTower) -> str | None:
    """E29.5a: the live account's last 4, as the latest ``monitor`` run recorded it."""
    try:
        conn = connect_ro(control.db_path)
    except (FileNotFoundError, sqlite3.Error) as exc:
        raise TowerError(503, "db_unavailable", f"{type(exc).__name__}: {exc}") from exc
    try:
        row = _latest_heartbeat(conn, "monitor")
    finally:
        conn.close()
    return mask_account(_json(row["detail"], {}).get("account")) if row is not None else None


def _arms(control: ControlTower) -> list[ArmMeta]:
    """E15.6: the arms recorded in control's store (read-only), running first."""
    try:
        conn = connect_ro(control.db_path)
    except (FileNotFoundError, sqlite3.Error) as exc:
        raise TowerError(503, "db_unavailable", f"{type(exc).__name__}: {exc}") from exc
    try:
        return list_arms(conn, now=control.clock())
    except sqlite3.Error as exc:
        raise TowerError(503, "db_error", f"{type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


@router.get("/meta", response_model=MetaResponse)
def meta(request: Request, cfg: Tower, control: ControlTower, scope: Scope) -> MetaResponse:
    """App/env info, cadences with stale thresholds, gate caps, client defaults and the
    persona / category catalogue (E13.14: every Tower label comes from here), plus the
    experiment arms the tower can be scoped to (E15.6). With ``?arm=`` the settings
    are the arm's (control's overrides + its overlay); ``arms`` always come from control."""
    if not cfg.db_path.is_file():
        raise TowerError(503, "db_unavailable", f"audit store not found: {cfg.db_path}")
    settings, routines = effective(cfg)
    return MetaResponse(
        as_of=_now(cfg),
        app=AppInfo(version=_version(), git_sha=_git_sha()),
        env=settings.env.value,
        envs=env_list(request.app.state.tower),
        account=_live_account(control) if settings.env.value == "live" else None,
        account_profile=settings.account_profile,
        config_version=int(getattr(settings, "config_version", 0) or 0),
        refresh_interval_s=cfg.refresh_s,
        lookback_days=cfg.lookback_days,
        cadences=cadences(routines),
        gate_caps=GateCaps(
            portfolio_dollar_delta_cap_pct=settings.portfolio_dollar_delta_cap_pct,
            portfolio_beta_delta_cap_pct=settings.portfolio_beta_delta_cap_pct,
            portfolio_vega_cap_pct=settings.portfolio_vega_cap_pct,
            max_alloc_pct=settings.max_alloc_pct,
            max_alloc_pct_reduced=settings.max_alloc_pct_reduced,
            alloc_tier_threshold_pct=settings.alloc_tier_threshold_pct,
        ),
        personas=persona_catalogue(routines),
        categories=category_catalogue(routines),
        sleeves=sleeve_meta(settings),
        arms=_arms(control),
        scope=scope.info(),
    )
