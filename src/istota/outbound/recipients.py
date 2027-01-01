"""Who receives something when a task shares or publishes it, and asking about them.

What a command that gives somebody access calls before it does so. A recipient is a mail
address, a kind and a name such as ``user/anna``, `PUBLIC` or `UNNAMED`. No host name and
no mail address holds a ``/``, so the kinds cannot be taken for either, and an address
has none: one that the user named for a mail is then known for a share too.

There is nothing to tell afterwards, since no command can say how much somebody received.

Standard library and `outbound.client` only, because skill commands import it.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Iterable

from istota.outbound.client import Outgoing, OutboundRefused, process_client

#: Everybody, or everybody with the link.
PUBLIC = "public"
#: Somebody the command's arguments do not name.
UNNAMED = "unnamed"
#: These stand for no one in particular, so no decision about them covers the next share.
NO_ONE = frozenset({PUBLIC, UNNAMED})

KINDS = frozenset({
    "user",    # an account on this install or its Nextcloud
    "group",   # a group there
    "cloud",   # an account on another cloud server
    "room",    # a Talk conversation or an Istota room
    "space",   # a Google Chat space
    "domain",  # everybody in a Google organisation
    "topic",   # an ntfy topic
})

MAX_NAME_CHARS = 120
#: How long all recipients of one share may take the checkpoint, as in `mail.send`.
MAX_SECONDS = 10.0

_REFUSED = (
    "outbound_refused: this task may not share with that recipient, so nothing was shared. "
    "Do not retry.")

# A cloud server may write its accounts with a scheme: bob@https://cloud.example.net/
_SCHEME = re.compile(r"@https?://")

_clock = time.monotonic
_was_refused = False


def address(value: str) -> str:
    """A mail address, whatever the service."""
    return _cleaned(value)


def named(kind: str, name: str) -> str:
    """A recipient of one of `KINDS`."""
    if kind not in KINDS:
        raise ValueError("no such kind of recipient")
    name = _cleaned(name)
    if kind == "cloud":
        name = _SCHEME.sub("@", name).rstrip("/")
    return f"{kind}/{name}"


def _cleaned(value: str) -> str:
    """A model chooses these, and an admin reads them. SQLite takes no lone surrogate."""
    plain = "".join(
        " " if unicodedata.category(char) in ("Cc", "Cf", "Cs") else char for char in value)
    return " ".join(plain.split()).lower()[:MAX_NAME_CHARS]


def ask(*recipients: str, names: Iterable[str] = (), cleared: bool = False) -> None:
    """Ask about every recipient, before anything is shared. Raises `OutboundRefused` if
    one of them is refused, which names nobody.

    ``names`` is what else the user may call them. Never pass a name that the recipient
    chose, since an ordinary word would be one the user has said. ``cleared`` says that a check or a
    person stands behind them. Without a checkpoint, as in the daemon, nothing is asked.
    """
    global _was_refused
    client = process_client()
    if client is None:
        return
    called = tuple(names)
    deadline = _clock() + MAX_SECONDS
    allowed = True
    for recipient in dict.fromkeys(recipients):
        if _clock() > deadline:
            break
        verdict = client.ask(Outgoing("share", recipient, names=called, cleared=cleared))
        allowed = allowed and verdict.allowed
    if not allowed:
        _was_refused = True
        raise OutboundRefused(_REFUSED)


def refused(*recipients: str) -> None:
    """The command's own check said no to these recipients."""
    client = process_client()
    if client is None:
        return
    for recipient in recipients:
        client.done("share", recipient, refused=True)


def was_refused() -> bool:
    """Whether the checkpoint refused this process a recipient."""
    return _was_refused
