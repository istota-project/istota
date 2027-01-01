"""Group-owned rooms: rooms whose membership is a group's.

A room linked to a group (`rooms.group_id`) keeps its own roster and host
rules; the link only filters which group's memory its turns carry. A
group-owned room (`rooms.membership_source = 'group'`, `db.is_group_owned_room`)
holds every current member of the linked group and nobody else, and the
group's current owners govern its settings. The room's host stays an
operational role for guest-policy and task plumbing, never an authority.

A room on Talk or WhatsApp whose host handed it over (`db.is_group_run_room`)
keeps the members its app lists. The group's owners who are in it
(`governing_owners`) govern it, and with none of them there its host does. The
host offers it and an owner accepts (`offer_room`, `accept_room`), and
`release_room` gives it back.

This module answers the group half of every question about such a room. The
roster half stays with `db` (`add_web_room_member`, `drop_web_room_member`) and
the room rules with `rooms.policy`, which calls in here for a group's room.

Creation (`create_group_room`) owns one immediate transaction, like the
`groups.service` mutations. Reconciliation (`reconcile_group_room_members`)
runs inside the caller's: every group membership mutation calls it before its
commit, so a group's membership and its rooms' rosters never disagree in
committed state.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from urllib.parse import quote

from istota import db
from istota.groups.policy import GroupError, require_group_member
from istota.rooms import policy as room_policy

logger = logging.getLogger(__name__)

#: A user id to the display name a participant row records, or None.
DisplayName = Callable[[str], "str | None"]

#: A client-generated idempotency token: a UUID fits, a person's typing does not.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}")


def task_delivery_refused(conn: sqlite3.Connection, task: db.Task) -> bool:
    """Whether a task's output may no longer reach its room: the task is in a
    group-owned room and its author is no longer let in.

    Read from the live group on every call, so it holds from the commit that
    removed the author (or archived the group) whether or not the task's
    cancellation has landed yet, and a crash cannot bring delivery back.

    Delegates to `db.group_room_admits`, the one Python spelling of the
    admission rule; a task with no room, or in a room the group does not own,
    is never refused here.
    """
    return not db.group_room_admits(conn, task.conversation_token, task.user_id)


def task_readable_by(conn: sqlite3.Connection, task: db.Task, username: str | None) -> bool:
    """Whether a route may still show this task: its group-owned room delivers it, and
    lets ``username`` in where given. An admin is no group member by being one
    (ISSUE-811). Everything else about who may read it is the route's to ask."""
    if task_delivery_refused(conn, task):
        return False
    return username is None or db.group_room_admits(conn, task.conversation_token, username)


#: The task states a removal or an archive stops. A park is answered nowhere
#: once its asker is out of the room, so it goes with the queued ones.
_STOPPABLE = ("pending", "locked", "running", "pending_confirmation")


def stop_room_tasks(
    conn: sqlite3.Connection, room_token: str, user_id: str | None = None,
) -> list[int]:
    """Stop the unfinished tasks in a room, ``user_id``'s alone or everyone's.

    In the caller's transaction, through the paths `!stop` and the web cancel
    use: a queued or parked task is cancelled outright (`db.cancel_task`), and
    a claimed or running one gets ``cancel_requested``, which the brain's
    cancel check and startup recovery both honour. Returns the worker pids to
    signal once the caller has committed (`signal_stopped_tasks`); nothing is
    signalled here, so no lock is held while a process stops.

    A job's task or a mail's can hold the room's Talk ref in place of its token
    and carries the same group material (`scopes.canonical_token`), so every
    spelling that resolves to the room is looked for, and only those.
    """
    token = db._canonical_room_token(conn, room_token)
    refs = [ref for ref in db.room_ref_tokens(conn, token)
            if db._canonical_room_token(conn, ref) == token]
    marks = ", ".join("?" for _ in refs)
    sql = (f"SELECT id, status, worker_pid FROM tasks WHERE conversation_token IN ({marks}) "
           f"AND status IN ({', '.join('?' for _ in _STOPPABLE)})")
    params: list = [*refs, *_STOPPABLE]
    if user_id is not None:
        sql += " AND user_id = ?"
        params.append(user_id)
    return _stop_rows(conn, conn.execute(sql, params).fetchall())


