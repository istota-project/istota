"""What the bot's mail server does with an address nobody has, found out by asking it.

`run_probe` sends up to four mails from the bot's mailbox to addresses at the
bot's own domain, waits for them, reads what the server made of them, and
deletes them:

- ``control``: to the bot's own address, so that a mail which does not arrive
  means something.
- ``catchall``: to a random address nobody has. Alone, because many servers
  keep one copy per mailbox, and a second recipient would hide a working rule.
- ``header``: from a random address, with the bot's as envelope sender.
- ``full``: from a random address in both places.

It changes no setting. `istota email probe` runs it in its own process, and the
admin page leaves a request that the daemon's ``mail-probe-request`` gate
answers (`mail/daemon_queue.py`).

**Which mail is the probe's.** One whose Message-ID is recorded here before it
is sent and whose subject carries the random token recorded with it, or a
delivery report naming such an id (`own_message`). Both are 128 random bits
that only this server has seen, so nobody else's mail can claim to be one. The
poller asks the same question, in either order: it files such a mail as
``probe`` and does nothing else with it.

**State** is in the reserved ``shared_kv`` namespace ``_mail_probe``: the
queue's keys, ``running`` (who runs a probe now, until when, and how far it is)
and ``message:<id>`` for each mail, kept a day after the probe has ended, for
one that arrives late.
"""

from __future__ import annotations

import json
import logging
import secrets
import smtplib
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import TYPE_CHECKING

from istota import db
from istota.mail import daemon_queue
from istota.mail.daemon_queue import RateLimited, TooManyRequests  # noqa: F401 - what `request_probe` raises

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.mail.probe")

NAMESPACE = "_mail_probe"
MAX_PER_HOUR = 10
SUBJECT = "Mail server test"
WAIT_SECONDS = 120

_QUEUE = daemon_queue.Queue(NAMESPACE, "mail_probe", one_for_all=True)
_RUNNING = "running"
_MESSAGE_PREFIX = "message:"
_MESSAGE_KEPT = "-1 day"
#: Renewed at each stage, and longer than any one of them can take.
_LEASE_SECONDS = 900
#: A request the daemon finds later than this is refused: nobody is waiting for
#: it any more, and it would send mail.
_REQUEST_MAX_AGE = 900
_WAITS = (2, 2, 3, 3, 5, 5)
_LAST_WAIT = 10
_MAX_FOLDERS = 50

_BODY = (
    "Istota sent this message to its own mailbox to see what the mail server does with it. "
    "It is deleted automatically. If you can read this, you may delete it.\n"
)

#: Mail services whose own domain belongs to all their customers. A random
#: address there is somebody else's to have.
SHARED_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "yahoo.com", "ymail.com", "aol.com", "icloud.com", "me.com", "mac.com", "proton.me",
    "protonmail.com", "pm.me", "fastmail.com", "fastmail.fm", "gmx.com", "gmx.net", "gmx.de",
    "web.de", "mail.com", "zoho.com", "yandex.com", "mailbox.org", "posteo.de", "tutanota.com",
    "tuta.com", "hey.com",
})

#: Headers that name a recipient without the server having written it there.
_NOT_THE_SERVERS = frozenset({
    "to", "cc", "bcc", "resent-to", "resent-cc", "received", "from", "reply-to", "subject",
    "authentication-results", "arc-authentication-results",
})

UNKNOWN = "unknown"

STAGE_LABELS = {
    "signing_in": "Signing in",
    "sending": "Sending the test messages",
    "waiting": "Waiting for them to arrive, for up to two minutes",
    "cleaning_up": "Deleting them",
}

#: Said with every result, since a pass here is easily read as more than it is.
LIMITS = (
    "The mailbox wrote to itself, so this says nothing about MX, SPF or DKIM. To check those, "
    "send a mail to an address elsewhere and look at its headers."
)


