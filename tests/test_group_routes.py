"""Group management through the host app, signed sessions and real SQLite."""
import base64
import json

import pytest
from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner

from istota import db, user_profiles
from istota.config import Config, SiteConfig, WebConfig
from istota.webui import auth as web_auth

BASE = "/istota/api"
WRITES = [
    ("PATCH", "/groups/family"), ("PUT", "/groups/family/members/carol"),
    ("DELETE", "/groups/family/members/bob"), ("POST", "/admin/groups"),
    ("PATCH", "/admin/groups/family"), ("POST", "/admin/groups/family/archive"),
    ("POST", "/groups/family/rooms"),
]
READS = ["/groups", "/groups/family", "/groups/family/user-options", "/groups/family/rooms",
         "/admin/groups", "/admin/groups/family", "/admin/groups/user-options"]


@pytest.fixture
def configured(db_path, monkeypatch):
    from istota.webui import app as mod
    config = Config(db_path=db_path, site=SiteConfig(hostname="example.com"),
                    web=WebConfig(auth=["nextcloud"]), admin_users={"admin"})
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    for name in ("admin", "alice", "bob", "carol", "disabled"):
        user_profiles.ensure_profile(db_path, name, display_name=name.title())
    web_auth.upsert_identity(db_path, "disabled", "disabled@example.com")
    web_auth.set_disabled(db_path, "disabled", True)
    with db.get_db(db_path) as conn:
        db.create_group(conn, "family", kind="family", display_name="Family", created_by="admin")
        db.add_group_member(conn, "family", "alice", role="owner", added_by="admin")
        db.add_group_member(conn, "family", "bob", added_by="alice")
        db.create_group(conn, "private", kind="team", display_name="Private", created_by="admin")
        db.add_group_member(conn, "private", "carol", role="owner", added_by="admin")
        visible = db.create_web_chat_room(conn, "alice", "Visible")
        hidden = db.create_web_chat_room(conn, "carol", "Hidden")
        db.set_room_group(conn, visible.token, "family")
        db.set_room_group(conn, hidden.token, "family")
    return mod


def session(client, mod, username):
    identity = web_auth.get_identity(mod._config.db_path, username)
    data = {"user": {"username": username}, "auth": {
        "method": "nextcloud", "epoch": identity.credential_epoch if identity else 0}}
    secret = mod._session_secret
    value = TimestampSigner(str(secret)).sign(base64.b64encode(json.dumps(data).encode())).decode()
    client.cookies.set("istota_session", value, domain="example.com", path="/istota/")


@pytest.fixture
async def client(configured):
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://example.com",
                           headers={"origin": "https://example.com"}) as client:
        session(client, configured, "alice")
        yield client


async def test_member_listing_detail_and_room_visibility(client):
    response = await client.get(BASE + "/groups")
    assert response.status_code == 200
    groups = response.json()["groups"]
    assert [g["group_id"] for g in groups] == ["family"]
    assert set(groups[0]) == {"group_id", "display_name", "kind", "role", "revision", "capabilities", "system_key"}
    assert groups[0]["role"] == "owner" and groups[0]["revision"] == 0
    assert groups[0]["capabilities"]["edit_memory"]
    detail = (await client.get(BASE + "/groups/family")).json()
    assert [(m["user_id"], m["display_name"]) for m in detail["members"]] == [("alice", "Alice"), ("bob", "Bob")]
    assert [r["name"] for r in detail["rooms"]] == ["Visible"]
    assert "carol" not in json.dumps(detail) and "history" not in detail
    assert "@" not in json.dumps(detail)


@pytest.mark.parametrize("method,path", [("GET", p) for p in READS] + WRITES)
async def test_session_required(client, method, path):
    client.cookies.clear()
    assert (await client.request(method, BASE + path, json={})).status_code == 401


@pytest.mark.parametrize("method,path", WRITES)
@pytest.mark.parametrize("origin", ["", "https://other.example.com"])
async def test_writes_require_real_origin_guard(client, configured, method, path, origin):
    session(client, configured, "admin")
    assert (await client.request(method, BASE + path, json={}, headers={"origin": origin})).status_code == 403


