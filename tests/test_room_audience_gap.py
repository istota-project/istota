"""Who in a room keeps a group's material out of it: `rooms.policy.audience_gap`.

`task_group_ids` loads a group exactly where the answer is None; what it does
with one is in `test_room_group_link.py` and `test_group_recall.py`.
"""

import pytest

from istota import db
from istota.rooms.policy import AudienceGap, audience_gap

BOB_JID = "15550100002@s.whatsapp.net"


@pytest.fixture
def conn(db_path):
    """A room Alice is a member of, and a group she and Bob are in."""
    with db.get_db(db_path) as c:
        db.create_group(c, "fam", kind="family", display_name="Fam",
                        created_by="operator")
        for user in ("alice", "bob"):
            db.add_group_member(c, "fam", user, added_by="operator")
        db.register_room(c, "r1", "alice", origin="talk", name="r1")
        yield c


def _present(conn, surface, ref, kind="guest", user_id=None):
    return db.upsert_room_participant(
        conn, room_token="r1", surface=surface, surface_ref=ref, kind=kind,
        user_id=user_id)


def _gap(users=(), unidentified=(), bots=(), list_unknown=False, no_readers=False):
    return AudienceGap(users, unidentified, bots, list_unknown, no_readers)


@pytest.mark.parametrize(("surface", "ref", "kind", "user_id"), [
    ("talk", "bob", "principal", "bob"),
    ("talk", "bob", "guest", "bob"),  # on the list, has not written yet
    ("web", "bob", "principal", "bob"),
])
def test_a_member_of_the_group_is_no_gap(conn, surface, ref, kind, user_id):
    _present(conn, surface, ref, kind, user_id)
    assert audience_gap(conn, "r1", "fam") is None


@pytest.mark.parametrize("kind", ["principal", "guest"])
def test_a_user_outside_the_group_is_named(conn, kind):
    _present(conn, "talk", "dana", kind, "dana")
    assert audience_gap(conn, "r1", "fam") == _gap(users=("dana",))


@pytest.mark.parametrize(("surface", "ref", "kind", "user_id"), [
    ("talk", "carol", "guest", None),  # a Nextcloud user with no Istota account
    ("talk", "guests/x", "guest", None),
    ("talk", "guests/x", "guest", "bob"),
    ("talk", "emails/x", "guest", None),
    ("talk", "federated_users/x", "guest", None),
    ("talk", "groups/fam", "guest", None),  # recorded before the sync left it out
    ("email", "bob@example.com", "guest", "bob"),
    ("whatsapp", "15550100009@s.whatsapp.net", "guest", None),
    ("whatsapp", "15550100009@s.whatsapp.net", "principal", None),
])
def test_somebody_who_matches_no_user_is_unidentified(conn, surface, ref, kind, user_id):
    row = _present(conn, surface, ref, kind, user_id)
    assert audience_gap(conn, "r1", "fam") == _gap(unidentified=(row,))


def test_a_number_on_hold_is_unidentified(conn):
    row = _present(conn, "whatsapp", BOB_JID, user_id="bob")
    conn.execute(
        "INSERT INTO whatsapp_user_bindings (user_id, provider, jid, updated_at) "
        "VALUES ('bob', 'baileys', ?, datetime('now'))", (BOB_JID,))
    assert audience_gap(conn, "r1", "fam") is None
    conn.execute("UPDATE whatsapp_user_bindings SET held_at = datetime('now')")
    assert audience_gap(conn, "r1", "fam") == _gap(unidentified=(row,))


def test_everybody_in_the_way_is_reported_at_once(conn):
    guest = _present(conn, "talk", "guests/x")
    bot = _present(conn, "talk", "bots/b", "agent")
    unmapped = _present(conn, "talk", "carol", "principal")
    for user in ("erin", "dana"):
        _present(conn, "talk", user, user_id=user)
    db.mark_roster_unknown(conn, "r1", "talk")
    assert audience_gap(conn, "r1", "fam") == _gap(
        users=("dana", "erin"), unidentified=(guest, unmapped), bots=(bot,),
        list_unknown=True)


def test_somebody_who_left_is_in_nobodys_way(conn):
    _present(conn, "talk", "guests/x")
    conn.execute("UPDATE room_participants SET left_at = datetime('now')")
    assert audience_gap(conn, "r1", "fam") is None


@pytest.mark.parametrize("bots", [0, 1])
def test_a_room_nobody_is_recorded_in(conn, bots):
    conn.execute("DELETE FROM room_members")
    ids = tuple(_present(conn, "talk", "bots/b", "agent") for _ in range(bots))
    assert audience_gap(conn, "r1", "fam") == _gap(bots=ids, no_readers=True)
