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

The stale-draft nag and the email task's hold alert each queue a fresh link as
a note of their own (`post_link_note`), never inside the notification body,
which is copied into the bell, its mirrors and ntfy. A draft held in a private
Talk room or the WhatsApp chat gets a new single offer there from the nag (the
task's own notice already covers it at hold time), keyed
``<task id>-<origin>:<draft id>``; any other draft gets a link-only note on the
user's alert route when that route is exactly one such room, keyed
``<task id>-<origin>-<draft id>:link``, which no reply answers. The origin and
the draft id in the first field keep the key unique, since a reference names
one row across the whole table. The last field says what kind of note it is:
a draft id, ``multi`` or ``link``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from istota import db
from istota.relay.requests import text_hash

logger = logging.getLogger(__name__)

#: How much of a subject a notice line shows.
NOTICE_SUBJECT_CHARS = 120
#: The reference part of a multi-draft notice, which no reply answers.
MULTI_REFERENCE = "multi"
#: The last field of a link-only note's reference, which no reply answers.
LINK_REFERENCE = "link"
#: Who queued a link note: the stale-draft nag or the email task's hold alert.
LINK_ORIGINS = ("nag", "alert")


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


def review_base_url(config) -> str | None:
    """The origin a review link points at, or None when no link may be issued:
    `[email] draft_links` off, the web UI off, or no external origin."""
    from istota.webui.origin import external_origin

    if not config.email.draft_links or not config.web.enabled:
        return None
    try:
        host, scheme = external_origin(config)
    except ValueError:
        return None
    return f"{scheme}://{host}"


def _issue_link(conn, config, draft, *, task_id: int, room_token: str, base_url: str):
    """Issue one `draft_review` link for ``draft`` under a savepoint, and
    return ``(url, expires)``, or None with a WARNING when it cannot be issued.
    The token is in the URL alone and goes into no log line."""
    from istota.webui import secret_links

    conn.execute("SAVEPOINT draft_review_link")
    try:
        token, link = secret_links.issue(
            conn, user_id=draft.user_id, intent="draft_review",
            params={"draft_id": draft.id}, task_id=task_id,
            room_token=room_token, ttl_seconds=config.email.draft_link_ttl_seconds,
        )
    except Exception as exc:
        conn.execute("ROLLBACK TO draft_review_link")
        conn.execute("RELEASE draft_review_link")
        logger.warning("Task %d: no review link for draft %d (%s)",
                       task_id, draft.id, type(exc).__name__)
        return None
    conn.execute("RELEASE draft_review_link")
    return f"{base_url}/istota/secret?token={token}", secret_links.expiry(link.expires_at)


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
    linked: list[tuple[object, str]] = []
    earliest = None
    for draft in held:
        issued = _issue_link(conn, config, draft, task_id=task.id,
                             room_token=dest.room_token, base_url=base_url)
        if issued is None:
            continue
        url, expires = issued
        linked.append((draft, url))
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


def link_only_body(draft, link: str, until: str) -> str:
    """A link note posted away from the draft's room, which no reply answers."""
    return (
        f'Held for your approval: email to {_recipients(draft)}, "{_subject(draft)}". '
        f"Review it to send or discard it: {link} (works once, until {until})."
    )


def link_note_reference(draft, *, origin: str, answerable: bool) -> str:
    """The reference part of a nag's or a hold alert's link note.

    ``answerable`` is a new single offer in the draft's own room, ending in its
    draft id; otherwise the note is link-only and ends in ``link``. The first
    field names the task and the origin, and for a link-only note the draft
    too, so each draft's note from each origin has a key of its own.
    """
    if origin not in LINK_ORIGINS:
        raise ValueError(f"unknown link note origin: {origin!r}")
    if answerable:
        return f"{draft.task_id}-{origin}:{draft.id}"
    return f"{draft.task_id}-{origin}-{draft.id}:{LINK_REFERENCE}"


def alert_route_destination(conn, config, user_id: str):
    """The user's alert route as a room a link note may be posted in, or None.

    Only a route that resolves to exactly one destination, and that one the
    user's own WhatsApp chat or a private Talk room
    (`private_replies.draft_review_destination`). Ntfy, email, SMS, web, a
    shared room or several destinations get no link.
    """
    from istota.notifications.delivery import resolve_conversation_token, resolve_destinations
    from istota.rooms import private_replies
    from istota.transport.routing import private_phone_room

    dests = resolve_destinations(config, user_id, "alert")
    if len(dests) != 1:
        return None
    dest = dests[0]
    if dest.surface == "whatsapp":
        token = private_phone_room(conn, "whatsapp", user_id)
    elif dest.surface == "talk":
        # The same ladder `_dispatch` takes for a bare `talk` leg.
        ref = dest.channel or resolve_conversation_token(config, user_id, conn)
        token = (db._canonical_room_token(conn, ref, surface="talk", cross_surface=False)
                 if ref else None)
    else:
        return None
    return private_replies.draft_review_destination(conn, token, user_id)


@dataclass(frozen=True)
class LinkNote:
    """A nag's or a hold alert's link note, for `send_private` after commit."""

    #: ``talk`` or ``whatsapp``: where the link is.
    surface: str
    #: None when the note was already written by an earlier run.
    delivery: object = None
    body: str | None = None


def record_link_note(conn, config, draft, *, origin: str, base_url: str) -> LinkNote | None:
    """Write a fresh review link for ``draft`` as its own note, inside the
    caller's write transaction, or return None when none is due.

    The draft's own room when it is a private Talk room or the WhatsApp chat,
    as a new single offer (the nag only: for a hold alert the task's own
    notice covers that room); else the alert route, as a link-only note
    (`alert_route_destination`). None for a draft that is no longer pending,
    has no task (a link needs one), or has nowhere safe to go, and when the
    link cannot be issued. A note already written keeps its link: the result
    names its surface and carries nothing to send.
    """
    from istota.rooms import private_replies
    from istota.webui import secret_links

    if draft.status != "pending" or draft.task_id is None:
        return None
    dest = None
    if draft.room_token:
        dest = private_replies.draft_review_destination(conn, draft.room_token, draft.user_id)
    answerable = dest is not None
    if answerable and origin == "alert":
        # The held reply is in its task's own room, where the task's notice
        # (`scheduler._write_draft_notices`) posts the offer after the answer;
        # a second link here would be superseded by that one.
        return None
    if dest is None:
        dest = alert_route_destination(conn, config, draft.user_id)
    if dest is None:
        return None
    reference = link_note_reference(draft, origin=origin, answerable=answerable)
    if conn.execute("SELECT 1 FROM messages WHERE delivery_reference = ?",
                    (f"{private_replies.DRAFT_REVIEW_REFERENCE_PREFIX}{reference}",)).fetchone():
        return LinkNote(dest.surface)
    issued = _issue_link(conn, config, draft, task_id=draft.task_id,
                         room_token=dest.room_token, base_url=base_url)
    if issued is None:
        return None
    url, expires = issued
    until = secret_links.local_clock(config, draft.user_id, expires)
    if answerable:
        body = single_notice_body(draft, url, until)
    else:
        body = link_only_body(draft, url, until)
    delivery = private_replies.deliver_private(
        conn, config, user_id=draft.user_id, about_token=dest.room_token,
        kind="draft_review", reference=reference, body=body,
    )
    if delivery.message_id is None:
        raise LookupError("the room no longer takes a review link")
    return LinkNote(dest.surface, delivery, body)


def post_link_note(config, draft_id: int, *, origin: str) -> str | None:
    """Queue a fresh review link for ``draft_id`` as its own note, and return
    the surface it went to (``talk`` or ``whatsapp``), or None.

    Its own transaction, then the push, outside it. None too when the push
    reached nobody, so a caller never says a link was sent that was not; a
    note an earlier run wrote answers its surface. Never raises: a failure is
    a WARNING naming the exception type, and the hold, its bell row and the
    caller's notification stand. Nothing here logs a link.
    """
    from istota.async_runtime import run_coro
    from istota.mail import drafts
    from istota.rooms import private_replies

    base_url = review_base_url(config)
    if base_url is None:
        return None
    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            draft = drafts.get(conn, draft_id)
            note = None
            if draft is not None:
                note = record_link_note(conn, config, draft, origin=origin, base_url=base_url)
    except Exception as exc:
        logger.warning("Draft %d: could not write the review link note (%s)",
                       draft_id, type(exc).__name__)
        return None
    if note is None:
        return None
    if note.delivery is None:
        return note.surface
    try:
        pushed = run_coro(private_replies.send_private(config, note.delivery, body=note.body))
    except Exception as exc:
        logger.warning("Draft %d: could not send the review link note (%s)",
                       draft_id, type(exc).__name__)
        return None
    return note.surface if pushed else None
