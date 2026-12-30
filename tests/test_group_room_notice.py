"""What a room its group runs is told when the group's notes and files stay out:
the words first, then when they are said, through each app's own entry point."""

# The fixtures come from the tests of the succession, so every argument of their
# name reads as a redefinition.
# ruff: noqa: F811

import asyncio
import sqlite3
import time
from unittest.mock import AsyncMock, patch

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.context import build_talk_context
from istota.groups import room_notice, service
from istota.groups import rooms as group_rooms
from istota.rooms import policy as room_policy
from istota.rooms import veto as room_veto
from istota.rooms.account_removal import leave_every_room
from istota.transport.talk import TalkTransport, inbound
from tests.support.rooms import plain_talk_room
from tests.test_group_room_succession import (  # noqa: F401 — fixtures among them
    TOKEN, _clean_caches, _leave_the_group, _talk_room, family,
)
from tests.test_group_room_succession import config as talk_config  # noqa: F401 — fixture
from tests.test_whatsapp_groups import (  # noqa: F401 — fixture among them
    ALICE_JID, BOB_JID, GUEST_JID, GUEST_LID, _apply, _message, _roster, sent,
)
from tests.test_whatsapp_groups import _room as _whatsapp_room
from tests.test_whatsapp_groups import config as whatsapp_config  # noqa: F401 — fixture

LEAD = 'I\'m not using the notes and files of the group "Website" here, because '


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    return Config(db_path=path, users={
        "alice": UserConfig(display_name="Alice"), "dana": UserConfig(display_name="Dana"),
        "erin": UserConfig(display_name="Erin"), "frank": UserConfig(display_name="Frank"),
        "gina": UserConfig(display_name="Gina"), "hugo": UserConfig(display_name="@all"),
        "ivo@example.com": UserConfig(),
    })


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        yield c


@pytest.fixture
def told(config, conn):
    """The text for a room with these people in it beside Alice."""
    db.create_group(conn, "website", kind="team", display_name="Website", created_by="operator")
    db.add_group_member(conn, "website", "alice", role="owner", added_by="operator")
    token = plain_talk_room(conn, "alice", name="Site").canonical

    def tell(*users, guests=(), bots=()):
        for user in users:
            db.add_room_member(conn, token, user, acknowledged=True)
        for number, name in enumerate(guests):
            db.upsert_room_participant(conn, room_token=token, surface="talk", kind="guest",
                                       surface_ref=f"guests/{number}", display_name=name)
        for name in bots:
            db.upsert_room_participant(conn, room_token=token, surface="talk", kind="agent",
                                       surface_ref=f"bots/{name}", display_name=name)
        gap = room_policy.audience_gap(conn, token, "website")
        return room_notice.audience_text(conn, config, "website", gap)

    return tell


def test_a_user_outside_the_group(told):
    assert told("dana") == (
        LEAD + "Dana isn't in that group. An owner can add Dana on the Groups page.")


def test_somebody_who_matches_no_user(told):
    assert told(guests=["Dana Rossi"]) == (
        LEAD + "I can't match Dana Rossi to anyone in that group.")


def test_another_bot(told):
    assert told(bots=["Helper"]) == (
        LEAD + "another bot reads this room. A new conversation without it would work.")


def test_at_most_three_names_users_first(told):
    assert told("dana", "erin", guests=["Max", "Lea", "Tom"], bots=["Helper"]) == (
        LEAD + "these people aren't in that group: Dana, Erin. An owner can add them on the "
        "Groups page. I also can't match Max and 2 others to anyone in that group. "
        "Another bot reads this room too. A new conversation without it would work.")


def test_the_others_are_counted(told):
    assert told("dana", "erin", "frank", "gina", guests=["Max"]) == (
        LEAD + "these people aren't in that group: Dana, Erin, Frank and one other. An owner "
        "can add them on the Groups page. There is also someone here I can't identify.")


@pytest.mark.parametrize("name", [
    None, "", "  ", "\u200b\u2060", "@all", "Dana\n@all", "＠all", "dana@example.com",
    "[Dana](https://example.com)", "see https://example.com", "www.example", "example.com",
    "+1 (555) 000-1111", "Dana 555 000 1111", "`Dana`", "{mention-user1}", "Da\u202ena",
])
def test_a_name_that_could_act_or_identify_is_never_shown(told, name):
    assert told(guests=[name]) == LEAD + "there is someone here I can't identify."


