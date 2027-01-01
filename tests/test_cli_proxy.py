"""The proxy that holds the `claude` CLI to its model endpoint."""

import http.client
import logging
import re
import socket
import ssl
import subprocess
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives.serialization import Encoding

from istota.brain._types import BrainRequest
from istota.brain.claude_code import ClaudeCodeBrain
from istota.config import load_config
from istota.credentials.broker.ca import load_or_create_ca, server_context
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


@pytest.fixture(scope="module")
def private_ca(tmp_path_factory):
    """A server's TLS under a CA nobody trusts by default, and that CA's file."""
    folder = tmp_path_factory.mktemp("private-ca")
    authority = load_or_create_ca(folder / "state")
    file = folder / "ca.pem"
    file.write_bytes(ssl.DER_cert_to_PEM_cert(
        authority.certificate.public_bytes(Encoding.DER)).encode())
    return SimpleNamespace(tls=server_context(authority, "localhost"), file=str(file))


@contextmanager
def _held(env):
    """The environment of a CLI that is held with no namespace."""
    with held_to_endpoint(["claude"], env, cwd="/", namespace=False) as held:
        yield held.env


def _first_bytes(conn, answer):
    """What a tunnel's server is sent first. With an ``answer`` it is an operator's proxy,
    which reads the tunnel's first bytes too."""
    data = conn.recv(65536)
    if answer:
        conn.sendall(answer)
        data += conn.recv(65536)
    return data


def _whole_request(conn, answer):
    """One http request, answered and then closed on."""
    data = b""
    while b"\r\n\r\n" not in data:
        data += conn.recv(65536)
    head, _, body = data.partition(b"\r\n\r\n")
    length = int(re.search(rb"(?i)content-length: (\d+)", head)[1])
    while len(body) < length:
        body += conn.recv(65536)
    conn.sendall(answer)
    return head + b"\r\n\r\n" + body


@contextmanager
def _listening(answer=b"", *, converse=_first_bytes, tls=None):
    """A server on the loopback: its port, and what each connection sent it."""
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
            conn.settimeout(5)
            try:
                with tls.wrap_socket(conn, server_side=True) if tls else conn as sock:
                    got.append(converse(sock, answer))
            except ssl.SSLError:
                conn.close()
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


def _post(env, url, body=b"{}", headers=None):
    """What the proxy named in ``env`` answers a plain http request: the status and the body."""
    own = urlsplit(env["http_proxy"])
    conn = http.client.HTTPConnection(own.hostname, own.port, timeout=5)
    try:
        conn.request("POST", url, body, headers or {})
        answer = conn.getresponse()
        return answer.status, answer.read()
    finally:
        conn.close()


#: An answer that ends where its server closes, as an event stream's does.
ANSWER = b"x" * 20_000
STREAMED = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n" + ANSWER
ACCEPTED = b"HTTP/1.1 200 OK\r\n\r\n"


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
            with _held({**TOKEN, "ANTHROPIC_BASE_URL": base}) as env:
                assert _connect(env, f"localhost:{endpoint.port}", hello).endswith("200 Connection Established")
                assert endpoint.done.acquire(timeout=5)
                for _ in range(2):
                    assert " 403 " in _connect(env, f"{TELEMETRY}:443")
        assert endpoint.got == [hello]
        assert [r.levelno for r in caplog.records if TELEMETRY in r.message] == [logging.WARNING]

    def test_every_proxy_setting_names_it_and_it_ends_with_the_block(self):
        given = {**TOKEN, "NO_PROXY": "*", "PATH": "/bin"}
        with _held(given) as env:
            address = urlsplit(env["https_proxy"])
            assert address.hostname == "127.0.0.1"
            assert {env[name] for name in PROXY_NAMES} == {address.geturl()}
            assert env["NO_PROXY"] == env["no_proxy"] == ""
            assert env["PATH"] == "/bin"
        assert given == {**TOKEN, "NO_PROXY": "*", "PATH": "/bin"}
        with pytest.raises(OSError):
            socket.create_connection((address.hostname, address.port), timeout=1)


