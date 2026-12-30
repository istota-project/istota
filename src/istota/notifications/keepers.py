"""Who an account answers to, when nobody reads the account itself.

A front desk or a bookings address has no person behind it. Its profile row then
names one user or one group in ``answers_to``, and these people, its keepers,
receive what the account would tell its owner and may answer for it.
``answers_to_room`` is one of that group's own rooms, for notes about mail.

This is the one module that reads the two columns; everything else asks here.
The row is read at the question, as `rooms.scopes.correspondent_scopes` is,
never the ``config.users`` snapshot, so a change applies to the next notice.

An admin account is always a normal one: its bell holds the installation's own
alerts and approvals. So is one whose stored value names nobody. The writers
refuse both (`validate_update`), but a hand-edited row or a later change to the
admins file still arrives here, which is why `keeping_for` tests again.

A database error raises. A caller that authorizes treats it as a refusal, and
one that delivers falls back to the account's own routes.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from istota import db

if TYPE_CHECKING:
    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.user_profiles import UserProfile

logger = logging.getLogger(__name__)

FIELDS = ("answers_to", "answers_to_room")

Holder = tuple[Literal["user", "group"], str]

# The actions in the bell whose route takes a keeper's answer. Everything else
# there acts on the account's own settings, rooms or running tasks.
_ANSWERS = re.compile(
    r"\A/chat/(?:tasks/[0-9]+/(?:confirm|cancel)|drafts/[0-9]+/(?:approve|discard|dismiss))\Z"
)

#: What a keeper's push says after its title. A kept account's notices are about
#: mail from strangers, and a push can land in a room or on a lock screen, so it
#: carries nothing of the row but a title.
PUSH_POINTER = "Open your notifications in Istota to read it."

# The sources that make a row's title out of a mail's sender or subject.
_PUSH_TITLES = {
    "confirmation": "A question is waiting",
    "outbound_draft": "A reply is waiting for approval",
}

_LABEL_CHARS = 80

# Warn once per (account, value): the bell asks on every poll.
_warned: set[tuple[str, str]] = set()


class KeeperRefused(ValueError):
    """A setting no writer may store. ``field`` is the column to mark."""

    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field


@dataclass(frozen=True)
class Keeping:
    account_id: str
    kind: Literal["user", "group"]
    holder_id: str
    members: tuple[str, ...]  # enabled users who receive and may answer; may be empty
    room_token: str | None  # the group's room for notes, while it is usable


def parse_answers_to(value: str) -> Holder | None:
    """``user:<id>`` or ``group:<id>`` as its two halves, else None."""
    kind, _, holder_id = value.partition(":")
    if not holder_id or holder_id != holder_id.strip():
        return None
    if kind == "user":
        return "user", holder_id
    if kind == "group":
        return "group", holder_id
    return None


def _stored(conn: sqlite3.Connection, account_id: str) -> tuple[str, str]:
    row = conn.execute(
        "SELECT answers_to, answers_to_room FROM user_profiles WHERE user_id = ?", (account_id,),
    ).fetchone()
    return (row[0] or "", row[1] or "") if row else ("", "")


def _is_admin(config: Config | None, account_id: str) -> bool:
    if config is not None:
        return config.is_admin(account_id)
    from istota.config import load_admin_users

    return account_id.casefold() in {admin.casefold() for admin in load_admin_users()}


def _holder(
    conn: sqlite3.Connection, config: Config | None, account_id: str,
) -> tuple[Holder | None, str]:
    """Who the account answers to and the stored room, or None for a normal account."""
    answers_to, room = _stored(conn, account_id)
    if not answers_to or _is_admin(config, account_id):
        return None, ""
    holder = parse_answers_to(answers_to)
    if holder is None and (account_id, answers_to) not in _warned:
        _warned.add((account_id, answers_to))
        logger.warning("answers_to for user %s names neither a user nor a group; ignoring it", account_id)
    return holder, room


def _is_keeping_group(conn: sqlite3.Connection, group_id: str) -> bool:
    """A live group with a chosen membership. All users has everybody in it."""
    group = db.get_group(conn, group_id)
    return group is not None and not group["system_key"]


def _is_groups_own_room(conn: sqlite3.Connection, group_id: str, token: str) -> bool:
    """Not a room its group only runs or is linked to: an app lists the people
    there, so they need not be the group's."""
    room = db.get_room(conn, token)
    return (
        room is not None and db.is_group_owned_room(room)
        and room.group_id == group_id and not room.archived
    )


