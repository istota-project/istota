"""A disabled owner is no owner to the last-owner guard or the admin flag (#1191).

Every gate already read owners with the live rule (`db._live_group_member_sql`
excludes a disabled identity), except the two places that decide whether a
group still has an owner: the guard in `service.change_membership` and the
admin `needs_owner` flag. Both counted a disabled owner, so the last enabled
owner could leave without a replacement and the admin page said nothing while
the group's rooms went silent. Disabling a group's last enabled owner is
allowed, and the admins are told.
"""

import pytest

from istota import db, user_profiles
from istota.groups import routes, service
from istota.groups.policy import GroupError
from istota.groups.rooms import create_group_room
from istota.rooms import speech_gate
from istota.transport.ingest import record_inbound
from istota.webui import auth

from .test_group_room_revocation import config  # noqa: F401


@pytest.fixture
def admins(tmp_path, monkeypatch):
    path = tmp_path / "admins"
    path.write_text("dana\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(path))
    return path


def _rev(conn):
    return db.get_group(conn, "team", include_archived=True)["revision"]


def _setup(config, *, members=("bob",)):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        service.create_group(conn, config, "team", actor_id="admin", is_admin=True,
                             expected_revision=0, owners=["alice", "carol"],
                             display_name="Team", kind="team")
        for member in members:
            service.change_membership(conn, config, "team", member, actor_id="alice",
                                      expected_revision=_rev(conn), role="member",
                                      acknowledge_history=True)
        token = create_group_room(conn, "alice", "team", "Planning",
                                  "req-00000003")["room"].token
        conn.execute("INSERT INTO web_auth_identities (user_id, email, disabled) "
                     "VALUES ('carol', 'carol@example.com', 1)")
        conn.commit()
    return token


def test_the_last_enabled_owner_cannot_leave_while_members_remain(config):  # noqa: F811
    _setup(config)
    with db.get_db(config.db_path) as conn:
        with pytest.raises(GroupError) as raised:
            service.change_membership(conn, config, "team", "alice", actor_id="alice",
                                      expected_revision=_rev(conn), role=None)
    assert raised.value.code == "last_owner"


def test_a_replacement_lets_the_last_enabled_owner_leave(config):  # noqa: F811
    _setup(config)
    with db.get_db(config.db_path) as conn:
        service.change_membership(conn, config, "team", "alice", actor_id="alice",
                                  expected_revision=_rev(conn), role=None,
                                  replacement_owner="bob")
        assert db.live_group_owners(conn, "team") == ["bob"]


def test_with_only_disabled_members_left_the_last_enabled_owner_may_go(config):  # noqa: F811
    # Nobody left could be appointed (a disabled user is refused as a
    # replacement), so the guard would otherwise hold alice forever.
    _setup(config, members=())
    with db.get_db(config.db_path) as conn:
        service.change_membership(conn, config, "team", "alice", actor_id="alice",
                                  expected_revision=_rev(conn), role=None)
        assert db.list_group_members(conn, "team") == ["carol"]


def test_a_group_whose_owners_are_all_disabled_needs_an_owner(config):  # noqa: F811
    token = _setup(config)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_auth_identities SET disabled = 1")
        conn.execute("INSERT INTO web_auth_identities (user_id, email, disabled) "
                     "VALUES ('alice', 'alice@example.com', 1)")
        conn.commit()
        result = record_inbound(
            conn, config, surface="web", surface_ref=token, user_id="bob",
            text="what's the plan?", source_type="web", output_target="room",
            addressed_to_bot=True,
        )
        rung = conn.execute("SELECT rung FROM speech_gate_decisions WHERE message_id = ?",
                            (result.message_id,)).fetchone()[0]
        listing = routes._list(conn, config, "admin", admin=True)
        detail = routes._detail(conn, config, "admin", "team", admin=True)
    team = next(g for g in listing["groups"] if g["group_id"] == "team")
    assert rung == speech_gate.RUNG_HOST_LOST and result.outcome == "recorded"
    assert team["needs_owner"] and detail["needs_owner"]


def test_disabling_the_last_enabled_owner_is_allowed_and_the_admins_are_told(config, admins):  # noqa: F811
    for name in ("alice", "bob", "carol", "dana"):
        user_profiles.ensure_profile(config.db_path, name)
    _setup(config)
    auth.upsert_identity(config.db_path, "alice", "alice@example.com")

    auth.set_disabled(config.db_path, "alice", True)

    with db.get_db(config.db_path) as conn:
        alerts = conn.execute(
            "SELECT user_id, body FROM notifications WHERE dedup_key = 'group-needs-owner:team'"
        ).fetchall()
        flagged = service.needs_owner(conn, db.get_group(conn, "team"))
        members = db.list_group_members(conn, "team")
    assert flagged
    assert [a["user_id"] for a in alerts] == ["dana"]
    assert "alice was disabled" in alerts[0]["body"]
    assert "alice" in members, "a disable ends no membership; re-enabling restores it"


def test_disabling_an_owner_with_an_enabled_co_owner_tells_nobody(config, admins):  # noqa: F811
    for name in ("alice", "bob", "carol", "dana"):
        user_profiles.ensure_profile(config.db_path, name)
    with db.get_db(config.db_path) as conn:
        service.create_group(conn, config, "team", actor_id="admin", is_admin=True,
                             expected_revision=0, owners=["alice", "bob"],
                             display_name="Team", kind="team")
    auth.upsert_identity(config.db_path, "alice", "alice@example.com")

    auth.set_disabled(config.db_path, "alice", True)

    with db.get_db(config.db_path) as conn:
        alerts = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE dedup_key LIKE 'group-needs-owner:%'").fetchone()[0]
    assert alerts == 0


def test_taking_out_an_owner_already_disabled_is_never_refused(config):  # noqa: F811
    _setup(config)
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO web_auth_identities (user_id, email, disabled) "
                     "VALUES ('alice', 'alice@example.com', 1)")
        conn.commit()
        # No live owner either way, so carol's removal lowers no count.
        service.change_membership(conn, config, "team", "carol", actor_id="admin",
                                  is_admin=True, expected_revision=_rev(conn), role=None)
        assert db.list_group_members(conn, "team") == ["alice", "bob"]


def test_the_last_enabled_owner_leaving_disabled_members_tells_the_admins(config, admins):  # noqa: F811
    for name in ("alice", "bob", "carol", "dana"):
        user_profiles.ensure_profile(config.db_path, name)
    _setup(config, members=())
    with db.get_db(config.db_path) as conn:
        service.change_membership(conn, config, "team", "alice", actor_id="alice",
                                  expected_revision=_rev(conn), role=None)
        alerts = conn.execute(
            "SELECT user_id, body FROM notifications WHERE dedup_key = 'group-needs-owner:team'"
        ).fetchall()
    assert [a["user_id"] for a in alerts] == ["dana"]
    assert "alice left the group" in alerts[0]["body"]


def test_admin_briefings_name_only_enabled_owners(config):  # noqa: F811
    from istota.briefings import admin_routes

    _setup(config)
    with db.get_db(config.db_path) as conn:
        assert admin_routes._group_owners(conn, "team") == ["alice"]