@pytest.mark.parametrize(("name", "shown"), [
    ("Dana\nRossi", "Dana Rossi"), ("<b>Dana</b>", "b Dana /b"), ("Dana (work)", "Dana (work)"),
    ("J. Rossi 2", "J. Rossi 2"), ("D" * 5000, "D" * 80), ("Dana 👩‍💻", "Dana 👩‍💻"),
])
def test_a_plain_name_is_one_short_line(told, name, shown):
    assert told(guests=[name]) == LEAD + f"I can't match {shown} to anyone in that group."


@pytest.mark.parametrize(("user", "shown"), [("hugo", "hugo"), ("ivo@example.com", None)])
def test_a_user_with_an_unusable_name_goes_by_their_id_if_that_can_be_shown(told, user, shown):
    if shown:
        assert f"because {shown} isn't in that group" in told(user)
    else:
        assert told(user) == (LEAD + "someone here isn't in that group. An owner can add them "
                              "on the Groups page.")


def test_an_unread_list_alone_says_nothing(config, conn, told):
    told("dana")
    db.add_group_member(conn, "website", "dana", added_by="operator")
    token = conn.execute("SELECT token FROM rooms").fetchone()[0]
    db.mark_roster_unknown(conn, token, "talk")
    assert told() is None


# ---------------------------------------------------------------------------
# When it is said, on Talk: through the poll with a cached list, then the drain
# ---------------------------------------------------------------------------

#: What each spec of a person is on Talk's list. Alice and Bob are in "Family",
#: which Bob owns, and so is Carol; Dana is not.
VISITOR = {"actorType": "guests", "actorId": "v1", "displayName": "Max"}
HELPER = {"actorType": "bots", "actorId": "bot-1", "displayName": "Helper"}


def _user(name):
    return {"actorType": "users", "actorId": name, "displayName": name.title()}


def _because(reason, group="Family"):
    return f'I\'m not using the notes and files of the group "{group}" here, because {reason}'


MAX = _because("I can't match Max to anyone in that group.")
DANA = _because("Dana isn't in that group. An owner can add Dana on the Groups page.")


class _Talk:
    """The family's conversation, and what the bot posted into it."""

    def __init__(self, config):
        self.config = config
        self.ids = iter(range(100, 400))
        self.posted = []
        with db.get_db(config.db_path) as conn:
            self.room = _talk_room(config, conn, "bob")

    async def deliver(self, target, text, **kwargs):
        self.posted.append((kwargs.get("reference_id") or "", text))
        return 900 + len(self.posted)

    def ask(self, *others, by="alice", mention=True):
        """A turn while Alice, Bob and ``others`` are on the list."""
        people = [_user("alice"), _user("bob"), *others]
        author = _user(by) if isinstance(by, str) else by
        inbound._participant_cache[TOKEN] = ([*people, _user("bot")], time.monotonic())
        message = {
            "id": next(self.ids), "actorId": author["actorId"],
            "actorType": author["actorType"], "actorDisplayName": author["displayName"],
            "message": "{mention-user1} what is on today?" if mention else "see you all there",
            "messageType": "comment", "timestamp": 1700000000,
            "messageParameters": {
                "mention-user1": {"type": "user", "id": "bot", "name": "Bot"}} if mention else {},
        }
        return asyncio.run(inbound._process_poll_results(
            self.config, AsyncMock(), [(TOKEN, [message])], {TOKEN: 2}, {TOKEN: "Family"}))

    def told(self):
        """The audience notices posted since the last call."""
        del self.posted[:]
        asyncio.run(room_veto.drain_room_notices(self.config))
        return [text for reference, text in self.posted
                if reference.startswith(room_veto.AUDIENCE_REFERENCE)]

    def sql(self, statement, *params):
        with db.get_db(self.config.db_path) as conn:
            return [tuple(row) for row in conn.execute(statement, params).fetchall()]


