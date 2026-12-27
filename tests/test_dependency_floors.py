"""Minimum versions of packages that parse bytes from outside or files a person writes.

The floor is declared in `pyproject.toml`, so a later resolve cannot go under
it, and `uv.lock` is what an image installs. Both are read here. The npm
packages have a floor on the lock alone: `npm ci` installs exactly that.
"""

import json
import re
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

FLOORS = {
    # The Nextcloud sign-in and the Google connection.
    "authlib": "1.9.1",
    # The decoder httpx and requests use for `Content-Encoding: br`.
    "brotli": "1.2.1",
    # The CA roots httpx and requests trust.
    "certifi": "2026.10.18",
    # Every image somebody sends.
    "pillow": "13.0.0",
    # Every upload and form post to the web UI.
    "python-multipart": "0.0.31",
    # The web UI's requests, before any route sees them.
    "starlette": "1.3.1",
    # Every TOML file. 2.4.0 is the first that reads TOML 1.1; with an older one a
    # CRON.md or config.toml written in it stops loading.
    "tomli": "2.4.0",
    # Every answer to a `requests` call.
    "urllib3": "2.8.1",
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


NPM_FLOORS = {
    # Every message in the web chat is rendered with these two.
    ("web", "markdown-it"): "14.4.0",
    ("web", "linkify-it"): "5.0.4",
    # Pictures sent over WhatsApp, and the socket they arrive on.
    ("docker/whatsapp-baileys", "sharp"): "0.35.5",
    ("docker/whatsapp-baileys", "ws"): "8.23.4",
}


@pytest.mark.parametrize("project,name", sorted(NPM_FLOORS))
def test_the_npm_lock_is_at_or_over_the_floor(project, name):
    packages = json.loads((REPO / project / "package-lock.json").read_text())["packages"]
    locked = [p["version"] for path, p in packages.items() if path.split("node_modules/")[-1] == name]

    assert locked, f"{name} is not in {project}/package-lock.json"
    assert all(_release(v) >= _release(NPM_FLOORS[project, name]) for v in locked), locked
