"""Settings grant writes use the signed-in user and the normal CSRF gate."""

import asyncio
import sqlite3
from unittest.mock import AsyncMock
import pytest
from istota import db
from istota.credentials import store as secrets_store
from istota.credentials.broker.bindings import parse_binding
from tests.test_web_app import app, client, config  # noqa: F401 -- shared web fixtures


@pytest.fixture
async def signed_client(client, monkeypatch, config):  # noqa: F811 -- imported fixtures
    import istota.webui.app as mod
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    # The shared fixture is multi-user and unsandboxed; the delete route is
    # behind the store's isolation gate, which needs the operator's opt-in here.
    config.security.allow_unsandboxed_multi_user_vaults = True
    config.admin_users = {"alice"}
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
    await client.get("/istota/callback", follow_redirects=False)
    secrets_store.upsert_secret(config.db_path, "alice", "vault_entries", "portal", "fixture-password",
                               binding=parse_binding("https://portal.example", {}, []))
    return client


async def test_settings_list_and_save_are_user_scoped(signed_client, config):  # noqa: F811 -- imported fixture
    base = "/istota/api/settings/credentials"
    response = await signed_client.get(base)
    assert response.status_code == 200
    body = response.json()
    assert body["credentials"][0]["name"] == "portal"
    assert body["credentials"][0]["grant"] is None
    assert "fixture-password" not in response.text
    assert body["grant_existing_available"] is True
    response = await signed_client.put(base + "/portal", json={}, headers={"Origin": "https://example.com"})
    assert response.status_code == 200
    assert response.json()["grant"]["allow_scheduled"] is False
    assert "methods" not in response.json()["grant"]
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT user_id FROM credential_grants").fetchone()[0] == "alice"
    response = await signed_client.put(base + "/portal", json={"scope_mode": "rooms", "rooms": ["foreign"]},
                                      headers={"Origin": "https://example.com"})
    assert response.status_code == 400
    response = await signed_client.delete(base + "/portal", headers={"Origin": "https://example.com"})
    assert response.status_code == 200


async def test_grant_mutations_require_csrf(signed_client):
    base = "/istota/api/settings/credentials"
    for method, suffix in [("put", "/portal"), ("delete", "/portal"), ("post", "/grant-existing")]:
        kwargs = {"json": {}} if method == "put" else {}
        response = await getattr(signed_client, method)(base + suffix, **kwargs)
        assert response.status_code == 403
    response = await signed_client.post(base + "/grant-existing", headers={"Origin": "https://example.com"})
    assert response.json()["count"] == 1
    assert (await signed_client.get(base)).json()["grant_existing_available"] is False


async def test_credentials_require_login(client):  # noqa: F811 -- imported fixture
    for method, suffix in [("get", ""), ("put", "/portal"), ("delete", "/portal"),
                           ("delete", "/portal/value"), ("post", "/grant-existing")]:
        kwargs = {"json": {}} if method == "put" else {}
        response = await getattr(client, method)("/istota/api/settings/credentials" + suffix,
                                                headers={"Origin": "https://example.com"}, **kwargs)
        assert response.status_code == 401


async def test_vault_bare_domain_sync_delete_and_resync(signed_client, config, tmp_path):  # noqa: F811
    from istota.credentials.broker.bindings import get_binding
    from istota.credentials.broker.grants import get_grant
    from tests.test_kdbx_import_read import _new_db, _read

    kp, path = _new_db(tmp_path)
    kp.add_entry(kp.root_group, "portal", "alice", "fixture-password", url="portal.example.com")
    kp.save()
    read, _ = _read(path)
    _import_file(config.db_path, "alice", path)
    _import_file(config.db_path, "bob", path)
    base = "/istota/api/settings/credentials"
    origin = {"Origin": "https://example.com"}
    entries = (await signed_client.get(base)).json()["credentials"]
    assert {entry["name"] for entry in entries} == {"portal"}
    assert all(entry["hosts"] == ["portal.example.com"] for entry in entries)
    assert secrets_store.get_secret(config.db_path, "alice", "vault_entries", "portal_url") == "portal.example.com"
    assert (await signed_client.put(base + "/portal", json={}, headers=origin)).status_code == 200

    response = await signed_client.delete(base + "/portal/value", headers=origin)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "deleted": True}
    assert secrets_store.get_secret(config.db_path, "alice", "vault_entries", "portal") is None
    assert secrets_store.get_secret(config.db_path, "bob", "vault_entries", "portal") == "fixture-password"
    with db.get_db(config.db_path) as conn:
        assert get_binding(conn, "alice", "portal") is None
        assert get_grant(conn, "alice", "portal") is None
    entries = (await signed_client.get(base)).json()["credentials"]
    assert {entry["name"] for entry in entries} == set()

    _import_file(config.db_path, "alice", path)
    entries = (await signed_client.get(base)).json()["credentials"]
    restored = next(entry for entry in entries if entry["name"] == "portal")
    assert restored["hosts"] == ["portal.example.com"]
    assert restored["grant"] is None


