"""Who a relic's owner may share it with, what the entries of a share are called, and whom it reaches.

`store` keeps an audience and takes no config. This is the part that needs one:
who is a member of the install, and by what name. Every function works on the
caller's connection, and a database error raises.
"""

from __future__ import annotations

import sqlite3
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Literal

from istota.confirmations import flatten
from istota.db import get_group, is_group_member, list_user_groups
from istota.groups.policy import user_label
from istota.groups.service import is_enabled_user
from istota.groups.system import ALL_USERS
from istota.lib.visible_text import visible_line
from istota.relics.store import Reader, Share, lets_in

#: Whether an entry lets anybody in now, and why not.
State = Literal["ok", "archived", "left", "disabled"]

_MAX_NAME_CHARS = 80


class NotResolved(ValueError):
    """A name that stands for nobody a relic can be shared with, or for more than one of them."""

    def __init__(
        self, reason: Literal["unknown_recipient", "ambiguous", "not_needed"], name: str,
        candidates: tuple[Reader, ...] = (),
    ) -> None:
        super().__init__(reason)
        self.reason, self.name, self.candidates = reason, name, candidates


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


def resolve(conn: sqlite3.Connection, config, user_id: str, asked: Iterable[str]) -> tuple[Reader, ...]:
    """Whom ``user_id`` means by each name in ``asked``, among those they may share with. Each is found once.

    A name is an id or a display name, whatever its case. ``user:`` or
    ``group:`` before it says which, and an exact id after one is always that
    id. Raises `NotResolved`; only ``ambiguous`` names anybody.
    """
    owner = Reader("user", user_id)
    among = [owner, *options(conn, config, user_id)]
    found: dict[Reader, None] = {}
    for name in asked:
        matches = _matches(conn, config, among, name)
        others = tuple(reader for reader in matches if reader != owner)
        if len(matches) > 1:
            raise NotResolved("ambiguous", name, others)
        if not others:
            raise NotResolved("not_needed" if matches else "unknown_recipient", name)
        found[others[0]] = None
    return tuple(found)


def resolve_held(conn: sqlite3.Connection, config, share: Share, asked: Iterable[str]) -> tuple[Reader, ...]:
    """`resolve` among those ``share`` has, the ones it lets in no more included."""
    found: dict[Reader, None] = {}
    for name in asked:
        matches = _matches(conn, config, share.readers, name)
        if len(matches) > 1:
            raise NotResolved("ambiguous", name, matches)
        if not matches:
            raise NotResolved("unknown_recipient", name)
        found[matches[0]] = None
    return tuple(found)


def _matches(conn: sqlite3.Connection, config, among: Sequence[Reader], asked: str) -> tuple[Reader, ...]:
    kind, colon, rest = asked.partition(":")
    forced = _folded(kind) if colon else ""
    if forced in ("user", "group"):
        among, asked = [reader for reader in among if reader.kind == forced], rest.strip()
        exact = tuple(reader for reader in among if reader.name == asked)
        if exact:
            return exact
    wanted = _folded(asked)
    if not wanted:
        return ()
    return tuple(
        reader for reader in among if wanted in (_folded(reader.name), _folded(label(conn, config, reader)))
    )


def _folded(name: str) -> str:
    return " ".join(unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold()).split())


def names(conn: sqlite3.Connection, config, user_id: str, readers: Iterable[Reader]) -> list[str]:
    """What to call ``readers`` in text for ``user_id``: one safe line each, with the id where a name is not enough."""
    taken = {reader: {_folded(reader.name), _folded(_shown(conn, config, reader))}
             for reader in (Reader("user", user_id), *options(conn, config, user_id))}
    said = []
    for reader in readers:
        name = _shown(conn, config, reader)
        namesake = any(_folded(name) in names_of for other, names_of in taken.items() if other != reader)
        said.append(f"{name} ({reader.name})" if namesake else name)
    return said


def _shown(conn: sqlite3.Connection, config, reader: Reader) -> str:
    return visible_line(flatten(label(conn, config, reader)))[:_MAX_NAME_CHARS] or reader.name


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
