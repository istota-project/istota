"""A Gmail API message read as an `Email`, for every reader of a Gmail mailbox.

`mail.gmail_api` sends the requests and hands back Gmail's JSON. This is the
step after it, shared by the email skill, the `my_email` briefing source and the
feeds module, so that `mail.marks.is_auth_mail` is asked of the same thing
whoever reads. The token and client are the caller's.
"""

from __future__ import annotations

from email.utils import getaddresses
from typing import TYPE_CHECKING

from istota.mail.marks import gmail_marks, looks_like_message, marks_of_bytes, merged

if TYPE_CHECKING:
    import httpx

    from istota.skills.email import Email

# A mail file opened before its message is shown: Istota's own are far smaller.
_FILE_MAX_BYTES = 2 * 1024 * 1024
_FILES_MAX = 10


def gmail_header_items(message: dict) -> list[tuple[str, str]]:
    """Every header of a Gmail message, in wire order."""
    found = []
    for header in (message.get("payload") or {}).get("headers") or []:
        if not isinstance(header, dict):
            continue
        name, value = header.get("name"), header.get("value")
        if isinstance(name, str) and isinstance(value, str):
            found.append((name, value))
    return found


def gmail_headers(message: dict) -> dict[str, list[str]]:
    """The values of each header, by lower-cased name."""
    found: dict[str, list[str]] = {}
    for name, value in gmail_header_items(message):
        found.setdefault(name.lower(), []).append(value)
    return found


def _header(headers: dict[str, list[str]], name: str) -> str | None:
    values = headers.get(name)
    return values[0] if values else None


def _id_header(headers: dict[str, list[str]], name: str) -> str | None:
    """A message-identifier header on one line, as the IMAP arm gives it."""
    value = _header(headers, name)
    return " ".join(value.split()) if value else value


def _parts(payload: dict) -> list[dict]:
    """``payload`` and every part under it, breadth first."""
    found: list[dict] = []
    queue: list = [payload]
    while queue:
        part = queue.pop(0)
        if not isinstance(part, dict):
            continue
        found.append(part)
        queue.extend(part.get("parts") or [])
    return found


def gmail_attachment_parts(message: dict) -> list[dict]:
    return [
        part for part in _parts(message.get("payload") or {})
        if isinstance(part.get("filename"), str) and part["filename"]
    ]


def gmail_email(message: dict) -> Email:
    """A Gmail message (``format=full``) as the IMAP arm's `Email`."""
    from istota.mail import gmail_api
    from istota.skills.email import Email

    headers = gmail_headers(message)
    people = getaddresses(headers.get("from", [])[:1])
    to_people = getaddresses(headers.get("to", []))
    cc_people = getaddresses(headers.get("cc", []))
    display_names: dict[str, str] = {}
    for name, address in people + to_people + cc_people:
        if name and address:
            display_names.setdefault(address.lower(), name)
    sender = people[0][1] if people and people[0][1] else "unknown"
    attachment_parts = gmail_attachment_parts(message)
    plain, html_body = gmail_api.message_bodies(message.get("payload") or {})
    thread_id = message.get("threadId")
    return Email(
        id=str(message.get("id") or ""),
        subject=_header(headers, "subject") or "(no subject)",
        sender=sender,
        date=_header(headers, "date") or "",
        body=plain or html_body,
        attachments=[part["filename"] for part in attachment_parts],
        message_id=_id_header(headers, "message-id"),
        references=_id_header(headers, "references"),
        to=tuple(address for _, address in to_people if address),
        cc=tuple(address for _, address in cc_people if address),
        body_text=plain,
        body_html=html_body,
        in_reply_to=_id_header(headers, "in-reply-to"),
        attachment_manifest=[
            {
                "filename": part["filename"],
                "size": (part.get("body") or {}).get("size"),
                "content_type": part.get("mimeType"),
            }
            for part in attachment_parts
        ],
        display_names=display_names,
        thread_id=thread_id if isinstance(thread_id, str) else None,
        labels=tuple(message.get("labelIds") or ()),
        marks=gmail_marks(message.get("payload") or {}),
    )


def gmail_part_bytes(
    message_id: str, part: dict, *, token: str, client: httpx.Client | None = None,
) -> bytes:
    from istota.mail import gmail_api

    body = part.get("body") or {}
    attachment_id = body.get("attachmentId")
    if attachment_id:
        answer = gmail_api.get_attachment(token, message_id, attachment_id, client=client)
        return gmail_api.b64url_bytes(answer.get("data") or "")
    return gmail_api.b64url_bytes(body.get("data") or "")


def gmail_full_email(
    message: dict, *, token: str, client: httpx.Client | None = None,
) -> Email:
    """`gmail_email`, its marks covering the mail files Gmail left unopened,
    which are fetched for it: their names alone can say what they hold."""
    email = gmail_email(message)
    files = [
        part for part in gmail_attachment_parts(message)
        if looks_like_message(part.get("mimeType"), part["filename"])
        and (part.get("body") or {}).get("attachmentId")
        and ((part.get("body") or {}).get("size") or 0) <= _FILE_MAX_BYTES
    ][:_FILES_MAX]
    email.marks = merged(email.marks, *(
        marks_of_bytes(gmail_part_bytes(email.id, part, token=token, client=client))
        for part in files
    ))
    return email


def gmail_labels(token: str, *, client: httpx.Client | None = None) -> list[dict]:
    """The mailbox's labels, each with an id and a name."""
    from istota.mail import gmail_api

    labels = gmail_api.list_labels(token, client=client).get("labels") or []
    return [
        label for label in labels
        if isinstance(label, dict)
        and isinstance(label.get("id"), str) and isinstance(label.get("name"), str)
    ]


def label_named(labels: list[dict], name: str) -> dict | None:
    """The label called ``name``. A user label matches exactly.

    A system label's id is its name (`INBOX`, `SENT`, `STARRED`), matched
    case-insensitively as IMAP matches `INBOX`.
    """
    for label in labels:
        if label["name"] == name:
            return label
    for label in labels:
        if label.get("type") == "system" and label["name"].upper() == name.upper():
            return label
    return None
