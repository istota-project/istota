"""The one send seam: every outbound mail goes through :func:`deliver`.

``deliver`` decides, by the mail's ``origin``, whether the outbound approval
policy applies, and then holds the mail as an ``outbound_drafts`` row or hands
it to a backend. Three origins:

- ``user``: mail a task or a person composed. The bot-address refusal (on a
  task limited to approved hosts) and ``recipients_require_hold`` run first;
  a limited task's policy is ``all`` unless its job is approved to send under
  the user's setting (``forced_all``).
- ``approved``: mail a human approved as it stands (a released draft). No gate.
- ``system``: mail the system sends on its own account (sign-in links, group
  briefings, notifications). No gate, and one INFO line naming the caller, so
  the exceptions are listed in the log rather than implied by who calls what.

Before any of it, a mail from the bot's box that names another From than
``bot_email`` is asked about (:func:`_settled_sender`), whatever its origin: the
bot's domain vouches for every address at it, so this is where it is decided
whom Istota may claim to be.

Recording a sent mail (``sent_emails``, thread rooms) and announcing a hold stay
with the caller, which has the context this module does not.

A mail a task made is asked about at the task's outbound checkpoint, every
recipient before any of it is sent: the skill command's own client while the
task runs, `checkpoint.for_finished_task` for what the daemon sends later.
``system`` mail is not, since code chooses its recipients.

This module imports nothing from the email skill at load time: the skill
imports :class:`OutboundMail` from here, and the SMTP backend reaches back into
the skill only when it sends.
"""

from __future__ import annotations

import contextlib
import logging
import smtplib
import time
from dataclasses import dataclass, field, replace
from email.utils import getaddresses
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Literal

from istota.lib.egress_log import EGRESS_LIMITED_REASON, limited_refusal
from istota.outbound.client import Client, Outgoing, process_client

if TYPE_CHECKING:
    import sqlite3
    from email.message import EmailMessage

    from istota.config import Config
    from istota.db import Task
    from istota.notifications.store import RaiseResult
    from istota.outbound.checkpoint import Checkpoint
    from istota.skills.email import EmailConfig

logger = logging.getLogger(__name__)

Origin = Literal["user", "approved", "system"]

_ORIGINS = ("user", "approved", "system")
_ON_HOLD = ("draft", "refuse")

#: Why ``deliver`` refused. ``EGRESS_LIMITED_REASON`` is the bot-address refusal.
GATE_UNAVAILABLE = "gate_unavailable"
ATTACHMENT_NOT_HOLDABLE = "attachment_not_holdable"
HELD = "held"
FROM_NOT_ALLOWED = "from_not_allowed"
FROM_NOT_RECORDED = "from_not_recorded"
OUTBOUND_REFUSED = "outbound_refused"

#: How long the recipients of one mail may take the checkpoint, before the send and again
#: after it. One that hangs costs seconds an address, and a skill command killed after
#: the mail has gone is a mail that gets sent twice.
_CHECKPOINT_SECONDS = 10.0

#: The one caller that may write from addresses nobody has (`mail.probe`).
_PROBE_CALLER = "mail_probe"
#: Answers after which the server has certainly not taken the mail.
_NOT_TAKEN = (smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError)


@dataclass(frozen=True)
class OutboundMail:
    """One message, as the caller composed it."""

    to: tuple[str, ...]
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    subject: str = ""
    body: str = ""
    html: bool = False                 # body is HTML
    html_body: str | None = None       # an HTML alternative to a plain body
    attachments: tuple[Path, ...] = ()
    reply_to: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    message_id: str | None = None      # group briefings and auth mail fix theirs
    headers: tuple[tuple[str, str], ...] = ()  # extra headers, set as given
    calendar: tuple[str, bytes] | None = None
    gmail_thread_id: str | None = None  # gmail_api only: the thread to send on


@dataclass(frozen=True)
class Sender:
    """Which mailbox the mail leaves from, and through which backend.

    ``sent_folder`` is where the SMTP backend appends a copy; ``None`` or ``""``
    keeps none. :func:`bot_sender` fills in the bot box's.
    """

    backend: Literal["smtp", "gmail_api"]
    kind: Literal["bot", "account", "gmail"]
    email_config: "EmailConfig | None"  # smtp only
    from_addr: str | None
    from_name: str = ""
    sent_folder: str | None = None      # smtp only
    #: smtp only: the envelope sender, where it is not the From address.
    envelope_from: str | None = None
    #: bot box only: written as the user, whose name :func:`deliver` then shows
    #: (`_settled_sender`). Refused with an alias.
    as_user: bool = False
    #: bot box only: a released draft, which leaves from the address it showed
    #: even where the account's own would stand there now.
    as_shown: bool = False
    account_id: int | None = None       # kind == "account"
    gmail_token: str | None = field(default=None, repr=False)  # gmail_api only


@dataclass(frozen=True)
class Sent:
    message_id: str
    gmail_thread_id: str | None
    sent_copy: str                      # "saved", "failed" or "none"
    #: The recipient the gate cleared as the one address the user named for
    #: this fresh send (`fresh_send`), folded; None otherwise.
    own_send_address: str | None = None
    #: Gmail's id for the sent message; None off the gmail_api backend.
    gmail_message_id: str | None = None
    #: The bytes of the message as it went; None when they could not be counted.
    size: int | None = field(default=None, compare=False)
    #: The From address where it is not the bot box's own, and on a mail
    #: written as the user.
    from_addr: str | None = None


