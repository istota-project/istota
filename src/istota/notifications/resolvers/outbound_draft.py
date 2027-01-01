"""An outbound email held by the approval gate — the inbox's second source.

Two producers write this row, and they are deliberately *not* the same as
``outbound_drafts.hold``'s two callers being wrapped: the raise happens at the
call sites, because one of those callers is the email skill CLI, a short-lived
host-side process the skill proxy spawns. Raising inside ``hold`` would put
``send_notification``'s Talk and ntfy fan-out in that subprocess. The daemon
call site writes and delivers; the skill CLI writes only.

Closing is simpler, because it needs no delivery: ``outbound_drafts.discard``
and ``release``'s finalize step close the row on the connection they already
hold, which covers the web endpoints, ``!drafts`` and any future caller at once.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import _common

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.mail.drafts import OutboundDraft
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult

logger = logging.getLogger(__name__)

SOURCE = "outbound_draft"
OBJECT_TYPE = "draft"

SEVERITY = "warning"

_SENDING_NOTE = "This message is being sent right now and can no longer be changed."

_INTERRUPTED_NOTE = (
    "The send was interrupted, so this message may already have gone out. Check "
    "your Sent folder. Dismiss closes this without sending."
)

_UNREADABLE_NOTE = (
    "This draft's stored recipients could not be read, so it cannot be sent — "
    "it can still be discarded from the drafts list."
)

# How much of a subject survives into the notification body.
_SUBJECT_CHARS = 120

# How much of the reply somebody who cannot open its card is shown.
_HELD_TEXT_CHARS = 12_000


def dedup_key(draft_id: int | str) -> str:
    """``draft:{id}``. The prefix is load-bearing and stays here."""
    return _common.object_dedup_key(OBJECT_TYPE, draft_id)


def _flat_address(address: str | None) -> str:
    """An address on one line without links or code. `flatten` would also take
    an underscore out of it, and show one the mail does not go to."""
    from istota.notifications.resolvers.task_alert import flatten_body

    return " ".join(flatten_body(address).split())


def title_for(to_addr: str) -> str:
    """The one-line label, from the recipient alone.

    One spelling, used by both producers and by the resolver, so the stored
    fallback text and the rendered title cannot drift apart.
    """
    who = _flat_address(to_addr) or "an unknown address"
    return f"Email reply to {who} is waiting for your approval"


def sending_title_for(to_addr: str, *, in_progress: bool) -> str:
    """The title once the draft is approved and the wait for an answer is over."""
    who = _flat_address(to_addr) or "an unknown address"
    if in_progress:
        return f"Email reply to {who} is being sent"
    return f"Email reply to {who} may not have been sent"


def body_for(subject: str | None, recipients: str = "", *,
             from_line: str | None = None, nothing_sent: bool = True) -> str:
    """Subject and, where the caller can supply it, the whole recipient set.

    Recipients rather than the one address in the title, because the panel's
    Send button posts straight at `/chat/drafts/{id}/approve` — the user has to
    be able to see what they are approving, and a draft can be held *because of*
    a Cc address that the title never mentions. Same reasoning, and the same
    shape, as `commands._visible_recipients`: To and Cc by address, Bcc by count
    only, since a `!drafts` listing can be read by everyone in a Talk room and
    printing the blind list there would defeat the one property Bcc has.
    ``from_line`` is the name and address the mail leaves from when that is not
    the bot's own: which of their addresses goes out, and in whose name, is the
    user's to see.
    """
    from istota.confirmations import flatten
    from istota.mail.drafts import flat_from_line

    flat = flatten(subject or "")[:_SUBJECT_CHARS]
    lines = []
    if from_line:
        lines.append(f"From: {flat_from_line(from_line)}")
    if recipients:
        lines.append(f"To: {recipients}")
    lines.append(f"Subject: {flat}" if flat else "No subject.")
    text = "\n".join(lines)
    return f"{text}\n\nNothing was sent." if nothing_sent else text


def visible_recipients(to_addrs, cc_addrs=(), bcc_addrs=()) -> str:
    """To + Cc by address, Bcc by count. See :func:`body_for`."""
    shown = [_flat_address(a) for a in [*(to_addrs or []), *(cc_addrs or [])]]
    text = ", ".join(a for a in shown if a) or "(no recipients)"
    if bcc_addrs:
        text += f" (+{len(bcc_addrs)} bcc)"
    return text


def delivery_body_for(
    subject: str | None, draft_id: int, recipients: str = "", *, config=None,
    from_line: str | None = None,
) -> str:
    """The stored body, which is also what the push says.

    Carries the `!drafts` verbs because a push lands on a surface with no
    buttons — Talk, ntfy, an alerts room — and the notice it replaces
    (ISSUE-246) named them. The panel never shows this: the resolver rebuilds
    title and body from the live draft, and the stored text is the fallback for
    a row whose object can no longer be read.

    With ``config``, it also says when the verbs cannot be answered by email
    (ISSUE-662), since the push can be a mail. The backfill has no config.
    """
    text = (
        f"{body_for(subject, recipients, from_line=from_line)} Review it with `!drafts`, then "
        f"`!drafts send {draft_id}` or `!drafts discard {draft_id}`."
    )
    if config is not None and config.email.enabled:
        from istota.transport.email.answers import answer_places, email_answers_available

        if not email_answers_available(config):
            text += (
                f" Answers are not accepted by email on this deployment; use "
                f"{answer_places(config)}."
            )
    return text


def write(
    conn: "sqlite3.Connection",
    user_id: str,
    *,
    draft_id: int,
    title: str,
    body: str = "",
    room_token: str | None = None,
) -> "RaiseResult | None":
    """Write the row on the caller's connection, inside its transaction."""
    from istota.notifications.store import write_notification

    return write_notification(
        conn, user_id,
        **_common.row_kwargs(
            source=SOURCE,
            dedup_key=dedup_key(draft_id),
            title=title,
            body=body,
            severity=SEVERITY,
            actionable=True,
            object_type=OBJECT_TYPE,
            object_id=str(draft_id),
            room_token=room_token,
        ),
    )