def stop_user_tasks(conn: sqlite3.Connection, user_id: str) -> list[int]:
    """Stop every unfinished task of ``user_id``, in any room or none.

    `stop_room_tasks` for a removed account (#1251), in the caller's
    transaction, with the same two paths. Returns the pids to signal.
    """
    rows = conn.execute(
        f"SELECT id, status, worker_pid FROM tasks WHERE user_id = ? "
        f"AND status IN ({', '.join('?' for _ in _STOPPABLE)})",
        (user_id, *_STOPPABLE),
    ).fetchall()
    return _stop_rows(conn, rows)


def _stop_rows(conn: sqlite3.Connection, rows) -> list[int]:
    pids = []
    for row in rows:
        if row["status"] in ("pending", "pending_confirmation"):
            db.cancel_task(conn, row["id"])
            continue
        conn.execute("UPDATE tasks SET cancel_requested = 1 WHERE id = ?", (row["id"],))
        if row["worker_pid"]:
            pids.append(row["worker_pid"])
    return pids


def signal_stopped_tasks(pids: list[int]) -> None:
    """SIGTERM each pid `stop_room_tasks` returned, once. Call after the commit.

    `signal_task_worker` signals only in the scheduler's own process; anywhere
    else (the web container) ``cancel_requested`` carries the stop, as for a
    web cancel: the worker's process signals itself (`_task_cancel_watch`).
    """
    import signal

    from istota.sandbox import process_group

    for pid in dict.fromkeys(pids):
        process_group.signal_task_worker(pid, signal.SIGTERM)


def governing_owners(conn: sqlite3.Connection, room: db.Room | None) -> tuple[str, ...]:
    """The owners of the group that runs ``room`` who are in it now, sorted.

    In it by the app's own list (`room_policy.in_room`), not by membership: on
    WhatsApp somebody who left keeps theirs while the list has an entry nobody
    can name, and would go on holding everyone else's settings shut.
    """
    if room is None or not db.is_group_run_room(room):
        return ()
    return _owners_in_room(conn, room)


def _owners_in_room(conn: sqlite3.Connection, room: db.Room) -> tuple[str, ...]:
    if not room.group_id:
        return ()
    return tuple(user for user in db.live_group_owners(conn, room.group_id)
                 if room_policy.in_room(conn, room.token, user))


def owners_decide(conn: sqlite3.Connection, room: db.Room | None) -> bool:
    """Whether the group's owners decide this room's settings, not its host.

    Always in a group-owned room, which nobody but the group can be in. A room
    that was handed over goes on without its owners, so with none of them there
    the host rules of an ordinary shared room apply: refusing everyone would
    leave a live conversation nobody can manage.
    """
    return db.is_group_owned_room(room) or bool(governing_owners(conn, room))


def owner_settings_refusal(
    conn: sqlite3.Connection, room: db.Room, user_id: str,
) -> str | None:
    """Why ``user_id`` may not change this group's room's settings, or None.
    Asked where `owners_decide`.

    The group's current owners decide, whatever the headcount: a group room's
    history is read by every future member, so even its one present member is
    not its sole reader. The host is not consulted. A group-owned room whose
    group is gone or archived refuses everyone.
    """
    if room.group_id and db.is_group_owner(conn, room.group_id, user_id) and (
            db.is_group_owned_room(room) or user_id in governing_owners(conn, room)):
        return None
    return f"Only an owner of {_named(conn, room)} can change this room's settings."


def _named(conn: sqlite3.Connection, room: db.Room) -> str:
    """The room's group as a refusal names it."""
    from istota.groups.room_notice import group_name

    name = group_name(conn, room.group_id)
    return f'the group "{name}"' if name else "its group"


# ---------------------------------------------------------------------------
# Handing a Talk or WhatsApp room over to its group, and giving it back
# ---------------------------------------------------------------------------

OFFERED, RUN, WITHDRAWN, RELEASED = "offered", "run", "withdrawn", "released"


