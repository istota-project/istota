"""What a removed account leaves in the room model, taken out (#1250).

Room access is the roster and the web handle, both keyed on the user id, so
an account re-created under the id would otherwise open every room the
previous person was in. `leave_every_room` runs inside the removal's own
transaction, after the group memberships have ended (their reconciliation
takes the group-owned rooms and appoints successor hosts), and ends the rest
through the leave path the web's remove uses (`db.drop_web_room_member`).

It deletes no room and no message. The rooms that go with the person, their
SMS, WhatsApp and email private rooms and the web rooms nobody else was ever
in, are archived and deleted before it
(`maintenance.removal_archive.archive_private_rooms`, `archive_own_web_rooms`),
so what it empties are rooms others are or were in.
"""

from __future__ import annotations

import sqlite3

from istota import db
from istota.rooms import policy as room_policy


def leave_every_room(conn: sqlite3.Connection, user_id: str) -> None:
    """End ``user_id``'s membership of every room, in the caller's transaction.

    Also: their host seat anywhere (sticky, so a re-created account added
    back to a room is a member and never the old host), an open offer to hand
    a room to its group, which would count again if they hosted it, their place among
    the people a room was told keep its group's material out, and their per-user
    room state (read markers, hides, stars). Their present participant rows
    on other surfaces (Talk, WhatsApp, email) stay: they record who is on
    that surface, which a removal here does not change.
    """
    tokens = {row["room_token"] for row in conn.execute(
        "SELECT room_token FROM room_members WHERE user_id = ?", (user_id,))}
    tokens |= {row["room_token"] for row in conn.execute(
        "SELECT room_token FROM room_participants WHERE surface = 'web' "
        "AND user_id = ? AND left_at IS NULL", (user_id,))}
    for row in conn.execute("SELECT token FROM web_chat_rooms WHERE user_id = ?", (user_id,)).fetchall():
        tokens.add(db._canonical_room_token(conn, row["token"], cross_surface=False))
    for token in sorted(tokens):
        if db.get_room(conn, token) is not None:
            db.drop_web_room_member(conn, token, user_id)
    # A handle whose room is gone is still a handle under this id.
    conn.execute("DELETE FROM web_chat_rooms WHERE user_id = ?", (user_id,))

    for row in conn.execute(
        "SELECT room_token FROM room_policy WHERE host_user_id = ?", (user_id,),
    ).fetchall():
        room_policy.lose_host(conn, row["room_token"], user_id)
    conn.execute("UPDATE rooms SET run_offered_by = NULL WHERE run_offered_by = ?", (user_id,))
    # An account made again under the id would not be announced where it is
    # kept from a group's material.
    person = f"u:{user_id}"
    for row in conn.execute(
        "SELECT room_token, audience_told FROM room_policy WHERE audience_told IS NOT NULL",
    ).fetchall():
        group_id, told = db.audience_told(row["audience_told"])
        if person in told:
            db.set_audience_told(conn, row["room_token"], group_id, told - {person})
    # A room with no policy row yet would fix its host when first asked,
    # preferring the creator, so a re-created account added back would take
    # it. Fix it now, with the creator gone; a room nobody is left in needs none.
    for row in conn.execute("SELECT token FROM rooms WHERE user_id = ?", (user_id,)).fetchall():
        if db.list_room_members(conn, row["token"]):
            room_policy.ensure_policy(conn, row["token"])

    for table in ("room_read_state", "room_dismissals", "message_stars"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
