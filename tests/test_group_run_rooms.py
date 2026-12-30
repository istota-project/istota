"""Rooms run by their group: which rule asks whose members, and which whose room.

A linked Talk or WhatsApp room that its host handed over is run by its group
(`db.is_group_run_room`). Its people stay the app's, so the rules about who
belongs treat it as a linked room, and the rules about whose room it is treat
it as the group's own. The guard at the end holds every use of the narrower
`db.is_group_owned_room` to one of the two.
"""

import ast
import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from istota import commands, confirmations, db, user_profiles
from istota.config import Config, NextcloudConfig, TalkConfig, UserConfig
from istota.groups import rooms as group_rooms
from istota.maintenance import removal_archive
from istota.rooms import policy as room_policy
from istota.rooms import private_replies, scopes
from istota.settings_plan.profiles import validate_destination
from istota.transport import route_checks
from istota.transport.ingest import record_inbound
from istota.transport.registry import make_registry
from istota.transport.routing import resolve_delivery_plan
from istota.transport.talk.inbound import _drop_departed_talk_members

from .support.rooms import plain_talk_room, promoted_room

OWNED, RUN, LINKED = "owned", "run", "linked"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        db.create_group(conn, "fam", kind="family", display_name="Fam", created_by="operator")
        db.add_group_member(conn, "fam", "alice", role="owner", added_by="operator")
        db.add_group_member(conn, "fam", "bob", added_by="operator")
        db.create_group(conn, "club", kind="team", display_name="Club", created_by="operator")
        db.add_group_member(conn, "club", "alice", added_by="operator")
    return Config(
        db_path=path, temp_dir=tmp_path / "temp",
        nextcloud=NextcloudConfig(url="https://cloud.example.com", username="bot",
                                  app_password="secret"),
        talk=TalkConfig(enabled=True, bot_username="bot"),
        users={u: UserConfig(display_name=u.title()) for u in ("alice", "bob", "carol", "dave")},
    )


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        yield c


def _hand_over(conn, token, group="fam"):
    conn.execute("UPDATE rooms SET run_by_group = ? WHERE token = ?", (group, token))


def _room(conn, kind, *others, shape=plain_talk_room):
    """A room Alice made, linked to `fam`; `others` are on its own roster."""
    if kind == OWNED:
        token = db.create_web_chat_room(conn, "alice", "Planning").token
    else:
        token = shape(conn, "alice", name="Planning").canonical
        db.ensure_web_chat_handle(conn, "alice", token, "Planning")
    for user in others:
        db.add_web_room_member(conn, token, user)
    db.set_room_group(conn, token, "fam")
    if kind == OWNED:
        db.set_room_membership_source(conn, token, "group")
    elif kind == RUN:
        _hand_over(conn, token)
    return token


def _turn(conn, token, *, user="alice", source="talk", **fields):
    return db.get_task(conn, db.create_task(
        conn, prompt="x", user_id=user, source_type=source, conversation_token=token, **fields))


# ---------------------------------------------------------------------------
# The columns
# ---------------------------------------------------------------------------


class TestThePredicate:
    @pytest.mark.parametrize(("kind", "run"), [(OWNED, True), (RUN, True), (LINKED, False)])
    def test_the_three_kinds_of_room(self, conn, kind, run):
        room = db.get_room(conn, _room(conn, kind, "bob"))
        assert db.is_group_run_room(room) is run
        assert db.is_group_owned_room(room) is (kind == OWNED)

    @pytest.mark.parametrize(("linked", "run_by"), [
        ("fam", "club"), (None, "fam"), (None, None), ("", ""),
    ])
    def test_a_handover_counts_only_for_the_linked_group(self, conn, linked, run_by):
        token = _room(conn, LINKED)
        conn.execute("UPDATE rooms SET group_id = ?, run_by_group = ?", (linked, run_by))
        assert not db.is_group_run_room(db.get_room(conn, token))

    def test_no_room_is_nobodys(self):
        assert not db.is_group_run_room(None)


