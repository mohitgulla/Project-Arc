"""E32.5: off-machine ping, finding levels and the nightly database backup."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sqlite3
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from arc.cli import main
from arc.monitoring import alerts, checks
from arc.monitoring.checks import CheckResult, Finding
from arc.monitoring.config import BackupSettings
from arc.monitoring.levels import grade
from arc.routines import handlers
from arc.routines.config import load_routines
from arc.routines.handlers import JobSkippedError
from arc.store import backup as bk
from arc.store import db as store_db
from arc.store.db import connect
from arc.store.migrate import migrate
from arc.utils.calendar import ET

REPO = Path(__file__).resolve().parent.parent
NOW = dt.datetime(2026, 12, 28, 16, 40, tzinfo=ET)
URL = "https://ping.example/secret-id"


# ---------------------------------------------------------------------------
# The ping
# ---------------------------------------------------------------------------


@pytest.fixture
def wrapper(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The launchd script with a fake ``arc``; ``.pings`` records every request."""
    path = REPO / "hermes" / "monitoring" / "arc_health_check.py"
    spec = importlib.util.spec_from_file_location("arc_health_e325", path)
    assert spec and spec.loader
    mod: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for var in ("ARC_HEARTBEAT_URL", "ARC_HEARTBEAT_STATE"):
        monkeypatch.delenv(var, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f"ARC_HEARTBEAT_URL={URL}\n")
    mod.pings = []

    class Answer:
        def __enter__(self) -> None: ...
        def __exit__(self, *_a: object) -> None: ...

    def urlopen(url: str, timeout: float) -> Answer:
        assert timeout <= 10
        mod.pings.append(url)
        return Answer()

    monkeypatch.setattr(mod.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(mod, "HERMES_ENV", env_file)
    monkeypatch.setattr(mod, "REPO", tmp_path)
    monkeypatch.setattr(mod, "ARC", tmp_path / "arc")
    monkeypatch.setattr(mod, "LOG", tmp_path / "health-check.log")
    return mod


def _fake_arc(mod: Any, code: int) -> None:
    mod.ARC.write_text(
        f'#!/bin/sh\necho "state=$ARC_HEARTBEAT_STATE url=[$ARC_HEARTBEAT_URL]"\nexit {code}\n'
    )
    mod.ARC.chmod(0o755)


def test_success_pings_the_address(wrapper: Any) -> None:
    _fake_arc(wrapper, 0)
    assert wrapper.main() == 0
    assert wrapper.pings == [URL]
    text = wrapper.LOG.read_text()
    assert "ping: success sent" in text
    # The child only learns that the address is set.
    assert "state=set url=[]" in text and "secret-id" not in text


@pytest.mark.parametrize("code", [1, 2])
def test_failure_pings_the_fail_endpoint(wrapper: Any, code: int) -> None:
    _fake_arc(wrapper, code)
    assert wrapper.main() == code
    assert wrapper.pings == [f"{URL}/fail"]


def test_missing_arc_and_timeout_ping_failure(
    wrapper: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert wrapper.main() == 2  # no `arc` in the venv
    _fake_arc(wrapper, 0)

    def hang(*_a: object, **_k: object) -> None:
        raise wrapper.subprocess.TimeoutExpired("arc", 240)

    monkeypatch.setattr(wrapper.subprocess, "run", hang)
    assert wrapper.main() == 3
    assert wrapper.pings == [f"{URL}/fail"] * 2


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (urllib.error.URLError(f"no route to {URL}"), "URLError"),
        (TimeoutError(), "TimeoutError"),
        (urllib.error.HTTPError(URL, 404, "nope", None, None), "HTTP 404"),  # type: ignore[arg-type]
    ],
)
def test_network_error_does_not_break_the_check(
    wrapper: Any, monkeypatch: pytest.MonkeyPatch, error: Exception, shown: str
) -> None:
    _fake_arc(wrapper, 0)
    tries: list[str] = []

    def down(url: str, timeout: float) -> None:
        tries.append(url)
        raise error

    monkeypatch.setattr(wrapper.urllib.request, "urlopen", down)
    assert wrapper.main() == 0
    text = wrapper.LOG.read_text()
    assert len(tries) == 2
    assert f"ping: success NOT sent ({shown})" in text
    assert "secret-id" not in text


@pytest.mark.parametrize(
    ("line", "state"),
    [
        ("", "missing"),
        ("ARC_HEARTBEAT_URL=\n", "missing"),
        ("ARC_HEARTBEAT_URL=http://x/y\n", "invalid"),
    ],
)
def test_unusable_address_is_reported_not_pinged(wrapper: Any, line: str, state: str) -> None:
    wrapper.HERMES_ENV.write_text(line)
    _fake_arc(wrapper, 0)
    assert wrapper.main() == 0
    assert wrapper.pings == []
    text = wrapper.LOG.read_text()
    assert f"state={state}" in text and "ping: OFF" in text


def test_check_and_pings_fit_in_the_interval(wrapper: Any) -> None:
    from arc.tower.routes.ops import HEALTH_INTERVAL_S

    script = (REPO / "hermes" / "monitoring" / "install.sh").read_text()
    assert f"\nINTERVAL={HEALTH_INTERVAL_S} " in script
    assert wrapper.TIMEOUT_S + wrapper.PING_TRIES * wrapper.PING_TIMEOUT_S < HEALTH_INTERVAL_S


def test_missing_address_is_a_visible_warning() -> None:
    assert checks.heartbeat_url("set").severity == "ok"
    res = checks.heartbeat_url("missing")
    assert res.severity == "degraded"
    assert "off-machine alert is OFF" in res.findings[0].message

    c = connect(":memory:")
    migrate(c)
    n = alerts.RecordingOpsNotifier()
    alerts.apply(c, [res], now=NOW, correlation={}, notifier=n)
    out = alerts.apply(c, [checks.heartbeat_url("set")], now=NOW, correlation={}, notifier=n)
    assert [a.key for a in out.resolved] == ["heartbeat_url"]
    assert len(n.posts) == 2


# ---------------------------------------------------------------------------
# Levels
# ---------------------------------------------------------------------------


def _finding(key: str, severity: Any = "failed", **detail: Any) -> CheckResult:
    return CheckResult("c", severity, "s", (Finding(key, "k", severity, "m", detail=detail),))


@pytest.mark.parametrize(
    ("key", "detail", "level"),
    [
        ("tick_stale", {}, "failed"),
        ("gateway", {}, "failed"),
        ("watcher_stale", {}, "failed"),
        ("backup", {}, "failed"),
        ("remote_exposed", {}, "failed"),
        ("approvals_unposted", {}, "failed"),
        ("coverage:monitor", {}, "failed"),
        ("coverage:positions.evaluate", {}, "failed"),
        ("coverage:broker.reattach", {}, "failed"),
        ("stuck:run-1", {"pid_alive": True}, "failed"),
        ("stuck:run-1", {"pid_alive": None}, "failed"),
        ("some_new_check", {}, "failed"),
        ("stuck:run-1", {"pid_alive": False}, "degraded"),
        ("coverage:scout", {}, "degraded"),
        ("coverage:index.spreads", {}, "degraded"),
        ("missed:vol_term:2026-12-28", {}, "degraded"),
        ("tick_slow", {}, "degraded"),
        ("feed:earnings_robinhood", {}, "degraded"),
        ("feed:macro_dates:none:cpi", {}, "degraded"),
        ("remote_tower", {}, "degraded"),
    ],
)
def test_levels(key: str, detail: dict[str, Any], level: str) -> None:
    (res,) = grade([_finding(key, **detail)])
    assert (res.severity, res.findings[0].severity) == (level, level)


def test_grade_never_raises_a_level_and_takes_the_worst_finding() -> None:
    ok = CheckResult("x", "ok", "fine")
    assert grade([ok, _finding("tick_stale", "degraded")])[1].severity == "degraded"
    keys = ("coverage:rss", "coverage:monitor")
    findings = tuple(Finding(k, "k", "failed", "m") for k in keys)
    two = CheckResult("slot_coverage", "failed", "s", findings)
    (res,) = grade([two])
    assert [f.severity for f in res.findings] == ["degraded", "failed"]
    assert res.severity == "failed"


# ---------------------------------------------------------------------------
# The backup
# ---------------------------------------------------------------------------


@pytest.fixture
def data(tmp_path: Path) -> Path:
    folder = tmp_path / "data"
    folder.mkdir()
    for name in ("arc.db", "arc-live.db"):
        c = sqlite3.connect(folder / name)
        c.execute("PRAGMA journal_mode = WAL")
        c.execute("CREATE TABLE t (x TEXT)")
        c.executemany("INSERT INTO t VALUES (?)", [(f"{name}-{i}" * 50,) for i in range(500)])
        c.commit()
        c.close()
    return folder


def _cfg(tmp_path: Path, **kw: Any) -> BackupSettings:
    return BackupSettings(dir=tmp_path / "nightly", min_free_gb=0, **kw)


def _rows(path: Path) -> int:
    c = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return int(c.execute("SELECT COUNT(*) FROM t").fetchone()[0])
    finally:
        c.close()


