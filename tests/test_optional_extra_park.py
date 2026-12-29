"""ISSUE-1544: an offer to make a specific change is held as a question.

The work above such an offer is finished, so what the turn wrote is applied
when it parks. Where a park would take the answer from people waiting for it
(a room others read) or hold up a job, the offer stays plain text.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from istota import db
from istota.executor import task_deferred_dir
from istota.scheduler import _confirmation_classifier_prompt, process_one_task
from tests import test_private_question_trace as harness

config = harness.config
rooms = harness.rooms

OFFER = "I saved the plan to your notes.\n\nWant me to file both bumps as issues?"
ASK = "The plan is ready.\n\nPlease confirm and I will file both bumps."
SENT_LATER = {"subject": "Plan", "body": "Attached.", "format": "plain"}


def _run(config, ident, answer, *, declared=None, verdict="no"):
    """One attempt that wrote a KV value and a reply; returns the task and the
    classifier's prompts."""
    asked = []

    def execute(task, *args, **kwargs):
        path = task_deferred_dir(config, task)
        path.mkdir(parents=True, exist_ok=True)
        files = {"kv_ops": [{"op": "set", "namespace": "plans", "key": "k", "value": '"kept"'}],
                 "email_output": SENT_LATER}
        if declared is not None:
            files["confirmation_ask"] = [declared]
        for suffix, data in files.items():
            (path / f"task_{task.id}_{suffix}.json").write_text(json.dumps(data))
        return True, answer, None, None

    def build(*args, **kwargs):
        return lambda prompt: asked.append(prompt) or verdict

    with (patch("istota.scheduler.execute_task", side_effect=execute),
          patch("istota.executor.build_narrow_completer", side_effect=build),
          patch("istota.notifications.delivery.send_notification", return_value=True)):
        process_one_task(config)
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, ident), asked


def _kept(config):
    with db.get_db(config.db_path) as conn:
        return db.kv_get(conn, "alice", "plans", "k") is not None


def _reply_file(config, task):
    return task_deferred_dir(config, task) / f"task_{task.id}_email_output.json"


def test_an_offer_the_classifier_reads_as_a_change_parks_and_keeps_the_work(config, rooms):
    ident = harness._task(config, rooms.private)
    task, asked = _run(config, ident, OFFER, verdict="yes")
    assert task.status == "pending_confirmation"
    assert len(asked) == 1
    assert _kept(config)
    assert _reply_file(config, task).exists(), "a reply still waits for the answer"
    with db.get_db(config.db_path) as conn:
        db.cancel_task(conn, ident)
    assert _kept(config), "moving on loses nothing"


def test_an_offer_the_classifier_passes_completes(config, rooms):
    task, asked = _run(config, harness._task(config, rooms.private), OFFER)
    assert (task.status, len(asked)) == ("completed", 1)


def test_a_declared_extra_parks_and_keeps_the_work(config, rooms):
    task, asked = _run(config, harness._task(config, rooms.private), OFFER,
                       declared={"action": "File both bumps", "extra": True})
    assert (task.status, asked) == ("pending_confirmation", [])
    assert _kept(config)


@pytest.mark.parametrize("offer", [
    "Want me to email it to Bob as well?",
    "Shall I add it to the order list too?",
])
def test_an_offer_naming_a_candidate_verb_keeps_the_work(config, rooms, offer):
    task, _ = _run(config, harness._task(config, rooms.private),
                   f"I saved the plan to your notes.\n\n{offer}", verdict="yes")
    assert task.status == "pending_confirmation"
    assert _kept(config)


@pytest.mark.parametrize("answer, declared", [
    (ASK, None),
    (OFFER, {"action": "File both bumps"}),
    ("The note is ready.\n\nReady for me to send it?", None),
    ("The note is ready.\n\nShall I send it to Bob?", None),
    ("Should I delete all five of them?\n\nNothing else is in there.", None),
])
def test_a_request_for_approval_still_holds_the_work(config, rooms, answer, declared):
    task, _ = _run(config, harness._task(config, rooms.private), answer,
                   declared=declared, verdict="yes")
    assert task.status == "pending_confirmation"
    assert not _kept(config)


@pytest.mark.parametrize("declared", [None, {"action": "File both bumps", "extra": True}])
def test_an_offer_in_a_shared_room_is_answered_there(config, rooms, declared):
    """Its park goes to the asker in private, and the answer with it."""
    task, asked = _run(config, harness._task(config, rooms.shared), OFFER,
                       declared=declared, verdict="yes")
    assert (task.status, asked) == ("completed", [])
    assert _kept(config)


def test_a_declared_extra_in_a_shared_room_may_name_any_verb(config, rooms):
    task, asked = _run(config, harness._task(config, rooms.shared),
                       "I saved the plan.\n\nWant me to send it to Bob as well?",
                       declared={"action": "Send it", "extra": True}, verdict="yes")
    assert (task.status, asked) == ("completed", [])


def test_the_classifier_does_not_count_an_offer_in_a_shared_room(config, rooms):
    _, asked = _run(config, harness._task(config, rooms.shared),
                    "I saved the plan.\n\nWant me to share it with the team as well?")
    assert len(asked) == 1
    assert "A question that offers more help" in asked[0]


def test_a_request_in_a_shared_room_still_parks(config, rooms):
    task, _ = _run(config, harness._task(config, rooms.shared), OFFER,
                   declared={"action": "File both bumps"})
    assert task.status == "pending_confirmation"


@pytest.mark.parametrize("extra, status", [(True, "completed"), (False, "pending_confirmation")])
def test_an_extra_does_not_hold_up_a_job(config, rooms, extra, status):
    ident = harness._task(config, rooms.private)
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO scheduled_jobs (id, user_id, name, cron_expression, prompt)"
                     " VALUES (5, 'alice', 'look', '0 7 * * *', 'look')")
        conn.execute("UPDATE tasks SET scheduled_job_id = 5 WHERE id = ?", (ident,))
    task, asked = _run(config, ident, OFFER, declared={"action": "File them", "extra": extra},
                       verdict="yes")
    assert (task.status, asked) == (status, [])


def test_the_classifier_is_given_the_one_test():
    prompt = _confirmation_classifier_prompt("x")
    assert "create, change, send or delete something" in prompt
    assert "offers more help" not in prompt
