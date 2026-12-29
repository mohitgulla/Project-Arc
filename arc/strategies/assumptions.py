"""Hashes of the cost and exit files a study ran with (E34.6).

``study_paths`` in ``config/strategy_lane.yaml`` lists them. A study's result line in the trial
log carries their hashes, so CI can tell whether a changed file is the one that was tested.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from arc.utils.hashing import document_hash
from arc.utils.yamlload import safe_load

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["LANE_FILE", "assumption_hashes", "content_hash"]

LANE_FILE = "config/strategy_lane.yaml"


def content_hash(path: str, data: bytes) -> str:
    """Of the values for YAML, so comments and key order do not count; else of the bytes."""
    if path.endswith((".yaml", ".yml")):
        return document_hash(safe_load(data))
    return hashlib.sha256(data).hexdigest()


def assumption_hashes(root: Path) -> dict[str, str]:
    """``path -> hash`` of every listed file in the checkout *root*."""
    lane = root / LANE_FILE
    if not lane.is_file():
        return {}
    paths = safe_load(lane.read_bytes())["study_paths"]
    return {p: content_hash(p, (root / p).read_bytes()) for p in paths if (root / p).is_file()}
