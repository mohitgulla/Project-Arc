"""E34.4 (D220): the stop, resume and status commands, over the audit store and the engine's.

Every file here is a scratch one. The default paths are patched where a test needs them.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import sqlite3
from typing import TYPE_CHECKING

import pytest

from arc.cli import main
from arc.config import ArcSettings
from arc.engine_store import files, halts
from arc.engine_store.halts import BothStores
from arc.gate.halt import HaltScope, HaltSwitch, ResumeNotAuthorizedError
from arc.slack.commands import CommandVerb, parse_command
from arc.slack.halt import handle_command, resume_reply, status_reply
from arc.store.db import connect
from arc.store.identity import write_store_env
from arc.store.migrate import migrate
from arc.store.repos import HaltRepo
from arc.utils.calendar import ET

if TYPE_CHECKING:
    from pathlib import Path

    from arc.gate.halt import HaltState

OWNER, OTHER = "U0C5KUMH28G", "U0OTHER0001"
NOW = dt.datetime(2026, 12, 28, 15, 45, tzinfo=ET)
HALT, OPENS, RESUME = CommandVerb.HALT, CommandVerb.STOP_OPENS, CommandVerb.RESUME


# --- the parser --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "verb", "reason"),
    [
        ("!stop opens", OPENS, ""),
        ("!STOP Opens.", OPENS, ""),
        ("<@U0C4UH9TT5X> /stop opens", OPENS, ""),
        ("!stop opens: vol spike", OPENS, "vol spike"),
        ("!stop opens - vol spike", OPENS, "vol spike"),
        ("!stop opens (vol spike)", OPENS, "(vol spike)"),
        ("!stop all", HALT, ""),
        ("!stop all market is weird", HALT, "market is weird"),
        ("/stop all: weird", HALT, "weird"),
        ("!halt", HALT, ""),
        ("!HALT vol spike", HALT, "vol spike"),
        ("!halt opens", HALT, "opens"),  # !halt is always the full stop
        ("!resume", RESUME, ""),
        (" <@U0C4UH9TT5X> /resume ", RESUME, ""),
    ],
)
def test_known_forms(text: str, verb: CommandVerb, reason: str) -> None:
    cmd = parse_command(text, slack_user="U1")
    assert cmd is not None and not cmd.unclear
    assert (cmd.verb, cmd.reason, cmd.slack_user) == (verb, reason, "U1")


@pytest.mark.parametrize(
    "text",
    [
        "!stop", "/stop", "!stop now", "!stop open", "!stop opens and exits too", "!stopall",
        "!stop-opens", "!stop opensall", "!halted", "!resume opens", "!resume all", "!resumes",
        "/resume my old session", "!resume\n!stop all",
    ],
)  # fmt: skip
def test_unclear_text_is_a_full_stop_and_never_a_resume(text: str) -> None:
    cmd = parse_command(text)
    assert cmd is not None and cmd.verb is HALT and cmd.unclear


@pytest.mark.parametrize(
    "text", ["", "hello", "please !halt", "stop all", "!arc", "/stopwatch", "/resumes x"]
)
def test_other_text_is_not_a_command(text: str) -> None:
    assert parse_command(text) is None


# --- both databases ------------------------------------------------------------------------------


def _cfg(env: str = "paper") -> ArcSettings:
    return ArcSettings(_env_file=None, env=env, owner_slack_user_id=OWNER)  # type: ignore[call-arg]


class Pair:
    """A scratch audit store holding the two halts of 2026-11, and the engine's file."""

    def __init__(self, tmp: Path, *, engine: bool = True, env: str = "paper") -> None:
        self.audit, self.engine, self.env = tmp / "arc.db", tmp / "engine.db", env
        with contextlib.closing(connect(self.audit)) as conn:
            migrate(conn)
            write_store_env(conn, env, NOW)
            sw = HaltSwitch(HaltRepo(conn))
            sw.halt(
                actor="arc:expiry", reason="TXN not flat", scope=HaltScope.OPENS,
                now=dt.datetime(2026, 11, 20, 15, 45, tzinfo=ET),
            )  # fmt: skip
            sw.halt(
                actor="arc:reconcile", reason="reconciliation 2026-11-23: 1 mismatch(es)",
                now=dt.datetime(2026, 11, 23, 16, 30, tzinfo=ET),
            )  # fmt: skip
        if engine:
            self.init()

    def init(self) -> int:
        return len(files.init_engine_store(self.env, now=NOW, db=self.engine, audit_db=self.audit))

    @property
    def stores(self) -> BothStores:
        return BothStores(_cfg(self.env), db=self.audit, engine_db=self.engine)

    def say(self, text: str, user: str = OWNER) -> str:
        reply = handle_command(text, user=user, stores=self.stores, now=NOW)
        assert reply is not None
        return reply

    def state(self, path: Path) -> HaltState:
        with contextlib.closing(connect(path)) as conn:
            return HaltSwitch(HaltRepo(conn)).state()

    def may_start(self) -> bool:
        files.open_engine_store(self.env, db=self.engine, audit_db=self.audit).close()
        return True


