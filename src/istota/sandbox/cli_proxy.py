"""Holds a `claude` CLI process to the model endpoint, through a proxy of its own.

The CLI runs outside the sandbox, in the daemon's network, and sends telemetry to
third parties unless a switch tells it not to. `held_to_endpoint` gives one CLI run a
`NetworkProxy` on 127.0.0.1 that carries the endpoint and refuses the rest, so the
telemetry stays in even when the switch does not work.

It is no boundary against a CLI that ignores its proxy settings: nothing here takes the
daemon's network away from it. Nor does it stop what is sent to the endpoint itself.

The endpoint is read from the environment the CLI gets (`llm.providers.cli_auth_env`), so
the two cannot disagree. An operator's own proxy is asked in turn. Where that one cannot
be (`https://` or SOCKS), or carries a plain-http endpoint, the CLI keeps the operator's
settings and is not held, which is logged once.
"""

from __future__ import annotations

import base64
import logging
import socket
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from urllib.parse import SplitResult, unquote, urlsplit
from urllib.request import proxy_bypass_environment  # type: ignore[attr-defined]

from istota.sandbox.network_proxy import NetworkProxy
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

_logged: set[str] = set()


def _warn_once(message: str) -> None:
    """Once per process: a CLI that tries a host tries it on every run."""
    if message not in _logged:
        _logged.add(message)
        logger.warning("%s", message)


def _first(env: Mapping[str, str], names: Iterable[str]) -> str:
    return next((env[name] for name in names if env.get(name)), "")


def _authority(url: SplitResult) -> str:
    """``host:port`` as a CONNECT names it."""
    host = url.hostname or ""
    port = url.port or (80 if url.scheme == "http" else 443)
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def allowed_hosts(env: Mapping[str, str], extra_hosts: Iterable[str] = ()) -> set[str]:
    """Each ``host:port`` a CLI with this environment may reach."""
    hosts = set()
    for entry in extra_hosts:
        name = str(entry).strip().lower()
        try:
            url = urlsplit(name if "://" in name else f"https://{name}")
            if not url.hostname:
                raise ValueError("no host")
            hosts.add(_authority(url))
        except ValueError:
            _warn_once(f"[brain.claude_code] extra_hosts: {name!r} names no host, ignored")
    endpoint = urlsplit(env.get("ANTHROPIC_BASE_URL") or DEFAULT_ENDPOINT)
    if endpoint.scheme == "https":
        hosts.add(_authority(endpoint))
    if not any(env.get(name) for name in _OWN_CREDENTIALS):
        hosts.add(SIGN_IN_HOST)
    return hosts


def connect_through(proxy: SplitResult, host: str, port: int) -> socket.socket:
    """A connection to ``host`` opened by an operator's http proxy. OSError if it will not."""
    sock = socket.create_connection(
        (proxy.hostname or "", proxy.port or 80), timeout=CONNECT_TIMEOUT_SECONDS)
    try:
        target = f"{host}:{port}"
        request = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        if proxy.username is not None:
            login = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
            request += f"Proxy-Authorization: Basic {base64.b64encode(login.encode()).decode()}\r\n"
        sock.sendall(f"{request}\r\n".encode())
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
    plain_http = endpoint.scheme == "http"
    upstream = _first(env, _PROXY_NAMES)
    bypass = {"no": _first(env, _NO_PROXY_NAMES)}
    # A proxy named without a scheme is an http one.
    proxy = urlsplit(upstream if "://" in upstream else f"http://{upstream}") if upstream else None

    def proxied(host: str) -> bool:
        return proxy is not None and not proxy_bypass_environment(host, bypass)

    def dial(host: str, port: int) -> socket.socket:
        name = host.strip("[]")
        try:
            if proxy is not None and proxied(name):
                return connect_through(proxy, host, port)
            return socket.create_connection((name, port), timeout=CONNECT_TIMEOUT_SECONDS)
        except OSError as exc:
            logger.warning("The claude CLI could not reach %s:%s: %s", host, port, exc)
            raise

    if proxy is not None and (
        proxy.scheme != "http" or (plain_http and proxied(endpoint.hostname or ""))
    ):
        _warn_once(
            "The claude CLI is not held to the model endpoint: "
            + ("its endpoint is plain http behind the configured proxy" if proxy.scheme == "http"
               else f"the configured proxy is {proxy.scheme}://, and only http:// can be asked"))
        yield dict(env)
        return

    def refused(target: str) -> None:
        _warn_once(f"The claude CLI was refused {target[:200]!r}, which is not its model endpoint")

    with NetworkProxy(
        None, allowed_hosts(env, extra_hosts), dial=dial, on_refused=refused,
    ) as own:
        address = f"http://127.0.0.1:{own.port}"
        held = dict(env)
        held.update({name: address for name in _PROXY_NAMES})
        # Plain http is not tunnelled, so such an endpoint is the one thing left out.
        held.update({name: (endpoint.hostname or "") if plain_http else ""
                     for name in _NO_PROXY_NAMES})
        yield held