@dataclass
class _Leg:
    """One mail of the probe and what became of it."""

    name: str
    message_id: str
    rcpt: str
    mail_from: str | None = None  # the From address; None is the bot's
    envelope_from: str | None = None
    sent: str = ""  # accepted, refused or unsure; empty is not sent
    refused_recipient: bool = False
    seen: "_Seen | None" = None
    returned: bool = False
    spam: bool = False


@dataclass(frozen=True)
class _Seen:
    """A message read in the mailbox: its envelope, and each header's topmost value."""

    uid: str
    envelope: object
    headers: Mapping[str, str]


@dataclass
class _Watched:
    start: int  # the first UID a mail of this probe can have
    looked: set[str] = field(default_factory=set)
    own: set[str] = field(default_factory=set)
    #: A mail had the token and an id that is not ours: the server replaced it.
    renamed: bool = False


# --- Whose mail it is --------------------------------------------------------


def own_message(records: Mapping[str, str], email) -> str | None:
    """The recorded Message-ID that ``email`` is, or reports on, else None.

    ``records`` maps a Message-ID to its token.
    """
    for message_id in _ids_named(email)[0]:
        token = records.get(message_id)
        if token and token in (getattr(email, "subject", None) or ""):
            return message_id
    for reported in _ids_named(email)[1]:
        if reported in records:
            return reported
    return None


def _ids_named(email) -> tuple[list[str], list[str]]:
    from istota.mail.ownership import parse_message_ids

    own = parse_message_ids(getattr(email, "message_id", None))[:1]
    reported = getattr(getattr(email, "marks", None), "reported_id", None)
    return own, [reported] if reported else []


def is_probe_message(conn: sqlite3.Connection, email) -> bool:
    """Whether a message in the bot's mailbox is a probe's, for the poll and the reads."""
    records = {}
    for message_id in {i for ids in _ids_named(email) for i in ids}:
        token = (_value(conn, _MESSAGE_PREFIX + message_id) or {}).get("token")
        if isinstance(token, str):
            records[message_id] = token
    return bool(records) and own_message(records, email) is not None


# --- State -------------------------------------------------------------------


def _value(conn: sqlite3.Connection, key: str) -> dict | None:
    row = db.shared_kv_get(conn, NAMESPACE, key)
    try:
        value = json.loads(row["value"]) if row else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _live(running: dict | None, now: float) -> bool:
    expires = (running or {}).get("expires")
    return isinstance(expires, (int, float)) and now < expires <= now + _LEASE_SECONDS


def _set_running(conn: sqlite3.Connection, owner: str, stage: str, now: float) -> None:
    db.shared_kv_set(conn, NAMESPACE, _RUNNING, json.dumps({
        "owner": owner, "stage": stage, "expires": now + _LEASE_SECONDS,
    }), "probe")


def _begin(config: "Config", owner: str, token: str, legs: list[_Leg], now: float) -> bool:
    """Take the one place a probe runs in, and record the mails before any is
    sent. False while somebody else has it.

    The same ``owner`` is a request the daemon was answering when it stopped.
    """
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        running = _value(conn, _RUNNING)
        if _live(running, now) and running["owner"] != owner:
            return False
        conn.execute(
            "DELETE FROM shared_kv WHERE namespace = ? AND key LIKE ? "
            "AND updated_at < datetime('now', ?)",
            (NAMESPACE, _MESSAGE_PREFIX + "%", _MESSAGE_KEPT),
        )
        _set_running(conn, owner, "signing_in", now)
        for leg in legs:
            db.shared_kv_set(conn, NAMESPACE, _MESSAGE_PREFIX + leg.message_id,
                             json.dumps({"token": token}), "probe")
    return True


def _records(conn: sqlite3.Connection, *, removed_too: bool) -> dict[str, str]:
    """Message-ID to token, for the mails not known to be gone, or for all."""
    records = {}
    for row in conn.execute(
        "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
        (NAMESPACE, _MESSAGE_PREFIX + "%"),
    ):
        try:
            value = json.loads(row["value"])
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("token"), str) and (
            removed_too or not value.get("removed")
        ):
            records[row["key"].removeprefix(_MESSAGE_PREFIX)] = value["token"]
    return records


