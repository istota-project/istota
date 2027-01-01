"""The proxy that holds the `claude` CLI to its model endpoint."""

import logging
import socket
import subprocess
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from istota.brain._types import BrainRequest
from istota.brain.claude_code import ClaudeCodeBrain
from istota.config import load_config
from istota.sandbox import cli_proxy
from istota.sandbox.cli_proxy import SIGN_IN_HOST, allowed_hosts, held_to_endpoint

from .test_network_proxy import _client_hello

ANTHROPIC = "api.anthropic.com:443"
TELEMETRY = "http-intake.logs.us5.datadoghq.com"
PROXY_NAMES = ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY")
TOKEN = {"CLAUDE_CODE_OAUTH_TOKEN": "t"}


@pytest.fixture(autouse=True)
def nothing_logged_yet(monkeypatch):
    monkeypatch.setattr(cli_proxy, "_logged", set())


@contextmanager
def _listening(answer=b""):
    """A server on the loopback: its port, and what each connection sent first. With
    ``answer`` it is an operator's proxy, which reads the tunnel's first bytes too."""
    got = []
    done = threading.Semaphore(0)
    closing = threading.Event()
    server = socket.create_server(("127.0.0.1", 0))
    # Closing a socket does not wake an `accept` on macOS, so it is asked often.
    server.settimeout(0.02)

    def serve():
        while not closing.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            with conn:
                conn.settimeout(5)
                data = conn.recv(65536)
                if answer:
                    conn.sendall(answer)
                    data += conn.recv(65536)
                got.append(data)
                done.release()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(port=server.getsockname()[1], got=got, done=done)
    finally:
        closing.set()
        thread.join()
        server.close()


def _connect(env, target, first=b""):
    """What the proxy named in ``env`` answers a CONNECT, with ``first`` sent down it."""
    own = urlsplit(env["https_proxy"])
    with socket.create_connection((own.hostname, own.port), timeout=5) as sock:
        sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        answer = sock.recv(65536)
        if first:
            sock.sendall(first)
            sock.shutdown(socket.SHUT_WR)
            while sock.recv(65536):
                pass
    return answer.split(b"\r\n")[0].decode()


class TestWhatItMayReach:
    @pytest.mark.parametrize("env, hosts", [
        (TOKEN, {ANTHROPIC}),
        ({"ANTHROPIC_API_KEY": "k", "ANTHROPIC_BASE_URL": "https://api.anthropic.com"}, {ANTHROPIC}),
        ({"ANTHROPIC_API_KEY": "k", "ANTHROPIC_BASE_URL": "https://Gateway.example:8443/v1"},
         {"gateway.example:8443"}),
        ({"ANTHROPIC_API_KEY": "k", "ANTHROPIC_BASE_URL": "https://[fd00::1]"}, {"[fd00::1]:443"}),
        # Signed in with `claude login`, whose token the CLI renews.
        ({}, {ANTHROPIC, SIGN_IN_HOST}),
    ])
    def test_the_endpoint_comes_from_the_clis_own_environment(self, env, hosts):
        assert allowed_hosts(env) == hosts

    def test_an_extra_host_is_taken_as_written_and_a_bad_one_is_ignored(self, caplog):
        extra = ["Mirror.example", "other.example:8443", "broken.example:port", ""]
        assert allowed_hosts(TOKEN, extra) == {
            ANTHROPIC, "mirror.example:443", "other.example:8443"}
        assert "broken.example:port" in caplog.text


class TestADirectConnection:
    def test_the_endpoint_is_carried_and_anything_else_refused_by_name(self, caplog):
        hello = _client_hello("localhost")
        with _listening() as endpoint:
            base = f"https://localhost:{endpoint.port}"
            with held_to_endpoint({**TOKEN, "ANTHROPIC_BASE_URL": base}) as env:
                assert _connect(env, f"localhost:{endpoint.port}", hello).endswith("200 Connection Established")
                assert endpoint.done.acquire(timeout=5)
                for _ in range(2):
                    assert " 403 " in _connect(env, f"{TELEMETRY}:443")
        assert endpoint.got == [hello]
        assert [r.levelno for r in caplog.records if TELEMETRY in r.message] == [logging.WARNING]

    def test_every_proxy_setting_names_it_and_it_ends_with_the_block(self):
        given = {**TOKEN, "NO_PROXY": "*", "PATH": "/bin"}
        with held_to_endpoint(given) as env:
            address = urlsplit(env["https_proxy"])
            assert address.hostname == "127.0.0.1"
            assert {env[name] for name in PROXY_NAMES} == {address.geturl()}
            assert env["NO_PROXY"] == env["no_proxy"] == ""
            assert env["PATH"] == "/bin"
        assert given == {**TOKEN, "NO_PROXY": "*", "PATH": "/bin"}
        with pytest.raises(OSError):
            socket.create_connection((address.hostname, address.port), timeout=1)

    def test_a_plain_http_endpoint_is_reached_directly_and_the_rest_held(self):
        with held_to_endpoint({**TOKEN, "ANTHROPIC_BASE_URL": "http://gateway.lan:4000"}) as env:
            assert env["NO_PROXY"] == env["no_proxy"] == "gateway.lan"
            assert " 403 " in _connect(env, f"{TELEMETRY}:443")


