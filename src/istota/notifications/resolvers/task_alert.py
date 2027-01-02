"""The fire-and-forget class: notices with no object and no close condition.

Every other source watches something. A held task stops being held, a draft is
sent, a cron job is re-enabled, a token is reconnected — the object changes and
the resolver sees it. Nothing will ever happen to a "the model raised a security
alert" or a "your emailed request failed" notice. So this source is the one with
``auto_resolve_on_seen = True``: the row closes when the panel is opened with it
visible, and :func:`istota.notifications.store.sweep_expired_alerts` is the
backstop for rows that fell below the render limit or belong to a user who never
opens the panel. Three kinds are exempt and stay until dismissed
(``KEPT_UNTIL_DISMISSED``): ``undelivered:`` and ``private-note:`` rows hold
text their push no longer carries, so the row is the user's copy (#638), and
``mail-passed-on`` is mail somebody still has to look at.

Each producer writes here under its own key:

===================================  ==================================
``task:{task_id}:{alert_type}``      deferred alerts the model wrote from
                                     inside the sandbox
``throttle:{kind}``                  held-mail throttle notices
``expired:{task_id}``                a confirmation that timed out
``dmarc:{verdict}``                  the inbound-mail DMARC canary
``undelivered:{task_id}``            a task result that reached nobody
``private-note:{reference}``         a private reply for a shared-room member
                                     with no private room to take it
``room-migration:partial``           the room migration's partial outcome
``vault-unscoped``                   a credential vault whose file has no
                                     ``istota`` group, so all of it is shared
``persona-retired``                  a user's edited ``PERSONA.md`` was
                                     renamed ``.retired``, written by
                                     ``istota init`` and never delivered
``istota-calendar:send-failed``      an invitation for Istota's own
                                     calendar could not be mailed
                                     (``sharing.itip``), fixed text
``istota-calendar:no-address``       the same with no address to mail,
                                     raised once
``group-needs-owner:{group_id}``     for each admin: a group lost its
                                     last enabled owner to a removal
                                     or a disabled login
                                     (``groups.service``), naming the
                                     group and the account
``account-needs-keeper:{user_id}``   for each admin: an account nobody
                                     reads answers to nobody who could
                                     (``notifications.keepers``)
``whatsapp-group-unlisted:{room}``   a user taken out of a WhatsApp
                                     group's room because the group does
                                     not list them
``alias-mail:{message}:{service}``   mail filed under one of the user's
                                     alias addresses, one row for each
``alias-held:{source}``              mail to an address for feeds that needs
                                     the user, one row for each source
``mail-note:{task_id}``              the note about a mail to an account
                                     nobody reads, for its keepers
                                     (``notifications.keepers``)
``mail-quiet:{task_id}``             the same for a mail that needs nobody:
                                     listed, never counted or pushed
``mail-failed:{task_id}``            a mail to such an account whose turn
                                     failed for good
``mail-passed-on``                   mail an account that answers strangers
                                     left for a person, one row for all of it
                                     (``mail.filed_mail``)
``mail-digest:{day}``                that account's daily list of mail it did
                                     not answer
``mail-not-answered:{number}``       one of those a person asked to have
                                     answered, which could not be read again
===================================  ==================================

``vault-unscoped`` is a fixed key, like ``room-migration:partial`` — one row
per user, raised on the first
unscoped sync and never again, gated on the durable ``_vault_sync`` record
rather than on this table. It is deliberately **not** on ``connected_service``,
where the vault's own sync-failure row lives: that source's dedup key is the
service name, so the two would collide and each bump the other. See
``secrets_vault._report_unscoped``.

Three rules hold across all of them, and each exists because of a specific way this
class can go wrong.

**No stored ``link``, no ``LINK`` action, and one built link.** The
deferred-alert producer reads a JSON file the model wrote *from inside the
sandbox*. A `link` is rendered into an anchor, where a text-node rule buys
nothing and a ``javascript:`` or off-origin URL sails through. So nothing stored
is ever read as one, and `resolve` returns an empty action tuple for every row
of this source. The exception is an ``alias-mail:`` or ``alias-held:`` row: :func:`_alias_link`
makes its link on read, a fixed path and the integer ``alias_id`` out of
``params``, and no link for any other value. The daemon writes both the key and
the id; a deferred alert's key always begins with ``task:``.

**Every title, and the body a push carries, is flattened.** This class is the one
carrying model-authored text, ``send_notification`` puts that text into Talk, and
Talk renders markdown. The row keeps the markdown: the bell's renderer is what
makes it safe there, naming where a labelled link goes.

Titles take ``confirmations.flatten`` unchanged: a title is a one-line label,
which is exactly what that rule was written for. **Bodies take
:func:`flatten_body`, which strips less**, and the difference is deliberate. The
label rule deletes ``* _ ~`` and every newline along with the link characters,
and in a body that is not conservatism, it is corruption: a security finding
reading ``run rm -rf ~/Documents`` is delivered as ``run rm -rf /Documents`` — a
different command — and ``file_upload.py`` arrives as ``file upload.py``. The
body of an alert is where the evidence is, so it keeps every character that
cannot make a link, a code span, raw HTML or a table, and keeps its line breaks.
The spec's rule is that this text is flattened *before delivery*, and names "an
equivalent exported for the purpose" as the way to do it; this is that
equivalent.

**Every axis a key is built from is bounded.** ``alert_type`` arrives from the
model's own JSON and ``verdict`` from a parsed mail header; an unbounded axis
would mean one durable row per attacker-chosen value, each firing a push. The
alert type is narrowed to the three the producer actually distinguishes, and
every other component goes through :func:`_slug`.

**A grade that interrupts somebody has to be named.** The deferred-alert
producer has three grades and only two of them are pushed; ``note`` is written
to the table, read in the panel, and delivered nowhere. It is also what an
unrecognised or absent ``type`` falls back to, which is the inversion ISSUE-311
bought: the model authors this field, and while the fallback was ``security`` the
loudest grade in the system was the one reached by saying nothing. Nothing here
downgrades a grade the model asked for by name — an explicit ``security`` is
still ``danger``, and still pushed.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import TYPE_CHECKING

from istota.notifications.sources import QUIET_PREFIX

from . import _common

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.mail.aliases import Alias, AliasMessage
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult

logger = logging.getLogger(__name__)

SOURCE = "task_alert"
WALLET_AUTO_PUSH = "A purchase was authorized automatically. Details are in your notifications."

# The three alert types `_process_deferred_user_alerts` distinguishes. The model
# writes this field, so anything else collapses onto one of them: honouring an
# arbitrary string would put a model-chosen value in a `dedup_key` — one durable
# row per value, per task.
#
# `note` is the quiet one, and it is also the *fallback* (ISSUE-311). Both loud
# grades are pushed, and for a long time an unrecognised or absent type landed on
# `security`, which is `danger` severity. That made the loudest grade the one a
# model reached by saying nothing — and the guideline's own example wrote the
# file with no `type` key at all, so the shape a model copies was the alarming
# one. A routine "I handed the thread back to you" arrived as a security alert.
# The rule is now the other way round: a grade that interrupts somebody has to be
# asked for by name.
ALERT_TYPE_SECURITY = "security"
ALERT_TYPE_ACTION_NEEDED = "action_needed"
ALERT_TYPE_NOTE = "note"
ALERT_TYPES = (ALERT_TYPE_SECURITY, ALERT_TYPE_ACTION_NEEDED, ALERT_TYPE_NOTE)

# The grades that reach a surface. A `note` is written to the table and read in
# the panel; nothing is pushed for it, so the producer keeps its `RaiseResult`
# out of `deliver_pending`. Named here rather than spelled as `!= ALERT_TYPE_NOTE`
# at the call sites, so the delivery decision is stated once.
#
# A fourth grade is four edits, not one: this tuple, `ALERT_TYPES`,
# `ALERT_SEVERITY`, and a branch in `scheduler_deferred._deferred_alert_title`.
# Two of those fail quietly if forgotten — a missing `ALERT_SEVERITY` entry
# raises `KeyError` into a blanket `except` that demotes the whole drain to the
# unrecorded fallback, and a missing title branch labels the grade `Note`. The
# first two are held by `test_the_type_axis_is_still_bounded`.
DELIVERED_ALERT_TYPES = (ALERT_TYPE_SECURITY, ALERT_TYPE_ACTION_NEEDED)

# What each grade is worth in the two columns the panel renders on. A row that is
# silent on the wire but still an actionable warning in the bell has moved the
# noise, not removed it.
ALERT_SEVERITY = {
    ALERT_TYPE_SECURITY: "danger",
    ALERT_TYPE_ACTION_NEEDED: "warning",
    ALERT_TYPE_NOTE: "info",
}

# The JSON array the model writes has no bound on entry count, and one row per
# entry would let a single task leave hundreds of durable rows. Entries collapse
# onto one row per `(task_id, alert_type)` and the count is capped — the same
# shape as `max_subtasks_per_task`, and for the same reason.
MAX_DEFERRED_ALERTS_PER_TASK = 20

# A `params` list is bounded for the reason the dedup key is. The DMARC canary
# fires on forged mail, so its senders are attacker-chosen: keying on one would
# be N rows, and appending every one to a JSON blob would be N entries in a
# single row instead. The *first* N are kept rather than the newest, so the
# stored value is stable across occurrences and the earliest evidence survives;
# a count of how often something was dropped rides alongside under
# `{key}_dropped`.
MAX_PARAM_ENTRIES = 20

# How much of a notice survives into the stored row. The full text of a rescued
# task result lives in `tasks.result`; this is the readable record of it.
MAX_ALERT_BODY_CHARS = 1000
MAX_ALERT_TITLE_CHARS = 160
# A `_BELL_ONLY` row keeps the text its push does not carry (#638), so it holds
# a whole answer: the Talk transport's own split size, still a bound.
MAX_BELL_ONLY_BODY_CHARS = 30_000

# What an undelivered-result notice pushes in place of the text (#638). The
# alert route can be a room, and a room gets notices about the conversation,
# never the conversation.
UNDELIVERED_POINTER = (
    "A copy is kept with this notice in your notifications in the web app."
)

# A Talk post that failed while the room's stored row holds the answer (#909).
TALK_LEG_FAILED_DETAIL = (
    "The Talk post failed. The answer is in the room in web chat."
)

# Rows that are the user's only copy of what their push left out, so neither
# being seen nor the alert clock closes them; Dismiss does.
MAIL_PASSED_ON = "mail-passed-on"
MAIL_FAILED = "mail-failed:"
MAIL_DIGEST = "mail-digest:"
KEPT_UNTIL_DISMISSED = ("undelivered:", "private-note:", MAIL_PASSED_ON)

# Why there are no buttons. `status_note` exists precisely so this is
# distinguishable from "no actions because nobody registered this source".
STATUS_NOTE = (
    "This notice has no in-app action. It clears itself once you have seen it."
)
KEPT_STATUS_NOTE = "This notice stays until you dismiss it."
LINKED_STATUS_NOTE = "This notice clears itself once you have seen it."


def flatten(text: str | None) -> str:
    """The shared label flattener, applied to every stored field of this source.

    Imported function-locally: `confirmations` imports `db`, and every module in
    this package is written so a daemon hot path can import it without pulling
    the world in.
    """
    from istota.confirmations import flatten as _flatten

    return _flatten(text or "")


# What a *body* may not contain, and nothing more. Each of these can turn
# model-authored text into something Talk renders as a link, a code span, raw
# HTML or a table:
#
#   [ ] ( )  inline and reference links, and images
#   < >      autolinks and raw HTML
#   `        code spans, which can hide the rest of the line
#   |        table cells
#
# Deliberately absent: ``* _ ~``, which can only produce emphasis or a strike,
# and a newline, which can produce nothing at all. The label rule takes those
# too — correctly, for a one-line label — and in a body it silently rewrites the
# evidence: ``~/Documents`` loses the home directory, ``file_upload.py`` gains a
# space, and a collapsed multi-alert body becomes one run-on line. A cosmetic
# markdown artefact in an alert body is a far cheaper error than a wrong path.
_BODY_MARKUP_CHARS = str.maketrans({c: " " for c in "[]()`<>|\r"})


def flatten_body(text: str | None) -> str:
    """Strip a body's link, code, HTML and table characters, keeping its lines.

    Line-by-line, so the breaks between several collapsed alerts survive while
    each line still has its whitespace collapsed. A run of blank lines is kept
    as one, which is a paragraph break everywhere this text is shown. See
    :data:`_BODY_MARKUP_CHARS` for why this strips less than :func:`flatten`.
    """
    lines: list[str] = []
    for raw in str(text or "").splitlines():
        line = " ".join(raw.translate(_BODY_MARKUP_CHARS).split())
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).rstrip("\n")


def _slug(value: object, *, limit: int = 32, fallback: str = "other") -> str:
    """A bounded, punctuation-free key component.

    Every caller here builds a `dedup_key` from a value it did not choose — a
    verdict parsed out of a mail header, a notice kind, a type the model wrote.
    Length and alphabet are both bounded so a hostile value cannot make the key
    unrecognisable or unbounded, and a `:` cannot be smuggled in to forge a
    different key's shape.
    """
    text = str(value or "").strip().lower()
    kept = "".join(c if (c.isascii() and (c.isalnum() or c in "_-")) else "-" for c in text)
    kept = kept.strip("-")[:limit].strip("-")
    return kept or fallback


def normalize_alert_type(value: object) -> str:
    """The model's `type` field, narrowed to the three the producer branches on.

    Anything unrecognised — including a missing key — is a `note`. See
    :data:`ALERT_TYPES` for why the fallback is the quiet grade rather than the
    loud one.

    **A non-empty near-miss is logged; a missing key is not.** `"urgent"`,
    `"warning"`, `"security_alert"` all coerce to `note`, and the whole point of
    the quiet grade is that nothing downstream makes a sound about it — no push,
    no action chip, and `auto_resolve_on_seen` closes the row on the first panel
    render. That is right for a grade the model chose and wrong as the only trace
    of one it fumbled, so the coercion itself goes to the journal where a
    systematic misspelling is discoverable. A missing key stays silent: it is the
    documented default, not a mistake.
    """
    text = str(value or "").strip().lower()
    if text and text not in ALERT_TYPES:
        logger.info(
            "deferred alert type %r is not one of %s; filing it as %r",
            text[:64], ALERT_TYPES, ALERT_TYPE_NOTE,
        )
        return ALERT_TYPE_NOTE
    return text if text in ALERT_TYPES else ALERT_TYPE_NOTE


def delivers(alert_type: str) -> bool:
    """Whether this grade is pushed as well as written."""
    return normalize_alert_type(alert_type) in DELIVERED_ALERT_TYPES


def severity_for(alert_type: str) -> str:
    """The row severity for a grade. Unknown grades are already normalised."""
    return ALERT_SEVERITY[normalize_alert_type(alert_type)]


# --- keys ----------------------------------------------------------------
#
# Spelled once each. Idempotency comes from `UNIQUE (user_id, source,
# dedup_key)`, so a producer and a close path that disagree by one character
# means two rows for one thing, with only one of them closable.


def deferred_key(task_id: int | str, alert_type: str) -> str:
    return f"task:{_slug(task_id, limit=24, fallback='0')}:{normalize_alert_type(alert_type)}"


def throttle_key(kind: str) -> str:
    return f"throttle:{_slug(kind)}"


def expired_key(task_id: int | str) -> str:
    return f"expired:{_slug(task_id, limit=24, fallback='0')}"


def dmarc_key(verdict: str) -> str:
    return f"dmarc:{_slug(verdict)}"


def undelivered_key(task_id: int | str) -> str:
    return f"undelivered:{_slug(task_id, limit=24, fallback='0')}"


def talk_leg_failed_key(task_id: int | str) -> str:
    return f"talk-leg:{_slug(task_id, limit=24, fallback='0')}"


def talk_leg_failed_push(title: str) -> str:
    return f"⚠️ **{title}**\n\n{TALK_LEG_FAILED_DETAIL}"


def undelivered_push(title: str, detail: str = "") -> str:
    """The push for an undelivered-result notice: a title, an optional
    system-composed detail, and the pointer. Never the text it is about."""
    parts = [f"⚠️ **{title}**"]
    if detail:
        parts.append(detail)
    parts.append(UNDELIVERED_POINTER)
    return "\n\n".join(parts)


# What a private note's bell row pushes in place of the note (#638).
PRIVATE_NOTE_POINTER = "Open your notifications in the web app to read it."


# Rows that hold a whole text and push a fixed one, so theirs is kept at length.
_BELL_ONLY = (
    "undelivered:", "private-note:", "mail-note:", MAIL_FAILED, QUIET_PREFIX,
    MAIL_PASSED_ON, MAIL_DIGEST,
)


def _row_body(dedup_key: str | None, body: str | None) -> str:
    """A row's body as it is stored and as it is shown, in the markdown it was written in."""
    bell_only = (dedup_key or "").startswith(_BELL_ONLY)
    return _common.shortened(
        str(body or "").strip(), MAX_BELL_ONLY_BODY_CHARS if bell_only else MAX_ALERT_BODY_CHARS)