def _end(config: "Config", owner: str | None, removed: Mapping[str, str]) -> None:
    """Give the place back, and mark the mails known to be gone. ``owner`` None
    is whoever's lease ran out. Never raises: the lease ends by itself."""
    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for message_id, token in removed.items():
                conn.execute(
                    "UPDATE shared_kv SET value = ? WHERE namespace = ? AND key = ?",
                    (json.dumps({"token": token, "removed": True}), NAMESPACE,
                     _MESSAGE_PREFIX + message_id),
                )
            running = _value(conn, _RUNNING)
            if running and (running.get("owner") == owner if owner else not _live(running, time.time())):
                db.shared_kv_delete(conn, NAMESPACE, _RUNNING)
    except sqlite3.Error as exc:
        logger.warning("mail_probe_end_unwritten err=%s", type(exc).__name__)


# --- The mails ---------------------------------------------------------------


def _legs(config: "Config") -> list[_Leg]:
    from istota.mail.aliases import generate_local_part
    from istota.skills.email import _generate_message_id

    bot, domain = config.email.bot_email.strip().lower(), config.email.bot_domain

    def nobody() -> str:
        return f"{generate_local_part(24)}@{domain}"

    legs = [
        _Leg("control", "", bot), _Leg("catchall", "", nobody()),
        _Leg("header", "", bot, mail_from=nobody(), envelope_from=bot),
        _Leg("full", "", bot, mail_from=(other := nobody()), envelope_from=other),
    ]
    for leg in legs:
        leg.message_id = _generate_message_id(domain)
    return legs


def _send(config: "Config", econf, legs: list[_Leg], token: str) -> None:
    """Hand each mail to the server, the control first; without it no other
    result would mean anything, so nothing follows when it fails."""
    from istota.mail.send import OutboundMail, Refused, bot_sender, deliver

    for leg in legs:
        sender = replace(
            bot_sender(econf), sent_folder="",
            from_addr=leg.mail_from or econf.bot_email, envelope_from=leg.envelope_from,
        )
        try:
            answer = deliver(
                config, user_id="", sender=sender,
                mail=OutboundMail(
                    to=(leg.rcpt,), subject=f"{SUBJECT} {token}", body=_BODY,
                    message_id=leg.message_id, headers=(("Auto-Submitted", "auto-generated"),),
                ),
                origin="system", limited=False, system_caller="mail_probe",
            )
            # The seam's refusal is Istota's and says nothing about the server.
            leg.sent = "unsure" if isinstance(answer, Refused) else "accepted"
        except Exception as exc:  # noqa: BLE001 - a refusal is an answer; its text goes nowhere
            leg.sent = "refused" if _refused_for_good(exc) else "unsure"
            leg.refused_recipient = isinstance(exc, smtplib.SMTPRecipientsRefused)
            logger.info("mail_probe_send leg=%s outcome=%s err=%s", leg.name, leg.sent, type(exc).__name__)
            if leg.name == "control":
                return


def _refused_for_good(exc: Exception) -> bool:
    """Whether the server said no, rather than not now or nothing at all."""
    code = None
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        code = next(iter(exc.recipients.values()), (None,))[0]
    elif isinstance(exc, (smtplib.SMTPSenderRefused, smtplib.SMTPDataError)):
        code = exc.smtp_code
    return isinstance(code, int) and 500 <= code < 600


# --- The mailbox -------------------------------------------------------------


def _read(mailbox, econf, uids: Iterable[str]) -> list[_Seen]:
    from istota.skills import email as skill

    uids = sorted(set(uids), key=skill._uid_sort_key)
    if not uids:
        return []

    def build(msg) -> _Seen:
        return _Seen(
            str(msg.uid), skill._msg_to_envelope(msg, 0, econf.recipient_headers),
            {name: values[0] for name in msg.headers if (values := skill._header_all(msg, name))},
        )

    return skill._fetch_each(
        mailbox, f"UID {','.join(uids)}", limit=None, reverse=False, build=build,
        unparsed=lambda uid: None,
    )


