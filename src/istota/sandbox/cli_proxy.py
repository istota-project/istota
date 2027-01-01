"""Holds a `claude` CLI process to the model endpoint, through a proxy of its own.

The CLI runs outside the sandbox and sends telemetry to third parties unless a switch
tells it not to. `held_to_endpoint` gives one CLI run a `NetworkProxy` on 127.0.0.1 that
carries the endpoint and refuses the rest.

With ``namespace`` the CLI starts in a network namespace that holds a loopback and
nothing else. `cli_launcher` opens the listening socket in there and hands it to
`_Handover`, whose proxy answers on it and dials from the daemon's network. So the proxy
is the only thing the CLI can connect to, whatever it makes of its settings. Its files,
its uid and the daemon's processes stay as they are.

Without ``namespace`` the proxy is no boundary against a CLI that ignores its proxy
settings. Neither shape stops what is sent to the endpoint itself. `namespace_wanted` says
which of the two an installation gets.

The endpoint is read from the environment the CLI gets (`llm.providers.cli_auth_env`), so
the two cannot disagree. Every way to it goes through the proxy: https as a tunnel, plain
http as a request sent on, and either one directly or through the operator's own `http://`
or `https://` proxy. A SOCKS proxy is not dialled, since the CLI itself supports none.
"""

from __future__ import annotations

import base64
import logging
import os
import secrets
import selectors
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import SplitResult, unquote, urlsplit
from urllib.request import proxy_bypass_environment  # type: ignore[attr-defined]

from istota.sandbox.network_proxy import (
    BRIDGE_PORT,
    PEER_REGISTRATION_GRACE_SECONDS,
    HttpHop,
    NetworkProxy,
    _enable_tcp_keepalive,
    authority,
)
from istota.sandbox.peer_process import PeerRoots, peer_pid
from istota.sandbox.unix_server import UnixSocketServer, arm_until, receive_descriptors

logger = logging.getLogger("istota.sandbox.cli_proxy")

DEFAULT_ENDPOINT = "https://api.anthropic.com"
#: Where the CLI renews a sign-in made with `claude login` (read out of 2.1.358). Istota's
#: own credentials, a setup token or a key, are never renewed.
SIGN_IN_HOST = "platform.claude.com:443"
_OWN_CREDENTIALS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")

#: The CLI takes the lower-case name first, and the https one for every address.
_PROXY_NAMES = ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY")
_NO_PROXY_NAMES = ("no_proxy", "NO_PROXY")

CONNECT_TIMEOUT_SECONDS = 10
PROXY_ANSWER_SECONDS = 30
_MAX_ANSWER_BYTES = 65536
#: What one direction of an ``https://`` proxy's connection holds for a slow reader.
_MAX_WAITING_BYTES = 256 * 1024
#: Node adds the first to its own roots, and the second is OpenSSL's.
_CA_FILE_NAMES = ("NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE")

#: Where the proxy answers in a CLI's namespace. A task's own namespace has the same
#: number for its bridge, and no two share a loopback.
CLI_PROXY_PORT = BRIDGE_PORT
_HANDOVER_READ_SECONDS = 5
#: Each spawn needs one. More are strangers, or a CLI that found the socket.
_MAX_HANDOVER_CONNECTIONS = 8
#: What doctor asks a run's proxy for, to see it refused. In no log line, which would read
#: as something the CLI did.
PROBE_TARGET = "istota-doctor.invalid:443"

_logged: set[str] = set()


def _log_once(level: int, message: str) -> None:
    """Once per process: a CLI that tries a host tries it on every run."""
    if message not in _logged:
        _logged.add(message)
        logger.log(level, "%s", message)


def _warn_once(message: str) -> None:
    _log_once(logging.WARNING, message)


def _first(env: Mapping[str, str], names: Iterable[str]) -> str:
    return next((env[name] for name in names if env.get(name)), "")


def allowed_hosts(env: Mapping[str, str], extra_hosts: Iterable[str] = ()) -> set[str]:
    """Each ``host:port`` a CLI with this environment may reach."""
    hosts = set()
    for entry in extra_hosts:
        name = str(entry).strip().lower()
        try:
            url = urlsplit(name if "://" in name else f"https://{name}")
            if not url.hostname:
                raise ValueError("no host")
            hosts.add(authority(url))
        except ValueError:
            _warn_once(f"[brain.claude_code] extra_hosts: {name!r} names no host, ignored")
    endpoint = urlsplit(env.get("ANTHROPIC_BASE_URL") or DEFAULT_ENDPOINT)
    if endpoint.scheme == "https":
        hosts.add(authority(endpoint))
    if not any(env.get(name) for name in _OWN_CREDENTIALS):
        hosts.add(SIGN_IN_HOST)
    return hosts


