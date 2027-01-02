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

Those rules read the rooms, users and addresses of the moment, and all three
change while a mail is still in the mailbox. ``processed_emails.user_id`` is
what the poll decided when the mail came in, so a mail that had an owner never
becomes shared (ISSUE-1488); ``resolve_email_owner`` has the order.

In catch-all mode every address at the bot's domain is Istota's, and
``classify_recipient`` says which kind a message was sent to: an alias, a user,
the bot, the shared address, or an address nobody has. It is the one reading of
those rules, for the poll and the reads alike.

The email object passed to these helpers is duck-typed: it only needs
``sender`` (str), ``to`` / ``cc`` (iterables of address strings), and
``references`` / ``in_reply_to`` (str | None, both read via ``getattr`` so a
caller carrying neither still works), and ``delivered_to``, the headers the
server names the envelope recipient in. Both the imap-tools ``Email`` returned by
``skills.email.read_email`` and the enriched ``EmailEnvelope`` satisfy this.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from email.utils import getaddresses, parseaddr

from istota import db
from istota.config import Config, EmailConfig, is_admin_with_stored_users, stored_user_ids
from istota.mail.aliases import get_alias_by_address, sent_as_alias
from istota.mail.probe import is_probe_message

logger = logging.getLogger("istota.mail.ownership")

_SIGNUP_PRIVATE_OWNER = "\x00signup-private"
_REPORT_PRIVATE_OWNER = "\x00delivery-report"
_FORMER_PRIVATE_OWNER = "\x00former-owner"
_UNKNOWN_TAG_PRIVATE_OWNER = "\x00unknown-plus-tag"
_ALIAS_PRIVATE_OWNER = "\x00alias"
_OWN_DOMAIN_PRIVATE_OWNER = "\x00own-domain"
_UNNAMED_PRIVATE_OWNER = "\x00unnamed-recipient"
_UNSHARED_PRIVATE_OWNER = "\x00not-shared"

#: `resolve_email_owner` of mail every user reads: sent to `[email]
#: shared_address`. Said outright, so that None never means it.
SHARED_OWNER = "\x00shared"

_REPORT_SENDERS = ("mailer-daemon", "postmaster")

#: `Recipient.kind`. An alias (whatever its status) and an unknown address are
#: alias traffic; the bot's address and a user's are where a request is sent;
#: mail to the shared one is for everybody to read and asks nothing.
ALIAS, USER, BOT, RESERVED, UNKNOWN = "alias", "user", "bot", "reserved", "unknown"
SHARED = "shared"
#: `Recipient.source` for an address found in To or Cc rather than in a header
#: the server wrote.
TO_CC = "to_cc"

#: `processed_emails.routing_method` of mail that is no user's mailbox mail. The
#: row keeps it private once the alias, or catch-all mode, is gone.
PRIVATE_ROUTES = frozenset({
    "alias", "alias_unknown", "alias_revoked", "alias_orphaned", "alias_off",
    "alias_throttled", "alias_feed_unavailable", "reserved", "own_domain", "probe",
})
#: `processed_emails.routing_method` of mail filed as everybody's.
SHARED_ROUTE = "shared"
#: And of an automatic reply (`is_automatic_reply`), which is its user's mail and
#: asks nothing either.
AUTO_REPLY_ROUTE = "auto_reply"


@dataclass(frozen=True)
class Recipient:
    """Whom a message is for: the address that decided, and where it was."""

    kind: str
    address: str | None = None  # lowercased; None when nothing named the domain
    source: str | None = None  # a header's name, or `TO_CC`
    user_id: str | None = None  # the user the address names, if it names one


# An unquoted local part (RFC 5322 dot-atom, at the length RFC 5321 allows).
_DOT_ATOM = re.compile(r"(?=.{1,64}\Z)[\w!#$%&'*+/=?^`{|}~-]+(?:\.[\w!#$%&'*+/=?^`{|}~-]+)*", re.ASCII)