class TestAPlainHttpEndpoint:
    """The CLI sends its proxy such a request whole, and opens no tunnel."""

    @pytest.mark.parametrize("bypassed", [False, True])
    def test_it_is_forwarded_and_anything_else_refused_by_name(self, bypassed, caplog):
        with _listening(STREAMED, converse=_whole_request) as endpoint:
            base = f"http://localhost:{endpoint.port}"
            given = {**TOKEN, "ANTHROPIC_BASE_URL": base}
            if bypassed:
                given |= {"HTTP_PROXY": "http://proxy.invalid:3128", "NO_PROXY": "localhost"}
            with _held(given) as env:
                assert env["NO_PROXY"] == env["no_proxy"] == ""
                assert _post(env, f"{base}/v1/messages?beta=true", b"{1}") == (200, ANSWER)
                assert _post(env, f"http://{TELEMETRY}/v1/input")[0] == 403
                assert " 403 " in _connect(env, f"{TELEMETRY}:443")
        [sent] = endpoint.got
        assert sent.startswith(b"POST /v1/messages?beta=true HTTP/1.1\r\n")
        assert sent.endswith(b"\r\n\r\n{1}")
        assert len([r for r in caplog.records if f"{TELEMETRY}:80" in r.message]) == 1

    @pytest.mark.parametrize("scheme", ["http", "https"])
    def test_an_operators_proxy_is_sent_it_by_name_with_its_login(self, scheme, private_ca):
        tls = private_ca.tls if scheme == "https" else None
        with _listening(STREAMED, converse=_whole_request, tls=tls) as corporate:
            given = {**TOKEN, "ANTHROPIC_BASE_URL": "http://gateway.lan:4000",
                     "HTTPS_PROXY": f"{scheme}://me:p%40ss@localhost:{corporate.port}",
                     "NODE_EXTRA_CA_CERTS": private_ca.file}
            with _held(given) as env:
                assert _post(env, "http://gateway.lan:4000/v1/messages", b"{1}") == (200, ANSWER)
                assert _post(env, f"http://{TELEMETRY}/v1/input")[0] == 403
        [sent] = corporate.got
        assert sent.startswith(b"POST http://gateway.lan:4000/v1/messages HTTP/1.1\r\n")
        assert b"\r\nProxy-Authorization: Basic bWU6cEBzcw==\r\n" in sent
        assert sent.endswith(b"\r\n\r\n{1}")

    def test_one_that_cannot_be_reached_says_so(self, caplog):
        with socket.create_server(("127.0.0.1", 0)) as taken:
            base = f"http://localhost:{taken.getsockname()[1]}"
        with _held({**TOKEN, "ANTHROPIC_BASE_URL": base}) as env:
            assert _post(env, f"{base}/v1/messages")[0] == 502
        assert f"could not reach {base.removeprefix('http://')}" in caplog.text


