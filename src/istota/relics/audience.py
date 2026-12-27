"""Who a relic's owner may share it with, and what the entries of a share are called.

`store` keeps an audience and takes no config. This is the part that needs one:
who is a member of the install, and by what name. Every function works on the
caller's connection, and a database error raises.
"""

from __future__ import annotations

import sqlite3
from typing import Literal

from istota.db import get_group, is_group_member, list_user_groups
from istota.groups.policy import user_label
from istota.groups.service import is_enabled_user
from istota.relics.store import Reader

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
