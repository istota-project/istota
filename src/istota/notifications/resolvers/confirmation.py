"""A task parked in ``pending_confirmation`` — the inbox's first source.

Two producers write this row: the inbound email gate
(``transport/email/inbound.py``) and the scheduler's own confirmation park. Four
paths close it, all of them through ``confirmations.approve`` / ``decline``,
plus ``expire_stale_confirmations`` when the question times out.

The resolver is the backstop for all five. It returns ``None`` the moment the
task stops being ``pending_confirmation``, so a confirmation answered over Talk
can never render as still-waiting in the panel even if the close path was missed.

**The title never comes from ``tasks.prompt``.** For a gated email that column
*is* the untrusted message the gate is withholding. The bell renders the
row's stored title, which each producer builds from fixed text: the gate from
``confirmations.describe_email`` (the sender and subject, flattened), the
scheduler's park from :func:`park_title`. Rendering the stored title rather
than recomputing one from the task is what keeps the bell and the push on one
title (#663): the two producers cannot be told apart from the task, and an
email-origin park recomputed as the gate's held-mail label. A relay hold is
the one exception, rendered by ``describe_title`` for the web view only.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import _common

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import (
        NotificationAction,
        NotificationRow,
        NotificationView,
    )
    from istota.notifications.store import RaiseResult

logger = logging.getLogger(__name__)

RECOVERY_FILL_TITLE = "Recovery code waiting for approval"

SOURCE = "confirmation"
OBJECT_TYPE = "task"

# Held mail carries a decision the user has not made yet, so the row is
# actionable and warns rather than informs.
SEVERITY = "warning"

# The task status this source watches. Spelled once: `resolve` returning None
# means "the object is gone", and `list_open` feeds those ids straight to
# `mark_stale` — so a literal that drifted from what the tasks table actually
# stores would close every open row of this source with nothing logged anywhere.
HELD_STATUS = "pending_confirmation"

# How much of the gate's own message survives into the notification body. The
# title already carries the one-line label; this is the rest of what was asked.
_BODY_CHARS = 400
# How much of a parked answer, or of its request, the bell shows.
_QUESTION_CHARS = 1500
# How much of a question asked above that end is put in front of it.
_LEAD_CHARS = 300
# A flagged hold's body is fixed words plus one address and the answer line, and
# its command has to arrive whole, so it takes neither that cap nor the label rule.
_FLAGGED_BODY_CHARS = 1000
_FLAGGED_HOLD_PARAM = "flagged_hold"
_HELD_MAIL_PARAM = "held_mail"

# The stored title and body of a held room post (a `room post` or a guest
# proposal), which is what a push carries: fixed words, never the preview.
LOCATION_SHARE_TITLE = "Location sharing waiting for approval"
ASSIGNMENT_ACTIVATION_TITLE = "Assignment waiting for approval"
PURCHASE_TITLE = "Purchase waiting for approval"
ROOM_POST_TITLE = "Room post awaiting approval"
ROOM_POST_BODY = "Open your private chat with the bot to review and approve it."
# The same, for an owner with no private chat: the bell is the preview (#633).
ROOM_POST_BELL_BODY = "Open this notification to review and approve it."

# The stored body of a scheduler park, which is what its push carries (#638):
# a push can land in a room, and a room gets a notice about the question, never
# the question. The bell renders the question from the live task.
PARK_BODY = (
    "The question is in the conversation it was asked in. "
    "Answer it there, or open this notification."
)
# The same, for a park whose question is in no room: the bell is the only
# place it is.
PARK_BELL_BODY = "Open this notification to read the question and answer it."
# What the owed re-push says once the question's own delivery failed: the place
# it was asked is where it did not arrive.
PARK_UNDELIVERED_BODY = (
    "The question could not be delivered where it was asked. "
    "Open this notification to read it and answer."
)


def owed_push(result: "RaiseResult | None") -> "RaiseResult | None":
    """A park's held result, re-pushed because the question's delivery failed."""
    return _common.pushing_only(result, PARK_UNDELIVERED_BODY)


def park_title(task_id: int) -> str:
    """The stored title of a scheduler park."""
    return f"Task #{int(task_id)} is waiting for your approval"


def dedup_key(task_id: int | str) -> str:
    """``task:{id}``.

    The prefix is load-bearing and stays here: idempotency comes from
    ``UNIQUE (user_id, source, dedup_key)``, and one character of drift between a
    producer and the backfill means every held item shows twice, permanently,
    with only one of the two closable.
    """
    return _common.object_dedup_key(OBJECT_TYPE, task_id)


def body_for(confirmation_prompt: str | None) -> str:
    """The notification body for mail the inbound gate holds: its own message,
    flattened as a label is, since it quotes a stranger's sender and subject.

    `tasks.confirmation_prompt` is right for both producers: the gate's own
    message for a hold, the model's answer for a park. `source_type` is not a
    way to tell them apart, being `email` on both, because an email-origin task
    whose answer asks a question parks like any other; the gate marks its row
    (`held_mail`), and :func:`question_for` renders the rest.
    """
    from istota.confirmations import flatten

    return flatten(confirmation_prompt or "")[:_BODY_CHARS]


def question_for(
    answer: str | None, *, action: str | None = None, shown_in_room: bool = False,
) -> str:
    """What the bell shows of the answer a task parked on (#1526).

    The request alone, as the approval card has it, with "…" for the answer
    above it, or only that where the declared ``action`` alone says what was
    asked for (#1545). The end of the answer instead where the request is not
    enough to approve on: it may be about the text above it, or no room shows
    that text (``shown_in_room``).
    """
    from istota.lib import approval_question

    answer = answer or ""
    span = approval_question.asking_span(answer, action)
    if (shown_in_room and (span or action)
            and not approval_question.relies_on_text_above(answer, action)):
        start, end = span or (len(answer), len(answer))
        text = _request_text(answer[start:end])
        if text is not None:
            return f"…\n{text}".rstrip() if answer[:start].strip() else text
    listed = (None if approval_question.may_mean_the_list(answer, action)
              else approval_question.source_list_start(answer, action))
    return _end_of_answer(answer[:listed])


def _request_text(request: str) -> str | None:
    """The request, cut at its end, or None where that would cut the question."""
    from istota.lib.approval_question import prose_paragraphs

    from .task_alert import flatten_body

    text = flatten_body(request)
    if len(text) <= _QUESTION_CHARS:
        return text
    # The paragraph that asks comes first, and its question can close it.
    asking = flatten_body(prose_paragraphs(request)[0])
    if len(asking) > _QUESTION_CHARS:
        return None
    return f"{text[:max(len(asking), _cut_after(text))]}\n…"


def _cut_after(text: str) -> int:
    """Where to end a text cut at its end: a line break near the cap, else a space."""
    for separator in ("\n", " "):
        found = text.rfind(separator, _QUESTION_CHARS * 3 // 4, _QUESTION_CHARS)
        if found != -1:
            return found
    return _QUESTION_CHARS


def _end_of_answer(answer: str) -> str:
    """An answer's end, since its question usually closes it. One that asks
    first and puts a draft under the question has the paragraph that asks in
    front. Lines and `* _ ~` are kept, as in any body: the text can name a path
    or a command.
    """
    from istota.lib.approval_question import asking_paragraph

    from .task_alert import flatten_body

    text = flatten_body(answer)
    if len(text) <= _QUESTION_CHARS:
        return text
    cut = len(text) - _QUESTION_CHARS
    # A line break near the cut, else a space: one long last paragraph must
    # not be dropped for the short line under it.
    for separator in ("\n", " "):
        found = text.find(separator, cut, cut + _QUESTION_CHARS // 4)
        if found != -1:
            cut = found + 1
            break
    tail = text[cut:]
    asking = flatten_body(asking_paragraph(answer))[-_LEAD_CHARS:].lstrip()
    if asking and asking not in tail:
        return f"{asking}\n…\n{tail}"
    return f"…\n{tail}"


def _question_body(conn: "sqlite3.Connection", row: "NotificationRow", task) -> str:
    from istota.confirmations import declared_action, gates_of

    from .task_alert import flatten_body

    if row.params.get(_HELD_MAIL_PARAM):
        text = body_for(task.confirmation_prompt)
    elif task.whatsapp_confirmation_request_id or any(
        gate.get("preview") is True for gate in gates_of(task.execution_trace)[-1:]
    ):
        # Somebody's exact words, which are what the user approves.
        text = flatten_body(task.confirmation_prompt)
    else:
        text = question_for(
            task.confirmation_prompt, action=declared_action(task),
            shown_in_room=_open_room_shows_question(conn, row, task),
        )
    return _with_declared_action(text, task)


def _with_declared_action(question: str, task) -> str:
    """``question`` with the line naming the action its park declared (#1345),
    for the authenticated view only: a push carries the stored fixed text."""
    from istota.confirmations import approval_line, declared_action

    action = declared_action(task)
    if action is None:
        return question
    line = approval_line(action)
    return f"{question}\n\n{line}" if question else line


def flagged_body(text: str | None) -> str:
    """A flagged hold's stored body, which the bell renders instead of the task's
    prompt: that prompt stays neutral because it reaches the model on a re-run."""
    from .task_alert import flatten_body

    return flatten_body(text)[:_FLAGGED_BODY_CHARS]


def write(
    conn: "sqlite3.Connection",
    user_id: str,
    *,
    task_id: int,
    title: str,
    body: str = "",
    room_token: str | None = None,
    in_room: bool = True,
    held_mail: bool = False,
    flagged_hold: bool = False,
) -> "RaiseResult | None":
    """Write the row on the producer's own connection, inside its transaction.

    Returns the :class:`RaiseResult` for the producer to buffer and hand to
    ``deliver_pending`` after its ``with`` block closes — see the store's module
    docstring for why the two are separate calls.

    ``in_room`` says the question is already shown in a room (the private
    room, the web room it was asked in, the Talk room), and makes the result
    `room_free`, so its push goes to ntfy and email only (#625). A producer
    whose question is in no room passes False and the push takes the user's
    whole alert routing: a private park with no private room, and the email
    gate, whose row is pushed only when its own prompt reached nobody.

    ``held_mail`` is the gate's, and says the task's prompt quotes a stranger's
    headers rather than being an answer (:func:`body_for`).
    """
    from dataclasses import replace

    from istota.notifications.store import write_notification

    result = write_notification(
        conn, user_id,
        **_common.row_kwargs(
            source=SOURCE,
            dedup_key=dedup_key(task_id),
            title=title,
            body=body,
            severity=SEVERITY,
            actionable=True,
            object_type=OBJECT_TYPE,
            object_id=str(task_id),
            params={
                name: True for name, given in (
                    (_HELD_MAIL_PARAM, held_mail), (_FLAGGED_HOLD_PARAM, flagged_hold),
                ) if given
            } or None,
            room_token=room_token,
        ),
    )
    return replace(result, room_free=in_room) if result is not None else None


def resolve_for_task(
    conn: "sqlite3.Connection", user_id: str, task_id: int, *, by: str,
) -> int:
    """Close the row for a task whose question has just been answered."""
    return _common.resolve_for(
        conn, user_id, SOURCE, OBJECT_TYPE, task_id, by=by,
    )


def _task_id(row: "NotificationRow") -> int | None:
    """The row's ``object_id`` as an integer, or None if it is not one."""
    return _common.coerce_object_id(row, noun="task", logger=logger)


def _title(conn, row: "NotificationRow", task) -> str:
    """The title the row was stored with, so the bell names what the push did."""
    from istota.confirmations import describe

    return row.title or describe(conn, task)


_TEXT_SURFACE_LABELS = {"sms": "SMS", "whatsapp": "WhatsApp"}

# Lines of a relay hold's preview the bell shows when a private room shows the
# whole of it: there the bell is a pointer to the preview, not the place to
# approve.
_PREVIEW_LINES = 2


def deep_link(room_token: str, task_id: int) -> str | None:
    """The web path that opens ``room_token`` at ``task_id``'s turn, or None
    when the token would not pass the notification URL allowlist."""
    from istota.notifications.sources import SAFE_PATH_RE

    href = f"/chat/r/{room_token}/t/{int(task_id)}"
    return href if SAFE_PATH_RE.match(href) else None


def _open_room(
    conn: "sqlite3.Connection", row: "NotificationRow", task,
) -> str | None:
    """The room Open leads to for ``task``, or None (#1526).

    The private room holding its question where there is one, else the room its
    own turn is stored in, else the room whose view draws the parked task. Only
    a room the user can open now. Mail held by the inbound gate is in no room,
    its turn being withheld, so it gets none.
    """
    from istota import db
    from istota.rooms.private_replies import note_room_for_task

    user_id = row.user_id
    rooms = [
        note_room_for_task(conn, task.id, user_id),
        db.room_for_task_turn(conn, task.id),
    ]
    if db.task_shown_in_room(conn, task.id, user_id, task.conversation_token):
        rooms.append(task.conversation_token)
    for room in rooms:
        if (
            room is not None
            and db.is_room_member(conn, room, user_id)
            and db.visible_room(conn, user_id, room) is not None
            and deep_link(room, task.id) is not None
        ):
            return room
    return None


def _open_room_shows_question(
    conn: "sqlite3.Connection", row: "NotificationRow", task,
) -> bool:
    """Whether Open leads to the question. An email thread's room has the turn
    and not what the bot asked on it (#665), so there the bell is the only
    place to read it."""
    from istota import db
    from istota.rooms.private_replies import parked_here

    room = _open_room(conn, row, task)
    return room is not None and (
        db.task_shown_in_room(conn, task.id, row.user_id, room)
        or any(parked.id == task.id for parked in parked_here(conn, room, row.user_id))
    )


def _open_action(
    conn: "sqlite3.Connection", row: "NotificationRow", task,
) -> "tuple[NotificationAction, ...]":
    """Open, to the turn ``task`` asked from (:func:`_open_room`), or nothing."""
    from istota.notifications.sources import NotificationAction

    room = _open_room(conn, row, task)
    if room is None:
        return ()
    return (NotificationAction(
        id="open", label="Open", kind="default", method="LINK", href=deep_link(room, task.id),
    ),)


def bell_confirm_endpoint(task_id: int, digest: str) -> str:
    """The confirm route the bell posts to: the task and the preview it showed."""
    return f"/chat/tasks/{int(task_id)}/confirm/{digest}"


def _relay_held_view(conn, row: "NotificationRow", task) -> "NotificationView":
    """A relay question, room post or guest proposal waiting on its owner (#624).

    Where a private room shows the preview, no Approve: the bell offers the
    link to that room, and the confirm route refuses an approval made anywhere
    else. Where none does (#633), the bell is the only place the preview can be
    read, so it shows the whole of it and offers an Approve in the detail view
    only, whose path carries the digest of the preview shown; the route refuses
    it once the preview has changed or a private room has appeared. The preview
    is fenced, as `relay_question` fences a question: this view reaches only
    the authenticated web session, while the stored title and body a push
    carries stay the producer's fixed text.
    """
    from istota import confirmations
    from istota.lib.untrusted import frame_untrusted
    from istota.notifications.sources import NotificationAction, NotificationView
    from istota.rooms.private_replies import preview_rooms

    request = confirmations.held_request(conn, task)
    label = confirmations.flatten(
        str(confirmations.held_destination(request).get("label") or ""),
    ) or "a room"
    if request is not None and request["kind"] == "location_share":
        label = "location sharing"
    if request is not None and request["kind"] == "purchase":
        label = "this purchase"
    if request is not None and request["kind"] == "recovery_fill":
        label = "this recovery code"
    if request is not None and request["kind"] == "assignment_activation":
        label = "this assignment"
    preview = task.confirmation_prompt or ""
    lines = [line for line in preview.splitlines() if line.strip()]
    actions = []
    rooms = preview_rooms(conn, task)
    if rooms:
        body = f"For {label}. Open your private chat to review and approve it."
        if lines:
            body += "\n\n" + frame_untrusted("\n".join(lines[:_PREVIEW_LINES]), "APPROVAL PREVIEW")
        href = deep_link(rooms[0], task.id)
        if href is not None:
            actions.append(NotificationAction(
                id="open", label="Open", kind="primary", method="LINK", href=href,
            ))
    else:
        body = f"For {label}. You approve exactly the preview below."
        if lines:
            body += "\n\n" + frame_untrusted(preview, "APPROVAL PREVIEW")
        digest = confirmations.preview_confirm_digest(conn, task)
        if digest is not None:
            actions.append(NotificationAction(
                id="confirm", label="Approve", kind="primary", method="POST",
                endpoint=bell_confirm_endpoint(task.id, digest),
                detail_only=True,
            ))
    actions.append(NotificationAction(
        id="discard", label="Decline", kind="danger", method="POST",
        endpoint=f"/chat/tasks/{task.id}/cancel",
    ))
    if not rooms:
        actions.extend(_open_action(conn, row, task))
    return NotificationView(
        title=confirmations.describe_title(conn, task), body=body,
        severity=row.severity, actions=tuple(actions),
    )


class ConfirmationResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota import db
        from istota.notifications.sources import NotificationAction, NotificationView

        task_id = _task_id(row)
        if task_id is None:
            return None

        task = db.get_task(conn, task_id)
        if task is None:
            return None
        if task.user_id != row.user_id:
            # The row is already scoped to one user by the query that produced
            # it, so this can only be a producer that wrote somebody else's id.
            # Refuse rather than render: an action built from it would POST at
            # an endpoint that then correctly refuses, and the user would be
            # left pressing a button that never works.
            logger.error(
                "notification %s belongs to %r but names %r's task %s",
                row.id, row.user_id, task.user_id, task_id,
            )
            return None
        if task.status != HELD_STATUS:
            return None

        # A question answered by text on its own surface; the confirm and
        # cancel routes refuse it from web, so buttons here would never work.
        # Everything else, the private email room and an SMS park SMS may not
        # approve included, falls through to the views below (#1127).
        from istota.confirmations import answered_by_text

        by_text = answered_by_text(conn, task)
        if by_text is not None:
            label = _TEXT_SURFACE_LABELS.get(by_text, by_text)
            # The question too: when its text did not arrive, the bell is
            # where the owed push sends the user to read it (#638).
            question = _question_body(conn, row, task)
            reply = f"Reply by {label} to answer this question."
            return NotificationView(
                title=_title(conn, row, task),
                body=f"{question}\n\n{reply}" if question else reply,
                severity=row.severity,
                actions=_open_action(conn, row, task),
                # Open answers nothing, so Dismiss stays beside it.
                dismissible=True,
            )

        if task.whatsapp_confirmation_request_id:
            return _relay_held_view(conn, row, task)

        return NotificationView(
            title=_title(conn, row, task),
            body=(
                flagged_body(row.body) if row.params.get(_FLAGGED_HOLD_PARAM)
                else _question_body(conn, row, task)
            ),
            severity=row.severity,
            actions=(
                NotificationAction(
                    id="confirm", label="Approve", kind="primary", method="POST",
                    endpoint=f"/chat/tasks/{task_id}/confirm",
                ),
                NotificationAction(
                    id="discard", label="Decline", kind="danger", method="POST",
                    endpoint=f"/chat/tasks/{task_id}/cancel",
                ),
                *_open_action(conn, row, task),
            ),
        )


RESOLVER = ConfirmationResolver()