def _proxy_trust(env: Mapping[str, str]) -> ssl.SSLContext:
    """The daemon's own trust, and the CA files the CLI is told of."""
    context = ssl.create_default_context()
    for name in _CA_FILE_NAMES:
        if env.get(name):
            try:
                context.load_verify_locations(cafile=env[name])
            except OSError as exc:
                _warn_once(f"The CA file in {name} could not be read: {exc}")
    return context


def _login(proxy: SplitResult) -> tuple[bytes, ...]:
    """The header line that signs in to ``proxy``, if it has a login."""
    if proxy.username is None:
        return ()
    login = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
    return (b"Proxy-Authorization: Basic " + base64.b64encode(login.encode()),)


def _operator_proxy(env: Mapping[str, str]) -> SplitResult | None:
    """The proxy this environment names. One named without a scheme is an http one."""
    named = _first(env, _PROXY_NAMES)
    return urlsplit(named if "://" in named else f"http://{named}") if named else None


def _bypass(env: Mapping[str, str]) -> dict[str, str]:
    """The `NO_PROXY` list, as `proxy_bypass_environment` takes it."""
    return {"no": _first(env, _NO_PROXY_NAMES)}


def unsupported_proxy(env: Mapping[str, str]) -> str | None:
    """The scheme of a proxy the CLI cannot use, where it stands before the endpoint."""
    proxy = _operator_proxy(env)
    if proxy is None or proxy.scheme in ("http", "https"):
        return None
    endpoint = urlsplit(env.get("ANTHROPIC_BASE_URL") or DEFAULT_ENDPOINT)
    bypassed = proxy_bypass_environment(endpoint.hostname or "", _bypass(env))
    return None if bypassed else proxy.scheme


def _open_proxy(proxy: SplitResult, trust: ssl.SSLContext | None) -> socket.socket:
    """A connection to an operator's proxy, in TLS where ``trust`` is given."""
    sock = socket.create_connection(
        (proxy.hostname or "", proxy.port or (80 if trust is None else 443)),
        timeout=CONNECT_TIMEOUT_SECONDS)
    if trust is None:
        return sock
    try:
        return trust.wrap_socket(sock, server_hostname=proxy.hostname)
    except BaseException:
        sock.close()
        raise


def _carry_tls(tls: ssl.SSLSocket, plain: socket.socket) -> None:
    """Move bytes between the two until either has ended and what it sent is delivered.

    The plain side's end counts too. The proxy may keep its side open after the client
    has gone, and this would then wait for good.
    """
    up, down = bytearray(), bytearray()
    tls_open = plain_open = True
    try:
        while (tls_open or down) and (plain_open or up):
            moved = False
            waiting: dict[socket.socket, int] = {tls: 0, plain: 0}
            if tls_open and len(down) < _MAX_WAITING_BYTES:
                try:
                    data = tls.recv(65536)
                except ssl.SSLWantReadError:
                    waiting[tls] |= selectors.EVENT_READ
                except ssl.SSLWantWriteError:
                    waiting[tls] |= selectors.EVENT_WRITE
                except OSError:
                    tls_open, moved = False, True
                else:
                    down += data
                    tls_open, moved = bool(data), True
            if up:
                try:
                    del up[:tls.send(up)]
                    moved = True
                except ssl.SSLWantReadError:
                    waiting[tls] |= selectors.EVENT_READ
                except ssl.SSLWantWriteError:
                    waiting[tls] |= selectors.EVENT_WRITE
                except OSError:
                    # It takes no more, and may still have an answer to give.
                    up.clear()
                    moved = True
            if plain_open and len(up) < _MAX_WAITING_BYTES:
                try:
                    data = plain.recv(65536)
                    up += data
                    plain_open, moved = bool(data), True
                except BlockingIOError:
                    waiting[plain] |= selectors.EVENT_READ
            if down:
                try:
                    del down[:plain.send(down)]
                    moved = True
                except BlockingIOError:
                    waiting[plain] |= selectors.EVENT_WRITE
            if not moved:
                with selectors.DefaultSelector() as selector:
                    for sock, events in waiting.items():
                        if events:
                            selector.register(sock, events)
                    # With the client gone, nothing else ends a proxy that stopped reading.
                    if not selector.select(None if plain_open else CONNECT_TIMEOUT_SECONDS):
                        return
    except OSError as exc:
        logger.debug("The connection to the operator's proxy ended: %s", exc)
    finally:
        plain.close()
        # Says that this is the end, and waits for no answer: the socket does not block.
        with suppress(OSError):
            tls.unwrap()
        tls.close()


