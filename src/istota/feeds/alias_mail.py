"""Mail to an address whose messages are read as feeds.

Such an address is a row in each of two databases: ``email_aliases`` in the
framework's says whose it is and whether it takes mail, and ``feed_sources`` in
the user's ``feeds.db`` how the mail is read. A random token joins them
(``email_aliases.feed_ref``, ``feed_sources.label_id``), not the source's row id,
which a ``feeds.db`` restored or made anew hands out again. Several addresses may
have one token, which is how one is replaced.

No transaction spans the two, so the order of the commits is the guarantee: a
source is written before its address and removed after it. A failure in between
leaves a source without an address, which is harmless, and never an address
without a source.

The poller is the last to see such a message, so the queue row in ``feeds.db``
carries it: zlib-compressed JSON, written with :func:`pack` and read by the
feeds poll (``providers/alias.py``) with :func:`unpack`.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, fields, replace

from istota import db
from istota.config import Config
from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds._loader import resolve_for_user
from istota.feeds._migrate import ensure_initialised
from istota.feeds.models import ALIAS_SOURCE_SCHEME, SourceRecord
from istota.feeds.providers.mail_items import MAX_BODY_CHARS
from istota.lib.sqlite_util import connect_read_only
from istota.mail import aliases
from istota.mail.aliases import Alias, AliasRefused

_VERSION = 1


@dataclass(frozen=True)
class AliasMail:
    """All that is kept of a message: no attachment and no other header."""

    address: str        # the one it was sent to
    received_at: str    # when the poller read it; ``Date`` is the sender's word
    from_name: str
    from_address: str
    subject: str
    list_id: str
    list_post: str
    html: str
    text: str


def pack(mail: AliasMail) -> bytes:
    """A body over the limit is left out if HTML, which cannot be parsed when it
    is cut, and cut if text."""
    html = mail.html if len(mail.html) <= MAX_BODY_CHARS else ""
    mail = replace(mail, html=html, text=mail.text[:MAX_BODY_CHARS])
    # "replace": a header may hold half a character, which SQLite refuses later.
    data = json.dumps({"v": _VERSION, **asdict(mail)}, ensure_ascii=False)
    return zlib.compress(data.encode("utf-8", "replace"))


def unpack(payload: bytes | None) -> AliasMail:
    """Raises ``ValueError`` for anything :func:`pack` did not write."""
    try:
        data = json.loads(zlib.decompress(payload or b""))
        if data["v"] != _VERSION:
            raise ValueError
        values = {f.name: data[f.name] for f in fields(AliasMail)}
    except (zlib.error, ValueError, TypeError, KeyError):
        raise ValueError("not a queued message") from None
    if not all(isinstance(value, str) for value in values.values()):
        raise ValueError("not a queued message")
    return AliasMail(**values)


# -- making, replacing and removing -------------------------------------------
#
# Every function takes the user whose both rows must be. A source or an address
# of anybody or anything else is a ``LookupError``, as one that does not exist.
# With Feeds off for the user they raise ``feeds._loader.UserNotFoundError``.


def create_source(
    config: Config,
    user_id: str,
    *,
    name: str,
    category_id: int | None,
    group_by: str,
    skip_auth: bool,
    skip_transactional: bool,
) -> tuple[SourceRecord, Alias]:
    """Make a source and its first address.

    Raises ``ValueError`` with text for the user when the source is refused, and
    :class:`AliasRefused` when the address is, which leaves no source behind.
    """
    ctx = resolve_for_user(user_id, config)
    ensure_initialised(ctx)
    with feeds_db.connect(ctx.db_path) as conn:
        source = sources.add_source(
            conn, f"{ALIAS_SOURCE_SCHEME}{name}", label_id=secrets.token_hex(8),
            category_id=category_id, group_by=group_by, skip_auth=skip_auth,
            skip_transactional=skip_transactional,
        )
        conn.commit()
    try:
        return source, _mint(config, user_id, source)
    except AliasRefused:
        delete_source(config, user_id, source.id)
        raise


def add_address(config: Config, user_id: str, source_id: int) -> Alias:
    """Make another address for a source. Those it has go on working.

    Raises :class:`AliasRefused` when no address could be made.
    """
    with _own_source(config, user_id, source_id) as (_, source):
        pass
    return _mint(config, user_id, source)


def revoke_address(config: Config, user_id: str, source_id: int, alias_id: int) -> None:
    """Turn one address of a source off. Its feeds and their posts stay."""
    with _own_source(config, user_id, source_id) as (_, source):
        pass
    with db.get_db(config.db_path) as conn:
        alias = aliases.get_own_alias_by_id(conn, user_id, alias_id)
        if alias is None or alias.feed_ref != source.label_id:
            raise LookupError("no such address")
        aliases.revoke_alias(conn, user_id, alias_id)


def delete_source(config: Config, user_id: str, source_id: int) -> None:
    """Turn every address of a source off, then remove it with its feeds, their
    posts and its queue."""
    with _own_source(config, user_id, source_id) as (feeds, source):
        _revoke_all(config, user_id, source)
        sources.delete_source(feeds, source_id)
        feeds.commit()
    # One made or turned on again between the two. Later ones find no source.
    _revoke_all(config, user_id, source)


def source_tokens(config: Config, user_id: str) -> set[str]:
    """The tokens of the user's sources, whether Feeds is on for them or not.

    Empty for a ``feeds.db`` that is missing or from before there were sources.
    Creates and changes nothing, and raises ``sqlite3.Error`` when it cannot tell.
    """
    path = config.module_db_path(user_id, "feeds")
    if not path.exists():
        return set()
    with closing(connect_read_only(path)) as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'feed_sources'"
        ).fetchone():
            return set()
        return {row[0] for row in conn.execute(
            "SELECT label_id FROM feed_sources WHERE provider = 'alias'")}


@contextmanager
def _own_source(
    config: Config, user_id: str, source_id: int,
) -> Iterator[tuple[sqlite3.Connection, SourceRecord]]:
    """The user's ``feeds.db``, which is not made here, and the address source in it."""
    ctx = resolve_for_user(user_id, config)
    if not ctx.db_path.exists():
        raise LookupError("no such source")
    feeds_db.init_db(ctx.db_path)
    with feeds_db.connect(ctx.db_path) as conn:
        source = sources.get_source(conn, source_id)
        if source is None or source.provider != "alias":
            raise LookupError("no such source")
        yield conn, source


def _mint(config: Config, user_id: str, source: SourceRecord) -> Alias:
    with db.get_db(config.db_path) as conn:
        alias = aliases.mint_alias(
            conn, config, user_id, "feed", purpose="feed", label=source.label_name,
            feed_ref=source.label_id,
        )
        # Asked with the new row written and not committed: a `delete_source` at
        # work has removed the source by now, or its last look finds this row.
        if source.label_id not in source_tokens(config, user_id):
            raise LookupError("no such source")
    return alias


def _revoke_all(config: Config, user_id: str, source: SourceRecord) -> None:
    with db.get_db(config.db_path) as conn:
        aliases.revoke_feed_aliases(conn, user_id, source.label_id or "")