class TestChangingTheLink:
    def _handed(self, conn):
        token = _room(conn, RUN)
        conn.execute("UPDATE rooms SET run_offered_by = 'alice'")
        return token

    @pytest.mark.parametrize("group", [None, "club"])
    def test_ends_the_handover_and_an_offer_for_good(self, conn, group):
        token = self._handed(conn)
        db.set_room_group(conn, token, group)
        db.set_room_group(conn, token, "fam")
        room = db.get_room(conn, token)
        assert (room.group_id, room.run_by_group, room.run_offered_by) == ("fam", None, None)

    def test_the_same_link_is_no_change(self, conn):
        token = self._handed(conn)
        db.set_room_group(conn, token, "fam")
        room = db.get_room(conn, token)
        assert (room.run_by_group, room.run_offered_by) == ("fam", "alice")


def test_the_policy_carries_whom_the_room_was_told_about(conn):
    token = _room(conn, RUN, "bob")
    assert room_policy.ensure_policy(conn, token).audience_told is None
    conn.execute("UPDATE room_policy SET audience_told = '{}'")
    assert room_policy.get_policy(conn, token).audience_told == "{}"


class TestTheMigration:
    COLUMNS = (("rooms", "run_by_group"), ("rooms", "run_offered_by"),
               ("room_policy", "audience_told"))

    def _old_database(self, tmp_path):
        old = tmp_path / "old.db"
        db.init_db(old)
        raw = sqlite3.connect(old)
        for table, column in self.COLUMNS:
            raw.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        raw.execute("DELETE FROM _migration_state WHERE name = 'group_run_rooms_v1'")
        raw.execute("INSERT INTO rooms (token, user_id, name, origin, group_id) "
                    "VALUES ('linked', 'alice', 'Old', 'talk', 'fam')")
        raw.execute("INSERT INTO room_policy (room_token, host_user_id) VALUES ('linked', 'alice')")
        raw.commit()
        raw.close()
        return old

    def test_an_upgraded_database_matches_a_fresh_one(self, tmp_path):
        old = self._old_database(tmp_path)
        db.init_db(old)
        db.init_db(old)
        fresh = tmp_path / "fresh.db"
        db.init_db(fresh)
        declared = tmp_path / "declared.db"
        raw = sqlite3.connect(declared)
        raw.executescript((Path(db.__file__).parents[2] / "schema.sql").read_text())
        raw.close()
        with db.get_db(declared) as a, db.get_db(old) as b, db.get_db(fresh) as c:
            for table in ("rooms", "room_policy"):
                want = [tuple(r) for r in a.execute(f"PRAGMA table_info({table})")]
                for conn in (b, c):
                    assert [tuple(r) for r in conn.execute(f"PRAGMA table_info({table})")] == want
            for conn in (b, c):
                assert conn.execute("SELECT 1 FROM _migration_state "
                                    "WHERE name = 'group_run_rooms_v1'").fetchone()

    def test_a_linked_room_stays_its_hosts(self, tmp_path):
        old = self._old_database(tmp_path)
        db.init_db(old)
        with db.get_db(old) as conn:
            room = db.get_room(conn, "linked")
            assert (room.group_id, room.run_by_group, room.run_offered_by) == ("fam", None, None)
            policy = room_policy.get_policy(conn, "linked")
            assert (policy.host_user_id, policy.audience_told) == ("alice", None)


# ---------------------------------------------------------------------------
# Whose room: the group's, also with one person left in it
# ---------------------------------------------------------------------------


def _context(config, conn, token):
    return commands.CommandContext(
        config=config, conn=conn, user_id="alice", conversation_token=token, args="")


def _answers_for_another_room(config, conn, token):
    private = db.create_web_chat_room(conn, "alice", "Mine").token
    db.set_task_confirmation(conn, _turn(conn, private, source="web").id, "Send it?")
    return confirmations.resolve(conn, "alice", conversation_token=token).task is None


def _loses_a_linked_turn(config, conn, token):
    parent = plain_talk_room(conn, "alice", name="Team").canonical
    db.add_room_member(conn, parent, "bob")
    return private_replies.linked_room(
        conn, _turn(conn, token, about_room_token=parent)) is None


