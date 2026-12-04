"""The nextcloud skill's Talk reads stay in the caller's own conversations (#1106).

They run with the bot's credentials, so a task could read, search or list any
conversation the bot is in, another user's private one included. A task may
read the room it was asked in and the rooms its user is a current member of,
the rule `!search` applies to its Talk hits (#1092).
"""
import asyncio
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.skills.nextcloud import main
from tests.support.rooms import plain_talk_room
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

    async def search_messages(self, query, conversation_token=None, limit=20):
        self.reads.append(("search", conversation_token))
        # Another user's hits first, as a busy bot's index would put them.
        tokens = [conversation_token] if conversation_token else ["dm-bob", "dm-bob", *CONVERSATIONS]
        return {"entries": [
            {"title": t, "subline": query, "attributes": {"conversation": t, "messageId": "1"}}
            for t in tokens
        ][:limit]}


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
