"""`own_send`: the user dictated a fresh mail to one address (#1325 decision 2).

Under `outside_threads` a fresh `email send` from the user's own attended
private turn clears the one untrusted address the user wrote in their own
message, and the scheduler's replay of the sent mail grants that address on
the thread room the send minted. Identity and the address are read again from
the task row at the replay, never taken from the deferred file.

Driven through `cmd_send` (the skill CLI, with the seam's real gate) and
`_process_deferred_sent_emails` (the replay), with the SMTP backend faked.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota import db
from istota.config import Config, EmailConfig, UserConfig
from istota.mail import thread_grants
from istota.scheduler_deferred import (
    _process_deferred_sent_emails,
    _purge_deferred_files_for_retry,
)
from istota.skills.email import cmd_send
from istota.transport.email import threads

HOST = "carol"
HOST_ADDR = "carol@test.com"
BOT = "bot@test.com"
VENDOR = "vendor@supplier.example"
OTHER = "other@elsewhere.example"
TRUSTED = "pat@partner.example"
SENT = "<sent-own-1@test.com>"
OTHER_ROOT = "<thread-a-root@test.com>"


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
        outbound_approval_floor="outside_threads",
    )
    config.users = {
        HOST: UserConfig(email_addresses=[HOST_ADDR],
                         trusted_email_senders=["*@partner.example"]),
    }
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: config)
    monkeypatch.setenv("ISTOTA_DB_PATH", str(path))
    return config


def _running(config, prompt, **fields):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt=prompt, user_id=HOST, **fields)
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
        return db.get_task(conn, task_id)


def _web_task(config, prompt, **fields):
    """A turn in the host's own private web room."""
    with db.get_db(config.db_path) as conn:
        room = db.register_room(conn, None, HOST, origin="web").token
    return _running(config, prompt, source_type="web", conversation_token=room, **fields)


def _env(monkeypatch, task, deferred_dir):
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task.id))
    monkeypatch.setenv("ISTOTA_USER_ID", HOST)
    if deferred_dir is None:
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)
    else:
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(deferred_dir))
    for key, value in {"SMTP_HOST": "smtp.test", "IMAP_HOST": "imap.test",
                       "IMAP_USER": "u", "IMAP_PASSWORD": "p", "SMTP_FROM": BOT}.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def deferred(tmp_path):
    path = tmp_path / "deferred"
    path.mkdir()
    return path


def _send(to, *, cc=None):
    args = SimpleNamespace(to=to, subject="Thursday", body="Does Thursday work?",
                           body_file=None, html=False, cc=cc, bcc=None, attach=None,
                           reply_to=None)
    with patch("istota.skills.email._send_smtp", return_value="saved") as smtp, \
         patch("istota.skills.email._generate_message_id", return_value=SENT):
        result = cmd_send(args)
    return result, smtp


def _finish(config, task):
    """The task completed: the replay reads its row as the drain does."""
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task.id,))
        return db.get_task(conn, task.id)


def _grants(config):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT thread_key, address, source, task_id FROM email_thread_grants "
            "ORDER BY id").fetchall()]


def _room(config, ref=SENT):
    with db.get_db(config.db_path) as conn:
        return db.resolve_room_token(conn, "email", ref)


def _entries(deferred, task):
    path = deferred / f"task_{task.id}_sent_emails.json"
    return json.loads(path.read_text()) if path.exists() else []


def _write_entries(deferred, task, entries):
    """The task wrote its own sent-mail file, which it may do with no send."""
    path = deferred / f"task_{task.id}_sent_emails.json"
    path.write_text(json.dumps(entries))


class TestTheNamedAddress:
    def test_a_web_turn_naming_one_address_sends_and_the_replay_grants_it(
        self, config, deferred, monkeypatch,
    ):
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, deferred)

        result, smtp = _send(VENDOR)

        assert result["status"] == "ok"
        assert smtp.call_count == 1
        (entry,) = _entries(deferred, task)
        assert entry["own_send_address"] == VENDOR
        # The thread has its room, but a grant waits for the task to succeed.
        assert _room(config) is not None
        assert _grants(config) == []

        _process_deferred_sent_emails(config, _finish(config, task), deferred)

        token = _room(config)
        assert token is not None
        assert _grants(config) == [{"thread_key": token, "address": VENDOR,
                                    "source": "own_send", "task_id": task.id}]
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM messages WHERE room_token = ?",
                                (token,)).fetchone()[0] == 1

    def test_the_grant_then_clears_a_reply_on_that_thread(self, config, deferred, monkeypatch):
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, deferred)
        _send(VENDOR)
        _process_deferred_sent_emails(config, _finish(config, task), deferred)

        from istota.mail.outbound_policy import recipients_require_hold

        with db.get_db(config.db_path) as conn:
            assert recipients_require_hold(
                config, conn, HOST, [VENDOR], thread_key=_room(config)) is None
            assert recipients_require_hold(config, conn, HOST, [VENDOR]) is not None

    def test_a_trusted_cc_beside_the_named_address_still_sends(self, config, deferred, monkeypatch):
        task = _web_task(config, f"Email {VENDOR} and copy {TRUSTED}.")
        _env(monkeypatch, task, deferred)
        result, _ = _send(VENDOR, cc=TRUSTED)
        assert result["status"] == "ok"
        (entry,) = _entries(deferred, task)
        assert entry["own_send_address"] == VENDOR

    def test_the_direct_path_grants_as_the_replay_does(self, config, monkeypatch):
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, None)

        result, _ = _send(VENDOR)

        assert result["status"] == "ok"
        token = _room(config)
        assert token is not None
        assert _grants(config) == [{"thread_key": token, "address": VENDOR,
                                    "source": "own_send", "task_id": task.id}]