def _keeps(
    conn: sqlite3.Connection, config: Config, account_id: str, holder: Holder, user_id: str,
) -> bool:
    """Whether ``user_id`` is one of the people ``holder`` stands for now."""
    from istota.groups.service import is_enabled_user

    kind, holder_id = holder
    if kind == "user":
        named = user_id == holder_id
    else:
        named = _is_keeping_group(conn, holder_id) and db.is_group_member(conn, holder_id, user_id)
    return (
        named and user_id != account_id
        and is_enabled_user(conn, config, user_id)
        and _holder(conn, config, user_id)[0] is None
    )


def keeping_for(conn: sqlite3.Connection, config: Config, account_id: str) -> Keeping | None:
    """Who reads and answers for ``account_id``, or None for a normal account."""
    from istota.rooms.veto import is_vetoed

    holder, room = _holder(conn, config, account_id)
    if holder is None:
        return None
    kind, holder_id = holder
    candidates = [holder_id] if kind == "user" else db.list_group_members(conn, holder_id)
    members = tuple(m for m in candidates if _keeps(conn, config, account_id, holder, m))
    usable = (
        kind == "group" and room and _is_groups_own_room(conn, holder_id, room)
        and not is_vetoed(conn, room)
    )
    return Keeping(account_id=account_id, kind=kind, holder_id=holder_id,
                   members=members, room_token=room if usable else None)


def is_kept(conn: sqlite3.Connection, config: Config | None, account_id: str) -> bool:
    """Whether nobody reads the account, so that nobody writes as it either:
    `keeping_for` without working out who the keepers are.

    ``config`` None is for a caller that has none (`rooms.scopes`); the admins
    then come from the file the config reads them from.
    """
    return _holder(conn, config, account_id)[0] is not None


def kept_accounts(conn: sqlite3.Connection, config: Config) -> frozenset[str]:
    """Every account `is_kept` answers yes for."""
    rows = conn.execute("SELECT user_id FROM user_profiles WHERE answers_to <> ''").fetchall()
    return frozenset(row[0] for row in rows if is_kept(conn, config, row[0]))


def accounts_kept_by(conn: sqlite3.Connection, config: Config, user_id: str) -> list[str]:
    """The other accounts ``user_id`` may read and answer for now, sorted.

    The bell and the room stream ask on every poll of every tab, so an install
    with no such account pays one read.
    """
    rows = conn.execute(
        "SELECT user_id, answers_to FROM user_profiles WHERE answers_to <> '' ORDER BY user_id",
    ).fetchall()
    if not rows:
        return []
    named = {f"user:{user_id}", *(f"group:{g}" for g in db.list_user_groups(conn, user_id))}
    return [
        row[0] for row in rows
        if row[1] in named and row[0] != user_id and may_answer_for(conn, config, user_id, row[0])
    ]


def account_label(config: Config, account_id: str) -> str:
    """The account's name for a push title or a note, on one line."""
    from istota.confirmations import flatten
    from istota.groups.policy import user_label

    return flatten(user_label(config, account_id)["display_name"])[:_LABEL_CHARS] or account_id


def push_title(source: str, title: str) -> str:
    """What a keeper's push calls a row of ``source``, without its account's name."""
    return _PUSH_TITLES.get(source, title)


def may_answer_for(conn: sqlite3.Connection, config: Config, actor_id: str, account_id: str) -> bool:
    """Whether ``actor_id`` is the account itself or one of its keepers now."""
    if not actor_id or not account_id:
        return False
    if actor_id == account_id:
        return True
    holder, _ = _holder(conn, config, account_id)
    return holder is not None and _keeps(conn, config, account_id, holder, actor_id)


def permits(conn: sqlite3.Connection, config: Config, actor_id: str, account_id: str) -> bool:
    """`may_answer_for` for a route: what cannot be read is a refusal."""
    try:
        return may_answer_for(conn, config, actor_id, account_id)
    except sqlite3.Error as exc:
        logger.warning("answers_to unreadable for account %s (%s); refusing the answer",
                       account_id, type(exc).__name__)
        return False


def record_answer(
    conn: sqlite3.Connection, task_id: int | None, actor_id: str | None, account_id: str,
) -> None:
    """Name in ``task_id``'s log the person who answered for ``account_id``.

    Nothing for the account's own answer, or for a held reply whose task is gone.
    """
    if task_id is None or actor_id in (None, account_id) or db.get_task(conn, task_id) is None:
        return
    db.log_task(conn, task_id, "info", f"Answered by {actor_id} for {account_id}")


def _is_relay_hold(conn: sqlite3.Connection, row: NotificationRow) -> bool:
    """A question bound to a preview that was shown to its owner."""
    if row.object_type != "task":
        return False
    held = conn.execute(
        "SELECT whatsapp_confirmation_request_id FROM tasks WHERE id = ?", (row.object_id,),
    ).fetchone()
    return held is not None and bool(held[0])