@dataclass(frozen=True)
class Held:
    """The mail is an ``outbound_drafts`` row, with its bell row beside it.

    ``notification`` is that bell row's raise, for a caller in the daemon to
    deliver once its own connection is closed (`deliver_pending`); the skill
    CLI leaves it, since it must not push from a proxy's child process.
    """

    draft_id: int
    reason: str
    held_recipients: tuple[str, ...]
    #: The draft's From (`OutboundDraft.from_line`) where it is not the bot
    #: box's own, and on a mail written as the user.
    from_line: str | None = None
    notification: "RaiseResult | None" = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Refused:
    """Nothing was sent and nothing was held.

    For ``gate_unavailable`` and ``attachment_not_holdable`` the message says
    what could not be done, for the caller to put in its own refusal; for every
    other reason it is the whole text.
    """

    reason: str
    message: str


def bot_sender(email_config: "EmailConfig") -> Sender:
    """The bot box over SMTP, with its sent folder. :func:`deliver` fills in the name."""
    from istota.skills.email import BOT_SENT_FOLDER

    return Sender(
        backend="smtp", kind="bot", email_config=email_config,
        from_addr=email_config.bot_email,
        sent_folder=BOT_SENT_FOLDER,
    )


def _asked_from(
    config: "Config", user_id: str, address: str, conn: "sqlite3.Connection | None",
    *, released: bool,
) -> tuple[str | None, str | None]:
    """What ``address`` is to ``user_id`` (`ownership.may_send_as`), or why not.

    ``bot_email`` is always allowed and asks nothing. Anything else needs
    ``[email] send_as`` and the database, and is refused when that cannot be
    read.
    """
    from istota import db
    from istota.mail import aliases, ownership

    if address == config.email.bot_email:
        return ownership.BOT, None
    refused = f"Mail cannot be sent from {address[:200]!r}"
    if config.email.send_as == "off":
        own = not released and ownership.domain_address(config.email, address) == (
            f"{user_id.lower()}@{config.email.bot_domain}")
        return None, (
            f"{refused}: [email] send_as is off, so everything leaves from {config.email.bot_email}"
            + (". To write as the user, pass --as-user and no --from" if own else "")
        )
    try:
        with db.get_db_if_present(config.db_path, conn) as c:
            if c is None:
                raise FileNotFoundError("no database")
            kind = ownership.may_send_as(config, c, user_id, address)
            own = aliases.get_own_alias(c, user_id, address)
    except Exception as e:  # noqa: BLE001 — a sender nobody could check is not allowed
        logger.warning(
            "mail.send: refusing for user %s: whether the From address is theirs "
            "could not be read (%s)", user_id, type(e).__name__,
        )
        return None, f"{refused}: whether it is yours could not be checked"
    if kind is not None:
        return kind, None
    if own is not None and own.status == "revoked":
        return None, f"{refused}: that alias is turned off"
    return None, (
        f"{refused}: it is not {config.email.bot_email}, your own address at that domain "
        "or a live alias of yours"
    )


def _user_reply_to(config: "Config", user_id: str) -> str | None:
    """Where an answer to ``user_id``'s mail from the bot's address comes in as
    theirs, or None where they have no such address."""
    from istota.mail import ownership
    from istota.mail.support import per_user_address

    return ownership.domain_address(config.email, per_user_address(config, user_id))


def _account_address(
    config: "Config", user_id: str, conn: "sqlite3.Connection | None",
) -> str | None:
    """The address an account nobody reads writes to others from, where an admin
    set that and it has one, else None.

    A setting that cannot be read is None too: the mail then leaves from the
    bot's address, as it would without the setting.
    """
    if config.email.send_as == "off" or user_id not in config.users:
        return None
    from istota import db
    from istota.mail import ownership
    from istota.notifications import keepers

    try:
        with db.get_db_if_present(config.db_path, conn) as c:
            if c is None or not keepers.sends_from_own_address(c, config, user_id):
                return None
            return ownership.user_address(config, c, user_id)
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning(
            "mail.send: whether user %s's mail leaves from their own address could not "
            "be read (%s); it leaves from the bot's", user_id, type(e).__name__,
        )
        return None


def _goes_to_others(config: "Config", user_id: str, mail: OutboundMail) -> bool:
    """Whether ``mail`` has a recipient, Bcc included, who is not ``user_id``."""
    from istota.mail.support import own_addresses

    own = own_addresses(config, user_id)
    return any(
        address.strip().lower() not in own
        for _, address in getaddresses([*mail.to, *mail.cc, *mail.bcc])
    )


def _is_probe(config: "Config", *, user_id: str, sender: Sender, mail: OutboundMail,
              origin: str, system_caller: str | None) -> bool:
    """Whether this is the mail server test, whose every address, sender and
    recipient, is at the bot's own domain."""
    from istota.mail.ownership import domain_address

    recipients = [a for _, a in getaddresses([*mail.to, *mail.cc, *mail.bcc])]
    return (
        origin == "system" and system_caller == _PROBE_CALLER and not user_id
        and bool(recipients)
        and all(domain_address(config.email, a) for a in (sender.from_addr, *recipients))
        and (not sender.envelope_from
             or domain_address(config.email, sender.envelope_from) is not None)
    )


@dataclass(frozen=True)
class _Settled:
    """The sender a bot-box mail leaves with. ``kind`` is None for the bot's
    own address and for the probe, else what the From address is to the user.
    ``reply_to`` is for a mail that names none."""

    sender: Sender
    kind: str | None = None
    reply_to: str | None = None


