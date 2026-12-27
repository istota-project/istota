"""A relic's share as its owner sees it: the address, and what the web UI and the agent are told of it.

The share itself is `store`'s, and what a visitor gets is `share_routes`'.
"""

from __future__ import annotations

from istota.lib.date_parse import iso_utc
from istota.relics import store
from istota.webui import secret_links


def address(config, token: str) -> str | None:
    """Where the link ``token`` opens, or None where this server has no web address."""
    origin = secret_links.link_origin(config)
    return f"{origin}/r/{token}" if origin else None


def address_of(config, share: store.Share) -> str | None:
    """The address of a share, for its owner, or None when its token cannot be read."""
    token = store.share_token(config.db_path, share)
    return address(config, token) if token else None


def described(share: store.Share, digest: str | None) -> dict:
    """What a list may say of a share: everything but its address.

    ``digest`` is of the relic as it is now. ``older`` says that visitors get an
    earlier version than that.
    """
    return {
        "follows": share.follows, "older": not share.follows and share.digest != digest, "missing": share.missing,
        "expires_at": iso_utc(share.expires_at), "shared_at": iso_utc(share.created_at),
    }
