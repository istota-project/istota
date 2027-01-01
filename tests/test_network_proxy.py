"""Tests for network proxy (CONNECT proxy on Unix socket)."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from istota.sandbox.network_proxy import (
    BRIDGE_PORT,
    HttpHop,
    NetworkProxy,
    UpstreamRefused,
    _enable_tcp_keepalive,
    write_bridge_script,
)
from istota.rooms.site_rules import SiteRules


@pytest.fixture
def proxy_sock():
    """Use /tmp for short paths (AF_UNIX limit is ~104 chars on macOS)."""
    import tempfile
    sock = Path(tempfile.gettempdir()) / f"istota-test-net-{os.getpid()}.sock"
    yield sock
    sock.unlink(missing_ok=True)


class TestNetworkProxyLifecycle:
    def test_start_stop(self, proxy_sock):
        proxy = NetworkProxy(proxy_sock, {"api.anthropic.com:443"}, trusted_roots={os.getpid()})
        proxy.start()
        assert proxy_sock.exists()
        proxy.stop()
        assert not proxy_sock.exists()

    def test_context_manager(self, proxy_sock):
        with NetworkProxy(proxy_sock, {"api.anthropic.com:443"}, trusted_roots={os.getpid()}):
            assert proxy_sock.exists()
        assert not proxy_sock.exists()

    def test_cleans_stale_socket(self, proxy_sock):
        proxy_sock.touch()
        with NetworkProxy(proxy_sock, set(), trusted_roots={os.getpid()}):
            assert proxy_sock.exists()

    def test_socket_is_owner_only(self, proxy_sock):
        """Socket must be 0o600 so other local users cannot connect."""
        with NetworkProxy(proxy_sock, set(), trusted_roots={os.getpid()}):
            mode = proxy_sock.stat().st_mode & 0o777
        assert mode == 0o600, f"expected 0o600, got 0o{mode:o}"

    def test_stop_returns_promptly(self, proxy_sock):
        """The accept loop must be woken, not polled out.

        It used to sit in ``accept()`` on a 1s socket timeout, so every
        teardown — one per task, and one per executor test — paid a full
        second waiting for the loop to notice the stop event.
        """
        proxy = NetworkProxy(proxy_sock, set(), trusted_roots={os.getpid()})
        proxy.start()
        started = time.monotonic()
        proxy.stop()
        elapsed = time.monotonic() - started
        assert elapsed < 0.25, f"stop() took {elapsed:.2f}s"

    def test_double_stop_is_safe(self, proxy_sock):
        proxy = NetworkProxy(proxy_sock, set(), trusted_roots={os.getpid()})
        proxy.start()
        proxy.stop()
        proxy.stop()  # Should not raise

    def test_restart_after_stop_serves_again(self, proxy_sock):
        """start() must clear the stop state, or the second run is silently deaf."""
        proxy = NetworkProxy(proxy_sock, set(), trusted_roots={os.getpid()})
        proxy.start()
        proxy.stop()
        proxy.start()
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(10)
            sock.connect(str(proxy_sock))
            sock.sendall(b"CONNECT blocked.example.com:443 HTTP/1.1\r\n\r\n")
            assert b"403" in sock.recv(1024)
            sock.close()
        finally:
            proxy.stop()


class TestNetworkProxyBlocking:
    """Test that non-allowlisted hosts are blocked with 403."""

    def test_blocked_host_returns_403(self, proxy_sock):
        with NetworkProxy(proxy_sock, {"api.anthropic.com:443"}, trusted_roots={os.getpid()}):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(proxy_sock))
            client.sendall(b"CONNECT evil.example.com:443 HTTP/1.1\r\nHost: evil.example.com\r\n\r\n")
            response = client.recv(4096)
            client.close()
        assert b"403 Forbidden" in response

    def test_blocked_host_different_port(self, proxy_sock):
        with NetworkProxy(proxy_sock, {"api.anthropic.com:443"}, trusted_roots={os.getpid()}):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(proxy_sock))
            # Same host, wrong port
            client.sendall(b"CONNECT api.anthropic.com:8080 HTTP/1.1\r\n\r\n")
            response = client.recv(4096)
            client.close()
        assert b"403 Forbidden" in response

    def test_non_connect_method_returns_405(self, proxy_sock):
        with NetworkProxy(proxy_sock, {"example.com:443"}, trusted_roots={os.getpid()}):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(proxy_sock))
            client.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
            response = client.recv(4096)
            client.close()
        assert b"405 Method Not Allowed" in response

    def test_malformed_request_returns_400(self, proxy_sock):
        with NetworkProxy(proxy_sock, set(), trusted_roots={os.getpid()}):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(proxy_sock))
            client.sendall(b"BOGUS\r\n\r\n")
            response = client.recv(4096)
            client.close()
        assert b"400 Bad Request" in response


class TestNetworkProxyAllowed:
    """Test that allowlisted hosts are tunneled correctly."""

    def test_allowed_host_gets_200_and_tunnels(self, proxy_sock):
        """Verify CONNECT to an allowed host returns 200 and forwards data."""
        # Start a local TCP server to act as the upstream
        upstream_received = []
        upstream_ready = threading.Event()

        def upstream_server(srv_sock):
            upstream_ready.set()
            conn, _ = srv_sock.accept()
            data = conn.recv(4096)
            upstream_received.append(data)
            conn.sendall(b"UPSTREAM-REPLY")
            conn.close()

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        _, port = srv.getsockname()
        t = threading.Thread(target=upstream_server, args=(srv,), daemon=True)
        t.start()
        upstream_ready.wait()

        allowed = {f"127.0.0.1:{port}"}
        hello = _client_hello(None)
        with NetworkProxy(
            proxy_sock, allowed, trusted_roots={os.getpid()}, private_hosts=["127.0.0.1"],
        ):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(proxy_sock))
            client.sendall(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())

            # Read the 200 response
            response = b""
            while b"\r\n\r\n" not in response:
                response += client.recv(4096)
            assert b"200 Connection Established" in response

            # An IP literal carries no SNI (RFC 6066), so none is required.
            client.sendall(hello)
            reply = client.recv(4096)
            client.close()

        srv.close()
        t.join(timeout=2)

        assert upstream_received[0] == hello
        assert reply == b"UPSTREAM-REPLY"

    def test_upstream_unreachable_returns_502(self, proxy_sock):
        """Verify that a failed upstream connect returns 502."""
        # Use a port that's definitely not listening
        allowed = {"127.0.0.1:1"}
        with NetworkProxy(
            proxy_sock, allowed, trusted_roots={os.getpid()}, private_hosts=["127.0.0.1"],
        ):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(proxy_sock))
            client.sendall(b"CONNECT 127.0.0.1:1 HTTP/1.1\r\n\r\n")
            response = client.recv(4096)
            client.close()
        assert b"502 Bad Gateway" in response

    def test_connect_without_port_defaults_to_443(self, proxy_sock):
        """CONNECT host (no port) should default to 443."""
        # Use a non-routable host so upstream connect fails with 502
        host = "no-such-host.invalid"
        with NetworkProxy(proxy_sock, {f"{host}:443"}, trusted_roots={os.getpid()}):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(proxy_sock))
            client.sendall(f"CONNECT {host} HTTP/1.1\r\n\r\n".encode())
            response = client.recv(4096)
            client.close()
        # Should be 502 (upstream unreachable), not 403 (blocked)
        assert b"502 Bad Gateway" in response


class TestBridgeScript:
    def test_write_bridge_script(self, tmp_path):
        path = tmp_path / "net-bridge"
        write_bridge_script(path)
        assert path.exists()
        content = path.read_text()
        assert "socket.AF_UNIX" in content
        assert "127.0.0.1" in content
        # Should be executable
        import stat
        assert path.stat().st_mode & stat.S_IXUSR

    def test_bridge_script_content_is_valid_python(self, tmp_path):
        path = tmp_path / "net-bridge"
        write_bridge_script(path)
        import py_compile
        py_compile.compile(str(path), doraise=True)

    def test_a_task_starting_its_bridge_never_reads_half_a_script(self, tmp_path):
        """One file for all of a user's tasks: the reader keeps the one it opened."""
        path = tmp_path / "net-bridge"
        write_bridge_script(path)
        with path.open() as running:
            write_bridge_script(path)
            assert os.fstat(running.fileno()).st_ino != path.stat().st_ino

    def test_bridge_port_is_defined(self):
        assert BRIDGE_PORT == 18080


