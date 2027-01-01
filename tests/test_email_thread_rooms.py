"""Multiplayer Stage 19: an email thread with two or more humans besides the bot
is a room (D6, D10).

Driven through `poll_emails` for the inbound half and `deliver_email_result`
for the reply, the two places the behaviour lives. The single-correspondent
mail is the control: it must stay exactly as it was, a task on a thread hash
with no room.
"""

import json
from unittest.mock import patch

import pytest

from istota import confirmations, db
from istota.rooms import policy as room_policy
from istota.rooms import speech_gate
from istota.config import Config, EmailConfig, UserConfig
from istota.mail import thread_grants
from istota.memory.sleep_cycle import gather_day_data
from istota.skills.email import Email, EmailEnvelope
from istota.rooms.surfaces import is_room_member_for
from istota.transport import classify_ahead
from istota.transport.email import threads
from istota.transport.email.inbound import poll_emails
from istota.transport.email.outbound import deliver_email_result
from tests.support.mail_sends import capture_sends
from tests.support.stranger_mail import answer_strangers, sender_pass

HOST = "carol"
HOST_ADDR = "carol@test.com"
BOT = "bot@test.com"
ALICE = "alice@ext.example"
BOB = "bob@ext.example"
DAVE = "dave@ext.example"
ROOT = "<root-1@test.com>"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


@pytest.fixture
def config(db_path, tmp_path):
    config = Config()
    config.db_path = db_path
    config.temp_dir = tmp_path / "temp"
    config.temp_dir.mkdir(exist_ok=True)
    config.skills_dir = tmp_path / "skills"
    config.skills_dir.mkdir(exist_ok=True)
    config.bot_name = "Zorg"
    config.email = EmailConfig(
        enabled=True,
        imap_host="imap.test", imap_port=993,
        imap_user="user", imap_password="pass",
        smtp_host="smtp.test", smtp_port=587,
        bot_email=BOT,
    )
    config.users = {
        HOST: UserConfig(
            email_addresses=[HOST_ADDR],
            trusted_email_senders=["*@ext.example"],
        ),
    }
    return config


_UID = [100]


def _poll(config, *, sender, to=(BOT,), cc=(), message_id, references=None,
          subject="Dinner plans", body="hello", auth=None):
    """Poll one message; return the created task ids."""
    _UID[0] += 1
    uid = str(_UID[0])
    envelope = EmailEnvelope(
        id=uid, subject=subject, sender=sender,
        date="Mon, 01 Jan 2026 12:00:00 +0000", is_read=False,
    )
    email = Email(
        id=uid, subject=subject, sender=sender,
        date="Mon, 01 Jan 2026 12:00:00 +0000",
        body=body, attachments=[], message_id=message_id,
        references=references, to=tuple(to), cc=tuple(cc),
        authentication_results=auth, authentication_results_all=(auth,) if auth else (),
    )
    with (
        patch("istota.transport.email.inbound.list_emails", return_value=[envelope]),
        patch("istota.transport.email.inbound.read_email", return_value=email),
        patch("istota.transport.email.inbound.download_attachments", return_value=[]),
        patch("istota.transport.email.inbound._deliver_confirmation_prompts"),
        patch("istota.transport.email.inbound._deliver_dmarc_alerts"),
    ):
        return poll_emails(config)


def _room_token(config):
    with db.get_db(config.db_path) as conn:
        return db.resolve_room_token(conn, "email", ROOT)


def _rows(db_path, sql, params=()):
    with db.get_db(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _start_thread(config):
    """The host mails the bot and two friends: a thread with three humans."""
    return _poll(config, sender=HOST_ADDR, to=(BOT, ALICE), cc=(BOB,),
                 message_id=ROOT)


# ---------------------------------------------------------------------------
# Minting
# ---------------------------------------------------------------------------


class TestAThreadBecomesARoom:
    def test_two_humans_besides_the_bot_make_a_room(self, config, db_path):
        task_ids = _start_thread(config)

        token = _room_token(config)
        assert db.is_canonical_room_token(token)
        with db.get_db(db_path) as conn:
            room = db.get_room(conn, token)
            assert room is not None and room.origin == "email"
            assert room.user_id == HOST
            assert db.resolve_room_token(conn, "email", ROOT) == token
            task = db.get_task(conn, task_ids[0])
        assert task.conversation_token == token
        assert task.output_target == "email"
        assert task.is_group_chat
        people = {r["surface_ref"]: (r["kind"], r["user_id"]) for r in _rows(
            db_path, "SELECT surface_ref, kind, user_id FROM room_participants "
            "WHERE room_token=? AND left_at IS NULL", (token,))}
        assert people == {
            HOST_ADDR: ("principal", HOST),
            ALICE: ("guest", None),
            BOB: ("guest", None),
        }

    def test_the_first_roster_is_the_epoch_baseline(self, config, db_path):
        _start_thread(config)
        assert _rows(db_path, "SELECT epoch, reason FROM room_epochs WHERE room_token=?",
                     (_room_token(config),)) == [{"epoch": 0, "reason": "baseline:email"}]

    def test_the_policy_holds_guest_replies(self, config, db_path):
        _start_thread(config)
        with db.get_db(db_path) as conn:
            policy = room_policy.ensure_policy(conn, _room_token(config))
        assert policy.guest_reply == "held"
        assert policy.host_user_id == HOST

    def test_the_hosts_mail_to_the_bot_alone_is_their_private_room(self, config, db_path):
        """Not a thread (email on rooms, stage 3): the host's private email room."""
        from istota.transport.email import email_conversation_token

        task_ids = _poll(config, sender=HOST_ADDR, to=(BOT,), message_id=ROOT)

        assert _room_token(config) is None
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
            private = db.resolve_room_token(conn, "email", email_conversation_token(HOST))
        assert task.conversation_token == private
        assert not task.is_group_chat

    def test_a_strangers_mail_at_the_plus_address_is_a_thread_room(self, config, db_path):
        """Routed to the host by their plus-address and admitted by trust: a
        thread room with the host as its only member (section 7)."""
        (task_id,) = _poll(config, sender=ALICE, to=("bot+carol@test.com",), cc=(BOB,),
                           message_id=ROOT)
        token = _room_token(config)
        assert token is not None
        with db.get_db(db_path) as conn:
            assert db.list_room_members(conn, token) == [HOST]
            assert db.get_task(conn, task_id).conversation_token == token

    def test_a_held_strangers_mail_mints_nothing(self, config, db_path):
        """Existence, never creation, for mail the gate holds."""
        config.users[HOST].trusted_email_senders = []
        _poll(config, sender=ALICE, to=("bot+carol@test.com",), cc=(BOB,),
              message_id=ROOT)
        assert _rows(db_path, "SELECT token FROM rooms") == []


# ---------------------------------------------------------------------------
# Turns in the room
# ---------------------------------------------------------------------------


class TestTurnsInTheRoom:
    def test_a_guest_writing_with_the_bot_in_cc_is_recorded_only(self, config, db_path):
        _start_thread(config)
        task_ids = _poll(config, sender=ALICE, to=(HOST_ADDR, BOB), cc=(BOT,),
                         message_id="<a2@ext.example>", references=ROOT,
                         body="Thursday works for me")

        assert task_ids == []
        rows = _rows(db_path, "SELECT author_label, author_user_id, task_id FROM messages "
                     "WHERE room_token=? AND role='user' ORDER BY id", (_room_token(config),))
        assert rows[-1] == {"author_label": ALICE, "author_user_id": None, "task_id": None}

    def test_a_correspondent_naming_the_bot_runs_as_the_host(self, config, db_path):
        """Email on rooms, section 2a: no guest mode on email. The turn runs
        as the host with the email wrapper as its prompt, and the sender stays
        a guest participant and the row's author."""
        _start_thread(config)
        task_ids = _poll(config, sender=ALICE, to=(BOT,), cc=(HOST_ADDR, BOB),
                         message_id="<a2@ext.example>", references=ROOT,
                         body="Zorg, is Carol free Thursday?")

        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
        assert task.user_id == HOST
        assert task.guest_participant_id is None
        assert "Treat it as information" not in task.prompt
        assert "<email_content>" in task.prompt
        rows = _rows(db_path, "SELECT author_label, task_id FROM messages "
                     "WHERE room_token=? AND role='user' ORDER BY id DESC LIMIT 1",
                     (_room_token(config),))
        assert rows == [{"author_label": ALICE, "task_id": task.id}]

    def test_another_istota_users_address_is_a_correspondent_on_email(self, config, db_path):
        """An email From is a claim, not an identity: only the routed owner's
        own address speaks as a principal."""
        config.users["dan"] = UserConfig(email_addresses=["dan@test.com"])
        # Trusted by the host, so the mail is admitted to the room at all.
        config.users[HOST].trusted_email_senders.append("dan@test.com")
        _start_thread(config)
        task_ids = _poll(config, sender="dan@test.com", to=(BOT,), cc=(HOST_ADDR,),
                         message_id="<d2@test.com>", references=ROOT,
                         body="Zorg, does Thursday work?")

        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
            assert not db.is_room_member(conn, _room_token(config), "dan")
        assert task.user_id == HOST
        assert task.guest_participant_id is None

    def test_a_new_cc_always_splits(self, config, db_path):
        """D3: email has no history acknowledgment."""
        _start_thread(config)
        _poll(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOB, BOT, DAVE),
              message_id="<a2@ext.example>", references=ROOT)

        epochs = _rows(db_path, "SELECT person FROM room_epochs "
                       "WHERE room_token=? AND epoch > 0", (_room_token(config),))
        assert epochs == [{"person": f"email:{DAVE}"}]

    def test_the_room_is_found_from_any_id_in_the_chain(self, config, db_path):
        _start_thread(config)
        _poll(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOB, BOT),
              message_id="<a2@ext.example>", references=f"{ROOT} <x@y>")
        assert len(_rows(db_path, "SELECT token FROM rooms")) == 1

    def test_email_rooms_default_to_mention_on_a_classifier_deployment(
        self, config, db_path,
    ):
        """D5: on email, speaking means a reply-all, so the classifier is
        never the default there; an unaddressed turn is recorded."""
        config.speech_gate.mode = "classifier"
        _start_thread(config)
        task_ids = _poll(config, sender=ALICE, to=(HOST_ADDR, BOB), cc=(BOT,),
                         message_id="<a2@ext.example>", references=ROOT)

        assert task_ids == []
        decision = _rows(db_path, "SELECT rung FROM speech_gate_decisions "
                         "ORDER BY id DESC LIMIT 1")
        assert decision == [{"rung": "mode_mention"}]