def _bare_address_holder(email: EmailConfig, user_id: str) -> str | None:
    """Who answers at ``{user_id}@{bot_domain}`` before any user can, or None."""
    local = user_id.lower()
    if local == email.bot_local_part:
        return "the bot's own address"
    if local in email.alias.reserved_local_parts:
        return "an address the mail server keeps for itself"
    return None


def shared_mail_address(email: EmailConfig) -> str | None:
    """The address whose mail every user can read, or None when there is none."""
    bot = email.bot_local_part
    if not email.shared_address or not bot or not email.bot_domain:
        return None
    if email.catchall_domain:
        return f"{email.shared_address}@{email.bot_domain}"
    return None if "+" in bot else f"{bot}+{email.shared_address}@{email.bot_domain}"


def is_shared_address(email: EmailConfig, address: str | None) -> bool:
    """Whether an addr-spec is the shared address. In catch-all mode the plus
    spelling is too, as it is for a user."""
    shared = shared_mail_address(email)
    if shared is None or not address:
        return False
    return address.lower() in (
        shared, f"{email.bot_local_part}+{email.shared_address}@{email.bot_domain}",
    )


def user_id_refusal(email: EmailConfig, user_id: str) -> str | None:
    """Why a user may not be created under ``user_id``, or None.

    Every path that creates a user asks this. One who exists already is never
    refused: they keep the plus address (`taken_user_ids_warning`), and the
    shared address is what the loader drops (`config._drop_taken_shared_address`).
    """
    if email.shared_address and user_id.lower() == email.shared_address:
        return (
            f"{user_id!r} cannot be a user ID: it is [email] shared_address, "
            "and every user can read the mail sent there"
        )
    holder = _bare_address_holder(email, user_id) if email.catchall_domain else None
    if holder is None:
        return None
    return (
        f"{user_id!r} cannot be a user ID while [email] catchall_domain is on: "
        f"{user_id.lower()}@{email.bot_domain} is {holder}"
    )


def taken_user_ids_warning(email: EmailConfig, user_ids: Iterable[str]) -> str | None:
    """Names the users whose id `user_id_refusal` would refuse today, or None."""
    taken = sorted(
        user_id for user_id in user_ids
        if email.catchall_domain and _bare_address_holder(email, user_id)
    )
    if not taken:
        return None
    return (
        f"[email] catchall_domain: {', '.join(map(repr, taken))} cannot have an address of the form "
        f"user@{email.bot_domain}, since that is the bot's own or one the mail server keeps for "
        "itself. Such a user keeps the plus address"
    )


def has_bare_address(config: Config, user_id: str) -> bool:
    """Whether ``{user_id}@{bot_domain}`` is this user's in catch-all mode.

    Not when it is the bot's address or a plus address of it, one the mail
    server answers itself, or no address at all. Such a user keeps the plus form.
    """
    local, bot = user_id.lower(), config.email.bot_local_part
    return (
        _DOT_ATOM.fullmatch(local) is not None
        and not local.startswith(bot + "+")
        and _bare_address_holder(config.email, user_id) is None
    )


def _user_at(config: Config, local: str) -> str | None:
    """The user whose bare address has ``local`` before the @. An id may hold a
    plus sign, so the whole is compared before the part in front of a tag."""
    for candidate in (local, local.partition("+")[0]):
        user_id = config.resolve_user_id(candidate)
        if user_id is not None and has_bare_address(config, user_id):
            return user_id
    return None


def domain_address(email: EmailConfig, address: str | None) -> str | None:
    """``address`` lowercased when it is a plain address at the bot's domain, else None.

    What a caller sends as is this value and never the one it was given, so
    nothing a header would read as more than one address gets through.
    """
    address = (address or "").strip()
    local, _, domain = address.lower().rpartition("@")
    if not address.isascii() or not email.bot_domain or domain != email.bot_domain:
        return None
    return f"{local}@{domain}" if _DOT_ATOM.fullmatch(local) else None


