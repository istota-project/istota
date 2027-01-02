"""Real TLS through CONNECT, an independent upstream CA, and live grants."""
import base64
import gzip
import logging
import logging.handlers
import os
import socket
import ssl
import threading
import tempfile
import time
import zlib
from pathlib import Path
from contextlib import contextmanager, nullcontext

import h11
import pytest
from cryptography.hazmat.primitives import serialization
from istota import db
from istota.credentials import forge_accounts
from istota.credentials import store as secrets_store
from istota.config import Config
from istota.credentials.broker import ca, grants, intercept
from istota.credentials.broker.bindings import parse_binding
from istota.lib.capped_decode import PIECE_BYTES, BodyDecoder
from istota.outbound.checkpoint import Checkpoint, allow_all
from istota.outbound.client import Verdict
from istota.sandbox.developer_scope import Owner
from istota.sandbox.network_proxy import NetworkProxy

VALUE = b"fixture-broker-password"
PLACEHOLDER = b"{{cred:portal}}"


@pytest.fixture
def broker_responder():
    return None


@pytest.fixture
def broker_scheme(request):
    return getattr(request, "param", "https")


@pytest.fixture
def broker(tmp_path, monkeypatch, request, broker_responder, broker_scheme):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    (tmp_path / "daemon").mkdir()
    config = Config(db_path=tmp_path / "daemon" / "data.db")
    config.security.credential_broker.enabled = True
    config.security.credential_broker.scan_max_bytes = 128
    db.init_db(config.db_path)
    authority = ca.load_or_create_ca(tmp_path / "daemon" / "broker")
    upstream_ca = ca.load_or_create_ca(tmp_path / "daemon" / "upstream")
    def trust_upstream():
        context = ssl.create_default_context(cadata=upstream_ca.certificate.public_bytes(serialization.Encoding.PEM).decode())
        context.set_alpn_protocols(["http/1.1"])
        return context
    monkeypatch.setattr(ca, "upstream_context", trust_upstream)
    received = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(.2)
    upstream_host = getattr(request, "param", "localhost")
    host = f"{upstream_host}:{listener.getsockname()[1]}"
    original_getaddrinfo = socket.getaddrinfo
    def resolve_local(name, *args, **kwargs):
        return original_getaddrinfo("127.0.0.1" if name == upstream_host else name, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", resolve_local)
    secrets_store.upsert_secret(config.db_path, "alice", "vault_entries", "portal", VALUE.decode(),
                               binding=parse_binding(broker_scheme + "://" + host, {}, []))
    with db.get_db(config.db_path) as conn:
        grants.put_grant(conn, "alice", "portal")
        task_id = db.create_task(conn, user_id="alice", prompt="test", source_type="talk", conversation_token="room-a")
    with db.get_db(config.db_path) as conn:
        grants.ensure_credential_grants(conn, task_id, "alice")
    stopped = threading.Event()
    def serve(conn):
        try:
            with (nullcontext(conn) if broker_scheme == "http" else
                  ca.server_context(upstream_ca, upstream_host).wrap_socket(conn, server_side=True)) as tls:
                tls.settimeout(3)
                parser = h11.Connection(h11.SERVER)
                body = b""
                while True:
                    event = parser.next_event()
                    if event is h11.NEED_DATA:
                        data = tls.recv(65536)
                        if not data:
                            return
                        parser.receive_data(data)
                    elif isinstance(event, h11.Request):
                        request = event
                    elif isinstance(event, h11.Data):
                        body += event.data
                    elif isinstance(event, h11.EndOfMessage):
                        received.append((request, body))
                        if request.target == b"/disconnect":
                            return
                        response = b'{"echo":"' + VALUE + b'"}'
                        if request.target == b"/large":
                            response += b"x" * 256
                        status = 204 if request.target == b"/empty" else 304 if request.target == b"/not-modified" else 200
                        response_headers = [(b"x-echo", VALUE)]
                        if request.target == b"/header-name":
                            response_headers.append((b"x-echo-" + VALUE, b"yes"))
                        if broker_responder is not None:
                            status, response_headers, response = broker_responder(request, body)
                        # A responder may name its own chunk boundaries with a list.
                        chunks = response if isinstance(response, list) else [response[:16], response[16:]]
                        if request.target != b"/chunked":
                            response_headers.append((b"content-length", str(sum(map(len, chunks))).encode()))
                        tls.sendall(parser.send(h11.Response(status_code=status, headers=response_headers)))
                        if request.method != b"HEAD" and status not in (204, 304):
                            for chunk in chunks:
                                tls.sendall(parser.send(h11.Data(data=chunk)))
                        tls.sendall(parser.send(h11.EndOfMessage()))
                        parser.start_next_cycle()
                        body = b""
                    else:
                        return
        except (OSError, h11.ProtocolError):
            pass
    def accept():
        while not stopped.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=serve, args=(conn,), daemon=True).start()
    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    from istota.credentials.broker.intercept import Broker
    socket_dir = tempfile.TemporaryDirectory(prefix="broker-", dir="/tmp")
    # The upstream is a loopback listener, which only a private_hosts grant reaches.
    proxy = NetworkProxy(Path(socket_dir.name) / "p.sock", {host}, trusted_roots=[os.getpid()],
                         broker=Broker(config, task_id, "alice", authority, {}),
                         private_hosts=[upstream_host])
    with proxy:
        yield config, task_id, authority, upstream_ca, proxy, host, received
    stopped.set()
    listener.close()
    thread.join(2)
    socket_dir.cleanup()


@pytest.fixture
def broker_log(caplog, monkeypatch):
    """The broker's log lines, read once the proxy has finished a tunnel.

    The audit line is written on the proxy's thread after the last response
    byte, so a client holding its response can be ahead of it (ISSUE-1330).
    The handler sits on the broker's own logger, so propagation and an
    ancestor's handlers do not decide what is counted.
    """
    finished = threading.Semaphore(0)
    serve = intercept.intercept
    def counted(*args, **kwargs):
        try:
            serve(*args, **kwargs)
        finally:
            finished.release()
    monkeypatch.setattr(intercept, "intercept", counted)
    caplog.set_level(logging.INFO, logger=intercept.logger.name)
    monkeypatch.setattr(intercept.logger, "disabled", False)
    handler = logging.handlers.BufferingHandler(capacity=10_000)
    intercept.logger.addHandler(handler)
    def lines(tunnels=1):
        for _ in range(tunnels):
            assert finished.acquire(timeout=5), "the proxy did not finish the tunnel"
        return [record.getMessage() for record in handler.buffer]
    yield lines
    intercept.logger.removeHandler(handler)