def _first_new_uid(mailbox, folder: str) -> int:
    from istota.skills import email as skill

    upcoming = skill._folder_uidnext(mailbox, folder)
    if upcoming:
        return upcoming
    return max((int(uid) for uid in mailbox.uids("ALL") if uid.isdigit()), default=0) + 1


def _note(legs: list[_Leg], message_id: str, seen: _Seen, *, spam: bool = False) -> None:
    from istota.mail.ownership import parse_message_ids

    for leg in legs:
        if leg.message_id != message_id:
            continue
        if message_id in parse_message_ids(seen.envelope.message_id)[:1]:
            leg.seen, leg.spam = seen, spam
        else:
            leg.returned = True


def _look(mailbox, config: "Config", econf, legs: list[_Leg], token: str, watched: _Watched) -> None:
    """Read what came into the polled folder since the last look."""
    from istota.skills import email as skill

    skill._select(mailbox, config.email.poll_folder, econf)
    # `n:*` always answers the newest message, however old.
    new = [
        uid for uid in mailbox.uids(f"UID {watched.start}:*")
        if uid.isdigit() and int(uid) >= watched.start and uid not in watched.looked
    ]
    records = {leg.message_id: token for leg in legs}
    for seen in _read(mailbox, econf, new):
        message_id = own_message(records, seen.envelope)
        if message_id is not None:
            watched.own.add(seen.uid)
            _note(legs, message_id, seen)
        elif token in seen.envelope.subject:
            watched.renamed = True
    watched.looked.update(new)


def _watch(
    config: "Config", econf, legs: list[_Leg], token: str, watched: _Watched, *,
    clock: Callable[[], float], sleep: Callable[[float], None],
) -> None:
    """Look until every mail the server took is accounted for, or time is up.
    A session that breaks is opened again."""
    from istota.skills import email as skill

    deadline = clock() + WAIT_SECONDS
    waits = iter(_WAITS)
    while True:
        try:
            with skill.imap_session(econf) as mailbox:
                while True:
                    _look(mailbox, config, econf, legs, token, watched)
                    waiting = [leg for leg in legs if leg.sent in ("accepted", "unsure")
                               and leg.seen is None and not leg.returned]
                    if not waiting or clock() >= deadline:
                        return
                    sleep(next(waits, _LAST_WAIT))
        except Exception as exc:  # noqa: BLE001 - tried again until the deadline
            logger.info("mail_probe_look_failed err=%s", type(exc).__name__)
        if clock() >= deadline:
            return
        sleep(next(waits, _LAST_WAIT))


def _named_like(info, flag: str, names: tuple[str, ...]) -> bool:
    last = info.name.lower().replace(info.delim or "/", "/").rsplit("/", 1)[-1]
    return flag in {f.lower() for f in info.flags} or last in names


def _is_junk(info) -> bool:
    return _named_like(info, "\\junk", ("junk", "spam", "junk email", "junk e-mail", "bulk mail"))


def _is_trash(info) -> bool:
    return _named_like(info, "\\trash", (
        "trash", "bin", "deleted", "deleted items", "deleted messages"))


def _other_folders(mailbox, poll_folder: str) -> list:
    """The folders a server may have put a copy in, Trash last, since a server
    can move there what is deleted elsewhere."""
    folders = [
        info for info in mailbox.folder.list()
        if info.name.lower() != poll_folder.lower()
        and not {f.lower() for f in info.flags} & {"\\noselect", "\\nonexistent"}
    ]
    trash = [info for info in folders if _is_trash(info)]
    rest = sorted((info for info in folders if info not in trash),
                  key=lambda info: (not _is_junk(info), "\\sent" not in {f.lower() for f in info.flags}))
    return rest[:_MAX_FOLDERS - len(trash)] + trash


