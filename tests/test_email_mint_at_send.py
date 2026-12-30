"""Email on rooms, stage 1: a thread the bot starts is a room from the send.

Every point that records a sent mail (`email send` / `email reply`, a task
result, a released draft) puts the mail in its
thread's room, so the first reply finds the room like any later one. A thread
sent before that existed mints at its first reply, with the bot's mail as
the room's first row.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota import db
from istota.config import Config, EmailConfig, UserConfig
from istota.mail import drafts
from istota.scheduler_deferred import _process_deferred_sent_emails
from istota.skills.email import Email, EmailEnvelope, cmd_send
from istota.transport.email import threads
from istota.transport.email.inbound import poll_emails
from istota.transport.email.private_room import email_conversation_token
from tests.support.mail_sends import capture_sends

HOST = "carol"
HOST_ADDR = "carol@test.com"
BOT = "bot@test.com"
ANA = "ana@ext.example"
BOB = "bob@ext.example"
SENT = "<sent-1@test.com>"


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "istota.db"
    db.init_db(path)
    config = Config()
    config.db_path = path
    config.temp_dir = tmp_path / "temp"
    config.temp_dir.mkdir()
    config.skills_dir = tmp_path / "skills"
    config.skills_dir.mkdir()
    config.bot_name = "Zorg"
    config.email = EmailConfig(
        enabled=True, imap_host="imap.test", imap_port=993,
        imap_user="user", imap_password="pass",
        smtp_host="smtp.test", smtp_port=587, bot_email=BOT,
        # The outbound gate has its own files; these are about where the
        # sent mail is recorded.
        outbound_approval_floor="off",
    )
    config.users = {
        HOST: UserConfig(email_addresses=[HOST_ADDR],
                         trusted_email_senders=["*@ext.example"]),
    }
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: config)
    return config


@pytest.fixture
def task(config):
    """A task in the host's private web room, the usual place a send is asked for."""
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt="email Ana about Saturday", user_id=HOST,
                                 source_type="web", conversation_token="web-carol")
        return db.get_task(conn, task_id)


@pytest.fixture
def deferred(config, tmp_path, monkeypatch, task):
    path = tmp_path / "deferred"
    path.mkdir()
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task.id))
    monkeypatch.setenv("ISTOTA_USER_ID", HOST)
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(path))
    # The skill proxy gives every CLI it runs the database.
    monkeypatch.setenv("ISTOTA_DB_PATH", str(config.db_path))
    for key, value in {"SMTP_HOST": "smtp.test", "IMAP_HOST": "imap.test",
                       "IMAP_USER": "u", "IMAP_PASSWORD": "p", "SMTP_FROM": BOT}.items():
        monkeypatch.setenv(key, value)
    return path


def _skill_send(*, to, cc=None, subject="Saturday", body="Are you free on Saturday?",
                html=False):
    """`email send` alone, as the skill proxy runs it while the task runs."""
    args = SimpleNamespace(to=to, subject=subject, body=body, body_file=None,
                           html=html, cc=cc, bcc=None, attach=None, reply_to=None)
    with patch("istota.skills.email._send_smtp", return_value="saved"), \
         patch("istota.skills.email._generate_message_id", return_value=SENT):
        assert cmd_send(args)["status"] == "ok"


def _send(config, task, deferred, **mail):
    """`email send`, then the scheduler's drain once the task has ended."""
    _skill_send(**mail)
    _process_deferred_sent_emails(config, task, deferred)


_UID = [500]


def _poll(config, *, sender, to=(BOT,), cc=(), message_id, references=None,
          subject="Re: Saturday", body="Saturday works."):
    _UID[0] += 1
    uid = str(_UID[0])
    envelope = EmailEnvelope(id=uid, subject=subject, sender=sender,
                             date="Mon, 01 Jan 2026 12:00:00 +0000", is_read=False)
    email = Email(
        id=uid, subject=subject, sender=sender, date="Mon, 01 Jan 2026 12:00:00 +0000",
        body=body, attachments=[], message_id=message_id, references=references,
        to=tuple(to), cc=tuple(cc), authentication_results=None,
    )
    with (
        patch("istota.transport.email.inbound.list_emails", return_value=[envelope]),
        patch("istota.transport.email.inbound.read_email", return_value=email),
        patch("istota.transport.email.inbound.download_attachments", return_value=[]),
        patch("istota.transport.email.inbound._deliver_confirmation_prompts"),
        patch("istota.transport.email.inbound._deliver_dmarc_alerts"),
    ):
        return poll_emails(config)


