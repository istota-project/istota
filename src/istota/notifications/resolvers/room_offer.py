"""A host offered a room to a group, and an owner of it has to accept.

One row for each owner who can accept (`groups.rooms.offered_to`), object-backed.
An offer ends in many ways (accepted, withdrawn, another host, another group, an
owner who left either) and an owner can join while it is open, so nothing that
changes one writes here. `sync` compares the rows with the open offers instead,
on the daemon's `room-offers` gate.

**The push is fixed text.** The names of the room, the host and the group are
people's words, and an alert may be routed into a shared room (#638). The bell
reads them live.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import _common

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult

SOURCE = "room_offer"
OBJECT_TYPE = "room"
TITLE = "A room was offered to your group"
BODY = "Open the notifications in Istota to see which one, and to accept it."
_MAX_FIELD_CHARS = 120


def dedup_key(group_id: str, room_token: str) -> str:
    """The group is in it, so that a room offered to another one is told anew."""
    return f"offer:{group_id}:{room_token}"


def _wanted(conn: "sqlite3.Connection") -> dict[tuple[str, str], tuple[str, str]]:
    from istota import db
    from istota.groups import rooms as group_rooms

    wanted = {}
    tokens = conn.execute(
        "SELECT token FROM rooms WHERE run_offered_by IS NOT NULL ORDER BY token").fetchall()
    for (token,) in tokens:
        room = db.get_room(conn, token)
        if room is None or not room.group_id:
            continue
        for user in group_rooms.offered_to(conn, room):
            wanted[(user, dedup_key(room.group_id, token))] = (room.group_id, token)
    return wanted


def _known(conn: "sqlite3.Connection") -> set[tuple[str, str]]:
    return {(row[0], row[1]) for row in conn.execute(
        "SELECT user_id, dedup_key FROM notifications WHERE source = ? "
        "AND state IN ('open', 'dismissed')", (SOURCE,))}


def sync(conn: "sqlite3.Connection") -> list["RaiseResult | None"]:
    """Make the rows say what is on offer now, in a transaction of its own when
    something changed. Returns what to deliver after the commit.

    A dismissed row stays until its offer is over, so it is not told again.
    """
    from istota.notifications.store import write_notification

    if _wanted(conn).keys() == _known(conn):
        return []
    conn.execute("BEGIN IMMEDIATE")
    wanted, known = _wanted(conn), _known(conn)
    for user, key in known - wanted.keys():
        conn.execute(
            "UPDATE notifications SET state = 'resolved', resolved_by = 'system', "
            "resolved_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
            "WHERE user_id = ? AND source = ? AND dedup_key = ?", (user, SOURCE, key))
    return [
        write_notification(conn, user, **_common.row_kwargs(
            source=SOURCE, dedup_key=key, title=TITLE, body=BODY, severity="info",
            actionable=True, object_type=OBJECT_TYPE, object_id=token,
            params={"group_id": group_id}))
        for (user, key), (group_id, token) in sorted(wanted.items()) if (user, key) not in known
    ]


class RoomOfferResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota import db
        from istota.groups import room_notice
        from istota.groups import rooms as group_rooms
        from istota.groups.policy import user_label
        from istota.notifications.resolvers.task_alert import flatten
        from istota.notifications.sources import NotificationAction, NotificationView

        room = db.get_room(conn, row.object_id) if row.object_id else None
        if (room is None or room.group_id != row.params.get("group_id")
                or row.user_id not in group_rooms.offered_to(conn, room)):
            return None
        offered_by = room.run_offered_by or ""
        host = flatten(user_label(config, offered_by)["display_name"])[:_MAX_FIELD_CHARS] or offered_by
        name = flatten(room.name or "")[:_MAX_FIELD_CHARS]
        group = room_notice.group_name(conn, room.group_id)
        actions = [NotificationAction(
            id="accept", label="Accept", kind="primary", method="POST",
            endpoint=f"/chat/room-offers/{room.token}/accept",
            body={"group_id": room.group_id}, detail_only=True)]
        # The link opens nothing for an owner who has no such room in chat yet.
        if db.is_room_member(conn, room.token, row.user_id):
            actions.append(NotificationAction(
                id="open", label="Open room", kind="default", method="LINK",
                href=f"/chat/r/{room.token}"))
        return NotificationView(
            title=f'{host} offered {f"“{name}”" if name else "a room"} to the group {group}',
            body=("If you accept, the group's owners in the room decide its settings, and one "
                  "of them takes over if the host leaves."),
            severity="info", actions=tuple(actions), dismissible=True)


RESOLVER = RoomOfferResolver()