async def test_delete_unbound_credential_requires_csrf(signed_client, config):  # noqa: F811
    secrets_store.upsert_secret(config.db_path, "alice", "vault_entries", "stale", "fixture-password")
    url = "/istota/api/settings/credentials/stale/value"
    assert (await signed_client.delete(url)).status_code == 403
    assert secrets_store.secret_exists(config.db_path, "alice", "vault_entries", "stale")
    response = await signed_client.delete(url, headers={"Origin": "https://example.com"})
    assert response.status_code == 200
    assert response.json()["deleted"] is True
    assert not secrets_store.secret_exists(config.db_path, "alice", "vault_entries", "stale")


async def test_delete_cannot_remove_a_git_account(signed_client, config, monkeypatch):  # noqa: F811
    from istota.credentials.broker.bindings import get_binding
    from istota.credentials.forge_accounts import Owner, load_accounts
    _connect_forges(config, monkeypatch, github="https://github.com")
    base = "/istota/api/settings/credentials"
    await signed_client.get(base)
    response = await signed_client.delete(base + "/forge.github/value",
                                          headers={"Origin": "https://example.com"})
    assert response.status_code == 400
    assert load_accounts(config, Owner("user", "alice"))["github"].token == "fixture-token"
    with db.get_db(config.db_path) as conn:
        assert get_binding(conn, "alice", "forge.github") is not None


async def test_rooms_and_forge_identity_are_checked(signed_client, config):  # noqa: F811 -- imported fixture
    base = "/istota/api/settings/credentials"
    config.developer.enabled = True
    config.developer.github_token = "operator-token"
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "Personal")
    data = (await signed_client.get(base)).json()
    assert [c["name"] for c in data["credentials"]] == ["portal"]
    assert data["rooms"] == [{"token": room.token, "name": "Personal"}]
    response = await signed_client.put(base + "/portal", json={"scope_mode": "rooms", "rooms": [room.token]},
                                      headers={"Origin": "https://example.com"})
    assert response.status_code == 200
    for payload in [{"methods": ["GET"]}, {"allow_scheduled": "false"}, {"user_id": "bob"}]:
        response = await signed_client.put(base + "/portal", json=payload, headers={"Origin": "https://example.com"})
        assert response.status_code == 400


async def test_a_grant_may_name_an_archived_room(signed_client, config):  # noqa: F811 -- imported fixture
    base = "/istota/api/settings/credentials"
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "Personal")
        db.set_room_archived_for(conn, room.token, "alice", True)
    assert (await signed_client.get(base)).json()["rooms"] == [{"token": room.token, "name": "Personal"}]
    response = await signed_client.put(base + "/portal", json={"scope_mode": "rooms", "rooms": [room.token]},
                                       headers={"Origin": "https://example.com"})
    assert response.status_code == 200
    assert response.json()["grant"]["rooms"] == [room.token]


async def test_deleted_room_can_be_removed_from_grant(signed_client, config):  # noqa: F811 -- imported fixture
    base = "/istota/api/settings/credentials"
    origin = {"Origin": "https://example.com"}
    with db.get_db(config.db_path) as conn:
        kept = db.create_web_chat_room(conn, "alice", "Personal")
        removed = db.create_web_chat_room(conn, "alice", "Old room")
    response = await signed_client.put(base + "/portal", headers=origin,
                                      json={"scope_mode": "rooms", "rooms": [kept.token, removed.token]})
    assert response.status_code == 200
    with db.get_db(config.db_path) as conn:
        db.delete_web_chat_room(conn, removed.id, "alice")
    data = (await signed_client.get(base)).json()
    assert data["rooms"] == [{"token": kept.token, "name": "Personal"}]
    assert removed.token in data["credentials"][0]["grant"]["rooms"]
    response = await signed_client.put(base + "/portal", headers=origin,
                                      json={"scope_mode": "rooms", "rooms": [kept.token]})
    assert response.status_code == 200
    assert response.json()["grant"]["rooms"] == [kept.token]


