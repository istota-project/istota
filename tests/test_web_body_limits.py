"""How large a request body the web API takes, and which routes take a larger one."""

from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request
from starlette.routing import compile_path

from istota import db, user_profiles
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.webui import auth as web_auth
from istota.workspace import editable, quick_notes
from istota.workspace.text_files import revision
from tests.support.drift import source_of

API = "/istota/api"
ORIGIN = "https://example.com"
MIB = 1024 * 1024
CHUNK = 64 * 1024

# One JSON route from each module and part of the app.
JSON_ROUTES = (
    ("POST", f"{API}/chat/rooms"),
    ("POST", f"{API}/chat/rooms/1/messages"),
    ("PATCH", f"{API}/chat/drafts/1"),
    ("PATCH", f"{API}/admin/users/alice"),
    ("PUT", f"{API}/settings/secrets/feeds/key"),
    ("PUT", f"{API}/feeds/config"),
    ("PUT", f"{API}/briefings/blocks"),
    ("POST", f"{API}/money/work"),
    ("PUT", f"{API}/money/config/tax"),
    ("POST", f"{API}/health/stats"),
    ("POST", f"{API}/health/immunizations/bulk"),
    ("POST", f"{API}/location/places"),
    ("POST", f"{API}/garmin/connect"),
    ("POST", f"{API}/workspace/folders"),
    ("PATCH", f"{API}/groups/family"),
    ("PUT", f"{API}/settings/forge-accounts/gitlab"),
)


@pytest.fixture
def mod(db_path, tmp_path, monkeypatch):
    from istota.webui import app as mod

    workspace = tmp_path / "workspace"
    (workspace / "Users" / "alice").mkdir(parents=True)
    config = Config(
        db_path=db_path, workspace_path=workspace, temp_dir=tmp_path / "tmp",
        site=SiteConfig(hostname="example.com"), web=WebConfig(auth=["email", "nextcloud"]),
        users={"alice": UserConfig(display_name="Alice")}, admin_users={"alice"},
    )
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    oauth = MagicMock()
    oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
    monkeypatch.setattr(mod, "_oauth", oauth)
    user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
    web_auth.upsert_identity(db_path, "alice", "alice@example.com")
    return mod


@pytest.fixture
async def alice(mod):
    async with AsyncClient(transport=ASGITransport(app=mod.app), base_url=ORIGIN,
                           headers={"origin": ORIGIN}) as client:
        await client.get("/istota/callback", follow_redirects=False)
        assert client.cookies.get("istota_session")
        yield client


async def send(client, mod, method, path, body, *, declared, content_type="application/json"):
    """``body`` in chunks through raw ASGI: the status, the answer, and the bytes taken.

    ``declared`` is whether it states its length, or the length to state.
    """
    chunks = [body[i:i + CHUNK] for i in range(0, len(body), CHUNK)]
    taken, sent = 0, []

    async def receive():
        nonlocal taken
        if not chunks:
            return {"type": "http.disconnect"}
        chunk = chunks.pop(0)
        taken += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    async def answer(message):
        sent.append(message)

    headers = [(b"host", b"example.com"), (b"origin", ORIGIN.encode()),
               (b"content-type", content_type.encode()),
               (b"cookie", f"istota_session={client.cookies.get('istota_session')}".encode())]
    if declared:
        length = len(body) if declared is True else declared
        headers.append((b"content-length", str(length).encode()))
    else:
        headers.append((b"transfer-encoding", b"chunked"))
    await mod.app({
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "https", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"", "headers": headers,
        "client": ("127.0.0.1", 40000), "server": ("example.com", 443),
    }, receive, answer)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent), taken


@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("method,path", JSON_ROUTES)
async def test_a_large_json_body_is_refused(alice, mod, method, path, declared):
    body = b'{"text": "' + b"a" * (2 * MIB) + b'"}'
    status, answer, taken = await send(alice, mod, method, path, body, declared=declared)
    assert status == 413
    # No `max_bytes`, which a client shows as the route's own cap.
    assert json.loads(answer) == {"error": "The request is too large.", "code": "too_large"}
    assert taken <= (0 if declared else mod.API_BODY_LIMIT + CHUNK)


async def test_a_multipart_content_type_does_not_lift_the_limit(alice, mod):
    body = b"[" + b"[]," * MIB + b"[]]"
    status, _, taken = await send(alice, mod, "POST", f"{API}/chat/rooms", body, declared=True,
                                  content_type="multipart/form-data; boundary=x")
    assert (status, taken) == (413, 0)


