"""User profile store (Phase 6 of the Docker onboarding spec).

Per-user profile fields (display_name, email_addresses, timezone, log_channel,
alerts_channel, worker overrides, disabled_skills, trusted_email_senders)
live in the ``user_profiles`` table.

Resolution order at config-load time:
    1. ``user_profiles`` table     (web-UI / Docker-seeded / ``istota user ensure``)
    2. ``[users.X]`` in main config (single-file ansible / docker entrypoint)

A user is "first seen" by the system via:
- Ansible runs ``istota user ensure`` against the DB.
- Docker entrypoint emits a ``[users.X]`` block; the scheduler startup
  auto-seeds an empty profile row from the bare key.
- Web login: the OAuth2 callback calls ``ensure_profile`` to create the
  row from the NC username + display_name.

The DB row, when present, wins.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Iterator

from istota.webui import avatars
from istota.lib import sqlite_util

if TYPE_CHECKING:
    from .config import Config
    from .db import WhatsAppBinding

logger = logging.getLogger(__name__)

# How an external-origin turn's body renders in web chat. Lives here rather than
# inline at each consumer because two surfaces validate against it — the web
# profile PUT (`web_app._PROFILE_EDITABLE_FIELDS`) and `istota user ensure`,
# which validates twice, at the parser and in the handler — and a hand-copied
# list is the one that drifts. The outbound counterpart is
# `outbound_policy.VALID_POLICIES`, which stays with the predicate that reads it.
#
# The column *default* is a separate concern and stays a literal at its read
# sites: it names one member rather than the set, and coupling it here would
# make reordering the tuple change what an unset row means.
EXTERNAL_TURN_DISPLAY_VALUES = ("full", "collapsed", "hidden")

# Where a relay question from another user reaches this one. '' is no
# preference: the asker's `--via`, else the default room. The non-empty members
# are also the destination kinds `relay_destinations` resolves, which reads
# them from here.
RELAY_DELIVERY_VALUES = ("", "room", "whatsapp", "sms")
PUSH_CHAT_ALERTS_VALUES = ("alerts", "badge", "off")
# How events on Istota's own calendar reach the user (`sharing.events`). There
# is no "both": an accepted invitation and the same UID in a subscribed feed
# show as two events in most calendar apps.
CALENDAR_DELIVERY_VALUES = ("invite", "feed")
# Never widened by a setting. `files` and `memory` would undo the two writes the
# correspondent posture exists to stop, and a correspondent's mail would be the
# query for `recall` or `memory_search`. `developer` would run a stranger's mail
# with the host's repositories and the host's own Git account
# (ISSUE-1104). Widening any of them is a code change.
CORRESPONDENT_REFUSED_SCOPES = ("files", "memory", "recall", "memory_search", "developer")
# Never widened for a weak-surface (SMS) turn, whose sender a cloned number can
# be: mail, money, location, credentials-adjacent tools, the user's stored
# memory, code with the user's repositories, a request for more network access,
# and anything that creates work which later runs at full reach (jobs,
# reminders, heartbeats, briefings).
WEAK_TURN_REFUSED_SCOPES = (
    "files", "memory", "recall", "memory_search", "developer", "devbox", "email",
    "google_workspace", "wallet", "location", "schedules", "reminders",
    "heartbeat", "tasks", "kv", "scripts", "briefings", "briefings_config",
    "network_access",
)


@dataclass
class UserProfile:
    """Profile fields that live in the ``user_profiles`` table.

    Mirrors the subset of ``UserConfig`` that Phase 6 moves out of TOML.
    Briefings and resources stay in TOML and are not represented here.
    """

    user_id: str
    display_name: str = ""
    # The name on a mail written as the user, and nowhere else. '' is their
    # display name.
    full_name: str = ""
    email_addresses: list[str] = field(default_factory=list)
    sms_phone_number: str = ""
    # '' is a user who never chose a zone (#978). Readers that need a zone go
    # through `Config.resolve_user_timezone`, which runs them on UTC.
    timezone: str = ""
    log_channel: str = ""
    alerts_channel: str = ""
    max_foreground_workers: int = 0
    max_background_workers: int = 0
    disabled_skills: list[str] = field(default_factory=list)
    trusted_email_senders: list[str] = field(default_factory=list)
    quiet_email_senders: list[str] = field(default_factory=list)
    disabled_modules: list[str] = field(default_factory=list)
    # Purpose-keyed delivery routing: {purpose -> output_target descriptor}.
    routing: dict[str, str] = field(default_factory=dict)
    # Default delivery descriptor when no per-purpose route applies.
    default_destination: str = "talk"
    # The room a destination naming no room of its own lands in — a canonical
    # room token, '' for unset. Surface-agnostic: the room registry is unified,
    # so one token answers for web and for Talk, and a room promoted to Talk
    # does not need naming twice. Read only through
    # `db.configured_delivery_room`; see ISSUE-477.
    default_room: str = ""
    # Outbound email approval: '' (unset — follow the install default, never
    # below the floor) | off | outside_threads | untrusted | all. Unset is a real value here, not
    # a missing one.
    outbound_approval: str = ""
    # Inbound mail, '' (unset) | on | off, resolved by `mail.correspondence`:
    # whether a stranger's first mail runs without asking, and whether a
    # correspondent's turn loads USER.md and per-skill overlays.
    answer_unknown_senders: str = ""
    correspondent_user_md: str = ""
    # model[:effort] the turns for this user's mail run on; '' = the deployment's.
    mail_model: str = ""
    # External-origin turn body in web chat: full | collapsed | hidden.
    external_turn_display: str = "collapsed"
    # Relay questions from other users: '' | room | whatsapp | sms. Read by
    # `relay_destinations.resolve_destination`, which treats an unknown value
    # as no preference.
    relay_delivery: str = ""
    # Istota's own calendar: invite | feed. `sharing.events.effective_delivery`
    # reads it as feed whenever [email] is off.
    calendar_delivery: str = "invite"
    # The language istota's own messages use: a normalized BCP 47 tag, '' when
    # never chosen. Read through `i18n.languages.language_for`, which answers
    # English for a tag the operator no longer lists.
    language: str = ""
    # The languages text in the user's pictures and scans is in, the most common
    # first: canonical tags, empty for none chosen. Read through
    # `i18n.document_languages.resolve`.
    document_languages: list[str] = field(default_factory=list)
    # Legacy migration input; new delivery preferences belong to the group.
    default_briefings: bool = True
    # Deliver briefing email as multipart/alternative (HTML + plain) — default on.
    briefing_email_html: bool = True
    # Follow the user's GPS timezone on travel (ISSUE-096). Default OFF: this
    # rewrites a setting the user chose, so it is opted into, not inferred.
    timezone_follow_location: bool = False
    show_nav_unread_badges: bool = False
    # Rows seen in web chat's All, Unread and Starred panes advance the read
    # cursor. Default on; the client decides whether to observe.
    chat_read_on_view: bool = True
    push_chat_alerts: str = "alerts"
    push_preview: bool = True
    push_inbox_categories: dict[str, bool] = field(default_factory=dict)
    # Per-user Google Workspace scope selection: {service -> off|readonly|full},
    # clamped at connect time to the operator's [google_workspace] scopes
    # ceiling. Empty is "unset" and resolves to the whole ceiling, which is
    # what every user had before the picker existed. See istota.credentials.google_scopes.
    google_scopes: dict[str, str] = field(default_factory=dict)
    # The folder below My files that quick notes go to, as parts joined by
    # `/` with no leading or trailing slash. None is unset. Validated against
    # the workspace by `workspace.quick_notes.normalize_folder`.
    quick_notes_folder: str | None = None
    # Scopes and the `web` token a correspondent's turn keeps beyond the default.
    # Read at a task by `rooms.scopes.correspondent_scopes`, from the row.
    correspondent_scopes: list[str] = field(default_factory=list)
    # Scopes a weak-surface (SMS) turn keeps beyond the default. Read at a task
    # by `rooms.scopes.weak_turn_scopes`, from the row.
    weak_turn_scopes: list[str] = field(default_factory=list)
    # Who reads for an account nobody signs in to: '' | user:<id> | group:<id>,
    # and one of that group's own rooms. Read only by `notifications.keepers`.
    answers_to: str = ""
    answers_to_room: str = ""
    # Whether what the bot writes for such an account leaves from the account's
    # own address. Read only by `notifications.keepers`, and off for any other.
    send_from_own_address: bool = False


_PROFILE_COLUMNS = (
    "display_name", "full_name", "email_addresses", "sms_phone_number", "timezone",
    "log_channel", "alerts_channel",
    "max_foreground_workers", "max_background_workers",
    "disabled_skills", "trusted_email_senders", "quiet_email_senders",
    "disabled_modules",
    "routing", "default_destination", "default_room",
    "outbound_approval", "answer_unknown_senders", "correspondent_user_md", "mail_model",
    "external_turn_display", "relay_delivery",
    "calendar_delivery", "language", "document_languages",
    "default_briefings", "briefing_email_html",
    "timezone_follow_location", "show_nav_unread_badges", "chat_read_on_view",
    "push_chat_alerts", "push_preview", "push_inbox_categories",
    "google_scopes", "quick_notes_folder", "correspondent_scopes",
    "weak_turn_scopes", "answers_to", "answers_to_room", "send_from_own_address",
)

# Columns whose value is a JSON-encoded dict (vs the JSON-list columns).
_DICT_COLUMNS = frozenset({"routing", "google_scopes", "push_inbox_categories"})
_LIST_COLUMNS = frozenset({
    "email_addresses", "disabled_skills", "trusted_email_senders",
    "quiet_email_senders", "disabled_modules", "correspondent_scopes",
    "weak_turn_scopes", "document_languages",
})
# Columns stored as INTEGER 0/1 booleans, mapped to the default a missing
# value means. Per-column rather than one shared default: the briefing pair are
# opt-*outs* (absent = on) while timezone-following is an opt-*in* (absent =
# off), and a single default would silently switch one of them on.
_BOOL_COLUMN_DEFAULTS = {
    "default_briefings": True,
    "briefing_email_html": True,
    "timezone_follow_location": False,
    "show_nav_unread_badges": False,
    "chat_read_on_view": True,
    "push_preview": True,
    "send_from_own_address": False,
}
_BOOL_COLUMNS = frozenset(_BOOL_COLUMN_DEFAULTS)
_E164_PATTERN = re.compile(r"^\+[1-9][0-9]{7,14}$")

# Who may write which profile column: the one list the self PUT
# (`web_app._PROFILE_EDITABLE_FIELDS` is derived from it), the admin PATCH and
# `istota user ensure` check against, so the three cannot drift apart. Worker
# caps are a resource limit and are admin-only: a user raising their own cap is
# the wrong direction. The SMS number is an operator-bound identity. The
# WhatsApp number and the login email are not profile columns and are handled
# beside these tuples, not in them. `correspondent_scopes` is admin-only too: a
# user widening their own correspondents' reach is the wrong direction.
# So are `answers_to` and `answers_to_room`: they name who reads the account's
# mail and answers its questions, which nobody holding the account decides.
# `send_from_own_address` goes with them.
# `weak_turn_scopes` is in both: the risk is to the user's own number, and the
# self PUT is a web session, a strong surface. `outbound_approval` is in both:
# whether the user's own mail waits for them is their choice, and the operator
# floor still binds every writer through `coerce_profile_field`.
# `answer_unknown_senders` and `correspondent_user_md` are in both: who may reach
# the user's own turns without asking, and what those turns carry of the user,
# are the user's to decide; the sender checks still apply either way.
# `mail_model` is in both: a user picks from the models they may pick for a room.
SELF_EDITABLE_FIELDS = (
    "display_name", "full_name", "timezone", "log_channel", "alerts_channel",
    "email_addresses", "trusted_email_senders", "quiet_email_senders",
    "outbound_approval", "answer_unknown_senders", "correspondent_user_md", "mail_model",
    "disabled_skills", "disabled_modules",
    "default_destination", "default_room", "routing",
    "briefing_email_html", "timezone_follow_location", "show_nav_unread_badges", "chat_read_on_view",
    "external_turn_display", "relay_delivery", "push_chat_alerts", "push_preview", "push_inbox_categories",
    "quick_notes_folder", "calendar_delivery", "weak_turn_scopes", "language",
    "document_languages",
)
ADMIN_EDITABLE_FIELDS = (
    "display_name", "full_name", "timezone", "email_addresses",
    "trusted_email_senders", "quiet_email_senders", "outbound_approval",
    "answer_unknown_senders", "correspondent_user_md", "mail_model",
    "disabled_skills", "disabled_modules",
    "max_foreground_workers", "max_background_workers", "sms_phone_number",
    "correspondent_scopes", "weak_turn_scopes", "language", "document_languages",
    "answers_to", "answers_to_room", "send_from_own_address",
)


def validate_correspondent_scopes(value: object) -> list[str]:
    """A widening a writer may store: a list of strings naming nothing refused.

    An unknown name passes, so a skill removed later does not fail a config
    load; the reader drops it.
    """
    return _validate_scope_widening(
        value, "correspondent_scopes", CORRESPONDENT_REFUSED_SCOPES,
        "a correspondent's turn never reaches these",
    )


def validate_weak_turn_scopes(value: object) -> list[str]:
    """`validate_correspondent_scopes` for what an SMS turn keeps."""
    return _validate_scope_widening(
        value, "weak_turn_scopes", WEAK_TURN_REFUSED_SCOPES,
        "a text message never reaches these",
    )


def _validate_scope_widening(
    value: object, setting: str, refused_names: tuple[str, ...], why: str,
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError(f"{setting} must be a list of strings")
    refused = [name for name in value if name in refused_names]
    if refused:
        raise ValueError(f"{setting} may not name {', '.join(refused)}: {why}")
    return list(value)


def stored_correspondent_scopes(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """The widening in `user_id`'s row, which nothing widens on a doubt.

    A database without the column, or a value that is not a JSON array of
    strings, reads as none, with a WARNING.
    """
    return _stored_name_list(conn, user_id, "correspondent_scopes")


def stored_weak_turn_scopes(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """`stored_correspondent_scopes` for what an SMS turn keeps."""
    return _stored_name_list(conn, user_id, "weak_turn_scopes")


def stored_document_languages(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """`stored_correspondent_scopes` for the languages of the user's documents."""
    return _stored_name_list(conn, user_id, "document_languages")