def _remove(mailbox, econf, uids: list[str]) -> bool:
    """Delete exactly ``uids`` from the open folder; False if they stay, marked.

    Without UIDPLUS a server only empties the whole folder of what is marked
    deleted, and what somebody else marked there is not ours to remove.
    """
    from istota.skills import email as skill

    targeted = skill._supports_uid_expunge(mailbox, econf)
    if not targeted and set(mailbox.uids("DELETED")) - set(uids):
        skill._uid_command(mailbox, "STORE", ",".join(uids), "+FLAGS", r"(\Deleted)")
        return False
    skill._delete_uid_batch(mailbox, uids, targeted=targeted)
    return True


def _sweep(
    config: "Config", econf, records: Mapping[str, str], *, uids: Iterable[str] = (),
    legs: list[_Leg] | None = None, everywhere: bool = True,
) -> bool:
    """Delete the probe's mails, and nothing else, from the polled folder and
    with ``everywhere`` from the others. True when none is left that it found.

    ``uids`` are candidates in the polled folder that a search for the token
    would miss: a delivery report has another subject. Each is read and has to
    pass `own_message`. A mail found as spam is noted on its leg.
    """
    from istota.skills import email as skill

    def clear(mailbox, name: str, candidates: Iterable[str]) -> list[tuple[str, _Seen]]:
        skill._select(mailbox, name, econf)
        found = set(candidates)
        for token in set(records.values()):
            found.update(mailbox.uids(f'SUBJECT "{token}"'))
        own = [
            (message_id, seen) for seen in _read(mailbox, econf, found)
            if (message_id := own_message(records, seen.envelope)) is not None
        ]
        if own and not _remove(mailbox, econf, [seen.uid for _, seen in own]):
            left.append(name)
        return own

    left: list[str] = []
    poll_folder = config.email.poll_folder
    try:
        with skill.imap_session(econf) as mailbox:
            for message_id, seen in clear(mailbox, poll_folder, uids):
                _note(legs or [], message_id, seen)
            for info in _other_folders(mailbox, poll_folder) if everywhere else ():
                try:
                    own = clear(mailbox, info.name, ())
                except Exception as exc:  # noqa: BLE001 - one folder must not keep the rest
                    logger.info("mail_probe_folder_skipped err=%s", type(exc).__name__)
                    continue
                if _is_junk(info):
                    for message_id, seen in own:
                        _note(legs or [], message_id, seen, spam=True)
    except Exception as exc:  # noqa: BLE001 - as far as it can; the next probe tries again
        logger.warning("mail_probe_sweep_failed err=%s", type(exc).__name__)
        return False
    return not left


def clear_leftovers(config: "Config", *, uids: Iterable[str] = ()) -> None:
    """Remove what a probe that is over left behind. Never raises.

    With ``uids``, from the poll: mails of a probe that came in after it had
    ended, in the polled folder alone. Without, from the daemon's gate: every
    mail of a probe whose process stopped. While a probe runs, its own to clear.
    """
    from istota.mail.support import get_email_config

    uids = list(uids)
    try:
        with db.get_db(config.db_path) as conn:
            if _live(_value(conn, _RUNNING), time.time()):
                return
            records = _records(conn, removed_too=bool(uids))
        removed = {}
        if records and _sweep(config, get_email_config(config), records, uids=uids,
                              everywhere=not uids):
            removed = records
        _end(config, None, removed)
    except Exception as exc:  # noqa: BLE001 - a poll or a gate must go on
        logger.warning("mail_probe_leftovers_failed err=%s", type(exc).__name__)


# --- The answer --------------------------------------------------------------


def _failed(reason: str, message: str) -> dict:
    return {
        "ok": False, "reason": reason, "message": message,
        "catchall": None, "recipient_header": None, "send_as": None, "notes": [],
    }


def _cannot_run(config: "Config") -> dict | None:
    email = config.email
    if not email.enabled:
        return _failed("email_off", "Email is turned off, so there is no mailbox to test.")
    if not (email.imap_host and email.smtp_host and email.bot_domain and email.bot_local_part):
        return _failed("not_set_up", "Set the mail servers and the bot's address first.")
    if email.bot_domain in SHARED_DOMAINS:
        return _failed("shared_domain", (
            f"The other addresses at {email.bot_domain} belong to other people, so the test would "
            "write to strangers. Catch-all mode needs a domain of the bot's own."
        ))
    return None