class TestBehindTheOperatorsProxy:
    @pytest.mark.parametrize("name, scheme", [
        *((name, "http") for name in PROXY_NAMES), ("HTTPS_PROXY", "https")])
    def test_it_is_asked_for_the_endpoint_by_name_with_its_login(self, name, scheme, private_ca):
        hello = _client_hello("api.anthropic.com")
        with _listening(ACCEPTED, tls=private_ca.tls if scheme == "https" else None) as corporate:
            given = {**TOKEN, name: f"{scheme}://me:p%40ss@localhost:{corporate.port}",
                     "SSL_CERT_FILE": private_ca.file}
            with _held(given) as env:
                assert " 200 " in _connect(env, ANTHROPIC, hello)
                assert corporate.done.acquire(timeout=5)
                assert " 403 " in _connect(env, f"{TELEMETRY}:443")
        [sent] = corporate.got
        assert sent.startswith(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n")
        assert b"Proxy-Authorization: Basic bWU6cEBzcw==\r\n" in sent
        assert sent.endswith(hello)

    def test_a_host_it_is_not_to_be_used_for_is_reached_directly(self):
        hello = _client_hello("localhost")
        with _listening() as endpoint, _listening(ACCEPTED) as corporate:
            given = {**TOKEN, "ANTHROPIC_BASE_URL": f"https://localhost:{endpoint.port}",
                     "HTTPS_PROXY": f"http://127.0.0.1:{corporate.port}", "NO_PROXY": "localhost"}
            with _held(given) as env:
                assert " 200 " in _connect(env, f"localhost:{endpoint.port}", hello)
                assert endpoint.done.acquire(timeout=5)
        assert endpoint.got == [hello] and corporate.got == []

    def test_its_refusal_is_a_failed_connection_and_says_which(self, caplog):
        with _listening(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n") as corporate:
            with _held({**TOKEN, "HTTPS_PROXY": f"http://me:secret@127.0.0.1:{corporate.port}"}) as env:
                assert " 502 " in _connect(env, ANTHROPIC)
        assert "the proxy answered 407" in caplog.text
        assert "secret" not in caplog.text

    def test_an_https_one_nobody_vouches_for_is_not_used(self, private_ca, caplog):
        with _listening(ACCEPTED, tls=private_ca.tls) as corporate:
            given = {**TOKEN, "HTTPS_PROXY": f"https://me:secret@localhost:{corporate.port}",
                     "NODE_EXTRA_CA_CERTS": "/nowhere/ca.pem"}
            with _held(given) as env:
                assert " 502 " in _connect(env, ANTHROPIC)
                assert corporate.done.acquire(timeout=5)
        assert corporate.got == []
        assert "CERTIFICATE_VERIFY_FAILED" in caplog.text
        assert "NODE_EXTRA_CA_CERTS" in caplog.text
        assert "secret" not in caplog.text

    def test_a_socks_one_is_not_dialled_and_said_once(self, caplog):
        hello = _client_hello("localhost")
        with _listening() as endpoint:
            given = {**TOKEN, "ANTHROPIC_BASE_URL": f"https://localhost:{endpoint.port}",
                     "HTTPS_PROXY": "socks5://me:secret@proxy.invalid:1080"}
            with _held(given) as env:
                for _ in range(2):
                    assert " 502 " in _connect(env, f"localhost:{endpoint.port}")
            with _held({**given, "NO_PROXY": "localhost"}) as env:
                assert " 200 " in _connect(env, f"localhost:{endpoint.port}", hello)
                assert endpoint.done.acquire(timeout=5)
        assert endpoint.got == [hello]
        [said] = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert "socks5://" in said and "secret" not in said


class TestTheTlsToAnHttpsProxy:
    """A tunnel reads and writes its socket from two threads, which one TLS socket may not
    be. `_plain_end` gives it a plain one."""

    @contextmanager
    def _pair(self, private_ca):
        """The plain end, and the far side of its TLS."""
        near, far = socket.socketpair()
        accepted = []
        server = threading.Thread(target=lambda: accepted.append(
            private_ca.tls.wrap_socket(far, server_side=True)))
        server.start()
        tls = ssl.create_default_context(cafile=private_ca.file).wrap_socket(
            near, server_hostname="localhost")
        server.join()
        plain = cli_proxy._plain_end(tls)
        for sock in (plain, accepted[0]):
            sock.settimeout(5)
        with plain, accepted[0]:
            yield plain, accepted[0]

    def test_it_carries_both_directions_at_once_and_more_than_it_holds(self, private_ca):
        size = 8 * cli_proxy._MAX_WAITING_BYTES

        def read(sock):
            data = bytearray()
            while len(data) < size and (chunk := sock.recv(65536)):
                data += chunk
            return bytes(data)

        up, down = b"u" * size, b"d" * size
        got = {}
        with self._pair(private_ca) as (plain, far):

            def proxy():
                # Reads nothing until it has written all, so what goes up has to wait.
                far.sendall(down)
                got["up"] = read(far)

            threads = [threading.Thread(target=proxy),
                       threading.Thread(target=plain.sendall, args=(up,))]
            for thread in threads:
                thread.start()
            got["down"] = read(plain)
            for thread in threads:
                thread.join()
        assert got == {"up": up, "down": down}

    @pytest.mark.parametrize("ender", [0, 1], ids=["the client", "the proxy"])
    def test_what_one_side_sent_last_arrives_and_then_the_end(self, private_ca, ender):
        with self._pair(private_ca) as ends:
            last, other = ends[ender], ends[1 - ender]
            last.sendall(b"the last words")
            last.close()
            said = b""
            while chunk := other.recv(65536):
                said += chunk
        assert said == b"the last words"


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
        assert list(held.call_args.kwargs["extra_hosts"]) == ["mirror.example"]
        # A reroute or a retry gets this request again, and the proxy is gone by then.
        assert "https_proxy" not in req.env

    def test_no_run_without_its_proxy(self, tmp_path):
        req = BrainRequest(prompt="hi", allowed_tools=[], cwd=tmp_path, env=dict(TOKEN),
                           timeout_seconds=5, model="claude-x", streaming=False)
        with patch("istota.sandbox.unix_server.socket.create_server", side_effect=OSError("no port")), \
                patch("istota.brain.claude_code.subprocess.run") as run:
            result = ClaudeCodeBrain().execute(req)
        assert not result.success and not run.called