def resolve_for_draft(
    conn: "sqlite3.Connection", user_id: str, draft_id: int, *, by: str,
) -> int:
    """Close the row for a draft that has just been sent or discarded."""
    return _common.resolve_for(
        conn, user_id, SOURCE, OBJECT_TYPE, draft_id, by=by,
    )


def _draft_id(row: "NotificationRow") -> int | None:
    """The row's ``object_id`` as an integer, or None."""
    return _common.coerce_object_id(row, noun="draft", logger=logger)


def _open_href(conn: "sqlite3.Connection", draft, user_id: str) -> str | None:
    """Where Open goes: the private note about the draft's mail, else the
    room the draft was filed under, at its task's turn. None with neither."""
    from istota.notifications.resolvers.confirmation import deep_link
    from istota.rooms.private_replies import note_room_for_task

    if draft.task_id is None:
        return None
    room = note_room_for_task(conn, draft.task_id, user_id) or draft.room_token
    return deep_link(room, draft.task_id) if room else None


def naming_the_reply(
    conn: "sqlite3.Connection", row: "NotificationRow", view: "NotificationView", label: str,
) -> "NotificationView":
    """``view`` with the held reply itself, for somebody who answers for the
    account and cannot open its card (`notifications.keepers`), and a Send that
    sends this text and no later one. As it was for a draft that cannot be read."""
    from dataclasses import replace

    from istota.mail import drafts

    draft_id = _draft_id(row)
    try:
        draft = drafts.get(conn, draft_id) if draft_id is not None else None
    except drafts.DraftCorrupt:
        draft = None
    if draft is None:
        return view
    endpoint = bell_send_endpoint(draft_id, drafts.review_digest(draft))
    actions = tuple(replace(action, endpoint=endpoint) if action.id == "approve" else action
                    for action in view.actions)
    return replace(view, actions=actions, body=f"{view.body}\n\n{held_text(draft, label)}")


def bell_send_endpoint(draft_id: int, digest: str) -> str:
    """The send route a keeper's bell posts to: the draft and the text it showed."""
    return f"/chat/drafts/{int(draft_id)}/approve/{digest}"