def _settled_sender(
    config: "Config", *, user_id: str, sender: Sender, mail: OutboundMail,
    origin: str, system_caller: str | None, conn: "sqlite3.Connection | None",
) -> _Settled | Refused:
    """The bot-box ``sender`` a mail leaves with, or why it may not.

    The seam writes the name, never a caller's: the bot's, or the user's own on
    a mail written as them, and none beside an alias. The bot's name never
    stands beside the user's address, so that address is refused on a mail not
    written as them. Every user shares ``bot_email``: a mail written as one of
    them says "<user> via <bot>" there, and an answer to that one, or to what
    the bot wrote to anyone but the user, goes to an address that is theirs.
    From another address than ``bot_email`` the seam also writes the address,
    as `ownership.domain_address` reads it, and the envelope sender ``[email]
    send_as`` calls for.

    An account nobody reads has no user to tell the bot from. Where an admin set
    it so (`keepers.sends_from_own_address`), its mail to others is written as
    the account, whatever the caller asked for. `system` mail is not, and a
    released draft keeps the sender that was approved.
    """
    from istota.mail import ownership

    email = config.email
    given = sender.from_addr or (sender.email_config.bot_email if sender.email_config else "")
    if (given == email.bot_email and sender.envelope_from in (None, "", email.bot_email)
            and origin != "system" and not sender.as_shown
            and _goes_to_others(config, user_id, mail)
            and (own := _account_address(config, user_id, conn)) is not None):
        given = own
        sender = replace(sender, from_addr=own, envelope_from=None, as_user=True)
    user = config.users.get(user_id) if sender.as_user else None
    name = (user.full_name or user.display_name or user_id) if user else config.bot_name
    if (given == email.bot_email and bool(user) == sender.as_user
            and sender.envelope_from in (None, "", email.bot_email)):
        if user is None:
            answers = origin != "system" and _goes_to_others(config, user_id, mail)
            return _Settled(replace(sender, from_name=name),
                            reply_to=_user_reply_to(config, user_id) if answers else None)
        name = f"{name} via {config.bot_name or email.bot_local_part}"
        return _Settled(replace(sender, from_name=name), reply_to=_user_reply_to(config, user_id))
    if _is_probe(config, user_id=user_id, sender=sender, mail=mail, origin=origin,
                 system_caller=system_caller):
        return _Settled(sender)

    kind, refusal = _asked_from(config, user_id, given, conn, released=sender.as_shown)
    address = ownership.domain_address(email, given)
    if refusal is None and (sender.envelope_from or address is None):
        refusal = "The envelope sender of a mail is not a caller's to choose"
    if refusal is None and sender.as_user and kind != ownership.USER:
        refusal = "This mail cannot be written as the user: " + (
            "it leaves from an alias, which shows no name" if kind == ownership.ALIAS
            else "there is no such user"
        )
    if refusal is None and kind == ownership.USER and not sender.as_user:
        refusal = (
            f"{address} is the user's own address, and only a mail written as them leaves "
            "from it. Pass --as-user when they asked for that, or leave out --from"
        )
    others = (mail.reply_to or "").lower().replace(address or "", "")
    if refusal is None and kind == ownership.ALIAS and f"@{email.bot_domain}" in others:
        refusal = f"Reply-To names another of the assistant's addresses than {address}, so it was not sent"
    if refusal is not None:
        logger.warning("mail.send: refusing for user %s origin=%s: From is not allowed", user_id, origin)
        return Refused(FROM_NOT_ALLOWED, refusal)
    return _Settled(replace(
        sender, from_addr=address, from_name="" if kind == ownership.ALIAS else name,
        envelope_from=address if email.send_as == "full" else email.bot_email,
    ), kind)


def _marked(config: "Config", *, user_id: str, sender: Sender, mail: OutboundMail) -> OutboundMail | Refused:
    """``mail`` with its Message-ID fixed and marked in ``sent_as``.

    Before the send and committed: an answer can come back at once, and one
    to a mail nobody marked would find its thread like any other.
    """
    from istota import db
    from istota.mail import aliases
    from istota.skills import email as email_skill

    address = sender.from_addr or ""
    message_id = mail.message_id or email_skill._generate_message_id(email_skill._address_domain(address))
    try:
        with db.get_db(config.db_path) as conn:
            aliases.record_sent_as(conn, message_id=message_id, user_id=user_id, from_addr=address)
    except Exception as e:  # noqa: BLE001 — without the mark it does not go
        logger.warning(
            "mail.send: refusing for user %s: the mail could not be marked as sent "
            "from another address (%s)", user_id, type(e).__name__,
        )
        return Refused(
            FROM_NOT_RECORDED, f"Mail from {address} could not be recorded, so it was not sent. Try again",
        )
    return replace(mail, message_id=message_id)


def _unmark(config: "Config", message_id: str) -> None:
    """Take the mark off a mail the server refused, so that `alias show` does
    not list it. One left behind costs nothing else."""
    from istota import db
    from istota.mail import aliases

    try:
        with db.get_db(config.db_path) as conn:
            aliases.drop_sent_as(conn, message_id)
    except Exception as e:  # noqa: BLE001 — the send's own error is the one to raise
        logger.warning("mail.send: could not unmark a refused mail (%s)", type(e).__name__)


