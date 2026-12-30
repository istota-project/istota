"""No module may be imported for the first time inside a patched test.

`from istota.config import load_config` at a module's top copies whatever the
name holds at that moment. A test that patches `istota.config.load_config` and
is the first in its process to import such a module leaves its stub there for
good: monkeypatch restores `istota.config` and knows nothing of the copy, so
every later test in the process loads the first one's config (ISSUE-1631).
`tests/conftest.py` imports those modules before any test runs.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

import pytest

import istota

from . import conftest

SRC = Path(istota.__file__).parent

# Names tests patch where they are defined, and that module.
HOMES = {
    "load_config": "istota.config",
    "primary_brain_unavailable": "istota.brain",
    "report_brain_result": "istota.brain",
}

# Loads the ambient config as it is imported, and never uses the name again.
LOADS_AT_IMPORT = {"istota.webui.stack_app"}


def _binds(body: list[ast.stmt], name: str) -> bool:
    """Whether importing the module binds the name: function bodies do not count."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.ImportFrom) and any(a.name == name for a in node.names):
            return True
        for field in ("body", "orelse", "finalbody", "handlers"):
            if _binds(getattr(node, field, []), name):
                return True
    return False


def _module_level_binders(name: str) -> set[str]:
    found = set()
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if name in text and _binds(ast.parse(text).body, name):
            parts = path.relative_to(SRC.parent).with_suffix("").parts
            found.add(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return found - LOADS_AT_IMPORT - {HOMES[name]}


@pytest.mark.parametrize("name", HOMES)
def test_a_module_that_copies_the_name_is_imported_before_the_first_test(name):
    binders = _module_level_binders(name)
    assert binders, f"nothing copies {name} any more; drop it from HOMES"
    assert binders <= set(conftest.IMPORTED_BEFORE_ANY_TEST)

    real = getattr(importlib.import_module(HOMES[name]), name)
    for module in binders:
        assert module in sys.modules, f"{module} is left for a patched test to import first"
        assert getattr(sys.modules[module], name) is real, module
