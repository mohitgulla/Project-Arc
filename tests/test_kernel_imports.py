"""E34.2: what importing the kernel really loads (package ``__init__`` files included).

The import-linter contract "kernel stands alone" checks direct imports; these tests check
the modules a fresh interpreter ends up with.
"""

from __future__ import annotations

import pkgutil
import subprocess
import sys

import pytest

import arc.book

OLD = {"pipeline", "personas", "routines", "experiments", "universe", "ml", "tower", "slack"}
KERNEL = [
    "arc.gate.rules",
    "arc.execution",
    "arc.execution.exits",
    "arc.execution.ladder",
    "arc.broker.registry",
    "arc.broker.regate",
    "arc.reconcile.engine",
    "arc.rules.evaluate",
    "arc.structures",
    "arc.pricing",
    "arc.sizing",
    "arc.context.kinds",
    "arc.context.store",
    "arc.engine_store.files",
    "arc.engine_store.repos",
    *(f"arc.book.{m.name}" for m in pkgutil.iter_modules(arc.book.__path__)),
]


def _loaded(module: str) -> list[str]:
    code = f"import sys, {module}; print(*(m for m in sys.modules if m.startswith('arc.')))"
    out = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    return out.stdout.split()


@pytest.mark.parametrize("module", KERNEL)
def test_the_kernel_loads_no_old_package(module: str) -> None:
    loaded = _loaded(module)
    assert module in loaded
    assert [m for m in loaded if m.split(".")[1] in OLD] == []


def test_control_loads_no_persona_module() -> None:
    loaded = _loaded("arc.control")
    assert "arc.control.effective" in loaded
    assert [m for m in loaded if m.split(".")[1] in {"personas", "pipeline", "ml"}] == []
