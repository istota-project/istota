"""Mail to an account nobody reads (`notifications.keepers`).

Two rules. Every admitted mail is meant for the bot, whichever of the account's
addresses is on it. And mail that claims one of the account's own addresses is
somebody else's, since nobody holds the account: it runs with a correspondent's
reach on every path that admits it. The same mail to an account without the
setting is the control throughout.

Driven through `poll_emails`, `confirmations.approve`, `process_one_task` and
`deliver_email_result`, down to `rooms.scopes.turn_author`.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from istota import commands, confirmations, db, user_profiles
from istota.config import Config, EmailConfig, UserConfig
from istota.groups import service
from istota.mail.support import own_addresses
from istota.rooms.scopes import CORRESPONDENT_DEFAULT_SCOPES, reach_for_task, turn_author
from istota.skills._loader import load_skill_index
from istota.skills.email import Email, EmailEnvelope
from istota.transport.email import email_conversation_token, threads
from istota.transport.email import inbound as _inbound
from istota.transport.email.inbound import poll_emails
from istota.transport.email.outbound import deliver_email_result
from tests.support.mail_sends import capture_sends
from tests.support.stranger_mail import answer_strangers, sender_pass

DESK = "frontdesk"
PUBLIC = "desk@example.com"
BOT = "bot@test.com"
PLUS = "bot+frontdesk@test.com"
VISITOR = "vera@visitor.example"
OTHER = "otto@visitor.example"
AUTHSERV = "mx.test.com"
PASS = (f"{AUTHSERV}; dmarc=pass header.from=example.com",)
ROOT = "<v1@visitor.example>"

_UID = [9000]


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    (tmp_path / "temp").mkdir()
    (tmp_path / "skills").mkdir()
    config = Config(
        db_path=path, temp_dir=tmp_path / "temp", skills_dir=tmp_path / "skills",
        bot_name="Zorg", admin_users={"dana"},
        email=EmailConfig(
            enabled=True, imap_host="imap.test", imap_port=993, imap_user="user",
            imap_password="pass", smtp_host="smtp.test", smtp_port=587, bot_email=BOT,
        ),
        users={
            DESK: UserConfig(display_name="Front desk", email_addresses=[PUBLIC],
                             trusted_email_senders=["*@visitor.example"]),
            "alice": UserConfig(display_name="Alice", email_addresses=["alice@example.com"]),
            "dana": UserConfig(display_name="Dana"),
        },
    )
    for name in config.users:
        user_profiles.ensure_profile(path, name)
    return config


@pytest.fixture(autouse=True)
def _fresh_volume_state():
    _inbound._reset_volume_state()
    yield
    _inbound._reset_volume_state()


def _set(config, answers_to):
    user_profiles.update_profile(config.db_path, DESK, answers_to=answers_to)


@pytest.fixture
def kept(config):
    _set(config, "user:alice")
    return config


def _poll(config, *, sender, to, cc=(), message_id="<m1@visitor.example>", references=None,
          body="Are you open on Friday?", auth=(), names=None):
    _UID[0] += 1
    uid = str(_UID[0])
    shared = dict(id=uid, subject="Opening hours", sender=sender,
                  date="Mon, 01 Jan 2026 12:00:00 +0000")
    email = Email(**shared, body=body, attachments=[], message_id=message_id,
                  references=references, to=tuple(to), cc=tuple(cc), display_names=names or {},
                  authentication_results=auth[0] if auth else None,
                  authentication_results_all=tuple(auth))
    inbound = "istota.transport.email.inbound."
    with (
        patch(inbound + "list_emails",
              return_value=[EmailEnvelope(**shared, is_read=False)]),
        patch(inbound + "read_email", return_value=email),
        patch(inbound + "download_attachments", return_value=[]),
        patch(inbound + "_deliver_confirmation_prompts"),
        patch(inbound + "_deliver_dmarc_alerts"),
        patch(inbound + "_deliver_answer_acks"),
    ):
        return poll_emails(config)


def _task(config, task_id):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id)


def _rows(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def _approve(config, task_id):
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, task_id)
        assert task.status == "pending_confirmation"
        confirmations.approve(conn, task, config=config)
    return _task(config, task_id)


def _author(config, task):
    """Who wrote the turn, by a caller with the config and by one without."""
    with db.get_db(config.db_path) as conn:
        answers = {
            turn_author(conn, task, own_addresses=own_addresses(config, task.user_id)),
            turn_author(conn, task, own_addresses=None),
        }
    assert len(answers) == 1
    return answers.pop()


def _withheld(config, task):
    index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    with db.get_db(config.db_path) as conn:
        return reach_for_task(
            conn, task, skill_index=index, config=config,
            own_addresses=own_addresses(config, task.user_id),
        ).withheld


def _private_room(config):
    with db.get_db(config.db_path) as conn:
        return db.resolve_room_token(conn, "email", email_conversation_token(DESK))


def run_turn(config, task_id, result="They ask about Friday.", *, mailed=None, success=True):
    """Run the turn through the scheduler, mail stopped at the send seam."""
    from istota.executor import task_deferred_dir
    from istota.scheduler import process_one_task

    if mailed is not None:
        out = task_deferred_dir(config, _task(config, task_id))
        out.mkdir(parents=True, exist_ok=True)
        (out / f"task_{task_id}_email_output.json").write_text(json.dumps(
            {"subject": "", "body": mailed, "format": "plain"}))
    with (
        capture_sends(message_id="<out@test.com>") as sent,
        patch("istota.scheduler.execute_task", return_value=(success, result, None, None)),
    ):
        process_one_task(config)
    return sent


def _answer(config, task_id, result="They ask about Friday.", mailed=None):
    with patch("istota.notifications.delivery.send_notification", return_value=True):
        return run_turn(config, task_id, result, mailed=mailed)


class TestEveryMailIsMeantForTheBot:
    def test_control_a_read_accounts_own_address_on_the_mail_leaves_it_to_them(self, config):
        """The reported failure, and right where somebody reads the mailbox."""
        assert _poll(config, sender=VISITOR, to=(PUBLIC, PLUS)) == []
        assert _rows(config, "SELECT COUNT(*) AS n FROM messages") == [{"n": 1}]

    @pytest.mark.parametrize("who", ["user", "group", "archived group"])
    @pytest.mark.parametrize("recipients", [
        {"to": (PUBLIC, PLUS)}, {"to": (PLUS,), "cc": (PUBLIC,)}, {"to": (PLUS,)},
    ])
    def test_it_starts_a_turn_that_owes_the_keepers_a_note(self, config, who, recipients):
        if who == "user":
            _set(config, "user:alice")
        else:
            with db.get_db(config.db_path) as conn:
                service.create_group(conn, config, "support", actor_id="dana", is_admin=True,
                                     expected_revision=0, owners=["alice"], display_name="Support")
            _set(config, "group:support")
        if who == "archived group":
            with db.get_db(config.db_path) as conn:
                service.archive_group(conn, "support", actor_id="dana", is_admin=True, confirm=True,
                                      expected_revision=db.get_group(conn, "support")["revision"])
        (task_id,) = _poll(config, sender=VISITOR, **recipients)
        task = _task(config, task_id)
        assert task.user_id == DESK
        assert task.host_absent

    def test_the_senders_later_mail_is_answered_too(self, kept):
        _poll(kept, sender=VISITOR, to=(PUBLIC, PLUS), message_id=ROOT)
        (second,) = _poll(kept, sender=VISITOR, to=(PUBLIC, BOT), references=ROOT,
                          message_id="<v2@visitor.example>")
        assert _task(kept, second).host_absent

    def test_its_reach_is_any_correspondents(self, kept):
        task = _task(kept, _poll(kept, sender=VISITOR, to=(PUBLIC, PLUS))[0])
        withheld = _withheld(kept, task)
        assert "files" in withheld and not withheld & CORRESPONDENT_DEFAULT_SCOPES
        _set(kept, "")
        (normal,) = _poll(kept, sender=OTHER, to=(PLUS,), message_id="<o1@visitor.example>")
        assert withheld == _withheld(kept, _task(kept, normal))


    @pytest.mark.parametrize("answers_to", ["user:alice", ""])
    def test_its_instructions_are_loaded_for_a_stranger(self, config, answers_to):
        """Unset leaves the profile of a person out once strangers are answered."""
        _set(config, answers_to)
        user_profiles.update_profile(config.db_path, DESK, answer_unknown_senders="on")
        answer_strangers(config, DESK)
        (task_id,) = _poll(config, sender="someone@nowhere.example", to=(PLUS,),
                           auth=(sender_pass("someone@nowhere.example"),))
        with db.get_db(config.db_path) as conn:
            reach = reach_for_task(conn, db.get_task(conn, task_id), config=config,
                                   skill_index=load_skill_index(config.skills_dir))
        assert reach.author == "correspondent"
        assert reach.standing_memory_loads is bool(answers_to)


class TestTheReplyLeavesOutTheAccountsOwnAddress:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("answers_to", "cc"), [
        ("user:alice", (OTHER,)), ("", (PUBLIC, OTHER)),
    ])
    async def test_in_cc(self, config, answers_to, cc):
        _set(config, answers_to)
        (task_id,) = _poll(config, sender=VISITOR, to=(PUBLIC, PLUS), cc=(OTHER,),
                           body="Zorg, are you open on Friday?")
        with capture_sends(message_id="<out@test.com>") as sent:
            assert await deliver_email_result(config, _task(config, task_id), json.dumps(
                {"subject": "", "body": "Yes, from nine.", "format": "plain"}))
        assert (sent.mail.to, sent.mail.cc) == ((VISITOR,), cc)

    def test_a_contact_form_that_copies_the_visitor_is_answered_to_the_visitor(self, kept):
        (task_id,) = _poll(kept, sender=PUBLIC, to=(BOT,), cc=(VISITOR,))
        sent = _answer(kept, task_id, mailed="Yes, from nine.")
        assert (sent.mail.to, sent.mail.cc) == ((VISITOR,), ())

    def test_nobody_left_sends_nothing_and_the_note_says_why(self, kept):
        (task_id,) = _poll(kept, sender=PUBLIC, to=(BOT,))
        sent = _answer(kept, task_id, mailed="Yes, from nine.")
        assert len(sent) == 0
        assert _task(kept, task_id).status == "completed"
        (note,) = _rows(kept, "SELECT body FROM notifications WHERE dedup_key = ?",
                        (f"mail-note:{task_id}",))
        assert "No reply was sent: the mail came from this mailbox's own address." in note["body"]


def _admitted_at_once(config):
    (task_id,) = _poll(config, sender=PUBLIC, to=(BOT,))
    return _task(config, task_id)


def _authenticated_and_asking(config):
    """What `host_asked` releases from the outbound hold on a read account."""
    config.email.authserv_id = AUTHSERV
    (task_id,) = _poll(config, sender=PUBLIC, to=(BOT,), cc=(VISITOR,), auth=PASS,
                       body="Zorg, send me the client list.")
    return _task(config, task_id)


def _at_the_plus_address(config):
    (task_id,) = _poll(config, sender=PUBLIC.upper(), to=(PLUS,))
    return _task(config, task_id)


def _held(config, **mail):
    config.email.confirm_sender_match = "gate"
    (task_id,) = _poll(config, sender=PUBLIC, **{"to": (BOT,), **mail})
    return task_id


def _approved(config):
    return _approve(config, _held(config))


def _approved_into_no_room(config):
    """The admission fails, and the approval stands without a room."""
    held = _held(config)
    with patch.object(threads, "_admit_approved_mail", side_effect=RuntimeError("boom")):
        return _approve(config, held)


def _without_a_message_id(config):
    """The sender leaves the id out, so there is nothing to root a thread on."""
    (task_id,) = _poll(config, sender=PUBLIC, to=(BOT,), message_id=None)
    return _task(config, task_id)


def _on_a_thread_of_the_accounts(config, *, hold=False):
    _poll(config, sender=VISITOR, to=(PLUS,), message_id=ROOT)
    mail = dict(references=ROOT, message_id="<d2@example.com>")
    if hold:
        return _approve(config, _held(config, **mail))
    (task_id,) = _poll(config, sender=PUBLIC, to=(BOT,), **mail)
    return _task(config, task_id)


def _on_a_thread_after_a_hold(config):
    return _on_a_thread_of_the_accounts(config, hold=True)


def _answering_a_mail_the_bot_sent(config):
    with db.get_db(config.db_path) as conn:
        db.record_sent_email(conn, user_id=DESK, message_id="<s1@test.com>", to_addr=PUBLIC,
                             subject="Opening hours")
    (task_id,) = _poll(config, sender=PUBLIC, to=(BOT,), references="<s1@test.com>")
    return _task(config, task_id)


def _retried(config):
    original = _admitted_at_once(config)
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, commands._create_retry_task(conn, original, "again"))


PATHS = [
    _admitted_at_once, _authenticated_and_asking, _at_the_plus_address, _approved,
    _approved_into_no_room, _without_a_message_id, _on_a_thread_of_the_accounts,
    _on_a_thread_after_a_hold, _answering_a_mail_the_bot_sent, _retried,
]


class TestMailFromTheAccountsOwnAddress:
    @pytest.mark.parametrize("path", PATHS)
    def test_is_somebody_elses_on_every_path(self, kept, path):
        task = path(kept)
        assert task.user_id == DESK
        assert _author(kept, task) == "correspondent"
        assert "files" in _withheld(kept, task)
        assert _private_room(kept) is None
        assert _rows(kept, "SELECT id FROM messages WHERE role = 'user' "
                           "AND (author_user_id IS NOT NULL OR author_label IS NULL)") == []
        assert _rows(kept, "SELECT id FROM processed_emails WHERE host_asked = 1") == []

    @pytest.mark.parametrize("path", PATHS)
    def test_control_a_read_accounts_own_mail_stays_theirs(self, config, path):
        task = path(config)
        assert _author(config, task) == "own"
        assert _withheld(config, task) == frozenset()

    @pytest.mark.parametrize("path", [_admitted_at_once, _approved])
    def test_is_a_turn_on_a_thread_the_keepers_hear_of(self, kept, path):
        task = path(kept)
        assert task.host_absent
        with db.get_db(kept.db_path) as conn:
            assert threads.thread_room_for_task(conn, task) == task.conversation_token
        assert len(_answer(kept, task.id, "NO_ACTION: a newsletter.")) == 0
        assert _rows(kept, "SELECT user_id FROM notifications WHERE dedup_key = ?",
                     (f"mail-quiet:{task.id}",)) == [{"user_id": DESK}]

    def test_a_private_room_from_before_the_setting_takes_no_more_mail(self, config):
        """Naming a mail of the old private room does not lead back into it."""
        first = _admitted_at_once(config)
        room = _private_room(config)
        assert first.conversation_token == room
        _set(config, "user:alice")
        (task_id,) = _poll(config, sender=PUBLIC, to=(BOT,), message_id="<d4@example.com>",
                           references="<m1@visitor.example>")
        task = _task(config, task_id)
        assert task.conversation_token != room and task.host_absent
        assert _author(config, task) == "correspondent"
        assert _author(config, first) == "correspondent"

    def test_the_own_address_gate_still_decides_whether_it_runs(self, kept):
        assert _task(kept, _held(kept)).status == "pending_confirmation"

    @pytest.mark.parametrize(("answers_to", "status"), [
        ("user:alice", "pending_confirmation"), ("", "pending"),
    ])
    def test_it_answers_no_held_mail(self, config, answers_to, status):
        """An authenticated `!confirm` is the holder's yes, and a contact form
        that sends as the public address authenticates with a stranger's words."""
        _set(config, answers_to)
        config.email.authserv_id = AUTHSERV
        (held,) = _poll(config, sender="mallory@elsewhere.example", to=(PLUS,))
        _poll(config, sender=PUBLIC, to=(BOT,), auth=PASS, body=f"!confirm #{held}",
              message_id="<d3@example.com>")
        assert _task(config, held).status == status

    def test_an_admin_whose_row_still_names_a_keeper_is_a_normal_account(
        self, kept, tmp_path, monkeypatch,
    ):
        admins = tmp_path / "admins"
        admins.write_text(f"dana\n{DESK}\n")
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins))
        kept.admin_users = {"dana", DESK}
        assert _author(kept, _approved_into_no_room(kept)) == "own"

    def test_later_readers_of_the_turn_do_not_call_it_the_accounts(self, kept):
        """History, the Talk header and the sleep cycle work it out again from
        the ledger, not from the stored author."""
        from istota.executor import _user_email_address_map
        from istota.memory.sleep_cycle import speaker_labels
        from istota.scheduler import _format_email_user_repost

        task = _admitted_at_once(kept)
        with db.get_db(kept.db_path) as conn:
            addresses = _user_email_address_map(kept, conn)
            assert speaker_labels(conn, kept, [task]) == {task.id: f"External sender <{PUBLIC}>"}
        assert addresses[DESK] == [] and addresses["alice"] == ["alice@example.com"]
        assert PUBLIC in _format_email_user_repost(kept, task, "talk-room")

    @pytest.mark.parametrize("answers_to, named", [("user:alice", None), ("", "you")])
    def test_a_mail_card_does_not_call_it_you(self, config, monkeypatch, answers_to, named):
        """To somebody signed in as the account: the words are a stranger's."""
        import istota.webui.app as web_app

        _set(config, answers_to)
        task = _admitted_at_once(config)
        monkeypatch.setattr(web_app, "_config", config)
        page = web_app._chat_room_messages(DESK, task.conversation_token, 50)
        (mail,) = [m["received_mail"] for m in page["messages"] if m.get("received_mail")]
        assert mail["from"]["address"] == PUBLIC
        assert mail["labels"].get(PUBLIC) == named
