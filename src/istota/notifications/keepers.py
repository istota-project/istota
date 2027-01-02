"""Who an account answers to, when nobody reads the account itself.

A front desk or a bookings address has no person behind it. Its profile row then
names one user or one group in ``answers_to``, and these people, its keepers,
receive what the account would tell its owner and may answer for it.
``answers_to_room`` is one of that group's own rooms, for notes about mail, and
``send_from_own_address`` has what the bot writes for the account leave from the
account's own address.

This is the one module that reads the three columns; everything else asks here.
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
        self.message = message


@dataclass(frozen=True)
class Keeping:
    account_id: str
    holder_kind: Literal["user", "group"]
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


def _is_enabled(conn: sqlite3.Connection, config: Config | None, user_id: str) -> bool:
    """`is_enabled_user`, or with no config the profile row in place of the
    users it lists: an account being removed is still in every loaded one."""
    from istota.groups.service import is_enabled_user

    if config is not None:
        return is_enabled_user(conn, config, user_id)
    return conn.execute(
        "SELECT 1 FROM user_profiles p WHERE p.user_id = ? AND NOT EXISTS "
        "(SELECT 1 FROM web_auth_identities i WHERE i.user_id = p.user_id AND i.disabled = 1)",
        (user_id,),
    ).fetchone() is not None


def _keeps(
    conn: sqlite3.Connection, config: Config | None, account_id: str, holder: Holder, user_id: str,
) -> bool:
    """Whether ``user_id`` is one of the people ``holder`` stands for now."""
    kind, holder_id = holder
    if kind == "user":
        named = user_id == holder_id
    else:
        named = _is_keeping_group(conn, holder_id) and db.is_group_member(conn, holder_id, user_id)
    return (
        named and user_id != account_id
        and _is_enabled(conn, config, user_id)
        and _holder(conn, config, user_id)[0] is None
    )


def keeping_for(conn: sqlite3.Connection, config: Config | None, account_id: str) -> Keeping | None:
    """Who reads and answers for ``account_id``, or None for a normal account.

    ``config`` None is for a caller that has none, as in `is_kept`.
    """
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
    return Keeping(account_id=account_id, holder_kind=kind, holder_id=holder_id,
                   members=members, room_token=room if usable else None)


def is_kept(conn: sqlite3.Connection, config: Config | None, account_id: str) -> bool:
    """Whether nobody reads the account, so that nobody writes as it either:
    `keeping_for` without working out who the keepers are.

    ``config`` None is for a caller that has none (`rooms.scopes`); the admins
    then come from the file the config reads them from.
    """
    return _holder(conn, config, account_id)[0] is not None


def sends_from_own_address(conn: sqlite3.Connection, config: Config | None, account_id: str) -> bool:
    """Whether an admin had the mail of ``account_id`` leave from its own address.

    Off for an account that somebody reads, whatever is stored: there the address
    means that its user wrote the mail. Whether it has an address to send from is
    `mail.ownership.user_address`'s answer.
    """
    row = conn.execute(
        "SELECT send_from_own_address FROM user_profiles WHERE user_id = ?", (account_id,),
    ).fetchone()
    return bool(row and row[0]) and is_kept(conn, config, account_id)


def own_address_accounts(conn: sqlite3.Connection) -> list[str]:
    """Every account `sends_from_own_address` is stored for, in force or not, sorted."""
    rows = conn.execute("SELECT user_id FROM user_profiles WHERE send_from_own_address <> 0 ORDER BY user_id")
    return [row[0] for row in rows]


def accounts_with_the_setting(conn: sqlite3.Connection) -> list[str]:
    """Every account the setting is stored for, in force or not, sorted."""
    rows = conn.execute("SELECT user_id FROM user_profiles WHERE answers_to <> '' ORDER BY user_id")
    return [row[0] for row in rows]


def kept_accounts(conn: sqlite3.Connection, config: Config) -> frozenset[str]:
    """Every account `is_kept` answers yes for."""
    return frozenset(a for a in accounts_with_the_setting(conn) if is_kept(conn, config, a))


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


def accounts_of_group(conn: sqlite3.Connection, config: Config, group_id: str) -> list[dict]:
    """The accounts that answer to ``group_id``, for its members: a name each and no setting."""
    rows = conn.execute(
        "SELECT user_id FROM user_profiles WHERE answers_to = ? ORDER BY user_id", (f"group:{group_id}",),
    ).fetchall()
    return [
        {"account_id": row[0], "label": account_label(config, row[0])}
        for row in rows if is_kept(conn, config, row[0])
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


def why_nobody(conn: sqlite3.Connection, config: Config | None, keeping: Keeping) -> str:
    """Who ``keeping``, which has no members, names, and why nobody is there."""
    kind, holder_id = keeping.holder_kind, keeping.holder_id
    named = f"{kind} {holder_id}"
    if kind == "group":
        group = db.get_group(conn, holder_id, include_archived=True)
        if group is None:
            return f"{named}, which does not exist"
        if group["archived_at"]:
            return f"{named}, which is archived"
        if group["system_key"]:
            return f"{named}, which everybody is in"
        return f"{named}, which has no member left who could read them"
    if _is_enabled(conn, config, holder_id):
        return f"{named}, who answers to somebody else"
    disabled = conn.execute(
        "SELECT 1 FROM web_auth_identities WHERE user_id = ? AND disabled = 1", (holder_id,),
    ).fetchone()
    return f"{named}, who is disabled" if disabled else f"{named}, who does not exist"


def delegations(conn: sqlite3.Connection, config: Config) -> dict[str, dict]:
    """Each account `is_kept` answers yes for, as the admin list shows it: the
    name of who it answers to, and why nobody is there when nobody is."""
    shown = {}
    for account in accounts_with_the_setting(conn):
        keeping = keeping_for(conn, config, account)
        if keeping is None:
            continue
        if keeping.holder_kind == "user":
            label = account_label(config, keeping.holder_id)
        else:
            group = db.get_group(conn, keeping.holder_id, include_archived=True)
            label = (group and group["display_name"]) or keeping.holder_id
        shown[account] = {
            "label": label,
            "problem": "" if keeping.members else why_nobody(conn, config, keeping),
        }
    return shown


def _affected_by(conn: sqlite3.Connection, person: str, group_id: str) -> list[str]:
    """The accounts that may have lost their last keeper with ``person`` or in
    ``group_id``; every one with the setting when neither is named."""
    rows = conn.execute(
        "SELECT user_id, answers_to FROM user_profiles WHERE answers_to <> '' ORDER BY user_id",
    ).fetchall()
    if not rows or not (person or group_id):
        return [row[0] for row in rows]
    holders = {f"group:{group_id}"} if group_id else set()
    if person:
        holders.add(f"user:{person}")
        # Not `db.list_user_groups`, which leaves out a disabled user's.
        holders.update(f"group:{row[0]}" for row in conn.execute(
            "SELECT group_id FROM group_members WHERE user_id = ? AND ended_at IS NULL", (person,)))
    return [row[0] for row in rows if row[1] in holders or row[0] == person]


def alert_without_keepers(
    conn: sqlite3.Connection, config: Config | None, *, person: str = "", group_id: str = "",
) -> None:
    """Tell the admins of each account that now has nobody to receive its notices.

    ``person`` was disabled, is being removed or answers to somebody else now;
    ``group_id`` lost a member or was archived. Called inside the transaction
    that did it, on its connection, and never a reason to undo it. A person's
    memberships have to be open still, so a removal calls this before it ends
    them, with no config (`_is_enabled`).

    With neither, this is the daily check for what no path sees, such as a
    hand-edited row. It asks on every cleanup pass and writes a row that is new
    or a day old, so a closed one comes back, without a push, while nobody is
    appointed.
    """
    from istota.confirmations import flatten
    from istota.notifications.resolvers import task_alert

    daily = not (person or group_id)
    try:
        lost = []
        for account in _affected_by(conn, person, group_id):
            keeping = keeping_for(conn, config, account)
            if keeping is not None and not keeping.members:
                lost.append((account, why_nobody(conn, config, keeping)))
        if not lost:
            return
        readers = task_alert.named_admins(conn)
        for account, why in lost:
            if not readers and (account, "") not in _warned:
                _warned.add((account, ""))
                logger.warning("nobody receives the notices of account %s, and there is no admin to tell", account)
            profile = conn.execute("SELECT display_name FROM user_profiles WHERE user_id = ?", (account,)).fetchone()
            label = flatten(profile[0] or "")[:_LABEL_CHARS] or account
            key = task_alert.account_needs_keeper_key(account)
            for reader in readers:
                earlier = conn.execute(
                    "SELECT updated_at FROM notifications WHERE user_id = ? AND source = ? AND dedup_key = ?",
                    (reader, task_alert.SOURCE, key),
                ).fetchone() if daily else None
                if earlier is not None and earlier[0] > db.iso_utc_days_ago(1):
                    continue
                task_alert.write(
                    conn, reader, dedup_key=key, title=f"Nobody receives what {label} reports",
                    body=(f"The notices of account {account} go to {why}. Its mail is still answered, but its notes, "
                          "alerts and questions reach nobody until an administrator chooses who it answers to "
                          "under Admin, Users."),
                    push=earlier is None,
                )
    except sqlite3.Error as exc:
        logger.warning("could not check for accounts nobody receives notices of (%s)", type(exc).__name__)


def forget_person(conn: sqlite3.Connection, person: str) -> None:
    """Take a removed user off the accounts that answered to them, so somebody
    given the same id later is not appointed with it.

    The value stays set, since an empty one would make the account an ordinary
    one, and names what no user id can be (`user_scope.is_scopable_user_id`).
    """
    conn.execute("UPDATE user_profiles SET answers_to = ? WHERE answers_to = ?",
                 (f"user:removed/{person}", f"user:{person}"))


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
        view = replace(view, body=body, approval=approval)
    if row.source == confirmation.SOURCE:
        return replace(view, actions=confirmation.naming_the_question(conn, row, view.actions))
    if row.source == outbound_draft.SOURCE:
        return outbound_draft.naming_the_reply(conn, row, view, label)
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
    from istota.notifications.resolvers import task_alert

    named = task_alert.mail_note_title(row) if row.source == task_alert.SOURCE else None
    if named:
        # The title is the note's first line, so the text goes on from there.
        view = replace(view, title=named, body=view.body.partition("\n")[2].strip("\n"))
    allowed = tuple(
        action for action in view.actions
        if action.method == "POST" and _ANSWERS.match(action.endpoint or "")
    )
    if allowed and _is_relay_hold(conn, row):
        allowed = ()
    if not allowed and (view.actions or view.link):
        return replace(view, actions=(), link=None, dismissible=True,
                       status_note=f"Sign in as {label} to open this.")
    view = replace(view, actions=allowed, link=None)
    return _with_the_whole_text(conn, row, view, label) if allowed else view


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


def choices(conn: sqlite3.Connection, config: Config, account_id: str) -> dict:
    """The people and the groups `validate` takes for ``account_id``, each group
    with the rooms that can hold its notes."""
    from istota.groups.policy import user_label

    users = []
    for user_id in sorted(config.users):
        try:
            _check_user(conn, config, account_id, user_id)
        except KeeperRefused:
            continue
        users.append(user_label(config, user_id))
    groups = []
    for group in db.list_groups(conn):
        group_id = group["group_id"]
        if not _is_keeping_group(conn, group_id):
            continue
        rooms = conn.execute(
            "SELECT token, name FROM rooms WHERE group_id = ? ORDER BY name, token", (group_id,),
        ).fetchall()
        groups.append({
            "group_id": group_id, "display_name": group["display_name"] or group_id,
            "rooms": [{"token": room["token"], "name": room["name"] or ""}
                      for room in rooms if _is_groups_own_room(conn, group_id, room["token"])],
        })
    return {"users": users, "groups": groups}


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