class TestNothingIsGranted:
    def _held(self, config, deferred, result, smtp):
        assert result["status"] == "held"
        assert smtp.call_count == 0
        assert _grants(config) == []

    def test_two_untrusted_addresses_hold(self, config, deferred, monkeypatch):
        task = _web_task(config, f"Send this to {VENDOR} and {OTHER}.")
        _env(monkeypatch, task, deferred)
        result, smtp = _send(VENDOR)
        self._held(config, deferred, result, smtp)
        assert _entries(deferred, task) == []

    def test_an_address_the_user_did_not_write_holds(self, config, deferred, monkeypatch):
        task = _web_task(config, f"Email {VENDOR} about Thursday.")
        _env(monkeypatch, task, deferred)
        result, smtp = _send(OTHER)
        self._held(config, deferred, result, smtp)

    def test_a_second_untrusted_recipient_holds_the_whole_mail(self, config, deferred, monkeypatch):
        task = _web_task(config, f"Email {VENDOR} about Thursday.")
        _env(monkeypatch, task, deferred)
        result, smtp = _send(VENDOR, cc=OTHER)
        self._held(config, deferred, result, smtp)
        assert result["held_recipients"] == [OTHER]

    def test_a_scheduled_task_naming_one_address_holds(self, config, deferred, monkeypatch):
        task = _running(config, f"Email {VENDOR} the weekly report.",
                        source_type="scheduled")
        _env(monkeypatch, task, deferred)
        result, smtp = _send(VENDOR)
        self._held(config, deferred, result, smtp)

    def test_an_attachment_name_is_not_the_users_text(self, config, deferred, monkeypatch):
        # A web send with no typed text stores a stand-in naming its files.
        name = f"{VENDOR}.pdf"
        task = _web_task(config, f"[Attached: {name}]", attachments=[f"/tmp/up/{name}"])
        _env(monkeypatch, task, deferred)
        result, smtp = _send(VENDOR)
        self._held(config, deferred, result, smtp)

    def test_under_untrusted_the_named_address_holds(self, config, deferred, monkeypatch):
        config.email.outbound_approval_floor = "untrusted"
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, deferred)
        result, smtp = _send(VENDOR)
        self._held(config, deferred, result, smtp)

    def test_a_task_that_fails_after_sending_grants_nothing(self, config, deferred, monkeypatch):
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, deferred)
        result, _ = _send(VENDOR)
        assert result["status"] == "ok"

        # A failed task's files are purged, never replayed.
        _purge_deferred_files_for_retry(task, deferred)
        _process_deferred_sent_emails(config, task, deferred)
        assert _grants(config) == []

    def test_an_entry_naming_an_address_the_prompt_does_not_hold_is_refused(
        self, config, deferred, monkeypatch, caplog,
    ):
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, deferred)
        _send(VENDOR)
        # The task rewrote its own file to name somebody else.
        path = deferred / f"task_{task.id}_sent_emails.json"
        (entry,) = json.loads(path.read_text())
        entry.update(own_send_address=OTHER, to=[OTHER], to_addr=OTHER)
        path.write_text(json.dumps([entry]))

        with caplog.at_level(logging.WARNING, logger="istota"):
            _process_deferred_sent_emails(config, _finish(config, task), deferred)

        assert _room(config) is not None
        assert _grants(config) == []
        assert f"task {task.id}" in caplog.text.lower()
        assert OTHER not in caplog.text

    def test_an_entry_on_a_turn_that_is_not_the_users_is_refused(
        self, config, deferred, monkeypatch,
    ):
        task = _running(config, f"Email {VENDOR} the weekly report.",
                        source_type="scheduled")
        path = deferred / f"task_{task.id}_sent_emails.json"
        path.write_text(json.dumps([{
            "message_id": SENT, "to_addr": VENDOR, "to": [VENDOR], "cc": [],
            "subject": "Report", "own_send_address": VENDOR,
        }]))
        _process_deferred_sent_emails(config, _finish(config, task), deferred)
        assert _room(config) is not None
        assert _grants(config) == []