_LIST_LINE = re.compile(r"([-*+]|\d+[.)]) ")


def _with_paragraphs(text: str) -> str:
    """A `_BELL_ONLY` body stored while blank lines were still dropped, and which was
    cut at `MAX_ALERT_BODY_CHARS` without a mark. One written since has a blank
    line between its parts and comes back as it is."""
    if "\n" not in text or "\n\n" in text:
        return text
    if len(text) == MAX_ALERT_BODY_CHARS:
        text = text.rstrip() + "…"
    out = ""
    before = ""
    for line in text.splitlines():
        together = _LIST_LINE.match(before) and _LIST_LINE.match(line)
        out += ("" if not out else "\n" if together else "\n\n") + line
        before = line
    return out


def private_note_key(reference: str) -> str:
    """A private note for a member with no private room (`rooms.private_replies`)."""
    return f"private-note:{_slug(reference, limit=64, fallback='0')}"


def mail_note_key(task_id: int | str) -> str:
    """The note about a mail to an account nobody reads. Not a `private-note:`,
    which stays until dismissed: every mail writes one of these."""
    return f"mail-note:{_slug(task_id, limit=24, fallback='0')}"


def mail_quiet_key(task_id: int | str) -> str:
    """The same for a mail that needs nobody (`sources.QUIET_PREFIX`)."""
    return f"{QUIET_PREFIX}{_slug(task_id, limit=24, fallback='0')}"


