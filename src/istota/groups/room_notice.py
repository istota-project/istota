"""Why a room does not get its group's notes and files, in words for the room.

Fixed text, never the model's: templates in `i18n.registry`, filled in here.
The bot says it in front of everyone in the room and as its own words, so a
name somebody chose for themselves in the app is shown only when it can neither
act nor identify (`usable_name`).

A room its group runs is told once per change (`tell_audience`, asked for every
turn that gets a task): `room_policy.audience_told` holds whom it was last told
about, and a notice is due when somebody in the way is not among them. The answer
to a handover gives the reason too and marks nothing, since on WhatsApp and from
web chat it reaches the caller alone.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
import uuid
from functools import partial

from istota import db
from istota.groups.rooms import display_names
from istota.i18n.languages import ENGLISH, language_for
from istota.i18n.render import render
from istota.rooms import policy as room_policy
from istota.rooms import veto as room_veto
from istota.rooms.policy import AudienceGap
from istota.transport.participants import flatten_label

logger = logging.getLogger(__name__)

#: How many people one message names.
MAX_NAMES = 3

# `{` is Talk's own spelling of a mention. A round bracket makes no link
# without a square one, and people do write "Dana (work)".
_ACTS = re.compile(r"[@\[\]{}`]|://|\bwww\.|[^\W_]\.[^\W\d_]{2,}")
_NUMBER = re.compile(r"\d(?:[\s().+/-]*\d){5}")
_DIRECTION_CONTROLS = {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}


def usable_name(value: object) -> str | None:
    """``value`` as one short line the bot can say, or None.

    None for a name that could notify somebody, become a link, turn the text
    around it, or that reads as an address or a phone number.
    """
    name = flatten_label(value)
    # Compatibility forms count as what they look like: a full-width `@`.
    read_as = unicodedata.normalize("NFKC", name)
    if _ACTS.search(read_as) or _NUMBER.search(read_as):
        return None
    if any(unicodedata.bidirectional(char) in _DIRECTION_CONTROLS for char in name):
        return None
    if not any(unicodedata.category(char)[0] in "LNPS" for char in name):
        return None
    return name


def group_name(conn: sqlite3.Connection, group_id: str | None) -> str:
    """The group as the bot names it in a room."""
    group = db.get_group(conn, group_id, include_archived=True) if group_id else None
    return usable_name((group or {}).get("display_name")) or group_id or ""


def gap_names(
    conn: sqlite3.Connection, config, gap: AudienceGap,
) -> tuple[list[str], list[str]]:
    """Whom of ``gap`` one message may name: its users, then the people nobody
    here can match, at most `MAX_NAMES` between them."""
    profile_name = display_names(config)
    users = [usable_name(profile_name(user)) or usable_name(user) for user in gap.users]
    guests = [usable_name(name) for name in _participant_names(conn, gap.unidentified)]
    named = [name for name in users if name][:MAX_NAMES]
    return named, [name for name in guests if name][:MAX_NAMES - len(named)]


def gap_view(conn: sqlite3.Connection, config, gap: AudienceGap | None) -> dict | None:
    """``gap`` for the web app's room settings: names and counts, no ids."""
    if gap is None:
        return None
    users, guests = gap_names(conn, config, gap)
    return {
        "users": {"names": users, "count": len(gap.users)},
        "guests": {"names": guests, "count": len(gap.unidentified)},
        "bots": len(gap.bots),
        "list_unknown": gap.list_unknown,
    }


