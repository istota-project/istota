"""Which scheduled jobs answer mail as a correspondent, and the trigger they bind to.

A job whose precheck is `email watch` on a connected account answers mail that
strangers wrote. Run as the user's ordinary turn, it would read that mail with
the user's memory, files and notes loaded. CRON.md's ``mail_posture`` chooses:
``correspondent`` runs it restricted (`rooms.scopes.reach_for_task`'s posture
arm), ``owner`` runs it as an ordinary job, and unset derives one from the job.

The posture binds to one message, the `trigger` object `email watch` printed,
which the scheduler stored on the prompt task (``tasks.trigger_key``). Nothing
the model writes chooses it. A posture task whose trigger is missing or does not
parse does not run (`POSTURE_WITHOUT_TRIGGER`).
"""

from __future__ import annotations

import json
import re

CORRESPONDENT = "correspondent"
OWNER = "owner"
#: CRON.md's ``mail_posture``: '' derives it from the job.
MAIL_POSTURE_VALUES = ("", CORRESPONDENT, OWNER)

#: The trigger a posture task is bound to, as JSON, in the skill proxy's base env
#: only, never the model's. The email CLI and the proxy's channels read it.
TRIGGER_VAR = "ISTOTA_MAIL_TRIGGER"

#: Why a posture task with no usable trigger does not run.
POSTURE_WITHOUT_TRIGGER = "posture_without_trigger"

_WATCH = ("istota-skill", "email", "watch")
_BOT_SLUG = "bot"
_GMAIL_SLUG = "gmail"
_SEND_MAIL_POLICY = "policy"
# `gmail_api.GMAIL_ID`, without importing the HTTP client into every reach.
_GMAIL_ID = re.compile(r"[A-Za-z0-9]{1,64}")
_MAX_ACCOUNT = 64
_MAX_FOLDER = 1024


def watched_account(precheck: str) -> str | None:
    """The ``--account`` an `email watch` precheck names, '' when it names none
    this can read, or None when the precheck is not `email watch`."""
    from istota.cron_loader import precheck_skill_argv

    argv = precheck_skill_argv(precheck or "")
    if argv is None or tuple(argv[:3]) != _WATCH:
        return None
    args = argv[3:]
    for index, token in enumerate(args):
        if token == "--account" and index + 1 < len(args):
            return args[index + 1]
        if token.startswith("--account="):
            return token[len("--account="):]
    return ""


def derived(*, precheck: str, send_mail: str) -> str:
    """The posture a job takes with ``mail_posture`` unset: correspondent for a
    watch on anything but the bot mailbox, whose mail may go out under the
    user's setting; owner otherwise. An account this cannot read counts as not
    the bot's, since `email watch` refuses the bot mailbox itself."""
    account = watched_account(precheck)
    if account is None or account == _BOT_SLUG:
        return OWNER
    return CORRESPONDENT if send_mail == _SEND_MAIL_POLICY else OWNER


def effective(*, precheck: str, send_mail: str, mail_posture: str) -> str:
    """``correspondent`` or ``owner`` for a job as its fields read now.

    Owner without a precheck, whatever the field says: the trigger is the only
    trusted source of the message the posture binds to. Otherwise the field
    when it holds a value, else `derived`. A stored value no parse wrote reads
    as unset.
    """
    if not precheck:
        return OWNER
    if mail_posture in (CORRESPONDENT, OWNER):
        return mail_posture
    return derived(precheck=precheck, send_mail=send_mail)


def parse_trigger(text: object) -> dict | None:
    """The trigger `email watch` printed, or None when it is not one.

    Gmail: ``{"kind": "gmail", "account": "gmail", "thread_id", "message_id"}``.
    IMAP: ``{"kind": "imap", "account", "folder", "uidvalidity", "uid"}``, both
    numbers positive integers.
    """
    if not isinstance(text, str) or not text:
        return None
    try:
        trigger = json.loads(text)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(trigger, dict):
        return None
    account = trigger.get("account")
    if not isinstance(account, str) or not 0 < len(account) <= _MAX_ACCOUNT:
        return None
    kind = trigger.get("kind")
    if kind == "gmail":
        if account != _GMAIL_SLUG:
            return None
        for key in ("thread_id", "message_id"):
            value = trigger.get(key)
            if not isinstance(value, str) or not _GMAIL_ID.fullmatch(value):
                return None
        return trigger
    if kind == "imap":
        folder = trigger.get("folder")
        if not isinstance(folder, str) or not 0 < len(folder) <= _MAX_FOLDER:
            return None
        for key in ("uidvalidity", "uid"):
            value = trigger.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                return None
        return trigger
    return None


def trigger_env_value(trigger: dict) -> str:
    """`TRIGGER_VAR`'s value for a parsed trigger."""
    return json.dumps(trigger, sort_keys=True, separators=(",", ":"))