def _rows(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _room(config, ref=SENT):
    with db.get_db(config.db_path) as conn:
        return db.resolve_room_token(conn, "email", ref)


def _people(config, token):
    return {r["surface_ref"]: r["kind"] for r in _rows(
        config, "SELECT surface_ref, kind FROM room_participants "
        "WHERE room_token = ? AND left_at IS NULL", (token,))}


def _messages(config, token):
    rows = _rows(config, "SELECT role, body, task_id, outgoing_mail FROM messages "
                 "WHERE room_token = ? ORDER BY id", (token,))
    for row in rows:
        row["outgoing_mail"] = json.loads(row["outgoing_mail"]) if row["outgoing_mail"] else None
    return rows


class TestASendIsRecordedWhenItIsMade:
    """ISSUE-1625: the record used to wait for the sending task to end, so a
    mail answered before that sorted below its own reply, stamped with the
    task's completion time."""

    def _backdate(self, config, seconds):
        """The mail went out ``seconds`` ago; the task is still running."""
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE messages SET created_at = datetime('now', ?)",
                         (f"-{seconds} seconds",))

    def _private_room(self, config):
        _poll(config, sender=HOST_ADDR, message_id="<first@test.com>", subject="Hello")
        return _room(config, email_conversation_token(HOST))

    def test_the_users_quick_reply_sorts_below_the_mail_it_answers(
        self, config, task, deferred,
    ):
        room = self._private_room(config)
        before = len(_messages(config, room))
        _skill_send(to=HOST_ADDR)
        self._backdate(config, 60)
        _poll(config, sender=HOST_ADDR, message_id="<quick@test.com>", references=SENT,
              body="Hey, progress.")
        _process_deferred_sent_emails(config, task, deferred)

        by_id = _messages(config, room)[before:]
        by_time = _rows(config, "SELECT role FROM messages WHERE room_token = ? "
                        "ORDER BY created_at, id", (room,))[before:]
        assert [r["role"] for r in by_id] == ["assistant", "user"]
        assert [r["role"] for r in by_time] == ["assistant", "user"]
        assert len(_rows(config, "SELECT id FROM sent_emails")) == 1

    def test_a_correspondents_quick_reply_finds_the_thread(self, config, task, deferred):
        _skill_send(to=ANA)
        token = _room(config)
        assert token is not None

        (task_id,) = _poll(config, sender=ANA, message_id="<a1@ext.example>", references=SENT)
        _process_deferred_sent_emails(config, task, deferred)

        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, task_id).conversation_token == token
        assert [m["role"] for m in _messages(config, token)] == ["assistant", "user"]
        assert len(_rows(config, "SELECT id FROM sent_emails")) == 1

    def test_a_private_email_turns_own_send_adds_no_row_beside_its_answer(
        self, config, deferred, monkeypatch,
    ):
        """The answer is not stored yet when the task sends, so the row it
        would double is recognised by the task's question."""
        (turn,) = _poll(config, sender=HOST_ADDR, message_id="<first@test.com>")
        room = _room(config, email_conversation_token(HOST))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(turn))
        before = _messages(config, room)
        _skill_send(to=HOST_ADDR)
        assert _messages(config, room) == before
        assert len(_rows(config, "SELECT id FROM sent_emails")) == 1

    @pytest.mark.parametrize("source_type", ["subtask", "scheduled"])
    def test_a_task_with_no_question_in_the_room_shows_its_mail(
        self, config, deferred, monkeypatch, source_type,
    ):
        room = self._private_room(config)
        with db.get_db(config.db_path) as conn:
            job = db.create_task(conn, prompt="report", user_id=HOST, source_type=source_type,
                                 conversation_token=room)
        monkeypatch.setenv("ISTOTA_TASK_ID", str(job))
        before = len(_messages(config, room))
        _skill_send(to=HOST_ADDR, body="the report")
        assert [m["body"] for m in _messages(config, room)[before:]] == ["the report"]

    def test_a_send_with_no_config_is_recorded_whole_by_the_replay(
        self, config, task, deferred,
    ):
        """The row and the room together, or neither."""
        def broken():
            raise RuntimeError("no config")

        from istota.skills.email import _write_deferred_sent_email

        with patch("istota.config.load_config", broken):
            _write_deferred_sent_email(SENT, ANA, "Saturday", body="Free?")
        assert _rows(config, "SELECT id FROM sent_emails") == []

        _process_deferred_sent_emails(config, task, deferred)
        assert len(_rows(config, "SELECT id FROM sent_emails")) == 1
        assert _room(config) is not None


