"""Holds a `claude` CLI process to the model endpoint, through a proxy of its own.

The CLI runs outside the sandbox, in the daemon's network, and sends telemetry to
third parties unless a switch tells it not to. `held_to_endpoint` gives one CLI run a
`NetworkProxy` on 127.0.0.1 that carries the endpoint and refuses the rest, so the
telemetry stays in even when the switch does not work.

It is no boundary against a CLI that ignores its proxy settings: nothing here takes the
daemon's network away from it. Nor does it stop what is sent to the endpoint itself.

The endpoint is read from the environment the CLI gets (`llm.providers.cli_auth_env`), so
the two cannot disagree. Every way to it goes through the proxy: https as a tunnel, plain
http as a request sent on, and either one directly or through the operator's own `http://`
or `https://` proxy. A SOCKS proxy is not dialled, since the CLI itself supports none.
"""

from __future__ import annotations

import base64
import logging
import selectors
import socket
import ssl
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from urllib.parse import SplitResult, unquote, urlsplit
from urllib.request import proxy_bypass_environment  # type: ignore[attr-defined]

from istota.sandbox.network_proxy import (
    HttpHop,
    NetworkProxy,
    _enable_tcp_keepalive,
    authority,
)
from istota.sandbox.unix_server import arm_until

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

_logged: set[str] = set()


def _warn_once(message: str) -> None:
    """Once per process: a CLI that tries a host tries it on every run."""
    if message not in _logged:
        _logged.add(message)
        logger.warning("%s", message)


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


@contextmanager
def held_to_endpoint(
    env: Mapping[str, str], extra_hosts: Iterable[str] = (),
) -> Iterator[dict[str, str]]:
    """``env`` for one CLI run, with every proxy setting naming a proxy that lives as long
    as the block. An OSError from a listener that cannot start is the caller's: a CLI is
    not run without one."""
    endpoint = urlsplit(env.get("ANTHROPIC_BASE_URL") or DEFAULT_ENDPOINT)
    upstream = _first(env, _PROXY_NAMES)
    bypass = {"no": _first(env, _NO_PROXY_NAMES)}
    # A proxy named without a scheme is an http one.
    proxy = urlsplit(upstream if "://" in upstream else f"http://{upstream}") if upstream else None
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
        _warn_once(f"The claude CLI was refused {target[:200]!r}, which is not its model endpoint")

    with NetworkProxy(
        None, allowed_hosts(env, extra_hosts),
        dial=lambda host, port: reach(host, port, tunnel=True).sock,
        dial_http=lambda host, port: reach(host, port, tunnel=False),
        http_hosts={authority(endpoint)} if endpoint.scheme == "http" else (),
        on_refused=refused,
    ) as own:
        address = f"http://127.0.0.1:{own.port}"
        held = dict(env)
        held.update({name: address for name in _PROXY_NAMES})
        held.update({name: "" for name in _NO_PROXY_NAMES})
        yield held