#: Asked of a room with Alice alone in it. False: the room is treated as hers.
NOT_PRIVATE = {
    "others_read_room": lambda config, conn, t: db.others_read_room(conn, t),
    "is_private_room_of": lambda config, conn, t: not db.is_private_room_of(conn, t, "alice"),
    "asks_in_private": lambda config, conn, t: db._asks_in_private(conn, t),
    "park_about": lambda config, conn, t:
        private_replies.park_about(conn, _turn(conn, t)) is not None,
    "ambient_memory_off": lambda config, conn, t: scopes.ambient_memory_off(conn, _turn(conn, t)),
    "in_shared_room": lambda config, conn, t: commands._in_shared_room(_context(config, conn, t)),
    "resolve": _answers_for_another_room,
    "linked_room": _loses_a_linked_turn,
}


@pytest.mark.parametrize("rule", NOT_PRIVATE)
@pytest.mark.parametrize("kind", [OWNED, RUN, LINKED])
def test_a_groups_room_is_nobodys_private_room(config, conn, kind, rule):
    token = _room(conn, kind)
    assert not db.room_is_shared(conn, token)
    assert bool(NOT_PRIVATE[rule](config, conn, token)) is (kind != LINKED)


def _raises(call):
    try:
        call()
    except ValueError:
        return True
    return False


def _pinned(config, conn, token):
    conn.commit()
    user_profiles.ensure_profile(config.db_path, "alice")
    user_profiles.update_profile(config.db_path, "alice", default_room=token)
    return db.configured_default_room(conn, "alice") is None


def _planned(config, conn, token):
    task = _turn(conn, None, source="scheduled", output_target=f"web:{token}")
    conn.commit()
    plan = resolve_delivery_plan(config, task, make_registry(config))
    return all(d.channel != token for d in plan)


def _mail_reply(config, conn, token):
    """An outsider's answer to a mail sent from the room."""
    result = record_inbound(
        conn, config, surface="email", surface_ref="thread-1", user_id="alice",
        text="Tuesday works", source_type="email", sender_address="dana@example.com",
        output_target=f"room:{token},email")
    return conn.execute("SELECT 1 FROM messages WHERE task_id = ? AND room_token = ?",
                        (result.task_id, token)).fetchone() is None


def _picker(name):
    def marked(config, conn, token):
        app = pytest.importorskip("istota.webui.app")
        conn.commit()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(app, "_config", config)
            binding = db.get_room_binding(conn, token, "talk")
            wanted = {token, binding.surface_ref if binding else None}
            row, = [r for r in getattr(app, name)("alice") if r["token"] in wanted]
        return row["shared"]
    return marked


#: Every place that picks or accepts a room for a user's own deliveries.
REFUSES_DELIVERY = {
    "default": lambda config, conn, t:
        not db._usable_as_delivery_default(conn, "alice", t, set()),
    "pin": _pinned,
    "plan": _planned,
    "save": lambda config, conn, t: _raises(
        lambda: route_checks.refuse_shared_destination(conn, t, "room")),
    "settings plan": lambda config, conn, t: _raises(
        lambda: validate_destination(conn, config, "alice", f"room:{t}")),
    "mail reply": _mail_reply,
    "web picker": _picker("_user_web_rooms"),
    "talk picker": _picker("_user_talk_rooms"),
}


@pytest.mark.parametrize("resolver", REFUSES_DELIVERY)
@pytest.mark.parametrize("kind", [OWNED, RUN, LINKED])
def test_no_personal_delivery_goes_to_a_groups_room(config, conn, kind, resolver):
    if resolver == "talk picker" and kind == OWNED:
        pytest.skip("a group-owned room has no Talk conversation")
    token = _room(conn, kind)
    assert bool(REFUSES_DELIVERY[resolver](config, conn, token)) is (kind != LINKED)


def test_an_answer_in_the_room_is_still_delivered(config, conn):
    token = _room(conn, RUN)
    ref = db.get_room_binding(conn, token, "talk").surface_ref
    task = _turn(conn, token)
    conn.commit()
    plan = resolve_delivery_plan(config, task, make_registry(config))
    assert ("talk", ref) in [(d.surface, d.channel) for d in plan]


# ---------------------------------------------------------------------------
# Whose members: the app's
# ---------------------------------------------------------------------------