@pytest.mark.parametrize("method,suffix,payload", [
    ("GET", "", None), ("PATCH", "", {"revision": 0, "display_name": "Changed"}),
    ("GET", "/user-options", None),
    ("PUT", "/members/carol", {"revision": 0, "role": "member", "acknowledge_history": True}),
    ("DELETE", "/members/bob", {"revision": 0}),
    ("GET", "/rooms", None),
    ("POST", "/rooms", {"name": "Planning", "request_id": "req-00000001", "revision": 0}),
])
async def test_member_routes_hide_unknown_archived_and_nonmember_groups(client, configured, method, suffix, payload):
    with db.get_db(configured._config.db_path) as conn:
        db.create_group(conn, "archived", kind="group", display_name="Archived", created_by="admin")
        db.add_group_member(conn, "archived", "alice", added_by="admin")
        db.archive_group(conn, "archived")
    responses = [await client.request(method, BASE + f"/groups/{gid}" + suffix, json=payload)
                 for gid in ("missing", "private", "archived")]
    assert [r.status_code for r in responses] == [404] * 3
    assert responses[0].json() == responses[1].json() == responses[2].json()
    session(client, configured, "admin")
    assert (await client.request(method, BASE + "/groups/family" + suffix, json=payload)).status_code == 404


async def test_member_cannot_manage_or_enumerate_users_but_can_leave(client, configured):
    session(client, configured, "bob")
    assert (await client.get(BASE + "/groups/family/user-options")).status_code == 403
    assert (await client.patch(BASE + "/groups/family", json={"revision": 0, "display_name": "X"})).status_code == 403
    assert (await client.put(BASE + "/groups/family/members/carol", json={"revision": 0, "role": "owner"})).status_code == 403
    assert (await client.request("DELETE", BASE + "/groups/family/members/bob", json={"revision": 0})).status_code == 200
    assert (await client.get(BASE + "/groups/family")).status_code == 404
    assert (await client.get(BASE + "/groups")).json() == {"groups": []}


async def test_history_acknowledgement_revision_and_rejoin(client, configured):
    url = BASE + "/groups/family/members/carol"
    payload = {"revision": 0, "role": "member"}
    response = await client.put(url, json=payload)
    assert response.status_code == 409
    assert response.json()["disclosure"] == {
        "memory": "Groups/family/GROUP.md", "rooms": [],
        "briefings": ["All retained group briefing editions, including those published before joining"],
        "files": "Groups/family/: every member can add, change and delete these files",
    }
    with db.get_db(configured._config.db_path) as conn:
        assert not db.is_group_member(conn, "family", "carol")
        assert conn.execute("SELECT COUNT(*) FROM group_events").fetchone()[0] == 0
    payload["acknowledge_history"] = True
    assert (await client.put(url, json=payload)).json()["revision"] == 1
    assert (await client.patch(BASE + "/groups/family", json={"revision": 0, "kind": "team"})).status_code == 409
    assert (await client.request("DELETE", url, json={"revision": 1})).status_code == 200
    payload["revision"] = 2
    assert (await client.put(url, json=payload)).status_code == 200
    session(client, configured, "admin")
    detail = (await client.get(BASE + "/admin/groups/family")).json()
    rows = [row for row in detail["history"] if row["user_id"] == "carol"]
    assert len(rows) == 2 and rows[0]["ended_at"] and rows[1]["ended_at"] is None
    assert [e["event_type"] for e in detail["events"]] == ["member_added", "member_removed", "member_added"]


