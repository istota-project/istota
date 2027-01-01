"""The `claude` CLI's network namespace, with the real bwrap.

A program stands in the CLI's place and tries what a CLI that ignores its settings
could: a TCP listener of the daemon's on its loopback and on its own address, and an
abstract Unix socket. In the namespace it reaches none of them, and its proxy still
answers. The control is the same program without the namespace, which reaches them all,
so "refused" cannot pass by the program looking at the wrong thing. Every listener is
local, so nothing here needs the internet.

Run with `scripts/test-linux.sh`. Carries the `linux` marker.
"""

import contextlib
import http.server
import json
import os
import secrets
import socket
import subprocess
import sys
import threading

import pytest

from istota.executor import _bwrap_available
from istota.sandbox import cli_proxy

from .test_sandbox_real import _can_unshare_net, _unavailable

pytestmark = pytest.mark.linux

OTHER_HOST = "telemetry.example:443"

REACH = f"""#!{sys.executable}
import json, os, socket, sys, urllib.request
given = json.loads(sys.argv[1])

def tried(family, address):
    with socket.socket(family) as sock:
        sock.settimeout(5)
        try:
            sock.connect(address)
        except OSError as exc:
            return type(exc).__name__
    return "connected"

def asked(target):
    with socket.create_connection(("127.0.0.1", given["proxy"]), timeout=5) as sock:
        sock.sendall(f"CONNECT {{target}} HTTP/1.1\\r\\n\\r\\n".encode())
        return sock.recv(4096).split()[1].decode()

def fetched(url):
    try:
        return str(urllib.request.urlopen(url, timeout=5).status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except OSError as exc:
        return type(getattr(exc, "reason", exc)).__name__

print(json.dumps({{
    "pid": os.getpid(),
    "network": os.readlink("/proc/self/ns/net"),
    "tcp": {{a: tried(socket.AF_INET, (a, given["port"])) for a in given["addresses"]}},
    "abstract": tried(socket.AF_UNIX, "\\0" + given["abstract"]),
    "fetched": fetched(f"http://127.0.0.1:{{given['port']}}/"),
    "proxy": [asked(given["endpoint"]), asked(given["other"])],
}}))
"""


@pytest.fixture(autouse=True)
def _requires_a_network_namespace():
    if sys.platform != "linux":
        _unavailable("needs a real Linux kernel")
    if not _bwrap_available() or not _can_unshare_net():
        _unavailable("needs a bubblewrap that can make a network namespace")


def _own_address():
    """This machine's address, or None where it has no route. Nothing is sent."""
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        with contextlib.suppress(OSError):
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
    return None


class _Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def daemon():
    """What listens in the daemon's network."""
    name = f"istota-test-{secrets.token_hex(4)}"
    with http.server.ThreadingHTTPServer(("", 0), _Page) as server, \
            socket.socket(socket.AF_UNIX) as abstract:
        abstract.bind("\0" + name)
        abstract.listen()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield {"port": server.server_port, "abstract": name,
                   "addresses": [a for a in ("127.0.0.1", _own_address()) if a]}
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def program(tmp_path):
    path = tmp_path / "bin" / "claude"
    path.parent.mkdir()
    path.write_text(REACH)
    path.chmod(0o755)
    return path


def _hold(program, daemon, tmp_path, *, namespace):
    """A run whose model endpoint is the daemon's listener, which a CONNECT may ask for."""
    env = {
        "PATH": f"{program.parent}:{os.environ['PATH']}", "CLAUDE_CODE_OAUTH_TOKEN": "t",
        "ANTHROPIC_BASE_URL": f"https://127.0.0.1:{daemon['port']}"}
    return cli_proxy.held_to_endpoint(["claude"], env, cwd=tmp_path, namespace=namespace)


def _spawn(held, daemon, tmp_path, *, argv=None, told=True):
    """The program's own report, or None where it never ran, and the process's end."""
    proxy = int(held.env["https_proxy"].rpartition(":")[2])
    asks = {**daemon, "proxy": proxy, "other": OTHER_HOST,
            "endpoint": f"127.0.0.1:{daemon['port']}"}
    env = {name: value for name, value in held.env.items()
           if told or not name.lower().endswith("_proxy")}
    proc = subprocess.Popen(
        [*(argv or held.argv), json.dumps(asks)], env=env, cwd=tmp_path, text=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    held.started(proc.pid)
    out, err = proc.communicate(timeout=60)
    return (json.loads(out) if out else None), proc.returncode, err


class TestWhatACliCanReach:
    @pytest.mark.parametrize("told", [True, False], ids=["told of its proxy", "not told"])
    def test_only_its_proxy(self, program, daemon, tmp_path, told):
        with _hold(program, daemon, tmp_path, namespace=True) as held:
            networks = set()
            # Started twice, as after a transient API error.
            for _ in range(2):
                report, status, err = _spawn(held, daemon, tmp_path, told=told)
                assert status == 0 and held.problem() is None, err
                assert "connected" not in report["tcp"].values(), report
                assert report["tcp"]["127.0.0.1"] == "ConnectionRefusedError"
                assert report["abstract"] == "ConnectionRefusedError"
                assert report["fetched"] == ("403" if told else "ConnectionRefusedError")
                assert report["proxy"] == ["200", "403"]
                networks.add(report["network"])
        assert os.readlink("/proc/self/ns/net") not in networks

    def test_control_without_the_namespace_it_reaches_everything(self, program, daemon, tmp_path):
        with _hold(program, daemon, tmp_path, namespace=False) as held:
            report, status, err = _spawn(held, daemon, tmp_path, told=False)
        assert status == 0, err
        assert report["network"] == os.readlink("/proc/self/ns/net")
        assert set(report["tcp"].values()) == {"connected"} and report["abstract"] == "connected"
        assert report["fetched"] == "200"
        assert report["proxy"] == ["200", "403"]

    def test_control_a_bwrap_that_leaves_it_the_network_is_refused(self, program, daemon, tmp_path):
        with _hold(program, daemon, tmp_path, namespace=True) as held:
            argv = [arg for arg in held.argv if arg != "--unshare-net"]
            report, status, err = _spawn(held, daemon, tmp_path, argv=argv)
            assert report is None and status == 2, err
            assert "network of its own" in held.problem()
