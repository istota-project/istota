"""Whether a user's Gmail may be read for their feeds, and a token to do it with.

For the daemon, which gives the scheduled poll its token, and the web process,
which lists the labels to choose from. Both hold the master key. The poll's own
process does not, and only shares the texts and the reading of labels here.

A token is always the narrowed one. When Google will not narrow, there is none.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from istota import db
from istota.credentials import google_tokens
from istota.feeds.models import GmailAccess
from istota.mail.gmail_message import gmail_labels
from istota.mail.job_posture import gmail_token_scopes

if TYPE_CHECKING:
    import httpx

    from istota.config import Config
    from istota.mail import gmail_api

logger = logging.getLogger("istota.feeds.gmail")

# What the user has to put right. Not errors: they end with the first token.
ACCESS_REASONS = frozenset({"not_connected", "access_not_granted", "reconnect_needed"})

_TRY_AGAIN = "Gmail could not be read. Istota will try again."
ERROR_TEXTS = {
    "not_connected": "Google is not connected. Connect it in Settings.",
    "access_not_granted": "Gmail access is not granted. Allow it in Settings.",
    "reconnect_needed": "Google needs to be connected again.",
    "label_not_found": "No label named {label} in Gmail.",
    "label_already_added": "This label is already added.",
    "mail_check_unavailable": "Could not check mail for sign-in codes, so nothing was stored.",
    "token_error": _TRY_AGAIN,
    "gmail_unavailable": _TRY_AGAIN,
    "gmail_refused": _TRY_AGAIN,
}


def failure_reason(error: gmail_api.GmailError) -> str:
    """Why Gmail did not answer, as a key of `ERROR_TEXTS`."""
    return {
        "reconnect": "reconnect_needed", "gmail_refused": "gmail_refused",
    }.get(error.reason, "gmail_unavailable")


def own_labels(token: str, *, client: httpx.Client | None = None) -> list[dict]:
    """The labels the user made. A system label is never read, so none is here."""
    return [
        label for label in gmail_labels(token, client=client) if label.get("type") != "system"
    ]


def access_refusal(config: Config, user_id: str) -> str | None:
    """Which of `ACCESS_REASONS` holds, or None, by what is on record.

    Google is not asked, so None is no promise of a token.
    """
    return _read_scopes(config, user_id)[1]


def _read_scopes(config: Config, user_id: str) -> tuple[list[str], str | None]:
    if not config.google_workspace.enabled:
        return [], "not_connected"
    with db.get_db(config.db_path) as conn:
        usable = google_tokens.usable_scopes(conn, config, user_id)
        state = db.google_token_state(conn, user_id)
    if usable is None:
        return [], "not_connected"
    scopes = gmail_token_scopes(usable, "read")
    if not scopes:
        return [], "access_not_granted"
    if state == "refused":
        return [], "reconnect_needed"
    return scopes, None


def mint_read_token(config: Config, user_id: str) -> GmailAccess:
    """A token for reading this user's Gmail, or why there is none.

    Google does not narrow a full Gmail grant, so the token may be one that can
    send. Never raises: what goes wrong is ``token_error``.
    """
    try:
        return _mint(config, user_id)
    except Exception as e:  # noqa: BLE001 — NarrowingRefused too; never the wide token
        # The type only: an error's text can hold what was being minted.
        logger.warning("feeds: no Gmail token user=%s: %s", user_id, type(e).__name__)
        return GmailAccess(refused="token_error")


def _mint(config: Config, user_id: str) -> GmailAccess:
    scopes, refused = _read_scopes(config, user_id)
    if refused is not None:
        return GmailAccess(refused=refused)
    # On a connection of its own, which holds no lock and no snapshot while
    # Google is asked: `narrowed_token_for` reads, asks, then may mark the row.
    with db.get_db(config.db_path) as conn:
        token = google_tokens.narrowed_token_for(conn, config, user_id, scopes)
        if isinstance(token, str) and token:
            return GmailAccess(token=token)
        state = db.google_token_state(conn, user_id)
    refused = {None: "not_connected", "refused": "reconnect_needed"}.get(state, "token_error")
    return GmailAccess(refused=refused)