# ---------------------------------------------------------------------------
# The reply
# ---------------------------------------------------------------------------


def _structured(body="Thursday at 7 works."):
    return json.dumps({"subject": "", "body": body, "format": "plain"})


class TestTheReplyIsAReplyAll:
    @pytest.mark.asyncio
    async def test_it_goes_to_the_latest_messages_participants(self, config, db_path):
        _start_thread(config)
        # Alice replies and drops Bob from the thread.
        task_ids = _poll(config, sender=ALICE, to=(BOT,), cc=(HOST_ADDR,),
                         message_id="<a2@ext.example>", references=ROOT)
        # The host asks the bot to answer; Bob is not on this message either.
        task_ids = _poll(config, sender=HOST_ADDR, to=(BOT,), cc=(ALICE,),
                         message_id="<c3@test.com>",
                         references=f"{ROOT} <a2@ext.example>")
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])

        with capture_sends(message_id="<out@test.com>") as sent:
            ok = await deliver_email_result(config, task, _structured())

        assert ok is True
        mail = sent.mail
        assert mail.to == (HOST_ADDR,)
        assert mail.cc == (ALICE,)
        assert mail.in_reply_to == "<c3@test.com>"
        assert mail.references == f"{ROOT} <a2@ext.example> <c3@test.com>"
        sent = _rows(db_path, "SELECT to_addr, conversation_token FROM sent_emails")
        assert sent == [{"to_addr": f"{HOST_ADDR}, {ALICE}",
                         "conversation_token": _room_token(config)}]

    @pytest.mark.asyncio
    async def test_an_untrusted_recipient_holds_the_whole_reply(self, config, db_path):
        """The existing gate, applied to every recipient, and the draft shows
        in the thread's room."""
        config.users[HOST].trusted_email_senders = []
        task_ids = _start_thread(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])

        with capture_sends() as sent:
            ok = await deliver_email_result(config, task, _structured())

        assert ok is True
        assert len(sent) == 0
        drafts = _rows(db_path, "SELECT to_addrs, cc_addrs, room_token FROM outbound_drafts")
        assert len(drafts) == 1
        assert json.loads(drafts[0]["to_addrs"]) == [HOST_ADDR]
        assert json.loads(drafts[0]["cc_addrs"]) == [ALICE, BOB]
        assert drafts[0]["room_token"] == _room_token(config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("granted", "sends"), [((ALICE, BOB), True), ((ALICE,), False)],
    )
    async def test_under_outside_threads_the_thread_grants_decide(
        self, config, db_path, granted, sends,
    ):
        """Hand-written grants on the thread room clear the reply-all; one
        recipient without a grant holds the whole of it."""
        from istota.mail import thread_grants

        config.users[HOST].trusted_email_senders = []
        config.email.outbound_approval_floor = "outside_threads"
        task_ids = _start_thread(config)
        token = _room_token(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
            for address in granted:
                thread_grants.grant(conn, user_id=HOST, thread_key=token, address=address,
                                    source="draft_release", task_id=None)

        with capture_sends(message_id="<out@test.com>") as sent:
            ok = await deliver_email_result(config, task, _structured())

        assert ok is True
        grants = _rows(db_path, "SELECT address, last_used_at FROM email_thread_grants "
                                "ORDER BY address")
        drafts = _rows(db_path, "SELECT cc_addrs FROM outbound_drafts")
        if sends:
            assert sent.mail.cc == (ALICE, BOB)
            assert drafts == []
            assert all(g["last_used_at"] is not None for g in grants)
        else:
            assert len(sent) == 0
            assert [json.loads(d["cc_addrs"]) for d in drafts] == [[ALICE, BOB]]
            assert all(g["last_used_at"] is None for g in grants)

    @pytest.mark.asyncio
    async def test_a_grant_on_another_thread_does_not_clear(self, config, db_path):
        from istota.mail import thread_grants

        config.users[HOST].trusted_email_senders = []
        config.email.outbound_approval_floor = "outside_threads"
        task_ids = _start_thread(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
            for address in (ALICE, BOB):
                thread_grants.grant(conn, user_id=HOST, thread_key="rm_elsewhere",
                                    address=address, source="draft_release", task_id=None)

        with capture_sends() as sent:
            assert await deliver_email_result(config, task, _structured()) is True
        assert len(sent) == 0
        assert len(_rows(db_path, "SELECT id FROM outbound_drafts")) == 1

    @pytest.mark.asyncio
    async def test_a_single_correspondent_reply_is_unchanged(self, config, db_path):
        task_ids = _poll(config, sender=HOST_ADDR, to=(BOT,), message_id=ROOT)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])

        with capture_sends(message_id="<out@test.com>") as sent:
            await deliver_email_result(config, task, _structured())

        mail = sent.mail
        assert mail.to == (HOST_ADDR,)
        assert not mail.cc


async def _answer(config, task_id):
    """Deliver the task's answer; its (To, Cc) as mailed, and any drafts."""
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, task_id)
    with capture_sends(message_id="<out@test.com>") as sent:
        assert await deliver_email_result(config, task, _structured()) is True
    drafts = _rows(config.db_path, "SELECT to_addrs, cc_addrs FROM outbound_drafts")
    mailed = [(c.mail.to, tuple(c.mail.cc or ())) for c in sent.calls]
    held = [(tuple(json.loads(d["to_addrs"])), tuple(json.loads(d["cc_addrs"])))
            for d in drafts]
    return mailed, held