def mail_failed_key(task_id: int | str) -> str:
    """A mail to an account nobody reads whose turn failed for good."""
    return f"{MAIL_FAILED}{_slug(task_id, limit=24, fallback='0')}"


def room_migration_key() -> str:
    return "room-migration:partial"


def persona_retired_key() -> str:
    """One per user: their edited PERSONA.md was renamed `.retired` (`maintenance.persona_retire`)."""
    return "persona-retired"


def admin_readers(config: "Config") -> list[str]:
    """Who an operator alert with no user behind it goes to.

    `load_admin_users()` returning an empty set is `Config.is_admin`'s "every
    user is an admin" on a single-user config, so it fans
    out rather than reaching nobody. An admins file naming nobody in
    `config.users` (a stale entry, a renamed account) falls back the same way
    rather than writing rows for users with no configuration.
    """
    from istota.config import load_admin_users  # noqa: PLC0415

    try:
        admins = load_admin_users()
    except Exception:
        logger.warning("task_alert.admins_unreadable", exc_info=True)
        admins = set()
    if admins:
        return sorted(admins & set(config.users)) or sorted(config.users)
    return sorted(config.users)


def named_admins(conn: "sqlite3.Connection") -> list[str]:
    """The admins file's users with a profile row, for an alert that names a
    person, which never takes `admin_readers`' everyone fallback."""
    from istota.config import load_admin_users  # noqa: PLC0415

    try:
        admins = load_admin_users()
    except Exception:
        logger.warning("task_alert.admins_unreadable", exc_info=True)
        return []
    return sorted(admins & {row[0] for row in conn.execute("SELECT user_id FROM user_profiles")})


