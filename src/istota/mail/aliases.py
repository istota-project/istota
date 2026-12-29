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
alone, because its mail can start a task. ``mint_alias`` therefore makes the
first two.

Functions work on the caller's connection and commit nothing. Those a user
reaches take that user's id and answer for no other, whatever the row's id.
"""

from __future__ import annotations

import logging
import re
import secrets
import sqlite3
from dataclasses import dataclass, fields
from email.utils import parseaddr

from istota.config import Config
from istota.lib.head_tail import head_and_tail
from istota.sandbox.user_scope import is_scopable_user_id

logger = logging.getLogger(__name__)

#: Lowercase letters and digits without i, l, o, 0 and 1, so that an address
#: read aloud or copied off a screen is not mistaken for another.
ALIAS_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

PURPOSES = ("notify", "signup", "discard")

_MINT_ATTEMPTS = 8
_SERVICE = re.compile(r"[a-z0-9_-]{1,64}")
_LABEL_MAX_CHARS = 200
#: A stored sender or subject.
_HEADER_MAX_CHARS = 2000
#: A stored Message-ID, References or Reply-To; a long thread has a long References.
_REPLY_HEADER_MAX_CHARS = 16384


class AliasRefused(ValueError):
    """Why an alias was not made. ``reason`` is a code for a caller to branch on."""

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
    received_at: str


_ALIAS_COLUMNS = ", ".join(f.name for f in fields(Alias))
_MESSAGE_COLUMNS = ", ".join(f'"{f.name}"' for f in fields(AliasMessage))


def generate_local_part(length: int) -> str:
    return "".join(secrets.choice(ALIAS_ALPHABET) for _ in range(length))


def mint_alias(
    conn: sqlite3.Connection, config: Config, user_id: str, service: str,
    *, purpose: str = "notify", label: str | None = None,
) -> Alias:
    """Make a live alias of ``user_id``'s for ``service``. Raises :class:`AliasRefused`."""
    domain = config.email.bot_domain
    if not config.email.catchall_domain or not domain:
        raise AliasRefused("catchall_off", "catch-all mode is off")
    if not is_scopable_user_id(user_id):
        raise AliasRefused("bad_user", f"{user_id!r} cannot own an alias")
    if not _SERVICE.fullmatch(service or ""):
        raise AliasRefused(
            "bad_service", "a service is 1 to 64 lowercase letters, digits, underscores and hyphens")
    if purpose not in PURPOSES or purpose == "signup":
        raise AliasRefused("bad_purpose", f"an alias cannot be made for {purpose!r}")

    settings = config.email.alias
    taken = {config.email.bot_local_part, *settings.reserved_local_parts}
    taken.update(user.lower() for user in config.users)
    label = " ".join((label or "").split())[:_LABEL_MAX_CHARS] or None
    limit = settings.max_aliases_per_user
    for _ in range(_MINT_ATTEMPTS):
        local = generate_local_part(settings.local_part_length)
        if local in taken:
            continue
        try:
            # Counted inside the insert, so that two connections cannot both
            # find the last free place.
            cursor = conn.execute(
                "INSERT INTO email_aliases (alias, user_id, service, purpose, label) "
                "SELECT ?, ?, ?, ?, ? WHERE ? = 0 OR "
                "(SELECT COUNT(*) FROM email_aliases WHERE user_id = ? AND status != 'revoked') < ?",
                (f"{local}@{domain}", user_id, service, purpose, label, limit, user_id, limit),
            )
        except sqlite3.IntegrityError:
            continue
        if cursor.rowcount != 1:
            raise AliasRefused("limit", f"{user_id} already has {limit} aliases, the most allowed")
        return Alias(*conn.execute(
            f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE id = ?", (cursor.lastrowid,),
        ).fetchone())
    raise AliasRefused("no_free_address", f"no free address in {_MINT_ATTEMPTS} draws")


def get_alias_by_address(conn: sqlite3.Connection, address: str) -> Alias | None:
    """The alias at ``address``, whoever owns it and whatever its status."""
    row = conn.execute(
        f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE alias = ?", (address.strip().lower(),),
    ).fetchone()
    return Alias(*row) if row else None


def list_aliases(conn: sqlite3.Connection, user_id: str) -> list[Alias]:
    """``user_id``'s aliases, revoked ones too, newest first."""
    return [Alias(*row) for row in conn.execute(
        f"SELECT {_ALIAS_COLUMNS} FROM email_aliases WHERE user_id = ? ORDER BY id DESC", (user_id,),
    )]


def revoke_alias(conn: sqlite3.Connection, user_id: str, alias_id: int) -> bool:
    """End ``user_id``'s alias; False when it is not theirs or is revoked already.

    The row stays, so that its address stays taken and its mail private.
    """
    cursor = conn.execute(
        "UPDATE email_aliases SET status = 'revoked', revoked_at = datetime('now') "
        "WHERE id = ? AND user_id = ? AND status != 'revoked'", (alias_id, user_id),
    )
    return cursor.rowcount == 1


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
    references: str | None = None, reply_to: str | None = None,
) -> int | None:
    """Count a mail to ``alias`` and file it; its row id, or None over the hourly cap.

    Anybody may write to any address at the domain, so what one alias can
    store is bounded: a rate, a number of messages of which the newest are
    kept, and a length for each body.
    """
    settings = config.email.alias
    count_received(conn, alias.id)
    recent = conn.execute(
        "SELECT COUNT(*) FROM alias_messages WHERE alias_id = ? "
        "AND received_at > datetime('now', '-1 hour')", (alias.id,),
    ).fetchone()[0]
    # Rows over the store's size are deleted, so a rate above it is never counted.
    if recent >= min(settings.max_filed_per_alias_per_hour, settings.max_filed_per_alias):
        logger.info("Mail from %r to alias %s is over its hourly cap and was not filed",
                    sender[:_HEADER_MAX_CHARS], alias.alias)
        return None

    address = _storable(parseaddr(sender)[1] or sender)[:_HEADER_MAX_CHARS]
    domain = address.rsplit("@", 1)[1].lower() if "@" in address else ""
    cursor = conn.execute(
        "INSERT INTO alias_messages (alias_id, user_id, sender_email, sender_domain, subject, body, "
        'message_id, "references", reply_to) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            alias.id, alias.user_id, address, domain, _storable(subject)[:_HEADER_MAX_CHARS],
            head_and_tail(_storable(body), settings.max_body_chars)[0],
            _reply_header(message_id), _reply_header(references), _reply_header(reply_to),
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
) -> list[AliasMessage]:
    """The mail filed under ``user_id``'s alias, newest first. Untrusted content."""
    return [AliasMessage(*row) for row in conn.execute(
        f"SELECT {_MESSAGE_COLUMNS} FROM alias_messages WHERE alias_id = ? AND user_id = ? "
        "ORDER BY id DESC LIMIT ?", (alias_id, user_id, max(0, limit)),
    )]


def prune_bodies(conn: sqlite3.Connection, retention_days: int) -> int:
    """Blank the bodies older than ``retention_days`` and keep their rows; how many."""
    cursor = conn.execute(
        "UPDATE alias_messages SET body = NULL, body_blanked_at = datetime('now') "
        "WHERE body IS NOT NULL AND received_at < datetime('now', ?)",
        (f"-{max(0, retention_days)} days",),
    )
    return cursor.rowcount
