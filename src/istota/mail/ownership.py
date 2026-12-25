"""Shared email ownership resolution.

Determines which istota user (if any) owns an inbound email, using the same
thread-room → plus-address → sender-match → thread-match precedence that
``poll_emails`` uses to route. A delivery report is the exception: it is placed
by the mail it returns (``_report_owner``). Extracted here so the inbound poll
(``transport/email/inbound.py``) and the read-side scope filter
(``skills/email``) agree byte-for-byte on
ownership — the moment the skill can ``list``/``search`` a shared box, an
unscoped read would otherwise hand one user's mail to another.

Depends on ``config`` (for the user table + bot address) and ``db`` (for
the ``sent_emails`` thread lookup) at import time. It deliberately does NOT
import ``skills.email`` so it can be used from both the transport layer and the
skill without an import cycle (``email_support`` already imports
``skills.email``, forming one edge of a potential loop). The thread-room rung
is the poll's own function, ``transport.email.threads.routed_thread_room``,
imported at call time because ``threads`` imports this module.

The email object passed to these helpers is duck-typed: it only needs
``sender`` (str), ``to`` / ``cc`` (iterables of address strings), and
``references`` / ``in_reply_to`` (str | None, both read via ``getattr`` so a
caller carrying neither still works). Both the imap-tools ``Email`` returned by
``skills.email.read_email`` and the enriched ``EmailEnvelope`` satisfy this.
"""

from __future__ import annotations

import logging
import re
from email.utils import getaddresses, parseaddr

from istota import db
from istota.config import Config

logger = logging.getLogger("istota.mail.ownership")

_SIGNUP_PRIVATE_OWNER = "\x00signup-private"
_REPORT_PRIVATE_OWNER = "\x00delivery-report"

_REPORT_SENDERS = ("mailer-daemon", "postmaster")


def signup_recipient_tails(config: Config, email) -> list[str]:
    """Whole second plus tails, never split at a user-name separator."""
    bot = config.email.bot_email
    if not bot or "@" not in bot:
        return []
    local, domain = bot.rsplit("@", 1)
    if not local or not domain or "+" in local:
        return []
    addresses = list(getattr(email, "to", ()) or ()) + list(getattr(email, "cc", ()) or ())
    tails: list[str] = []
    for _, address in getaddresses(addresses):
        if "@" not in address:
            continue
        recipient_local, recipient_domain = address.rsplit("@", 1)
        if recipient_domain.lower() == domain.lower() and recipient_local.lower().startswith(local.lower() + "+"):
            tail = recipient_local[len(local) + 1:].lower()
            if "+" in tail and tail not in tails:
                tails.append(tail)
    return tails


def bot_addressed_in_to(config: Config, email) -> bool:
    """Whether the bot's address, or a plus address of it, is in the To line.

    Email's explicit address for the speech gate: in To the bot is being asked,
    in Cc it is only listening. A display-name form is parsed, and local part
    and domain compare case-insensitively.
    """
    return any(
        is_bot_address(config, address)
        for _, address in getaddresses(list(getattr(email, "to", ()) or ()))
    )


def is_bot_address(config: Config, address: str) -> bool:
    """Whether an addr-spec is the bot's address or a plus address of it."""
    bot = config.email.bot_email
    if not bot or "@" not in bot or "@" not in (address or ""):
        return False
    bot_local, bot_domain = bot.rsplit("@", 1)
    local, domain = address.rsplit("@", 1)
    if domain.lower() != bot_domain.lower():
        return False
    local, bot_local = local.lower(), bot_local.lower()
    return local == bot_local or local.startswith(bot_local + "+")


def extract_user_from_recipient(config: Config, email) -> str | None:
    """Extract user_id from a plus-addressed recipient.

    Checks To and Cc for the ``bot+{user_id}@domain`` pattern. Returns the
    user_id when the plus-tag names a known user, else None. An unknown plus
    tag is logged and ignored (not treated as ownership).
    """
    users = exact_recipient_users(config, email)
    return users[0] if users else None


def exact_recipient_users(config: Config, email) -> list[str]:
    """All configured users named by exact bot plus addresses in To or Cc."""
    if not config.email.bot_email or "@" not in config.email.bot_email:
        return []

    bot_local, bot_domain = config.email.bot_email.split("@", 1)

    pattern = re.compile(
        rf"^{re.escape(bot_local)}\+(.+)@{re.escape(bot_domain)}$",
        re.IGNORECASE,
    )

    users: list[str] = []
    for addr in list(getattr(email, "to", ()) or ()) + list(getattr(email, "cc", ()) or ()):
        match = pattern.match(addr)
        if match:
            candidate = config.resolve_user_id(match.group(1))
            if candidate is not None:
                if candidate not in users:
                    users.append(candidate)
            else:
                logger.warning(
                    "Plus-address user '%s' not found in config (from %s)",
                    match.group(1), addr,
                )
    return users


# A msg-id as RFC 5322 writes it: angle-bracketed, no whitespace inside. Used to
# tokenize a References / In-Reply-To chain by its own grammar rather than by
# whitespace — see `parse_message_ids`.
_MSG_ID_RE = re.compile(r"<[^>\s]+>")