@pytest.fixture
def talk(talk_config, monkeypatch):
    talk_config.speech_gate.mode = "mention"
    talk = _Talk(talk_config)

    async def deliver(self, target, text, **kwargs):
        return await talk.deliver(target, text, **kwargs)

    monkeypatch.setattr(TalkTransport, "deliver", deliver)
    return talk


class TestOnTalk:
    def test_a_guest_who_writes_three_times_is_announced_once(self, talk):
        assert talk.ask()
        assert talk.told() == []
        for _ in range(3):
            assert talk.ask(VISITOR, by=VISITOR)
        assert talk.told() == [MAX]
        talk.ask(VISITOR)
        assert talk.told() == []

    def test_again_after_leaving_and_returning(self, talk):
        talk.ask(VISITOR)
        talk.ask()
        talk.ask(VISITOR)
        assert talk.told() == [MAX, MAX]

    def test_everyone_new_is_a_reason_to_say_it_again_with_all_of_them(self, talk):
        talk.ask(VISITOR)
        assert talk.told() == [MAX]
        talk.ask(VISITOR, _user("dana"), HELPER)
        assert talk.told() == [
            f"{DANA} I also can't match Max to anyone in that group. "
            "Another bot reads this room too. A new conversation without it would work."]
        # One of them gone is no news, and coming back is.
        talk.ask(VISITOR, HELPER)
        assert talk.told() == []
        talk.ask(VISITOR, _user("dana"), HELPER)
        assert len(talk.told()) == 1

    def test_a_member_removed_from_the_group_while_an_outsider_is_there(self, talk):
        talk.ask(VISITOR)
        talk.told()
        with db.get_db(talk.config.db_path) as conn:
            _leave_the_group(conn, "alice")
        talk.ask(VISITOR)
        (text,) = talk.told()
        assert "Alice isn't in that group" in text and "can't match Max" in text

    def test_one_who_joins_the_group_and_is_removed_again(self, talk):
        dana = _user("dana")
        talk.ask(dana)
        assert talk.told() == [DANA]
        with db.get_db(talk.config.db_path) as conn:
            db.add_group_member(conn, "fam", "dana", added_by="bob")
        talk.ask(dana)
        assert talk.told() == []
        with db.get_db(talk.config.db_path) as conn:
            _leave_the_group(conn, "dana")
        talk.ask(dana)
        assert talk.told() == [DANA]

    def test_another_group(self, talk):
        talk.ask(VISITOR)
        talk.told()
        with db.get_db(talk.config.db_path) as conn:
            db.create_group(conn, "band", kind="team", display_name="Band", created_by="operator")
            for user in ("alice", "bob"):
                db.add_group_member(conn, "band", user, role="owner", added_by="operator")
            conn.execute("UPDATE rooms SET group_id = 'band', run_by_group = 'band'")
        talk.ask(VISITOR)
        assert talk.told() == [_because("I can't match Max to anyone in that group.", "Band")]

    def test_a_room_given_back_and_taken_again_is_told_again(self, talk):
        talk.ask(VISITOR)
        talk.told()
        with db.get_db(talk.config.db_path) as conn:
            group_rooms.release_room(conn, talk.room, "bob")
        talk.ask(VISITOR)
        assert talk.told() == []
        with db.get_db(talk.config.db_path) as conn:
            assert room_policy.get_policy(conn, talk.room).audience_told is None
            group_rooms.offer_room(conn, talk.room, "alice")
            group_rooms.accept_room(conn, talk.room, "bob")
        talk.ask(VISITOR)
        assert talk.told() == [MAX]

    def test_a_recorded_turn_tells_nobody_anything(self, talk):
        assert talk.ask(VISITOR, mention=False) == []
        assert talk.told() == []
        talk.ask(VISITOR)
        assert talk.told() == [MAX]

    def test_a_linked_room_is_told_nothing(self, talk):
        with db.get_db(talk.config.db_path) as conn:
            conn.execute("UPDATE rooms SET run_by_group = NULL")
        assert talk.ask(VISITOR)
        assert talk.told() == []
        assert talk.sql("SELECT audience_told FROM room_policy") == [(None,)]

    def test_a_job_in_the_room_is_no_turn(self, talk):
        with db.get_db(talk.config.db_path) as conn:
            db.upsert_room_participant(conn, room_token=talk.room, surface="talk",
                                       surface_ref="guests/v1", kind="guest", display_name="Max")
            db.create_task(conn, prompt="Report.", user_id="alice", source_type="scheduled",
                           conversation_token=talk.room)
        assert talk.told() == []

    def test_a_list_that_cannot_be_read_changes_nothing(self, talk):
        """Neither a notice nor a forgotten one: the people are announced once
        over the outage, and somebody new after it."""
        talk.ask(VISITOR)
        assert talk.told() == [MAX]
        with db.get_db(talk.config.db_path) as conn:
            before = room_policy.get_policy(conn, talk.room).audience_told
            db.mark_roster_unknown(conn, talk.room, "talk")
            db.sync_room_roster(conn, room_token=talk.room, surface="talk", present=["alice", "bob"])
            room_notice.tell_audience(conn, talk.config, talk.room)
            assert room_policy.get_policy(conn, talk.room).audience_told == before
            db.add_room_member(conn, talk.room, "dana", acknowledged=True)
            room_notice.tell_audience(conn, talk.config, talk.room)
        assert talk.told() == []
        with db.get_db(talk.config.db_path) as conn:
            db.remove_room_member(conn, talk.room, "dana")
        talk.ask(VISITOR)
        assert talk.told() == []
        talk.ask(VISITOR, _user("dana"))
        assert len(talk.told()) == 1

    def test_the_hosts_language(self, talk):
        talk.config.i18n.enabled = True
        asked = []

        def render(conn, language, template_id, /, **values):
            asked.append(language)
            return template_id

        with patch.object(room_notice, "language_for",
                          lambda conn, config, user: {"alice": "pl"}.get(user, "en")), \
                patch.object(room_notice, "render", render):
            talk.ask(VISITOR, by="bob")
        assert set(asked) == {"pl"}

    def test_the_sentence_a_caller_adds_comes_last(self, talk):
        with db.get_db(talk.config.db_path) as conn:
            db.add_room_member(conn, talk.room, "dana", acknowledged=True)
            room = db.get_room(conn, talk.room)
            room_notice.queue_audience_notice(
                conn, talk.config, room, room_policy.audience_gap(conn, talk.room, "fam"),
                extra="The files are closed.")
        assert talk.told() == [f"{DANA} The files are closed."]


