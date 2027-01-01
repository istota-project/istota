"""Unix socket CONNECT proxy for network isolation.

Runs in the host network namespace, listens on a Unix socket.
Inside the bwrap sandbox (--unshare-net), a TCP-to-Unix bridge
forwards connections from 127.0.0.1:PORT to this socket.
HTTPS CONNECT requests to allowlisted host:port pairs are tunneled. With the
credential broker enabled, bound HTTP destinations use its grant-checked parser.

The allowlist names a host, so the proxy checks what the name reaches
(ISSUE-883): every upstream connect, raw or brokered, goes to an address
`net_guard` passed, resolved once and pinned, and a non-public address only
for a name on ``private_hosts``. A raw tunnel then carries only TLS whose
ClientHello names the CONNECT host. The HTTP ``Host`` inside that TLS is not
visible here, so a shared front that routes on it (domain fronting) is still
reachable through an allowed name; only the broker's interception sees it.

A site an admin blocked is refused before the allowlist is looked at, with no checkpoint too.
What the allowlist lets through is asked at the task's outbound checkpoint before the
name is looked up, and what each connection carried is reported when it ends.
"""

import ipaddress
import logging
import re
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, urlsplit

from istota.lib.atomic_write import write_text_atomic
from istota.lib.egress_log import append_refusal
from istota.outbound.client import Outgoing
from istota.sandbox import net_guard, peer_process
from istota.sandbox.unix_server import LoopbackServer, UnixSocketServer, arm_until, drain_queued

if TYPE_CHECKING:
    from istota.outbound.checkpoint import Checkpoint

logger = logging.getLogger("istota.sandbox.network_proxy")

# Owner-only, so no other local user can reach the CONNECT allowlist. This
# proxy's own decision, stated here rather than inherited from the server
# lifecycle it is handed to.
SOCKET_MODE = 0o600

# Listen backlog. Every connection is a sandboxed process reaching for the
# network, and the bridge opens one per outbound TCP connection.
LISTEN_BACKLOG = 32

# Connections one task may hold open; a raw tunnel costs two host threads.
DEFAULT_MAX_CONNECTIONS = 128
BUSY_REPLY = b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n"
#: A refusal names its reason, as the broker's do, so a task can tell "not granted"
#: from a network fault. Fixed words: the refused name never goes back in a reply.
_REFUSED_HOST = (
    b"HTTP/1.1 403 Forbidden\r\nX-Istota-Refused: host_not_allowed\r\n"
    b"Connection: close\r\n\r\n"
)
_REFUSED_ADDRESS = (
    b"HTTP/1.1 403 Forbidden\r\nX-Istota-Refused: address_not_public\r\n"
    b"Connection: close\r\n\r\n"
)
_REFUSED_OUTBOUND = (
    b"HTTP/1.1 403 Forbidden\r\nX-Istota-Refused: outbound_refused\r\n"
    b"Connection: close\r\n\r\n"
)
_REFUSED_BY_ADMIN = (
    b"HTTP/1.1 403 Forbidden\r\nX-Istota-Refused: blocked_by_admin\r\n"
    b"Connection: close\r\n\r\n"
)
#: Plain http goes only through the broker, to a host bound to a credential.
_REFUSED_PLAIN_HTTP = (
    b"HTTP/1.1 403 Forbidden\r\nX-Istota-Refused: plain_http_not_brokered\r\n"
    b"Connection: close\r\n\r\n"
)

# One request head, the size h11 holds the broker's to, and the whole time it
# may take to arrive (#890).
MAX_REQUEST_HEAD_BYTES = 65536
REQUEST_DEADLINE_SECONDS = 30
#: How long the body of a refused request is read, and dropped.
REFUSED_BODY_SECONDS = 1

# The child may connect before its spawn callback registers the root.
PEER_REGISTRATION_GRACE_SECONDS = 2.0

# Bridge port inside the sandbox network namespace.  Deterministic since
# each task gets its own namespace — no port conflicts.
BRIDGE_PORT = 18080

