"""What a removed account leaves in the room model, taken out (#1250).

Room access is the roster and the web handle, both keyed on the user id, so
an account re-created under the id would otherwise open every room the
previous person was in. `leave_every_room` runs inside the removal's own
transaction, after the group memberships have ended (their reconciliation
takes the group-owned rooms and appoints successor hosts), and ends the rest
through the leave path the web's remove uses (`db.drop_web_room_member`).

It deletes no room and no message. Their SMS, WhatsApp and email private
rooms are the gap: each is found by a ref derived from the user id, so a
re-created account's first text re-enters the old room. Unbinding it is not
enough, since the backfill and recall read the old tasks and memory under the
same ref; only deleting the room, which leaves the alias as a tombstone, cuts
it off, and what happens to those transcripts is the removal archive's call.
"""

from __future__ import annotations

import sqlite3

from istota import db
from istota.rooms import policy as room_policy


def leave_every_room(conn: sqlite3.Connection, user_id: str) -> None:
    """End ``user_id``'s membership of every room, in the caller's transaction.

    Also: their host seat anywhere (sticky, so a re-created account added
    back to a room is a member and never the old host) and their per-user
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
    # A room with no policy row yet would fix its host when first asked,
    # preferring the creator, so a re-created account added back would take
    # it. Fix it now, with the creator gone; a room nobody is left in needs none.
    for row in conn.execute("SELECT token FROM rooms WHERE user_id = ?", (user_id,)).fetchall():
        if db.list_room_members(conn, row["token"]):
            room_policy.ensure_policy(conn, row["token"])

    for table in ("room_read_state", "room_dismissals", "message_stars"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
