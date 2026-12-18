"""Answering a held outbound draft away from its card: the review link and the notice.

The review page (`webui/app.py`, the ``draft_review`` secret link) shows a
draft and posts back the digest of what it showed. The POST sends or discards
only when the draft still digests the same, so an edit between the page load
and the press refuses rather than sending text the user never read.

The hold notice (`record_notice`, written by `scheduler._write_draft_notices`
after a task's answer is delivered) is the daemon's own message in a private
Talk room or the user's WhatsApp chat: what the task held, and one review link
per draft. Its row is a ``draft_review`` private reply, keyed
``private-draft_review:<task id>:<draft id>`` for one draft and
``private-draft_review:<task id>:multi`` for several. The body carries live
links, so nothing here logs or returns a token, and the reference keeps the
row out of history, quote snapshots and push previews.
"""

from __future__ import annotations

import json
import logging

from istota.relay.requests import text_hash

logger = logging.getLogger(__name__)

#: How much of a subject a notice line shows.
NOTICE_SUBJECT_CHARS = 120
#: The reference part of a multi-draft notice, which no reply answers.
MULTI_REFERENCE = "multi"


def review_digest(draft) -> str:
    """The digest of what the review page shows for ``draft``, and what release sends.

    Every field that decides the mail is in it, Bcc and the account included,
    so the page's GET and its POST compare the same thing.
    """
    shown = {
        "to": list(draft.to_addrs),
        "cc": list(draft.cc_addrs),
        "bcc": list(draft.bcc_addrs),
        "subject": draft.subject,
        "body": draft.body,
        "html": bool(draft.html),
        "attachments": list(draft.attachments),
        "account_id": draft.account_id,
    }
    return text_hash(json.dumps(shown, sort_keys=True, ensure_ascii=True, separators=(",", ":")))


def _recipients(draft) -> str:
    from istota.commands import _visible_recipients

    return _visible_recipients(draft)


def _subject(draft) -> str:
    from istota.confirmations import flatten

    return flatten(draft.subject or "")[:NOTICE_SUBJECT_CHARS] or "(no subject)"


def single_notice_body(draft, link: str, until: str) -> str:
    """The notice for a task that held one draft, which a reply can answer."""
    return (
        f'Held for your approval: email to {_recipients(draft)}, "{_subject(draft)}". '
        f"Reply here to send or discard it, or review it first: {link} "
        f"(works once, until {until})."
    )


def multi_notice_body(linked: list[tuple[object, str]], until: str) -> str:
    """The notice for a task that held several drafts: a link each, no reply path."""
    lines = [f"{len(linked)} emails are held for your approval. "
             "Review each one to send or discard it:"]
    for draft, link in linked:
        lines.append(f'#{draft.id} to {_recipients(draft)}, "{_subject(draft)}": {link}')
    lines.append(f"Links work once, until {until}.")
    return "\n".join(lines)


def notice_reference(task_id: int, drafts: list) -> str:
    """The reference part `deliver_private` keys the notice row on."""
    if len(drafts) == 1:
        return f"{task_id}:{drafts[0].id}"
    return f"{task_id}:{MULTI_REFERENCE}"


def has_pending_for_task(conn, user_id: str, task_id: int) -> bool:
    """Whether ``task_id`` left a pending draft: the cheap read before a write lock."""
    return conn.execute(
        "SELECT 1 FROM outbound_drafts WHERE user_id = ? AND status = 'pending' "
        "AND task_id = ? LIMIT 1",
        (user_id, task_id),
    ).fetchone() is not None


def _task_room(conn, task) -> str | None:
    """The room a task's drafts were stamped with, derived as the hold derived it."""
    from istota.transport import routing

    origin = routing.origin_descriptor(task, conn)
    if not origin or not origin.startswith("room:"):
        return None
    return origin[len("room:"):] or None


def record_notice(conn, config, task, *, base_url: str):
    """Write the hold notice for ``task``'s pending drafts, inside the caller's
    write transaction, and return ``(delivery, body)`` for `send_private`, or
    None when no notice is due.

    None when the task held nothing in its room, the room is not a private
    Talk room or the user's WhatsApp chat, the notice was already written (a
    re-run of the step would otherwise issue links the posted row never
    carries), or no link could be issued. A link that cannot be issued leaves
    its draft out of the notice, with a WARNING; the hold and its bell row
    stand. ``base_url`` is the deployment's external origin.
    """
    from istota.mail import drafts as drafts_mod
    from istota.rooms import private_replies
    from istota.webui import secret_links

    room = _task_room(conn, task)
    if room is None:
        return None
    held = [d for d in drafts_mod.pending_for_room(conn, room) if d.task_id == task.id]
    if not held:
        return None
    dest = private_replies.draft_review_destination(conn, room, task.user_id)
    if dest is None:
        return None
    reference = notice_reference(task.id, held)
    delivery_reference = f"{private_replies.DRAFT_REVIEW_REFERENCE_PREFIX}{reference}"
    if conn.execute("SELECT 1 FROM messages WHERE delivery_reference = ?",
                    (delivery_reference,)).fetchone():
        return None
    ttl = config.email.draft_link_ttl_seconds
    linked: list[tuple[object, str]] = []
    earliest = None
    for draft in held:
        conn.execute("SAVEPOINT draft_review_link")
        try:
            token, link = secret_links.issue(
                conn, user_id=task.user_id, intent="draft_review",
                params={"draft_id": draft.id}, task_id=task.id,
                room_token=dest.room_token, ttl_seconds=ttl,
            )
        except Exception as exc:
            conn.execute("ROLLBACK TO draft_review_link")
            conn.execute("RELEASE draft_review_link")
            logger.warning("Task %d: no review link for draft %d (%s)",
                           task.id, draft.id, type(exc).__name__)
            continue
        conn.execute("RELEASE draft_review_link")
        linked.append((draft, f"{base_url}/istota/secret?token={token}"))
        expires = secret_links.expiry(link.expires_at)
        earliest = expires if earliest is None or expires < earliest else earliest
    if not linked:
        return None
    until = secret_links.local_clock(config, task.user_id, earliest)
    if len(held) == 1:
        body = single_notice_body(linked[0][0], linked[0][1], until)
    else:
        body = multi_notice_body(linked, until)
    delivery = private_replies.deliver_private(
        conn, config, user_id=task.user_id, about_token=dest.room_token,
        kind="draft_review", reference=reference, body=body,
    )
    if delivery.message_id is None:
        # The room stopped qualifying between the check and the write; the
        # links issued above die unused with the transaction's rollback.
        raise LookupError("the room no longer takes a held mail notice")
    return delivery, body
