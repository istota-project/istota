"""What a person releases after its task, in the outbound record (spec: outbound-share-recipients).

A room post and a relay question leave through the daemon, after the task that wrote
them has ended, so the record is written by another route than a running task's. The
default suite drains the requests itself. Here the shipped scheduler does, and each
must leave one `share` row: the recipient, sent once, and named by the user.

Alice's rooms are web rooms made in the daemon's container, and her yes is the call the
web route makes, since a lean stack signs nobody in. The `forge-broker` profile runs no
memory pass over a new room, which would take a turn of a later test's script.
"""

from __future__ import annotations

import time

import pytest

from testbed.stack import CONTAINER_CONFIG

from ..support import email_flow
from ..support.email_people import run_istota
from ..support.stack_python import marked, run_python

pytestmark = [pytest.mark.smoke, pytest.mark.profile("forge-broker")]

ALICE = "alice"
BOB = "bob"

OPEN = f"""
from pathlib import Path
from istota import confirmations, db
from istota.config import load_config
config = load_config(Path({CONTAINER_CONFIG!r}))
with db.get_db(config.db_path) as conn:
    conn.execute("BEGIN IMMEDIATE")
"""


def _in_daemon(stack, *lines: str) -> str:
    body = "".join(f"    {line}\n" for line in (*lines, "conn.commit()"))
    return run_python(stack, "daemon", OPEN + body, timeout=120)


@pytest.fixture
def people(stack):
    """Alice and Bob, each with a private room, and a room of both."""
    for user in (ALICE, BOB):
        run_istota(stack, "user", "ensure", "--name", user)
    printed = _in_daemon(
        stack,
        f"mine = db.create_web_chat_room(conn, {ALICE!r}, 'assistant').token",
        f"db.create_web_chat_room(conn, {BOB!r}, 'assistant')",
        f"ours = db.create_web_chat_room(conn, {ALICE!r}, 'Family').token",
        f"db.add_web_room_member(conn, ours, {BOB!r})",
        "print('MINE', mine)",
        "print('OURS', ours)",
    )
    return {"mine": marked(printed, "MINE"), "ours": marked(printed, "OURS")}


def _ask(stack, room: str, prompt: str, command: str) -> int:
    """Alice's message in her private room, whose task runs ``command``."""
    nonce = email_flow.new_nonce()
    stack.script([email_flow.route(nonce, [
        {"tool_calls": [{"id": f"call-{nonce}", "name": "Bash", "arguments": {"command": command}}]},
        {"text": f"asked {nonce}"},
    ])])
    printed = run_istota(
        stack, "task", f"{prompt} {email_flow.marker_text(nonce)}", "-u", ALICE,
        "--source-type", "web", "-t", room)
    return int(printed.split("Task created:")[1].split()[0])


def _shares(stack, task_id: int) -> list[tuple]:
    return [
        (row["user_id"], row["destination"], row["count"], row["refusals"], row["named_by"])
        for row in stack.probe.query(
            "SELECT * FROM task_traffic WHERE path = 'share' AND task_id = ?", [task_id])
    ]


def _wait(read, timeout: float = 60):
    deadline = time.monotonic() + timeout
    while not (found := read()) and time.monotonic() < deadline:
        time.sleep(0.5)
    return found


def test_a_room_post_is_recorded_when_it_is_approved(stack, people):
    nonce = email_flow.new_nonce()
    text = f"The delivery moved to Tuesday {nonce}."
    task_id = _ask(
        stack, people["mine"], "let the family know about the delivery",
        f"istota-skill room post --request-key k-{nonce} --room {people['ours']} '{text}'")
    stack.probe.wait_for_task(status="pending_confirmation", task_id=task_id, timeout=180)
    assert _shares(stack, task_id) == []

    _in_daemon(
        stack, f"confirmations.approve(conn, db.get_task(conn, {task_id}), config=config, by='web')")

    def posted() -> list[dict]:
        return [row for row in stack.probe.room_messages(people["ours"]) if text in (row["body"] or "")]

    assert _wait(posted), stack.logs(120)
    # Its next attempt makes the same call again, which must post and record nothing more.
    stack.probe.wait_for_task(status="completed", task_id=task_id, timeout=180)
    assert len(posted()) == 1
    assert _shares(stack, task_id) == [(ALICE, f"room/{people['ours'].lower()}", 1, 0, "user")]


def test_a_relay_question_is_recorded_when_it_is_sent(stack, people):
    nonce = email_flow.new_nonce()
    question = f"What time is dinner {nonce}?"
    task_id = _ask(
        stack, people["mine"], f"ask {BOB} what time dinner is",
        f"istota-skill relay ask {BOB} --request-key k-{nonce} '{question}'")

    def asked() -> list[dict]:
        return stack.probe.query(
            "SELECT id FROM message_relays WHERE question = ? AND state = 'waiting'", [question])

    assert _wait(asked, timeout=180), stack.logs(120)
    stack.probe.wait_for_task(status="completed", task_id=task_id, timeout=180)
    assert _shares(stack, task_id) == [(ALICE, f"user/{BOB}", 1, 0, "user")]