def _smtp_backend(config: "Config", sender: Sender, mail: OutboundMail) -> Sent:
    from istota.skills import email as email_skill

    econf = sender.email_config
    if econf is None:
        raise ValueError("the smtp backend needs an email_config")
    from_addr = sender.from_addr or econf.bot_email
    msg, recipients = email_skill.build_message(
        mail, from_addr=from_addr, from_name=sender.from_name,
        domain=email_skill._address_domain(from_addr),
    )
    sent_copy = email_skill._send_smtp(
        msg, econf, recipients=recipients, sent_folder=sender.sent_folder or "",
        envelope_from=sender.envelope_from,
    )
    return Sent(str(msg["Message-ID"]), None, sent_copy, size=_size(msg))


def _size(msg: "EmailMessage") -> int | None:
    """The mail has gone, so nothing here may raise."""
    try:
        return len(msg.as_bytes())
    except Exception:  # noqa: BLE001 - see the docstring
        return None


def _gmail_backend(config: "Config", sender: Sender, mail: OutboundMail) -> Sent:
    """Send through the Gmail API, on ``mail.gmail_thread_id`` when given.

    Bcc stays in the message: Gmail removes the header itself and delivers to
    it. Gmail keeps its own sent copy. With no ``from_addr`` (a released
    draft) the account's address is asked of Gmail.
    """
    from email import policy

    from istota.mail import gmail_api
    from istota.skills import email as email_skill

    token = sender.gmail_token
    if not token:
        raise ValueError("the gmail_api backend needs a token")
    with gmail_api.new_client() as client:
        from_addr = sender.from_addr or gmail_api.account_address(token, client=client)
        msg, _ = email_skill.build_message(
            mail, from_addr=from_addr, from_name=sender.from_name,
            domain=email_skill._address_domain(from_addr), keep_bcc=True,
        )
        ours = str(msg["Message-ID"])
        raw = msg.as_bytes(policy=policy.SMTP)
        answer = gmail_api.send_raw(token, raw, thread_id=mail.gmail_thread_id, client=client)
        message_id = _stored_message_id(token, answer.get("id"), ours, client)
    thread_id = answer.get("threadId")
    gmail_id = answer.get("id")
    return Sent(
        message_id, thread_id if isinstance(thread_id, str) else None, "saved",
        gmail_message_id=gmail_id if isinstance(gmail_id, str) else None,
        size=len(raw),
    )


def _stored_message_id(token: str, gmail_id: object, ours: str, client) -> str:
    """The Message-ID Gmail stored, which may replace ours; ours if it cannot be read.

    The mail has gone by now, so nothing here may raise: a failure reported
    as a failed send invites a second one.
    """
    from istota.mail import gmail_api

    try:
        stored = gmail_api.message_id_header(token, gmail_id, client=client)
    except Exception as e:  # noqa: BLE001 — the send stands whatever the read-back does
        logger.warning(
            "mail.send: gmail sent the message, but the Message-ID read-back "
            "failed (%s); keeping the one built here", type(e).__name__,
        )
        return ours
    if not stored:
        logger.warning(
            "mail.send: gmail sent the message, but the read-back found no "
            "Message-ID; keeping the one built here",
        )
        return ours
    return stored


_BACKENDS: dict[str, Callable[["Config", Sender, OutboundMail], Sent]] = {
    "smtp": _smtp_backend,
    "gmail_api": _gmail_backend,
}


@contextlib.contextmanager
def _checkpoint(
    config: "Config", *, origin: Origin, user_id: str, task_id: int | None,
) -> "Iterator[Client | Checkpoint | None]":
    """The outbound checkpoint of the task that made a mail, or None when none did.

    One made here writes its rows on the way out, on a connection of its own: no
    caller of `deliver` holds the write lock.
    """
    client = None if origin == "system" else process_client()
    if origin == "system" or client is not None:
        yield client
        return
    from istota.outbound.checkpoint import for_finished_task

    checkpoint = for_finished_task(config, task_id, user_id=user_id)
    try:
        yield checkpoint
    finally:
        if checkpoint is not None:
            checkpoint.close()


def _addresses(mail: OutboundMail) -> list[str]:
    """Every recipient once, as the outbound policy spells an address."""
    entries = [entry for entry in (*mail.to, *mail.cc, *mail.bcc) if isinstance(entry, str)]
    found = (address.strip().lower() for _, address in getaddresses(entries))
    return list(dict.fromkeys(address for address in found if "@" in address))


def _ask(checkpoint: "Client | Checkpoint", addresses: list[str], cleared: set[str]) -> Refused | None:
    """Ask about every recipient. One that is refused refuses the mail."""
    refused = None
    deadline = time.monotonic() + _CHECKPOINT_SECONDS
    for address in addresses:
        if time.monotonic() > deadline:
            break
        verdict = checkpoint.ask(Outgoing("mail", address, cleared=address in cleared))
        if not verdict.allowed and refused is None:
            refused = Refused(OUTBOUND_REFUSED, (
                f"{OUTBOUND_REFUSED}: this task may not write to {address}, so nothing was "
                "sent. Do not retry."
            ))
    return refused


def _report(checkpoint: "Client | Checkpoint", addresses: list[str], **counts) -> None:
    deadline = time.monotonic() + _CHECKPOINT_SECONDS
    for address in addresses:
        if time.monotonic() > deadline:
            break
        checkpoint.done("mail", address, **counts)


