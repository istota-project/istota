"""Alias addresses in catch-all mode: the mint, the store and its limits.

With ``[email] catchall_domain`` on, every address at the bot's domain is
Istota's. An alias is a random one, ``{random}@{bot_domain}``, made for one
user and one service. Its row says whose mail it is, and for what; the address
itself names neither, since it ends up in the service's database. Being hard
to guess is all that tells a live alias from any other local part.

**An alias proves where a mail was sent, never who wrote it.** What is filed
here is untrusted for as long as it is kept, and knowing an alias makes no
sender trusted.

A purpose decides what becomes of the mail: ``notify`` files it and tells the
user, ``discard`` only counts it, and ``signup`` is for the credential path
alone, because its mail can start a task. ``mint_alias`` therefore makes no
signup alias, and neither ``revoke_alias`` nor ``restore_alias`` touches one:
its credential does, or Istota would go on using an address that takes no mail.
``feed`` is mail read as the user's feeds. ``feeds/alias_mail.py`` makes such an
address together with the source that reads it, so no surface offers the purpose.

A signup alias is ``reserved`` before its credential is written and ``live`` in
the transaction that writes it, so a reserved row nobody is working on has no
credential and may be deleted.

Functions work on the caller's connection and commit nothing. Those a user
reaches take that user's id and answer for no other, whatever the row's id.
"""

from __future__ import annotations

import logging
import re
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, field, fields
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import TYPE_CHECKING

from istota.config import Config
from istota.lib.head_tail import head_and_tail
from istota.lib.sqlite_util import connect_read_only
from istota.sandbox.user_scope import is_scopable_user_id

if TYPE_CHECKING:
    from pathlib import Path

    from istota.mail.send import OutboundMail

logger = logging.getLogger(__name__)

#: Lowercase letters and digits without i, l, o, 0 and 1, so that an address
#: read aloud or copied off a screen is not mistaken for another.
ALIAS_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

PURPOSES = ("notify", "signup", "discard", "feed")

#: Set for a skill process by the skill proxy when it has counted the call against
#: ``[security] alias_mints_per_task``. Without it the skill makes no alias.
MINT_COUNTED_VAR = "ISTOTA_ALIAS_MINT_COUNTED"

_MINT_ATTEMPTS = 8
#: Longer than writing a credential takes.
_RESERVATION_MAX_AGE = "-5 minutes"
_SERVICE_MAX_CHARS = 64
_SERVICE = re.compile(rf"[a-z0-9_-]{{1,{_SERVICE_MAX_CHARS}}}")
LABEL_MAX_CHARS = 200
#: A stored sender or subject.
_HEADER_MAX_CHARS = 2000
#: A stored Message-ID, References or Reply-To; a long thread has a long References.
_REPLY_HEADER_MAX_CHARS = 16384


class AliasRefused(ValueError):
    """Why an alias was not made or changed. ``reason`` is a code for a caller to branch on."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Alias:
    """A row of ``email_aliases``, the fields in the table's own order."""

    id: int
    alias: str
    user_id: str
    service: str
    purpose: str
    status: str
    label: str | None
    created_at: str
    revoked_at: str | None
    window_opened_at: str | None
    signup_task_id: int | None
    last_received_at: str | None
    received_count: int
    feed_ref: str | None = field(repr=False)  # joins it to its source, and is shown nowhere


@dataclass(frozen=True)
class AliasMessage:
    """A row of ``alias_messages``, the fields in the table's own order."""

    id: int
    alias_id: int
    user_id: str
    sender_email: str
    sender_domain: str
    subject: str | None
    body: str | None
    body_blanked_at: str | None
    message_id: str | None
    references: str | None
    reply_to: str | None
    sign_in: int
    received_at: str


_ALIAS_COLUMNS = ", ".join(f.name for f in fields(Alias))
_MESSAGE_COLUMNS = ", ".join(f'"{f.name}"' for f in fields(AliasMessage))


def generate_local_part(length: int) -> str:
    return "".join(secrets.choice(ALIAS_ALPHABET) for _ in range(length))


