"""What an admin lets a person do beyond a plain account: the `permissions` table.

An admin holds every permission without a row. A row for a group is stored
and gives its members nothing: :func:`may` never asks about groups.

:func:`set_for_user` is the one way to change a person's, from the Users page,
the CLI and a settings plan, because taking one away also stops the tasks that
were started under it.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.permissions")

PERMISSIONS = ("develop",)
HOLDER_KINDS = ("user", "group")


def _known(permission: str) -> str:
    if permission not in PERMISSIONS:
        raise ValueError(f"unknown permission: {permission!r}")
    return permission


def may(
    conn: sqlite3.Connection | None, config: Config, user_id: str, permission: str,
) -> bool:
    """Whether ``user_id`` holds ``permission``. A read that fails is a no.

    With no connection the framework database is opened for the read, unless
    the user is an admin, whose answer needs none.
    """
    from istota import db

    _known(permission)
    if config.is_admin(user_id):
        return True
    if not user_id:
        return False
    try:
        with db.get_db_if_present(config.db_path, conn) as opened:
            return opened is not None and permission in held(opened, "user", user_id)
    except (sqlite3.Error, OSError) as exc:
        logger.warning(
            "permission %s could not be read, taken as not held user=%s error=%s",
            permission, user_id, type(exc).__name__,
        )
        return False


def held(conn: sqlite3.Connection, holder_kind: str, holder_id: str) -> list[str]:
    """The permissions with a row for this holder, in the order of `PERMISSIONS`."""
    rows = conn.execute(
        "SELECT permission FROM permissions WHERE holder_kind = ? AND holder_id = ?",
        (holder_kind, holder_id),
    ).fetchall()
    names = {row[0] for row in rows}
    return [name for name in PERMISSIONS if name in names]


def grant(
    conn: sqlite3.Connection, holder_kind: str, holder_id: str, permission: str, *, by: str,
) -> bool:
    """Record the grant in the caller's transaction. False when it was already there."""
    if not holder_id:
        raise ValueError("a permission needs a holder")
    cursor = conn.execute(
        "INSERT OR IGNORE INTO permissions (holder_kind, holder_id, permission, granted_by) "
        "VALUES (?, ?, ?, ?)",
        (_holder_kind(holder_kind), holder_id, _known(permission), by),
    )
    return cursor.rowcount > 0


def revoke(
    conn: sqlite3.Connection, holder_kind: str, holder_id: str, permission: str,
) -> bool:
    """Delete the row alone. For a person use :func:`set_for_user`, which stops tasks."""
    cursor = conn.execute(
        "DELETE FROM permissions WHERE holder_kind = ? AND holder_id = ? AND permission = ?",
        (_holder_kind(holder_kind), holder_id, _known(permission)),
    )
    return cursor.rowcount > 0


def _holder_kind(kind: str) -> str:
    # `INSERT OR IGNORE` skips a row that fails the CHECK without a word.
    if kind not in HOLDER_KINDS:
        raise ValueError(f"unknown holder kind: {kind!r}")
    return kind


@dataclass(frozen=True)
class Change:
    """What :func:`set_for_user` did."""

    changed: list[str] = field(default_factory=list)
    #: Hand these to `groups.rooms.signal_stopped_tasks` once the caller has committed.
    pids: list[int] = field(default_factory=list)


def set_for_user(
    conn: sqlite3.Connection, config: Config, user_id: str,
    wanted: Mapping[str, bool], *, by: str,
) -> Change:
    """Give or take each named permission, in the caller's transaction.

    Taking one from a user who is no admin stops their unfinished tasks: a
    running one keeps the repository bind and the tokens it started with.
    """
    from istota.groups import rooms as group_rooms

    changed = []
    lost = False
    for permission, on in wanted.items():
        if on:
            if grant(conn, "user", user_id, permission, by=by):
                changed.append(permission)
        elif revoke(conn, "user", user_id, permission):
            changed.append(permission)
            lost = True
    pids = group_rooms.stop_user_tasks(conn, user_id) if lost and not config.is_admin(user_id) else []
    if changed:
        logger.info("permissions_changed user=%s by=%s changed=%s stopped=%d",
                    user_id, by, ",".join(changed), len(pids))
    return Change(changed, pids)


def forget_user(conn: sqlite3.Connection, user_id: str) -> dict[str, int]:
    """Delete a removed account's rows. Returns name to count, for the removal manifest."""
    where = "WHERE holder_kind = 'user' AND holder_id = ?"
    names = [row[0] for row in conn.execute(f"SELECT permission FROM permissions {where}", (user_id,))]
    conn.execute(f"DELETE FROM permissions {where}", (user_id,))
    return dict.fromkeys(names, 1)