class TestBehindTheOperatorsProxy:
    @pytest.mark.parametrize("name", PROXY_NAMES)
    def test_it_is_asked_for_the_endpoint_by_name_with_its_login(self, name):
        hello = _client_hello("api.anthropic.com")
        with _listening(b"HTTP/1.1 200 OK\r\n\r\n") as corporate:
            given = {**TOKEN, name: f"http://me:p%40ss@127.0.0.1:{corporate.port}"}
            with held_to_endpoint(given) as env:
                assert " 200 " in _connect(env, ANTHROPIC, hello)
                assert corporate.done.acquire(timeout=5)
                assert " 403 " in _connect(env, f"{TELEMETRY}:443")
        [sent] = corporate.got
        assert sent.startswith(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n")
        assert b"Proxy-Authorization: Basic bWU6cEBzcw==\r\n" in sent
        assert sent.endswith(hello)

    def test_a_host_it_is_not_to_be_used_for_is_reached_directly(self):
        hello = _client_hello("localhost")
        with _listening() as endpoint, _listening(b"HTTP/1.1 200 OK\r\n\r\n") as corporate:
            given = {**TOKEN, "ANTHROPIC_BASE_URL": f"https://localhost:{endpoint.port}",
                     "HTTPS_PROXY": f"http://127.0.0.1:{corporate.port}", "NO_PROXY": "localhost"}
            with held_to_endpoint(given) as env:
                assert " 200 " in _connect(env, f"localhost:{endpoint.port}", hello)
                assert endpoint.done.acquire(timeout=5)
        assert endpoint.got == [hello] and corporate.got == []

    def test_its_refusal_is_a_failed_connection_and_says_which(self, caplog):
        with _listening(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n") as corporate:
            with held_to_endpoint({**TOKEN, "HTTPS_PROXY": f"http://me:secret@127.0.0.1:{corporate.port}"}) as env:
                assert " 502 " in _connect(env, ANTHROPIC)
        assert "the proxy answered 407" in caplog.text
        assert "secret" not in caplog.text

    @pytest.mark.parametrize("settings, why", [
        ({"HTTPS_PROXY": "https://u:secret@proxy.example:8080"}, "https://"),
        ({"HTTPS_PROXY": "socks5://proxy.example:1080"}, "socks5://"),
        ({"HTTP_PROXY": "http://proxy.example:3128", "ANTHROPIC_BASE_URL": "http://gw.example"},
         "plain http"),
    ])
    def test_one_it_cannot_ask_is_left_in_place_and_said_once(self, settings, why, caplog):
        given = {**TOKEN, **settings}
        for _ in range(2):
            with held_to_endpoint(given) as env:
                assert env == given
        [said] = [r.message for r in caplog.records if "not held" in r.message]
        assert why in said and "secret" not in said


class TestEveryCliRunHasOne:
    """Through the brain, which starts every `claude` process. The run with tools is in
    `test_claude_code_harness.py`."""

    def test_a_call_without_tools(self, tmp_path):
        config_path = tmp_path / "config.toml"
        config_path.write_text('[brain.claude_code]\nextra_hosts = ["mirror.example"]\n')
        block = load_config(config_path).brain.claude_code
        req = BrainRequest(prompt="hi", allowed_tools=[], cwd=tmp_path, env=dict(TOKEN),
                           timeout_seconds=5, model="claude-x", streaming=False)
        answers = {}

        def run(cmd, env, **kwargs):
            answers["telemetry"] = _connect(env, f"{TELEMETRY}:443")
            answers["proxy"] = env["https_proxy"]
            return subprocess.CompletedProcess(cmd, 0, "fine", "")

        with patch("istota.brain.claude_code.subprocess.run", side_effect=run), \
                patch("istota.brain.claude_code.held_to_endpoint", wraps=held_to_endpoint) as held:
            assert ClaudeCodeBrain(block).execute(req).success
        assert " 403 " in answers["telemetry"]
        assert list(held.call_args.args[1]) == ["mirror.example"]
        # A reroute or a retry gets this request again, and the proxy is gone by then.
        assert "https_proxy" not in req.env

    def test_no_run_without_its_proxy(self, tmp_path):
        req = BrainRequest(prompt="hi", allowed_tools=[], cwd=tmp_path, env=dict(TOKEN),
                           timeout_seconds=5, model="claude-x", streaming=False)
        with patch("istota.sandbox.unix_server.socket.create_server", side_effect=OSError("no port")), \
                patch("istota.brain.claude_code.subprocess.run") as run:
            result = ClaudeCodeBrain().execute(req)
        assert not result.success and not run.called