class TestOffArchivedOrGone:
    """A notice waits for the next drain, and the room can change before it."""

    def _switch(self, talk, verb):
        from istota.transport._types import ParticipantRef

        with db.get_db(talk.config.db_path) as conn:
            outcome = room_veto.apply(
                conn, talk.config, room_token=talk.room, verb=verb,
                author=ParticipantRef(surface="web", surface_ref="alice", user_id="alice"))
            room_veto.queue_notice(conn, talk.room, outcome.text, outcome.reference)

    def test_a_room_switched_off_meanwhile_hears_only_the_switch(self, talk):
        talk.ask(VISITOR)
        self._switch(talk, "off")
        assert talk.told() == []
        assert [reference.split(":")[0] for reference, _ in talk.posted] == ["room-veto"]
        # It was never said, so the room is told once it is on.
        self._switch(talk, "on")
        talk.ask(VISITOR)
        assert talk.told() == [MAX]

    def test_a_turn_in_a_room_that_is_off_queues_nothing(self, talk):
        self._switch(talk, "off")
        talk.told()
        assert talk.ask(VISITOR) == []
        assert talk.told() == []

    @pytest.mark.parametrize("meanwhile", ["archived", "given back", "group archived"])
    def test_a_room_that_is_no_longer_there_or_the_groups(self, talk, meanwhile):
        talk.ask(VISITOR)
        with db.get_db(talk.config.db_path) as conn:
            if meanwhile == "archived":
                db.set_room_archived(conn, talk.room, True)
            elif meanwhile == "given back":
                group_rooms.release_room(conn, talk.room, "bob")
        if meanwhile == "group archived":
            with db.get_db(talk.config.db_path) as conn:
                service.archive_group(conn, "fam", actor_id="operator", is_operator=True, confirm=True,
                                      expected_revision=db.get_group(conn, "fam")["revision"])
        assert talk.told() == []
        assert talk.sql("SELECT COUNT(*) FROM room_notices WHERE posted_at IS NULL") == [(0,)]

    def test_a_deleted_room(self, talk):
        talk.ask(VISITOR)
        with db.get_db(talk.config.db_path) as conn:
            db._delete_room_rows(conn, talk.room)
        assert talk.told() == []