@contextmanager
def _handover(conn: sqlite3.Connection) -> Iterator[None]:
    """One handover step, all of it or nothing, with the commit left to the
    caller. A Talk command runs inside the poll batch's transaction, so this
    cannot be `groups.service._transaction`."""
    from istota.relay.requests import write_transaction

    try:
        with write_transaction(conn):
            yield
    except sqlite3.Error as exc:
        logger.warning("Room handover failed: %s", type(exc).__name__)
        raise GroupError(503, "handover_unavailable",
                         "Who runs this room could not be changed; try again.",
                         retryable=True) from exc


def open_offer(conn: sqlite3.Connection, room: db.Room) -> str | None:
    """The host whose offer of ``room`` to its group is open, or None. An offer
    counts only while whoever made it is still the host."""
    if db.is_group_run_room(room) or not room.run_offered_by:
        return None
    host = room_policy.seated_host(conn, room.token)
    return host if host == room.run_offered_by else None


def offered_to(conn: sqlite3.Connection, room: db.Room) -> tuple[str, ...]:
    """The owners who can accept the open offer of ``room`` now, sorted; none
    without one. The host is left out, since a host who owns the group needs
    nobody to accept."""
    host = open_offer(conn, room)
    if host is None:
        return ()
    return tuple(user for user in _owners_in_room(conn, room)
                 if user != host and handover_refusal(conn, room, user, "accept") is None)


def owner_here(conn: sqlite3.Connection, room: db.Room) -> bool:
    """Whether an owner of the group ``room`` is linked to is in it."""
    return bool(_owners_in_room(conn, room))


def _host_or_claim(host: str | None, what: str) -> str:
    if host is None:
        return (f"This room has no host, and only a host can {what}. A member takes "
                "over with `!room host`.")
    return f"Only this room's host ({host}) can {what}."


def _unfit_for_a_group(conn: sqlite3.Connection, room: db.Room) -> str | None:
    """Why no group can run this room, whoever asks, or None."""
    from istota.transport.routing import PhoneRoom, phone_room

    if db.is_group_owned_room(room):
        return "This room already belongs to its group."
    if room.incognito:
        return "An incognito room cannot be run by a group."
    group = db.get_group(conn, room.group_id) if room.group_id else None
    if group is None:
        return "This room is not linked to a group. Its host links it with `!room group <id>`."
    if group["system_key"]:
        return "This group has no owners, so it cannot run a room."
    phone = phone_room(conn, room.token)
    talks = db.get_room_binding(conn, room.token, "talk") is not None
    if (db.get_room_binding(conn, room.token, "email") is not None
            or not (phone == PhoneRoom("whatsapp", True) or (talks and phone is None))):
        return "Only a Talk conversation or a WhatsApp group can be run by a group."
    if room.archived:
        return "This room is archived, so it cannot be handed over."
    if not db.room_is_shared(conn, room.token):
        return "There is nobody else in this room, so it cannot be handed over."
    return None


def handover_refusal(
    conn: sqlite3.Connection, room: db.Room, user_id: str, step: str,
) -> tuple[int, str] | None:
    """Why ``user_id`` may not take ``step``, as a status and a sentence, or None.

    ``step`` is ``offer`` (the host), ``accept`` (an owner of the group who is
    in the room) or ``release`` (whoever decides the settings of a room its
    group runs, and the host who made an open offer). Offering or accepting
    what the group already runs is no change and refused to nobody who could
    have done it. Who is in the way of the group's material is no reason to
    refuse: `room_notice.audience_text` says that.
    """
    host = room_policy.seated_host(conn, room.token)
    if step == "release":
        return _release_refusal(conn, room, user_id, host)
    owner = user_id in _owners_in_room(conn, room)
    handed_over = db.is_group_run_room(room) and not db.is_group_owned_room(room)
    if not handed_over:
        unfit = _unfit_for_a_group(conn, room)
        if unfit:
            return 409, unfit
    if step == "offer":
        if user_id != host:
            return 403, _host_or_claim(host, "offer it to the group")
        if not (handed_over or db.is_group_member(conn, room.group_id or "", user_id)):
            return 409, f"You are not in {_named(conn, room)}, so you cannot offer it a room."
        return None
    if not handed_over and open_offer(conn, room) is None:
        return 409, _host_or_claim(host, "offer it to the group")
    if not owner:
        return 403, f"Only an owner of {_named(conn, room)} who is in this room can accept it."
    if handed_over:
        return None
    if not db.is_group_member(conn, room.group_id or "", host or ""):
        return 409, (f"This room's host ({host}) is not in {_named(conn, room)} any "
                     "more, so the offer does not count.")
    return None