def _catchall_answer(domain: str, control: _Leg, leg: _Leg) -> dict:
    nobody = f"an address nobody has at {domain}"
    if leg.seen:
        where = " It was filed as spam." if leg.spam else ""
        return {"state": "yes", "message": f"Mail to {nobody} reaches the mailbox.{where}"}
    if leg.sent == "refused" and leg.refused_recipient:
        return {"state": "no", "message": f"The mail server refuses mail to {nobody}, so it has no catch-all rule."}
    if leg.returned:
        return {"state": "no", "message": f"Mail to {nobody} came back as undeliverable, so there is no catch-all rule."}
    if leg.sent == "accepted" and control.seen:
        return {"state": "no", "message": (
            f"Mail to {nobody} did not arrive within two minutes, and mail to the bot's address did. "
            "The catch-all rule is missing, or it delivers somewhere else."
        )}
    return {"state": UNKNOWN, "message": (
        "Could not tell: no test message arrived at all." if leg.sent == "accepted"
        else "Could not tell: the mail server did not take the test message."
    )}


def _header_named(name: str) -> str:
    return "-".join(part.capitalize() for part in name.split("-"))


def _header_answer(config: "Config", leg: _Leg) -> dict:
    configured = list(config.email.alias.recipient_headers)
    if leg.seen is None:
        return {"state": UNKNOWN, "header": None, "message": (
            "Could not tell: this needs mail that arrives through the catch-all rule."
        )}

    def names(value: str) -> bool:
        return leg.rcpt in [address.lower() for _, address in getaddresses([value])]

    for header, value in leg.seen.envelope.delivered_to:
        if names(value):
            return {"state": "listed", "header": header, "message": (
                f"The mail server writes the address into {header}, which is in recipient_headers."
            )}
    listed = {name.lower() for name in configured}
    for name, value in leg.seen.headers.items():
        if name not in listed and name not in _NOT_THE_SERVERS and names(value):
            header = _header_named(name)
            return {"state": "unlisted", "header": header, "message": (
                f"The mail server writes the address into {header}. Add it to recipient_headers."
            )}
    return {"state": "none", "header": None, "message": (
        "The mail server writes the address into no header, so an alias is found only where To or Cc "
        "names it. Mail sent to one by Bcc cannot be matched to it."
    )}


def _from_kept(control: _Leg, leg: _Leg) -> tuple[str, str]:
    """``(yes | no | unknown, why)`` for a mail from an address nobody has."""
    if leg.seen:
        if parseaddr(leg.seen.envelope.sender)[1].lower() != leg.mail_from:
            return "no", "the mail server changes the From address"
        if leg.name == "full":
            path = leg.seen.headers.get("return-path", "").strip().strip("<>").lower()
            if path and path != leg.mail_from:
                return "no", "the mail server puts the bot's address back as the envelope sender"
        return "yes", ""
    if leg.sent == "refused":
        return "no", "the mail server refuses mail from another address"
    if leg.returned:
        return "no", "such a mail came back as undeliverable"
    if leg.sent == "accepted" and control.seen:
        return "no", "such a mail was taken and did not arrive"
    return UNKNOWN, "the mail server did not take such a mail just now, or no test message arrived"


def _send_as_answer(control: _Leg, header: _Leg, full: _Leg) -> dict:
    header_ok, header_why = _from_kept(control, header)
    full_ok, full_why = _from_kept(control, full)
    if full_ok == "yes":
        said = " It does not say which envelope sender it kept." if (
            "return-path" not in full.seen.headers) else ""
        return {"state": "full", "message": (
            "The bot can send from other addresses at the domain, the envelope sender included: "
            f'[email] send_as = "full" works here.{said}'
        )}
    if header_ok == "yes":
        return {"state": "header", "message": (
            "The bot can send with another address as From and its own as the envelope sender: "
            '[email] send_as = "header" works here. '
            + (f"With both changed, {full_why}." if full_ok == "no"
               else f"With both changed it could not be told: {full_why}.")
        )}
    if header_ok == full_ok == "no":
        return {"state": "off", "message": (
            f"The bot can send only from its own address, so leave [email] send_as off: {header_why}.")}
    return {"state": UNKNOWN, "message": (
        "Could not tell whether the bot can send from other addresses: "
        f"{header_why if header_ok == UNKNOWN else full_why}."
    )}