def may_send_as(config: Config, conn, user_id: str, address: str) -> str | None:
    """What ``address`` is to ``user_id`` when their mail may leave from it:
    `USER` for their own address at the bot's domain, `ALIAS` for a live alias
    of theirs, else None. The bot's own address is not asked about here.

    The domain vouches for whatever stands in From, so all else is nobody's:
    a revoked alias, another user's, a reserved name, one nobody has. An alias
    comes first, as in `classify_recipient`: the address is its owner's even
    when a user of that id is made later.
    """
    canonical = domain_address(config.email, address)
    if not config.email.catchall_domain or canonical is None or user_id not in config.users:
        return None
    alias = get_alias_by_address(conn, canonical)
    if alias is not None:
        return ALIAS if alias.user_id == user_id and alias.status == "live" else None
    local = canonical.partition("@")[0]
    return USER if local == user_id.lower() and _user_at(config, local) == user_id else None


def user_address(config: Config, conn, user_id: str) -> str | None:
    """``user_id``'s own address at the bot's domain, or None where their mail
    may not leave from one."""
    if config.email.send_as == "off" or user_id not in config.users:
        return None
    own = f"{user_id.lower()}@{config.email.bot_domain}"
    return own if may_send_as(config, conn, user_id, own) == USER else None


def no_user_address_reason(config: Config, conn, user_id: str) -> str:
    """Why `user_address` has none for ``user_id``, for an admin; '' where it has."""
    if user_address(config, conn, user_id) is not None:
        return ""
    if not config.email.catchall_domain:
        return "[email] catchall_domain is off, so the account has no address of its own"
    if config.email.send_as == "off":
        return "[email] send_as is off, so everything leaves from the bot's address"
    return f"{user_id.lower()}@{config.email.bot_domain} is an alias or a name no account can have"


def _domain_recipient(config: Config, source: str, address: str) -> Recipient | None:
    """What one address at the bot's domain is, aliases aside; None elsewhere."""
    local, _, domain = address.rpartition("@")
    if not local or domain != config.email.bot_domain:
        return None
    bot = config.email.bot_local_part
    if local == bot:
        return Recipient(BOT, address, source)
    if local.startswith(bot + "+"):
        user_id = config.resolve_user_id(local[len(bot) + 1:])
        if user_id is None and is_shared_address(config.email, address):
            return Recipient(SHARED, address, source)
        return Recipient(BOT, address, source, user_id)
    user_id = _user_at(config, local)
    if user_id is not None:
        return Recipient(USER, address, source, user_id)
    if is_shared_address(config.email, address):
        return Recipient(SHARED, address, source)
    reserved = local in config.email.alias.reserved_local_parts
    return Recipient(RESERVED if reserved else UNKNOWN, address, source)


def _named_addresses(email) -> Iterator[tuple[str, str]]:
    """``(source, address)`` for every address a message was sent to, lowercased,
    the server's headers first. One that SQLite cannot bind is left out."""
    named = list(getattr(email, "delivered_to", ()) or ())
    for value in list(getattr(email, "to", ()) or ()) + list(getattr(email, "cc", ()) or ()):
        named.append((TO_CC, value))
    for source, value in named:
        for _, address in getaddresses([value]):
            if "@" in address and not _has_raw_byte(address):
                yield source, address.lower()


