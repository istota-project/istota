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

**A delivery report** (a bounce, a read receipt) carries the mail it is about, so
`mail.ownership` places it by that mail. `report`, `null_path` and `reported_id`
are what it needs: the signs of one, and the Message-ID of the mail returned.

**An automatic reply** (an absence notice, "we got your message") is told by its
headers alone, never by its subject or text, which a person can write the same.
`mail.ownership.is_automatic_reply` decides, from `auto_reply` and
`auto_generated`.

**Bulk mail** (`bulk`) is a mailing list's or a newsletter's, by the headers that
name one. **`server_headers`** are the lines above the topmost `Received`. A mail
server writes its own line on top of what it was handed, so nothing a sender wrote
is above it, and a verdict read there is the server's (`mail.stranger_limits`).
"""

from __future__ import annotations

import binascii
import logging
import re
from base64 import b64decode
from dataclasses import dataclass, replace
from email import message_from_bytes
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message

logger = logging.getLogger("istota.mail.marks")

AUTH_HEADER = "X-Istota-Auth-Mail"
# How long an id is kept at least; a link that lives longer keeps its id longer.
AUTH_ID_KEEP_DAYS = 30

_ID_HEADERS = ("message-id", "in-reply-to", "references")
# A message forwarded as an attachment of a forwarded message, and one more.
_MAX_DEPTH = 3
# The same, where every part is opened (`marks_of_source`).
_MAX_SOURCE_DEPTH = 10
_QUERY_IDS = 500
_SNIFF_BYTES = 65536
# Responders that predate RFC 3834's `Auto-Submitted`, and some that send both.
_RESPONDER_HEADERS = ("x-autoreply", "x-autorespond")
# Exchange's word for mail its mailbox rules sent, absence notices included.
_EXCHANGE_SOURCE = "x-ms-exchange-generated-message-source"
_RULES_AGENT = "mailbox rules agent"
_BULK_HEADERS = ("list-id", "list-unsubscribe")
_MAX_SERVER_HEADERS = 50
# The value before any parameter or comment, past a leading comment.
_KEYWORD = re.compile(r"\s*(?:\([^()]*\)\s*)*([^\s;()]+)")
# The header block some mail servers copy into the text of a plain bounce.
_ID_LINE = re.compile(r"^[> \t]*message-id:\s*(<[^>\s]+>)", re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class MessageMarks:
    #: `AUTH_HEADER` on the message or on one it carries.
    auth_mail: bool = False
    #: The Message-ID, In-Reply-To and References of the messages it carries.
    nested_ids: tuple[str, ...] = ()
    #: A `multipart/report`.
    report: bool = False
    #: Sent with the null return path, as bounces and some automatic replies are.
    null_path: bool = False
    #: The Message-ID of the first message it carries or copies into its text.
    #: Read only of a delivery report, where that is the mail returned.
    reported_id: str | None = None
    #: A report about delivery itself, not a read receipt.
    undelivered: bool = False
    #: Says it is an automatic reply.
    auto_reply: bool = False
    #: Says only that a program made it, as notifications do, but is sent the way
    #: a responder sends: with the null return path or by Exchange's rules.
    auto_generated: bool = False
    #: Sent by a mailing list or as bulk mail, by its own headers.
    bulk: bool = False
    #: The lines above the topmost ``Received``, as (lowercased name, value).
    server_headers: tuple[tuple[str, str], ...] = ()


class _Found:
    def __init__(self, *, every_part: bool = False) -> None:
        self.every_part = every_part
        self.auth_mail = False
        self.nested_ids: list[str] = []
        self.report = False
        self.null_path = False
        self.undelivered = False
        self.reported_id: str | None = None
        self.id_in_text: str | None = None
        self.auto_submitted: str | None = None
        self.responder = False
        self.by_rules_agent = False
        self.bulk = False
        self.server_headers: list[tuple[str, str]] = []
        self.received = False

    def headers(self, headers, *, nested: bool) -> None:
        from istota.mail.ownership import parse_message_ids

        for name, value in headers:
            name = str(name).lower()
            if not nested:
                self.received = self.received or name == "received"
                if not self.received and len(self.server_headers) < _MAX_SERVER_HEADERS:
                    self.server_headers.append((name, str(value)))
                self.bulk = self.bulk or name in _BULK_HEADERS or (
                    name == "precedence" and _keyword(value) in ("bulk", "list"))
            if name == AUTH_HEADER.lower():
                self.auth_mail = True
            elif nested and name in _ID_HEADERS:
                ids = parse_message_ids(str(value))
                self.nested_ids.extend(ids)
                if name == "message-id" and ids and self.reported_id is None:
                    self.reported_id = ids[0]
            elif not nested and name == "return-path":
                self.null_path = self.null_path or str(value).strip() == "<>"
            elif not nested and name == "auto-submitted":
                self.auto_submitted = self.auto_submitted or _keyword(value)
            elif not nested and name in _RESPONDER_HEADERS:
                self.responder = self.responder or _keyword(value) not in ("", "no")
            elif not nested and name == "precedence":
                self.responder = self.responder or _keyword(value) == "auto_reply"
            elif not nested and name == _EXCHANGE_SOURCE:
                self.by_rules_agent = str(value).strip().lower() == _RULES_AGENT

    def text(self, text: str) -> None:
        match = _ID_LINE.search(text) if self.id_in_text is None else None
        if match:
            self.id_in_text = match.group(1)

    def marks(self) -> MessageMarks:
        return MessageMarks(
            self.auth_mail, tuple(dict.fromkeys(self.nested_ids)), self.report,
            self.null_path, self.reported_id or self.id_in_text, self.undelivered,
            auto_reply=self.auto_submitted == "auto-replied" or (
                self.responder and self.auto_submitted != "no"),
            auto_generated=self.auto_submitted == "auto-generated" and (
                self.null_path or self.by_rules_agent),
            bulk=self.bulk,
            # With no such line, no line is known to be the server's.
            server_headers=tuple(self.server_headers) if self.received else (),
        )


def _keyword(value) -> str:
    match = _KEYWORD.match(str(value))
    return match.group(1).lower() if match else ""


def marks_of(message) -> MessageMarks:
    """The marks of a parsed MIME message. Never raises: a part that cannot be
    read costs only itself."""
    found = _Found()
    if hasattr(message, "walk"):
        _read_message(message, found, nested=False, depth=0)
    return found.marks()


def marks_of_source(message) -> MessageMarks:
    """`marks_of` for a message whose whole source is to be shown.

    Every part is opened as a message, whatever its name or type, since the
    source shows parts no attachment list names. One nested too deep or that
    cannot be opened counts as auth mail: it would be shown unread.
    """
    found = _Found(every_part=True)
    _read_message(message, found, nested=False, depth=0)
    return found.marks()


def marks_of_bytes(raw: bytes) -> MessageMarks:
    """The marks of a message saved as a file, read as one carried in another."""
    found = _Found()
    _read_bytes(raw, found, depth=1)
    return found.marks()


def looks_like_message(
    content_type: str | None, filename: str | None, raw: bytes | None = None,
) -> bool:
    """Whether an attachment is itself a mail message: by its type, its name, or
    ``AUTH_HEADER`` near the start of ``raw``, for a file saved with another name."""
    if (content_type or "").lower() in ("message/rfc822", "text/rfc822-headers"):
        return True
    if not filename:
        return False
    # A name in RFC 2047 words is common, though RFC 2231 is the standard.
    try:
        filename = str(make_header(decode_header(filename)))
    except (HeaderParseError, LookupError, UnicodeError, ValueError):
        pass
    return filename.strip().lower().endswith(".eml") or (
        raw is not None and AUTH_HEADER.lower().encode() in raw[:_SNIFF_BYTES].lower())


def merged(first: MessageMarks, *others: MessageMarks) -> MessageMarks:
    """``first``, carrying the messages ``others`` are the marks of."""
    return replace(
        first,
        auth_mail=first.auth_mail or any(o.auth_mail for o in others),
        nested_ids=tuple(dict.fromkeys(
            [*first.nested_ids, *(i for o in others for i in o.nested_ids)])),
    )


def _read_message(message, found: _Found, *, nested: bool, depth: int) -> None:
    try:
        for index, part in enumerate(message.walk()):
            try:
                found.headers(part.items(), nested=nested or index > 0)
                if not nested and index == 0 and part.get_content_type() == "multipart/report":
                    found.report = True
                    found.undelivered = (
                        str(part.get_param("report-type") or "").lower() == "delivery-status")
                if not nested and part.get_content_type() == "text/plain":
                    found.text((part.get_payload(decode=True) or b"").decode("latin-1"))
                raw = _carried_bytes(part)
                if found.every_part and not raw and not part.is_multipart():
                    raw = part.get_payload(decode=True) or b""
                if raw:
                    _read_bytes(raw, found, depth=depth + 1)
            except Exception as e:  # noqa: BLE001 — one part, not the message
                found.auth_mail = found.auth_mail or found.every_part
                logger.debug("email marks: a part was not readable: %s", type(e).__name__)
    except Exception as e:  # noqa: BLE001 — a hostile structure must not lose the mail
        found.auth_mail = found.auth_mail or found.every_part
        logger.warning("email marks: a message was not readable: %s", type(e).__name__)


def _read_bytes(raw: bytes, found: _Found, *, depth: int) -> None:
    if found.every_part:
        message = message_from_bytes(raw)
        # No header line at its start: a file, not a message.
        if not message.keys():
            return
        if depth > _MAX_SOURCE_DEPTH:
            found.auth_mail = True
            return
        _read_message(message, found, nested=True, depth=depth)
    elif depth <= _MAX_DEPTH:
        _read_message(message_from_bytes(raw), found, nested=True, depth=depth)


def _carried_bytes(part: Message) -> bytes:
    """The message inside ``part`` that the parser did not open itself."""
    if not part.is_multipart():
        payload = part.get_payload(decode=True) if part.get_filename() or (
            looks_like_message(part.get_content_type(), None)) else None
        if not isinstance(payload, bytes) or not looks_like_message(
                part.get_content_type(), part.get_filename(), payload):
            return b""
        return payload
    if part.get_content_type() != "message/rfc822":
        return b""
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

    A file Gmail did not open has to be fetched: the email skill does so for a
    mail file before it shows the message, and for any file as it saves it.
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
        if top and str(part.get("mimeType", "")).lower() == "multipart/report":
            found.report = True
        top = False
        data = (part.get("body") or {}).get("data")
        raw = b64url_bytes(data) if isinstance(data, str) else b""
        if raw and looks_like_message(part.get("mimeType"), part.get("filename"), raw):
            _read_bytes(raw, found, depth=1)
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