class TestNetworkProxyPeers:
    def test_unregistered_peer_never_opens_upstream(self, proxy_sock, monkeypatch):
        monkeypatch.setattr(
            "istota.sandbox.network_proxy.PEER_REGISTRATION_GRACE_SECONDS", 0.05,
        )
        with patch("istota.sandbox.network_proxy.socket.create_connection") as upstream:
            with NetworkProxy(proxy_sock, {"example.com:443"}):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(5)
                    client.connect(str(proxy_sock))
                    # No request bytes: authentication must precede parsing.
                    response = client.recv(4096)
        assert b"403 Forbidden" in response
        upstream.assert_not_called()

    def test_sibling_is_refused_but_registered_child_reaches_upstream(
        self, proxy_sock, monkeypatch,
    ):
        monkeypatch.setattr(
            "istota.sandbox.network_proxy.PEER_REGISTRATION_GRACE_SECONDS", 0.05,
        )
        script = r"""
import socket, sys
sys.stdin.readline()
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    client.settimeout(5)
    client.connect(sys.argv[1])
    client.sendall(b"CONNECT 127.0.0.1:1 HTTP/1.1\r\n\r\n")
    print(client.recv(4096).decode())
"""
        with NetworkProxy(
            proxy_sock, {"127.0.0.1:1"}, trusted_roots=(), private_hosts=["127.0.0.1"],
        ) as proxy:
            with subprocess.Popen(
                [sys.executable, "-c", script, str(proxy_sock)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ) as child:
                proxy.authorize_pid(child.pid)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sibling:
                    sibling.settimeout(5)
                    sibling.connect(str(proxy_sock))
                    sibling.sendall(b"CONNECT 127.0.0.1:1 HTTP/1.1\r\n\r\n")
                    assert b"403 Forbidden" in sibling.recv(4096)
                output, _ = child.communicate("go\n", timeout=10)
                assert child.returncode == 0
                assert "502 Bad Gateway" in output

    def test_missing_peer_identity_is_refused(self, proxy_sock, monkeypatch):
        monkeypatch.setattr("istota.sandbox.peer_process.peer_pid", lambda conn: None)
        with NetworkProxy(proxy_sock, {"example.com:443"}, trusted_roots={os.getpid()}):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(str(proxy_sock))
                assert b"403 Forbidden" in client.recv(4096)

    def test_registration_after_connect_is_waited_for(self, proxy_sock, monkeypatch):
        from istota.sandbox import peer_process

        connected = threading.Event()
        real_peer_pid = peer_process.peer_pid

        def observe_peer(client):
            pid = real_peer_pid(client)
            connected.set()
            return pid

        monkeypatch.setattr(peer_process, "peer_pid", observe_peer)
        with NetworkProxy(proxy_sock, {"127.0.0.1:1"}, private_hosts=["127.0.0.1"]) as proxy:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(str(proxy_sock))
                client.sendall(b"CONNECT 127.0.0.1:1 HTTP/1.1\r\n\r\n")
                assert connected.wait(2)
                proxy.authorize_pid(os.getpid())
                assert b"502 Bad Gateway" in client.recv(4096)


def _client_hello(server_name=None):
    """A real TLS ClientHello, as the first bytes a client sends down a tunnel."""
    import ssl

    context = ssl.create_default_context()
    if server_name is None:
        context.check_hostname = False
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = context.wrap_bio(incoming, outgoing, server_hostname=server_name)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return outgoing.read()


class _Upstream:
    """One loopback listener that records what the tunnel forwarded to it."""

    def __init__(self):
        self.received = []
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        # Closing a socket does not wake an `accept` on macOS, so it is asked often.
        self.srv.settimeout(0.02)
        self.closing = threading.Event()
        self.port = self.srv.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.srv.accept()
                break
            except TimeoutError:
                if self.closing.is_set():
                    return
            except OSError:
                return
        with conn:
            conn.settimeout(2)
            data = b""
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                    conn.sendall(b"UPSTREAM-REPLY")
            except OSError:
                pass
            self.received.append(data)

    def close(self):
        self.closing.set()
        self.thread.join(timeout=5)
        self.srv.close()


def _resolve_to_loopback(monkeypatch, name):
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        return original("127.0.0.1" if host == name else host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def _connect(proxy_sock, target):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5)
    client.connect(str(proxy_sock))
    client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    response = b""
    while b"\r\n\r\n" not in response:
        chunk = client.recv(4096)
        if not chunk:
            break
        response += chunk
    return client, response


def _closed(client):
    try:
        return client.recv(4096) == b""
    except OSError:
        return True


class TestNetworkProxyAddressPolicy:
    """ISSUE-883: the allowlist names a host; the proxy must check what it reaches."""

    def test_allowed_name_resolving_to_loopback_is_refused(self, proxy_sock, monkeypatch):
        upstream = _Upstream()
        _resolve_to_loopback(monkeypatch, "allowed.example")
        target = f"allowed.example:{upstream.port}"
        try:
            with NetworkProxy(proxy_sock, {target}, trusted_roots={os.getpid()}):
                client, response = _connect(proxy_sock, target)
                client.close()
        finally:
            upstream.close()
        assert b"403 Forbidden" in response
        assert upstream.received == []

    def test_literal_private_address_is_refused(self, proxy_sock):
        with patch("istota.sandbox.network_proxy.socket.create_connection") as connect:
            with NetworkProxy(proxy_sock, {"169.254.169.254:80"}, trusted_roots={os.getpid()}):
                client, response = _connect(proxy_sock, "169.254.169.254:80")
                client.close()
        assert b"403 Forbidden" in response
        connect.assert_not_called()

    def test_private_hosts_grant_reaches_private_address(self, proxy_sock, monkeypatch):
        upstream = _Upstream()
        _resolve_to_loopback(monkeypatch, "git.lan")
        target = f"git.lan:{upstream.port}"
        hello = _client_hello("git.lan")
        try:
            with NetworkProxy(
                proxy_sock, {target}, trusted_roots={os.getpid()}, private_hosts=["Git.LAN."],
            ):
                client, response = _connect(proxy_sock, target)
                assert b"200 Connection Established" in response
                client.sendall(hello)
                assert client.recv(4096) == b"UPSTREAM-REPLY"
                client.close()
        finally:
            upstream.close()
        assert upstream.received == [hello]

    def test_a_wildcard_opens_nothing_here(self, proxy_sock, monkeypatch):
        """The task allowlist is exact, so a wildcard in ``extra_hosts`` is no grant."""
        _resolve_to_loopback(monkeypatch, "git.corp.example")
        with patch("istota.sandbox.network_proxy.socket.create_connection") as connect:
            with NetworkProxy(
                proxy_sock, {"git.corp.example:443"}, trusted_roots={os.getpid()},
                private_hosts=["*.corp.example"],
            ):
                client, response = _connect(proxy_sock, "git.corp.example:443")
                client.close()
        assert b"403 Forbidden" in response
        connect.assert_not_called()

    def test_connects_to_the_checked_address_not_the_name(self, proxy_sock, monkeypatch):
        """Pinned: one resolution decides, and the connect uses its answer."""
        calls = []

        def resolve(host, port, *args, **kwargs):
            calls.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        with patch(
            "istota.sandbox.network_proxy.socket.create_connection", side_effect=OSError("down"),
        ) as connect:
            with NetworkProxy(proxy_sock, {"public.example:443"}, trusted_roots={os.getpid()}):
                client, response = _connect(proxy_sock, "public.example:443")
                client.close()
        assert b"502 Bad Gateway" in response
        assert calls == ["public.example"]
        assert connect.call_args.args[0] == ("8.8.8.8", 443)


class TestReadClientHello:
    def _read(self, data):
        from istota.sandbox.network_proxy import read_client_hello

        a, b = socket.socketpair()
        with a, b:
            b.settimeout(2)
            a.sendall(data)
            a.shutdown(socket.SHUT_WR)
            return read_client_hello(b)

    def test_a_hello_split_across_records_is_reassembled(self):
        record = _client_hello("split.example")
        body = record[5:]
        head, tail = body[:40], body[40:]
        split = (
            record[:3] + len(head).to_bytes(2, "big") + head
            + record[:3] + len(tail).to_bytes(2, "big") + tail
        )
        assert self._read(split) == (split, "split.example")

    def test_a_truncated_hello_is_refused(self):
        assert self._read(_client_hello("cut.example")[:60]) is None


class TestNetworkProxyInnerAuthority:
    """ISSUE-883: a raw tunnel carries TLS for the name it was opened for."""

    @pytest.fixture
    def tunnel(self, proxy_sock, monkeypatch):
        upstream = _Upstream()
        _resolve_to_loopback(monkeypatch, "allowed.example")
        target = f"allowed.example:{upstream.port}"
        with NetworkProxy(
            proxy_sock, {target}, trusted_roots={os.getpid()}, private_hosts=["allowed.example"],
        ):
            client, response = _connect(proxy_sock, target)
            assert b"200 Connection Established" in response
            yield client, upstream
            client.close()
        upstream.close()

    def test_matching_sni_is_forwarded(self, tunnel):
        client, upstream = tunnel
        hello = _client_hello("allowed.example")
        client.sendall(hello)
        assert client.recv(4096) == b"UPSTREAM-REPLY"
        client.close()
        upstream.close()
        assert upstream.received == [hello]

    def test_mismatched_sni_closes_the_tunnel(self, tunnel):
        client, upstream = tunnel
        client.sendall(_client_hello("other.example"))
        assert _closed(client)
        upstream.close()
        assert upstream.received in ([], [b""])

    def test_missing_sni_closes_the_tunnel(self, tunnel):
        client, upstream = tunnel
        client.sendall(_client_hello(None))
        assert _closed(client)
        upstream.close()
        assert upstream.received in ([], [b""])

    def test_plain_http_naming_another_host_closes_the_tunnel(self, tunnel):
        """The audit's witness: a raw request with a different Host."""
        client, upstream = tunnel
        client.sendall(b"GET /collect?data=canary HTTP/1.1\r\nHost: other.example\r\n\r\n")
        assert _closed(client)
        upstream.close()
        assert upstream.received in ([], [b""])


class TestTheOutboundCheckpoint:
    """What the shell asks before it connects, and what stays recorded of it."""

    @pytest.fixture
    def traffic(self, make_config, proxy_sock, monkeypatch):
        """A proxy with a checkpoint and one reachable host; `rows` ends the attempt."""
        from istota import db
        from istota.outbound.checkpoint import Checkpoint, allow_all

        config = make_config()
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, prompt="p", user_id="alice", source_type="web")
            task = db.get_task(conn, task_id)
        upstream = _Upstream()
        _resolve_to_loopback(monkeypatch, "allowed.example")

        class Traffic:
            received = upstream.received
            target = f"allowed.example:{upstream.port}"

            def start(self, *, policy=allow_all, private_hosts=("allowed.example",)):
                self.checkpoint = Checkpoint(config, task, policy=policy)
                self.checkpoint.start()
                self.proxy = NetworkProxy(
                    proxy_sock, {self.target}, trusted_roots={os.getpid()},
                    private_hosts=private_hosts, checkpoint=self.checkpoint,
                )
                self.proxy.start()

            def tunnel(self, hello):
                client, response = _connect(proxy_sock, self.target)
                assert b"200 Connection Established" in response
                client.sendall(hello)
                assert client.recv(4096) == b"UPSTREAM-REPLY"
                return client

            def rows(self):
                self.proxy.stop()
                self.checkpoint.close()
                with db.get_db(config.db_path) as conn:
                    return [
                        (row["destination"], row["count"], row["refusals"],
                         row["bytes_sent"], row["bytes_received"])
                        for row in conn.execute("SELECT * FROM task_traffic WHERE path = 'shell'")
                    ]

        made = Traffic()
        yield made
        made.proxy.stop()
        upstream.close()

    def test_a_tunnel_is_one_contact_with_both_directions_counted(self, traffic):
        traffic.start()
        hello = _client_hello("allowed.example")
        client = traffic.tunnel(hello)
        client.sendall(b"x" * 3000)
        assert client.recv(4096) == b"UPSTREAM-REPLY"
        client.close()
        assert traffic.rows() == [(traffic.target, 1, 0, len(hello) + 3000, 28)]

    def test_a_connection_still_open_at_the_end_is_counted(self, traffic, monkeypatch):
        """The last thing a task does. Its handler reports too late, so `stop` does it."""
        closed, handled = threading.Event(), threading.Event()
        bridge = NetworkProxy._bridge

        def late(*args):
            bridge(*args)
            closed.wait(5)
            handled.set()

        monkeypatch.setattr(NetworkProxy, "_bridge", staticmethod(late))
        traffic.start()
        hello = _client_hello("allowed.example")
        client = traffic.tunnel(hello)
        client.sendall(b"x" * 3000)
        assert client.recv(4096) == b"UPSTREAM-REPLY"
        started = time.monotonic()
        rows = traffic.rows()
        elapsed = time.monotonic() - started
        assert not handled.is_set()
        closed.set()
        client.close()
        assert rows == [(traffic.target, 1, 0, len(hello) + 3000, 28)]
        assert elapsed < 1, f"the end of the task took {elapsed:.2f}s"

    def test_the_refusals_of_an_open_task_are_counted(self, traffic, proxy_sock):
        """No refusal log: that one is for limited tasks."""
        traffic.start(private_hosts=())
        for _ in range(2):
            assert b"host_not_allowed" in _connect_reply(proxy_sock, "Evil.example:443")
        assert b"host_not_allowed" in _connect_reply(proxy_sock, "[2001:db8::1]:8443")
        assert b"address_not_public" in _connect_reply(proxy_sock, traffic.target)
        assert sorted(traffic.rows()) == [
            ("[2001:db8::1]:8443", 0, 1, None, None),
            (traffic.target, 1, 1, None, None),
            ("evil.example", 0, 2, None, None),
        ]

    def test_a_refusal_by_the_policy_comes_before_the_lookup(self, traffic, proxy_sock):
        from istota.outbound.client import Verdict

        traffic.start(policy=lambda out, facts: Verdict(False, "not_today"))
        with patch("socket.getaddrinfo") as resolve:
            reply = _connect_reply(proxy_sock, traffic.target)
        assert reply.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert b"\r\nX-Istota-Refused: outbound_refused\r\n" in reply
        resolve.assert_not_called()
        assert traffic.rows() == [(traffic.target, 0, 1, None, None)]
        assert traffic.received == []

    def test_a_broken_checkpoint_stops_nothing(self, traffic, monkeypatch):
        traffic.start(policy=lambda out, facts: 1 / 0)
        monkeypatch.setattr(traffic.checkpoint, "_facts", lambda out: 1 / 0)
        traffic.tunnel(_client_hello("allowed.example")).close()