def test_backup_copies_every_database_with_unwritten_wal_rows(data: Path, tmp_path: Path) -> None:
    writer = sqlite3.connect(data / "arc.db")  # open, with a row that is only in the WAL
    writer.execute("INSERT INTO t VALUES ('late')")
    writer.commit()
    res = bk.run_backup(_cfg(tmp_path), data_dir=data, now=NOW)
    writer.close()
    assert res.path == tmp_path / "nightly" / "2026-12-28"
    assert sorted(p.name for p in res.path.iterdir()) == ["arc-live.db", "arc.db", "manifest.json"]
    assert _rows(res.path / "arc.db") == 501 and _rows(res.path / "arc-live.db") == 500
    assert (res.path / "arc.db").stat().st_mode & 0o077 == 0
    assert [b.day for b in bk.list_backups(tmp_path / "nightly")] == [NOW.date()]
    # Same day again: replaced, not added.
    again = bk.run_backup(_cfg(tmp_path), data_dir=data, now=NOW + dt.timedelta(hours=1))
    assert again.path == res.path and len(bk.list_backups(tmp_path / "nightly")) == 1


def test_rotation_keeps_seven_daily_and_four_weekly(data: Path, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, databases=["arc-live.db"])
    other = tmp_path / "nightly" / "keep-me"
    other.mkdir(parents=True)
    for i in range(60):
        bk.run_backup(cfg, data_dir=data, now=NOW - dt.timedelta(days=59 - i))
    days = [b.day for b in bk.list_backups(cfg.root)]
    assert days[-7:] == [NOW.date() - dt.timedelta(days=6 - i) for i in range(7)]
    # Dec 22-28 are the dailies; before them the last copy of each of four ISO weeks.
    assert days[:-7] == [dt.date(2026, 11, 29), dt.date(2026, 12, 6),
                         dt.date(2026, 12, 13), dt.date(2026, 12, 20)]  # fmt: skip
    assert other.is_dir()  # nothing it did not make is touched


