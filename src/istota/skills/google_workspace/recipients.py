"""Who a `gws` command gives something to, read out of its arguments.

gws replaces the skill's process, so nobody can ask it afterwards. Which commands share,
and where they name whom, was read from the sources of gws `CHECKED_WITH` and from
Google's API reference, and tried with that binary. Read the table again when the pinned
gws moves.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from istota.lib.addresses import addresses_in_text
from istota.outbound.recipients import PUBLIC, UNNAMED, address, named

from . import _HELP, _gws_words

#: The gws this was checked against, `GWS_VERSION` in `docker/istota/Dockerfile`.
CHECKED_WITH = "0.22.5"


class _Unreadable(ValueError):
    """A JSON argument that gws refuses too, so nothing is shared. That holds for
    ``@file`` and ``-`` as well, which it was seen to parse as JSON."""


def of_command(argv: list[str]) -> list[str]:
    """The recipients, as `outbound.recipients` spells them, or none."""
    argv = _without_global_values(argv)
    # Where one of these could be a flag's value, gws refuses the command.
    if any(token == "--dry-run" or token in _HELP for token in argv):
        return []
    words = _gws_words(argv)
    if not words:
        return []
    service = words[0].partition(":")[0]
    words[0] = "workflow" if service == "wf" else service
    for command, read in _SHARES.items():
        if tuple(words[:len(command)]) == command:
            try:
                return read(argv)
            except _Unreadable:
                return []
    return []


def _without_global_values(argv: list[str]) -> list[str]:
    """``argv`` without the two global flags that take a value, and their values.

    gws drops `--api-version` and the token after it before it reads anything else, so
    a `--dry-run` there is none. A `list` after `--format` is no word of the command.
    """
    for flag in ("--api-version", "--format"):
        kept: list[str] = []
        skip = False
        for token in argv:
            if skip:
                skip = False
            elif token == flag:
                skip = True
            elif not token.startswith(f"{flag}="):
                kept.append(token)
        argv = kept
    return argv


def _values(argv: list[str], flag: str) -> list[str]:
    """Each value of ``flag``, written ``--flag value`` or ``--flag=value``."""
    found = []
    for at, token in enumerate(argv):
        if token == flag and at + 1 < len(argv):
            found.append(argv[at + 1])
        elif token.startswith(f"{flag}="):
            found.append(token[len(flag) + 1:])
    return found


def _object(argv: list[str], flag: str) -> dict[str, Any]:
    """The JSON object ``flag`` holds, empty without the flag. gws takes the flag once."""
    values = _values(argv, flag)
    if not values:
        return {}
    try:
        found = json.loads(values[0])
    except json.JSONDecodeError:
        raise _Unreadable from None
    if not isinstance(found, dict):
        raise _Unreadable
    return found


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _dicts(value: object) -> list[dict[str, Any]]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _address(value: object) -> str:
    return address(_text(value)) or UNNAMED


def _named(kind: str, value: object) -> str:
    return named(kind, _text(value)) if _text(value) else UNNAMED


def _space(value: object) -> str:
    return _named("space", _text(value).removeprefix("spaces/"))


def _member(member: object) -> str:
    """A Chat member is `users/` and an address or a number."""
    name = _text(member.get("name")) if isinstance(member, dict) else ""
    return _address(name.removeprefix("users/") if "@" in name else "")


def _drive_permission(argv: list[str]) -> list[str]:
    body = _object(argv, "--json")
    # Drive's API v2, which `--api-version` reaches, has one field for both.
    who = body.get("value")
    kind = _text(body.get("type")).lower()
    if kind == "anyone":
        return [PUBLIC]
    if kind == "domain":
        return [_named("domain", body.get("domain") or who)]
    return [_address(body.get("emailAddress") or who) if kind in ("user", "group") else UNNAMED]


def _drive_revision(argv: list[str]) -> list[str]:
    return [PUBLIC] if _object(argv, "--json").get("published") is True else []


def _drive_proposal(argv: list[str]) -> list[str]:
    return [UNNAMED] if _text(_object(argv, "--json").get("action")).upper() == "ACCEPT" else []


def _calendar_insert(argv: list[str]) -> list[str]:
    return [_address(guest) for guest in _values(argv, "--attendee")]


def _calendar_event(argv: list[str]) -> list[str]:
    guests = _dicts(_object(argv, "--json").get("attendees"))
    return [_address(guest.get("email")) for guest in guests]


def _calendar_sentence(argv: list[str]) -> list[str]:
    """`quickAdd` takes an event in a sentence, and Google reads the guests out of it."""
    return [address(guest) for guest in addresses_in_text(_text(_object(argv, "--params").get("text")))]


def _calendar_rule(argv: list[str]) -> list[str]:
    body = _object(argv, "--json")
    if body.get("role") == "none":
        return []
    scope = body.get("scope")
    if not isinstance(scope, dict):
        # A change of a rule may name it by its id alone: "user:anna@example.org".
        kind, _, who = _text(_object(argv, "--params").get("ruleId")).partition(":")
        scope = {"type": kind, "value": who}
    kind = _text(scope.get("type")).lower()
    if kind == "default":
        return [PUBLIC]
    if kind == "domain":
        return [_named("domain", scope.get("value"))]
    return [_address(scope.get("value")) if kind in ("user", "group") else UNNAMED]


def _chat_helper(argv: list[str]) -> list[str]:
    return [_space(space) for space in _values(argv, "--space")[:1] or [""]]


def _chat_message(argv: list[str]) -> list[str]:
    return [_space(_object(argv, "--params").get("parent"))]


def _chat_member(argv: list[str]) -> list[str]:
    return [_member(_object(argv, "--json").get("member"))]


def _chat_setup(argv: list[str]) -> list[str]:
    memberships = _dicts(_object(argv, "--json").get("memberships"))
    return [_member(membership.get("member")) for membership in memberships]


_SHARES: dict[tuple[str, ...], Callable[[list[str]], list[str]]] = {
    ("drive", "permissions", "create"): _drive_permission,
    ("drive", "permissions", "insert"): _drive_permission,  # API v2
    ("drive", "revisions", "update"): _drive_revision,
    ("drive", "revisions", "patch"): _drive_revision,  # API v2
    ("drive", "accessproposals", "resolve"): _drive_proposal,
    ("calendar", "+insert"): _calendar_insert,
    ("calendar", "events", "insert"): _calendar_event,
    ("calendar", "events", "patch"): _calendar_event,
    ("calendar", "events", "update"): _calendar_event,
    ("calendar", "events", "import"): _calendar_event,
    ("calendar", "events", "quickAdd"): _calendar_sentence,
    ("calendar", "acl", "insert"): _calendar_rule,
    ("calendar", "acl", "patch"): _calendar_rule,
    ("calendar", "acl", "update"): _calendar_rule,
    ("chat", "+send"): _chat_helper,
    ("workflow", "+file-announce"): _chat_helper,
    ("chat", "spaces", "messages", "create"): _chat_message,
    ("chat", "spaces", "members", "create"): _chat_member,
    ("chat", "spaces", "setup"): _chat_setup,
}
