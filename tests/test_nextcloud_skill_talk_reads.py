"""The nextcloud skill's Talk reads stay in the caller's own conversations (#1106).

They run with the bot's credentials, so a task could read, search or list any
conversation the bot is in, another user's private one included. A task may
read the room it was asked in and the rooms its user is a current member of,
the rule `!search` applies to its Talk hits (#1092). A room somebody switched
the bot off in has none of its messages read by either (#1366).
"""
import asyncio
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.skills.nextcloud import main
from tests.support.rooms import plain_talk_room, switch_bot
from tests.test_nextcloud_skill_room_reach import _nc_env, db_path  # noqa: F401

CONVERSATIONS = ["dm-alice", "dm-bob", "grp"]


class FakeTalk:
    def __init__(self):
        self.reads = []

    async def list_conversations(self):
        return [{"token": t, "displayName": t} for t in CONVERSATIONS]

    async def get_conversation_info(self, token):
        self.reads.append(("room", token))
        return {"token": token, "displayName": token}

    async def get_participants(self, token):
        self.reads.append(("participants", token))
        return []

    async def fetch_chat_history(self, token, limit=50):
        self.reads.append(("read", token))
        return [{"id": 1, "actorId": "x", "message": f"in {token}"}]

    async def search_mentions(self, token, search):
        self.reads.append(("mentions", token))
        return []

    async def search_messages(self, query, conversation_token=None, limit=20, *, keep):
        self.reads.append(("search", conversation_token))
        # Another user's hits first, as a busy bot's index would put them.
        tokens = [conversation_token] if conversation_token else ["dm-bob", "dm-bob", *CONVERSATIONS]
        return {"entries": keep([
            {"title": t, "subline": query, "attributes": {"conversation": t, "messageId": "1"}}
            for t in tokens
        ])[:limit]}


@pytest.fixture(autouse=True)
def rooms(db_path):  # noqa: F811
    with db.get_db(db_path) as conn:
        plain_talk_room(conn, "alice", token="dm-alice", name="dm-alice")
        plain_talk_room(conn, "bob", token="dm-bob", name="dm-bob")
        grp = plain_talk_room(conn, "alice", token="grp", name="grp")
        db.add_room_member(conn, grp.canonical, "bob", acknowledged=True)


def _run(capsys, argv):
    talk = FakeTalk()
    code = 0
    with patch("istota.skills.nextcloud._talk_run",
               side_effect=lambda factory: asyncio.run(factory(talk))):
        try:
            main(argv)
        except SystemExit as e:
            code = e.code
    out = capsys.readouterr().out
    return (json.loads(out) if out.strip() else None), code, talk


@pytest.mark.parametrize("argv", [
    ["talk", "read", "dm-bob"],
    ["talk", "room", "dm-bob"],
    ["talk", "participants", "dm-bob"],
    ["talk", "mentions", "dm-bob", "--search", "b"],
    ["talk", "search", "passport", "--token", "dm-bob"],
])
def test_another_users_conversation_is_refused(capsys, argv):
    out, code, talk = _run(capsys, argv)
    assert code == 1
    assert out["reason"] == "not_your_conversation"
    assert talk.reads == []


@pytest.mark.parametrize("token", ["dm-alice", "grp"])
def test_the_callers_own_and_member_rooms_are_read(capsys, token):
    out, code, _ = _run(capsys, ["talk", "read", token])
    assert code in (0, None)
    assert out["count"] == 1


def test_rooms_lists_only_the_callers(capsys):
    out, _, _ = _run(capsys, ["talk", "rooms"])
    assert sorted(r["token"] for r in out["rooms"]) == ["dm-alice", "grp"]
    assert out["count"] == 2


def test_a_search_with_no_token_keeps_only_the_callers_hits(capsys):
    out, _, _ = _run(capsys, ["talk", "search", "passport"])
    assert sorted(r["conversation_token"] for r in out["results"]) == ["dm-alice", "grp"]


def test_a_search_filtered_to_the_callers_rooms_still_fills_its_limit(capsys):
    out, _, _ = _run(capsys, ["talk", "search", "passport", "--limit", "2"])
    assert sorted(r["conversation_token"] for r in out["results"]) == ["dm-alice", "grp"]


def test_a_member_who_left_in_talk_cannot_read(capsys, db_path):  # noqa: F811
    with db.get_db(db_path) as conn:
        db.upsert_room_participant(conn, room_token="grp", surface="talk", surface_ref="alice",
                                   kind="principal", user_id="alice")
        db.sync_room_roster(conn, room_token="grp", surface="talk", present=["bob"])
    out, code, _ = _run(capsys, ["talk", "read", "grp"])
    assert code == 1 and out["reason"] == "not_your_conversation"


def test_a_hidden_room_is_not_read_from_a_task(capsys, db_path):  # noqa: F811
    # Hiding a room takes the user out of `room_members`; the rule reads the
    # registry, not the live roster, so it is refused until they post there.
    with db.get_db(db_path) as conn:
        db.remove_room_member(conn, "grp", "alice")
        db.dismiss_room(conn, "grp", "alice")
    out, code, _ = _run(capsys, ["talk", "read", "grp"])
    assert code == 1 and out["reason"] == "not_your_conversation"