# Bridge script written to .developer/net-bridge inside the sandbox.
# Listens on 127.0.0.1:PORT, forwards each TCP connection to the proxy
# Unix socket.  Runs as a background process started by the shell wrapper.
BRIDGE_SCRIPT = """\
#!/usr/bin/env python3
import socket, sys, threading

def bridge(tcp_conn, unix_path):
    unix_conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    unix_conn.connect(unix_path)
    def forward(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data: break
                dst.sendall(data)
        except OSError: pass
        finally:
            try: dst.shutdown(socket.SHUT_WR)
            except OSError: pass
    threading.Thread(target=forward, args=(tcp_conn, unix_conn), daemon=True).start()
    forward(unix_conn, tcp_conn)

sock_path, port = sys.argv[1], int(sys.argv[2])
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(32)
while True:
    conn, _ = srv.accept()
    threading.Thread(target=bridge, args=(conn, sock_path), daemon=True).start()
"""


def _enable_tcp_keepalive(sock: socket.socket) -> None:
    """Enable TCP keepalive on a socket to detect dead connections."""
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # Linux-specific tuning: start probes after 60s idle, every 10s, fail after 6
    for opt, val in [
        ("TCP_KEEPIDLE", 60),
        ("TCP_KEEPINTVL", 10),
        ("TCP_KEEPCNT", 6),
    ]:
        if hasattr(socket, opt):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)


class UpstreamRefused(Exception):
    """The destination resolved to a non-public address no grant covers."""


class _RequestTooLarge(Exception):
    """The request head passed `MAX_REQUEST_HEAD_BYTES`."""


class _RequestTimedOut(Exception):
    """The request head did not arrive by its deadline."""


def _read_until(client: socket.socket, data: bytes, marker: bytes, deadline: float) -> bytes | None:
    """``data`` grown until it holds ``marker``; None if the client closed first."""
    while marker not in data:
        if len(data) > MAX_REQUEST_HEAD_BYTES:
            raise _RequestTooLarge()
        try:
            arm_until(client, deadline)
            chunk = client.recv(4096)
        except TimeoutError:
            raise _RequestTimedOut() from None
        if not chunk:
            return None
        data += chunk
    if len(data.split(marker, 1)[0]) > MAX_REQUEST_HEAD_BYTES:
        raise _RequestTooLarge()
    return data


# A ClientHello is a few KiB; one larger than this is refused, not buffered.
MAX_CLIENT_HELLO_BYTES = 65536
# RFC 8446 5.1: a plaintext record carries at most 2^14 bytes.
_MAX_RECORD_BYTES = 16384


# What `_forward_http` reads one way and the next server could read another is refused.
_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_HEADER_LINE = re.compile(rb"(" + _TOKEN + rb"):([^\x00\r\n]*)")
# The URL is visible ASCII with no fragment and no backslash, which some parsers take for
# the slash that ends a host.
_REQUEST_LINE = re.compile(rb"(" + _TOKEN + rb") ([!\x22$-\[\]-~]+) (HTTP/1\.[01])")
_CONTENT_LENGTH = re.compile(rb"[0-9]{1,18}")
_CHUNK_LINE = re.compile(rb"([0-9A-Fa-f]{1,15})[ \t]*(?:;[^\r\n]*)?")
_MAX_TRAILER_LINES = 100
#: Written anew for the next hop, or for this one alone.
_REPLACED_HEADERS = frozenset({
    b"host", b"connection", b"keep-alive", b"proxy-connection", b"proxy-authorization",
    # Names trailers, which `_declared_body` drops.
    b"trailer",
})


@dataclass(frozen=True)
class HttpHop:
    """Where one plain http request goes next."""

    sock: socket.socket
    #: The other end is a proxy, which is sent the whole URL.
    proxied: bool = False
    #: Header lines to add, without their line ends.
    headers: tuple[bytes, ...] = ()


def authority(url: SplitResult) -> str:
    """``host:port`` as a CONNECT names it. ValueError for a bad port."""
    host = url.hostname or ""
    port = url.port or (80 if url.scheme == "http" else 443)
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _checked_target(url: SplitResult, target: str, name: str) -> tuple[str, str]:
    """The ``Host`` and the path to send on for a URL whose host was checked as ``name``.

    ValueError unless the two together are ``target`` again, but for the case of the host.
    """
    host = name.removesuffix(":80")
    path = f"{url.path}?{url.query}" if url.query else url.path
    if (
        url.netloc.lower() not in (name, host) or not path.startswith("/")
        or target != f"http://{url.netloc}{path}"
    ):
        raise ValueError("the URL is not what was checked")
    return host, path


