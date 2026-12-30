"""A Talk conversation its group runs, against a real Talk server.

The rules are covered in the default suite over scripted participant lists
(`tests/test_group_room_handover.py`, `test_group_room_notice.py`,
`test_group_room_succession.py`). What only a server can say is that a person
who joins or leaves is announced in time for the next question, that the
commands and the notice reach the conversation as written, and that the notice
is there before the answer.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest

from testbed.services.model_endpoint import first_user_text

from ..support.email_people import run_istota
from .test_talk_e2e import TALK_TIMEOUT, _delivered
from .test_talk_membership import ANNOUNCED_TIMEOUT, _wait_for_refs

pytestmark = pytest.mark.full

OWNER, OUTSIDER, VISITOR = "bob", "dana", "visitor"

#: A display name that would call everybody in the room if the bot repeated it.
CALLS_EVERYONE = "@all"

NOTEBOOK = "The boiler is serviced every October"


def _json(text: str) -> dict:
    """The JSON object in a CLI's output, with whatever is around it."""
    return json.JSONDecoder().raw_decode(text[text.index("{"):])[0]


class Conversation:
    """One Talk conversation and what the bot did in it."""

    def __init__(self, stack, nextcloud, token: str, nonce: str) -> None:
        self.stack, self.nextcloud, self.token, self.nonce = stack, nextcloud, token, nonce
        self.asked = 0

    def _marker(self, number: int) -> str:
        return f"question-{self.nonce}-{number}"

    def script(self, turns: int) -> None:
        """An answer for each question, picked by the question: a poller's own
        task takes none of them."""
        self.stack.script([
            {"when": self._marker(n), "turns": [{"text": f"answer {self._marker(n)}"}] * 2}
            for n in range(1, turns + 1)
        ])

    def bot_said(self, text: str) -> list[dict]:
        return [row for row in self.nextcloud.messages(self.token, user=OWNER, limit=100)
                if row.get("actorId") == self.nextcloud.bot_user
                and text in (row.get("message") or "")]

    def command(self, actor: str, text: str, reply: str) -> None:
        self.nextcloud.post_message(
            self.token, actor=actor, message=f"@{self.nextcloud.bot_user} {text}")
        deadline = time.monotonic() + ANNOUNCED_TIMEOUT
        while not self.bot_said(reply):
            assert time.monotonic() < deadline, (
                f"no answer to {text!r} says {reply!r}:\n{self.nextcloud.describe()}")
            time.sleep(2.0)

    def ask(self, actor: str) -> tuple[dict, str]:
        """One question to the bot: its finished task and what the model was sent."""
        self.asked += 1
        marker = self._marker(self.asked)
        posted = self.nextcloud.post_message(
            self.token, actor=actor, message=f"@{self.nextcloud.bot_user} {marker}")
        deadline = time.monotonic() + TALK_TIMEOUT
        task: dict = {}
        while time.monotonic() < deadline:
            task = next((row for row in self.stack.probe.tasks(talk_token=self.token)
                         if row["talk_message_id"] == posted), {})
            if task.get("status") in ("completed", "failed", "cancelled", "pending_confirmation"):
                break
            time.sleep(1.0)
        assert task.get("status") == "completed", self.stack.diagnostics(task)
        task = _delivered(self.stack, task["id"])
        sent = [body for body in self.stack.endpoint.requests if marker in first_user_text(body)]
        assert sent, self.stack.diagnostics(task)
        return task, json.dumps(sent)

    def people(self, *expected: str, timeout: float = ANNOUNCED_TIMEOUT) -> None:
        """Wait until the bot has everyone on the list, and nobody else."""
        found = _wait_for_refs(self.stack, self.token, set(expected), timeout)
        assert found == set(expected), found

    def notices(self) -> list[dict]:
        return self.bot_said("I'm not using the notes and files")

    def policy(self) -> dict:
        [row] = self.stack.probe.query(
            "SELECT p.host_user_id, p.audience_told, r.group_id, r.run_by_group "
            "FROM rooms r JOIN room_policy p ON p.room_token = r.token WHERE r.token = ?",
            [self.stack.probe.talk_room(self.token)],
        )
        return row