class TestTheReplyAnswersItsOwnMail:
    """The people of the mail that started the task, less anyone dropped since."""

    def _ask(self, config, *, sender=HOST_ADDR, to=(BOT,), cc=(), body="hello"):
        [task_id] = _poll(config, sender=sender, to=to, cc=cc, body=body,
                          message_id="<ask@test.com>", references=ROOT)
        return task_id

    def _later(self, config, *, sender, to, cc=(), message_id="<later@ext.example>"):
        _poll(config, sender=sender, to=to, cc=cc, message_id=message_id,
              references=ROOT)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("trusted", [True, False])
    async def test_a_later_mail_adds_nobody(self, config, trusted):
        _start_thread(config)
        task_id = self._ask(config)
        self._later(config, sender=ALICE, to=(HOST_ADDR, DAVE), cc=(BOT,))
        if not trusted:
            config.users[HOST].trusted_email_senders = []

        # The outbound check judges the host alone, so nothing waits either.
        assert await _answer(config, task_id) == ([((HOST_ADDR,), ())], [])

    @pytest.mark.asyncio
    async def test_the_deferred_output_file_goes_to_the_same_people(self, config):
        _start_thread(config)
        task_id = self._ask(config)
        self._later(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOT,))
        out = config.temp_dir / HOST
        out.mkdir(parents=True, exist_ok=True)
        (out / f"task_{task_id}_email_output.json").write_text(_structured("From the file."))

        assert await _answer(config, task_id) == ([((HOST_ADDR,), ())], [])

    @pytest.mark.asyncio
    async def test_a_person_dropped_since_is_left_out_and_nobody_joins(self, config):
        _start_thread(config)
        task_id = self._ask(config, to=(BOT, ALICE), cc=(BOB,))
        self._later(config, sender=ALICE, to=(HOST_ADDR, DAVE), cc=(BOT,))

        assert await _answer(config, task_id) == ([((HOST_ADDR,), (ALICE,))], [])

    @pytest.mark.asyncio
    async def test_a_held_answer_names_the_same_people(self, config):
        _start_thread(config)
        task_id = self._ask(config, to=(BOT, ALICE), cc=(BOB,))
        self._later(config, sender=ALICE, to=(HOST_ADDR, DAVE), cc=(BOT,))
        config.users[HOST].trusted_email_senders = []

        assert await _answer(config, task_id) == ([], [((HOST_ADDR,), (ALICE,))])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("sender", "to"), [
        (BOB, (BOT,)),
        (HOST_ADDR, (BOT,)),
        (HOST_ADDR, (BOT, "carol@work.test")),
        (BOB, (BOT, DAVE)),
    ], ids=["to-the-bot", "host-to-the-bot", "host-and-own-address", "between-others"])
    async def test_an_aside_drops_nobody(self, config, sender, to):
        config.users[HOST].email_addresses.append("carol@work.test")
        _start_thread(config)
        task_id = self._ask(config, to=(BOT, ALICE), cc=(BOB,))
        self._later(config, sender=sender, to=to)

        assert await _answer(config, task_id) == ([((HOST_ADDR,), (ALICE, BOB))], [])

    @pytest.mark.asyncio
    async def test_an_aside_does_not_hide_an_earlier_drop(self, config):
        _start_thread(config)
        task_id = self._ask(config, to=(BOT, ALICE), cc=(BOB,))
        self._later(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOT,))
        self._later(config, sender=BOB, to=(BOT,), message_id="<aside@ext.example>")

        assert await _answer(config, task_id) == ([((HOST_ADDR,), (ALICE,))], [])

    @pytest.mark.asyncio
    async def test_the_asker_is_answered_though_the_host_left_them_out(self, config):
        _start_thread(config)
        task_id = self._ask(config, sender=ALICE, to=(BOT, HOST_ADDR), cc=(BOB, DAVE),
                            body="Zorg, is Thursday free?")
        self._later(config, sender=HOST_ADDR, to=(BOB,), cc=(BOT,))

        assert await _answer(config, task_id) == ([((ALICE,), (HOST_ADDR, BOB))], [])

    @pytest.mark.asyncio
    async def test_a_mail_between_others_does_not_leave_the_host_out(self, config):
        _start_thread(config)
        task_id = self._ask(config, sender=ALICE, to=(BOT, HOST_ADDR), cc=(BOB, DAVE),
                            body="Zorg, is Thursday free?")
        self._later(config, sender=BOB, to=(ALICE,), cc=(BOT,))

        assert await _answer(config, task_id) == (
            [((ALICE,), (HOST_ADDR, BOB, DAVE))], [])

    @pytest.mark.asyncio
    async def test_without_the_host_the_askers_later_mail_decides(self, config):
        _start_thread(config)
        task_id = self._ask(config, sender=ALICE, to=(BOT,), cc=(BOB, DAVE))
        self._later(config, sender=ALICE, to=(BOT, BOB))

        assert await _answer(config, task_id) == ([((ALICE,), (BOB,))], [])

    @pytest.mark.asyncio
    async def test_the_host_stays_when_a_later_mail_uses_their_other_address(self, config):
        config.users[HOST].email_addresses.append("carol@work.test")
        _start_thread(config)
        task_id = self._ask(config, sender=ALICE, to=(BOT, HOST_ADDR), cc=(BOB,),
                            body="Zorg, is Thursday free?")
        self._later(config, sender=BOB, to=("carol@work.test",), cc=(ALICE, BOT))

        assert await _answer(config, task_id) == ([((ALICE,), (HOST_ADDR, BOB))], [])

    @pytest.mark.asyncio
    async def test_a_retry_copy_answers_the_original_mail(self, config):
        from istota.commands import _create_retry_task

        _start_thread(config)
        task_id = self._ask(config)
        self._later(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOT,))
        with db.get_db(config.db_path) as conn:
            first = _create_retry_task(conn, db.get_task(conn, task_id), "hello")
            copy = _create_retry_task(conn, db.get_task(conn, first), "hello")

        assert await _answer(config, copy) == ([((HOST_ADDR,), ())], [])

    @pytest.mark.asyncio
    async def test_a_mail_that_waited_for_approval_is_still_the_one_answered(self, config):
        _start_thread(config)
        config.email.confirm_sender_match = "gate"
        task_id = self._ask(config, to=(BOT, ALICE))
        self._later(config, sender=ALICE, to=(HOST_ADDR, DAVE), cc=(BOT,))
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
            assert task.status == "pending_confirmation"
            confirmations.approve(conn, task, config=config)

        assert await _answer(config, task_id) == ([((HOST_ADDR,), (ALICE,))], [])

    @pytest.mark.asyncio
    async def test_a_task_no_mail_started_answers_the_latest(self, config):
        _start_thread(config)
        self._later(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOT,))
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(
                conn, prompt="p", user_id=HOST, source_type="email",
                conversation_token=_room_token(config), output_target="email")

        assert await _answer(config, task_id) == ([((ALICE,), (HOST_ADDR,))], [])


# ---------------------------------------------------------------------------
# Stage 15's obligation: no mirror into a shared origin room
# ---------------------------------------------------------------------------


class TestNoMirrorIntoASharedRoom:
    def test_a_reply_to_a_sent_mail_is_not_mirrored_into_a_shared_origin_room(
        self, config, db_path,
    ):
        config.users["dan"] = UserConfig(email_addresses=["dan@test.com"])
        with db.get_db(db_path) as conn:
            db.register_room(conn, "web-shared", HOST, origin="web")
            db.add_web_room_member(conn, "web-shared", "dan")
            db.record_sent_email(
                conn, user_id=HOST, message_id="<out-1@test.com>",
                to_addr=ALICE, subject="Question",
                conversation_token="web-shared", origin_target="room:web-shared",
            )
        task_ids = _poll(config, sender=ALICE, to=(BOT,),
                         message_id="<a9@ext.example>",
                         references="<out-1@test.com>", subject="Re: Question")

        assert _rows(db_path, "SELECT id FROM messages WHERE room_token='web-shared'") == []
        with db.get_db(db_path) as conn:
            token = db.get_task(conn, task_ids[0]).conversation_token
            # The thread's own room, minted at the reply.
            assert token == db.resolve_room_token(conn, "email", "<out-1@test.com>")


# ---------------------------------------------------------------------------
# A private note about a thread room (ISSUE-608): never mailed
# ---------------------------------------------------------------------------


class TestThePrivateNote:
    @pytest.mark.asyncio
    async def test_a_note_about_a_thread_sends_no_mail(self, config, db_path):
        from istota.rooms import private_replies

        _start_thread(config)
        with db.get_db(db_path) as conn:
            delivery = private_replies.deliver_private(
                conn, config, user_id=HOST, about_token=_room_token(config),
                kind="confirmation", reference="7:abc", body="You are free after 7.")
        with capture_sends() as sent:
            ok = await private_replies.send_private(
                config, delivery, body="You are free after 7.")

        assert ok is False
        assert len(sent) == 0

    def test_a_shared_thread_asks_its_confirmations_privately(self, config, db_path):
        from istota.rooms import private_replies

        task_ids = _start_thread(config)
        with db.get_db(db_path) as conn:
            about = private_replies.park_about(conn, db.get_task(conn, task_ids[0]))
        assert about == _room_token(config)


# ---------------------------------------------------------------------------
# D10: the per-room answer
# ---------------------------------------------------------------------------


class TestTheContainerAnswer:
    def test_email_container_override_and_phone_membership(self):
        assert is_room_member_for("email", room_container=True)
        assert is_room_member_for("whatsapp", room_container=True)
        assert not is_room_member_for("email", room_container=False)
        assert is_room_member_for("sms", room_container=False)
        assert is_room_member_for("whatsapp", room_container=False)
        assert not is_room_member_for("ntfy", room_container=True)
        assert is_room_member_for("talk", room_container=False)


# ---------------------------------------------------------------------------
# The classifier reaches containers
# ---------------------------------------------------------------------------