async def test_entry_fields_share_grant_and_http_override(signed_client, config, tmp_path):  # noqa: F811
    from istota.credentials.broker import grants
    from tests.test_kdbx_import_read import _new_db, _read
    kp, path = _new_db(tmp_path)
    kp.add_entry(kp.root_group, "portal", "alice", "fixture-password",
                 url="http://192.0.2.10:8080/login")
    kp.save()
    read, _ = _read(path)
    _import_file(config.db_path, "alice", path)
    base = "/istota/api/settings/credentials"
    origin = {"Origin": "https://example.com"}
    entries = (await signed_client.get(base)).json()["credentials"]
    assert [entry["name"] for entry in entries] == ["portal"]
    assert entries[0]["hosts"] == ["http://192.0.2.10:8080"]
    response = await signed_client.put(base + "/portal", json={}, headers=origin)
    assert response.status_code == 200
    assert response.json()["grant"]["allow_http"] is False
    with db.get_db(config.db_path) as conn:
        task = db.create_task(conn, user_id="alice", prompt="test", source_type="talk",
                              conversation_token="room-a")
        grants.ensure_credential_grants(conn, task, "alice")
        assert grants.check_credential_grant(conn, task, "alice", "portal_username",
            "http://192.0.2.10:8080", "authorization") == "credential_https_required"
    response = await signed_client.put(base + "/portal", json={"allow_http": True}, headers=origin)
    assert response.status_code == 200
    with db.get_db(config.db_path) as conn:
        assert grants.check_credential_grant(conn, task, "alice", "portal_username",
            "http://192.0.2.10:8080", "authorization") == "credential_changed"
        task = db.create_task(conn, user_id="alice", prompt="test", source_type="talk",
                              conversation_token="room-a")
        assert set(grants.ensure_credential_grants(conn, task, "alice")) == {"portal"}
        assert grants.check_credential_grant(conn, task, "alice", "portal_username",
            "http://192.0.2.10:8080", "authorization") is None
    await signed_client.delete(base + "/portal", headers=origin)
    with db.get_db(config.db_path) as conn:
        assert grants.check_credential_grant(conn, task, "alice", "portal_username",
            "http://192.0.2.10:8080", "authorization") == "credential_not_granted"


async def test_grouping_uses_entry_identity_with_custom_fields_and_no_password(signed_client, config, tmp_path):  # noqa: F811
    from tests.test_kdbx_import_read import _new_db, _read
    kp, path = _new_db(tmp_path)
    entry = kp.add_entry(kp.root_group, "service", "alice", "", url="https://service.example")
    entry.set_custom_property("api_token", "fixture-token")
    kp.add_entry(kp.root_group, "other_username", "", "fixture-other", url="https://other.example")
    kp.save()
    read, _ = _read(path)
    _import_file(config.db_path, "alice", path)
    base = "/istota/api/settings/credentials"
    entries = (await signed_client.get(base)).json()["credentials"]
    assert {entry["name"] for entry in entries} == {"portal", "service", "other_username"}
    response = await signed_client.put(base + "/service", json={}, headers={"Origin": "https://example.com"})
    assert response.status_code == 200
    response = await signed_client.delete(base + "/service/value", headers={"Origin": "https://example.com"})
    assert response.json()["deleted"] is True
    assert not secrets_store.secret_exists(config.db_path, "alice", "vault_entries", "service_api_token")
    assert secrets_store.secret_exists(config.db_path, "alice", "vault_entries", "other_username")


@pytest.mark.parametrize("enabled", [True, False])
async def test_list_reports_broker_and_add_availability(signed_client, config, enabled):  # noqa: F811
    config.security.credential_broker.enabled = enabled
    body = (await signed_client.get("/istota/api/settings/credentials")).json()
    assert body["broker_enabled"] is enabled
    assert body["can_add"] is True
    assert body["add_blocked_reason"] == ""
    assert body["credentials"][0]["source"] == "local"


async def test_grant_save_refuses_through_the_shared_validator(signed_client):
    base = "/istota/api/settings/credentials/portal"
    origin = {"Origin": "https://example.com"}
    response = await signed_client.put(base, json={"scope_mode": "all", "extra": 1}, headers=origin)
    assert response.status_code == 400
    assert response.json()["detail"] == "unknown credential grant field"
    response = await signed_client.put(base, json={"rooms": "not-a-list"}, headers=origin)
    assert response.status_code == 400
    assert response.json()["detail"] == "room is not available to this user"


def _import_file(database, user, path):
    from istota.credentials import kdbx_import
    from tests.test_kdbx_import_read import PASSPHRASE
    data = path.read_bytes()
    preview = kdbx_import.preview(database, user, data, PASSPHRASE)
    selected = [i.name for i in preview.items if i.status in ("new", "changed")]
    if selected:
        kdbx_import.apply(database, user, data, PASSPHRASE, selected=selected,
                          expected_digest=preview.digest, actor="import")


