"""The participant veto and the bot's announcement (multiplayer Stage 20).

D8: in a room more than one human reads, anyone, guest included, switches the
bot off with ``!<bot name> off`` — the bot's own name, so a guest who has never
heard of istota can guess it — or, on WhatsApp, by removing the bot's number.
D12: while a room is off nothing is recorded. Every surface asks
`is_vetoed` before it writes, and `transport.ingest.record_inbound` and
`classify_ahead` refuse as the backstop, so there is no transcript row, no
classifier call and no task. The room comes back on only when a member sends
``!<bot name> on`` **and** everyone who switched it off has agreed with their
own ``!<bot name> on`` or has left the room. Agreement is that act and nothing
else: a vetoer who goes quiet keeps the room off.

The vetoers are a set (`room_vetoes`), one row per person as
`db.audience_persons` spells them, so two people switching the bot off are two
objections and one agreeing does not overrule the other. Removal from a
WhatsApp group switches the room off with no vetoer row, since the roster frame
does not say who removed the bot; a member's ``on`` then suffices.

A member's ``on`` counts as a member's only when the surface authenticated who
sent it (`apply`'s ``authenticated``). A mail's From proves nothing, so on
email a member's ``on`` is their agreement as a vetoer and no more, and the
inbound poller hears a mail-borne ``on`` at all only from a sender the
receiving MTA authenticated; the member switches the room back on from the web
view. Nobody can leave an email thread, so every vetoer still has to agree. An email
veto is not answered on the thread, since any mail there is the
outbound gate's to hold; its notice is the room row the web view shows.

An email thread room or a WhatsApp group's room deleted while it is off leaves
its switch behind (`db._keep_switch`, #1381, #1403), so the bot stays off there.
The rules for `on` stay a live room's. With no web view left, the host's own is
`!room deleted on` in a private chat. A mail `on` is agreement only there too;
in a group any istota user's counts as a member's, since the group's next room
would make them one, and a vetoer who leaves the group no longer holds it. A
re-add after the bot was removed stays off until a member's `on`.

Pending work in the room is cancelled at the veto and a running task's answer
is dropped when it finishes (`task_room_vetoed`); progress it posted while
running stays.

Replies reach a room where the command was heard: Talk and WhatsApp post them
from the process that read the command. The web app cannot reach a WhatsApp
group (the bridge is the scheduler's), so it queues them (`queue_notice`).
The announcement: the first time a guest is in a room with a host, the bot
says once what it is, who it works for and how to switch it off.
`drain_room_notices`, a scheduler gate, posts both into Talk and WhatsApp, and
with them what `groups.room_notice` queues: why a room does not get its group's
notes. That one is dropped where the room is off by then, archived, or no longer
the group's, while an answer to the switch is posted all the same.
`post_queued_notices` is one room's, ahead of an answer going into it.

An email thread room is never announced (ISSUE-605). Mail from the bot's
address is from the bot, and a thread gains people on later messages who would
never see a notice sent once. What it carries instead, only when the operator
turns `[email] thread_disclosure_footer` on, is a plain line on every mail the
bot sends into the thread (`with_email_footer`), so nothing tracks whether the
thread was told.
"""

from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path
from dataclasses import dataclass

from istota import db
from istota.rooms import policy as room_policy
from istota.transport import participants
from istota.transport._types import ParticipantRef

logger = logging.getLogger(__name__)

OFF, ON = "off", "on"

ANNOUNCE_REFERENCE = "room-announce:"
NOTICE_REFERENCE = "room-veto:"
AUDIENCE_REFERENCE = "room-audience:"


@dataclass(frozen=True)
class VetoOutcome:
    """What one ``!<bot> off|on`` did.

    ``state``: ``off`` (switched off now), ``already_off``, ``on`` (switched
    back on), ``waiting`` (an ``on`` recorded, the room still off) or
    ``not_off``. ``text`` is the reply the surface posts into the room;
    ``reference`` keys that post (a Talk reference id, a WhatsApp ledger key).
    """

    state: str
    text: str
    reference: str