def user_and_admins(user_id: str) -> list[str]:
    """Who an alert about one user goes to when only an admin can act on it.

    The user first, then each admin by name. An empty admins file adds nobody:
    it means a single-user config, where the user's own row is the operator's.
    """
    from istota.config import load_admin_users  # noqa: PLC0415

    try:
        return [user_id, *sorted(load_admin_users() - {user_id})]
    except Exception:
        # An unreadable admins file must not cost the user their own alert.
        logger.warning("task_alert.admins_unreadable", exc_info=True)
        return [user_id]


def group_needs_owner_key(group_id: str) -> str:
    """One per group: it was left with no enabled owner (`groups.service`)."""
    return f"group-needs-owner:{_slug(group_id, limit=64, fallback='0')}"


def account_needs_keeper_key(account_id: str) -> str:
    """One per account (`notifications.keepers`). Not `_slug`, which would give
    two ids that differ in a dot and a hyphen one row."""
    return f"account-needs-keeper:{account_id}"


def whatsapp_group_unlisted_key(room_token: str) -> str:
    """One per room: the group does not list this user (`transport.whatsapp.groups`)."""
    return f"whatsapp-group-unlisted:{_slug(room_token, limit=64, fallback='0')}"


_ALIAS_MAIL = "alias-mail:"


