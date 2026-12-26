"""Mail from a thread's host to the bot alone is a turn in the host's private
email room, also when it names the thread (ISSUE-1495).

Nobody else on the thread got that mail or its answer, so neither is in the
thread's room, where it would be history for a turn that answers the others.
Driven through `poll_emails` for intake, `process_one_task` for the answer and
`execute_task` for the prompt a later turn is given.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from istota import confirmations, db
from istota.config import UserConfig
from istota.mail.ownership import resolve_email_owner
from istota.memory.sleep_cycle import gather_channel_data
from istota.rooms import veto
from istota.skills.email import Email
from istota.transport.email import email_conversation_token, threads
from tests.support.mail_sends import capture_sends

from . import test_shared_room_restriction as _restriction
from .test_room_veto import (
    ALICE_ADDR, BOB_ADDR, BOT_ADDR, HOST_ADDR, ROOT, _email_config, _mail,
    _start_thread, _thread_room,
)

_bwrap_flag_cache = _restriction._bwrap_flag_cache

HOST = "carol"
PLUS = "bot+carol@test.com"
SECOND = "carol.home@test.com"
HOST_PASS = "mx.test; spf=pass; dmarc=pass header.from=test.com"
QUESTION = "when is my checkup?"
ANSWER = "Tuesday at nine."


@pytest.fixture
def config(tmp_path):
    config = _email_config(tmp_path)
    config.users[HOST].email_addresses.append(SECOND)
    config.users["dan"] = UserConfig(email_addresses=["dan@test.com"])
    config.conversation.use_selection = False
    config.security.sandbox_enabled = False
    _start_thread(config)
    return config


def _aside(config, message_id="<aside@test.com>", **kwargs):
    kwargs.setdefault("sender", HOST_ADDR)
    kwargs.setdefault("references", ROOT)
    kwargs.setdefault("body", f"Zorg, {QUESTION}")
    return _mail(config, message_id=message_id, **kwargs)


def _task(config, task_id):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id)


def _private(config, user=HOST):
    with db.get_db(config.db_path) as conn:
        return db.resolve_room_token(conn, "email", email_conversation_token(user))


def _one(config, sql, *params):
    with db.get_db(config.db_path) as conn:
        return tuple(conn.execute(sql, params).fetchone())


def _filed(config, message_id):
    return _one(config, "SELECT user_id, thread_id, routing_method FROM processed_emails "
                "WHERE message_id = ?", message_id)


def _is_off(config):
    with db.get_db(config.db_path) as conn:
        return veto.is_vetoed(conn, _thread_room(config))


def _finish_open(config):
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'cancelled' WHERE status = 'pending'")


def _answer(config, task_id, out="<out@test.com>"):
    """Run the turn with ``ANSWER`` as the model's, and return the one mail."""
    from istota.scheduler import process_one_task

    result = json.dumps({"subject": "", "body": ANSWER, "format": "plain"})
    with patch("istota.scheduler.execute_task",
               return_value=(True, result, json.dumps(["read the health notes"]), None)), \
            capture_sends(message_id=out) as sent:
        assert process_one_task(config) is not None
    assert _task(config, task_id).status == "completed"
    return sent.mail


def _prompt(config, task_id):
    from istota.executor import execute_task

    requests = []
    with patch("istota.executor.make_brain", _restriction._capturing_brain(requests)), \
            db.get_db(config.db_path) as conn:
        execute_task(db.get_task(conn, task_id), config, [], conn=conn)
    return requests[0].prompt


# -- where it goes -----------------------------------------------------------


