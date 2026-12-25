"""Minimum versions of packages that parse bytes from outside.

The floor is declared in `pyproject.toml`, so a later resolve cannot go under
it, and `uv.lock` is what an image installs. Both are read here.
"""

import re
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

FLOORS = {
    # The decoder httpx and requests use for `Content-Encoding: br`.
    "brotli": "1.2.1",
    # Every image somebody sends.
    "pillow": "13.0.0",
}


def _release(version: str) -> tuple[int, ...]:
    """`1.2.1` as `(1, 2, 1)`; a pre-release or a local suffix is not read."""
    assert re.fullmatch(r"\d+(\.\d+)*", version), version
    return tuple(int(part) for part in version.split("."))


def _declared_floors(name: str) -> list[str]:
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    lines = list(project["dependencies"])
    for extra in project["optional-dependencies"].values():
        lines += extra
    found = []
    for line in lines:
        if re.match(r"[\w.-]+", line).group(0).lower() == name:
            found += re.findall(r">=\s*([\d.]+)", line)
    return found


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_the_lock_is_at_or_over_the_floor(name):
    packages = tomllib.loads((REPO / "uv.lock").read_text())["package"]
    locked = [p["version"] for p in packages if p["name"] == name]

    assert locked, f"{name} is not in uv.lock"
    assert all(_release(v) >= _release(FLOORS[name]) for v in locked), locked


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_the_project_declares_the_floor(name):
    declared = _declared_floors(name)

    assert declared, f"pyproject.toml declares no floor for {name}"
    assert all(_release(v) >= _release(FLOORS[name]) for v in declared), declared