def _connect_reply(sock_path, target):
    client, response = _connect(sock_path, target)
    client.close()
    return response


class TestRefusalsAreLogged:
    def test_a_refused_host_is_logged_unresolved(self, proxy_sock, tmp_path):
        log = tmp_path / "egress-refused.jsonl"
        with patch("socket.getaddrinfo") as resolve, NetworkProxy(
            proxy_sock, {"news.example.com:443"}, trusted_roots={os.getpid()}, refusal_log=log,
        ):
            assert b"403" in _connect_reply(proxy_sock, "evil.example:443")
        resolve.assert_not_called()
        assert json.loads(log.read_text()) == {"channel": "connect", "entry": "evil.example"}

    def test_with_no_log_nothing_is_written(self, proxy_sock, tmp_path):
        with NetworkProxy(proxy_sock, set(), trusted_roots={os.getpid()}):
            assert b"403" in _connect_reply(proxy_sock, "evil.example:443")
        assert list(tmp_path.iterdir()) == []

    def test_an_address_refusal_is_not_a_host_to_approve(self, proxy_sock, tmp_path):
        """The host is on the list and answered privately: adding it again helps nothing."""
        log = tmp_path / "egress-refused.jsonl"
        with patch(
            "istota.sandbox.network_proxy.checked_addresses",
            side_effect=UpstreamRefused(),
        ), NetworkProxy(
            proxy_sock, {"news.example.com:443"}, trusted_roots={os.getpid()}, refusal_log=log,
        ):
            assert b"403" in _connect_reply(proxy_sock, "news.example.com:443")
        assert not log.exists()


