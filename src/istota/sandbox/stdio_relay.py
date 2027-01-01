"""The command the ``claude`` CLI runs for an MCP server that the daemon runs.

``python -I -m istota.sandbox.stdio_relay SOCKET`` sends its stdin, stdout and
stderr over the Unix socket, lets go of the first two and waits until the
other end closes. The server on that end then reads and writes the CLI's own
pipes, so no message passes through here, and it sees the end of its stdin
when the CLI closes it or dies.

The environment goes first, since the CLI hands every MCP server its own,
credential included. SIGINT, which is how the CLI ends a server, ends this
without a traceback. A refusal exits 2 with one line on stderr.

stdlib-only, as ``tool_launcher`` is. ``tests/test_stdio_relay.py``.
"""

from __future__ import annotations

import os
import signal
import socket
import sys

_EXIT_REFUSED = 2


def _refuse(reason: str) -> int:
    print(f"istota stdio relay: {reason}", file=sys.stderr)
    return _EXIT_REFUSED


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    os.environ.clear()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if len(args) != 1:
        return _refuse("usage: SOCKET")
    with socket.socket(socket.AF_UNIX) as sock:
        try:
            sock.connect(args[0])
            socket.send_fds(sock, [b"F"], [0, 1, 2])
        except OSError as exc:
            return _refuse(f"cannot hand over the stdio: {exc.strerror or exc}")
        null = os.open(os.devnull, os.O_RDWR)
        os.dup2(null, 0)
        os.dup2(null, 1)
        try:
            sock.recv(1)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