class TestTheClassifierReachesContainers:
    def test_classify_ahead_asks_about_a_whatsapp_group(self, config, db_path):
        config.speech_gate.mode = "classifier"
        with db.get_db(db_path) as conn:
            db.register_room(conn, "wa-room", HOST, origin="whatsapp", name="Family")
            db.add_room_binding(conn, "wa-room", "whatsapp", "123@g.us")
            for ref in ("1@s.whatsapp.net", "2@s.whatsapp.net"):
                db.upsert_room_participant(
                    conn, room_token="wa-room", surface="whatsapp",
                    surface_ref=ref, kind="guest", acknowledged=True,
                )
        scripted = lambda prompt: '{"speak": true, "reason": "asked"}'  # noqa: E731
        with patch("istota.executor.build_speech_gate_completer", return_value=scripted):
            decision = classify_ahead(
                config, surface="whatsapp", surface_ref="123@g.us", user_id=HOST,
                text="what time?", is_group_chat=False, addressed_to_bot=False,
                room_container=True, author_label="Max",
            )
        assert decision is not None and decision.speak
        assert decision.rung == speech_gate.RUNG_CLASSIFIER

    def test_classify_ahead_skips_an_email_room_in_mention_mode(self, config, db_path):
        config.speech_gate.mode = "classifier"
        _start_thread(config)
        with patch("istota.executor.build_speech_gate_completer") as build:
            decision = classify_ahead(
                config, surface="email", surface_ref=ROOT, user_id=HOST,
                text="x", is_group_chat=False, addressed_to_bot=False,
                room_container=True,
            )
        assert decision is None
        build.assert_not_called()


# ---------------------------------------------------------------------------
# Memory: a co-participant's fact never reaches the principal's memory
# ---------------------------------------------------------------------------


class TestCoParticipantFactsAreNotExtracted:
    def test_a_shared_room_task_is_not_in_the_days_data(self, config, db_path):
        with db.get_db(db_path) as conn:
            shared = db.create_task(
                conn, prompt="Monika is pregnant, she told me", user_id=HOST,
                source_type="talk", conversation_token="grp", is_group_chat=True,
            )
            private = db.create_task(
                conn, prompt="I moved to Lisbon", user_id=HOST,
                source_type="talk", conversation_token="dm",
            )
            for tid in (shared, private):
                db.update_task_status(conn, tid, "completed", result="Noted.")
            data = gather_day_data(config, conn, HOST, 24, None)

        assert "Lisbon" in data
        assert "Monika" not in data


# ---------------------------------------------------------------------------
# Held posts and whispers reach the thread and the private view
# ---------------------------------------------------------------------------


class TestHeldPostsAndWhispers:
    def test_a_room_post_into_the_thread_is_refused(self, config, db_path):
        """Mail sent on the host's behalf is approved as a draft, so a post
        into an email thread is refused (`email_thread`); `email reply` is the
        way to send it, through the outbound gate."""
        from istota.relay.requests import RequestError
        from istota.rooms import private_replies

        _start_thread(config)
        with db.get_db(db_path) as conn:
            # From the host's own private chat, linked to the thread room.
            private = db.create_web_chat_room(conn, HOST, "Mine").token
            ident = db.create_task(conn, user_id=HOST, source_type="web",
                                   prompt="post it", conversation_token=private,
                                   about_room_token=_room_token(config))
            conn.execute("UPDATE tasks SET status='running' WHERE id=?", (ident,))
            with pytest.raises(RequestError, match="email_thread"):
                private_replies.hold_room_post(
                    conn, config, actor_user_id=HOST, task_id=ident,
                    request_key="p1", text="Thursday after 7 works")
            assert conn.execute(
                "SELECT COUNT(*) FROM whatsapp_skill_requests").fetchone()[0] == 0

    def test_a_guest_proposal_on_the_thread_is_not_made(self, config, db_path):
        """A guest turn in flight from before email on rooms gets no proposal:
        its answer could only be sent as a mail the host never approved."""
        from istota.rooms import private_replies

        _start_thread(config)
        task_ids = _poll(config, sender=ALICE, to=(BOT,), cc=(HOST_ADDR, BOB),
                         message_id="<a2@ext.example>", references=ROOT,
                         body="Zorg, is Carol free Thursday?")
        with db.get_db(db_path) as conn:
            conn.execute(
                "UPDATE tasks SET status='running', guest_participant_id = ("
                "SELECT id FROM room_participants WHERE surface_ref = ?) WHERE id=?",
                (ALICE, task_ids[0]),
            )
            task = db.get_task(conn, task_ids[0])
            assert private_replies.propose_guest_reply(conn, config, task, "She is.") is None

    def test_a_whisper_reaches_the_bell_and_no_mail(self, config, db_path):
        import asyncio

        from istota.rooms import private_replies
        from istota.relay import requests

        task_ids = _start_thread(config)
        with db.get_db(db_path) as conn:
            conn.execute("UPDATE tasks SET status='running' WHERE id=?", (task_ids[0],))
            private_replies.enqueue_whisper(conn, config, actor_user_id=HOST,
                                       task_id=task_ids[0], request_key="w1",
                                       text="Only for you.")
        with capture_sends() as sent, \
                patch("istota.notifications.store.deliver_pending"):
            asyncio.run(requests.drain_requests(config))

        assert len(sent) == 0
        rows = _rows(db_path, "SELECT title FROM notifications WHERE source='task_alert'")
        assert rows == [{"title": "Private note about Dinner plans"}]


class TestTheThreadRoomGate:
    def test_a_sender_not_on_the_thread_is_held_for_confirmation(self, config, db_path):
        """The chain's ids are bearer tokens: somebody who learned the root id
        but was never on the thread meets the untrusted-sender gate."""
        _start_thread(config)
        task_ids = _poll(config, sender="mallory@elsewhere.example", to=(BOT,),
                         message_id="<m1@elsewhere.example>", references=ROOT)

        with db.get_db(db_path) as conn:
            assert db.get_task(conn, task_ids[0]).status == "pending_confirmation"

    def test_a_person_on_the_thread_is_not(self, config, db_path):
        config.users[HOST].trusted_email_senders = []
        _start_thread(config)
        task_ids = _poll(config, sender=ALICE, to=(BOT,), cc=(HOST_ADDR,),
                         message_id="<a2@ext.example>", references=ROOT,
                         body="Zorg, Thursday?")

        with db.get_db(db_path) as conn:
            assert db.get_task(conn, task_ids[0]).status == "pending"

    @pytest.mark.parametrize("to", [(BOT,), ("bot+carol@test.com",)],
                             ids=["bot", "plus_address"])
    def test_answering_unknown_senders_still_asks_about_a_newcomer(
        self, config, db_path, to,
    ):
        """#1325 decision 6: the switch covers first contact only. Somebody new
        on an existing thread gets the host's yes, whichever address they use."""
        config.users[HOST].trusted_email_senders = []
        config.users[HOST].answer_unknown_senders = "on"
        _start_thread(config)
        outsider = "mallory@elsewhere.example"
        (held,) = _poll(config, sender=outsider, to=to,
                        message_id="<m1@elsewhere.example>", references=ROOT)

        with db.get_db(db_path) as conn:
            assert db.get_task(conn, held).status == "pending_confirmation"
            assert not threads.is_present(conn, _room_token(config), outsider)
        rows = _rows(db_path, "SELECT routing_method, answered_unknown "
                     "FROM processed_emails WHERE task_id = ?", (held,))
        assert rows == [{"routing_method": "thread_room", "answered_unknown": 0}]


# ---------------------------------------------------------------------------
# Review fixes
# ---------------------------------------------------------------------------


