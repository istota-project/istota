"""Bound-host HTTP/1.1 interception; values stay on the daemon side.

Request prefixes are scanned before any HTTP bytes reach upstream. A response
to a request that carried a value is scrubbed whole: buffered up to the cap,
streamed past it with the last bytes held back so a value split across reads
is still seen. The scrub matches the spellings in ``_echo_forms``; a service
that transforms a value any other way is not caught, and no literal scrub can
catch it. A request body in one gzip encoding is scanned unpacked and sent on
as it came. Every other content encoding is refused, as are trailers, rather
than silently bypassing the scan. TLS and HTTP failures use fixed reasons,
never parser exception text.
"""

import base64
from collections.abc import Mapping
from contextlib import nullcontext
import hmac
import html
import json
from urllib.parse import quote, quote_plus, urlsplit
import ipaddress
from dataclasses import dataclass
import logging
import re
import ssl
import time
from typing import TYPE_CHECKING, cast

import h11

from istota import db
from istota.credentials import store as secrets_store
from istota.credentials.forge_accounts import ForgeAccount, live_token, with_forge_accounts
from istota.lib.capped_decode import BadEncoding, BodyDecoder
from istota.sandbox.developer_scope import Owner, may_develop
from istota.sandbox.network_proxy import (
    REQUEST_DEADLINE_SECONDS, UpstreamRefused, checked_connection, may_send, report_refused,
)
from istota.sandbox.unix_server import arm_until
from . import ca
from .bindings import (
    DEFAULT_HEADERS, FORGE_CREDENTIALS, credential_host, daemon_only_refusal, forge_bindings,
    get_entry_binding, https_host,
)
from .grants import check_credential_grant

if TYPE_CHECKING:
    from istota.config import Config
    from istota.outbound.checkpoint import Checkpoint

logger = logging.getLogger("istota.credentials.broker")
PLACEHOLDER = re.compile(rb"\{\{cred:([A-Za-z0-9_.-]+)\}\}")
# The user name of a Basic pair, whose placeholder has a colon of its own.
_BASIC_NAME = re.compile(rb"(?:" + PLACEHOLDER.pattern + rb"|[^:])*")
STRUCTURAL = {b"host", b"content-length", b"transfer-encoding", b"connection",
              b"trailer", b"upgrade", b"expect", b"proxy-authorization"}
# What `_encodings` may say of a gzipped body. `x-gzip` is the older name of the same coding.
_GZIP = ([b"gzip"], [b"x-gzip"])


class Refused(Exception):
    """Only fixed, non-secret reason identifiers may be supplied."""


@dataclass
class Broker:
    config: "Config"
    task_id: int
    user_id: str
    authority: ca.Authority
    #: The user's Git accounts as the task started, by forge. A forge missing here is refused.
    forge_accounts: Mapping[str, ForgeAccount]
    checkpoint: "Checkpoint | None" = None

    def __post_init__(self):
        self.config = with_forge_accounts(self.config, self.forge_accounts)

    def covers(self, host):
        # The stored binding follows an account that is moved or disconnected. The host the task
        # started with stays intercepted, so that its requests are refused and not sent on.
        started = forge_bindings(self.config.developer)
        with db.get_db(self.config.db_path) as conn:
            for row in conn.execute(
                "SELECT name FROM credential_task_grants WHERE task_id=? AND user_id=?",
                (self.task_id, self.user_id),
            ):
                if row[0] in FORGE_CREDENTIALS:
                    binding = started.get(row[0])
                else:
                    binding = get_entry_binding(conn, self.user_id, row[0])
                if binding and host in binding["hosts"]:
                    return True
        return False


def _event(parser, sock, deadline=None):
    while True:
        event = parser.next_event()
        if event is not h11.NEED_DATA:
            return event
        if deadline is not None:
            arm_until(sock, deadline)
        parser.receive_data(sock.recv(65536))


def _send(parser, sock, event):
    data = parser.send(event)
    if data:
        sock.sendall(data)


def _encodings(headers):
    """Every ``Content-Encoding`` value: a dict of the headers keeps only the last."""
    return [value.strip().lower() for name, value in headers if name == b"content-encoding"]