def service_for_label(label: str) -> str:
    """The service slug for what a person wrote, for :func:`mint_alias`.

    Nobody has to choose one, so any label gives one. Accents are dropped first;
    a label with nothing left in it (another script, a symbol) is ``unnamed``,
    and the label stays what the user reads.
    """
    plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return slug[:_SERVICE_MAX_CHARS].rstrip("-") or "unnamed"


def catchall_on(config: Config) -> bool:
    """Whether mail can reach an alias at all."""
    return bool(config.email.catchall_domain and config.email.bot_domain)


def require_catchall(config: Config) -> None:
    """Refuse while no mail could reach an alias. Every surface asks this first."""
    if not catchall_on(config):
        raise AliasRefused("catchall_off", "catch-all mode is off")


def _over_limit(user_id: str, limit: int) -> AliasRefused:
    return AliasRefused("limit", f"{user_id} already has {limit} aliases, the most allowed")


def mint_alias(
    conn: sqlite3.Connection, config: Config, user_id: str, service: str,
    *, purpose: str = "notify", label: str | None = None, feed_ref: str | None = None,
) -> Alias:
    """Make a live alias of ``user_id``'s for ``service``. Raises :class:`AliasRefused`.

    ``feed_ref`` is the token of the source that reads the mail, and goes with
    the purpose ``feed`` alone.
    """
    if purpose not in PURPOSES or purpose == "signup" or (purpose == "feed") != bool(feed_ref):
        raise AliasRefused("bad_purpose", f"an alias cannot be made for {purpose!r}")
    return _insert_alias(
        conn, config, user_id, service, purpose=purpose, status="live", label=label,
        feed_ref=feed_ref)


def reserve_signup(
    conn: sqlite3.Connection, config: Config, user_id: str, service: str,
) -> Alias:
    """The address a new credential named ``service`` will have as its username.

    It files nothing until :func:`activate_signup`. Raises :class:`AliasRefused`.
    """
    drop_stale_reservations(conn)
    if conn.execute(
        "SELECT 1 FROM email_aliases WHERE user_id = ? AND service = ? "
        "AND purpose = 'signup' AND status != 'revoked'", (user_id, service),
    ).fetchone():
        raise AliasRefused("signup_exists", f"a signup address for {service} exists already")
    return _insert_alias(conn, config, user_id, service, purpose="signup", status="reserved")


def activate_signup(conn: sqlite3.Connection, alias: Alias) -> bool:
    """Let a reserved alias take mail, and open its window for one follow-up task.
    For the transaction that stores the credential. False when nothing was reserved."""
    return conn.execute(
        "UPDATE email_aliases SET status = 'live', window_opened_at = datetime('now') "
        "WHERE id = ? AND purpose = 'signup' AND status = 'reserved'", (alias.id,),
    ).rowcount == 1


def cancel_signup(conn: sqlite3.Connection, alias: Alias) -> None:
    conn.execute(
        "DELETE FROM email_aliases WHERE id = ? AND purpose = 'signup' AND status = 'reserved'",
        (alias.id,))


def drop_stale_reservations(conn: sqlite3.Connection) -> int:
    """Delete what a process that died before storing its credential left reserved."""
    return conn.execute(
        "DELETE FROM email_aliases WHERE purpose = 'signup' AND status = 'reserved' "
        "AND created_at <= datetime('now', ?)", (_RESERVATION_MAX_AGE,),
    ).rowcount


def end_signup(conn: sqlite3.Connection, user_id: str, service: str) -> bool:
    """Revoke the alias of a credential that is going away, whether or not the mode is on."""
    return conn.execute(
        "UPDATE email_aliases SET status = 'revoked', revoked_at = datetime('now') "
        "WHERE user_id = ? AND service = ? AND purpose = 'signup' AND status != 'revoked'",
        (user_id, service),
    ).rowcount > 0


def get_signup_alias(conn: sqlite3.Connection, user_id: str, service: str) -> Alias | None:
    """The newest alias a credential named ``service`` was stored with. A credential
    made again has an address of its own, and the old one's mail is not its."""
    row = conn.execute(
        f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE user_id = ? AND service = ? "
        "AND purpose = 'signup' AND status != 'reserved' ORDER BY id DESC LIMIT 1",
        (user_id, service),
    ).fetchone()
    return Alias(*row) if row else None


