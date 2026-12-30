"""Who hosts a room, how it treats guests, and who reads it (multiplayer Stage 11).

A room that more than one human reads, or that a guest writes in, has one
`room_policy` row. The row is made the first time the room needs it, from the
room as it is then, and never before, so a private room carries none and every
rule below is a no-op for it.

- **The host** is the istota user a guest's turn runs as (D2): the room's
  creator, or its first member when the creator has gone. When the host
  leaves, the room loses its host and goes record-only until a principal
  claims it with `!room host` (D14). Losing a host is sticky: a host who comes
  back has to claim the room like anyone else, since no hand-off is automatic.
- **`guest_reply`** decides what a guest-triggered answer does (D11): `off`
  records the turn and answers nothing, `held` proposes the answer to the
  host privately, `direct` posts it in the room at room-safe reach.
- **`speech_mode`** overrides ``[speech_gate] mode`` for this room's
  unaddressed turns, in either direction; NULL follows the deployment
  (ISSUE-640). Host only, and never set on an email thread room.
- **`disposition`** overrides ``[speech_gate] disposition`` for this room,
  under the same rule as ``speech_mode``; NULL follows the deployment
  (ISSUE-654). Read only while the room is on the classifier.
- **The loop cap** (D9): at most `max_bot_turns_without_human` bot turns since
  a principal last spoke, after which a guest's turn is recorded only.
- **The audience class** (D3): `private` for one human, `principals` when
  every present human is a member, `mixed` once a guest is present.
- **The audience gap** (`audience_gap`): who in the room is not in a given
  group, and so keeps that group's material out of it.
- **A room its group runs** (`db.is_group_run_room`) takes its settings
  authority from the group's current owners rather than the host
  (`groups.rooms.owners_decide`), and one of them takes an empty host seat the
  next time the host is asked for. A group-owned room's link never changes.

Every function takes the caller's connection and writes nothing the caller did
not ask for, apart from the sticky host loss and a group's succession to the
seat, which are facts about the room and are recorded the first time they are
observed. `seated_host` answers the same without writing.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

from istota import db
from istota.lib import sqlite_util
from .speech_gate import DISPOSITIONS as _DISPOSITIONS
from .speech_gate import MODES as _SPEECH_MODES
from .speech_gate import normalize_disposition, normalize_mode

logger = logging.getLogger(__name__)

GUEST_REPLY_VALUES = ("off", "held", "direct")
OFF, HELD, DIRECT = GUEST_REPLY_VALUES

#: What `set_speech_mode` takes: a gate mode, or ``default`` to follow the
#: deployment's ``[speech_gate] mode`` again.
DEFAULT_SPEECH_MODE = "default"
SPEECH_MODE_VALUES = (*_SPEECH_MODES, DEFAULT_SPEECH_MODE)

#: What `set_disposition` takes: a disposition, or ``default`` to follow the
#: deployment's ``[speech_gate] disposition`` again.
DEFAULT_DISPOSITION = "default"
DISPOSITION_VALUES = (*_DISPOSITIONS, DEFAULT_DISPOSITION)

PRIVATE = "private"
PRINCIPALS = "principals"
MIXED = "mixed"

# D11: chosen per room at creation from the surface the room lives on. Any
# surface not named here takes the conservative answer.
_DEFAULT_GUEST_REPLY = {"talk": DIRECT, "web": DIRECT, "whatsapp": HELD, "email": HELD}


@dataclass(frozen=True)
class RoomPolicy:
    room_token: str
    host_user_id: str | None
    speech_mode: str | None
    guest_reply: str
    vetoed_by: int | None
    max_bot_turns_without_human: int
    vetoed_at: str | None = None
    veto_on_by: str | None = None
    announced_at: str | None = None
    disposition: str | None = None
    #: Whom the room was last told keep its group's material out, as JSON.
    audience_told: str | None = None


def default_guest_reply(surface: object) -> str:
    return _DEFAULT_GUEST_REPLY.get(surface if isinstance(surface, str) else "", HELD)


def effective_speech_mode(
    conn: sqlite3.Connection, room_token: str | None, deployment_mode: str,
) -> str:
    """The speech mode a room's unaddressed turns are decided by (D5).

    The room's own ``speech_mode`` when it names a mode; otherwise the
    deployment's, except that an email thread room never defaults to the
    classifier: speaking there is a reply-all to everyone on the thread, so
    only the bot in To makes it speak. `speech_mode_refusal` keeps a host from
    setting one there, so only a row written before ISSUE-640 can hold one.
    """
    if not room_token:
        return deployment_mode
    policy = get_policy(conn, room_token)
    own = normalize_mode(policy.speech_mode) if policy is not None else None
    if own:
        return own
    if normalize_mode(deployment_mode) == "classifier":
        room = db.get_room(conn, room_token)
        if room is not None and room.origin == "email":
            return "mention"
    return deployment_mode


def speech_mode_source(
    conn: sqlite3.Connection, room_token: str | None, deployment_mode: str,
) -> tuple[str, bool]:
    """``effective_speech_mode`` plus whether the room's own value chose it."""
    policy = get_policy(conn, room_token) if room_token else None
    own = normalize_mode(policy.speech_mode) if policy is not None else None
    return effective_speech_mode(conn, room_token, deployment_mode), own is not None