def held_text(draft: "OutboundDraft", label: str) -> str:
    """The held reply as a plain-text reader of the mail sees it, character for character."""
    from pathlib import PurePath

    from istota.skills.email import plain_part

    text = plain_part(draft.body, content_type="html" if draft.html else "plain")
    parts = [_common.md_quote(_common.md_literal(text[:_HELD_TEXT_CHARS]))]
    if draft.attachments:
        parts.append("Attached: " + ", ".join(_common.md_literal(_flat_address(PurePath(p).name)) for p in draft.attachments))
    if len(text) > _HELD_TEXT_CHARS:
        parts.append(f"The reply is longer than this. Sign in as {label} to read all of it.")
    return "\n\n".join(part for part in parts if part)


class OutboundDraftResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.mail import drafts
        from istota.notifications.sources import NotificationAction, NotificationView

        # The statuses come from the store that writes them, never re-spelled
        # here. `resolve` returning None means "the object is gone" and
        # `list_open` feeds those ids straight to `mark_stale`, so a local
        # literal that drifted from `outbound_drafts` would close every open row
        # of this source with nothing logged anywhere.
        pending, sending = drafts.STATUS_PENDING, drafts.STATUS_SENDING

        draft_id = _draft_id(row)
        if draft_id is None:
            return None

        current = drafts.identity(conn, draft_id)
        if current is None:
            return None
        owner, status = current
        if owner != row.user_id:
            logger.error(
                "notification %s belongs to %r but names %r's draft %s",
                row.id, row.user_id, owner, draft_id,
            )
            return None
        if status not in (pending, sending):
            # sent or discarded: the decision was made somewhere else.
            return None

        # Through `identity` above and `get` only for the display text, in that
        # order: a row whose stored JSON is malformed can still be *discarded*,
        # and refusing to render it would leave the user an item with no action
        # that works. Same reasoning `outbound_drafts.discard` documents.
        title = row.title
        body = row.body
        try:
            draft = drafts.get(conn, draft_id)
        except Exception:
            logger.warning(
                "notification %s could not read draft %s for display",
                row.id, draft_id, exc_info=True,
            )
            draft = None
        in_progress = status == sending and drafts.send_in_progress(config, draft_id)
        if draft is not None:
            first = draft.to_addrs[0] if draft.to_addrs else ""
            title = (
                sending_title_for(first, in_progress=in_progress)
                if status == sending else title_for(first)
            )
            body = body_for(draft.subject, visible_recipients(
                draft.to_addrs, draft.cc_addrs, draft.bcc_addrs,
            ), from_line=draft.from_line if draft.from_addr else None, nothing_sent=status != sending)
        elif status == sending:
            # The stored text says nothing was sent and names `!drafts` verbs
            # this state refuses.
            title, body = "A held email may not have been sent", ""
            if in_progress:
                title = "A held email is being sent"

        if status == sending and in_progress:
            return NotificationView(
                title=title, body=body, severity=row.severity,
                status_note=_SENDING_NOTE,
                # A send that fails goes back to waiting for an answer, and a
                # row cleared meanwhile would not come back with it.
                dismissible=False,
            )
        if status == sending:
            return NotificationView(
                title=title, body=body, severity=row.severity,
                actions=(NotificationAction(
                    id="dismiss", label="Dismiss", kind="default", method="POST",
                    endpoint=f"/chat/drafts/{draft_id}/dismiss",
                ),),
                status_note=_INTERRUPTED_NOTE,
                # The button above also settles the draft.
                dismissible=False,
            )

        actions = [
            NotificationAction(
                id="approve", label="Send", kind="primary", method="POST",
                endpoint=f"/chat/drafts/{draft_id}/approve",
            ),
            NotificationAction(
                id="discard", label="Discard", kind="danger", method="POST",
                endpoint=f"/chat/drafts/{draft_id}/discard",
            ),
        ]
        note = None
        if draft is None:
            actions = [actions[1]]
            note = _UNREADABLE_NOTE
        else:
            href = _open_href(conn, draft, row.user_id)
            if href is not None:
                actions.append(NotificationAction(
                    id="open", label="Open", kind="default", method="LINK", href=href,
                ))
        return NotificationView(
            title=title, body=body, severity=row.severity,
            actions=tuple(actions), status_note=note, dismissible=False,
        )


RESOLVER = OutboundDraftResolver()