def start_signup_followup(
    conn: sqlite3.Connection, config: Config, alias: Alias,
) -> int | None:
    """The task that reads a signup alias's first mail, or None when none is due.

    One for the life of the alias and only inside its window, since anybody may
    write to the address. The prompt holds nothing the mail said. A failure is
    raised with nothing written, so the next mail can try again.
    """
    from istota import db

    if alias.purpose != "signup" or alias.signup_task_id is not None or not db.signup_window_open(
            alias.window_opened_at, config.email.signup_task_window_minutes):
        return None
    conn.execute("SAVEPOINT signup_followup")
    try:
        task_id = db.create_signup_task(conn, alias.user_id, alias.service)
        claimed = conn.execute(
            "UPDATE email_aliases SET signup_task_id = ? WHERE id = ? AND signup_task_id IS NULL",
            (task_id, alias.id),
        ).rowcount == 1
        if not claimed:
            conn.execute("ROLLBACK TO signup_followup")
    except BaseException:
        conn.execute("ROLLBACK TO signup_followup")
        raise
    finally:
        conn.execute("RELEASE signup_followup")
    return task_id if claimed else None


def _insert_alias(
    conn: sqlite3.Connection, config: Config, user_id: str, service: str,
    *, purpose: str, status: str, label: str | None = None, feed_ref: str | None = None,
) -> Alias:
    require_catchall(config)
    domain = config.email.bot_domain
    if not is_scopable_user_id(user_id):
        raise AliasRefused("bad_user", f"{user_id!r} cannot own an alias")
    if not _SERVICE.fullmatch(service or ""):
        raise AliasRefused(
            "bad_service", "a service is 1 to 64 lowercase letters, digits, underscores and hyphens")

    settings = config.email.alias
    taken = {
        config.email.bot_local_part, config.email.shared_address, *settings.reserved_local_parts,
    }
    taken.update(user.lower() for user in config.users)
    label = _stored_label(label)
    limit = settings.max_aliases_per_user
    for _ in range(_MINT_ATTEMPTS):
        local = generate_local_part(settings.local_part_length)
        if local in taken:
            continue
        try:
            # Counted inside the insert, so that two connections cannot both
            # find the last free place.
            cursor = conn.execute(
                "INSERT INTO email_aliases (alias, user_id, service, purpose, status, label, feed_ref) "
                "SELECT ?, ?, ?, ?, ?, ?, ? WHERE ? = 0 OR "
                "(SELECT COUNT(*) FROM email_aliases WHERE user_id = ? AND status != 'revoked') < ?",
                (f"{local}@{domain}", user_id, service, purpose, status, label, feed_ref,
                 limit, user_id, limit),
            )
        except sqlite3.IntegrityError:
            continue
        if cursor.rowcount != 1:
            raise _over_limit(user_id, limit)
        return Alias(*conn.execute(
            f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE id = ?", (cursor.lastrowid,),
        ).fetchone())
    raise AliasRefused("no_free_address", f"no free address in {_MINT_ATTEMPTS} draws")


def _stored_label(label: str | None) -> str | None:
    return " ".join((label or "").split())[:LABEL_MAX_CHARS] or None


def get_alias_by_address(conn: sqlite3.Connection, address: str) -> Alias | None:
    """The alias at ``address``, whoever owns it and whatever its status."""
    row = conn.execute(
        f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE alias = ?", (address.strip().lower(),),
    ).fetchone()
    return Alias(*row) if row else None


def is_alias_local_part(db_path: Path, local_part: str, domain: str) -> bool:
    """Whether an alias, whatever its status, is ``local_part`` at ``domain``.
    False when the database cannot say."""
    if not Path(db_path).exists():
        return False
    try:
        with closing(connect_read_only(db_path)) as conn:
            return get_alias_by_address(conn, f"{local_part}@{domain}") is not None
    except (sqlite3.Error, OSError):
        return False


