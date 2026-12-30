"""Why a room does not get its group's notes and files, in words for the room.

Fixed text, never the model's: templates in `i18n.registry`, filled in here.
The bot says it in front of everyone in the room and as its own words, so a
name somebody chose for themselves in the app is shown only when it can neither
act nor identify (`usable_name`).
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from functools import partial

from istota import db
from istota.groups.rooms import display_names
from istota.i18n.languages import ENGLISH
from istota.i18n.render import render
from istota.rooms.policy import AudienceGap
from istota.transport.participants import flatten_label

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
    profile_name = display_names(config)
    users = [usable_name(profile_name(user)) or usable_name(user) for user in gap.users]
    guests = [usable_name(name) for name in _participant_names(conn, gap.unidentified)]
    named_users = [name for name in users if name][:MAX_NAMES]
    named_guests = [name for name in guests if name][:MAX_NAMES - len(named_users)]

    sentences: list[str] = []
    if users and not named_users:
        sentences.append(say("room_audience.user.unnamed", group=group))
    elif len(users) == 1:
        sentences.append(say("room_audience.user.one", group=group, name=named_users[0]))
    elif users:
        sentences.append(say("room_audience.user.many", group=group,
                             names=_listed(say, named_users, len(users))))
    if guests:
        names = _listed(say, named_guests, len(guests))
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