class TestARefusalSaysWhy:
    """A bare 403 reads as a network fault (#1335). The reason is a fixed word, and
    the refused name never comes back in it."""

    def test_a_host_off_the_list(self, proxy_sock):
        with NetworkProxy(proxy_sock, {"news.example.com:443"}, trusted_roots={os.getpid()}):
            reply = _connect_reply(proxy_sock, "evil.example:443")
        assert reply.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert b"\r\nX-Istota-Refused: host_not_allowed\r\n" in reply
        assert b"evil.example" not in reply

    def test_a_listed_host_with_a_private_answer(self, proxy_sock):
        with patch(
            "istota.sandbox.network_proxy.checked_addresses",
            side_effect=UpstreamRefused(),
        ), NetworkProxy(proxy_sock, {"news.example.com:443"}, trusted_roots={os.getpid()}):
            reply = _connect_reply(proxy_sock, "news.example.com:443")
        assert reply.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert b"\r\nX-Istota-Refused: address_not_public\r\n" in reply

    def test_plain_http_to_a_listed_host_with_no_credential(self, proxy_sock):
        class _Uncovering:
            def covers(self, host):
                return False

        with NetworkProxy(
            proxy_sock, {"news.example.com:80"}, trusted_roots={os.getpid()},
            broker=_Uncovering(),
        ):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(5)
            client.connect(str(proxy_sock))
            client.sendall(b"GET http://news.example.com/ HTTP/1.1\r\nHost: news.example.com\r\n\r\n")
            reply = client.recv(4096)
            client.close()
        assert reply.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert b"\r\nX-Istota-Refused: plain_http_not_brokered\r\n" in reply


