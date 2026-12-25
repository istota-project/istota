"""`tests/support/host_stubs.write_stub`: a stub that is not a new executable.

On macOS every executable file is scanned the first time it runs, about five a
second for the whole machine, so a fixture that writes its stubs afresh is
paced by that scan whatever `-n` says.
"""

import os
import subprocess
import sys

import pytest

from tests.support import host_stubs
from tests.support.host_stubs import stub_text, write_stub

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="stubs are linked on macOS only")


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "store"
    monkeypatch.setattr(host_stubs, "stub_store", lambda: path)
    return path


def _run(path, *args, **kwargs):
    return subprocess.run([str(path), *args], capture_output=True, text=True, timeout=30, **kwargs)


@pytest.mark.parametrize("shebang", ["#!/bin/bash", "#!/bin/sh", "#!/usr/bin/env bash"])
def test_a_shell_stub_sees_its_name_arguments_stdin_and_exit_code(store, tmp_path, shebang):
    stub = tmp_path / "docker"
    write_stub(stub, f'{shebang}\necho "$(basename "$0")|$#|$2|$(cat)"\nexit 7\n')
    result = _run(stub, "a", "b c", input="in")
    assert (result.returncode, result.stdout) == (7, "docker|2|b c|in\n")


def test_a_python_stub_runs(store, tmp_path):
    stub = tmp_path / "tool"
    write_stub(stub, f"#!{sys.executable}\nimport sys\nprint(sys.argv[1])\n")
    assert _run(stub, "x").stdout == "x\n"


def test_a_stub_found_on_path_runs(store, tmp_path):
    write_stub(tmp_path / "mytool", "#!/bin/bash\necho found\n")
    result = subprocess.run(
        ["/bin/bash", "-c", "mytool"], capture_output=True, text=True,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, timeout=30,
    )
    assert result.stdout == "found\n"


def test_two_stubs_and_a_rewrite_do_not_affect_each_other(store, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    write_stub(one, "#!/bin/bash\necho one\n")
    write_stub(two, "#!/bin/bash\necho two\n")
    write_stub(one, "#!/bin/bash\necho changed\n")
    assert (_run(one).stdout, _run(two).stdout) == ("changed\n", "two\n")


@pytest.mark.parametrize("text", ["#!/bin/bash\necho one\n", "#!/usr/bin/env python3\nprint(1)\n"])
def test_the_text_of_a_stub_is_what_it_was_given(store, tmp_path, text):
    write_stub(tmp_path / "one", text)
    assert stub_text(tmp_path / "one") == text


@darwin_only
def test_shell_stubs_of_different_text_share_one_executable(store, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    write_stub(one, "#!/bin/bash\necho one\n")
    write_stub(two, "#!/bin/bash\necho two\n")
    assert one.stat().st_ino == two.stat().st_ino


@darwin_only
@pytest.mark.requires_dac
def test_writing_over_a_stub_fails_and_leaves_the_shared_file_alone(store, tmp_path):
    """The file is shared by every test that uses the stub, so a plain
    write_text over it has to be an error and not a change to all of them."""
    one, two = tmp_path / "one", tmp_path / "two"
    write_stub(one, "#!/bin/bash\necho one\n")
    write_stub(two, "#!/bin/bash\necho two\n")
    with pytest.raises(PermissionError):
        one.write_text("#!/bin/bash\necho broken\n")
    assert _run(two).stdout == "two\n"


@darwin_only
def test_a_damaged_shared_file_is_replaced(store, tmp_path):
    write_stub(tmp_path / "one", "#!/bin/bash\necho one\n")
    (shared,) = store.iterdir()
    shared.chmod(0o755)
    shared.write_text("#!/bin/bash\necho damaged\n")
    write_stub(tmp_path / "two", "#!/bin/bash\necho two\n")
    assert _run(tmp_path / "two").stdout == "two\n"


def test_a_stub_that_cannot_be_linked_is_written_whole(store, tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("no links here")

    monkeypatch.setattr(os, "link", refuse)
    write_stub(tmp_path / "one", "#!/bin/bash\necho one\n")
    assert _run(tmp_path / "one").stdout == "one\n"