def _connect_forges(config, monkeypatch, **forges):  # noqa: F811
    """alice's own Git accounts, by forge and address; the rest of hers go."""
    from istota.credentials import forge_accounts
    from istota.sandbox import service_http

    config.developer.enabled = True
    monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: [])
    alice = forge_accounts.Owner("user", "alice")
    with db.get_db(config.db_path) as conn:
        for forge in ("gitlab", "github"):
            if forge in forges:
                forge_accounts.save_account(
                    conn, config, alice, forge, {"url": forges[forge], "token": "fixture-token"}, actor="alice")
            else:
                forge_accounts.delete_account(conn, config, alice, forge, actor="alice")


def _forge_hosts(body):
    return {row["name"]: row["hosts"] for row in body["credentials"] if row["name"].startswith("forge.")}


async def test_the_list_does_not_wait_for_a_writer(signed_client, config, monkeypatch):  # noqa: F811
    """The page only reads once the forge bindings are stored (#1434)."""
    url = "/istota/api/settings/credentials"
    _connect_forges(config, monkeypatch, gitlab="https://gitlab.com")
    first = (await signed_client.get(url)).json()
    assert _forge_hosts(first) == {"forge.gitlab": ["gitlab.com"]}

    holder = sqlite3.connect(config.db_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        response = await asyncio.wait_for(signed_client.get(url), timeout=5)
    finally:
        holder.close()
    assert response.json() == first


async def test_the_list_writes_nothing(signed_client, config):  # noqa: F811
    """Nor an access time: describing a credential is not using it."""
    from istota.credentials import generated, local

    with db.get_db(config.db_path) as conn:
        local.create(conn, "alice", local.LocalCredential(
            name="shop", value="fixture-password", url="https://shop.example.com"))
        generated.create(conn, "alice", name="generated_site", username="alice",
                         password="fixture-password", url="https://site.example.com")
        generated.set_recovery(conn, "alice", "generated_site", "abcd1234\nefgh5678", fmt="codes")
        conn.execute("UPDATE secrets SET last_accessed_at = NULL")
    url = "/istota/api/settings/credentials"
    await signed_client.get(url)  # the one-time grant of readable credentials
    watcher = sqlite3.connect(config.db_path)
    try:
        before = watcher.execute("PRAGMA data_version").fetchone()
        rows = {row["name"]: row for row in (await signed_client.get(url)).json()["credentials"]}
        assert watcher.execute("PRAGMA data_version").fetchone() == before
        assert watcher.execute(
            "SELECT COUNT(*) FROM secrets WHERE last_accessed_at IS NOT NULL").fetchone() == (0,)
    finally:
        watcher.close()
    assert rows["shop"]["url"] == "https://shop.example.com"
    assert rows["generated_site"]["recovery_remaining"] == 2


async def test_the_list_follows_the_users_accounts(signed_client, config, monkeypatch):  # noqa: F811
    url = "/istota/api/settings/credentials"

    async def listed():
        return _forge_hosts((await signed_client.get(url)).json())

    # The operator's own account is nobody's, an admin included.
    config.developer.enabled = True
    config.developer.gitlab_token = config.developer.github_token = "operator-token"
    assert await listed() == {}
    _connect_forges(config, monkeypatch, gitlab="https://gitlab.com", github="https://github.com")
    assert await listed() == {"forge.gitlab": ["gitlab.com"],
                              "forge.github": ["api.github.com", "github.com"]}
    _connect_forges(config, monkeypatch, gitlab="https://git.example.com")
    assert await listed() == {"forge.gitlab": ["git.example.com"]}
    # A binding that is out of step is put right from the account.
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM credential_bindings WHERE source='config'")
    assert await listed() == {"forge.gitlab": ["git.example.com"]}
    config.admin_users = {"bob"}
    assert await listed() == {"forge.gitlab": ["git.example.com"]}


async def test_a_refused_save_keeps_nothing(signed_client, config, monkeypatch):  # noqa: F811
    """The forge rows and the grant are one transaction, so neither is kept."""
    _connect_forges(config, monkeypatch, gitlab="https://gitlab.com")
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM credential_bindings WHERE source='config'")
        conn.execute("DELETE FROM credential_grants")
    response = await signed_client.put(
        "/istota/api/settings/credentials/forge.gitlab",
        json={"scope_mode": "rooms", "rooms": ["foreign"]}, headers={"Origin": "https://example.com"})
    assert response.status_code == 400
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM credential_bindings WHERE source='config'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM credential_grants").fetchone()[0] == 0
