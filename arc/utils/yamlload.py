"""The one YAML reader: ``yaml.safe_load`` on libyaml's C parser, several times faster.

Same safe tag set, same result and still a ``yaml.YAMLError`` on bad input. Falls back to
the pure-Python loader when PyYAML was built without libyaml.
"""

from __future__ import annotations

from typing import Any

import yaml

_LOADER: type[Any] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def safe_load(text: str | bytes) -> Any:
    return yaml.load(text, Loader=_LOADER)  # noqa: S506 - a SafeLoader