def _result(config: "Config", legs: list[_Leg], watched: _Watched, *, removed: bool) -> dict:
    control, catchall, header, full = legs
    notes = []
    if control.spam:
        notes.append("Mail from the bot to itself was filed as spam.")
    if watched.renamed:
        notes.append(
            "The mail server gave a test message an ID of its own, so the test could not be sure the "
            "message was its own and left it in the mailbox."
        )
    if not removed:
        notes.append(
            f"Some test messages may still be in the mailbox. Their subject starts with “{SUBJECT}”."
        )
    if control.sent == "refused":
        failure = _failed("control_refused", (
            "The mail server refused a test message from the bot's mailbox to itself, so nothing "
            "else was tried."
        ))
        return {**failure, "notes": notes}
    if not control.sent or (control.sent == "unsure" and control.seen is None):
        failure = _failed("control_unsent", (
            "The mail server did not take a test message from the bot's mailbox to itself just now, "
            "so nothing else was tried. Try again in a few minutes."
        ))
        return {**failure, "notes": notes}
    arrived = any(leg.seen for leg in legs)
    return {
        "ok": arrived,
        "reason": "" if arrived else "nothing_arrived",
        "message": "The test is finished." if arrived else (
            "The mail server took the test messages and none arrived within two minutes, so little "
            "can be said."
        ),
        "catchall": _catchall_answer(config.email.bot_domain, control, catchall),
        "recipient_header": _header_answer(config, catchall),
        "send_as": _send_as_answer(control, header, full),
        "notes": [*notes, LIMITS],
    }


def result_lines(result: dict) -> list[str]:
    """The result as the command line prints it."""
    lines = []
    for label, section in (("catch-all", "catchall"), ("recipient header", "recipient_header"),
                           ("send as", "send_as")):
        found = result.get(section)
        if found:
            lines.append(f"{label}: {found.get('header') or found['state']}: {found['message']}")
    if not result["ok"]:
        lines.insert(0, result["message"])
    return lines + [f"note: {note}" for note in result["notes"]]


# --- Running one -------------------------------------------------------------