def _refuse(
    config: "Config", refused: Refused, *,
    origin: Origin, user_id: str, task_id: int | None, mail: OutboundMail,
) -> Refused:
    """Report the seam's own refusal, and return it. A hold is none: the mail is asked
    about when somebody releases it."""
    if refused.reason != HELD:
        with _checkpoint(config, origin=origin, user_id=user_id, task_id=task_id) as checkpoint:
            if checkpoint is not None:
                _report(checkpoint, _addresses(mail), refused=True)
    return refused


def _cleared(
    config: "Config", addresses: list[str], *, origin: Origin, user_id: str,
    thread_key: str | None, own_send: str | None, conn: "sqlite3.Connection | None",
) -> set[str]:
    """The recipients a decision of the user stands behind: all of an approved mail's,
    else `outbound_policy.cleared_recipients`. For the record alone, so a database that
    cannot be read costs what it holds and not the send."""
    if origin == "approved":
        return set(addresses)
    from istota import db
    from istota.mail.outbound_policy import cleared_recipients

    def ask(c: "sqlite3.Connection | None") -> set[str]:
        return cleared_recipients(
            config, c, user_id, addresses, thread_key=thread_key, own_send_address=own_send)

    try:
        with db.get_db_if_present(config.db_path, conn) as c:
            return ask(c)
    except Exception as e:  # noqa: BLE001 - see the docstring
        logger.warning("mail.send: who named the recipients could not be read (%s)", type(e).__name__)
        return ask(None)


def deliver(
    config: "Config",
    *,
    user_id: str,
    sender: Sender,
    mail: OutboundMail,
    origin: Origin,
    limited: bool,
    forced_all: bool | None = None,
    task_id: int | None = None,
    room_token: str | None = None,
    origin_target: str | None = None,
    thread_key: str | None = None,
    fresh_send: bool = False,
    on_hold: Literal["draft", "refuse"] = "draft",
    conn: "sqlite3.Connection | None" = None,
    system_caller: str | None = None,
    job_task_id: int | None = None,
) -> Sent | Held | Refused:
    """Send ``mail``, hold it as a draft, or refuse it.

    ``limited`` is whether the asking task may reach approved hosts only: mail
    to the bot's own address is then refused. ``forced_all`` is whether its
    policy is ``all`` whatever the user chose: a limited task whose job is not
    approved to send under the user's setting. None follows ``limited``, the
    closed side, so a caller that does not say holds the mail.
    ``on_hold="refuse"`` answers a hold with ``Refused("held")`` and writes
    nothing. ``conn`` is used for the gate and the draft when given (and
    committed after a hold); otherwise one is opened, for the gate only when
    the policy is not ``off``.

    ``user_id`` also decides which From addresses a bot-box ``sender`` may
    carry (:func:`_settled_sender`), before anything else is asked, so a mail
    that may not go out is never put in front of the user as a draft. One that
    leaves from an address other than ``bot_email`` is marked in ``sent_as``
    first and not sent without it.

    ``thread_key`` names the thread the mail is sent on (a thread room's
    token, or a Gmail thread's `thread_grants.gmail_thread_key`), or None. Under ``outside_threads`` the gate clears a recipient
    holding a live grant on it, and after a send every recipient's live grant
    there is refreshed, on a connection of its own (:func:`_touch_grants`).

    ``fresh_send`` is set by the email skill's ``send`` verb alone. Under
    ``outside_threads``, for a ``user`` mail with a ``task_id``, the gate then
    also clears the one untrusted address the user named in their own words
    (`thread_grants.own_send_address`). When it was a recipient of a mail with
    no threading headers, the send is recorded against the task and the
    Message-ID, and on Gmail the thread it started (:func:`_record_own_send`),
    and ``Sent.own_send_address`` names it, for the caller's record of the send.

    A Gmail send for a task of a scheduled job is recorded in ``mail_job_sends``
    (:func:`_record_job_send`), which the correspondent posture's ``thread`` reads.
    The task is ``job_task_id`` when given, else ``task_id``: the email CLI looks
    the task context up only when the policy can hold, so it names the task
    separately for this record.

    A mail a task made, ``task_id`` or ``job_task_id``, is asked about at the task's
    outbound checkpoint directly before the backend, every recipient first. One that is
    refused stops the mail for all of them: ``Refused("outbound_refused")``.

    A backend's exception propagates unchanged.
    """
    if origin not in _ORIGINS:
        raise ValueError(f"unknown origin {origin!r}")
    if on_hold not in _ON_HOLD:
        raise ValueError(f"unknown on_hold {on_hold!r}")
    backend = _BACKENDS.get(sender.backend)
    if backend is None:
        raise ValueError(f"no backend {sender.backend!r}")
    if origin == "system" and not system_caller:
        raise ValueError("system mail must name its system_caller")

    made_by = {"origin": origin, "user_id": user_id,
               "task_id": task_id if task_id is not None else job_task_id}
    kind = None
    if sender.kind == "bot":
        settled = _settled_sender(
            config, user_id=user_id, sender=sender, mail=mail, origin=origin,
            system_caller=system_caller, conn=conn,
        )
        if isinstance(settled, Refused):
            return _refuse(config, settled, mail=mail, **made_by)
        sender, kind = settled.sender, settled.kind
        if settled.reply_to and not mail.reply_to:
            mail = replace(mail, reply_to=settled.reply_to)

    if forced_all is None:
        forced_all = limited
    own_send = None
    if origin == "user":
        stopped, own_send = _gate(
            config, user_id=user_id, sender=sender, mail=mail, limited=limited,
            forced_all=forced_all, task_id=task_id, room_token=room_token,
            origin_target=origin_target, thread_key=thread_key, fresh_send=fresh_send,
            on_hold=on_hold, conn=conn,
        )
        if isinstance(stopped, Refused):
            return _refuse(config, stopped, mail=mail, **made_by)
        if stopped is not None:
            return stopped
    elif origin == "system":
        count = len(getaddresses([*mail.to, *mail.cc, *mail.bcc]))
        logger.info(
            "mail.send system caller=%s recipients=%d", system_caller, count,
        )

    if kind is not None:
        marked = _marked(config, user_id=user_id, sender=sender, mail=mail)
        if isinstance(marked, Refused):
            return _refuse(config, marked, mail=mail, **made_by)
        mail = marked
    addresses = _addresses(mail)
    with _checkpoint(config, **made_by) as checkpoint:
        if checkpoint is not None:
            cleared = _cleared(
                config, addresses, origin=origin, user_id=user_id, thread_key=thread_key,
                own_send=own_send, conn=conn,
            )
            refused = _ask(checkpoint, addresses, cleared)
            if refused is not None:
                if kind is not None and mail.message_id:
                    _unmark(config, mail.message_id)
                return refused
        try:
            sent = backend(config, sender, mail)
        except _NOT_TAKEN:
            if kind is not None and mail.message_id:
                _unmark(config, mail.message_id)
            raise
        if checkpoint is not None:
            _report(checkpoint, addresses, bytes_sent=sent.size)
    if kind is not None or sender.as_user:
        sent = replace(sent, from_addr=sender.from_addr)
    if kind == "alias":
        # On no thread, so nothing said on one is granted or refreshed by it.
        return sent
    if sender.backend == "gmail_api":
        _record_job_send(
            config, user_id=user_id, sent=sent,
            task_id=job_task_id if job_task_id is not None else task_id,
        )
    if thread_key:
        _touch_grants(config, user_id=user_id, thread_key=thread_key, mail=mail)
    if (
        own_send is not None and own_send in _recipient_keys(mail)
        and not mail.in_reply_to and not mail.references
        and _record_own_send(config, user_id=user_id, task_id=task_id, sender=sender,
                             mail=mail, sent=sent, address=own_send)
    ):
        sent = replace(sent, own_send_address=own_send)
    return sent


