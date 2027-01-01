"""Email threads as rooms (multiplayer D6, D10).

A thread with two or more humans besides the bot is a room, and so is a
stranger's first mail at a user's plus-address. Mail between the user and the
bot alone is the user's private email room. Every other mail stays as it was:
a task on a thread hash, mirrored into a room only by the existing routing.

- **The key** is the thread's root `Message-ID`: the first id in References,
  else In-Reply-To, else the message's own. The room binding is
  ``surface='email'``, ``surface_ref=<root>``. A later message finds the room
  through any id in its chain: the root through the binding, any other id
  through the room's stored mail (`processed_emails`, and the bot's own
  replies in `sent_emails`), so a client that keeps only In-Reply-To or trims
  References from the front still lands in it rather than founding a second
  room for the same thread.
- **Minting** happens only on evidence that the thread is the host's: their
  own address is on it, it threads onto a mail the bot sent for them, or it
  reached the bot at their plus-address. A thread the bot starts is minted at
  the send (`register_sent_thread`), with the sent mail as its first row, so
  the first reply finds it like any other. A reply with two or more people on
  it, on a thread sent before that existed, mints at the reply. A stranger's
  mail to ``bot+<user>@`` mints on receipt with one person on it, once the
  untrusted-sender gate admits it (a trusted sender, or the user approving the
  held mail, which mints at the approval: `confirmations.approve`). A held
  mail mints nothing. Rooms are otherwise user-created; this is the second
  system-minted kind after WhatsApp groups, and for the same reason: the
  container already exists on the surface, and the room is its transcript
  rather than a new conversation.
- **Mail between the user and the bot alone** is not a thread: it is a turn
  in the user's private email room (`private_room`, `is_private_mail`), which
  no message threads into (`thread_binding`). So is an aside, mail from the
  host to the bot alone that names one of their threads (`is_aside`).
- **Participants** are the union of From/To/Cc over the thread, bot addresses
  removed. Nobody leaves by being dropped from a Cc: the union is who has read
  the thread. The first message's people are the epoch baseline;
  anyone new on a later message is recorded as a join, which hides nothing
  (#1395).
- **Membership** is the host alone, for good (ISSUE-606). The thread is the
  host's correspondence: another istota user on it is a correspondent like
  anyone else, and the web refuses to add them as a member. Every admitted
  turn runs as the host, with no guest mode
  (`rooms.scopes.is_email_thread_room`), at the reach its author has: the
  host's own at full reach, a correspondent's with all but an allowlist
  withheld (`rooms.scopes.reach_for_task`).
- **Addressed** is decided in code from the message's own headers
  (`intake_facts`, `thread_addressed`). The host's mail: the bot in To, or
  named in the new text (ISSUE-607). Anyone else's: named, or the host not on
  the message, which also marks the task `host_absent`. A correspondent's
  reply-all the host is on and that does not name the bot is recorded only.
- **The reply** is a reply-all to the mail that started the task, less anyone
  a later mail on the thread dropped (`reply_all`), so neither a mail that
  arrives meanwhile nor the union adds a reader. The host's
  own addressed question, from a mail that authenticated, is answered with no
  outbound hold while those people are the ones it was asked in front of
  (`host_asked`).
- **An account nobody reads** (`notifications.keepers.is_kept`) has no holder to
  be on a mail or to write one. Its addresses on a mail say nothing, so every
  admitted mail is addressed and `host_absent`. Mail from one of them is a
  correspondent's, on a thread room even alone with the bot, never an aside and
  never in the private email room. The reply leaves those addresses out.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from email.utils import getaddresses, parseaddr
from typing import TYPE_CHECKING, NamedTuple

from istota import db
from istota.rooms import policy as room_policy
from istota.mail.aliases import sent_as_alias
from istota.mail.ownership import (
    bot_addressed_in_to, is_bot_address, match_thread, parse_message_ids,
)
from istota.notifications.keepers import is_kept
from .. import participants
from .._types import ParticipantRef
from .mail_card import stored_received_mail
from .private_room import is_private_email_ref

if TYPE_CHECKING:
    from ...config import Config

logger = logging.getLogger(__name__)

SURFACE = "email"
#: Humans besides the bot a received thread needs before it is a room. A
#: thread the bot started (`register_sent_thread`, or a reply on one sent
#: before rooms were minted at send) or one written to the user's
#: plus-address needs one besides the user.
MIN_HUMANS = 2

_NAME_MAX = 80
#: Message ids `_thread_behind_private_mail` follows back at most.
_PRIVATE_CHAIN_MAX = 200
#: Display cap on a recorded subject, as `outbound._MAIL_SUBJECT_MAX_CHARS`.
_MAIL_SUBJECT_MAX = 200
_REPLY_PREFIX = re.compile(r"^\s*((re|fwd?)\s*:\s*)+", re.IGNORECASE)
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class ThreadRoom:
    token: str
    #: The root id the room is bound under.
    ref: str
    #: The istota user the thread's mail belongs to.
    host: str
    #: The room was deleted while the bot was switched off in it: only the
    #: switch is left (`db._keep_switch`), so it is always vetoed.
    deleted: bool = False


class RoutedMail(NamedTuple):
    """Where `routed_thread_room` puts a message that names a thread."""

    room: ThreadRoom
    #: The user whose mail it is.
    user_id: str
    #: Written by the host to the bot alone: a turn in their private email
    #: room, which only a `!<bot> off|on` in it takes to the thread.
    aside: bool


@dataclass(frozen=True)
class ReplyAll:
    to: str
    cc: list[str]
    in_reply_to: str | None
    references: str | None
    subject: str


def fold(address: str | None) -> str:
    """An addr-spec as this module compares it: stripped, ASCII-lowercased."""
    return (address or "").strip().translate(_ASCII_LOWER)


def thread_message_ids(email) -> list[str]:
    """Every id the message names, root first."""
    ids: list[str] = []
    for value in (
        getattr(email, "references", None),
        getattr(email, "in_reply_to", None),
        getattr(email, "message_id", None),
    ):
        for mid in parse_message_ids(value):
            if mid not in ids:
                ids.append(mid)
    return ids


def _thread_ids(conn, email) -> list[str]:
    """`thread_message_ids` less the mail sent as an alias, which is on no thread."""
    ids = thread_message_ids(email)
    as_alias = sent_as_alias(conn, ids)
    return [mid for mid in ids if mid not in as_alias]


def thread_room_token(root: str) -> str:
    """The legacy canonical token, retained for migration tooling.

    A digest, never the id: the token reaches task rows, logs and the prompt
    header, and a Message-ID can carry a hostname or a local part.
    """
    digest = hashlib.sha256(f"istota-email-thread-v1\0{root}".encode()).hexdigest()
    return "email-thread-" + digest[:24]


def thread_people(config: "Config", email) -> list[tuple[str, str]]:
    """``(address, display name)`` for each human on this message, From first."""
    raw = [getattr(email, "sender", "") or ""]
    raw += list(getattr(email, "to", ()) or ())
    raw += list(getattr(email, "cc", ()) or ())
    people: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, address in getaddresses(raw):
        address = fold(address)
        if "@" not in address or address in seen or is_bot_address(config, address):
            continue
        seen.add(address)
        people.append((address, " ".join((name or "").split())))
    return people


def thread_binding(conn, token: str | None):
    """The room's email binding when the room is a thread, else None.

    The user's private email room is bound to email too, under its creator's
    own token (`private_room`), and no message threads into it as a thread:
    mail there is the user's alone, and a Message-ID is a bearer token anyone
    on a forward holds.
    """
    room = db.get_room(conn, token) if token else None
    binding = db.get_room_binding(conn, token, SURFACE) if room else None
    if binding is None or is_private_email_ref(binding.surface_ref, room.user_id):
        return None
    return binding


def _thread_at(conn, token: str | None) -> ThreadRoom | None:
    """The thread room under ``token``, or what is left of one deleted while
    the bot was switched off in it (#1381), or None."""
    if not token:
        return None
    if db.get_room(conn, token) is not None:
        binding = thread_binding(conn, token)
        return binding and ThreadRoom(token=token, ref=binding.surface_ref,
                                      host=find_host(conn, token))
    policy = room_policy.get_policy(conn, token)
    if policy is None or policy.vetoed_at is None:
        return None
    binding = db.get_room_binding(conn, token, SURFACE)
    return binding and ThreadRoom(token=token, ref=binding.surface_ref,
                                  host=policy.host_user_id, deleted=True)


def find_thread_room(conn, config: "Config", email) -> ThreadRoom | None:
    """The room this message's thread already is, or None. Reads only.

    A thread whose room was deleted while the bot was switched off in it is
    found too, marked ``deleted``: the switch outlives the room (#1381).
    """
    ids = _thread_ids(conn, email)
    named = {
        mid for value in (getattr(email, "references", None),
                          getattr(email, "in_reply_to", None))
        for mid in parse_message_ids(value) if mid in ids
    }
    for mid in ids:
        token = db.resolve_room_token(conn, SURFACE, mid) or _token_by_stored_mail(
            conn, mid, by_reply=mid in named,
        )
        token = db._canonical_room_token(conn, token, cross_surface=False) if token else None
        room = _thread_at(conn, token)
        if room is not None:
            return room
    return _thread_behind_private_mail(conn, named)


def _thread_behind_private_mail(conn, named: set[str]) -> ThreadRoom | None:
    """The thread an aside or its answer was on, for a mail that names only
    those and none of the thread's own mail (ISSUE-1495).

    Read from the References those mails are stored with. Only a thread of the
    user whose private email room holds them.
    """
    waiting, seen = sorted(named), set(named)
    while waiting and len(seen) <= _PRIVATE_CHAIN_MAX:
        mid = waiting.pop(0)
        for table, column in (("processed_emails", "thread_id"),
                              ("sent_emails", "conversation_token")):
            for row in conn.execute(
                f'SELECT {column} AS token, "references" AS chain, in_reply_to '
                f"FROM {table} WHERE message_id = ? ORDER BY id DESC", (mid,),
            ).fetchall():
                owner = _private_room_owner(conn, row["token"])
                if owner is None:
                    continue
                for value in (row["chain"], row["in_reply_to"]):
                    for earlier in parse_message_ids(value):
                        if earlier in seen:
                            continue
                        seen.add(earlier)
                        waiting.append(earlier)
                        token = (db.resolve_room_token(conn, SURFACE, earlier)
                                 or _token_by_stored_mail(conn, earlier, by_reply=True))
                        token = (db._canonical_room_token(conn, token, cross_surface=False)
                                 if token else None)
                        room = _thread_at(conn, token)
                        if room is not None and room.host == owner:
                            return room
    return None


def _private_room_owner(conn, token: str | None) -> str | None:
    """Whose private email room ``token`` names, or None."""
    token = db._canonical_room_token(conn, token, cross_surface=False) if token else None
    room = db.get_room(conn, token) if token else None
    binding = db.get_room_binding(conn, token, SURFACE) if room else None
    if binding is None or not is_private_email_ref(binding.surface_ref, room.user_id):
        return None
    return room.user_id


def in_switched_off_thread(conn, config: "Config", email) -> bool:
    """Whether this message is on a thread the bot is switched off in (#1377).

    `!<bot> off` ends reads of the thread on request too, as it does for a Talk
    conversation (#1366). An aside is not on the thread. Raises what the reads
    raise; a caller that cannot ask returns no mail, since it cannot see the
    switch.
    """
    from istota.rooms.veto import is_vetoed

    room = find_thread_room(conn, config, email)
    return (room is not None and not is_aside(conn, config, email, room.host)
            and is_vetoed(conn, room.token))


def switched_off_threads(conn, user_id: str) -> list[str]:
    """The tokens of ``user_id``'s own thread rooms that are switched off, those
    whose room they deleted included.

    For a listing to say what it left out. Read from the registry and never
    from the dropped mail: saying that a hit was dropped would say the words
    were written there.
    """
    from istota.rooms.veto import is_vetoed

    rows = conn.execute(
        "SELECT b.room_token FROM room_bindings b "
        "JOIN room_members m ON m.room_token = b.room_token "
        "WHERE b.surface = ? AND m.user_id = ? "
        "UNION SELECT b.room_token FROM room_bindings b "
        "JOIN room_policy p ON p.room_token = b.room_token "
        "WHERE b.surface = ? AND p.host_user_id = ? "
        "AND NOT EXISTS (SELECT 1 FROM rooms r WHERE r.token = b.room_token) "
        "ORDER BY b.room_token",
        (SURFACE, user_id, SURFACE, user_id),
    ).fetchall()
    return [row["room_token"] for row in rows if is_vetoed(conn, row["room_token"])]


def routed_thread_room(
    conn, config: "Config", email, sender: str | None,
) -> RoutedMail | None:
    """The thread a message names, the user whose mail it is, and whether it is
    an aside rather than the thread's mail.

    The one answer the inbound poll files a message under and
    `mail.ownership.resolve_email_owner` scopes reads by, so the two cannot
    disagree about whose correspondence a thread room's mail is (ISSUE-1143).
    None when the message is on no thread room, or its host is not configured.
    """
    room = find_thread_room(conn, config, email)
    if room is None or room.host not in config.users:
        return None
    if is_aside(conn, config, email, room.host):
        return RoutedMail(room, room.host, aside=True)
    user_id = speaking_user(conn, config, room.token, sender) or room.host
    return RoutedMail(room, user_id, aside=False)


def dropped_mail_link(
    conn, room_token: str, sender: str | None, message_id: str | None,
) -> str | None:
    """The Message-ID to file for a mail dropped in a switched-off room.

    A reply that names only this mail is on the thread too. The mail passed no
    gate and its sender chose the id, so the id is kept only from one of the
    thread's people, and never one another mail already holds: it would put
    that mail and its replies in the switched-off room (#1377).
    """
    if not message_id or not is_present(conn, room_token, sender):
        return None
    for table in ("processed_emails", "sent_emails"):
        if conn.execute(
            f"SELECT 1 FROM {table} WHERE message_id = ? LIMIT 1", (message_id,),
        ).fetchone():
            return None
    return message_id


def _token_by_stored_mail(conn, message_id: str, *, by_reply: bool) -> str | None:
    """The thread room a message id was stored under, by us or by the bot.

    ``by_reply`` is that the message names the id in References or In-Reply-To.
    A row for a mail dropped in a switched-off room answers for that only: the
    mail itself is placed by the ids it names, and one that merely carries the
    same Message-ID is somebody else's.
    """
    skip = "" if by_reply else (
        " AND COALESCE(routing_method, '') NOT IN ('room_off', 'room_veto')"
    )
    for table, column in (("processed_emails", "thread_id"),
                          ("sent_emails", "conversation_token")):
        only = skip if table == "processed_emails" else ""
        for row in conn.execute(
            f"SELECT {column} FROM {table} WHERE message_id = ?{only} ORDER BY id DESC",
            (message_id,),
        ):
            if not row[0]:
                continue
            token = db._canonical_room_token(conn, row[0], cross_surface=False)
            if _thread_at(conn, token) is not None:
                return token
    return None


def is_present(conn, room_token: str, sender: str | None) -> bool:
    """Whether the envelope sender is already one of the thread's people."""
    address = fold(parseaddr(sender or "")[1])
    if not address:
        return False
    if db.get_room(conn, room_token) is None:
        address = db.switch_person_digest(room_token, address)
    return conn.execute(
        "SELECT 1 FROM room_participants WHERE room_token = ? AND surface = ? "
        "AND surface_ref = ? AND left_at IS NULL LIMIT 1",
        (room_token, SURFACE, address),
    ).fetchone() is not None


def speaking_user(conn, config: "Config", room_token: str, sender: str | None) -> str | None:
    """The istota user a turn speaks as: the sender's user, only if a member.

    A thread's one member is its host, who stays that when the room is deleted
    while switched off. Nobody speaks as an account nobody reads.
    """
    user = config.find_user_by_email(fold(parseaddr(sender or "")[1]))
    if user and is_kept(conn, config, user):
        return None
    if user and db.is_room_member(conn, room_token, user):
        return user
    room = _thread_at(conn, room_token) if user else None
    return user if room is not None and room.deleted and room.host == user else None


def author_ref(conn, config: "Config", room_token: str, sender: str | None) -> ParticipantRef:
    name, address = parseaddr(sender or "")
    return ParticipantRef(
        surface=SURFACE, surface_ref=fold(address),
        user_id=speaking_user(conn, config, room_token, sender),
        display_name=" ".join((name or "").split()) or None,
    )


def _sync(conn, config: "Config", room_token: str, people, *, acknowledged: bool) -> None:
    for address, name in people:
        user = config.find_user_by_email(address)
        ref = ParticipantRef(
            surface=SURFACE, surface_ref=address, user_id=user, display_name=name or None,
        )
        db.upsert_room_participant(
            conn, room_token=room_token, surface=SURFACE, surface_ref=address,
            kind=participants.classify(conn, config, room_token, ref),
            user_id=user, display_name=name or None, acknowledged=acknowledged,
        )


def _room_name(subject: str | None) -> str | None:
    name = " ".join(_REPLY_PREFIX.sub("", subject or "").split())
    return name[:_NAME_MAX] or None


def is_private_mail(conn, config: "Config", email, user_id: str) -> bool:
    """Whether every human on this message is ``user_id`` themselves.

    From, To and Cc, folded, the bot's addresses dropped. Such a mail is a turn
    in the user's private email room rather than a thread (section 7). Never
    for an account nobody reads, whose own address is somebody else writing.
    """
    return _names_only(config, email, user_id) and not is_kept(conn, config, user_id)


def _names_only(config: "Config", email, user_id: str) -> bool:
    owner = config.users.get(user_id)
    owned = {fold(a) for a in (owner.email_addresses if owner else [])}
    people = thread_people(config, email)
    return bool(people) and all(address in owned for address, _ in people)


def is_aside(conn, config: "Config", email, host: str | None) -> bool:
    """Whether a mail naming one of ``host``'s threads is from them to the bot
    alone (ISSUE-1495). Nobody else on the thread got it, so it is no part of
    the thread.

    The From is a claim, as on any mail between a user and the bot: the
    own-address gate decides whether it runs. Never for an account nobody reads.
    """
    return _from_host_alone(config, email, host) and not is_kept(conn, config, host)


def _from_host_alone(config: "Config", email, host: str | None) -> bool:
    return bool(host) and _wrote(config, host, getattr(email, "sender", None)) and (
        _names_only(config, email, host)
    )


def _wrote(config: "Config", user_id: str, sender: str | None) -> bool:
    user = config.users.get(user_id)
    return fold(parseaddr(sender or "")[1]) in {
        fold(a) for a in (user.email_addresses if user else [])
    }


def aside_turns(conn, config: "Config", room_token: str | None, task_ids) -> set[int]:
    """Which of a thread room's ``task_ids`` answered an aside, which was
    stored here before `is_aside` was asked, or are a `!retry` copy of such a
    task. None in any other room. A mail stored without its recipients is not
    taken for one. Read off the mail alone, so an account that has since stopped
    being read keeps its earlier asides out of the thread's history."""
    room_token = (db._canonical_room_token(conn, room_token, cross_surface=False)
                  if room_token else None)
    if thread_binding(conn, room_token) is None:
        return set()
    host = find_host(conn, room_token)
    found: set[int] = set()
    if not host:
        return found
    for task_id in task_ids:
        for link in retried_tasks(conn, task_id):
            row = conn.execute(
                "SELECT sender_email, recipients FROM processed_emails "
                "WHERE task_id = ? AND recipients IS NOT NULL ORDER BY id LIMIT 1",
                (link,),
            ).fetchone()
            if row is None:
                continue
            try:
                listed = json.loads(row["recipients"])
            except ValueError:
                break
            mail = SimpleNamespace(
                sender=row["sender_email"], to=[str(a) for a in listed], cc=())
            if _from_host_alone(config, mail, host):
                found.add(task_id)
            break
    return found


def resolve_thread(
    conn, config: "Config", email, *,
    owner_user_id: str, existing: ThreadRoom | None, ours: bool,
    plus_address: bool = False,
) -> ThreadRoom | None:
    """Record this message's people in its thread's room, minting one if due.

    Only for a mail the untrusted-sender gate let through: the caller keeps a
    held mail out of the room entirely, so neither its sender nor anyone it
    copies becomes one of the thread's people on its strength. ``existing``
    is `find_thread_room`'s answer, asked before the caller's transaction
    wrote anything; ``ours`` is that the mail threads onto one the bot sent
    for ``owner_user_id``. ``plus_address`` is that the mail was routed to
    ``owner_user_id`` by their plus-address. Either is evidence enough the
    thread is theirs, and then one person on it is enough: a correspondent's
    reply to a mail the bot sent, or stranger first contact (the ``office``
    case). One is enough for an account nobody reads too: mail from its own
    address alone has no private room to go to.
    """
    people = thread_people(config, email)
    if existing is not None:
        _sync(conn, config, existing.token, people, acknowledged=False)
        return existing
    ids = _thread_ids(conn, email)
    one_is_enough = ours or plus_address or is_kept(conn, config, owner_user_id)
    if not ids or len(people) < (1 if one_is_enough else MIN_HUMANS):
        return None
    owner = config.users.get(owner_user_id)
    owned = {fold(a) for a in (owner.email_addresses if owner else [])}
    if not (ours or plus_address or any(address in owned for address, _ in people)):
        return None
    if find_thread_room(conn, config, email) is not None:
        # The thread's room exists but the caller could not use it (its host is
        # no longer configured): never re-found it with this message's people.
        return None
    return _mint(conn, config, owner_user_id=owner_user_id, root=ids[0],
                 subject=getattr(email, "subject", None), people=people)


def _mint(
    conn, config: "Config", *, owner_user_id: str, root: str,
    subject: str | None, people,
) -> ThreadRoom | None:
    """Mint the thread's room, bound to its root id, with ``people`` as the
    baseline. The one copy, for a mail received and a mail sent alike."""
    if root.startswith("email-"):
        # The shape of a private email room's ref (`private_room`). A sender
        # chooses the Message-ID, and a thread bound under a user's private
        # token would take their own mail as a thread with a stranger on it.
        logger.warning("Refusing a thread root shaped like a private email room ref")
        return None
    room = db.register_bound_room(
        conn, owner_user_id, origin=SURFACE, name=_room_name(subject),
        surface=SURFACE, surface_ref=root,
    )
    if room is None:
        return None
    token = room.token
    # The people on the first message are who the thread was written for.
    _sync(conn, config, token, people, acknowledged=True)
    db.mark_audience_baseline(conn, token, SURFACE)
    return ThreadRoom(token=token, ref=root, host=owner_user_id)


def _addresses(values) -> list[tuple[str, str]]:
    """``(folded address, display name)`` for each address in ``values``,
    in order, once each."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, address in getaddresses([str(v) for v in (values or ()) if v]):
        address = fold(address)
        if "@" not in address or address in seen:
            continue
        seen.add(address)
        out.append((address, " ".join((name or "").split())))
    return out


def record_sent_mail(
    conn, room_token: str, *, to, cc=(), subject: str | None, body: str | None,
    markdown: bool = False,
) -> int:
    """The bot's mail as a row of its thread's room, with its outgoing-mail
    card (ISSUE-612's shape), so the transcript starts with what was sent.
    ``markdown`` marks a body converted from the mail's HTML part (#831).

    Not tied to the task that sent it: that task ran in another room, and
    tying the row to it would pair its turn into this room's history and show
    its trace here (the rule `private_replies._post_answers_task` states).
    """
    message_id = db.add_message(
        conn, room_token, role="assistant", body=body or "", origin_surface=SURFACE,
    )
    mail = {
        "to": [address for address, _ in _addresses(to)],
        "cc": [address for address, _ in _addresses(cc)],
        "subject": (subject or "")[:_MAIL_SUBJECT_MAX],
        "state": "sent",
    }
    if markdown:
        mail["markdown"] = True
    db.set_outgoing_mail(conn, message_id, mail)
    return message_id


def register_sent_thread(
    conn, config: "Config", *, user_id: str, message_id: str | None,
    in_reply_to: str | None = None, references: str | None = None,
    to=(), cc=(), subject: str | None = None, body: str | None = None,
    task_id: int | None = None, markdown: bool = False,
) -> ThreadRoom | None:
    """Put a mail the bot sent for ``user_id`` into its thread's room.

    Called after each send is recorded in `sent_emails`, so a reply finds its
    room from the first one on. The root is worked out as for inbound mail
    (`thread_message_ids`). A thread that already has a room records the
    recipients as its people, only when ``user_id`` hosts it, since the ids
    can come from a deferred file the model writes. A thread with none is
    minted when anyone besides the user and the bot is on it, with the sent
    mail as its first row; mail to the user's own addresses is no part of a
    thread, one it names included, and lands in their private email room, when
    they have one.
    Bcc is never passed in and never becomes a person. A mail sent as an alias
    gets no room, whatever the caller says of it.

    Best-effort and never raises: its writes go in a savepoint, so a failure
    rolls back only this and leaves the send recorded. A reply then mints at
    the reply, through `ownership.match_thread`.
    """
    savepoint = f"sent_thread_{uuid.uuid4().hex[:12]}"
    try:
        conn.execute(f"SAVEPOINT {savepoint}")
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning("Could not register the thread of sent mail %s (task %s): %s",
                       message_id, task_id, e)
        return None
    try:
        room = _register_sent_thread(
            conn, config, user_id=user_id,
            ids=SimpleNamespace(message_id=message_id, in_reply_to=in_reply_to,
                                references=references),
            to=to, cc=cc, subject=subject, body=body, task_id=task_id,
            markdown=markdown,
        )
        conn.execute(f"RELEASE {savepoint}")
        return room
    except Exception as e:  # noqa: BLE001 — see the docstring
        try:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
        except Exception:  # noqa: BLE001 — the warning below is the report
            pass
        logger.warning("Could not register the thread of sent mail %s (task %s): %s",
                       message_id, task_id, e)
        return None


def _bound_room(conn, ids: list[str]) -> ThreadRoom | None:
    """The room bound to one of ``ids``, through the binding alone.

    Not `find_thread_room`: its stored-mail arm reads `sent_emails`, whose row
    for this very send names the sending task's room, so a new mail from a
    task in a thread room would fold into that thread.
    """
    for mid in ids:
        token = db.resolve_room_token(conn, SURFACE, mid)
        token = db._canonical_room_token(conn, token, cross_surface=False) if token else None
        room = _thread_at(conn, token)
        if room is not None:
            return room
    return None


def sent_thread_room(conn, *, user_id: str, message_id: str) -> ThreadRoom | None:
    """The room a mail ``user_id`` sent was given when it was recorded, or None."""
    room = _bound_room(conn, parse_message_ids(message_id))
    if room is None or room.deleted or room.host != user_id:
        return None
    return room


def _stored_for_someone_else(conn, ids: list[str], user_id: str) -> bool:
    """Whether any of ``ids`` is a mail stored for another user."""
    marks = ",".join("?" * len(ids))
    for table in ("processed_emails", "sent_emails"):
        row = conn.execute(
            f"SELECT 1 FROM {table} WHERE message_id IN ({marks}) "
            "AND user_id IS NOT NULL AND user_id != ? LIMIT 1",
            (*ids, user_id),
        ).fetchone()
        if row is not None:
            return True
    return False


def _record_in_private_room(
    conn, *, user_id: str, task_id: int | None, to, cc,
    subject: str | None, body: str | None, markdown: bool = False,
) -> None:
    """Mail the bot sent to the user alone, as a row of their private email
    room once it exists, like a push into a phone room. Never mints. Not when
    the task's question or answer is a row there: its answer is what the room
    shows, and a mail sent mid-turn comes before that is stored. A job or a
    subtask of the room has neither, and its mail is shown."""
    from ..routing import private_surface_room

    room = private_surface_room(conn, SURFACE, user_id)
    if room is None:
        return
    if task_id is not None and any(
        db.get_turn_message_id(conn, room, task_id, role) is not None
        for role in ("user", "assistant")
    ):
        return
    record_sent_mail(conn, room, to=to, cc=cc, subject=subject, body=body,
                     markdown=markdown)


def _is_turn_in(conn, task_id: int | None, room_token: str) -> bool:
    """Whether ``task_id`` is a turn of the room, whose answer is a row there."""
    task = db.get_task(conn, task_id) if task_id is not None else None
    token = task.conversation_token if task is not None else None
    return bool(token) and (
        db._canonical_room_token(conn, token, cross_surface=False) == room_token
    )


def _register_sent_thread(
    conn, config: "Config", *, user_id: str, ids, to, cc,
    subject: str | None, body: str | None, task_id: int | None = None,
    markdown: bool = False,
) -> ThreadRoom | None:
    root_ids = _thread_ids(conn, ids)
    owner = config.users.get(user_id)
    if not root_ids or owner is None or sent_as_alias(conn, parse_message_ids(ids.message_id)):
        return None
    people = [(address, name) for address, name in _addresses([*to, *cc])
              if not is_bot_address(config, address)]
    owned = {fold(a) for a in owner.email_addresses}
    alone = bool(people) and all(address in owned for address, _ in people)
    existing = _bound_room(conn, root_ids)
    if existing is not None and alone and existing.host == user_id:
        if not _is_turn_in(conn, task_id, existing.token):
            _record_in_private_room(conn, user_id=user_id, task_id=task_id,
                                    to=to, cc=cc, subject=subject, body=body,
                                    markdown=markdown)
        return None
    if existing is not None and existing.deleted:
        return None
    if existing is not None:
        if existing.host != user_id:
            logger.warning("Sent mail for %s threads onto a room they do not host; "
                           "not recorded there", user_id)
            return None
        _sync(conn, config, existing.token, people, acknowledged=False)
        if _asked_in_a_chat(conn, task_id):
            db.note_person_step(conn, existing.token)
        return existing
    if _stored_for_someone_else(conn, root_ids, user_id):
        # The ids can come from a deferred file the task wrote: a thread
        # another user's mail is on is never bound under this one.
        logger.warning("Sent mail for %s names another user's thread; no room minted",
                       user_id)
        return None
    if alone or not people:
        if people:
            _record_in_private_room(conn, user_id=user_id, task_id=task_id,
                                    to=to, cc=cc, subject=subject, body=body,
                                    markdown=markdown)
        return None
    room = _mint(conn, config, owner_user_id=user_id, root=root_ids[0],
                 subject=subject, people=people)
    if room is not None:
        record_sent_mail(conn, room.token, to=to, cc=cc, subject=subject, body=body,
                         markdown=markdown)
        if _asked_in_a_chat(conn, task_id):
            db.note_person_step(conn, room.token)
    return room


def _asked_in_a_chat(conn, task_id: int | None) -> bool:
    """Whether the task that sent a mail answers somebody's chat message, rather
    than a mail or a schedule."""
    task = db.get_task(conn, task_id) if task_id is not None else None
    return task is not None and task.source_type in ("web", "talk", "whatsapp", "sms", "repl", "cli")


def recipients_json(email) -> str:
    """To and Cc as `processed_emails.recipients` stores them."""
    return json.dumps(
        list(getattr(email, "to", ()) or ()) + list(getattr(email, "cc", ()) or ()),
    )


# An attribution line, in the forms the common clients write: English
# ("On … wrote:"), German ("Am … schrieb …:") and French ("Le … a écrit :").
_ATTRIBUTION = re.compile(
    r"^\s*(On\b.*\bwrote:|Am\b.*\bschrieb\b.*:|Le\b.*\ba\s+écrit\s*:)\s*$",
    re.IGNORECASE,
)
# The tail of one a client wrapped, whose opening is up to two lines above.
_ATTRIBUTION_TAIL = re.compile(r"(\bwrote:|\bschrieb\b.*:|\ba\s+écrit\s*:)\s*$",
                               re.IGNORECASE)
_ATTRIBUTION_HEAD = re.compile(r"^\s*(On|Am|Le)\b", re.IGNORECASE)
_FORWARD = re.compile(
    r"^\s*(-{2,}\s*(Original Message|Forwarded message)\s*-{2,}"
    r"|Begin forwarded message:|_{8,}\s*$)",
    re.IGNORECASE,
)
# Outlook's quoted header block: a From: line followed by Sent: or Date:.
_HEADER_FROM = re.compile(r"^\s*From:\s", re.IGNORECASE)
_HEADER_NEXT = re.compile(r"^\s*(Sent|Date):\s", re.IGNORECASE)


def new_text(body: str | None) -> str:
    """The part of a mail its sender wrote now, above the quoted history.

    Cut at an attribution line (wrapped over up to three lines included), a
    forwarded or original-message marker, Outlook's underscore rule or its
    ``From:``/``Sent:`` header block, with every ``>``-quoted line dropped.
    Otherwise every later reply quoting a question to the bot would ask it
    again. A client quoting in some other form is read as new text.
    """
    kept, _cut, _lines = _cut_quoted(body)
    return "\n".join(kept)


def _cut_quoted(body: str | None) -> tuple[list[str], int, list[str]]:
    """`new_text`'s walk: the kept lines, the index the quoted history starts
    at (the line count when there is none), and the body's lines."""
    lines = (body or "").splitlines()
    kept: list[str] = []
    for index, line in enumerate(lines):
        if _ATTRIBUTION.match(line) or _FORWARD.match(line):
            return kept, index, lines
        if _HEADER_FROM.match(line) and any(
            _HEADER_NEXT.match(following) for following in lines[index + 1:index + 4]
        ):
            return kept, index, lines
        if _ATTRIBUTION_TAIL.search(line):
            head = next(
                (back for back in (1, 2) if index - back >= 0
                 and _ATTRIBUTION_HEAD.match(lines[index - back])
                 and len(kept) >= back and kept[-back] == lines[index - back]),
                None,
            )
            if head is not None:
                del kept[-head:]
                return kept, index - head, lines
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return kept, len(lines), lines


#: The signature separator, RFC 3676's ``-- `` or the bare form clients write.
_SIGNATURE = re.compile(r"^--\s?$")


def split_new_text(body: str | None) -> tuple[str, str]:
    """A mail's body as the mail card shows it: the new text, and the rest
    (the signature, then the quoted history) behind "Show quoted text".

    Cut where `new_text` cuts. Unlike `new_text`, ``>`` lines above the cut
    are kept in place: an inline reply answers them line by line, and a card
    that dropped them would show answers to nothing. The signature is a
    display matter too and does not change what intake reads as addressed.
    """
    _kept, cut, lines = _cut_quoted(body)
    kept, rest = lines[:cut], lines[cut:]
    for index, line in enumerate(kept):
        if _SIGNATURE.match(line):
            rest = kept[index:] + rest
            kept = kept[:index]
            break
    return "\n".join(kept).strip(), "\n".join(rest).strip()


def addressed_in_new_text(config: "Config", body: str | None) -> bool:
    """Whether the mail's new text names the bot, by the web rule.

    ``@<name>`` anywhere, or the name as the first word of any line, since a
    mail opens with a greeting. "Ask zorg about it" is about the bot, not to it.
    """
    from ..web import addressed_to_bot_in_text

    return addressed_to_bot_in_text(
        new_text(body), (getattr(config, "bot_name", "") or "",), any_line=True,
    )


def asked_by_name(config: "Config", body: str | None) -> bool:
    """Whether the new text puts a question to the bot by name, not merely
    mentions it: ``@<name>`` anywhere, or the name followed by a comma or a
    colon at the start of a line ("Zorg, when …"). Stricter than
    `addressed_in_new_text`, which also takes "Zorg booked the table": this one
    decides whether the host's question goes out without an outbound hold.
    """
    name = (getattr(config, "bot_name", "") or "").strip()
    if not name:
        return False
    escaped = re.escape(name)
    pattern = rf"(?<![\w@])@{escaped}(?![\w-])|^\s*{escaped}\s*[,:]"
    return re.search(pattern, new_text(body), re.IGNORECASE | re.MULTILINE) is not None


@dataclass(frozen=True)
class IntakeFacts:
    """What one message's own headers say about its host and the bot."""

    #: The sender claims to be the host. A claim, as `sender_claims_to_be_user`
    #: says; authentication is `host_asked`'s question, not this one.
    author_is_host: bool
    #: One of the host's own addresses is in this message's To or Cc.
    host_on_message: bool
    #: The new text names the bot (`addressed_in_new_text`).
    named: bool

    @property
    def host_absent(self) -> bool:
        """Somebody else wrote it, and the host is not on it."""
        return not self.author_is_host and not self.host_on_message


def intake_facts(
    config: "Config", email, host_user_id: str, *, unmonitored: bool = False,
) -> IntakeFacts:
    """The three facts the intake decision on a thread room is made from.

    Read from this message's headers alone. Missing To and Cc mean the host is
    not on the message, which fails toward telling them. ``unmonitored`` is
    that nobody reads the host's account: it is then neither the author nor on
    the message, whatever the headers name.
    """
    from istota.mail.support import own_addresses, sender_claims_to_be_user

    own = {fold(a) for a in own_addresses(config, host_user_id)}
    listed = list(getattr(email, "to", ()) or ()) + list(getattr(email, "cc", ()) or ())
    return IntakeFacts(
        author_is_host=not unmonitored and sender_claims_to_be_user(
            config, host_user_id, getattr(email, "sender", None)),
        host_on_message=not unmonitored and any(
            fold(address) in own for _, address in getaddresses([str(v) for v in listed if v])
        ),
        named=addressed_in_new_text(config, getattr(email, "body", None)),
    )


def thread_addressed(config: "Config", email, facts: IntakeFacts) -> bool:
    """Whether a thread room's admitted mail asks the bot, by the intake table.

    The host's own mail keeps ISSUE-607's rule: the bot in To, or named. For
    anyone else the bot in To says nothing, since every reply-all on a thread
    the bot started has it there: a mail is asked when it names the bot, or
    when the host is not on it, since then nobody else will tell them.
    """
    if facts.author_is_host:
        return bot_addressed_in_to(config, email) or facts.named
    return facts.named or not facts.host_on_message


#: Routes whose held mail is admitted to a room when the user approves it.
_ADMITTED_ROUTES = ("plus_address", "sender_match", "thread_room")


def admit_approved_mail(conn, config: "Config", task) -> str | None:
    """Put a held mail the user just approved into its room, and point its
    task at that room. Returns the room token, or None to leave the task as it
    was held.

    The untrusted-sender gate keeps a held mail out of every room; approving
    is the admission (section 7). The user's own mail lands in their private
    email room. Anyone else's lands in its thread's room: an existing one
    records the sender as one of the thread's people, and a stranger's first
    mail at the user's plus-address mints one, as an admitted mail would have
    on receipt. The task then runs as that room's turn: its answer is a
    reply-all through the outbound gate, or a reply to the user.

    Rebuilt from the `processed_emails` row, which holds the headers the
    decision needs. Runs in a savepoint; a failure rolls this back, logs, and
    leaves the approval standing.
    """
    if config is None or getattr(task, "source_type", None) != SURFACE:
        return None
    savepoint = f"admit_mail_{uuid.uuid4().hex[:12]}"
    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        token = _admit_approved_mail(conn, config, task)
        conn.execute(f"RELEASE {savepoint}")
        return token
    except Exception as e:  # noqa: BLE001 — see the docstring
        conn.execute(f"ROLLBACK TO {savepoint}")
        conn.execute(f"RELEASE {savepoint}")
        logger.warning("Could not admit approved mail of task %s to its room: %s",
                       task.id, e)
        return None


def _held_mail(conn, task):
    """The held mail of ``task``, rebuilt from its `processed_emails` row, as
    ``(row, email)``; None when it has none or came by a route not admitted."""
    row = conn.execute(
        'SELECT sender_email, recipients, message_id, "references", in_reply_to, '
        "subject, routing_method, mail_meta FROM processed_emails WHERE task_id = ? "
        "ORDER BY id LIMIT 1",
        (task.id,),
    ).fetchone()
    if row is None or row["routing_method"] not in _ADMITTED_ROUTES:
        return None
    try:
        listed = json.loads(row["recipients"] or "[]")
    except ValueError:
        listed = []
    email = SimpleNamespace(
        sender=row["sender_email"], to=tuple(str(a) for a in listed if a), cc=(),
        message_id=row["message_id"], references=row["references"],
        in_reply_to=row["in_reply_to"],
        subject=row["subject"], body="",
    )
    return row, email


def held_mail_room_vetoed(conn, config: "Config", task) -> bool:
    """Whether approving ``task`` would admit its held mail to a thread room
    that has been switched off (ISSUE-650).

    A held task has no conversation token, so `veto.task_room_vetoed` cannot
    see the room; the thread is found the way admission finds it. Wider than
    admission on purpose: a thread hosted by someone else is not admitted, but
    the task's answer would still be a reply-all into the switched-off thread.
    Reads only.
    """
    if config is None or getattr(task, "source_type", None) != SURFACE:
        return False
    held = _held_mail(conn, task)
    if held is None or is_private_mail(conn, config, held[1], task.user_id):
        return False
    return in_switched_off_thread(conn, config, held[1])


def _admit_approved_mail(conn, config: "Config", task) -> str | None:
    from istota.mail import sender_flags, thread_grants
    from istota.rooms.veto import is_vetoed

    from ..ingest import record_inbound, record_phone_turn
    from .private_room import email_conversation_token

    held = _held_mail(conn, task)
    if held is None:
        return None
    row, email = held
    # The card metadata the poller stored at intake, so the approved mail's
    # row renders as it would have on receipt.
    mail_meta = stored_received_mail(row["mail_meta"])
    user_id = task.user_id
    if is_private_mail(conn, config, email, user_id):
        result = record_phone_turn(
            conn, config, surface=SURFACE, surface_ref=email_conversation_token(user_id),
            user_id=user_id, text=task.prompt, channel_name="Email", record_only=True,
            sender_address=row["sender_email"], mail_meta=mail_meta,
        )
        if result.message_id is None:
            return None
        # As the poller files a mail it admits at once.
        conn.execute("UPDATE processed_emails SET thread_id = ? WHERE task_id = ?",
                     (result.room_token, task.id))
        _point_task_at(conn, task, result.room_token, result.message_id,
                       host_absent=False)
        return result.room_token
    existing = find_thread_room(conn, config, email)
    if existing is not None and (existing.host != user_id
                                 or is_vetoed(conn, existing.token)):
        # A vetoed room records no participant (D12), and `resolve_thread`
        # writes the sender's row before `record_inbound` would refuse.
        return None
    sent = match_thread(conn, email) if existing is None else None
    if sent is not None and sent.user_id != user_id:
        sent = None
    room = resolve_thread(
        conn, config, email, owner_user_id=user_id, existing=existing,
        ours=sent is not None, plus_address=row["routing_method"] == "plus_address",
    )
    if room is None:
        return None
    if existing is None and sent is not None:
        # A thread sent before rooms were minted at send, as the poller's
        # early mint does: the bot's mail first, with no body to show.
        record_sent_mail(conn, room.token, to=[sent.to_addr], subject=sent.subject,
                         body="")
    author = author_ref(conn, config, room.token, row["sender_email"])
    result = record_inbound(
        conn, config, surface=SURFACE, surface_ref=room.ref,
        user_id=author.user_id or room.host, text=task.prompt, source_type=SURFACE,
        output_target=SURFACE, sender_address=row["sender_email"], author=author,
        room_container=True, record_only=True, addressed_to_bot=True,
        mail_meta=mail_meta,
    )
    if result.message_id is None:
        return None
    # `reply_all` finds the mail this task answers by room token.
    conn.execute("UPDATE processed_emails SET thread_id = ? WHERE task_id = ?",
                 (room.token, task.id))
    # The user's yes is a human act on this thread: Istota may answer the
    # sender on it (`inbound_admit`). Only here; spec 4's answered-unknown
    # admission never reaches this function and grants nothing. A flagged
    # sender's question offers a yes to process the mail and says nothing of
    # replying unasked, so that yes grants nothing.
    if sender_flags.holding_count(conn, config, user_id, row["sender_email"]) == 0:
        for address in thread_grants.grantable(config, user_id, [row["sender_email"]]):
            thread_grants.grant(conn, user_id=user_id, thread_key=room.token,
                                address=address, source="inbound_admit", task_id=task.id)
    facts = intake_facts(config, email, room.host,
                         unmonitored=is_kept(conn, config, room.host))
    _point_task_at(conn, task, room.token, result.message_id,
                   host_absent=facts.host_absent)
    return room.token


def _point_task_at(conn, task, room_token: str, message_id: int, *, host_absent: bool) -> None:
    """The held task, as the turn the poller would have created in the room."""
    multi = participants.is_multi_human(
        conn, surface=SURFACE, room_token=room_token, is_group_chat=False,
        room_container=True,
    )
    conn.execute("UPDATE messages SET task_id = ? WHERE id = ?", (task.id, message_id))
    conn.execute(
        "UPDATE tasks SET conversation_token = ?, output_target = ?, "
        "talk_delivery_token = NULL, host_absent = ?, "
        "is_group_chat = ?, audience = ? WHERE id = ?",
        (room_token, SURFACE, int(host_absent), int(multi),
         room_policy.audience_class(conn, room_token, is_group_chat=multi), task.id),
    )


def private_room_for_task(conn, task) -> str | None:
    """The user's private email room an email task is a turn in, or None."""
    token = getattr(task, "conversation_token", None)
    if getattr(task, "source_type", None) != SURFACE or not token:
        return None
    room = db.get_room(conn, token)
    binding = db.get_room_binding(conn, token, SURFACE) if room else None
    if binding is None or not is_private_email_ref(binding.surface_ref, room.user_id):
        return None
    return token


def reply_to_sender(processed) -> ReplyAll | None:
    """A reply to ``processed`` (a `db.ProcessedEmail`) with its sender as the
    only recipient, threaded as `reply_all` threads: the private email room's
    answer, which goes to the user alone."""
    to = fold(parseaddr(processed.sender_email or "")[1])
    if "@" not in to:
        return None
    message_id = processed.message_id
    references = processed.references
    if references and message_id:
        references = f"{references} {message_id}"
    elif message_id:
        references = message_id
    return ReplyAll(to=to, cc=[], in_reply_to=message_id, references=references,
                    subject=processed.subject or "")


def thread_room_for_task(conn, task) -> str | None:
    """The thread room an email task belongs to, or None."""
    if getattr(task, "source_type", None) != SURFACE or not task.conversation_token:
        return None
    if thread_binding(conn, task.conversation_token) is None:
        return None
    return task.conversation_token


#: How far up `parent_task_id` a `!retry` copy looks for its original's mail.
_RETRY_DEPTH = 10


def retried_tasks(conn, task_id: int):
    """``task_id``, then the tasks it is a `!retry` copy of, nearest first: a
    retry is a new task, and the row of the mail names the original."""
    current: int | None = task_id
    for _ in range(_RETRY_DEPTH + 1):
        if current is None:
            return
        yield current
        parent = conn.execute(
            "SELECT parent_task_id FROM tasks WHERE id = ?", (current,),
        ).fetchone()
        current = parent["parent_task_id"] if parent is not None else None


def _reply_recipients(config: "Config", row) -> tuple[str, list[str]] | None:
    """A stored message's reply-all: its sender in To, its other recipients in
    Cc, the bot's addresses dropped. None without a usable sender."""
    to = fold(parseaddr(row["sender_email"] or "")[1])
    if "@" not in to:
        return None
    try:
        listed = json.loads(row["recipients"] or "[]")
    except ValueError:
        listed = []
    cc: list[str] = []
    for _, address in getaddresses([str(a) for a in listed if a]):
        address = fold(address)
        if ("@" not in address or address == to or address in cc
                or is_bot_address(config, address)):
            continue
        cc.append(address)
    return to, cc


def host_asked(conn, config: "Config", room_token: str | None, task, plan) -> bool:
    """Whether ``task`` answers the host's own authenticated, addressed
    question on this thread, to the people it was asked in front of.

    The release from the outbound hold (ISSUE-607) needs all of it: the task
    was created by a mail the poller marked `host_asked` (the host's own
    address, a DMARC pass, the bot addressed), it is no guest's turn and runs
    as the room's host, and ``plan``'s recipients are exactly that mail's
    reply-all. Anything else (a forged or unauthenticated mail, a scheduled
    job, a subtask, an answer somebody was dropped from since) is gated as usual.
    """
    if not room_token or task is None or getattr(task, "guest_participant_id", None):
        return False
    host = find_host(conn, room_token)
    if host is None or host != getattr(task, "user_id", None):
        return False
    row = conn.execute(
        'SELECT sender_email, recipients FROM processed_emails '
        "WHERE task_id = ? AND thread_id = ? AND host_asked = 1 "
        "ORDER BY id LIMIT 1",
        (task.id, room_token),
    ).fetchone()
    if row is None:
        return False
    people = _reply_recipients(config, row)
    return people is not None and people == (plan.to, list(plan.cc))


def find_host(conn, room_token: str) -> str | None:
    """The room's host: the policy's, else its creator, as `find_thread_room`.

    The creator only while still on the room's roster: a removed account is
    taken off it (#1250), and one re-created under the id must not receive
    the old thread's mail as its host.
    """
    room = db.get_room(conn, room_token)
    if room is None:
        return None
    policy = room_policy.get_policy(conn, room_token)
    if policy and policy.host_user_id:
        return policy.host_user_id
    return room.user_id if db.is_room_member(conn, room_token, room.user_id) else None


#: Stands for the host in `_still_on_thread`; not an address.
_HOST = "host"
_MAIL_COLUMNS = 'id, sender_email, recipients, message_id, "references", subject'


def _trigger_mail(conn, room_token: str, task_id: int):
    """The mail on this thread that started ``task_id``, or the task it is a
    `!retry` copy of; None when no mail did."""
    for link in retried_tasks(conn, task_id):
        row = conn.execute(
            f"SELECT {_MAIL_COLUMNS} FROM processed_emails "
            "WHERE task_id = ? AND thread_id = ? ORDER BY id LIMIT 1",
            (link, room_token),
        ).fetchone()
        if row is not None:
            return row
    return None


def _still_on_thread(
    conn, config: "Config", room_token: str, trigger, to: str, cc: list[str],
) -> list[str]:
    """``cc`` without the people a later mail on the thread left out.

    The newest later mail that says who is on the thread decides. An aside
    does not: a mail with one person on it, or one without the host. Where
    the host was not on the mail being answered either, one with the asker
    (``to``) on it counts too. So the host is never left out, and counts as
    one person under any of their addresses.
    """
    if not cc:
        return cc
    from istota.mail.support import own_addresses

    host = find_host(conn, room_token)
    host_addresses = {fold(a) for a in own_addresses(config, host)} if host else set()

    def person(address: str) -> str:
        return _HOST if address in host_addresses else address

    asked = {person(address) for address in (to, *cc)}
    deciding = {_HOST} if _HOST in asked else {_HOST, person(to)}
    later = conn.execute(
        "SELECT sender_email, recipients FROM processed_emails "
        "WHERE thread_id = ? AND id > ? AND recipients IS NOT NULL ORDER BY id DESC",
        (room_token, trigger["id"]),
    ).fetchall()
    for row in later:
        people = _reply_recipients(config, row)
        if people is None:
            continue
        present = {person(address) for address in (people[0], *people[1])}
        if len(present) > 1 and present & deciding:
            return [address for address in cc if person(address) in present]
    return cc


def _answered_mail(
    conn, config: "Config", room_token: str, task_id: int | None,
):
    """The stored mail a reply-all on the thread answers and the addresses it
    goes to, the sender first; None with no message to answer.

    The list is empty when an account nobody reads would answer only itself.
    """
    row = _trigger_mail(conn, room_token, task_id) if task_id is not None else None
    if row is not None:
        people = _reply_recipients(config, row)
        if people is not None:
            people = (people[0], _still_on_thread(conn, config, room_token, row, *people))
    else:
        row = conn.execute(
            f"SELECT {_MAIL_COLUMNS} FROM processed_emails "
            "WHERE thread_id = ? AND recipients IS NOT NULL ORDER BY id DESC LIMIT 1",
            (room_token,),
        ).fetchone()
        people = _reply_recipients(config, row) if row is not None else None
    if people is None:
        return None
    addresses = [people[0], *people[1]]
    host = find_host(conn, room_token)
    if host and is_kept(conn, config, host):
        from istota.mail.support import own_addresses

        # A forwarding address among them would bring the reply back to the bot.
        own = {fold(a) for a in own_addresses(config, host)}
        addresses = [address for address in addresses if address not in own]
    return row, addresses


def only_own_address_to_answer(
    conn, config: "Config", room_token: str, *, task_id: int | None = None,
) -> bool:
    """Whether `reply_all` is None because the mail came from the account's own
    address with nobody else on it, and nobody reads that account."""
    answered = _answered_mail(conn, config, room_token, task_id)
    return answered is not None and not answered[1]


def reply_all(
    conn, config: "Config", room_token: str, *, task_id: int | None = None,
) -> ReplyAll | None:
    """Reply-all on the thread, or None with no message stored for it or nobody
    to send it to (`only_own_address_to_answer`).

    A task answers the mail that started it (`_trigger_mail`): To is that
    mail's sender, Cc its other recipients less anyone dropped from the thread
    since (`_still_on_thread`), and the threading headers are its own (D5). A
    mail that arrives while the task runs adds nobody. A task no mail on this
    thread started answers the latest message. Only mail admitted to the room
    is stored under its token, so a held message never decides either.

    An account nobody reads leaves its own addresses out, and the first person
    left takes To when the sender was one of them.
    """
    answered = _answered_mail(conn, config, room_token, task_id)
    if answered is None or not answered[1]:
        return None
    row, (to, *cc) = answered
    message_id = row["message_id"]
    references = row["references"]
    subject = row["subject"] or ""
    if references and message_id:
        references = f"{references} {message_id}"
    elif message_id:
        references = message_id
    return ReplyAll(
        to=to, cc=cc, in_reply_to=message_id, references=references,
        subject=subject,
    )


__all__ = [
    "IntakeFacts",
    "admit_approved_mail",
    "held_mail_room_vetoed",
    "MIN_HUMANS",
    "ReplyAll",
    "RoutedMail",
    "SURFACE",
    "ThreadRoom",
    "addressed_in_new_text",
    "aside_turns",
    "asked_by_name",
    "author_ref",
    "find_host",
    "find_thread_room",
    "fold",
    "host_asked",
    "in_switched_off_thread",
    "intake_facts",
    "is_aside",
    "is_present",
    "is_private_mail",
    "new_text",
    "only_own_address_to_answer",
    "split_new_text",
    "recipients_json",
    "record_sent_mail",
    "register_sent_thread",
    "reply_all",
    "resolve_thread",
    "retried_tasks",
    "sent_thread_room",
    "speaking_user",
    "switched_off_threads",
    "thread_message_ids",
    "thread_addressed",
    "thread_binding",
    "thread_people",
    "thread_room_for_task",
    "thread_room_token",
]