def _plain_end(tls: ssl.SSLSocket) -> socket.socket:
    """One end of a socket pair that stands for ``tls``, which is the thread's from here on.

    A tunnel reads and writes from two threads, and one TLS connection may not be used
    from two at once.
    """
    _enable_tcp_keepalive(tls)
    ours, theirs = socket.socketpair()
    tls.setblocking(False)
    ours.setblocking(False)
    theirs.settimeout(CONNECT_TIMEOUT_SECONDS)
    threading.Thread(
        target=_carry_tls, args=(tls, ours), daemon=True, name="cli-proxy-tls").start()
    return theirs


def connect_through(
    proxy: SplitResult, host: str, port: int, trust: ssl.SSLContext | None = None,
) -> socket.socket:
    """A connection to ``host`` opened by an operator's proxy. OSError if it will not."""
    sock = _open_proxy(proxy, trust)
    try:
        target = f"{host}:{port}".encode()
        lines = (b"CONNECT " + target + b" HTTP/1.1", b"Host: " + target, *_login(proxy))
        sock.sendall(b"\r\n".join((*lines, b"", b"")))
        answer = b""
        deadline = time.monotonic() + PROXY_ANSWER_SECONDS
        while b"\r\n\r\n" not in answer:
            arm_until(sock, deadline)
            chunk = sock.recv(4096)
            if not chunk or len(answer) > _MAX_ANSWER_BYTES:
                raise OSError("the proxy gave no answer")
            answer += chunk
        status = answer.split(b"\r\n", 1)[0].split()[1:2]
        if status != [b"200"]:
            code = status[0][:3].decode("ascii", "replace") if status else "nothing"
            raise OSError(f"the proxy answered {code}")
        if isinstance(sock, ssl.SSLSocket):
            return _plain_end(sock)
        sock.settimeout(CONNECT_TIMEOUT_SECONDS)
        return sock
    except BaseException:
        sock.close()
        raise


@dataclass
class HeldCli:
    """One CLI run that is held to its model endpoint."""

    #: What to start.
    argv: list[str]
    env: dict[str, str]
    #: To be called with the pid at once after each spawn. In a namespace the CLI
    #: does not run before it.
    started: Callable[[int], None]
    #: Why the last spawn never became the CLI, or None. Given the process's stderr,
    #: which alone says why nothing came to the handover.
    problem: Callable[..., str | None]
    namespaced: bool


def turned_off(block: object) -> str | None:
    """Why the configuration asks for no namespace, or None where it asks for one."""
    boundary = getattr(block, "boundary", None) or {}
    if not boundary.get("sandbox", True):
        return "[security] sandbox_enabled is off"
    if not boundary.get("network", True):
        return "[security.network] enabled is off"
    return None


def namespace_missing(block: object) -> bool:
    """Whether the configuration asks for a namespace that this process cannot make on
    Linux, as the web container cannot."""
    from istota.executor import _bwrap_available

    return sys.platform == "linux" and turned_off(block) is None and not _bwrap_available()


def namespace_wanted(block: object) -> bool:
    """Whether a CLI run gets a network namespace. ``block`` is ``[brain.claude_code]``.

    Not with ``[security.network]`` off. A task's sandbox then has no network namespace of
    its own, and its shell would lose the network that setting leaves it.
    """
    from istota.executor import _bwrap_available

    level, reason = logging.INFO, turned_off(block)
    if reason is None:
        if _bwrap_available():
            return True
        if sys.platform == "linux":
            level, reason = logging.WARNING, "bwrap cannot make a namespace here"
        else:
            reason = "only Linux has network namespaces"
    _log_once(level, "The claude CLI is held to its model endpoint by its proxy settings "
                     f"only: {reason}")
    return False


def _has_own_network(pid: int) -> bool:
    """Whether ``pid`` is in another network namespace than this process."""
    try:
        return os.readlink(f"/proc/{pid}/ns/net") != os.readlink("/proc/self/ns/net")
    except OSError:
        return False


def _is_listening(sock: socket.socket) -> bool:
    try:
        return bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
    except OSError:
        # macOS cannot say. It has no network namespaces either.
        return sys.platform != "linux"


