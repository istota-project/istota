"""The store for outbound emails the approval gate held.

A held draft is a durable artifact, not a deferred file. Deferred files are
unlinked on drain, carry no identity the web UI can address, and cannot survive
an edit-and-resend cycle — all three are things a draft has to do.

The row is **self-sufficient by design**. A reply's threading headers come from
a message fetched over IMAP at compose time, so re-fetching them at release
would be a second network round trip that can fail or come back different. The
recipients, subject, body and threading headers are snapshotted when the draft
is held, and :func:`release` sends from the row.

What the user approves is exactly what they read. Nothing re-enters the model on
approval — :func:`release` builds the message from stored bytes and sends it.
That is the whole reason the artifact is held rather than the task: re-running
the model on approval would let it decide again, and send something other than
what was shown.

Plain functions over a ``sqlite3.Connection``, matching :mod:`istota.db` — with
one deliberate exception. :func:`release` takes a ``Config`` and opens its own
connection instead of accepting the caller's, because it has to commit a claim
*before* it talks to SMTP and cannot do that inside a transaction it does not
own. See its docstring.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
from dataclasses import dataclass, replace
from email.utils import getaddresses
from pathlib import Path
from typing import TYPE_CHECKING

from istota.lib.file_lock import exclusive_lock
from istota.sandbox.host_paths import path_under_roots

if TYPE_CHECKING:
    from istota.config import Config
    from istota.mail.send import Sender

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_SENDING = "sending"
STATUS_SENT = "sent"
STATUS_DISCARDED = "discarded"
# A `sending` row the user closed after its process died. Not `discarded`: that
# says nothing was sent, and nobody knows whether this one was.
STATUS_DISMISSED = "dismissed"

GMAIL_BACKEND = "gmail_api"
ACCOUNT_BACKENDS = (None, GMAIL_BACKEND)


class DraftError(Exception):
    """Base for draft-store refusals."""


class DraftNotFound(DraftError):
    pass


class DraftNotPending(DraftError):
    """The draft is not in a state that can be edited, discarded or released.

    Raised for a row that is already sent or discarded, and for one another
    caller has claimed and is mid-send.
    """


class DraftSentButUnrecorded(DraftError):
    """The mail went out and the bookkeeping after it did not.

    Its own class because it is the one failure a caller must **not** describe
    as "still waiting, try again". The finalize step runs after an irreversible
    external act, so a lock, a full disk or a schema fault there leaves the
    recipient holding the message while the row still reads `sending`. Reported
    as an ordinary send failure it invites a retry that would either be refused
    (the row is not pending) or, worse on some future code path, send twice.

    ``message_id`` is the id of the message that really did go out, so the
    caller can name it.
    """

    def __init__(self, message_id: str, cause: BaseException):
        super().__init__(
            f"the message was sent ({message_id}) but recording it failed: "
            f"{cause}"
        )
        self.message_id = message_id
        self.cause = cause


class DraftChanged(DraftError):
    """The draft no longer digests as the caller showed it (`release(expect_digest=)`).

    Nothing was claimed and nothing was sent; the draft stays pending.
    """


class DraftBusy(DraftError):
    """The send could not start this time. The draft is pending again, and
    trying again can work."""


class DraftCorrupt(DraftError):
    """A stored JSON column does not hold what it must.

    Loud rather than lenient: degrading a malformed recipient column to an
    empty list means sending to a *different* set than the row nominally holds,
    and then marking it sent.
    """


def named_address(address: str, name: str | None) -> str:
    """A From line for a person to read: ``Name <address>``, on one line."""
    name = " ".join((name or "").split())
    return f"{name} <{address}>" if name else address


def flat_from_line(from_line: str) -> str:
    """A draft's ``from_line`` for a notice a surface renders as markdown: no
    markup in the name, and the address, which the send seam checked, as it is."""
    from istota.confirmations import flatten

    name, bracket, address = from_line.rpartition(" <")
    return named_address(address.removesuffix(">"), flatten(name)) if bracket else from_line


@dataclass
class OutboundDraft:
    id: int
    user_id: str
    task_id: int | None
    room_token: str | None
    status: str
    to_addrs: list[str]
    cc_addrs: list[str]
    bcc_addrs: list[str]
    subject: str
    body: str
    html: bool
    in_reply_to: str | None
    references: str | None
    reply_to: str | None
    attachments: list[str]
    origin_target: str | None
    hold_reason: str
    sent_message_id: str | None
    created_at: str
    resolved_at: str | None
    nagged_at: str | None
    # The connected mail account this goes out through; None for the bot box.
    account_id: int | None = None
    # That account's label and From address, from `mail_accounts`; None for a
    # bot-box draft or an account that has gone.
    account_label: str | None = None
    account_address: str | None = None
    # 'gmail_api' for the Gmail account (no `account_id`); None otherwise.
    account_backend: str | None = None
    # The Gmail thread a Gmail reply or forward goes out on; None otherwise.
    gmail_thread_id: str | None = None
    # The address at the bot's domain this leaves from; None for the bot
    # writing as itself.
    from_addr: str | None = None
    # The name beside it when the draft was held; None for an alias, which has
    # none, and on a draft from before it was stored.
    from_name: str | None = None
    # Whether it is written as the user, whose name release then puts there.
    as_user: bool = False

    @property
    def from_line(self) -> str | None:
        """``Label (address)`` for an account draft, the name and address for
        one that leaves the bot box under another or is written as the user,
        ``None`` for the bot box as itself.

        Deleting an account discards its pending drafts, so an account draft
        with no account is one whose account went while it was being sent.
        """
        if self.account_backend == GMAIL_BACKEND:
            return "your Gmail account"
        if self.account_id is None:
            return named_address(self.from_addr, self.from_name) if self.from_addr else None
        # Both columns are NOT NULL, so NULL from the join means no row.
        if self.account_label is None:
            return "a mail account that has been removed"
        if self.account_label and self.account_address:
            return f"{self.account_label} ({self.account_address})"
        return self.account_label or self.account_address

    @property
    def all_recipients(self) -> list[str]:
        """To + Cc + Bcc, in envelope order.

        Genuinely the envelope: :func:`hold` normalizes each address to a bare
        addr-spec, one per element, so this list, the policy decision and the
        SMTP recipients are the same set. Storing raw entries would break that
        — ``build_message`` re-parses with ``getaddresses``, so one stored string
        holding two addresses becomes two envelope recipients while this
        property reports one.
        """
        return [*self.to_addrs, *self.cc_addrs, *self.bcc_addrs]


@dataclass
class DraftListing:
    """What a listing read found: the rows it could build, and the ids it could not.

    Two fields rather than a bare list because dropping an unreadable row makes
    held mail vanish without a word, and raising on one makes nine readable
    drafts unreachable. Neither is acceptable on the surface the user answers
    from, so the caller gets both and renders each in its own shape.
    """

    drafts: list[OutboundDraft]
    unreadable: list[int]


def _json_list(value: object, *, column: str) -> list[str]:
    """A JSON array column as a list of strings, raising on anything else.

    Deliberately strict. A hand-edited or truncated column that degrades to
    ``[]`` sends the message to a different recipient set than the row records
    and then marks it sent, which is worse in every direction than refusing.
    """
    if not value:
        return []
    try:
        parsed = json.loads(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as e:
        raise DraftCorrupt(f"{column} is not decodable JSON: {e}") from e
    if not isinstance(parsed, list):
        raise DraftCorrupt(
            f"{column} holds {type(parsed).__name__}, expected a list"
        )
    for item in parsed:
        if not isinstance(item, str):
            raise DraftCorrupt(
                f"{column} holds a non-string entry ({type(item).__name__})"
            )
    return list(parsed)


def normalize_addresses(values: list[str], *, field: str) -> list[str]:
    """Bare, lowercased addr-specs — one per element, duplicates preserved.

    Applied at hold time so the stored row, the approval card and the SMTP
    envelope can never disagree about who a message goes to. An entry carrying
    two addresses is split; a ``Name <addr>`` form is reduced to the address.

    Raises on anything that does not yield a usable address, including a value
    with an embedded newline — `build_message` sets ``To``/``Cc`` without running
    them through ``_sanitize_header``, so such a value would raise deep inside
    the email package at release time rather than being refused now.
    """
    out: list[str] = []
    for entry in values or []:
        if not isinstance(entry, str):
            raise DraftError(
                f"{field} entry is {type(entry).__name__}, expected a string"
            )
        if "\n" in entry or "\r" in entry:
            raise DraftError(f"{field} entry contains a line break: {entry!r}")
        pairs = getaddresses([entry.strip()])
        found = False
        for _, addr in pairs:
            addr = addr.strip().lower()
            local, _, domain = addr.partition("@")
            # Both halves, not merely a stray `@`: `getaddresses` echoes back
            # `@x.invalid` and `garbage` unchanged, and neither is deliverable.
            if not local or not domain:
                continue
            out.append(addr)
            found = True
        if not found:
            raise DraftError(f"{field} entry is not an email address: {entry!r}")
    return out


# Every read of a draft: the row and, for an account draft, the account's
# label and From address. Joined on `user_id` as well as the id, so a draft can
# never show another user's account.
_SELECT_DRAFTS = """
    SELECT d.*, a.label AS account_label, a.from_address AS account_address
    FROM outbound_drafts d
    LEFT JOIN mail_accounts a ON a.id = d.account_id AND a.user_id = d.user_id