class TestAHeldMailStaysOutOfTheRoom:
    def test_a_held_sender_does_not_join_the_thread(self, config, db_path):
        """Held mail does not make its sender one of the thread's people, so
        their next mail is held again rather than passing the gate."""
        _start_thread(config)
        outsider = "mallory@elsewhere.example"
        first = _poll(config, sender=outsider, to=(BOT,),
                      message_id="<m1@elsewhere.example>", references=ROOT)
        second = _poll(config, sender=outsider, to=(BOT,),
                       message_id="<m2@elsewhere.example>", references=ROOT)

        with db.get_db(db_path) as conn:
            assert [db.get_task(conn, t).status for t in first + second] == [
                "pending_confirmation", "pending_confirmation"]
            assert not threads.is_present(conn, _room_token(config), outsider)

    def test_a_plain_yes_admits_the_sender_to_that_thread_only(self, config, db_path):
        """Approving a held mail is admission once per thread: the sender
        joins the thread's people, so their next mail on it runs ungated,
        while their mail on another thread still meets the gate. A plain yes
        writes no trust row."""
        config.users[HOST].trusted_email_senders = []
        _start_thread(config)
        outsider = "mallory@elsewhere.example"
        (held,) = _poll(config, sender=outsider, to=(BOT,),
                        message_id="<m1@elsewhere.example>", references=ROOT)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, held)
            assert task.status == "pending_confirmation"
            confirmations.approve(conn, task, config=config)
            assert threads.is_present(conn, _room_token(config), outsider)

        same = _poll(config, sender=outsider, to=(BOT,),
                     message_id="<m2@elsewhere.example>",
                     references=f"{ROOT} <m1@elsewhere.example>")
        other = _poll(config, sender=outsider, to=("bot+carol@test.com",),
                      message_id="<x2@elsewhere.example>",
                      references="<other-root@test.com>", subject="Something else")

        with db.get_db(db_path) as conn:
            assert [db.get_task(conn, t).status for t in same + other] == [
                "pending", "pending_confirmation"]
            assert db.get_task(conn, same[0]).conversation_token == _room_token(config)
        assert _rows(db_path, "SELECT * FROM trusted_email_senders") == []

    def test_approving_an_in_reply_to_only_reply_lands_in_its_thread(
        self, config, db_path,
    ):
        """A client that keeps In-Reply-To alone: approval rebuilds the mail
        from `processed_emails`, which has to carry that header, or the reply
        mints a second room (or none) instead of joining its thread."""
        config.users[HOST].trusted_email_senders = []
        _start_thread(config)
        outsider = "dave@else.example"
        _UID[0] += 1
        uid = str(_UID[0])
        envelope = EmailEnvelope(id=uid, subject="Re: Dinner plans", sender=outsider,
                                 date="Mon, 01 Jan 2026 12:00:00 +0000", is_read=False)
        email = Email(id=uid, subject="Re: Dinner plans", sender=outsider,
                      date="Mon, 01 Jan 2026 12:00:00 +0000", body="hi",
                      attachments=[], message_id="<d1@else.example>", references=None,
                      in_reply_to=ROOT, to=(BOT, HOST_ADDR), cc=(),
                      authentication_results=None)
        with (
            patch("istota.transport.email.inbound.list_emails", return_value=[envelope]),
            patch("istota.transport.email.inbound.read_email", return_value=email),
            patch("istota.transport.email.inbound.download_attachments", return_value=[]),
            patch("istota.transport.email.inbound._deliver_confirmation_prompts"),
            patch("istota.transport.email.inbound._deliver_dmarc_alerts"),
        ):
            (held,) = poll_emails(config)

        with db.get_db(db_path) as conn:
            task = db.get_task(conn, held)
            assert task.status == "pending_confirmation"
            confirmations.approve(conn, task, config=config)
            task = db.get_task(conn, held)
        assert task.conversation_token == _room_token(config)
        assert len(_rows(db_path, "SELECT token FROM rooms WHERE origin='email'")) == 1

    @staticmethod
    def _held_on_a_vetoed_thread(config):
        """A stranger's held reply on a thread the host then switched off."""
        from istota.rooms import veto
        from istota.transport._types import ParticipantRef

        config.users[HOST].trusted_email_senders = []
        _start_thread(config)
        (held,) = _poll(config, sender="mallory@elsewhere.example", to=(BOT,),
                        message_id="<m1@elsewhere.example>", references=ROOT)
        token = _room_token(config)
        with db.get_db(config.db_path) as conn:
            host = ParticipantRef(surface="email", surface_ref=HOST_ADDR,
                                  user_id=HOST, display_name=None)
            assert veto.apply(conn, config, room_token=token, author=host,
                              verb=veto.OFF) is not None
            assert db.get_task(conn, held).status == "pending_confirmation"
        return held, token

    @staticmethod
    def _nothing_admitted_and_nothing_runs(config, held, token):
        outsider = "mallory@elsewhere.example"
        with db.get_db(config.db_path) as conn:
            assert not threads.is_present(conn, token, outsider)
            assert db.get_task(conn, held).status == "cancelled"
        assert _rows(config.db_path, "SELECT id FROM room_participants "
                     "WHERE room_token=? AND surface_ref=?", (token, outsider)) == []
        bell = _rows(config.db_path, "SELECT state FROM notifications WHERE "
                     "source='confirmation' AND object_id=?", (str(held),))
        assert bell and all(r["state"] == "resolved" for r in bell)

    def test_approving_on_a_vetoed_thread_admits_nobody_and_runs_nothing(
        self, config,
    ):
        """ISSUE-650: a held mail approved after the host switched the thread
        off records no participant (D12) and settles the task cancelled, rather
        than confirming it into a model run whose answer nothing can deliver."""
        held, token = self._held_on_a_vetoed_thread(config)
        with db.get_db(config.db_path) as conn:
            ack = confirmations.apply_answer(
                conn, db.get_task(conn, held),
                confirmations.Answer(approve=True, trust_sender=False), config=config)
        assert ack == confirmations.SWITCHED_OFF_ACK
        self._nothing_admitted_and_nothing_runs(config, held, token)

    def test_a_confirm_command_says_it_was_cancelled(self, config):
        import asyncio

        from istota.commands import CommandContext, cmd_confirm

        held, token = self._held_on_a_vetoed_thread(config)
        with db.get_db(config.db_path) as conn:
            ctx = CommandContext(config, conn, HOST, None, str(held), surface="email")
            reply = asyncio.run(cmd_confirm(ctx))
        reply = getattr(reply, "text", reply)
        assert reply.startswith(f"Cancelled #{held}")
        assert confirmations.SWITCHED_OFF_ACK in reply
        self._nothing_admitted_and_nothing_runs(config, held, token)

    def test_the_web_confirm_refuses_and_keeps_the_cancel(self, config, monkeypatch):
        from fastapi import HTTPException

        from istota.webui import app as webapp

        held, token = self._held_on_a_vetoed_thread(config)
        monkeypatch.setattr(webapp, "_config", config)
        with pytest.raises(HTTPException) as refused:
            webapp._chat_confirm_task(held, HOST)
        assert refused.value.status_code == 409
        assert refused.value.detail == confirmations.SWITCHED_OFF_ACK
        self._nothing_admitted_and_nothing_runs(config, held, token)

    def test_a_held_body_is_not_in_the_rooms_transcript(self, config, db_path):
        _start_thread(config)
        _poll(config, sender="mallory@elsewhere.example", to=(BOT,),
              message_id="<m1@elsewhere.example>", references=ROOT, body="EVIL-BODY")

        rows = _rows(db_path, "SELECT body FROM messages WHERE room_token=?",
                     (_room_token(config),))
        assert not any("EVIL-BODY" in r["body"] for r in rows)


MALLORY = "mallory@elsewhere.example"


def _grants(db_path):
    return _rows(db_path, "SELECT thread_key, address, source, task_id, granted_at, "
                          "last_used_at, revoked_at FROM email_thread_grants "
                          "ORDER BY thread_key, address")


def _flag(db_path, sender, count=3):
    """Enough flagged mails from ``sender`` to hold its next one (threshold 3)."""
    with db.get_db(db_path) as conn:
        for n in range(count):
            conn.execute(
                "INSERT INTO email_sender_flags (user_id, sender, task_id, reason) "
                "VALUES (?, ?, ?, 'other')", (HOST, sender, 90_000 + n),
            )


def _admit_mallory(config):
    """A newcomer on the host's thread, held and then approved with a yes."""
    _start_thread(config)
    (held,) = _poll(config, sender=MALLORY, to=(BOT,),
                    message_id="<m1@elsewhere.example>", references=ROOT)
    with db.get_db(config.db_path) as conn:
        confirmations.approve(conn, db.get_task(conn, held), config=config)
    return held


