"""Workspace router over a real database and filesystem."""
import errno
import sqlite3
import time

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from istota import db
from istota.config import Config
from istota.webui import workspace_routes
from istota.webui.router_stubs import require_auth


@pytest.fixture
def config(tmp_path):
    config = Config(db_path=tmp_path / "istota.db", workspace_path=tmp_path / "workspace")
    db.init_db(config.db_path)
    (config.workspace_path / "Users/alice/notes").mkdir(parents=True)
    (config.workspace_path / "Users/alice/notes/plan.md").write_text("plan")
    return config


@pytest.fixture
def app(config):
    app = FastAPI()
    app.state.istota_config = config
    app.include_router(workspace_routes.router, prefix="/workspace")
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    return app


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.com") as client:
        yield client


async def test_places_and_normalized_listing(client):
    response = await client.get("/workspace/places")
    assert response.status_code == 200
    data = response.json()
    home = next(p for p in data["places"] if p["id"] == "home")
    assert home["view_root"] == "/Users/alice"
    assert home["reach"]["private"] == "rw"
    assert "root" not in home
    assert "Files are stored in a local folder." in data["notes"]
    response = await client.get("/workspace/list", params={"place": "home", "path": "/notes//"})
    assert response.status_code == 200
    data = response.json()
    assert data["place"] == "home" and data["path"] == "notes"
    assert data["entries"][0]["name"] == "plan.md"
    assert data["entries"][0]["size"] == 4
    assert not data["truncated"] and data["skipped_names"] == 0


async def test_local_workspace_has_no_talk_attachments_place(client, config):
    """ISSUE-725: a local workspace keeps Talk attachments in each room's
    `Channels/<token>/media/`, so there is no `Talk/` folder to offer."""
    config.nextcloud.url = "https://cloud.example.com"
    response = await client.get("/workspace/places")
    assert "talk" not in [p["id"] for p in response.json()["places"]]


async def test_nextcloud_workspace_has_no_talk_place(client, config):
    config.nextcloud.url = "https://cloud.example.com"
    config.workspace_mount_path = config.workspace_path
    response = await client.get("/workspace/places")
    assert [p for p in response.json()["places"] if p["id"] == "talk"] == []
    response = await client.get("/workspace/list", params={"place": "talk", "path": ""})
    assert response.status_code == 404


async def test_an_accepted_share_is_a_browsable_place_with_no_root(client, config):
    from istota.sharing import sources
    with db.get_db(config.db_path) as conn:
        source_id = sources.create_source(
            conn, user_id="alice", kind="ocm_share", state="pending",
            remote_host="cloud.example.org", remote_key="cloud.example.org|41", access="read",
            extras={"name": "Taxes 2026", "webdav": "https://cloud.example.org/public.php/webdav/"},
        )
        sources.set_state(conn, source_id, "alice", "active")
        conn.commit()
    response = await client.get("/workspace/places")
    share = next(p for p in response.json()["places"] if p["id"] == f"share:{source_id}")
    assert share["kind"] == "share" and share["label"] == "Taxes 2026"
    assert share["browsable"] is True and share["view_root"] is None
    assert share["remote"] == {"host": "cloud.example.org", "access": "read", "kind": None}
    assert share["reach"]["restricted"] == "none"
    assert "webdav" not in response.text


@pytest.mark.parametrize("place,path", [("unknown", ""), ("talk", ""), ("home", "../bob"), ("home", "notes/../"), ("home", "bad\0name")])
async def test_refused_list(client, place, path):
    response = await client.get("/workspace/list", params={"place": place, "path": path})
    assert response.status_code == 404
    assert "error" in response.json()


async def test_membership_is_live(client, config):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "bob", "Shared")
        db.add_room_member(conn, room.token, "alice")
    (config.workspace_path / "Channels" / room.token).mkdir(parents=True)
    params = {"place": f"room:{room.token}"}
    assert (await client.get("/workspace/list", params=params)).status_code == 200
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM room_members WHERE room_token = ? AND user_id = ?", (room.token, "alice"))
    assert (await client.get("/workspace/list", params=params)).status_code == 404


@pytest.mark.parametrize("path", ["/workspace/places", "/workspace/list?place=home", "/workspace/scripts"])
async def test_auth_required(client, app, path):
    app.dependency_overrides.clear()
    assert (await client.get(path)).status_code == 401


@pytest.mark.parametrize("error,status", [(errno.ENOENT, 404), (errno.ENOTDIR, 404), (errno.ELOOP, 404), (errno.EEXIST, 409), (errno.ENOSPC, 507), (errno.EDQUOT, 507), (errno.EACCES, 500)])
async def test_listing_error_mapping_without_path_in_log(client, monkeypatch, caplog, error, status):
    def fail(*args, **kwargs):
        raise OSError(error, "sensitive-name")
    monkeypatch.setattr(workspace_routes, "list_dir", fail)
    response = await client.get("/workspace/list", params={"place": "home", "path": "sensitive-name"})
    assert response.status_code == status
    assert "error" in response.json()
    assert "home" in caplog.text and str(error) in caplog.text
    assert "sensitive-name" not in caplog.text and "sensitive-name" not in response.text


async def test_upload_and_folder_routes(client, config):
    response = await client.post("/workspace/folders", json={"place": "home", "path": "/notes/", "name": "Drafts"})
    assert response.status_code == 200
    assert response.json() == {"path": "notes/Drafts"}
    for name in ["draft.bin", "draft (2).bin"]:
        response = await client.post("/workspace/upload", data={"place": "home", "path": "notes/Drafts"}, files={"file": ("draft.bin", b"hello")})
        assert response.status_code == 200
        assert response.json() == {"name": name, "path": f"notes/Drafts/{name}", "size": 5}
        assert (config.workspace_path / "Users/alice/notes/Drafts" / name).read_bytes() == b"hello"


async def test_upload_stops_body_at_cap(client, config):
    config.web.workspace.max_upload_mb = 1
    async def body():
        yield b'--test\r\nContent-Disposition: form-data; name="place"\r\n\r\nhome\r\n--test\r\nContent-Disposition: form-data; name="file"; filename="big.bin"\r\nContent-Type: application/octet-stream\r\n\r\n'
        yield b"x" * (1024 * 1024)
        yield b"x" * 1024
        pytest.fail("route consumed the rest of an oversized body")
    response = await client.post("/workspace/upload", content=body(), headers={"content-type": "multipart/form-data; boundary=test"})
    assert response.status_code == 413
    assert response.json() == {"error": "file exceeds 1 MB"}
    assert not (config.workspace_path / "Users/alice/big.bin").exists()


@pytest.mark.parametrize("place", ["talk", "room:sample", "linked:1", "unknown"])
async def test_writes_only_accept_writable_places(client, place):
    assert (await client.post("/workspace/folders", json={"place": place, "path": "", "name": "Drafts"})).status_code == 404
    assert (await client.post("/workspace/upload", data={"place": place, "path": ""}, files={"file": ("note.txt", b"x")})).status_code == 404
    assert (await client.delete("/workspace/files", params={"place": place, "path": "", "name": "notes"})).status_code == 404


async def test_a_listed_room_place_refuses_writes(client, config):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "Shared")
    root = config.workspace_path / "Channels" / room.token
    root.mkdir(parents=True)
    (root / "keep.txt").write_text("keep")
    for response in await _write_all(client, f"room:{room.token}"):
        assert response.status_code == 404
        assert response.json() == {"error": "Place not found."}
    assert [p.name for p in root.iterdir()] == ["keep.txt"]


async def test_writes_require_origin(client, app):
    from fastapi import HTTPException
    from istota.webui.router_stubs import verify_origin
    def refuse():
        raise HTTPException(403, "cross-origin request")
    app.dependency_overrides[verify_origin] = refuse
    assert (await client.post("/workspace/folders", json={"place": "home", "path": "", "name": "Drafts"})).status_code == 403
    assert (await client.post("/workspace/upload", files={"file": ("note.txt", b"x")})).status_code == 403


async def test_an_upload_with_no_room_to_spool_is_a_503(client, monkeypatch):
    from istota.webui import workspace_routes

    async def full(self):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(workspace_routes._CappedMultipartParser, "parse", full)
    response = await client.post("/workspace/upload", data={"place": "home"}, files={"file": ("note.txt", b"x")})
    assert response.status_code == 503
    assert "room" in response.json()["error"]


@pytest.mark.parametrize("headers,body", [({}, b""), ({"content-type": "text/plain"}, b"no"), ({"content-type": "multipart/form-data; boundary=bad"}, b"malformed")])
async def test_invalid_upload_is_not_a_server_error(client, headers, body):
    response = await client.post("/workspace/upload", content=body, headers=headers)
    assert response.status_code == 422


async def test_workspace_write_auth_required(client, app):
    app.dependency_overrides.clear()
    assert (await client.post("/workspace/upload")).status_code == 401
    assert (await client.post("/workspace/folders", json={})).status_code == 401


def test_workspace_upload_config_and_nginx_cap(tmp_path):
    import re
    from pathlib import Path
    from istota.config import load_config
    path = tmp_path / "config.toml"
    path.write_text("[web.workspace]\nmax_upload_mb = 7\n")
    assert load_config(path).web.workspace.max_upload_mb == 7
    compose = (Path(__file__).resolve().parents[1] / "docker/docker-compose.yml").read_text()
    nginx_mb = int(re.search(r"NGINX_CLIENT_MAX_BODY_SIZE:-([0-9]+)M", compose).group(1))
    assert nginx_mb >= Config().web.workspace.max_upload_mb


@pytest.mark.parametrize("error", [errno.ENOTCONN, errno.EIO])
@pytest.mark.parametrize("operation", ["list", "upload", "folder"])
async def test_nextcloud_dropped_mount(client, config, monkeypatch, caplog, error, operation):
    import os
    config.nextcloud.url = "https://cloud.example.com"
    config.workspace_mount_path = config.workspace_path
    root = config.workspace_root("alice")
    real_open = os.open

    def disconnected(path, flags, *args, **kwargs):
        if path == root:
            raise OSError(error, "sensitive-name")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", disconnected)
    if operation == "list":
        response = await client.get("/workspace/list", params={"place": "home"})
    elif operation == "upload":
        response = await client.post("/workspace/upload", data={"place": "home"}, files={"file": ("note.txt", b"hello")})
    else:
        response = await client.post("/workspace/folders", json={"place": "home", "path": "", "name": "Drafts"})
    assert response.status_code == 503
    assert response.json() == {"error": "Your Nextcloud folder is not reachable right now."}
    assert "sensitive-name" not in caplog.text
    assert "home" in caplog.text and str(error) in caplog.text