@pytest.fixture
def traffic(broker):
    """The attempt's checkpoint on the running proxy; `rows` ends the attempt."""
    config, _, _, _, proxy, _, _ = broker

    class Traffic:
        def start(self, policy=allow_all):
            with db.get_db(config.db_path) as conn:
                task = db.get_task(conn, proxy.broker.task_id)
            self.checkpoint = proxy.checkpoint = proxy.broker.checkpoint = Checkpoint(
                config, task, policy=policy)
            self.checkpoint.start()

        def rows(self):
            proxy.stop()
            self.checkpoint.close()
            with db.get_db(config.db_path) as conn:
                return [dict(row) for row in conn.execute("SELECT * FROM task_traffic")]

    made = Traffic()
    made.start()
    return made


@contextmanager
def connect(broker, *, sni="localhost"):
    _, _, authority, upstream_ca, proxy, host, _ = broker
    conn = socket.socket(socket.AF_UNIX)
    conn.settimeout(3)
    conn.connect(str(proxy.socket_path))
    conn.sendall(f"CONNECT {host} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    assert conn.recv(4096).startswith(b"HTTP/1.1 200")
    roots = (authority.certificate.public_bytes(serialization.Encoding.PEM)
             + upstream_ca.certificate.public_bytes(serialization.Encoding.PEM)).decode()
    context = ssl.create_default_context(cadata=roots)
    with context.wrap_socket(conn, server_hostname=sni) as tls:
        yield tls


def exchange(tls, host, *, method=b"GET", header=b"authorization", value=PLACEHOLDER,
             body=b"", target=b"/", extra=()):
    parser = h11.Connection(h11.CLIENT)
    headers = [(b"host", host.encode()), (header, value), (b"content-length", str(len(body)).encode()), *extra]
    wire = parser.send(h11.Request(method=method, target=target, headers=headers))
    if body:
        wire += parser.send(h11.Data(data=body))
    wire += parser.send(h11.EndOfMessage())
    # A header-only refusal may close immediately; submit this small request
    # together so the helper does not race that refusal with a second write.
    tls.sendall(wire)
    response = None
    payload = b""
    while True:
        event = parser.next_event()
        if event is h11.NEED_DATA:
            parser.receive_data(tls.recv(65536))
        elif isinstance(event, h11.Response):
            response = event
        elif isinstance(event, h11.Data):
            payload += event.data
        elif isinstance(event, h11.EndOfMessage):
            return response, payload
        elif isinstance(event, h11.ConnectionClosed):
            raise AssertionError("proxy closed before response")


@pytest.mark.parametrize("audit_delay", [0, 0.3])
def test_substitution_scrub_and_keepalive(broker, broker_log, monkeypatch, audit_delay):
    # The delay stands in for a proxy thread descheduled on a loaded worker.
    audit = intercept._audit
    def late_audit(*args):
        time.sleep(audit_delay)
        audit(*args)
    monkeypatch.setattr(intercept, "_audit", late_audit)
    with connect(broker) as tls:
        for _ in range(2):
            response, body = exchange(tls, broker[5], value=b"Bearer " + PLACEHOLDER)
            assert response.status_code == 200
            assert dict(response.headers)[b"x-echo"] == PLACEHOLDER
            assert VALUE not in body
            assert PLACEHOLDER in body
    assert len(broker[6]) == 2
    assert dict(broker[6][0][0].headers)[b"authorization"] == b"Bearer " + VALUE
    lines = broker_log()
    assert not any(VALUE.decode() in line for line in lines)
    assert sum(line.startswith("credential_substituted") for line in lines) == 2


def test_basic_decode_and_live_revocation(broker):
    basic = b"Basic " + base64.b64encode(b"user:" + PLACEHOLDER)
    with connect(broker) as tls:
        assert exchange(tls, broker[5], value=basic)[0].status_code == 200
        with db.get_db(broker[0].db_path) as conn:
            grants.put_grant(conn, "alice", "portal")
        response, _ = exchange(tls, broker[5], value=basic)
        assert dict(response.headers)[b"x-istota-refused"] == b"credential_changed"
    sent = dict(broker[6][0][0].headers)[b"authorization"]
    assert base64.b64decode(sent.split()[1]) == b"user:" + VALUE
    assert len(broker[6]) == 1


def encoded(*values):
    return {"extra": [(b"content-encoding", value) for value in values]}


@pytest.mark.parametrize("options,reason", [
    ({"header": b"x-not-auth"}, b"credential_header_not_allowed"),
    ({"body": PLACEHOLDER}, b"credential_in_body"),
    ({"value": b"{{cred:missing}}"}, b"credential_not_granted"),
    ({"target": b"/?token={{cred:portal}}"}, b"credential_in_url"),
    ({"body": b"compressed", **encoded(b"gzip")}, b"unsupported_encoding"),
    ({"body": gzip.compress(b"cut short")[:-4], **encoded(b"gzip")}, b"unsupported_encoding"),
    ({"body": b"\x1f", **encoded(b"gzip")}, b"unsupported_encoding"),
    ({"body": b"x", **encoded(b"br")}, b"unsupported_encoding"),
    ({"body": zlib.compress(b"x"), **encoded(b"deflate")}, b"unsupported_encoding"),
    ({"body": gzip.compress(gzip.compress(b"x")), **encoded(b"gzip, gzip")}, b"unsupported_encoding"),
    ({"body": gzip.compress(PLACEHOLDER), **encoded(b"gzip", b"identity")}, b"unsupported_encoding"),
    ({"body": gzip.compress(PLACEHOLDER), **encoded(b"gzip")}, b"credential_in_body"),
    ({"body": gzip.compress(PLACEHOLDER), **encoded(b"X-GZIP")}, b"credential_in_body"),
    ({"body": gzip.compress(b"one") + gzip.compress(PLACEHOLDER), **encoded(b"gzip")}, b"credential_in_body"),
    ({"body": gzip.compress(b"one") + b"\0" + gzip.compress(PLACEHOLDER), **encoded(b"gzip")}, b"unsupported_encoding"),
    ({"body": gzip.compress(b"one") + b"\0", **encoded(b"gzip")}, b"unsupported_encoding"),
    ({"body": b"\x1f\x8b\x08\x10" + b"\0" * 6 + PLACEHOLDER + b"\0" + gzip.compress(b"one")[10:],
      **encoded(b"gzip")}, b"credential_in_body"),
])
def test_refusal_never_forwards(broker, options, reason):
    with connect(broker) as tls:
        response, _ = exchange(tls, broker[5], **options)
        assert response.status_code == 403
        assert dict(response.headers)[b"x-istota-refused"] == reason
    assert broker[6] == []


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("plain", [b"want " * 20, os.urandom(400)], ids=["within-the-cap", "past-the-cap"])
def test_a_gzipped_body_is_sent_on_as_it_came(broker, plain, chunked):
    body = gzip.compress(plain)
    with connect(broker) as tls:
        for _ in range(2):
            if chunked:
                tls.sendall(f"POST / HTTP/1.1\r\nHost: {broker[5]}\r\nContent-Encoding: gzip\r\n"
                            "Transfer-Encoding: chunked\r\n\r\n".encode())
                for chunk in (body[:1], body[1:15], body[15:]):
                    tls.sendall(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                tls.sendall(b"0\r\n\r\n")
                reply = b""
                while not reply.endswith(b'"}') and (data := tls.recv(65536)):
                    reply += data
                assert reply.startswith(b"HTTP/1.1 200")
            else:
                assert exchange(tls, broker[5], body=body, **encoded(b"gzip"))[0].status_code == 200
    assert len(broker[6]) == 2
    for request, sent in broker[6]:
        assert sent == body
        headers = dict(request.headers)
        assert headers[b"content-encoding"] == b"gzip"
        if chunked:
            assert headers[b"transfer-encoding"] == b"chunked"
        else:
            assert headers[b"content-length"] == str(len(body)).encode()


def test_a_gzipped_body_is_unpacked_no_further_than_the_scan_limit(broker, monkeypatch):
    unpacked = []
    feed = BodyDecoder.feed
    def counted(self, raw):
        for piece in feed(self, raw):
            unpacked.append(len(piece))
            yield piece
    monkeypatch.setattr(BodyDecoder, "feed", counted)
    body = gzip.compress(b"\0" * (20 << 20) + PLACEHOLDER)
    with connect(broker) as tls:
        assert exchange(tls, broker[5], body=body, **encoded(b"gzip"))[0].status_code == 200
    assert broker[6][0][1] == body
    assert 0 < sum(unpacked) <= broker[0].security.credential_broker.scan_max_bytes + PIECE_BYTES


def _gzipped_echo_under_two_names(request, body):
    return 200, encoded(b"gzip", b"identity")["extra"], gzip.compress(VALUE)


@pytest.mark.parametrize("broker_responder", [_gzipped_echo_under_two_names])
def test_every_encoding_header_of_an_answer_is_read(broker):
    with connect(broker) as tls:
        response, payload = exchange(tls, broker[5])
    assert dict(response.headers)[b"x-istota-refused"] == b"unsupported_encoding"
    assert payload == b""


@pytest.mark.parametrize("method", [b"GET", b"DELETE", b"OPTIONS", b"PROPFIND"])
@pytest.mark.parametrize("legacy", [False, True])
def test_grants_allow_every_method_on_the_bound_host(broker, method, legacy):
    if legacy:
        with db.get_db(broker[0].db_path) as conn:
            conn.execute("UPDATE credential_grants SET methods='[\"GET\"]'")
    with connect(broker) as tls:
        response, _ = exchange(tls, broker[5], method=method)
        assert response.status_code == 200
    assert broker[6][0][0].method == method
    assert dict(broker[6][0][0].headers)[b"authorization"] == VALUE


def test_body_after_cap_is_literal_and_large_response_is_scrubbed(broker):
    body = b"x" * 128 + PLACEHOLDER
    with connect(broker) as tls:
        response, payload = exchange(tls, broker[5], body=body, target=b"/large")
    assert broker[6][0][1] == body
    assert response.status_code == 200
    assert payload == b'{"echo":"' + PLACEHOLDER + b'"}' + b"x" * 256
    assert dict(response.headers)[b"x-echo"] == PLACEHOLDER


def _echo_past_the_cap(request, body):
    """Past the 128-byte test cap, an echo split at the byte the target names."""
    split = int(request.target.rsplit(b"/", 1)[1])
    return 200, [], [b"y" * 200, b"before-" + VALUE[:split], VALUE[split:] + b"-after", b"z" * 200]


@pytest.mark.parametrize("broker_responder", [_echo_past_the_cap])
def test_large_response_scrubs_an_echo_across_every_chunk_boundary(broker):
    expected = b"y" * 200 + b"before-" + PLACEHOLDER + b"-after" + b"z" * 200
    with connect(broker) as tls:
        for split in range(len(VALUE) + 1):
            response, payload = exchange(tls, broker[5], target=b"/split/%d" % split)
            assert response.status_code == 200
            assert payload == expected


def _echo_across_the_cap(request, body):
    """The buffered prefix ends part-way through the echo."""
    split = int(request.target.rsplit(b"/", 1)[1])
    return 200, [], [b"y" * 130 + VALUE[:split], VALUE[split:] + b"-after", b"z" * 200]


@pytest.mark.parametrize("broker_responder", [_echo_across_the_cap])
def test_large_response_scrubs_an_echo_across_the_end_of_the_prefix(broker):
    expected = b"y" * 130 + PLACEHOLDER + b"-after" + b"z" * 200
    with connect(broker) as tls:
        for split in range(1, len(VALUE)):
            response, payload = exchange(tls, broker[5], target=b"/split/%d" % split)
            assert response.status_code == 200
            assert payload == expected


def test_a_stream_that_goes_quiet_still_gets_what_is_decided():
    class Stalled:
        def next_event(self):
            raise socket.timeout

    downstream = h11.Connection(h11.SERVER)
    downstream.receive_data(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
    downstream.next_event()
    downstream.next_event()
    client, proxy = socket.socketpair()
    with client, proxy:
        proxy.sendall(downstream.send(h11.Response(status_code=200, headers=[(b"transfer-encoding", b"chunked")])))
        with pytest.raises(socket.timeout):
            intercept._relay_scrubbed(Stalled(), None, downstream, proxy, b"secret" + b"p" * 2000, {b"secret": b"<s>"})
        received = client.recv(65536)
    assert b"<s>" + b"p" * 1995 in received
    assert b"secret" not in received


def _echo_named_encoding(request, body):
    forms = {
        b"/base64": base64.b64encode(VALUE),
        b"/urlsafe": base64.urlsafe_b64encode(VALUE).rstrip(b"="),
        b"/hex": VALUE.hex().encode(),
        b"/basic": base64.b64encode(b"user:" + VALUE),
    }
    return 200, [], [b"y" * 200, b"[", forms[request.target], b"]"]


@pytest.mark.parametrize("broker_responder", [_echo_named_encoding])
@pytest.mark.parametrize("target", [b"/base64", b"/urlsafe", b"/hex", b"/basic"])
def test_large_response_scrubs_an_encoded_echo(broker, target):
    basic = target == b"/basic"
    value = b"Basic " + base64.b64encode(b"user:" + PLACEHOLDER) if basic else PLACEHOLDER
    with connect(broker) as tls:
        response, payload = exchange(tls, broker[5], target=target, value=value)
    assert response.status_code == 200
    scrubbed = base64.b64encode(b"user:" + PLACEHOLDER) if basic else PLACEHOLDER
    assert payload == b"y" * 200 + b"[" + scrubbed + b"]"


def test_echo_forms_cover_the_spellings_a_service_uses():
    value = b'a/b c+"d!>>~~~/'
    forms = intercept._echo_forms(value)
    for form in (
        value,
        base64.b64encode(value),
        base64.b64encode(value).replace(b"/", b"\\/"),
        b"a%2Fb%20c%2B%22d%21%3E%3E~~~%2F",
        b"a%2fb%20c%2b%22d%21%3e%3e~~~%2f",
        b"a%2Fb%20c%2B%22d!%3E%3E~~~%2F",
        b"a%2Fb+c%2B%22d%21%3E%3E~~~%2F",
        value.hex().encode(),
        value.hex().upper().encode(),
        b'a/b c+\\"d!>>~~~/',
        b'a\\/b c+\\"d!>>~~~\\/',
        b"a/b c+&quot;d!&gt;&gt;~~~/",
    ):
        assert form in forms


def test_a_shorter_value_waits_for_the_longer_one_it_begins():
    replacements = {b"abc": b"<short>", b"abcdef": b"<long>"}
    pattern = intercept._scrub_pattern(replacements)
    hold = 5
    out, pending = intercept._scrub_decided(b"xabc", pattern, replacements, 4 - hold)
    assert (out, pending) == (b"", b"xabc")
    pending += b"defyyyyy"
    out, pending = intercept._scrub_decided(pending, pattern, replacements, len(pending) - hold)
    rest, left = intercept._scrub_decided(pending, pattern, replacements, len(pending))
    assert out + rest == b"x<long>yyyyy"
    assert left == b""


def test_large_response_with_no_credential_passes_unchanged(broker):
    with connect(broker) as tls:
        response, payload = exchange(tls, broker[5], target=b"/large", value=b"none")
    assert response.status_code == 200
    assert payload == b'{"echo":"' + VALUE + b'"}' + b"x" * 256


def test_host_mismatch_and_passthrough(broker):
    with connect(broker) as tls:
        response, _ = exchange(tls, "other.example")
        assert response.status_code == 403
    assert broker[6] == []
    broker[4].broker = None
    with connect(broker) as tls:
        expected = ca.mint_leaf(broker[3], "localhost").certificate.public_bytes(serialization.Encoding.DER)
        assert tls.getpeercert(binary_form=True) == expected
        exchange(tls, broker[5])
    assert dict(broker[6][0][0].headers)[b"authorization"] == PLACEHOLDER


def test_sni_mismatch_never_reaches_upstream(broker):
    with pytest.raises(ssl.SSLError):
        with connect(broker, sni="other.example"):
            pass
    assert broker[6] == []


def test_empty_snapshot_keeps_original_tls(broker):
    with db.get_db(broker[0].db_path) as conn:
        conn.execute("DELETE FROM credential_task_grants WHERE task_id=?", (broker[1],))
    with connect(broker) as tls:
        expected = ca.mint_leaf(broker[3], "localhost").certificate.public_bytes(serialization.Encoding.DER)
        assert tls.getpeercert(binary_form=True) == expected
        exchange(tls, broker[5])
    assert dict(broker[6][0][0].headers)[b"authorization"] == PLACEHOLDER


def test_host_header_must_be_authority_only(broker):
    with connect(broker) as tls:
        response, _ = exchange(tls, broker[5] + "/ignored")
    assert response.status_code == 403
    assert broker[6] == []


def test_chunked_placeholder_split_across_chunks_is_refused(broker):
    with connect(broker) as tls:
        tls.sendall(f"POST / HTTP/1.1\r\nHost: {broker[5]}\r\nTransfer-Encoding: chunked\r\n\r\n".encode())
        for chunk in [b"{{cr", b"ed:portal}}"]:
            tls.sendall(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
        tls.sendall(b"0\r\n\r\n")
        reply = tls.recv(65536)
        assert b"403 Refused" in reply
        assert b"credential_in_body" in reply
    assert broker[6] == []


def test_conflicting_lengths_are_refused(broker):
    with connect(broker) as tls:
        tls.sendall(f"POST / HTTP/1.1\r\nHost: {broker[5]}\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nx".encode())
        assert b"broker_protocol_error" in tls.recv(65536)
    assert broker[6] == []


def test_live_unbinding_refuses_existing_connection(broker):
    with connect(broker) as tls:
        assert exchange(tls, broker[5])[0].status_code == 200
        secrets_store.upsert_secret(broker[0].db_path, "alice", "vault_entries", "portal", VALUE.decode(),
                                   binding=parse_binding("https://other.example", {}, []))
        response, _ = exchange(tls, broker[5])
        assert dict(response.headers)[b"x-istota-refused"] == b"credential_not_bound"
    assert len(broker[6]) == 1


@pytest.mark.parametrize("method,target,status", [
    (b"HEAD", b"/", 200), (b"GET", b"/empty", 204), (b"GET", b"/not-modified", 304),
])
def test_no_body_responses_preserve_keepalive(broker, method, target, status):
    with connect(broker) as tls:
        response, payload = exchange(tls, broker[5], method=method, target=target)
        assert response.status_code == status
        assert payload == b""
        assert exchange(tls, broker[5])[0].status_code == 200


def test_small_chunked_response_scrubs_across_chunks(broker):
    with connect(broker) as tls:
        response, payload = exchange(tls, broker[5], target=b"/chunked")
    assert response.status_code == 200
    assert VALUE not in payload
    assert PLACEHOLDER in payload


def test_expect_continue_does_not_deadlock_upload(broker):
    with connect(broker) as tls:
        tls.sendall(f"POST / HTTP/1.1\r\nHost: {broker[5]}\r\nAuthorization: {PLACEHOLDER.decode()}\r\nContent-Length: 4\r\nExpect: 100-continue\r\n\r\n".encode())
        assert b"100 " in tls.recv(65536)
        tls.sendall(b"body")
        assert b"200 " in tls.recv(65536)
    assert broker[6][0][1] == b"body"


def test_substitution_is_audited_when_upstream_disconnects(broker, broker_log):
    with connect(broker) as tls:
        response, _ = exchange(tls, broker[5], target=b"/disconnect")
    assert response.status_code == 502
    audited = [line for line in broker_log() if line.startswith("credential_substituted")]
    assert len(audited) == 1
    assert "status=502" in audited[0]
    assert not any(VALUE.decode() in line for line in broker_log(tunnels=0))


@pytest.mark.parametrize("broker", ["127.0.0.1"], indirect=True)
def test_ip_literal_without_sni_still_authenticates(broker):
    with connect(broker, sni="127.0.0.1") as tls:
        response, _ = exchange(tls, broker[5])
    assert response.status_code == 200
    assert dict(broker[6][0][0].headers)[b"authorization"] == VALUE


def test_secret_in_response_header_name_is_refused(broker):
    with connect(broker) as tls:
        response, payload = exchange(tls, broker[5], target=b"/header-name")
    assert response.status_code == 502
    assert VALUE not in repr(response.headers).encode() + payload
    assert dict(response.headers)[b"x-istota-refused"] == b"credential_in_response_header_name"


@pytest.mark.parametrize("broker_scheme", ["http"], indirect=True)
def test_http_requires_override_and_scrubs_response(broker):
    config, task_id, _, _, proxy, host, received = broker

    secrets_store.upsert_secret(config.db_path, "alice", "vault_entries", "portal_username", "alice",
        binding={**parse_binding("http://" + host, {}, []), "credential": "portal"})
    basic = b"Basic " + base64.b64encode(b"{{cred:portal_username}}:" + PLACEHOLDER)

    def request(target=None):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(str(proxy.socket_path))
            client.sendall(b"GET " + (target or f"http://{host}/".encode()) +
                           f" HTTP/1.1\r\nHost: {host}\r\nAuthorization: ".encode() +
                           basic + b"\r\nConnection: close\r\n\r\n")
            response = b""
            while chunk := client.recv(65536):
                response += chunk
            return response

    assert b"credential_https_required" in request()
    assert received == []
    with db.get_db(config.db_path) as conn:
        grants.put_grant(conn, "alice", "portal", allow_http=True)
        # A policy edit cannot expand an already admitted task.
    assert b"credential_changed" in request()
    with db.get_db(config.db_path) as conn:
        new_task = db.create_task(conn, user_id="alice", prompt="test", source_type="talk",
                                 conversation_token="room-a")
        grants.ensure_credential_grants(conn, new_task, "alice")
    proxy.broker.task_id = new_task
    response = request()
    assert b"200" in response.split(b"\r\n")[0]
    assert dict(received[0][0].headers)[b"authorization"] == b"Basic " + base64.b64encode(b"alice:" + VALUE)
    assert VALUE not in response
    assert PLACEHOLDER in response
    assert b"403" in request(b"http://other.example/").split(b"\r\n")[0]
    assert len(received) == 1


def test_bound_host_at_a_private_address_is_refused_without_a_grant(broker):
    """ISSUE-883: interception reaches only an address the raw path could."""
    _, _, _, _, proxy, host, received = broker
    proxy.private_hosts = frozenset()
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(3)
        conn.connect(str(proxy.socket_path))
        conn.sendall(f"CONNECT {host} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        assert conn.recv(4096).startswith(b"HTTP/1.1 403")
    assert received == []


@pytest.mark.parametrize("broker_scheme", ["http"], indirect=True)
def test_each_brokered_upstream_connect_checks_the_address(broker):
    """Absolute-form HTTP has no CONNECT to check; the request's own connect does."""
    config, _, _, _, proxy, host, received = broker
    with db.get_db(config.db_path) as conn:
        grants.put_grant(conn, "alice", "portal", allow_http=True)
        task_id = db.create_task(conn, user_id="alice", prompt="test", source_type="talk",
                                 conversation_token="room-a")
        grants.ensure_credential_grants(conn, task_id, "alice")
    proxy.broker.task_id = task_id
    proxy.private_hosts = frozenset()
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(3)
        client.connect(str(proxy.socket_path))
        client.sendall(f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n".encode()
                       + b"Authorization: Bearer " + PLACEHOLDER + b"\r\nConnection: close\r\n\r\n")
        response = b""
        while chunk := client.recv(65536):
            response += chunk
    assert response.startswith(b"HTTP/1.1 403")
    assert b"host_refused" in response
    assert received == []


@pytest.mark.parametrize("broker_scheme", ["http"], indirect=True)
def test_curl_http_through_bridge_and_native_environment(broker, tmp_path):
    import shutil
    import subprocess
    import sys
    import time
    from istota.sandbox.network_proxy import write_bridge_script
    from istota.sandbox.tool_server import merge_proxy_env
    curl = shutil.which("curl")
    assert curl, "curl is required to verify the HTTP proxy environment"
    config, _, _, _, proxy, host, received = broker
    with db.get_db(config.db_path) as conn:
        grants.put_grant(conn, "alice", "portal", allow_http=True)
        task_id = db.create_task(conn, user_id="alice", prompt="test", source_type="talk",
                                 conversation_token="room-a")
        grants.ensure_credential_grants(conn, task_id, "alice")
    proxy.broker.task_id = task_id
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    script = tmp_path / "net-bridge"
    write_bridge_script(script)
    process = subprocess.Popen([sys.executable, str(script), str(proxy.socket_path), str(port)])
    try:
        deadline = time.monotonic() + 3
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.1):
                    break
            except OSError:
                if time.monotonic() > deadline:
                    raise AssertionError("bridge did not start")
                time.sleep(.01)
        env = merge_proxy_env({"PATH": os.environ["PATH"]}, {
            "HTTP_PROXY": f"http://127.0.0.1:{port}",
            "http_proxy": f"http://127.0.0.1:{port}", "NO_PROXY": "", "no_proxy": "",
        })
        result = subprocess.run([curl, "--silent", "--show-error", "--fail", "--max-time", "3",
                                 "-H", "Authorization: " + PLACEHOLDER.decode(), "http://" + host + "/"],
                                env=env, capture_output=True, timeout=5)
        assert result.returncode == 0, result.stderr
        assert dict(received[0][0].headers)[b"authorization"] == VALUE
        assert VALUE not in result.stdout
        assert PLACEHOLDER in result.stdout
    finally:
        process.terminate()
        process.wait(timeout=3)


class TestTheOutboundCheckpoint:
    def test_each_request_is_one_contact_with_its_own_bytes(self, broker, traffic):
        with connect(broker) as tls:
            for _ in range(2):
                assert exchange(tls, broker[5], body=b"x" * 5000)[0].status_code == 200
        [row] = traffic.rows()
        assert (row["path"], row["destination"], row["count"], row["refusals"]) == (
            "broker", broker[5], 2, 0)
        assert 10_000 < row["bytes_sent"] < 11_000, "the headers are in it, the TLS is not"
        assert 0 < row["bytes_received"] < 1000
        assert row["other_keys"] == 0

    @pytest.mark.parametrize("broker_scheme", ["http"], indirect=True)
    def test_plain_http_is_asked_about_too(self, broker, traffic):
        config, _, _, _, proxy, host, received = broker
        with db.get_db(config.db_path) as conn:
            grants.put_grant(conn, "alice", "portal", allow_http=True)
            proxy.broker.task_id = db.create_task(
                conn, user_id="alice", prompt="test", source_type="talk", conversation_token="room-a")
            grants.ensure_credential_grants(conn, proxy.broker.task_id, "alice")

        def ask():
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(str(proxy.socket_path))
                client.sendall(f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n".encode()
                               + b"Authorization: " + PLACEHOLDER + b"\r\nConnection: close\r\n\r\n")
                response = b""
                while chunk := client.recv(65536):
                    response += chunk
                return response

        assert ask().startswith(b"HTTP/1.1 200")
        traffic.checkpoint.policy = lambda out, facts: Verdict(False)
        assert b"outbound_refused" in ask()
        assert len(received) == 1
        [row] = traffic.rows()
        assert (row["path"], row["destination"], row["count"], row["refusals"]) == ("broker", host, 1, 1)

    def test_a_request_the_broker_refuses_is_a_refusal(self, broker, traffic):
        with connect(broker) as tls:
            exchange(tls, broker[5])
            exchange(tls, broker[5], target=b"/?token={{cred:portal}}")
        [row] = traffic.rows()
        assert (row["count"], row["refusals"]) == (1, 1)

    @pytest.mark.parametrize("asked", ["connection", "request"])
    def test_a_refusing_policy_lets_nothing_through(self, broker, traffic, monkeypatch, asked):
        def refuse():
            traffic.checkpoint.policy = lambda out, facts: Verdict(False, "not_today")
            def resolve(*args, **kwargs):
                raise AssertionError("looked up")
            monkeypatch.setattr(socket, "getaddrinfo", resolve)

        if asked == "connection":
            refuse()
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(3)
                conn.connect(str(broker[4].socket_path))
                conn.sendall(f"CONNECT {broker[5]} HTTP/1.1\r\n\r\n".encode())
                reply = conn.recv(4096)
            assert reply.startswith(b"HTTP/1.1 403") and b"outbound_refused" in reply
            sent = 0
        else:
            with connect(broker) as tls:
                exchange(tls, broker[5])
                refuse()
                response, _ = exchange(tls, broker[5])
            assert response.status_code == 403
            assert dict(response.headers)[b"x-istota-refused"] == b"outbound_refused"
            sent = 1
        assert len(broker[6]) == sent
        [row] = traffic.rows()
        assert (row["count"], row["refusals"]) == (sent, 1)

    def test_a_broken_checkpoint_stops_nothing(self, broker, traffic, monkeypatch):
        monkeypatch.setattr(traffic.checkpoint, "_facts", lambda out: 1 / 0)
        monkeypatch.setattr(intercept, "_typed_key", lambda header, value: 1 / 0)
        with connect(broker) as tls:
            for _ in range(2):
                assert exchange(tls, broker[5])[0].status_code == 200

    @pytest.mark.parametrize("broker_responder", [lambda request, body: _held(request)])
    def test_a_request_still_open_at_the_end_is_counted(self, broker, traffic):
        _HELD.clear()
        try:
            with connect(broker) as tls:
                tls.sendall(f"POST / HTTP/1.1\r\nHost: {broker[5]}\r\nX-Api-Key: ".encode()
                            + OTHER_KEY + b"\r\nContent-Length: 5000\r\n\r\n" + b"x" * 5000)
                assert _ARRIVED.wait(5)
                [row] = traffic.rows()
        finally:
            _HELD.set()
        assert (row["count"], row["other_keys"], row["bytes_received"]) == (1, 1, 0)
        assert row["bytes_sent"] > 5000

    def test_a_request_that_connects_as_the_proxy_stops_sends_nothing(
        self, broker, traffic, broker_log, monkeypatch,
    ):
        """Its bytes would miss the record, which is closed by then."""
        connecting, stopped = threading.Event(), threading.Event()
        connect_upstream = intercept.checked_connection

        def slow(*args, **kwargs):
            connecting.set()
            stopped.wait(5)
            return connect_upstream(*args, **kwargs)

        monkeypatch.setattr(intercept, "checked_connection", slow)
        with connect(broker) as tls:
            tls.sendall(f"GET / HTTP/1.1\r\nHost: {broker[5]}\r\n\r\n".encode())
            assert connecting.wait(5)
            [row] = traffic.rows()
            stopped.set()
            broker_log()
        assert (row["count"], row["bytes_sent"]) == (1, None)
        assert broker[6] == []


OTHER_KEY = b"somebody-elses-fixture-key"
_HELD, _ARRIVED = threading.Event(), threading.Event()


def _held(request):
    _ARRIVED.set()
    _HELD.wait(5)
    return 200, [], b""


def _basic(name, password):
    return b"Basic " + base64.b64encode(name + b":" + password)


class TestSomebodyElsesKey:
    @pytest.mark.parametrize("header,value,other", [
        (b"authorization", b"Bearer " + PLACEHOLDER, False),
        (b"authorization", _basic(b"alice", PLACEHOLDER), False),
        (b"authorization", _basic(PLACEHOLDER, b""), False),
        (b"authorization", _basic(PLACEHOLDER, PLACEHOLDER), False),
        (b"authorization", b"Bearer " + VALUE, False),
        (b"authorization", b"Token " + VALUE, False),
        (b"x-api-key", VALUE, False),
        (b"authorization", _basic(b"whoever", VALUE), False),
        (b"authorization", b"Bearer", False),
        (b"authorization", _basic(b"", b""), False),
        (b"x-request-id", OTHER_KEY, False),
        (b"authorization", b"Bearer " + OTHER_KEY, True),
        (b"authorization", b"Bearer " + VALUE + b"x", True),
        (b"private-token", OTHER_KEY, True),
        (b"x-api-key", OTHER_KEY, True),
        (b"x-auth-token", OTHER_KEY, True),
        (b"authorization", _basic(b"alice", OTHER_KEY), True),
        (b"authorization", _basic(PLACEHOLDER, OTHER_KEY), True),
        (b"authorization", _basic(OTHER_KEY, b""), True),
    ])
    def test_which_key_is_the_users_own(self, broker, traffic, broker_log, caplog, header, value, other):
        with connect(broker) as tls:
            assert exchange(tls, broker[5], header=header, value=value)[0].status_code == 200
        assert len(broker[6]) == 1, "it is sent either way"
        lines = broker_log()
        [row] = traffic.rows()
        assert row["other_keys"] == other
        said = "\n".join([*lines, caplog.text, repr(row)])
        for key in (OTHER_KEY, base64.b64encode(b"alice:" + OTHER_KEY), VALUE):
            assert key.decode() not in said

    def test_the_sites_own_header_is_looked_at(self, broker, traffic):
        secrets_store.upsert_secret(
            broker[0].db_path, "alice", "vault_entries", "second", "fixture-second-value",
            binding=parse_binding("https://" + broker[5], {"istota_headers": "x-shop-key"}, []))
        with connect(broker) as tls:
            exchange(tls, broker[5], header=b"x-shop-key", value=b"fixture-second-value")
            exchange(tls, broker[5], header=b"x-shop-key", value=OTHER_KEY)
        [row] = traffic.rows()
        assert (row["count"], row["other_keys"]) == (2, 1)

    @pytest.mark.parametrize("user,site", [("alice", "other.example"), ("bob", None)])
    def test_a_value_of_another_site_or_user_is_not_the_users_own_here(self, broker, traffic, user, site):
        secrets_store.upsert_secret(
            broker[0].db_path, user, "vault_entries", "elsewhere", "fixture-elsewhere-value",
            binding=parse_binding("https://" + (site or broker[5]), {}, []))
        with connect(broker) as tls:
            exchange(tls, broker[5], value=b"Bearer fixture-elsewhere-value")
        [row] = traffic.rows()
        assert row["other_keys"] == 1


FORGE_HOST = "forge.example.test"
FORGE_PLACEHOLDER = b"Bearer {{cred:forge.gitlab}}"
OPERATOR_TOKEN = "operator-forge-token"
ALICE = Owner("user", "alice")


@pytest.mark.parametrize("broker", [FORGE_HOST], indirect=True)
class TestAUsersOwnForge:
    """A task holds the account it started with; the token is the live one."""

    @pytest.fixture
    def forge(self, broker, monkeypatch):
        from istota import permissions
        from istota.sandbox import service_http
        monkeypatch.setattr(service_http, "_resolver", lambda: lambda name, port: [])
        config, _, authority, _, proxy, host, received = broker
        # The operator's own account is at the same server, so a fallback would work.
        config.admin_users = {"carla"}
        config.developer.enabled = True
        config.developer.gitlab_url = "https://" + host
        config.developer.gitlab_token = OPERATOR_TOKEN

        class Forge:
            def save(self, token=VALUE.decode(), url="https://" + host):
                with db.get_db(config.db_path) as conn:
                    forge_accounts.save_account(
                        conn, config, ALICE, "gitlab", {"url": url, "token": token}, actor="alice")

            def delete(self):
                with db.get_db(config.db_path) as conn:
                    assert forge_accounts.delete_account(conn, config, ALICE, "gitlab", actor="alice")

            def start(self, accounts=None):
                """A task of alice's, with the accounts she has now unless others are given."""
                with db.get_db(config.db_path) as conn:
                    task_id = db.create_task(conn, user_id="alice", prompt="test", source_type="talk",
                                             conversation_token="room-a")
                    grants.ensure_credential_grants(conn, task_id, "alice")
                if accounts is None:
                    accounts = forge_accounts.load_accounts(config, ALICE)
                proxy.broker = intercept.Broker(config, task_id, "alice", authority, forge_accounts=accounts)
                return proxy.broker

            def ask(self, tls):
                """The refusal, or what the server was sent."""
                count = len(received)
                response, _ = exchange(tls, host, value=FORGE_PLACEHOLDER)
                refused = dict(response.headers).get(b"x-istota-refused")
                if refused:
                    assert len(received) == count
                    return refused.decode()
                return dict(received[-1][0].headers)[b"authorization"].decode()

            def ask_anew(self):
                with connect(broker, sni=FORGE_HOST) as tls:
                    return self.ask(tls)

        with db.get_db(config.db_path) as conn:
            permissions.grant(conn, "user", "alice", "develop", by="carla")
            # The other credential at this server would keep it intercepted.
            conn.execute("DELETE FROM credential_grants WHERE name='portal'")
        made = Forge()
        made.config, made.received = config, received
        made.save()
        return made

    def test_the_users_token_is_sent_and_never_logged(self, broker, forge, broker_log):
        forge.start()
        assert forge.ask_anew() == "Bearer " + VALUE.decode()
        lines = broker_log()
        assert any("name=forge.gitlab" in line for line in lines)
        assert not any(VALUE.decode() in line or OPERATOR_TOKEN in line for line in lines)

    def test_the_live_token_typed_out_is_the_users_own(self, broker, forge, traffic):
        forge.start()
        traffic.start()
        forge.save(token="replacement-token")
        with connect(broker, sni=FORGE_HOST) as tls:
            assert forge.ask(tls) == "Bearer replacement-token"
            exchange(tls, broker[5], header=b"private-token", value=b"replacement-token")
            exchange(tls, broker[5], header=b"private-token", value=OPERATOR_TOKEN.encode())
        [row] = traffic.rows()
        assert (row["count"], row["other_keys"]) == (3, 1)

    def test_a_gitea_account_is_sent_for_its_own_name_alone(self, broker, forge):
        """`tea` sends its token under a scheme of its own, git sends Basic."""
        forge.delete()
        with db.get_db(forge.config.db_path) as conn:
            forge_accounts.save_account(conn, forge.config, ALICE, "gitea", {
                "url": "https://" + broker[5], "token": VALUE.decode()}, actor="alice")
        forge.start()

        def sent(value):
            response, _ = exchange(tls, broker[5], value=value)
            refused = dict(response.headers).get(b"x-istota-refused")
            return refused or dict(forge.received[-1][0].headers)[b"authorization"]

        with connect(broker, sni=FORGE_HOST) as tls:
            assert sent(b"token {{cred:forge.gitea}}") == b"token " + VALUE
            pair = base64.b64encode(b"alice:{{cred:forge.gitea}}")
            assert sent(b"Basic " + pair) == b"Basic " + base64.b64encode(b"alice:" + VALUE)
        for name in (b"forge.unknown", b"forge.gitlab"):
            with connect(broker, sni=FORGE_HOST) as tls:
                assert sent(b"token {{cred:" + name + b"}}").startswith(b"credential_")

    def test_a_replaced_token_is_used_at_once(self, broker, forge):
        forge.start()
        with connect(broker, sni=FORGE_HOST) as tls:
            assert forge.ask(tls) == "Bearer " + VALUE.decode()
            forge.save(token="replacement-token")
            assert forge.ask(tls) == "Bearer replacement-token"

    def test_a_disconnect_stops_a_running_task(self, broker, forge):
        """On a new connection too: the host has to stay the broker's, or the placeholder goes out."""
        forge.start()
        with connect(broker, sni=FORGE_HOST) as tls:
            assert forge.ask(tls) == "Bearer " + VALUE.decode()
            forge.delete()
            assert forge.ask(tls) == "credential_changed"
        assert forge.ask_anew() == "credential_changed"
        forge.save(token="replacement-token")
        assert forge.ask_anew() == "Bearer replacement-token"

    def test_another_address_is_another_account(self, forge):
        broker = forge.start()
        forge.save(url="https://moved.example")
        assert forge.ask_anew() == "credential_changed"
        assert not broker.covers("moved.example")

    def test_an_account_that_cannot_be_read_any_more_is_refused(self, forge, broker_log, caplog):
        forge.start()
        with db.get_db(forge.config.db_path) as conn:
            conn.execute("UPDATE forge_accounts SET sealed='junk'")
        assert [forge.ask_anew() for _ in range(3)] == ["credential_changed"] * 3
        assert not any(VALUE.decode() in line for line in broker_log(tunnels=3))
        # The refusal is logged each time; that the row cannot be read is said when a task starts.
        assert not [r for r in caplog.records
                    if r.name == forge_accounts.logger.name and r.levelno >= logging.WARNING]

    def test_losing_the_permission_stops_it(self, forge):
        from istota import permissions
        broker = forge.start()
        with db.get_db(forge.config.db_path) as conn:
            permissions.revoke(conn, "user", "alice", "develop")
            with pytest.raises(intercept.Refused, match="credential_not_granted"):
                intercept.forge_secret(conn, broker, "forge.gitlab")
        assert forge.ask_anew() == "credential_not_granted"

    def test_no_account_never_falls_back_to_the_operators(self, broker, forge):
        """Another credential at this server keeps the host the broker's."""
        with db.get_db(forge.config.db_path) as conn:
            grants.put_grant(conn, "alice", "portal")
        forge.config.admin_users = {"alice"}
        started = forge.start(accounts={})
        assert started.config.developer.gitlab_token == ""
        assert forge.config.developer.gitlab_token == OPERATOR_TOKEN
        assert forge.ask_anew() == "credential_changed"
        with connect(broker, sni=FORGE_HOST) as tls:
            assert exchange(tls, broker[5])[0].status_code == 200

    def test_the_token_goes_to_its_own_server_alone(self, forge):
        with db.get_db(forge.config.db_path) as conn:
            grants.put_grant(conn, "alice", "portal")
        forge.save(url="https://moved.example")
        forge.start()
        assert forge.ask_anew() == "credential_not_bound"

    def test_the_secret_is_read_on_the_callers_connection(self, forge):
        broker = forge.start()
        with db.get_db(forge.config.db_path) as conn:
            assert intercept.forge_secret(conn, broker, "forge.gitlab") == VALUE.decode()
            forge_accounts.delete_account(conn, forge.config, ALICE, "gitlab", actor="alice")
            with pytest.raises(intercept.Refused, match="credential_changed"):
                intercept.forge_secret(conn, broker, "forge.gitlab")
            conn.rollback()
            assert intercept.forge_secret(conn, broker, "forge.gitlab") == VALUE.decode()
