"""Answering a held outbound draft away from its card: the review link and the notice.

The review page (the ``draft_review`` secret link: the signed-out route
``web/src/routes/(public)/secret``, served at the link's own address, over
``/istota/public/api/draft-review`` in `webui/app.py`) shows a draft and posts back the digest of what it showed. The
POST sends or discards only when the draft still digests the same, so an edit
between the page load and the press refuses rather than sending text the user
never read. For an HTML draft the page also lists every address the HTML loads
or links to (`linked_urls`), since its readable text drops an image or a link
with no text, which is where a beacon planted in a stranger's mail would sit.

The hold notice (`record_notice`, written by `scheduler._write_draft_notices`
after a task's answer is delivered) is the daemon's own message in a private
Talk room or the user's WhatsApp chat: what the task held, and one review link
per draft. Its row is a ``draft_review`` private reply, keyed
``private-draft_review:<task id>:<draft id>`` for one draft and
``private-draft_review:<task id>:multi`` for several. The body carries live
links, so nothing here logs or returns a token, and the reference keeps the
row out of history, quote snapshots and push previews. Every notice, note and
ack here is a `draft.*` registry template rendered in the user's language
(`i18n.render`), with recipients, subject, link and time filled in by code.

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

Answering by reply: a notice is an open offer (`open_offer`) while it is the
room's newest row, it reached the member (a stamped Talk post, or a WhatsApp
send the provider took), it names one draft that is still pending, and its
link is live; on Talk nothing but a system event may follow it in the
conversation either. The reply itself is read by `rooms.offers`, the one
classifier for every answerable offer, which also decides when a draft's
offer and a parked question are one ambiguity case. The surfaces call these;
nothing here sends or discards.
"""

from __future__ import annotations

import functools
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser

from istota import db
from istota.i18n.languages import language_for
from istota.mail.drafts import review_digest  # noqa: F401 - re-exported; the page imports it here

logger = logging.getLogger(__name__)

#: How many addresses `linked_urls` returns, and how much of each it keeps.
LINKED_URLS_MAX = 100
LINKED_URL_CHARS = 2048
#: What an address is to the reader: fetched by the mail client when the mail
#: is opened, opened only when clicked, or where a form in the mail is sent.
URL_LOADED, URL_LINK, URL_FORM = "loaded", "link", "form"
# Attributes whose value is one address, by what a mail client does with it.
# `href` is a click everywhere but on `<link>`, which is fetched.
_LOADED_ATTRIBUTES = frozenset({"src", "poster", "background", "data", "lowsrc", "dynsrc"})
_LINK_ATTRIBUTES = frozenset({"href", "xlink:href", "cite", "longdesc", "ping"})
# Tags whose `href` is fetched rather than clicked: `<link>`, and SVG's image
# references (HTMLParser lowercases `feImage`).
_LOADED_HREF_TAGS = frozenset({"link", "image", "use", "feimage"})
_KIND_ORDER = {"loaded": 0, "form": 1, "link": 2}
_FORM_ATTRIBUTES = frozenset({"action", "formaction"})
_CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)\s]*))\s*\)""", re.I)
_CSS_IMPORT = re.compile(r"""@import\s+(?:"([^"]*)"|'([^']*)')""", re.I)
_REFRESH_URL = re.compile(r"url\s*=\s*['\"]?([^'\"\s;]+)", re.I)


