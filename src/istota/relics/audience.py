"""Who a relic's owner may share it with, what the entries of a share are called, and whom it reaches.

`store` keeps an audience and takes no config. This is the part that needs one:
who is a member of the install, and by what name. Every function works on the
caller's connection, and a database error raises.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from typing import Literal

from istota.db import get_group, is_group_member, list_user_groups
from istota.groups.policy import user_label
from istota.groups.service import is_enabled_user
from istota.groups.system import ALL_USERS
from istota.relics.store import Reader, Share, lets_in

#: Whether an entry lets anybody in now, and why not.
State = Literal["ok", "archived", "left", "disabled"]


def options(conn: sqlite3.Connection, config, user_id: str) -> list[Reader]:
    """Whom ``user_id`` may share with: the other enabled members, and the live groups they are in.

    Empty for the only member of an install, who still has the group of all users.
    """
    users = [name for name in config.users if name != user_id and is_enabled_user(conn, config, name)]
    if not users:
        return []
    return [Reader("user", name) for name in users] + [
        Reader("group", group_id) for group_id in list_user_groups(conn, user_id)
    ]


def label(conn: sqlite3.Connection, config, reader: Reader) -> str:
    """The name to show for ``reader``: their display name, or the id of one that has none."""
    if reader.kind == "user":
        return user_label(config, reader.name)["display_name"]
    return _group_label(conn, reader.name)


def _group_label(conn: sqlite3.Connection, group_id: str) -> str:
    group = get_group(conn, group_id, include_archived=True)
    return (group["display_name"] if group else "") or group_id


def state(conn: sqlite3.Connection, config, owner: str, reader: Reader) -> State:
    """Whether ``reader`` in a share of ``owner`` lets anybody in: the rule `store.share_for_reader` asks per request."""
    if reader.kind == "user":
        return "ok" if is_enabled_user(conn, config, reader.name) else "disabled"
    return _group_state(conn, owner, reader.name)


def _group_state(conn: sqlite3.Connection, owner: str, group_id: str) -> State:
    if is_group_member(conn, group_id, owner):
        return "ok"
    return "archived" if get_group(conn, group_id) is None else "left"


def people(conn: sqlite3.Connection, config, share: Share) -> set[str]:
    """Everybody a live share opens for now: those who have it in `store.shared_with`."""
    if share.missing or share.user_id not in config.users:
        return set()
    return {user for user in config.users if lets_in(conn, share, user)}


def newly_reached(conn: sqlite3.Connection, config, before: Share | None, share: Share) -> set[str]:
    """The people to tell of ``share``: it opens for them, and ``before``, what it was until now, does not.

    Memberships are as they are now on both sides, so somebody who joined a group
    in between is not told of an old share. Nor is anybody who has it only as one
    of all users.
    """
    named = replace(share, readers=tuple(reader for reader in share.readers if not _is_everybody(conn, reader)))
    return people(conn, config, named) - (people(conn, config, before) if before else set())


def _is_everybody(conn: sqlite3.Connection, reader: Reader) -> bool:
    return reader.kind == "group" and _is_all_users(conn, reader.name)


def _is_all_users(conn: sqlite3.Connection, group_id: str) -> bool:
    group = get_group(conn, group_id)
    return group is not None and group["system_key"] == ALL_USERS