class TestWhoWasTold:
    def _told(self, conn, token):
        return db.audience_told(room_policy.get_policy(conn, token).audience_told)

    def test_everyone_in_the_way_as_the_room_counts_them(self, talk):
        talk.ask(VISITOR, _user("dana"), HELPER)
        with db.get_db(talk.config.db_path) as conn:
            assert self._told(conn, talk.room) == (
                "fam", {"u:dana", "talk:guests/v1", "talk:bots/bot-1"})

    def test_a_removed_account_is_taken_out(self, talk):
        talk.ask(VISITOR, _user("dana"))
        with db.get_db(talk.config.db_path) as conn:
            leave_every_room(conn, "dana")
            assert self._told(conn, talk.room) == ("fam", {"talk:guests/v1"})

    @pytest.mark.parametrize("stored", [None, "", "{", "[]", '{"group": "fam"}', "7",
                                        '{"group": "fam", "people": null}'])
    def test_a_value_nobody_can_read_is_nobody(self, stored):
        assert db.audience_told(stored) == ("", set())


class TestAnError:
    @pytest.mark.parametrize("where", ["audience_text", "language_for"])
    def test_the_turn_stays_and_nothing_half_done_does(self, talk, caplog, where):
        def broken(*args, **kwargs):
            raise RuntimeError("no words")

        with patch.object(room_notice, where, broken):
            (task_id,) = talk.ask(VISITOR)
        assert talk.sql("SELECT status FROM tasks WHERE id = ?", task_id) == [("pending",)]
        assert talk.sql("SELECT task_id FROM messages WHERE role = 'user'") == [(task_id,)]
        assert talk.sql("SELECT audience_told FROM room_policy") == [(None,)]
        assert "audience notice" in caplog.text
        assert talk.told() == []
        talk.ask(VISITOR)
        assert talk.told() == [MAX]

    def test_a_failure_after_the_row_takes_the_row_back(self, talk):
        with patch.object(room_veto, "queue_notice", side_effect=sqlite3.OperationalError("disk")):
            (task_id,) = talk.ask(VISITOR)
        assert talk.sql("SELECT COUNT(*) FROM messages WHERE role = 'system'") == [(0,)]
        assert talk.sql("SELECT COUNT(*) FROM tasks") == [(1,)]

    def test_a_transaction_that_is_gone_is_not_passed_off_as_a_turn(self, talk):
        """SQLite can end the whole transaction with an error. The task went
        with it, so the poll has to see it."""
        def lost(conn, *args, **kwargs):
            conn.rollback()
            raise sqlite3.OperationalError("disk I/O error")

        with patch.object(room_notice, "queue_audience_notice", lost), \
                db.get_db(talk.config.db_path) as conn, pytest.raises(sqlite3.Error):
            db.add_room_member(conn, talk.room, "dana", acknowledged=True)
            room_notice.tell_audience(conn, talk.config, talk.room)


class TestWhatTheModelReads:
    def test_web_chat_shows_it_after_the_question_and_history_does_not(self, talk):
        talk.ask(VISITOR)
        rows = talk.sql("SELECT role, body, task_id FROM messages ORDER BY id")
        assert rows[1] == ("system", MAX, None)
        with db.get_db(talk.config.db_path) as conn:
            db.add_message(conn, talk.room, role="assistant", body="Swimming.",
                           origin_surface="talk", task_id=1)
            conn.execute("UPDATE tasks SET status = 'completed', result = 'Swimming.'")
            history = db.get_conversation_history(conn, talk.room)
        assert history and "notes and files" not in repr(history)

    def test_talks_own_history_leaves_it_out(self):
        def post(mid, text, reference):
            return {"id": mid, "actorId": "bot", "actorType": "users", "message": text,
                    "messageType": "comment", "messageParameters": {},
                    "referenceId": reference, "timestamp": 1}
        context = build_talk_context(
            [post(1, MAX, "room-audience:a1"), post(2, "Swimming.", "istota:task:1:result")],
            "bot", {})
        assert [message.content for message in context] == ["Swimming."]