def _release_refusal(
    conn: sqlite3.Connection, room: db.Room, user_id: str, host: str | None,
) -> tuple[int, str] | None:
    if db.is_group_owned_room(room):
        return 409, ("This room's membership follows its group, so it cannot be given to "
                     "one person.")
    if not db.is_group_run_room(room):
        offered_by = open_offer(conn, room)
        if offered_by is None:
            return 409, "This room is not run by a group."
        if user_id != offered_by:
            return 403, _host_or_claim(host, "withdraw the offer")
        return None
    if room.archived:
        # The bot is out of the WhatsApp group. An owner who adds it again
        # brings the group's room back; a room with no host stays gone.
        return 409, "This room is archived, so it cannot be given back."
    refusal = room_policy.settings_refusal(conn, room.token, user_id)
    return (403, refusal) if refusal else None


def handover_view(conn: sqlite3.Connection, room: db.Room, user_id: str) -> dict | None:
    """Who runs a linked room and the one step ``user_id`` can take, for the web
    app's room settings. None for a room linked to no group, or a group's own.

    ``state`` is ``linked``, ``offered`` or ``run``; ``step`` is
    `handover_refusal`'s word or None. ``host`` is who has the room once it is
    given back, None when a member would have to claim it. ``owner_here`` is
    False while an offer has nobody in the room to accept it.
    """
    if not room.group_id or db.is_group_owned_room(room):
        return None
    if db.is_group_run_room(room):
        state, steps = "run", ("release",)
    elif open_offer(conn, room) is not None:
        state, steps = "offered", ("accept", "release")
    else:
        state, steps = "linked", ("offer",)
    allowed = [step for step in steps if handover_refusal(conn, room, user_id, step) is None]
    return {"state": state, "step": allowed[0] if allowed else None,
            "host": room_policy.seated_host(conn, room.token),
            "owner_here": owner_here(conn, room)}


def _allowed_step(conn: sqlite3.Connection, room_token: str, user_id: str, step: str) -> db.Room:
    """The room, read inside the step's own transaction. Raises the refusal."""
    room = db.get_room(conn, db._canonical_room_token(conn, room_token, cross_surface=False))
    if room is None:
        raise GroupError(404, "room_not_found", "This room isn't registered yet.")
    refusal = handover_refusal(conn, room, user_id, step)
    if refusal is not None:
        raise GroupError(refusal[0], "handover_refused", refusal[1])
    return room


def _record_handover(conn: sqlite3.Connection, room: db.Room, actor_id: str, event: str) -> None:
    """The event names the room by its token alone: admins read it, and the
    room's name is its people's."""
    from istota.groups.service import _event, _finish

    group_id = room.group_id or ""
    _event(conn, group_id, actor_id, event, details={
        "room_token": room.token, "host": room_policy.seated_host(conn, room.token)})
    _finish(conn, group_id)


def offer_room(conn: sqlite3.Connection, room_token: str, user_id: str) -> str:
    """The host hands their linked room to its group: ``RUN`` when they own the
    group themselves, else ``OFFERED``, for an owner in the room to accept.
    Raises `GroupError`, and so do the other steps."""
    with _handover(conn):
        room = _allowed_step(conn, room_token, user_id, "offer")
        if db.is_group_run_room(room):
            return RUN
        if user_id not in _owners_in_room(conn, room):
            db.set_room_run_by(conn, room.token, None, offered_by=user_id)
            return OFFERED
        db.set_room_run_by(conn, room.token, room.group_id)
        _record_handover(conn, room, user_id, "room_managed")
        return RUN