def _record_own_send(
    config: "Config", *, user_id: str, task_id: int, sender: Sender,
    mail: OutboundMail, sent: Sent, address: str,
) -> bool:
    """Record that this fresh send cleared ``address`` as the one the user named.

    The sent-mail replay grants `own_send` only on this record
    (`thread_grants.verified_own_send`), never on the task's own file. On
    Gmail the record names the thread Gmail started for the send, which is
    where the `mail_grants` replay grants it; a Gmail send filed in a thread
    of its own choosing, or one Gmail named no thread for, is not recorded.
    The mail has gone, so nothing here may raise: a record that could not be
    written is False, and the send then claims no address, which fails toward
    a hold on the reply.
    """
    from istota import db
    from istota.mail import thread_grants

    thread_key = None
    if sender.backend == "gmail_api":
        thread_key = thread_grants.gmail_thread_key(sent.gmail_thread_id)
        if mail.gmail_thread_id or thread_key is None:
            return False
    try:
        with db.get_db(config.db_path) as conn:
            thread_grants.record_own_send(
                conn, user_id=user_id, task_id=task_id, message_id=sent.message_id,
                address=address, thread_key=thread_key,
            )
        return True
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning(
            "mail.send: sent for user %s, but could not record the named "
            "recipient (%s); no thread grant will follow", user_id, type(e).__name__,
        )
        return False


def _record_job_send(config: "Config", *, user_id: str, task_id: int | None, sent: Sent) -> None:
    """Record a Gmail send made for a task of ``user_id``'s scheduled job.

    The task row decides: one of another user, or with no job, records nothing.
    The mail has gone, so nothing here may raise; a missed record hides the
    job's own reply from its next `thread`, which shows less, never more.
    """
    if task_id is None or not sent.gmail_thread_id or not sent.gmail_message_id:
        return
    from istota import db
    from istota.mail import job_posture

    try:
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
            if task is None or task.user_id != user_id or task.scheduled_job_id is None:
                return
            job_posture.record_job_send(
                conn, user_id=user_id, scheduled_job_id=task.scheduled_job_id,
                account="gmail", gmail_thread_id=sent.gmail_thread_id,
                gmail_message_id=sent.gmail_message_id,
            )
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning(
            "mail.send: sent for user %s, but could not record the job's send (%s)",
            user_id, type(e).__name__,
        )


def _recipient_keys(mail: OutboundMail) -> set[str]:
    from istota.mail import thread_grants

    keys = set()
    for _, addr in getaddresses([*mail.to, *mail.cc, *mail.bcc]):
        key = thread_grants.address_key(addr)
        if key is not None:
            keys.add(key)
    return keys


def _touch_grants(config: "Config", *, user_id: str, thread_key: str, mail: OutboundMail) -> None:
    """Refresh the live grants of everyone the mail went to on ``thread_key``.

    The mail has gone, so nothing here may raise. A missed refresh shortens a
    grant, which fails toward a hold. Its own connection, after the gate's
    (or the caller's) has done its work, so the write is one short transaction.
    """
    from istota import db
    from istota.mail import thread_grants

    addresses = [addr for _, addr in getaddresses([*mail.to, *mail.cc, *mail.bcc])]
    try:
        with db.get_db(config.db_path) as conn:
            thread_grants.touch(
                conn, config, user_id=user_id, thread_key=thread_key, addresses=addresses,
            )
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning(
            "mail.send: sent for user %s, but could not refresh the thread's "
            "grants (%s)", user_id, type(e).__name__,
        )