def own_disposition(policy: RoomPolicy | None) -> str | None:
    """The room's stored disposition, or None when it follows the deployment.

    An unrecognised stored value is ``reserved``, the narrower one, as an
    unrecognised deployment value is.
    """
    if policy is None or policy.disposition is None:
        return None
    if not str(policy.disposition).strip():
        return None
    return normalize_disposition(policy.disposition)


def effective_disposition(
    conn: sqlite3.Connection, room_token: str | None, deployment_value: object,
) -> str:
    """The disposition the classifier uses for this room (ISSUE-654): the
    room's own when set, else ``[speech_gate] disposition``."""
    return disposition_source(conn, room_token, deployment_value)[0]


def disposition_source(
    conn: sqlite3.Connection, room_token: str | None, deployment_value: object,
) -> tuple[str, bool]:
    """``effective_disposition`` plus whether the room's own value chose it."""
    policy = get_policy(conn, room_token) if room_token else None
    own = own_disposition(policy)
    if own is not None:
        return own, True
    return normalize_disposition(deployment_value), False


def classifier_in_use(conn: sqlite3.Connection, deployment_mode: str) -> bool:
    """Whether any room could be on the classifier: the deployment is, or a
    room opted in on its own (ISSUE-640).

    The classifier pre-passes ask this before anything per room, so a
    `mention` deployment with no opted-in room still costs no model call and
    no roster fetch, and one that has an opted-in room reaches the per-room
    check rather than returning before it.
    """
    if normalize_mode(deployment_mode) == "classifier":
        return True
    row = conn.execute(
        "SELECT 1 FROM room_policy "
        "WHERE LOWER(TRIM(speech_mode)) = 'classifier' LIMIT 1"
    ).fetchone()
    return row is not None


def _row_to_policy(row) -> RoomPolicy:
    return RoomPolicy(
        room_token=row["room_token"],
        host_user_id=row["host_user_id"],
        speech_mode=row["speech_mode"],
        guest_reply=row["guest_reply"],
        vetoed_by=row["vetoed_by"],
        max_bot_turns_without_human=int(row["max_bot_turns_without_human"]),
        vetoed_at=row["vetoed_at"],
        veto_on_by=row["veto_on_by"],
        announced_at=row["announced_at"],
        disposition=row["disposition"],
        audience_told=row["audience_told"],
    )


def get_policy(conn: sqlite3.Connection, room_token: str) -> RoomPolicy | None:
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    row = conn.execute(
        "SELECT * FROM room_policy WHERE room_token = ?", (room_token,),
    ).fetchone()
    return _row_to_policy(row) if row else None