def get_own_alias(conn: sqlite3.Connection, user_id: str, address: str) -> Alias | None:
    """``user_id``'s alias at ``address``; another user's is None, as no alias is."""
    alias = get_alias_by_address(conn, address)
    return alias if alias is not None and alias.user_id == user_id else None


def get_own_alias_by_id(conn: sqlite3.Connection, user_id: str, alias_id: int) -> Alias | None:
    """The same by the row's id."""
    row = conn.execute(
        f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE id = ? AND user_id = ?",
        (alias_id, user_id),
    ).fetchone()
    return Alias(*row) if row else None


def alias_owners(conn: sqlite3.Connection) -> list[str]:
    """Every user id with an alias, for the operator's listing alone."""
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT user_id FROM email_aliases ORDER BY user_id")]


def list_aliases(conn: sqlite3.Connection, user_id: str) -> list[Alias]:
    """``user_id``'s aliases, revoked ones too, newest first."""
    return [Alias(*row) for row in conn.execute(
        f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE user_id = ? ORDER BY id DESC", (user_id,),
    )]


def revoke_alias(conn: sqlite3.Connection, user_id: str, alias_id: int) -> bool:
    """End ``user_id``'s alias; False when it is not theirs or is revoked already.

    The row stays, so that its address stays taken and its mail private.
    Raises :class:`AliasRefused` on a signup alias.
    """
    _refuse_signup(conn, user_id, alias_id)
    cursor = conn.execute(
        "UPDATE email_aliases SET status = 'revoked', revoked_at = datetime('now') "
        "WHERE id = ? AND user_id = ? AND status != 'revoked'", (alias_id, user_id),
    )
    return cursor.rowcount == 1


def revoke_feed_aliases(conn: sqlite3.Connection, user_id: str, feed_ref: str) -> int:
    """End every address of ``user_id``'s whose mail the source ``feed_ref`` reads; how many."""
    return conn.execute(
        "UPDATE email_aliases SET status = 'revoked', revoked_at = datetime('now') "
        "WHERE user_id = ? AND feed_ref = ? AND purpose = 'feed' AND status != 'revoked'",
        (user_id, feed_ref),
    ).rowcount


def label_feed_aliases(
    conn: sqlite3.Connection, user_id: str, feed_ref: str, label: str,
) -> None:
    """Label every address of ``user_id``'s whose mail the source ``feed_ref`` reads."""
    conn.execute(
        "UPDATE email_aliases SET label = ? WHERE user_id = ? AND feed_ref = ? AND purpose = 'feed'",
        (_stored_label(label), user_id, feed_ref),
    )


def restore_alias(
    conn: sqlite3.Connection, config: Config, user_id: str, alias_id: int,
) -> bool:
    """Take mail at ``user_id``'s revoked alias again; False when it is not theirs
    or is not revoked. Raises :class:`AliasRefused` on a signup alias, on a feed
    address whose source is gone, over the user's limit, and with catch-all mode off."""
    require_catchall(config)
    _refuse_signup(conn, user_id, alias_id)
    alias = get_own_alias_by_id(conn, user_id, alias_id)
    limit = config.email.alias.max_aliases_per_user
    revoked = "FROM email_aliases WHERE id = ? AND user_id = ? AND status = 'revoked'"
    cursor = conn.execute(
        "UPDATE email_aliases SET status = 'live', revoked_at = NULL "
        f"WHERE id IN (SELECT id {revoked}) AND (? = 0 OR "
        "(SELECT COUNT(*) FROM email_aliases WHERE user_id = ? AND status != 'revoked') < ?)",
        (alias_id, user_id, limit, user_id, limit),
    )
    if cursor.rowcount == 1:
        # Asked after the write, whose lock keeps `alias_mail.delete_source` from
        # its last look for live addresses until this is settled.
        if alias is not None and alias.feed_ref and not _has_feed_source(config, alias):
            conn.execute(
                "UPDATE email_aliases SET status = 'revoked', revoked_at = ? WHERE id = ?",
                (alias.revoked_at, alias.id))
            raise AliasRefused("feed_gone", "the feeds this address was for have been removed")
        return True
    if conn.execute(f"SELECT 1 {revoked}", (alias_id, user_id)).fetchone():
        raise _over_limit(user_id, limit)
    return False


