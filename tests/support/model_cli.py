"""A `claude` that refuses to run, for the front of every test's PATH.

Any code path that starts the CLI brain (the speech gate, conversation triage,
the health explainer) otherwise finds the developer's signed-in `claude` and
spends their subscription: the speech gate alone made about 1,170 real calls on
2026-12-26. Blocked at the binary rather than per caller, so a new caller and a
child process are covered as well. The caller sees a CLI that failed, which is
a failure each one already handles.

A test that wants an answer patches its completer or puts its own `claude`
ahead of this one, as `tests/support/fake_claude_cli.py`'s users do.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from .host_stubs import write_stub

STUB_DIR_NAME = "no-real-claude"
REFUSAL = "istota tests: the real claude CLI is blocked outside the live tier"


def write_refusing_claude(directory: Path) -> None:
    write_stub(directory / "claude", f"#!/bin/sh\necho '{REFUSAL}' >&2\nexit 127\n")


@contextmanager
def no_real_claude(node, directory: Path) -> Iterator[None]:
    """Put `directory` first on PATH, unless `node` is a `live` tier module."""
    if node.get_closest_marker("live"):
        yield
        return
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv("PATH", str(directory), prepend=os.pathsep)
        yield