@pytest.mark.parametrize("declared", [True, False])
async def test_a_body_at_the_limit_reaches_its_route_whole(alice, mod, declared):
    start, end = b'{"padding": "', b'", "name": "Last field"}'
    body = start + b"a" * (mod.API_BODY_LIMIT - len(start) - len(end)) + end
    status, answer, taken = await send(alice, mod, "POST", f"{API}/chat/rooms", body, declared=declared)
    assert taken == len(body)
    assert status == 200, answer
    assert json.loads(answer)["name"] == "Last field"


async def test_a_device_token_is_matched_on_the_path_the_router_reads(mod, monkeypatch):
    """The `Host` header is part of `request.url` and decides no route."""
    async def no_session(request):
        return False

    monkeypatch.setattr(mod, "_stream_authorized", no_session)
    monkeypatch.setattr(mod, "_authenticate_device", lambda presented: {"username": "alice"})

    def request(path, host):
        return Request({
            "type": "http", "method": "POST", "scheme": "https", "path": path,
            "query_string": b"", "server": ("example.com", 443),
            "headers": [(b"host", host.encode()), (b"authorization", b"Bearer example-token")],
        })

    notes = f"{API}/workspace/notes"
    assert await mod._body_request_authorized(request(notes, "example.com"))
    assert await mod._body_request_authorized(request(notes, "example.com/other"))
    assert not await mod._body_request_authorized(request(f"{API}/chat/rooms", "example.com"))


# --- the routes with a larger body ------------------------------------------


UPLOAD_READERS = ("read_bounded_upload(", "_read_upload(", "_store_avatar_upload(",
                  "_import_credentials(", "_voice_upload_parts(", "_CappedMultipartParser(")
JSON_ROUTES_WITH_A_LARGE_BODY = {
    ("POST", f"{API}/admin/config/restore/preview"),
    ("POST", f"{API}/admin/config/restore/requests"),
    ("POST", f"{API}/briefings/preview"),
    ("POST", f"{API}/workspace/notes"),
    ("PUT", f"{API}/workspace/notes"),
    ("PUT", f"{API}/workspace/files"),
    ("PUT", f"{API}/workspace/config-files/{{name:path}}"),
    ("PUT", f"{API}/groups/{{group_id}}/memory"),
}


def _filled(template, name):
    return template.replace("{name:path}", name).replace("{group_id}", "family")


def _routes(mod):
    from fastapi.routing import APIRoute

    return {(method, route.path): route.endpoint for route in mod.app.routes
            if isinstance(route, APIRoute) for method in route.methods}


def test_every_upload_route_is_a_large_body_route(mod):
    uploads = {key for key, endpoint in _routes(mod).items() if key[1].startswith(f"{API}/")
               and any(reader in source_of(endpoint) for reader in UPLOAD_READERS)}
    assert mod.LARGE_BODY_ROUTES == uploads | JSON_ROUTES_WITH_A_LARGE_BODY


def test_the_exception_covers_no_other_route(mod):
    """A path the guard lets by is one the router gives to a listed route."""
    for method, template in mod.LARGE_BODY_ROUTES:
        path = _filled(template, "skills/browse")
        assert mod._reads_large_body({"method": method, "path": path})
        assert compile_path(template)[0].match(path)
        assert not mod._reads_large_body({"method": "PATCH", "path": path})


@pytest.mark.parametrize("method,template", sorted(JSON_ROUTES_WITH_A_LARGE_BODY))
async def test_a_large_body_route_has_a_limit_of_its_own(alice, mod, method, template):
    body = b'{"text": "' + b"a" * MIB + b'"}'
    status, _, taken = await send(alice, mod, method, _filled(template, "USER.md"), body, declared=100 * MIB)
    assert (status, taken) == (413, 0)


def _largest_text(size):
    """Text whose JSON is six times its own length."""
    return "\x01" * size


async def test_the_largest_text_file_saves(alice, mod):
    file = mod._config.workspace_root("alice") / "big.txt"
    file.write_text("x\n")
    content = "\n" * editable.MAX_BYTES
    response = await alice.put(f"{API}/workspace/files", json={
        "place": "home", "path": "", "name": "big.txt", "content": content, "revision": revision("x\n")})
    assert len(response.request.content) > 2 * MIB
    assert response.status_code == 200, response.text
    assert file.read_text() == content