class TestAYesGrantsTheNewcomer:
    """`inbound_admit`: the user's yes to a held mail grants its sender on the
    thread it is admitted to, and on nothing else."""

    def test_a_yes_grants_the_sender_on_that_thread_only(self, config, db_path):
        config.users[HOST].trusted_email_senders = []
        held = _admit_mallory(config)

        assert [(g["thread_key"], g["address"], g["source"], g["task_id"])
                for g in _grants(db_path)] == [
            (_room_token(config), MALLORY, "inbound_admit", held)]

    def test_a_yes_to_a_first_contact_grants_on_the_room_it_mints(self, config, db_path):
        config.users[HOST].trusted_email_senders = []
        (held,) = _poll(config, sender=MALLORY, to=("bot+carol@test.com",),
                        message_id="<first@elsewhere.example>", subject="Hello")
        with db.get_db(db_path) as conn:
            confirmations.approve(conn, db.get_task(conn, held), config=config)
            token = db.get_task(conn, held).conversation_token
        assert token is not None
        assert [(g["thread_key"], g["address"], g["source"])
                for g in _grants(db_path)] == [(token, MALLORY, "inbound_admit")]

    def test_a_yes_to_a_flagged_senders_mail_grants_nothing(self, config, db_path):
        """The flagged-sender question offers a plain yes to process the mail
        and says nothing of replying unasked, so the yes grants nothing."""
        config.users[HOST].trusted_email_senders = []
        config.email.outbound_approval_floor = "outside_threads"
        _flag(db_path, MALLORY)
        held = _admit_mallory(config)

        with db.get_db(db_path) as conn:
            assert db.get_task(conn, held).conversation_token == _room_token(config)
        assert _grants(db_path) == []

    def test_a_revoked_grant_stays_revoked_after_a_yes_to_a_flagged_sender(
        self, config, db_path,
    ):
        config.users[HOST].trusted_email_senders = []
        _admit_mallory(config)
        token = _room_token(config)
        with db.get_db(db_path) as conn:
            assert thread_grants.revoke(conn, user_id=HOST, thread_key=token, address=MALLORY)
        _flag(db_path, MALLORY)
        (held,) = _poll(config, sender=MALLORY, to=(BOT,),
                        message_id="<m2@elsewhere.example>",
                        references=f"{ROOT} <m1@elsewhere.example>")
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, held)
            assert task.status == "pending_confirmation"
            confirmations.approve(conn, task, config=config)

        (grant,) = _grants(db_path)
        assert grant["address"] == MALLORY and grant["revoked_at"] is not None

    def test_a_declined_mail_grants_nothing(self, config, db_path):
        config.users[HOST].trusted_email_senders = []
        _start_thread(config)
        (held,) = _poll(config, sender=MALLORY, to=(BOT,),
                        message_id="<m1@elsewhere.example>", references=ROOT)
        with db.get_db(db_path) as conn:
            confirmations.decline(conn, db.get_task(conn, held))
        assert _grants(db_path) == []

    def test_an_answered_unknown_first_contact_writes_no_grant(self, config, db_path):
        """Spec 4's switch admits without a yes, so it grants nothing: only a
        human act on the thread does."""
        config.users[HOST].trusted_email_senders = []
        answer_strangers(config, HOST)
        config.email.outbound_approval_floor = "outside_threads"
        (task_id,) = _poll(config, sender=MALLORY, to=("bot+carol@test.com",),
                           message_id="<first@elsewhere.example>", subject="Hello",
                           auth=sender_pass(MALLORY))
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_id)
        assert task.status == "pending"
        assert task.conversation_token is not None
        assert _grants(db_path) == []

    @pytest.mark.asyncio
    async def test_a_cc_the_newcomer_adds_is_held_until_approved(self, config, db_path):
        """The admitted correspondent Cc's someone new: their mail passes
        inbound, the new person gets no grant, and the reply-all to them is
        held whole. Approving it grants them on that thread."""
        from istota.mail import drafts

        config.users[HOST].trusted_email_senders = []
        config.email.outbound_approval_floor = "outside_threads"
        _admit_mallory(config)
        token = _room_token(config)
        (task_id,) = _poll(config, sender=MALLORY, to=(BOT,), cc=(HOST_ADDR, DAVE),
                           message_id="<m2@elsewhere.example>",
                           references=f"{ROOT} <m1@elsewhere.example>",
                           body="Zorg, can Dave come too?")
        assert [g["address"] for g in _grants(db_path)] == [MALLORY]
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_id)
        assert task.status == "pending" and task.conversation_token == token

        with capture_sends() as sent:
            assert await deliver_email_result(config, task, _structured()) is True
        assert len(sent) == 0
        [draft] = _rows(db_path, "SELECT id, to_addrs, cc_addrs FROM outbound_drafts")
        assert DAVE in json.loads(draft["to_addrs"]) + json.loads(draft["cc_addrs"])
        assert [g["address"] for g in _grants(db_path)] == [MALLORY]

        with capture_sends(message_id="<released@test.com>") as sent:
            drafts.release(config, draft["id"])
        assert len(sent) == 1
        assert [(g["thread_key"], g["address"], g["source"])
                for g in _grants(db_path)] == [
            (token, DAVE, "draft_release"), (token, MALLORY, "draft_release")]


class TestNoGrantIsDerivedFromMail:
    @pytest.mark.parametrize("policy", ["outside_threads", "untrusted"])
    def test_inbound_mail_writes_and_refreshes_no_grant(self, config, db_path, policy):
        """Mail arriving is never a human act on the thread: a new sender, a new
        Cc on the thread and a granted correspondent's own reply leave the
        grants table exactly as it was, `last_used_at` included."""
        from istota.mail import thread_grants

        config.users[HOST].trusted_email_senders = []
        config.email.outbound_approval_floor = policy
        _start_thread(config)
        token = _room_token(config)
        with db.get_db(db_path) as conn:
            thread_grants.grant(conn, user_id=HOST, thread_key=token, address=ALICE,
                                source="draft_release", task_id=None)
            conn.commit()
        before = _grants(db_path)

        _poll(config, sender=MALLORY, to=(BOT,),
              message_id="<m1@elsewhere.example>", references=ROOT)
        _poll(config, sender=BOB, to=(BOT,), cc=(HOST_ADDR, DAVE),
              message_id="<b2@ext.example>", references=ROOT, body="Zorg, adding Dave")
        _poll(config, sender=ALICE, to=(BOT,), cc=(HOST_ADDR,),
              message_id="<a2@ext.example>", references=f"{ROOT} <b2@ext.example>",
              body="Zorg, Thursday?")
        _poll(config, sender="new@elsewhere.example", to=("bot+carol@test.com",),
              message_id="<n1@elsewhere.example>", subject="Hello")

        assert _grants(db_path) == before


class TestTheQuestionSaysWhatAYesGrants:
    def _prompt(self, config, task_id):
        with db.get_db(config.db_path) as conn:
            return db.get_task(conn, task_id).confirmation_prompt

    def test_a_thread_newcomer_under_outside_threads(self, config):
        config.users[HOST].trusted_email_senders = []
        config.email.outbound_approval_floor = "outside_threads"
        _start_thread(config)
        (held,) = _poll(config, sender=MALLORY, to=(BOT,),
                        message_id="<m1@elsewhere.example>", references=ROOT)
        prompt = self._prompt(config, held)
        assert ("Answering yes also lets Zorg reply to them on this thread "
                "without asking you. 'yes trust' lets it write to them anywhere."
                ) in prompt
        assert "Trusting also lets mail" not in prompt

    def test_a_first_contact_under_outside_threads(self, config):
        config.users[HOST].trusted_email_senders = []
        config.email.outbound_approval_floor = "outside_threads"
        (held,) = _poll(config, sender=MALLORY, to=("bot+carol@test.com",),
                        message_id="<first@elsewhere.example>", subject="Hello")
        prompt = self._prompt(config, held)
        assert ("Answering yes starts a thread with them, and Zorg can reply on "
                "it without asking you. 'yes trust' lets it write to them anywhere."
                ) in prompt
        assert "Trusting also lets mail" not in prompt

    def test_under_untrusted_the_trust_note_is_unchanged(self, config):
        config.users[HOST].trusted_email_senders = []
        _start_thread(config)
        (held,) = _poll(config, sender=MALLORY, to=(BOT,),
                        message_id="<m1@elsewhere.example>", references=ROOT)
        prompt = self._prompt(config, held)
        assert ("Trusting also lets mail to this address go out without waiting "
                "for your approval.") in prompt
        assert "Answering yes" not in prompt


class TestTheChainFindsTheRoom:
    def test_a_reply_naming_only_a_later_message_lands_in_the_same_room(
        self, config, db_path,
    ):
        _start_thread(config)
        _poll(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOB, BOT),
              message_id="<a2@ext.example>", references=ROOT)
        # A client that keeps In-Reply-To alone, naming Alice's message.
        email_in_reply_to = "<a2@ext.example>"
        _UID[0] += 1
        uid = str(_UID[0])
        envelope = EmailEnvelope(id=uid, subject="Re: Dinner plans", sender=BOB,
                                 date="Mon, 01 Jan 2026 12:00:00 +0000", is_read=False)
        email = Email(id=uid, subject="Re: Dinner plans", sender=BOB,
                      date="Mon, 01 Jan 2026 12:00:00 +0000", body="ok",
                      attachments=[], message_id="<b3@ext.example>",
                      in_reply_to=email_in_reply_to, to=(ALICE, HOST_ADDR),
                      cc=(BOT,), authentication_results=None)
        with (
            patch("istota.transport.email.inbound.list_emails", return_value=[envelope]),
            patch("istota.transport.email.inbound.read_email", return_value=email),
            patch("istota.transport.email.inbound.download_attachments", return_value=[]),
            patch("istota.transport.email.inbound._deliver_confirmation_prompts"),
            patch("istota.transport.email.inbound._deliver_dmarc_alerts"),
        ):
            poll_emails(config)

        assert len(_rows(db_path, "SELECT token FROM rooms WHERE origin='email'")) == 1
        rows = _rows(db_path, "SELECT author_label FROM messages WHERE room_token=? "
                     "AND role='user' ORDER BY id", (_room_token(config),))
        assert rows[-1]["author_label"] == BOB

    def test_a_reply_to_the_bots_own_mail_alone_lands_in_the_room(self, config, db_path):
        _start_thread(config)
        with db.get_db(db_path) as conn:
            db.record_sent_email(
                conn, user_id=HOST, message_id="<bot-out@test.com>", to_addr=ALICE,
                subject="Re: Dinner plans", conversation_token=_room_token(config),
            )
        _poll(config, sender=ALICE, to=(HOST_ADDR, BOB), cc=(BOT,),
              message_id="<a5@ext.example>", references="<bot-out@test.com>")

        assert len(_rows(db_path, "SELECT token FROM rooms WHERE origin='email'")) == 1
        rows = _rows(db_path, "SELECT author_label FROM messages WHERE room_token=? "
                     "AND role='user' ORDER BY id", (_room_token(config),))
        assert rows[-1]["author_label"] == ALICE


