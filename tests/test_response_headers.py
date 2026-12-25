"""The headers every answer of the web app and the setup server carries."""

import base64
import json
import time
from pathlib import Path

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner
from starlette.responses import Response

from istota import db
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.webui.response_headers import ResponseHeaders
from istota.webui.static_dir import cache_header_statics

FRAME = "frame-ancestors 'self'"


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / "build"
    (root / "_app" / "immutable").mkdir(parents=True)
    (root / "chat").mkdir()
    for name in ("index.html", "chat/index.html"):
        (root / name).write_text("<!doctype html>")
    (root / "_app" / "immutable" / "a.js").write_text("//")
    (root / "service-worker.js").write_text("//")
    return root


def probe(bundle, **answers) -> TestClient:
    """The middleware over the bundle, and one API route per answer."""
    app = FastAPI()
    app.add_middleware(ResponseHeaders)
    for name, answer in answers.items():
        app.add_api_route(f"/istota/api/{name}", lambda answer=answer: answer)
    app.mount("/istota", cache_header_statics(bundle))
    return TestClient(app)


@pytest.mark.parametrize("path", [
    "/istota/", "/istota/chat/", "/istota/_app/immutable/a.js", "/istota/missing", "/istota/chat",
])
def test_the_bundle_carries_the_browser_policy(bundle, path):
    response = probe(bundle).get(path, follow_redirects=False)
    assert response.headers["content-security-policy"] == FRAME
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "same-origin"


def test_the_bundle_keeps_its_cache_policy_and_types(bundle):
    client = probe(bundle)
    assert client.get("/istota/").headers["cache-control"] == "no-cache"
    for path in ("/istota/_app/immutable/a.js", "/istota/service-worker.js"):
        assert "javascript" in client.get(path).headers["content-type"]
    assert "immutable" in client.get("/istota/_app/immutable/a.js").headers["cache-control"]


def test_an_answer_keeps_the_headers_it_set(bundle):
    own = {
        "Cache-Control": "private, max-age=300", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; sandbox", "X-Content-Type-Options": "nosniff",
    }
    response = probe(bundle, own=Response("x", headers=own)).get("/istota/api/own")
    for name, value in own.items():
        assert response.headers.get_list(name) == [value]


def test_an_event_stream_is_passed_on_as_it_arrives(bundle):
    stream = Response("data: x\n\n", media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
    response = probe(bundle, stream=stream).get("/istota/api/stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-type"].startswith("text/event-stream")


@pytest.mark.parametrize("media_type", [
    "text/javascript", "text/javascript; charset=utf-8", "Application/JavaScript", "application/x-javascript",
    "x/x, text/javascript", "text/javascript, */*",
])
def test_the_api_never_answers_with_a_script(bundle, media_type):
    script = Response("alert(1)", headers={"Content-Type": media_type})
    response = probe(bundle, file=script).get("/istota/api/file")
    assert response.headers.get_list("content-type") == ["application/octet-stream"]


def test_other_file_types_are_left_alone(bundle):
    response = probe(bundle, file=Response("a{}", media_type="text/css")).get("/istota/api/file")
    assert response.headers["content-type"].startswith("text/css")


def test_an_asset_varies_by_nothing_the_session_does(bundle):
    app = FastAPI()
    app.add_middleware(ResponseHeaders)

    @app.get("/istota/_app/{name}")
    def asset(name: str):
        response = Response("//", headers={"Vary": "Accept-Encoding, Cookie"})
        response.set_cookie("istota_session", "x")
        return response

    headers = TestClient(app).get("/istota/_app/a.js").headers
    assert headers["vary"] == "Accept-Encoding" and "set-cookie" not in headers


# --- the two apps ----------------------------------------------------------


@pytest.fixture
def web(tmp_path, monkeypatch):
    from istota.webui import app as mod

    path = tmp_path / "istota.db"
    db.init_db(path)
    config = Config(db_path=path, workspace_path=tmp_path / "mount", site=SiteConfig(hostname="example.com"),
                    web=WebConfig(auth=["nextcloud"]), users={"alice": UserConfig(display_name="Alice")})
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    return mod


def client_with_old_cookie(mod, monkeypatch) -> AsyncClient:
    """Signed in as Alice with a cookie old enough to be renewed."""
    now = int(time.time())
    session = {"user": {"username": "alice", "display_name": "Alice"}, "session_id": "s", "started_at": now - 7200}
    with monkeypatch.context() as patched:
        patched.setattr(TimestampSigner, "get_timestamp", lambda self: now - 7200)
        cookie = TimestampSigner(mod._session_secret).sign(base64.b64encode(json.dumps(session).encode())).decode()
    return AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com",
                       cookies={"istota_session": cookie})


async def test_an_asset_carries_no_session_cookie_and_the_api_does(web, monkeypatch):
    async with client_with_old_cookie(web, monkeypatch) as client:
        asset = await client.get("/istota/_app/immutable/none.js")
        assert "set-cookie" not in asset.headers and "cookie" not in asset.headers.get("vary", "").lower()
        api = await client.get("/istota/api/me")
        assert "istota_session=" in api.headers["set-cookie"]


async def test_the_api_is_not_stored(web, monkeypatch):
    async with client_with_old_cookie(web, monkeypatch) as client:
        for path in ("/istota/api/me", "/istota/api/settings/profile", "/istota/api/no-such-route"):
            answer = await client.get(path)
            assert answer.headers["cache-control"] == "private, no-store", path
            assert answer.headers["content-security-policy"] == FRAME, path
        refused = await client.post("/istota/api/me", content=b"x" * (2 * 1024 * 1024))
        assert refused.status_code == 413 and refused.headers["x-content-type-options"] == "nosniff"


async def test_a_users_script_file_downloads_as_bytes(web, monkeypatch, tmp_path):
    folder = Path(web._config.workspace_path) / "Users" / "alice"
    folder.mkdir(parents=True)
    for name in ("a.js", "b.mjs"):
        (folder / name).write_text("alert(1)")
    async with client_with_old_cookie(web, monkeypatch) as client:
        for name in ("a.js", "b.mjs"):
            answer = await client.get("/istota/api/chat/files", params={"path": f"/Users/alice/{name}"})
            assert answer.status_code == 200, answer.text
            assert answer.headers["content-type"] == "application/octet-stream"
            assert name in answer.headers["content-disposition"]


def test_the_setup_server_answers_with_the_same_headers(tmp_path):
    from istota.webui.setup_app import create_setup_app

    (tmp_path / "data").mkdir()
    (tmp_path / "code").write_text("ABCD-EFGH-JKLM")
    client = TestClient(create_setup_app(
        data_dir=tmp_path / "data", vm_dir=tmp_path / "vm", code_path=tmp_path / "code", local=False))
    for path in ("/istota/", "/istota/api/setup/state"):
        answer = client.get(path, follow_redirects=False)
        assert answer.headers["content-security-policy"] == FRAME
        assert answer.headers["referrer-policy"] == "same-origin"
    assert answer.headers["cache-control"] == "private, no-store"