@pytest.mark.parametrize("mail", [
    {}, {"to": (PLUS,)}, {"sender": SECOND}, {"cc": (SECOND,)},
    {"references": None, "in_reply_to": ROOT},
], ids=["bare", "plus address", "second address", "copy to self", "in-reply-to only"])
def test_the_hosts_mail_to_the_bot_alone_is_a_private_turn(config, mail):
    (task_id,) = _aside(config, **mail)

    room = _private(config)
    assert room is not None and room != _thread_room(config)
    task = _task(config, task_id)
    assert (task.user_id, task.conversation_token, task.audience) == (HOST, room, "private")
    assert _filed(config, "<aside@test.com>") == (HOST, room, "sender_match")
    # Nor does the thread learn of an address only the aside came from.
    with db.get_db(config.db_path) as conn:
        assert not threads.is_present(conn, _thread_room(config), SECOND)


@pytest.mark.parametrize("mail", [
    {"to": (BOT_ADDR, ALICE_ADDR)},
    {"to": (BOT_ADDR,), "cc": ("dora@ext.example",)},
], ids=["one of the others", "somebody new"])
def test_with_anybody_else_on_it_the_mail_is_the_threads(config, mail):
    (task_id,) = _aside(config, **mail)
    assert _task(config, task_id).conversation_token == _thread_room(config)
    assert _private(config) is None


def test_another_users_mail_to_the_bot_alone_stays_on_the_thread(config):
    config.users[HOST].trusted_email_senders.append("dan@test.com")
    (task_id,) = _aside(config, sender="dan@test.com")
    task = _task(config, task_id)
    assert (task.user_id, task.conversation_token) == (HOST, _thread_room(config))
    assert _private(config, "dan") is None


def test_an_aside_at_another_users_plus_address_is_still_the_hosts(config):
    (task_id,) = _aside(config, to=("bot+dan@test.com",))
    assert _task(config, task_id).user_id == HOST
    assert _task(config, task_id).conversation_token == _private(config)


def test_the_mailbox_read_names_the_same_owner(config):
    mail = Email(id="9", subject="Dinner", sender=HOST_ADDR, date="", body="",
                 attachments=[], message_id="<unfiled@test.com>", references=ROOT,
                 to=("bot+dan@test.com",))
    with db.get_db(config.db_path) as conn:
        assert resolve_email_owner(config, conn, mail) == HOST
        routed = threads.routed_thread_room(conn, config, mail, mail.sender)
    assert routed.aside and routed.room.token == _thread_room(config)


# -- a From that did not authenticate ------------------------------------------


@pytest.mark.parametrize(("policy", "stamp", "held"), [
    ("gate", HOST_PASS, True),
    ("verify", None, True),
    ("verify", HOST_PASS, False),
])
def test_the_own_address_gate_holds_it_and_approval_agrees(config, policy, stamp, held):
    config.email.confirm_sender_match = policy
    config.email.authserv_id = "mx.test"
    (task_id,) = _aside(config, authentication_results=stamp)
    assert (_task(config, task_id).status == "pending_confirmation") is held
    if held:
        assert _private(config) is None
        assert _filed(config, "<aside@test.com>") == (HOST, None, "sender_match")
        with db.get_db(config.db_path) as conn:
            confirmations.approve(conn, db.get_task(conn, task_id), config=config)

    assert _task(config, task_id).conversation_token == _private(config)
    assert _filed(config, "<aside@test.com>")[1] == _private(config)


# -- the answer, and the mails after it ----------------------------------------


def test_the_answer_goes_to_the_host_alone_and_is_threaded(config):
    _finish_open(config)
    (task_id,) = _aside(config, sender=SECOND)
    mail = _answer(config, task_id)

    assert (mail.to, tuple(mail.cc or ())) == ((SECOND,), ())
    assert mail.in_reply_to == "<aside@test.com>"
    assert mail.references == f"{ROOT} <aside@test.com>"
    # One row, in the private room.
    with db.get_db(config.db_path) as conn:
        rows = conn.execute("SELECT room_token, task_id FROM messages "
                            "WHERE role = 'assistant'").fetchall()
    assert [tuple(r) for r in rows] == [(_private(config), task_id)]