def _prefix(parser, sock, cap, unpacked=None):
    """Return bounded data, and whether it is the whole body.

    With a bytearray in ``unpacked`` the body is gzip and its content is put there, to at
    most one decoded piece past the cap. Reading stops when either of the two is over it.
    """
    body = bytearray()
    decoder = None if unpacked is None else BodyDecoder("gzip")
    while True:
        event = _event(parser, sock)
        if isinstance(event, h11.EndOfMessage):
            if event.headers:
                raise Refused("unsupported_trailers")
            if decoder is not None and not decoder.finished:
                raise Refused("unsupported_encoding")
            return bytes(body), True
        if not isinstance(event, h11.Data):
            raise Refused("invalid_framing")
        body.extend(event.data)
        if decoder is not None:
            try:
                for piece in decoder.feed(bytes(event.data)):
                    unpacked.extend(piece)
                    if len(unpacked) > cap:
                        return bytes(body), False
            except BadEncoding:
                raise Refused("unsupported_encoding") from None
        # At most cap + one receive buffer; do not accumulate a large body.
        if len(body) > cap:
            return bytes(body), False


def _relay_body(parser, sock, destination_parser, destination):
    while True:
        event = _event(parser, sock)
        if isinstance(event, h11.EndOfMessage):
            if event.headers:
                raise Refused("unsupported_trailers")
            _send(destination_parser, destination, h11.EndOfMessage())
            return
        if not isinstance(event, h11.Data):
            raise Refused("invalid_framing")
        _send(destination_parser, destination, event)


def _scrub_pattern(replacements):
    # Longest first, so a value beats a shorter one it begins with.
    values = sorted(replacements, key=len, reverse=True)
    return re.compile(b"|".join(re.escape(value) for value in values))


def _scrub_decided(pending, pattern, replacements, limit):
    """Scrub the matches starting before ``limit``; return output and the rest.

    A caller holding back the longest value's length minus one sets ``limit``
    so every match starting before it is wholly in ``pending``.
    """
    out = bytearray()
    position = 0
    while position < limit:
        match = pattern.search(pending, position)
        if match is None or match.start() >= limit:
            out += pending[position:limit]
            position = limit
            break
        out += pending[position:match.start()]
        out += replacements[match[0]]
        position = match.end()
    return bytes(out), pending[position:]


def _replace(data, replacements):
    if not replacements:
        return data
    return _scrub_decided(data, _scrub_pattern(replacements), replacements, len(data))[0]


def _relay_scrubbed(parser, sock, destination_parser, destination, pending, replacements):
    pattern = _scrub_pattern(replacements)
    hold = max(map(len, replacements)) - 1
    while True:
        # Before the next read: a stream that goes quiet still gets what is decided.
        out, pending = _scrub_decided(pending, pattern, replacements, len(pending) - hold)
        if out:
            _send(destination_parser, destination, h11.Data(data=out))
        event = _event(parser, sock)
        if isinstance(event, h11.EndOfMessage):
            if event.headers:
                raise Refused("unsupported_trailers")
            out, _ = _scrub_decided(pending, pattern, replacements, len(pending))
            if out:
                _send(destination_parser, destination, h11.Data(data=out))
            _send(destination_parser, destination, h11.EndOfMessage())
            return
        if not isinstance(event, h11.Data):
            raise Refused("invalid_framing")
        pending += bytes(event.data)


def _echo_forms(value):
    """The spellings of a substituted value a service commonly echoes."""
    text = value.decode("utf-8")
    standard = base64.b64encode(value)
    urlsafe = base64.urlsafe_b64encode(value)
    json_form = json.dumps(text).encode("ascii")[1:-1]
    percent = quote(value, safe="")
    return {
        value,
        standard, standard.rstrip(b"="),
        standard.replace(b"/", b"\\/"), standard.rstrip(b"=").replace(b"/", b"\\/"),
        urlsafe, urlsafe.rstrip(b"="),
        percent.encode("ascii"),
        re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), percent).encode("ascii"),
        quote(value, safe="!~*'()").encode("ascii"),
        quote_plus(value).encode("ascii"),
        value.hex().encode("ascii"), value.hex().upper().encode("ascii"),
        json_form, json_form.replace(b"/", b"\\/"),
        json.dumps(text, ensure_ascii=False).encode("utf-8")[1:-1],
        html.escape(text).encode("utf-8"),
    }


def forge_secret(conn, broker, name):
    """The live token of a forge credential, or `Refused`. Asked in the check's transaction.

    A replaced token is used at once. An account that is gone, unreadable or at another
    address is not the one the task started with.
    """
    forge = FORGE_CREDENTIALS[name]
    if not may_develop(broker.config, conn, broker.user_id):
        raise Refused("credential_not_granted")
    token = live_token(conn, Owner("user", broker.user_id), broker.forge_accounts.get(forge))
    if token is None:
        raise Refused("credential_changed")
    return token