def _is_loopback_listener(sock: socket.socket) -> bool:
    return (
        sock.family == socket.AF_INET and sock.type == socket.SOCK_STREAM
        and sock.getsockname()[0] == "127.0.0.1" and _is_listening(sock)
    )


def _received_listener(conn: socket.socket) -> socket.socket:
    """The one listening socket a launcher sends."""
    fds = receive_descriptors(conn, 2, timeout=_HANDOVER_READ_SECONDS)
    if len(fds) == 1:
        with suppress(OSError):
            sock = socket.socket(fileno=fds[0])
            fds.clear()
            if _is_loopback_listener(sock):
                return sock
            sock.close()
    for fd in fds:
        os.close(fd)
    raise OSError("it sent something other than one listener on 127.0.0.1")


class _Handover:
    """The daemon's end of `cli_launcher`, for every spawn of one run.

    It serves the listener it is sent with a proxy from ``make_proxy``, and only then
    answers, so no CLI runs before its proxy does. One proxy lives at a time.
    """

    def __init__(self, make_proxy: Callable[[socket.socket], NetworkProxy]):
        self._make_proxy = make_proxy
        self._roots = PeerRoots()
        self._lock = threading.Lock()
        self._proxy: NetworkProxy | None = None
        self._spawned = self._taken = self._closed = False
        self._reason = ""
        # Beside the task proxies' sockets, which no sandbox sees either. A path in the
        # harness directory can pass the 107 bytes a socket's may have.
        name = f"istota-cli-{os.getpid()}-{secrets.token_hex(4)}.sock"
        self._server = UnixSocketServer(
            Path(tempfile.gettempdir()) / name, self._on_launcher,
            name="cli-handover", label="CLI handover socket", socket_mode=0o600,
            logger=logger, max_connections=_MAX_HANDOVER_CONNECTIONS,
        )

    @property
    def socket_path(self) -> Path:
        return self._server.socket_path

    def start(self) -> None:
        self._server.start()

    def close(self) -> None:
        self._server.stop()
        with self._lock:
            self._closed = True
            self._stop_proxy()

    def started(self, pid: int) -> None:
        with self._lock:
            for earlier in self._roots.pids:
                self._roots.revoke(earlier)
            self._roots.authorize(pid)
            self._spawned, self._taken, self._reason = True, False, ""

    def problem(self, stderr: str = "") -> str | None:
        with self._lock:
            if not self._spawned or self._taken:
                return None
            # A refusal first: the launcher then says only that nobody took its listener.
            # With none, bwrap or the launcher ended before it asked, and said why.
            said = next((line.strip() for line in stderr.splitlines() if line.strip()), "")
            return self._reason or said[:300] or "its launcher handed over no listener"

    def _stop_proxy(self) -> None:
        if self._proxy is not None:
            self._proxy.stop()
            self._proxy = None

    def _on_launcher(self, conn: socket.socket) -> None:
        """One connection to the socket, on a thread of its own."""
        with conn:
            pid = peer_pid(conn)
            try:
                if pid is None or not self._roots.contains(
                        pid, grace_seconds=PEER_REGISTRATION_GRACE_SECONDS):
                    raise OSError("it is not from the process that was started")
                if not _has_own_network(pid):
                    raise OSError("it has no network of its own")
                listener = _received_listener(conn)
                try:
                    self._serve(conn, pid, listener)
                except BaseException:
                    listener.close()
                    raise
            except Exception as exc:  # noqa: BLE001 - `problem` tells the caller
                with self._lock:
                    self._reason = str(exc)
                    closed = self._closed
                if not closed:
                    logger.warning("The claude CLI's handover socket refused pid %s: %s", pid, exc)

    def _serve(self, conn: socket.socket, pid: int, listener: socket.socket) -> None:
        with self._lock:
            if self._closed:
                raise OSError("the run is over")
            # Asked again: another CLI may have been started since.
            if not self._roots.contains(pid, grace_seconds=0):
                raise OSError("it is not from the process that was started")
            if self._taken:
                raise OSError("a listener was already handed over")
            self._stop_proxy()
            proxy = self._make_proxy(listener)
            proxy.start()
            # Before the answer: the CLI may have run and ended before this goes on.
            self._proxy, self._taken = proxy, True
            try:
                conn.sendall(b"K")
            except OSError:
                self._stop_proxy()
                self._taken = False
                raise