def accept_room(
    conn: sqlite3.Connection, room_token: str, user_id: str, *, group_id: str | None = None,
) -> str:
    """An owner takes the room its host offered. ``RUN``, also for the second of
    two who accept at once. ``group_id`` is the group a notice named, refused
    once the room is linked to another."""
    with _handover(conn):
        room = _allowed_step(conn, room_token, user_id, "accept")
        if group_id is not None and group_id != room.group_id:
            raise GroupError(409, "handover_refused",
                             "This room was offered to another group since. Look again.")
        if not db.is_group_run_room(room):
            db.set_room_run_by(conn, room.token, room.group_id)
            _record_handover(conn, room, user_id, "room_managed")
        return RUN


def hand_over_room(conn: sqlite3.Connection, room_token: str, user_id: str) -> str:
    """The step ``user_id`` can take towards the group running the room: offer
    it as its host, or accept it."""
    token = db._canonical_room_token(conn, room_token, cross_surface=False)
    step = offer_room if room_policy.seated_host(conn, token) == user_id else accept_room
    return step(conn, token, user_id)


def release_room(conn: sqlite3.Connection, room_token: str, user_id: str) -> str:
    """Give the room back to its host (``RELEASED``), or withdraw the open offer
    (``WITHDRAWN``). The link stays.

    An owner in the room gives it back; with none there the host rules decide
    who may, as for every setting. The host is settled first, by the group's
    rules: a seat that is empty, or held by somebody outside the group, goes to
    an owner while one is there, who then keeps the room as its host. Only when
    nobody could take it is the room left with no host, for a member to claim.
    """
    with _handover(conn):
        room = _allowed_step(conn, room_token, user_id, "release")
        if not db.is_group_run_room(room):
            db.set_room_run_by(conn, room.token, None)
            return WITHDRAWN
        succeed_host(conn, room.token)
        db.set_room_run_by(conn, room.token, None)
        _record_handover(conn, room, user_id, "room_released")
        return RELEASED


def link_refusal(room: db.Room) -> str:
    """The refusal for any change to a group-owned room's group link."""
    return (
        f"This room's membership follows group '{room.group_id}', so its group "
        "link cannot change. Membership is managed in Groups."
    )