async def test_owner_replacement_and_admin_recovery_archive(client, configured):
    url = BASE + "/groups/family/members/alice"
    assert (await client.request("DELETE", url, json={"revision": 0})).json()["error"] == "last_owner"
    assert (await client.request("DELETE", url, json={"revision": 0, "replacement_owner": "bob"})).status_code == 200
    with db.get_db(configured._config.db_path) as conn:
        db.create_group(conn, "legacy", kind="group", display_name="Legacy", created_by="alice")
        db.add_group_member(conn, "legacy", "alice", added_by="admin")
    session(client, configured, "admin")
    groups = (await client.get(BASE + "/admin/groups")).json()["groups"]
    assert next(g for g in groups if g["group_id"] == "legacy")["needs_owner"]
    response = await client.patch(BASE + "/admin/groups/legacy", json={"revision": 0, "user_id": "alice", "role": "owner"})
    assert response.status_code == 200 and response.json()["revision"] == 1
    assert (await client.post(BASE + "/admin/groups/legacy/archive", json={"revision": 1})).status_code == 409
    assert (await client.post(BASE + "/admin/groups/legacy/archive", json={"revision": 1, "confirm": True})).status_code == 200
    assert (await client.get(BASE + "/admin/groups/legacy")).json()["archived_at"]
    session(client, configured, "alice")
    assert (await client.get(BASE + "/groups/legacy")).status_code == 404


async def test_create_and_enabled_user_options(client, configured):
    options = (await client.get(BASE + "/groups/family/user-options")).json()["users"]
    assert {u["user_id"] for u in options} == {"admin", "alice", "bob", "carol"}
    assert all(set(u) == {"user_id", "display_name"} for u in options)
    session(client, configured, "admin")
    assert (await client.get(BASE + "/admin/groups/user-options")).json()["users"] == options
    payload = {"group_id": "new", "display_name": "New", "owners": ["alice"], "revision": 0}
    response = await client.post(BASE + "/admin/groups", json=payload)
    assert response.status_code == 200
    assert response.json()["storage_available"] is False
    assert (await client.get(BASE + "/groups")).json() == {"groups": []}
    for owners in (["disabled"], ["unknown"], []):
        payload.update(group_id="invalid", owners=owners)
        assert (await client.post(BASE + "/admin/groups", json=payload)).status_code == 422


@pytest.mark.parametrize("method,path", [("GET", p) for p in READS if p.startswith("/admin/")] + [w for w in WRITES if w[1].startswith("/admin/")])
async def test_admin_routes_fail_closed(client, configured, method, path):
    assert (await client.request(method, BASE + path, json={})).status_code == 403
    session(client, configured, "admin")
    configured._config.admin_users = set()
    assert (await client.request(method, BASE + path, json={})).status_code == 403


@pytest.mark.parametrize("payload", [[], {"revision": True}, {"revision": "0"}, {"revision": 0, "display_name": None},
                                     {"revision": 0, "is_admin": True}, {"revision": 0, "group_id": "other"}])
async def test_strict_payloads(client, payload):
    assert (await client.patch(BASE + "/groups/family", json=payload)).status_code == 422


async def test_bounded_stream_and_invalid_json(client, configured):
    async def body(size):
        yield b"{" + b" " * size
    # The route's own cap, then the app's, which answers before the stream ends.
    assert (await client.patch(BASE + "/groups/family", content=body(64 * 1024))).status_code == 413

    async def endless():
        yield b"{" + b" " * configured.API_BODY_LIMIT
        pytest.fail("body consumed beyond cap")
    assert (await client.patch(BASE + "/groups/family", content=endless())).status_code == 413
    assert (await client.patch(BASE + "/groups/family", content=b"{bad")).status_code == 422


async def test_disabled_session_and_live_navigation(client, configured):
    assert (await client.get(BASE + "/me")).json()["features"]["groups"] is True
    session(client, configured, "admin")
    assert (await client.get(BASE + "/me")).json()["features"]["groups"] is True
    session(client, configured, "bob")
    with db.get_db(configured._config.db_path) as conn:
        db.end_group_membership(conn, "family", "bob", ended_by="alice")
    assert (await client.get(BASE + "/me")).json()["features"]["groups"] is False
    session(client, configured, "disabled")
    assert (await client.get(BASE + "/groups")).status_code == 401