def _body_length(version: bytes, headers: list[tuple[bytes, bytes]]) -> int | None:
    """How long the body is that a request head declares. None for a chunked one."""
    lengths = [value.strip(b" \t") for name, value in headers if name == b"content-length"]
    codings = [value.strip(b" \t").lower() for name, value in headers if name == b"transfer-encoding"]
    if codings:
        if lengths or codings != [b"chunked"] or version != b"HTTP/1.1":
            raise ValueError("no one body length")
        return None
    if not lengths:
        return 0
    if len(lengths) > 1 or not _CONTENT_LENGTH.fullmatch(lengths[0]):
        raise ValueError("no one body length")
    return int(lengths[0])


def _declared_body(client: socket.socket, start: bytes, length: int | None) -> Iterator[bytes]:
    """The body of ``length`` bytes, or a chunked one, that begins with ``start``.

    Chunks are written anew, without extensions or trailers. What the client sends after the
    body is read and dropped, which is also how its going away is noticed. An OSError where
    the body breaks off or breaks its own rules.
    """
    unread = bytearray(start)

    def receive() -> None:
        data = client.recv(65536)
        if not data:
            raise ConnectionError("the client left in the middle of its body")
        unread.extend(data)

    def take(size: int) -> Iterator[bytes]:
        while size:
            if not unread:
                receive()
            piece = bytes(unread[:min(size, 65536)])
            del unread[:len(piece)]
            size -= len(piece)
            yield piece

    def take_line() -> bytes:
        while (end := unread.find(b"\r\n")) < 0:
            if len(unread) > MAX_REQUEST_HEAD_BYTES:
                raise ConnectionError("a line of a chunked body is too long")
            receive()
        line = bytes(unread[:end])
        del unread[:end + 2]
        return line

    if length is not None:
        yield from take(length)
    else:
        while True:
            line = _CHUNK_LINE.fullmatch(take_line())
            if line is None:
                raise ConnectionError("malformed chunk")
            size = int(line[1], 16)
            if size == 0:
                break
            for piece in take(size):
                yield b"%x\r\n%b\r\n" % (len(piece), piece)
            if b"".join(take(2)) != b"\r\n":
                raise ConnectionError("malformed chunk")
        for _ in range(_MAX_TRAILER_LINES):
            if not take_line():
                break
        else:
            raise ConnectionError("too many trailers")
        yield b"0\r\n\r\n"
    while client.recv(65536):
        pass


def _unbracket(host: str) -> str:
    """CONNECT brackets an IPv6 literal; sockets and the address rule do not."""
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def checked_addresses(host: str, port: int, *, private_hosts) -> list[str]:
    """The addresses an upstream connect to ``host`` may use, resolved once.

    Raises `UpstreamRefused` when one is non-public and the name is not on
    ``private_hosts``; empty when nothing resolved.
    """
    addresses, refused = net_guard.checked_addresses(
        _unbracket(host), port, private_hosts=private_hosts,
    )
    if refused is not None:
        raise UpstreamRefused()
    return addresses


def connect_addresses(addresses: list[str], port: int, *, timeout: float = 10) -> socket.socket:
    """A connection to the first of ``addresses`` that accepts; OSError if none."""
    error: OSError = OSError("no address resolved")
    for address in addresses:
        try:
            return socket.create_connection((address, port), timeout=timeout)
        except OSError as exc:
            error = exc
    raise error


def checked_connection(host: str, port: int, *, private_hosts, timeout: float = 10) -> socket.socket:
    """`checked_addresses` then `connect_addresses`: the one upstream connect."""
    return connect_addresses(
        checked_addresses(host, port, private_hosts=private_hosts), port, timeout=timeout,
    )


def _recv_exact(sock: socket.socket, size: int, deadline: float | None = None) -> bytes | None:
    data = b""
    while len(data) < size:
        if deadline is not None:
            arm_until(sock, deadline)
        chunk = sock.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def _u16(data: bytes, pos: int) -> int:
    if pos + 2 > len(data):
        raise ValueError("truncated")
    return int.from_bytes(data[pos:pos + 2], "big")