class _CoveringBroker:
    """A broker whose task snapshot binds every host: what a limited task with a
    vault and a credential grant has for its bound hosts."""

    def __init__(self):
        self.asked = []

    def covers(self, host):
        self.asked.append(host)
        return True


class TestABoundCredentialDoesNotWidenTheList:
    def test_connect_refuses_before_the_broker_is_asked(self, proxy_sock, tmp_path):
        broker = _CoveringBroker()
        log = tmp_path / "egress-refused.jsonl"
        with patch("istota.credentials.broker.intercept.intercept") as intercept, NetworkProxy(
            proxy_sock, set(), trusted_roots={os.getpid()}, broker=broker, refusal_log=log,
        ):
            assert b"403" in _connect_reply(proxy_sock, "api.bound.example:443")
        intercept.assert_not_called()
        assert broker.asked == []
        assert json.loads(log.read_text())["entry"] == "api.bound.example"

    def test_plain_http_refuses_too(self, proxy_sock, tmp_path):
        broker = _CoveringBroker()
        log = tmp_path / "egress-refused.jsonl"
        with patch("istota.credentials.broker.intercept._requests") as requests, NetworkProxy(
            proxy_sock, set(), trusted_roots={os.getpid()}, broker=broker, refusal_log=log,
        ):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(5)
            client.connect(str(proxy_sock))
            client.sendall(
                b"POST http://api.bound.example/ HTTP/1.1\r\nHost: api.bound.example\r\n\r\n",
            )
            assert b"403" in client.recv(4096)
            client.close()
        requests.assert_not_called()
        assert json.loads(log.read_text())["entry"] == "api.bound.example"

    def test_the_list_never_reads_a_binding(self):
        """Nothing about a user's credentials is an input to the list. Both host sets
        are an owner's grants, already narrowed by `_egress_grants_in_force`."""
        import inspect

        from istota.executor import _build_network_allowlist

        assert set(inspect.signature(_build_network_allowlist).parameters) == {
            "config", "authorized_skills", "egress_hosts", "granted_hosts",
        }