async def test_new_profile_and_disabled_membership_target_are_live(client, configured):
    user_profiles.ensure_profile(configured._config.db_path, "dana", display_name="Dana")
    options = (await client.get(BASE + "/groups/family/user-options")).json()["users"]
    assert {"user_id": "dana", "display_name": "Dana"} in options
    payload = {"revision": 0, "role": "member", "acknowledge_history": True}
    assert (await client.put(BASE + "/groups/family/members/dana", json=payload)).status_code == 200
    web_auth.upsert_identity(configured._config.db_path, "carol", "carol@example.com")
    web_auth.set_disabled(configured._config.db_path, "carol", True)
    payload["revision"] = 1
    assert (await client.put(BASE + "/groups/family/members/carol", json=payload)).status_code == 422


async def test_member_detail_marks_the_members_the_server_will_not_appoint(client, configured):
    # #1269: the replacement-owner picker filters on this flag, so it must be
    # the rule `change_membership` applies to a replacement owner.
    with db.get_db(configured._config.db_path) as conn:
        db.add_group_member(conn, "family", "disabled", added_by="alice")
    flags = {m["user_id"]: m["disabled"] for m in (await client.get(BASE + "/groups/family")).json()["members"]}
    assert flags == {"alice": False, "bob": False, "disabled": True}
    session(client, configured, "admin")
    admin = (await client.get(BASE + "/admin/groups/family")).json()["members"]
    assert {m["user_id"]: m["disabled"] for m in admin} == flags
    session(client, configured, "alice")
    url = BASE + "/groups/family/members/alice"
    refused = await client.request("DELETE", url, json={"revision": 0, "replacement_owner": "disabled"})
    assert refused.status_code == 422 and refused.json()["error"] == "invalid_user"
    assert (await client.request("DELETE", url, json={"revision": 0, "replacement_owner": "bob"})).status_code == 200


async def test_admin_patch_rejects_mixed_operations_without_partial_edit(client, configured):
    session(client, configured, "admin")
    response = await client.patch(BASE + "/admin/groups/family", json={
        "revision": 0, "display_name": "Changed", "user_id": "bob", "role": "owner"})
    assert response.status_code == 422
    with db.get_db(configured._config.db_path) as conn:
        assert db.get_group(conn, "family")["display_name"] == "Family"
        assert db.get_group(conn, "family")["revision"] == 0


@pytest.mark.parametrize("method,path", WRITES)
async def test_all_writes_reject_unknown_authority_fields(client, configured, method, path):
    session(client, configured, "admin")
    response = await client.request(method, BASE + path, json={"revision": 0, "is_operator": True})
    assert response.status_code == 422


async def test_system_group_capabilities_and_write_refusals(client, configured):
    from istota.groups.system import refresh_all_users
    refresh_all_users(configured._config, provision=True)
    with db.get_db(configured._config.db_path) as conn:
        gid = conn.execute("SELECT group_id FROM groups WHERE system_key = 'all_users'").fetchone()["group_id"]
    detail = (await client.get(BASE + f"/groups/{gid}")).json()
    assert detail["system_key"] == "all_users"
    assert not detail["capabilities"]["leave"] and not detail["capabilities"]["author_briefings"]
    assert "disabled" not in {m["user_id"] for m in detail["members"]}
    revision = detail["revision"]
    response = await client.request("DELETE", BASE + f"/groups/{gid}/members/alice", json={"revision": revision})
    assert response.status_code == 403 and response.json()["error"] == "automatic_membership"
    session(client, configured, "admin")
    detail = (await client.get(BASE + f"/admin/groups/{gid}")).json()
    assert not detail["needs_owner"] and detail["capabilities"]["author_briefings"]
    public_detail = (await client.get(BASE + f"/groups/{gid}")).json()
    assert public_detail["capabilities"]["author_briefings"]
    response = await client.patch(BASE + f"/admin/groups/{gid}", json={"revision": revision, "user_id": "alice", "role": "owner"})
    assert response.status_code == 403 and response.json()["error"] == "automatic_membership"
    response = await client.post(BASE + f"/admin/groups/{gid}/archive", json={"revision": revision, "confirm": True})
    assert response.status_code == 403 and response.json()["error"] == "system_group"
    assert (await client.patch(BASE + f"/admin/groups/{gid}", json={"revision": revision, "system_key": None})).status_code == 422


