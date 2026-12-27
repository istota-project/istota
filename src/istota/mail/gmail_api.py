"""Gmail over its REST API: plain functions over httpx.

The one Gmail client, shared by the email skill's ``gmail`` account, the
``my_email`` briefing source and Gmail feed sources. A caller passes the access token; minting it is
``credentials.google_tokens.access_token_for`` in the daemon and the skill
proxy's ``gmail_token`` channel for the email CLI, which holds no key.

Every failure is a `GmailError` whose reason is one of `REASONS`. Nothing
Google wrote in a response is logged or put in an error, only the status: an
error body can name the account. Every id that goes into a URL path is checked
against Gmail's shape first, so a model-chosen id cannot change the path.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import secrets
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me/"
UPLOAD_URL = "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send"
# Gmail's limit on a whole message, attachments included.
MAX_MESSAGE_BYTES = 35 * 1024 * 1024

GMAIL_ID = re.compile(r"[A-Za-z0-9]{1,64}")
# Attachment ids are long and URL-safe base64; label ids carry `_` (`Label_12`).
ATTACHMENT_ID = re.compile(r"[A-Za-z0-9_-]{1,2048}")
LABEL_ID = re.compile(r"[A-Za-z0-9_]{1,128}")
# A mailbox history id is an unsigned 64-bit number, sent as a decimal string.
HISTORY_ID = re.compile(r"[0-9]{1,20}")
HISTORY_TYPES = frozenset({"messageAdded", "messageDeleted", "labelAdded", "labelRemoved"})

REASONS = frozenset({
    "reconnect", "gmail_refused", "not_found", "message_too_large", "gmail_unavailable",
})
LEVELS = ("readonly", "full")


class GmailError(Exception):
    """A Gmail call that did not succeed. ``status`` is None when no answer came."""

    def __init__(self, status: int | None, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def new_client() -> httpx.Client:
    return httpx.Client(trust_env=False, timeout=20.0, follow_redirects=False)


def _checked(value: object, pattern: re.Pattern) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise GmailError(None, "not_found")
    return value


def _failure(status: int, body: bytes) -> GmailError:
    if status == 401:
        return GmailError(status, "reconnect")
    if status == 403:
        return GmailError(status, "gmail_refused")
    if status == 404:
        return GmailError(status, "not_found")
    if status == 413 or (status == 400 and b"too large" in body.lower()):
        return GmailError(status, "message_too_large")
    return GmailError(status, "gmail_unavailable")


def _request(
    token: str,
    method: str,
    url: str,
    *,
    params=None,
    json_body: dict | None = None,
    content: bytes | None = None,
    headers: dict | None = None,
    client: httpx.Client | None = None,
) -> dict:
    """One call; the JSON answer, or `GmailError`. ``client`` is left open."""
    sent_headers = {"Authorization": f"Bearer {token}"}
    sent_headers.update(headers or {})
    operation = url.rsplit("/users/me/", 1)[-1].split("/", 1)[0] or "?"
    own = client is None
    active = new_client() if own else client
    try:
        response = active.request(
            method, url, params=params, json=json_body, content=content, headers=sent_headers,
        )
    except httpx.HTTPError as e:
        logger.warning("gmail: %s %s failed: %s", method, operation, type(e).__name__)
        raise GmailError(None, "gmail_unavailable") from None
    finally:
        if own:
            active.close()
    if not 200 <= response.status_code < 300:
        logger.warning("gmail: %s %s answered %s", method, operation, response.status_code)
        raise _failure(response.status_code, response.content)
    if not response.content:
        return {}
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        logger.warning("gmail: %s %s sent an unreadable answer", method, operation)
        raise GmailError(response.status_code, "gmail_unavailable")
    return answer


def list_messages(
    token: str,
    *,
    q: str | None = None,
    label_ids: list[str] | tuple[str, ...] = (),
    max_results: int | None = None,
    page_token: str | None = None,
    client: httpx.Client | None = None,
) -> dict:
    params: list[tuple[str, str]] = []
    if q:
        params.append(("q", q))
    for label in label_ids:
        params.append(("labelIds", _checked(label, LABEL_ID)))
    if max_results is not None:
        params.append(("maxResults", str(int(max_results))))
    if page_token:
        params.append(("pageToken", page_token))
    return _request(token, "GET", API_BASE + "messages", params=params, client=client)


def history_list(
    token: str,
    start_history_id: str,
    *,
    history_types: tuple[str, ...] = ("messageAdded",),
    label_id: str | None = None,
    page_token: str | None = None,
    client: httpx.Client | None = None,
) -> dict:
    """One page of the mailbox's history after ``start_history_id``.

    A 404 is Gmail saying that history id is too old to read from; the
    `GmailError` carries status 404 so a caller can tell it from an id this
    module refused, which has no status.
    """
    params: list[tuple[str, str]] = [("startHistoryId", _checked(start_history_id, HISTORY_ID))]
    for kind in history_types:
        if kind not in HISTORY_TYPES:
            raise GmailError(None, "not_found")
        params.append(("historyTypes", kind))
    if label_id is not None:
        params.append(("labelId", _checked(label_id, LABEL_ID)))
    if page_token:
        params.append(("pageToken", page_token))
    return _request(token, "GET", API_BASE + "history", params=params, client=client)


def get_message(
    token: str,
    message_id: str,
    *,
    format: str = "full",
    metadata_headers: list[str] | tuple[str, ...] = (),
    fields: str | None = None,
    client: httpx.Client | None = None,
) -> dict:
    message_id = _checked(message_id, GMAIL_ID)
    params: list[tuple[str, str]] = [("format", format)]
    for name in metadata_headers:
        params.append(("metadataHeaders", name))
    if fields:
        params.append(("fields", fields))
    return _request(token, "GET", API_BASE + f"messages/{message_id}", params=params,
                    client=client)


def get_thread(
    token: str, thread_id: str, *, format: str = "full", client: httpx.Client | None = None,
) -> dict:
    thread_id = _checked(thread_id, GMAIL_ID)
    return _request(token, "GET", API_BASE + f"threads/{thread_id}",
                    params={"format": format}, client=client)


def get_attachment(
    token: str, message_id: str, attachment_id: str, *, client: httpx.Client | None = None,
) -> dict:
    message_id = _checked(message_id, GMAIL_ID)
    attachment_id = _checked(attachment_id, ATTACHMENT_ID)
    return _request(token, "GET", API_BASE + f"messages/{message_id}/attachments/{attachment_id}",
                    client=client)


def modify_labels(
    token: str,
    message_id: str,
    *,
    add: list[str] | tuple[str, ...] = (),
    remove: list[str] | tuple[str, ...] = (),
    client: httpx.Client | None = None,
) -> dict:
    message_id = _checked(message_id, GMAIL_ID)
    body = {
        "addLabelIds": [_checked(label, LABEL_ID) for label in add],
        "removeLabelIds": [_checked(label, LABEL_ID) for label in remove],
    }
    return _request(token, "POST", API_BASE + f"messages/{message_id}/modify",
                    json_body=body, client=client)


def trash(token: str, message_id: str, *, client: httpx.Client | None = None) -> dict:
    message_id = _checked(message_id, GMAIL_ID)
    return _request(token, "POST", API_BASE + f"messages/{message_id}/trash", client=client)


def list_labels(token: str, *, client: httpx.Client | None = None) -> dict:
    return _request(token, "GET", API_BASE + "labels", client=client)


def profile(token: str, *, client: httpx.Client | None = None) -> dict:
    return _request(token, "GET", API_BASE + "profile", client=client)


def account_address(token: str, *, client: httpx.Client | None = None) -> str:
    """The Gmail account's own address, which a sent message's From names."""
    address = profile(token, client=client).get("emailAddress")
    if not isinstance(address, str) or not _ADDRESS.fullmatch(address):
        logger.warning("gmail: the profile named no usable address")
        raise GmailError(None, "gmail_unavailable")
    return address


# One addr-spec on one line: it becomes the From header.
_ADDRESS = re.compile(r"[^\s@<>,\"]+@[^\s@<>,\"]+")


def send_raw(
    token: str, msg_bytes: bytes, *, thread_id: str | None = None,
    client: httpx.Client | None = None,
) -> dict:
    """Send an RFC 822 message as a multipart media upload; Gmail's answer.

    A media upload rather than the JSON ``raw`` field, whose base64 body is
    limited far below Gmail's message limit. Gmail removes a ``Bcc`` header
    itself and delivers to it.
    """
    if thread_id is not None:
        thread_id = _checked(thread_id, GMAIL_ID)
    if len(msg_bytes) > MAX_MESSAGE_BYTES:
        raise GmailError(None, "message_too_large")
    boundary = "istota-" + secrets.token_hex(16)
    while boundary.encode() in msg_bytes:
        boundary = "istota-" + secrets.token_hex(16)
    metadata = {"threadId": thread_id} if thread_id else {}
    body = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\n"
        "Content-Type: message/rfc822\r\n\r\n"
    ).encode() + msg_bytes + f"\r\n--{boundary}--\r\n".encode()
    return _request(
        token, "POST", UPLOAD_URL, params={"uploadType": "multipart"}, content=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"}, client=client,
    )


def message_id_header(
    token: str, message_id: str, *, client: httpx.Client | None = None,
) -> str | None:
    """The ``Message-ID`` Gmail stored for ``message_id``, which may not be ours."""
    answer = get_message(token, message_id, format="metadata",
                         metadata_headers=("Message-ID",), client=client)
    for header in (answer.get("payload") or {}).get("headers") or []:
        if isinstance(header, dict) and str(header.get("name", "")).lower() == "message-id":
            value = header.get("value")
            return value if isinstance(value, str) and value else None
    return None


def b64url_bytes(data: str) -> bytes:
    """Gmail's unpadded URL-safe base64, decoded; ``b""`` when it is not that."""
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (ValueError, TypeError):
        return b""