def parse_command(text: object, bot_name: object) -> str | None:
    """``off`` or ``on`` for ``!<bot name> off|on``, else None.

    The whole message, case-insensitive, with a trailing full stop or
    exclamation mark allowed; a name with spaces may be typed with or
    without them. Anything more is not the veto, so a sentence that happens to
    contain it is an ordinary turn.
    """
    if not isinstance(text, str) or not isinstance(bot_name, str):
        return None
    words = bot_name.split()
    if not words:
        return None
    name = r"\s*".join(re.escape(word) for word in words)
    match = re.fullmatch(
        rf"\s*!\s*{name}\s+(off|on)\s*[.!]?\s*", text, flags=re.IGNORECASE,
    )
    return match.group(1).lower() if match else None


def command_word(config) -> str:
    """The name as typed after ``!``: the bot's name, lowercased, no spaces."""
    return "".join((getattr(config, "bot_name", "") or "").split()).lower() or "bot"


def _bot(config) -> str:
    from istota.confirmations import flatten

    return flatten(getattr(config, "bot_name", "") or "") or "The assistant"


def _person(ref: ParticipantRef) -> str:
    return f"u:{ref.user_id}" if ref.user_id else f"{ref.surface}:{ref.surface_ref}"


def is_vetoed(conn, room_token: str | None) -> bool:
    """Whether the room is switched off. ``room_token`` is the canonical token."""
    if not room_token:
        return False
    row = conn.execute(
        "SELECT vetoed_at FROM room_policy WHERE room_token = ?", (room_token,),
    ).fetchone()
    return row is not None and row["vetoed_at"] is not None


def switched_off(conn, room_token: str | None) -> dict | None:
    """When a room was switched off and by whom, or None while it is on.

    ``vetoers`` are the rows of ``room_vetoes`` in the order they switched it
    off, each with its user id or the guest's display name and whether they
    have since agreed. Empty for a WhatsApp group the bot was removed from,
    since the roster frame does not say who removed it.
    """
    if not room_token:
        return None
    row = conn.execute(
        "SELECT vetoed_at FROM room_policy WHERE room_token = ?", (room_token,),
    ).fetchone()
    if row is None or row["vetoed_at"] is None:
        return None
    vetoers = [
        {
            "user_id": r["person"][2:] if r["person"].startswith("u:") else None,
            "display_name": r["display_name"],
            "agreed": r["agreed_at"] is not None,
        }
        for r in conn.execute(
            "SELECT v.person, v.agreed_at, p.display_name FROM room_vetoes v "
            "LEFT JOIN room_participants p ON p.id = v.participant_id "
            "WHERE v.room_token = ? ORDER BY v.vetoed_at, v.rowid",
            (room_token,),
        )
    ]
    return {"at": row["vetoed_at"], "vetoers": vetoers}


def is_vetoed_ref(conn, surface: str, surface_ref: str) -> bool:
    """`is_vetoed` for a surface's own ref (a Talk token, a group JID)."""
    token = db.resolve_room_token(conn, surface, surface_ref) or surface_ref
    return is_vetoed(conn, token)


def switched_off_talk_rooms(conn, user_id: str) -> list[str]:
    """The Talk refs of ``user_id``'s own rooms that are switched off.

    For a search across rooms to say what it left out (#1366). Read from the
    registry and never from the hits: saying that a hit was dropped would say
    the words were written there.
    """
    from istota.rooms.scopes import is_current_member

    return sorted(
        ref for token, ref in db.talk_refs_for_member(conn, user_id).items()
        if is_vetoed(conn, token) and is_current_member(conn, token, user_id)
    )


def task_room_vetoed(conn, task) -> bool:
    """Whether the room a task's answer would land in has been switched off.

    A member's private room is never off; a shared room it is linked to being
    off does not silence it.
    """
    token = getattr(task, "conversation_token", None)
    if not token:
        return False
    if db.get_room(conn, token) is None:
        token = db.find_room_token_by_ref(conn, token)
    return is_vetoed(conn, token)