def _has_feed_source(config: Config, alias: Alias) -> bool:
    from istota.feeds.alias_mail import source_tokens

    return alias.feed_ref in source_tokens(config, alias.user_id)


def _refuse_signup(conn: sqlite3.Connection, user_id: str, alias_id: int) -> None:
    if conn.execute(
        "SELECT 1 FROM email_aliases WHERE id = ? AND user_id = ? AND purpose = 'signup'",
        (alias_id, user_id),
    ).fetchone():
        raise AliasRefused(
            "signup_alias", "this alias belongs to a credential, and is turned off by removing that")


def count_received(conn: sqlite3.Connection, alias_id: int) -> None:
    """Record that mail reached the alias, filed or not."""
    conn.execute(
        "UPDATE email_aliases SET received_count = received_count + 1, "
        "last_received_at = datetime('now') WHERE id = ?", (alias_id,),
    )


def _storable(value: str | None) -> str:
    # A lone surrogate out of malformed MIME cannot be written to SQLite.
    return (value or "").encode("utf-8", "replace").decode("utf-8")


def _reply_header(value: str | None) -> str | None:
    """A header a reply is built from, or None when it is too long to be real:
    part of an id or an address would be a different one."""
    value = _storable(value).strip()
    return value if value and len(value) <= _REPLY_HEADER_MAX_CHARS else None


def file_message(
    conn: sqlite3.Connection, config: Config, alias: Alias, *, sender: str,
    subject: str | None, body: str | None, message_id: str | None = None,
    references: str | None = None, reply_to: str | None = None, sign_in: bool = False,
) -> int | None:
    """Count a mail to ``alias`` and file it; its row id, or None over the hourly cap.

    Anybody may write to any address at the domain, so what one alias can
    store is bounded: a rate, a number of messages of which the newest are
    kept, and a length for each body.

    ``sign_in`` is what `marks.is_auth_mail` said of the whole mail. The row keeps
    too little of it to ask again: a mark in a header or on an attached mail is gone.
    """
    settings = config.email.alias
    count_received(conn, alias.id)
    recent = conn.execute(
        "SELECT COUNT(*) FROM alias_messages WHERE alias_id = ? "
        "AND received_at > datetime('now', '-1 hour')", (alias.id,),
    ).fetchone()[0]
    # Rows over the store's size are deleted, so a rate above it is never counted.
    if recent >= min(settings.max_filed_per_alias_per_hour, settings.max_filed_per_alias):
        if alias.purpose != "feed":  # no log names who writes to the user's feeds
            logger.info("Mail from %r to alias %s is over its hourly cap and was not filed",
                        sender[:_HEADER_MAX_CHARS], alias.alias)
        return None

    address = _storable(parseaddr(sender)[1] or sender)[:_HEADER_MAX_CHARS]
    domain = address.rsplit("@", 1)[1].lower() if "@" in address else ""
    cursor = conn.execute(
        "INSERT INTO alias_messages (alias_id, user_id, sender_email, sender_domain, subject, body, "
        'message_id, "references", reply_to, sign_in) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            alias.id, alias.user_id, address, domain, _storable(subject)[:_HEADER_MAX_CHARS],
            head_and_tail(_storable(body), settings.max_body_chars)[0],
            _reply_header(message_id), _reply_header(references), _reply_header(reply_to),
            int(sign_in),
        ),
    )
    conn.execute(
        "DELETE FROM alias_messages WHERE alias_id = ? AND id NOT IN "
        "(SELECT id FROM alias_messages WHERE alias_id = ? ORDER BY id DESC LIMIT ?)",
        (alias.id, alias.id, settings.max_filed_per_alias),
    )
    return cursor.lastrowid


def list_messages(
    conn: sqlite3.Connection, user_id: str, alias_id: int, *, limit: int = 50,
    before: int | None = None,
) -> list[AliasMessage]:
    """The mail filed under ``user_id``'s alias, newest first, or what is older than
    the row ``before``. Untrusted content."""
    return [AliasMessage(*row) for row in conn.execute(
        f"SELECT {_MESSAGE_COLUMNS} FROM alias_messages WHERE alias_id = ? AND user_id = ? "
        "AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
        (alias_id, user_id, before, before, max(0, limit)),
    )]


