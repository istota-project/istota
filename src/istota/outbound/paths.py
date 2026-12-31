"""The ways out of a task that ask the checkpoint, and what each one can count."""

from __future__ import annotations

from dataclasses import dataclass

_BOTH_WAYS = frozenset({"bytes_sent", "bytes_received"})


@dataclass(frozen=True)
class Path:
    label: str
    #: The byte columns this path fills. The others stay NULL, never 0.
    counts: frozenset[str]
    #: What an admin is told about it.
    sentence: str


PATHS: dict[str, Path] = {
    "shell": Path(
        "Programs", _BOTH_WAYS,
        "Connections of programs the task ran. They are encrypted, so this is a host and "
        "a number of bytes, not requests.",
    ),
    "broker": Path(
        "Programs with a stored credential", _BOTH_WAYS,
        "Requests to sites a stored credential is bound to, one by one.",
    ),
    "web_fetch": Path(
        "WebFetch", _BOTH_WAYS,
        "Pages the task fetched, each redirect included. A URL the model composed counts "
        "with its whole length, one it was given counts as nothing sent.",
    ),
    "browser": Path(
        "Browser", _BOTH_WAYS,
        "Pages the task opened and the text it typed into them. Connections a page makes "
        "by itself are not seen.",
    ),
    "mail": Path(
        "Mail", frozenset({"bytes_sent"}),
        "Mail the task sent, once per recipient.",
    ),
    "skill": Path(
        "Skill commands", frozenset(),
        "Hosts the bundled skill commands looked up, without sizes.",
    ),
}