def write_notice(conn, room_token: str, text: str, reference: str) -> None:
    """The notice as the room's own system row, which web chat shows."""
    if db.get_room(conn, room_token) is None:
        return
    db.add_message(conn, room_token, role="system", body=text,
                   origin_surface="web", delivery_reference=reference)


def _cancel_queued(conn, room_token: str) -> None:
    """Work queued in the room before the veto would answer into it after."""
    refs = db.room_ref_tokens(conn, room_token)
    placeholders = ", ".join("?" for _ in refs)
    for row in conn.execute(
        f"SELECT id FROM tasks WHERE status = 'pending' "
        f"AND conversation_token IN ({placeholders})",
        refs,
    ).fetchall():
        db.cancel_task(conn, row["id"])
        db.log_task(conn, row["id"], "info", "Cancelled: the room was switched off")


def way_back(config) -> str:
    word = command_word(config)
    return (
        f"To switch it back on, a member of the room sends `!{word} on`, and "
        f"everyone who switched it off agrees by sending `!{word} on` too."
    )


def apply(
    conn, config, *, room_token: str, author: ParticipantRef, verb: str,
    authenticated: bool = True,
) -> VetoOutcome | None:
    """Apply ``!<bot> off|on`` from ``author``, on the caller's connection.

    None when it is not a veto here: no such room, a bot author,
    or a room only one human reads (D8 is about the people who did not choose
    the bot, and a private room has none). The caller then treats the text as
    it would any other. Writes the author's participant row, as recording
    their turn would have, so the vetoer is on record as present.

    With the room deleted, only a switch it left behind can be changed.
    """
    if verb not in (OFF, ON):
        return None
    if db.get_room(conn, room_token) is None:
        return _apply_after_delete(conn, config, room_token, author, verb,
                                   authenticated=authenticated)
    kind = participants.classify(conn, config, room_token, author)
    if kind == participants.AGENT:
        return None
    # A room that is off stays answerable after its vetoers leave, which is
    # exactly when it may have become private.
    if (kind == participants.PRINCIPAL and not is_vetoed(conn, room_token)
            and room_policy.audience_class(conn, room_token) == room_policy.PRIVATE):
        return None
    participant_id = None
    if author.surface_ref:
        participant_id = db.upsert_room_participant(
            conn, room_token=room_token, surface=author.surface,
            surface_ref=author.surface_ref, kind=kind, user_id=author.user_id,
            display_name=author.display_name,
        )
    policy = room_policy.ensure_policy(conn, room_token)
    if policy is None:
        return None
    reference = f"{NOTICE_REFERENCE}{uuid.uuid4().hex}"
    if verb == OFF:
        return _switch_off(conn, config, policy, _person(author), participant_id,
                           reference)
    return _switch_on(conn, config, policy, _person(author),
                      member=kind == participants.PRINCIPAL and authenticated,
                      user_id=author.user_id, reference=reference)


def deleted_rooms(conn, user_id: str) -> list[dict]:
    """``user_id``'s email threads and WhatsApp groups still switched off after
    their room was deleted, oldest switch first: ``token``, ``surface``, ``at``,
    ``subject`` (a thread's, while the mail ledger has it) and ``waiting``, the
    vetoers yet to agree."""
    found = []
    for row in conn.execute(
        "SELECT p.room_token, p.vetoed_at, b.surface FROM room_policy p "
        "JOIN room_bindings b ON b.room_token = p.room_token "
        "WHERE p.host_user_id = ? AND p.vetoed_at IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM rooms r WHERE r.token = p.room_token) "
        "ORDER BY p.vetoed_at, p.room_token", (user_id,),
    ).fetchall():
        token = row["room_token"]
        subject = conn.execute(
            "SELECT subject FROM processed_emails WHERE thread_id = ? "
            "AND subject IS NOT NULL ORDER BY id LIMIT 1", (token,),
        ).fetchone()
        found.append({"token": token, "surface": row["surface"], "at": row["vetoed_at"],
                      "subject": subject["subject"] if subject else None,
                      "waiting": _outstanding(conn, token)})
    return found


