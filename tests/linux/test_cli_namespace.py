"""The `claude` CLI's network namespace, with the real bwrap and through the brain.

A program stands in the CLI's place and tries what a CLI that ignores its settings
could: a TCP listener of the daemon's on its loopback and on its own address, and an
abstract Unix socket. In the namespace it reaches none of them, and its proxy still
answers. The control is the same program without the namespace, which reaches them all,
so "refused" cannot pass by the program looking at the wrong thing. Every listener is
local, so nothing here needs the internet.

The rest is what one more process in between could change: how a run that was killed,
timed out or ran out of memory is reported, and that nothing of it is left running.

Run with `scripts/test-linux.sh`. Carries the `linux` marker.
"""

import contextlib
import http.server
import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from istota.brain import claude_code
from istota.brain._types import BrainRequest
from istota.brain.claude_code import ClaudeCodeBrain
from istota.executor import _bwrap_available
from istota.sandbox import cgroup as task_cgroup
from istota.sandbox import cli_proxy
from tests.support.cgroups import live_cgroup_task_id
from tests.support.host_stubs import write_stub

from .test_sandbox_real import _can_unshare_net, _unavailable

pytestmark = pytest.mark.linux

OTHER_HOST = "telemetry.example:443"
RESULT = json.dumps({"type": "result", "subtype": "success", "result": "done"})

REACH = f"""#!{sys.executable}
import json, os, socket, sys, urllib.request
given = json.loads(os.environ["REACH"])
proxy = int(os.environ["https_proxy"].rpartition(":")[2])
if not given["told"]:
    for name in [name for name in os.environ if name.lower().endswith("_proxy")]:
        del os.environ[name]

def tried(family, address):
    with socket.socket(family) as sock:
        sock.settimeout(5)
        try:
            sock.connect(address)
        except OSError as exc:
            return type(exc).__name__
    return "connected"

def asked(target):
    with socket.create_connection(("127.0.0.1", proxy), timeout=5) as sock:
        sock.sendall(f"CONNECT {{target}} HTTP/1.1\\r\\n\\r\\n".encode())
        return sock.recv(4096).split()[1].decode()

def fetched(url):
    try:
        return str(urllib.request.urlopen(url, timeout=5).status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except OSError as exc:
        return type(getattr(exc, "reason", exc)).__name__

with open("reports", "a+") as reports:
    print(json.dumps({{
        "network": os.readlink("/proc/self/ns/net"),
        "tcp": {{a: tried(socket.AF_INET, (a, given["port"])) for a in given["addresses"]}},
        "abstract": tried(socket.AF_UNIX, "\\0" + given["abstract"]),
        "fetched": fetched(f"http://127.0.0.1:{{given['port']}}/"),
        "proxy": [asked(f"127.0.0.1:{{given['port']}}"), asked("{OTHER_HOST}")],
    }}), file=reports, flush=True)
    reports.seek(0)
    if len(reports.readlines()) == 1:
        sys.exit("API Error: 529 Overloaded")
print({RESULT!r})
"""