def count_messages(conn: sqlite3.Connection, user_id: str) -> dict[int, int]:
    """How many mails are filed under each of ``user_id``'s aliases, by alias id."""
    return dict(conn.execute(
        "SELECT alias_id, COUNT(*) FROM alias_messages WHERE user_id = ? GROUP BY alias_id",
        (user_id,),
    ).fetchall())


def without_sign_in_mail(
    conn: sqlite3.Connection, messages: list[AliasMessage],
) -> list[AliasMessage]:
    """``messages`` less the mail that carries or answers Istota's own sign-in mail,
    which no reader but the operator's terminal shows."""
    from istota.mail.marks import is_auth_mail

    return [m for m in messages if not m.sign_in and not is_auth_mail(conn, m)]


#: How a page starts, and a mark that it is one: a text mail may open with
#: `<https://...>` or an address in angle brackets.
_PAGE_START = re.compile(r"\ufeff?\s*<(?:!doctype\b|!--|\?xml\b|/?[a-z][a-z0-9]*(?=[\s/>]))", re.I)
_PAGE_MARK = re.compile(r"</[a-z][a-z0-9]*\s*>|<br\b", re.I)
_LINK = re.compile(r"\[([^\[\]]*)\]\((https?://[^\s()]+)\)", re.I)


def message_text(body: str) -> str:
    """A filed body as text for a person to read, each link's address written out.

    A mail with no text part is filed as its HTML. The result is as untrusted
    as the body, and is text: whoever shows it escapes it.
    """
    if not (_PAGE_START.match(body) and _PAGE_MARK.search(body)):
        return body
    return _LINK.sub(lambda m: f"{m.group(1)} ({m.group(2)})", html_as_markdown(body))


def html_as_markdown(html: str) -> str:
    """A mail's HTML as markdown, every link exactly as it was sent: one that
    confirms something may count the click on its redirect."""
    from istota.briefings.sources._html import html_to_markdown

    # Under another name, as the converter searches the whole body once for each `<img`.
    return html_to_markdown(re.sub(r"<(?=/?img)", "<x-", html, flags=re.I), max_links=0, curate=False)


def get_message(conn: sqlite3.Connection, user_id: str, message_id: int) -> AliasMessage | None:
    """One filed mail of ``user_id``'s; another user's is None, as no mail is. Untrusted content."""
    row = conn.execute(
        f"SELECT {_MESSAGE_COLUMNS} FROM alias_messages WHERE id = ? AND user_id = ?",
        (message_id, user_id),
    ).fetchone()
    return AliasMessage(*row) if row else None


def record_sent_as(conn: sqlite3.Connection, *, message_id: str, user_id: str, from_addr: str) -> None:
    """Mark a mail about to leave from ``from_addr``, an address other than the bot's."""
    conn.execute(
        "INSERT OR REPLACE INTO sent_as (message_id, user_id, from_addr) VALUES (?, ?, ?)",
        (message_id, user_id, from_addr),
    )


def drop_sent_as(conn: sqlite3.Connection, message_id: str) -> None:
    """Take the mark off a mail the server refused."""
    conn.execute("DELETE FROM sent_as WHERE message_id = ?", (message_id,))


def sent_as_alias(conn: sqlite3.Connection, message_ids: Iterable[str]) -> dict[str, int]:
    """Which of ``message_ids`` left from an alias, whatever its status, each
    with the alias's id.

    Such a mail starts no thread: its Message-ID is in the hands of a service
    that knows the alias and nothing else, so an answer naming it places no
    mail, joins no room and is no reply to the bot or the user.
    """
    ids = list(dict.fromkeys(message_ids))
    found: dict[str, int] = {}
    for start in range(0, len(ids), 500):
        some = ids[start:start + 500]
        found.update(conn.execute(
            "SELECT s.message_id, a.id FROM sent_as s JOIN email_aliases a ON a.alias = s.from_addr "
            f"WHERE s.message_id IN ({','.join('?' * len(some))})", some,
        ).fetchall())
    return found