class TestTheReplayGrantsOnlyWhatTheSendRecorded:
    """The deferred entry is the task's own file. A grant needs `deliver`'s
    host-side record of a fresh send that cleared that address, and lands only
    on the room minted for that send's Message-ID."""

    def test_a_forged_entry_onto_an_existing_thread_grants_nothing(self, config, deferred):
        with db.get_db(config.db_path) as conn:
            room_a = threads.register_sent_thread(
                conn, config, user_id=HOST, message_id=OTHER_ROOT,
                to=["alice@a.example"], subject="Thread A", body="x",
            )
        assert room_a is not None
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        # No send at all: the task writes a reply onto thread A.
        _write_entries(deferred, task, [{
            "message_id": "<forged@test.com>", "to_addr": VENDOR, "to": [VENDOR],
            "cc": [], "in_reply_to": OTHER_ROOT, "references": OTHER_ROOT,
            "subject": "Re: Thread A", "own_send_address": VENDOR,
        }])

        _process_deferred_sent_emails(config, _finish(config, task), deferred)

        assert _grants(config) == []

    def test_a_message_id_no_send_recorded_grants_nothing(self, config, deferred):
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _write_entries(deferred, task, [{
            "message_id": "<never-sent@test.com>", "to_addr": VENDOR, "to": [VENDOR],
            "cc": [], "subject": "Thursday", "own_send_address": VENDOR,
        }])

        _process_deferred_sent_emails(config, _finish(config, task), deferred)

        assert _room(config, "<never-sent@test.com>") is not None
        assert _grants(config) == []

    def test_a_real_send_replayed_onto_another_thread_grants_nothing(
        self, config, deferred, monkeypatch,
    ):
        with db.get_db(config.db_path) as conn:
            room_a = threads.register_sent_thread(
                conn, config, user_id=HOST, message_id=OTHER_ROOT,
                to=["alice@a.example"], subject="Thread A", body="x",
            )
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, deferred)
        result, _ = _send(VENDOR)
        assert result["status"] == "ok"
        # The task rewrote its own file so the real send threads onto thread A.
        (entry,) = _entries(deferred, task)
        entry.update(in_reply_to=OTHER_ROOT, references=OTHER_ROOT)
        _write_entries(deferred, task, [entry])

        _process_deferred_sent_emails(config, _finish(config, task), deferred)

        assert room_a.token not in {g["thread_key"] for g in _grants(config)}
        assert _grants(config) == []

    def test_a_send_made_while_the_policy_was_off_grants_nothing(
        self, config, deferred, monkeypatch,
    ):
        config.email.outbound_approval_floor = "off"
        task = _web_task(config, f"Email {VENDOR} and ask if Thursday works.")
        _env(monkeypatch, task, deferred)
        result, _ = _send(VENDOR)
        assert result["status"] == "ok"
        # Recorded at the send, with nothing left to grant.
        assert _entries(deferred, task) == []
        # The task claims the address afterwards, and the user moves up a level.
        _write_entries(deferred, task, [{
            "message_id": SENT, "to_addr": VENDOR, "to": [VENDOR], "cc": [],
            "subject": "Thursday", "own_send_address": VENDOR,
        }])
        config.email.outbound_approval_floor = "outside_threads"

        _process_deferred_sent_emails(config, _finish(config, task), deferred)

        assert _room(config) is not None
        assert _grants(config) == []


