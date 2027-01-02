"""Mail to an address whose messages are read as feeds.

The poller is the last to see such a message, so the queue row in ``feeds.db``
carries it: zlib-compressed JSON, written with :func:`pack` and read by the
feeds poll (``providers/alias.py``) with :func:`unpack`.
"""

from __future__ import annotations

import json
import zlib
from dataclasses import asdict, dataclass, fields, replace

from istota.feeds.providers.mail_items import MAX_BODY_CHARS

_VERSION = 1


@dataclass(frozen=True)
class AliasMail:
    """All that is kept of a message: no attachment and no other header."""

    address: str        # the one it was sent to
    received_at: str    # when the poller read it; ``Date`` is the sender's word
    from_name: str
    from_address: str
    subject: str
    list_id: str
    list_post: str
    html: str
    text: str


def pack(mail: AliasMail) -> bytes:
    """A body over the limit is left out if HTML, which cannot be parsed when it
    is cut, and cut if text."""
    html = mail.html if len(mail.html) <= MAX_BODY_CHARS else ""
    mail = replace(mail, html=html, text=mail.text[:MAX_BODY_CHARS])
    # "replace": a header may hold half a character, which SQLite refuses later.
    data = json.dumps({"v": _VERSION, **asdict(mail)}, ensure_ascii=False)
    return zlib.compress(data.encode("utf-8", "replace"))


def unpack(payload: bytes | None) -> AliasMail:
    """Raises ``ValueError`` for anything :func:`pack` did not write."""
    try:
        data = json.loads(zlib.decompress(payload or b""))
        if data["v"] != _VERSION:
            raise ValueError
        values = {f.name: data[f.name] for f in fields(AliasMail)}
    except (zlib.error, ValueError, TypeError, KeyError):
        raise ValueError("not a queued message") from None
    if not all(isinstance(value, str) for value in values.values()):
        raise ValueError("not a queued message")
    return AliasMail(**values)