@pytest.fixture(params=[True, False], ids=["streaming", "simple"])
def streaming(request):
    return request.param


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(claude_code, "API_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(claude_code, "_LOGGED_NAMESPACE_FAILURES", set())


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


def _run(tmp_path, text, streaming, *, timeout=60, cgroup=None, **env):
    """A call without tools whose `claude` is ``text``, in ``tmp_path``."""
    program = tmp_path / "bin" / "claude"
    program.parent.mkdir(exist_ok=True)
    write_stub(program, text)
    return ClaudeCodeBrain().execute(BrainRequest(
        prompt="hi", allowed_tools=[], cwd=tmp_path, streaming=streaming,
        env={"PATH": f"{program.parent}:{os.environ['PATH']}", "CLAUDE_CODE_OAUTH_TOKEN": "t", **env},
        timeout_seconds=timeout, model="claude-x", task_cgroup=cgroup))


def _reach(tmp_path, daemon, streaming, *, told):
    """The result, and the report of each start. The first one ends in an error that is
    tried again, and the model endpoint is the daemon's listener, which a CONNECT may
    ask for."""
    result = _run(
        tmp_path, REACH, streaming, REACH=json.dumps({**daemon, "told": told}),
        ANTHROPIC_BASE_URL=f"https://127.0.0.1:{daemon['port']}")
    reports = tmp_path / "reports"
    return result, [json.loads(line) for line in reports.read_text().splitlines()] if reports.exists() else []


class TestWhatACliCanReach:
    @pytest.mark.parametrize("told", [True, False], ids=["told of its proxy", "not told"])
    def test_only_its_proxy(self, cli_namespace, daemon, tmp_path, streaming, told):
        result, reports = _reach(tmp_path, daemon, streaming, told=told)
        assert result.success and len(reports) == 2, result.result_text
        for report in reports:
            assert "connected" not in report["tcp"].values(), report
            assert report["tcp"]["127.0.0.1"] == "ConnectionRefusedError"
            assert report["abstract"] == "ConnectionRefusedError"
            assert report["fetched"] == ("403" if told else "ConnectionRefusedError")
            assert report["proxy"] == ["200", "403"]
            assert report["network"] != os.readlink("/proc/self/ns/net")

    def test_control_without_the_namespace_it_reaches_everything(self, daemon, tmp_path, streaming):
        result, reports = _reach(tmp_path, daemon, streaming, told=False)
        assert result.success and len(reports) == 2, result.result_text
        for report in reports:
            assert report["network"] == os.readlink("/proc/self/ns/net")
            assert set(report["tcp"].values()) == {"connected"} and report["abstract"] == "connected"
            assert report["fetched"] == "200"
            assert report["proxy"] == ["200", "403"]

    def test_control_a_bwrap_that_leaves_it_the_network_is_refused(
            self, cli_namespace, daemon, tmp_path, streaming, monkeypatch):
        wrap = cli_proxy._in_namespace
        monkeypatch.setattr(cli_proxy, "_in_namespace", lambda *args: [
            arg for arg in wrap(*args) if arg != "--unshare-net"])
        result, reports = _reach(tmp_path, daemon, streaming, told=True)
        assert reports == [] and result.stop_reason == "error"
        assert "network of its own" in result.result_text

    def test_doctor_sees_the_namespace_and_sees_it_missing(self, tmp_path, monkeypatch):
        """`security.cli_network` with its probe. The second half is the control."""
        from istota import doctor
        from istota.config import Config

        config = Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path)
        config.security.sandbox_enabled = True

        def check():
            [result] = doctor.run_checks(config, only=("security.cli_network",))
            return result

        held = check()
        assert held.status == doctor.OK and "not tried" not in held.detail, held
        wrap = cli_proxy._in_namespace
        monkeypatch.setattr(cli_proxy, "_has_own_network", lambda pid: True)
        monkeypatch.setattr(cli_proxy, "_in_namespace", lambda *args: [
            arg for arg in wrap(*args) if arg != "--unshare-net"])
        open_ = check()
        assert open_.status == doctor.FAIL and "127.0.0.1" in open_.detail, open_

    def test_a_bwrap_that_fails_says_why_and_nothing_runs(
            self, cli_namespace, daemon, tmp_path, streaming, monkeypatch):
        said = "bwrap: No permissions to create a new namespace"
        write_stub(tmp_path / "bwrap", f"#!/bin/sh\necho '{said}' >&2\nexit 1\n")
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
        result, reports = _reach(tmp_path, daemon, streaming, told=True)
        assert reports == [] and result.stop_reason == "error"
        assert result.result_text == (
            f"The Claude Code CLI's network namespace could not be set up: {said}")


def _program(body):
    """A CLI that leaves its pid in `pid` and then runs ``body``."""
    return (f"#!{sys.executable}\nimport os, signal, time\n"
            f"with open('pid', 'w') as out:\n    out.write(str(os.getpid()))\n{body}\n")


def _assert_gone(tmp_path):
    """The CLI ended too. It is the container's init that reaps it, so it may take a moment."""
    pid = int((tmp_path / "pid").read_text())
    deadline = time.monotonic() + 10
    while Path(f"/proc/{pid}").exists():
        assert time.monotonic() < deadline, f"the CLI, pid {pid}, outlived its run"
        time.sleep(0.02)


@pytest.mark.usefixtures("cli_namespace")
class TestHowARunEnds:
    @pytest.mark.parametrize("body, reason", [
        ("os.kill(os.getpid(), signal.SIGKILL)", "oom"),
        ("os.kill(os.getpid(), signal.SIGSEGV)", "terminated"),
        # What `!stop` does to a call without tools: the pid it has is bwrap's.
        ("os.kill(os.getppid(), signal.SIGTERM)\ntime.sleep(60)", "terminated"),
    ], ids=["killed alone", "crashed", "bwrap ended"])
    def test_by_a_signal(self, tmp_path, streaming, body, reason):
        result = _run(tmp_path, _program(body), streaming)
        assert result.stop_reason == reason, result.result_text
        _assert_gone(tmp_path)

    def test_by_a_signal_to_its_group(self, tmp_path):
        # Only the streaming path makes one. Elsewhere the group is this suite's.
        result = _run(tmp_path, _program("os.killpg(0, signal.SIGKILL)"), True)
        assert result.stop_reason == "oom", result.result_text

    def test_by_its_timeout(self, tmp_path, streaming):
        result = _run(tmp_path, _program("time.sleep(60)"), streaming, timeout=1)
        assert result.stop_reason == "timeout", result.result_text
        _assert_gone(tmp_path)

    def test_out_of_memory(self, tmp_path, streaming):
        declared = os.environ.get("ISTOTA_TEST_CGROUP_ROOT")
        root = Path(declared) if declared else task_cgroup.resolve_root()
        if root is None or task_cgroup.probe(root) is not None:
            pytest.skip("no delegated cgroup here")
        cgroup = task_cgroup.create(
            live_cgroup_task_id(), task_cgroup.CgroupLimits(memory_max_mb=80, swap_max_mb=1),
            attempt=int(streaming), root=root)
        try:
            result = _run(tmp_path, _program("held = b'x' * (400 << 20)"), streaming, cgroup=cgroup)
            assert task_cgroup.read_events(cgroup)["oom_kill"] == 1
        finally:
            task_cgroup.destroy(cgroup)
        assert result.stop_reason == "oom", result.result_text