def test_corrupt_copy_is_detected_and_old_copies_stay(data: Path, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    bk.run_backup(cfg, data_dir=data, now=NOW - dt.timedelta(days=1))

    def torn(source: Path, target: Path) -> None:
        bk.copy_database(source, target)
        raw = bytearray(target.read_bytes())
        raw[4096 * 3 : 4096 * 6] = b"\xff" * (4096 * 3)
        target.write_bytes(raw)

    with pytest.raises(bk.BackupError, match=r"arc\.db: (integrity_check|unreadable)"):
        bk.run_backup(cfg, data_dir=data, now=NOW, copy=torn)
    assert [b.day for b in bk.list_backups(cfg.root)] == [NOW.date() - dt.timedelta(days=1)]
    assert not list(cfg.root.glob(".tmp-*"))


def test_empty_or_truncated_copy_is_refused(tmp_path: Path) -> None:
    empty = tmp_path / "e.db"
    empty.touch()
    with pytest.raises(bk.BackupError, match="empty"):
        bk.check_database(empty)
    (tmp_path / "x.db").write_bytes(b"not a database" * 100)
    with pytest.raises(bk.BackupError, match="unreadable"):
        bk.check_database(tmp_path / "x.db")


def test_low_disk_missing_source_and_copy_error_stop_the_backup(data: Path, tmp_path: Path) -> None:
    cfg = BackupSettings(dir=tmp_path / "nightly", min_free_gb=30)
    with pytest.raises(bk.BackupError, match="disk too full"):
        bk.run_backup(cfg, data_dir=data, now=NOW, free=lambda _p: 30 * bk.GB)

    def full(_s: Path, _t: Path) -> None:
        raise OSError(28, "No space left on device")

    with pytest.raises(bk.BackupError, match="No space left"):
        bk.run_backup(_cfg(tmp_path), data_dir=data, now=NOW, copy=full)
    (data / "arc-live.db").unlink()
    with pytest.raises(bk.BackupError, match=r"not found: arc-live\.db"):
        bk.run_backup(_cfg(tmp_path), data_dir=data, now=NOW)
    assert bk.list_backups(cfg.root) == []


def test_engine_databases_join_once_created_and_are_then_required(
    data: Path, tmp_path: Path
) -> None:
    def names(res: bk.BackupResult) -> list[str]:
        return [d.name for d in res.backup.databases]

    assert names(bk.run_backup(_cfg(tmp_path), data_dir=data, now=NOW)) == ["arc.db", "arc-live.db"]
    engine = data / "engine-paper.db"
    bk.copy_database(data / "arc.db", engine)
    tomorrow = NOW + dt.timedelta(days=1)
    assert "engine-paper.db" in names(bk.run_backup(_cfg(tmp_path), data_dir=data, now=tomorrow))
    engine.unlink()
    with pytest.raises(bk.BackupError, match=r"not found: engine-paper\.db"):
        bk.run_backup(_cfg(tmp_path), data_dir=data, now=NOW + dt.timedelta(days=2))


def test_config_takes_plain_database_names_only() -> None:
    shipped = load_routines().monitoring.backup
    assert shipped.databases == ["arc.db", "arc-live.db"]
    assert shipped.when_created == ["engine-paper.db", "engine-live.db"]
    with pytest.raises(ValidationError, match="listed twice"):
        BackupSettings(databases=["engine-paper.db"])
    assert (shipped.keep_daily, shipped.keep_weekly) == (7, 4)
    assert shipped.root == Path.home() / "arc-archive" / "nightly"
    for bad in (["../arc.db"], ["arc.txt"], ["arc.db", "arc.db"], []):
        with pytest.raises(ValidationError):
            BackupSettings(databases=bad)


def test_job_runs_after_the_reconcile_and_only_on_the_main_store(
    data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    routines = load_routines()
    spec = routines.sources["store.backup"]
    assert spec.enabled and spec.schedule == [dt.time(16, 40)] and spec.lane == "background"

    routines = routines.model_copy(
        update={"monitoring": routines.monitoring.model_copy(update={"backup": _cfg(tmp_path)})}
    )
    conn = sqlite3.connect(data / "arc.db")
    ctx: Any = SimpleNamespace(conn=conn, routines=routines, now=NOW)
    with pytest.raises(JobSkippedError, match="not the main store"):
        handlers.store_backup_source(ctx)
    assert not (tmp_path / "nightly").exists()
    monkeypatch.setattr(store_db, "DEFAULT_DB_PATH", data / "arc.db")
    res = handlers.store_backup_source(ctx)
    conn.close()
    assert "copied and checked arc.db" in res.summary
    assert res.metrics["removed"] == 0


def test_cli_backup_and_list(
    data: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    where = ["--dir", str(tmp_path / "n"), "--data-dir", str(data)]
    assert main(["store", "backup", *where]) == 0
    assert "copied and checked" in capsys.readouterr().out
    assert main(["store", "backup", *where, "--list"]) == 0
    assert "arc.db, arc-live.db" in capsys.readouterr().out
    (data / "arc.db").unlink()
    assert main(["store", "backup", *where]) == 1
    assert "backup FAILED" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The health check's view of it
# ---------------------------------------------------------------------------


def _run_row(conn: sqlite3.Connection, status: str, at: dt.datetime, error: str | None) -> None:
    from arc.context.ttl import to_db

    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO routine_runs (run_id, job, status, scheduled_for, started_at, error, reason) "
        "VALUES (?, 'store.backup', ?, ?, ?, ?, 'schedule')",
        (f"run-{at.isoformat()}", status, to_db(at), to_db(at), error),
    )
    conn.commit()


def test_health_check_reports_no_old_and_failed_backups(data: Path, tmp_path: Path) -> None:
    conn = connect(":memory:")
    migrate(conn)
    cfg = _cfg(tmp_path)

    def check(now: dt.datetime, free_gb: int = 100, c: BackupSettings = cfg) -> CheckResult:
        return checks.backup(conn, c, now, free=lambda _p: free_gb * bk.GB)

    assert "no backup yet" in check(NOW).findings[0].message
    bk.run_backup(cfg, data_dir=data, now=NOW)
    assert check(NOW + dt.timedelta(hours=29)).severity == "ok"
    old = check(NOW + dt.timedelta(hours=31))
    assert old.severity == "failed" and "older than 30 h" in old.findings[0].message

    _run_row(conn, "failed", NOW + dt.timedelta(hours=1), "BackupError: disk too full")
    bad = check(NOW + dt.timedelta(hours=2))
    assert bad.severity == "failed" and "disk too full" in bad.findings[0].message
    # A good copy after the failed run clears it, and the alert resolves.
    n = alerts.RecordingOpsNotifier()
    alerts.apply(conn, [bad], now=NOW, correlation={}, notifier=n)
    bk.run_backup(cfg, data_dir=data, now=NOW + dt.timedelta(hours=3))
    good = check(NOW + dt.timedelta(hours=4))
    out = alerts.apply(conn, [good], now=NOW, correlation={}, notifier=n)
    assert good.severity == "ok" and [a.key for a in out.resolved] == ["backup"]

    low = check(NOW + dt.timedelta(hours=4), 20, cfg.model_copy(update={"min_free_gb": 30}))
    assert low.severity == "degraded" and [f.key for f in low.findings] == ["disk_low"]
    assert check(NOW, c=cfg.model_copy(update={"enabled": False})).summary == "off"


def test_manifest_is_plain_json(data: Path, tmp_path: Path) -> None:
    res = bk.run_backup(_cfg(tmp_path), data_dir=data, now=NOW)
    raw = json.loads((res.path / "manifest.json").read_text())
    assert raw["day"] == "2026-12-28"
    assert [d["name"] for d in raw["databases"]] == ["arc.db", "arc-live.db"]