def _opens(config, conn, token):
    return (db.is_room_member(conn, token, "carol")
            and db.group_room_admits(conn, token, "carol")
            and token in {r.token for r in db.list_member_rooms(conn, "carol")})


def _takes_a_guest(config, conn, token):
    return not _raises(lambda: db.upsert_room_participant(
        conn, room_token=token, surface="talk", surface_ref="guests/x", kind="guest"))


def _still_reads(config, conn, token):
    """Dave is on the app's list and has never written here."""
    conn.execute("INSERT INTO room_participants (room_token, surface, surface_ref, kind, user_id) "
                 "VALUES (?, 'talk', 'dave', 'guest', 'dave')", (token,))
    return scopes.reads_room(conn, token, "dave")


def _goes_with_the_conversation(config, conn, token):
    db.upsert_room_participant(conn, room_token=token, surface="talk", surface_ref="bob",
                               kind="principal", user_id="bob")
    _drop_departed_talk_members(conn, token, ["alice"], {"alice"})
    return not db.is_room_member(conn, token, "bob")


def _hides_what_was_asked_alone(config, conn, token):
    before = _turn(conn, token, audience="private")
    return db.turns_before_sharing(conn, token, [before.id]) == {before.id}


def _keeps_its_people(config, conn, token):
    db.add_group_member(conn, "fam", "dave", added_by="alice")
    group_rooms.reconcile_group_room_members(conn, "fam")
    return set(db.list_room_members(conn, token)) == {"alice", "bob", "carol"}


#: Asked of a room with Alice, Bob and Carol, who is not in the group.
OWN_PEOPLE = {
    "an outsider opens it": _opens,
    "a guest is recorded": _takes_a_guest,
    "another app is bound": lambda config, conn, t:
        db.add_room_binding(conn, t, "whatsapp", "120363000000000001@g.us"),
    "the link changes": lambda config, conn, t:
        room_policy.group_link_refusal(conn, t, "alice", None) is None
        and not _raises(lambda: db.set_room_group(conn, t, None)),
    "a silent listed user reads it": _still_reads,
    "leaving Talk is leaving": _goes_with_the_conversation,
    "earlier turns stay hidden": _hides_what_was_asked_alone,
    "joining the group is not joining it": _keeps_its_people,
    "no group manages it": lambda config, conn, t:
        group_rooms.managed_by(conn, db.get_room(conn, t), "alice") is None
        and t not in group_rooms.group_owned_room_tokens(conn, "fam"),
    "it is listed with its own roster": lambda config, conn, t:
        [r["membership_source"] for r in group_rooms.list_group_rooms(conn, "fam", "alice")]
        == ["room"],
}


@pytest.mark.parametrize("rule", OWN_PEOPLE)
@pytest.mark.parametrize("kind", [OWNED, RUN, LINKED])
def test_its_people_stay_the_apps(config, conn, kind, rule):
    token = _room(conn, kind, "bob", "carol")
    assert bool(OWN_PEOPLE[rule](config, conn, token)) is (kind != OWNED)


@pytest.mark.parametrize("kind", [RUN, LINKED])
def test_removing_its_creator_keeps_it(config, conn, kind, tmp_path):
    token = _room(conn, kind, shape=promoted_room)
    assert removal_archive.archive_own_web_rooms(conn, None, "alice") == ([], [], [])
    assert db.get_room(conn, token) is not None


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------

SRC = Path(db.__file__).parent