class TestTheReplyIsThreadedToItsTrigger:
    @pytest.mark.asyncio
    async def test_a_later_message_moves_neither_the_recipients_nor_the_threading(
        self, config, db_path,
    ):
        task_ids = _poll(config, sender=HOST_ADDR, to=(BOT, ALICE), cc=(BOB,),
                         message_id=ROOT)
        # Alice answers on the thread with the bot only in Cc: recorded, no task.
        _poll(config, sender=ALICE, to=(HOST_ADDR,), cc=(BOT,),
              message_id="<a2@ext.example>", references=ROOT)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])

        with capture_sends(message_id="<out@test.com>") as sent:
            await deliver_email_result(config, task, _structured())

        mail = sent.mail
        assert mail.in_reply_to == ROOT
        assert mail.to == (HOST_ADDR,)
        assert mail.cc == (ALICE,)


class TestAQuestionInAThreadRoomParks:
    @patch("istota.scheduler.post_result_to_email", return_value=True)
    @patch("istota.scheduler.run_coro", return_value=True)
    def test_the_hosts_question_goes_to_their_private_room_not_the_thread(
        self, mock_run_coro, mock_post_email, config, db_path,
    ):
        from istota.scheduler import process_one_task

        task_ids = _start_thread(config)
        with db.get_db(db_path) as conn:
            private = db.create_web_chat_room(conn, HOST, "Mine").token
            rooms_before = conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        with patch(
            "istota.scheduler.execute_task",
            return_value=(True, "Shall I tell Alice Thursday works? Please confirm.",
                          None, None),
        ):
            process_one_task(config)

        with db.get_db(db_path) as conn:
            assert db.get_task(conn, task_ids[0]).status == "pending_confirmation"
            rows = conn.execute(
                "SELECT about_room_token, delivery_reference FROM messages "
                "WHERE room_token = ?", (private,)).fetchall()
            rooms_after = conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        (row,) = rows
        assert row["about_room_token"] == _room_token(config)
        assert row["delivery_reference"].startswith(f"private-confirmation:{task_ids[0]}:")
        assert rooms_after == rooms_before
        mock_post_email.assert_not_called()


