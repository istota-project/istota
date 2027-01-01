"""What the ``claude`` CLI runs in place of a server the daemon runs for it.

``python -I -m istota.sandbox.stdio_relay SOCKET`` hands its stdin, stdout and
stderr to whoever listens on ``SOCKET`` and waits for that end to close. Every
case runs the real relay as a subprocess; the listener here plays the daemon.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_TIMEOUT = 30.0
SENTINEL_NAME = "ISTOTA_RELAY_TEST_SECRET"
SENTINEL_VALUE = "relay-env-canary-value"
MODULE = ["-I", "-m", "istota.sandbox.stdio_relay"]


@pytest.fixture
def listener():
    path = Path(tempfile.gettempdir()) / f"istota-test-relay-{os.getpid()}.sock"
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        sock.listen(1)
        sock.settimeout(_TIMEOUT)
        yield sock
    path.unlink(missing_ok=True)


@pytest.fixture
def relay(listener):
    started = []

    def start(*args) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, *(args or [*MODULE, listener.getsockname()])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, SENTINEL_NAME: SENTINEL_VALUE},
        )
        started.append(proc)
        return proc

    yield start
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()


def _accept(listener) -> tuple[socket.socket, list[int]]:
    conn, _ = listener.accept()
    conn.settimeout(_TIMEOUT)
    _, fds, _, _ = socket.recv_fds(conn, 16, 8)
    return conn, fds


def test_it_hands_over_its_three_descriptors_and_ends_with_the_server(listener, relay):
    proc = relay()
    conn, fds = _accept(listener)
    assert len(fds) == 3
    proc.stdin.write(b"asked\n")
    proc.stdin.flush()
    assert os.read(fds[0], 64) == b"asked\n"
    os.write(fds[1], b"answered")
    os.write(fds[2], b"said")
    # The relay holds neither pipe any more, or this would wait for it.
    os.close(fds[1])
    assert proc.stdout.read() == b"answered"
    assert proc.poll() is None

    conn.close()
    assert proc.wait(timeout=_TIMEOUT) == 0
    os.close(fds[2])
    assert proc.stderr.read() == b"said"
    os.close(fds[0])


def test_the_end_of_the_callers_stdin_reaches_the_server(listener, relay):
    proc = relay()
    conn, fds = _accept(listener)
    proc.stdin.close()
    assert os.read(fds[0], 1) == b""
    for fd in fds:
        os.close(fd)
    conn.close()
    proc.stdin = None


def test_its_environment_is_gone_before_it_hands_anything_over(listener, relay):
    probe = (
        "import json, os, sys\n"
        "from istota.sandbox import stdio_relay as m\n"
        "real = m.socket.send_fds\n"
        "def send(*args):\n"
        "    os.write(1, json.dumps(dict(os.environ)).encode())\n"
        "    return real(*args)\n"
        "m.socket.send_fds = send\n"
        "sys.exit(m.main(sys.argv[1:]))\n"
    )
    proc = relay("-I", "-c", probe, listener.getsockname())
    conn, fds = _accept(listener)
    for fd in fds:
        os.close(fd)
    assert proc.stdout.read() == b"{}"
    conn.close()


def test_sigint_ends_it_without_a_word(listener, relay):
    """How the pinned CLI ends its servers, on a stderr the brain reads."""
    proc = relay()
    conn, fds = _accept(listener)
    for fd in fds:
        os.close(fd)
    proc.send_signal(signal.SIGINT)
    assert proc.wait(timeout=_TIMEOUT) == -signal.SIGINT
    assert proc.stderr.read() == b""
    conn.close()


@pytest.mark.parametrize("args", [[], ["/nowhere/a.sock"], ["a", "b"]])
def test_a_refusal_is_one_line_and_exit_2(args):
    proc = subprocess.run(
        [sys.executable, *MODULE, *args], stdin=subprocess.DEVNULL, capture_output=True,
        env={**os.environ, SENTINEL_NAME: SENTINEL_VALUE}, timeout=_TIMEOUT,
    )
    assert proc.returncode == 2
    assert proc.stdout == b""
    assert proc.stderr.startswith(b"istota stdio relay: ") and proc.stderr.count(b"\n") == 1
    assert SENTINEL_VALUE.encode() not in proc.stderr
