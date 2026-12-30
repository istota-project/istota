"""What the devbox supervisor says about a home volume that `dev` cannot write.

Docker seeds a named volume from the image only while the volume is empty, so a
`/home/dev` volume from a build with another `DEV_UID` keeps its old owner, and
every build in it fails with EACCES and nothing that names a uid. Nothing in the
container can repair that: it has no route to root (#1626). So the supervisor
says what is wrong and what to run on the machine.

The shell is executed rather than pattern-matched, with `id` and `stat` stubbed
so that it runs the same with no `dev` account and with BSD `stat`.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.support.host_stubs import write_stub

REPO = Path(__file__).resolve().parent.parent
SUPERVISOR = REPO / "docker" / "devbox" / "scripts" / "istota-exec-run"


def _run_check(tmp_path: Path, *, owner: int) -> str:
    """`check_home_ownership` with `dev` at 4242:4242, and what it logged.

    The supervisor ends in an unconditional `main "$@"`, so this sources a copy
    without that line and then sets `HOME_DIR`, which the script itself does not
    make configurable.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    home = tmp_path / "home-dev"
    home.mkdir()
    write_stub(bindir / "id", "#!/bin/sh\necho 4242\n")
    write_stub(bindir / "stat", f"#!/bin/sh\necho {owner}\n")

    body = SUPERVISOR.read_text().replace('\nmain "$@"\n', "\n")
    assert 'main "$@"' not in body, "the harness must not run the supervisor loop"
    stripped = tmp_path / "supervisor.sh"
    stripped.write_text(body)
    driver = tmp_path / "driver.sh"
    driver.write_text(f'. {stripped}\nHOME_DIR="{home}"\ncheck_home_ownership\n')

    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
    proc = subprocess.run(
        ["sh", str(driver)], capture_output=True, text=True, env=env, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stderr


@pytest.mark.parametrize("owner, said", [(501, True), (4242, False)])
def test_a_home_dev_does_not_own_is_named_with_its_remedy(tmp_path, owner, said):
    err = _run_check(tmp_path, owner=owner)
    assert ("owned by 501:501, dev is 4242:4242" in err) is said
    assert ("chown -R 4242:4242" in err) is said


def test_nothing_in_the_image_asks_for_root():
    """`sudo` cannot work in the container the stack renders, so a script that
    calls it would only fail later and less clearly."""
    for name in ("istota-exec-run", "istota-exec-serve"):
        assert "sudo" not in (SUPERVISOR.parent / name).read_text(), name
    assert "sudo" not in (REPO / "docker" / "devbox" / "Dockerfile").read_text()
