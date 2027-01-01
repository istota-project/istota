"""The `claude` CLI's network namespace: the launcher, and the daemon's side of it.

`sandbox.cli_launcher` opens the listener inside the namespace and hands it to
`sandbox.cli_proxy`, which serves it from the daemon's network. Here the real launcher
runs with no bwrap around it, on any platform, and the check that it has a network of its
own is replaced. `tests/linux/test_cli_namespace.py` has both for real.
"""

import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from istota import executor
from istota.sandbox import cli_proxy, network_proxy, shell_exec
from istota.sandbox.cli_proxy import held_to_endpoint

_TIMEOUT = 30
OTHER_HOST = "telemetry.example:443"
MODULE = [sys.executable, "-I", "-m", "istota.sandbox.cli_launcher"]

#: Stands for the CLI: asks the proxy it was told of for a host that is not the endpoint.
ASKS = f"""#!{sys.executable}
import os, socket, sys
from urllib.parse import urlsplit
own = urlsplit(os.environ["https_proxy"])
with socket.create_connection((own.hostname, own.port), timeout=10) as sock:
    sock.sendall(b"CONNECT {OTHER_HOST} HTTP/1.1\\r\\n\\r\\n")
    print(os.getpid(), sys.argv[1:], sock.recv(4096).split(b"\\r\\n")[0].decode(), flush=True)
    sys.stdin.read()
"""


@pytest.fixture(autouse=True)
def no_bwrap(monkeypatch):
    """A port that is free here, and answers for what only a Linux host could say."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        monkeypatch.setattr(cli_proxy, "CLI_PROXY_PORT", free.getsockname()[1])
    monkeypatch.setattr(cli_proxy, "_has_own_network", lambda pid: True)
    monkeypatch.setattr(cli_proxy, "PEER_REGISTRATION_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(cli_proxy, "_logged", set())
    monkeypatch.setattr(shell_exec, "on_daemon_path", lambda name: f"/opt/{name}")
    monkeypatch.setattr(executor, "_bwrap_requires_unshare_user", lambda: False)


@pytest.fixture
def program(tmp_path):
    """Puts a program called `claude` on a PATH of its own, and returns that environment."""
    def write(text=ASKS):
        path = tmp_path / "bin" / "claude"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
        return {"PATH": f"{path.parent}:/usr/bin:/bin", "CLAUDE_CODE_OAUTH_TOKEN": "t"}
    return write


@pytest.fixture
def launch():
    """Runs a held argv without the bwrap in front."""
    started = []

    def start(held, *, register=True):
        proc = subprocess.Popen(
            held.argv[held.argv.index("--") + 1:], env=held.env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        started.append(proc)
        if register:
            held.started(proc.pid)
        return proc

    yield start
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()


def _hold(env, tmp_path, argv=("claude", "-p", "hi")):
    return held_to_endpoint(list(argv), env, cwd=tmp_path, namespace=True)


def _socket_path(held):
    return held.argv[held.argv.index("istota.sandbox.cli_launcher") + 1]


def _hand_over(held, *fds):
    """What the daemon answers this process, when it plays the launcher."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(_TIMEOUT)
        sock.connect(_socket_path(held))
        try:
            if fds:
                socket.send_fds(sock, [b"L"], fds)
            else:
                sock.sendall(b"L")
            return sock.recv(1)
        except OSError:
            # Linux resets a connection that is closed with something unread.
            return b""


