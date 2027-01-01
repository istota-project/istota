"""The `claude` CLI's namespace without bwrap, for a test on any platform.

The real launcher and the real handover run. Replaced are bwrap, by a parent that only
starts the command and reports its end as bwrap does (128 + N for a signal), and the
answers only a Linux kernel could give.
"""

from __future__ import annotations

import socket
from pathlib import Path

from istota import executor
from istota.sandbox import cli_proxy, shell_exec
from tests.support.host_stubs import write_stub

_STARTS_THE_COMMAND = """#!/bin/sh
while [ "$1" != -- ]; do shift; done
shift
"$@"
exit $?
"""


def stand_in_for_bwrap(monkeypatch, directory: Path, script: str = _STARTS_THE_COMMAND) -> Path:
    bwrap = directory / "stand-in" / "bwrap"
    bwrap.parent.mkdir(exist_ok=True)
    write_stub(bwrap, script)
    # Without a namespace the launcher's port is this machine's.
    with socket.create_server(("127.0.0.1", 0)) as free:
        monkeypatch.setattr(cli_proxy, "CLI_PROXY_PORT", free.getsockname()[1])
    monkeypatch.setattr(cli_proxy, "_has_own_network", lambda pid: True)
    monkeypatch.setattr(cli_proxy, "_logged", set())
    monkeypatch.setattr(shell_exec, "on_daemon_path", lambda name: str(bwrap))
    monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
    monkeypatch.setattr(executor, "_bwrap_requires_unshare_user", lambda: False)
    return bwrap