#: Whose members? These ask `is_group_owned_room`, or its column, on purpose.
MEMBERS = {
    ("db.py", "is_group_owned_room"): "defines it",
    ("db.py", "is_group_run_room"): "group-owned is one half of it",
    ("db.py", "Room"): "the field",
    ("db.py", "_row_to_room"): "reads the column",
    ("db.py", "_migrate_group_owned_rooms"): "adds the column",
    ("db.py", "set_room_membership_source"): "sets the column",
    ("db.py", "group_room_admits_sql"): "who may open the room",
    ("db.py", "upsert_room_participant"): "only a group-owned room can refuse a guest",
    ("db.py", "_refuses_external_binding"): "another app would bring its own people",
    ("db.py", "set_room_group"): "the link is the membership there",
    ("db.py", "turns_before_sharing"): "a Talk room can have been one person's own",
    ("db.py", "_migrate_hidden_room_members"): "who was a member",
    ("rooms/policy.py", "group_link_refusal"): "the link is the membership there",
    ("rooms/scopes.py", "reads_room"): "whose list says who is here",
    ("transport/talk/inbound.py", "_drop_departed_talk_members"): "Talk's list decides elsewhere",
    ("groups/rooms.py", "create_group_room"): "makes one",
    ("groups/rooms.py", "owners_decide"): "nobody but the group is in it, so its owners always do",
    ("groups/rooms.py", "owner_settings_refusal"): "its owners need not be on a list",
    ("commands.py", "_room_host"): "says that the membership follows the group",
    ("commands.py", "_describe_who_runs"): "says that the membership follows the group",
    ("db.py", "set_room_run_by"): "it is the group's without being handed over",
    ("groups/rooms.py", "_unfit_for_a_group"): "it is the group's without being handed over",
    ("groups/rooms.py", "handover_refusal"): "it was never handed over",
    ("groups/rooms.py", "_release_refusal"): "its membership can go to no one person",
    ("groups/rooms.py", "group_owned_room_tokens"): "rooms whose roster is the group's",
    ("groups/rooms.py", "reconcile_group_room_members"): "makes the roster the group's",
    ("groups/rooms.py", "managed_by"): "the web app reads it as whose members",
    ("groups/rooms.py", "handover_view"): "it was never handed over",
    ("groups/rooms.py", "run_by"): "`managed_by` names its group",
    ("groups/rooms.py", "list_group_rooms"): "the badge and the field on the Groups page",
    ("groups/routes.py", "_create_room"): "the created room's field",
    ("groups/service.py", "history_disclosure"): "rooms a new member can read",
    ("maintenance/removal_archive.py", "archive_own_web_rooms"): "its members outlive its creator",
    ("notifications/keepers.py", "_is_groups_own_room"): "its readers are the group's members",
    ("webui/app.py", "_room_removal"): "leaving it is leaving the group",
    ("webui/app.py", "_chat_add_member"): "members are added in Groups",
    ("webui/app.py", "_chat_remove_member"): "members are removed in Groups",
    ("webui/app.py", "_group_managed_refusal"): "leaving it is leaving the group",
    ("webui/app.py", "_chat_room_group"): "the link is the membership there",
    ("webui/app.py", "_chat_promote_to_talk"): "Talk would bring its own people",
    ("webui/app.py", "_room_snapshot"): "the managed_by field",
    ("webui/app.py", "_room_sharing"): "the managed_by field",
    ("webui/app.py", "_chat_list_members"): "the managed_by field",
}

#: Whose room? These ask `is_group_run_room`.
GOVERNED = {
    ("db.py", "_asks_in_private"): "a question is asked in the asker's private chat",
    ("db.py", "_usable_as_delivery_default"): "no personal delivery",
    ("db.py", "others_read_room"): "later readers count",
    ("db.py", "is_private_room_of"): "never one person's own",
    ("rooms/policy.py", "current_host"): "an owner takes an empty seat",
    ("rooms/policy.py", "seated_host"): "a host outside the group gives way",
    ("rooms/policy.py", "claim_host"): "a held number takes no seat",
    ("rooms/policy.py", "_takes_part"): "an owner may not have written yet",
    ("groups/rooms.py", "governing_owners"): "the owners who are in it",
    ("groups/rooms.py", "open_offer"): "nothing is on offer any more",
    ("groups/rooms.py", "handover_refusal"): "it is done already",
    ("groups/rooms.py", "_release_refusal"): "there is something to give back",
    ("groups/rooms.py", "handover_view"): "what the settings offer",
    ("groups/rooms.py", "run_by"): "the web app names the group",
    ("groups/rooms.py", "offer_room"): "it is done already",
    ("groups/rooms.py", "accept_room"): "it is done already",
    ("groups/rooms.py", "release_room"): "given back, or an offer withdrawn",
    ("commands.py", "_describe_who_runs"): "says who runs it",
    ("groups/rooms.py", "group_run_room_tokens"): "rooms whose tasks a removal or an archive stops",
    ("transport/whatsapp/groups.py", "apply_roster"): "an owner takes over and brings it back",
    ("rooms/scopes.py", "ambient_memory_off"): "no personal memory",
    ("rooms/veto.py", "_still_told"): "a queued notice is dropped once it is not the group's",
    ("groups/room_notice.py", "tell_audience"): "only a room its group runs is told",
    ("executor.py", "_group_room_lines"): "the room card says whose room it is",
    ("rooms/private_replies.py", "park_about"): "a question is asked in the asker's private chat",
    ("commands.py", "_in_shared_room"): "a personal reply is refused",
    ("confirmations.py", "resolve"): "another room's question is not answered here",
    ("webui/app.py", "_room_removal"): "a member hides it and ends it for nobody",
    ("webui/app.py", "_chat_update_room"): "a member's archive is their own hide",
}