class TestAGuestProposalCarriesTheComposedMail:
    def test_the_envelope_body_not_the_narration(self, config, db_path):
        from istota.transport.email.outbound import composed_email_body

        task_ids = _start_thread(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
        envelope = json.dumps({"subject": "", "body": "Thursday at 7.", "format": "plain"})

        assert composed_email_body(config, task, envelope) == "Thursday at 7."
        assert composed_email_body(config, task, "plain prose") == "plain prose"


# ---------------------------------------------------------------------------
# ISSUE-612: a mail the bot sent into the thread is the bot's turn, with a card
# ---------------------------------------------------------------------------


def _mail_rows(db_path, token):
    return _rows(db_path, "SELECT id, role, task_id, body, outgoing_mail FROM messages "
                 "WHERE room_token=? AND outgoing_mail IS NOT NULL ORDER BY id", (token,))


async def _answer_by_mail(config, db_path, shown, mailed=None):
    """The host's question answered: the answer stored in the room, then
    mailed reply-all on the thread."""
    task_ids = _start_thread(config)
    token = _room_token(config)
    with db.get_db(db_path) as conn:
        task = db.get_task(conn, task_ids[0])
        db.store_turn_message(conn, token, role="assistant", task_id=task.id,
                              body=shown, origin_surface="email")
    with capture_sends(message_id="<out@test.com>") as sent:
        await deliver_email_result(config, task, _structured(mailed or shown))
    return sent, token


class TestTheBotsMailIsACard:

    @pytest.mark.asyncio
    async def test_the_footer_does_not_put_the_body_on_the_card(self, config, db_path):
        config.email.thread_disclosure_footer = True
        reply, token = await _answer_by_mail(config, db_path, "Thursday after 7 works")

        assert "\n\n--\n" in reply.mail.body
        (row,) = _mail_rows(db_path, token)
        assert "body" not in json.loads(row["outgoing_mail"])

    @pytest.mark.parametrize(("row", "mailed", "differs"), [
        ("OK", "OK", False),
        ("OK", "OK\n\n--\nWritten by Zorg.", False),
        # A row that is only the start of the mail hides nothing.
        ("OK", "OK, but Bob cannot come.", True),
        ("I told them.", "Thursday works.", True),
    ])
    def test_what_counts_as_a_different_mail(self, row, mailed, differs):
        assert db.mailed_body_differs(row, mailed) is differs

    @pytest.mark.asyncio
    async def test_an_ordinary_answer_is_stamped_with_the_mail_it_sent(self, config, db_path):
        task_ids = _start_thread(config)
        token = _room_token(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
            # What the scheduler stores before delivery: the answer to the host.
            db.store_turn_message(conn, token, role="assistant", task_id=task.id,
                                  body="I told them Thursday at 7.", origin_surface="email")

        with capture_sends(message_id="<out@test.com>"):
            await deliver_email_result(config, task, _structured("Thursday at 7 works."))

        (row,) = _mail_rows(db_path, token)
        assert row["task_id"] == task.id
        mail = json.loads(row["outgoing_mail"])
        # The mailed text differs from the answer shown, so the card carries it.
        assert mail == {"to": [HOST_ADDR], "cc": [ALICE, BOB], "subject": "Re: Dinner plans",
                        "state": "sent", "body": "Thursday at 7 works."}

    @pytest.mark.asyncio
    async def test_a_held_reply_reads_held_then_sent_once_released(self, config, db_path):
        from istota.mail import drafts

        config.users[HOST].trusted_email_senders = []
        task_ids = _start_thread(config)
        token = _room_token(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
            db.store_turn_message(conn, token, role="assistant", task_id=task.id,
                                  body="Thursday at 7 works.", origin_surface="email")

        with capture_sends() as sent:
            await deliver_email_result(config, task, _structured())
        assert len(sent) == 0
        (row,) = _mail_rows(db_path, token)
        mail = json.loads(row["outgoing_mail"])
        assert mail["state"] == "held" and isinstance(mail["draft_id"], int)
        assert "body" not in mail

        with capture_sends(message_id="<rel@test.com>") as sent:
            drafts.release(config, mail["draft_id"], by="web")
        assert json.loads(_mail_rows(db_path, token)[0]["outgoing_mail"])["state"] == "sent"

    @pytest.mark.asyncio
    async def test_a_discarded_draft_reads_discarded(self, config, db_path):
        from istota.mail import drafts

        config.users[HOST].trusted_email_senders = []
        task_ids = _start_thread(config)
        token = _room_token(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
            db.store_turn_message(conn, token, role="assistant", task_id=task.id,
                                  body="Thursday at 7 works.", origin_surface="email")
        with capture_sends():
            await deliver_email_result(config, task, _structured())
        draft_id = json.loads(_mail_rows(db_path, token)[0]["outgoing_mail"])["draft_id"]

        with db.get_db(db_path) as conn:
            drafts.discard(conn, draft_id, by="web")
        assert json.loads(_mail_rows(db_path, token)[0]["outgoing_mail"])["state"] == "discarded"

    @pytest.mark.asyncio
    async def test_an_answer_the_room_does_not_hold_gets_no_row(self, config, db_path):
        """Only a row the room already holds is stamped; none is created."""
        task_ids = _start_thread(config)
        with db.get_db(db_path) as conn:
            task = db.get_task(conn, task_ids[0])
        with capture_sends(message_id="<out@test.com>"):
            await deliver_email_result(config, task, _structured())
        assert _mail_rows(db_path, _room_token(config)) == []

    @pytest.mark.asyncio
    async def test_the_web_transcript_carries_the_card(self, config, db_path):
        pytest.importorskip("fastapi")
        from istota.webui import app as web_app

        _, token = await _answer_by_mail(config, db_path, "Thursday after 7 works")
        prev = web_app._config
        web_app._config = config
        try:
            page = web_app._chat_room_messages(HOST, token, 20)
        finally:
            web_app._config = prev

        (bubble,) = [m for m in page["messages"] if m.get("mail")]
        assert bubble["role"] == "assistant"
        assert bubble["text"] == "Thursday after 7 works"
        # The viewer's own address is named "you" on the card (stage 3); no
        # private room exists here, so there is no link to one.
        assert bubble["mail"] == {"to": [HOST_ADDR], "cc": [ALICE, BOB],
                                  "subject": "Re: Dinner plans", "state": "sent",
                                  "labels": {HOST_ADDR: "you"}}


# ---------------------------------------------------------------------------
# The thread records the mail, not the model's report (#636 part 3)
# ---------------------------------------------------------------------------


def _complete(config, result, *, deferred_body=None, task_id=None):
    """Run the scheduler on the next task with ``result`` as the model's
    answer and, when given, ``deferred_body`` as its `email output` file.
    Delivery runs for real up to the SMTP seam."""
    from istota.executor import task_deferred_dir
    from istota.scheduler import process_one_task

    if deferred_body is not None:
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
        out = task_deferred_dir(config, task)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"task_{task.id}_email_output.json").write_text(json.dumps(
            {"subject": "", "body": deferred_body, "format": "plain"}))
    with (
        capture_sends(message_id="<out@test.com>") as sent,
        patch("istota.scheduler.execute_task", return_value=(True, result, None, None)),
    ):
        process_one_task(config)
    return sent


def _assistant_rows(db_path, token):
    return _rows(db_path, "SELECT body, outgoing_mail FROM messages "
                 "WHERE room_token = ? AND role = 'assistant'", (token,))


class TestTheThreadRecordsTheMail:
    def test_the_row_is_the_deferred_mail_not_the_report(self, config, db_path):
        (task_id,) = _start_thread(config)
        reply = _complete(
            config, "I told them Thursday at 7, which clashes with your course.",
            deferred_body="Thursday at 7 works.", task_id=task_id,
        )

        assert len(reply) == 1
        (row,) = _assistant_rows(db_path, _room_token(config))
        assert row["body"] == "Thursday at 7 works."
        # The row is the mail, so the card does not repeat the body.
        mail = json.loads(row["outgoing_mail"])
        assert mail["state"] == "sent" and "body" not in mail

    def test_an_envelope_result_is_its_body(self, config, db_path):
        _start_thread(config)
        _complete(config, _structured("Friday then."))
        (row,) = _assistant_rows(db_path, _room_token(config))
        assert row["body"] == "Friday then."

    def test_no_action_leaves_no_row(self, config, db_path):
        _start_thread(config)
        reply = _complete(config, "NO_ACTION: nothing for anyone here.")
        assert len(reply) == 0
        assert _assistant_rows(db_path, _room_token(config)) == []

    def test_an_answer_with_no_mail_leaves_no_row(self, config, db_path):
        """A model that answered without `email output` mailed nothing, so
        the thread has nothing to record."""
        _start_thread(config)
        reply = _complete(config, "Thursday clashes with your first-aid course.")
        assert len(reply) == 0
        assert _assistant_rows(db_path, _room_token(config)) == []

    def test_control_the_private_email_room_keeps_the_answer(self, config, db_path):
        from istota.transport.email import email_conversation_token

        (task_id,) = _poll(config, sender=HOST_ADDR, to=(BOT,),
                           message_id="<p1@test.com>", body="What is on today?")
        _complete(config, "Nothing until the evening.",
                  deferred_body="Your day is clear.", task_id=task_id)
        with db.get_db(db_path) as conn:
            token = db.resolve_room_token(conn, "email", email_conversation_token(HOST))
        (row,) = _assistant_rows(db_path, token)
        assert row["body"] == "Nothing until the evening."


# ---------------------------------------------------------------------------
# Read-side ownership agrees with the poll (ISSUE-1143)
# ---------------------------------------------------------------------------


class TestAThreadRoomsMailIsItsHosts:
    """The skill's mailbox scope resolves the owner the poll filed it under.

    A correspondent's reply on a thread room the bot has not mailed into has
    no `sent_emails` row, so before the thread-room rung `resolve_email_owner`
    called it nobody's, and every other user's `all` scope showed the host's
    correspondence as shared-pool mail.
    """

    def _reply(self):
        return Email(
            id="9", subject="Re: Dinner plans", sender=ALICE, date="",
            body="Thursday works for me", attachments=[],
            message_id="<reply-1@ext.example>", references=ROOT,
            to=(HOST_ADDR, BOT), cc=(), authentication_results=None,
        )

    def _poll_reply(self, config):
        config.users["dora"] = UserConfig(email_addresses=["dora@test.com"])
        _start_thread(config)
        room = _room_token(config)
        assert room
        _poll(config, sender=ALICE, to=(HOST_ADDR, BOT),
              message_id="<reply-1@ext.example>", references=ROOT,
              body="Thursday works for me")
        return room

    def test_a_correspondents_reply_is_owned_by_the_host(self, config, db_path):
        from istota.mail.ownership import owner_in_scope, resolve_email_owner

        room = self._poll_reply(config)
        with db.get_db(db_path) as conn:
            row = conn.execute(
                "SELECT user_id, thread_id FROM processed_emails "
                "WHERE sender_email = ?", (ALICE,)).fetchone()
            assert row["user_id"] == HOST and row["thread_id"] == room
            owner = resolve_email_owner(config, conn, self._reply())
        assert owner == HOST
        assert not owner_in_scope(owner, "all", "dora", reads_bot_mail=True)
        assert owner_in_scope(owner, "mine", HOST, reads_bot_mail=False)

    def test_another_users_list_does_not_show_it(self, config, db_path, monkeypatch):
        from unittest.mock import MagicMock

        from istota.skills.email import cmd_list

        self._poll_reply(config)
        reply = self._reply()
        envelope = EmailEnvelope(
            id=reply.id, subject=reply.subject, sender=reply.sender, date="",
            is_read=False, to=reply.to, references=reply.references,
        )
        monkeypatch.setattr("istota.config.load_config", lambda *a, **k: config)
        for name, value in (("SMTP_HOST", "smtp.test"), ("IMAP_HOST", "imap.test"),
                            ("IMAP_USER", "u"), ("IMAP_PASSWORD", "p"),
                            ("SMTP_FROM", BOT)):
            monkeypatch.setenv(name, value)
        args = MagicMock(account=None, folder=None, scope="all", limit=20,
                         since=None, from_addr=None, unread=False)
        seen = {}
        for user in ("dora", HOST):
            monkeypatch.setenv("ISTOTA_USER_ID", user)
            with patch("istota.skills.email.list_emails", return_value=[envelope]):
                seen[user] = [e["id"] for e in cmd_list(args)["emails"]]
        assert seen == {"dora": [], HOST: ["9"]}

    def test_the_hosts_mine_prefilter_names_the_room(self, config, db_path):
        from istota.skills.email import _mine_criteria

        self._poll_reply(config)
        # The host's private email room is bound by a token, not a Message-ID.
        _poll(config, sender=HOST_ADDR, to=(BOT,), message_id="<p1@test.com>",
              body="What is on today?")
        with db.get_db(db_path) as conn:
            host = str(_mine_criteria(config, config.email, HOST, conn))
            dora = str(_mine_criteria(config, config.email, "dora", conn))
        assert 'HEADER "References" "root-1@test.com"' in host
        assert 'HEADER "In-Reply-To" "root-1@test.com"' in host
        assert "email-" not in host
        assert "root-1@test.com" not in dora

    def test_a_busy_sender_keeps_the_room_in_one_budget(self, config, db_path):
        """Sends and room roots share the cap, so neither crowds the other out
        and the SEARCH stays the length the cap was chosen for."""
        from istota.skills.email import _MINE_THREAD_MAX_IDS, _mine_criteria

        self._poll_reply(config)
        with db.get_db(db_path) as conn:
            for i in range(_MINE_THREAD_MAX_IDS + 5):
                db.record_sent_email(conn, user_id=HOST, message_id=f"<s{i}@test.com>",
                                     to_addr="client@ext.example")
            crit = str(_mine_criteria(config, config.email, HOST, conn))
        assert 'HEADER "References" "root-1@test.com"' in crit
        assert crit.count('HEADER "References"') == _MINE_THREAD_MAX_IDS