def b64url_decode(data: str) -> str:
    return b64url_bytes(data).decode("utf-8", errors="replace")


def message_bodies(part: dict) -> tuple[str, str]:
    """The first text/plain and the first text/html body under ``part``."""
    plain = html = ""
    stack = [part]
    while stack:
        current = stack.pop(0)
        mime = (current.get("mimeType") or "").lower()
        data = (current.get("body") or {}).get("data")
        if data and mime == "text/plain" and not plain:
            plain = b64url_decode(data)
        elif data and mime == "text/html" and not html:
            html = b64url_decode(data)
        stack.extend(current.get("parts") or [])
    return plain, html


@dataclass(frozen=True)
class GmailAccess:
    """What a user's Google connection allows on Gmail, read with no key."""

    level: str      # "readonly" | "full"
    refused: bool   # Google refused the refresh token; a reconnect is needed

    @property
    def permission(self) -> str:
        return "read_send" if self.level == "full" else "read"


def gmail_access(conn, config, user_id: str) -> GmailAccess | None:
    """The Gmail level the user's grant carries within the operator's ceiling.

    None when Google Workspace is off, the user has no token row, or the grant
    cut to the ceiling holds no Gmail scope. Reads no token, so the email CLI
    can ask it host-side; whether a token can be minted is the channel's.
    """
    from istota import db
    from istota.credentials.google_scopes import levels_from_scopes
    from istota.credentials.google_tokens import usable_scopes

    gw_config = getattr(config, "google_workspace", None)
    if gw_config is None or not gw_config.enabled:
        return None
    scopes = usable_scopes(conn, config, user_id)
    if scopes is None:
        return None
    level = levels_from_scopes(scopes).get("gmail")
    if level not in LEVELS:
        return None
    return GmailAccess(level=level, refused=db.google_token_state(conn, user_id) == "refused")