def _in_namespace(
    argv: list[str], env: Mapping[str, str], cwd: Path | str, handover: Path,
) -> list[str]:
    """``argv`` in a network namespace of its own, with the daemon's view of the rest.

    Not `system_namespace`, which hides the files and the processes. The CLI needs its
    files, and the pid that `tool_launcher` reports has to mean the same out here. No
    ``--disable-userns``: the tool server's bwrap below this one makes its own.
    """
    from istota.executor import _bwrap_requires_unshare_user
    from istota.sandbox.shell_exec import on_daemon_path

    command = shutil.which(argv[0], path=env.get("PATH") or os.defpath)
    if command is None:
        raise FileNotFoundError(argv[0])
    bwrap = on_daemon_path("bwrap")
    if bwrap is None:
        raise OSError("bwrap is not on the daemon's PATH")
    wrapped = [bwrap]
    if _bwrap_requires_unshare_user():
        wrapped.append("--unshare-user")
    return [
        *wrapped, "--unshare-net", "--dev-bind", "/", "/", "--die-with-parent",
        "--chdir", str(cwd), "--",
        sys.executable, "-I", "-m", "istota.sandbox.cli_launcher",
        str(handover), str(CLI_PROXY_PORT), "--", os.path.abspath(command), *argv[1:],
    ]


def _told_of(env: Mapping[str, str], port: int) -> dict[str, str]:
    """``env`` with every proxy setting naming the run's own proxy."""
    held = dict(env)
    held.update({name: f"http://127.0.0.1:{port}" for name in _PROXY_NAMES})
    held.update({name: "" for name in _NO_PROXY_NAMES})
    return held


@contextmanager
def held_to_endpoint(
    argv: list[str], env: Mapping[str, str], *, cwd: Path | str,
    extra_hosts: Iterable[str] = (), namespace: bool,
) -> Iterator[HeldCli]:
    """What to start for one CLI run, whose proxy lives as long as the block.

    With ``namespace`` the CLI may be started again inside it, in a new namespace each
    time. An OSError from a listener that cannot start is the caller's: a CLI is not run
    without one.
    """
    endpoint = urlsplit(env.get("ANTHROPIC_BASE_URL") or DEFAULT_ENDPOINT)
    proxy, bypass = _operator_proxy(env), _bypass(env)
    trust = _proxy_trust(env) if proxy is not None and proxy.scheme == "https" else None

    def reach(host: str, port: int, *, tunnel: bool) -> HttpHop:
        name = host.strip("[]")
        through = None if proxy_bypass_environment(name, bypass) else proxy
        if through is not None and through.scheme not in ("http", "https"):
            _warn_once(
                f"The claude CLI cannot reach its model endpoint: the configured proxy is "
                f"{through.scheme}://, and the CLI itself supports only http:// and https:// ones")
            raise OSError("the configured proxy cannot be used")
        try:
            if through is None:
                return HttpHop(socket.create_connection(
                    (name, port), timeout=CONNECT_TIMEOUT_SECONDS))
            if tunnel:
                return HttpHop(connect_through(through, host, port, trust))
            sock = _open_proxy(through, trust)
            if isinstance(sock, ssl.SSLSocket):
                sock = _plain_end(sock)
            return HttpHop(sock, proxied=True, headers=_login(through))
        except OSError as exc:
            logger.warning("The claude CLI could not reach %s:%s: %s", host, port, exc)
            raise

    def refused(target: str) -> None:
        if target != PROBE_TARGET:
            _warn_once(
                f"The claude CLI was refused {target[:200]!r}, which is not its model endpoint")

    hosts = allowed_hosts(env, extra_hosts)
    http_hosts = {authority(endpoint)} if endpoint.scheme == "http" else set()

    def proxy_on(listener: socket.socket | None) -> NetworkProxy:
        return NetworkProxy(
            None, hosts,
            dial=lambda host, port: reach(host, port, tunnel=True).sock,
            dial_http=lambda host, port: reach(host, port, tunnel=False),
            http_hosts=http_hosts, on_refused=refused, listener=listener,
        )

    if not namespace:
        with proxy_on(None) as own:
            yield HeldCli(argv, _told_of(env, own.port), started=lambda pid: None,
                          problem=lambda stderr="": None, namespaced=False)
        return
    handover = _Handover(proxy_on)
    wrapped = _in_namespace(argv, env, cwd, handover.socket_path)
    handover.start()
    try:
        yield HeldCli(wrapped, _told_of(env, CLI_PROXY_PORT), started=handover.started,
                      problem=handover.problem, namespaced=True)
    finally:
        handover.close()