def alias_mail_key(service: str, message_id: int) -> str:
    """One per filed mail. A key per alias would only count up an unread row, and
    nobody would be told of the password reset after the newsletter. The number of
    rows is bounded by what an alias files (`[email.alias] max_filed_per_alias_per_hour`).
    """
    return f"{_ALIAS_MAIL}{int(message_id)}:{_slug(service, limit=64)}"


_ALIAS_HELD = "alias-held:"


def feed_mail_key(feed_ref: str | None) -> str:
    """One per source (`feeds.alias_mail`), by a digest of its token, since the
    store logs the key of a row it cannot write."""
    return f"{_ALIAS_HELD}{hashlib.sha256((feed_ref or '').encode()).hexdigest()[:16]}"


# --- the write path ------------------------------------------------------


def write(
    conn: "sqlite3.Connection",
    user_id: str,
    *,
    dedup_key: str,
    title: str,
    body: str = "",
    severity: str = "warning",
    actionable: bool = False,
    params: dict | None = None,
    room_token: str | None = None,
    push: bool = True,
) -> "RaiseResult | None":
    """Write one fire-and-forget row, on the caller's connection.

    Deliberately narrower than :func:`istota.notifications.store.write_notification`:
    there is no `link`, no `object_type` and no `object_id` parameter, because
    this source has no object to point at and must never emit a URL. A producer
    cannot pass one by mistake.

    Returns the :class:`RaiseResult` so a producer inside a write transaction can
    buffer it. **Most producers of this source do not deliver through it** —
    their delivery gate is an in-process window (the DMARC canary's 24-hour key,
    the mail throttle's per-window notice) or a send that carries routing the
    store does not model. Those call ``send_notification`` themselves and record
    the outcome with :func:`istota.notifications.store.mark_delivered`; see the
    spec's "the row is the durable record" rule.
    """
    from istota.notifications.store import write_notification

    kept = _row_body(dedup_key, body)
    # `object_type` and `object_id` go as None rather than being named on the
    # signature above, which is the same decision stated twice: this source has
    # no object to point at and a producer cannot supply one. `_common.row_kwargs`
    # offers no `link` parameter at all, for the reason the module docstring gives.
    result = write_notification(
        conn, user_id,
        **_common.row_kwargs(
            source=SOURCE,
            dedup_key=dedup_key,
            title=flatten(title)[:MAX_ALERT_TITLE_CHARS] or "Notice",
            body=kept,
            severity=severity,
            actionable=actionable,
            params=params or {},
            room_token=room_token,
        ),
        push=push,
    )
    pushed = flatten_body(kept)
    return _common.pushing_only(result, pushed) if pushed != kept else result