def audience_text(
    conn: sqlite3.Connection, config, group_id: str, gap: AudienceGap, *,
    language: str = ENGLISH,
) -> str | None:
    """Why ``group_id``'s notes and files are not used in a room with ``gap``.

    The first reason carries the message and the others follow as sentences:
    users who are not in the group, then people nobody here can match, then
    another bot. None when nobody is in the way, only a list that could not be
    read or one with nobody on it.
    """
    say = partial(render, conn, language)
    group = group_name(conn, group_id)
    named_users, named_guests = gap_names(conn, config, gap)

    sentences: list[str] = []
    if gap.users and not named_users:
        sentences.append(say("room_audience.user.unnamed", group=group))
    elif len(gap.users) == 1:
        sentences.append(say("room_audience.user.one", group=group, name=named_users[0]))
    elif gap.users:
        sentences.append(say("room_audience.user.many", group=group,
                             names=_listed(say, named_users, len(gap.users))))
    if gap.unidentified:
        names = _listed(say, named_guests, len(gap.unidentified))
        if sentences:
            sentences.append(say("room_audience.also.guest_named", names=names) if names
                             else say("room_audience.also.guest_unnamed"))
        else:
            sentences.append(say("room_audience.guest.named", group=group, names=names) if names
                             else say("room_audience.guest.unnamed", group=group))
    if gap.bots:
        sentences.append(say("room_audience.also.bot") if sentences
                         else say("room_audience.bot", group=group))
    return " ".join(sentences) or None


def tell_audience(conn: sqlite3.Connection, config, room_token: str) -> None:
    """Tell a room its group runs who keeps the group's material out, if anyone.

    In the transaction of the turn that asks. An error is logged and takes back
    only what was written here; one that ended the whole transaction rises,
    because the turn went with it.
    """
    from istota.relay.requests import write_transaction

    try:
        room = db.get_room(conn, room_token)
        if room is None or not db.is_group_run_room(room):
            return
        with write_transaction(conn):
            gap = room_policy.audience_gap(conn, room.token, room.group_id or "")
            queue_audience_notice(conn, config, room, gap)
    except Exception as exc:  # noqa: BLE001 — a notice never costs the turn
        if not conn.in_transaction:
            raise
        logger.warning("room %s: audience notice failed: %s", room_token, type(exc).__name__)


def queue_audience_notice(
    conn: sqlite3.Connection, config, room: db.Room, gap: AudienceGap | None, extra: str = "",
) -> None:
    """Say why the group's material stays out, once per change, and record whom
    the room was told about. ``extra`` is a sentence at the end.

    With no ``gap`` the record is cleared, so whoever is in the way next is
    announced again. A list that could not be read says nothing about who came
    or went: the record stays as it is and nothing is said.
    """
    if gap is None:
        db.clear_audience_told(conn, room.token)
        return
    policy = room_policy.ensure_policy(conn, room.token)
    if gap.list_unknown or policy is None or not room.group_id:
        return
    people = {f"u:{user}" for user in gap.users}
    people |= db.participant_persons(conn, gap.unidentified + gap.bots)
    told_group, told = db.audience_told(policy.audience_told)
    if told_group == room.group_id and told == people:
        return
    if told_group != room.group_id or people - told:
        host = room_policy.seated_host(conn, room.token) or ""
        text = audience_text(
            conn, config, room.group_id, gap, language=language_for(conn, config, host))
        if text:
            text = f"{text} {extra}".strip()
            reference = f"{room_veto.AUDIENCE_REFERENCE}{uuid.uuid4().hex}"
            room_veto.write_notice(conn, room.token, text, reference)
            room_veto.queue_notice(conn, room.token, text, reference)
    db.set_audience_told(conn, room.token, room.group_id, people)


def _listed(say, names: list[str], people: int) -> str:
    """``names``, and how many of ``people`` they leave out. Empty for no name."""
    text = ", ".join(names)
    left_out = people - len(names)
    if not names or not left_out:
        return text
    if left_out == 1:
        return say("room_audience.names.one_more", names=text)
    return say("room_audience.names.more", names=text, count=left_out)


def _participant_names(conn: sqlite3.Connection, ids: tuple[int, ...]) -> list[str | None]:
    names = []
    for participant_id in ids:
        row = conn.execute(
            "SELECT display_name FROM room_participants WHERE id = ?", (participant_id,),
        ).fetchone()
        names.append(row["display_name"] if row else None)
    return names