def classify_recipient(config: Config, conn, email) -> Recipient | None:
    """Whom ``email`` is for. First match wins:

    1. An alias, wherever it is named and whatever its status.
    2. A user's address in one of the server's headers.
    3. The shared address, wherever it is named, when no address names a user.
    4. The bot's or a user's address in To or Cc: the first that names a user,
       else the bot's.
    5. A reserved address, then any other at the domain.
    6. The bot, with a header or nothing as the source. The mail reached the
       box and does not say how, so it may have been sent to an alias.

    With catch-all mode off only the first and the third are asked, and None is
    every other mail: the server may still deliver an alias's, and the domain
    is not Istota's. ``conn`` None leaves the first out.
    """
    named = list(_named_addresses(email))
    if conn is not None:
        for source, address in named:
            if get_alias_by_address(conn, address) is not None:
                return Recipient(ALIAS, address, source)
    catchall = config.email.catchall_domain
    if not catchall:
        if shared_mail_address(config.email) is None:
            return None
        named = [(s, a) for s, a in named if same_mailbox(a, config.email.bot_email)]

    found = [
        recipient for source, address in named
        if (recipient := _domain_recipient(config, source, address)) is not None
    ]
    in_headers = [r for r in found if r.source != TO_CC]
    for recipient in in_headers:
        if recipient.kind == USER:
            return recipient
    shared = next((r for r in found if r.kind == SHARED), None)
    if shared is not None:
        in_to = [r for r in found if r.user_id is not None and r.source == TO_CC]
        # A header names an owner by the bare address only (`exact_recipient_users`).
        user = next(iter(in_to), None) or next((r for r in found if r.kind == USER), None)
        if user is None:
            return shared
        return user if catchall else None
    if not catchall:
        return None
    addressed = [r for r in found if r.source == TO_CC and r.kind in (USER, BOT)]
    if addressed:
        return next((r for r in addressed if r.user_id is not None), addressed[0])
    for kind in (RESERVED, UNKNOWN):
        for recipient in found:
            if recipient.kind == kind:
                return recipient
    return next(iter(in_headers), Recipient(BOT))


def sent_from_own_domain(config: Config, sender: str | None) -> bool:
    """Whether a message claims a sender at the bot's domain in catch-all mode.

    Nobody has a mailbox there, so it is Istota's own mail come back or a
    forgery. The server's delivery reports are neither, and are told by the
    address alone: the sender writes every other sign of one.
    """
    if not config.email.catchall_domain:
        return False
    local, _, domain = parseaddr(sender or "")[1].lower().rpartition("@")
    return domain == config.email.bot_domain and local not in _REPORT_SENDERS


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
    """Whether an address of the bot's (`is_bot_address`) is in the To line.

    Email's explicit address for the speech gate: in To the bot is being asked,
    in Cc it is only listening. The shared address asks nothing. A display-name
    form is parsed, and local part and domain compare case-insensitively.
    """
    return any(
        is_bot_address(config, address) and not is_shared_address(config.email, address)
        for _, address in getaddresses(list(getattr(email, "to", ()) or ()))
    )


def same_mailbox(address: str | None, own: str | None) -> bool:
    """Whether an addr-spec is ``own`` or a plus address of it."""
    if "@" not in (own or "") or "@" not in (address or ""):
        return False
    own_local, own_domain = own.lower().rsplit("@", 1)
    local, domain = address.lower().rsplit("@", 1)
    return domain == own_domain and (local == own_local or local.startswith(own_local + "+"))


def is_bot_address(config: Config, address: str) -> bool:
    """Whether an addr-spec is Istota's: the bot's address or a plus address of
    it, and in catch-all mode any address at its domain."""
    if config.email.catchall_domain:
        local, _, domain = (address or "").lower().rpartition("@")
        return bool(local) and domain == config.email.bot_domain
    return same_mailbox(address, config.email.bot_email)


def extract_user_from_recipient(config: Config, email) -> str | None:
    """The user a message was addressed to, or None: the first of
    `exact_recipient_users`. An unknown plus tag is logged and names no owner;
    `resolve_email_owner` keeps such mail from everybody.
    """
    users = exact_recipient_users(config, email)
    return users[0] if users else None