def host_present(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    """Whether ``user_id`` is still in the room: a member, and not someone every
    one of whose participant rows has ended (they left the surface's roster).

    A member who hid the room is still in it: hiding is a view preference and
    keeps the membership. A dismissal without a member row is a hide from before
    it did, one `db._migrate_hidden_room_members` could not restore, and counts
    the same.
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    if not (db.is_room_member(conn, room_token, user_id)
            or db.is_room_dismissed(conn, room_token, user_id)):
        return False
    rows = conn.execute(
        "SELECT left_at FROM room_participants WHERE room_token = ? AND user_id = ?",
        (room_token, user_id),
    ).fetchall()
    return not rows or any(row["left_at"] is None for row in rows)


def in_room(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    """Whether ``user_id`` is in the room now, by its app's list.

    `host_present`, or on the list and yet to write. In a WhatsApp group's room
    WhatsApp's own rows decide first: somebody who left can still have a
    membership and a web presence (`transport.whatsapp.groups._departed`).
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    rows = conn.execute(
        "SELECT kind, user_id, surface, surface_ref, left_at FROM room_participants "
        "WHERE room_token = ? AND user_id = ?",
        (room_token, user_id),
    ).fetchall()
    on_whatsapp = [row["left_at"] is None for row in rows if row["surface"] == "whatsapp"]
    if on_whatsapp and not any(on_whatsapp):
        return False
    return host_present(conn, room_token, user_id) or any(
        row["left_at"] is None and row["kind"] == "guest" and _is_silent_user(conn, row)
        for row in rows)


def _first_present_member(conn: sqlite3.Connection, room: db.Room) -> str | None:
    if host_present(conn, room.token, room.user_id):
        return room.user_id
    rows = conn.execute(
        "SELECT user_id FROM room_members WHERE room_token = ? ORDER BY created_at, user_id",
        (room.token,),
    ).fetchall()
    for row in rows:
        if host_present(conn, room.token, row["user_id"]):
            return row["user_id"]
    return None


def ensure_policy(conn: sqlite3.Connection, room_token: str) -> RoomPolicy | None:
    """The room's policy, made now if it has none. None for no room.

    The host is fixed here, once: the creator if they are still in the room,
    else the first member who is.
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    policy = get_policy(conn, room_token)
    if policy is not None:
        return policy
    room = db.get_room(conn, room_token)
    if room is None:
        return None
    conn.execute(
        "INSERT OR IGNORE INTO room_policy (room_token, host_user_id, guest_reply) "
        "VALUES (?, ?, ?)",
        (room_token, _first_present_member(conn, room), default_guest_reply(room.origin)),
    )
    return get_policy(conn, room_token)


def current_host(conn: sqlite3.Connection, policy: RoomPolicy | None) -> str | None:
    """The host, or None when there is none. A host found to have left is
    cleared on the row, so a later return does not restore them (D14).

    In a room its group runs an owner takes an empty seat then and there. The
    seat empties in several places and an owner can turn up in as many ways
    (joining the room, being appointed, an account enabled again), and this is
    the one place all of them pass. Reading the host therefore writes; where
    the write cannot be made the answer is the same and the seat waits for the
    next read.
    """
    if policy is None:
        return None
    if db.is_group_run_room(db.get_room(conn, policy.room_token)):
        from istota.groups.rooms import succeed_host

        already_writing = conn.in_transaction
        try:
            return succeed_host(conn, policy.room_token)
        except sqlite3.OperationalError as exc:
            if not (sqlite_util.is_locked_error(exc) or sqlite_util.is_read_only_error(exc)):
                raise
            if not already_writing:
                # The refused write left a transaction open, and with it a
                # snapshot the caller's own next write could not get past.
                conn.rollback()
            logger.warning("room.host.not_recorded room=%s: %s", policy.room_token, exc)
            return seated_host(conn, policy.room_token)
    if not policy.host_user_id:
        return None
    if host_present(conn, policy.room_token, policy.host_user_id):
        return policy.host_user_id
    lose_host(conn, policy.room_token, policy.host_user_id)
    return None


def seated_host(
    conn: sqlite3.Connection, room_token: str, *, listed: Collection[str] | None = None,
) -> str | None:
    """The host `current_host` answers with, and nothing written.

    A room with no policy row answers the host `ensure_policy` would fix. In a
    room its group runs, a host who is gone, or who is no longer in the group,
    gives way to the owner next in line; with no owner to give way to, a host
    from outside the group keeps the seat. ``listed`` is `groups.rooms.next_host`'s.
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    room = db.get_room(conn, room_token)
    policy = get_policy(conn, room_token)
    if policy is not None:
        host = policy.host_user_id or None
        if host and not host_present(conn, room_token, host):
            host = None
    else:
        host = _first_present_member(conn, room) if room is not None else None
    if room is None or not db.is_group_run_room(room):
        return host
    if (host and room.group_id and db.is_group_member(conn, room.group_id, host)
            and in_room(conn, room_token, host)):
        return host
    from istota.groups.rooms import next_host

    return next_host(conn, room, listed) or host


def lose_host(conn: sqlite3.Connection, room_token: str, user_id: str) -> None:
    """Record that ``user_id`` no longer hosts the room (D14). Sticky."""
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    conn.execute(
        "UPDATE room_policy SET host_user_id = NULL "
        "WHERE room_token = ? AND host_user_id = ?",
        (room_token, user_id),
    )


def claim_host(conn: sqlite3.Connection, room_token: str, user_id: str) -> str:
    """``!room host``: a member claims a room with no host.

    Returns ``claimed``, ``already_host``, ``held_by_another`` (a present host
    is never displaced), ``not_a_member``, ``group_managed`` for anyone but a
    current owner where the group's owners decide, or ``number_on_hold`` for a
    WhatsApp number that takes no seat in a room its group runs
    (`groups.rooms.next_host`).
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    room = db.get_room(conn, room_token)
    if room is None or not _takes_part(conn, room, user_id):
        return "not_a_member"
    if _group_owner_refusal(conn, room, user_id):
        return "group_managed"
    policy = ensure_policy(conn, room_token)
    if policy is None:
        return "not_a_member"
    host = current_host(conn, policy)
    if host == user_id:
        return "already_host" if policy.host_user_id == user_id else "claimed"
    if host is not None:
        return "held_by_another"
    if db.is_group_run_room(room):
        from istota.transport.routing import is_whatsapp_group_room
        from istota.transport.whatsapp.identity import number_on_hold

        if is_whatsapp_group_room(conn, room_token) and number_on_hold(conn, user_id):
            return "number_on_hold"
        # A listed user who never wrote would lose the seat at the next read.
        db.add_room_member(conn, room_token, user_id)
    claimed = conn.execute(
        "UPDATE room_policy SET host_user_id = ? WHERE room_token = ? AND host_user_id IS NULL",
        (user_id, room_token),
    ).rowcount
    if claimed:
        # An offer to the group was the host's who is gone. Left open it would
        # count again once they came back and claimed the seat.
        conn.execute("UPDATE rooms SET run_offered_by = NULL WHERE token = ?", (room_token,))
    return "claimed" if claimed else "held_by_another"


NOT_A_MEMBER_REFUSAL = "Only a member of this room can change its settings."


def settings_refusal(conn: sqlite3.Connection, room_token: str, user_id: str) -> str | None:
    """Why ``user_id`` may not change this room's standing settings, or None.

    A room's name, model, effort and brain, and whether it is also a Talk
    conversation, apply to every member's turn. In a room more than one human
    reads they are therefore the host's, the same authority `!room guests`
    takes; in a private room the one member changes them freely.
    Per-member choices (a colour, hiding the room) and the room's notes are not
    settings: every member has those. In a room its group runs they are the
    group's current owners', at any headcount (`groups.rooms.owners_decide`).

    A room that reads as private is its host's while the host is present, a
    host who hid it included (`host_present`), and otherwise its one member's;
    never a non-member's (ISSUE-1242).
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    room = db.get_room(conn, room_token)
    if room is None:
        return None
    if _owners_decide(conn, room):
        return _group_owner_refusal(conn, room, user_id)
    if not db.room_is_shared(conn, room_token):
        policy = get_policy(conn, room_token)
        host = current_host(conn, policy) if policy is not None else _first_present_member(conn, room)
        if host == user_id:
            return None
        if not db.is_room_member(conn, room_token, user_id):
            return NOT_A_MEMBER_REFUSAL
        if host is None:
            return None
        return _host_only_refusal(host)
    host = current_host(conn, ensure_policy(conn, room_token))
    if host == user_id:
        return None
    if host is None:
        return (
            "This room has no host, so nobody can change its settings. A member "
            "claims it with `!room host`."
        )
    return _host_only_refusal(host)


def _host_only_refusal(host: str) -> str:
    return f"Only this room's host ({host}) can change its settings."


def _owners_decide(conn: sqlite3.Connection, room: db.Room | None) -> bool:
    from istota.groups.rooms import owners_decide

    return owners_decide(conn, room)


def _group_owner_refusal(conn: sqlite3.Connection, room: db.Room, user_id: str) -> str | None:
    """`groups.rooms.owner_settings_refusal` where the owners decide, else None."""
    from istota.groups.rooms import owner_settings_refusal

    return owner_settings_refusal(conn, room, user_id) if _owners_decide(conn, room) else None


def _takes_part(conn: sqlite3.Connection, room: db.Room, user_id: str) -> bool:
    """Who may claim or link the room: a member, and in a room its group runs
    whoever its app lists, since an owner there may not have written yet."""
    if db.is_group_run_room(room):
        return in_room(conn, room.token, user_id)
    return host_present(conn, room.token, user_id)


def guest_reply_refusal(conn: sqlite3.Connection, room_token: str, user_id: str) -> str | None:
    """Why ``user_id`` may not change how guests are answered here, or None.

    Host only, in a private room as in a shared one: the host is who a guest's
    turn runs as, so the choice is theirs. `!room guests` and the web PATCH
    both ask this. A group's owners decide instead (`groups.rooms.owners_decide`).
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    room = db.get_room(conn, room_token)
    if room is not None and _owners_decide(conn, room):
        return _group_owner_refusal(conn, room, user_id)
    policy = ensure_policy(conn, room_token)
    if policy is None:
        return "This room has no guest policy."
    if current_host(conn, policy) != user_id:
        return "Only this room's host can change how guests are answered."
    return None


def group_link_refusal(
    conn: sqlite3.Connection, room_token: str, user_id: str, group_id: str | None,
) -> str | None:
    """Why ``user_id`` may not link this room to ``group_id`` (None: unlink), or None.

    The link decides whose shared memory every member's turn carries, so it is
    a room setting and takes `settings_refusal`'s authority: the host in a room
    more than one human reads, the one member of a private room. Linking also
    needs the caller to be a current member of a live group;
    every refusal of the group reads the same, as `kv --group`'s does, so the
    command is not a way to learn which groups exist.

    A group-owned room refuses every change, its group's owners included:
    there the link is the membership, so changing it would hand the room's
    history to another audience.
    """
    from istota.groups.rooms import link_refusal

    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    room = db.get_room(conn, room_token)
    if room is None:
        return "This room isn't registered yet."
    if room.incognito:
        return "An incognito room cannot be linked to a group."
    if db.is_group_owned_room(room):
        return link_refusal(room)
    if not _takes_part(conn, room, user_id):
        return "Only a member of this room can link it to a group."
    refusal = settings_refusal(conn, room_token, user_id)
    if refusal:
        return refusal
    if group_id is None:
        return None
    if not (db.is_valid_group_id(group_id)
            and db.is_group_member(conn, group_id, user_id)):
        return f"You are not a member of group '{group_id}'."
    return None


def _stored_policy(conn: sqlite3.Connection, room_token: str) -> RoomPolicy:
    policy = get_policy(conn, room_token)
    if policy is None:
        raise ValueError("no such room")
    return policy


def set_guest_reply(conn: sqlite3.Connection, room_token: str, value: str) -> RoomPolicy:
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    if value not in GUEST_REPLY_VALUES:
        raise ValueError(f"guest_reply must be one of {GUEST_REPLY_VALUES}")
    policy = ensure_policy(conn, room_token)
    if policy is None:
        raise ValueError("no such room")
    conn.execute(
        "UPDATE room_policy SET guest_reply = ? WHERE room_token = ?", (value, room_token),
    )
    return _stored_policy(conn, room_token)


def speech_mode_refusal(conn: sqlite3.Connection, room_token: str, user_id: str) -> str | None:
    """Why ``user_id`` may not change when the bot speaks here, or None.

    Host only, like `guest_reply_refusal`. Refused outright in an email thread
    room, where speaking is a reply-all to everyone on the thread, so only the
    bot in To makes it speak. `!room speak`, `!room disposition` and the web
    PATCH all ask this, since the disposition is part of the same decision.
    A group's owners decide instead (`groups.rooms.owners_decide`).
    """
    from .scopes import is_email_thread_room

    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    if is_email_thread_room(conn, room_token):
        return (
            "This room is an email thread: I reply only when the mail is "
            "addressed to me, and that is not a setting."
        )
    room = db.get_room(conn, room_token)
    if room is not None and _owners_decide(conn, room):
        return _group_owner_refusal(conn, room, user_id)
    policy = ensure_policy(conn, room_token)
    if policy is None:
        return "This room has no speech setting."
    if current_host(conn, policy) != user_id:
        return "Only this room's host can change when I speak here."
    return None


def set_speech_mode(conn: sqlite3.Connection, room_token: str, value: str) -> RoomPolicy:
    """Set the room's own speech mode; ``default`` clears it (NULL), so the
    room follows ``[speech_gate] mode`` again."""
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    if value not in SPEECH_MODE_VALUES:
        raise ValueError(f"speech_mode must be one of {SPEECH_MODE_VALUES}")
    policy = ensure_policy(conn, room_token)
    if policy is None:
        raise ValueError("no such room")
    conn.execute(
        "UPDATE room_policy SET speech_mode = ? WHERE room_token = ?",
        (None if value == DEFAULT_SPEECH_MODE else value, room_token),
    )
    return _stored_policy(conn, room_token)


def set_disposition(conn: sqlite3.Connection, room_token: str, value: str) -> RoomPolicy:
    """Set the room's own disposition; ``default`` clears it (NULL), so the
    room follows ``[speech_gate] disposition`` again."""
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    if value not in DISPOSITION_VALUES:
        raise ValueError(f"disposition must be one of {DISPOSITION_VALUES}")
    policy = ensure_policy(conn, room_token)
    if policy is None:
        raise ValueError("no such room")
    conn.execute(
        "UPDATE room_policy SET disposition = ? WHERE room_token = ?",
        (None if value == DEFAULT_DISPOSITION else value, room_token),
    )
    return _stored_policy(conn, room_token)


def _is_silent_user(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Whether a ``guest`` row is an istota user on the app's list who has not
    written here yet.

    A roster sync records such a user as a guest because they have no member row
    until their first turn (`db.note_member_turn`), and they read the room all
    the same. A row keeps the ``user_id`` it was given, so a WhatsApp number is
    asked again: it may be on hold, or be somebody else's by now. An address on
    a mail thread is on no list.
    """
    if not row["user_id"]:
        return False
    if row["surface"] == "talk":
        # Anything but a Nextcloud account is listed as `<type>/<id>`.
        return "/" not in row["surface_ref"]
    if row["surface"] != "whatsapp":
        return False
    from istota.transport.whatsapp._types import WhatsAppUserIdentity
    from istota.transport.whatsapp.identity import acting_member

    return acting_member(
        conn, WhatsAppUserIdentity(
            bsuid="", wa_id=None, username=None, jid=row["surface_ref"],
        ),
    ) == row["user_id"]


def audience_class(
    conn: sqlite3.Connection, room_token: str, *, is_group_chat: bool = False,
) -> str:
    """Who reads a turn in this room now. A present guest makes it ``mixed``
    whatever else holds, a user who has not written yet does not
    (`_is_silent_user`); ``is_group_chat`` is the surface's own roster, which
    can say "group" before anyone is recorded."""
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    guests = conn.execute(
        "SELECT user_id, surface, surface_ref FROM room_participants "
        "WHERE room_token = ? AND kind = 'guest' AND left_at IS NULL",
        (room_token,),
    ).fetchall()
    if any(not _is_silent_user(conn, row) for row in guests):
        return MIXED
    if is_group_chat or guests or db.room_is_shared(conn, room_token):
        return PRINCIPALS
    return PRIVATE


def follow_on_audience(conn: sqlite3.Connection, task: "db.Task") -> str | None:
    """The audience of a task that repeats or continues ``task`` in its room.

    Who reads the room now, except that a private turn stays private: what
    follows from it can quote its steps (`!resume`), which nobody who joined
    since may see (#1418). A guest's turn keeps what was recorded, and so does
    one whose token names no room.
    """
    if (task.audience in (None, PRIVATE) or task.guest_participant_id is not None
            or not task.conversation_token):
        return task.audience
    token = db._canonical_room_token(conn, task.conversation_token, cross_surface=False)
    if db.get_room(conn, token) is None:
        return task.audience
    return audience_class(conn, token)


@dataclass(frozen=True)
class _PresentPeople:
    """A room's members and present participants, by what is known of them.
    All but ``users`` are `room_participants` ids."""
    users: frozenset[str]
    guests: tuple[int, ...]
    unmapped: tuple[int, ...]   # a principal row that stands for no known user
    agents: tuple[int, ...]


def _present_people(conn: sqlite3.Connection, room_token: str) -> _PresentPeople:
    """The one reading of who is in a room, for `room_readers` and
    `audience_gap`. Takes a canonical token.

    A WhatsApp number on hold is nobody known, however often its user wrote
    from it before. The user themselves stays a reader through their membership.
    """
    from istota.transport.whatsapp.identity import number_on_hold

    users = set(db.list_room_members(conn, room_token))
    guests: list[int] = []
    unmapped: list[int] = []
    agents: list[int] = []
    rows = conn.execute(
        "SELECT id, kind, user_id, surface, surface_ref FROM room_participants "
        "WHERE room_token = ? AND left_at IS NULL ORDER BY id",
        (room_token,),
    ).fetchall()
    for row in rows:
        if row["kind"] == "agent":
            agents.append(row["id"])
        elif row["kind"] == "guest":
            if _is_silent_user(conn, row):
                users.add(row["user_id"])
            else:
                guests.append(row["id"])
        elif row["user_id"] and not (
                row["surface"] == "whatsapp" and number_on_hold(conn, row["user_id"])):
            users.add(row["user_id"])
        else:
            unmapped.append(row["id"])
    return _PresentPeople(
        frozenset(users), tuple(guests), tuple(unmapped), tuple(agents))


@dataclass(frozen=True)
class RoomReaders:
    """Who reads a shared room now, for the room card (D7). Ids and a count only.

    Members are named by istota user id, which the operator assigns, and include
    a user on the app's list who has not written yet; guests are
    counted and never named, because a display name is text its owner chose and
    the card is in the system half.

    ``others`` counts the present participants that are neither: agents, and
    a principal row that stands for no known user (`_present_people`). The card does not show them;
    `audience_gap` says which they are and treats each as a reader who is not
    in the group.
    """
    members: tuple[str, ...]
    guests: int
    host: str | None
    others: int = 0


def room_readers(conn: sqlite3.Connection, room_token: str) -> RoomReaders:
    """Read-only. The host is `seated_host`: the one the next turn runs under,
    also where that owner's seat is not written yet."""
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    present = _present_people(conn, room_token)
    return RoomReaders(
        tuple(sorted(present.users)), len(present.guests), seated_host(conn, room_token),
        len(present.unmapped) + len(present.agents),
    )


@dataclass(frozen=True)
class AudienceGap:
    """Who keeps a group's material out of a room. The ids are
    `room_participants` rows."""
    users: tuple[str, ...]          # istota users in the room and not in the group
    unidentified: tuple[int, ...]   # people who match no istota user
    bots: tuple[int, ...]           # other agents
    list_unknown: bool              # the app's list changed and could not be read
    no_readers: bool                # nobody is recorded in the room


def audience_gap(
    conn: sqlite3.Connection, room_token: str, group_id: str,
) -> AudienceGap | None:
    """Why ``group_id``'s material may not be used in this room, or None when
    everyone who reads the room is in the group.

    About the room and the group's member list only. Whether the group is live
    and whether a task may carry it is `room_scopes.task_group_ids`'.
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    present = _present_people(conn, room_token)
    unidentified = present.guests + present.unmapped
    gap = AudienceGap(
        users=tuple(sorted(
            present.users - set(db.list_group_members(conn, group_id)))),
        unidentified=tuple(sorted(unidentified)),
        bots=present.agents,
        list_unknown=db.roster_unknown(conn, room_token),
        no_readers=not (present.users or unidentified),
    )
    if (gap.users or gap.unidentified or gap.bots or gap.list_unknown
            or gap.no_readers):
        return gap
    return None


def bot_turns_since_principal(conn: sqlite3.Connection, room_token: str) -> int:
    """Assistant turns in the room since a member last wrote one.

    A member is any row with an istota author; a guest's or an agent's turn
    carries none, so neither resets the count.
    """
    room_token = db._canonical_room_token(conn, room_token, cross_surface=False)
    row = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE room_token = ? AND role = 'assistant' "
        "AND id > COALESCE((SELECT MAX(id) FROM messages WHERE room_token = ? "
        "AND role = 'user' AND author_user_id IS NOT NULL), 0)",
        (room_token, room_token),
    ).fetchone()
    return int(row[0])
