"""HTTP to a server a user named in Settings, Connections: ntfy and Karakeep.

`guarded_http.guarded_send` with what these two need on top of it. Their
address is a user's own, stored in the ``secrets`` table and requested from the
daemon's network with no sandbox around it, so a private address needs the
operator's grant in ``[private_hosts]``, to `ntfy` or to `bookmarks`. An address
an operator saved for a user (`istota secret`, a settings plan) is the same row,
and takes the same grant.

Plain http is allowed to any host, as for a feed: the user chose the scheme and
the token is their own. No redirect is followed.

A refusal is a `ServiceError` whose text a user or the model may read. It names
the host, never the address it resolved to, nor the path or a credential.
"""

from __future__ import annotations

import json as jsonlib
import os
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from istota.sandbox import guarded_http, net_guard

# The `[private_hosts]` consumer -> the ``secrets`` service and key its address is in.
ADDRESSES: dict[str, tuple[str, str]] = {
    "ntfy": ("ntfy", "server_url"),
    "bookmarks": ("karakeep", "base_url"),
}

_FAILURES = {
    "connection_failed": "could not connect to {host}",
    "timeout": "{host} did not answer in time",
    "too_large": "the answer from {host} is too large",
    "bad_encoding": "{host} answered in an encoding that cannot be read",
    "redirect_refused": "{host} answered with a redirect; use the address it redirects to",
}


class ServiceError(Exception):
    """A refused or failed request.

    ``nothing_sent`` is true when no server got the request, so sending it
    again cannot deliver it twice.
    """

    def __init__(self, code: str, message: str, *, nothing_sent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.nothing_sent = nothing_sent


def grant_line(host: str, *consumers: str) -> str:
    """What the operator writes below ``[private_hosts]``, one line per host."""
    named = ", ".join(f'"{consumer}"' for consumer in consumers)
    return f'"{host}" = [{named}]'


def _private_text(host: str, consumer: str) -> str:
    return (f"{host} resolves to a private or reserved address. It needs a grant from the "
            f"operator in config.toml, below [private_hosts]: {grant_line(host, consumer)}. If the "
            f"host is there already, \"{consumer}\" goes into its list. Nothing was sent.")


def base_url(raw: str) -> str:
    """A stored server address without its trailing slash, or a `ServiceError`.

    A path is appended to it, so it can hold no query and no fragment.
    """
    def bad(why: str) -> ServiceError:
        return ServiceError("bad_address", f"The server address {why}.", nothing_sent=True)

    text = str(raw or "").strip()
    try:
        url = httpx.URL(text)
        host = url.host
        # The guard's parser, which refuses a port httpx takes.
        urlsplit(text).port
    except (httpx.InvalidURL, ValueError):  # a malformed punycode name included
        raise bad("is not a valid URL") from None
    if url.scheme not in ("http", "https") or not host:
        raise bad("must start with http:// or https:// and name a host")
    if url.userinfo:
        raise bad("must not contain a user name or password")
    if "?" in text or "#" in text:
        raise bad("must not contain ? or #")
    return str(url).rstrip("/")


def path_segment(value: str) -> str:
    """``value`` quoted as one path segment, so it cannot name another path."""
    if value in ("", ".", ".."):
        raise ServiceError("bad_path", "The name is empty or not valid in an address.",
                           nothing_sent=True)
    return quote(value, safe="")


def host_of(url: str) -> str:
    """The host as ``[private_hosts]`` spells it: lowercase, punycode, no brackets."""
    return net_guard.normal_host(httpx.URL(url).raw_host.decode("ascii").strip("[]"))


def address_problem(raw: str, *, consumer: str, private_hosts, resolve=None) -> str | None:
    """Why a stored address would be refused, or None. Sends nothing.

    A host that does not resolve is not a problem here: it may be down, or have
    a name only the daemon's container can look up.
    """
    try:
        base = base_url(raw)
    except ServiceError as exc:
        return str(exc)
    host = host_of(base)
    _addresses, refused = net_guard.checked_addresses(
        host, httpx.URL(base).port or guarded_http.default_port(httpx.URL(base).scheme),
        private_hosts=private_hosts, resolve=resolve or _resolver(),
    )
    return _private_text(host, consumer) if refused is not None else None


def granted_hosts(consumer: str) -> list[str]:
    """The operator's grants to ``consumer``, for a skill CLI run by the skill proxy."""
    from istota.config import load_config

    path = os.environ.get("ISTOTA_CONFIG_PATH", "")
    try:
        return list(getattr(load_config(Path(path) if path else None), consumer).private_hosts)
    except Exception as exc:  # noqa: BLE001 - becomes the envelope's error
        raise ServiceError("config_unreadable", "Could not load the istota config: "
                           f"{type(exc).__name__}.", nothing_sent=True) from None


def _transport():
    """The httpx transport; None in production. Tests replace this."""
    return None


def _resolver():
    """The address resolver; the system one in production. Tests replace this."""
    return net_guard.resolve_host


def send(
    method: str,
    url: str,
    *,
    consumer: str,
    private_hosts,
    timeout: float,
    deadline_seconds: float,
    max_bytes: int,
    headers: dict | None = None,
    params: dict | None = None,
    json: object = None,
    content: str | bytes | None = None,
) -> httpx.Response:
    """One guarded request; the answer, error statuses included, or a `ServiceError`."""
    if params is not None:
        url = str(httpx.URL(url, params=params))
    if json is not None:
        content = jsonlib.dumps(json)
    if isinstance(content, str):
        content = content.encode()
    try:
        with guarded_http.new_client(timeout=timeout, transport=_transport()) as client:
            answer = guarded_http.guarded_send(
                client, method, url, private_hosts=private_hosts, max_bytes=max_bytes,
                timeout=timeout, deadline_seconds=deadline_seconds, headers=headers,
                content=content, resolve=_resolver(), allow_plain_http=True,
            )
    except guarded_http.GuardRefused as exc:
        host = host_of(url)
        text = (_private_text(host, consumer) if exc.code == "host_refused"
                else f"{_FAILURES[exc.code].format(host=host)}.")
        raise ServiceError(exc.code, text, nothing_sent=exc.nothing_sent) from None
    # `raise_for_status` names its request's URL, and the pinned one holds the address.
    return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content,
                          request=httpx.Request(method, url))