def exact_recipient_users(config: Config, email) -> list[str]:
    """All configured users named by an address of their own in To or Cc:
    ``bot+{user_id}@``, and in catch-all mode ``{user_id}@`` too.

    A user the server's own header names comes before them, since the mail was
    delivered for that one whatever To says.
    """
    if not config.email.bot_email or "@" not in config.email.bot_email:
        return []

    bot_local, bot_domain = config.email.bot_email.split("@", 1)

    pattern = re.compile(
        rf"^{re.escape(bot_local)}\+(.+)@{re.escape(bot_domain)}$",
        re.IGNORECASE,
    )

    users: list[str] = []
    delivered = classify_recipient(config, None, email)
    if delivered is not None and delivered.kind == USER and delivered.user_id:
        users.append(delivered.user_id)
    for addr in list(getattr(email, "to", ()) or ()) + list(getattr(email, "cc", ()) or ()):
        match = pattern.match(addr)
        if match and is_shared_address(config.email, addr) and (
            config.resolve_user_id(match.group(1)) is None
        ):
            continue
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
        elif config.email.catchall_domain:
            named = _domain_recipient(config, TO_CC, parseaddr(addr)[1].lower())
            if named is not None and named.user_id and named.user_id not in users:
                users.append(named.user_id)
    return users


