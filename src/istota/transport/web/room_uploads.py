"""Where a web upload sent into a shared or incognito room is kept.

`POST /chat/attachments` stores a file in its sender's own
``inbox/web-chat/<day>/`` before any room is chosen, so a file sent into a room
other people read stayed where only the sender could open it: every other
member saw an inert chip, and a later turn of theirs ran with no bind that
reached it. A send into a room with more than one member moves the upload into
the room's shared folder, which `/chat/files` serves to every member and the
sandbox binds for the room's tasks.

The move happens at send, never at upload: an upload the user removes from the
composer, or sends somewhere private, must not have been shown to anyone.

An incognito room keeps its uploads in its own folder too, so that deleting the
room deletes them all (ISSUE-1375). It has one reader, so there the upload
route writes them to that folder at once, sent or not, and the move at send is
for a client that named no room when it uploaded.
"""

import logging
import os
import sqlite3
import stat
from pathlib import Path
from typing import NamedTuple

from istota import db
from istota.config import Config
from istota.groups.system import ALL_USERS
from istota.rooms import policy as room_policy
from istota.sandbox.confined import open_dir, open_or_create_dirs, valid_parts
from istota.storage import move_at

logger = logging.getLogger(__name__)

ATTACHMENTS_DIR = "attachments"
_INBOX_PARTS = ("inbox", "web-chat")


def incognito_folder(conn: sqlite3.Connection, token: str) -> tuple[str, ...] | None:
    """The folder below the workspace root an incognito room keeps its uploads
    in, or None for any other room."""
    if not db.room_is_incognito(conn, token):
        return None
    return ("Channels", token, ATTACHMENTS_DIR)


def uploads_folder(conn: sqlite3.Connection, token: str) -> tuple[str, ...] | None:
    """The folder below the workspace root a room keeps its members' uploads
    in, or None for an ordinary room only one person reads.

    A room linked to a group uses the group's folder only when the room's
    readers are exactly the group's current members, as in a group-owned room:
    every group member can open the group folder, so a file sent to a room
    some of them are not in would reach people the sender did not send it to.
    Any other shared room uses its own ``Channels/<token>``.
    """
    own = incognito_folder(conn, token)
    if own is not None:
        return own
    readers = room_policy.room_readers(conn, token)
    if len(readers.members) < 2:
        return None
    room = db.get_room(conn, token)
    group_id = room.group_id if room is not None else None
    if group_id and not readers.guests and not readers.others:
        group = db.get_group(conn, group_id)
        if (
            group is not None and group["system_key"] != ALL_USERS
            and set(readers.members) == set(db.list_group_members(conn, group_id))
        ):
            return ("Groups", group_id, ATTACHMENTS_DIR)
    return ("Channels", token, ATTACHMENTS_DIR)


class RoomMove(NamedTuple):
    """The paths a turn carries, and which of them this call renamed."""

    paths: list[str]
    renamed: list[tuple[str, str]]


def move_into_room(
    config: Config, conn: sqlite3.Connection, token: str, sender: str,
    paths: list[str],
) -> RoomMove:
    """``paths`` with each of ``sender``'s inbox uploads moved into the
    folder `uploads_folder` names; the input unchanged for a room without one.

    A send whose client retried after an earlier attempt moved the file still
    carries the inbox path, so a missing upload whose name is already in the
    shared folder maps there. An upload that cannot be moved keeps its own
    path: the turn still carries the file, as it did before. Only a rename
    this call made is in ``renamed``, so undoing it never takes a file from
    the earlier turn that moved it. Never raises.
    """
    unchanged = RoomMove(list(paths), [])
    workspace = config.workspace_root()
    if workspace is None or not paths:
        return unchanged
    try:
        folder = uploads_folder(conn, token)
    except sqlite3.Error:
        logger.warning("room_upload_folder_failed token=%s", token, exc_info=True)
        return unchanged
    if folder is None or not valid_parts(folder):
        return unchanged
    inbox = ("Users", sender, *_INBOX_PARTS)
    out: list[str] = []
    renamed: list[tuple[str, str]] = []
    for path in paths:
        parts = _upload_parts(workspace, inbox, path)
        result = None
        if parts is not None:
            target = (*folder, *parts[-2:])
            result = _move(workspace, parts, target, adopt_moved=True)
        if result is None:
            out.append(path)
            continue
        moved = str(workspace.joinpath(*target))
        out.append(moved)
        if result == "renamed":
            renamed.append((path, moved))
    return RoomMove(out, renamed)


def move_back(config: Config, renamed: list[tuple[str, str]]) -> None:
    """Undo the renames `move_into_room` made, for a send that stored no turn.
    Never raises."""
    workspace = config.workspace_root()
    if workspace is None:
        return
    for original, path in renamed:
        try:
            source = Path(path).relative_to(workspace).parts
            target = Path(original).relative_to(workspace).parts
        except ValueError:
            continue
        if _move(workspace, source, target, adopt_moved=False) is None:
            logger.warning("room_upload_move_back_failed name=%s", target[-1])


def _upload_parts(
    workspace: Path, inbox: tuple[str, ...], path: str,
) -> tuple[str, ...] | None:
    """``Users/<sender>/inbox/web-chat/<day>/<name>`` as parts, else None.

    The day folder travels with the file, so a retry the next morning finds
    the copy it moved the night before.
    """
    try:
        parts = Path(path).relative_to(workspace).parts
    except ValueError:
        return None
    if len(parts) != len(inbox) + 2 or parts[: len(inbox)] != inbox:
        return None
    return parts if valid_parts(parts[-2:]) else None


def _move(
    workspace: Path, source: tuple[str, ...], target: tuple[str, ...],
    *, adopt_moved: bool,
) -> str | None:
    """Rename one regular file between two no-follow walks from the workspace:
    ``"renamed"``, or None when nothing moved.

    With ``adopt_moved`` a missing source whose name already stands at the
    target answers ``"adopted"``.
    """
    if not valid_parts(source) or not valid_parts(target):
        return None
    src_fd = dst_fd = None
    try:
        src_fd = open_dir(workspace, *source[:-1])
        dst_fd = open_or_create_dirs(workspace, target[:-1])
        found = _lstat_at(src_fd, source[-1]) if src_fd is not None else None
        if found is None:
            there = _lstat_at(dst_fd, target[-1]) if adopt_moved else None
            return "adopted" if there is not None and stat.S_ISREG(there.st_mode) else None
        if stat.S_ISREG(found.st_mode) and move_at(src_fd, source[-1], dst_fd, target[-1]):
            return "renamed"
        return None
    except (OSError, ValueError):
        logger.warning("room_upload_move_failed name=%s", source[-1], exc_info=True)
        return None
    finally:
        for fd in (src_fd, dst_fd):
            if fd is not None:
                os.close(fd)


def _lstat_at(dir_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
