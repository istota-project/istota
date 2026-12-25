"""Why a host could not be reached, as a fixed plain message.

Moved out of ``webui/setup_checks.py`` so the doctor check can give the same
reasons without importing from ``webui/``. The failure's types and text only
choose among fixed messages; none of the text is returned. stdlib-only leaf.
"""

from __future__ import annotations

import math
import socket
import ssl
from urllib.parse import urlsplit


def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or url
    except ValueError:
        return url


def _chain(exc: BaseException | None) -> list[BaseException]:
    nodes: list[BaseException] = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        nodes.append(exc)
        exc = exc.__cause__ or exc.__context__
    return nodes


def _chain_text(exc: BaseException) -> str:
    return " | ".join(f"{type(node).__name__} {node}" for node in _chain(exc))


def _chain_types(exc: BaseException | None) -> list[type]:
    return [type(node) for node in _chain(exc)]


def chain_class_names(exc: BaseException | None) -> list[str]:
    """The class names along ``exc``'s cause chain, for a log line with no text."""
    return [t.__name__ for t in _chain_types(exc)]


_DNS_MARKERS = (
    "name or service not known", "nodename nor servname", "temporary failure in name resolution",
    "no address associated", "failed to resolve", "getaddrinfo failed", "errno -2]", "errno -3]",
    "errno -5]", "errno 8]", "errno 11001]", "nameresolutionerror", "gaierror",
)
_REFUSED_MARKERS = ("connection refused", "errno 61]", "errno 111]", "errno 10061]")
_TIMEOUT_MARKERS = ("timed out", "timeout")
_TLS_MARKERS = ("certificate", "ssl", "tls", "wrong_version_number")


def unreachable_reason(exc: BaseException | None = None, text: str = "") -> str:
    """Why a connection failed: ``dns``, ``refused``, ``tls``, ``timeout``, or "" for anything else."""
    types = _chain_types(exc)
    haystack = (text + " " + (_chain_text(exc) if exc else "")).lower()
    if socket.gaierror in types or any(marker in haystack for marker in _DNS_MARKERS):
        return "dns"
    if ConnectionRefusedError in types or any(marker in haystack for marker in _REFUSED_MARKERS):
        return "refused"
    if any(issubclass(t, ssl.SSLError) for t in types) or any(m in haystack for m in _TLS_MARKERS):
        return "tls"
    if any(issubclass(t, TimeoutError) for t in types) or any(m in haystack for m in _TIMEOUT_MARKERS):
        return "timeout"
    return ""


def unreachable_message(host: str, *, exc: BaseException | None = None, text: str = "",
                        seconds: float) -> str:
    """Why ``host`` could not be reached, from the failure's type and text.

    The text only chooses among fixed messages; none of it is returned.
    """
    reason = unreachable_reason(exc, text)
    if reason == "dns":
        return f"Couldn't reach {host}: the name doesn't resolve."
    if reason == "refused":
        return f"Couldn't reach {host}: the connection was refused."
    if reason == "tls":
        return f"Couldn't make a secure connection to {host}."
    if reason == "timeout":
        return timed_out_message(host, seconds)
    return f"Couldn't reach {host}."


def dns_did_not_answer(exc: BaseException | None) -> bool:
    """The resolver gave no answer, which says nothing about whether the name exists."""
    return any(isinstance(node, socket.gaierror) and node.errno == socket.EAI_AGAIN for node in _chain(exc))


def timed_out_message(host: str, seconds: float) -> str:
    return f"{host} didn't answer within {_seconds(seconds)}."


def _seconds(seconds: float) -> str:
    whole = math.ceil(seconds) if seconds >= 1 else seconds
    return f"{whole:g} seconds" if whole != 1 else "1 second"


def is_read_timeout(exc: BaseException | None) -> bool:
    """The connection was made and the server did not answer in time.

    Matched on httpx's class name so this leaf takes no httpx import. A
    Nextcloud brute-force throttle looks like this: it delays its answer past
    the client's timeout, which ``_http`` otherwise reports like a refusal.
    """
    return any(t.__name__ == "ReadTimeout" for t in _chain_types(exc))