def _has_raw_byte(value: str) -> bool:
    """Whether a header value holds an undecoded byte, which SQLite cannot bind."""
    return any("\ud800" <= c <= "\udfff" for c in value)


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
    return [i for i in ids if not _has_raw_byte(i)]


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

    A mail sent as an alias is left out (`aliases.sent_as_alias`): an answer to
    one is a stranger's mail, wherever it is sent.
    """
    ref_ids, irt_ids = (
        parse_message_ids(getattr(email, name, None)) for name in ("references", "in_reply_to")
    )
    as_alias = sent_as_alias(conn, [*ref_ids, *irt_ids])
    ref_ids, irt_ids = ([i for i in ids if i not in as_alias] for ids in (ref_ids, irt_ids))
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


def _from_mail_server(email) -> bool:
    """Whether the sender is the name a mail server writes its reports under."""
    sender = parseaddr(getattr(email, "sender", "") or "")[1]
    return sender.split("@")[0].lower() in _REPORT_SENDERS


def is_automatic_reply(email, *, sent_here: Callable[[list[str]], bool]) -> bool:
    """Whether a program answered with ``email``: an absence notice, a receipt.

    Read off its headers (`mail.marks`), which are the sender's own word; one who
    forges them keeps only their own mail from being answered. ``auto-generated``
    is also what notifications and help desks put on mail, a person's answer
    included, so it counts only beside a responder's other signs and when the
    mail answers one that went out from the mailbox: ``sent_here`` says whether
    any of the Message-IDs it names did. A delivery report says ``auto-replied``
    too and is none.
    """
    marks = getattr(email, "marks", None)
    if marks is None or marks.report or _from_mail_server(email):
        return False
    if marks.auto_reply:
        return True
    # Newest first, for a caller that asks about a few only.
    named = list(dict.fromkeys([
        *parse_message_ids(getattr(email, "in_reply_to", None)),
        *reversed(parse_message_ids(getattr(email, "references", None))),
    ]))
    return marks.auto_generated and bool(named) and sent_here(named)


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


def _same_sender(stored: str | None, sender: str | None) -> bool:
    def address(value):
        return _ascii_fold(parseaddr(value or "")[1] or value or "")

    return address(stored) == address(sender)


def _own_rows(conn, email) -> tuple:
    """The ledger row under this message's UID, or None, and every row with its
    Message-ID and sender, oldest first. `_own_record` says what each proves."""
    sender = getattr(email, "sender", None)
    same_id = [
        row for message_id in parse_message_ids(getattr(email, "message_id", None))[:1]
        for row in conn.execute(
            "SELECT id, uidvalidity, user_id, sender_email, routing_method FROM processed_emails "
            "WHERE message_id = ? ORDER BY id", (message_id,),
        ) if _same_sender(row["sender_email"], sender)
    ]
    uid, uidvalidity = getattr(email, "id", None), getattr(email, "uidvalidity", 0)
    filed = conn.execute(
        "SELECT id, uidvalidity, user_id, sender_email, routing_method FROM processed_emails "
        "WHERE uidvalidity = ? AND email_id = ?", (uidvalidity, str(uid)),
    ).fetchone() if uid and uidvalidity else None
    if filed is not None and not _same_sender(filed["sender_email"], sender):
        filed = None
    return filed, same_id


def _filed_private(conn, email) -> bool:
    """Whether the poll filed this message under one of `PRIVATE_ROUTES`, now or
    before the mailbox was renumbered. Another copy's row counts only for a
    message with none of its own."""
    filed, rows = _own_rows(conn, email)
    if filed is not None:
        rows = [filed] + [
            row for row in rows
            if row["uidvalidity"] != filed["uidvalidity"] and row["id"] < filed["id"]
        ]
    return any(row["routing_method"] in PRIVATE_ROUTES for row in rows)


def _filed_shared(conn, email) -> bool | None:
    """Whether the poll filed this message as sent to the shared address, or
    None when it has not filed it or could not read it.

    Another copy's row in the same namespace says nothing about this one. A row
    from before the mailbox was renumbered does.
    """
    filed, same_id = _own_rows(conn, email)
    uidvalidity = getattr(email, "uidvalidity", 0)
    rows = [filed] if filed is not None else [
        row for row in same_id if row["uidvalidity"] != uidvalidity
    ]
    routes = {row["routing_method"] for row in rows} - {"read_error"}
    return SHARED_ROUTE in routes if routes else None


def _own_record(conn, email, *, filing: bool = False) -> str | None:
    """The user the poll filed this very message under, or None.

    The row under its UID, which the mail server assigned. A UID counts only
    inside its folder and namespace, so the sender has to agree as well. Rows
    with its Message-ID and sender are the same message from before the mailbox
    was renumbered, and those come first: the renumbered mail was filed again
    by the rules of that day. Within one namespace they are other copies, each
    with an owner of its own. A mail with no row of its own (another folder)
    takes the earliest of them, unless the poll is ``filing`` it now.
    """
    filed, same_id = _own_rows(conn, email)
    uidvalidity = getattr(email, "uidvalidity", 0)
    if filed is None:
        return next((
            row["user_id"] for row in same_id
            if not (filing and row["uidvalidity"] == uidvalidity)
        ), None)
    before = [
        row["user_id"] for row in same_id
        if row["user_id"] and row["uidvalidity"] != uidvalidity and row["id"] < filed["id"]
    ]
    if before and filed["user_id"] not in before:
        return before[0]
    return filed["user_id"]


def _referenced_record(conn, email) -> str | None:
    """The user a mail this one names was filed under, or None. Root first, as
    `threads.find_thread_room` reads a thread.

    The sender writes these ids, so they only ever place the mail that carries
    them. For each id the first mail to arrive under it decides, owned or not:
    a later mail sent with a known id takes no thread over.
    """
    for value in (getattr(email, "references", None), getattr(email, "in_reply_to", None)):
        for message_id in parse_message_ids(value):
            row = conn.execute(
                "SELECT user_id FROM processed_emails WHERE message_id = ? "
                "ORDER BY id LIMIT 1", (message_id,),
            ).fetchone()
            if row is not None and row["user_id"]:
                return row["user_id"]
    return None


def _answers_alias(conn, email) -> bool:
    """Whether a mail names one that was sent as an alias."""
    return bool(sent_as_alias(conn, [
        message_id for name in ("references", "in_reply_to")
        for message_id in parse_message_ids(getattr(email, name, None))
    ]))


def _hostless_thread(conn, config: Config, email) -> str | None:
    """Who to file mail under on a thread room whose host is no user: the
    host's id, `db.REMOVED_MAIL_OWNER` where none is left, None off a room."""
    from istota.transport.email.threads import find_thread_room

    room = find_thread_room(conn, config, email)
    if room is None or room.host in config.users:
        return None
    return room.host or db.REMOVED_MAIL_OWNER


