"""What a received message says about itself that decides whether a task may read it.

One value, `MessageMarks`, built where a message is parsed (`marks_of` for a MIME
message, `gmail_marks` for a Gmail payload) and carried on the email skill's
`Email` and `EmailEnvelope`, so every reader asks the same question.

**Istota's own auth mail** (sign-in codes, invitation and reset links) is not a
task's to read: whoever holds one can sign in as the person it was sent to.
`send_auth_email` marks each with `AUTH_HEADER` and records its Message-ID.
Two marks, because a mail provider can lose either: some relays and mail APIs
write a Message-ID of their own, and some forwarders drop unknown headers. A
message is withheld when it, or a message carried inside it, has the header, or
when it is, answers or carries a recorded id. Neither mark is a secret, and a
stranger who writes one hides only that stranger's own mail. The text is never
looked at, so mail that quotes a code stays readable.
"""

from __future__ import annotations

import binascii
import logging
from base64 import b64decode
from dataclasses import dataclass
from email import message_from_bytes
from email.message import Message

logger = logging.getLogger("istota.mail.marks")

AUTH_HEADER = "X-Istota-Auth-Mail"
# How long an id is kept at least; a link that lives longer keeps its id longer.
AUTH_ID_KEEP_DAYS = 30

_ID_HEADERS = ("message-id", "in-reply-to", "references")
# A message forwarded as an attachment of a forwarded message, and one more.
_MAX_DEPTH = 3
_QUERY_IDS = 500


@dataclass(frozen=True)
class MessageMarks:
    #: `AUTH_HEADER` on the message or on one it carries.
    auth_mail: bool = False
    #: The Message-ID, In-Reply-To and References of the messages it carries.
    nested_ids: tuple[str, ...] = ()


class _Found:
    def __init__(self) -> None:
        self.auth_mail = False
        self.nested_ids: list[str] = []

    def headers(self, headers, *, nested: bool) -> None:
        from istota.mail.ownership import parse_message_ids

        for name, value in headers:
            name = str(name).lower()
            if name == AUTH_HEADER.lower():
                self.auth_mail = True
            elif nested and name in _ID_HEADERS:
                self.nested_ids.extend(parse_message_ids(str(value)))

    def marks(self) -> MessageMarks:
        return MessageMarks(self.auth_mail, tuple(dict.fromkeys(self.nested_ids)))


def marks_of(message) -> MessageMarks:
    """The marks of a parsed MIME message. Never raises: a part that cannot be
    read costs only itself."""
    found = _Found()
    if hasattr(message, "walk"):
        _read_message(message, found, nested=False, depth=0)
    return found.marks()


def marks_of_bytes(raw: bytes) -> MessageMarks:
    """The marks of a message saved as a file, read as one carried in another."""
    found = _Found()
    _read_bytes(raw, found, depth=1)
    return found.marks()


def looks_like_message(content_type: str | None, filename: str | None) -> bool:
    """Whether an attachment is itself a mail message, by its type or its name."""
    return (content_type or "").lower() in ("message/rfc822", "text/rfc822-headers") or (
        filename or "").lower().endswith(".eml")


def _read_message(message, found: _Found, *, nested: bool, depth: int) -> None:
    try:
        for index, part in enumerate(message.walk()):
            try:
                found.headers(part.items(), nested=nested or index > 0)
                raw = _carried_bytes(part)
                if raw:
                    _read_bytes(raw, found, depth=depth + 1)
            except Exception as e:  # noqa: BLE001 — one part, not the message
                logger.debug("email marks: a part was not readable: %s", type(e).__name__)
    except Exception as e:  # noqa: BLE001 — a hostile structure must not lose the mail
        logger.warning("email marks: a message was not readable: %s", type(e).__name__)


def _read_bytes(raw: bytes, found: _Found, *, depth: int) -> None:
    if depth <= _MAX_DEPTH:
        _read_message(message_from_bytes(raw), found, nested=True, depth=depth)


def _carried_bytes(part: Message) -> bytes:
    """The message inside ``part`` that the parser did not open itself."""
    if not looks_like_message(part.get_content_type(), part.get_filename()):
        return b""
    if not part.is_multipart():
        payload = part.get_payload(decode=True)
        return payload if isinstance(payload, bytes) else b""
    # `message/rfc822` sent base64-encoded, against RFC 2046, parses as a
    # message with no headers and the encoded text for a body.
    if str(part.get("content-transfer-encoding", "")).strip().lower() != "base64":
        return b""
    inner = part.get_payload(0)
    text = inner.get_payload() if isinstance(inner, Message) else None
    if not isinstance(text, str):
        return b""
    try:
        return b64decode(text)
    except (binascii.Error, ValueError):
        return b""


def gmail_marks(payload: dict) -> MessageMarks:
    """The marks of a Gmail message payload, from its parts' headers.

    An attached message Gmail did not open is checked when it is downloaded.
    """
    from istota.mail.gmail_api import b64url_bytes

    found = _Found()
    queue: list = [payload]
    top = True
    while queue:
        part = queue.pop(0)
        if not isinstance(part, dict):
            continue
        found.headers(
            ((h.get("name"), h.get("value")) for h in part.get("headers") or []
             if isinstance(h, dict)),
            nested=not top,
        )
        top = False
        data = (part.get("body") or {}).get("data")
        if isinstance(data, str) and looks_like_message(part.get("mimeType"), part.get("filename")):
            _read_bytes(b64url_bytes(data), found, depth=1)
        queue.extend(part.get("parts") or [])
    return found.marks()


def record_auth_mail(conn, message_id: str, *, keep_days: int = AUTH_ID_KEEP_DAYS) -> None:
    """Remember an auth mail by its Message-ID, and forget ids past ``keep_days``."""
    conn.execute(
        "DELETE FROM auth_mail_ids WHERE sent_at < datetime('now', ?)",
        (f"-{int(keep_days)} days",),
    )
    conn.execute("INSERT OR IGNORE INTO auth_mail_ids (message_id) VALUES (?)", (message_id,))


def is_auth_mail(conn, email) -> bool:
    """Whether a task must not read ``email``, an `Email` or an `EmailEnvelope`.

    A database error propagates: a read that cannot ask must not answer no.
    """
    from istota.mail.ownership import parse_message_ids

    marks = getattr(email, "marks", None)
    ids: list[str] = []
    if isinstance(marks, MessageMarks):
        if marks.auth_mail:
            return True
        ids.extend(marks.nested_ids)
    for name in ("message_id", "in_reply_to", "references"):
        ids.extend(parse_message_ids(getattr(email, name, None)))
    ids = list(dict.fromkeys(ids))
    for start in range(0, len(ids), _QUERY_IDS):
        batch = ids[start:start + _QUERY_IDS]
        places = ", ".join("?" for _ in batch)
        if conn.execute(
            f"SELECT 1 FROM auth_mail_ids WHERE message_id IN ({places}) LIMIT 1", batch,
        ).fetchone() is not None:
            return True
    return False
