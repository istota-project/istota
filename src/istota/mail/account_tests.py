"""A connected mail account's connection test, handed from the web process to
the daemon.

A test is a sign-in to a host a user typed, so it runs in the daemon, where the
egress posture is decided, never in the web process: the route leaves a request
in the queue (`mail/daemon_queue.py`) and the daemon's
``mail-account-test-request`` gate answers it on its next tick.

A request names its user and account id and nothing else: no host, no username,
no password. The answer is the plain message lines of
``setup_checks.check_mailbox``, which the setup wizard and ``istota mail-account
test`` share.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from istota.mail import daemon_queue
from istota.mail.daemon_queue import (  # noqa: F401 - what a caller of this queue catches
    RateLimited, TooManyRequests,
)

if TYPE_CHECKING:
    from istota.config import Config

TEST_NAMESPACE = "_mail_account_test"
MAX_PER_HOUR = 20

_QUEUE = daemon_queue.Queue(
    TEST_NAMESPACE, "mail_account_test",
    valid=lambda request: type(request.get("account_id")) is int,
)

# Plain messages for an account the daemon will not hand over. The reasons are
# `accounts.resolve_for_daemon`'s closed set.
_UNRESOLVED_MESSAGES = {
    "mail_accounts_disabled": "Connected mail accounts are turned off on this instance.",
    "account_not_found": "This account is turned off or no longer exists.",
    "permission_denied": "This account is not allowed to send.",
    "password_missing": "No password is stored for this account.",
}


def request_test(
    config: "Config", user_id: str, account_id: int, *, now: float | None = None,
) -> str:
    """Ask the daemon to test one account on its next tick. Returns the id.

    A user has one waiting at a time. The caller has already checked the
    account is the user's.
    """
    return daemon_queue.request(
        config, _QUEUE, user_id, {"account_id": int(account_id)},
        max_per_hour=MAX_PER_HOUR, now=now,
    )


def requests_pending(config: "Config") -> bool:
    return daemon_queue.requests_pending(config, _QUEUE)


def read_answer(config: "Config", user_id: str, request_id: str) -> dict:
    return daemon_queue.read_answer(config, _QUEUE, user_id, request_id)


def _refused(message: str) -> dict:
    return {"ok": False, "message": message,
            "lines": [{"step": "account", "ok": False, "message": message}]}


def run_test(config: "Config", user_id: str, account_id: int) -> dict:
    """Sign in to one of ``user_id``'s accounts and answer ``{ok, message, lines}``.

    IMAP always; SMTP too when the account may send. Through
    ``setup_checks.check_mailbox``, so the classifier and the messages are the
    setup wizard's, and the connection is ``mail.connect``'s with the address
    checked as every read of the account checks it. Sends nothing, changes
    nothing, and no line carries server text or a password.
    """
    from istota import db
    from istota.mail import accounts
    from istota.skills.email import account_email_config
    from istota.webui.setup_checks import check_mailbox

    settings = config.mail_accounts
    with db.get_db(config.db_path) as conn:
        account = accounts.get_account_by_id(conn, user_id, account_id)
    sends = bool(
        account is not None and account.permission == "read_send"
        and account.smtp_host and settings.allow_send
    )
    resolved = accounts.resolve_for_daemon(
        Path(config.db_path), user_id, account_id,
        purpose="send" if sends else "read", settings=settings,
    )
    if isinstance(resolved, accounts.Unresolved):
        return _refused(_UNRESOLVED_MESSAGES.get(resolved.reason, "This account cannot be tested."))
    email = account_email_config(
        resolved.account, accounts.login_blocks(resolved),
        private_hosts=settings.private_hosts, readonly=True,
    )
    result = check_mailbox(
        email, smtp=sends, check_public=True, private_hosts=tuple(settings.private_hosts),
    )
    return {
        "ok": result.ok,
        "message": result.message,
        "lines": [{"step": line.key, "ok": line.ok, "message": line.message}
                  for line in result.lines or []],
    }


def answer_pending(config: "Config") -> None:
    """Answer every waiting test, oldest first. Never raises."""
    daemon_queue.answer_pending(
        config, _QUEUE,
        lambda request: run_test(config, request["user_id"], request["account_id"]),
        lambda: _refused("The test could not be run."),
    )