def _gate(
    config: "Config",
    *,
    user_id: str,
    sender: Sender,
    mail: OutboundMail,
    limited: bool,
    forced_all: bool,
    task_id: int | None,
    room_token: str | None,
    origin_target: str | None,
    thread_key: str | None,
    fresh_send: bool,
    on_hold: str,
    conn: "sqlite3.Connection | None",
) -> tuple[Held | Refused | None, str | None]:
    """What ``deliver`` returns instead of sending, or ``None`` to send; and
    the address the user named for a fresh send, when one was read."""
    from istota.mail.outbound_policy import effective_policy

    entries = [*mail.to, *mail.cc, *mail.bcc]
    if limited:
        from istota.mail.ownership import is_bot_address

        recipients = [e for e in entries if isinstance(e, str)]
        if any(is_bot_address(config, addr) for _, addr in getaddresses(recipients)):
            # From a connected account this comes back as the user's own
            # attended turn, at full reach with open egress. Refused, not held:
            # approving a draft reads as sending a mail, not as granting that.
            return Refused(
                EGRESS_LIMITED_REASON,
                limited_refusal("Mail to this assistant's own address"),
            ), None

    # Resolved before any connection is opened, so `off` costs no database.
    try:
        policy = effective_policy(config, user_id, limited=forced_all)
    except Exception as e:  # noqa: BLE001 — a policy we can't resolve is not "off"
        logger.warning(
            "mail.send: refusing for user %s backend=%s: the policy could not "
            "be resolved (%s)", user_id, sender.backend, type(e).__name__,
        )
        return Refused(GATE_UNAVAILABLE, f"the approval policy could not be resolved ({e})"), None
    if policy == "off":
        return None, None

    wants_own_send = fresh_send and task_id is not None and policy == "outside_threads"
    kwargs = dict(
        user_id=user_id, sender=sender, mail=mail, entries=entries,
        forced_all=forced_all, task_id=task_id, room_token=room_token,
        origin_target=origin_target, thread_key=thread_key, on_hold=on_hold,
    )

    def check(c: "sqlite3.Connection") -> tuple[Held | Refused | None, str | None]:
        own_send = _own_send_address(config, c, user_id, task_id) if wants_own_send else None
        return _check_and_hold(config, c, own_send_address=own_send, **kwargs), own_send

    try:
        if conn is not None:
            return check(conn)
        from istota import db

        with db.get_db(config.db_path) as own:
            return check(own)
    except _DraftNotStored as e:
        logger.warning(
            "mail.send: refusing for user %s backend=%s: the draft could not be "
            "stored (%s)", user_id, sender.backend, type(e.__cause__).__name__,
        )
        return Refused(GATE_UNAVAILABLE, f"the draft could not be stored ({e.__cause__})"), None
    except Exception as e:  # noqa: BLE001 — a gate that fails open is not a gate
        logger.warning(
            "mail.send: refusing for user %s backend=%s: the approval check could "
            "not run (%s)", user_id, sender.backend, type(e).__name__,
        )
        return Refused(GATE_UNAVAILABLE, f"the approval check could not run ({e})"), None


def _own_send_address(
    config: "Config", conn: "sqlite3.Connection", user_id: str, task_id: int,
) -> str | None:
    """The address ``user_id`` named in task ``task_id``'s own words, or None.

    A task of another user names nobody. A read that fails names nobody too,
    so the send follows trust and grants alone: that fails toward a hold.
    """
    from istota import db
    from istota.mail import thread_grants

    try:
        task = db.get_task(conn, task_id)
        if task is None or task.user_id != user_id:
            return None
        return thread_grants.own_send_address(conn, config, task)
    except Exception as e:  # noqa: BLE001 — see the docstring
        logger.warning(
            "mail.send: could not read whether task %s named its recipient (%s); "
            "the send follows trust and grants only", task_id, type(e).__name__,
        )
        return None


class _DraftNotStored(Exception):
    """``drafts.hold`` refused; the cause is the ``DraftError``."""