async def test_nextcloud_share_markers_and_recipient_urls(client, config):
    from unittest.mock import patch
    from tests.test_nextcloud_http import _ocs_response

    config.nextcloud.url = "https://cloud.example.com/"
    config.workspace_mount_path = config.workspace_path
    config.nextcloud.username = "istota"
    config.nextcloud.app_password = "example-password"
    config.nextcloud.dav_prefix = "Shared Files"
    directory = config.workspace_root("alice") / "notes"
    for name in ("group.md", "public.md", "other.md", "private.md"):
        (directory / name).write_text("notes")
    rows = [
        {"path": "/Shared Files/Users/alice/notes/plan.md", "share_type": 0, "share_with": "alice", "file_target": "/Shared & notes/plan.md"},
        {"path": "/Shared Files/Users/alice/notes/plan.md", "share_type": 0, "share_with": "bob", "file_target": "/Bob/plan.md"},
        {"path": "/Shared Files/Users/alice/notes/group.md", "share_type": 1, "share_with": "alice", "file_target": "/Team/group.md"},
        {"path": "/Shared Files/Users/alice/notes/public.md", "share_type": 3, "file_target": "/Public/public.md"},
        {"path": "/Shared Files/Users/alice/notes/other.md", "share_type": 0, "share_with": "bob", "file_target": "/Bob/other.md"},
        {"path": "/Shared Files/Users/bob/notes/private.md", "share_type": 0, "share_with": "alice", "file_target": "/Wrong/private.md"},
    ]
    for row in rows:
        row["uid_owner"] = "istota"
    with patch("istota.nextcloud._http.httpx.get", return_value=_ocs_response(rows)) as get:
        response = await client.get("/workspace/list", params={"place": "home", "path": "notes"})
    assert response.status_code == 200
    entries = {entry["name"]: entry for entry in response.json()["entries"]}
    assert entries["plan.md"]["share"] == {"kind": "user", "count": 2}
    assert entries["plan.md"]["nextcloud_url"] == "https://cloud.example.com/apps/files/files?dir=%2FShared+%26+notes"
    for name, kind in (("group.md", "group"), ("public.md", "link"), ("other.md", "user")):
        assert entries[name]["share"] == {"kind": kind, "count": 1}
        assert entries[name]["nextcloud_url"] is None
    assert entries["private.md"]["share"] is None
    get.assert_called_once()
    assert get.call_args.kwargs["params"] == {"path": "/Shared Files/Users/alice/notes", "subfiles": "true"}
    assert get.call_args.kwargs["timeout"] == 5
    assert get.call_args.kwargs["auth"] == ("istota", "example-password")


async def test_nextcloud_share_failure_is_a_note(client, config, caplog):
    from unittest.mock import patch
    from httpx import ReadTimeout
    config.nextcloud.url = "https://cloud.example.com"
    config.workspace_mount_path = config.workspace_path
    config.nextcloud.username = "istota"
    config.nextcloud.app_password = "example-password"
    with patch("istota.nextcloud._http.httpx.get", side_effect=ReadTimeout("sensitive-name")) as get:
        response = await client.get("/workspace/list", params={"place": "home", "path": "notes"})
    assert response.status_code == 200
    assert response.json()["entries"][0]["name"] == "plan.md"
    assert response.json()["notes"] == ["Nextcloud share state is unavailable."]
    assert get.call_args.kwargs["timeout"] == 5
    assert "Nextcloud share state" in caplog.text
    assert "sensitive-name" not in caplog.text


async def test_local_listing_does_not_fetch_share_state(client):
    from unittest.mock import patch
    with patch("istota.nextcloud.shares.list_shares") as shares:
        response = await client.get("/workspace/list", params={"place": "home"})
    assert response.status_code == 200
    shares.assert_not_called()


async def test_local_workspace_with_nextcloud_has_no_share_state(client, config):
    from unittest.mock import patch
    config.nextcloud.url = "https://cloud.example.com"
    with patch("istota.nextcloud.shares.list_shares") as shares:
        response = await client.get("/workspace/list", params={"place": "home", "path": "notes"})
    assert response.status_code == 200
    shares.assert_not_called()
    assert "share" not in response.json()["entries"][0]
    assert "nextcloud_url" not in response.json()["entries"][0]


async def test_drive_not_granted(client, config):
    config.google_workspace.enabled = True
    response = await client.get("/workspace/drive/list")
    assert response.status_code == 409
    assert response.json() == {"error": "drive_not_granted"}


async def test_drive_off_the_ceiling_reads_as_not_granted(client, config, monkeypatch):
    # ISSUE-1207: a grant the operator's ceiling no longer covers is no grant here,
    # rather than a token Google would refuse.
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config.google_workspace.enabled = True
    config.google_workspace.scopes = ["https://www.googleapis.com/auth/calendar.readonly"]
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "alice-token", "refresh", "2099-01-01T00:00:00",
                               '["https://www.googleapis.com/auth/drive.readonly"]')
    response = await client.get("/workspace/drive/list")
    assert response.status_code == 409
    assert response.json() == {"error": "drive_not_granted"}


@pytest.mark.parametrize("grant", ["off", "readonly", "full"])
@pytest.mark.parametrize("route", ["list", "parent"])
async def test_drive_route_uses_stored_grant_and_user(client, config, monkeypatch, grant, route):
    import httpx
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config.google_workspace.enabled = True
    # The operator offers full Drive, so a full grant is inside the ceiling (ISSUE-1207).
    config.google_workspace.scopes = ["https://www.googleapis.com/auth/drive"]
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    scopes = "[]" if grant == "off" else '["https://www.googleapis.com/auth/drive' + ('.readonly' if grant == 'readonly' else '') + '"]'
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "alice-token", "refresh", future, scopes)
        db.upsert_google_token(conn, "bob", "bob-token", "refresh", future, '["https://www.googleapis.com/auth/drive"]')
    requests = []
    def handle(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer alice-token"
        return httpx.Response(200, json={"files": [{"id": "file_123456", "name": "Plan", "mimeType": "application/pdf"}], "nextPageToken": "next", "parents": ["folder_12345"]})
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs))
    response = await client.get(f"/workspace/drive/{route}", params={"folder": "shared", "file_id": "file_123456"})
    if grant == "off":
        assert response.status_code == 409 and not requests
    else:
        assert response.status_code == 200 and len(requests) == 1
        if route == "list":
            assert response.json()["next_page_token"] == "next"
            assert response.json()["items"][0]["name"] == "Plan"
        else:
            assert response.json() == {"folder": "folder_12345"}
    requests.clear()
    assert (await client.get(f"/workspace/drive/{route}", params={"folder": "bad'id", "file_id": "bad'id"})).status_code == 400
    assert not requests


async def test_drive_auth_required(client, app):
    app.dependency_overrides.clear()
    assert (await client.get("/workspace/drive/list")).status_code == 401
    assert (await client.get("/workspace/drive/parent", params={"file_id": "file_123456"})).status_code == 401


async def test_drive_failed_refresh_returns_reconnect(client, config, monkeypatch):
    import httpx
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config.google_workspace.enabled = True
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "refresh", "expired", '["https://www.googleapis.com/auth/drive.readonly"]')
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(401, json={"error": "invalid_grant"}))
    response = await client.get("/workspace/drive/list")
    assert response.status_code == 502
    assert response.json() == {"error": "Google rejected the stored credential. Reconnect in Settings."}


async def test_linked_file_place_lists_only_its_authorized_file(client, config):
    folder = config.workspace_path / "linked"
    folder.mkdir()
    (folder / "report.txt").write_text("report")
    (folder / "private.txt").write_text("private")
    with db.get_db(config.db_path) as conn:
        db.add_user_resource(conn, "alice", "shared_file", "linked/report.txt", permissions="read")
    places = (await client.get("/workspace/places")).json()["places"]
    place = next(p for p in places if p["kind"] == "linked")
    response = await client.get("/workspace/list", params={"place": place["id"]})
    assert response.status_code == 200
    entries = response.json()["entries"]
    assert len(entries) == 1
    assert entries[0]["name"] == "report.txt"
    assert entries[0]["size"] == 6
    assert entries[0]["view_path"] == "/linked/report.txt"
    for path in ("report.txt", "../private.txt", "child"):
        response = await client.get("/workspace/list", params={"place": place["id"], "path": path})
        assert response.status_code == 404


# --- config files (local-workspace stage 7) ---------------------------------

def _config_dir(config, user="alice"):
    return config.workspace_path / "Users" / user / config.bot_dir_name / "config"


def _rev(content=""):
    from istota.workspace import text_files
    return text_files.revision(content)


async def test_config_files_list_offers_the_four_files_and_the_users_skills(client, config):
    _config_dir(config).mkdir(parents=True)
    (_config_dir(config) / "USER.md").write_text("I prefer short answers.\n")
    response = await client.get("/workspace/config-files")
    assert response.status_code == 200
    rows = {row["name"]: row for row in response.json()["files"]}
    assert list(rows)[:4] == ["USER.md", "CRON.md", "TASKS.md", "HEARTBEAT.md"]
    assert rows["USER.md"] == {"name": "USER.md", "kind": "config", "exists": True, "size": 24, "editable": True, "view_path": f"/Users/alice/{config.bot_dir_name}/config/USER.md"}
    assert rows["CRON.md"]["exists"] is False and rows["CRON.md"]["size"] is None
    assert rows["skills/notes"]["kind"] == "skill"
    assert rows["skills/notes"]["exists"] is False
    assert rows["skills/notes"]["view_path"] == f"/Users/alice/{config.bot_dir_name}/config/skills/notes.md"
    assert "skills/sensitive_actions" not in rows
    assert "skills/untrusted_input" not in rows