@pytest.fixture
def pair(tmp_path: Path) -> Pair:
    return Pair(tmp_path)


def _refuse_halts(path: Path) -> None:
    """Every write to ``halts`` in this file fails from now on; reads work."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        for verb in ("INSERT", "UPDATE"):
            conn.execute(
                f"CREATE TRIGGER no_{verb} BEFORE {verb} ON halts "
                "BEGIN SELECT RAISE(ABORT, 'disk is full'); END"
            )
        conn.commit()


@pytest.mark.parametrize(
    ("text", "scope", "words"),
    [
        ("!stop opens: vol", HaltScope.OPENS, "Exits still run."),
        ("!stop all vol", HaltScope.ALL, "New trades and exits are stopped"),
        ("!halt vol", HaltScope.ALL, "New trades and exits are stopped"),
    ],
)
def test_a_stop_is_written_to_both_and_never_copied_twice(
    pair: Pair, text: str, scope: HaltScope, words: str
) -> None:
    pair.say("!resume")  # start from no halt, so the reply is about this one
    reply = pair.say(text, user=OTHER)
    assert words in reply and "arc.db" in reply and "engine.db" in reply
    (old,), (new,) = pair.state(pair.audit).active, pair.state(pair.engine).active
    assert old.scope is new.scope is scope
    assert (old.actor, old.reason, old.at) == (new.actor, new.reason, new.at) == (OTHER, "vol", NOW)
    with contextlib.closing(connect(pair.engine)) as conn:
        assert HaltRepo(conn).origins()[new.id] == old.id
    assert pair.init() == 0 and pair.may_start()
    assert pair.stores.status().differences() == []


def test_stop_opens_says_so_when_an_earlier_full_stop_holds_exits(pair: Pair) -> None:
    reply = pair.say("!stop opens")
    assert "Exits do NOT run" in reply and "Exits still run" not in reply


def test_unclear_text_stops_everything_and_says_why(pair: Pair) -> None:
    pair.say("!resume")
    reply = pair.say("!resume opens")
    assert reply.startswith("I could not read that") and "RESUMED" not in reply
    assert pair.state(pair.audit).halted and pair.state(pair.engine).halted
    assert "!resume opens" in pair.state(pair.audit).active[0].reason


def test_resume_clears_both_including_a_halt_only_the_engine_has(pair: Pair) -> None:
    with contextlib.closing(connect(pair.engine)) as conn:
        HaltSwitch(HaltRepo(conn)).halt(actor="arc:engine", reason="quote feed dead", now=NOW)
    reply = pair.say("!resume")
    assert "✅ *RESUMED*" in reply
    assert "cleared 2 halt(s)" in reply and "cleared 3 halt(s)" in reply
    assert "quote feed dead" in reply and "since 2026-11-20 15:45 ET" in reply
    assert not pair.state(pair.audit).active and not pair.state(pair.engine).active
    assert pair.may_start()


@pytest.mark.parametrize("user", [OTHER, "", "arc:reconcile"])
def test_nobody_but_the_owner_resumes_either_store(pair: Pair, user: str) -> None:
    assert "not allowed" in pair.say("!resume", user=user)
    with pytest.raises(ResumeNotAuthorizedError):
        pair.stores.resume(actor=user, now=NOW)
    assert len(pair.state(pair.audit).active) == len(pair.state(pair.engine).active) == 2


def test_status_lists_every_halt_and_every_difference(pair: Pair) -> None:
    text = status_reply(pair.stores.status())
    assert text.count("OPENS (exits still run) since 2026-11-20 15:45 ET by arc:expiry") == 2
    assert text.count("ALL (exits stopped too) since 2026-11-23 16:30 ET by arc:reconcile") == 2
    assert "differ" not in text
    with contextlib.closing(connect(pair.engine)) as conn:
        repo = HaltRepo(conn)
        repo.clear_all(actor=OWNER)
        HaltSwitch(repo).halt(actor="arc:engine", reason="engine only", now=NOW)
    with contextlib.closing(connect(pair.audit)) as conn:
        HaltSwitch(HaltRepo(conn)).halt(actor="U1", reason="audit only", now=NOW)
    text = status_reply(pair.stores.status())
    assert "only in the engine database: engine only" in text
    assert "only in the old database: audit only (run `arc engine init`" in text
    assert "active in the old database, already cleared in the engine database: TXN" in text


def test_status_names_a_halt_cleared_only_in_the_old_store(pair: Pair) -> None:
    with contextlib.closing(connect(pair.audit)) as conn:
        HaltRepo(conn).clear_all(actor=OWNER)
    diffs = pair.stores.status().differences()
    assert len(diffs) == 2 and "not active in the old database" in diffs[0]


def test_no_engine_file_works_as_before_and_makes_none(tmp_path: Path) -> None:
    pair = Pair(tmp_path, engine=False)
    for text in ("!resume", "!stop opens", "!stop all"):
        reply = pair.say(text)
        assert "engine.db): does not exist yet" in reply
        assert "PARTLY" not in reply and "NOT RESUMED" not in reply
    assert "does not exist yet" in status_reply(pair.stores.status())
    assert not pair.engine.exists()
    assert len(pair.state(pair.audit).active) == 2


@pytest.mark.parametrize("kind", ["garbage", "live", "audit"])
def test_an_unreadable_engine_file_is_an_error_not_no_halt(tmp_path: Path, kind: str) -> None:
    pair = Pair(tmp_path, engine=False)
    if kind == "garbage":
        pair.engine.write_bytes(b"not a database" * 500)
    elif kind == "live":  # the wrong environment's engine file
        (tmp_path / "x").mkdir()
        pair.engine = Pair(tmp_path / "x", env="live").engine
    else:
        pair.engine = pair.audit
    before = pair.engine.read_bytes() if kind == "garbage" else b""
    status = pair.stores.status()
    assert status.blocked and "UNREADABLE, treat it as halted" in status_reply(status)
    reply = pair.say("!stop opens")
    assert "ONLY PARTLY STOPPED" in reply and "NOT STOPPED" in reply
    reply = pair.say("!resume")
    assert "*NOT RESUMED*" in reply and "✅" not in reply and "NOT CLEARED" in reply
    if kind == "garbage":
        assert pair.engine.read_bytes() == before


@pytest.mark.parametrize("bad", ["audit", "engine"])
def test_one_failing_write_does_not_stop_the_other(pair: Pair, bad: str) -> None:
    broken, good = getattr(pair, bad), pair.engine if bad == "audit" else pair.audit
    _refuse_halts(broken)
    reply = pair.say("!stop all vol")
    assert "ONLY PARTLY STOPPED" in reply
    label = {"audit": "old", "engine": "engine"}
    other = "engine" if bad == "audit" else "audit"
    assert f"the {label[bad]} database is NOT stopped" in reply
    assert f"In the {label[other]} database only: New trades and exits are stopped" in reply
    assert f"({broken.name}): NOT STOPPED: IntegrityError: disk is full" in reply
    assert len(pair.state(good).active) == 3 and len(pair.state(broken).active) == 2
    reply = pair.say("!resume")
    assert "*NOT RESUMED*" in reply and "✅" not in reply
    assert f"({broken.name}): NOT CLEARED" in reply
    assert not pair.state(good).active and len(pair.state(broken).active) == 2


def test_both_writes_failing_is_a_failed_stop(pair: Pair) -> None:
    _refuse_halts(pair.audit)
    _refuse_halts(pair.engine)
    reply = pair.say("!stop all")
    assert "STOP FAILED" in reply and "are stopped" not in reply.splitlines()[2]


def test_an_engine_write_that_failed_is_copied_by_the_next_init(pair: Pair) -> None:
    result = pair.stores
    result.engine_db = pair.audit  # any file the engine opener refuses
    assert result.stop(actor=OTHER, reason="x", scope=HaltScope.ALL, now=NOW).engine.error
    with pytest.raises(files.EngineStoreError, match="is missing here: x"):
        pair.may_start()
    assert pair.init() == 1 and pair.may_start()


def test_resume_never_says_resumed_while_a_new_halt_is_active(pair: Pair) -> None:
    result = pair.stores.resume(actor=OWNER, now=NOW)
    pair.stores.stop(actor="arc:x", reason="new", scope=HaltScope.OPENS, now=NOW)
    late = halts.BothResult(result.audit, pair.stores.status().engine)
    assert "a new halt came in" in resume_reply(late, by="me")


def test_nothing_to_resume(pair: Pair) -> None:
    pair.say("!resume")
    assert "was not halted" in pair.say("!resume")


def test_a_copy_never_reaches_the_real_engine_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine's default file goes with the default audit store only."""
    pair = Pair(tmp_path)
    monkeypatch.setattr(halts, "engine_db_path", lambda env: pair.engine)
    assert BothStores(_cfg(), db=pair.audit).engine_db is None
    text = status_reply(BothStores(_cfg(), db=pair.audit).status())
    assert "not covered" in text
    monkeypatch.setattr(halts, "default_db_path", lambda env: pair.audit)
    assert BothStores(_cfg(), db=pair.audit).engine_db == pair.engine


