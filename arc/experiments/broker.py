"""The broker an Arc process may trade through, chosen by its store (E10.2, D44).

Every trading entry point (the loop's ``PipelineEnv.live``, the Broker ladder,
the Broker reconcile, ``arc execute``, ``arc budget``) builds its broker here
from the store connection it already holds:

* a control store (no ``arm_identity``): the production paper broker,
  ``resolve_broker(settings)`` (E13.11: ``alpaca/paper/rest`` on ``ALPACA_API_KEY``
  exactly as before; any other venue/env/transport raises ``BrokerNotAvailable``);
* an experiment arm store: ``resolve_broker(settings, keys_env=<arm keys_env>)``,
  ``AlpacaPaperBroker`` on the arm's own keys
  (``<keys_env>_API_KEY``; :func:`arc.experiments.arms.arm_keys` refuses
  ``ALPACA`` / ``ALPACA_TEST`` and a key equal to either), wrapped in
  :class:`~arc.experiments.virtual.VirtualBroker` so ``account()`` is the arm's
  virtual account.

So a process pointed at an arm store cannot trade the production account, and
an arm's sizing and gate never see the paper account's balance.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

from arc.experiments.arms import ArmIdentity, arm_keys, read_identity

if TYPE_CHECKING:
    import datetime as _dt

    from arc.broker.base import BrokerAdapter
    from arc.config import ArcSettings
    from arc.experiments.virtual import VirtualBroker

__all__ = ["BrokerFactory", "arm_t0", "trading_broker"]

BrokerFactory = Callable[[str | None, str | None], "BrokerAdapter"]


def arm_t0(conn: sqlite3.Connection, arm_id: str) -> _dt.datetime:
    """When the arm's virtual account opened (its ``open`` ledger row)."""
    from arc.context.ttl import from_db

    r = conn.execute(
        "SELECT at FROM virtual_ledger WHERE arm_id = ? AND kind = 'open'", (arm_id,)
    ).fetchone()
    if r is None:
        msg = f"arm {arm_id} has no virtual account; run `arc experiment start` first"
        raise RuntimeError(msg)
    return from_db(r[0])


def _control_opener(ident: ArmIdentity) -> Callable[[], sqlite3.Connection | None]:
    def _open() -> sqlite3.Connection | None:
        p = Path(ident.control_db)
        if not p.is_file():
            return None
        return sqlite3.connect(f"file:{p}?mode=ro", uri=True)

    return _open


def trading_broker(
    conn: sqlite3.Connection,
    settings: ArcSettings | None = None,
    *,
    now: Callable[[], _dt.datetime] | None = None,
    factory: BrokerFactory | None = None,
    environ: Mapping[str, str] | None = None,
) -> BrokerAdapter:
    """The broker for the store *conn* (see the module doc).

    *factory* ``(api_key, secret_key) -> broker`` (tests); ``(None, None)`` means
    the production default keys. *settings* is the store's effective settings
    (its account profile decides cash settlement); computed when omitted.
    """
    ident = read_identity(conn)
    if factory is None:
        from arc.broker.registry import resolve_broker
        from arc.config import get_settings

        # Venue, env and transport are NEVER_TUNABLE, so the base settings decide them.
        s = settings if settings is not None else get_settings()
        if s.env.value == "live":
            return _live_broker(conn, s)  # E29.5 (D142): never an arm, always the pin
        if ident is None:
            return resolve_broker(s)
        inner = resolve_broker(
            s, keys_env=ident.keys_env, environ=environ, account_label=f"exp:{ident.arm_id}"
        )
    elif ident is None:
        return factory(None, None)
    else:
        key, secret = arm_keys(ident.keys_env, environ)
        inner = factory(key, secret)
    _guard_account(ident, inner)
    vb = virtual_broker(conn, ident, inner, settings=settings, now=now)
    if vb.shared:
        _attach_rate_bucket(inner, settings, conn)
    return cast("BrokerAdapter", vb)  # the real broker's methods via __getattr__


def _live_broker(conn: sqlite3.Connection, settings: ArcSettings) -> BrokerAdapter:
    """E29.5 (D142): the live store trades the pinned Robinhood account only.

    No experiment arm ever runs live (D142: no experiments), so an arm identity on a
    live store is refused. The adapter shares *conn* (a job's ``--db``) so its intent
    and start-of-day rows land in the store the job reads.
    """
    from arc.broker.registry import BrokerNotAvailable, build_broker, spec_from_settings

    spec = spec_from_settings(settings)
    if read_identity(conn) is not None:
        raise BrokerNotAvailable(spec, "an experiment arm store never trades live (D142)")
    if spec.key != ("robinhood", "live", "mcp"):
        return build_broker(spec)  # a stub: raises BrokerNotAvailable
    from arc.broker.robinhood.broker import live_broker

    adapter = live_broker(spec, account_label="live", conn=conn)
    return cast("BrokerAdapter", adapter)


def _attach_rate_bucket(
    inner: BrokerAdapter, settings: ArcSettings | None, conn: sqlite3.Connection
) -> None:
    """D69 (E15.3): a shared-account arm's REST calls draw from the account's bucket.

    One file per account key (``alpaca-<last4>.bucket``) under ``alpaca_rate_lock_dir``,
    at ``alpaca_rate_per_min``; every arm process on the account shares it. A broker
    that cannot take one (a test fake) is left as it is.
    """
    use = getattr(inner, "use_rate_bucket", None)
    key = getattr(inner, "key_id", None)
    if not callable(use) or not isinstance(key, str) or not key:
        return
    from arc.control.effective import effective_settings
    from arc.utils.ratelimit import AccountRateBucket, bucket_path

    s = settings if settings is not None else effective_settings(conn)
    use(AccountRateBucket(bucket_path(key, s.alpaca_rate_lock_dir), s.alpaca_rate_per_min))


def _guard_account(ident: ArmIdentity, inner: BrokerAdapter) -> None:
    """D69: refuse an arm broker whose keys reach another account than at t0.

    Every arm broker is built here, so no arm step (sizing, gate, submit, reconcile)
    ever talks to a swapped account; the arms tick halts the arm on the same check.
    """
    from arc.experiments.arms import ArmAccountChangedError, account_fingerprint

    if ident.account_sha256 is None:
        return
    sha, last4 = account_fingerprint(str(inner.account().account_id))
    if sha != ident.account_sha256:
        msg = (
            f"arm {ident.arm_id}: {ident.keys_env}_* now reach account …{last4}, not the t0 "
            f"account …{ident.account_last4}; stop {ident.experiment_id}"
        )
        raise ArmAccountChangedError(msg)


def virtual_broker(
    conn: sqlite3.Connection,
    ident: ArmIdentity,
    inner: BrokerAdapter,
    *,
    settings: ArcSettings | None = None,
    now: Callable[[], _dt.datetime] | None = None,
) -> VirtualBroker:
    from arc.account_profiles import BuyingPower
    from arc.control.effective import effective_settings
    from arc.experiments.virtual import VirtualBroker
    from arc.utils.calendar import now_et

    s = settings if settings is not None else effective_settings(conn)
    return VirtualBroker(
        inner,
        conn,
        arm_id=ident.arm_id,
        t0=arm_t0(conn, ident.arm_id),
        cash_settlement=s.profile.buying_power is BuyingPower.CASH_SETTLED,
        now=now or now_et,
        control=_control_opener(ident),
        account_mode=ident.account_mode,
        arm_code=ident.arm_code,
        account_sha256=ident.account_sha256,
        keys_env=ident.keys_env,
    )