async def test_config_files_list_hides_admin_skills_from_a_member(client, config):
    config.admin_users = {"root"}
    names = {row["name"] for row in (await client.get("/workspace/config-files")).json()["files"]}
    assert "skills/notes" in names
    assert "skills/tasks" not in names


async def test_config_file_get_missing_and_present(client, config):
    response = await client.get("/workspace/config-files/CRON.md")
    assert response.status_code == 200
    assert response.json() == {"content": "", "revision": _rev(), "exists": False}
    _config_dir(config).mkdir(parents=True)
    (_config_dir(config) / "TASKS.md").write_text("- [ ] call the dentist\n")
    response = await client.get("/workspace/config-files/TASKS.md")
    assert response.json()["content"] == "- [ ] call the dentist\n"
    assert response.json()["revision"] == _rev("- [ ] call the dentist\n")


async def test_config_file_save_and_conflict(client, config):
    response = await client.put("/workspace/config-files/USER.md", json={"content": "Be brief.\n", "revision": _rev()})
    assert response.status_code == 200
    assert response.json() == {"revision": _rev("Be brief.\n")}
    assert (_config_dir(config) / "USER.md").read_text() == "Be brief.\n"
    response = await client.put("/workspace/config-files/USER.md", json={"content": "stale\n", "revision": _rev()})
    assert response.status_code == 409
    assert response.json()["code"] == "conflict"
    assert (_config_dir(config) / "USER.md").read_text() == "Be brief.\n"


async def test_cron_save_reports_next_sync_and_refuses_what_the_loader_refuses(client, config):
    good = '```toml\n[[jobs]]\nname = "a"\ncron = "0 9 * * *"\nprompt = "hi"\n```\n'
    response = await client.put("/workspace/config-files/CRON.md", json={"content": good, "revision": _rev()})
    assert response.status_code == 200
    assert response.json() == {"revision": _rev(good), "applies": "next_sync"}
    bad = '```toml\n[[jobs]]\nname = "a\n```\n'
    response = await client.put("/workspace/config-files/CRON.md", json={"content": bad, "revision": _rev(good)})
    assert response.status_code == 422
    assert response.json()["code"] == "invalid"
    assert response.json()["errors"][0].startswith("TOML error:")
    assert (_config_dir(config) / "CRON.md").read_text() == good


async def test_cron_command_job_is_refused_for_a_member(client, config):
    config.admin_users = {"root"}
    content = '```toml\n[[jobs]]\nname = "sh"\ncron = "0 9 * * *"\ncommand = "echo hi"\n```\n'
    response = await client.put("/workspace/config-files/CRON.md", json={"content": content, "revision": _rev()})
    assert response.status_code == 422
    assert any("admin" in error for error in response.json()["errors"])
    assert not (_config_dir(config) / "CRON.md").exists()


async def test_heartbeat_save_refuses_what_the_loader_cannot_read(client, config):
    for content in ('```toml\n[[checks]]\nname = "x\n```\n', '```toml\nchecks = "x"\n```\n'):
        response = await client.put("/workspace/config-files/HEARTBEAT.md", json={"content": content, "revision": _rev()})
        assert response.status_code == 422
        assert response.json()["errors"]
    assert not (_config_dir(config) / "HEARTBEAT.md").exists()
    good = '```toml\n[[checks]]\nname = "disk"\ntype = "shell-command"\ncommand = "true"\n```\n'
    response = await client.put("/workspace/config-files/HEARTBEAT.md", json={"content": good, "revision": _rev()})
    assert response.status_code == 200


async def test_skill_overlay_save_cap_and_denylist(client, config):
    from istota.skills._loader import OVERLAY_MAX_BYTES
    response = await client.put("/workspace/config-files/skills/notes", json={"content": "Keep notes terse.\n", "revision": _rev()})
    assert response.status_code == 200
    assert (_config_dir(config) / "skills" / "notes.md").read_text() == "Keep notes terse.\n"
    rows = {row["name"]: row for row in (await client.get("/workspace/config-files")).json()["files"]}
    assert rows["skills/notes"]["exists"] is True
    assert (await client.get("/workspace/config-files/skills/notes")).json()["content"] == "Keep notes terse.\n"
    big = "x" * (OVERLAY_MAX_BYTES + 1)
    response = await client.put("/workspace/config-files/skills/notes", json={"content": big, "revision": _rev("Keep notes terse.\n")})
    assert response.status_code == 413
    assert response.json()["max_bytes"] == OVERLAY_MAX_BYTES
    for name in ("skills/sensitive_actions", "skills/untrusted_input", "skills/no_such_skill"):
        assert (await client.get(f"/workspace/config-files/{name}")).status_code == 404
        response = await client.put(f"/workspace/config-files/{name}", json={"content": "x", "revision": _rev()})
        assert response.status_code == 404
    assert not (_config_dir(config) / "skills" / "sensitive_actions.md").exists()


async def test_skill_overlay_for_a_skill_the_member_cannot_use_is_404(client, config):
    config.admin_users = {"root"}
    assert (await client.get("/workspace/config-files/skills/tasks")).status_code == 404


@pytest.mark.parametrize("name", [
    # A literal `..` segment is normalized away by the client before it is
    # sent, so the server-side cases are the encoded ones.
    "user.md", "BRIEFINGS.md", "skills", "skills/", "skills/notes.md", "../USER.md",
    "%2e%2e/USER.md", "skills/%2e%2e%2fUSER.md", "skills/%2e%2e/USER.md",
    "Users/bob/istota/config/USER.md", "config/USER.md",
])
async def test_config_file_names_are_an_allowlist(client, config, name):
    assert (await client.get(f"/workspace/config-files/{name}")).status_code == 404
    response = await client.put(f"/workspace/config-files/{name}", json={"content": "x", "revision": _rev()})
    assert response.status_code == 404
    assert not (config.workspace_path / "Users/alice").joinpath(config.bot_dir_name).exists()


async def test_another_users_config_files_are_unreachable(client, config):
    _config_dir(config, "bob").mkdir(parents=True)
    (_config_dir(config, "bob") / "USER.md").write_text("bob's private notes\n")
    response = await client.get("/workspace/config-files/USER.md")
    assert response.json()["content"] == ""
    response = await client.put("/workspace/config-files/USER.md", json={"content": "alice\n", "revision": _rev()})
    assert response.status_code == 200
    assert (_config_dir(config, "bob") / "USER.md").read_text() == "bob's private notes\n"
    assert (_config_dir(config) / "USER.md").read_text() == "alice\n"


async def test_config_file_locked_is_423(client, config, monkeypatch):
    from istota.memory.curation.file_lock import MemoryMdLocked
    from istota.workspace import text_files

    def held(*args, **kwargs):
        raise MemoryMdLocked("held")

    monkeypatch.setattr(text_files._md_lock, "memory_md_lock", held)
    response = await client.put("/workspace/config-files/USER.md", json={"content": "x", "revision": _rev()})
    assert response.status_code == 423
    assert response.json()["code"] == "locked"
    assert not (_config_dir(config) / "USER.md").exists()


async def test_config_file_save_locks_the_path_the_daemon_locks(client, config, monkeypatch):
    from contextlib import contextmanager
    from istota import storage
    from istota.workspace import text_files
    seen = []
    real = text_files._md_lock.memory_md_lock

    @contextmanager
    def spy(path, **kwargs):
        seen.append((path, kwargs["lock_dir"]))
        with real(path, **kwargs):
            yield

    monkeypatch.setattr(text_files._md_lock, "memory_md_lock", spy)
    _config_dir(config).mkdir(parents=True)
    assert (await client.put("/workspace/config-files/CRON.md", json={"content": "", "revision": _rev()})).status_code == 200
    assert seen == [(storage.resolve_user_config_dir(config, "alice") / "CRON.md", text_files.lock_dir(config, "alice"))]


async def test_config_file_symlink_is_refused_and_not_followed(client, config, tmp_path):
    target = tmp_path / "elsewhere.md"
    target.write_text("outside\n")
    _config_dir(config).mkdir(parents=True)
    (_config_dir(config) / "USER.md").symlink_to(target)
    rows = {row["name"]: row for row in (await client.get("/workspace/config-files")).json()["files"]}
    assert rows["USER.md"]["editable"] is False
    assert (await client.get("/workspace/config-files/USER.md")).status_code == 500
    response = await client.put("/workspace/config-files/USER.md", json={"content": "x", "revision": _rev()})
    assert response.status_code == 500
    assert response.json()["code"] == "failed"
    assert target.read_text() == "outside\n"


@pytest.mark.parametrize("body", [None, [], {"content": "x"}, {"revision": "r"}, {"content": 1, "revision": "r"}])
async def test_config_file_save_rejects_a_malformed_body(client, body):
    response = await client.put("/workspace/config-files/USER.md", json=body)
    assert response.status_code == 400


async def test_config_files_without_a_workspace(client, config):
    config.workspace_path = None
    assert (await client.get("/workspace/config-files")).status_code == 503
    assert (await client.get("/workspace/config-files/USER.md")).status_code == 503
    response = await client.put("/workspace/config-files/USER.md", json={"content": "x", "revision": "r"})
    assert response.status_code == 503


async def test_config_file_save_requires_origin_and_auth(client, app):
    from fastapi import HTTPException
    from istota.webui.router_stubs import verify_origin

    def refuse():
        raise HTTPException(403, "cross-origin request")
    app.dependency_overrides[verify_origin] = refuse
    assert (await client.put("/workspace/config-files/USER.md", json={"content": "x", "revision": "r"})).status_code == 403
    app.dependency_overrides.clear()
    assert (await client.get("/workspace/config-files")).status_code == 401
    assert (await client.get("/workspace/config-files/USER.md")).status_code == 401
    assert (await client.put("/workspace/config-files/USER.md", json={"content": "x", "revision": "r"})).status_code == 401


async def test_delete_through_workspace_route(client, config):
    response = await client.delete("/workspace/files", params={"place": "home", "path": "notes", "name": "plan.md"})
    assert response.status_code == 200
    assert not (config.workspace_path / "Users/alice/notes/plan.md").exists()
    listing = await client.get("/workspace/list", params={"place": "home", "path": "notes"})
    assert listing.json()["entries"] == []


async def _recent(client):
    return [row["path"] for row in (await client.get("/workspace/recent")).json()["files"]]