# --- the command line ----------------------------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARC_ENV", "paper")
    monkeypatch.setenv("ARC_OWNER_SLACK_USER_ID", OWNER)


@pytest.mark.usefixtures("cli_env")
def test_cli_round_trip(pair: Pair, capsys: pytest.CaptureFixture[str]) -> None:
    on = ["--db", str(pair.audit), "--engine-db", str(pair.engine)]

    def arc(*args: str) -> tuple[int, str]:
        code = main([*args, *on])
        return code, capsys.readouterr().out

    code, out = arc("halt-status")
    assert code == 1 and out.count("TXN not flat") == 2
    code, out = arc("resume", "--actor", OTHER)
    assert code == 2 and "DENIED" in out
    code, out = arc("resume", "--actor", OWNER)
    assert code == 0 and "RESUMED" in out
    assert arc("halt-status")[0] == 0
    code, out = arc("halt", "--actor", OWNER, "--reason", "why", "--scope", "opens")
    assert code == 0 and "OPENS HALTED" in out and "Exits still run" in out
    code, out = arc("slack-command", "--user", OTHER, "--text", "!stop all now")
    assert code == 0 and "EVERYTHING STOPPED" in out
    assert arc("slack-command", "--user", OTHER, "--text", "hello")[0] == 3
    _refuse_halts(pair.engine)
    assert arc("halt", "--actor", OWNER)[0] == 1
    assert arc("resume", "--actor", OWNER)[0] == 1
    # The plugin shows a reply only on exit 0, so a half-done stop must still exit 0 there.
    code, out = arc("slack-command", "--user", OTHER, "--text", "!stop all")
    assert code == 0 and "ONLY PARTLY STOPPED" in out
