"""The command that becomes the ``claude`` CLI inside its network namespace.

``python -I -m istota.sandbox.cli_launcher SOCKET PORT -- ARGV...``, started by
`cli_proxy` behind a bwrap that took the network away. It listens on
``127.0.0.1:PORT``, sends that listener over the Unix socket, waits for one
byte and execs ``ARGV``. A socket stays in the namespace it was made in, so the
daemon then answers on this loopback and dials from its own network, and the CLI
never runs before its proxy listens.

The environment and the stdio are the CLI's and are passed on as they are. No
process and no descriptor is left behind. A refusal exits 2 with one line on
stderr.

stdlib-only, as ``tool_launcher`` is. ``tests/test_cli_namespace.py``.
"""

from __future__ import annotations

import os
import signal
import socket
import sys

_EXIT_REFUSED = 2
LISTEN_BACKLOG = 32
HANDOVER_TIMEOUT_SECONDS = 10


def _refuse(reason: str) -> int:
    print(f"istota cli launcher: {reason}", file=sys.stderr)
    return _EXIT_REFUSED


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 4 or not args[1].isdigit() or args[2] != "--":
        return _refuse("usage: SOCKET PORT -- ARGV...")
    path, port, command = args[0], int(args[1]), args[3:]
    if not os.path.isabs(command[0]):
        return _refuse("the command must be an absolute path")
    try:
        listener = socket.create_server(("127.0.0.1", port), backlog=LISTEN_BACKLOG)
    except (OSError, OverflowError) as exc:
        return _refuse(f"cannot listen on 127.0.0.1:{port}: {getattr(exc, 'strerror', None) or exc}")
    with listener, socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(HANDOVER_TIMEOUT_SECONDS)
        try:
            sock.connect(path)
            socket.send_fds(sock, [b"L"], [listener.fileno()])
            answer = sock.recv(1)
        except OSError as exc:
            return _refuse(f"cannot hand over the listener: {exc.strerror or exc}")
        if answer != b"K":
            return _refuse("the daemon did not take the listener")
    # Python ignores these two, and the CLI would go on ignoring them.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    try:
        os.execve(command[0], command, os.environ)
    except OSError as exc:
        return _refuse(f"cannot run {command[0]}: {exc.strerror}")


if __name__ == "__main__":
    sys.exit(main())