def _server_name(hello: bytes) -> str | None:
    """The one host_name in a ClientHello body's server_name extension, or None.

    More than one server_name extension, or more than one host name, is
    malformed: a server and this check could otherwise read different ones.
    """
    pos = 2 + 32  # legacy_version, random
    if pos >= len(hello):
        raise ValueError("truncated")
    pos += 1 + hello[pos]  # session id
    pos += 2 + _u16(hello, pos)  # cipher suites
    if pos >= len(hello):
        raise ValueError("truncated")
    pos += 1 + hello[pos]  # compression methods
    if pos == len(hello):
        return None
    end = pos + 2 + _u16(hello, pos)
    pos += 2
    if end != len(hello):
        raise ValueError("extensions length")
    names = []
    while pos < end:
        kind, length = _u16(hello, pos), _u16(hello, pos + 2)
        pos += 4
        if pos + length > end:
            raise ValueError("extension length")
        if kind == 0:
            data = hello[pos:pos + length]
            if 2 + _u16(data, 0) != len(data):
                raise ValueError("server_name length")
            inner = 2
            while inner < len(data):
                if inner + 3 > len(data):
                    raise ValueError("truncated")
                name_type, name_length = data[inner], _u16(data, inner + 1)
                inner += 3
                if inner + name_length > len(data):
                    raise ValueError("truncated")
                if name_type == 0:
                    names.append(data[inner:inner + name_length].decode("ascii"))
                inner += name_length
        pos += length
    if len(names) > 1:
        raise ValueError("several server names")
    return names[0] if names else None


def read_client_hello(
    sock: socket.socket, deadline: float | None = None,
) -> tuple[bytes, str | None] | None:
    """The records carrying a client's first ClientHello, and the name it asks for.

    None when the first bytes are not a TLS handshake, the hello is malformed
    or over `MAX_CLIENT_HELLO_BYTES`, the client closed first, or ``deadline``
    passed. The records are returned whole, to be forwarded upstream unchanged.
    """
    raw = b""
    handshake = b""
    try:
        while True:
            header = _recv_exact(sock, 5, deadline)
            if header is None or header[0] != 0x16 or header[1] != 0x03:
                return None
            length = _u16(header, 3)
            if not 0 < length <= _MAX_RECORD_BYTES:
                return None
            body = _recv_exact(sock, length, deadline)
            if body is None:
                return None
            raw += header + body
            handshake += body
            if len(raw) > MAX_CLIENT_HELLO_BYTES or handshake[0] != 0x01:
                return None
            if len(handshake) < 4:
                continue
            needed = 4 + int.from_bytes(handshake[1:4], "big")
            if needed > MAX_CLIENT_HELLO_BYTES:
                return None
            if len(handshake) >= needed:
                return raw, _server_name(handshake[4:needed])
    except (ValueError, OSError):
        return None


def _sni_matches(server_name: str | None, host: str) -> bool:
    """Whether a ClientHello's name is the CONNECT host's.

    RFC 6066 leaves IP literals out of SNI, so a tunnel opened to an address
    may carry none; the broker's `check_sni` makes the same exception.
    """
    host = _unbracket(host)
    if server_name is None:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return False
        return True
    return net_guard.normal_host(server_name) == net_guard.normal_host(host)


def write_bridge_script(path: Path) -> None:
    """Write the TCP-to-Unix bridge script to the given path.

    Replaced whole, since the user's other tasks start from the same file.
    """
    write_text_atomic(path, BRIDGE_SCRIPT, mode=0o700)


def may_send(checkpoint: "Checkpoint | None", path: str, host: str, port: int) -> bool:
    """Ask the checkpoint. Before the name is looked up, since that already leaves."""
    if checkpoint is None:
        return True
    return checkpoint.ask(Outgoing(path, _unbracket(host), port=port)).allowed


def report_refused(
    checkpoint: "Checkpoint | None", path: str, host: str, port: int, *,
    blocked: bool = False, unlisted: bool = False,
) -> None:
    """A refusal by a check of the proxy's own; the checkpoint counts its own itself."""
    if checkpoint is not None:
        checkpoint.done(path, _unbracket(host), port=port, refused=True,
                        blocked=blocked, unlisted=unlisted)


