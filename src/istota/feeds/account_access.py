"""How the scheduled poll signs in to a user's mail accounts, and why it may not.

The daemon resolves each account a due folder is in and hands the poll's process
what it signs in with. That process has no master key, and cannot ask for more.
Both sides of that hand-over are here, and what the user reads when it fails.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from istota.feeds.models import MailAccountAccess, SourceRecord, parse_imap_label_id
from istota.mail import accounts

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.feeds.imap")

# What ``mail.accounts.resolve_for_daemon`` refuses a read for. Not errors: they
# end when the user, or an administrator, has put them right.
ACCESS_REASONS = frozenset({"mail_accounts_disabled", "account_not_found", "password_missing"})

# The user's to put right too, but each try asks their server, so it counts as
# an error and each wait is longer than the last.
USER_REASONS = ACCESS_REASONS | {"auth_failed"}

# None names a host or a user name, and a server's own words are in none.
ERROR_TEXTS = {
    "mail_accounts_disabled": "Connected mail accounts are turned off on this server.",
    "account_not_found": "This mail account is turned off or was removed. See Settings.",
    "password_missing": "The password of this mail account is missing. Enter it in Settings.",
    "auth_failed": (
        "The mail server refused the sign-in. Check the user name and password of this "
        "mail account in Settings."
    ),
    "folder_not_found": "No folder named {label} in this mail account.",
    "no_position": "The mail server does not say where its mail continues.",
    "mail_check_unavailable": "Could not check mail for sign-in codes, so nothing was stored.",
    "address_not_public": (
        "The mail server is on a private address, which an administrator has to allow."
    ),
    "dns_failed": "The mail server was not found. Istota will try again.",
    "connect_failed": "The mail server could not be read. Istota will try again.",
    "tls_failed": "The connection to the mail server could not be secured. Istota will try again.",
    "timeout": "The mail server took too long to answer. Istota will try again.",
    "account_error": "This mail account could not be read. Istota will try again.",
}


def access_refusal(config: Config, account: accounts.MailAccount | None) -> str | None:
    """Which of `ACCESS_REASONS` holds for a user's account, or None, by what is on
    record. The password is not decrypted, so None is no promise of a sign-in.

    The checks are ``mail.accounts.resolve_for_daemon``'s, in its order.
    """
    if not config.mail_accounts.enabled:
        return "mail_accounts_disabled"
    if account is None or not account.enabled:
        return "account_not_found"
    return None if account.has_imap_password else "password_missing"


def sign_ins(config: Config, user_id: str, due: Iterable[SourceRecord]) -> str:
    """What the accounts of these folders sign in with, for the poll's environment.

    JSON: account id to ``{"imap": {...}}`` or ``{"refused": reason}``. The id is
    from the user's own database, so the account has to be ``user_id``'s. There is
    no password to send with. One account that fails is refused by itself.
    """
    found = {}
    for source in due:
        named = parse_imap_label_id(source.label_id)
        if named is not None and named[0] not in found:
            found[named[0]] = _sign_in(config, user_id, named[0])
    return json.dumps(found)


def _sign_in(config: Config, user_id: str, account_id: int) -> dict:
    try:
        resolved = accounts.resolve_for_daemon(
            config.db_path, user_id, account_id, purpose="read", settings=config.mail_accounts,
        )
        if isinstance(resolved, accounts.Unresolved):
            return {"refused": resolved.reason}
        return {"imap": accounts.login_blocks(resolved)["imap"]}
    except Exception as e:  # noqa: BLE001 — the other accounts, and Gmail, go on
        # The type only: an error's text can hold what was being read.
        logger.warning("feeds: no sign-in account_id=%s: %s", account_id, type(e).__name__)
        return {"refused": "account_error"}


def read_sign_ins(value: str | None) -> dict[int, MailAccountAccess] | None:
    """:func:`sign_ins`'s answer, or ``None`` for a run that was given none."""
    try:
        given = json.loads(value or "null")
    except ValueError:
        return None
    if not isinstance(given, dict):
        return None
    found = {}
    for account_id, access in given.items():
        if not (account_id.isascii() and account_id.isdigit()):
            continue
        imap = access.get("imap") if isinstance(access, dict) else None
        refused = access.get("refused") if isinstance(access, dict) else None
        if isinstance(imap, dict):
            found[int(account_id)] = MailAccountAccess(imap=imap)
        else:
            found[int(account_id)] = MailAccountAccess(
                refused=refused if refused in ACCESS_REASONS else "account_error")
    return found