"""


def _row(row: sqlite3.Row) -> OutboundDraft:
    """A row read through `_SELECT_DRAFTS`, which adds the account's columns."""
    return OutboundDraft(
        id=row["id"],
        user_id=row["user_id"],
        task_id=row["task_id"],
        room_token=row["room_token"],
        status=row["status"] or STATUS_PENDING,
        to_addrs=_json_list(row["to_addrs"], column="to_addrs"),
        cc_addrs=_json_list(row["cc_addrs"], column="cc_addrs"),
        bcc_addrs=_json_list(row["bcc_addrs"], column="bcc_addrs"),
        subject=row["subject"] or "",
        body=row["body"] or "",
        html=bool(row["html"]),
        in_reply_to=row["in_reply_to"],
        references=row["references"],
        reply_to=row["reply_to"],
        attachments=_json_list(row["attachments"], column="attachments"),
        origin_target=row["origin_target"],
        hold_reason=row["hold_reason"] or "",
        sent_message_id=row["sent_message_id"],
        created_at=row["created_at"],
        resolved_at=row["resolved_at"],
        nagged_at=row["nagged_at"],
        account_id=row["account_id"],
        account_label=row["account_label"],
        account_address=row["account_address"],
        account_backend=row["account_backend"],
        gmail_thread_id=row["gmail_thread_id"],
        from_addr=row["from_addr"],
        from_name=row["from_name"],
        as_user=bool(row["as_user"]),
    )