def parse_message_ids(value: str | None) -> list[str]:
    """The message ids in a References / In-Reply-To chain, in order.

    Splitting on whitespace is the obvious implementation and it is wrong for a
    header that arrived RFC 2047-encoded. Decoding is required to read one at
    all (Q-encoding writes a space as ``_``), but decoding *also* discards the
    linear whitespace between adjacent encoded-words, because RFC 2047 says that
    whitespace is not part of the value. For an identifier header it is the
    delimiter, so where the sender folded decides what survives:

    - fold inside an id (what production sent) — the halves rejoin correctly,
      and only concatenation gets the id back
    - fold at an id boundary — the two ids glue into ``<a@x><b@y>``, which no
      whitespace split can separate

    Both are real, so neither "join the chunks" nor "split on whitespace" is
    right on its own. The angle brackets are the grammar, and reading them is
    what handles both shapes with one rule.

    Falls back to whitespace splitting when nothing is bracketed, so a
    non-conforming sender emitting bare ids is no worse off than before.

    An id holding a raw 8-bit byte is left out: it reaches here as a lone
    surrogate, which SQLite cannot bind, and no recorded id has one.
    """
    if not value:
        return []
    ids = _MSG_ID_RE.findall(value) or value.split()
    return [i for i in ids if not any("\ud800" <= c <= "\udfff" for c in i)]


def match_thread(conn, email) -> "db.SentEmail | None":
    """Return the ``sent_emails`` row this inbound email replies to, or None.

    References first, because it is the fuller chain: the last reference (the
    most likely direct parent), then any reference. In-Reply-To is then tried on
    its own.

    That fallback is not redundant. References does **not** subsume In-Reply-To
    — the two are separate headers written by the sender, and one can arrive
    unusable while the other names our message exactly. A long thread whose
    References came back as a run of RFC 2047 encoded-words is the case that
    forced this: nothing in it could be compared to a message id, while
    In-Reply-To was clean and pointed straight at the row. Reading only
    References dropped the reply — no owner resolved means no task and no
    notification on any surface, which is silent by construction.

    Both headers are sender-controlled and neither is evidence of identity. That
    is unchanged by widening to the second one: a sender able to put an id in
    References could always put the same id in In-Reply-To. Everything that
    guards the thread route still applies — the caller drops a matched row whose
    ``user_id`` isn't the resolved user, and an untrusted sender still meets the
    confirmation gate.
    """
    ref_ids = parse_message_ids(getattr(email, "references", None))
    if ref_ids:
        match = db.find_sent_email_by_message_id(conn, ref_ids[-1])
        if match:
            return match
        match = db.find_sent_email_by_references(conn, ref_ids)
        if match:
            return match

    # One id per RFC 5322, but a non-conforming sender can emit several, so this
    # arm takes the `IN (…)` lookup rather than the single-id one. The two arms
    # therefore tie-break differently on duplicate `sent_emails.message_id` rows
    # (this one by most recent, the arm above arbitrarily) — deliberate, and
    # noted because it is the kind of asymmetry a later refactor flattens.
    irt_ids = parse_message_ids(getattr(email, "in_reply_to", None))
    if irt_ids:
        match = db.find_sent_email_by_references(conn, irt_ids)
        if match:
            return match

    return None


# ASCII-only case folding, for the one comparison that is a security boundary.
# `str.lower()` applies the full Unicode case mapping, under which U+212A KELVIN
# SIGN folds to "k" — so `Kelvin@corp.example` would equal `kelvin@corp.
# example` and a stranger at the correspondent's domain would read as the
# correspondent. RFC 5321 makes the local part case-sensitive anyway; lowercasing
# it at all is a convention, and the widest reading of that convention is the
# wrong default here. Deliberately stricter than `is_trusted_email_sender` and
# `sender_claims_to_be_user`, which stay on `.lower()`: this predicate fails
# closed, so divergence costs one confirmation prompt, while theirs would grant.
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _ascii_fold(addr: str) -> str:
    return addr.strip().translate(_ASCII_LOWER)


