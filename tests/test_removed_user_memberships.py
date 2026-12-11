"""Removing a user ends their room and group memberships (#1250).

`delete_profile` used to end only the All users membership. Every roster row,
web handle, host seat and ordinary group membership stayed under the id, so an
account re-created under it opened the previous person's rooms and owned their
groups, and until then the removed user still counted as a member and owner.
"""

import pytest

from istota import db, user_profiles
from istota.groups import routes, service
from istota.groups.rooms import create_group_room
from istota.rooms import policy as room_policy

from .test_group_room_revocation import config  # noqa: F401


@pytest.fixture
def admins(tmp_path, monkeypatch):
    path = tmp_path / "admins"
    path.write_text("dana\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(path))
    return path


def _rev(conn, group_id="team"):
    return db.get_group(conn, group_id, include_archived=True)["revision"]


def _profiles(path, *names):
    for name in names:
        user_profiles.ensure_profile(path, name)


def _team(conn, config, *, owners, members=()):  # noqa: F811
    service.create_group(conn, config, "team", actor_id="admin", is_admin=True,
                         expected_revision=0, owners=list(owners),
                         display_name="Team", kind="team")
    for member in members:
        service.change_membership(conn, config, "team", member, actor_id="admin",
                                  is_admin=True, expected_revision=_rev(conn),
                                  role="member", acknowledge_history=True)


def test_removed_user_rooms_and_groups_pass_to_a_recreated_account(config):  # noqa: F811
    path = config.db_path
    _profiles(path, "alice", "bob")
    with db.get_db(path) as conn:
        private = db.create_web_chat_room(conn, "alice", "diary")
        db.add_room_member(conn, private.token, "alice", acknowledged=True)
        conn.execute(
            "INSERT INTO messages (room_token, role, body, author_user_id, origin_surface) "
            "VALUES (?, 'user', 'a private line', 'alice', 'web')",
            (private.token,),
        )
        shared = db.create_web_chat_room(conn, "bob", "plans")
        db.add_room_member(conn, shared.token, "bob", acknowledged=True)
        db.add_web_room_member(conn, shared.token, "alice")
        conn.commit()
        _team(conn, config, owners=["alice"])

    assert user_profiles.delete_profile(path, "alice") is True
    user_profiles.ensure_profile(path, "alice")  # a new person, same id

    with db.get_db(path) as conn:
        rooms = [r.token for r in db.list_member_rooms(conn, "alice")]
        member_of_private = db.is_room_member(conn, private.token, "alice")
        owner = db.is_group_owner(conn, "team", "alice")
        handles = conn.execute(
            "SELECT COUNT(*) FROM web_chat_rooms WHERE user_id = 'alice'").fetchone()[0]
        shared_now = db.room_is_shared(conn, shared.token)
        transcript = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE room_token = ?", (private.token,)).fetchone()[0]
    assert (rooms, member_of_private, owner, handles) == ([], False, False, 0)
    assert not shared_now, "bob's room still counts the removed alice"
    # Ending a membership deletes nothing; the transcript is the archive's to take.
    assert transcript == 1


def test_a_removed_last_owner_leaves_the_group_flagged_and_admins_alerted(config, admins):  # noqa: F811
    path = config.db_path
    _profiles(path, "alice", "bob", "dana")
    with db.get_db(path) as conn:
        _team(conn, config, owners=["alice"], members=["bob"])

    # The last-owner guard refuses a member's leave; an operator's removal is never refused.
    assert user_profiles.delete_profile(path, "alice") is True

    with db.get_db(path) as conn:
        members = db.list_group_members(conn, "team")
        listing = routes._list(conn, config, "dana", admin=True)
        event = conn.execute(
            "SELECT event_type, details_json FROM group_events WHERE group_id = 'team' "
            "AND subject_user_id = 'alice' ORDER BY id DESC LIMIT 1").fetchone()
        alerts = conn.execute(
            "SELECT user_id, source, dedup_key FROM notifications WHERE dedup_key LIKE 'group-needs-owner:%'"
        ).fetchall()
    team = next(g for g in listing["groups"] if g["group_id"] == "team")
    assert members == ["bob"]
    assert team["needs_owner"]
    assert event["event_type"] == "member_removed" and "account_removed" in event["details_json"]
    assert [tuple(a) for a in alerts] == [("dana", "task_alert", "group-needs-owner:team")]


def test_a_removed_member_leaves_the_group_owned_rooms_and_their_host_seat(config, admins):  # noqa: F811
    path = config.db_path
    _profiles(path, "alice", "bob", "carol", "dana")
    with db.get_db(path) as conn:
        _team(conn, config, owners=["alice", "carol"], members=["bob"])
        token = create_group_room(conn, "alice", "team", "Planning", "req-00001250")["room"].token
        assert room_policy.current_host(conn, room_policy.ensure_policy(conn, token)) == "alice"
        conn.commit()

    user_profiles.delete_profile(path, "alice")

    with db.get_db(path) as conn:
        roster = db.list_room_members(conn, token)
        host = room_policy.current_host(conn, room_policy.get_policy(conn, token))
        alerts = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE dedup_key LIKE 'group-needs-owner:%'").fetchone()[0]
    assert "alice" not in roster and {"bob", "carol"} <= set(roster)
    assert host == "carol", "the remaining owner takes the host seat"
    assert alerts == 0, "carol still owns the group"


def test_the_removed_user_gives_up_hosting_a_room_they_made(config):  # noqa: F811
    path = config.db_path
    _profiles(path, "alice", "bob")
    with db.get_db(path) as conn:
        room = db.create_web_chat_room(conn, "alice", "plans")
        db.add_room_member(conn, room.token, "alice", acknowledged=True)
        db.add_web_room_member(conn, room.token, "bob")
        assert room_policy.ensure_policy(conn, room.token).host_user_id == "alice"
        conn.commit()

    user_profiles.delete_profile(path, "alice")
    user_profiles.ensure_profile(path, "alice")
    with db.get_db(path) as conn:
        # bob adds the new alice back: she is a member, never the old host.
        db.add_web_room_member(conn, room.token, "alice")
        host = room_policy.current_host(conn, room_policy.get_policy(conn, room.token))
    assert host is None



def test_a_disabled_co_owner_does_not_keep_the_group_owned(config, admins):  # noqa: F811
    path = config.db_path
    _profiles(path, "alice", "bob", "carol", "dana")
    with db.get_db(path) as conn:
        _team(conn, config, owners=["alice", "carol"], members=["bob"])
        conn.execute("INSERT INTO web_auth_identities (user_id, email, disabled) "
                     "VALUES ('carol', 'carol@example.com', 1)")
        conn.commit()

    user_profiles.delete_profile(path, "alice")

    with db.get_db(path) as conn:
        owners = db.live_group_owners(conn, "team")
        flagged = service.needs_owner(conn, db.get_group(conn, "team"))
        alerts = conn.execute(
            "SELECT user_id FROM notifications WHERE dedup_key = 'group-needs-owner:team'").fetchall()
    assert owners == []
    assert flagged
    assert [a["user_id"] for a in alerts] == ["dana"]


def test_with_no_named_admin_the_alert_goes_to_nobody(config, tmp_path, monkeypatch):  # noqa: F811
    path = config.db_path
    (tmp_path / "admins").write_text("someone-without-a-profile\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    _profiles(path, "alice", "bob")
    with db.get_db(path) as conn:
        _team(conn, config, owners=["alice"], members=["bob"])

    user_profiles.delete_profile(path, "alice")

    with db.get_db(path) as conn:
        alerts = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE dedup_key LIKE 'group-needs-owner:%'").fetchone()[0]
        flagged = service.needs_owner(conn, db.get_group(conn, "team"))
    # The body names a group and a person: never the everyone fallback.
    assert alerts == 0
    assert flagged


def test_a_room_with_no_policy_yet_does_not_hand_the_host_seat_back(config):  # noqa: F811
    path = config.db_path
    _profiles(path, "alice", "bob")
    with db.get_db(path) as conn:
        room = db.create_web_chat_room(conn, "alice", "plans")
        db.add_room_member(conn, room.token, "alice", acknowledged=True)
        db.add_web_room_member(conn, room.token, "bob")
        conn.commit()

    user_profiles.delete_profile(path, "alice")
    user_profiles.ensure_profile(path, "alice")
    with db.get_db(path) as conn:
        db.add_web_room_member(conn, room.token, "alice")
        host = room_policy.current_host(conn, room_policy.ensure_policy(conn, room.token))
    assert host == "bob"


def test_a_thread_room_the_removed_user_made_has_no_host_for_a_recreated_account(config):  # noqa: F811
    from istota.transport.email.threads import find_host

    path = config.db_path
    _profiles(path, "alice")
    with db.get_db(path) as conn:
        room = db.create_web_chat_room(conn, "alice", "thread")
        db.add_room_member(conn, room.token, "alice", acknowledged=True)
        conn.commit()
        assert find_host(conn, room.token) == "alice"

    user_profiles.delete_profile(path, "alice")
    user_profiles.ensure_profile(path, "alice")
    with db.get_db(path) as conn:
        assert find_host(conn, room.token) is None