def stored_correspondence_choices(
    conn: sqlite3.Connection, user_id: str,
) -> tuple[str, str] | None:
    """`user_id`'s stored ``(answer_unknown_senders, correspondent_user_md)``,
    ``""`` for unset or no row, read at a task as `stored_correspondent_scopes`
    is. None, with a WARNING, when the row cannot be read: the caller leaves
    the profile out rather than guess.
    """
    try:
        row = conn.execute(
            "SELECT answer_unknown_senders, correspondent_user_md FROM user_profiles "
            "WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning(
            "user_profiles: could not read answer_unknown_senders and "
            "correspondent_user_md for %s (%s); leaving the profile out",
            user_id, type(exc).__name__,
        )
        return None
    if row is None:
        return "", ""
    return row[0] or "", row[1] or ""


def _stored_name_list(conn: sqlite3.Connection, user_id: str, column: str) -> list[str]:
    # `column` is one of the three literals above, never caller data.
    try:
        row = conn.execute(
            f"SELECT {column} FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning(
            "user_profiles: could not read %s for %s (%s); "
            "reading none", column, user_id, type(exc).__name__,
        )
        return []
    if row is None or row[0] is None:
        return []
    try:
        parsed = json.loads(row[0])
    except (TypeError, ValueError):
        parsed = None
    if not isinstance(parsed, list) or not all(isinstance(name, str) for name in parsed):
        logger.warning(
            "user_profiles: %s for %s is not a JSON array of "
            "strings; reading none", column, user_id,
        )
        return []
    return parsed


def is_e164(value: object) -> bool:
    """Whether ``value`` is an exact E.164 number.

    The one spelling of this rule. It was written three times — here, in
    ``config._validate_sms`` and in the SMS inbound path — which is three places
    to keep in step for a predicate that decides which user an authenticated
    message may act as.
    """
    return bool(_E164_PATTERN.fullmatch(str(value) if value is not None else ""))


def normalize_phone_number(
    value: object, *, label: str, allow_empty: bool = False
) -> str:
    """Validate an exact E.164 number without guessing or rewriting it.

    `label` is the only thing the two bindings differ in. An operator told
    "SMS phone number must be exact E.164" after typing `--whatsapp-number`
    has to work out which of the two the command refused.
    """
    number = str(value) if value is not None else ""
    if allow_empty and number == "":
        return ""
    if not is_e164(number):
        raise ValueError(
            f"{label} must be exact E.164: '+' followed by 8 to 15 digits, "
            "with a non-zero country code"
        )
    return number


def normalize_sms_phone_number(value: object, *, allow_empty: bool = False) -> str:
    return normalize_phone_number(
        value, label="SMS phone number", allow_empty=allow_empty,
    )


def normalize_whatsapp_phone_number(value: object, *, allow_empty: bool = False) -> str:
    """The bootstrap number for a WhatsApp binding.

    Meta's `wa_id` arrives without the leading `+`, so the inbound path
    prepends one before asking — it does not clean punctuation or guess a
    country code, and neither does this.
    """
    return normalize_phone_number(
        value, label="WhatsApp phone number", allow_empty=allow_empty,
    )


def mask_phone_number(number: str) -> str:
    """Mask an E.164 number while retaining its country marker and suffix."""
    if not number:
        return ""
    visible = number[-4:]
    return "+" + "*" * max(0, len(number) - 5) + visible


def mask_sms_phone_number(number: str) -> str:
    """:func:`mask_phone_number` under the name its callers already use."""
    return mask_phone_number(number)


def short_fingerprint(domain: str, value: str, *, length: int = 16) -> str:
    """A stable, truncated, one-way fingerprint of a private identifier.

    For a value that is not a credential but still identifies a person — a
    phone number, a WhatsApp BSUID, a Meta message id — so a log line or an
    operator's terminal can match two mentions of the same thing without
    carrying the thing itself. `domain` separates the namespaces: two
    surfaces fingerprinting the same phone number must not produce the same
    string, or one surface's log becomes a lookup table for the other's.
    """
    if not value:
        return ""
    return hashlib.sha256(f"{domain}\0{value}".encode()).hexdigest()[:length]


def mask_whatsapp_identifier(value: str) -> str:
    """The fingerprint every general surface shows for a BSUID or send id."""
    return short_fingerprint("istota-whatsapp-id-v1", value, length=12)


def _raise_phone_conflict(exc: sqlite3.IntegrityError) -> None:
    if "sms_phone_number" in str(exc):
        raise ValueError("SMS phone number is already assigned to another user") from None
    raise exc


def _rows_or_none(
    conn: sqlite3.Connection, sql: str, params: tuple = (),
) -> list | None:
    """``fetchall``, or None when the table is not there yet.

    `istota user ensure` runs against databases a deploy has not migrated, and
    a table that does not exist holds no identity.
    """
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None


def _email_holdings(conn: sqlite3.Connection) -> dict[str, dict[str, set[str]]]:
    """Case-folded address -> holder -> how they hold it (``address``/``login``)."""
    from istota.webui.auth import normalize_email

    holdings: dict[str, dict[str, set[str]]] = {}
    for row in _rows_or_none(
        conn, "SELECT user_id, email_addresses FROM user_profiles",
    ) or []:
        for address in _parse_json_list(row[1]):
            key = normalize_email(address)
            if key:
                holdings.setdefault(key, {}).setdefault(row[0], set()).add("address")
    for row in _rows_or_none(
        conn, "SELECT user_id, email FROM web_auth_identities",
    ) or []:
        key = normalize_email(row[1] or "")
        if key:
            holdings.setdefault(key, {}).setdefault(row[0], set()).add("login")
    return holdings