async def test_a_deleted_file_leaves_recent_without_a_pass(client, config):
    from istota.workspace import recent
    (config.workspace_path / "Users/alice/plan.md").write_text("another")
    recent.scan_user(config, "alice")
    assert sorted(await _recent(client)) == ["notes/plan.md", "plan.md"]
    await client.delete("/workspace/files", params={"place": "home", "path": "notes", "name": "plan.md"})
    assert await _recent(client) == ["plan.md"]


async def test_a_group_file_of_the_same_name_leaves_recent_alone(client, config):
    from istota.workspace import recent
    (_group(config) / "plan.md").write_text("theirs")
    (config.workspace_path / "Users/alice/plan.md").write_text("mine")
    recent.scan_user(config, "alice")
    response = await client.delete("/workspace/files", params={"place": "group:family", "path": "", "name": "plan.md"})
    assert response.status_code == 200
    assert "plan.md" in await _recent(client)


async def test_a_locked_database_neither_fails_nor_holds_up_a_delete(client, config, monkeypatch):
    from istota.workspace import recent
    monkeypatch.setattr(recent, "FORGET_WAIT_MS", 50)
    recent.scan_user(config, "alice")
    holder = sqlite3.connect(config.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        response = await client.delete("/workspace/files", params={"place": "home", "path": "notes", "name": "plan.md"})
        assert time.monotonic() - started < 10
    finally:
        holder.close()
    assert response.status_code == 200
    assert not (config.workspace_path / "Users/alice/notes/plan.md").exists()


@pytest.mark.parametrize("place,path,name,status", [
    ("room:sample", "notes", "plan.md", 404),
    ("home", "../alice/notes", "plan.md", 404),
    ("home", "notes", "../notes/plan.md", 422),
    ("home", "", "notes", 409),
])
async def test_delete_refusal_keeps_files(client, config, place, path, name, status):
    response = await client.delete("/workspace/files", params={"place": place, "path": path, "name": name})
    assert response.status_code == status
    assert (config.workspace_path / "Users/alice/notes/plan.md").read_text() == "plan"


async def test_delete_requires_auth_and_origin(client, app, config):
    from fastapi import HTTPException
    from istota.webui.router_stubs import verify_origin

    def refuse():
        raise HTTPException(403, "cross-origin request")

    app.dependency_overrides[verify_origin] = refuse
    params = {"place": "home", "path": "notes", "name": "plan.md"}
    assert (await client.delete("/workspace/files", params=params)).status_code == 403
    app.dependency_overrides.clear()
    assert (await client.delete("/workspace/files", params=params)).status_code == 401
    assert (config.workspace_path / "Users/alice/notes/plan.md").exists()


# --- group places accept writes from current members -------------------------

def _group(config, group_id="family", *, members=("alice",), display_name="Family", system_key=None):
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, group_id, kind="group", display_name=display_name, created_by="bob")
        if system_key is not None:
            conn.execute("UPDATE groups SET system_key = ? WHERE group_id = ?", (system_key, group_id))
        for member in members:
            db.add_group_member(conn, group_id, member, added_by="bob")
        conn.commit()
    root = config.workspace_path / "Groups" / group_id
    (root / "memories").mkdir(parents=True)
    (root / "GROUP.md").write_text("notebook")
    return root


async def _write_all(client, place, path=""):
    """One upload, one new folder and one delete, the three Stage 1 writes."""
    upload = await client.post("/workspace/upload", data={"place": place, "path": path},
                               files={"file": ("note.txt", b"x")})
    folder = await client.post("/workspace/folders", json={"place": place, "path": path, "name": "Drafts"})
    delete = await client.delete("/workspace/files", params={"place": place, "path": path, "name": "keep.txt"})
    return upload, folder, delete


async def test_places_say_which_accept_writes(client, config):
    _group(config)
    everyone = _group(config, "everyone", display_name="All users", system_key="all_users")
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "Shared")
    (config.workspace_path / "Channels" / room.token).mkdir(parents=True)
    places = {p["id"]: p for p in (await client.get("/workspace/places")).json()["places"]}
    assert places["home"]["writable"] is True
    assert places["group:family"]["writable"] is True
    assert places[f"room:{room.token}"]["writable"] is False
    assert places["group:everyone"]["writable"] is False
    assert everyone.is_dir()
    config.admin_users = {"alice"}
    places = {p["id"]: p for p in (await client.get("/workspace/places")).json()["places"]}
    assert places["group:everyone"]["writable"] is True


async def test_member_writes_land_in_the_group_folder(client, config):
    root = _group(config)
    response = await client.post("/workspace/folders", json={"place": "group:family", "path": "", "name": "Plans"})
    assert response.status_code == 200 and response.json()["path"] == "Plans"
    assert (root / "Plans").is_dir()
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": "Plans"},
                                 files={"file": ("itinerary.pdf", b"pdf")})
    assert response.status_code == 200
    assert response.json() == {"name": "itinerary.pdf", "path": "Plans/itinerary.pdf", "size": 3, "recorded": True}
    assert (root / "Plans/itinerary.pdf").read_bytes() == b"pdf"
    assert not (_home(config) / "Plans").exists()
    response = await client.delete("/workspace/files", params={"place": "group:family", "path": "Plans", "name": "itinerary.pdf"})
    assert response.status_code == 200
    assert not (root / "Plans/itinerary.pdf").exists()
    response = await client.delete("/workspace/files", params={"place": "group:family", "path": "", "name": "Plans"})
    assert response.status_code == 200 and not (root / "Plans").exists()


async def test_all_users_folder_is_writable_by_an_admin(client, config):
    root = _group(config, "everyone", display_name="All users", system_key="all_users")
    config.admin_users = {"alice"}
    response = await client.post("/workspace/folders", json={"place": "group:everyone", "path": "", "name": "Shared"})
    assert response.status_code == 200 and (root / "Shared").is_dir()


@pytest.mark.parametrize("state", ["non_member", "ended", "archived", "all_users_non_admin"])
async def test_group_writes_refused_without_a_live_membership(client, config, state):
    group_id = "everyone" if state == "all_users_non_admin" else "family"
    root = _group(config, group_id, members=() if state == "non_member" else ("alice",),
                  system_key="all_users" if state == "all_users_non_admin" else None)
    (root / "keep.txt").write_text("keep")
    with db.get_db(config.db_path) as conn:
        if state == "ended":
            db.end_group_membership(conn, group_id, "alice", ended_by="bob")
        elif state == "archived":
            db.archive_group(conn, group_id)
        conn.commit()
    for response in await _write_all(client, f"group:{group_id}"):
        assert response.status_code == 404
        assert response.json() == {"error": "Place not found."}
    assert sorted(p.name for p in root.iterdir()) == ["GROUP.md", "keep.txt", "memories"]


@pytest.mark.parametrize("upload_name,code", [("GROUP.md", "group_memory"), ("group.MD", "group_memory"),
                                              ("memories", "group_folder")])
async def test_layout_names_cannot_be_created_at_the_group_root(client, config, upload_name, code):
    root = _group(config)
    (root / "GROUP.md").unlink()
    (root / "memories").rmdir()
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": ""},
                                 files={"file": (upload_name, b"planted")})
    assert response.status_code == 403
    assert response.json()["code"] == code
    folder = await client.post("/workspace/folders", json={"place": "group:family", "path": "", "name": upload_name})
    assert folder.status_code == 403 and folder.json()["code"] == code
    assert list(root.iterdir()) == []


async def test_an_upload_named_like_the_notebook_never_lands_beside_it(client, config):
    root = _group(config)
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": ""},
                                 files={"file": ("GROUP.md", b"planted")})
    assert response.status_code == 403
    assert response.json() == {"error": "The group notebook is edited on the Groups page.", "code": "group_memory"}
    assert (root / "GROUP.md").read_text() == "notebook"
    assert sorted(p.name for p in root.iterdir()) == ["GROUP.md", "memories"]


async def test_layout_names_cannot_be_deleted_at_the_group_root(client, config):
    root = _group(config)
    response = await client.delete("/workspace/files", params={"place": "group:family", "path": "", "name": "GROUP.md"})
    assert response.status_code == 403 and response.json()["code"] == "group_memory"
    response = await client.delete("/workspace/files", params={"place": "group:family", "path": "", "name": "Memories"})
    assert response.status_code == 403 and response.json()["code"] == "group_folder"
    assert (root / "GROUP.md").read_text() == "notebook" and (root / "memories").is_dir()


async def test_layout_names_are_ordinary_in_a_subfolder(client, config):
    root = _group(config)
    (root / "Plans").mkdir()
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": "Plans"},
                                 files={"file": ("GROUP.md", b"copy")})
    assert response.status_code == 200 and (root / "Plans/GROUP.md").read_bytes() == b"copy"
    response = await client.post("/workspace/folders", json={"place": "group:family", "path": "Plans", "name": "memories"})
    assert response.status_code == 200
    for name in ("GROUP.md", "memories"):
        response = await client.delete("/workspace/files", params={"place": "group:family", "path": "Plans", "name": name})
        assert response.status_code == 200
    assert list((root / "Plans").iterdir()) == []


@pytest.mark.parametrize("linked", ["Groups/family", "Groups"])
async def test_a_linked_group_folder_is_not_followed(client, config, tmp_path, linked):
    """A link at `Groups/<id>` or at `Groups` itself is refused by the walk from
    the workspace root; `scoped_user_dir`'s resolved check sees only the first."""
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "family").mkdir(parents=True)
    (elsewhere / "family/keep.txt").write_text("keep")
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, "family", kind="group", display_name="Family", created_by="bob")
        db.add_group_member(conn, "family", "alice", added_by="bob")
        conn.commit()
    if linked == "Groups":
        (config.workspace_path / "Groups").symlink_to(elsewhere, target_is_directory=True)
    else:
        (config.workspace_path / "Groups").mkdir()
        (config.workspace_path / "Groups/family").symlink_to(elsewhere / "family", target_is_directory=True)
    listing = await client.get("/workspace/list", params={"place": "group:family", "path": ""})
    assert listing.status_code == 404
    for response in await _write_all(client, "group:family"):
        assert response.status_code == 404
    assert [p.name for p in (elsewhere / "family").iterdir()] == ["keep.txt"]