def kept_switch(conn, room_token: str | None):
    """The policy a deleted room left behind (`db._keep_switch`), or None.

    Its ``vetoed_at`` is NULL for a WhatsApp group that was switched on again
    and has no new room yet.
    """
    if not room_token or db.get_room(conn, room_token) is not None:
        return None
    return room_policy.get_policy(conn, room_token)


def _outstanding(conn, token: str) -> list[str]:
    """The vetoers whose agreement the room still waits for, oldest first.

    Someone who left the room has agreed. Nobody leaves an email thread, and
    what is kept of a deleted one spells its people another way.
    """
    vetoers = [row["person"] for row in conn.execute(
        "SELECT person FROM room_vetoes WHERE room_token = ? AND agreed_at IS NULL "
        "ORDER BY vetoed_at, rowid", (token,),
    )]
    if (db.get_room(conn, token) is None
            and db.get_room_binding(conn, token, "email") is not None):
        return vetoers
    present = db.audience_persons(conn, token)
    return [person for person in vetoers if person in present]


def _apply_after_delete(
    conn, config, room_token: str, author: ParticipantRef, verb: str, *,
    authenticated: bool,
) -> VetoOutcome | None:
    """`apply` for a room deleted while switched off (#1381, #1403)."""
    policy = kept_switch(conn, room_token)
    if policy is None or participants.is_the_bot(config, author):
        return None
    in_group = (author.surface == "whatsapp"
                and db.get_room_binding(conn, room_token, "whatsapp") is not None)
    if policy.vetoed_at is None and not in_group:
        return None
    if in_group:
        author = ParticipantRef(
            surface=author.surface, user_id=author.user_id,
            surface_ref=db.switch_person_digest(room_token, author.surface_ref),
        )
        if verb == OFF:
            db.upsert_room_participant(
                conn, room_token=room_token, surface=author.surface,
                surface_ref=author.surface_ref, kind=participants.GUEST,
                user_id=author.user_id, acknowledged=True,
            )
        elif author.user_id:
            db.bind_room_participant_user(
                conn, room_token, surface=author.surface,
                surface_ref=author.surface_ref, user_id=author.user_id,
            )
    reference = f"{NOTICE_REFERENCE}{uuid.uuid4().hex}"
    if verb == OFF:
        return _switch_off(conn, config, policy, _person(author), None, reference)
    member = bool(author.user_id) and (in_group or author.user_id == policy.host_user_id)
    return _switch_on(conn, config, policy, _person(author),
                      member=member and authenticated, user_id=author.user_id,
                      reference=reference)


def _switch_off(conn, config, policy, person: str, participant_id, reference: str):
    token = policy.room_token
    conn.execute(
        "INSERT INTO room_vetoes (room_token, person, participant_id) VALUES (?, ?, ?) "
        "ON CONFLICT (room_token, person) DO UPDATE SET agreed_at = NULL, "
        "participant_id = excluded.participant_id",
        (token, person, participant_id),
    )
    conn.execute(
        "UPDATE room_policy SET vetoed_at = COALESCE(vetoed_at, datetime('now')), "
        "vetoed_by = COALESCE(vetoed_by, ?), veto_on_by = NULL WHERE room_token = ?",
        (participant_id, token),
    )
    if policy.vetoed_at is None:
        from istota.location.sharing import invalidate_room_location_shares
        invalidate_room_location_shares(conn, token, reason="room_off")
    _cancel_queued(conn, token)
    if policy.vetoed_at is not None:
        return VetoOutcome(
            "already_off",
            f"{_bot(config)} is already switched off in this room. {way_back(config)}",
            reference,
        )
    text = (f"{_bot(config)} is now switched off in this room and records "
            f"nothing here. {way_back(config)}")
    write_notice(conn, token, text, reference)
    logger.info("room %s switched off", token)
    return VetoOutcome(OFF, text, reference)