class Upstream:
    """One connection out, and how much it carried.

    A chunk counts before it is sent. `NetworkProxy.stop` shuts the connection and then
    reads the count, so whatever left is in it, with no wait for the handler's thread.
    """

    def __init__(self, sock: socket.socket):
        #: What the bytes go through. The broker puts its TLS here.
        self.sock = sock
        self.sent = 0
        self.received = 0
        self.other_key = False
        # A dup, because `wrap_socket` detaches the socket it is given.
        self._handle = sock.dup()

    def sendall(self, data: bytes) -> None:
        self.sent += len(data)
        self.sock.sendall(data)

    def recv(self, size: int) -> bytes:
        data = self.sock.recv(size)
        self.received += len(data)
        return data

    def settimeout(self, seconds: float | None) -> None:
        self.sock.settimeout(seconds)

    def shutdown(self, how: int) -> None:
        self.sock.shutdown(how)

    def shut(self) -> None:
        """End it from another thread, whatever the handler is doing."""
        try:
            self._handle.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self) -> None:
        self._handle.close()


class NetworkProxy:
    """CONNECT proxy on a Unix socket with domain allowlist.

    With no ``socket_path`` it serves 127.0.0.1 instead, at ``port``, and whoever connects,
    since TCP names no peer. Only `sandbox.cli_proxy` does that, for the `claude` CLI. Where
    that CLI has a network namespace, ``listener`` is the socket opened inside it, which
    nothing outside can reach. Without one the CLI has the daemon's network anyway.
    ``dial_http`` and ``http_hosts`` are for it too: its model endpoint may be plain http.

    ``blocked`` is a task's `SiteRules.blocks`. The `claude` CLI's proxy gets none, and the
    way to ``http_hosts`` does not ask it.

    Usage::

        with NetworkProxy(sock_path, allowed_hosts) as proxy:
            # Register the brain child through its spawn callback.
            proxy.authorize_pid(child.pid)
            # Claude subprocess runs in sandbox with --unshare-net
            ...

    Raw TLS unless an optional broker covers the host in the task snapshot.
    TLS is end-to-end between the client and upstream.
    """

    def __init__(
        self,
        socket_path: Path | None,
        allowed_hosts: set[str],  # {"api.anthropic.com:443", ...}
        *,
        trusted_roots: Iterable[int] = (),
        broker=None,
        private_hosts: Iterable[str] = (),
        max_connections: int = DEFAULT_MAX_CONNECTIONS,
        refusal_log: Path | None = None,
        checkpoint: "Checkpoint | None" = None,
        dial: Callable[[str, int], socket.socket] | None = None,
        dial_http: Callable[[str, int], HttpHop] | None = None,
        http_hosts: Iterable[str] = (),
        on_refused: Callable[[str], None] | None = None,
        listener: socket.socket | None = None,
        blocked: Callable[[str], bool] | None = None,
    ):
        self.allowed_hosts = allowed_hosts
        self._blocked = blocked
        # Connects to an allowed host some other way; no address is looked up here then.
        self._dial = dial
        # With no broker: connects to a host of `http_hosts` for a plain http request.
        self._dial_http = dial_http
        self.http_hosts = frozenset(http_hosts)
        # Told each host that is not on the allowlist.
        self._on_refused = on_refused
        self.checkpoint = checkpoint
        # A limited task's `egress-refused.jsonl`; None records nothing.
        self.refusal_log = refusal_log
        self.broker = broker
        # Exact names whose addresses may be non-public. A wildcard is left out,
        # since this allowlist has none.
        self.private_hosts = frozenset(
            host for host in net_guard.host_set(private_hosts) if not net_guard.is_wildcard_host(host)
        )
        # Open connections, a raw tunnel's without a timeout: `stop` ends and reports them.
        self._upstreams: dict[Upstream, tuple[str, str, int]] = {}
        self._upstreams_lock = threading.Lock()
        self._stopped = False
        self._peer_roots = peer_process.PeerRoots()
        for pid in trusted_roots:
            self.authorize_pid(pid)
        # Resolved per connection, not captured here: the accept loop
        # used to call `self._handle_connection` at accept time, and a
        # test substitutes it on the instance.
        def handler(client: socket.socket) -> None:
            self._handle_connection(client)

        self._loopback: LoopbackServer | None = None
        self._server: UnixSocketServer
        if socket_path is None:
            self._server = self._loopback = LoopbackServer(
                handler, name="network-proxy", label="Loopback network proxy",
                backlog=LISTEN_BACKLOG, logger=logger, max_connections=max_connections,
                busy_reply=BUSY_REPLY, listener=listener,
            )
        else:
            self._server = UnixSocketServer(
                socket_path, handler, name="network-proxy", label="Network proxy",
                socket_mode=SOCKET_MODE, backlog=LISTEN_BACKLOG, logger=logger,
                max_connections=max_connections, busy_reply=BUSY_REPLY,
            )

    def authorize_pid(self, pid: int) -> None:
        """Serve only this process and its descendants, pinned to its lifetime."""
        if not self._peer_roots.authorize(pid):
            logger.warning("network_proxy_root_unregistered pid=%s", pid)

    @property
    def socket_path(self) -> Path:
        """The path the server is bound to. One copy, held by the server."""
        return self._server.socket_path

    @property
    def port(self) -> int:
        """Where a proxy with no socket path listens, once started."""
        return self._loopback.port if self._loopback is not None else 0

    def start(self) -> None:
        self._stopped = False
        self._server.start()
        logger.debug(
            "Network proxy started on %s (allowed: %s)",
            self.socket_path, self.allowed_hosts,
        )

    def stop(self) -> None:
        self._server.stop()
        with self._upstreams_lock:
            self._stopped = True
            for upstream in self._upstreams:
                upstream.shut()
            for upstream, (path, host, port) in self._upstreams.items():
                self._report(upstream, path, host, port)
            self._upstreams.clear()
        logger.debug("Network proxy stopped")

    @contextmanager
    def carry(self, sock: socket.socket, path: str, host: str, port: int) -> Iterator[Upstream]:
        """``sock`` as an `Upstream` that `stop` can end.

        It is reported once, here or there, and under the lock: a handler that ends while
        the proxy stops has then reported before `stop` returns.
        """
        upstream = Upstream(sock)
        try:
            with self._upstreams_lock:
                # A handler that connected while the proxy stopped sends nothing.
                if self._stopped:
                    raise OSError("the proxy has stopped")
                self._upstreams[upstream] = (path, host, port)
            yield upstream
        finally:
            with self._upstreams_lock:
                if self._upstreams.pop(upstream, None) is not None:
                    self._report(upstream, path, host, port)
                upstream.close()

    def _report(self, upstream: Upstream, path: str, host: str, port: int) -> None:
        if self.checkpoint is not None:
            self.checkpoint.done(
                path, _unbracket(host), port=port, bytes_sent=upstream.sent,
                bytes_received=upstream.received, other_key=upstream.other_key,
            )

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    def _handle_connection(self, client: socket.socket) -> None:
        try:
            pid = None if self._loopback else peer_process.peer_pid(client)
            if not self._loopback and not self._peer_roots.contains(
                pid, grace_seconds=PEER_REGISTRATION_GRACE_SECONDS,
            ):
                logger.warning("network_proxy_rejected pid=%s reason=peer", pid)
                # Drain only bytes already queued, without parsing a request.
                # Unread bytes at close can discard the refusal on Linux.
                client.setblocking(False)
                try:
                    for _ in range(16):
                        if not client.recv(4096):
                            break
                except OSError:
                    pass
                client.settimeout(1)
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
            data = _read_until(client, b"", b"\r\n", deadline)
            if data is None:
                return

            first_line = data.split(b"\r\n")[0].decode("utf-8", errors="replace")
            parts = first_line.split()
            if len(parts) < 2:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return

            method = parts[0].upper()

            if method == "CONNECT":
                # Consume remaining headers up to blank line
                data = _read_until(client, data, b"\r\n\r\n", deadline)
                if data is None:
                    return

                client.settimeout(30)
                target = parts[1]
                if ":" in target:
                    host, port_str = target.rsplit(":", 1)
                    try:
                        port = int(port_str)
                    except ValueError:
                        client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                        return
                else:
                    host = target
                    port = 443

                self._handle_connect(client, host, port)
            elif self.broker is not None:
                client.settimeout(30)
                self._handle_http(client, parts[1], data)
            elif self._dial_http is not None:
                self._forward_http(client, data, deadline, self._dial_http)
            else:
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")

        except _RequestTooLarge:
            self._answer(client, b"HTTP/1.1 431 Request Header Fields Too Large\r\nConnection: close\r\n\r\n")
        except _RequestTimedOut:
            self._answer(client, b"HTTP/1.1 408 Request Timeout\r\nConnection: close\r\n\r\n")
        except Exception:
            logger.debug("Error handling network proxy connection", exc_info=True)
        finally:
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _answer(client: socket.socket, reply: bytes) -> None:
        """Best-effort, because a peer past a limit may no longer be reading."""
        try:
            drain_queued(client)
            client.settimeout(1)
            client.sendall(reply)
        except OSError:
            pass

    def _answer_to_the_end(self, client: socket.socket, reply: bytes) -> None:
        """`_answer` for a client that may still be sending its body. Closing on that
        would reset the connection, and the reply with it."""
        self._answer(client, reply)
        deadline = time.monotonic() + REFUSED_BODY_SECONDS
        try:
            client.shutdown(socket.SHUT_WR)
            while True:
                arm_until(client, deadline)
                if not client.recv(65536):
                    return
        except OSError:
            pass

    def _refuse_blocked(self, client: socket.socket, host: str, port: int) -> bool:
        """Answer for a site that an admin blocked. Whether it is one, which it is too where
        the comparison fails."""
        if self._blocked is None:
            return False
        try:
            blocked = self._blocked(_unbracket(host))
        except Exception as exc:  # noqa: BLE001 - what was not compared is not opened
            logger.warning("site_rules_failed: %s", type(exc).__name__)
            blocked = True
        if blocked:
            # Not in the refusal log: the owner of a limited job cannot answer this.
            report_refused(self.checkpoint, "shell", host, port, blocked=True)
            client.sendall(_REFUSED_BY_ADMIN)
        return blocked

    def _handle_http(self, client, url, data):
        from istota.credentials.broker.bindings import credential_host
        from istota.credentials.broker.intercept import _requests
        try:
            parsed = urlsplit(url)
            if parsed.scheme != "http" or parsed.fragment:
                raise ValueError("expected HTTP URL")
            target = credential_host(url, allow_http=True)
            host = parsed.hostname
            port = parsed.port or 80
            if self._refuse_blocked(client, host, port):
                return
            authority = f"[{host}]" if ":" in host else host
            if f"{authority}:{port}" not in self.allowed_hosts:
                append_refusal(self.refusal_log, "connect", host.lower())
                report_refused(self.checkpoint, "shell", host, port, unlisted=True)
                client.sendall(_REFUSED_HOST)
                return
            if not self.broker.covers(target):
                report_refused(self.checkpoint, "shell", host, port)
                client.sendall(_REFUSED_PLAIN_HTTP)
                return
        except ValueError:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            return
        _requests(self.broker, client, host, port, target, plain_http=True, initial_data=data,
                  private_hosts=self.private_hosts, carry=self.carry)

    def _forward_http(
        self, client: socket.socket, data: bytes, deadline: float,
        dial: Callable[[str, int], HttpHop],
    ) -> None:
        """Send one plain http request on, and its answer back as it comes.

        The next server is sent a URL and a body written from what was checked here, and
        nothing else of the client's. An operator's proxy would go anywhere it was told.
        """
        whole = _read_until(client, data, b"\r\n\r\n", deadline)
        if whole is None:
            return
        client.settimeout(30)
        head, _, body = whole.partition(b"\r\n\r\n")
        first, *lines = head.split(b"\r\n")
        try:
            request = _REQUEST_LINE.fullmatch(first)
            if request is None:
                raise ValueError("malformed request line")
            method, version = request[1], request[3]
            kept, headers = [], []
            for line in lines:
                field = _HEADER_LINE.fullmatch(line)
                if field is None:
                    raise ValueError("malformed header")
                headers.append((field[1].lower(), field[2]))
                if field[1].lower() not in _REPLACED_HEADERS:
                    kept.append(line)
            length = _body_length(version, headers)
            target = request[2].decode("ascii")
            url = urlsplit(target)
            name = authority(url)
            if "@" in url.netloc:
                raise ValueError("a login in the URL")
            if url.scheme != "http" or not url.hostname or name not in self.http_hosts:
                if self._on_refused is not None:
                    self._on_refused(name if url.hostname else "")
                self._answer_to_the_end(client, _REFUSED_HOST)
                return
            # RFC 9112 3.2.2: the host in the URL stands, whatever the client's Host says.
            host_line, path = _checked_target(url, target, name)
        except ValueError:
            self._answer_to_the_end(client, b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
            return
        host, port = url.hostname, url.port or 80
        try:
            hop = dial(host, port)
        except OSError as e:
            logger.debug("Network proxy upstream connect failed: %s: %s", name, e)
            self._answer_to_the_end(client, b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            return

        to = f"http://{host_line}{path}" if hop.proxied else path
        sent = b"\r\n".join([
            b" ".join((method, to.encode(), version)), b"Host: " + host_line.encode(), *kept,
            b"Connection: close", *hop.headers, b"", b""])
        with hop.sock, self.carry(hop.sock, "shell", host, port) as upstream:
            upstream.sendall(sent)
            client.settimeout(None)
            upstream.settimeout(None)
            _enable_tcp_keepalive(hop.sock)
            self._bridge(client, upstream, name, upload=_declared_body(client, body, length))

    def _handle_connect(
        self, client: socket.socket, host: str, port: int,
    ) -> None:
        if self._refuse_blocked(client, host, port):
            return
        target = f"{host}:{port}"
        if target not in self.allowed_hosts:
            # A refused name can carry data, so a limited task's stays in its refusal log.
            logger.debug("Network proxy blocked: %s", "(not logged)" if self.refusal_log else target)
            append_refusal(self.refusal_log, "connect", host.lower())
            report_refused(self.checkpoint, "shell", host, port, unlisted=True)
            if self._on_refused is not None:
                self._on_refused(target)
            client.sendall(_REFUSED_HOST)
            return

        brokered = False
        if self.broker is not None:
            from istota.credentials.broker.bindings import https_host
            from istota.credentials.broker.intercept import intercept
            brokered = self.broker.covers(https_host(f"https://{host}:{port}"))
        path = "broker" if brokered else "shell"
        if not may_send(self.checkpoint, path, host, port):
            client.sendall(_REFUSED_OUTBOUND)
            return

        try:
            addresses = [] if self._dial is not None else checked_addresses(
                host, port, private_hosts=self.private_hosts)
        except UpstreamRefused:
            logger.warning("network_proxy_rejected target=%s reason=address", target)
            report_refused(self.checkpoint, path, host, port)
            client.sendall(_REFUSED_ADDRESS)
            return

        if brokered:
            # Each upstream connect it makes is checked again, by name. Its first request
            # is what was asked about here.
            intercept(self.broker, client, host, port, private_hosts=self.private_hosts,
                      carry=self.carry, asked=True)
            return

        try:
            sock = (connect_addresses(addresses, port) if self._dial is None
                    else self._dial(host, port))
        except OSError as e:
            logger.debug(
                "Network proxy upstream connect failed: %s: %s", target, e,
            )
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return

        with sock, self.carry(sock, "shell", host, port) as upstream:
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            hello = read_client_hello(client, time.monotonic() + REQUEST_DEADLINE_SECONDS)
            if hello is None or not _sni_matches(hello[1], host):
                logger.warning("network_proxy_rejected target=%s reason=sni", target)
                return
            upstream.sendall(hello[0])

            # Clear the 30s request-parsing timeout — the tunnel may be
            # idle for long stretches during streaming API responses.
            client.settimeout(None)
            upstream.settimeout(None)

            # Enable TCP keepalive on upstream to detect dead connections
            # (NAT timeouts, load balancer drops, etc.)
            _enable_tcp_keepalive(sock)

            logger.debug("Network proxy tunnel established: %s", target)

            self._bridge(client, upstream, target)

    @staticmethod
    def _bridge(
        a: socket.socket, b: Upstream, target: str = "", *,
        upload: Iterator[bytes] | None = None,
    ) -> None:
        """Bidirectional forwarding between the client and its upstream.

        With ``upload`` the upstream gets that in place of what the client sends.
        """

        def received(src: socket.socket | Upstream) -> Iterator[bytes]:
            while data := src.recv(65536):
                yield data

        def forward(
            pieces: Iterator[bytes], dst: socket.socket | Upstream, label: str,
        ) -> None:
            try:
                for data in pieces:
                    dst.sendall(data)
            except OSError as e:
                logger.debug("Network proxy bridge %s error: %s", label, e)
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        label = f"[{target}]" if target else ""
        t = threading.Thread(
            target=forward, args=(upload or received(a), b, f"{label} client→upstream"),
            daemon=True,
        )
        t.start()
        forward(received(b), a, f"{label} upstream→client")
        t.join(timeout=5)
        # The handler's connection slot is what bounds this thread, so it may
        # not outlive the handler. On Linux closing a socket does not wake a
        # blocked `recv`; a shutdown does.
        if t.is_alive():
            for sock in (a, b):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            t.join()
        logger.debug("Network proxy tunnel closed: %s", target)