class _UrlCollector(HTMLParser):
    """Every address in an HTML document, in order, as written, with its kind.

    Not `briefings/sources/_html.html_to_markdown`'s link pass, which drops a
    link with no text, a non-http address and anything that looks like an
    unsubscribe: exactly what this list exists to show.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[tuple[str, str]] = []
        # CSS can spell `url(` with escapes (`\75 rl(`) the pattern below does
        # not decode, so a backslash in CSS means the list may miss an address.
        self.css_escaped = False
        self._in_style = False

    def handle_starttag(self, tag, attrs):
        refresh = tag == "meta" and any(
            name == "http-equiv" and (value or "").strip().lower() == "refresh" for name, value in attrs)
        for name, value in attrs:
            if value is None:
                continue
            if name in ("href", "xlink:href") and tag in _LOADED_HREF_TAGS:
                self.found.append((value, URL_LOADED))
            elif name in _LOADED_ATTRIBUTES:
                self.found.append((value, URL_LOADED))
            elif name in _LINK_ATTRIBUTES:
                self.found.append((value, URL_LINK))
            elif name in _FORM_ATTRIBUTES:
                self.found.append((value, URL_FORM))
            elif name in ("srcset", "imagesrcset"):
                for candidate in value.split(","):
                    self.found.extend((url, URL_LOADED) for url in candidate.split()[:1])
            elif name == "style":
                self._css(value)
            elif name == "content" and refresh:
                # The client goes there by itself on opening the mail.
                self.found.extend((url, URL_LOADED) for url in _REFRESH_URL.findall(value))
        if tag == "style":
            self._in_style = True

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag == "style":
            self._in_style = False

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False

    def handle_data(self, data):
        if self._in_style:
            self._css(data)

    def _css(self, text: str) -> None:
        if "\\" in text:
            self.css_escaped = True
        for pattern in (_CSS_URL, _CSS_IMPORT):
            for groups in pattern.findall(text):
                self.found.append((next((g for g in groups if g), ""), URL_LOADED))


def scan_linked_urls(html: str, *, limit: int = LINKED_URLS_MAX) -> tuple[list[dict[str, str]], bool]:
    """Every address an HTML mail loads or links to, and whether the list is complete.

    Attributes (``src``, ``srcset``, ``poster``, ``background`` and the rest
    of `_LOADED_ATTRIBUTES`, ``href`` on ``<link>`` and SVG's ``<image>``,
    ``<use>`` and ``<feImage>`` as loaded, a form's ``action``), a meta
    refresh, and ``url()`` and ``@import`` in a ``style`` attribute or a
    ``<style>`` block. Each entry is ``{"url", "kind"}``, ``kind`` being
    `URL_LOADED`, `URL_FORM` or `URL_LINK`. An address found as several kinds
    is listed once, as loaded if it is ever loaded, since a load is what can
    tell the sender the mail was opened. A value that is only a ``#fragment``
    is left out, and so are ``data:`` and ``cid:``, which are inside the mail
    rather than somewhere it reaches. Each address is kept as written, cut at
    `LINKED_URL_CHARS`.

    The list is ordered loaded, then form, then link, document order within
    each, and cut at ``limit`` only after that, so links placed ahead of an
    image cannot push the image off the list. It is incomplete when the cut
    dropped anything, the HTML could not be read to the end, or the CSS holds
    an escape the ``url(`` pattern does not decode.
    """
    collector = _UrlCollector()
    complete = True
    try:
        collector.feed(html)
        collector.close()
    except Exception:
        # What was read before the failure is still listed.
        logger.warning("linked_urls: the HTML could not be read to the end")
        complete = False
    if collector.css_escaped:
        complete = False
    found: dict[str, str] = {}
    for raw, kind in collector.found:
        url = raw.strip()
        lowered = url.lower()
        if not url or url.startswith("#") or lowered.startswith(("data:", "cid:")):
            continue
        url = url[:LINKED_URL_CHARS]
        if url in found:
            if kind == URL_LOADED:
                found[url] = URL_LOADED
            continue
        found[url] = kind
    ordered = sorted(found.items(), key=lambda item: _KIND_ORDER[item[1]])
    if len(ordered) > limit:
        complete = False
    return [{"url": url, "kind": kind} for url, kind in ordered[:limit]], complete


def linked_urls(html: str, *, limit: int = LINKED_URLS_MAX) -> list[dict[str, str]]:
    """`scan_linked_urls`'s list alone."""
    return scan_linked_urls(html, limit=limit)[0]


#: How much of a subject a notice line shows.
NOTICE_SUBJECT_CHARS = 120
#: The reference part of a multi-draft notice, which no reply answers.
MULTI_REFERENCE = "multi"
#: The last field of a link-only note's reference, which no reply answers.
LINK_REFERENCE = "link"
#: Who queued a link note: the stale-draft nag or the email task's hold alert.
LINK_ORIGINS = ("nag", "alert")


def _renderer(conn, language: str):
    """``(template_id, **values) -> str`` in ``language``, reading through ``conn``.

    English reads nothing, so ``conn`` may be None for it. Rendering never
    writes: the notices are rendered inside the caller's write transaction.
    """
    from istota.i18n import render

    return functools.partial(render.render, conn, language)


def _recipients(draft, r) -> str:
    from istota.commands import _visible_recipients

    return _visible_recipients(draft, t=r)


def _subject(draft, r) -> str:
    from istota.confirmations import flatten

    return flatten(draft.subject or "")[:NOTICE_SUBJECT_CHARS] or r("draft.subject.none")


def _from_note(draft, r) -> str:
    """A line with the name and address a bot-box draft leaves from when that is
    not the bot's own; nothing for any other draft."""
    from istota.mail.drafts import flat_from_line

    return "\n" + r("draft.notice.from", address=flat_from_line(draft.from_line)) if draft.from_addr else ""


def single_notice_body(draft, link: str, until: str, *, conn=None, language: str = "en") -> str:
    """The notice for a task that held one draft, which a reply can answer."""
    r = _renderer(conn, language)
    return r("draft.notice.single", recipients=_recipients(draft, r),
             subject=_subject(draft, r), link=link, until=until) + _from_note(draft, r)


def multi_notice_body(linked: list[tuple[object, str]], until: str, *, conn=None,
                      language: str = "en") -> str:
    """The notice for a task that held several drafts: a link each, no reply path."""
    r = _renderer(conn, language)
    lines = [r("draft.notice.multi_header", count=len(linked))]
    for draft, link in linked:
        lines.append(r("draft.notice.multi_line", id=draft.id, recipients=_recipients(draft, r),
                       subject=_subject(draft, r), link=link) + _from_note(draft, r))
    lines.append(r("draft.notice.multi_footer", until=until))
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
    from istota.webui import secret_links

    if not config.email.draft_links:
        return None
    return secret_links.link_origin(config)


def _issue_link(conn, config, draft, *, task_id: int, room_token: str, base_url: str,
                language: str):
    """Issue one `draft_review` link for ``draft`` under a savepoint, and
    return ``(url, expires, link id)``, or None with a WARNING when it cannot
    be issued. The token is in the URL alone and goes into no log line; the
    URL carries ``language`` as its hint (`secret_links.address`)."""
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
    return (secret_links.address(base_url, token, language), secret_links.expiry(link.expires_at),
            link.id)


def record_notice(conn, config, task, *, base_url: str):
    """Write the hold notice for ``task``'s pending drafts, inside the caller's
    write transaction, and return ``(delivery, body, link ids)`` for
    `send_private`, or None when no notice is due. A push that reaches nobody
    hands the link ids to `revoke_links`.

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
    link_ids: list[int] = []
    earliest = None
    language = language_for(conn, config, task.user_id)
    for draft in held:
        issued = _issue_link(conn, config, draft, task_id=task.id,
                             room_token=dest.room_token, base_url=base_url, language=language)
        if issued is None:
            continue
        url, expires, link_id = issued
        linked.append((draft, url))
        link_ids.append(link_id)
        earliest = expires if earliest is None or expires < earliest else earliest
    if not linked:
        return None
    until = secret_links.local_clock(config, task.user_id, earliest, language=language)
    if len(held) == 1:
        body = single_notice_body(linked[0][0], linked[0][1], until, conn=conn, language=language)
    else:
        body = multi_notice_body(linked, until, conn=conn, language=language)
    delivery = private_replies.deliver_private(
        conn, config, user_id=task.user_id, about_token=dest.room_token,
        kind="draft_review", reference=reference, body=body,
    )
    if delivery.message_id is None:
        # The room stopped qualifying between the check and the write; the
        # links issued above die unused with the transaction's rollback.
        raise LookupError("the room no longer takes a held mail notice")
    return delivery, body, tuple(link_ids)


def link_only_body(draft, link: str, until: str, *, conn=None, language: str = "en") -> str:
    """A link note posted away from the draft's room, which no reply answers."""
    r = _renderer(conn, language)
    return r("draft.notice.link_only", recipients=_recipients(draft, r),
             subject=_subject(draft, r), link=link, until=until) + _from_note(draft, r)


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
    #: The link issued for this note, revoked when its push reaches nobody.
    link_ids: tuple = ()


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
    language = language_for(conn, config, draft.user_id)
    issued = _issue_link(conn, config, draft, task_id=draft.task_id,
                         room_token=dest.room_token, base_url=base_url, language=language)
    if issued is None:
        return None
    url, expires, link_id = issued
    until = secret_links.local_clock(config, draft.user_id, expires, language=language)
    if answerable:
        body = single_notice_body(draft, url, until, conn=conn, language=language)
    else:
        body = link_only_body(draft, url, until, conn=conn, language=language)
    delivery = private_replies.deliver_private(
        conn, config, user_id=draft.user_id, about_token=dest.room_token,
        kind="draft_review", reference=reference, body=body,
    )
    if delivery.message_id is None:
        raise LookupError("the room no longer takes a review link")
    return LinkNote(dest.surface, delivery, body, (link_id,))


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
        pushed = False
    if not pushed:
        revoke_links(config, note.link_ids)
        return None
    return note.surface


def revoke_links(config, link_ids) -> None:
    """Spend ``link_ids`` ``failed``: the note carrying them reached nobody, so
    no live link is left behind a notice nobody saw. Never raises; a failure
    is a WARNING with its type, and the link expires on its own."""
    from istota.webui import secret_links

    if not link_ids:
        return
    try:
        with db.get_db(config.db_path) as conn:
            for link_id in link_ids:
                secret_links.spend(conn, link_id, "failed")
    except Exception as exc:
        logger.warning("Could not revoke an undelivered review link (%s)", type(exc).__name__)


# ---------------------------------------------------------------------------
# Answering by reply
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Offer:
    """A single-draft notice a reply may still answer."""

    draft_id: int
    #: The notice's `messages.id`; it must still be the room's newest row.
    notice_message_id: int
    #: When the notice's link, and so the offer, expires (aware, UTC).
    expires_at: datetime


def offer_draft_id(delivery_reference: object) -> int | None:
    """The draft a notice's reference offers for a reply, or None.

    The last ``:`` field decides: a draft id is a single offer, which a reply
    may answer; ``multi`` and ``link`` are not. The fields before it name the
    task and, for a nag's or an alert's note, the origin, and say nothing
    about whether the note is answerable.
    """
    from istota.rooms import private_replies

    prefix = private_replies.DRAFT_REVIEW_REFERENCE_PREFIX
    if not isinstance(delivery_reference, str) or not delivery_reference.startswith(prefix):
        return None
    head, sep, last = delivery_reference[len(prefix):].rpartition(":")
    if not sep or not head or not last.isascii() or not last.isdigit():
        return None
    draft_id = int(last)
    return draft_id if draft_id > 0 else None


#: The room's newest row, whatever its role: the offer is open only while that
#: row is the notice. One read down idx_messages_room.
_NEWEST_ROW_SQL = (
    "SELECT id, role, delivery_reference FROM messages WHERE room_token = ? "
    "ORDER BY id DESC LIMIT 1"
)


def _notice_talk_id(conn, notice_id: int) -> int | None:
    """The Talk id `send_private` stamped on a notice it posted, or None."""
    raw = db.get_message_external_id(conn, notice_id, "talk")
    return int(raw) if raw is not None and raw.isascii() and raw.isdigit() else None


def _whatsapp_reached(conn, notice_id: int, reference: str) -> bool:
    """Whether the notice's WhatsApp send is in the ledger as one the provider took."""
    from istota.rooms import private_replies
    from istota.transport.whatsapp._types import REACHED_META

    row = conn.execute(
        "SELECT status FROM sent_whatsapp WHERE logical_key = ?",
        (private_replies.ledger_key(notice_id, reference),),
    ).fetchone()
    return row is not None and row["status"] in REACHED_META


def talk_moved_on(conn, room: str, notice_talk_id: int, reply_talk_id: int | None) -> bool:
    """Whether anything but a system event was posted in the room's Talk
    conversation after the notice, other than the reply being decided.

    The poll caches every Talk message it reads (`db.upsert_talk_messages`),
    a ``!command`` and every bot post included, though neither becomes a
    `messages` row.
    """
    refs = [row["surface_ref"] for row in conn.execute(
        "SELECT surface_ref FROM room_bindings WHERE room_token = ? AND surface = 'talk'",
        (room,),
    )]
    for ref in refs:
        if conn.execute(
            "SELECT 1 FROM talk_messages WHERE conversation_token = ? AND message_id > ? "
            "AND message_id != ? AND message_type != 'system' LIMIT 1",
            (ref, notice_talk_id, reply_talk_id if reply_talk_id is not None else -1),
        ).fetchone() is not None:
            return True
    return False


def open_offer(conn, *, user_id: str, room_token: str,
               reply_talk_id: int | None = None) -> Offer | None:
    """The single, open offer in ``room_token`` for ``user_id``, or None.

    Open only while the room's newest row is a single-draft notice, so any
    later row closes it whatever its role: an answer, a cron result, a
    mirrored notification, a command reply, a newer notice of any kind. The
    reply being decided is not stored yet, so it does not close the offer it
    answers. The notice's own push writes no second row: Talk stamps the
    notice's own row, WhatsApp writes its ledger.

    The notice must have reached the member: a Talk post `send_private`
    stamped, or a WhatsApp send the ledger records as taken by the provider. A
    Talk notice is closed too by any non-system post in the conversation after
    it (`talk_moved_on`), and a Talk reply whose own id ``reply_talk_id`` is
    not above the notice's was typed before the notice was posted.

    Its draft must be ``user_id``'s and still pending, and its link into this
    room live. A database error or an unreadable draft is a WARNING with its
    type and no offer, so a draft answer is never the reason a message is lost.
    """
    from istota.mail import drafts
    from istota.rooms import private_replies
    from istota.webui import secret_links

    try:
        room = private_replies.canonical_token(conn, room_token)
        if room is None:
            return None
        notice = conn.execute(_NEWEST_ROW_SQL, (room,)).fetchone()
        if notice is None or notice["role"] != "system":
            return None
        reference = notice["delivery_reference"]
        draft_id = offer_draft_id(reference)
        if draft_id is None:
            return None
        talk_id = _notice_talk_id(conn, notice["id"])
        if talk_id is not None:
            if reply_talk_id is not None and reply_talk_id <= talk_id:
                return None
            if talk_moved_on(conn, room, talk_id, reply_talk_id):
                return None
        elif not _whatsapp_reached(conn, notice["id"], reference):
            return None
        draft = drafts.get(conn, draft_id)
        if draft is None or draft.user_id != user_id or draft.status != drafts.STATUS_PENDING:
            return None
        link = secret_links.live_draft_review(
            conn, user_id=user_id, draft_id=draft_id, room_token=room)
        if link is None:
            return None
    except (sqlite3.Error, drafts.DraftError) as exc:
        logger.warning("Held mail offer lookup failed (%s); no offer", type(exc).__name__)
        return None
    return Offer(draft_id, notice["id"], secret_links.expiry(link.expires_at))


def offer_for_reply(conn, *, user_id: str, room_ref: str, surface: str,
                    reply_ref: int | None = None) -> Offer | None:
    """The open offer a reply from ``user_id`` in ``room_ref`` may answer, or None.

    `open_offer`, in a room that still takes a notice on ``surface``: a
    private Talk room for ``talk``, the user's own chat for ``whatsapp``. A
    room shared since the notice answers nothing. ``reply_ref`` is the reply's
    Talk message id. Read only; both a surface's pre-pass and its re-check in
    the transaction ask this.
    """
    from istota.rooms import private_replies

    try:
        dest = private_replies.draft_review_destination(conn, room_ref, user_id)
    except sqlite3.Error as exc:
        logger.warning("Held mail offer lookup failed (%s); no offer", type(exc).__name__)
        return None
    if dest is None or dest.surface != surface:
        return None
    if surface == "talk" and reply_ref is None:
        return None
    return open_offer(conn, user_id=user_id, room_token=dest.room_token,
                      reply_talk_id=reply_ref if surface == "talk" else None)


def discard_ack(draft, *, conn=None, language: str = "en") -> str:
    """The acknowledgement for a draft discarded by reply."""
    r = _renderer(conn, language)
    return r("draft.ack.discarded", id=draft.id, recipients=_recipients(draft, r))


def not_waiting_ack(draft, *, conn=None, language: str = "en") -> str:
    """The answer to a reply whose draft was sent or discarded meanwhile."""
    return _renderer(conn, language)("draft.ack.not_waiting", id=draft.id)