class TestASendMintsTheRoom:
    def test_a_send_with_cc_mints_a_room_with_the_mail_first(self, config, task, deferred):
        _send(config, task, deferred, to=ANA, cc=BOB)

        token = _room(config)
        assert token is not None
        with db.get_db(config.db_path) as conn:
            room = db.get_room(conn, token)
        assert room.user_id == HOST and room.origin == "email"
        assert room.name == "Saturday"
        assert _people(config, token) == {ANA: "guest", BOB: "guest"}
        assert _messages(config, token) == [{
            "role": "assistant", "body": "Are you free on Saturday?", "task_id": None,
            "outgoing_mail": {"to": [ANA], "cc": [BOB], "subject": "Saturday",
                              "state": "sent"},
        }]
        # Cc is recorded with To, the form a thread reply stores.
        assert _rows(config, "SELECT to_addr FROM sent_emails") == [
            {"to_addr": f"{ANA}, {BOB}"}]

    def test_a_send_to_the_users_own_address_mints_nothing(self, config, task, deferred):
        _send(config, task, deferred, to=HOST_ADDR)

        assert _rows(config, "SELECT token FROM rooms") == []
        assert len(_rows(config, "SELECT id FROM sent_emails")) == 1

    def test_the_first_reply_is_a_turn_in_that_room(self, config, task, deferred):
        _send(config, task, deferred, to=ANA, cc=BOB)
        token = _room(config)

        task_ids = _poll(config, sender=ANA, to=(BOT,), cc=(BOB,),
                         message_id="<a1@ext.example>", references=SENT)

        assert _rows(config, "SELECT routing_method FROM processed_emails") == [
            {"routing_method": "thread_room"}]
        assert len(_rows(config, "SELECT token FROM rooms")) == 1
        with db.get_db(config.db_path) as conn:
            reply = db.get_task(conn, task_ids[0])
        assert reply.conversation_token == token
        assert reply.output_target == "email"
        assert "Notify the user" not in reply.prompt
        assert [m["role"] for m in _messages(config, token)] == ["assistant", "user"]