def run_probe(
    config: "Config", *, owner: str | None = None,
    clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Run the probe and answer ``{ok, reason, message, catchall,
    recipient_header, send_as, notes}``.

    ``ok`` is whether anything could be learned, not whether catch-all mode can
    be used. No text of it is the server's, and no password is in it. The mails
    are deleted however this ends, an interrupt included. ``owner`` names a
    request that may be taken up again after a restart.
    """
    from istota.mail.support import get_email_config
    from istota.skills import email as skill
    from istota.webui.setup_checks import check_mailbox

    refusal = _cannot_run(config)
    if refusal is not None:
        return refusal
    owner = owner or f"cli:{uuid.uuid4().hex}"
    token = secrets.token_hex(16)
    legs = _legs(config)
    try:
        if not _begin(config, owner, token, legs, time.time()):
            return _failed("busy", "Another test of the mailbox is running. Try again in a few minutes.")
    except sqlite3.Error as exc:
        logger.warning("mail_probe_unrecorded err=%s", type(exc).__name__)
        return _failed("no_database", "Istota's database cannot be written, so no test was sent.")

    def stage(name: str) -> None:
        try:
            with db.get_db(config.db_path) as conn:
                _set_running(conn, owner, name, time.time())
        except sqlite3.Error as exc:
            logger.info("mail_probe_stage_unwritten err=%s", type(exc).__name__)
        if progress is not None:
            progress(name)

    econf = get_email_config(config)
    watched = None
    removed = True
    records = {leg.message_id: token for leg in legs}
    try:
        stage("signing_in")
        signin = check_mailbox(get_email_config(config))
        if not signin.ok:
            return _failed("unreachable", signin.message)
        try:
            with skill.imap_session(econf) as mailbox:
                skill._select(mailbox, config.email.poll_folder, econf)
                watched = _Watched(_first_new_uid(mailbox, config.email.poll_folder))
        except Exception as exc:  # noqa: BLE001 - signed in a moment ago; the folder is the likely cause
            logger.warning("mail_probe_folder_unreadable err=%s", type(exc).__name__)
            return _failed("unreachable", "Signed in, but the bot's mail folder could not be opened.")
        stage("sending")
        _send(config, econf, legs, token)
        if legs[0].sent != "refused":
            stage("waiting")
            _watch(config, econf, legs, token, watched, clock=clock, sleep=sleep)
    finally:
        cleared: dict[str, str] = {}
        if watched is not None:
            stage("cleaning_up")
            try:
                with db.get_db(config.db_path) as conn:
                    records = {**_records(conn, removed_too=False), **records}
            except sqlite3.Error:
                pass
            removed = _sweep(config, econf, records, uids=watched.own, legs=legs)
            cleared = records if removed else {}
        else:
            cleared = dict(records)
        _end(config, owner, cleared)
    return _result(config, legs, watched, removed=removed)


# --- From the web, through the daemon ----------------------------------------


def request_probe(config: "Config", user_id: str, *, now: float | None = None) -> str:
    """Ask the daemon to run the probe on its next tick. Returns the request's id.

    One waits or runs at a time for the whole installation (`TooManyRequests`).
    """
    with db.get_db(config.db_path) as conn:
        if _live(_value(conn, _RUNNING), time.time()):
            raise TooManyRequests(user_id)
    return daemon_queue.request(config, _QUEUE, user_id, {}, max_per_hour=MAX_PER_HOUR, now=now)


def read_state(config: "Config", user_id: str, request_id: str) -> dict:
    """`daemon_queue.read_answer`, with the ``stage`` a pending request is at:
    ``queued``, or what `run_probe` last said."""
    state = daemon_queue.read_answer(config, _QUEUE, user_id, request_id)
    if state["status"] == daemon_queue.PENDING:
        with db.get_db(config.db_path) as conn:
            running = _value(conn, _RUNNING) or {}
        mine = running.get("owner") == request_id
        state["stage"] = running.get("stage", "queued") if mine else "queued"
    return state


def refusal(config: "Config") -> dict | None:
    """Why the probe cannot be run here at all, as its result, or None."""
    return _cannot_run(config)


def work_waiting(config: "Config") -> bool:
    """Whether the daemon has a request to answer or a stopped probe to clear
    up after. One indexed read, for the dispatch loop."""
    if not Path(config.db_path).exists():
        return False
    with db.get_db(config.db_path, busy_timeout_ms=daemon_queue.POLL_BUSY_MS) as conn:
        running = _value(conn, _RUNNING)
        if running is not None and not _live(running, time.time()):
            return True
    return daemon_queue.requests_pending(config, _QUEUE)


def _answer(config: "Config", request: dict) -> dict:
    try:
        asked = datetime.strptime(request["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - asked).total_seconds()
    except (KeyError, TypeError, ValueError):
        age = _REQUEST_MAX_AGE + 1
    if age > _REQUEST_MAX_AGE:
        return _failed("too_late", "The scheduler was not running when the test was asked for. Try again.")
    return run_probe(config, owner=request["id"])


def answer_pending(config: "Config") -> None:
    """The gate's work: clear up after a probe whose process stopped, then run
    what was asked for. Never raises."""
    if not daemon_queue.requests_pending(config, _QUEUE):
        clear_leftovers(config)
        return
    daemon_queue.answer_pending(
        config, _QUEUE, lambda request: _answer(config, request),
        lambda: _failed("error", "The test could not be run."),
    )