_MAIL_TITLE_CHARS = 200


def write_mail_note(
    conn: "sqlite3.Connection", account_id: str, *, task_id: int, label: str, body: str,
    quiet: bool = False, push: bool = True,
) -> "RaiseResult | None":
    """The note about a mail to an account nobody reads, on that account.

    The mail is quoted in the row and never in the title or the push. ``quiet``
    is a mail that needs nobody: listed, not counted and not pushed.
    """
    title = f"Mail to {label}, no action taken" if quiet else "A note about mail"
    return _common.pushing_only(write(
        conn, account_id, dedup_key=mail_quiet_key(task_id) if quiet else mail_note_key(task_id),
        title=title, body=body, severity="info",
        params={"alert_type": "mail_note", "task_id": task_id}, push=push and not quiet,
    ), PRIVATE_NOTE_POINTER)


def mail_note_title(row: "NotificationRow") -> str | None:
    """A mail note named by who wrote, for the signed-in list, where a fixed
    title would make every note look alike. None for any other row. The stored
    title is what a push carries, and stays fixed."""
    quiet = row.dedup_key.startswith(QUIET_PREFIX)
    if not quiet and not row.dedup_key.startswith("mail-note:"):
        return None
    who = row.body.partition("\n")[0].rstrip(".")[:_MAIL_TITLE_CHARS]
    return f"{who}, no action taken" if quiet and who else who or None


def write_mail_failed(
    conn: "sqlite3.Connection", account_id: str, *, task_id: int, label: str, body: str,
    push: bool = True,
) -> "RaiseResult | None":
    """A mail to an account nobody reads whose turn failed for good. Pushed like
    the note it stands in for."""
    return _common.pushing_only(write(
        conn, account_id, dedup_key=mail_failed_key(task_id),
        title=f"Mail to {label} was not answered", body=body,
        params={"alert_type": "mail_failed", "task_id": task_id}, push=push,
    ), PRIVATE_NOTE_POINTER)