def _switch_on(conn, config, policy, person: str, *, member: bool,
               user_id: str | None, reference: str):
    token = policy.room_token
    bot = _bot(config)
    if policy.vetoed_at is None:
        return VetoOutcome("not_off", f"{bot} is not switched off in this room.",
                           reference)
    conn.execute(
        "UPDATE room_vetoes SET agreed_at = datetime('now') "
        "WHERE room_token = ? AND person = ?",
        (token, person),
    )
    if member:
        conn.execute("UPDATE room_policy SET veto_on_by = ? WHERE room_token = ?",
                     (user_id, token))
    current = room_policy.get_policy(conn, token)
    asked_by = current.veto_on_by if current is not None else None
    outstanding = _outstanding(conn, token)
    if asked_by and not outstanding:
        conn.execute("DELETE FROM room_vetoes WHERE room_token = ?", (token,))
        conn.execute(
            "UPDATE room_policy SET vetoed_at = NULL, vetoed_by = NULL, "
            "veto_on_by = NULL WHERE room_token = ?",
            (token,),
        )
        text = f"{bot} is back on in this room."
        write_notice(conn, token, text, reference)
        if db.get_room(conn, token) is None:
            if db.get_room_binding(conn, token, "whatsapp") is None:
                db.drop_kept_switch(conn, token)
            else:
                # The group keeps its binding and policy, for this answer and
                # for an `off` that comes before its next room does
                # (`groups._register` drops them).
                conn.execute("DELETE FROM room_participants WHERE room_token = ?", (token,))
        logger.info("room %s switched back on", token)
        return VetoOutcome(ON, text, reference)
    word = command_word(config)
    missing = []
    if not asked_by:
        missing.append(f"a member of the room sends `!{word} on`")
    if outstanding:
        missing.append(f"everyone who switched it off agrees by sending `!{word} on`")
    return VetoOutcome(
        "waiting", f"Noted. {bot} stays off until {' and '.join(missing)}.", reference,
    )


def switch_off_by_removal(conn, room_token: str, *, own_leaving: bool = False) -> None:
    """The bot was removed from the room's WhatsApp group (D8).

    The roster frame does not name who removed it, so there is no vetoer row
    and a member's ``on`` brings the room back once the bot is re-added.
    ``own_leaving`` is the bot having left with the host (D14): what was
    waiting ends all the same, and the switch stays as it was.
    """
    policy = room_policy.ensure_policy(conn, room_token)
    if policy is None:
        return
    if policy.vetoed_at is None:
        from istota.location.sharing import invalidate_room_location_shares
        invalidate_room_location_shares(conn, room_token, reason="room_off")
    if not own_leaving:
        conn.execute(
            "UPDATE room_policy SET vetoed_at = COALESCE(vetoed_at, datetime('now')), "
            "veto_on_by = NULL WHERE room_token = ?",
            (room_token,),
        )
    _cancel_queued(conn, room_token)


# ---------------------------------------------------------------------------
# The announcement
# ---------------------------------------------------------------------------


def _host(conn, room_token: str) -> str | None:
    return room_policy.room_readers(conn, room_token).host


def needs_announcement(conn, room_token: str) -> bool:
    """A guest is in the room, it has a host, and nobody has been told yet.

    Never for an email thread room (ISSUE-605): its disclosure, when the
    operator wants one, is the footer on every mail.
    """
    room = db.get_room(conn, room_token)
    if room is None or room.archived:
        return False
    if db.get_room_binding(conn, room_token, "email") is not None:
        return False
    policy = room_policy.get_policy(conn, room_token)
    if policy is not None and (policy.announced_at or policy.vetoed_at):
        return False
    readers = room_policy.room_readers(conn, room_token)
    return readers.guests > 0 and readers.host is not None


ANNOUNCEMENT_FILE = "room-announcement.md"
_ANNOUNCEMENT_OPENING_MAX = 800

# In the default persona's voice (`config/persona.md`). An operator with a
# different persona overrides it with `config/room-announcement.md`.
DEFAULT_ANNOUNCEMENT_OPENING = (
    "Hello. I'm {BOT_NAME}, this room's resident octopus. I work for the members "
    "here: when one of you asks me something, I act for you, with your own access "
    "and no one else's. I read along so I can help when asked."
)