def _thread_owner(conn, config: Config, email) -> str | None:
    """Whose the thread is that a mail names by its ids, or None: the sender of
    the mail it answers, a private sentinel for one sent as an alias, else the
    user an earlier mail was filed under."""
    match = match_thread(conn, email)
    if match:
        return match.user_id
    if _answers_alias(conn, email):
        return _ALIAS_PRIVATE_OWNER
    recorded = _referenced_record(conn, email) or _hostless_thread(conn, config, email)
    if recorded:
        return recorded if recorded in config.users else _FORMER_PRIVATE_OWNER
    return None


def answers_removed_mail(conn, email) -> bool:
    """Whether a mail answers one the bot sent for an account that is gone.

    A plus address then names nobody: the id in it may be a new account's, and
    the conversation is not.
    """
    sent = match_thread(conn, email) if conn is not None else None
    return sent is not None and sent.user_id == db.REMOVED_MAIL_OWNER


def recorded_owner(config: Config, conn, email) -> str | None:
    """Who the poll files a mail under that it can route to nobody: the owner
    of an earlier record of it, else of the mail the bot sent that it answers,
    else of its thread.

    The value as stored, which may name an account that is gone. With it, the
    next reply on the thread finds a record even when it names only this mail.
    """
    sent = match_thread(conn, email)
    found = _own_record(conn, email, filing=True) or (sent.user_id if sent else None)
    if found or _answers_alias(conn, email):
        return found
    return (
        _referenced_record(conn, email) or _hostless_thread(conn, config, email)
    )


def _has_plus_tag(config: Config, email) -> bool:
    bot = _ascii_fold(config.email.bot_email or "")
    addresses = list(getattr(email, "to", ()) or ()) + list(getattr(email, "cc", ()) or ())
    return any(
        same_mailbox(address, bot) and _ascii_fold(address) != bot
        for _, address in getaddresses(addresses)
    )