def list_sent(conn: sqlite3.Connection, alias: Alias, *, limit: int = 50) -> tuple[int, list[sqlite3.Row]]:
    """How many mails left from ``alias``, and the newest: ``sent_at``,
    ``message_id``, ``to_addr`` and ``subject``, the last two None where the
    send left no record."""
    mine = (alias.user_id, alias.alias)
    total = conn.execute(
        "SELECT COUNT(*) FROM sent_as WHERE user_id = ? AND from_addr = ?", mine).fetchone()[0]
    return total, conn.execute(
        "SELECT s.sent_at, s.message_id, MAX(e.to_addr) AS to_addr, MAX(e.subject) AS subject "
        "FROM sent_as s LEFT JOIN sent_emails e ON e.message_id = s.message_id AND e.user_id = s.user_id "
        "WHERE s.user_id = ? AND s.from_addr = ? GROUP BY s.message_id "
        "ORDER BY s.sent_at DESC, s.rowid DESC LIMIT ?", (*mine, limit),
    ).fetchall()


def reply_to(
    conn: sqlite3.Connection, config: Config, user_id: str, message_id: int, *,
    body: str, html: bool = False, attachments: Iterable[Path] = (),
) -> tuple[Alias, OutboundMail]:
    """A reply to one of ``user_id``'s filed mails, and the alias it leaves from.

    It goes where the mail asked for replies, else to its sender, and never to
    an address of Istota's own, which a stranger can put in Reply-To. Nothing
    of the mail but its subject and ids is in it. Whether the alias may still
    be sent as is the send seam's to say.
    """
    from istota.mail.ownership import is_bot_address
    from istota.mail.send import OutboundMail
    from istota.skills.email import reply_subject

    message = get_message(conn, user_id, message_id)
    alias = get_own_alias_by_id(conn, user_id, message.alias_id) if message else None
    if message is None or alias is None or not without_sign_in_mail(conn, [message]):
        raise AliasRefused("not_found", "none of your aliases has a mail with that id")
    to = next((
        address for _, address in getaddresses([message.reply_to or "", message.sender_email])
        if re.fullmatch(r"[^\s@<>,;]+@[^\s@<>,;]+", address) and not is_bot_address(config, address)
    ), None)
    if to is None:
        raise AliasRefused("no_address", "that mail names no address a reply could go to")
    return alias, OutboundMail(
        to=(to,), subject=reply_subject(message.subject or ""), body=body, html=html,
        attachments=tuple(attachments), in_reply_to=message.message_id,
        references=" ".join(filter(None, (message.references, message.message_id))) or None,
    )


def message_owner(conn: sqlite3.Connection, message_id: int) -> str | None:
    """Whose filed mail this is, for the operator's command alone."""
    row = conn.execute("SELECT user_id FROM alias_messages WHERE id = ?", (message_id,)).fetchone()
    return row[0] if row else None


def sender_domains(conn: sqlite3.Connection, user_id: str) -> dict[int, list[str]]:
    """The domains that wrote to each of ``user_id``'s aliases, by alias id, the
    latest to write first. As untrusted as the mail they come from."""
    found: dict[int, list[str]] = {}
    for alias_id, domain in conn.execute(
        "SELECT alias_id, sender_domain FROM alias_messages "
        "WHERE user_id = ? AND sender_domain != '' "
        "GROUP BY alias_id, sender_domain ORDER BY MAX(id) DESC", (user_id,),
    ):
        found.setdefault(alias_id, []).append(domain)
    return found


def prune_bodies(conn: sqlite3.Connection, retention_days: int) -> int:
    """Blank the bodies older than ``retention_days`` and keep their rows; how many."""
    cursor = conn.execute(
        "UPDATE alias_messages SET body = NULL, body_blanked_at = datetime('now') "
        "WHERE body IS NOT NULL AND received_at < datetime('now', ?)",
        (f"-{max(0, retention_days)} days",),
    )
    return cursor.rowcount