def _announcement_opening(config) -> str:
    """The operator's opening from `config/`, else the default.

    Read from the deployment's config directory and never from a user's
    workspace: a user's files are writable from their sandbox, and this is read
    by everyone in a room that user may not host.
    """
    skills_dir = getattr(config, "skills_dir", None)
    if skills_dir is not None:
        try:
            text = (Path(skills_dir).parent / ANNOUNCEMENT_FILE).read_text()
        except (OSError, UnicodeDecodeError, ValueError):
            text = ""
        if text.strip():
            return text
    return DEFAULT_ANNOUNCEMENT_OPENING


def _one_line(text: str, limit: int) -> str:
    """Whitespace collapsed, every line break Python knows included, then capped
    on a word boundary. Markup is kept: it is the operator's own text."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] or text[:limit]
    return f"{cut}…"


def _guest_sentence(conn, room_token: str, who: str) -> str:
    """What happens to a guest's message, from the room's `guest_reply`."""
    policy = room_policy.get_policy(conn, room_token)
    if policy is not None:
        mode = policy.guest_reply
    else:
        room = db.get_room(conn, room_token)
        mode = room_policy.default_guest_reply(room.origin if room else None)
    if mode == room_policy.OFF:
        return "Messages from anyone else I record but don't answer."
    if mode == room_policy.DIRECT:
        return (f"Anyone else I answer on {who}'s behalf, since it's their room, "
                "and for them I'll do nothing beyond a reply.")
    return (f"Anyone else I answer on {who}'s behalf, since it's their room: {who} "
            "sees each of those replies before I post it, and I'll do nothing "
            "beyond it.")


def _announcement_closing(conn, config, room_token: str) -> str:
    """The off switch and the way back. Fixed, so an opening cannot drop it."""
    word = command_word(config)
    how = f"send `!{word} off`"
    if db.get_room_binding(conn, room_token, "whatsapp") is not None:
        how += " (or remove my number from the group)"
    return (
        f"If you'd rather I didn't, {how} and I'll record nothing here until a "
        f"member sends `!{word} on` and everyone who switched me off agrees."
    )


def announcement_text(conn, config, room_token: str) -> str:
    """The announcement: an overridable opening, then two fixed sentences.

    The opening says who the bot is; the guest sentence and the closing are
    facts about the room (its `guest_reply`, its off switch) and always render.
    The whole is one line, so an opening cannot forge a closing of its own.
    """
    host = _host(conn, room_token)
    user = getattr(config, "users", {}).get(host) if host else None
    from istota.confirmations import flatten

    who = flatten(getattr(user, "display_name", None) or host or "") or "this room's host"
    opening = (
        _announcement_opening(config)
        .replace("{BOT_NAME}", _bot(config))
        .replace("{BOT_DIR}", getattr(config, "bot_dir_name", "") or "")
        .replace("{HOST}", who)
    )
    opening = _one_line(opening, _ANNOUNCEMENT_OPENING_MAX)
    guest = _guest_sentence(conn, room_token, who)
    return f"{opening} {guest} {_announcement_closing(conn, config, room_token)}"


def _claim_announcements(config, limit: int) -> list[dict]:
    from istota.relay.requests import write_transaction

    claims: list[dict] = []
    with db.get_db(config.db_path) as conn:
        due = [row[0] for row in conn.execute(
            "SELECT DISTINCT p.room_token FROM room_participants p "
            "JOIN rooms r ON r.token = p.room_token "
            "LEFT JOIN room_policy rp ON rp.room_token = p.room_token "
            "WHERE p.kind = 'guest' AND p.left_at IS NULL AND NOT r.archived "
            "AND (rp.room_token IS NULL OR "
            "(rp.announced_at IS NULL AND rp.vetoed_at IS NULL "
            " AND rp.host_user_id IS NOT NULL)) "
            "AND NOT EXISTS (SELECT 1 FROM room_bindings b WHERE "
            "b.room_token = p.room_token AND b.surface = 'email') "
            "ORDER BY p.room_token",
        ).fetchall()]
        # The query is looser than `needs_announcement`, so `limit` counts
        # claims, not candidates: rooms that cannot be announced yet (no host
        # present) would otherwise fill it every tick (ISSUE-1201). They are
        # skipped on a read, so they cost no write lock.
        for token in due:
            if len(claims) >= limit:
                break
            if not needs_announcement(conn, token):
                continue
            with write_transaction(conn):
                if not needs_announcement(conn, token):
                    continue
                room = db.get_room(conn, token)
                if room is None:
                    continue
                room_policy.ensure_policy(conn, token)
                claimed = conn.execute(
                    "UPDATE room_policy SET announced_at = datetime('now') "
                    "WHERE room_token = ? AND announced_at IS NULL",
                    (token,),
                ).rowcount
                if not claimed:
                    continue
                text = announcement_text(conn, config, token)
                reference = ANNOUNCE_REFERENCE + token
                write_notice(conn, token, text, reference)
                talk = db.get_room_binding(conn, token, "talk")
                whatsapp = db.get_room_binding(conn, token, "whatsapp")
                claims.append({
                    "token": token, "text": text, "reference": reference,
                    "talk_ref": talk.surface_ref if talk else None,
                    "whatsapp": whatsapp is not None,
                    "owner": _host(conn, token) or room.user_id,
                })
    return claims


async def push_to_room(config, *, room_token: str, text: str, reference: str,
                       talk_ref: str | None, whatsapp: bool, owner: str) -> None:
    """Post a notice into the room's Talk conversation and WhatsApp group.

    The canonical row is the caller's, already written. Each leg is
    best-effort: a failed post is logged, and the row stands for the room.
    """
    if talk_ref:
        from istota.transport.talk import TalkTransport
        try:
            await TalkTransport(config).deliver(talk_ref, text, reference_id=reference)
        except Exception as exc:  # noqa: BLE001 — the row is the notice
            logger.warning("room %s: Talk notice failed: %s", room_token, exc)
    if whatsapp:
        from istota.transport.whatsapp.outbound import deliver_whatsapp
        try:
            await deliver_whatsapp(config, logical_key=reference, user_id=owner,
                                   text=text, group_room=room_token)
        except Exception as exc:  # noqa: BLE001 — the row is the notice
            logger.warning("room %s: WhatsApp notice failed: %s", room_token, exc)


def queue_notice(conn, room_token: str, text: str, reference: str) -> None:
    """Owe the room's Talk conversation and WhatsApp group a notice.

    For a process that cannot post there itself: the web app holds no
    WhatsApp bridge (it is the scheduler's), and a send from it would settle
    the ledger row `failed` for good. And for a caller inside a transaction,
    where nothing may be sent. `drain_room_notices` posts it.
    """
    if (db.get_room_binding(conn, room_token, "talk") is None
            and db.get_room_binding(conn, room_token, "whatsapp") is None):
        return
    conn.execute(
        "INSERT OR IGNORE INTO room_notices (room_token, body, reference) VALUES (?, ?, ?)",
        (room_token, text, reference),
    )


def owes_notice(conn, room_token: str) -> bool:
    """Whether a queued notice for the room is still to be posted."""
    return conn.execute(
        "SELECT 1 FROM room_notices WHERE room_token = ? AND posted_at IS NULL LIMIT 1",
        (room_token,),
    ).fetchone() is not None


def _still_told(conn, room: db.Room) -> bool:
    """Whether the room may still hear why its group's material stays out."""
    return (db.is_group_run_room(room) and not room.archived
            and not is_vetoed(conn, room.token))


def _claim_notices(config, limit: int, room_token: str | None = None) -> list[dict]:
    from istota.relay.requests import write_transaction

    one_room = "" if room_token is None else "AND room_token = ? "
    params = (limit,) if room_token is None else (room_token, limit)
    claims: list[dict] = []
    with db.get_db(config.db_path) as conn:
        with write_transaction(conn):
            rows = conn.execute(
                "SELECT id, room_token, body, reference FROM room_notices "
                f"WHERE posted_at IS NULL {one_room}ORDER BY id LIMIT ?",
                params,
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE room_notices SET posted_at = datetime('now') WHERE id = ?",
                    (row["id"],),
                )
                room = db.get_room(conn, row["room_token"])
                if room is None:
                    continue
                if row["reference"].startswith(AUDIENCE_REFERENCE) and not _still_told(conn, room):
                    # The room never heard it, so it is due again if the room comes back.
                    db.clear_audience_told(conn, room.token)
                    continue
                talk = db.get_room_binding(conn, room.token, "talk")
                claims.append({
                    "token": room.token, "text": row["body"],
                    "reference": row["reference"],
                    "talk_ref": talk.surface_ref if talk else None,
                    "whatsapp": db.get_room_binding(conn, room.token, "whatsapp")
                    is not None,
                    "owner": _host(conn, room.token) or room.user_id,
                })
    return claims


async def drain_room_notices(config, *, limit: int = 20) -> int:
    """Post queued notices, then announce the bot wherever it is owed.

    Both are claimed before they are posted, so each goes out at most once.
    Returns how many were posted.
    """
    import asyncio

    claims = await asyncio.to_thread(_claim_notices, config, limit)
    claims += await asyncio.to_thread(_claim_announcements, config, limit)
    return await _post(config, claims)


async def post_queued_notices(config, room_token: str, *, limit: int = 20) -> int:
    """`drain_room_notices` for one room's queue alone, for a caller about to
    post an answer there."""
    import asyncio

    return await _post(config, await asyncio.to_thread(_claim_notices, config, limit, room_token))


async def _post(config, claims: list[dict]) -> int:
    for claim in claims:
        await push_to_room(config, room_token=claim["token"], text=claim["text"],
                           reference=claim["reference"], talk_ref=claim["talk_ref"],
                           whatsapp=claim["whatsapp"], owner=claim["owner"])
    return len(claims)


def _host_name(conn, config, room_token: str) -> str:
    from istota.confirmations import flatten

    host = _host(conn, room_token)
    user = getattr(config, "users", {}).get(host) if host else None
    return flatten(getattr(user, "display_name", None) or host or "") or "this thread's host"


def email_footer(conn, config, room_token: str | None) -> str | None:
    """The disclosure line for a mail into an email thread room, or None.

    None unless the operator turned `[email] thread_disclosure_footer` on and
    the room is bound to an email thread. No persona voice: a fact about who
    wrote the mail and how to stop it.
    """
    email_config = getattr(config, "email", None)
    if not room_token or not getattr(email_config, "thread_disclosure_footer", False):
        return None
    binding = db.get_room_binding(conn, room_token, "email")
    if binding is None:
        return None
    from istota.transport.email.private_room import is_private_email_ref

    room = db.get_room(conn, room_token)
    # The user's private email room: its mail goes to the user alone.
    if room is not None and is_private_email_ref(binding.surface_ref, room.user_id):
        return None
    return (
        f"Written by {_bot(config)}, an AI assistant, for "
        f"{_host_name(conn, config, room_token)}. {_footer_switch(config)}"
    )


def _footer_switch(config) -> str:
    return (f"To stop it replying on this thread, reply with "
            f"`!{command_word(config)} off` as the first line.")


def with_email_footer(conn, config, room_token: str | None, body: str) -> str:
    """``body`` with the disclosure footer after it, when one is due.

    Recognised by its fixed second sentence at the end of the body, so a held
    proposal whose preview already carries it is not footed twice when it is
    sent, even if the host's display name changed in between. The end, not
    anywhere: a sentence a guest steered into the answer must not stand in for
    the real footer.
    """
    footer = email_footer(conn, config, room_token)
    if not footer or body.rstrip().endswith(_footer_switch(config)):
        return body
    return f"{body}\n\n--\n{footer}"


__all__ = [
    "AUDIENCE_REFERENCE",
    "VetoOutcome",
    "announcement_text",
    "apply",
    "command_word",
    "deleted_rooms",
    "drain_room_notices",
    "is_vetoed",
    "is_vetoed_ref",
    "kept_switch",
    "email_footer",
    "needs_announcement",
    "owes_notice",
    "parse_command",
    "post_queued_notices",
    "push_to_room",
    "queue_notice",
    "switch_off_by_removal",
    "task_room_vetoed",
    "with_email_footer",
    "write_notice",
]