def hold(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    task_id: int | None,
    room_token: str | None,
    to_addrs: list[str],
    cc_addrs: list[str],
    bcc_addrs: list[str],
    subject: str,
    body: str,
    html: bool,
    in_reply_to: str | None,
    references: str | None,
    attachments: list[str],
    origin_target: str | None,
    hold_reason: str,
    reply_to: str | None = None,
    account_id: int | None = None,
    account_backend: str | None = None,
    gmail_thread_id: str | None = None,
    from_addr: str | None = None,
    from_name: str | None = None,
    as_user: bool = False,
) -> int:
    """Record a held draft and return its id.

    ``account_id`` is the connected mail account the draft goes out through,
    ``None`` for the bot box. :func:`release` re-checks it. ``account_backend``
    is ``"gmail_api"`` for the Gmail account, which has no ``account_id``;
    ``gmail_thread_id`` is the Gmail thread such a draft is released on.
    ``from_addr`` is the address a bot-box draft leaves from, ``None`` for the
    bot writing as itself; the send seam settled it, and release asks again.
    ``from_name`` is the name beside it, for the card, and ``as_user`` whether
    it is the user's own: release takes the flag and fills in the name anew.

    Everything needed to send later is stored now. See the module docstring for
    why the threading headers in particular are snapshotted rather than
    re-derived.

    Recipients are normalized to bare addr-specs here rather than at release, so
    the row, the card and the envelope are one list. Raises on an address that
    cannot be parsed — a draft that could never be sent should fail where the
    caller can still report it, not on the user's approval.
    """
    to_addrs = normalize_addresses(to_addrs, field="to")
    cc_addrs = normalize_addresses(cc_addrs, field="cc")
    bcc_addrs = normalize_addresses(bcc_addrs, field="bcc")
    if not to_addrs:
        raise DraftError("a draft needs at least one To recipient")
    if account_backend not in ACCOUNT_BACKENDS:
        raise DraftError(f"unknown account backend {account_backend!r}")
    if account_backend is not None and account_id is not None:
        raise DraftError("a Gmail draft names no connected account row")
    if from_addr is not None and (account_id is not None or account_backend is not None):
        raise DraftError("an account's draft leaves from the account's own address")
    if (from_name or as_user) and from_addr is None:
        raise DraftError("only a draft with a From address of its own names who writes it")
    if gmail_thread_id is not None:
        from istota.mail.gmail_api import GMAIL_ID
        if account_backend != GMAIL_BACKEND:
            raise DraftError("only a Gmail draft names a Gmail thread")
        if not isinstance(gmail_thread_id, str) or not GMAIL_ID.fullmatch(gmail_thread_id):
            raise DraftError("the Gmail thread id is not one Gmail gives")

    cursor = conn.execute(
        """
        INSERT INTO outbound_drafts (
            user_id, task_id, room_token, status,
            to_addrs, cc_addrs, bcc_addrs,
            subject, body, html, in_reply_to, "references", reply_to,
            attachments, origin_target, hold_reason, account_id, account_backend,
            gmail_thread_id, from_addr, from_name, as_user
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            user_id, task_id, room_token, STATUS_PENDING,
            json.dumps(list(to_addrs or [])),
            json.dumps(list(cc_addrs or [])),
            json.dumps(list(bcc_addrs or [])),
            subject or "", body or "", 1 if html else 0,
            in_reply_to, references, reply_to,
            json.dumps(list(attachments or [])),
            origin_target, hold_reason or "", account_id, account_backend,
            gmail_thread_id, from_addr, from_name, 1 if as_user else 0,
        ),
    )
    return cursor.fetchone()[0]


def review_digest(draft: OutboundDraft) -> str:
    """The digest of what a review shows for ``draft``, and of what release sends.

    Every field that decides the mail is in it, Bcc and the account included,
    so a page's GET and its POST, and the release after them, compare the same
    thing. `mail.draft_answers` re-exports it. The name beside ``from_addr`` is
    as it was when the draft was held: release fills in the current one, so a
    user or a bot renamed meanwhile goes out under the new name.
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
    # Only when set, so the digest of every other draft is what it was.
    if draft.account_backend is not None:
        shown["account_backend"] = draft.account_backend
    if draft.gmail_thread_id is not None:
        shown["gmail_thread_id"] = draft.gmail_thread_id
    if draft.from_addr is not None:
        shown["from_addr"] = draft.from_addr
    if draft.from_name:
        shown["from_name"] = draft.from_name
    if draft.as_user:
        shown["as_user"] = True
    encoded = json.dumps(shown, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def get(conn: sqlite3.Connection, draft_id: int) -> OutboundDraft | None:
    row = conn.execute(
        _SELECT_DRAFTS + " WHERE d.id = ?", (draft_id,),
    ).fetchone()
    return _row(row) if row else None


def pending_for_user(conn: sqlite3.Connection, user_id: str) -> list[OutboundDraft]:
    rows = conn.execute(
        _SELECT_DRAFTS + " WHERE d.user_id = ? AND d.status = ? "
        # Read from other rooms and from email: a draft held in an incognito
        # room is acted on from its own card.
        "AND (d.room_token IS NULL OR d.room_token NOT IN "
        "(SELECT token FROM rooms WHERE incognito = 1)) ORDER BY d.id",
        (user_id, STATUS_PENDING),
    ).fetchall()
    return [_row(r) for r in rows]


def open_for_user(conn: sqlite3.Connection, user_id: str) -> DraftListing:
    """Every unresolved draft for a user, readable rows and unreadable ids apart.

    Two departures from :func:`pending_for_user`, both for the web surface.

    It carries `sending` as well as `pending`. Every other producer filters on
    `pending`, so a row left `sending` — the process died between the claim and
    the finalize, or the bookkeeping after a successful send failed — dropped
    out of the list and the stream entirely. That state is never sent again on
    its own: a human has to check the Sent folder and :func:`dismiss` it, and
    the web UI is where that human is, so the one status that most needs saying was the one that could
    not be shown.

    And it is **row-resilient**: a row whose JSON columns do not parse is
    reported as an id in ``unreadable`` rather than raising. Strictness is right
    in :func:`release` — sending to a recipient set we cannot read is exactly
    the thing to refuse — and wrong in a listing, where one malformed row would
    500 the whole endpoint and empty the approval surface for the other nine.
    The id is reported rather than swallowed, so the card can say a draft exists
    that cannot be read instead of the mail silently disappearing.
    """
    rows = conn.execute(
        _SELECT_DRAFTS + " WHERE d.user_id = ? AND d.status IN (?, ?) ORDER BY d.id",
        (user_id, STATUS_PENDING, STATUS_SENDING),
    ).fetchall()
    readable: list[OutboundDraft] = []
    unreadable: list[int] = []
    for row in rows:
        try:
            readable.append(_row(row))
        except DraftCorrupt:
            logger.warning(
                "outbound draft %s has a corrupt column; listing it as "
                "unreadable", row["id"], exc_info=True,
            )
            unreadable.append(row["id"])
    return DraftListing(drafts=readable, unreadable=unreadable)


def identity(conn: sqlite3.Connection, draft_id: int) -> tuple[str, str] | None:
    """``(user_id, status)`` for a draft, or ``None`` if there is no such row.

    Deliberately reads the two plain columns and parses nothing else. Ownership
    checks and the discard guard need only these, and routing them through
    :func:`get` meant a malformed recipient list denied the owner the one action
    — discarding — that does not depend on reading it.
    """
    row = conn.execute(
        "SELECT user_id, status FROM outbound_drafts WHERE id = ?", (draft_id,),
    ).fetchone()
    if row is None:
        return None
    return row["user_id"], row["status"] or STATUS_PENDING


def pending_for_room(
    conn: sqlite3.Connection, room_token: str,
) -> list[OutboundDraft]:
    """Pending drafts for a room, in creation order.

    Creation order because a task that holds two drafts renders both, each
    independently answerable, and the order they were composed in is the only
    one that means anything to the reader.
    """
    rows = conn.execute(
        _SELECT_DRAFTS + " WHERE d.room_token = ? AND d.status = ? ORDER BY d.id",
        (room_token, STATUS_PENDING),
    ).fetchall()
    return [_row(r) for r in rows]


def edit_body(
    conn: sqlite3.Connection, draft_id: int, body: str, *, html: bool | None = None,
) -> None:
    """Replace a pending draft's body.

    Only the body. Recipients and threading are deliberately not editable: an
    editable recipient list is a gate the user can be talked through, which is
    the failure this whole feature exists to prevent.
    """
    draft = get(conn, draft_id)
    if draft is None:
        raise DraftNotFound(f"no draft {draft_id}")
    if draft.status != STATUS_PENDING:
        raise DraftNotPending(
            f"draft {draft_id} is {draft.status}, not pending"
        )
    if html is None:
        cursor = conn.execute(
            "UPDATE outbound_drafts SET body = ? WHERE id = ? AND status = ?",
            (body, draft_id, STATUS_PENDING),
        )
    else:
        cursor = conn.execute(
            "UPDATE outbound_drafts SET body = ?, html = ? "
            "WHERE id = ? AND status = ?",
            (body, 1 if html else 0, draft_id, STATUS_PENDING),
        )
    if cursor.rowcount != 1:
        # The read above said pending, so losing here means a concurrent
        # release claimed the row while we were deciding. Reporting success
        # would tell the user their edit applied to a message already going out
        # with the old body.
        raise DraftNotPending(
            f"draft {draft_id} changed state while being edited; the edit was "
            "not applied"
        )


def _close_notification(conn: sqlite3.Connection, user_id: str, draft_id: int,
                        by: str) -> None:
    """Close the inbox row for a draft whose decision has just been made.

    Here rather than at the four callers of :func:`discard` and :func:`release`
    (two web endpoints and two ``!drafts`` verbs) because a close that lives on
    the surfaces exists on some of them. No delivery is involved, so unlike the
    *raise* this is safe in the email skill's subprocess too. The store never
    raises, and the resolver is the backstop if this is ever missed.
    """
    from istota.notifications.resolvers import outbound_draft as draft_source

    draft_source.resolve_for_draft(conn, user_id, draft_id, by=by)


def _check_answerable(conn: sqlite3.Connection, config: "Config", actor: str | None,
                      user_id: str, draft_id: int) -> None:
    """Refuse an ``actor`` who may not answer for the draft's owner, as a draft
    that is not there. Asked in the transaction that writes the answer: a
    keeper can lose the right after a caller's own check. None is a caller that
    has established whose answer it is."""
    from istota.notifications import keepers

    if actor is not None and not keepers.permits(conn, config, actor, user_id):
        raise DraftNotFound(f"no draft {draft_id}")


def _record_answer(conn: sqlite3.Connection, draft_id: int, actor: str | None,
                   user_id: str) -> None:
    """Name an ``actor`` who is not the owner in the log of the draft's task."""
    from istota.notifications import keepers

    row = conn.execute("SELECT task_id FROM outbound_drafts WHERE id = ?", (draft_id,)).fetchone()
    keepers.record_answer(conn, row["task_id"] if row else None, actor, user_id)


def discard(conn: sqlite3.Connection, draft_id: int, *, by: str = "system",
            actor: str | None = None) -> None:
    """Mark a pending draft discarded. Idempotent on an already-discarded row.

    Reads through :func:`identity` rather than :func:`get`, so a row whose
    stored JSON is malformed can still be binned. Nothing is sent here, so
    nothing about the decision depends on being able to read the recipient
    list — and refusing would leave the user a card with no action that works.

    ``by`` names the surface the decision came from, for the closed notification
    row. It defaults to ``"system"`` so an un-updated caller is visibly
    unattributed rather than quietly filed under a surface it did not use.

    ``actor`` is the person who decided, for the task's log. The caller has
    checked on ``conn`` that they may.
    """
    current = identity(conn, draft_id)
    if current is None:
        raise DraftNotFound(f"no draft {draft_id}")
    user_id, status = current
    if status == STATUS_DISCARDED:
        # Idempotent, and the close is repeated deliberately — though not for
        # the reason it first looks like. The first discard's close runs on the
        # same connection and in the same transaction as the status write, so
        # the two commit or roll back together and a row reading `discarded`
        # already had its notification closed. What this covers is a row that
        # arrives *after* the object was closed: stage 4's backfill inserts one
        # per held draft, and a draft discarded before the inbox existed would
        # otherwise keep an open row until somebody opened the panel.
        _close_notification(conn, user_id, draft_id, by)
        return
    if status != STATUS_PENDING:
        raise DraftNotPending(
            f"draft {draft_id} is {status}, not pending"
        )
    cursor = conn.execute(
        "UPDATE outbound_drafts SET status = ?, resolved_at = datetime('now') "
        "WHERE id = ? AND status = ?",
        (STATUS_DISCARDED, draft_id, STATUS_PENDING),
    )
    if cursor.rowcount != 1:
        # A release claimed the row between our read and our write. The mail is
        # going out; saying "discarded" would tell the user the opposite of
        # what happened.
        raise DraftNotPending(
            f"draft {draft_id} is being sent and can no longer be discarded"
        )
    _record_answer(conn, draft_id, actor, user_id)
    _close_notification(conn, user_id, draft_id, by)
    # The card on the room's row for this mail (ISSUE-612). A view of the
    # decision, so a failure here must not undo the discard.
    from istota import db
    from istota.mail import account_log
    try:
        room = conn.execute("SELECT room_token FROM outbound_drafts WHERE id = ?",
                            (draft_id,)).fetchone()
        db.settle_draft_mail(conn, room["room_token"] if room else None, draft_id,
                             state="discarded")
    except (sqlite3.Error, ValueError) as e:
        logger.warning("discarded draft %d but could not update its card: %s", draft_id, e)
    account_log.queue_settled_draft(conn, None, user_id, draft_id, state="discarded", actor=actor, by=by)


def discard_backend_drafts(
    conn: sqlite3.Connection, user_id: str, backend: str, *, by: str = "system",
) -> int:
    """Discard ``user_id``'s pending drafts held for ``backend``; how many.

    For a backend whose account is a connection rather than a row, so the
    caller removing the connection removes what could only go out through it,
    as `accounts.delete_account` does for a row. A draft a release claimed in
    the meantime is being sent and is left alone. Writes in the caller's
    transaction.
    """
    rows = conn.execute(
        "SELECT id FROM outbound_drafts WHERE user_id = ? AND account_backend = ? "
        "AND status = ? ORDER BY id",
        (user_id, backend, STATUS_PENDING),
    ).fetchall()
    discarded = 0
    for row in rows:
        try:
            discard(conn, row["id"], by=by)
        except DraftNotPending:
            continue
        discarded += 1
    return discarded


# How long a release waits for its send lock. Its only competitor is a dismiss,
# which holds the lock for one database write.
_SEND_LOCK_SECONDS = 10.0
_DISMISS_LOCK_SECONDS = 1.0


def _send_lock_path(config: "Config", draft_id: int) -> Path:
    """The lock a release holds from its claim to its result.

    Beside the database, which the daemon and the web process share and no task
    can reach. The kernel drops the lock when the process dies, so whether it is
    held tells a send in progress from an interrupted one, whichever container
    the sender is in and however long the send takes.
    """
    return config.db_path.parent / "locks" / "draft-send" / f"{draft_id}.lock"


def _enter_send_lock(stack: contextlib.ExitStack, config: "Config",
                     draft_id: int, *, timeout_seconds: float) -> None:
    path = _send_lock_path(config, draft_id)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stack.enter_context(exclusive_lock(
            path, timeout_seconds=timeout_seconds, nofollow=True,
            on_timeout=lambda _path: DraftNotPending(
                f"draft {draft_id} is being sent right now"
            ),
        ))
    except OSError as e:
        raise DraftError(f"cannot lock draft {draft_id} for sending: {e}") from e


def _drop_send_lock_file(config: "Config", draft_id: int) -> None:
    """Remove the lock file of a draft that can never be claimed again."""
    with contextlib.suppress(OSError):
        _send_lock_path(config, draft_id).unlink(missing_ok=True)


def send_in_progress(config: "Config", draft_id: int) -> bool:
    """Whether a live process is sending this draft right now.

    Asked about a row in ``sending``. A lock that cannot be read counts as held,
    so doubt never offers a dismiss.
    """
    try:
        fd = os.open(_send_lock_path(config, draft_id),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        # Shared, so two readers at once do not read each other as a sender.
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def dismiss(config: "Config", draft_id: int, *, by: str = "system",
            actor: str | None = None) -> None:
    """Close a draft whose send was interrupted. Sends nothing.

    Only a ``sending`` row that no live process is sending: anything else raises
    :class:`DraftNotPending`, a send in progress included. Separate from
    :func:`discard` because that one promises nothing was sent.

    Opens its own connection, as :func:`release` does: the write has to commit
    while the send lock is held, or a release that has claimed the row and not
    yet taken the lock would read it as still its own and send. ``actor`` is
    as in :func:`release`.
    """
    from istota import db
    from istota.mail import account_log

    with db.get_db(config.db_path) as conn:
        current = identity(conn, draft_id)
        if current is None:
            raise DraftNotFound(f"no draft {draft_id}")
        user_id, status = current
        if status == STATUS_DISMISSED:
            _check_answerable(conn, config, actor, user_id, draft_id)
            _close_notification(conn, user_id, draft_id, by)
            return
    if status != STATUS_SENDING:
        raise DraftNotPending(f"draft {draft_id} is {status}, not interrupted")

    with contextlib.ExitStack() as send_lock:
        _enter_send_lock(send_lock, config, draft_id,
                         timeout_seconds=_DISMISS_LOCK_SECONDS)
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            _check_answerable(conn, config, actor, user_id, draft_id)
            closed = conn.execute(
                "UPDATE outbound_drafts SET status = ?, resolved_at = datetime('now') "
                "WHERE id = ? AND status = ?",
                (STATUS_DISMISSED, draft_id, STATUS_SENDING),
            ).rowcount
            if closed != 1:
                raise DraftNotPending(
                    f"draft {draft_id} changed state and was not dismissed"
                )
            _record_answer(conn, draft_id, actor, user_id)
            _close_notification(conn, user_id, draft_id, by)
            room = conn.execute(
                "SELECT room_token FROM outbound_drafts WHERE id = ?", (draft_id,),
            ).fetchone()
            try:
                db.settle_draft_mail(conn, room["room_token"], draft_id,
                                     state="unconfirmed")
            except (sqlite3.Error, ValueError) as e:
                logger.warning("dismissed draft %d but could not update its card: %s",
                               draft_id, e)
            account_log.queue_settled_draft(conn, config, user_id, draft_id, state="dismissed",
                                            actor=actor, by=by)
        _drop_send_lock_file(config, draft_id)
    logger.info("draft %d dismissed by %s after an interrupted send", draft_id, by)


def _confined_attachment(config: "Config", draft: OutboundDraft, path: str) -> Path:
    """Resolve a stored attachment path and confine it to its owner's workspace.

    Re-checked here, not trusted from hold time. A pending draft is designed to
    sit indefinitely, the user's workspace stays writable from the sandbox for
    that whole window, and ``release`` runs **unsandboxed in the daemon** — so a
    path validated hours ago can be deleted and recreated as a symlink to
    anything the daemon can read. Attaching that to a mail the user already
    approved for an external recipient is a file-exfiltration primitive, and the
    hold-time check cannot see it.

    Not `skill_host_paths.resolve_host_path`: that reads `ISTOTA_DEFERRED_DIR` /
    `ISTOTA_USER_ID` from the environment, which are set per-task for a skill
    subprocess and absent in the daemon. The root is derived from the draft's
    own `user_id` instead, which is the same boundary computed from data we
    hold rather than from ambient env.

    **Containment is `skill_host_paths.path_under_roots`; the rest is this
    function's own.** The error type is a `DraftError` because the caller is a
    send path and a refusal has to fail the draft rather than return a tuple,
    and the symlink rule is stated here rather than delegated because the
    single root is what makes it decidable — a link inside the workspace
    pointing anywhere else is the whole attack, and following it first would
    turn the check into a race with the daemon's own read. One root, and
    deliberately: the deferred dir and the channel are the *task's* context,
    and by release time there is no task.
    """
    root = config.workspace_root(draft.user_id)
    if root is None:
        raise DraftError(
            "cannot verify attachment paths without a local workspace; "
            f"refusing to send draft {draft.id}"
        )
    candidate = Path(path)
    if candidate.is_symlink():
        raise DraftError(f"refusing to attach a symlink: {path}")
    if not candidate.is_file():
        raise DraftError(f"attachment is no longer readable: {path}")
    resolved = candidate.resolve()
    if not path_under_roots(resolved, [Path(root).resolve()]):
        raise DraftError(
            f"attachment resolves outside the user's workspace: {path}"
        )
    return resolved


def release(config: "Config", draft_id: int, *, by: str = "system",
            expect_digest: str | None = None, actor: str | None = None) -> str:
    """Send a pending draft and return the sent Message-ID.

    The only function here that sends, through the seam as ``approved``: the
    user approved this mail as it stands, so nothing gates it again.

    ``expect_digest`` is the `review_digest` of the draft as a page showed it.
    With it, the read and the claim run under one ``BEGIN IMMEDIATE``, and a
    pending draft that no longer digests the same raises `DraftChanged` with
    nothing claimed, so an edit landing after the page's own check is never
    what goes out.

    ``actor`` is the person who approved it, named where that is not the owner.
    Whether they may (`notifications.keepers`) is read under the same
    ``BEGIN IMMEDIATE``, and somebody who may not gets `DraftNotFound`. The
    task's log names them with the claim, so that it still does when the
    process dies in the send.

    **It opens its own connection**, unlike everything else in this module, and
    that is the whole design. Sending is an irreversible external act, so the
    decision to send has to be *committed before* it happens. On a caller's
    connection that is impossible: committing would commit their transaction
    too, and not committing means a rollback or a crash after the send leaves
    the row `pending` and the next approve sends the mail a second time.

    The protocol is claim, send, finalize:

    1. ``UPDATE … SET status='sending' WHERE id=? AND status='pending'``,
       committed, and the **rowcount is the decision**. A plain SELECT takes no
       lock, so a read-then-check guard lets two concurrent approvals both reach
       SMTP; only a conditional write serializes them.
    2. Send.
    3. ``sending`` → ``sent`` with the Message-ID, committed. On a send failure,
       ``sending`` → ``pending`` so the user can retry.

    The claim is also what makes :func:`edit_body` and :func:`discard` safe: both
    refuse a non-pending row, so an edit or a discard arriving mid-send now
    loses deterministically and says so, instead of reporting success while the
    old body goes out or the message the user just "discarded" is delivered.

    **A row left in ``sending`` is deliberately terminal.** It means the process
    died between the claim and the result, and we cannot know whether the mail
    went out. Resetting it to `pending` would risk sending twice; it needs a
    human to check the mailbox, who then closes it with :func:`dismiss`. The
    claim is followed by a lock held until the result (`_send_lock_path`), which
    is how a dismiss knows that no process is still sending.

    **Never marks sent optimistically.** A draft wrongly marked sent is a
    message the user believes went out and did not.

    **A draft with an ``account_id`` goes out through that connected account**,
    re-checked before the claim through `mail.accounts.resolve_for_daemon`: an
    account deleted, turned off, downgraded to read or missing its password is
    a `DraftError` and the draft stays pending. It writes no `sent_emails` row
    and registers no thread, since nothing polls that mailbox for the reply.
    A bot-box draft with a ``from_addr`` is re-checked by `mail.send.deliver`,
    since the alias may have been turned off while the draft waited: a refusal
    there puts the draft back to pending and is a `DraftError` with its reason.
    **A draft whose ``account_backend`` is ``gmail_api``** goes out through
    Gmail the same way, re-checked by `_gmail_sender`, and its To and Cc are
    granted on the Gmail thread Gmail sent it on.
    """
    with contextlib.ExitStack() as send_lock:
        return _release(config, draft_id, send_lock, by=by, expect_digest=expect_digest,
                        actor=actor)


def _release(config: "Config", draft_id: int, send_lock: contextlib.ExitStack, *,
             by: str, expect_digest: str | None, actor: str | None) -> str:
    """:func:`release`'s body, taking the send lock on ``send_lock``."""
    from istota import db
    from istota.mail import account_log
    from istota.mail import send as mail_send
    from istota.mail import thread_grants
    from istota.mail.support import get_email_config
    from istota.skills.email import text_part_is_markdown, plain_part

    with db.get_db(config.db_path) as conn:
        current = conn.execute(
            "SELECT user_id, account_id, account_backend, from_addr, as_user, status "
            "FROM outbound_drafts WHERE id = ?",
            (draft_id,),
        ).fetchone()
    account_id = current["account_id"] if current else None
    account_backend = current["account_backend"] if current else None

    # How the draft goes out, decided before the claim so a refusal leaves it
    # pending with the reason. `sender` stays None for an account draft whose
    # row was not pending at the check.
    sender = None
    if account_backend == GMAIL_BACKEND:
        # Checked before `account_id`: a NULL one here is no bot-box draft.
        if current["status"] == STATUS_PENDING:
            with db.get_db(config.db_path) as conn:
                sender = _gmail_sender(conn, config, current["user_id"])
    elif account_id is None:
        email_config = get_email_config(config)
        if not config.email.enabled or not email_config.smtp_host:
            # Checked on `smtp_host` specifically: an empty host resolves to
            # loopback, so a config with IMAP but no SMTP would relay through
            # whatever local MTA happens to be listening rather than refusing.
            # Reads as a config error, not a transient send failure.
            raise DraftError("email sending is not configured on this instance")
        sender = replace(mail_send.bot_sender(email_config), as_shown=True)
        if current is not None and current["from_addr"]:
            # The send seam asks again whether it may be: an alias can be
            # turned off while the draft waits.
            sender = replace(
                sender, from_addr=current["from_addr"], as_user=bool(current["as_user"]))
    elif current["status"] == STATUS_PENDING:
        # The account may have been turned off, downgraded to read or lost
        # its password since the hold.
        sender = _account_sender(config, current["user_id"], account_id)

    with db.get_db(config.db_path) as conn:
        if expect_digest is not None or actor is not None:
            conn.execute("BEGIN IMMEDIATE")
        draft = get(conn, draft_id)
        if draft is None:
            raise DraftNotFound(f"no draft {draft_id}")
        _check_answerable(conn, config, actor, draft.user_id, draft_id)
        if draft.status == STATUS_SENT:
            if not draft.sent_message_id:
                raise DraftError(
                    f"draft {draft_id} is marked sent but records no "
                    "Message-ID; refusing to guess whether it went out"
                )
            # Same reasoning as `discard`'s idempotent branch: the send that
            # marked this row closed its own notification, so this only ever
            # matters for a row that arrived later than the object it names.
            _close_notification(conn, draft.user_id, draft_id, by)
            return draft.sent_message_id

        if (expect_digest is not None and draft.status == STATUS_PENDING
                and review_digest(draft) != expect_digest):
            conn.rollback()
            raise DraftChanged(f"draft {draft_id} changed since it was shown")

        # The claim. rowcount, not the read above, is what decides.
        claimed = conn.execute(
            "UPDATE outbound_drafts SET status = ? WHERE id = ? AND status = ?",
            (STATUS_SENDING, draft_id, STATUS_PENDING),
        ).rowcount
        if claimed == 1:
            _record_answer(conn, draft_id, actor, draft.user_id)
        conn.commit()

    if claimed != 1:
        # Someone else got there first, or the row was never sendable.
        with db.get_db(config.db_path) as conn:
            current = get(conn, draft_id)
        if current is not None and current.status == STATUS_SENT:
            if not current.sent_message_id:
                raise DraftError(
                    f"draft {draft_id} is marked sent but records no Message-ID"
                )
            with db.get_db(config.db_path) as conn:
                _close_notification(conn, current.user_id, draft_id, by)
            return current.sent_message_id
        state = current.status if current else "gone"
        raise DraftNotPending(f"draft {draft_id} is {state}, not pending")

    def _revert(reason: str) -> None:
        """Undo the claim after a send that did not happen.

        Never raises. It runs inside an ``except`` block, so an exception here
        would replace the send failure the caller needs to see — and would
        strand the row in ``sending``, which readers treat as "we cannot know
        whether the mail went out", in the one case where we know it did not.
        """
        try:
            with db.get_db(config.db_path) as conn:
                conn.execute(
                    "UPDATE outbound_drafts SET status = ? "
                    "WHERE id = ? AND status = ?",
                    (STATUS_PENDING, draft_id, STATUS_SENDING),
                )
                if actor not in (None, draft.user_id) and db.get_task(conn, draft.task_id or 0):
                    db.log_task(conn, draft.task_id, "info",
                                "The reply was not sent and waits for an answer again")
                conn.commit()
        except Exception as e:  # noqa: BLE001 — must not mask the send failure
            logger.error(
                "draft %d: the send failed AND the row could not be returned "
                "to pending (%s). It is stuck in 'sending'; nothing was sent.",
                draft_id, e,
            )
            return
        logger.info("draft %d returned to pending: %s", draft_id, reason)

    try:
        _enter_send_lock(send_lock, config, draft_id,
                         timeout_seconds=_SEND_LOCK_SECONDS)
    except DraftError as e:
        _revert("the send lock could not be taken")
        raise DraftBusy(f"draft {draft_id} could not be locked; try again") from e

    # Re-read, and send from *this* snapshot rather than the pre-claim one.
    #
    # The read above and the claim are two statements, not one: a plain SELECT
    # takes no lock under deferred isolation, and the claim UPDATE then waits up
    # to the full busy timeout for the write lock. `edit_body` is exactly the
    # competing writer, and it leaves `status='pending'` — so an edit committing
    # in that window satisfies its own guard (the user is told the edit landed,
    # and the row holds the new body) while the claim still matches. Sending the
    # pre-claim snapshot would then deliver the *old* text, irreversibly, with
    # nothing recording that the stored and sent bytes differed.
    #
    # After the claim the row is `sending`, which `edit_body` and `discard` both
    # refuse, so this snapshot is stable for the rest of the function. That is
    # what makes one extra read sufficient rather than a lock.
    with db.get_db(config.db_path) as conn:
        claimed_draft = get(conn, draft_id)
    if claimed_draft is None:
        # Nothing deletes an outbound_drafts row, so this is unreachable short
        # of hand surgery on the DB. Refuse rather than fall back to the stale
        # snapshot: we hold a claim on a row we can no longer read.
        raise DraftNotFound(f"draft {draft_id} vanished after being claimed")
    if claimed_draft.status != STATUS_SENDING:
        # Dismissed between the claim and the lock.
        raise DraftNotPending(
            f"draft {draft_id} is {claimed_draft.status}; nothing was sent"
        )
    draft = claimed_draft

    if (draft.account_id != account_id or draft.account_backend != account_backend
            or sender is None):
        # The account was not checked for this claim: a column moved, or the
        # row was mid-send at the check and came back to pending since.
        _revert("the sending account was not checked for this claim")
        raise DraftBusy(f"draft {draft_id} changed while being sent; try again")

    try:
        attachments = tuple(
            _confined_attachment(config, draft, p) for p in draft.attachments
        )
        mail = mail_send.OutboundMail(
            to=tuple(draft.to_addrs),
            cc=tuple(draft.cc_addrs),
            bcc=tuple(draft.bcc_addrs),
            subject=draft.subject,
            body=draft.body,
            html=draft.html,
            attachments=attachments,
            reply_to=draft.reply_to,
            in_reply_to=draft.in_reply_to,
            references=draft.references,
            gmail_thread_id=draft.gmail_thread_id,
        )
        sent = mail_send.deliver(
            config, user_id=draft.user_id, sender=sender, mail=mail,
            origin="approved", limited=False, task_id=draft.task_id,
        )
        if isinstance(sent, mail_send.Refused):
            raise DraftError(sent.message)
    except Exception:
        _revert("send failed")
        raise
    message_id = sent.message_id
    if account_id is not None and sent.sent_copy == "failed":
        logger.warning(
            "released draft %d from mail account %s; its sent copy failed",
            draft_id, account_id,
        )

    # What a plain-text reader of the mail sees, which is what both the
    # thread's room and the draft's card record (ISSUE-770).
    content_type = "html" if draft.html else "plain"
    sent_text = plain_part(draft.body, content_type=content_type)
    markdown = text_part_is_markdown(draft.body, content_type=content_type)

    # Everything from here runs *after* the mail has left. A failure is no
    # longer a send failure, and must never be reported as one — hence the
    # wrapper: it turns "the bookkeeping broke" into a distinct exception
    # carrying the Message-ID, so the caller can say the message went out and
    # tell the user not to resend. Reported as an ordinary failure it invites a
    # retry that would be refused (the row is not pending) and would leave the
    # user believing nothing was delivered.
    try:
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE outbound_drafts SET status = ?, sent_message_id = ?, "
                "resolved_at = datetime('now') WHERE id = ? AND status = ?",
                (STATUS_SENT, message_id, draft_id, STATUS_SENDING),
            )
            # Nothing polls a connected account or Gmail, so a `sent_emails`
            # row or a thread room for its mail would wait for a reply that
            # never arrives through istota. A Gmail thread is Gmail's own, so
            # its grants need no room.
            if sender.kind == "bot":
                _record_provenance(conn, config, draft, message_id, sent_text,
                                   markdown=markdown)
            elif sender.kind == "gmail":
                gmail_key = thread_grants.gmail_thread_key(sent.gmail_thread_id)
                if gmail_key is not None:
                    _grant_released_draft(conn, config, draft, gmail_key)
            # The card on the room's row for this mail, if it has one
            # (ISSUE-612). Swallowed for the same reason: a view of the send.
            try:
                db.settle_draft_mail(conn, draft.room_token, draft_id,
                                     state="sent", body=sent_text, markdown=markdown)
            except Exception as e:  # noqa: BLE001 — the card is not the send
                logger.warning("released draft %d but could not update its card: %s",
                               draft_id, e)
            account_log.queue_settled_draft(conn, config, draft.user_id, draft_id, state="sent",
                                            actor=actor, by=by)
            # The mail has gone, so the inbox item is answered. On this
            # connection, which already holds the write lock the status update
            # took — and inside the same guarded block, so a failure here reads
            # as "the bookkeeping broke" rather than as a send failure.
            _close_notification(conn, draft.user_id, draft_id, by)
    except Exception as e:  # noqa: BLE001 — the mail is already gone
        logger.error(
            "draft %d was SENT as %s but could not be marked sent: %s. "
            "The row is stuck in 'sending'; do not resend it.",
            draft_id, message_id, e,
        )
        raise DraftSentButUnrecorded(message_id, e) from e

    _drop_send_lock_file(config, draft_id)
    return message_id


def _record_provenance(
    conn: sqlite3.Connection, config: "Config", draft: OutboundDraft,
    message_id: str, sent_text: str, *, markdown: bool = False,
) -> None:
    """The `sent_emails` row, thread room and grants a released bot-box draft
    gets.

    The provenance row the direct send path writes, so a reply to the released
    mail routes back to the room the originating task came from rather than
    falling to the alerts ladder. `origin_target` was resolved at hold time,
    when the task was still in scope.

    Approving the mail is a human act on its thread, so its To and Cc are
    granted on the room (:func:`_grant_released_draft`), under every policy.
    """
    from istota import db
    from istota.transport.email import threads as email_threads

    room = None
    try:
        db.record_sent_email(
            conn,
            user_id=draft.user_id,
            message_id=message_id,
            # To and Cc, the form the direct CLI path and a thread reply store.
            # Bcc is never recorded.
            to_addr=", ".join([*draft.to_addrs, *draft.cc_addrs]),
            subject=draft.subject,
            task_id=draft.task_id,
            in_reply_to=draft.in_reply_to,
            references=draft.references,
            conversation_token=draft.room_token,
            talk_delivery_token=_talk_delivery_token(conn, draft.task_id),
            origin_target=draft.origin_target,
        )
        # Never raises; a failure rolls back only its own writes.
        room = email_threads.register_sent_thread(
            conn, config, user_id=draft.user_id, message_id=message_id,
            in_reply_to=draft.in_reply_to, references=draft.references,
            to=list(draft.to_addrs), cc=list(draft.cc_addrs),
            subject=draft.subject, body=sent_text, task_id=draft.task_id,
            markdown=markdown,
        )
        if room is not None:
            db.note_person_step(conn, room.token)
    except Exception as e:  # noqa: BLE001 — provenance is not the send
        # Losing this row costs reply routing on this thread, not the send,
        # and the status update before it is worth keeping. Swallowed
        # deliberately, unlike the status update itself.
        logger.warning(
            "released draft %d but failed to record sent_emails: %s", draft.id, e,
        )
    if room is None:
        return
    _grant_released_draft(conn, config, draft, room.token)


def _grant_released_draft(
    conn: sqlite3.Connection, config: "Config", draft: OutboundDraft, thread_key: str,
) -> None:
    """Grant a released draft's recipients on ``thread_key`` (`draft_release`).

    The one writer for both release arms: a bot-box draft's thread room, and
    the Gmail thread a Gmail draft went out on. To and Cc only: every approval
    surface shows Bcc as a count, so the approver never saw a Bcc address and
    approved no grant for it. A failed write is not swallowed: it reaches
    `release` as `DraftSentButUnrecorded`.
    """
    from istota.mail import thread_grants

    recipients = [*draft.to_addrs, *draft.cc_addrs]
    for address in thread_grants.grantable(config, draft.user_id, recipients):
        thread_grants.grant(
            conn, user_id=draft.user_id, thread_key=thread_key, address=address,
            source="draft_release", task_id=draft.task_id,
        )


_UNSENDABLE = {
    "mail_accounts_disabled": "connected mail accounts are turned off on this instance",
    "account_not_found": "the mail account this draft was written from no longer exists or is turned off",
    "permission_denied": "the {label} account no longer allows sending",
    "password_missing": "the {label} account has no password set for sending",
}


def _account_sender(config: "Config", user_id: str, account_id: int) -> "Sender":
    """How an account draft goes out, or a `DraftError` naming why it cannot.

    The same refusals as the private channel, through the one function the
    daemon decrypts an account's passwords with.
    """
    from istota import db
    from istota.mail import accounts
    from istota.mail.send import Sender
    from istota.skills.email import account_email_config

    resolved = accounts.resolve_for_daemon(
        config.db_path, user_id, account_id, purpose="send",
        settings=config.mail_accounts,
    )
    if isinstance(resolved, accounts.Unresolved):
        label = "mail"
        with db.get_db(config.db_path) as conn:
            row = accounts.get_account_by_id(conn, user_id, account_id)
        if row is not None:
            label = row.label or row.slug
        message = _UNSENDABLE.get(resolved.reason, "the mail account cannot send")
        raise DraftError(message.format(label=label))
    account = resolved.account
    email_config = account_email_config(
        account, accounts.login_blocks(resolved),
        private_hosts=config.mail_accounts.private_hosts, readonly=False,
    )
    return Sender(
        backend="smtp", kind="account", email_config=email_config,
        from_addr=account.from_address, from_name=account.from_name,
        sent_folder=account.sent_folder, account_id=account_id,
    )


GMAIL_GONE = "Gmail is no longer connected for sending"


def _gmail_sender(conn: sqlite3.Connection, config: "Config", user_id: str) -> "Sender":
    """How a Gmail draft goes out, or a `DraftError` when it cannot.

    The grant is read again, since Google may have been disconnected, refused
    or cut to read-only since the hold. The token is minted here rather than
    over the skill proxy's channel: release runs in the daemon or the web
    process, which hold the key, and a human approved the mail as it stands.
    """
    from istota.credentials import google_tokens
    from istota.mail import gmail_api
    from istota.mail.send import Sender

    access = gmail_api.gmail_access(conn, config, user_id)
    if access is None or access.refused or access.level != "full":
        raise DraftError(GMAIL_GONE)
    token = google_tokens.access_token_for(conn, config, user_id)
    if not token:
        raise DraftError(GMAIL_GONE)
    return Sender(
        backend="gmail_api", kind="gmail", email_config=None, from_addr=None,
        gmail_token=token,
    )


def _talk_delivery_token(conn: sqlite3.Connection, task_id: int | None) -> str | None:
    """The originating task's resolved Talk room, if the task still exists.

    Rung 1 of the Talk-delivery ladder for a reply whose `origin_target` is
    NULL. A draft routinely outlives its task (retention prunes at seven days),
    so a missing row is ordinary rather than an error.
    """
    if not task_id:
        return None
    try:
        row = conn.execute(
            "SELECT talk_delivery_token FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
    except Exception:  # pragma: no cover - defensive
        return None
    return row["talk_delivery_token"] if row else None


def stale_unnagged(
    conn: sqlite3.Connection, *, older_than_hours: int = 24,
) -> list[OutboundDraft]:
    """Pending drafts old enough to notify about, that have not been notified.

    Global rather than per-user: this backs one scheduler sweep across every
    user, so it takes no ``user_id``.

    The ``nagged_at IS NULL`` half is what makes it fire once per draft rather
    than once per scheduler tick — a draft left pending for a week gets one
    notification, not a hundred and sixty-eight.

    A non-positive window returns nothing rather than being passed through:
    ``datetime('now', '--24 hours')`` is not a legal modifier and evaluates to
    NULL, which makes the whole predicate NULL and the sweep silently empty,
    while ``0`` would mean *now* and nag every pending draft at once.

    Row-resilient for the same reason :func:`open_for_user` is, and with a wider
    blast radius: this is **one global read**, so a single unparseable row
    raising here silenced the stale-draft notification for every user on the
    instance, on every tick, indefinitely. A draft nobody can be told about is
    the exact outcome the notification exists to prevent. The corrupt row is
    skipped and logged; it is still listed on the web surface, where it can be
    seen and discarded.
    """
    if older_than_hours <= 0:
        logger.warning(
            "stale_unnagged called with older_than_hours=%r; returning nothing",
            older_than_hours,
        )
        return []
    rows = conn.execute(
        _SELECT_DRAFTS + " WHERE d.status = ? AND d.nagged_at IS NULL "
        "AND d.created_at < datetime('now', ?) ORDER BY d.id",
        (STATUS_PENDING, f"-{int(older_than_hours)} hours"),
    ).fetchall()
    out: list[OutboundDraft] = []
    for row in rows:
        try:
            out.append(_row(row))
        except DraftCorrupt:
            logger.warning(
                "outbound draft %s has a corrupt column; skipping it in the "
                "stale-draft sweep", row["id"], exc_info=True,
            )
    return out


def mark_nagged(conn: sqlite3.Connection, draft_id: int) -> None:
    """Stamp that the stale-draft notification for this draft was delivered.

    Called only *after* the notification actually goes out, so a send that
    failed leaves ``nagged_at`` NULL and the next sweep retries it.
    """
    conn.execute(
        "UPDATE outbound_drafts SET nagged_at = datetime('now') WHERE id = ?",
        (draft_id,),
    )