class TestAThreadSentBeforeTheChange:
    def test_its_first_reply_mints_the_room_with_the_sent_row_first(self, config):
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(conn, user_id=HOST, message_id=SENT,
                                 to_addr=f"{ANA}, {BOB}", subject="Saturday",
                                 conversation_token="web-carol")

        task_ids = _poll(config, sender=ANA, to=(BOT,), cc=(BOB,),
                         message_id="<a1@ext.example>", references=SENT)

        token = _room(config)
        assert token is not None
        messages = _messages(config, token)
        assert [m["role"] for m in messages] == ["assistant", "user"]
        assert messages[0]["body"] == ""
        assert messages[0]["outgoing_mail"] == {
            "to": [ANA, BOB], "cc": [], "subject": "Saturday", "state": "sent"}
        with db.get_db(config.db_path) as conn:
            reply = db.get_task(conn, task_ids[0])
        assert reply.conversation_token == token
        assert reply.output_target == "email"
        assert reply.talk_delivery_token is None
        assert "Notify the user" not in reply.prompt
        assert "<email_content>" in reply.prompt

    def test_a_lone_correspondents_reply_mints_the_room(self, config):
        """A thread the bot sent needs one person besides the user, at the
        reply as at the send: the emissary path is gone, so a lone
        correspondent's reply is a room turn from its first message."""
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(conn, user_id=HOST, message_id=SENT,
                                 to_addr=ANA, subject="Saturday")

        task_ids = _poll(config, sender=ANA, to=(BOT,), message_id="<a1@ext.example>",
                         references=SENT)

        token = _room(config)
        assert token is not None
        assert _people(config, token) == {ANA: "guest"}
        assert [m["role"] for m in _messages(config, token)] == ["assistant", "user"]
        with db.get_db(config.db_path) as conn:
            reply = db.get_task(conn, task_ids[0])
        assert reply.conversation_token == token
        assert reply.output_target == "email"
        assert _rows(config, "SELECT routing_method FROM processed_emails") == [
            {"routing_method": "thread_room"}]

    def test_a_held_reply_still_mints_nothing(self, config):
        config.users[HOST].trusted_email_senders = []
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(conn, user_id=HOST, message_id=SENT,
                                 to_addr=ANA, subject="Saturday")

        _poll(config, sender="mallory@elsewhere.example", to=(BOT,), cc=(BOB,),
              message_id="<m1@elsewhere.example>", references=SENT)

        assert _rows(config, "SELECT token FROM rooms") == []


class TestEveryRecordingPoint:
    def test_a_released_draft_mints_the_room(self, config, task):
        with db.get_db(config.db_path) as conn:
            draft_id = drafts.hold(
                conn, user_id=HOST, task_id=task.id, room_token="web-carol",
                to_addrs=[ANA], cc_addrs=[BOB], bcc_addrs=["hidden@ext.example"],
                subject="Saturday", body="Are you free?", html=False,
                in_reply_to=None, references=None, attachments=[],
                origin_target=None, hold_reason="untrusted_recipient",
            )
        with capture_sends(message_id=SENT):
            drafts.release(config, draft_id)

        token = _room(config)
        assert token is not None
        # Bcc is never a person on the thread.
        assert _people(config, token) == {ANA: "guest", BOB: "guest"}
        assert _messages(config, token)[0]["outgoing_mail"]["cc"] == [BOB]
        assert _rows(config, "SELECT to_addr FROM sent_emails") == [
            {"to_addr": f"{ANA}, {BOB}"}]

    @pytest.mark.asyncio
    async def test_a_reply_to_a_lone_correspondent_mints_the_room(self, config):
        from istota.transport.email.outbound import deliver_email_result

        task_ids = _poll(config, sender=ANA, to=("bot+carol@test.com",),
                         message_id="<a0@ext.example>", subject="Question")
        with db.get_db(config.db_path) as conn:
            asked = db.get_task(conn, task_ids[0])
        with capture_sends(message_id="<re-1@test.com>"):
            assert await deliver_email_result(
                config, asked, json.dumps({"subject": "", "body": "Yes.", "format": "text"}),
            )

        # A stranger's admitted first mail at the plus-address minted the room
        # on receipt (stage 3), so the reply finds it rather than minting.
        token = _room(config, "<a0@ext.example>")
        assert token is not None
        assert _messages(config, token)[0]["task_id"] == asked.id
        assert _people(config, token) == {ANA: "guest"}
        assert _rows(config, "SELECT conversation_token FROM sent_emails") == [
            {"conversation_token": token}]


_HTML = ('<p><strong>This week</strong></p>'
         '<p>Read <a href="https://example.com/list">the list</a>.</p>')


