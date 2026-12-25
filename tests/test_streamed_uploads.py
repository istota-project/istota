"""An upload that reaches the app while its client is still sending it.

The stack's nginx passes a large body on as it arrives, so a client that stops
halfway is a disconnect inside the route, and a body whose client declared no
length arrives chunked.
"""

from __future__ import annotations

import asyncio
import socket

import pytest
import uvicorn

from istota.webui import request_guards
from istota.webui.request_guards import BodyError, DrainRefusedBody, read_bounded_body, read_bounded_upload
from tests.test_web_app_avatars import (  # noqa: F401 - fixtures
    ORIGIN, _login, app, client, config, db_path,
)

HEAD = (b'--b\r\nContent-Disposition: form-data; name="place"\r\n\r\nhome\r\n'
        b'--b\r\nContent-Disposition: form-data; name="file"; filename="note.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\n")
TAIL = b"\r\n--b--\r\n"
MULTIPART = "multipart/form-data; boundary=b"


async def _post(asgi, path, cookie, chunks, *, complete):
    """POST ``chunks``, then end the body or drop the connection."""
    pending = list(chunks)
    sent = []

    async def receive():
        if pending:
            return {"type": "http.request", "body": pending.pop(0), "more_body": bool(pending) or not complete}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    headers = {"host": "example.com", "origin": ORIGIN["origin"], "content-type": MULTIPART,
               "transfer-encoding": "chunked", "cookie": cookie}
    await asgi({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 40000), "server": ("example.com", 443),
    }, receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


@pytest.mark.parametrize("path", ["/istota/api/workspace/upload", "/istota/api/chat/attachments",
                                  "/istota/api/chat/voice"])
async def test_an_upload_cut_off_halfway_is_an_answer_and_not_a_traceback(app, client, config, path):  # noqa: F811
    await _login(client)
    cookie = f"istota_session={client.cookies.get('istota_session')}"

    assert await _post(app, path, cookie, [HEAD, b"half"], complete=False) == 400

    stored = [p for p in config.workspace_path.rglob("*") if p.is_file()]
    assert stored == []


async def test_a_chunked_upload_is_stored(app, client, config):  # noqa: F811
    await _login(client)
    (config.workspace_path / "Users/alice").mkdir(parents=True, exist_ok=True)
    cookie = f"istota_session={client.cookies.get('istota_session')}"

    status = await _post(app, "/istota/api/workspace/upload", cookie, [HEAD, b"hello", TAIL], complete=True)

    assert status == 200
    assert (config.workspace_path / "Users/alice/note.txt").read_bytes() == b"hello"


class _Chunked:
    headers = {"transfer-encoding": "chunked", "content-type": MULTIPART}

    def __init__(self, *chunks):
        self.chunks = list(chunks)

    async def stream(self):
        while self.chunks:
            yield self.chunks.pop(0)


async def test_a_chunked_body_is_read_up_to_the_limit_and_no_further():
    assert await read_bounded_body(_Chunked(b"1234", b"5678"), 8) == b"12345678"

    request = _Chunked(b"1234", b"5678", b"9", b"unread")
    with pytest.raises(BodyError) as refused:
        await read_bounded_body(request, 8)
    assert refused.value.status == 413
    assert request.chunks == [b"unread"]


async def test_a_chunked_upload_over_the_cap_gets_the_routes_own_words():
    big = b"x" * (200 * 1024)
    with pytest.raises(BodyError) as refused:
        await read_bounded_upload(_Chunked(HEAD, big, TAIL), 1024, too_large="over the cap")
    assert (refused.value.status, refused.value.message) == (413, "over the cap")


async def test_a_request_with_no_body_at_all_is_still_refused():
    request = _Chunked()
    request.headers = {}
    with pytest.raises(BodyError, match="declare its length"):
        await read_bounded_body(request, 8)


# --- an answer sent before the body is in ------------------------------------


async def _refuse(scope, receive, send):
    await send({"type": "http.response.start", "status": 401, "headers": [(b"content-length", b"4")]})
    await send({"type": "http.response.body", "body": b"nope"})


def _push(port: int, size: int) -> bytes:
    """Write the whole body before reading, as nginx does while its client sends."""
    with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
        sock.sendall(f"POST / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n"
                     f"Content-Length: {size}\r\n\r\n".encode())
        for _ in range(size // 65536):
            sock.sendall(b"x" * 65536)
        answer = b""
        while chunk := sock.recv(65536):
            answer += chunk
        return answer


async def test_a_sender_still_writing_gets_the_refusal():
    server = uvicorn.Server(uvicorn.Config(
        DrainRefusedBody(_refuse), host="127.0.0.1", port=0, log_level="critical", lifespan="off"))
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        # Without the middleware the write itself fails: EPIPE or a reset.
        answer = await asyncio.to_thread(_push, port, 32 * 1024 * 1024)
    finally:
        server.should_exit = True
        await serving
    assert answer.startswith(b"HTTP/1.1 401 ") and answer.endswith(b"nope")


async def test_a_sender_that_stops_is_let_go(monkeypatch):
    monkeypatch.setattr(request_guards, "_DRAIN_SECONDS", 0.05)
    sent = []

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    await asyncio.wait_for(DrainRefusedBody(_refuse)({"type": "http", "method": "POST"}, receive, send), 5)
    assert [m.get("more_body") for m in sent[1:]] == [True, False]