async def test_a_large_config_file_saves(alice, mod):
    content = "- a line\n" * (7 * MIB // 9)
    loaded = await alice.get(f"{API}/workspace/config-files/USER.md")
    response = await alice.put(f"{API}/workspace/config-files/USER.md", json={
        "content": content, "revision": loaded.json()["revision"]})
    assert len(response.request.content) > 7 * MIB
    assert response.status_code == 200, response.text


async def test_a_large_group_notebook_saves(alice, mod):
    from istota import storage
    from istota.groups import service

    with db.get_db(mod._config.db_path) as conn:
        service.create_group(conn, mod._config, "family", actor_id="alice", expected_revision=0,
                             owners=["alice"], display_name="Family", is_operator=True)
    storage.ensure_group_directories(mod._config, "family")
    loaded = await alice.get(f"{API}/groups/family/memory")
    response = await alice.put(f"{API}/groups/family/memory", json={
        "content": "- a line\n" * (2 * MIB // 9), "revision": loaded.json()["revision"]})
    assert len(response.request.content) > 2 * MIB
    assert response.status_code == 200, response.text


async def test_the_largest_quick_note_saves_and_saves_again(alice, mod):
    user_profiles.update_profile(mod._config.db_path, "alice", quick_notes_folder="Notes")
    content = _largest_text(quick_notes.QUICK_NOTE_MAX_BYTES)
    created = await alice.post(f"{API}/workspace/notes", json={"content": content})
    assert len(created.request.content) > mod.API_BODY_LIMIT
    assert created.status_code == 201, created.text
    again = await alice.put(f"{API}/workspace/notes", json={
        "path": created.json()["path"], "revision": created.json()["revision"],
        "content": _largest_text(quick_notes.QUICK_NOTE_MAX_BYTES - 1) + "a"})
    assert len(again.request.content) > mod.API_BODY_LIMIT
    assert again.status_code == 200, again.text


async def test_a_large_briefing_previews(alice, mod):
    blocks = [{"block_id": i, "kind": "news", "title": f"Block {i}", "body_md": "word " * 12000,
               "source_status": "complete", "presentation": {}} for i in range(25)]
    response = await alice.post(f"{API}/briefings/preview", json={"document": {
        "version": 1, "title": "Morning", "blocks": blocks}})
    assert len(response.request.content) > mod.API_BODY_LIMIT
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("route", ["preview", "requests"])
async def test_a_large_configuration_backup_is_read(alice, mod, monkeypatch, route):
    monkeypatch.setattr(mod, "_config_restore_window", mod.SlidingWindow(600, 10))
    monkeypatch.setattr(mod, "_require_config_applier", lambda: None)
    read = []
    decode = mod._read_restore_input

    def recorded(body):
        read.append(decode(body))
        return read[-1]

    monkeypatch.setattr(mod, "_read_restore_input", recorded)
    body = {"format": "kdbx", "file": base64.b64encode(b"x" * (4 * MIB)).decode(),
            "password": "example passphrase", "base_digest": "0" * 64,
            "restore_config": True, "selected": []}
    if route == "requests":
        body |= {"input_digest": "0" * 64, "preview_digest": "0" * 64, "confirm": [], "step_up": "proof"}
    response = await alice.post(f"{API}/admin/config/restore/{route}", json=body)
    assert len(response.request.content) > 5 * MIB
    assert [len(inp.data) for inp in read] == [4 * MIB]
    # This install has no config.toml to restore over.
    assert response.status_code == 409, response.text


# --- chat attachments --------------------------------------------------------


def _multipart(payload, name="a.txt"):
    return (b'--x\r\nContent-Disposition: form-data; name="file"; filename="' + name.encode()
            + b'"\r\nContent-Type: text/plain\r\n\r\n' + payload + b"\r\n--x--\r\n")


async def test_an_oversized_attachment_is_refused_unread(alice, mod):
    mod._config.web.chat.max_attachment_mb = 2
    status, answer, taken = await send(
        alice, mod, "POST", f"{API}/chat/attachments", _multipart(b"a" * (4 * MIB)), declared=True,
        content_type="multipart/form-data; boundary=x")
    assert status == 413
    assert json.loads(answer) == {"error": "file exceeds 2 MB"}
    assert taken == 0


async def test_an_attachment_at_the_cap_is_stored(alice, mod):
    mod._config.web.chat.max_attachment_mb = 2
    response = await alice.post(f"{API}/chat/attachments",
                                files={"file": ("a.txt", b"a" * (2 * MIB), "text/plain")})
    assert response.status_code == 200, response.text
    assert response.json()["size"] == 2 * MIB