# --- file activity -----------------------------------------------------------

def _file_events(db_path):
    from istota.groups.files import record_file_event
    config = Config(db_path=db_path)
    assert record_file_event(config, "family", "alice", "file_uploaded", "itinerary.pdf", size=3)
    with db.get_db(db_path) as conn:
        conn.execute("INSERT INTO group_events (group_id, actor_id, event_type, details_json) "
                     "VALUES ('family', 'alice', 'renamed', ?)", (json.dumps({"display_name": "Fam"}),))
        conn.commit()
    assert record_file_event(config, "family", "alice", "folder_created", "Plans")
    assert record_file_event(config, "family", "bob", "file_edited", "Plans/packing.md")
    assert record_file_event(config, "private", "carol", "file_uploaded", "carol-only.txt", size=1)


async def test_member_detail_lists_file_activity_newest_first(client, configured):
    _file_events(configured._config.db_path)
    with db.get_db(configured._config.db_path) as conn:
        revision = db.get_group(conn, "family")["revision"]
    detail = (await client.get(BASE + "/groups/family")).json()
    activity = [(e["event_type"], e["path"], e["size"], e["actor_id"], e["display_name"])
                for e in detail["file_activity"]]
    assert activity == [
        ("file_edited", "Plans/packing.md", None, "bob", "Bob"),
        ("folder_created", "Plans", None, "alice", "Alice"),
        ("file_uploaded", "itinerary.pdf", 3, "alice", "Alice"),
    ]
    assert all(e["created_at"] and e["id"] for e in detail["file_activity"])
    assert "carol-only" not in json.dumps(detail) and "events" not in detail
    assert detail["revision"] == revision
    assert detail["disclosure"]["files"] == "Groups/family/: every member can add, change and delete these files"


async def test_member_detail_survives_a_broken_activity_read(client, configured, monkeypatch, caplog):
    import sqlite3
    from istota.groups import files

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("no such table")

    monkeypatch.setattr(files, "recent_file_events", broken)
    response = await client.get(BASE + "/groups/family")
    assert response.status_code == 200 and response.json()["file_activity"] == []
    assert "group_file_activity_failed group=family" in caplog.text


async def test_admin_detail_shows_file_events_without_names(client, configured):
    _file_events(configured._config.db_path)
    session(client, configured, "admin")
    detail = (await client.get(BASE + "/admin/groups/family")).json()
    events = [(e["event_type"], e["actor_id"], e["details"]) for e in detail["events"]]
    assert events == [
        ("file_uploaded", "alice", {}), ("renamed", "alice", {"display_name": "Fam"}),
        ("folder_created", "alice", {}), ("file_edited", "bob", {}),
    ]
    assert "itinerary" not in json.dumps(detail) and "packing" not in json.dumps(detail)
    assert "file_activity" not in detail


async def test_admin_detail_events_are_the_newest_500(client, configured):
    with db.get_db(configured._config.db_path) as conn:
        conn.executemany("INSERT INTO group_events (group_id, actor_id, event_type, details_json) "
                         "VALUES ('family', 'alice', 'renamed', ?)",
                         [(json.dumps({"n": n}),) for n in range(505)])
        conn.commit()
    session(client, configured, "admin")
    events = (await client.get(BASE + "/admin/groups/family")).json()["events"]
    assert [e["details"]["n"] for e in events] == list(range(5, 505))