async def test_a_group_write_failure_logs_the_place_kind(client, config, monkeypatch, caplog):
    _group(config)

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "sensitive-name")

    monkeypatch.setattr(workspace_routes, "make_folder", full)
    response = await client.post("/workspace/folders", json={"place": "group:family", "path": "", "name": "Drafts"})
    assert response.status_code == 507
    assert "place=group " in caplog.text and "family" not in caplog.text


async def test_member_edits_a_group_text_file(client, config):
    root = _group(config)
    (root / "Plans").mkdir()
    (root / "Plans/packing.md").write_text("socks\n")
    params = _text_params(place="group:family", path="Plans", name="packing.md")
    response = await client.get("/workspace/files", params=params)
    assert response.status_code == 200
    assert response.json()["content"] == "socks\n"
    body = _text_body("socks\nboots\n", _rev("socks\n"), place="group:family", path="Plans", name="packing.md")
    response = await client.put("/workspace/files", json=body)
    assert response.status_code == 200 and response.json() == {"revision": _rev("socks\nboots\n"), "recorded": True}
    assert (root / "Plans/packing.md").read_text() == "socks\nboots\n"
    assert not (_home(config) / "Plans").exists()


async def test_a_stale_group_save_from_another_member_conflicts(client, app, config):
    root = _group(config, members=("alice", "bob"))
    (root / "list.md").write_text("one\n")
    loaded = _rev("one\n")
    body = _text_body("one\nalice\n", loaded, place="group:family", path="", name="list.md")
    assert (await client.put("/workspace/files", json=body)).status_code == 200
    app.dependency_overrides[require_auth] = lambda: {"username": "bob"}
    body = _text_body("one\nbob\n", loaded, place="group:family", path="", name="list.md")
    response = await client.put("/workspace/files", json=body)
    assert response.status_code == 409 and response.json()["code"] == "conflict"
    assert (root / "list.md").read_text() == "one\nalice\n"


async def test_the_notebook_is_not_edited_from_files(client, config):
    root = _group(config)
    for name in ("GROUP.md", "group.MD"):
        params = _text_params(place="group:family", path="", name=name)
        response = await client.get("/workspace/files", params=params)
        assert response.status_code == 403
        assert response.json() == {"error": "The group notebook is edited on the Groups page.", "code": "group_memory"}
        body = _text_body("planted", _rev("notebook"), place="group:family", path="", name=name)
        response = await client.put("/workspace/files", json=body)
        assert response.status_code == 403 and response.json()["code"] == "group_memory"
    assert (root / "GROUP.md").read_text() == "notebook"


async def test_a_notebook_name_in_a_subfolder_is_editable(client, config):
    root = _group(config)
    (root / "Plans").mkdir()
    (root / "Plans/GROUP.md").write_text("copy")
    body = _text_body("edited", _rev("copy"), place="group:family", path="Plans", name="GROUP.md")
    response = await client.put("/workspace/files", json=body)
    assert response.status_code == 200 and (root / "Plans/GROUP.md").read_text() == "edited"


@pytest.mark.parametrize("state", ["non_member", "ended", "archived", "all_users_non_admin"])
async def test_group_text_files_refused_without_a_live_membership(client, config, state):
    group_id = "everyone" if state == "all_users_non_admin" else "family"
    root = _group(config, group_id, members=() if state == "non_member" else ("alice",),
                  system_key="all_users" if state == "all_users_non_admin" else None)
    (root / "list.md").write_text("one")
    with db.get_db(config.db_path) as conn:
        if state == "ended":
            db.end_group_membership(conn, group_id, "alice", ended_by="bob")
        elif state == "archived":
            db.archive_group(conn, group_id)
        conn.commit()
    params = _text_params(place=f"group:{group_id}", path="", name="list.md")
    response = await client.get("/workspace/files", params=params)
    assert response.status_code == 404 and response.json() == {"error": "Place not found."}
    body = _text_body("x", _rev("one"), place=f"group:{group_id}", path="", name="list.md")
    response = await client.put("/workspace/files", json=body)
    assert response.status_code == 404 and response.json() == {"error": "Place not found."}
    assert (root / "list.md").read_text() == "one"


# --- group writes are recorded as group events -------------------------------

def _events(config, group_id="family"):
    import json
    with db.get_db(config.db_path) as conn:
        rows = conn.execute("SELECT actor_id, event_type, subject_user_id, details_json FROM group_events "
                            "WHERE group_id = ? ORDER BY id", (group_id,)).fetchall()
    return [(row["actor_id"], row["event_type"], row["subject_user_id"], json.loads(row["details_json"]))
            for row in rows]


def _revision(config, group_id="family"):
    with db.get_db(config.db_path) as conn:
        return db.get_group(conn, group_id)["revision"]


async def test_each_group_write_records_one_event(client, config):
    root = _group(config)
    before = _revision(config)
    response = await client.post("/workspace/folders", json={"place": "group:family", "path": "", "name": "Plans"})
    assert response.json() == {"path": "Plans", "recorded": True}
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": "Plans"},
                                 files={"file": ("packing.md", b"socks\n")})
    assert response.json() == {"name": "packing.md", "path": "Plans/packing.md", "size": 6, "recorded": True}
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": "Plans"},
                                 files={"file": ("packing.md", b"again")})
    assert response.json()["name"] == "packing (2).md" and response.json()["recorded"] is True
    body = _text_body("socks\nboots\n", _rev("socks\n"), place="group:family", path="Plans", name="packing.md")
    response = await client.put("/workspace/files", json=body)
    assert response.json() == {"revision": _rev("socks\nboots\n"), "recorded": True}
    response = await client.delete("/workspace/files",
                                   params={"place": "group:family", "path": "Plans", "name": "packing (2).md"})
    assert response.json() == {"status": "ok", "recorded": True}
    assert _events(config) == [
        ("alice", "folder_created", None, {"path": "Plans", "size": None}),
        ("alice", "file_uploaded", None, {"path": "Plans/packing.md", "size": 6}),
        ("alice", "file_uploaded", None, {"path": "Plans/packing (2).md", "size": 5}),
        ("alice", "file_edited", None, {"path": "Plans/packing.md", "size": None}),
        ("alice", "file_deleted", None, {"path": "Plans/packing (2).md", "size": None}),
    ]
    assert _revision(config) == before
    assert (root / "Plans/packing.md").read_text() == "socks\nboots\n"


async def test_refused_group_writes_record_nothing(client, config):
    root = _group(config)
    (root / "list.md").write_text("one")
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": ""},
                                 files={"file": ("GROUP.md", b"planted")})
    assert response.status_code == 403
    body = _text_body("x", _rev("stale"), place="group:family", path="", name="list.md")
    assert (await client.put("/workspace/files", json=body)).status_code == 409
    response = await client.delete("/workspace/files", params={"place": "group:family", "path": "", "name": "gone.txt"})
    assert response.status_code == 404
    assert _events(config) == []


async def test_a_failed_record_does_not_fail_the_group_write(client, config, caplog):
    root = _group(config)
    with db.get_db(config.db_path) as conn:
        conn.execute("DROP TABLE group_events")
        conn.commit()
    response = await client.post("/workspace/upload", data={"place": "group:family", "path": ""},
                                 files={"file": ("secret-name.txt", b"x")})
    assert response.status_code == 200 and response.json()["recorded"] is False
    assert (root / "secret-name.txt").read_bytes() == b"x"
    body = _text_body("y", _rev("x"), place="group:family", path="", name="secret-name.txt")
    response = await client.put("/workspace/files", json=body)
    assert response.status_code == 200 and response.json()["recorded"] is False
    response = await client.delete("/workspace/files",
                                   params={"place": "group:family", "path": "", "name": "secret-name.txt"})
    assert response.json() == {"status": "ok", "recorded": False}
    assert "group_file_event_failed group=family event=file_uploaded" in caplog.text
    assert "secret-name" not in caplog.text


async def test_home_writes_record_no_event(client, config):
    _group(config)
    response = await client.post("/workspace/folders", json={"place": "home", "path": "", "name": "Drafts"})
    assert response.json() == {"path": "Drafts"}
    response = await client.post("/workspace/upload", data={"place": "home", "path": ""},
                                 files={"file": ("note.txt", b"x")})
    assert "recorded" not in response.json()
    response = await client.put("/workspace/files", json=_text_body("edited", _rev("plan")))
    assert response.json() == {"revision": _rev("edited")}
    response = await client.delete("/workspace/files", params={"place": "home", "path": "", "name": "note.txt"})
    assert response.json() == {"status": "ok"}
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM group_events").fetchone()[0] == 0


def test_a_long_event_path_is_cut(config):
    from istota.groups.files import record_file_event
    _group(config)
    assert record_file_event(config, "family", "alice", "file_uploaded", "a/" * 400, size=1)
    assert _events(config)[0][3] == {"path": ("a/" * 400)[:512], "size": 1}


@pytest.fixture
def nextcloud_connection(config, monkeypatch):
    from istota.webui import tokens
    monkeypatch.setenv("ISTOTA_WEB_TOKEN_KEY", "x" * 64)
    config.web.token_storage = "encrypted"
    config.web.oauth2_provider = "https://cloud.example.com/nc"
    config.nextcloud.url = "https://internal.example.com"
    config.nextcloud.username = "istota"
    config.nextcloud.app_password = "bot-password"
    config.nextcloud.dav_prefix = "Shared Files"
    tokens.store_tokens(config.db_path, "alice", "alice-access", "alice-refresh", 3600)
    tokens.store_tokens(config.db_path, "bob", "bob-access", "bob-refresh", 3600)