ALIAS_MAIL_PUSH = (
    "It was kept and starts no task. Your notifications in the web app say who wrote."
)
ALIAS_BOUNCE_PUSH = (
    "A mail server reports on a mail sent from that address. The report was kept, and your "
    "notifications in the web app show it."
)
FEED_MAIL_PUSH = (
    "It was kept and is not one of your posts. Your notifications in the web app open it."
)
_ALIAS_NAME_CHARS = 60
_ALIAS_QUOTE_CHARS = 200


def _quoted(text: str | None) -> str:
    """One line, so that a subject cannot write a second "From:"."""
    return " ".join(flatten_body(text).split())[:_ALIAS_QUOTE_CHARS]


def write_alias_mail(
    conn: "sqlite3.Connection", alias: "Alias", message: "AliasMessage", *, sign_in: bool,
    undelivered: bool = False,
) -> "RaiseResult | None":
    """Tell an alias's owner of a mail filed under it.

    The sender and the subject are a stranger's words, so they go in the row,
    which the bell and the iPhone app show, and never in the alert, which can land
    in a room. ``sign_in`` is mail that
    carries or answers Istota's own sign-in mail: its words go nowhere.
    ``undelivered`` is a mail server's report on a mail the owner sent as the
    alias, which says so instead of announcing new mail.
    """
    name = (flatten(alias.label) or flatten(alias.service))[:_ALIAS_NAME_CHARS].strip()
    if sign_in:
        lines = ["It has to do with a sign-in mail of Istota's own, so it is not quoted here."]
    else:
        lines = [
            f"From: {_quoted(message.sender_email) or 'unknown sender'}",
            f"Subject: {_quoted(message.subject) or 'none'}",
        ]
    if undelivered:
        lines.insert(0, f"A mail sent from your alias address {alias.alias} was not delivered, or not yet.")
    else:
        lines.append(f"Sent to your alias address {alias.alias}. It starts no task.")
    return _common.pushing_only(write(
        conn, alias.user_id,
        dedup_key=alias_mail_key(alias.service, message.id),
        title=(f"{name}: a mail from your alias could not be delivered" if undelivered
               else f"{name}: new mail to your alias"),
        body="\n".join(lines), severity="info",
        params={"alias_id": alias.id, "message_id": message.id},
    ), ALIAS_BOUNCE_PUSH if undelivered else ALIAS_MAIL_PUSH)


def write_feed_mail(
    conn: "sqlite3.Connection", alias: "Alias", message: "AliasMessage", *, source_name: str,
) -> "RaiseResult | None":
    """Tell a user of mail to an address for feeds that was held for them: a
    subscription to confirm, or a sign-in mail. As in :func:`write_alias_mail`,
    the subject is in the row and not in the push.
    """
    return _common.pushing_only(write(
        conn, alias.user_id, dedup_key=feed_mail_key(alias.feed_ref),
        title=f"Mail for {flatten(source_name)[:_ALIAS_NAME_CHARS].strip()} needs you",
        body=_quoted(message.subject) or "It has no subject.", severity="info",
        params={"alias_id": alias.id, "message_id": message.id},
    ), FEED_MAIL_PUSH)


