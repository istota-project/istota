"""`scripts/bump-baileys.sh` refuses a version it must not pin (#1010).

Only the refusals run here: the rest of the script needs npm, the registry and
Docker. Each case runs a copy of the script in a scratch tree laid out like the
repository, so a refusal that came too late changes nothing real, and the
assertion is that the manifest and lockfile are byte-identical afterwards.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "bump-baileys.sh"
SIDECAR = Path("docker") / "whatsapp-baileys"


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy2(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    (tmp_path / SIDECAR).mkdir(parents=True)
    for name in ("package.json", "package-lock.json"):
        shutil.copy2(REPO / SIDECAR / name, tmp_path / SIDECAR / name)
    return tmp_path


def _bump(tree: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(tree / "scripts" / SCRIPT.name), *args],
        capture_output=True, text=True, timeout=30, cwd=tree,
    )


def _snapshot(tree: Path) -> dict[str, bytes]:
    return {name: (tree / SIDECAR / name).read_bytes() for name in ("package.json", "package-lock.json")}


def test_the_script_is_executable():
    assert SCRIPT.stat().st_mode & 0o111


@pytest.mark.parametrize("args,said", [
    ((), "usage"),
    (("7.0.0", "extra"), "usage"),
    (("6.7.24",), "below 7"),
    (("6.17.16",), "below 7"),
    (("^7.0.0",), "exact version"),
    (("7.0",), "exact version"),
    (("latest",), "exact version"),
    (("7.0.0; touch pwned",), "exact version"),
])
def test_a_version_it_must_not_pin_is_refused_before_anything_changes(tree, args, said):
    before = _snapshot(tree)

    result = _bump(tree, *args)

    assert result.returncode != 0
    assert said in (result.stdout + result.stderr).lower()
    assert _snapshot(tree) == before
    assert not (tree / "pwned").exists()
    assert not (tree / SIDECAR / "node_modules").exists()