def _ask(port):
    """What the proxy on ``port`` answers for a host that is not the endpoint."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(f"CONNECT {OTHER_HOST} HTTP/1.1\r\n\r\n".encode())
        return sock.recv(4096).split(b"\r\n")[0].decode()


def _sockets_left():
    return list(Path(tempfile.gettempdir()).glob(f"istota-cli-{os.getpid()}-*.sock"))


class TestWhatIsStarted:
    @pytest.mark.parametrize("flag", [False, True])
    def test_the_network_is_unshared_and_nothing_else(self, program, tmp_path, monkeypatch, flag):
        monkeypatch.setattr(executor, "_bwrap_requires_unshare_user", lambda: flag)
        env = program()
        with _hold(env, tmp_path) as held:
            assert held.argv == [
                "/opt/bwrap", *(["--unshare-user"] if flag else []), "--unshare-net",
                "--dev-bind", "/", "/", "--die-with-parent", "--chdir", str(tmp_path), "--",
                *MODULE, _socket_path(held), str(cli_proxy.CLI_PROXY_PORT), "--",
                str(tmp_path / "bin" / "claude"), "-p", "hi"]
            assert held.namespaced
            assert Path(_socket_path(held)).stat().st_mode & 0o777 == 0o600
            address = f"http://127.0.0.1:{cli_proxy.CLI_PROXY_PORT}"
            assert {held.env[name] for name in cli_proxy._PROXY_NAMES} == {address}
            assert held.env["NO_PROXY"] == held.env["no_proxy"] == ""
            assert held.env["PATH"] == env["PATH"]
        assert _sockets_left() == []

    def test_a_cli_that_is_not_on_its_path_is_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            with _hold({"PATH": str(tmp_path)}, tmp_path):
                pass
        assert _sockets_left() == []

    def test_without_a_namespace_it_is_started_as_it_is(self, tmp_path):
        with held_to_endpoint(["claude", "-p"], {"PATH": ""}, cwd=tmp_path, namespace=False) as held:
            assert held.argv == ["claude", "-p"] and not held.namespaced
            held.started(1)
            assert held.problem() is None
            assert urlsplit(held.env["https_proxy"]).port != cli_proxy.CLI_PROXY_PORT


class TestTheHandover:
    def test_the_launcher_becomes_the_cli_and_its_proxy_answers(self, program, launch, tmp_path, caplog):
        with _hold(program(), tmp_path) as held:
            proc = launch(held)
            assert proc.stdout.readline() == f"{proc.pid} ['-p', 'hi'] HTTP/1.1 403 Forbidden\n"
            assert held.problem() is None
            proc.communicate()
            assert proc.returncode == 0
            assert held.problem() is None
        assert OTHER_HOST in caplog.text
        with pytest.raises(OSError):
            _ask(cli_proxy.CLI_PROXY_PORT)

    def test_the_cli_gets_the_signals_it_would_have_without_it(self, program, launch, tmp_path):
        """Python ignores SIGPIPE, and a program keeps what was ignored before it."""
        with _hold(program("#!/bin/sh\nkill -PIPE $$\necho alive\n"), tmp_path) as held:
            proc = launch(held)
            assert proc.communicate(timeout=_TIMEOUT)[0] == ""
            assert proc.returncode == -signal.SIGPIPE

    def test_a_second_spawn_gets_a_proxy_and_the_first_ones_is_stopped(self, program, tmp_path):
        # Here both would have one loopback, so the listeners are this process's own.
        with _hold(program(), tmp_path) as held:
            ports = []
            for _ in range(2):
                held.started(os.getpid())
                with socket.create_server(("127.0.0.1", 0)) as listener:
                    ports.append(listener.getsockname()[1])
                    assert _hand_over(held, listener.fileno()) == b"K"
                assert " 403 " in _ask(ports[-1])
            with pytest.raises(OSError):
                _ask(ports[0])
        with pytest.raises(OSError):
            _ask(ports[1])

    def test_a_second_connection_of_one_spawn_is_closed_and_the_run_goes_on(self, tmp_path, program, caplog):
        with _hold(program(), tmp_path) as held:
            held.started(os.getpid())
            with socket.create_server(("127.0.0.1", 0)) as first, \
                    socket.create_server(("127.0.0.1", 0)) as second:
                assert _hand_over(held, first.fileno()) == b"K"
                assert _hand_over(held, second.fileno()) == b""
                port = first.getsockname()[1]
            assert held.problem() is None
            assert " 403 " in _ask(port)
        assert "already" in caplog.text


class TestWhatIsRefused:
    """The command never runs, and the caller is told why."""

    def _refused(self, held, launch, **kwargs):
        proc = launch(held, **kwargs)
        out, err = proc.communicate(timeout=_TIMEOUT)
        assert (proc.returncode, out) == (2, "")
        assert err.startswith("istota cli launcher: ") and err.count("\n") == 1
        with pytest.raises(OSError):
            _ask(cli_proxy.CLI_PROXY_PORT)

    def test_a_process_that_was_not_registered(self, program, launch, tmp_path, caplog):
        with _hold(program(), tmp_path) as held:
            self._refused(held, launch, register=False)
        assert "refused pid" in caplog.text

    def test_one_in_the_daemons_own_network(self, program, launch, tmp_path, monkeypatch):
        monkeypatch.setattr(cli_proxy, "_has_own_network", lambda pid: False)
        with _hold(program(), tmp_path) as held:
            self._refused(held, launch)
            assert "network of its own" in held.problem()

    @pytest.mark.parametrize("kind", [
        "nothing", "two", "a file", "udp", "every address",
        pytest.param("not listening", marks=pytest.mark.skipif(
            sys.platform != "linux", reason="only Linux says whether a socket listens")),
    ])
    def test_what_is_no_loopback_listener(self, program, tmp_path, kind):
        with _hold(program(), tmp_path) as held, \
                socket.create_server(("127.0.0.1", 0)) as good, \
                socket.create_server(("", 0)) as wide, \
                socket.socket() as idle, \
                socket.socket(type=socket.SOCK_DGRAM) as udp, \
                open(os.devnull) as file:
            idle.bind(("127.0.0.1", 0))
            udp.bind(("127.0.0.1", 0))
            sent = {"nothing": [], "two": [good, good], "a file": [file], "udp": [udp],
                    "not listening": [idle], "every address": [wide]}[kind]
            held.started(os.getpid())
            assert _hand_over(held, *(one.fileno() for one in sent)) == b""
            assert "listener" in held.problem()
            # A refusal uses nothing up.
            assert _hand_over(held, good.fileno()) == b"K"
            assert held.problem() is None

    def test_a_launcher_that_is_gone_leaves_no_proxy(self, program, tmp_path, monkeypatch):
        seen, left, stopped = threading.Event(), threading.Event(), threading.Event()

        def checked(pid):
            seen.set()
            return left.wait(_TIMEOUT)

        monkeypatch.setattr(cli_proxy, "_has_own_network", checked)

        class Recorded(network_proxy.NetworkProxy):
            def stop(self):
                super().stop()
                stopped.set()

        monkeypatch.setattr(cli_proxy, "NetworkProxy", Recorded)
        with _hold(program(), tmp_path) as held, socket.create_server(("127.0.0.1", 0)) as own:
            held.started(os.getpid())
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(_socket_path(held))
                socket.send_fds(sock, [b"L"], [own.fileno()])
                assert seen.wait(_TIMEOUT)
            left.set()
            assert stopped.wait(_TIMEOUT)
            assert held.problem() is not None

    def test_a_proxy_that_does_not_start_says_why(self, program, launch, tmp_path, monkeypatch):
        def start(self):
            raise OSError("too many open files")

        monkeypatch.setattr(network_proxy.NetworkProxy, "start", start)
        with _hold(program(), tmp_path) as held:
            self._refused(held, launch)
            assert "too many open files" in held.problem()

    def test_a_spawn_that_never_connects(self, program, tmp_path):
        """What a bwrap that cannot make the namespace looks like from here."""
        with _hold(program(), tmp_path) as held:
            assert held.problem() is None
            held.started(os.getpid())
            assert held.problem() is not None


class TestTheLauncherAlone:
    @pytest.mark.parametrize("args", [
        [], ["/nowhere/a.sock", "0", "--"], ["/nowhere/a.sock", "x", "--", "/bin/true"],
        ["/nowhere/a.sock", "0", "--", "true"], ["/nowhere/a.sock", "0", "--", "/bin/true"]])
    def test_a_refusal_is_one_line_and_exit_2(self, args):
        proc = subprocess.run([*MODULE, *args], capture_output=True, text=True, timeout=_TIMEOUT)
        assert (proc.returncode, proc.stdout) == (2, "")
        assert proc.stderr.startswith("istota cli launcher: ") and proc.stderr.count("\n") == 1

    def test_a_cli_that_cannot_be_run_says_so(self, program, launch, tmp_path, caplog):
        caplog.set_level(logging.DEBUG)
        with _hold(program("#!/nowhere/interpreter\n"), tmp_path) as held:
            _, err = launch(held).communicate(timeout=_TIMEOUT)
        assert err.startswith("istota cli launcher: cannot run ")