@pytest.fixture
def nextcloud_wire(monkeypatch):
    from contextlib import contextmanager
    import httpx
    calls, replies = [], []

    def handle(request):
        calls.append(request)
        return replies.pop(0)

    @contextmanager
    def stream(method, url, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            with client.stream(method, url, **kwargs) as response:
                yield response

    monkeypatch.setattr(httpx, "stream", stream)
    return calls, replies


def nextcloud_xml():
    return """<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
      <d:response><d:href>/nc/remote.php/dav/files/alice/</d:href>
        <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
      <d:response><d:href>/nc/remote.php/dav/files/alice/Notes%20%26%20plans/</d:href>
        <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype><oc:fileid>10</oc:fileid></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
      <d:response><d:href>/nc/remote.php/dav/files/alice/report%23.pdf</d:href>
        <d:propstat><d:prop><d:getcontentlength>42</d:getcontentlength><d:getlastmodified>Sat, 25 Jul 2026 10:00:00 GMT</d:getlastmodified><oc:fileid>11</oc:fileid></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
    </d:multistatus>"""


async def test_connected_nextcloud_browses_own_account(client, config, nextcloud_connection, nextcloud_wire):
    import httpx
    calls, replies = nextcloud_wire
    places = (await client.get("/workspace/places")).json()["places"]
    assert next(p for p in places if p["id"] == "nextcloud")["browsable"]
    replies.append(httpx.Response(207, text=nextcloud_xml()))
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert response.status_code == 200
    entries = response.json()["entries"]
    assert [(e["name"], e["kind"]) for e in entries] == [("Notes & plans", "dir"), ("report#.pdf", "file")]
    assert entries[1]["size"] == 42
    assert entries[1]["nextcloud_url"] == "https://cloud.example.com/nc/index.php/f/11"
    assert calls[0].url == "https://cloud.example.com/nc/remote.php/dav/files/alice/"
    assert calls[0].headers["authorization"] == "Bearer alice-access"
    assert calls[0].headers["depth"] == "1"
    assert config.nextcloud.username == "istota"
    assert "alice-access" not in response.text and "bot-password" not in response.text
    replies.append(httpx.Response(207, text=nextcloud_xml().replace("/alice/", "/alice/Notes%20%26%20plans/")))
    response = await client.get("/workspace/list", params={"place": "nextcloud", "path": "Notes & plans"})
    assert response.status_code == 200
    assert calls[1].url.path == "/nc/remote.php/dav/files/alice/Notes & plans/"
    assert response.json()["path"] == "Notes & plans"


async def test_nextcloud_disconnect_never_uses_another_account(client, config, nextcloud_connection, nextcloud_wire):
    from istota.webui import tokens
    tokens.delete_tokens(config.db_path, "alice")
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert response.status_code == 409
    assert "Reconnect in Settings." in response.json()["error"]
    assert not nextcloud_wire[0]


@pytest.mark.parametrize("path", ["../bob", "notes/../bob", "bad" + chr(0) + "name", "notes/./file", "bad" + chr(92) + "name"])
async def test_nextcloud_rejects_unsafe_paths(client, nextcloud_connection, nextcloud_wire, path):
    response = await client.get("/workspace/list", params={"place": "nextcloud", "path": path})
    assert response.status_code == 404
    assert not nextcloud_wire[0]


@pytest.mark.parametrize("status,expected", [(403, 403), (404, 404), (500, 502), (302, 502)])
async def test_nextcloud_upstream_errors_are_safe(client, nextcloud_connection, nextcloud_wire, status, expected):
    import httpx
    nextcloud_wire[1].append(httpx.Response(status, text="private upstream detail", headers={"Location": "https://other.example.com"}))
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert response.status_code == expected
    assert "private upstream detail" not in response.text
    assert len(nextcloud_wire[0]) == 1


async def test_nextcloud_401_refreshes_user_token(client, nextcloud_connection, nextcloud_wire, monkeypatch):
    import httpx
    nextcloud_wire[1].extend([httpx.Response(401), httpx.Response(207, text=nextcloud_xml())])
    def refresh(url, **kwargs):
        assert kwargs["data"]["refresh_token"] == "alice-refresh"
        return httpx.Response(200, json={"access_token": "renewed", "refresh_token": "rotated", "expires_in": 3600})
    monkeypatch.setattr(httpx, "post", refresh)
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert response.status_code == 200
    assert nextcloud_wire[0][1].headers["authorization"] == "Bearer renewed"


@pytest.mark.parametrize("disabled", ["storage", "key", "nextcloud"])
async def test_nextcloud_connection_gate(client, config, nextcloud_connection, nextcloud_wire, monkeypatch, disabled):
    if disabled == "storage":
        config.web.token_storage = "ephemeral"
    elif disabled == "key":
        monkeypatch.delenv("ISTOTA_WEB_TOKEN_KEY")
    else:
        config.nextcloud.url = ""
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert response.status_code == 409
    assert not nextcloud_wire[0]


@pytest.mark.parametrize("failure", ["malformed", "oversized", "network", "revoked"])
async def test_nextcloud_failure_is_bounded(client, nextcloud_connection, nextcloud_wire, monkeypatch, failure):
    import httpx
    from istota.webui import nextcloud_files
    if failure == "network":
        def fail(*args, **kwargs):
            raise httpx.ReadTimeout("private upstream detail")
        monkeypatch.setattr(httpx, "stream", fail)
    elif failure == "revoked":
        nextcloud_wire[1].append(httpx.Response(401))
        monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(400))
    else:
        if failure == "oversized":
            monkeypatch.setattr(nextcloud_files, "_MAX_RESPONSE_BYTES", 20)
        nextcloud_wire[1].append(httpx.Response(207, text=nextcloud_xml() if failure == "oversized" else "<not xml"))
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert response.status_code == (409 if failure == "revoked" else 502)
    assert "private upstream detail" not in response.text


async def test_nextcloud_listing_filters_and_caps_entries(client, nextcloud_connection, nextcloud_wire, monkeypatch):
    import httpx
    from istota.webui import nextcloud_files
    xml = nextcloud_xml()
    extra = xml[xml.index("<d:response><d:href>/nc/remote.php/dav/files/alice/report"):xml.rindex("</d:multistatus>")]
    xml = xml.replace("</d:multistatus>", extra.replace("/alice/report", "/bob/report") + extra + "</d:multistatus>")
    nextcloud_wire[1].append(httpx.Response(207, text=xml))
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert response.status_code == 200
    assert len(response.json()["entries"]) == 2
    assert response.json()["skipped_names"] == 2
    monkeypatch.setattr(nextcloud_files, "LIST_MAX_ENTRIES", 1)
    nextcloud_wire[1].append(httpx.Response(207, text=nextcloud_xml()))
    response = await client.get("/workspace/list", params={"place": "nextcloud"})
    assert len(response.json()["entries"]) == 1
    assert response.json()["truncated"]


def nextcloud_file_xml(path="notes/plan%20%231.md", size=5):
    return f"""<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
      <d:response><d:href>/nc/remote.php/dav/files/alice/{path}</d:href>
        <d:propstat><d:prop><d:getcontentlength>{size}</d:getcontentlength><d:getlastmodified>Sat, 25 Jul 2026 10:00:00 GMT</d:getlastmodified></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
    </d:multistatus>"""


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64


async def test_nextcloud_preview_reads_through_the_personal_token(client, config, nextcloud_connection, nextcloud_wire):
    import httpx
    calls, replies = nextcloud_wire
    replies.extend([httpx.Response(207, text=nextcloud_file_xml()), httpx.Response(200, content=b"# Plan")])
    response = await client.get("/workspace/nextcloud/preview", params={"path": "notes/plan #1.md"})
    assert response.status_code == 200
    body = response.json()
    assert (body["name"], body["kind"], body["text"], body["size"]) == ("plan #1.md", "text", "# Plan", 5)
    assert body["modified"] == "2026-07-25T10:00:00.000Z"
    assert response.headers["cache-control"] == "private, no-store"
    assert [c.method for c in calls] == ["PROPFIND", "GET"]
    for call in calls:
        assert call.url.host == "cloud.example.com"
        assert call.url.path == "/nc/remote.php/dav/files/alice/notes/plan #1.md"
        assert call.headers["authorization"] == "Bearer alice-access"
    assert calls[0].headers["depth"] == "0"
    assert "alice-access" not in response.text and "bot-password" not in response.text


async def test_nextcloud_preview_bounds_and_classifies(client, nextcloud_connection, nextcloud_wire, monkeypatch):
    import httpx
    from istota.webui import nextcloud_files
    monkeypatch.setattr(nextcloud_files, "PREVIEW_MAX_BYTES", 4)
    replies = nextcloud_wire[1]
    replies.extend([httpx.Response(207, text=nextcloud_file_xml(size=9)), httpx.Response(200, content=b"abcdefghi")])
    body = (await client.get("/workspace/nextcloud/preview", params={"path": "notes/plan #1.md"})).json()
    assert (body["text"], body["truncated"], body["size"]) == ("abcd", True, 9)
    monkeypatch.setattr(nextcloud_files, "PREVIEW_MAX_BYTES", 1024)
    replies.extend([httpx.Response(207, text=nextcloud_file_xml("photo.png")), httpx.Response(200, content=PNG)])
    body = (await client.get("/workspace/nextcloud/preview", params={"path": "photo.png"})).json()
    assert (body["kind"], body["media_type"]) == ("image", "image/png")
    replies.extend([httpx.Response(207, text=nextcloud_file_xml("blob.bin")), httpx.Response(200, content=b"\x00\x01")])
    body = (await client.get("/workspace/nextcloud/preview", params={"path": "blob.bin"})).json()
    assert body["kind"] == "binary"


async def test_nextcloud_preview_refuses_a_folder_and_a_missing_file(client, nextcloud_connection, nextcloud_wire):
    import httpx
    calls, replies = nextcloud_wire
    replies.append(httpx.Response(207, text=nextcloud_xml().replace("/alice/", "/alice/Notes%20%26%20plans/", 1)))
    response = await client.get("/workspace/nextcloud/preview", params={"path": "Notes & plans"})
    assert response.status_code == 400
    replies.append(httpx.Response(404, text="private upstream detail"))
    response = await client.get("/workspace/nextcloud/preview", params={"path": "gone.md"})
    assert (response.status_code, response.json()["error"]) == (404, "File not found.")
    assert "private upstream detail" not in response.text
    assert [c.method for c in calls] == ["PROPFIND", "PROPFIND"]
    response = await client.get("/workspace/nextcloud/preview", params={"path": ""})
    assert response.status_code == 404
    assert len(calls) == 2