def _request_hash(actor_id: str, name: str) -> str:
    payload = json.dumps({"actor": actor_id, "name": name}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def create_group_room(
    conn: sqlite3.Connection, actor_id: str, group_id: str, name: str,
    request_id: str, *, expected_revision: int | None = None,
    display_name: DisplayName | None = None,
) -> dict:
    """Create a room whose membership is ``group_id``'s, or return the one this
    request already made.

    Owner only, in a live group. The connection must have no open transaction:
    the room, its link, every member's handle and presence, the host, the
    request record, a ``room_created`` event and the group's revision bump
    commit together. A replay of ``request_id`` by the same actor with the same
    name returns the same room whatever the revision; anything else is a 409.
    ``expected_revision`` is checked for a new room only, since the creation
    itself moved it. The bump is what makes an add-member acknowledgement
    written against the old room list a revision conflict.

    Returns ``{"room", "handle", "created", "revision"}``: the registry room,
    the actor's own `web_chat_rooms` handle, whether this call made the room,
    and the group's revision after the call.
    """
    from istota.groups.service import _event, _finish, _metadata, _revision, _transaction

    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise GroupError(422, "invalid_request_id",
                         "A request id of 8-128 letters, digits or ._:- is required")
    _metadata(name, "Room name")
    name = name.strip()
    request_hash = _request_hash(actor_id, name)
    with _transaction(conn):
        require_group_member(conn, group_id, actor_id)
        if not db.is_group_owner(conn, group_id, actor_id):
            raise GroupError(403, "group_forbidden", "Group owner required")
        row = conn.execute(
            "SELECT room_token, request_hash FROM group_room_requests "
            "WHERE group_id = ? AND request_id = ?",
            (group_id, request_id),
        ).fetchone()
        if row is not None:
            if row["request_hash"] != request_hash:
                raise GroupError(409, "request_conflict",
                                 "This request id was already used for another room")
            token = row["room_token"]
            created = False
        else:
            if expected_revision is not None:
                _revision(db.get_group(conn, group_id), expected_revision)
            token = db.create_web_chat_room(conn, actor_id, name).token
            db.set_room_group(conn, token, group_id)
            db.set_room_membership_source(conn, token, "group")
            created = True
        room = db.get_room(conn, token)
        members = set(db.list_group_members(conn, group_id))
        if created:
            _reconcile_roster(conn, room, members, display_name)
            # Fixed now, while the creator is the one present member the
            # policy's host rule can find, rather than by whichever later read
            # first needs a policy.
            room_policy.ensure_policy(conn, token)
            conn.execute(
                "INSERT INTO group_room_requests "
                "(group_id, request_id, room_token, actor_id, request_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                (group_id, request_id, token, actor_id, request_hash),
            )
            _event(conn, group_id, actor_id, "room_created",
                   details={"room_token": token, "name": name})
            group = _finish(conn, group_id)
        else:
            group = db.get_group(conn, group_id)
        handle = db.ensure_web_chat_handle(conn, actor_id, token, room.name or name)
    return {"room": room, "handle": handle, "created": created,
            "revision": group["revision"]}


def group_owned_room_tokens(conn: sqlite3.Connection, group_id: str) -> list[str]:
    """The tokens of ``group_id``'s group-owned rooms, oldest first."""
    rows = conn.execute(
        "SELECT token FROM rooms WHERE group_id = ? AND membership_source != 'room' "
        "ORDER BY created_at, token",
        (group_id,),
    ).fetchall()
    return [row["token"] for row in rows]


def group_run_room_tokens(conn: sqlite3.Connection, group_id: str) -> list[str]:
    """The tokens of the rooms ``group_id`` runs, its own and those handed over
    to it (`db.is_group_run_room`), oldest first."""
    tokens = [row["token"] for row in conn.execute(
        "SELECT token FROM rooms WHERE group_id = ? ORDER BY created_at, token", (group_id,),
    )]
    return [token for token in tokens if db.is_group_run_room(db.get_room(conn, token))]


def stop_member_tasks(conn: sqlite3.Connection, group_id: str, user_id: str) -> list[int]:
    """Stop ``user_id``'s unfinished tasks in the rooms ``group_id`` runs, when
    their membership ends. A running one has the group's folder.

    By the user who went, never by who is outside the group: in a room on Talk
    or WhatsApp an outsider's task has nothing to do with it. Returns the pids
    to signal after the commit.
    """
    pids = []
    for token in group_run_room_tokens(conn, group_id):
        pids.extend(stop_room_tasks(conn, token, user_id))
    return pids


def reconcile_group_room_members(
    conn: sqlite3.Connection, group_id: str, display_name: DisplayName | None = None,
) -> list[dict]:
    """Make every group-owned room of ``group_id`` hold exactly its current
    members, and give a room whose host has left an owner as host.

    Runs in the caller's transaction and commits nothing. Every roster write
    goes through `db.add_web_room_member` and `db.drop_web_room_member`, so a
    membership, a present principal and a handle come and go together. An
    archived or missing group is left alone: archiving suspends its rooms
    (`db.group_room_admits` refuses everyone) without emptying them.

    A removed member's unfinished tasks in the room are stopped with them
    (`stop_room_tasks`); the pids to signal after the commit ride the entry.

    ``display_name`` names an added member's participant row; without it the
    row has none, as for a caller holding no config.

    One entry per room: ``room_token``, ``added``, ``removed``, ``pids`` and
    ``host``.
    """
    if db.get_group(conn, group_id) is None:
        return []
    members = set(db.list_group_members(conn, group_id))
    changes = []
    for token in group_owned_room_tokens(conn, group_id):
        room = db.get_room(conn, token)
        change = _reconcile_roster(conn, room, members, display_name)
        change["host"] = succeed_host(conn, token)
        changes.append(change)
    return changes


def suspend_group_rooms(conn: sqlite3.Connection, group_id: str) -> list[int]:
    """Stop every unfinished task in the rooms ``group_id`` runs, in the
    caller's archive transaction. Access to its own rooms needs nothing written:
    an archived group admits nobody (`db.group_room_admits_sql`), and the
    rosters and transcripts stay for recovery. A room on Talk or WhatsApp goes
    on as its host's, with an open offer ended too, so a group brought back
    would not have them again. Returns the pids to signal after commit.
    """
    pids = []
    for token in group_run_room_tokens(conn, group_id):
        pids.extend(stop_room_tasks(conn, token))
    conn.execute(
        "UPDATE rooms SET run_by_group = NULL, run_offered_by = NULL WHERE group_id = ?",
        (group_id,),
    )
    return pids


def _reconcile_roster(
    conn: sqlite3.Connection, room: db.Room, members: set[str],
    display_name: DisplayName | None = None,
) -> dict:
    token = room.token
    on_roster = set(db.list_room_members(conn, token))
    present = {row["user_id"] for row in conn.execute(
        "SELECT user_id FROM room_participants WHERE room_token = ? "
        "AND surface = 'web' AND user_id IS NOT NULL AND left_at IS NULL",
        (token,),
    )}
    # Joining the group acknowledged its rooms' history (the add-member
    # transaction refuses without it), so `add_web_room_member` starts no epoch.
    added = sorted(members - (on_roster & present))
    for user_id in added:
        db.add_web_room_member(
            conn, token, user_id,
            display_name=display_name(user_id) if display_name else None,
        )
    for user_id in sorted(members):
        db.ensure_web_chat_handle(conn, user_id, token, room.name or "room")
    removed = sorted(db.room_reader_ids(conn, token) - members)
    pids = []
    for user_id in removed:
        db.drop_web_room_member(conn, token, user_id)
        pids.extend(stop_room_tasks(conn, token, user_id))
    return {"room_token": token, "added": added, "removed": removed, "pids": pids}


def next_host(
    conn: sqlite3.Connection, room: db.Room, listed: Collection[str] | None = None,
) -> str | None:
    """Who takes the room's empty host seat, or None. Reads only.

    The current owner in the room with the oldest membership row, so the choice
    does not depend on who asks or when. In a WhatsApp group's room a number on
    hold takes no seat, since a guest's turn would run as whoever has the
    number now, and an archived one seats nobody by a read: the bot is out of
    the group, and only a new list says who is in it. ``listed`` is that list,
    the users on a roster being applied, and is then what "in the room" means.
    """
    from istota.transport.routing import is_whatsapp_group_room
    from istota.transport.whatsapp.identity import number_on_hold

    if not room.group_id:
        return None
    whatsapp = is_whatsapp_group_room(conn, room.token)
    if listed is not None:
        owners = set(listed) & set(db.live_group_owners(conn, room.group_id))
    elif whatsapp and room.archived:
        return None
    else:
        owners = set(governing_owners(conn, room))
    if whatsapp:
        owners = {user for user in owners if not number_on_hold(conn, user)}
    if not owners:
        return None
    rows = conn.execute(
        "SELECT user_id FROM group_members WHERE group_id = ? AND ended_at IS NULL "
        "ORDER BY id",
        (room.group_id,),
    ).fetchall()
    return next((row["user_id"] for row in rows if row["user_id"] in owners), None)


def succeed_host(
    conn: sqlite3.Connection, room_token: str, *, listed: Collection[str] | None = None,
) -> str | None:
    """The host of a room its group runs, appointing an owner to an empty seat.

    What `room_policy.seated_host` answers, written down. `room_policy.current_host`
    calls this for every such room, so it may not call that. A lost host is
    cleared, and a new one gets the member row they lack if they never wrote
    here, without which `room_policy.host_present` drops them at the next read.
    None when no owner is in the room.
    """
    room = db.get_room(conn, db._canonical_room_token(conn, room_token, cross_surface=False))
    policy = room_policy.ensure_policy(conn, room_token)
    if room is None or policy is None:
        return None
    host = room_policy.seated_host(conn, room.token, listed=listed)
    if host == policy.host_user_id:
        return host
    seated = conn.execute(
        "UPDATE room_policy SET host_user_id = ? WHERE room_token = ? AND host_user_id IS ?",
        (host, room.token, policy.host_user_id),
    ).rowcount
    if not seated:
        # Another connection settled the seat between the read and the write.
        return room_policy.seated_host(conn, room.token)
    if host is not None:
        db.add_room_member(conn, room.token, host)
    return host


def display_names(config) -> DisplayName:
    """The participant-row name for a user id, from the loaded config."""
    def name(user_id: str) -> str | None:
        profile = config.users.get(user_id) if config is not None else None
        return (getattr(profile, "display_name", None) or None) if profile else None
    return name


def manage_url(group_id: str) -> str:
    """Where in the web app a group's membership is managed."""
    return f"/istota/groups/?group={quote(group_id, safe='')}"


def _group_label(conn: sqlite3.Connection, room: db.Room) -> dict:
    group = db.get_group(conn, room.group_id) if room.group_id else None
    return {
        "group_id": room.group_id,
        "display_name": (group or {}).get("display_name") or room.group_id,
    }


def managed_by(conn: sqlite3.Connection, room: db.Room | None, user_id: str) -> dict | None:
    """The group a room's membership follows, as the Chat panes show it, or
    None for a room with its own roster.

    ``is_owner`` says whether ``user_id`` governs the room's settings now. It
    is display data: every write asks the policy again.
    """
    if not db.is_group_owned_room(room):
        return None
    return {
        **_group_label(conn, room),
        "manage_url": manage_url(room.group_id or ""),
        "is_owner": bool(room.group_id) and db.is_group_owner(conn, room.group_id, user_id),
    }


def run_by(conn: sqlite3.Connection, room: db.Room | None, user_id: str) -> dict | None:
    """The group a Talk or WhatsApp room was handed over to, in `managed_by`'s
    shape, or None. Its people are its app's, so it has no `managed_by`."""
    if room is None or not db.is_group_run_room(room) or db.is_group_owned_room(room):
        return None
    owners = governing_owners(conn, room)
    return {
        **_group_label(conn, room),
        "manage_url": manage_url(room.group_id or ""),
        "is_owner": user_id in owners,
        "owners_decide": bool(owners),
    }


def managed_refusal(conn: sqlite3.Connection, room: db.Room, error: str | None = None) -> dict:
    """The 409 body for a Chat action on a group-owned room that belongs to
    the group's membership: ``reason="group_managed"`` and where in Groups to
    go instead."""
    return {
        "error": error or "This room's membership follows its group; manage it in Groups.",
        "reason": "group_managed",
        "group": _group_label(conn, room),
        "manage_url": manage_url(room.group_id or ""),
    }


def _surface(conn: sqlite3.Connection, room: db.Room) -> str:
    from istota.transport.routing import phone_room

    phone = phone_room(conn, room.token)
    if phone is not None:
        return phone.surface
    for surface in ("talk", "email"):
        if db.get_room_binding(conn, room.token, surface) is not None:
            return surface
    return "web"


def list_group_rooms(conn: sqlite3.Connection, group_id: str, user_id: str) -> list[dict]:
    """The rooms linked to ``group_id`` that ``user_id`` can open, each labelled
    with its ``membership_source``, whether it was handed over to the group
    (``group_run``) and the ``surface`` its people are on.

    The group's own rooms and the linked rooms whose roster has the user; a
    linked room they are not in is left out, name included. A hidden room is
    still listed, since hiding a group's room is not leaving it. ``room_id`` is
    the user's own chat handle, None where none has been minted yet.
    """
    rooms = []
    for room in db.list_member_rooms(conn, user_id, include_dismissed=True):
        if room.group_id != group_id:
            continue
        refs = db.room_ref_tokens(conn, room.token, include_surface_refs=False)
        marks = ", ".join("?" for _ in refs)
        handle = conn.execute(
            f"SELECT id FROM web_chat_rooms WHERE user_id = ? AND token IN ({marks}) "
            "ORDER BY id LIMIT 1",
            (user_id, *refs),
        ).fetchone()
        rooms.append({
            "token": room.token,
            "name": room.name or "",
            "origin": room.origin,
            "membership_source": "group" if db.is_group_owned_room(room) else "room",
            "group_run": run_by(conn, room, user_id) is not None,
            "surface": _surface(conn, room),
            "room_id": handle["id"] if handle else None,
        })
    return rooms
