"""Late messages are answered once, together (#1009).

When a surface comes back from an outage it delivers everything it held in
one burst, each message hours old. Answering each as its own task gives the
sender a string of replies a day late, each blind to the messages queued
behind it. So a turn sent more than the surface's threshold before it reached
us is recorded as usual, and its task becomes the room's **catch-up task**:
created held (`HOLD_SECONDS`, extended by each turn that joins), its prompt
`CATCH_UP_HEADER` followed by one line per late message saying how long ago
it was sent. The next late turn in the room makes its own task as usual and
`gather` folds the held one into it: the prompt lines and attachments carry
over, the held task is deleted, and its rows keep no task, so history shows
them as unanswered turns, which is what the catch-up reads them as.

A turn joins only a held task with the same task user, guest participant and
linked room, because a turn runs with its sender's reach: a guest's words
folded into a member's task would run at the member's reach. In a group that
can leave one catch-up per author; turns the speech gate recorded without
answering make no task and join nothing.

A late answer to a parked question is never applied: the question may have
been asked after the answer was typed, and a YES that approves the wrong
thing a day later is the dangerous case. Callers refuse it with
`stale_answer_reply`; `is_confirmation_command` names the commands that are
answers. Every other late command runs as itself.

Surface-neutral on purpose: WhatsApp is the first caller, and SMS and Talk can
come back from an outage with a backlog too.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from .ack_reaction import hold_until

logger = logging.getLogger("istota.rooms.catch_up")

#: How long the catch-up task waits for the rest of the burst, from the last
#: turn that joined it. A burst arrives within seconds, but a group turn can
#: wait on the classifier before it is applied.
HOLD_SECONDS = 30

#: The catch-up task's prompt starts with this, which is also how a held task
#: is recognised as one.
CATCH_UP_HEADER = (
    "[Catch-up] You were unreachable for a while, and the messages below "
    "reached you late, all at once. Each says how long before now it was "
    "sent. Write one reply that covers them together, as someone catching up "
    "would, rather than one answer per message. Where a later message "
    "changes or withdraws an earlier request, follow the later one, and where "
    "something was tied to a time that has passed, say so rather than acting "
    "as if it had not. The earlier ones also appear at the end of the "
    "conversation history as unanswered turns."
)


def lateness(
    sent_at: datetime | None, threshold_seconds: int, now: datetime | None = None,
) -> timedelta | None:
    """How late a message reached us, when that is past the threshold.

    ``None`` for a message on time, one with no send time, one stamped in the
    future, or a threshold of 0 or less, which turns the rule off.
    """
    if sent_at is None or threshold_seconds <= 0:
        return None
    now = now or datetime.now(timezone.utc)
    late = now - sent_at
    if late <= timedelta(seconds=threshold_seconds):
        return None
    return late


def describe(late: timedelta) -> str:
    """``late`` in rough words: minutes, hours or days."""
    minutes = int(late.total_seconds() // 60)
    if minutes < 90:
        return f"{minutes} minutes"
    hours = round(minutes / 60)
    if hours < 48:
        return f"{hours} hours"
    return f"{round(hours / 24)} days"


def stale_answer_reply(late: timedelta) -> str:
    return (
        f"This answer reached me about {describe(late)} after you sent it, "
        "while I was unreachable, so I have not acted on it. If you still "
        "mean it, answer again."
    )


def is_confirmation_command(text: str) -> bool:
    """Whether ``text`` is a `!confirm` command or one of its aliases."""
    from istota.commands import _COMMAND_ALIASES, parse_command

    parsed = parse_command(text)
    if parsed is None:
        return False
    return _COMMAND_ALIASES.get(parsed[0], parsed[0]) == "confirm"


def _entry(text: str, late: timedelta | None) -> str:
    if late is None:
        return f"(sent just now) {text}"
    return f"(sent about {describe(late)} ago) {text}"


def _attachments(raw: str | None) -> list[str]:
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(item) for item in items] if isinstance(items, list) else []


def gather(
    conn: sqlite3.Connection, *, task_id: int, late: timedelta | None,
) -> int | None:
    """Make ``task_id`` the room's catch-up task, folding in the held one.

    ``task_id`` is the task `record_inbound` just made for a turn. Its prompt,
    not the row's body, is what each line carries, since a guest's turn is
    fenced there as untrusted and the fence has to survive. A late turn (``late`` set)
    always becomes the catch-up, held for the rest of the burst. A turn on
    time (``late`` None) joins a held catch-up if the room has one and
    releases it, so the reply covering the backlog covers this message too
    rather than coming after it; with none it is left alone.

    Runs in the caller's write transaction, so no worker can claim the held
    task between the read and the fold. Returns the id of the held task
    folded in and deleted, so the caller can repoint its own ledger, or None.
    """
    task = conn.execute(
        "SELECT prompt, conversation_token, user_id, guest_participant_id, "
        "about_room_token, attachments, declinable FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if task is None:
        return None
    held = conn.execute(
        "SELECT id, prompt, attachments, declinable FROM tasks "
        "WHERE conversation_token = ? AND user_id = ? AND id != ? "
        "AND guest_participant_id IS ? AND about_room_token IS ? "
        "AND status = 'pending' AND attempt_count = 0 "
        "AND scheduled_for IS NOT NULL AND substr(prompt, 1, ?) = ? "
        "ORDER BY id DESC LIMIT 1",
        (
            task["conversation_token"], task["user_id"], task_id,
            task["guest_participant_id"], task["about_room_token"],
            len(CATCH_UP_HEADER), CATCH_UP_HEADER,
        ),
    ).fetchone()
    if late is None and held is None:
        return None

    lines = [CATCH_UP_HEADER, ""]
    attachments = _attachments(task["attachments"])
    declinable = bool(task["declinable"])
    folded = None
    if held is not None and conn.execute(
        "DELETE FROM tasks WHERE id = ? AND status = 'pending' "
        "AND attempt_count = 0", (held["id"],),
    ).rowcount == 1:
        folded = int(held["id"])
        # The held turns' rows let go of the deleted task: one user row per
        # task per room, and history reads a row with none as unanswered.
        conn.execute("UPDATE messages SET task_id = NULL WHERE task_id = ?", (held["id"],))
        lines = [held["prompt"]]
        earlier = _attachments(held["attachments"])
        attachments = earlier + [a for a in attachments if a not in earlier]
        declinable = declinable and bool(held["declinable"])
    elif late is None:
        return None
    lines.append(_entry(task["prompt"], late))

    conn.execute(
        "UPDATE tasks SET prompt = ?, attachments = ?, declinable = ?, "
        "scheduled_for = ? WHERE id = ?",
        (
            "\n".join(lines), json.dumps(attachments) if attachments else None,
            1 if declinable else 0,
            hold_until(seconds=HOLD_SECONDS) if late is not None else None,
            task_id,
        ),
    )
    logger.info(
        "catch_up.gathered task_id=%s folded_task_id=%s late_minutes=%s",
        task_id, folded,
        int(late.total_seconds() // 60) if late is not None else 0,
    )
    return folded


def extend_hold(conn: sqlite3.Connection, room_token: str) -> None:
    """Keep a held catch-up waiting while the burst is still arriving.

    For a late turn that made no task (a group turn the speech gate only
    recorded): the hold restarts, so turns that each wait on the classifier
    before they are applied cannot outlast it and split the burst in two.
    """
    conn.execute(
        "UPDATE tasks SET scheduled_for = ? WHERE conversation_token = ? "
        "AND status = 'pending' AND attempt_count = 0 "
        "AND scheduled_for IS NOT NULL AND substr(prompt, 1, ?) = ?",
        (hold_until(seconds=HOLD_SECONDS), room_token,
         len(CATCH_UP_HEADER), CATCH_UP_HEADER),
    )