class TestAnHtmlMailIsRecordedAsItsText:
    """A mail sent as HTML lands in its room as the text part a plain-text
    reader sees, never as markup (ISSUE-770)."""

    def _assert_text(self, body):
        assert "<" not in body
        assert "This week" in body
        assert "[the list](https://example.com/list)" in body

    def test_email_send_html(self, config, task, deferred):
        _send(config, task, deferred, to=ANA, body=_HTML, html=True)

        rows = _messages(config, _room(config))
        assert len(rows) == 1
        self._assert_text(rows[0]["body"])
        # The card renders the text as the HTML part a mail client shows (#831).
        assert rows[0]["outgoing_mail"]["markdown"] is True

    def test_an_html_send_to_the_users_own_address_lands_in_their_private_room(
        self, config, task, deferred,
    ):
        from istota.transport.email import email_conversation_token

        _poll(config, sender=HOST_ADDR, to=(BOT,), message_id="<p1@test.com>",
              subject="Note to self")
        _send(config, task, deferred, to=HOST_ADDR, body=_HTML, html=True)

        token = _room(config, email_conversation_token(HOST))
        (row,) = [m for m in _messages(config, token) if m["role"] == "assistant"]
        self._assert_text(row["body"])
        assert row["outgoing_mail"]["markdown"] is True

    def test_a_separate_html_part_does_not_make_the_text_markdown(self):
        """A briefing sends its own plain text beside its HTML: reading that as
        markdown would turn a `---` line into a heading."""
        from istota.skills.email import plain_part, text_part_is_markdown

        plain = "Markets\n---\n> a note"
        assert plain_part(plain, html_body="<p>Markets</p>") == plain
        assert not text_part_is_markdown(plain, html_body="<p>Markets</p>")
        assert not text_part_is_markdown("", content_type="html")
        assert text_part_is_markdown(_HTML, content_type="html")

    def test_a_plain_send_records_no_html_part(self, config, task, deferred):
        _send(config, task, deferred, to=ANA, body="See [the menu](https://example.com/menu)")

        (row,) = _messages(config, _room(config))
        assert "markdown" not in row["outgoing_mail"]

    def test_a_deferred_entry_claims_an_html_part_only_as_a_bool(self, config, task, deferred):
        """The file is the task's to write: only the type the skill writes counts."""
        (deferred / f"task_{task.id}_sent_emails.json").write_text(json.dumps([{
            "message_id": SENT, "to_addr": ANA, "to": [ANA], "subject": "Saturday",
            "body": "x", "markdown": "yes",
        }]))
        _process_deferred_sent_emails(config, task, deferred)

        (row,) = _messages(config, _room(config))
        assert "markdown" not in row["outgoing_mail"]

    def test_a_released_html_draft(self, config, task):
        with db.get_db(config.db_path) as conn:
            draft_id = drafts.hold(
                conn, user_id=HOST, task_id=task.id, room_token="web-carol",
                to_addrs=[ANA], cc_addrs=[], bcc_addrs=[],
                subject="Saturday", body=_HTML, html=True,
                in_reply_to=None, references=None, attachments=[],
                origin_target=None, hold_reason="untrusted_recipient",
            )
        with capture_sends(message_id=SENT):
            drafts.release(config, draft_id)

        rows = _messages(config, _room(config))
        assert len(rows) == 1
        self._assert_text(rows[0]["body"])
        assert rows[0]["outgoing_mail"]["markdown"] is True

    def test_a_held_html_reply_released_on_a_thread(self, config):
        """The held card's row is the text, and release must not put the
        draft's HTML on the card as what was mailed."""
        from istota.skills.email import plain_part

        task_ids = _poll(config, sender=ANA, to=("bot+carol@test.com",),
                         message_id="<a8@ext.example>", subject="Question")
        token = _room(config, "<a8@ext.example>")
        with db.get_db(config.db_path) as conn:
            draft_id = drafts.hold(
                conn, user_id=HOST, task_id=task_ids[0], room_token=token,
                to_addrs=[ANA], cc_addrs=[], bcc_addrs=[],
                subject="Re: Question", body=_HTML, html=True,
                in_reply_to="<a8@ext.example>", references="<a8@ext.example>",
                attachments=[], origin_target=None, hold_reason="untrusted_recipient",
            )
            row = db.add_message(conn, token, role="assistant",
                                 body=plain_part(_HTML, content_type="html"),
                                 origin_surface="email", task_id=task_ids[0])
            db.set_outgoing_mail(conn, row, {"to": [ANA], "cc": [], "subject": "Re: Question",
                                             "state": "held", "draft_id": draft_id})
        with capture_sends(message_id="<re-8@test.com>"):
            drafts.release(config, draft_id)

        card = [m for m in _messages(config, token) if m["role"] == "assistant"][0]
        assert card["outgoing_mail"]["state"] == "sent"
        assert "body" not in card["outgoing_mail"]
        assert card["outgoing_mail"]["markdown"] is True

    def test_a_held_reply_edited_to_plain_text_loses_the_flag(self, config):
        task_ids = _poll(config, sender=ANA, to=("bot+carol@test.com",),
                         message_id="<a11@ext.example>", subject="Question")
        token = _room(config, "<a11@ext.example>")
        with db.get_db(config.db_path) as conn:
            draft_id = drafts.hold(
                conn, user_id=HOST, task_id=task_ids[0], room_token=token,
                to_addrs=[ANA], cc_addrs=[], bcc_addrs=[],
                subject="Re: Question", body=_HTML, html=True,
                in_reply_to="<a11@ext.example>", references="<a11@ext.example>",
                attachments=[], origin_target=None, hold_reason="untrusted_recipient",
            )
            row = db.add_message(conn, token, role="assistant", body="x",
                                 origin_surface="email", task_id=task_ids[0])
            db.set_outgoing_mail(conn, row, {"to": [ANA], "cc": [], "subject": "Re: Question",
                                             "state": "held", "draft_id": draft_id,
                                             "markdown": True})
            drafts.edit_body(conn, draft_id, "Plain now.", html=False)
        with capture_sends(message_id="<re-11@test.com>"):
            drafts.release(config, draft_id)

        card = [m for m in _messages(config, token) if m["role"] == "assistant"][0]
        assert card["outgoing_mail"]["state"] == "sent"
        assert "markdown" not in card["outgoing_mail"]

    @pytest.mark.asyncio
    async def test_an_html_answer_on_a_thread(self, config):
        """`email output --html`: the thread's row and its mail card."""
        from istota.transport.email.outbound import (
            composed_mail_body, deliver_email_result,
        )

        task_ids = _poll(config, sender=ANA, to=("bot+carol@test.com",),
                         message_id="<a9@ext.example>", subject="Question")
        with db.get_db(config.db_path) as conn:
            asked = db.get_task(conn, task_ids[0])
        result = json.dumps({"subject": "", "body": _HTML, "format": "html"})
        token = _room(config, "<a9@ext.example>")
        # What the scheduler stores as the thread's row before the send.
        stored = composed_mail_body(config, asked, result)
        self._assert_text(stored)
        with db.get_db(config.db_path) as conn:
            db.add_message(conn, token, role="assistant", body=stored,
                           origin_surface="email", task_id=asked.id)
        with capture_sends(message_id="<re-9@test.com>"):
            assert await deliver_email_result(config, asked, result)

        answer = [m for m in _messages(config, token) if m["role"] == "assistant"]
        assert len(answer) == 1
        self._assert_text(answer[0]["body"])
        assert answer[0]["outgoing_mail"]["state"] == "sent"
        assert "body" not in answer[0]["outgoing_mail"]
        assert answer[0]["outgoing_mail"]["markdown"] is True

    @pytest.mark.asyncio
    async def test_a_plain_answer_on_a_thread_records_no_html_part(self, config):
        from istota.transport.email.outbound import deliver_email_result

        task_ids = _poll(config, sender=ANA, to=("bot+carol@test.com",),
                         message_id="<a10@ext.example>", subject="Question")
        with db.get_db(config.db_path) as conn:
            asked = db.get_task(conn, task_ids[0])
        token = _room(config, "<a10@ext.example>")
        with db.get_db(config.db_path) as conn:
            db.add_message(conn, token, role="assistant", body="Yes.",
                           origin_surface="email", task_id=asked.id)
        with capture_sends(message_id="<re-10@test.com>"):
            assert await deliver_email_result(
                config, asked, json.dumps({"subject": "", "body": "Yes.", "format": "text"}),
            )

        (answer,) = [m for m in _messages(config, token) if m["role"] == "assistant"]
        assert answer["outgoing_mail"]["state"] == "sent"
        assert "markdown" not in answer["outgoing_mail"]

    def test_the_web_card_carries_the_flag(self, config, task, deferred):
        pytest.importorskip("fastapi")
        from istota.webui import app as web_app

        _send(config, task, deferred, to=ANA, body=_HTML, html=True)
        with db.get_db(config.db_path) as conn:
            raw = conn.execute("SELECT outgoing_mail FROM messages").fetchone()[0]
        assert web_app._outgoing_mail_field(raw)["markdown"] is True
        stray = json.dumps({**json.loads(raw), "markdown": "yes"})
        assert "markdown" not in web_app._outgoing_mail_field(stray)


