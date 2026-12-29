"""The one parser of the stop and resume commands (E34.4, D221).

Pure text in, result out; nothing is changed here. The ``arc-halt`` gateway plugin only
spots that a message starts with one of these words and hands the whole text to
``arc slack-command``, which parses it here.

- ``!stop opens``: new trades stop, exits run. ``!stop opens: <reason>`` adds a reason.
- ``!stop all [reason]``: everything stops, exits included.
- ``!halt [reason]``: another name for ``!stop all``.
- ``!resume``: clear the halts (owner only; the switch checks that).
- Anything else that starts with one of these words is a ``!stop all``, never a resume.

``!stop opens and exits too`` must not leave exits running, so words after ``opens``
count as a reason only behind a colon, a dash or a bracket.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class CommandVerb(StrEnum):
    """What the message asks for. ``HALT`` is the full stop (``!stop all``)."""

    HALT = "halt"
    STOP_OPENS = "stop opens"
    RESUME = "resume"


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    """Result of parsing a ``!command`` message.

    ``unclear``: the text was not one of the known forms, so it became a full stop.
    """

    verb: CommandVerb
    raw_text: str
    slack_user: str
    reason: str = ""
    unclear: bool = False


#: Leading @mentions, the command word, letters glued to it (``!stopall``), the rest.
#: Slack turns ``!stop`` and ``!resume`` into ``/stop`` and ``/resume`` (Hermes commands).
_COMMAND = re.compile(
    r"^(?:\s*<@[A-Z0-9]+>)*\s*(?P<mark>[!/])(?P<word>halt|stop|resume)"
    r"(?P<glued>[\w-]*)(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_STOP_WHAT = re.compile(r"^(?P<what>all|opens)\b(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
_OPENS_REASON = re.compile(r"^\s*(?:[:(\u2013\u2014]|-+\s)")
_EDGES = " \t\r\n:-\u2013\u2014"


def parse_command(text: str, *, slack_user: str = "") -> ParsedCommand | None:
    """Parse a stop or resume message; ``None`` when it does not start with such a word.

    Case, outer whitespace and leading @mentions are ignored. *slack_user* is the sender's
    id from the platform, carried through.
    """
    m = _COMMAND.match(text or "")
    if m is None or (m["glued"] and m["mark"] == "/"):  # e.g. /stopwatch
        return None
    raw, rest = text.strip(), m["rest"].strip()

    def result(verb: CommandVerb, reason: str = "") -> ParsedCommand:
        return ParsedCommand(verb, raw, slack_user, reason=reason.strip(_EDGES))

    word = "" if m["glued"] else m["word"].lower()
    if word == "halt":
        return result(CommandVerb.HALT, rest)
    if word == "resume" and not rest.strip(" .!"):
        return result(CommandVerb.RESUME)
    if word == "stop" and (what := _STOP_WHAT.match(rest)) is not None:
        if what["what"].lower() == "all":
            return result(CommandVerb.HALT, what["rest"])
        if not what["rest"].strip(" .!") or _OPENS_REASON.match(what["rest"]):
            return result(CommandVerb.STOP_OPENS, what["rest"].strip(" .!"))
    return ParsedCommand(CommandVerb.HALT, raw, slack_user, unclear=True)