def thread_reply_from_correspondent(sent: "db.SentEmail | None", sender: str | None) -> bool:
    """Whether ``sender`` is an address the bot actually wrote to on ``sent``.

    Read by the inbound confirmation gate (ISSUE-234). ``match_thread`` answers
    "which thread is this"; this answers "may this execute", and they need
    different evidence. The Message-ID that resolves the thread is a bearer
    token, not a secret: it is disclosed to everyone Cc'd, everyone the thread
    is forwarded to (most clients preserve ``References``), every relay and
    backup in the path, and to a public archive if the bot ever mails a list.
    Reusing possession of it as the authorization answer hands an ungated agent
    channel to all of them. The envelope sender is a second, independent piece
    of evidence — weak on its own, but it is the one the forwarded / leaked /
    hijacked case fails.

    **Exact address, never the domain.** The obvious relaxation is to accept any
    sender at a domain we wrote to, and it is wrong twice over: the population a
    leaked Message-ID reaches first is the correspondent's own colleagues and
    shared mailboxes, which is exactly the set a domain match waves through, and
    a correspondent on a large provider would extend the credential to every
    account on it. A different mailbox at the same domain is a real
    correspondent often enough to be worth one confirmation prompt, and ``!trust``
    settles it permanently. So there is no domain comparison here at all — and if
    one is ever added it must be equality rather than a suffix test, or
    ``b.com.evil.example`` becomes a match.

    Compared against the matched row alone, not every ``sent_emails`` row in the
    ``References`` chain. Widening to the chain would let a sender who legitimately
    holds one thread's id add a leaked id from another and inherit that thread's
    ``conversation_token`` and ``origin_target`` — the routing payload is the thing
    worth stealing here, so the sender is checked against the row that supplies it.

    **``to_addr`` is the To line only.** No writer records Cc: the skill's
    ``reply-all`` sends to a Cc list and stores ``orig.sender``, and
    ``outbound_drafts`` joins ``to_addrs`` while holding ``cc_addrs`` beside it.
    So a party the bot genuinely wrote to, on the Cc line, reads as a third party
    here and meets one prompt. Accepted rather than papered over: recording the
    full recipient set is a schema change, the miss is one confirmation that
    ``yes trust`` settles, and the alternative — assuming Cc is covered — would
    describe a guarantee the data cannot make.

    Fails closed: no row, no recipient string, or an unparseable address is not a
    match.
    """
    if sent is None or not sender:
        return False

    sender_addr = _ascii_fold(parseaddr(sender)[1])
    if "@" not in sender_addr:
        return False

    for _display_name, addr in getaddresses([sent.to_addr or ""]):
        if _ascii_fold(addr) == sender_addr:
            return True
    return False


def _report_owner(conn, email) -> str:
    """Whose a delivery report is: the user the mail it returns was sent for.

    A report carries that mail's text, so one nobody can be named for is
    private and never shared. When the report says which mail it is about, that
    alone decides: the thread's other ids may be another user's.
    """
    if conn is not None:
        reported = getattr(getattr(email, "marks", None), "reported_id", None)
        match = (
            db.find_sent_email_by_references(conn, [reported]) if reported
            else match_thread(conn, email)
        )
        if match:
            return match.user_id
    return _REPORT_PRIVATE_OWNER


def resolve_email_owner(config: Config, conn, email) -> str | None:
    """Resolve the owning user_id for an inbound email, or None if unowned.

    Precedence mirrors ``poll_emails``: signup tags, then the thread room,
    then plus-address → sender-match → thread-match, with a delivery report
    placed after plus-address by the mail it returns. ``None`` means the mail
    belongs to no configured user — the *shared pool* (mail sent to the bare
    bot address by a stranger, or a plus tag for a user who isn't configured).

    ``conn`` may be ``None`` (e.g. a caller without DB access); the thread-room
    and thread arms are skipped in that case. A database error propagates: a
    read that cannot place the mail must not call it shared.
    """
    tails = signup_recipient_tails(config, email)
    # Only an exact user ID with a plus sign may use the ordinary mailbox.
    # Known signup tags stay private after they close or while they are pending.
    for tail in tails:
        if config.resolve_user_id(tail) is None:
            return _SIGNUP_PRIVATE_OWNER
        if conn is not None and conn.execute(
            "SELECT 1 FROM signup_tags WHERE tag = ?", (tail,),
        ).fetchone() is not None:
            return _SIGNUP_PRIVATE_OWNER
    if conn is not None:
        from istota.transport.email.threads import routed_thread_room

        routed = routed_thread_room(conn, config, email, getattr(email, "sender", None))
        if routed is not None:
            return routed[1]
    uid = extract_user_from_recipient(config, email)
    if uid:
        return uid
    # Unknown or closed double tags are never part of the shared mailbox.
    if tails:
        return _SIGNUP_PRIVATE_OWNER

    # Before the sender, since a mail server may write a report under a user's
    # own address.
    marks = getattr(email, "marks", None)
    if getattr(marks, "report", False):
        return _report_owner(conn, email)

    sender = getattr(email, "sender", "") or ""
    uid = config.find_user_by_email(sender)
    if uid:
        return uid
    if getattr(marks, "null_path", False) or (
        parseaddr(sender)[1].split("@")[0].lower() in _REPORT_SENDERS
    ):
        return _report_owner(conn, email)

    if conn is not None:
        match = match_thread(conn, email)
        if match:
            return match.user_id

    return None


def owner_in_scope(owner: str | None, scope: str, user_id: str) -> bool:
    """Scope-membership test.

    - ``mine``:   the mail is owned by ``user_id``.
    - ``shared``: the mail is owned by nobody (the shared pool).
    - ``all``:    ``mine`` ∪ ``shared``.

    Mail owned by *another* user is never in scope, in any mode. There is no
    scope value that returns another user's mail.
    """
    if scope == "mine":
        return owner == user_id
    if scope == "shared":
        return owner is None
    # "all" (default)
    return owner is None or owner == user_id
