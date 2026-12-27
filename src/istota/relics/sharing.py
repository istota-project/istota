"""A relic's share as its owner sees it: making one, the address, who it opens for, and what the web UI is told of it.

The share itself is `store`'s, and what a visitor gets is `share_routes`'.
"""

from __future__ import annotations

import logging
import sqlite3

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

    try:
        if before:
            relic_share.close(conn, share.id, audience.people(conn, config, before) - audience.people(conn, config, share))
        told = sorted(audience.newly_reached(conn, config, before, share))
        hand_to_daemon(conn, [relic_share.write(conn, user, share.id) for user in told])
    except Exception as exc:
        logger.warning("relic %s: the bell was not told of its share: %s", share.relic_id, type(exc).__name__)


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