async def test_nextcloud_file_streams_with_the_download_policy(client, nextcloud_connection, nextcloud_wire):
    import httpx
    calls, replies = nextcloud_wire
    replies.append(httpx.Response(200, content=PNG, headers={"Content-Type": "text/html", "Content-Length": str(len(PNG))}))
    response = await client.get("/workspace/nextcloud/file", params={"path": "photo.png"})
    assert response.status_code == 200
    assert response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["content-disposition"] == "inline; filename*=utf-8''photo.png"
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert calls[0].headers["authorization"] == "Bearer alice-access"
    # An HTML file is never inline, whatever Nextcloud calls it.
    replies.append(httpx.Response(200, content=b"<script>x</script>", headers={"Content-Type": "image/png"}))
    response = await client.get("/workspace/nextcloud/file", params={"path": "notes/page #1.html"})
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-disposition"] == "attachment; filename*=utf-8''page%20%231.html"
    assert calls[1].url.path == "/nc/remote.php/dav/files/alice/notes/page #1.html"


async def test_nextcloud_file_asks_for_the_stored_bytes(client, nextcloud_connection, nextcloud_wire):
    import httpx
    calls, replies = nextcloud_wire
    body = b"hello world " * 1000
    replies.append(httpx.Response(200, content=body, headers={"Content-Length": str(len(body))}))
    response = await client.get("/workspace/nextcloud/file", params={"path": "notes.txt"})
    # A compressed reply would be decoded behind a forwarded compressed length.
    assert calls[0].headers["accept-encoding"] == "identity"
    assert int(response.headers["content-length"]) == len(response.content) == len(body)


async def test_nextcloud_file_forwards_one_byte_range(client, nextcloud_connection, nextcloud_wire):
    import httpx
    calls, replies = nextcloud_wire
    replies.append(httpx.Response(206, content=b"abc", headers={"Content-Range": "bytes 0-2/10", "Accept-Ranges": "bytes"}))
    response = await client.get("/workspace/nextcloud/file", params={"path": "clip.mp4"}, headers={"Range": "bytes=0-2"})
    assert (response.status_code, response.content) == (206, b"abc")
    assert response.headers["content-range"] == "bytes 0-2/10"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert calls[0].headers["range"] == "bytes=0-2"
    replies.append(httpx.Response(200, content=b"whole"))
    await client.get("/workspace/nextcloud/file", params={"path": "clip.mp4"}, headers={"Range": "bytes=0-1, 4-5"})
    assert "range" not in calls[1].headers


async def test_nextcloud_files_never_use_another_account(client, config, app, nextcloud_connection, nextcloud_wire):
    from istota.webui import tokens
    tokens.delete_tokens(config.db_path, "alice")
    for route in ("preview", "file"):
        response = await client.get(f"/workspace/nextcloud/{route}", params={"path": "notes/plan.md"})
        assert response.status_code == 409
        assert "Reconnect in Settings." in response.json()["error"]
    assert not nextcloud_wire[0]
    import httpx
    app.dependency_overrides[require_auth] = lambda: {"username": "bob"}
    nextcloud_wire[1].append(httpx.Response(200, content=b"bob's"))
    response = await client.get("/workspace/nextcloud/file", params={"path": "../alice/plan.md"})
    assert response.status_code == 404
    response = await client.get("/workspace/nextcloud/file", params={"path": "plan.md"})
    assert response.status_code == 200
    assert nextcloud_wire[0][0].url.path == "/nc/remote.php/dav/files/bob/plan.md"
    assert nextcloud_wire[0][0].headers["authorization"] == "Bearer bob-access"


@pytest.mark.parametrize("failure,expected", [("revoked", 409), ("network", 502), (403, 403), (404, 404), (500, 502)])
async def test_nextcloud_file_failures_are_clear(client, nextcloud_connection, nextcloud_wire, monkeypatch, failure, expected):
    import httpx
    if failure == "network":
        def fail(*args, **kwargs):
            raise httpx.ReadTimeout("private upstream detail")
        monkeypatch.setattr(httpx, "stream", fail)
    elif failure == "revoked":
        nextcloud_wire[1].append(httpx.Response(401))
        monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(400))
    else:
        nextcloud_wire[1].append(httpx.Response(failure, text="private upstream detail"))
    response = await client.get("/workspace/nextcloud/file", params={"path": "plan.md"})
    assert response.status_code == expected
    assert "private upstream detail" not in response.text
    if failure == "revoked":
        assert "Reconnect in Settings." in response.json()["error"]


async def test_nextcloud_file_retries_once_on_a_refreshed_token(client, nextcloud_connection, nextcloud_wire, monkeypatch):
    import httpx
    nextcloud_wire[1].extend([httpx.Response(401), httpx.Response(200, content=b"text")])
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(
        200, json={"access_token": "renewed", "refresh_token": "rotated", "expires_in": 3600}))
    response = await client.get("/workspace/nextcloud/file", params={"path": "plan.md"})
    assert (response.status_code, response.content) == (200, b"text")
    assert nextcloud_wire[0][1].headers["authorization"] == "Bearer renewed"


async def test_config_file_paths_match_pins_with_a_custom_bot_name(client, config):
    config.bot_name = "Helper"
    _config_dir(config).mkdir(parents=True)
    (_config_dir(config) / "USER.md").write_text("My preferences")
    rows = (await client.get("/workspace/config-files")).json()["files"]
    user_file = next(row for row in rows if row["name"] == "USER.md")
    assert user_file["view_path"] == "/Users/alice/helper/config/USER.md"
    response = await client.put("/workspace/pins", json={
        "provider": "workspace", "ref": user_file["view_path"], "name": "My preferences",
    })
    assert response.status_code == 200
    assert response.json()["pin"]["ref"] == user_file["view_path"]


async def test_scripts_flatten_references_for_authenticated_user(client, config, tmp_path):
    from datetime import datetime
    from istota.cron_loader import CronJob, generate_cron_md, sync_cron_jobs_to_db

    root = config.workspace_path / "Users/alice" / config.bot_dir_name
    scripts = root / "scripts"
    (scripts / "prompts").mkdir(parents=True)
    _config_dir(config).mkdir()
    (scripts / "report.py").write_text("# Build the report\nprint('ok')\n")
    (scripts / "orphan.sh").write_text("echo ok\n")
    (scripts / "prompts/daily.txt").write_text("Summarize the day\n")
    other = config.workspace_path / "Users/bob" / config.bot_dir_name / "scripts"
    other.mkdir(parents=True)
    (other / "private.py").write_text("# Private script\n")
    prefix = f"/Users/alice/{config.bot_dir_name}/scripts"
    jobs = [
        CronJob(name="report", cron="0 9 * * *", command=f"python {scripts}/report.py"),
        CronJob(name="daily", cron="0 9 * * *", prompt_file=f"{prefix}/prompts/daily.txt"),
        CronJob(name="mention", cron="0 9 * * *", prompt="Use scripts/report.py"),
    ]
    (_config_dir(config) / "CRON.md").write_text(generate_cron_md(jobs))
    (_config_dir(config) / "HEARTBEAT.md").write_text(
        '```toml\n[[checks]]\nname = "backup"\ntype = "shell-command"\n'
        f'command = "bash {scripts}/missing.sh"\n```'
    )
    with db.get_db(config.db_path) as conn:
        sync_cron_jobs_to_db(conn, "alice", jobs)

    response = await client.get("/workspace/scripts", params={"user_id": "bob"})
    assert response.status_code == 200
    assert str(tmp_path) not in response.text
    data = response.json()
    assert set(data) == {"scripts_view_path", "files", "broken", "truncated", "sources"}
    assert data["scripts_view_path"] == prefix
    assert data["sources"] == {"scripts": "ok", "cron": "ok", "heartbeat": "ok"}
    assert data["truncated"] is False
    assert [file["path"] for file in data["files"]] == ["orphan.sh", "prompts/daily.txt", "report.py"]
    orphan, prompt, report = data["files"]
    assert set(report) == {"path", "kind", "size", "modified", "description", "referenced_by", "mentioned_in"}
    assert report["kind"] == "script"
    assert report["description"] == "Build the report"
    assert report["size"] == (scripts / "report.py").stat().st_size
    assert datetime.fromisoformat(report["modified"]).utcoffset().total_seconds() == 0
    assert report["referenced_by"] == [{"source": "cron", "name": "report", "field": "command", "kind": "runs", "state": "enabled"}]
    assert report["mentioned_in"] == [{"source": "cron", "name": "mention", "field": "prompt", "kind": "mentions", "state": "enabled"}]
    assert prompt["kind"] == "prompt"
    assert prompt["referenced_by"] == [{"source": "cron", "name": "daily", "field": "prompt_file", "kind": "prompt_file", "state": "enabled"}]
    assert prompt["mentioned_in"] == []
    assert orphan["description"] is None
    assert orphan["referenced_by"] == orphan["mentioned_in"] == []
    assert data["broken"] == [{"path": "missing.sh", "referenced_by": [
        {"source": "heartbeat", "name": "backup", "field": "command", "kind": "runs", "state": "enabled"},
    ]}]

    outline = (await client.get("/workspace/scripts", params={"descriptions": "false"})).json()
    assert outline == {**data, "files": [{**file, "description": None} for file in data["files"]]}


@pytest.mark.parametrize("unavailable", ["config", "workspace", "user_root"])
async def test_scripts_unavailable(client, app, config, monkeypatch, unavailable):
    if unavailable == "config":
        del app.state.istota_config
    elif unavailable == "workspace":
        config.workspace_path = None
    else:
        monkeypatch.setattr(config, "workspace_root", lambda user_id: None)
    response = await client.get("/workspace/scripts")
    assert response.status_code == 503
    message = "config unavailable" if unavailable == "config" else "No workspace is configured."
    assert response.json() == {"error": message}


async def test_scripts_unexpected_error_does_not_expose_host_path(app, config, monkeypatch):
    from istota.workspace import scripts

    def fail(*args, **kwargs):
        raise RuntimeError(f"Could not read {config.workspace_path}/private")

    monkeypatch.setattr(scripts, "scripts_index", fail)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="https://example.com") as client:
        response = await client.get("/workspace/scripts")
    assert response.status_code == 500
    assert str(config.workspace_path) not in response.text


# --- text files in My files (ISSUE-734) --------------------------------------

def _home(config):
    return config.workspace_path / "Users/alice"


def _text_params(path="notes", name="plan.md", place="home"):
    return {"place": place, "path": path, "name": name}