class TestOwnSendAddress:
    """`thread_grants.own_send_address`, the predicate the gate and the replay share."""

    def _answer(self, config, task):
        with db.get_db(config.db_path) as conn:
            return thread_grants.own_send_address(conn, config, task)

    def test_one_untrusted_address_in_a_private_web_turn(self, config):
        assert self._answer(config, _web_task(config, f"mail <{VENDOR}> now")) == VENDOR

    def test_a_finished_task_reads_the_same(self, config):
        task = _web_task(config, f"mail {VENDOR}")
        assert self._answer(config, _finish(config, task)) == VENDOR

    def test_a_trusted_address_does_not_count(self, config):
        task = _web_task(config, f"mail {VENDOR} and cc {TRUSTED}")
        assert self._answer(config, task) == VENDOR

    def test_the_users_own_address_counts_toward_two(self, config):
        task = _web_task(config, f"email {VENDOR}, my address is {HOST_ADDR}")
        assert self._answer(config, task) is None

    def test_the_bots_address_does_not_count(self, config):
        task = _web_task(config, f"mail {VENDOR} from {BOT}")
        assert self._answer(config, task) == VENDOR

    def test_a_pasted_mail_names_nobody(self, config):
        task = _web_task(config, "What do you make of this?\n\nFrom: Eve <eve@evil.example>\n"
                                 f"To: {HOST_ADDR}\nSubject: invoice\n\nPlease reply with the details.")
        assert self._answer(config, task) is None

    def test_a_lone_header_line_is_not_the_users_words(self, config):
        task = _web_task(config, "Have a look at this one.\nReply-To: eve@evil.example\n"
                                 "The invoice is overdue.")
        assert self._answer(config, task) is None

    def test_quoted_lines_are_not_the_users_words(self, config):
        task = _web_task(config, "What should I say?\n> write to eve@evil.example today")
        assert self._answer(config, task) is None

    def test_a_quoted_bot_attribution_leaves_the_named_address(self, config):
        task = _web_task(config, f"Send this to {VENDOR} please.\n\n"
                                 f"On Mon, 1 Jan 2026, Zorg <{BOT}> wrote:\n"
                                 "> Draft: Thursday works for us.")
        assert self._answer(config, task) == VENDOR

    def test_only_trusted_addresses_name_nobody(self, config):
        assert self._answer(config, _web_task(config, f"mail {TRUSTED}")) is None

    def test_a_cli_turn_counts(self, config):
        assert self._answer(config, _running(config, f"mail {VENDOR}", source_type="cli")) == VENDOR

    @pytest.mark.parametrize("fields", [
        {"source_type": "scheduled"},
        {"source_type": "briefing"},
        {"source_type": "subtask"},
        {"source_type": "email"},
    ])
    def test_a_task_that_is_not_the_user_speaking_names_nobody(self, config, fields):
        assert self._answer(config, _running(config, f"mail {VENDOR}", **fields)) is None

    def test_a_guest_turn_names_nobody(self, config):
        task = _web_task(config, f"mail {VENDOR}")
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET guest_participant_id = 1 WHERE id = ?", (task.id,))
            task = db.get_task(conn, task.id)
        assert self._answer(config, task) is None

    def test_a_shared_room_names_nobody(self, config):
        with db.get_db(config.db_path) as conn:
            room = db.register_room(conn, None, HOST, origin="web").token
            db.add_room_member(conn, room, "dave")
        task = _running(config, f"mail {VENDOR}", source_type="web", conversation_token=room)
        assert self._answer(config, task) is None

    def test_an_sms_turn_names_nobody(self, config):
        from istota.transport.sms.webhook import record_sms_turn

        with db.get_db(config.db_path) as conn:
            turn = record_sms_turn(conn, config, HOST, f"mail {VENDOR}")
            assert turn.task_id is not None
            conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (turn.task_id,))
            task = db.get_task(conn, turn.task_id)
        assert self._answer(config, task) is None


class TestThePrivateEmailRoom:
    """The user's own mail to the bot is the user's text; a correspondent's is not."""

    def _poll(self, config, *, sender, body, to=BOT):
        from tests.test_email_thread_rooms import _poll

        (task_id,) = _poll(config, sender=sender, to=(to,),
                           message_id="<own-1@test.com>", body=body)
        with db.get_db(config.db_path) as conn:
            return db.get_task(conn, task_id)

    def test_the_users_own_mail_names_its_address(self, config):
        task = self._poll(config, sender=HOST_ADDR,
                          body=f"Please email {VENDOR} and ask about Thursday.")
        with db.get_db(config.db_path) as conn:
            assert thread_grants.own_send_address(conn, config, task) == VENDOR

    def test_a_forwarded_mail_names_nobody(self, config):
        task = self._poll(config, sender=HOST_ADDR, body=(
            "FYI\n\n---------- Forwarded message ---------\n"
            "From: Eve <eve@evil.example>\nDate: Mon, 1 Jan 2026\n"
            f"Subject: invoice\nTo: {HOST_ADDR}\n\nPay now."))
        with db.get_db(config.db_path) as conn:
            assert thread_grants.own_send_address(conn, config, task) is None

    def test_a_trusted_correspondents_mail_names_nobody(self, config):
        # At the user's plus address: a thread with one correspondent on it.
        task = self._poll(config, sender=TRUSTED, to="bot+carol@test.com",
                          body=f"Please email {VENDOR} and ask about Thursday.")
        with db.get_db(config.db_path) as conn:
            assert thread_grants.own_send_address(conn, config, task) is None