def resolve_email_owner(config: Config, conn, email) -> str | None:
    """Resolve the owning user_id for an inbound email, or None if unowned.

    ``None`` is mail to the bot's address that never had an owner, which only an
    admin reads. `SHARED_OWNER` is mail to the shared address, which every user
    reads. A private sentinel, in no user's scope, is mail that had an owner who
    is gone, or that nobody can be named for.

    Before every rule below: mail to an alias, a reserved address or an unknown
    one (`classify_recipient`), mail the poll filed as such, a probe's
    (`mail.probe`), and mail that claims a sender at the bot's own domain are
    private. An alias's is read
    through its store. Then first match wins:

    1. Signup tags.
    2. The user the message was filed under when it came in. A room made since,
       or an address or id that is another user's by now, does not move it. Not
       for a delivery report: the poll files one by its thread.
    3. The poll's rules, for mail it has not filed: thread room, plus-address,
       delivery report (by the mail it returns), sender-match, thread-match on
       the bot's own sends.
    4. Private: an answer to a mail sent as an alias. Else the user an earlier
       mail it names was filed under. Last of the rules that name somebody,
       since the sender writes those ids.
    5. Private: a thread room whose host is no user, a plus tag that names none,
       and in catch-all mode all that does not name the bot in To or Cc.

    Mail to the shared address (`SHARED`) goes by the same order, less the
    sender: whoever sends it there shares it. That holds for a mail between a
    user and Istota alone even on a thread of the user's own. What the poll
    filed as shared stays so while the address is; once it is gone, nobody
    else gets to read that mail.

    ``conn`` may be ``None`` (e.g. a caller without DB access); the arms that
    read the database are skipped in that case. A database error propagates: a
    read that cannot place the mail must not call it shared.
    """
    def still_a_user(recorded: str) -> str:
        return recorded if recorded in config.users else _FORMER_PRIVATE_OWNER

    recipient = classify_recipient(config, conn, email)
    if recipient is not None and recipient.kind in (ALIAS, RESERVED, UNKNOWN):
        return _ALIAS_PRIVATE_OWNER
    if conn is not None and (_filed_private(conn, email) or is_probe_message(conn, email)):
        return _ALIAS_PRIVATE_OWNER
    if sent_from_own_domain(config, getattr(email, "sender", None)):
        return _OWN_DOMAIN_PRIVATE_OWNER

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

    sender = getattr(email, "sender", "") or ""
    sender_user = config.find_user_by_email(sender)
    shared = recipient is not None and recipient.kind == SHARED
    if shared and (conn is None or same_mailbox(parseaddr(sender)[1], config.email.bot_email)):
        return _UNSHARED_PRIVATE_OWNER
    marks = getattr(email, "marks", None)
    # A `multipart/report` counts whoever sent it, since a mail server may write
    # one under a user's own address. The other two signs do not: a user's
    # automatic reply has the null path too.
    is_report = getattr(marks, "report", False) or (not sender_user and (
        getattr(marks, "null_path", False)
        or _from_mail_server(email)
    ))
    own = _own_record(conn, email, filing=shared) if conn is not None else None
    if own and not is_report:
        return still_a_user(own)
    filed_shared = _filed_shared(conn, email) if conn is not None else None
    if shared and filed_shared and not is_report:
        return SHARED_OWNER

    if conn is not None:
        from istota.transport.email.threads import is_private_mail, routed_thread_room

        routed = routed_thread_room(conn, config, email, getattr(email, "sender", None))
        if routed is not None and not (shared and routed.aside):
            return routed.user_id
    uid = extract_user_from_recipient(config, email)
    if uid:
        if own and own not in config.users:
            return _FORMER_PRIVATE_OWNER
        if sender_user != uid and answers_removed_mail(conn, email):
            return _FORMER_PRIVATE_OWNER
        return uid
    # Unknown or closed double tags are never part of the shared mailbox.
    if tails:
        return _SIGNUP_PRIVATE_OWNER
    if is_report:
        return _report_owner(conn, email)
    if sender_user and not shared:
        return sender_user

    thread_owner = _thread_owner(conn, config, email) if conn is not None else None
    if thread_owner is not None and not (
        shared and thread_owner == sender_user
        and is_private_mail(conn, config, email, sender_user)
    ):
        return thread_owner
    if shared:
        return _UNSHARED_PRIVATE_OWNER if filed_shared is False else SHARED_OWNER
    if filed_shared:
        return _UNSHARED_PRIVATE_OWNER

    if _has_plus_tag(config, email):
        return _UNKNOWN_TAG_PRIVATE_OWNER
    if recipient is not None and (recipient.kind, recipient.source) != (BOT, TO_CC):
        return _UNNAMED_PRIVATE_OWNER
    return None


def reads_bot_mail(config: Config, conn, user_id: str) -> bool:
    """Whether ``user_id`` may read mail to the bot's address that belongs to
    nobody: an admin. The stored users are counted too, so that a config whose
    user registry did not load takes nobody for an install's only user."""
    return is_admin_with_stored_users(
        config, user_id, None if conn is None else stored_user_ids(conn),
    )


def owner_in_scope(
    owner: str | None, scope: str, user_id: str, *, reads_bot_mail: bool,
) -> bool:
    """Scope-membership test.

    - ``mine``:   the mail is owned by ``user_id``.
    - ``shared``: the mail was sent to the shared address.
    - ``bot``:    the mail was sent to the bot's address and is owned by nobody.
    - ``all``:    every one of these.

    ``reads_bot_mail`` is whether the reader may have what ``bot`` holds, which
    is an admin's. The caller says so, since not every reader is a user: under
    ``SYSTEM_IDENTITY`` a config with one user and no admins file would answer
    yes. Mail owned by *another* user is never in scope, in any mode.
    """
    in_scope = {
        "mine": owner == user_id,
        "shared": owner == SHARED_OWNER,
        "bot": owner is None and reads_bot_mail,
    }
    return in_scope[scope] if scope in in_scope else any(in_scope.values())