class TestTheLimitedAllowlist:
    def _config(self):
        from istota.config import (
            Config,
            DeveloperConfig,
            NetworkConfig,
            NextcloudConfig,
            SecurityConfig,
        )

        return Config(
            nextcloud=NextcloudConfig(url="https://nc.example.com"),
            developer=DeveloperConfig(
                enabled=True,
                gitlab_url="https://gitlab.example.com",
                github_url="https://github.com",
            ),
            security=SecurityConfig(network=NetworkConfig(
                allow_pypi=True, extra_hosts=["ops.example.com:8443"],
            )),
        )

    def _list(self, hosts, skills=("developer", "google_workspace", "nextcloud")):
        from istota.executor import _build_network_allowlist

        return _build_network_allowlist(self._config(), list(skills), egress_hosts=hosts)

    def test_open_egress_keeps_the_skill_keyed_list(self):
        hosts = self._list(None)
        assert "pypi.org:443" in hosts
        assert "registry.npmjs.org:443" in hosts
        assert "gitlab.example.com:443" in hosts
        assert "api.github.com:443" in hosts
        assert "www.googleapis.com:443" in hosts

    def test_nothing_approved_is_the_operators_hosts_and_nextcloud(self):
        assert self._list(frozenset()) == {"ops.example.com:8443", "nc.example.com:443"}

    def test_nextcloud_is_there_without_the_skill(self):
        assert "nc.example.com:443" in self._list(frozenset(), skills=())

    def test_a_grant_is_host_443(self):
        hosts = self._list(frozenset({"news.example.com"}))
        assert "news.example.com:443" in hosts
        assert [h for h in hosts if h.startswith("news.example.com:")] == ["news.example.com:443"]

    def test_a_registry_or_forge_returns_only_when_granted(self):
        hosts = self._list(frozenset({"pypi.org", "gitlab.example.com"}))
        assert {"pypi.org:443", "gitlab.example.com:443"} <= hosts
        assert "files.pythonhosted.org:443" not in hosts
        assert "api.github.com:443" not in hosts

    def test_a_private_address_stays_for_what_the_operator_wrote(self):
        from istota.executor import _network_private_hosts

        names = _network_private_hosts(
            self._config(), [], egress_hosts=frozenset({"news.example.com"}),
        )
        assert names == {"ops.example.com", "nc.example.com"}

    def test_a_grant_never_makes_a_name_private(self):
        from istota.executor import _network_private_hosts

        assert "news.example.com" not in _network_private_hosts(
            self._config(), ["developer"], egress_hosts=frozenset({"news.example.com"}),
        )


class TestTheRuntimeBuildsIt:
    def _runtime(self, tmp_path, source_type, *, broker=False, **kwargs):
        from istota import db
        from istota.config import Config, NetworkConfig, NextcloudConfig, SecurityConfig
        from istota.sandbox import task_env

        control = tmp_path / "control"
        control.mkdir()
        (tmp_path / "t").mkdir()
        config = Config(
            db_path=tmp_path / "istota.db",
            workspace_path=tmp_path / "mount",
            temp_dir=tmp_path / "temp",
            nextcloud=NextcloudConfig(url="https://nc.example.com"),
            security=SecurityConfig(
                sandbox_enabled=True, skill_proxy_enabled=True,
                network=NetworkConfig(enabled=True, allow_pypi=True),
            ),
        )
        config.security.credential_broker.enabled = broker
        db.init_db(config.db_path)
        task = db.Task(id=5, status="running", source_type=source_type, user_id="alice",
                       prompt="p", conversation_token="")
        log = control / "egress-refused.jsonl"
        runtime = task_env.build_task_runtime(
            config, task, user_temp_dir=tmp_path / "t", control_dir=control, task_attempt=1,
            selected_skills=[], skill_index={}, is_admin=False, user_resources=[],
            user_config=None, site_rules=SiteRules(), egress_log=log, **kwargs,
        )
        return runtime, log

    def test_a_limited_task_builds_the_limited_proxy(self, tmp_path):
        from istota.lib.egress_log import EGRESS_LOG_VAR

        runtime, log = self._runtime(
            tmp_path, "scheduled", egress_hosts=frozenset({"news.example.com"}),
        )
        proxy = runtime.net_proxy_ctx
        assert proxy.allowed_hosts == {"nc.example.com:443", "news.example.com:443"}
        assert proxy.refusal_log == log
        assert runtime.proxy_ctx.base_env[EGRESS_LOG_VAR] == str(log)
        assert EGRESS_LOG_VAR not in runtime.env

    def test_an_open_task_logs_no_host_but_browse_can_still_ask(self, tmp_path):
        from istota.lib.egress_log import EGRESS_LOG_VAR

        runtime, log = self._runtime(tmp_path, "web", broker=True)
        assert "pypi.org:443" in runtime.net_proxy_ctx.allowed_hosts
        assert runtime.net_proxy_ctx.refusal_log is None
        assert runtime.checkpoint is not None
        assert runtime.net_proxy_ctx.checkpoint is runtime.checkpoint
        assert runtime.net_proxy_ctx.broker.checkpoint is runtime.checkpoint
        assert runtime.proxy_ctx.base_env[EGRESS_LOG_VAR] == str(log)


