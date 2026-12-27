"""A relic's share as its owner sees it: making one, the address, who it opens for, and what the web UI is told of it.

The share itself is `store`'s, and what a visitor gets is `share_routes`'.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from istota.lib.date_parse import iso_utc
from istota.relics import audience, store
from istota.webui import secret_links

logger = logging.getLogger("istota.relics.sharing")


def make(
    conn: sqlite3.Connection, config, user_id: str, relic_id: str, **choices,
) -> tuple[store.Share, str | None]:
    """`store.share` with its ``choices``, and a line under the bell of each person it newly opens for.

    Both ways to share go through this, in their own ``BEGIN IMMEDIATE``. The
    pushes are left to the daemon, and go with the transaction if it is undone.
    """
    before = store.share_of(config.db_path, user_id, relic_id)
    share, token = store.share(conn, config.db_path, user_id, relic_id, **choices)
    _tell(conn, config, before, share)
    return share, token


def _tell(conn: sqlite3.Connection, config, before: store.Share | None, share: store.Share) -> None:
    """Never raises: a share is not lost for want of a notice."""
    from istota.notifications.resolvers import relic_share
    from istota.notifications.store import hand_to_daemon

    if before:
        _close_rows(conn, config, before, share)
    try:
        told = sorted(audience.newly_reached(conn, config, before, share))
        hand_to_daemon(conn, [relic_share.write(conn, user, share.id) for user in told])
    except Exception as exc:
        logger.warning("relic %s: the bell was not told of its share: %s", share.relic_id, type(exc).__name__)


def _close_rows(conn: sqlite3.Connection, config, before: store.Share, after: store.Share) -> None:
    """Close the bell row of whoever the share opens for no more. Never raises."""
    from istota.notifications.resolvers import relic_share

    try:
        gone = audience.people(conn, config, before) - audience.people(conn, config, after)
        relic_share.close(conn, before.id, gone)
    except Exception as exc:
        logger.warning("relic %s: the bell kept rows of its share: %s", before.relic_id, type(exc).__name__)


def take_out(
    conn: sqlite3.Connection, config, share: store.Share, readers: Iterable[store.Reader],
) -> tuple[store.Reader, ...]:
    """Take ``readers`` out of ``share``, read in the caller's transaction, and return the ones left.

    With none left and no link the share has ended (`store.remove_readers`).
    """
    going = set(readers)
    left = tuple(reader for reader in share.readers if reader not in going)
    store.remove_readers(conn, share.relic_id, going)
    if left or share.by_link:
        _close_rows(conn, config, share, replace(share, readers=left))
    return left


@dataclass(frozen=True)
class Proposal:
    """What a one-use link would share a relic with, beside the audience it has now."""

    #: Whom the link names, as far as they can still be given access. Empty for a public link.
    readers: tuple[store.Reader, ...]
    #: Everybody the relic is shared with now.
    held: tuple[store.Reader, ...]
    #: Whether it has a public link now.
    has_link: bool
    together: bool

    def choices(self) -> dict:
        """The audience for `make`: the one there is, with what is proposed added to it."""
        return {
            "readers": (*self.held, *self.readers), "by_link": self.has_link or not self.readers,
            "together": self.together,
        }


def proposed(
    conn: sqlite3.Connection, config, user_id: str, relic_id: str, asked: Sequence[Sequence[str]] | None,
) -> Proposal | None:
    """What a link that names ``asked`` proposes now, or the public link for ``None``.

    None when nobody it names can be given access any more: it then proposes
    nothing, and never the public link instead.
    """
    readers: tuple[store.Reader, ...] = ()
    if asked is not None:
        named = {(kind, name) for kind, name in asked}
        readers = tuple(option for option in audience.options(conn, config, user_id)
                        if (option.kind, option.name) in named)
        if not readers:
            return None
    share = store.share_of(config.db_path, user_id, relic_id)
    if share is None:
        return Proposal(readers=readers, held=(), has_link=False, together=False)
    return Proposal(readers=readers, held=share.readers, has_link=share.by_link, together=share.together)


def address(config, token: str) -> str | None:
    """Where the link ``token`` opens, or None where this server has no web address."""
    origin = secret_links.link_origin(config)
    return f"{origin}/r/{token}" if origin else None


def address_of(config, share: store.Share) -> str | None:
    """The address of a share's link, for its owner, or None without one or when its token cannot be read."""
    token = store.share_token(config.db_path, share)
    return address(config, token) if token else None


def described(conn: sqlite3.Connection, config, share: store.Share, digest: str | None) -> dict:
    """What a list may say of a share: everything but its address.

    ``digest`` is of the relic as it is now. ``older`` says that others get an
    earlier version than that.
    """
    return {
        "follows": share.follows, "older": not share.follows and share.digest != digest, "missing": share.missing,
        "expires_at": iso_utc(share.expires_at), "shared_at": iso_utc(share.created_at),
        "by_link": share.by_link, "together": share.together,
        "readers": [
            {"kind": reader.kind, "id": reader.name, "label": audience.label(conn, config, reader),
             "state": audience.state(conn, config, share.user_id, reader)}
            for reader in share.readers
        ],
    }