def email_address_holders(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """Every case-folded address mapped to the users who hold it.

    Both kinds of holder count. An inbound-routing address in
    ``email_addresses`` routes mail; a login email in ``web_auth_identities``
    names who the address belongs to. Mail routing to one user while the login
    belongs to another is never intended, so a login email held by somebody
    else is a holder too.
    """
    return {
        address: set(holders)
        for address, holders in _email_holdings(conn).items()
    }


def duplicate_email_addresses(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Addresses more than one user holds, each with its sorted holders.

    A holder whose only claim is the login email is labelled ``<user> (login)``,
    because the fix differs: a routing address is removed from the profile, a
    login email through the admin Users page or `istota auth`.
    """
    out: dict[str, list[str]] = {}
    for address, holders in sorted(_email_holdings(conn).items()):
        if len(holders) < 2:
            continue
        out[address] = [
            f"{user} (login)" if kinds == {"login"} else user
            for user, kinds in sorted(holders.items())
        ]
    return out


def find_identity_conflicts(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    email_addresses: "list[str] | None" = None,
    sms: str | None = None,
    whatsapp: str | None = None,
) -> dict[str, str]:
    """``{value: holder_user_id}`` for each value another user already holds.

    The uniqueness rule the self PUT, the admin PATCH and `istota user ensure`
    apply before writing. Only *adding* a held value is a conflict: an address
    already on ``user_id``'s own stored list passes even when somebody else
    holds it too, because a deployment may carry a duplicate from before this
    rule and refusing the resubmit would fail every unrelated save by either
    holder (and every deploy re-asserting the inventory). Doctor's
    ``users.email_address_uniqueness`` is where those are surfaced.

    The SMS and WhatsApp numbers have unique indexes already; this pre-check
    exists so the refusal can name the holder instead of surfacing an
    ``IntegrityError``. Keys are the values as submitted.
    """
    from istota.webui.auth import normalize_email

    conflicts: dict[str, str] = {}
    if email_addresses:
        holders = email_address_holders(conn)
        stored = _rows_or_none(
            conn,
            "SELECT email_addresses FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ) or []
        own = {
            normalize_email(a)
            for row in stored for a in _parse_json_list(row[0])
        }
        for address in email_addresses:
            key = normalize_email(address or "")
            if not key or key in own:
                continue
            others = sorted(holders.get(key, set()) - {user_id})
            if others:
                conflicts[address] = others[0]
    if sms:
        rows = _rows_or_none(
            conn,
            "SELECT user_id FROM user_profiles "
            "WHERE sms_phone_number = ? AND user_id <> ? ORDER BY user_id",
            (sms, user_id),
        )
        if rows:
            conflicts[sms] = rows[0][0]
    if whatsapp:
        rows = _rows_or_none(
            conn,
            "SELECT user_id FROM whatsapp_user_bindings "
            "WHERE bootstrap_phone_number = ? AND user_id <> ? ORDER BY user_id",
            (whatsapp, user_id),
        )
        if rows:
            conflicts[whatsapp] = rows[0][0]
    return conflicts


def _coerce_bool(value: object, default: bool = True) -> bool:
    """Coerce a stored/int/None value to bool; None → default."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


@contextmanager
def _connect(
    db_path: Path, *, busy_timeout_ms: int | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open a connection with 30s timeout, matching db.get_db semantics.

    ``busy_timeout_ms`` overrides it, for reads on the scheduler's main loop.
    """
    with sqlite_util.open_db(
        db_path, busy_timeout_ms=busy_timeout_ms, foreign_keys=False, commit=True,
    ) as conn:
        yield conn


def _row_to_profile(row: sqlite3.Row, *, strict: bool = False) -> UserProfile:
    from istota.push.preferences import stored_inbox_categories

    if strict:
        # A missing column reads as its default below, which strict callers would export as a setting.
        if not set(_PROFILE_COLUMNS) <= set(row.keys()):
            raise ValueError("profile table is missing a column")
        for name in _LIST_COLUMNS | (_DICT_COLUMNS - {"google_scopes", "push_inbox_categories"}):
            if name in ("correspondent_scopes", "weak_turn_scopes") and row[name] is None:
                continue
            value = json.loads(row[name])
            expected = list if name in _LIST_COLUMNS else dict
            items = value if isinstance(value, list) else value.values() if isinstance(value, dict) else ()
            if not isinstance(value, expected) or any(not isinstance(item, str) for item in items):
                raise ValueError("invalid profile collection")
        if any(row[name] not in (0, 1) for name in _BOOL_COLUMNS):
            raise ValueError("invalid profile boolean")
    return UserProfile(
        user_id=row["user_id"],
        display_name=row["display_name"] or "",
        full_name=str(_row_get(row, "full_name") or ""),
        email_addresses=_parse_json_list(row["email_addresses"]),
        sms_phone_number=str(_row_get(row, "sms_phone_number") or ""),
        timezone=row["timezone"] or "",
        log_channel=row["log_channel"] or "",
        alerts_channel=row["alerts_channel"] or "",
        max_foreground_workers=int(row["max_foreground_workers"] or 0),
        max_background_workers=int(row["max_background_workers"] or 0),
        disabled_skills=_parse_json_list(row["disabled_skills"]),
        trusted_email_senders=_parse_json_list(row["trusted_email_senders"]),
        quiet_email_senders=_parse_json_list(row["quiet_email_senders"]),
        disabled_modules=_parse_json_list(row["disabled_modules"]),
        routing=_parse_json_dict(row["routing"]),
        default_destination=row["default_destination"] or "talk",
        # `_row_get`, like the columns below it: a row from a database whose
        # ALTER was blocked has no such column, and '' is the right answer there
        # — the per-surface heuristic keeps answering, which is what every user
        # had before this column existed.
        default_room=str(_row_get(row, "default_room") or ""),
        # No `or` default: '' is the unset value the floor resolution reads.
        outbound_approval=str(_row_get(row, "outbound_approval") or ""),
        answer_unknown_senders=str(_row_get(row, "answer_unknown_senders") or ""),
        correspondent_user_md=str(_row_get(row, "correspondent_user_md") or ""),
        mail_model=str(_row_get(row, "mail_model") or ""),
        external_turn_display=(
            _row_get(row, "external_turn_display") or "collapsed"
        ),
        relay_delivery=str(_row_get(row, "relay_delivery") or ""),
        calendar_delivery=str(_row_get(row, "calendar_delivery") or "invite"),
        language=str(_row_get(row, "language") or ""),
        document_languages=_parse_json_list(_row_get(row, "document_languages")),
        default_briefings=_coerce_bool(_row_get(row, "default_briefings"), True),
        briefing_email_html=_coerce_bool(
            _row_get(row, "briefing_email_html"), True,
        ),
        timezone_follow_location=_coerce_bool(
            _row_get(row, "timezone_follow_location"), False,
        ),
        show_nav_unread_badges=_coerce_bool(
            _row_get(row, "show_nav_unread_badges"), False,
        ),
        chat_read_on_view=_coerce_bool(_row_get(row, "chat_read_on_view"), True),
        push_chat_alerts=str(_row_get(row, "push_chat_alerts") or "alerts"),
        push_preview=_coerce_bool(_row_get(row, "push_preview"), True),
        push_inbox_categories=stored_inbox_categories(_row_get(row, "push_inbox_categories") or {}, strict=strict),
        google_scopes=_parse_json_dict(_row_get(row, "google_scopes")),
        quick_notes_folder=_row_get(row, "quick_notes_folder") or None,
        correspondent_scopes=_parse_json_list(_row_get(row, "correspondent_scopes")),
        weak_turn_scopes=_parse_json_list(_row_get(row, "weak_turn_scopes")),
        answers_to=str(_row_get(row, "answers_to") or ""),
        answers_to_room=str(_row_get(row, "answers_to_room") or ""),
        send_from_own_address=_coerce_bool(_row_get(row, "send_from_own_address"), False),
    )


def _row_get(row: sqlite3.Row, key: str) -> object:
    """Read a column that may be absent on a not-yet-migrated row."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def _parse_json_dict(value: object) -> dict[str, str]:
    # ``object`` rather than ``str | None``: a not-yet-migrated row reaches
    # here through ``_row_get``, which can only promise "some column value".
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError) as e:
        logger.warning(
            "user_profiles: failed to decode JSON dict column (%s); falling back to {}",
            e,
        )
        return {}
    if not isinstance(parsed, dict):
        logger.warning(
            "user_profiles: JSON dict column has non-dict type %s; falling back to {}",
            type(parsed).__name__,
        )
        return {}
    return {str(k): str(v) for k, v in parsed.items()}


def _parse_json_list(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError) as e:
        logger.warning(
            "user_profiles: failed to decode JSON list column (%s); falling back to []",
            e,
        )
        return []
    if not isinstance(parsed, list):
        logger.warning(
            "user_profiles: JSON list column has non-list type %s; falling back to []",
            type(parsed).__name__,
        )
        return []
    return [str(x) for x in parsed]


def get_profile(
    db_path: Path,
    user_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> UserProfile | None:
    """Return the stored profile for ``user_id`` or None if no row exists.

    Pass ``conn`` to reuse an existing framework-DB connection (hot loops
    in the scheduler already hold one). Without it, opens a short-lived
    conn — keeps the API ergonomic for one-off callers.
    """
    if conn is not None:
        row = conn.execute(
            "SELECT * FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return _row_to_profile(row) if row else None
    from istota.db import database_present  # noqa: PLC0415

    if not database_present(db_path):
        return None
    with _connect(db_path) as cm_conn:
        row = cm_conn.execute(
            "SELECT * FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return _row_to_profile(row) if row else None


def read_profile_generation(
    db_path: Path, *, busy_timeout_ms: int | None = None,
) -> int:
    """The ``profile_generation`` counter, bumped by triggers on every write.

    Raises when the table is missing; the caller decides what that means.
    A missing database has no profiles, so it reads as 0.
    """
    from istota.db import database_present  # noqa: PLC0415

    if not database_present(db_path):
        return 0
    with _connect(db_path, busy_timeout_ms=busy_timeout_ms) as conn:
        row = conn.execute(
            "SELECT generation FROM profile_generation WHERE id = 1"
        ).fetchone()
    return int(row[0]) if row else 0


def list_profiles(
    db_path: Path, *, busy_timeout_ms: int | None = None, conn: sqlite3.Connection | None = None,
    users: list[str] | None = None, strict: bool = False,
) -> dict[str, UserProfile]:
    """Return all stored profiles keyed by user_id."""
    from contextlib import nullcontext

    out: dict[str, UserProfile] = {}
    if conn is None:
        from istota.db import database_present  # noqa: PLC0415

        if not database_present(db_path):
            return out
    with nullcontext(conn) if conn is not None else _connect(db_path, busy_timeout_ms=busy_timeout_ms) as conn:
        query = "SELECT * FROM user_profiles"
        if users is not None:
            query += " WHERE user_id IN (" + ",".join("?" for _ in users) + ")"
        rows = conn.execute(query + " ORDER BY user_id", users or ()).fetchall()
    for row in rows:
        profile = _row_to_profile(row, strict=strict)
        out[profile.user_id] = profile
    return out


def ensure_profile(
    db_path: Path,
    user_id: str,
    *,
    display_name: str = "",
    timezone: str = "",
    seed_from: "object | None" = None,
    conn: sqlite3.Connection | None = None,
) -> UserProfile:
    """Insert a row for ``user_id`` if missing, return the resulting profile.

    Existing rows are NOT overwritten — this is the "first-login auto-seed"
    path. Use ``update_profile`` to change values explicitly.

    ``display_name`` and ``timezone`` are accepted as initial values for new
    rows; they are ignored when the row already exists. Caller should pass
    derived defaults (e.g. NC display_name).

    If ``seed_from`` is a ``UserConfig`` (or any object with the matching
    attributes), its list fields and channel/worker scalars are copied
    into the new row so the DB row carries the full TOML payload from the
    moment it exists. This eliminates the "DB has display_name but TOML
    has email_addresses" split-brain that would otherwise happen when the
    web callback auto-seeds before the scheduler's TOML import runs.

    Pass ``conn`` to read and insert inside the caller's transaction.
    """
    existing = get_profile(db_path, user_id, conn=conn)
    if existing is not None:
        return existing

    profile = _seeded_profile(
        user_id, display_name=display_name, timezone=timezone, seed_from=seed_from,
    )
    if conn is None:
        _insert(db_path, profile)
    else:
        insert_profile(conn, profile)
    logger.info("ensured user_profile user=%s (new row)", user_id)
    return profile


def _seeded_profile(
    user_id: str,
    *,
    display_name: str = "",
    timezone: str = "",
    seed_from: "object | None" = None,
) -> UserProfile:
    """The row ``ensure_profile`` inserts for a user it has not seen."""
    return UserProfile(
        user_id=user_id,
        display_name=display_name or _attr(seed_from, "display_name") or user_id,
        full_name=str(_attr(seed_from, "full_name") or ""),
        timezone=timezone or _attr(seed_from, "timezone") or "",
        log_channel=_attr(seed_from, "log_channel") or "",
        alerts_channel=_attr(seed_from, "alerts_channel") or "",
        max_foreground_workers=int(_attr(seed_from, "max_foreground_workers") or 0),
        max_background_workers=int(_attr(seed_from, "max_background_workers") or 0),
        email_addresses=list(_attr(seed_from, "email_addresses") or []),
        sms_phone_number=str(_attr(seed_from, "sms_phone_number") or ""),
        trusted_email_senders=list(_attr(seed_from, "trusted_email_senders") or []),
        quiet_email_senders=list(_attr(seed_from, "quiet_email_senders") or []),
        disabled_skills=list(_attr(seed_from, "disabled_skills") or []),
        disabled_modules=list(_attr(seed_from, "disabled_modules") or []),
        correspondent_scopes=list(_attr(seed_from, "correspondent_scopes") or []),
        answers_to=str(_attr(seed_from, "answers_to") or ""),
        answers_to_room=str(_attr(seed_from, "answers_to_room") or ""),
        send_from_own_address=_coerce_bool(_attr(seed_from, "send_from_own_address"), False),
        routing=dict(_attr(seed_from, "routing") or {}),
        default_destination=_attr(seed_from, "default_destination") or "talk",
        outbound_approval=str(_attr(seed_from, "outbound_approval") or ""),
        answer_unknown_senders=str(_attr(seed_from, "answer_unknown_senders") or ""),
        correspondent_user_md=str(_attr(seed_from, "correspondent_user_md") or ""),
        mail_model=str(_attr(seed_from, "mail_model") or ""),
        push_chat_alerts=str(_attr(seed_from, "push_chat_alerts") or "alerts"),
        push_preview=_coerce_bool(_attr(seed_from, "push_preview"), True),
        push_inbox_categories=dict(_attr(seed_from, "push_inbox_categories") or {}),
        external_turn_display=(
            _attr(seed_from, "external_turn_display") or "collapsed"
        ),
        default_briefings=_coerce_bool(_attr(seed_from, "default_briefings"), True),
        briefing_email_html=_coerce_bool(
            _attr(seed_from, "briefing_email_html"), True,
        ),
        timezone_follow_location=_coerce_bool(
            _attr(seed_from, "timezone_follow_location"), False,
        ),
        show_nav_unread_badges=_coerce_bool(
            _attr(seed_from, "show_nav_unread_badges"), False,
        ),
        chat_read_on_view=_coerce_bool(_attr(seed_from, "chat_read_on_view"), True),
    )


def ensure_profile_with_status(
    db_path: Path,
    user_id: str,
    *,
    display_name: str = "",
    timezone: str = "",
    seed_from: "object | None" = None,
) -> tuple[UserProfile, bool]:
    """Same as ``ensure_profile`` but returns ``(profile, created)``.

    ``created`` is True iff this call inserted a new row. Web UI auto-seed
    in the OAuth callback uses this to decide whether to refresh
    ``display_name`` from NC: the spec is "first-login auto-seed", not
    "every login overwrites." Without this signal, a user whose NC
    display_name happens to equal their user_id triggers the
    placeholder-detection heuristic on every login.
    """
    existing = get_profile(db_path, user_id)
    if existing is not None:
        return existing, False
    profile = ensure_profile(
        db_path, user_id,
        display_name=display_name, timezone=timezone, seed_from=seed_from,
    )
    return profile, True


def _attr(obj: "object | None", name: str) -> "object | None":
    """Best-effort attribute read; returns None if obj is falsy or attr missing."""
    if obj is None:
        return None
    return getattr(obj, name, None)


def upsert_profile(db_path: Path, profile: UserProfile) -> None:
    """Replace the entire row for ``profile.user_id``.

    Use this for ``istota-admin user ensure`` and one-time TOML migration.
    Web UI writes go through :func:`update_profile` (partial update).
    """
    _insert(db_path, profile, replace=True)


def _same_value(col: str, current: object, value: object) -> bool:
    """Whether writing ``value`` to ``col`` would leave ``current`` as it is.

    The rule `update_profile_with_status` reports ``noop`` by and the managed
    check passes a resubmitted value by, so a save that sends back what is
    stored is never an edit. Each column compares the way ``update_profile``
    would store it.
    """
    if col == "document_languages":
        return list(current or []) == _normalized_profile_value(col, value)
    if col in _LIST_COLUMNS:
        return list(current or []) == list(value or [])
    if col in _DICT_COLUMNS:
        return dict(current or {}) == dict(value or {})
    if col in _BOOL_COLUMNS:
        bool_default = _BOOL_COLUMN_DEFAULTS[col]
        return _coerce_bool(current, bool_default) == _coerce_bool(value, bool_default)
    if col == "default_destination":
        return (current or "talk") == (value or "talk")
    if col == "external_turn_display":
        return (current or "collapsed") == (value or "collapsed")
    if col == "calendar_delivery":
        return (current or "invite") == (value or "invite")
    if col in {"max_foreground_workers", "max_background_workers"}:
        return int(current or 0) == int(value or 0)
    if col in {"quick_notes_folder", "language"}:
        return _normalized_profile_value(col, current) == _normalized_profile_value(col, value)
    return (current or "") == (value or "")


def update_profile_with_status(
    db_path: Path,
    user_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    **fields: object,
) -> "tuple[UserProfile, str]":
    """Idempotent partial update. Returns ``(profile, state)``.

    ``state`` is one of ``"created"``, ``"updated"``, ``"noop"`` — same
    contract as ``user_briefings.ensure_briefing``,
    ``db.upsert_user_resource``, and ``secrets_store.upsert_secret``.

    Behavior:
    - If no row exists: insert via :func:`ensure_profile` (seeded from
      ``display_name`` / ``timezone`` in ``fields`` when present), then
      apply remaining ``fields`` via :func:`update_profile`. State is
      ``"created"``.
    - If row exists and every field in ``fields`` already matches: no
      write. State is ``"noop"``.
    - Otherwise: apply via :func:`update_profile`. State is ``"updated"``.

    Pass ``conn`` to run the read, the insert and the update inside the
    caller's transaction, uncommitted; `istota user ensure` writes the managed
    set beside the profile that way.
    """
    existing = get_profile(db_path, user_id, conn=conn)
    if existing is None:
        seed_display = fields.get("display_name")
        seed_tz = fields.get("timezone")
        ensure_profile(
            db_path, user_id,
            display_name=seed_display if isinstance(seed_display, str) else "",
            timezone=seed_tz if isinstance(seed_tz, str) else "",
            conn=conn,
        )
        profile = update_profile(db_path, user_id, conn=conn, **fields)
        return profile, "created"

    if not fields:
        return existing, "noop"

    same = all(
        col in _PROFILE_COLUMNS and _same_value(col, getattr(existing, col), value)
        for col, value in fields.items()
    )
    if same:
        return existing, "noop"

    profile = update_profile(db_path, user_id, conn=conn, **fields)
    return profile, "updated"


def update_profile(
    db_path: Path,
    user_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    **fields: object,
) -> UserProfile:
    """Partial update — only specified columns change. Returns the new profile.

    Raises ValueError if the user has no row yet (caller should ensure first)
    or if an unknown field is passed (defends against schema drift).

    Pass ``conn`` to write inside the caller's transaction; nothing is
    committed here then, and the returned profile is read on that connection.
    """
    if not fields:
        existing = get_profile(db_path, user_id, conn=conn)
        if existing is None:
            raise ValueError(f"no user_profile row for {user_id!r}")
        return existing

    unknown = set(fields) - set(_PROFILE_COLUMNS)
    if unknown:
        raise ValueError(f"unknown profile field(s): {sorted(unknown)}")
    if "calendar_delivery" in fields and fields["calendar_delivery"] not in CALENDAR_DELIVERY_VALUES:
        raise ValueError("calendar_delivery must be invite or feed")

    sets: list[str] = []
    params: list[object] = []
    for col, value in fields.items():
        value = _normalized_profile_value(col, value)
        if col in _LIST_COLUMNS or col in _DICT_COLUMNS:
            value = json.dumps(value)
        elif col in _BOOL_COLUMNS:
            value = int(value)
        sets.append(f"{col} = ?")
        params.append(value)

    sets.append("updated_at = datetime('now')")
    params.append(user_id)
    sql = f"UPDATE user_profiles SET {', '.join(sets)} WHERE user_id = ?"

    def _apply(target: sqlite3.Connection) -> None:
        try:
            cur = target.execute(sql, params)
        except sqlite3.IntegrityError as exc:
            _raise_phone_conflict(exc)
        if cur.rowcount == 0:
            raise ValueError(f"no user_profile row for {user_id!r}")
        if fields.get("answers_to"):
            from .notifications.keepers import alert_without_keepers  # noqa: PLC0415
            alert_without_keepers(target, None, person=user_id)

    if conn is not None:
        _apply(conn)
    else:
        with _connect(db_path) as own:
            _apply(own)

    updated = get_profile(db_path, user_id, conn=conn)
    assert updated is not None  # row was just updated
    return updated


# --- Provisioning ownership: managed fields --------------------------------
#
# A field `istota user ensure --managed` asserted is re-written on every deploy,
# so the web refuses to edit it rather than let an edit be reverted silently.
# Shared provisioning is the only writer of `user_profile_managed_fields`.

# Not a profile column: the WhatsApp number lives on `whatsapp_user_bindings`.
WHATSAPP_NUMBER_FIELD = "whatsapp_number"
MANAGEABLE_FIELDS = frozenset({*_PROFILE_COLUMNS, WHATSAPP_NUMBER_FIELD})


def managed_fields(conn: sqlite3.Connection, user_id: str) -> set[str]:
    """The fields provisioning asserts for ``user_id``; empty before the migration."""
    rows = _rows_or_none(
        conn,
        "SELECT field FROM user_profile_managed_fields WHERE user_id = ?",
        (user_id,),
    )
    return {row[0] for row in rows or []}


def set_managed_fields(
    conn: sqlite3.Connection, user_id: str, fields: "Iterable[str]",
) -> bool:
    """Replace ``user_id``'s managed set with ``fields``. True when it changed.

    Writes on ``conn`` and commits nothing. An empty set on a database without
    the table is a no-op rather than an error: there is nothing to release.
    """
    wanted = set(fields)
    unknown = wanted - MANAGEABLE_FIELDS
    if unknown:
        raise ValueError(f"unknown managed field(s): {sorted(unknown)}")
    if not wanted and _rows_or_none(
        conn, "SELECT 1 FROM user_profile_managed_fields LIMIT 1",
    ) is None:
        return False
    if managed_fields(conn, user_id) == wanted:
        return False
    conn.execute(
        "DELETE FROM user_profile_managed_fields WHERE user_id = ?", (user_id,),
    )
    conn.executemany(
        "INSERT INTO user_profile_managed_fields (user_id, field) VALUES (?, ?)",
        [(user_id, field) for field in sorted(wanted)],
    )
    return True


def refused_managed_fields(
    conn: sqlite3.Connection, user_id: str, updates: "dict[str, object]",
) -> list[str]:
    """The managed fields in ``updates`` whose value differs from the stored one.

    The check both web writers run before writing, inside their transaction.
    A managed field resubmitted unchanged is not an edit and passes, by the
    rule `_same_value` states, because the settings page and the admin modal
    send back whatever they loaded and an unrelated save must not be refused.
    ``updates`` holds coerced values; ``whatsapp_number`` is compared with the
    binding's bootstrap number.
    """
    managed = managed_fields(conn, user_id)
    if not managed:
        return []
    stored = get_profile(Path(), user_id, conn=conn) or UserProfile(user_id=user_id)
    refused: list[str] = []
    for name, value in updates.items():
        if name not in managed:
            continue
        if name == WHATSAPP_NUMBER_FIELD:
            rows = _rows_or_none(
                conn,
                "SELECT bootstrap_phone_number FROM whatsapp_user_bindings "
                "WHERE user_id = ?",
                (user_id,),
            )
            current = (rows[0][0] if rows else "") or ""
            if (value or "") != current:
                refused.append(name)
        elif name in _PROFILE_COLUMNS:
            if not _same_value(name, getattr(stored, name), value):
                refused.append(name)
    return sorted(refused)


def delete_profile(db_path: Path, user_id: str, *, archive=None) -> bool:
    """Remove a profile row and the user's rows keyed on it. True if a profile row went.

    What is the person's data is moved into the removal archive
    (`maintenance.removal_archive`, ``archive``, or one opened under the state
    root) rather than dropped: the profile row, resources and briefing
    schedules, and their memory (knowledge facts and their audit, the
    curation KV rows, the sleep-cycle state), while the memory search index,
    which is derived from it, is deleted (#1196). `removal_archive.remove_user`
    is the whole removal, files included; this is its database half.

    With it go the avatars, the WhatsApp binding, permissions, Git accounts, egress grants and refusals,
    network access requests, the record of where their tasks sent, every bell row the user holds, device tokens, quick note keys, secret links and
    their queued deliveries, location ingest tokens (with the legacy
    `overland` secret), the Istota calendar's events and feed token, the shared
    sources with their secrets and credentials, every other credential the user
    holds (`credentials.user_removal`: the sign-in identity, the Google and
    Nextcloud OAuth tokens, mail accounts, the `secrets` rows with the vault,
    wallet cards and push devices), the managed-field record, the scheduled
    jobs, the briefing schedules and the resources. The account leaves the
    system groups, every other group (`groups.service`, never refused for a
    last owner) and every room (`rooms.account_removal`). The location
    receiver is signalled to rebuild its token map.

    The avatar delete rides this function's own connection, inside the same
    transaction. A *second* connection opened here would wait out the 30s busy
    timeout on the write lock this one is already holding and then raise — the
    hazard AGENTS.md documents for `notification_store` — which is why
    `avatars.delete_all_user_avatars` takes a connection rather than a path.

    The avatar rows go whether or not a profile row existed: they are keyed on
    the user id, not on the profile, so a user removed twice still leaves none
    behind. The return value stays a statement about the profile row.

    When any row went, the archive's directory exists before the commit, so a
    removal interrupted after it has an archive to continue; an id with no
    rows leaves none (#1372).
    """
    from istota.maintenance import removal_archive  # noqa: PLC0415

    if archive is None:
        archive = removal_archive.open_archive(db_path, user_id)
    with _connect(db_path) as conn:
        # Held from the first read: every row the archive copies is the row
        # this transaction deletes, with nothing written in between.
        conn.execute("BEGIN IMMEDIATE")
        rows_before = conn.total_changes
        avatars.delete_all_user_avatars(conn, user_id)
        # First, so that nothing more arrives for the account, and before the
        # bell rows go: closing one resolves this user's and may tell another.
        removal_archive.close_open_exchanges(conn, user_id)
        # The WhatsApp binding goes with the profile, on this function's own
        # connection for the reason the avatars do. It is a separate table
        # rather than a column only because BSUID and window state are
        # transport runtime data — leaving it behind would keep a deleted
        # user's phone number and BSUID reserved, and would leave a live
        # principal an authenticated inbound event could still resolve to.
        # `sms_phone_number` needs no line here because it is a column on the
        # row this deletes.
        conn.execute(
            "DELETE FROM whatsapp_user_bindings WHERE user_id = ?", (user_id,),
        )
        conn.execute("DELETE FROM egress_grants WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM egress_refused WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM site_rules WHERE user_id = ?", (user_id,))
        from istota.rooms import network_requests  # noqa: PLC0415

        network_requests.delete_for_user(conn, user_id)
        from istota.outbound import store as outbound_store  # noqa: PLC0415

        outbound_store.delete_for_user(conn, user_id)
        # Every bell row, open or closed: an undelivered answer or a private
        # note would otherwise greet a new account under the same id (#1099).
        # Rows other users hold about this one (an admin notice) are theirs.
        conn.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))
        # A device token authenticates as its user with no session, so one
        # left behind would still create notes for a removed account. The
        # quick note idempotency keys name that user's files.
        conn.execute("DELETE FROM device_tokens WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM quick_note_keys WHERE user_id = ?", (user_id,))
        # A secret link is a bearer URL too: a user re-created under this id
        # inside a link's lifetime would otherwise accept a credential from it.
        # Its queued delivery carries the URL and would drain into that account.
        conn.execute("DELETE FROM secret_links WHERE user_id = ?", (user_id,))
        conn.execute(
            "DELETE FROM whatsapp_skill_requests WHERE kind = 'secret_link' AND requester_user_id = ?",
            (user_id,),
        )
        # The same holds for location ingest tokens, per-device and the legacy
        # shared secret, which would otherwise also come back to a user
        # re-created under the same id.
        conn.execute("DELETE FROM location_ingest_tokens WHERE user_id = ?", (user_id,))
        # And the Istota calendar feed's token, a bearer URL with no session
        # behind it, with the events that feed would serve.
        from istota.sharing import events as istota_events  # noqa: PLC0415

        istota_events.delete_for_user(conn, user_id)
        # Shared sources hold bearer secrets: a feed's address, a held OCM
        # secret and an accepted share's `ocm_share_<id>` credential.
        from istota.sharing import sources as shared_sources  # noqa: PLC0415

        shared_sources.delete_for_user(conn, user_id)
        from istota.credentials import store as secrets_store  # noqa: PLC0415

        secrets_store.delete_secret(
            db_path, user_id, "overland", "ingest_token", connection=conn,
        )
        from istota.credentials.user_removal import delete_user_credentials  # noqa: PLC0415

        if conn.execute(
            "SELECT 1 FROM web_auth_identities WHERE user_id = ?", (user_id,),
        ).fetchone() is None:
            # With no identity a session epoch is retired all the same
            # (`auth.retire_sessions_in`): one write that is not the user's row.
            rows_before += 1
        delete_user_credentials(conn, user_id)
        from istota import permissions  # noqa: PLC0415

        removal_archive.note_counts(archive, "permissions", permissions.forget_user(conn, user_id))
        # Deleted and counted, never archived: the archive is plain files.
        from istota.credentials import forge_accounts  # noqa: PLC0415
        from istota.sandbox.developer_scope import Owner  # noqa: PLC0415

        removal_archive.note_counts(
            archive, "forge_accounts", forge_accounts.forget_owner(conn, Owner("user", user_id)),
        )
        # After the credentials, whose KV namespaces are deleted, not archived.
        removal_archive.note_counts(
            archive, "memory", removal_archive.archive_memory(conn, archive, user_id),
        )
        removal_archive.note_counts(
            archive, "records", removal_archive.archive_records(conn, archive, user_id),
        )
        # Before `leave_every_room`: they are found through the binding, and
        # their membership would otherwise go first.
        room_refs, busy_rooms, room_pids = removal_archive.archive_private_rooms(
            conn, archive, user_id,
        )
        web_refs, web_busy, web_pids = removal_archive.archive_own_web_rooms(
            conn, archive, user_id,
        )
        room_refs += web_refs
        busy_rooms += web_busy
        room_pids += web_pids
        earlier = removal_archive.recorded(archive)
        if room_refs:
            refs = sorted(set(earlier.get("private_room_refs") or []) | set(room_refs))
            removal_archive.note(archive, "private_room_refs", refs)
        if busy_rooms or earlier.get("private_rooms_busy"):
            removal_archive.note(archive, "private_rooms_busy", busy_rooms)
        removal_archive.note_counts(
            archive, "kept_switches",
            removal_archive.archive_kept_switches(conn, archive, user_id),
        )
        # Assignments first: abandoning one cancels the task parked on a held
        # activation, and its wake tasks are the user's, stopped next.
        assignments = removal_archive.archive_assignments(conn, archive, user_id)
        tasks, busy_tasks, task_pids = removal_archive.archive_tasks(conn, archive, user_id)
        removal_archive.note_counts(archive, "work", {"assignments": assignments, "tasks": tasks})
        if busy_tasks or removal_archive.recorded(archive).get("tasks_busy"):
            removal_archive.note(archive, "tasks_busy", busy_tasks)
        # A re-created user starts unlocked: the next `--managed` converge
        # records what it asserts again.
        set_managed_fields(conn, user_id, ())
        # Left behind, a removed user's jobs kept firing (#1016).
        from istota import db  # noqa: PLC0415

        for job in conn.execute(
            "SELECT id FROM scheduled_jobs WHERE user_id = ?", (user_id,),
        ).fetchall():
            db.delete_scheduled_job(conn, job[0])
        # Each of these overlays adds a user for any row of theirs at load, so
        # one left behind brings the removed user back at the next restart.
        for table in ("briefing_configs", "user_resources"):
            removal_archive.archive_rows(conn, archive, table, "user_id = ?", (user_id,))
        removed = removal_archive.archive_rows(
            conn, archive, "user_profiles", "user_id = ?", (user_id,),
        ) > 0
        from .groups.system import sync_account_membership
        sync_account_membership(conn, user_id, enabled=False)
        # After the profile row, so neither admin alert is written to the
        # account being removed (#1250), and before its memberships end.
        from .notifications.keepers import alert_without_keepers, forget_person  # noqa: PLC0415
        alert_without_keepers(conn, None, person=user_id)
        forget_person(conn, user_id)
        from .groups.service import end_memberships_of_removed_account  # noqa: PLC0415
        from .rooms.account_removal import leave_every_room  # noqa: PLC0415

        stopped = end_memberships_of_removed_account(conn, user_id)
        leave_every_room(conn, user_id)
        if conn.total_changes > rows_before:
            removal_archive.ensure(archive)
    from istota.groups.rooms import signal_stopped_tasks  # noqa: PLC0415
    from istota.location import ingest_signal  # noqa: PLC0415

    signal_stopped_tasks(stopped + room_pids + task_pids)
    # After the commit, so the receiver's rebuild cannot read the rows back.
    ingest_signal.signal_reload(db_path)
    return removed


def _insert(db_path: Path, profile: UserProfile, *, replace: bool = False) -> None:
    """Insert (replace=False) or upsert (replace=True) a profile row.

    ``created_at`` survives an upsert because we use ON CONFLICT instead of
    INSERT OR REPLACE. ``updated_at`` is always set to ``datetime('now')``.
    """
    with _connect(db_path) as conn:
        insert_profile(conn, profile, replace=replace)


def reject_user_id_case_collision(conn: sqlite3.Connection, user_id: str) -> None:
    # Hold the write lock across the check and insert, including first login.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    _check_user_id_case_collision(conn, user_id)


def _check_user_id_case_collision(conn: sqlite3.Connection, user_id: str) -> None:
    from .lib.user_ids import user_id_index

    rows = conn.execute("SELECT user_id FROM user_profiles UNION SELECT user_id FROM web_auth_identities")
    user_id_index([*(row["user_id"] for row in rows), user_id])


def insert_profile(conn: sqlite3.Connection, profile: UserProfile, *, replace: bool = False) -> None:
    """Write a profile inside the caller's transaction, preserving existing rows."""
    reject_user_id_case_collision(conn, profile.user_id)
    profile.sms_phone_number = normalize_sms_phone_number(
        profile.sms_phone_number, allow_empty=True,
    )
    insert_cols = ("user_id", *_PROFILE_COLUMNS)
    placeholders = ", ".join(["?"] * len(insert_cols))
    values = (
        profile.user_id,
        profile.display_name,
        profile.full_name or "",
        json.dumps(list(profile.email_addresses)),
        profile.sms_phone_number,
        profile.timezone,
        profile.log_channel,
        profile.alerts_channel,
        int(profile.max_foreground_workers or 0),
        int(profile.max_background_workers or 0),
        json.dumps(list(profile.disabled_skills)),
        json.dumps(list(profile.trusted_email_senders)),
        json.dumps(list(profile.quiet_email_senders)),
        json.dumps(list(profile.disabled_modules)),
        json.dumps(dict(profile.routing)),
        profile.default_destination or "talk",
        profile.default_room or "",
        profile.outbound_approval or "",
        profile.answer_unknown_senders or "",
        profile.correspondent_user_md or "",
        profile.mail_model or "",
        profile.external_turn_display or "collapsed",
        profile.relay_delivery or "",
        profile.calendar_delivery or "invite",
        _normalized_profile_value("language", profile.language),
        json.dumps(_normalized_profile_value("document_languages", profile.document_languages)),
        1 if profile.default_briefings else 0,
        1 if profile.briefing_email_html else 0,
        1 if profile.timezone_follow_location else 0,
        1 if profile.show_nav_unread_badges else 0,
        1 if profile.chat_read_on_view else 0,
        profile.push_chat_alerts or "alerts",
        1 if profile.push_preview else 0,
        json.dumps(_normalized_profile_value("push_inbox_categories", profile.push_inbox_categories)),
        json.dumps(dict(profile.google_scopes)),
        _normalized_profile_value("quick_notes_folder", profile.quick_notes_folder),
        json.dumps(_normalized_profile_value("correspondent_scopes", profile.correspondent_scopes)),
        json.dumps(_normalized_profile_value("weak_turn_scopes", profile.weak_turn_scopes)),
        _normalized_profile_value("answers_to", profile.answers_to),
        _normalized_profile_value("answers_to_room", profile.answers_to_room),
        1 if profile.send_from_own_address else 0,
    )
    cols_sql = ", ".join(insert_cols)
    if replace:
        update_clauses = ",\n                ".join(
            f"{c} = excluded.{c}" for c in _PROFILE_COLUMNS
        )
        sql = f"""
            INSERT INTO user_profiles ({cols_sql}, updated_at)
            VALUES ({placeholders}, datetime('now'))
            ON CONFLICT(user_id) DO UPDATE SET
                {update_clauses},
                updated_at = datetime('now')
        """
    else:
        sql = f"""
            INSERT INTO user_profiles ({cols_sql}, updated_at)
            VALUES ({placeholders}, datetime('now'))
            ON CONFLICT(user_id) DO NOTHING
        """

    try:
        conn.execute(sql, values)
    except sqlite3.IntegrityError as exc:
        _raise_phone_conflict(exc)
    from .groups.system import sync_account_membership
    sync_account_membership(conn, profile.user_id)


# --- Migration: TOML → DB --------------------------------------------------
#
# One-time import on every scheduler startup. Walks the loaded TOML
# UserConfig values; copies profile fields into the user_profiles table —
# but only for users that don't already have a row. Idempotent across
# restarts; safe to call before any TOML files exist.

def import_from_user_configs(
    db_path: Path,
    user_configs: dict[str, "object"],
) -> int:
    """Seed user_profiles rows from loaded TOML user configs.

    Skips users that already have a DB row (DB wins, never overwritten).
    Returns the number of rows written. Logs each new row at INFO level so
    operators can tell when migration runs vs. no-op restarts.
    """
    written = 0
    for user_id, user_config in user_configs.items():
        existing = get_profile(db_path, user_id)
        if existing is not None:
            continue

        profile = UserProfile(
            user_id=user_id,
            display_name=getattr(user_config, "display_name", "") or user_id,
            full_name=str(getattr(user_config, "full_name", "") or ""),
            email_addresses=list(getattr(user_config, "email_addresses", []) or []),
            sms_phone_number=str(getattr(user_config, "sms_phone_number", "") or ""),
            timezone=getattr(user_config, "timezone", "") or "",
            log_channel=getattr(user_config, "log_channel", "") or "",
            alerts_channel=getattr(user_config, "alerts_channel", "") or "",
            max_foreground_workers=int(getattr(user_config, "max_foreground_workers", 0) or 0),
            max_background_workers=int(getattr(user_config, "max_background_workers", 0) or 0),
            disabled_skills=list(getattr(user_config, "disabled_skills", []) or []),
            trusted_email_senders=list(getattr(user_config, "trusted_email_senders", []) or []),
            quiet_email_senders=list(getattr(user_config, "quiet_email_senders", []) or []),
            disabled_modules=list(getattr(user_config, "disabled_modules", []) or []),
            correspondent_scopes=list(getattr(user_config, "correspondent_scopes", []) or []),
            answers_to=str(getattr(user_config, "answers_to", "") or ""),
            answers_to_room=str(getattr(user_config, "answers_to_room", "") or ""),
            send_from_own_address=_coerce_bool(
                getattr(user_config, "send_from_own_address", False), False,
            ),
            routing=dict(getattr(user_config, "routing", {}) or {}),
            default_destination=getattr(user_config, "default_destination", "") or "talk",
            outbound_approval=str(getattr(user_config, "outbound_approval", "") or ""),
            answer_unknown_senders=str(getattr(user_config, "answer_unknown_senders", "") or ""),
            correspondent_user_md=str(getattr(user_config, "correspondent_user_md", "") or ""),
            mail_model=str(getattr(user_config, "mail_model", "") or ""),
            push_chat_alerts=getattr(user_config, "push_chat_alerts", "alerts"),
            push_preview=_coerce_bool(getattr(user_config, "push_preview", True), True),
            push_inbox_categories=dict(getattr(user_config, "push_inbox_categories", {})),
            external_turn_display=(
                getattr(user_config, "external_turn_display", "") or "collapsed"
            ),
            default_briefings=_coerce_bool(getattr(user_config, "default_briefings", True), True),
            briefing_email_html=_coerce_bool(
                getattr(user_config, "briefing_email_html", True), True,
            ),
            timezone_follow_location=_coerce_bool(
                getattr(user_config, "timezone_follow_location", False), False,
            ),
            show_nav_unread_badges=_coerce_bool(
                getattr(user_config, "show_nav_unread_badges", False), False,
            ),
            chat_read_on_view=_coerce_bool(
                getattr(user_config, "chat_read_on_view", True), True,
            ),
        )
        try:
            _insert(db_path, profile, replace=False)
            written += 1
            logger.info("user_profile imported from TOML user=%s", user_id)
        except Exception as e:
            logger.warning("user_profile import failed user=%s: %s", user_id, e)

    if written:
        logger.info("user_profiles migration: wrote %d new row(s) from TOML", written)
    return written


def seed_nextcloud_addresses(
    db_path: Path,
    user_configs: dict[str, "object"],
    reported: dict[str, str],
) -> dict[str, str]:
    """Store each new user's Nextcloud address; ``{user_id: address}`` stored.

    ``reported`` has the address of each account Nextcloud answered for, ``""``
    for one without. A user missing from it who has no address here either may
    be the owner of any of them, so nothing is stored for anyone then. A user is new
    while they have no row, and this makes the row for all who have none. One
    who has a row keeps its list: an empty list there is one the user emptied
    (`merge_into_user_config`), so an address they removed stays removed.

    An address another user holds, or that two accounts report, goes to nobody,
    with a warning. Both are read before anything is written, so the order of
    the users decides nothing.
    """
    from istota.db import database_present  # noqa: PLC0415
    from istota.webui.auth import normalize_email  # noqa: PLC0415

    if not database_present(db_path):
        return {}
    new = [user_id for user_id in user_configs if get_profile(db_path, user_id) is None]
    if not new:
        return {}
    # First, so that the addresses in config.toml are rows the check reads.
    import_from_user_configs(db_path, user_configs)

    claims: dict[str, set[str]] = {}
    for user_id, user_config in user_configs.items():
        for address in (*(_attr(user_config, "email_addresses") or ()), reported.get(user_id)):
            if address:
                claims.setdefault(normalize_email(address), set()).add(user_id)

    no_answer_for: list[str] = []
    stored: dict[str, str] = {}
    warned: set[tuple[str, ...]] = set()
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        known = set().union(*email_address_holders(conn).values())
        unanswered = sorted(set(user_configs) - set(reported) - known)
        for user_id in new:
            address = (reported.get(user_id) or "").strip()
            profile = get_profile(db_path, user_id, conn=conn)
            if not address or profile is None or profile.email_addresses:
                continue
            others = claims[normalize_email(address)] - {user_id}
            others |= set(find_identity_conflicts(
                conn, user_id, email_addresses=[address],
            ).values())
            if not others and unanswered:
                no_answer_for.append(user_id)
                continue
            if not others:
                update_profile(db_path, user_id, conn=conn, email_addresses=[address])
                stored[user_id] = address
                continue
            users = tuple(sorted({user_id, *others}))
            if users not in warned:
                warned.add(users)
                logger.warning(
                    "The Nextcloud accounts of users %s have an address in common, "
                    "or one has an address that is another user's. It was not "
                    "added for anyone; add it in the settings of the user it "
                    "belongs to", ", ".join(users),
                )
    if no_answer_for:
        logger.warning(
            "Nextcloud gave no answer about users %s, so it is not known whose the "
            "addresses of the accounts of %s are. They were not added; add them "
            "in those users' settings",
            ", ".join(unanswered), ", ".join(no_answer_for),
        )
    return stored


def merge_into_user_config(profile: UserProfile, user_config: "object") -> "object":
    """Apply DB profile fields onto a TOML-loaded ``UserConfig`` in place.

    The DB row, when it exists, is authoritative for every field it owns.
    Briefings and resources stay TOML-only.

    Why this rule rather than "DB wins only when non-empty":
    A user clearing their email addresses via the web UI must not have the
    TOML resurrect them on the next config reload. Because ``ensure_profile``
    seeds list fields from the full TOML ``UserConfig`` at row-creation time
    (see :func:`ensure_profile`), an "empty" list in the DB unambiguously
    means "the user explicitly emptied it" — not "row not yet populated."
    """
    if user_config is None:
        return user_config

    setattr(user_config, "display_name", profile.display_name or getattr(user_config, "display_name", "") or profile.user_id)
    setattr(user_config, "full_name", profile.full_name or "")
    setattr(user_config, "timezone", profile.timezone or "UTC")
    setattr(user_config, "sms_phone_number", profile.sms_phone_number or "")
    setattr(user_config, "default_destination", profile.default_destination or "talk")
    setattr(user_config, "outbound_approval", profile.outbound_approval or "")
    setattr(user_config, "answer_unknown_senders", profile.answer_unknown_senders or "")
    setattr(user_config, "correspondent_user_md", profile.correspondent_user_md or "")
    setattr(user_config, "mail_model", profile.mail_model or "")
    setattr(user_config, "answers_to", profile.answers_to or "")
    setattr(user_config, "answers_to_room", profile.answers_to_room or "")
    setattr(user_config, "send_from_own_address", bool(profile.send_from_own_address))
    setattr(
        user_config, "external_turn_display",
        profile.external_turn_display or "collapsed",
    )
    setattr(user_config, "default_briefings", bool(profile.default_briefings))
    setattr(user_config, "briefing_email_html", bool(profile.briefing_email_html))
    setattr(user_config, "show_nav_unread_badges", bool(profile.show_nav_unread_badges))
    setattr(user_config, "chat_read_on_view", bool(profile.chat_read_on_view))
    setattr(user_config, "push_chat_alerts", profile.push_chat_alerts)
    setattr(user_config, "push_preview", bool(profile.push_preview))
    setattr(user_config, "push_inbox_categories", dict(profile.push_inbox_categories))
    setattr(
        user_config, "timezone_follow_location",
        bool(profile.timezone_follow_location),
    )
    for attr in (
        "log_channel", "alerts_channel",
        "max_foreground_workers", "max_background_workers",
    ):
        setattr(user_config, attr, getattr(profile, attr))

    # List fields: DB row owns them once it exists. The auto-seed path
    # carries TOML lists into the row, so an empty DB list is a deliberate
    # "user cleared this" signal.
    for attr in (
        "email_addresses", "disabled_skills",
        "trusted_email_senders", "quiet_email_senders", "disabled_modules",
    ):
        setattr(user_config, attr, list(getattr(profile, attr) or []))

    # TOML is seed-only, so a key added for a user who already has a row does
    # nothing, and here that is a tool the operator thinks they allowed.
    toml_scopes = list(getattr(user_config, "correspondent_scopes", None) or [])
    if toml_scopes and toml_scopes != list(profile.correspondent_scopes or []):
        logger.warning(
            "[users.%s] correspondent_scopes is ignored, the saved profile wins; "
            "change it with `istota user ensure --name %s --correspondent-scope NAME`",
            profile.user_id, profile.user_id,
        )
    setattr(user_config, "correspondent_scopes", list(profile.correspondent_scopes or []))

    # routing is a dict but follows the same "DB owns it once the row exists"
    # rule as the list fields.
    setattr(user_config, "routing", dict(profile.routing or {}))

    return user_config


# --- Shared user provisioning ----------------------------------------------

def whatsapp_binding_state(binding) -> tuple | None:
    """Everything on a binding but `updated_at`, for a before/after compare.

    `user ensure` prints `STATE: created|updated|noop` and
    `ansible/tasks/main.yml` keys `changed_when` off that one line, so
    the verdict has to cover every table the command writes. The binding is
    not on `user_profiles`, so `update_profile_with_status` cannot see it and
    a WhatsApp-only enrollment reported `noop` — which suppresses the
    scheduler and web restart handlers and leaves both processes on a config
    snapshot taken before the user existed on the surface.

    A compare rather than a return value from the three writers, because
    `set_whatsapp_binding` rewrites the row unconditionally: it cannot tell
    the operator asking for what is already there from a real change, and a
    deploy that re-asserts inventory does the former on every run.
    `updated_at` is excluded for the same reason — it moves on every write.
    """
    if binding is None:
        return None
    return (
        binding.bootstrap_phone_number,
        binding.bsuid,
        binding.jid,
        binding.lid,
        binding.provider,
        binding.send_id,
        binding.username,
        binding.opted_out_at,
        binding.last_user_message_at,
        binding.enrolled_at,
        binding.last_seen_at,
        binding.identity_key,
        binding.held_at,
        binding.hold_reason,
        binding.hold_id,
        binding.hold_lid,
        binding.hold_key,
        binding.hold_bsuid,
        binding.hold_replied_at,
        binding.number_confirmed_at,
    )


class ProvisioningRefused(Exception):
    """A `user ensure` refusal raised inside its transaction, so it rolls back.

    ``field`` is the profile column refused, where the check named one."""

    def __init__(self, lines: list[str], *, field: str | None = None):
        super().__init__("; ".join(lines))
        self.lines = lines
        self.field = field


def _whatsapp_binding_on(conn, user_id: str):
    """The binding on `conn`, or None, including on a database without the table.

    `_whatsapp_binding_for_display`'s tolerance, on the caller's connection.
    """
    from . import db

    try:
        return db.get_whatsapp_binding(conn, user_id)
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None


def _seed_only_empty(updates: dict, whatsapp_op, existing, binding):
    """`--seed` on an existing row: keep only writes into an empty identity.

    Returns ``(updates, whatsapp_op, kept)``, ``kept`` naming what was left
    as stored. The SMS number is written only while the stored one is empty and
    the WhatsApp binding only while it is unbound (no number, BSUID or JID);
    every other field belongs to the web UI once the row exists. A clear or an
    identity reset is never a seed.
    """
    kept: list[str] = []
    seeded: dict = {}
    for field_name, value in updates.items():
        if field_name == "sms_phone_number" and not existing.sms_phone_number:
            seeded[field_name] = value
        else:
            kept.append(field_name)
    unbound = binding is None or not (
        binding.bootstrap_phone_number or binding.bsuid or binding.jid
    )
    if whatsapp_op is not None and not (whatsapp_op == "set" and unbound):
        kept.append(WHATSAPP_NUMBER_FIELD)
        whatsapp_op = None
    return seeded, whatsapp_op, kept



def _normalized_profile_value(col: str, value: object) -> object:
    """The value stored by a profile update, before SQLite/JSON encoding."""
    if col == "sms_phone_number":
        return normalize_sms_phone_number(value, allow_empty=True)
    if col == "full_name":
        # Goes into a mail header, which takes no line break.
        return " ".join(str(value or "").split())
    if col == "correspondent_scopes":
        return validate_correspondent_scopes(value)
    if col == "weak_turn_scopes":
        return validate_weak_turn_scopes(value)
    if col == "document_languages":
        # Shape only, as for `language`: what is installed can change, and the
        # web PUT is the writer that checks it.
        from istota.i18n.document_languages import canonical_list
        return canonical_list(value)
    if col in _LIST_COLUMNS:
        return list(value or [])
    if col == "push_inbox_categories":
        from istota.push.preferences import validate_inbox_categories
        return validate_inbox_categories(value)
    if col in _DICT_COLUMNS:
        return dict(value or {})
    if col in _BOOL_COLUMNS:
        return _coerce_bool(value, _BOOL_COLUMN_DEFAULTS[col])
    if col in {"max_foreground_workers", "max_background_workers"}:
        return int(value or 0)
    if col == "default_destination":
        return str(value) if value else "talk"
    if col == "external_turn_display":
        return str(value) if value else "collapsed"
    if col in ("answers_to", "answers_to_room"):
        return str(value or "").strip()
    if col == "language":
        # Shape only: whether the operator lists the tag is the web PUT's check,
        # and a tag no longer listed reads as English rather than being refused.
        from istota.i18n.languages import normalize
        return normalize(value)
    if col == "quick_notes_folder":
        # Stored without empty parts; '' clears to NULL. Callers that take the
        # value from a user validate it first, against the workspace.
        return "/".join(part for part in str(value or "").split("/") if part) or None
    return str(value or "")


def validate_provisioning_fields(
    conn: sqlite3.Connection, user_id: str, updates: dict[str, object],
) -> dict[str, object]:
    """Validate ensure's column-style fields without changing stored state.

    CLI syntax stays in the CLI. This preserves its operator-level rules;
    settings-plan adapters can impose their stricter schema and reach rules.
    """
    from . import db
    from .mail.correspondence import SETTING_VALUES
    from .mail.outbound_policy import VALID_POLICIES
    from .modules import MODULE_NAMES
    from .transport import parse_output_target

    if "default_briefings" in updates:
        raise ValueError("default_briefings is migration input only; use All users delivery preferences")
    unknown = set(updates) - set(SELF_EDITABLE_FIELDS) - set(ADMIN_EDITABLE_FIELDS)
    if unknown:
        raise ValueError(f"unknown profile field(s): {sorted(unknown)}")
    fields = {name: _normalized_profile_value(name, value) for name, value in updates.items()}
    if "disabled_modules" in fields:
        unknown_modules = [name for name in fields["disabled_modules"] if name not in MODULE_NAMES]
        if unknown_modules:
            raise ValueError(
                f"unknown module name(s): {', '.join(unknown_modules)} "
                f"(known: {', '.join(sorted(MODULE_NAMES))})"
            )
    if "default_destination" in fields and not parse_output_target(fields["default_destination"]):
        raise ValueError(f"invalid default destination descriptor: {fields['default_destination']!r}")
    if "default_room" in fields:
        room = fields["default_room"].strip()
        if room and db.get_room(conn, room) is None:
            raise ValueError(f"no room with token {room!r}")
        if room and not db.is_room_member(conn, room, user_id):
            raise ValueError(
                f"{user_id!r} is not a member of room {room!r}; "
                "add them to the room before pinning it"
            )
        fields["default_room"] = room
    if "routing" in fields:
        routing = fields["routing"]
        for purpose, descriptor in routing.items():
            validate_provisioning_route(purpose, descriptor)
        fields["routing"] = {purpose: descriptor for purpose, descriptor in routing.items() if descriptor}
    if "outbound_approval" in fields and fields["outbound_approval"] not in ("", *VALID_POLICIES):
        raise ValueError(
            f"--outbound-approval must be one of {', '.join(VALID_POLICIES)}, "
            f"or '' to follow the install default; got {fields['outbound_approval']!r}"
        )
    for name in ("answer_unknown_senders", "correspondent_user_md"):
        if name in fields and fields[name] not in SETTING_VALUES:
            raise ValueError(
                f"{name} must be on or off, or '' to follow the default; "
                f"got {fields[name]!r}"
            )
    if "mail_model" in fields:
        # Shape only, so that a snapshot restores on an install whose models differ.
        fields["mail_model"] = str(fields["mail_model"] or "").strip()
        if len(fields["mail_model"]) > 200 or not fields["mail_model"].isprintable():
            raise ValueError("mail_model must be one model name, such as `fast` or `fast:low`")
    if "calendar_delivery" in updates and updates["calendar_delivery"] not in CALENDAR_DELIVERY_VALUES:
        raise ValueError("calendar_delivery must be invite or feed")
    if "push_chat_alerts" in updates and updates["push_chat_alerts"] not in PUSH_CHAT_ALERTS_VALUES:
        raise ValueError("push_chat_alerts must be alerts, badge, or off")
    if "external_turn_display" in updates and updates["external_turn_display"] not in EXTERNAL_TURN_DISPLAY_VALUES:
        raise ValueError(
            f"--external-turn-display must be one of {', '.join(EXTERNAL_TURN_DISPLAY_VALUES)}, "
            f"got {updates['external_turn_display']!r}"
        )
    return fields


@dataclass
class UserProvisioningPlan:
    """Validated input and prospective profile; never a stored enrollment."""

    user_id: str
    updates: dict[str, object]
    profile: UserProfile
    mode: str
    asserted: set[str]
    whatsapp_op: str | None
    whatsapp_number: str | None
    whatsapp_bsuid: str | None
    seed_kept: list[str]


@dataclass
class UserProvisioningResult:
    profile: UserProfile
    binding: WhatsAppBinding | None
    state: str
    seed_kept: list[str]


def plan_user_provisioning(
    conn: sqlite3.Connection,
    user_id: str,
    updates: dict[str, object],
    *,
    mode: str = "update",
    whatsapp_op: str | None = None,
    whatsapp_number: str | None = None,
    whatsapp_bsuid: str | None = None,
    config: Config | None = None,
) -> UserProvisioningPlan:
    """Read-only ensure validation, including seed filtering and identity ownership.

    Uses only the supplied connection with sqlite3.Row rows, including a
    read-only SQLite connection.
    Execution calls this again under its write transaction; a plan does not
    grant permission to write a later, potentially changed database state.
    ``config`` is needed only to change `answers_to` or `answers_to_room`, whose
    check asks who is an admin and who is enabled.
    """
    from . import db
    from .config import stored_user_ids, with_stored_users
    from .notifications import keepers

    try:
        if mode not in {"update", "managed", "seed"}:
            raise ValueError("unknown provisioning mode")
        if whatsapp_op not in {None, "set", "clear", "reset"}:
            raise ValueError("unknown WhatsApp provisioning operation")
        _check_user_id_case_collision(conn, user_id)
        fields = validate_provisioning_fields(conn, user_id, updates)
        asserted = set(fields)
        if whatsapp_op == "clear" or whatsapp_number is not None:
            asserted.add(WHATSAPP_NUMBER_FIELD)
        row = conn.execute("SELECT * FROM user_profiles WHERE user_id = ?", (user_id,)).fetchone()
        existing = _row_to_profile(row) if row else None
        before = _whatsapp_binding_on(conn, user_id)
        seed_kept = []
        if mode == "seed" and existing is not None:
            fields, whatsapp_op, seed_kept = _seed_only_empty(fields, whatsapp_op, existing, before)
        if any(name in fields for name in keepers.FIELDS):
            # The account itself is counted too: a config with one user in it
            # and no admins file calls everybody an admin.
            everyone = config and with_stored_users(config, {*stored_user_ids(conn), user_id})
            keepers.validate_update(conn, everyone, user_id, fields, existing)
        number = None
        if whatsapp_op == "set":
            number, bsuid = db.prospective_whatsapp_identity(
                before, bootstrap_phone_number=whatsapp_number, bsuid=whatsapp_bsuid,
            )
            if bsuid:
                holder = db.get_whatsapp_binding_by_bsuid(conn, bsuid)
                if holder is not None and holder.user_id != user_id:
                    raise ValueError("WhatsApp BSUID is already assigned to another user")
        elif whatsapp_op == "reset":
            db.validate_whatsapp_identity_reset(before, user_id)
        moves_number = whatsapp_op == "clear" or (
            before is not None and number and number != before.bootstrap_phone_number
        )
        if moves_number:
            from .transport.whatsapp import holds

            kept_sms = fields.get("sms_phone_number", existing.sms_phone_number if existing else "")
            if holds.sms_left_behind(before, kept_sms):
                raise ValueError(holds.SMS_LEFT_BEHIND)
        conflicts = find_identity_conflicts(
            conn, user_id, email_addresses=fields.get("email_addresses"),
            sms=fields.get("sms_phone_number") or None, whatsapp=number or None,
        )
        if conflicts:
            phones = {fields.get("sms_phone_number"), number} - {None, ""}
            raise ProvisioningRefused([
                "{} is already held by user {!r}".format(
                    mask_phone_number(value) if value in phones else repr(value), holder,
                )
                for value, holder in conflicts.items()
            ])
        profile = replace(existing or _seeded_profile(user_id), **fields)
        return UserProvisioningPlan(
            user_id, fields, profile, mode, asserted, whatsapp_op,
            whatsapp_number, whatsapp_bsuid, seed_kept,
        )
    except ValueError as exc:
        raise ProvisioningRefused([str(exc)], field=getattr(exc, "field", None)) from None


def provision_user(
    db_path: Path,
    user_id: str,
    updates: dict[str, object],
    *,
    mode: str = "update",
    whatsapp_op: str | None = None,
    whatsapp_number: str | None = None,
    whatsapp_bsuid: str | None = None,
    conn: sqlite3.Connection | None = None,
    config: Config | None = None,
) -> UserProvisioningResult:
    """Ensure the profile, enrollment and managed fields in one transaction.

    With ``conn``, the caller must hold a write transaction and owns rollback
    and commit. Otherwise this function opens and owns BEGIN IMMEDIATE.
    """
    from . import db

    if conn is None:
        with db.get_db(db_path) as own:
            own.execute("BEGIN IMMEDIATE")
            return provision_user(
                db_path, user_id, updates, mode=mode, whatsapp_op=whatsapp_op,
                whatsapp_number=whatsapp_number, whatsapp_bsuid=whatsapp_bsuid, conn=own,
                config=config,
            )
    if not conn.in_transaction:
        raise ValueError("provision_user requires a caller-owned write transaction")
    try:
        plan = plan_user_provisioning(
            conn, user_id, updates, mode=mode, whatsapp_op=whatsapp_op,
            whatsapp_number=whatsapp_number, whatsapp_bsuid=whatsapp_bsuid, config=config,
        )
        before = _whatsapp_binding_on(conn, user_id)
        profile, state = update_profile_with_status(db_path, user_id, conn=conn, **plan.updates)
        if plan.whatsapp_op == "clear":
            db.clear_whatsapp_binding(conn, user_id)
        elif plan.whatsapp_op == "reset":
            db.reset_whatsapp_identity(conn, user_id)
        elif plan.whatsapp_op == "set":
            db.set_whatsapp_binding(
                conn, user_id, bootstrap_phone_number=plan.whatsapp_number, bsuid=plan.whatsapp_bsuid,
            )
        if mode == "managed":
            set_managed_fields(conn, user_id, plan.asserted)
        elif mode == "seed":
            set_managed_fields(conn, user_id, ())
        binding = _whatsapp_binding_on(conn, user_id)
    except ValueError as exc:
        raise ProvisioningRefused([str(exc)]) from None
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        raise ProvisioningRefused([
            "a table this command writes is missing from this database. "
            "Run `istota init` to migrate it, then re-run this command. Nothing was written."
        ]) from None
    if plan.whatsapp_op is not None and state == "noop" and whatsapp_binding_state(before) != whatsapp_binding_state(binding):
        state = "updated"
    return UserProvisioningResult(profile, binding, state, plan.seed_kept)


def validate_provisioning_route(purpose: str, descriptor: str) -> None:
    """Validate a supplied route, including a CLI route cleared with '='."""
    from .notifications.delivery import PURPOSES
    from .transport import parse_output_target

    if purpose not in PURPOSES:
        raise ValueError(
            f"unknown route purpose {purpose!r}; expected one of {', '.join(PURPOSES)}"
        )
    # `none` parses to no destinations on purpose: it is the explicit "deliver
    # nowhere" the web delivery page writes, not an unparseable descriptor.
    if descriptor and descriptor.strip().lower() != "none" and not parse_output_target(descriptor):
        raise ValueError(f"invalid route descriptor for {purpose!r}: {descriptor!r}")
