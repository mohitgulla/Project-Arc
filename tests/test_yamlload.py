"""The C-backed YAML reader returns exactly what ``yaml.safe_load`` does."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from arc.utils import yamlload

REPO = Path(__file__).resolve().parent.parent


def test_uses_the_c_parser_here() -> None:
    assert yaml.__with_libyaml__
    assert yamlload._LOADER is yaml.CSafeLoader


def test_every_config_file_loads_the_same() -> None:
    files = [p for ext in ("yaml", "yml") for p in (REPO / "config").rglob(f"*.{ext}")]
    assert files
    for p in files:
        text = p.read_text()
        # repr also tells 1 from 1.0 and True, and keeps key order
        assert repr(yamlload.safe_load(text)) == repr(yaml.safe_load(text)), p


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# only a comment\n",
        "a: 1\na: 2\n",
        "on: yes\noff: ~\n",
        "d: 2026-12-24\nt: 10:30\ne: 1e3\nf: 1.0e+3\no: 010\n",
        "x: &b {k: [1, 2]}\ny:\n  <<: *b\n  z: 3\n",
        's: |\n  two\n  lines\nu: "caf\\u00e9 \u2713"\n',
    ],
)
def test_edge_cases_load_the_same(text: str) -> None:
    assert repr(yamlload.safe_load(text)) == repr(yaml.safe_load(text))


@pytest.mark.parametrize("text", ["a: [1, 2", "a: b: c", "\tx: 1", "!!python/name:os.system x"])
def test_bad_or_unsafe_input_is_still_a_yaml_error(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        yamlload.safe_load(text)


def test_arc_reads_yaml_only_through_this_module() -> None:
    direct = [
        str(p.relative_to(REPO))
        for p in (REPO / "arc").rglob("*.py")
        if p.name != "yamlload.py"
        and ("yaml.safe_load(" in p.read_text() or "yaml.load(" in p.read_text())
    ]
    assert direct == []