#: Uses inside one function, where there is more than one.
TIMES = {
    ("db.py", "_row_to_room"): 2,
    ("db.py", "set_room_membership_source"): 2,
    ("groups/rooms.py", "list_group_rooms"): 2,
    ("groups/routes.py", "_create_room"): 2,
    ("webui/app.py", "_chat_room_group"): 2,
    ("transport/whatsapp/groups.py", "apply_roster"): 3,
}

ASKS_MEMBERS = {
    "is_group_owned_room", "membership_source", "group_owned_room_tokens",
    "set_room_membership_source", "managed_by",
}


def _named(node, names):
    # `managed_by` is a word other modules use, so only `groups.rooms`' counts.
    plain = names - {"managed_by"}
    if isinstance(node, ast.Name):
        return node.id in plain
    if isinstance(node, ast.Attribute):
        ours = isinstance(node.value, ast.Name) and node.value.id == "group_rooms"
        return node.attr in (names if ours else plain)
    if isinstance(node, ast.ImportFrom):
        ours = (node.module or "").endswith("groups.rooms")
        return any(alias.name in (names if ours else plain) for alias in node.names)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return any(name in node.value for name in plain)
    return False


def _uses(source, names):
    """How often each function of ``source`` names one of ``names``, in code or
    in a string (SQL, `getattr`), docstrings left out."""
    found = Counter()

    def visit(node, where):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Expr) and isinstance(child.value, ast.Constant):
                continue
            inside = where
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inside = f"{where}.{child.name}" if where else child.name
            if _named(child, names):
                found[inside] += 1
            visit(child, inside)

    visit(ast.parse(source), "")
    return found


def _sites(names):
    found = {}
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if any(name in source for name in names):
            for where, times in _uses(source, names).items():
                found[path.relative_to(SRC).as_posix(), where] = times
    return found


def _times(*tables):
    return {site: TIMES.get(site, 1) for table in tables for site in table}


class TestEveryUseIsInAColumn:
    """Add a use of `is_group_owned_room` to `MEMBERS` with its reason, or ask
    `is_group_run_room` and add it to `GOVERNED`."""

    def test_no_use_is_unsorted(self):
        assert _sites(ASKS_MEMBERS) == _times(MEMBERS)

    def test_the_rooms_a_group_runs(self):
        assert _sites({"is_group_run_room"}) == _times(GOVERNED)

    @pytest.mark.parametrize("line", [
        "return db.is_group_owned_room(room)",
        "from istota.db import is_group_owned_room as owned",
        "return getattr(db, 'is_group_owned_room')(room)",
        "return room.membership_source != 'room'",
        "conn.execute(f'SELECT 1 FROM rooms r WHERE r.membership_source = {x}')",
        "from istota.groups.rooms import managed_by as m",
        "return group_rooms.group_owned_room_tokens(conn, g)",
    ])
    def test_a_new_use_is_seen_however_it_is_spelled(self, line):
        assert _uses(f"def f():\n    {line}\n", ASKS_MEMBERS) == {"f": 1}

    def test_a_docstring_is_no_use(self):
        assert not _uses("def f():\n    'See is_group_owned_room.'\n", ASKS_MEMBERS)