async def test_group_times_are_sent_as_utc_instants(client, configured):
    # Stored naive UTC must reach the browser marked Z, or it is read as local time (#1208).
    from istota.groups.files import record_file_event
    stamp, sent = "2026-12-11 15:00:00", "2026-12-11T15:00:00Z"
    config = configured._config
    assert record_file_event(config, "family", "alice", "folder_created", "Plans")
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE groups SET created_at = ?", (stamp,))
        conn.execute("UPDATE groups SET archived_at = ? WHERE group_id = 'private'", (stamp,))
        conn.execute("UPDATE group_members SET added_at = ?, ended_at = ? WHERE user_id = 'bob'", (stamp, stamp))
        conn.execute("UPDATE group_events SET created_at = ?", (stamp,))
        conn.commit()
    activity = (await client.get(BASE + "/groups/family")).json()["file_activity"]
    assert [e["created_at"] for e in activity] == [sent]

    session(client, configured, "admin")
    groups = (await client.get(BASE + "/admin/groups")).json()["groups"]
    assert {(g["created_at"], g["archived_at"]) for g in groups} == {(sent, None), (sent, sent)}
    detail = (await client.get(BASE + "/admin/groups/family")).json()
    assert detail["created_at"] == sent
    bob = next(m for m in detail["history"] if m["user_id"] == "bob")
    assert (bob["added_at"], bob["ended_at"]) == (sent, sent)
    assert [e["created_at"] for e in detail["events"]] == [sent]
    renamed = await client.patch(BASE + "/admin/groups/family", json={"revision": 0, "display_name": "Fam"})
    assert renamed.json()["created_at"] == sent
    promoted = await client.patch(BASE + "/admin/groups/family",
                                  json={"revision": 1, "user_id": "alice", "role": "member"})
    assert promoted.status_code == 200 and promoted.json()["created_at"] == sent


@pytest.fixture
def lent(configured):
    """Bob's relic, shared with Family and by name with carol, who is not in it, and one that alice gets by name."""
    from istota.relics import store
    path = configured._config.db_path
    made = {}
    for slug, readers in (("chores", [("group", "family"), ("user", "carol")]), ("gift-list", [("user", "alice")])):
        relic = store.save(path, "bob", slug=slug, title=slug.title(), source_path=f"{slug}.html", content=b"<p>",
                           max_per_user=50)
        with db.get_db(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            store.share(conn, path, "bob", relic.id, digest=relic.digest, follows=False, days=None, via="web",
                        readers=[store.Reader(*reader) for reader in readers], by_link=False, together=False)
        made[slug] = relic.id
    store.save(path, "bob", slug="chores", title="Chores by age", source_path="chores.html", content=b"<p>new",
               max_per_user=50)
    return made


async def test_member_detail_lists_the_relics_shared_with_the_group(client, configured, lent):
    """The same for every member, its owner included, by the title that is served; and never to whom else."""
    listed = [{"id": lent["chores"], "title": "Chores", "address": f"/istota/relics/{lent['chores']}/",
               "owner": {"user_id": "bob", "display_name": "Bob"}, "expires_at": None}]
    for member in ("alice", "bob"):
        session(client, configured, member)
        detail = (await client.get(BASE + "/groups/family")).json()
        assert detail["relics"] == listed
        assert "carol" not in json.dumps(detail).lower()
    session(client, configured, "carol")
    assert (await client.get(BASE + "/groups/private")).json()["relics"] == []


async def test_admin_detail_does_not_say_what_is_shared(client, configured, lent):
    session(client, configured, "admin")
    answer = await client.get(BASE + "/admin/groups/family")
    assert answer.status_code == 200
    assert "relics" not in answer.json() and "chores" not in answer.text.lower()


async def test_member_detail_has_no_relics_where_they_are_switched_off(client, configured, lent):
    configured._config.relics.enabled = False
    assert "relics" not in (await client.get(BASE + "/groups/family")).json()


async def test_member_detail_lists_the_accounts_the_group_answers_for(client, configured):
    path = configured._config.db_path
    user_profiles.ensure_profile(path, "frontdesk", display_name="Front desk")
    user_profiles.update_profile(path, "frontdesk", answers_to="group:family")
    for member in ("alice", "bob"):
        session(client, configured, member)
        detail = (await client.get(BASE + "/groups/family")).json()
        assert detail["accounts"] == [{"account_id": "frontdesk", "label": "Front desk"}]
    session(client, configured, "carol")
    answer = await client.get(BASE + "/groups/private")
    assert answer.json()["accounts"] == [] and "frontdesk" not in answer.text
    session(client, configured, "admin")
    assert "frontdesk" not in (await client.get(BASE + "/admin/groups/family")).text
