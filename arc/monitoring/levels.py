"""Which health findings are a real failure (E32.5).

``failed`` turns the health check red and sends the off-machine (phone) alert. A check that
is always red hides the next fault, so ``failed`` is kept for "Arc stopped, is not watching
positions, or is not protected". The findings below are lowered to ``degraded``: they still
post in ``#project-arc`` once, but the phone stays quiet. A finding not listed here keeps the
severity its check gave it, so a new check is loud until someone decides otherwise.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arc.monitoring.checks import CheckResult, Finding, Severity

#: Alert-key prefixes that need a look, not a phone alert.
DEGRADED_PREFIXES: tuple[str, ...] = (
    "missed:",  # one late or missed slot; listed for a day after it happened
    "tick_slow",  # still ticking
    "coverage:",  # data lists and research logs, except KEEP_FAILED
    "feed:part:",
    "feed:oi:",
    "feed:tier:",
    "feed:symbol_master",
    "feed:earnings_robinhood",
    "feed:macro_dates:",  # E32.3: entries wait while a date is unknown, exits do not
    "iv_crosscheck",
    "remote_hermes",  # a web page is down; trading and alerts are not
    "remote_tower",
)
#: Slot coverage of the jobs that watch positions and orders.
KEEP_FAILED = frozenset(
    {"coverage:monitor", "coverage:positions.evaluate", "coverage:broker.reattach"}
)

_RANK: dict[Severity, int] = {"ok": 0, "degraded": 1, "failed": 2}


def _level(f: Finding) -> Severity:
    if f.severity != "failed" or f.key in KEEP_FAILED:
        return f.severity
    # A run whose process is gone is a leftover row, not a job that hangs.
    if f.key.startswith("stuck:") and f.detail.get("pid_alive") is False:
        return "degraded"
    return "degraded" if f.key.startswith(DEGRADED_PREFIXES) else "failed"


def grade(results: list[CheckResult]) -> list[CheckResult]:
    """*results* with each finding at its level and each check at its worst finding."""
    out: list[CheckResult] = []
    for r in results:
        if not r.findings:
            out.append(r)
            continue
        findings = tuple(replace(f, severity=_level(f)) for f in r.findings)
        worst = max((f.severity for f in findings), key=_RANK.__getitem__)
        out.append(replace(r, severity=worst, findings=findings))
    return out