@pytest.mark.parametrize("chain", [
    f"{ROOT} <aside@test.com> <out@test.com>", "<out@test.com>",
], ids=["whole chain", "the answer only"])
def test_a_reply_to_the_answer_stays_private(config, chain):
    _finish_open(config)
    (task_id,) = _aside(config)
    _answer(config, task_id)

    (again,) = _aside(config, "<aside-2@test.com>", references=chain,
                      in_reply_to="<out@test.com>")
    assert _task(config, again).conversation_token == _private(config)


def test_a_later_reply_all_is_the_threads_again(config):
    _aside(config)
    (task_id,) = _aside(config, "<all@test.com>", to=(BOT_ADDR, ALICE_ADDR), cc=(BOB_ADDR,),
                        references=f"{ROOT} <aside@test.com>")
    assert _task(config, task_id).conversation_token == _thread_room(config)


@pytest.mark.parametrize("replies", [1, 2])
def test_a_reply_all_naming_only_the_private_answer_finds_the_thread(config, replies):
    """As from a client that keeps only In-Reply-To."""
    _finish_open(config)
    chain = {"references": ROOT}
    for n in range(replies):
        (task_id,) = _aside(config, f"<aside-{n}@test.com>", **chain)
        _answer(config, task_id, out=f"<out-{n}@test.com>")
        chain = {"references": None, "in_reply_to": f"<out-{n}@test.com>"}

    (task_id,) = _aside(config, "<all@test.com>", to=(BOT_ADDR, ALICE_ADDR), **chain)
    assert _task(config, task_id).conversation_token == _thread_room(config)

    # So the switch is heard there, and holds there.
    assert _aside(config, "<off@test.com>", body="!zorg off", **chain) == []
    assert _is_off(config)
    assert _aside(config, "<all-2@test.com>", to=(BOT_ADDR, ALICE_ADDR), **chain) == []


def test_private_mail_leads_only_to_its_own_users_thread(config):
    """The ids a private mail names are its sender's to write."""
    config.users["dan"].trusted_email_senders = [HOST_ADDR]
    (task_id,) = _aside(config, "<d1@test.com>", sender="dan@test.com", references=None)
    assert _task(config, task_id).conversation_token == _private(config, "dan")
    with db.get_db(config.db_path) as conn:
        conn.execute('UPDATE processed_emails SET "references" = ? WHERE message_id = ?',
                     (ROOT, "<d1@test.com>"))
        mail = Email(id="7", subject="", sender=BOB_ADDR, date="", body="", attachments=[],
                     in_reply_to="<d1@test.com>", to=(BOT_ADDR, "dan@test.com"))
        assert threads.find_thread_room(conn, config, mail) is None


def test_a_mail_sent_to_the_host_alone_onto_the_thread_is_a_private_row(config):
    """From a chat, say: the thread's people never got it."""
    _aside(config)
    with db.get_db(config.db_path) as conn:
        assert threads.register_sent_thread(
            conn, config, user_id=HOST, message_id="<n@test.com>", references=ROOT,
            to=[SECOND], subject="Re: Dinner", body="A note for you.") is None
        assert not threads.is_present(conn, _thread_room(config), SECOND)
    assert _one(config, "SELECT room_token FROM messages WHERE body = 'A note for you.'") == (
        _private(config),)


def test_a_thread_turn_that_mails_the_host_alone_adds_no_second_copy(config):
    _aside(config)
    (task_id,) = _aside(config, "<all@test.com>", to=(BOT_ADDR, ALICE_ADDR))
    with db.get_db(config.db_path) as conn:
        threads.register_sent_thread(
            conn, config, user_id=HOST, message_id="<n@test.com>", references=ROOT,
            to=[HOST_ADDR], body="Only to you.", task_id=task_id)
    assert _one(config, "SELECT COUNT(*) FROM messages WHERE body = 'Only to you.'") == (0,)


# -- what a later turn on the thread is given --------------------------------------


def _bobs_turn(config):
    (task_id,) = _mail(config, sender=BOB_ADDR, to=(HOST_ADDR, BOT_ADDR),
                       message_id="<bob@ext.example>", references=ROOT,
                       body="Zorg, what is the plan?")
    return task_id