class TestBeforeTheAnswer:
    """The scheduler's own pass is every 30 seconds, and an answer is often
    sooner. The task's worker posts what its room is owed first."""

    def _run(self, talk, **patches):
        from istota.scheduler import process_one_task

        with patch("istota.scheduler.execute_task",
                   return_value=(True, "Swimming.", None, None)), \
                patch("istota.scheduler.run_coro", side_effect=asyncio.run):
            return process_one_task(talk.config)

    def test_the_notice_is_posted_first_and_once(self, talk):
        (task_id,) = talk.ask(VISITOR)
        assert self._run(talk) == (task_id, True)
        texts = [text for _, text in talk.posted]
        assert texts[0] == MAX
        assert any("Swimming." in text for text in texts[1:])
        assert talk.told() == []

    def test_a_room_owed_nothing_costs_no_pass(self, talk):
        talk.ask()
        with patch.object(room_veto, "post_queued_notices") as post:
            self._run(talk)
        post.assert_not_called()

    def test_a_failure_there_does_not_stop_the_answer(self, talk):
        talk.ask(VISITOR)
        with patch.object(room_veto, "post_queued_notices", side_effect=RuntimeError("no")):
            _, ok = self._run(talk)
        assert ok and any("Swimming." in text for _, text in talk.posted)


# ---------------------------------------------------------------------------
# On WhatsApp, through the group's list
# ---------------------------------------------------------------------------


class _WhatsApp:
    def __init__(self, config, sent):
        self.config, self.sent = config, sent
        self.ids = iter(range(100))

    def ask(self, sender=ALICE_JID, *, mention=True, **kwargs):
        (result,) = _apply(self.config, _message(
            "what is on today?", sender=sender, mentions_bot=mention,
            message_id=f"N{next(self.ids)}", **kwargs))
        return result.task_id

    def told(self):
        del self.sent[:]
        asyncio.run(room_veto.drain_room_notices(self.config))
        return [request.text for request in self.sent if "notes and files" in request.text]


@pytest.fixture
def whatsapp(family, sent):
    family.speech_gate.mode = "mention"
    return _WhatsApp(family, sent)


class TestOnWhatsApp:
    def test_a_guest_is_announced_once_and_again_when_back(self, whatsapp):
        everyone = [ALICE_JID, BOB_JID, GUEST_JID]
        assert whatsapp.ask()
        # A number is never shown, and this list names nobody.
        assert whatsapp.told() == [_because("there is someone here I can't identify.")]
        whatsapp.ask()
        assert whatsapp.told() == []
        _apply(whatsapp.config, _roster(everyone[:2]))
        whatsapp.ask()
        assert whatsapp.told() == []
        _apply(whatsapp.config, _roster(everyone))
        whatsapp.ask()
        assert len(whatsapp.told()) == 1

    def test_somebody_the_list_names_later_is_the_same_person(self, whatsapp):
        """A list can know a member by a private id alone until they write."""
        _apply(whatsapp.config, _roster([ALICE_JID, BOB_JID, {"jid": "", "lid": GUEST_LID}]))
        whatsapp.ask()
        assert len(whatsapp.told()) == 1
        _apply(whatsapp.config, _roster([ALICE_JID, BOB_JID, {"jid": GUEST_JID, "lid": GUEST_LID}]))
        whatsapp.ask()
        assert whatsapp.told() == []

    def test_the_bot_gone_with_the_host_posts_nothing(self, whatsapp):
        whatsapp.ask()
        with db.get_db(whatsapp.config.db_path) as conn:
            conn.execute("UPDATE group_members SET role = 'member'")
        _apply(whatsapp.config, _roster([BOB_JID, GUEST_JID]))
        with db.get_db(whatsapp.config.db_path) as conn:
            assert db.get_room(conn, _whatsapp_room(whatsapp.config)).archived
        assert whatsapp.told() == []