def _with_the_whole_text(
    conn: sqlite3.Connection, row: NotificationRow, view: NotificationView, label: str,
) -> NotificationView:
    """``view`` with what its answer approves. The account reads that in its
    room, which a keeper cannot open."""
    from istota.notifications.resolvers import confirmation, outbound_draft

    if row.source == confirmation.SOURCE and view.approval is not None:
        body, approval = confirmation.whole_question(conn, row)
        return replace(view, body=body, approval=approval)
    if row.source == outbound_draft.SOURCE:
        text = outbound_draft.held_text(conn, row, label)
        return replace(view, body=f"{view.body}\n\n{text}") if text else view
    return view


def view_for_keeper(
    conn: sqlite3.Connection, row: NotificationRow, view: NotificationView, label: str,
) -> NotificationView:
    """``view`` as somebody other than the account itself is shown it.

    Only the actions in `_ANSWERS` stay, and none on a relay hold. Links lead
    into the account's own rooms and settings, so they go. A row that loses its
    last action that way says where it can be opened, and can be dismissed.
    One that keeps an answer shows the whole of what is being answered.
    """
    allowed = tuple(
        action for action in view.actions
        if action.method == "POST" and _ANSWERS.match(action.endpoint or "")
    )
    if allowed and _is_relay_hold(conn, row):
        allowed = ()
    if not allowed and (view.actions or view.link):
        return replace(view, actions=(), link=None, dismissible=True,
                       status_note=f"Sign in as {label} to open this.")
    if allowed:
        view = _with_the_whole_text(conn, row, view, label)
    return replace(view, actions=allowed, link=None)


def validate(
    conn: sqlite3.Connection, config: Config, account_id: str, answers_to: str, room: str,
) -> tuple[str, str]:
    """The pair as it is stored, or `KeeperRefused` naming the field.

    ``config.users`` has to hold every user, so a config loaded without the
    database overlays goes through `config.with_stored_users` first.
    """
    answers_to, room = answers_to.strip(), room.strip()
    if not answers_to:
        if room:
            raise KeeperRefused("answers_to_room", "only an account that answers to a group has one; clear it too")
        return "", ""
    holder = parse_answers_to(answers_to)
    if holder is None:
        raise KeeperRefused("answers_to", "must be user:<user id>, group:<group id> or empty")
    if config.is_admin(account_id):
        raise KeeperRefused("answers_to", "an admin account cannot answer to somebody else")
    kind, holder_id = holder
    if kind == "user":
        _check_user(conn, config, account_id, holder_id)
        if room:
            raise KeeperRefused("answers_to_room", "only an account that answers to a group has one")
    else:
        if not _is_keeping_group(conn, holder_id):
            raise KeeperRefused("answers_to", f"no active group {holder_id!r} that an account can answer to")
        if room and not _is_groups_own_room(conn, holder_id, room):
            raise KeeperRefused("answers_to_room", f"{room!r} is not one of the rooms of group {holder_id!r}")
    kept = conn.execute(
        "SELECT user_id FROM user_profiles WHERE answers_to = ? ORDER BY user_id LIMIT 1",
        (f"user:{account_id}",),
    ).fetchone()
    if kept is not None:
        raise KeeperRefused("answers_to", f"{kept[0]!r} answers to this account; change that first")
    return answers_to, room


def _check_user(conn: sqlite3.Connection, config: Config, account_id: str, holder_id: str) -> None:
    from istota.groups.service import is_enabled_user

    if holder_id == account_id:
        raise KeeperRefused("answers_to", "an account cannot answer to itself")
    if not is_enabled_user(conn, config, holder_id):
        raise KeeperRefused("answers_to", f"{holder_id!r} is not an enabled user")
    if _holder(conn, config, holder_id)[0] is not None:
        raise KeeperRefused("answers_to", f"{holder_id!r} answers to somebody else, so nobody would read it")


def validate_update(
    conn: sqlite3.Connection, config: Config | None, account_id: str,
    updates: Mapping[str, object], stored: UserProfile | None,
) -> None:
    """`validate` for a partial profile write, over what the row would hold.

    A pair left as stored passes, so a group archived since does not refuse an
    unrelated save or the next deploy, and nor does taking only the room away.
    """
    if not any(name in updates for name in FIELDS):
        return
    before = tuple(getattr(stored, name, "") or "" for name in FIELDS)
    answers_to, room = (
        str(updates.get(name, held) or "").strip() for name, held in zip(FIELDS, before)
    )
    if (answers_to, room) in (before, (before[0], "")):
        return
    if config is None:
        raise KeeperRefused("answers_to", "cannot be checked without the loaded configuration")
    validate(conn, config, account_id, answers_to, room)