def _check_and_hold(
    config: "Config",
    conn: "sqlite3.Connection",
    *,
    user_id: str,
    sender: Sender,
    mail: OutboundMail,
    entries: list[str],
    forced_all: bool,
    task_id: int | None,
    room_token: str | None,
    origin_target: str | None,
    thread_key: str | None,
    own_send_address: str | None,
    on_hold: str,
) -> Held | Refused | None:
    from istota.mail import drafts
    from istota.mail.outbound_policy import recipients_require_hold
    from istota.notifications.resolvers import outbound_draft as draft_source

    reason = recipients_require_hold(
        config, conn, user_id, entries, limited=forced_all, thread_key=thread_key,
        own_send_address=own_send_address,
    )
    if reason is None:
        return None
    if on_hold == "refuse":
        return Refused(HELD, f"the outbound approval policy holds this message ({reason})")

    # The predicate re-asked one entry at a time rather than reimplemented, so
    # the caller can say whom the message is waiting on.
    held = tuple(
        e for e in entries
        if isinstance(e, str)
        and recipients_require_hold(
            config, conn, user_id, [e], limited=forced_all, thread_key=thread_key,
            own_send_address=own_send_address,
        )
    )

    # A draft is released after this task is over, when its temp directory is
    # gone, so a held attachment has to be in the user's own workspace.
    unholdable = _unholdable_attachments(
        config, user_id, [str(a) for a in mail.attachments],
    )
    if unholdable:
        return Refused(
            ATTACHMENT_NOT_HOLDABLE,
            "a held message is sent after this task is over, when its temp "
            "directory is gone, so an attachment has to be in the user's own "
            "workspace: " + ", ".join(Path(p).name for p in unholdable)
            + ". Copy it into the workspace and attach the copy.",
        )

    # Shown on the card unless the bot writes as itself. `_settled_sender` has
    # filled in the name.
    from_addr = from_name = from_line = None
    if sender.kind == "bot" and sender.from_addr and (
            sender.as_user or sender.from_addr != config.email.bot_email):
        from_addr, from_name = sender.from_addr, sender.from_name or None
        from_line = drafts.named_address(from_addr, from_name)
    try:
        draft_id = drafts.hold(
            conn,
            user_id=user_id,
            task_id=task_id,
            room_token=room_token,
            to_addrs=list(mail.to),
            cc_addrs=list(mail.cc),
            bcc_addrs=list(mail.bcc),
            subject=mail.subject or "",
            body=mail.body or "",
            html=mail.html,
            in_reply_to=mail.in_reply_to,
            references=mail.references,
            reply_to=mail.reply_to,
            attachments=[str(a) for a in mail.attachments],
            origin_target=origin_target,
            hold_reason=reason,
            account_id=sender.account_id,
            from_addr=from_addr,
            from_name=from_name,
            as_user=sender.as_user,
            account_backend=drafts.GMAIL_BACKEND if sender.backend == "gmail_api" else None,
            gmail_thread_id=mail.gmail_thread_id if sender.backend == "gmail_api" else None,
        )
    except drafts.DraftError as e:
        conn.rollback()
        raise _DraftNotStored() from e
    try:
        # On the same connection, inside the transaction `hold` just wrote in:
        # a second connection would wait out the busy timeout on that lock.
        notification = draft_source.write(
            conn, user_id, draft_id=draft_id,
            title=draft_source.title_for(mail.to[0] if mail.to else ""),
            body=draft_source.delivery_body_for(
                mail.subject, draft_id,
                draft_source.visible_recipients(mail.to, mail.cc, mail.bcc),
                config=config, from_line=from_line,
            ),
            room_token=room_token,
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return Held(draft_id, reason, held, from_line, notification)


def _unholdable_attachments(config: "Config", user_id: str, paths: list[str]) -> list[str]:
    """Which of ``paths`` a released draft would refuse. Usually none.

    ``drafts._confined_attachment`` confines a released attachment to
    ``config.workspace_root(user_id)`` and nothing else, because a pending
    draft can sit for days and the task's temp directory does not last that
    long. The skill's ``EGRESS`` stamp on ``--attach`` also admits that temp
    directory, so this is where the two differ. The root is the one release
    uses, read from config rather than a skill CLI's environment, so a daemon
    caller gets the same answer.

    Not a second copy of the release-time check, which re-resolves because
    the workspace stays writable in between. This only asks whether the path
    is somewhere that will still exist, so the refusal reaches the turn that
    asked rather than the user who approves the draft. ``[]`` when there is
    no workspace root: release refuses those itself.
    """
    from istota.sandbox.host_paths import path_under_roots

    root = config.workspace_root(user_id)
    if root is None:
        return []
    roots = [Path(root).resolve()]
    return [p for p in paths if not path_under_roots(Path(p).resolve(), roots)]


@dataclass(frozen=True)
class MailLimits:
    """``deliver``'s two inputs from a task's reach: ``limited`` for the
    bot-address refusal, ``forced_all`` for the policy."""

    limited: bool
    forced_all: bool


def task_mail_limits(
    conn: "sqlite3.Connection | None", config: "Config", task: "Task",
) -> MailLimits:
    """What ``ISTOTA_EGRESS_LIMITED`` and ``ISTOTA_SEND_MAIL_POLICY`` tell a
    skill CLI, answered by the daemon from the same reach
    (`rooms.scopes.reach_for_task`) for the task at hand: limited to approved
    hosts, and whether its job's owner approved its text to send under their
    setting (`Reach.send_mail_policy`).

    Any failure answers both True, the closed side. `executor._task_reach` and
    the strict-less `reach_for_task` narrow a failed read to a guest's reach,
    which carries no ``egress_hosts`` and so would read as unlimited here: a
    limited job's mail would follow the user's policy and the bot address would
    not be refused.
    """
    from istota import db
    from istota.mail.support import own_addresses
    from istota.rooms import scopes
    from istota.skills._loader import load_skill_index

    try:
        skill_index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        with db.get_db_if_present(config.db_path, conn) as c:
            reach = scopes.reach_for_task(
                c, task, skill_index=skill_index,
                own_addresses=own_addresses(config, task.user_id),
                config=config, strict=True,
            )
    except Exception as exc:  # noqa: BLE001 - a read failure limits
        logger.warning(
            "Could not read task %s's reach, treating its mail as limited: %s",
            task.id, type(exc).__name__,
        )
        return MailLimits(limited=True, forced_all=True)
    limited = reach.egress_hosts is not None
    return MailLimits(limited=limited, forced_all=limited and not reach.send_mail_policy)
