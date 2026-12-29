"""PR bodies the strategy-lane check and both reviewers' copies of its parser must read alike."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

from hypothesis import strategies as st

BODIES = [
    "",
    "Summary\n\nStudy: s1-v1, s2-v1\n",
    "- **Study:** `s1-v2`\r\n",
    "* study : a b,c , a",
    "> STUDY: x\nStudy: y",
    "Study:\nStudy: z",
    "Fix: the OCC fee changed",
    "**Fix:** `a_b` was __wrong__\nFix: second",
    "- fix: none\n- FIX: n/a\n- Fix: real reason",
    "Fix:",
    "Fix: <reason>",
    "Fix: TBD.",
    "Fix: --",
    "a Fix: x and a Study: y",
    "Bugfix: x\nprefix study: y",
    "Study: s1-v1\nFix: both",
    "XP-advisory: none",
]
_LINE = st.lists(
    st.sampled_from(
        ["study", "Study", "fix", "FIX", ":", " ", "- ", "* ", "> ", "**", "`", ",", "s1-v1",
         "none", "n/a", "<x>", "a reason", ".", "XP-advisory", "\r", "\t"]
    ),
    max_size=8,
).map("".join)  # fmt: skip
ANY_BODY = st.lists(_LINE, max_size=6).map("\n".join)


def load_check() -> Any:
    """``scripts/strategy_lane_check.py`` as a module."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "strategy_lane_check.py"
    spec = importlib.util.spec_from_file_location("strategy_lane_check_bodies", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod
