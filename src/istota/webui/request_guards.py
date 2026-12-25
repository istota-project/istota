"""The origin and host checks and the bounded body and upload readers, for the two web apps.

``web_app`` and the first-run setup server both need them, and the setup
server must run with no config, so it cannot import ``web_app`` (which loads
config at import). Each app keeps its own policy around these: ``web_app``
compares the origin with the configured name the request came in at
(``webui.origin.request_origin``), or in no-auth mode with the loopback names;
the setup server compares it with the request's own ``Host``.
The ``Host`` check is ``web_app``'s alone, on an install with local login
codes or no-auth, and so is ``forwarded_chain_refusal``.

Stdlib only at import; what comes from Starlette and itsdangerous is imported
where it is used.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import time
from dataclasses import dataclass
from urllib.parse import urlsplit


class BodyError(Exception):
    """A request body refused before it was used, with the status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


_DEFAULT_PORTS = {"http": 80, "https": 443}

#: What the host guard answers with its 403. `doctor`'s `web.public_address`
#: reads them back, to tell the guard's refusal from one a front made itself.
UNKNOWN_HOST = "Unknown host"
#: What doctor claims to come from when it asks at the public name: a
#: documentation address (RFC 5737), which no visitor has.
DOCTOR_FORWARDED_FOR = "192.0.2.77"

HOST_REWRITTEN = "The proxy in front must pass the Host header on unchanged"


def unique_fields(pairs):
    """``pairs`` as a dict, refusing a name given twice (a JSON ``object_pairs_hook``)."""
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("duplicate field")
        fields[name] = value
    return fields


def origin_key(url: str) -> tuple[str, str, int] | None:
    """A web URL's scheme, lowercased hostname and effective port, or None."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    default = _DEFAULT_PORTS.get(parts.scheme)
    if default is None or not parts.hostname:
        return None
    return parts.scheme, parts.hostname, default if port is None else port


def published_authority(hostname: str, request_host: str) -> str:
    """The authority a plain-http stack answers at: ``hostname``, with a port.

    A portless hostname does not say where `local` ingress published (8080 by
    default), and a page cannot forge ``Host``, so a ``Host`` with the same name
    supplies the port. A page on a sibling port still sends its own in Origin.
    """
    try:
        configured = urlsplit(f"//{hostname}")
        if configured.port is not None or not configured.hostname:
            return hostname
    except ValueError:
        return hostname
    seen = origin_key(f"http://{request_host}")
    return request_host if seen is not None and seen[1] == configured.hostname else hostname


def origin_refusal(headers, authority: str, scheme: str | None = None) -> str | None:
    """Why the request's ``Origin`` (or ``Referer``) is not ``authority``.

    None when it is. Scheme, name and effective port are all compared, because
    a browser's origin is all three. With no ``scheme`` the request's own is
    taken, which still fixes the default port when ``authority`` names none.
    """
    origin = headers.get("origin") or headers.get("referer")
    if not origin:
        return "missing origin"
    seen = origin_key(origin)
    if seen is None or seen != origin_key(f"{scheme or seen[0]}://{authority}"):
        return "origin mismatch"
    return None


def origin_authority_refusal(headers, allowed: frozenset[str]) -> str | None:
    """Why the request's ``Origin`` (or ``Referer``) authority is not one of
    ``allowed``, compared like ``host_refusal``: exact, port included."""
    origin = headers.get("origin") or headers.get("referer")
    if not origin:
        return "missing origin"
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or parts.netloc.lower() not in allowed:
        return "origin mismatch"
    return None


def cross_site_refusal(headers) -> str | None:
    """Why a browser request from another site is refused, or None.

    Reads Fetch Metadata. ``same-site`` is refused too, because a site ignores
    the port: a page on another loopback port sends it. A top-level navigation
    is allowed, and so is a request with no ``Sec-Fetch-Site``, which is what
    curl and older browsers send.
    """
    site = (headers.get("sec-fetch-site") or "").lower()
    if site not in ("cross-site", "same-site"):
        return None
    if (headers.get("sec-fetch-mode") or "").lower() == "navigate" and (
        headers.get("sec-fetch-dest") or ""
    ).lower() == "document":
        return None
    return "cross-site request"


def host_refusal(headers, allowed: frozenset[str]) -> str | None:
    """Why the request's ``Host`` is not one of ``allowed``, or None when it is.

    Against DNS rebinding: a page on another name that resolves to loopback
    reaches the listener with its own name in ``Host``. The comparison is
    exact, port included, and case-insensitive.
    """
    host = (headers.get("host") or "").strip().lower()
    if not host:
        return "missing host"
    if host not in allowed:
        return "unknown host"
    return None


def forwarded_chain_refusal(headers) -> str | None:
    """Why a request at a loopback name did not come from this machine, or None.

    The stack's nginx adds one ``X-Forwarded-For`` entry, its direct caller. A
    second one, or Cloudflare's own header, means another proxy is in front
    and rewrote ``Host`` to the loopback name.
    """
    if headers.get("cf-connecting-ip") is not None:
        return "forwarded by Cloudflare"
    # Starlette's `get` answers the first of several header lines.
    lines = headers.getlist("x-forwarded-for") if hasattr(headers, "getlist") else [headers.get("x-forwarded-for", "")]
    if "," in ",".join(lines):
        return "forwarded by another proxy"
    return None


def forwarded_address(request, hops: int) -> str | None:
    """The client's address, when ``hops`` trusted proxies in front name it."""
    if hops <= 0:
        return None
    forwarded = request.headers.get("x-forwarded-for", "").split(",")
    if len(forwarded) < hops:
        return None
    try:
        return str(ipaddress.ip_address(forwarded[-hops].strip()))
    except ValueError:
        return None


def network_key(address: str) -> str:
    """An IPv4 address as it is, an IPv6 one as its /64: the least a network hands out."""
    ip = ipaddress.ip_address(address)
    if ip.version == 4:
        return str(ip)
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ipaddress.ip_network((ip.packed[:8] + bytes(8), 64)))


def client_network(request, hops: int) -> str | None:
    """The network a request is counted against, or None when no trusted proxy names it."""
    address = forwarded_address(request, hops)
    return None if address is None else network_key(address)


async def read_bounded_body(request, limit: int, *, require_length: bool = True) -> bytes:
    """Read the request body, refusing before it exists in memory.

    A chunked body has no length to declare, and nginx streams an HTTP/2
    upload on as one when its client declared none, so ``Transfer-Encoding``
    stands in for the header. ``require_length=False`` also takes a request
    with neither, which has no body.

    Two checks, and neither substitutes for the other. The declared length is
    what lets the refusal happen before a byte is read; the running total is
    the enforcement, because the declared length is a claim. The only upstream
    bound is nginx's `client_max_body_size`, 101 MB on the stack — so a cap
    checked on `len(await file.read())` materializes up to that per concurrent
    request before refusing.
    """
    from starlette.requests import ClientDisconnect

    declared = request.headers.get("content-length")
    may_be_undeclared = not require_length or "transfer-encoding" in request.headers
    try:
        length = 0 if declared is None and may_be_undeclared else int(declared)
    except (TypeError, ValueError):
        # A multipart upload from a browser always sets it.
        raise BodyError(413, "the upload must declare its length") from None
    if length < 0 or length > limit:
        raise BodyError(413, "that upload is too large")

    buf = bytearray()
    try:
        async for chunk in request.stream():
            if len(buf) + len(chunk) > limit:
                # The rest of the stream is not read.
                raise BodyError(413, "that upload is too large")
            buf += chunk
    except ClientDisconnect:
        # An upload the user cancels in the picker, or one that dies on a
        # mobile connection, is the ordinary case rather than the exotic one.
        # Nothing reaches the caller either way; converting it keeps a
        # traceback per aborted upload out of the log.
        raise BodyError(400, "the upload was interrupted") from None
    return bytes(buf)


# How long the rest of a refused body is read and dropped, at most.
_DRAIN_SECONDS = 10.0


class DrainRefusedBody:
    """ASGI middleware: read on after an error sent before the body was all in.

    uvicorn closes the connection as soon as the answer is complete. With the
    sender still writing, that is a reset, and nginx then reports a failed
    upstream (its starting page, under ``/istota/``) in place of the 401 or 413.
    So the answer goes out, what still arrives is dropped, and only then is the
    answer completed. nginx has its ``Content-Length`` by then and closes first.
    """

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.inner(scope, receive, send)
            return
        body_ended = False
        refused = False

        async def tracked_receive():
            nonlocal body_ended
            message = await receive()
            if message["type"] == "http.disconnect" or not message.get("more_body", False):
                body_ended = True
            return message

        async def draining_send(message):
            nonlocal refused
            if message["type"] == "http.response.start":
                refused = message["status"] >= 400
            last = message["type"] == "http.response.body" and not message.get("more_body", False)
            if not (last and refused) or body_ended:
                await send(message)
                return
            await send({**message, "more_body": True})
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_DRAIN_SECONDS):
                    while not body_ended:
                        await tracked_receive()
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        await self.inner(scope, tracked_receive, draining_send)


# How old a session cookie gets before a request is answered with a new one.
_SESSION_RENEW_SECONDS = 60 * 60


class RenewSession:
    """ASGI middleware: a session in use gets a new cookie, so it lasts from its last use.

    ``SessionMiddleware`` signs a cookie only when the session changed. Once an
    hour rather than on every answer, because an answer that read the session
    says ``Vary: Cookie``: a cookie that kept changing would leave the browser
    nothing it could reuse. Goes inside ``SessionMiddleware``, which has checked
    the cookie by then.
    """

    def __init__(self, inner, *, secret_key: str, session_cookie: str) -> None:
        from itsdangerous import TimestampSigner

        self.inner = inner
        self.signer = TimestampSigner(secret_key)
        self.session_cookie = session_cookie

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["session"]:
            from starlette.requests import HTTPConnection

            cookie = HTTPConnection(scope).cookies[self.session_cookie]
            _, signed_at = self.signer.unsign(cookie, return_timestamp=True)
            if time.time() - signed_at.timestamp() >= _SESSION_RENEW_SECONDS:
                scope["session"].mark_modified()
        await self.inner(scope, receive, send)


# Room for the multipart envelope and a handful of short text fields beside
# the file, and the bound on any one of those fields.
_FORM_ALLOWANCE = 64 * 1024


@dataclass(frozen=True)
class BoundedUpload:
    """The ``file`` part of a multipart body, and the text fields asked for."""

    data: bytes
    filename: str
    content_type: str | None
    fields: dict[str, str]


async def read_bounded_upload(
    request, file_limit: int | None, *, fields: tuple[str, ...] = (),
    too_large: str = "that upload is too large",
) -> BoundedUpload:
    """One file part under ``file_limit`` bytes, refused while the body is read.

    A route that takes ``UploadFile`` has the whole body parsed (and spooled
    to the temp dir) before its handler runs, so a cap checked there comes
    after the bytes exist. ``None`` is no cap, for a setting whose ``0`` means
    unlimited. A missing field reads as ``""``, as FastAPI's ``Form("")`` did;
    a field not in ``fields`` is refused.

    The other bounded multipart readers in ``webui/app.py`` (voice, avatar,
    secret import) predate this one and keep their own error types.
    """
    import sys

    from python_multipart.exceptions import FormParserError
    from starlette.datastructures import UploadFile as UploadedPart
    from starlette.formparsers import MultiPartException, MultiPartParser

    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise BodyError(400, "expected a multipart upload")
    if file_limit is None:
        body = [await read_bounded_body(request, sys.maxsize, require_length=False)]
    else:
        try:
            body = [await read_bounded_body(request, file_limit + _FORM_ALLOWANCE)]
        except BodyError as exc:
            declared = request.headers.get("content-length", "")
            if exc.status == 413 and (declared.isdigit() or "transfer-encoding" in request.headers):
                raise BodyError(413, too_large) from None
            raise

    async def chunks():
        # Handed over rather than held, so the parser's copy is the only one.
        yield body.pop()

    parser = MultiPartParser(
        request.headers, chunks(), max_files=1, max_fields=len(fields),
        max_part_size=_FORM_ALLOWANCE,
    )
    if file_limit is not None:
        # The part is bounded, so it stays in memory rather than going out to
        # the temp dir, which is tmpfs on the stack. An unlimited one spills
        # past Starlette's 1 MiB default, as FastAPI's own parse did.
        parser.spool_max_size = file_limit + _FORM_ALLOWANCE
    form = None
    try:
        form = await parser.parse()
        values = dict.fromkeys(fields, "")
        part = None
        for name, value in form.multi_items():
            if name == "file" and isinstance(value, UploadedPart):
                part = value
            elif name in values and isinstance(value, str):
                values[name] = value
            elif name == "file":
                raise BodyError(400, "the upload needs a `file` part")
            else:
                raise BodyError(400, f"unexpected upload field: {name[:64]}")
        if part is None:
            raise BodyError(400, "the upload needs a `file` part")
        if file_limit is not None and (part.size is None or part.size > file_limit):
            raise BodyError(413, too_large)
        return BoundedUpload(
            data=await part.read(),
            filename=part.filename or "",
            content_type=part.content_type,
            fields=values,
        )
    except MultiPartException as exc:
        raise BodyError(400, exc.message) from None
    except FormParserError:
        raise BodyError(400, "that upload is not a valid multipart body") from None
    finally:
        if form is not None:
            await form.close()
        else:
            for opened in parser._files_to_close_on_error:
                opened.close()
