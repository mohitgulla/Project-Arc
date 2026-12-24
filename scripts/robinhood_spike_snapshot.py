"""E29.2 Q1: build the committed tools/list fixture from a live snapshot + diff it.

    .venv/bin/arc robinhood tools --snapshot <scratch>/tools_list_live.json
    .venv/bin/python scripts/robinhood_spike_snapshot.py <scratch>/tools_list_live.json \
        --catalog <scratch>/catalog.json --report <scratch>/q1_report.json

Writes ``tests/fixtures/robinhood/tools_list.json``: every tool the server offers
with its ``name``, ``inputSchema`` and ``annotations`` verbatim; the allow-listed
tools also keep ``description`` and ``outputSchema`` (the answer shapes E29.3/E29.4
parse). Other tools' descriptions/output schemas are dropped to keep the file small
(the full snapshot is ~1.2 MB). The schema-lock hash covers only allow-listed
``inputSchema`` objects, so dropping the rest does not change it.

The report diffs the live list against the E29.1 hand-built fixture (git ``HEAD``
copy, before this script overwrites it) and against the owner's official catalog
(``catalog.json``, optional).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from arc.broker.robinhood.schema_snapshot import schema_hash  # noqa: E402
from arc.broker.robinhood.tools import ALLOWED_TOOLS, check_models_against  # noqa: E402

FIXTURE = REPO / "tests/fixtures/robinhood/tools_list.json"


def slim(tool: dict) -> dict:
    keep = {"name", "inputSchema", "annotations"}
    if tool["name"] in ALLOWED_TOOLS:
        keep |= {"description", "outputSchema"}
    return {k: v for k, v in tool.items() if k in keep and v is not None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot", type=Path)
    ap.add_argument("--catalog", type=Path)
    ap.add_argument("--report", type=Path, required=True)
    ap.add_argument("--base", default="origin/main", help="git rev of the hand-built fixture")
    a = ap.parse_args()
    snap = json.loads(a.snapshot.read_text())
    live = sorted(snap["tools"], key=lambda t: t["name"])
    old_raw = subprocess.run(
        ["git", "show", f"{a.base}:tests/fixtures/robinhood/tools_list.json"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    old = {t["name"]: t for t in json.loads(old_raw)["tools"]}
    by = {t["name"]: t for t in live}
    rep: dict = {"source": snap.get("_source"), "live_tools": len(live)}
    rep["vs_hand_built"] = {
        "hand_built_tools": len(old),
        "missing_on_server": sorted(set(old) - set(by)),
        "new_on_server": sorted(set(by) - set(old)),
        "allow_listed_input_schema_changed": sorted(
            n for n in ALLOWED_TOOLS if old.get(n, {}).get("inputSchema") != by[n]["inputSchema"]
        ),
        "allow_listed_property_changes": {
            n: {
                "added": sorted(
                    set(by[n]["inputSchema"].get("properties", {}))
                    - set(old.get(n, {}).get("inputSchema", {}).get("properties", {}))
                ),
                "removed": sorted(
                    set(old.get(n, {}).get("inputSchema", {}).get("properties", {}))
                    - set(by[n]["inputSchema"].get("properties", {}))
                ),
                "required": [
                    old.get(n, {}).get("inputSchema", {}).get("required"),
                    by[n]["inputSchema"].get("required"),
                ],
            }
            for n in sorted(ALLOWED_TOOLS)
        },
        "hand_built_hash": schema_hash(list(old.values())),
    }
    if a.catalog:
        cat = {t["name"]: t for t in json.loads(a.catalog.read_text())["tools"]}
        builtin = {n for n, t in cat.items() if t.get("availability") == "builtin_only"}
        rep["vs_catalog"] = {
            "catalog_tools": len(cat),
            "missing_on_server": sorted(set(cat) - set(by)),
            "missing_in_catalog": sorted(set(by) - set(cat)),
            "builtin_only_but_offered": sorted(builtin & set(by)),
            "builtin_only_and_absent": sorted(builtin - set(by)),
            "allow_listed_policy": {
                n: cat.get(n, {}).get("arc_policy") for n in sorted(ALLOWED_TOOLS)
            },
        }
    rep["model_drift"] = check_models_against(live)
    rep["live_hash"] = schema_hash(live)
    doc = {
        "_source": f"{snap.get('_source')}; slimmed by scripts/robinhood_spike_snapshot.py "
        "(non-allow-listed tools keep name/inputSchema/annotations only)",
        "tools": [slim(t) for t in live],
    }
    FIXTURE.write_text(json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
    fixture_tools = json.loads(FIXTURE.read_text())["tools"]
    assert schema_hash(fixture_tools) == rep["live_hash"]
    rep["fixture_bytes"] = FIXTURE.stat().st_size
    a.report.write_text(json.dumps(rep, indent=1, sort_keys=True) + "\n")
    print(json.dumps({k: v for k, v in rep.items() if k != "vs_hand_built"}, indent=1))
    print(
        "hand-built:",
        json.dumps(
            {k: v for k, v in rep["vs_hand_built"].items() if k != "allow_listed_property_changes"},
            indent=1,
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