def test_the_prompt_of_a_later_turn_has_nothing_of_it(config):
    _finish_open(config)
    (task_id,) = _aside(config)
    _answer(config, task_id)
    prompt = _prompt(config, _bobs_turn(config))
    assert "what is the plan?" in prompt
    for text in (QUESTION, ANSWER, "read the health notes"):
        assert text not in prompt


@pytest.mark.parametrize(("recipients", "shown"), [
    ([BOT_ADDR], False),
    ([PLUS, SECOND], False),
    ([BOT_ADDR, ALICE_ADDR], True),
    (None, True),
], ids=["aside", "aside with a copy to self", "thread mail", "not recorded"])
@pytest.mark.parametrize("retried", [False, True])
def test_an_aside_stored_in_the_threads_room_is_left_out(config, recipients, shown, retried):
    """As asides were before they had their own room."""
    _finish_open(config)
    token = _thread_room(config)
    with db.get_db(config.db_path) as conn:
        def turn(parent=None):
            task_id = db.create_task(conn, prompt=QUESTION, user_id=HOST, source_type="email",
                                     conversation_token=token, parent_task_id=parent)
            conn.execute("UPDATE tasks SET status = 'completed', result = ?, "
                         "completed_at = datetime('now'), "
                         "actions_taken = ?, audience = 'mixed' WHERE id = ?",
                         (ANSWER, json.dumps(["read the health notes"]), task_id))
            return task_id

        original = turn()
        db.mark_email_processed(
            conn, email_id="77", sender_email=HOST_ADDR, thread_id=token, user_id=HOST,
            message_id="<old@test.com>", task_id=original, routing_method="thread_room",
            recipients=json.dumps(recipients) if recipients is not None else None,
        )
        if retried:
            conn.execute("UPDATE tasks SET conversation_token = NULL WHERE id = ?", (original,))
            turn(original)
    prompt = _prompt(config, _bobs_turn(config))
    assert (QUESTION in prompt, ANSWER in prompt) == (shown, shown)
    with db.get_db(config.db_path) as conn:
        notes = gather_channel_data(config, conn, token, 24, None)
    assert (QUESTION in notes, ANSWER in notes) == (shown, shown)


# -- the switch --------------------------------------------------------------------


@pytest.mark.parametrize("sender", [HOST_ADDR, SECOND])
def test_a_switch_the_host_sends_alone_acts_on_the_thread(config, sender):
    assert _aside(config, "<off@test.com>", sender=sender, body="!zorg off") == []
    assert _is_off(config)
    assert _private(config) is None

    # An `on` is their agreement when it authenticated, as on a mail to all,
    # and starts no task either way.
    agreed = "SELECT agreed_at IS NOT NULL FROM room_vetoes WHERE person = 'u:carol'"
    assert _aside(config, "<on@test.com>", sender=sender, body="!zorg on") == []
    assert _one(config, agreed) == (0,)
    assert _aside(config, "<on-2@test.com>", sender=sender, body="!zorg on",
                  authentication_results=HOST_PASS) == []
    assert _one(config, agreed) == (1,)
    assert _private(config) is None


def test_an_aside_from_a_thread_that_is_off_is_answered_privately(config):
    _aside(config, "<off@test.com>", body="!zorg off")
    (task_id,) = _aside(config)
    assert _task(config, task_id).conversation_token == _private(config)

    # The reads agree: the aside is not the switched-off thread's.
    def mail(**kwargs):
        return Email(id="8", subject="", sender=HOST_ADDR, date="", body="",
                     attachments=[], references=ROOT, **kwargs)

    with db.get_db(config.db_path) as conn:
        assert not threads.in_switched_off_thread(conn, config, mail(to=(BOT_ADDR,)))
        assert threads.in_switched_off_thread(
            conn, config, mail(to=(BOT_ADDR,), cc=(ALICE_ADDR,)))