def _text_body(content, revision, path="notes", name="plan.md", place="home"):
    return {"place": place, "path": path, "name": name, "content": content, "revision": revision}


async def test_text_file_read_and_save(client, config):
    response = await client.get("/workspace/files", params=_text_params())
    assert response.status_code == 200
    assert response.json() == {"content": "plan", "revision": _rev("plan"), "exists": True}
    assert response.headers["cache-control"] == "private, no-store"
    response = await client.put("/workspace/files", json=_text_body("plan\nmore\n", _rev("plan")))
    assert response.status_code == 200
    assert response.json() == {"revision": _rev("plan\nmore\n")}
    assert (_home(config) / "notes/plan.md").read_text() == "plan\nmore\n"


async def test_text_file_save_compares_against_the_disk(client, config):
    """A change made in the host folder between load and save is a conflict."""
    (_home(config) / "notes/plan.md").write_text("edited on the Mac\n")
    response = await client.put("/workspace/files", json=_text_body("from the browser\n", _rev("plan")))
    assert response.status_code == 409
    assert response.json()["code"] == "conflict"
    assert (_home(config) / "notes/plan.md").read_text() == "edited on the Mac\n"


@pytest.mark.parametrize("data", [b"\x89PNG\r\n\x1a\n\x00\x00", b"text\x00more", b"caf\xe9"])
async def test_text_file_refuses_what_is_not_text(client, config, data):
    (_home(config) / "notes/blob.bin").write_bytes(data)
    response = await client.get("/workspace/files", params=_text_params(name="blob.bin"))
    assert response.status_code == 415
    assert response.json()["code"] == "not_text"
    response = await client.put("/workspace/files", json=_text_body("x", _rev(""), name="blob.bin"))
    assert response.status_code == 415
    assert (_home(config) / "notes/blob.bin").read_bytes() == data


async def test_text_file_size_cap(client, config):
    from istota.workspace.editable import MAX_BYTES
    (_home(config) / "notes/big.txt").write_text("x" * (MAX_BYTES + 1))
    response = await client.get("/workspace/files", params=_text_params(name="big.txt"))
    assert response.status_code == 413
    assert response.json()["max_bytes"] == MAX_BYTES
    response = await client.put("/workspace/files", json=_text_body("y" * (MAX_BYTES + 1), _rev("plan")))
    assert response.status_code == 413
    assert (_home(config) / "notes/plan.md").read_text() == "plan"


async def test_text_file_save_refuses_a_nul(client, config):
    response = await client.put("/workspace/files", json=_text_body("a\x00b", _rev("plan")))
    assert response.status_code == 415
    assert (_home(config) / "notes/plan.md").read_text() == "plan"


async def test_text_file_refuses_a_symlink_leaf(client, config, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (_home(config) / "notes/link.txt").symlink_to(outside)
    response = await client.get("/workspace/files", params=_text_params(name="link.txt"))
    assert response.status_code == 422
    assert "secret" not in response.text
    response = await client.put("/workspace/files", json=_text_body("owned", _rev("secret"), name="link.txt"))
    assert response.status_code == 422
    assert outside.read_text() == "secret"
    assert (_home(config) / "notes/link.txt").is_symlink()


async def test_text_file_refuses_a_symlink_below_the_root(client, config, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "plan.md").write_text("theirs")
    (_home(config) / "linked").symlink_to(outside)
    response = await client.get("/workspace/files", params=_text_params(path="linked"))
    assert response.status_code == 404
    response = await client.put("/workspace/files", json=_text_body("mine", _rev("theirs"), path="linked"))
    assert response.status_code == 404
    assert (outside / "plan.md").read_text() == "theirs"


async def test_text_file_missing_is_404_and_save_creates_nothing(client, config):
    assert (await client.get("/workspace/files", params=_text_params(name="nope.txt"))).status_code == 404
    response = await client.put("/workspace/files", json=_text_body("new", _rev(""), name="nope.txt"))
    assert response.status_code == 404
    assert not (_home(config) / "notes/nope.txt").exists()


@pytest.mark.parametrize("path,name", [
    ("../bob", "plan.md"), ("notes", "../plan.md"), ("notes", ".."), ("notes", "a/b"), ("notes", ""),
])
async def test_text_file_names_are_parts_not_paths(client, config, path, name):
    (config.workspace_path / "Users/bob").mkdir(parents=True)
    (config.workspace_path / "Users/bob/plan.md").write_text("bob")
    response = await client.get("/workspace/files", params=_text_params(path=path, name=name))
    assert response.status_code in {404, 422}
    response = await client.put("/workspace/files", json=_text_body("x", _rev("bob"), path=path, name=name))
    assert response.status_code in {404, 422}
    assert (config.workspace_path / "Users/bob/plan.md").read_text() == "bob"


async def test_text_file_only_in_writable_places(client, config):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "Shared")
    (config.workspace_path / "Channels" / room.token).mkdir(parents=True)
    (config.workspace_path / "Channels" / room.token / "notes.md").write_text("room")
    for place in (f"room:{room.token}", "talk", "linked:1", "unknown"):
        params = _text_params(place=place, path="", name="notes.md")
        assert (await client.get("/workspace/files", params=params)).status_code == 404
        body = _text_body("x", _rev("room"), place=place, path="", name="notes.md")
        assert (await client.put("/workspace/files", json=body)).status_code == 404
    assert (config.workspace_path / "Channels" / room.token / "notes.md").read_text() == "room"


@pytest.mark.parametrize("path", ["{bot}/config", "{bot}/config/skills", "{BOT}/Config"])
async def test_bot_config_files_keep_their_own_editor(client, config, path):
    path = path.format(bot=config.bot_dir_name, BOT=config.bot_dir_name.upper())
    directory = _home(config) / path
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "CRON.md").write_text("cron")
    response = await client.get("/workspace/files", params=_text_params(path=path, name="CRON.md"))
    assert response.status_code == 403
    assert response.json()["code"] == "config_file"
    response = await client.put("/workspace/files", json=_text_body("x", _rev("cron"), path=path, name="CRON.md"))
    assert response.status_code == 403
    assert (directory / "CRON.md").read_text() == "cron"


async def test_bot_files_outside_config_are_editable(client, config):
    scripts = _home(config) / config.bot_dir_name / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "report.py").write_text("print(1)\n")
    (scripts / "report.py").chmod(0o755)
    path = f"{config.bot_dir_name}/scripts"
    response = await client.put("/workspace/files", json=_text_body("print(2)\n", _rev("print(1)\n"), path=path, name="report.py"))
    assert response.status_code == 200
    assert (scripts / "report.py").read_text() == "print(2)\n"
    assert (scripts / "report.py").stat().st_mode & 0o777 == 0o755


async def test_text_file_locked_is_423(client, config, monkeypatch):
    from istota.memory.curation.file_lock import MemoryMdLocked
    from istota.workspace import text_files

    def held(*args, **kwargs):
        raise MemoryMdLocked("held")

    monkeypatch.setattr(text_files._md_lock, "memory_md_lock", held)
    response = await client.put("/workspace/files", json=_text_body("x", _rev("plan")))
    assert response.status_code == 423
    assert (_home(config) / "notes/plan.md").read_text() == "plan"


async def test_text_file_keeps_crlf_line_endings(client, config):
    (_home(config) / "notes/win.txt").write_bytes(b"a\r\nb\r\n")
    response = await client.get("/workspace/files", params=_text_params(name="win.txt"))
    assert response.json()["content"] == "a\nb\n"
    revision = response.json()["revision"]
    response = await client.put("/workspace/files", json=_text_body("a\nb\nc\n", revision, name="win.txt"))
    assert response.status_code == 200
    assert (_home(config) / "notes/win.txt").read_bytes() == b"a\r\nb\r\nc\r\n"
    # The revision handed back is the one the next load computes.
    again = await client.get("/workspace/files", params=_text_params(name="win.txt"))
    assert again.json()["revision"] == response.json()["revision"]


async def test_text_file_save_refuses_unencodable_text(client, config):
    response = await client.put(
        "/workspace/files", content='{"place":"home","path":"notes","name":"plan.md","content":"\\ud800","revision":"%s"}' % _rev("plan"),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 415
    assert (_home(config) / "notes/plan.md").read_text() == "plan"


async def test_a_relinked_config_folder_is_still_refused(client, config):
    settings = _home(config) / "settings"
    settings.mkdir()
    (settings / "CRON.md").write_text("cron")
    (_home(config) / config.bot_dir_name).mkdir()
    (_home(config) / config.bot_dir_name / "config").symlink_to(settings)
    response = await client.get("/workspace/files", params=_text_params(path="settings", name="CRON.md"))
    assert response.status_code == 403
    response = await client.put("/workspace/files", json=_text_body("x", _rev("cron"), path="settings", name="CRON.md"))
    assert response.status_code == 403
    assert (settings / "CRON.md").read_text() == "cron"


async def test_text_file_save_requires_revision(client, config):
    body = _text_body("x", _rev("plan"))
    del body["revision"]
    assert (await client.put("/workspace/files", json=body)).status_code == 400
    assert (_home(config) / "notes/plan.md").read_text() == "plan"


async def test_recent_lists_the_callers_files_from_the_index(client, config):
    import os

    from istota.workspace import recent

    empty = (await client.get("/workspace/recent")).json()
    assert empty == {"status": "indexing", "files": []}
    plan = config.workspace_path / "Users/alice/notes/plan.md"
    os.utime(plan, (1_700_000_000, 1_700_000_000))
    other = config.workspace_path / "Users/bob/private.md"
    other.parent.mkdir(parents=True)
    other.write_text("x")
    for user in ("alice", "bob"):
        recent.scan_user(config, user)
    response = await client.get("/workspace/recent")
    assert response.json() == {"status": "ready", "files": [{
        "view_path": "/Users/alice/notes/plan.md", "path": "notes/plan.md", "size": 4,
        "changed": "2023-11-14T22:13:20Z",
    }]}
    config.scheduler.recent_files_interval = 0
    assert (await client.get("/workspace/recent")).json() == {"status": "off", "files": []}


async def test_recent_without_a_workspace_is_unavailable(client, config):
    config.workspace_path = None
    assert (await client.get("/workspace/recent")).status_code == 503