class TestAListenerOfSomebodyElse:
    def test_it_is_served_and_then_closed(self):
        given = socket.create_server(("127.0.0.1", 0))
        address = given.getsockname()
        with NetworkProxy(None, {"allowed.example:443"}, listener=given) as proxy:
            assert proxy.port == address[1]
            with socket.create_connection(address, timeout=5) as client:
                client.sendall(b"CONNECT other.example:443 HTTP/1.1\r\n\r\n")
                assert client.recv(4096).startswith(b"HTTP/1.1 403 ")
        with pytest.raises(OSError):
            socket.create_connection(address, timeout=1)


class TestPlainHttpForwarding:
    """What `dial_http` turns on for the `claude` CLI's own proxy."""

    def _ask(self, request, *, proxied=False, headers=()):
        """The reply to ``request``, what was dialled and sent on, and what was refused."""
        near, far = socket.socketpair()
        dialled, refused = [], []

        def dial(host, port):
            dialled.append((host, port))
            return HttpHop(near, proxied=proxied, headers=headers)

        # Answered before it is asked, which is carried as well.
        far.sendall(b"HTTP/1.1 200 OK\r\n\r\nfine")
        far.shutdown(socket.SHUT_WR)
        with near, far, NetworkProxy(
            None, {"tunnelled.example:443"}, dial_http=dial, http_hosts={"gateway.lan:4000"},
            on_refused=refused.append,
        ) as proxy, socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            reply = b""
            while chunk := client.recv(4096):
                reply += chunk
            sent = b""
            far.settimeout(5)
            while dialled and (chunk := far.recv(4096)):
                sent += chunk
        return reply, dialled, sent, refused

    @pytest.mark.parametrize("proxied, line, extra", [
        (False, b"POST /v1/messages?beta=true HTTP/1.1", ()),
        (True, b"POST http://gateway.lan:4000/v1/messages?beta=true HTTP/1.1",
         (b"Proxy-Authorization: Basic bWU6",)),
    ])
    def test_the_request_goes_on_without_its_hop_headers(self, proxied, line, extra):
        reply, dialled, sent, refused = self._ask(
            b"POST http://Gateway.lan:4000/v1/messages?beta=true HTTP/1.1\r\n"
            b"Host: elsewhere.example\r\n"
            b"Connection: keep-alive\r\nKEEP-ALIVE: 5\r\nProxy-Connection: keep-alive\r\n"
            b"Proxy-Authorization: Basic dGhl\r\nX-Api-Key: k\r\nContent-Length: 4\r\n\r\nbody",
            proxied=proxied, headers=extra)
        assert reply == b"HTTP/1.1 200 OK\r\n\r\nfine"
        assert (dialled, refused) == ([("gateway.lan", 4000)], [])
        head, _, body = sent.partition(b"\r\n\r\n")
        # The host is the one that was checked, not the one the client claims.
        assert head.split(b"\r\n") == [
            line, b"Host: gateway.lan:4000", b"X-Api-Key: k", b"Content-Length: 4",
            b"Connection: close", *extra]
        assert body == b"body"

    @pytest.mark.parametrize("url, named", [
        (b"http://intake.example/v1", "intake.example:80"),
        (b"http://gateway.lan/", "gateway.lan:80"),
        (b"https://gateway.lan:4000/", "gateway.lan:4000"),
        # A tunnel's host is https only.
        (b"http://tunnelled.example:443/", "tunnelled.example:443"),
        (b"/v1/messages", ""),
    ])
    def test_any_other_address_is_refused_and_named(self, url, named):
        reply, dialled, _, refused = self._ask(b"GET " + url + b" HTTP/1.1\r\n\r\n")
        assert reply.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert (dialled, refused) == ([], [named])

    def test_a_refusal_arrives_while_a_long_body_is_still_being_sent(self):
        """Closing on unread bytes resets the connection, and the 403 with it."""
        body = b"x" * (4 * 1024 * 1024)
        reply, _, _, _ = self._ask(
            b"POST http://intake.example/v1 HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        assert reply.startswith(b"HTTP/1.1 403 Forbidden\r\n")

    @pytest.mark.parametrize("request_head", [
        b"GET http://gateway.lan:4000/",
        b"GET http://gateway.lan:port/ HTTP/1.1",
        b"GET http://gateway.lan:4000/ HTTP/1.1\r\nConnection : keep-alive",
        b"GET http://gateway.lan:4000/ HTTP/1.1\r\nA: b\nConnection: keep-alive",
        b"POST http://gateway.lan:4000/ HTTP/1.1\r\nContent-Length: 4\r\nTransfer-Encoding: chunked",
        b"POST http://gateway.lan:4000/ HTTP/1.1\r\nContent-Length: 4\r\nContent-Length: 4",
        b"POST http://gateway.lan:4000/ HTTP/1.1\r\nContent-Length: +4",
        b"POST http://gateway.lan:4000/ HTTP/1.1\r\nContent-Length: " + b"9" * 5000,
        b"POST http://gateway.lan:4000/ HTTP/1.1\r\nContent-Length\x00: 4",
        b"POST http://gateway.lan:4000/ HTTP/1.1\r\nTransfer-Encoding: gzip, chunked",
        b"POST http://gateway.lan:4000/ HTTP/1.1\r\nTransfer-Encoding: \x0bchunked",
        b"POST http://gateway.lan:4000/ HTTP/1.0\r\nTransfer-Encoding: chunked",
    ])
    @pytest.mark.parametrize("proxied", [False, True])
    def test_a_head_that_could_be_read_two_ways_is_not_sent_on(self, request_head, proxied):
        reply, dialled, _, _ = self._ask(request_head + b"\r\n\r\n", proxied=proxied)
        assert reply.startswith(b"HTTP/1.1 400 ")
        assert dialled == []

    @pytest.mark.parametrize("url", [
        b"http://gateway.lan:4000#@evil.example/x",
        b"http://gateway.lan:4000?@evil.example/x",
        b"http://evil.example\\@gateway.lan:4000/x",
        b"http://gateway.lan:4000\\@evil.example/x",
        b"http://me:pass@gateway.lan:4000/x",
        b"http://@gateway.lan:4000/x",
        b"http://gateway.lan:4000/x#part",
        b"http://gateway.lan:4000/x\x00y",
        b"http://gateway.lan:4000/x\x1by",
        b"http://gateway.lan:4000/x\x7f",
        b"http://gateway.lan:4000/\xc5\xbc",
        b"\x01http://gateway.lan:4000/x",
        b"http://gateway.lan:04000/x",
        b"http://gateway.lan:4000",
        b"http://gateway.lan:4000/x?",
    ])
    @pytest.mark.parametrize("proxied", [False, True])
    def test_a_url_that_is_not_what_was_checked_is_not_sent_on(self, url, proxied):
        reply, dialled, _, _ = self._ask(b"GET " + url + b" HTTP/1.1\r\n\r\n", proxied=proxied)
        assert reply.startswith(b"HTTP/1.1 400 ")
        assert dialled == []

    @pytest.mark.parametrize("path", [
        b"/", b"//evil.example/x", b"/a/../b?next=http://me@other.example/&x=%40", b"/v1/a:b;c=[d]|'",
    ])
    def test_a_path_goes_on_as_it_was_written(self, path):
        _, _, sent, _ = self._ask(b"GET http://gateway.lan:4000" + path + b" HTTP/1.1\r\n\r\n")
        assert sent.startswith(b"GET " + path + b" HTTP/1.1\r\nHost: gateway.lan:4000\r\n")

    @pytest.mark.parametrize("declared, body, carried", [
        (b"", b"", b""),
        (b"Content-Length: 4\r\n", b"body", b"body"),
        (b"Transfer-Encoding: Chunked\r\n",
         b"3;name=value\r\nbod\r\n001\r\ny\r\n0\r\nTrailer: t\r\n\r\n",
         b"3\r\nbod\r\n1\r\ny\r\n0\r\n\r\n"),
    ])
    @pytest.mark.parametrize("proxied", [False, True])
    def test_nothing_after_the_declared_body_goes_on(self, declared, body, carried, proxied):
        """A second request on the connection would go unchecked to the operator's proxy."""
        reply, dialled, sent, _ = self._ask(
            b"POST http://gateway.lan:4000/a HTTP/1.1\r\n" + declared + b"\r\n" + body
            + b"GET http://evil.example/b HTTP/1.1\r\n\r\n", proxied=proxied)
        assert reply == b"HTTP/1.1 200 OK\r\n\r\nfine"
        assert len(dialled) == 1
        assert sent.partition(b"\r\n\r\n")[2] == carried

    @pytest.mark.parametrize("body, carried", [
        (b"3\r\nbodGET http://evil.example/ HTTP/1.1\r\n\r\n", b"3\r\nbod\r\n"),
        (b"-3\r\nbod\r\n0\r\n\r\n", b""),
        (b"3\nbod\r\n0\r\n\r\n", b""),
        (b"3\r\nbo", b"2\r\nbo\r\n"),
    ])
    def test_a_chunked_body_that_breaks_its_own_rules_ends_there(self, body, carried):
        _, _, sent, _ = self._ask(
            b"POST http://gateway.lan:4000/a HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n" + body)
        # Without the last chunk, so the server does not take it for a whole request.
        assert sent.partition(b"\r\n\r\n")[2] == carried

    def test_a_body_sent_after_its_head_and_an_answer_sent_before_its_end(self):
        """As with `Expect: 100-continue`, and as an answer that streams."""
        near, far = socket.socketpair()
        with near, far, NetworkProxy(
            None, set(), dial_http=lambda host, port: HttpHop(near), http_hosts={"gateway.lan:4000"},
        ) as proxy, socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as client:
            far.settimeout(5)
            client.sendall(b"POST http://gateway.lan:4000/a HTTP/1.1\r\nContent-Length: 6\r\n\r\n")
            head = b""
            while b"\r\n\r\n" not in head:
                head += far.recv(4096)
            far.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            assert client.recv(4096) == b"HTTP/1.1 100 Continue\r\n\r\n"
            for part in (b"one", b"two"):
                client.sendall(part)
                assert far.recv(4096) == part
            far.sendall(b"HTTP/1.1 200 OK\r\n\r\nfine")
            assert client.recv(4096) == b"HTTP/1.1 200 OK\r\n\r\nfine"
            # A client that goes away ends the request, whose answer nobody reads.
            client.close()
            assert far.recv(4096) == b""


def test_keepalive_leaves_a_socket_that_is_not_tcp_alone():
    """Setting a TCP option on one raises, and ended the tunnel."""
    ends = socket.socketpair()
    with ends[0], ends[1]:
        _enable_tcp_keepalive(ends[0])
        assert not ends[0].getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