def test_a_promoted_room_is_read_by_its_talk_token(capsys, db_path):  # noqa: F811
    from tests.support.rooms import promoted_room

    with db.get_db(db_path) as conn:
        shape = promoted_room(conn, "alice", talk_ref="tk-promoted")
        assert shape.canonical != "tk-promoted"
    out, code, _ = _run(capsys, ["talk", "read", "tk-promoted"])
    assert code in (0, None) and out["count"] == 1


def test_an_unreadable_registry_refuses(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("ISTOTA_DB_PATH", str(tmp_path / "missing" / "istota.db"))
    monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "elsewhere")
    out, code, talk = _run(capsys, ["talk", "read", "grp"])
    assert code == 1 and out["reason"] == "not_your_conversation"
    assert talk.reads == []


def test_outside_a_task_nothing_is_checked(capsys, monkeypatch):
    monkeypatch.delenv("ISTOTA_TASK_ID")
    out, code, _ = _run(capsys, ["talk", "read", "dm-bob"])
    assert code in (0, None) and out["count"] == 1
    out, _, _ = _run(capsys, ["talk", "rooms"])
    assert out["count"] == 3


@pytest.mark.parametrize("argv", [
    ["talk", "read", "grp"],
    ["talk", "search", "passport", "--token", "grp"],
])
@pytest.mark.parametrize("asked_in", ["dm-alice", "grp"])
def test_a_room_the_bot_is_off_in_is_not_read(capsys, db_path, monkeypatch, argv, asked_in):  # noqa: F811
    # `grp` as the asking room is a task that was running at the switch.
    monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", asked_in)
    with db.get_db(db_path) as conn:
        switch_bot(conn, "grp", "off")
    out, code, talk = _run(capsys, argv)
    assert code == 1 and out["reason"] == "room_switched_off"
    assert "switched off" in out["error"]
    assert talk.reads == []

    with db.get_db(db_path) as conn:
        switch_bot(conn, "grp", "on")
    out, code, _ = _run(capsys, argv)
    assert code in (0, None) and out["count"] == 1


def test_a_search_with_no_token_leaves_out_a_switched_off_room(capsys, db_path):  # noqa: F811
    with db.get_db(db_path) as conn:
        switch_bot(conn, "grp", "off")
    out, _, _ = _run(capsys, ["talk", "search", "passport"])
    assert [r["conversation_token"] for r in out["results"]] == ["dm-alice"]
    assert out["switched_off_conversations"] == ["grp"]


def test_a_search_with_every_room_on_reports_nothing_left_out(capsys, db_path):  # noqa: F811
    with db.get_db(db_path) as conn:
        db.add_room_member(conn, "dm-bob", "carol", acknowledged=True)
        switch_bot(conn, "dm-bob", "off", user_id="bob")
    out, _, _ = _run(capsys, ["talk", "search", "passport"])
    assert "switched_off_conversations" not in out and "incomplete" not in out


@pytest.mark.parametrize("registry", ["missing", "unset"])
def test_an_unreadable_registry_reads_no_messages_of_the_own_room(
    capsys, monkeypatch, tmp_path, registry,
):
    if registry == "unset":
        monkeypatch.delenv("ISTOTA_DB_PATH")
    else:
        monkeypatch.setenv("ISTOTA_DB_PATH", str(tmp_path / "missing" / "istota.db"))
    monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "grp")
    out, code, talk = _run(capsys, ["talk", "read", "grp"])
    assert code == 1 and out["reason"] == "room_state_unavailable"
    assert talk.reads == []
    out, code, _ = _run(capsys, ["talk", "search", "passport"])
    assert code in (0, None) and out["results"] == [] and out["incomplete"]


def test_a_promoted_room_is_refused_by_its_talk_token_when_off(capsys, db_path):  # noqa: F811
    from tests.support.rooms import promoted_room

    with db.get_db(db_path) as conn:
        shape = promoted_room(conn, "alice", talk_ref="tk-promoted")
        db.add_room_member(conn, shape.canonical, "bob", acknowledged=True)
        switch_bot(conn, shape.canonical, "off")
    out, code, talk = _run(capsys, ["talk", "read", "tk-promoted"])
    assert code == 1 and out["reason"] == "room_switched_off"
    assert talk.reads == []


def test_a_switched_off_room_of_somebody_else_does_not_say_it_is_off(capsys, db_path):  # noqa: F811
    with db.get_db(db_path) as conn:
        db.add_room_member(conn, "dm-bob", "carol", acknowledged=True)
        switch_bot(conn, "dm-bob", "off", user_id="bob")
    out, _, _ = _run(capsys, ["talk", "read", "dm-bob"])
    assert out["reason"] == "not_your_conversation"


def test_a_switched_off_room_is_still_listed(capsys, db_path):  # noqa: F811
    with db.get_db(db_path) as conn:
        switch_bot(conn, "grp", "off")
    out, _, _ = _run(capsys, ["talk", "rooms"])
    assert "grp" in [r["token"] for r in out["rooms"]]
    _, code, _ = _run(capsys, ["talk", "participants", "grp"])
    assert code in (0, None)