class TestRegisteringIsBounded:
    def test_a_room_another_user_hosts_is_left_alone(self, config):
        config.users["dan"] = UserConfig(email_addresses=["dan@test.com"])
        with db.get_db(config.db_path) as conn:
            theirs = threads.register_sent_thread(
                conn, config, user_id="dan", message_id=SENT, to=[ANA])
            mine = threads.register_sent_thread(
                conn, config, user_id=HOST, message_id="<later@test.com>",
                references=SENT, to=["eve@ext.example"])
        assert theirs is not None and mine is None
        assert set(_people(config, theirs.token)) == {ANA}

    def test_a_deferred_entry_cannot_bind_another_users_thread(self, config, task, deferred):
        """The deferred file is the task's to write. Naming another user's
        roomless thread in it must not bind that thread under this user, or
        mail on it would route here ahead of the plus address."""
        config.users["bob"] = UserConfig(email_addresses=["bob@test.com"],
                                         trusted_email_senders=["*@ext.example"])
        _poll(config, sender=ANA, to=("bot+bob@test.com",), message_id="<x@ext.example>")
        (deferred / f"task_{task.id}_sent_emails.json").write_text(json.dumps([{
            "message_id": "<forged@test.com>", "to_addr": ANA, "to": [ANA],
            "references": "<x@ext.example>",
        }]))
        _process_deferred_sent_emails(config, task, deferred)

        # Ana's admitted mail minted Bob's thread room on receipt; the entry
        # neither rebinds it under Carol nor adds anyone to it.
        token = _room(config, "<x@ext.example>")
        with db.get_db(config.db_path) as conn:
            assert threads.find_host(conn, token) == "bob"
        assert _people(config, token) == {ANA: "guest"}
        ids = _poll(config, sender=ANA, to=("bot+bob@test.com",),
                    message_id="<x2@ext.example>", references="<x@ext.example>")
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, ids[0]).user_id == "bob"

    def test_a_new_mail_from_a_thread_rooms_task_gets_its_own_room(self, config):
        """The `sent_emails` row of a send names the sending task's room, so a
        lookup through stored mail would fold a new mail into that thread."""
        with db.get_db(config.db_path) as conn:
            first = threads.register_sent_thread(
                conn, config, user_id=HOST, message_id="<r@test.com>", to=[ANA])
            db.record_sent_email(conn, user_id=HOST, message_id="<new@test.com>",
                                 to_addr="zed@ext.example", conversation_token=first.token)
            second = threads.register_sent_thread(
                conn, config, user_id=HOST, message_id="<new@test.com>",
                to=["zed@ext.example"])
        assert second is not None and second.token != first.token
        assert set(_people(config, first.token)) == {ANA}

    def test_a_user_the_config_does_not_know_mints_nothing(self, config):
        with db.get_db(config.db_path) as conn:
            assert threads.register_sent_thread(
                conn, config, user_id="nobody", message_id=SENT, to=[ANA]) is None
        assert _rows(config, "SELECT token FROM rooms") == []

    def test_a_failure_leaves_the_send_recorded_and_no_half_room(self, config, caplog):
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(conn, user_id=HOST, message_id=SENT, to_addr=ANA)
            with patch.object(threads.db, "mark_audience_baseline",
                              side_effect=RuntimeError("boom")):
                assert threads.register_sent_thread(
                    conn, config, user_id=HOST, message_id=SENT, to=[ANA]) is None

        assert len(_rows(config, "SELECT id FROM sent_emails")) == 1
        assert _rows(config, "SELECT token FROM rooms") == []
        assert _rows(config, "SELECT id FROM room_participants") == []
        assert "Could not register the thread" in caplog.text