def _headers(broker, request, host):
    """Authorize and resolve every placeholder in one consistent DB view."""
    headers = []
    replacements = {}
    names = set()
    with db.get_db(broker.config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for header, original in request.headers:
            value = original
            basic = header == b"authorization" and value.lower().startswith(b"basic ")
            if basic:
                try:
                    value = base64.b64decode(value[6:].strip(), validate=True)
                except ValueError:
                    raise Refused("invalid_basic") from None
            def resolve(match):
                name = match[1].decode("ascii")
                if header in STRUCTURAL:
                    raise Refused("credential_header_not_allowed")
                refusal = daemon_only_refusal(conn, broker.user_id, name)
                if refusal:
                    raise Refused(refusal)
                reason = check_credential_grant(
                    conn, broker.task_id, broker.user_id, name, host,
                    header.decode("ascii"), config=broker.config,
                )
                if reason:
                    raise Refused(reason)
                if name in FORGE_CREDENTIALS:
                    secret = forge_secret(conn, broker, name)
                else:
                    secret = secrets_store.get_secret(broker.config.db_path, broker.user_id,
                                                     "vault_entries", name, connection=conn)
                if not secret:
                    raise Refused("credential_unavailable")
                encoded = secret.encode("utf-8")
                if any(byte < 32 or byte == 127 for byte in encoded):
                    raise Refused("credential_invalid_value")
                for form in _echo_forms(encoded):
                    replacements[form] = match[0]
                names.add(name)
                return encoded
            substituted = PLACEHOLDER.sub(resolve, value)
            # Unknown/malformed placeholder syntax is never sent through as auth.
            if b"{{cred:" in PLACEHOLDER.sub(b"", value):
                raise Refused("invalid_placeholder")
            if basic:
                encoded_pair = base64.b64encode(substituted)
                if substituted != value:
                    replacements[encoded_pair] = base64.b64encode(value)
                substituted = b"Basic " + encoded_pair
            if substituted != original:
                replacements[substituted] = original
            headers.append((header, substituted))
    return headers, replacements, names


def _typed_key(header, value):
    """The spellings of a key the task wrote itself. Empty for a placeholder or no key.

    In Basic the password is the key, and the name only where there is no password.
    """
    scheme, _, rest = value.partition(b" ")
    rest = rest.strip()
    key = value
    if header == b"authorization" and scheme.lower() == b"basic":
        pair = base64.b64decode(rest)
        name = _BASIC_NAME.match(pair)
        end = name.end() if name else 0
        key = pair[end + 1:] or pair[:end]
    elif not rest and scheme.lower() in (b"bearer", b"token"):
        key = b""
    if not key or PLACEHOLDER.search(key):
        return []
    return [key, value, rest]


def _is_other_key(broker, request, site):
    """Whether the request carries a key that is not one of the user's own for this site.

    Own is what a placeholder stands for, or what is stored for the user and bound to the
    site, a forge's live token included. The answer is all that leaves this function, and
    a comparison that fails is no key: recording never stops a request.
    """
    try:
        with db.get_db(broker.config.db_path) as conn:
            bindings = {
                name: (json.loads(hosts), json.loads(headers)) for name, hosts, headers in conn.execute(
                    "SELECT name, hosts, headers FROM credential_bindings WHERE user_id=?",
                    (broker.user_id,),
                ) if name not in FORGE_CREDENTIALS
            }
            for name, binding in forge_bindings(broker.config.developer).items():
                bindings[name] = (binding["hosts"], binding["headers"])
            here = {name: headers for name, (hosts, headers) in bindings.items() if site in hosts}
            watched = {header.encode("ascii") for header in DEFAULT_HEADERS}
            watched.update(header.encode("ascii") for headers in here.values() for header in headers)
            typed = [spellings for header, value in request.headers
                     if header in watched and (spellings := _typed_key(header, value))]
            if not typed:
                return False
            own = []
            for name in here:
                if name in FORGE_CREDENTIALS:
                    account = broker.forge_accounts.get(FORGE_CREDENTIALS[name])
                    secret = live_token(conn, Owner("user", broker.user_id), account)
                else:
                    secret = secrets_store.get_secret(broker.config.db_path, broker.user_id,
                                                     "vault_entries", name, connection=conn, touch=False)
                if secret:
                    own.append(secret.encode("utf-8"))
        return any(
            not any(hmac.compare_digest(spelling, secret) for spelling in spellings for secret in own)
            for spellings in typed
        )
    except Exception as exc:  # noqa: BLE001 - recording never decides
        logger.warning("credential_compare_failed task=%s user=%s: %s",
                       broker.task_id, broker.user_id, type(exc).__name__)
        return False


def _validate(request, host, *, plain_http=False):
    headers = dict(request.headers)
    try:
        authority = headers[b"host"].decode("ascii")
        if any(char in authority for char in "/?#@"):
            raise ValueError("invalid authority")
        actual = credential_host(("http://" if plain_http else "https://") + authority,
                                 allow_http=plain_http)
    except (ValueError, UnicodeError, KeyError):
        raise Refused("host_mismatch") from None
    if actual != host:
        raise Refused("host_mismatch")
    if b"{{cred:" in request.target:
        raise Refused("credential_in_url")
    if not request.target.startswith(b"/") or request.target.startswith(b"//"):
        raise Refused("unsupported_target")
    if _encodings(request.headers) not in ([], [b"identity"], *_GZIP):
        raise Refused("unsupported_encoding")
    if b"trailer" in headers or b"upgrade" in headers:
        raise Refused("unsupported_framing")
    if b"transfer-encoding" in headers and b"content-length" in headers:
        raise Refused("invalid_framing")
    if headers.get(b"expect", b"").lower() not in (b"", b"100-continue"):
        raise Refused("unsupported_expectation")


def _refusal(broker, sock, reason, status=403):
    logger.warning("credential_refused task=%s user=%s reason=%s", broker.task_id, broker.user_id, reason)
    try:
        sock.sendall(f"HTTP/1.1 {status} Refused\r\nX-Istota-Refused: {reason}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    except OSError:
        pass


def intercept(broker, client, host, port, *, carry, private_hosts=(), asked=False):
    """Serve one CONNECT. The caller has already checked peer and allowlist.

    ``carry`` is `NetworkProxy.carry`. ``asked`` says the checkpoint has let the first
    request through, since the caller looked the name up for it.
    """
    target = https_host(f"https://{host}:{port}")
    # CONNECT uses brackets for IPv6; TLS and socket APIs take the address.
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ipaddress.ip_address(host)
        literal_ip = True
    except ValueError:
        literal_ip = False
    context = ca.server_context(broker.authority, host,
                               validity_hours=broker.config.security.credential_broker.leaf_validity_hours)
    # This callback is stable for the per-host cached context, with no task state.
    def check_sni(sock, name, ctx):
        # RFC 6066 excludes IP literals from SNI. The exact CONNECT address
        # and per-request Host check still bind this connection to one origin.
        if name is None and literal_ip:
            return None
        if name is None or name.lower() != host.lower():
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
    context.set_servername_callback(check_sni)
    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    try:
        with context.wrap_socket(client, server_side=True) as tls:
            tls.settimeout(30)
            _requests(broker, tls, host, port, target, carry=carry,
                      private_hosts=private_hosts, asked=asked)
    except (OSError, ValueError):
        # In particular, do not log SSL/parser exceptions containing wire data.
        logger.warning("credential_tls_failed task=%s user=%s", broker.task_id, broker.user_id)


def _audit(broker, names, target, method, status, request_limited, response_streamed):
    for name in sorted(names):
        logger.info("credential_substituted task=%s user=%s name=%s host=%s method=%s status=%s request_scan_limited=%s response_streamed=%s",
                    broker.task_id, broker.user_id, name, target, method.decode("ascii"),
                    status, request_limited, response_streamed)


def _requests(broker, tls, host, port, target, *, carry, plain_http=False, initial_data=b"",
              private_hosts=(), asked=False):
    downstream = h11.Connection(h11.SERVER, max_incomplete_event_size=65536)
    if initial_data:
        downstream.receive_data(initial_data)
    cap = broker.config.security.credential_broker.scan_max_bytes
    response_started = connected = False
    sent_names: set[str] = set()
    method = b""
    complete = small = False
    status = 502
    try:
        while True:
            response_started = connected = False
            sent_names = set()
            status = 502
            small = False
            # h11 caps the head's size. This caps its time.
            request = _event(downstream, tls, time.monotonic() + REQUEST_DEADLINE_SECONDS)
            tls.settimeout(30)
            if isinstance(request, h11.ConnectionClosed):
                return
            if not isinstance(request, h11.Request):
                raise Refused("invalid_framing")
            method = request.method
            if plain_http:
                url = request.target.decode("ascii")
                parsed = urlsplit(url)
                if parsed.scheme != "http" or parsed.fragment or credential_host(url, allow_http=True) != target:
                    raise Refused("host_mismatch")
                if b"{{cred:" in request.target:
                    raise Refused("credential_in_url")
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                request = h11.Request(method=request.method, target=path.encode("ascii"),
                                     headers=request.headers)
            _validate(request, target, plain_http=plain_http)
            # Validate headers before sending 100 Continue or reading the body.
            headers, replacements, names = _headers(broker, request, target)
            if downstream.they_are_waiting_for_100_continue:
                _send(downstream, tls, h11.InformationalResponse(status_code=100, headers=[]))
            unpacked = bytearray() if _encodings(request.headers) in _GZIP else None
            body, complete = _prefix(downstream, tls, cap, unpacked)
            # The bytes as sent too: a name or comment in a gzip header is plain text.
            if b"{{cred:" in body[:cap] or b"{{cred:" in (unpacked or b"")[:cap]:
                raise Refused("credential_in_body")
            # Recheck after a potentially slow upload prefix, before using values.
            headers, replacements, names = _headers(broker, request, target)
            if not asked and not may_send(broker.checkpoint, "broker", host, port):
                raise Refused("outbound_refused")
            asked = False
            other_key = broker.checkpoint is not None and _is_other_key(broker, request, target)
            try:
                raw = checked_connection(host, port, private_hosts=private_hosts)
            except UpstreamRefused:
                raise Refused("host_refused") from None
            connected = True
            with raw, carry(raw, "broker", host, port) as upstream:
                with (nullcontext(raw) if plain_http else
                      ca.upstream_context().wrap_socket(raw, server_hostname=host)) as sock:
                    upstream.sock = sock
                    upstream.settimeout(30)
                    if not plain_http and cast(ssl.SSLSocket, sock).selected_alpn_protocol() not in (None, "http/1.1"):
                        raise Refused("upstream_requires_h2")
                    outbound = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
                    headers = [(k, v) for k, v in headers if k not in (b"expect", b"accept-encoding")]
                    headers.append((b"accept-encoding", b"identity"))
                    sent_names = names
                    upstream.other_key = other_key
                    _send(outbound, upstream, h11.Request(method=request.method, target=request.target, headers=headers))
                    if body:
                        _send(outbound, upstream, h11.Data(data=body))
                    if complete:
                        _send(outbound, upstream, h11.EndOfMessage())
                    else:
                        _relay_body(downstream, tls, outbound, upstream)
                    response = _event(outbound, upstream)
                    while isinstance(response, h11.InformationalResponse):
                        if response.status_code == 101:
                            raise Refused("unsupported_upgrade")
                        response = _event(outbound, upstream)
                    if not isinstance(response, h11.Response):
                        raise Refused("invalid_upstream")
                    status = response.status_code
                    # A placeholder is not a valid header name. Refuse rather
                    # than disclose a value reflected into a field name.
                    if any(_replace(name, replacements) != name
                           for name, _ in response.headers.raw_items()):
                        raise Refused("credential_in_response_header_name")
                    response_headers = dict(response.headers)
                    if replacements and any(name != b"identity" for name in _encodings(response.headers)):
                        raise Refused("unsupported_encoding")
                    if b"trailer" in response_headers:
                        raise Refused("unsupported_trailers")
                    payload, small = _prefix(outbound, upstream, cap)
                    if small:
                        payload = _replace(payload, replacements)
                    # Let h11 choose framing after a length-changing rewrite.
                    headers = [(k, _replace(v, replacements)) for k, v in response.headers
                               if k not in (b"content-length", b"transfer-encoding", b"connection")]
                    if small and request.method != b"HEAD" and response.status_code not in (204, 304):
                        headers.append((b"content-length", str(len(payload)).encode()))
                    _send(downstream, tls, h11.Response(status_code=response.status_code,
                          reason=_replace(response.reason, replacements), headers=headers))
                    response_started = True
                    if not small and replacements:
                        _relay_scrubbed(outbound, upstream, downstream, tls, payload, replacements)
                    else:
                        if payload:
                            _send(downstream, tls, h11.Data(data=payload))
                        if small:
                            _send(downstream, tls, h11.EndOfMessage())
                        else:
                            _relay_body(outbound, upstream, downstream, tls)
                    _audit(broker, sent_names, target, method, status, not complete, response_started and not small)
                    sent_names = set()
            if downstream.our_state is h11.MUST_CLOSE or downstream.their_state is h11.MUST_CLOSE:
                return
            downstream.start_next_cycle()
    except Refused as exc:
        _audit(broker, sent_names, target, method, status, not complete, response_started and not small)
        reason = str(exc)
        if not connected and reason != "outbound_refused":
            report_refused(broker.checkpoint, "broker", host, port)
        if not response_started:
            _refusal(broker, tls, reason, 502 if reason in (
                "credential_in_response_header_name", "upstream_requires_h2", "invalid_upstream",
            ) else 403)
    except (OSError, h11.ProtocolError, ValueError):
        _audit(broker, sent_names, target, method, status, not complete, response_started and not small)
        if not response_started:
            _refusal(broker, tls, "broker_protocol_error", 502)