def merge_param_list(
    conn: "sqlite3.Connection",
    user_id: str,
    dedup_key: str,
    key: str,
    value: str,
) -> dict:
    """Append `value` to a bounded list in the open row's `params`, and read it back.

    `write_notification` replaces `params` wholesale, which is right for a row
    whose params describe the latest occurrence and wrong for one that is
    accumulating evidence across them. The DMARC canary is the case: one row
    covers every forged sender that produced the same verdict, and the senders
    are what makes the row worth reading.

    Bounded at :data:`MAX_PARAM_ENTRIES`, keeping the first entries seen for the
    current open row and counting the rest under ``{key}_dropped``.

    **That count is drop *events*, not distinct dropped values**, and the name
    says so. Deduplicating it would mean carrying the dropped values too, which
    is the unbounded list this cap exists to refuse — so the honest cheap answer
    is a counter with an accurate name. A row whose senders list is full and
    whose `dropped` is far larger than `occurrences` is telling the operator the
    same thing either way: the axis is wide and the list is a sample.

    Never raises — a params read that failed must not cost the row.
    """
    kept: list[str] = []
    dropped = 0
    try:
        import json

        # `state = 'open'` on purpose. A closed row that a fresh alert is about
        # to reopen is a *previous* incident: carrying its full list forward
        # would mean the new incident's evidence could only ever land in the
        # drop counter, because the list is already at the cap. The list belongs
        # to the generation that collected it.
        row = conn.execute(
            "SELECT params FROM notifications "
            "WHERE user_id = ? AND source = ? AND dedup_key = ? AND state = 'open'",
            (user_id, SOURCE, dedup_key),
        ).fetchone()
        if row is not None:
            stored = json.loads(row[0] or "{}")
            if isinstance(stored, dict):
                existing = stored.get(key)
                if isinstance(existing, list):
                    kept = [str(v) for v in existing][:MAX_PARAM_ENTRIES]
                try:
                    dropped = max(0, int(stored.get(f"{key}_dropped") or 0))
                except (TypeError, ValueError):
                    dropped = 0
    except Exception:
        logger.debug("could not read params for %r, starting fresh", dedup_key, exc_info=True)
        kept, dropped = [], 0

    flat = flatten(value)[:MAX_ALERT_TITLE_CHARS]
    if flat and flat not in kept:
        if len(kept) < MAX_PARAM_ENTRIES:
            kept.append(flat)
        else:
            dropped += 1

    out: dict = {key: kept}
    if dropped:
        out[f"{key}_dropped"] = dropped
    return out


# --- the read path -------------------------------------------------------


def body_for(row: "NotificationRow") -> str:
    """What the panel shows under the title.

    Prefers the individual messages in `params` over the stored `body`, because
    the deferred-alert producer collapses several of them onto one row, and the
    stored body is the bounded copy.
    """
    params = row.params if isinstance(row.params, dict) else {}
    messages = params.get("messages")
    if isinstance(messages, list) and messages:
        rendered = messages_text([str(m) for m in messages[:MAX_DEFERRED_ALERTS_PER_TASK]])
        if rendered:
            return _common.shortened(rendered, MAX_BELL_ONLY_BODY_CHARS)
    if row.dedup_key.startswith(_BELL_ONLY):
        return _with_paragraphs(_row_body(row.dedup_key, row.body))
    return _row_body(row.dedup_key, row.body)


def messages_text(messages: list[str]) -> str:
    """One message on its own, several as a list whose items keep their paragraphs."""
    kept = [message.strip() for message in messages if message.strip()]
    if len(kept) < 2:
        return "".join(kept)
    return "\n".join("- " + "\n".join(f"  {line}" if line else "" for line in m.splitlines())[2:]
                     for m in kept)


def _alias_link(row: "NotificationRow") -> str | None:
    """Where a filed mail is read: a redirect, as a link here can hold no query.

    The one link of this source, so it takes nothing from the row but an integer.
    """
    alias_id = row.params.get("alias_id") if isinstance(row.params, dict) else None
    if not (row.dedup_key or "").startswith((_ALIAS_MAIL, _ALIAS_HELD)) or type(alias_id) is not int or alias_id < 1:
        return None
    return f"/settings/email/open/{alias_id}"


class TaskAlertResolver:
    source = SOURCE
    # The whole point of this source. Nothing outside the table will ever close
    # one of these rows, so being read is what closes it.
    auto_resolve_on_seen = True
    kept_until_dismissed = KEPT_UNTIL_DISMISSED

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        """Always a view, never ``None``.

        `None` means "the object is gone", and `list_open` marks those rows
        `stale` and omits them. A row of this source has no object, so returning
        `None` on any path would close a notice the user has not read — silently,
        and for good, since nothing raises it a second time.

        No actions on any path, and no link but `_alias_link`'s. See the module
        docstring.
        """
        from istota.notifications.sources import NotificationView

        link = _alias_link(row)
        if (row.dedup_key or "").startswith(KEPT_UNTIL_DISMISSED):
            note = KEPT_STATUS_NOTE
        else:
            note = LINKED_STATUS_NOTE if link else STATUS_NOTE
        return NotificationView(
            title=flatten(row.title)[:MAX_ALERT_TITLE_CHARS] or "Notice",
            body=body_for(row),
            severity=row.severity,
            actions=(),
            link=link,
            status_note=note,
            # News, whatever grade it was written with, but for mail that
            # still has no answer.
            needs_action=(row.dedup_key or "").startswith((MAIL_PASSED_ON, MAIL_FAILED)),
        )


RESOLVER = TaskAlertResolver()