def _group_with_a_notebook(stack, group_id: str) -> None:
    run_istota(stack, "user", "ensure", "--name", OWNER, "--display-name", "Bob")
    run_istota(stack, "user", "ensure", "--name", OUTSIDER, "--display-name", "Dana")
    made = _json(run_istota(
        stack, "group", "create", group_id, "--name", "Website", "--owner", OWNER))
    assert made["storage_available"], made
    _add_member(stack, group_id, stack.service("nextcloud").test_user)
    written = stack.exec([
        "sh", "-c", 'printf "%s\\n" "$1" > "/mnt/shared/Groups/$2/GROUP.md"', "sh",
        NOTEBOOK, group_id,
    ])
    assert written.returncode == 0, written.stderr


def _add_member(stack, group_id: str, user_id: str) -> None:
    group = _json(run_istota(stack, "group", "show", group_id))
    run_istota(stack, "group", "add-member", group_id, user_id,
               "--revision", str(group["revision"]), "--acknowledge-history")


@pytest.mark.profile("full")
def test_a_conversation_run_by_its_group_through_an_outsider_and_a_host_who_leaves(stack):
    nextcloud = stack.service("nextcloud")
    host, bot = nextcloud.test_user, nextcloud.bot_user
    nonce = uuid.uuid4().hex[:8]
    group_id = f"website-{nonce}"
    nextcloud.add_user(OWNER, display_name="Bob")
    nextcloud.add_user(OUTSIDER, display_name="Dana")
    nextcloud.add_user(VISITOR, display_name=CALLS_EVERYONE)
    _group_with_a_notebook(stack, group_id)

    # Alone with the bot first: the host is the first user Istota finds on the
    # conversation's list, and Talk's order of two is not ours to choose.
    token = nextcloud.create_room(name=f"testbed-{nonce}", participants=[bot])
    talk = Conversation(stack, nextcloud, token, nonce)
    talk.script(6)
    talk.people(host, timeout=TALK_TIMEOUT)
    nextcloud.invite(token, OWNER)
    talk.people(host, OWNER)

    talk.command(host, f"!room group {group_id}", "is linked to group")
    assert talk.policy()["host_user_id"] == host
    talk.command(host, "!room managed on", 'Offered to the group "Website"')
    assert talk.policy()["run_by_group"] is None
    talk.command(OWNER, "!room managed on", 'The group "Website" now runs this room')
    assert talk.policy()["run_by_group"] == group_id

    _, sent = talk.ask(host)
    assert NOTEBOOK in sent
    assert not talk.notices()

    # An Istota user from outside the group joins.
    nextcloud.invite(token, OUTSIDER)
    talk.people(host, OWNER, OUTSIDER)
    task, sent = talk.ask(host)
    assert NOTEBOOK not in sent
    [notice] = talk.notices()
    assert notice["message"] == (
        'I\'m not using the notes and files of the group "Website" here, because Dana isn\'t in '
        "that group. An owner can add Dana on the Groups page."
    )
    assert notice["id"] < task["talk_response_id"], "the answer came before the reason"
    _, sent = talk.ask(OWNER)
    assert NOTEBOOK not in sent
    assert len(talk.notices()) == 1, "the room was told twice about one person"

    # Dana joins the group.
    _add_member(stack, group_id, OUTSIDER)
    _, sent = talk.ask(host)
    assert NOTEBOOK in sent
    assert talk.policy()["audience_told"] is None
    assert len(talk.notices()) == 1

    # Somebody with no Istota account, whose name the bot must not repeat.
    nextcloud.invite(token, VISITOR)
    talk.people(host, OWNER, OUTSIDER, VISITOR)
    _, sent = talk.ask(host)
    assert NOTEBOOK not in sent
    second = max(talk.notices(), key=lambda row: row["id"])
    assert len(talk.notices()) == 2
    assert second["message"].endswith("because there is someone here I can't identify.")
    assert not second.get("messageParameters"), second

    # The visitor and then the host leave. The group's owner takes over.
    nextcloud.remove(token, VISITOR)
    nextcloud.leave(token, successor=OWNER)
    talk.people(OWNER, OUTSIDER)
    _, sent = talk.ask(OUTSIDER)
    assert NOTEBOOK in sent
    policy = talk.policy()
    assert policy["host_user_id"] == OWNER, policy
    assert policy["run_by_group"] == group_id
    assert policy["audience_told"] is None
    assert len(talk.notices()) == 2
