"""Who is in a Talk room, as a real Talk server announces it.

`tests/test_talk_roster_changes.py` covers what istota does with the system
messages it knows. What only a server can say is that adding somebody posts one
of them, and that the daemon hears it in a room where nobody writes.
"""

from __future__ import annotations

import time
import uuid

import pytest

pytestmark = pytest.mark.full

FULL = pytest.mark.profile("full")

#: One conversation-cache window, one poll interval and slack, as in
#: `test_talk_e2e.py`.
FIRST_SIGHT_TIMEOUT = 240

#: Below the 300-second pass that re-reads a delivery room's participants, so
#: what is waited for is the announcement and not the pass.
ANNOUNCED_TIMEOUT = 120


def _talk_refs(stack, token: str) -> set[str]:
    return {
        row["surface_ref"] for row in stack.probe.query(
            "SELECT p.surface_ref FROM room_participants p JOIN room_bindings b "
            "ON b.room_token = p.room_token AND b.surface = 'talk' "
            "WHERE b.surface_ref = ? AND p.surface = 'talk' AND p.left_at IS NULL",
            [token],
        )
    }


def _wait_for_refs(stack, token: str, expected: set[str], timeout: float) -> set[str]:
    deadline = time.monotonic() + timeout
    found = _talk_refs(stack, token)
    while found != expected and time.monotonic() < deadline:
        time.sleep(2.0)
        found = _talk_refs(stack, token)
    return found


@FULL
def test_adding_and_removing_a_person_is_applied_without_a_message(stack):
    nextcloud = stack.service("nextcloud")
    owner, other = nextcloud.test_user, nextcloud.admin_user
    token = nextcloud.create_room(
        name=f"testbed-{uuid.uuid4().hex[:8]}", participants=[nextcloud.bot_user],
    )
    before = _wait_for_refs(stack, token, {owner}, FIRST_SIGHT_TIMEOUT)
    assert before == {owner}, before

    nextcloud.invite(token, other)
    joined = _wait_for_refs(stack, token, {owner, other}, ANNOUNCED_TIMEOUT)
    assert joined == {owner, other}, joined

    nextcloud.remove(token, other)
    left = _wait_for_refs(stack, token, {owner}, ANNOUNCED_TIMEOUT)
    assert left == {owner}, left
