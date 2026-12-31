"""The fixed WhatsApp webhook: bounds, authentication, normalization, ingest.

Three phases, and the order between them is the module's whole design.

**Authenticate, then read.** Bounds and content type first, then the HMAC over
the exact raw bytes, and only then `json.loads`. A signature check that runs
after the parse has already fed a parser to an unauthenticated caller, and a
403 that arrives as a 400 has told them the body was read.

**Normalize the whole batch before the transaction opens.** Meta may put
several entries, changes, messages and statuses in one POST, and PyWa's own
parsers read `entry[0]["changes"][0]["value"]["messages"][0]` — the first of
each and nothing else. Walking all of them here is one half of why the
normalizer is local; the other is that a malformed element must not leave the
first message applied behind a 200 nobody will retry. Nothing is written until
every element has parsed.

**One transaction for the batch.** The dedup claim, the identity enrollment,
the confirmation answer and the task creation commit together or not at all,
which is why the binding CRUD takes a connection rather than a path: a second
connection opened under an open write transaction waits out the full busy
timeout and then raises (`.claude/rules/notifications.md`). A database failure
rolls back and answers 503, so Meta retries; a complete or wholly duplicate
batch answers an empty 200.

**Accepted private turns own a canonical room.** The room, native binding,
membership, transcript and permanent pre-room alias share the batch transaction.
A group has its own path in `groups.py`, reached only for a Baileys event
carrying group context.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from istota import commands, confirmations, db
from istota.rooms import catch_up
from istota.rooms import veto as room_veto
from istota.rooms.offers import whatsapp_answer_refusal
from ...config import Config
from istota.lib.http_headers import header_value
from ..ingest import describe_attachment_only_message, record_phone_turn
from . import (
    bsuid_fingerprint,
    holds,
    identity as identity_rules,
    media as media_rules,
    message_fingerprint,
    whatsapp_conversation_token,
)
from ._types import (
    InboundWhatsAppEvent,
    WhatsAppDeliveryEvent,
    WhatsAppDeliveryStatus,
    WhatsAppEvent,
    WhatsAppGroupRoster,
    WhatsAppIdentityChange,
    WhatsAppInboundMedia,
    WhatsAppUserIdentity,
)
from .client import SIGNATURE_HEADER, verify_signature

logger = logging.getLogger(__name__)

#: The spec's application limit. nginx keeps its own, set high enough above
#: this that an oversize body still reaches the application and gets istota's
#: own answer rather than nginx's 413 page.
MAX_WEBHOOK_BODY = 256 * 1024

#: Meta's challenge is a decimal integer. It is echoed back verbatim on an
#: unauthenticated-until-the-token-matches endpoint, so the shape is bounded
#: rather than reflected as given.
MAX_CHALLENGE_CHARS = 64

#: How far ahead of the receiving instant an event timestamp may sit and still
#: be taken as given. Meta's timestamp is authenticated but is not our clock,
#: and it is the sole input to the 24-hour service window — a value hours ahead
#: would authorise a free-form send long after the user stopped writing.
FUTURE_EVENT_MARGIN = timedelta(minutes=5)

UNSUPPORTED_REPLY = (
    "That WhatsApp message type is not supported yet. "
    "Please resend the request as text."
)
HELP_REPLY = (
    "This is an Istota assistant. Send a request as text or a voice note and "
    "you will get one reply. Send STOP to stop messages, START to resume."
)
STOP_REPLY = "You will get no further WhatsApp messages. Send START to resume."
START_REPLY = "WhatsApp messages are on again."
MEDIA_FAILED_REPLY = (
    "That image could not be fetched. Please send it again."
)
"""What a message whose file never made it earns, instead of `UNSUPPORTED_REPLY`.

The two are deliberately distinguishable, and that is the whole point of
`WhatsAppInboundMedia.error`: "not supported yet" tells somebody to stop
sending photographs, which is the wrong instruction for a download that failed,
a file past the per-file cap, or a pre-check that could not be answered. This
one asks for the thing they already did.
"""

MEDIA_FAILED_AUDIO_REPLY = (
    "That voice message could not be fetched. Please send it again."
)
"""`MEDIA_FAILED_REPLY` for a voice note, on the same logical key."""

MEDIA_FAILED_GIF_REPLY = "That GIF could not be fetched. Please send it again."
"""`MEDIA_FAILED_REPLY` for a GIF, on the same logical key."""

MEDIA_ONLY_PROMPT = "The user sent an image with no caption."
"""The prompt an uncaptioned image becomes.

Fixed English, not a format string and not model output. The attachments
section `executor.build_prompt` appends names the file, and
`prepare_image_attachments` supplies the pixels and the OCR block, so the model
has everything it needs — this sentence is there so the prompt is not empty and
so the turn reads correctly in task history.
"""


def media_stand_in(
    media: WhatsAppInboundMedia | None, attachments: list[str],
) -> str:
    """The prompt a message with a file and no words becomes.

    A voice note with its file attached takes the web composer's own
    descriptor, so the turn reads the same whichever surface it came from and
    the executor appends the transcript. Everything else, an uncaptioned image
    included, keeps `MEDIA_ONLY_PROMPT`. Shared with the relay reply path,
    which builds the same task for a quoted answer.
    """
    if media is not None and media.kind == "audio" and attachments:
        return describe_attachment_only_message(attachments)
    return MEDIA_ONLY_PROMPT


GIF_ONLY_PROMPT = "The user sent a GIF with no caption."
"""`MEDIA_ONLY_PROMPT` for a GIF, which is attached as a still of its frames."""

GIF_FRAMES_NOTE = (
    "[A GIF: the attached image shows up to four of its frames in order, "
    "left to right, then top to bottom.]"
)
"""What a GIF turn says about its one attached image (ISSUE-647), so the model
does not read four frames as four pictures."""


def media_turn_text(
    text: str, media: WhatsAppInboundMedia | None, attachments: list[str],
) -> str:
    """The prompt a turn that carries an attached file becomes.

    The words when there are any, else `media_stand_in`; a GIF adds
    `GIF_FRAMES_NOTE` either way. One place for the direct chat, a group and
    the relay reply path.
    """
    if media is not None and media.kind == "gif" and attachments:
        return f"{text or GIF_ONLY_PROMPT}\n{GIF_FRAMES_NOTE}"
    return text or media_stand_in(media, attachments)


_TEXT_TYPES = frozenset({"text"})

#: A change to a message that already had its turn: recorded, answered by
#: nothing. Cloud's normalizer and the Baileys sidecar both produce them.
SILENT_TYPES = frozenset({"reaction", "edited", "revoked"})

_CALLBACK_TYPES = frozenset({"interactive", "button"})

#: Meta's status vocabulary, mapped onto the ledger's. `played` is deliberately
#: absent: it is a voice-message event the ledger has no state for, and
#: inventing one would put a row into a state no transition rule covers.
_STATUS_MAP: dict[str, WhatsAppDeliveryStatus] = {
    "sent": "sent",
    "delivered": "delivered",
    "read": "read",
    "failed": "failed",
}


class WhatsAppWebhookError(ValueError):
    """A safe HTTP-facing rejection. The reason never carries payload data."""

    def __init__(self, reason: str, status_code: int = 403) -> None:
        super().__init__(reason)
        self.status_code = status_code


@dataclass(frozen=True)
class WhatsAppEventResult:
    """What one normalized event did, for the caller to act on after commit.

    Everything that reaches Meta happens **after** this record crosses the
    commit: a command dispatch, a fixed reply, an operator alert. Calling out
    from inside the transaction would hold a write lock across a network round
    trip, and a send that succeeded inside a transaction that then rolled back
    would be a message with no record of itself.
    """

    disposition: str
    user_id: str | None = None
    task_id: int | None = None
    response_text: str | None = None
    response_logical_key: str | None = None
    command_text: str | None = None
    # A tuple rather than one slot: a single status callback can owe both an
    # undelivered-message notice and a billing-circuit notice, which are
    # different things under different dedup keys.
    pending_alerts: tuple[object, ...] = ()
    # The STOP acknowledgement and nothing else. The spec makes it one
    # best-effort message *after* the opt-out is stored, so the send has to
    # pass a gate the opt-out has just closed. A flag on the result rather than
    # a disposition check at the send site, so the one exception is declared
    # where it is decided and cannot be widened by a string comparison drifting.
    response_ignores_opt_out: bool = False
    # The held number's id, when its message is owed the hold's own reply
    # (`holds.issue_challenge`, after the commit). That reply and the one to a
    # wrong code are the only sends a hold lets through.
    number_hold_id: str | None = None
    response_ignores_hold: bool = False
    # The room a group member's `!command` acts on; None for a direct chat,
    # whose commands act on the user's own WhatsApp conversation.
    conversation_token: str | None = None
    # D14: the host left this group, so the bridge leaves it after the commit.
    leave_group_jid: str | None = None
    # A group with no room, whose roster the sidecar has sent already: the
    # bridge asks for it again after the replies, and the room is made from it
    # (#1403).
    roster_group_jid: str | None = None
    # A reply that goes into this group room rather than the sender's own
    # chat (the veto's answer, multiplayer D8), on `group_post_owner`'s ledger.
    group_post_room: str | None = None
    group_post_owner: str | None = None
    # A group ack whose task was created held (ISSUE-655): the bridge reacts
    # to `react_message_id` in `react_jid` after the commit, then settles.
    react_jid: str | None = None
    react_message_id: str | None = None
    react_turn_id: int | None = None
    # The ack's type, which picks its reaction list (ISSUE-657).
    react_ack_type: str | None = None
    # A held mail draft the user approved by reply (#1316): released after
    # the commit, whose report replaces `response_text`, as
    # `transport/email/answers.AnswerAck.release_draft_id` is.
    release_draft_id: int | None = None
    release_recipients: str = ""
    # The user's language, which the release report is rendered in; the
    # recipients above are already rendered in it.
    release_language: str = "en"


# ---------------------------------------------------------------------------
# GET: Meta's subscription handshake
# ---------------------------------------------------------------------------


def verify_subscription(config: Config, params: Mapping[str, str]) -> str:
    """The challenge to echo back as plain text, or a raised rejection.

    `hub.verify_token` is a shared secret that Meta sends as a *query value*,
    which is why the deployment's nginx must not log the query string for this
    path. The comparison is constant time for the same reason any secret
    comparison is, and an empty configured token refuses outright rather than
    matching an empty presented one.
    """
    cloud = config.whatsapp.cloud
    if not cloud.verify_token:
        raise WhatsAppWebhookError("whatsapp verify token not configured", 503)
    if params.get("hub.mode") != "subscribe":
        raise WhatsAppWebhookError("unsupported hub mode", 400)
    presented = params.get("hub.verify_token") or ""
    # Bytes, not str. `hmac.compare_digest` raises TypeError on a non-ASCII
    # `str`, and this is a query value a caller chose — so the str form turns
    # one unauthenticated GET carrying `?hub.verify_token=tokën` into a 500 and
    # a traceback, where a 403 belongs. `client.verify_signature` documents
    # exactly this hazard for the signature header; it is the same mistake on
    # the other secret comparison. Encoding is constant time and leaks only the
    # length, which a wrong-length token has already decided.
    if not hmac.compare_digest(presented.encode(), cloud.verify_token.encode()):
        raise WhatsAppWebhookError("verify token mismatch", 403)
    challenge = params.get("hub.challenge") or ""
    # `isascii()` as well as `isdecimal()`: the latter is True for Arabic-Indic,
    # Devanagari and a dozen other digit sets, and this value is echoed back
    # verbatim from a route that answers before anything authenticates it.
    if (
        not challenge.isascii()
        or not challenge.isdecimal()
        or len(challenge) > MAX_CHALLENGE_CHARS
    ):
        raise WhatsAppWebhookError("invalid hub challenge", 400)
    return challenge


# ---------------------------------------------------------------------------
# POST: bounds, signature, normalization
# ---------------------------------------------------------------------------


def parse_webhook(
    config: Config, raw_body: bytes, headers: Mapping[str, str]
) -> list[WhatsAppEvent]:
    """Authenticate one POST and return its normalized events.

    Raises :class:`WhatsAppWebhookError` and writes nothing. The order of the
    guards is the contract: size, content type, configured secret, signature,
    decode, normalize.
    """
    if len(raw_body) > MAX_WEBHOOK_BODY:
        raise WhatsAppWebhookError("webhook body too large", 413)
    content_type = header_value(headers, "content-type").partition(";")[0].strip()
    if content_type.casefold() != "application/json":
        raise WhatsAppWebhookError("unsupported content type", 415)
    if not config.whatsapp.cloud.app_secret:
        # Refusing to serve, not refusing this request: with no secret the
        # validator would verify an HMAC under an empty key. See `client.py`.
        raise WhatsAppWebhookError("whatsapp app secret not configured", 503)
    if not verify_signature(
        config.whatsapp.cloud.app_secret, raw_body,
        header_value(headers, SIGNATURE_HEADER),
    ):
        raise WhatsAppWebhookError("invalid signature")
    try:
        payload = json.loads(raw_body)
    except (ValueError, RecursionError):
        # `ValueError` covers `UnicodeDecodeError` and `JSONDecodeError` both.
        # `RecursionError` is the one that is neither, and it is not
        # hypothetical: a deeply nested body — `b"[" * 60000` — blows the
        # interpreter stack inside the decoder, and an authenticated sender
        # chooses the body. A 500 with a traceback is the wrong answer to
        # something this module's own contract calls malformed.
        raise WhatsAppWebhookError("invalid json body", 400) from None
    return normalize_payload(config, payload)


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise WhatsAppWebhookError(f"invalid {name}", 400)
    return value


def _sequence(value: object, name: str) -> Sequence[Mapping[str, object]]:
    if not isinstance(value, list):
        raise WhatsAppWebhookError(f"invalid {name}", 400)
    return [_mapping(item, name) for item in value]


def _required_text(values: Mapping[str, object], name: str, what: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value:
        raise WhatsAppWebhookError(f"missing {what}", 400)
    return value


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _event_time(values: Mapping[str, object]) -> datetime:
    raw = values.get("timestamp")
    try:
        seconds = int(str(raw))
    except (TypeError, ValueError):
        raise WhatsAppWebhookError("invalid event timestamp", 400) from None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise WhatsAppWebhookError("invalid event timestamp", 400) from None


def _identity(contact: Mapping[str, object]) -> WhatsAppUserIdentity:
    profile = contact.get("profile")
    profile = profile if isinstance(profile, Mapping) else {}
    return WhatsAppUserIdentity(
        bsuid=_optional_text(contact.get("user_id")) or "",
        wa_id=_optional_text(contact.get("wa_id")),
        username=_optional_text(profile.get("username")),
    )


_NO_IDENTITY = WhatsAppUserIdentity(bsuid="", wa_id=None, username=None)


def _identity_for(
    message: Mapping[str, object], contacts: Sequence[Mapping[str, object]]
) -> WhatsAppUserIdentity:
    """Pair a message with the contact that sent it.

    By the sender id, never by position. PyWa takes `contacts[0]` for every
    message in the value, which is fine while a value holds one of each and is
    a **principal takeover** when it does not: the identity is what decides
    which Istota user the message may act as, so attributing the second
    message to the first sender hands one person's tasks to another.

    A sender matching no contact yields the empty identity rather than a
    guess, and the caller drops it as an unknown sender. The one positional
    case left is a message with no `from` at all beside exactly one contact,
    which is unambiguous.
    """
    raw_sender = message.get("from")
    if raw_sender is not None and not isinstance(raw_sender, str):
        # Present but not a string. Telling this from absent matters:
        # `_optional_text` answers None for both, and the absent branch below
        # falls back to positional attribution — so an `int` or a `list` in
        # `from` would take that fallback and be attributed to `contacts[0]`,
        # which is the takeover this function exists to prevent, arriving by
        # the one door it was not watching.
        return _NO_IDENTITY
    sender = _optional_text(raw_sender)
    if sender is None:
        return _identity(contacts[0]) if len(contacts) == 1 else _NO_IDENTITY
    for contact in contacts:
        if sender in (
            contact.get("user_id"), contact.get("wa_id"),
            contact.get("parent_user_id"),
        ):
            return _identity(contact)
    return _NO_IDENTITY


def _message_shape(message: Mapping[str, object]) -> tuple[str, str | None, str | None]:
    """``(message_type, text, callback_data)`` for one message object.

    Every shape istota does not act on gets a distinguishing type rather than
    being lumped into one bucket, because the reply policy differs: an
    unsupported media message earns one fixed reply and an edit, a deletion or
    a reaction earns silence.
    """
    declared = _optional_text(message.get("type")) or "unknown"
    if "edit" in message:
        return "edited", None, None
    if "revoke" in message:
        return "revoked", None, None
    if declared in _TEXT_TYPES:
        body = message.get("text")
        body = body.get("body") if isinstance(body, Mapping) else None
        return "text", body if isinstance(body, str) else "", None
    if declared == "image":
        # **The caption rides `text`**, which is what makes every gate in
        # `_dispatch_inbound` apply to it with no new code: `STOP` on a
        # photograph opts out, `!usage` runs, a `YES` answers the parked
        # confirmation. A caption is a message, and there is no reason for it
        # to mean something different because a file came with it.
        image = message.get("image")
        image = image if isinstance(image, Mapping) else {}
        return "image", _optional_text(image.get("caption")), None
    if declared == "audio":
        # No caption: Cloud audio carries none. A voice note's words are
        # transcribed in the executor, after every gate here has run, so a
        # spoken "STOP" or "yes" never opts out or answers anything.
        return "audio", None, None
    if declared == "interactive":
        interactive = message.get("interactive")
        interactive = interactive if isinstance(interactive, Mapping) else {}
        reply = interactive.get("button_reply") or interactive.get("list_reply")
        reply = reply if isinstance(reply, Mapping) else {}
        return "interactive", None, _optional_text(reply.get("id"))
    if declared == "button":
        button = message.get("button")
        button = button if isinstance(button, Mapping) else {}
        return "button", None, _optional_text(button.get("payload"))
    return declared, None, None


def _inbound_event(
    message: Mapping[str, object],
    contacts: Sequence[Mapping[str, object]],
    *,
    waba_id: str,
    phone_number_id: str,
) -> InboundWhatsAppEvent:
    message_type, text, callback_data = _message_shape(message)
    context = message.get("context")
    context = context if isinstance(context, Mapping) else {}
    # A `group_id` on the *message* object is what makes it a group chat —
    # `pywa.types.chat.Chat.from_message` (4.4) reads exactly that key and
    # nothing else, which is the nearest thing to a citation available without
    # a live capture. It is read here rather than in the resolver so the caller
    # can refuse before any identity lookup happens, and it rides on the type
    # because the record models a direct conversation and a group is not one.
    if "group_id" in message:
        message_type = "group"
        text = None
        callback_data = None
    # **After the group arm, and that ordering is the guard.** The group gate
    # in `_dispatch_inbound` runs inside the transaction, while the fetch this
    # record authorizes happens before it — so a group image must carry no
    # record at all, which the reset above arranges by taking `image` off the
    # type. Cloud groups stay refused (D6). A Baileys group's file does cross,
    # and `stage_inbound_media` asks `groups.media_recipient` whose inbox, if
    # anyone's, it reaches (ISSUE-646).
    media = (
        _pending_media(message, message_type)
        if message_type in media_rules.MEDIA_KINDS else None
    )
    return InboundWhatsAppEvent(
        message_id=_required_text(message, "id", "message id"),
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        from_user=_identity_for(message, contacts),
        message_type=message_type,
        text=text,
        callback_data=callback_data,
        reply_to_message_id=_optional_text(context.get("id")),
        sent_at=_event_time(message),
        media=media,
    )


def _pending_media(
    message: Mapping[str, object], kind: str,
) -> WhatsAppInboundMedia:
    """The media record for a Cloud `image` or `audio`, naming bytes to fetch.

    *kind* is Meta's declared type and the record's kind; the object holding
    the id and mimetype is the one named by it (`message["audio"]`).

    Meta's callback carries a media id rather than the file, so what this
    builds is a record with an empty `staged_path` and a `remote_id`:
    `providers.whatsapp_cloud.stage_cloud_media` is what turns one into the
    other, before the route opens its transaction.

    A record with neither — one this normalizer built and nothing staged — is
    refused by `_media_for_user` rather than attached, so the wiring being
    absent is a `media_failed` reply and not a staged path on a task.

    `mime_type` is the declared type and decides nothing; the sniff in
    `media.stage_to_attachment` is authoritative, because a sender controls
    what they upload and the file is about to be decoded by Pillow and copied
    into somebody's workspace.

    A missing id is a record carrying the kind's `no_id` reason rather than no
    record: dropping it would send a *captioned* image back through the
    narrowed `unsupported_type` gate, which answers "not supported" for what is
    really a payload this normalizer could not read.
    """
    part = message.get(kind)
    part = part if isinstance(part, Mapping) else {}
    remote_id = _optional_text(part.get("id"))
    if not remote_id:
        # No value off the wire in the log line: the id is what could not be
        # read, and a message id is already a fingerprint by the time anything
        # here logs one.
        logger.warning(
            "whatsapp.inbound.media_unreadable kind=%s: the message named no "
            "media id", kind,
        )
        return WhatsAppInboundMedia(
            staged_path="", mime_type="", byte_count=0, attached_for_user="",
            error=media_rules.reason(kind, "no_id"), kind=kind,
        )
    if kind == "audio":
        # Logged and nothing more: a forwarded audio file is handled exactly
        # as a recorded voice note, as the web composer handles both.
        logger.debug(
            "whatsapp.inbound.audio voice=%s",
            "true" if part.get("voice") is True else "false",
        )
    return WhatsAppInboundMedia(
        staged_path="",
        # Printable and bounded, in `media.py` because `client.fetch_media`
        # reads the same field off Meta's media-url answer and the two must
        # not drift on what a value fit to log is.
        mime_type=media_rules.bounded_media_type(part.get("mime_type")),
        byte_count=0,
        attached_for_user="",
        error=None,
        remote_id=remote_id,
        kind=kind,
    )


def _delivery_event(
    status: Mapping[str, object], *, waba_id: str, phone_number_id: str,
) -> WhatsAppDeliveryEvent | None:
    mapped = _STATUS_MAP.get(
        (_optional_text(status.get("status")) or "").strip().lower()
    )
    if mapped is None:
        return None
    pricing = status.get("pricing")
    pricing = pricing if isinstance(pricing, Mapping) else {}
    billable = pricing.get("billable")
    if billable is not None and not isinstance(billable, bool):
        # Present and the wrong type is **not** the same as absent, and only
        # one of the two is safe to treat as silence. `billable` is the single
        # input to the free-guard circuit, so a Graph version that started
        # sending `"true"` instead of `true` would leave the guard reading
        # "Meta said nothing" for ever, with no send blocked and nothing in any
        # log to say the guard had stopped working. The value is still refused
        # — deriving one is what the spec forbids — but the refusal is loud.
        logger.warning(
            "whatsapp.delivery.pricing_unreadable type=%s: `billable` is not a "
            "boolean, so the free-guard circuit cannot read it",
            type(billable).__name__,
        )
    errors = status.get("errors")
    error_code = None
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, Mapping) and isinstance(item.get("code"), (int, str)):
                error_code = str(item["code"])
                break
    return WhatsAppDeliveryEvent(
        message_id=_required_text(status, "id", "status message id"),
        waba_id=waba_id,
        phone_number_id=phone_number_id,
        recipient_id=_optional_text(status.get("recipient_id")) or "",
        status=mapped,
        occurred_at=_event_time(status),
        error_code=error_code,
        # `billable` is read, never derived. PyWa's own `Pricing.from_dict`
        # infers it from `type == "regular"` when the field is absent; here an
        # absent field stays None, because a guess is what opens — or fails to
        # open — the billing circuit.
        billable=billable if isinstance(billable, bool) else None,
        pricing_model=_optional_text(pricing.get("pricing_model")),
        pricing_category=_optional_text(pricing.get("category")),
        pricing_type=_optional_text(pricing.get("type"))
        or _optional_text(pricing.get("pricing_type")),
    )


def normalize_payload(config: Config, payload: object) -> list[WhatsAppEvent]:
    """Walk an authenticated Meta payload into local records.

    Every entry, every change, every message and every status. A payload naming
    another WABA, object, messaging product or business phone number is a 403
    and yields nothing; a structurally broken one is a 400 and also yields
    nothing, so a partial batch can never be acknowledged.
    """
    cloud = config.whatsapp.cloud
    body = _mapping(payload, "webhook body")
    if body.get("object") != "whatsapp_business_account":
        raise WhatsAppWebhookError("unexpected webhook object")
    events: list[WhatsAppEvent] = []
    entries = body.get("entry")
    if not isinstance(entries, list) or not entries:
        raise WhatsAppWebhookError("invalid entry list", 400)
    for entry in _sequence(entries, "entry list"):
        waba_id = _required_text(entry, "id", "waba id")
        if waba_id != cloud.waba_id:
            raise WhatsAppWebhookError("unexpected whatsapp business account")
        for change in _sequence(entry.get("changes"), "change list"):
            field = _optional_text(change.get("field"))
            if field != "messages":
                # Acknowledged, and logged by name only — the value carries
                # message bodies and identifiers whatever the field is. The
                # name is bounded and slugged first: it is an arbitrary string
                # up to the body cap, newlines included, and the admin Logs
                # pane reads that file back line by line, so an unbounded value
                # forges log records and a large one writes kilobytes per
                # change element. Same rule, same reason, as
                # `notification_resolvers`' `_slug` on a model-supplied
                # `alert_type`.
                logger.info(
                    "whatsapp.inbound.ignored_field field=%s", _slug(field or ""),
                )
                continue
            value = _mapping(change.get("value"), "change value")
            if value.get("messaging_product") != "whatsapp":
                raise WhatsAppWebhookError("unexpected messaging product")
            metadata = _mapping(value.get("metadata"), "metadata")
            if metadata.get("phone_number_id") != cloud.phone_number_id:
                raise WhatsAppWebhookError("unexpected business phone number")
            contacts = _sequence(value.get("contacts", []), "contact list")
            for message in _sequence(value.get("messages", []), "message list"):
                events.append(_inbound_event(
                    message, contacts,
                    waba_id=waba_id, phone_number_id=cloud.phone_number_id,
                ))
            for status in _sequence(value.get("statuses", []), "status list"):
                delivery = _delivery_event(
                    status,
                    waba_id=waba_id, phone_number_id=cloud.phone_number_id,
                )
                if delivery is not None:
                    events.append(delivery)
    return events


# ---------------------------------------------------------------------------
# The inbound transaction
# ---------------------------------------------------------------------------


#: Everything a log line may keep of a sender-supplied name.
_SLUG_KEEP = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._-")


def _slug(value: str, *, limit: int = 48) -> str:
    """Bound and flatten a sender-supplied string before it reaches a log line.

    Newlines are why this is not a plain slice: the rotating app log is read
    back line by line by the admin Logs pane, so a value carrying one forges a
    record. Anything outside the keep set becomes `-`, lossily and on purpose —
    this is for recognising a field name, not reproducing it.
    """
    lowered = value.strip().lower()[:limit]
    return "".join(c if c in _SLUG_KEEP else "-" for c in lowered)


def _sql_datetime(moment: datetime) -> str:
    """The `datetime('now')` spelling every column on the binding holds."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _window_stamp(sent_at: datetime) -> str:
    """The service-window value an authenticated event may write.

    Clamped forward only. `touch_whatsapp_binding` refuses to move the stored
    value backwards in SQL, so between the two a replayed, delayed or
    forward-dated event can neither reopen a closed window nor extend an open
    one past the margin.
    """
    now = datetime.now(timezone.utc)
    if sent_at > now + FUTURE_EVENT_MARGIN:
        return _sql_datetime(now)
    return _sql_datetime(sent_at)


def _alerts(*raised: object) -> tuple[object, ...]:
    """The buffered alerts a result carries, with the nothings dropped.

    Every producer here returns `None` when it wrote no row — a bump rather
    than an insert, or a caller with no user to address — and `push_off_surface`
    treats `None` as one of the three harmless nothings. Filtering at the
    boundary keeps a `pending_alerts` tuple meaning "rows to push" rather than
    "slots somebody may have filled".
    """
    return tuple(item for item in raised if item is not None)


#: `identity.Resolution` under the name this module's callers already use.
#: The record moved with the resolution it describes; nothing here constructs
#: one any more, so the alias exists for readers and for the type annotations
#: below rather than as a second declaration.
_Resolution = identity_rules.Resolution


def _write_send_id_alert(conn, user_id: str, bsuid: str) -> object | None:
    """One deduplicated operator alert about two rows claiming one destination.

    Distinct from the identity-mismatch alert above, and worth being: that one
    says a message was refused, this one says a message was accepted and its
    reply will take the fallback route. Deduplicated on the destination, so a
    user who keeps writing bumps one row rather than firing a push per message.
    """
    from istota.notifications.resolvers import task_alert

    fingerprint = bsuid_fingerprint(bsuid)
    return task_alert.write(
        conn, user_id,
        dedup_key=f"whatsapp-send-id:{fingerprint}",
        title="WhatsApp send id already assigned",
        body=(
            "This user's WhatsApp destination is recorded against another "
            "user's binding, so it was left alone and replies will fall back "
            "to the bootstrap number. Clear the stale binding with `istota "
            "user ensure --name USER --reset-whatsapp-identity`."
        ),
        params={"identity_fingerprint": fingerprint},
    )


def _resolve_user(
    conn, event: InboundWhatsAppEvent, *, provider: str
) -> _Resolution:
    """Which Istota user this authenticated message may act as.

    `identity.resolve_inbound_identity`, one indirection thick. The five rules
    and the order that makes them safe are stated there, once, because they
    are the same five rules for both adapters and only the field they read
    differs. The wrapper survives because the name is where a reader following
    the webhook path looks for the answer — not because anything else calls
    it; `_handle_inbound` is the only caller.
    """
    return identity_rules.resolve_inbound_identity(
        conn, event.from_user, provider=provider,
    )


def _claim(conn, event: InboundWhatsAppEvent, user_id: str, disposition: str) -> bool:
    try:
        conn.execute(
            "INSERT INTO processed_whatsapp "
            "(message_id, user_id, task_id, disposition, message_type, received_at) "
            "VALUES (?, ?, NULL, ?, ?, datetime('now'))",
            (event.message_id, user_id, disposition, event.message_type),
        )
        return True
    except sqlite3.IntegrityError:
        return False


def _set_disposition(conn, event, disposition: str, task_id: int | None = None) -> None:
    conn.execute(
        "UPDATE processed_whatsapp SET disposition = ?, task_id = ? "
        "WHERE message_id = ?",
        (disposition, task_id, event.message_id),
    )


def _own_parked_confirmation(conn, user_id: str, token: str):
    """The question parked in *this* WhatsApp conversation, or ``None``.

    `confirmations.resolve` falls through to Path C — the user's single open
    question on any surface — which is right for Talk and web and is not right
    here, for the reason the SMS webhook gives at the same place: a texted
    `YES` reaching Path C could approve the untrusted-email confirmation gate,
    and `apply_answer` with `trust_sender` then writes a permanent trust row
    for somebody else's correspondent. Path A needs a surface-native response
    id WhatsApp does not have, so this is Path B; `private_chat_resolution`
    adds the questions a shared room parked in this chat. `!confirm <id>
    yes|no` stays the explicit route to any other surface's question.

    Selected by source type in the query, so a newer park of another source
    in this chat (a scheduled job whose room is the chat) cannot hide it
    (#1129; `_other_parked_confirmation`).
    """
    if not _confirmation_tokens(conn, token):
        return None
    return db.get_pending_confirmation(
        conn, token, user_id=user_id, source_type="whatsapp",
    )


def _other_parked_confirmation(conn, user_id: str, token: str):
    """The newest question another source parked in this chat, or ``None``.

    A scheduled job whose room is the chat parks here, but its question is
    never sent to WhatsApp (the scheduler asks in the chat only for a
    whatsapp-origin task), so a bare answer is not an answer to it. The
    webhook still consumes that answer rather than letting it fall through to
    task creation, whose `cancel_for_conversation` would cancel the question
    (#1129).
    """
    if not _confirmation_tokens(conn, token):
        return None
    return db.get_pending_confirmation(conn, token, user_id=user_id)


def _not_this_chats_question(conn, task) -> str:
    """The reply to a bare answer that reached only another source's park:
    what is waiting, and the command that answers it by id. No Markdown and
    no closing period, as in `private_replies.whatsapp_confirmation_body`."""
    return (
        f"A bare yes or no answers only a question asked in this chat. "
        f"Task #{task.id} is waiting: {confirmations.describe(conn, task)}\n\n"
        f"Reply !confirm {task.id} yes or !confirm {task.id} no"
    )


def private_chat_resolution(conn, user_id: str, token: str | None = None):
    """What a bare answer in ``user_id``'s own WhatsApp chat lands on.

    The question asked in this chat (`_own_parked_confirmation`) and those a
    shared room parked here privately (`confirmations.resolve_parked_here`,
    the rule web and Talk use) are counted together: one resolves, several
    are ambiguous and approve nothing, since each was told `Reply YES or NO`
    when it was the only one waiting. Never `resolve`'s Path C. ``token`` is
    the chat's room as `_dispatch_inbound` resolves it.
    """
    from ..routing import private_phone_room

    if token is None:
        surface_ref = whatsapp_conversation_token(user_id)
        token = db.resolve_room_token(conn, "whatsapp", surface_ref) or surface_ref
    waiting = []
    own = _own_parked_confirmation(conn, user_id, token)
    if own is not None:
        waiting.append(own)
    room = private_phone_room(conn, "whatsapp", user_id)
    if room is not None:
        here = confirmations.resolve_parked_here(conn, room, user_id)
        for task in here.ambiguous or ((here.task,) if here.task else ()):
            if all(task.id != seen.id for seen in waiting):
                waiting.append(task)
    if len(waiting) > 1:
        return confirmations.Resolution(ambiguous=tuple(waiting))
    return confirmations.Resolution(task=waiting[0] if waiting else None)


def _confirmation_tokens(conn, token: str) -> list[str]:
    """Only this live room's history, never a deleted room's old phone alias."""
    if conn.execute(
        "SELECT 1 FROM room_token_migration WHERE old_token=?", (token,),
    ).fetchone() and db.get_room(
        conn, db._canonical_room_token(conn, token, cross_surface=False),
    ) is None:
        return []
    return db._room_ref_tokens(conn, token, include_surface_refs=False)


def record_whatsapp_turn(
    conn, config, user_id, text, *, record_only=False, external_id=None,
    reply_to_content=None, attachments=None, quoted_message_id=None,
):
    """Record a private accepted turn; groups keep their own inbound path.

    ``quoted_message_id`` is the provider id of the message this one quotes.
    Only a quote of a private reply (ISSUE-608) means anything here: it is
    resolved to the tagged row it was sent from, which `record_inbound` then
    links the turn through. A quote of anything else is ignored, as it always
    was. The relay's quote match runs before this and keeps precedence.
    """
    from istota.rooms.private_replies import quoted_private_reply

    surface_ref = whatsapp_conversation_token(user_id)
    quoted = quoted_private_reply(
        conn, user_id=user_id, quoted_id=quoted_message_id,
        room_token=db.resolve_room_token(conn, "whatsapp", surface_ref),
    ) if quoted_message_id else None
    return record_phone_turn(
        conn, config, surface="whatsapp", surface_ref=surface_ref,
        user_id=user_id, text=text, channel_name="WhatsApp", record_only=record_only,
        external_id=external_id,
        reply_to_content=quoted[1] if quoted else reply_to_content,
        reply_to_canonical_id=quoted[0] if quoted else None,
        attachments=attachments,
    )


def _parse_callback(callback_data: str) -> tuple[int, str] | None:
    """``confirm:<task_id>:yes|no``, or ``None``.

    The payload carries the confirmation id and the choice and nothing else —
    no authorization secret, deliberately. What authorizes the answer is the
    signed sender identity plus the ownership check below; a token in the
    callback data would be a bearer credential sitting in a WhatsApp message
    on the recipient's own device.
    """
    parts = callback_data.split(":")
    if len(parts) != 3 or parts[0] != "confirm":
        return None
    # `parse_task_id` bounds the digits to what SQLite can bind; `isdecimal`
    # keeps out the `#` and whitespace it accepts from a typed command.
    task_id = commands.parse_task_id(parts[1]) if parts[1].isdecimal() else None
    if task_id is None:
        return None
    choice = parts[2].strip().lower()
    if choice not in ("yes", "no"):
        return None
    return task_id, choice


def _handle_inbound(
    conn, config: Config, event: InboundWhatsAppEvent, *, provider: str,
    classified=None, offer_reply=None,
) -> WhatsAppEventResult:
    if not config.whatsapp.enabled:
        return WhatsAppEventResult("unconfigured")
    if not event.message_id or len(event.message_id) > 255:
        return WhatsAppEventResult("invalid_message_id")
    if provider != config.whatsapp.provider:
        # **An inactive adapter's inbound message creates no task**, which is
        # the rule `.claude/rules/sms.md` already states for that surface: a
        # complete-but-unselected provider is kept so a late *delivery*
        # callback still authenticates across a switch, and delivery events
        # bypass this gate for exactly that reason. An inbound message is the
        # other half — a deployment that moved to Baileys but still holds its
        # Meta credentials would otherwise run two inbound paths at once, each
        # latching its own identity onto the same bindings.
        #
        # Defence in depth rather than the boundary: `whatsapp_webhooks_enabled`
        # already refuses to mount Meta's route for a non-Cloud provider, so on
        # a shipped deployment nothing reaches here. The boundary is a mount
        # decision and this is a behaviour one, and they are enforced in
        # different processes. Before identity lookup, because the point is
        # that no principal is resolved at all.
        #
        # **The refusal is deliberately not durable.** It returns above
        # `_claim`, so no `processed_whatsapp` row is written and an operator
        # who flips the provider back inside the provider's redelivery window
        # would see the message as new. That is the same shape as the `group`
        # gate below and it costs nothing in practice — the route answers 200,
        # so Meta does not redeliver — and the alternative is worse: claiming
        # a message id under a user id no identity resolution produced.
        logger.info(
            "whatsapp.inbound.rejected reason=inactive_provider message=%s "
            "arrived_for=%s active=%s",
            message_fingerprint(event.message_id), provider,
            config.whatsapp.provider,
        )
        return WhatsAppEventResult("inactive_provider")
    if event.group is not None:
        # A group is a room (multiplayer D6), and only the Baileys decoder
        # builds this context. The sender resolves to a member or a guest
        # there, never through the direct-chat path below.
        from .groups import handle_group_message

        return handle_group_message(conn, config, event, classified=classified)
    if event.message_type == "group":
        # A group message that names no sender — Cloud's, which this surface
        # does not support (D6), or an older sidecar's. Before identity
        # lookup, deliberately: resolving a principal for one would put a
        # third party's text into that user's task history.
        return WhatsAppEventResult("group")

    resolution = _resolve_user(conn, event, provider=provider)
    if resolution.user_id is None:
        logger.info(
            "whatsapp.inbound.rejected reason=%s message=%s identity=%s",
            resolution.disposition,
            message_fingerprint(event.message_id),
            identity_rules.identity_fingerprint(event.from_user, provider=provider),
        )
        _report_stranded_media(event, resolution.disposition or "unknown_sender")
        return WhatsAppEventResult(
            resolution.disposition or "unknown_sender",
            pending_alerts=_alerts(resolution.pending_alert),
        )

    user_id = resolution.user_id
    if not _claim(conn, event, user_id, event.message_type):
        # A named event rather than silence: `whatsapp.inbound.duplicate` is in
        # the spec's stable list, and a wholly redelivered batch otherwise
        # leaves nothing in the log to say the 200 was a no-op rather than work.
        logger.info(
            "whatsapp.inbound.duplicate message=%s",
            message_fingerprint(event.message_id),
        )
        _report_stranded_media(event, "duplicate")
        return WhatsAppEventResult("duplicate", user_id=user_id)

    account_alerts = holds.note_account(conn, user_id, event.from_user)
    binding = db.get_whatsapp_binding(conn, user_id)
    held = None
    if binding is not None and binding.held_at is not None:
        _report_stranded_media(event, "number_held")
        held = _handle_held(conn, event, user_id, binding)
        if held.disposition != "number_confirmed":
            _set_disposition(conn, event, held.disposition)
            logger.info(
                "whatsapp.inbound.held disposition=%s message=%s",
                held.disposition, message_fingerprint(event.message_id),
            )
            return replace(held, pending_alerts=account_alerts)
    # Both values come off the resolution rather than off the event, because
    # both are per-adapter answers. `send_id` is Meta's opaque destination and
    # Baileys has none; `last_user_message_at` opens *Meta's* 24-hour service
    # window, which a Baileys message does not — see `identity.Resolution`.
    # The message with the code is the first one from the Cloud account that is
    # trusted now, so it opens the window the release has just cleared.
    opens_window = resolution.writes_service_window or bool(
        held is not None and binding.hold_bsuid
    )
    send_id_applied = db.touch_whatsapp_binding(
        conn, user_id,
        send_id=resolution.send_id,
        username=event.from_user.username,
        last_seen_at=_sql_datetime(datetime.now(timezone.utc)),
        last_user_message_at=(
            _window_stamp(event.sent_at)
            if opens_window
            else None
        ),
    )

    result = held if held is not None else _dispatch_inbound(
        conn, config, _media_for_user(event, user_id), user_id, binding,
        offer_reply=offer_reply,
    )
    # An alert the *resolution* raised on its way to succeeding — the
    # cross-adapter one, where a principal was re-established from the phone
    # number alone after an adapter switch. The refusal path returns above
    # with its own alert; this is the accepted-anyway case, and dropping it
    # here would leave the row in the inbox with nothing pushing it.
    carried = _alerts(resolution.pending_alert) + account_alerts
    if not send_id_applied:
        # Another user's row already holds this destination. The message still
        # goes through — the sender is authenticated and legitimate, and
        # refusing everything they send over a row that is not theirs would be
        # a denial of service — but the send will fall back to the bootstrap
        # number, so an operator has to be told which two rows collided.
        # Buffered like every other alert raised in here.
        carried += _alerts(
            _write_send_id_alert(conn, user_id, event.from_user.bsuid)
        )
    if carried:
        result = replace(result, pending_alerts=result.pending_alerts + carried)
    _set_disposition(conn, event, result.disposition, result.task_id)
    logger.info(
        "whatsapp.inbound.accepted disposition=%s message=%s task_id=%s",
        result.disposition, message_fingerprint(event.message_id), result.task_id,
    )
    return result


def _handle_held(
    conn, event: InboundWhatsAppEvent, user_id: str, binding,
) -> WhatsAppEventResult:
    """A message from a number on hold: a code, or nothing but the challenge.

    Nothing of it is stored. STOP and START change nothing either, since
    whoever wrote may not be the person whose choice it is.
    """
    quiet = WhatsAppEventResult("number_held", user_id=user_id)
    text = (event.text or "").strip()
    if (
        event.message_type in SILENT_TYPES or binding.opted_out_at is not None
        or text.upper() == "STOP"
    ):
        return quiet
    key = f"number-hold:{event.message_id}"
    if event.message_type in _TEXT_TYPES and holds.looks_like_code(text):
        answer = holds.redeem(conn, binding, text)
        if answer == "ok":
            return WhatsAppEventResult(
                "number_confirmed", user_id=user_id,
                response_text=holds.CONFIRMED_REPLY, response_logical_key=key,
            )
        if answer == "bad":
            return replace(
                quiet, response_text=holds.WRONG_CODE_REPLY,
                response_logical_key=key, response_ignores_hold=True,
            )
    return replace(
        quiet, number_hold_id=binding.hold_id,
        response_logical_key=key, response_ignores_hold=True,
    )


def _report_stranded_media(event: InboundWhatsAppEvent, reason: str) -> None:
    """Name an inbox copy the transaction is about to walk away from.

    The copy is made outside the lock, on the pre-check's answer, and three
    returns in `_handle_inbound` sit between that and the dispatch: the
    authoritative resolution refusing where the pre-check named somebody (a
    recycled line, a latch that lost its race), and the claim finding the
    message id already taken by a concurrent batch. Nothing downstream will
    mention the file again, and nothing can un-copy it — which is the same
    rule `_media_for_user` follows for the mismatch case, applied to the
    returns that never reach it.

    Never raises and never runs for a record that names no copy: a media
    failure carries no path, and a message that carried nothing has nothing
    stranded.
    """
    media = event.media
    if media is None or media.error is not None or not media.staged_path:
        return
    logger.warning(
        "whatsapp.inbound.media_stranded message=%s reason=%s staged_for=%s "
        "path=%s: the message was refused after its file had been copied",
        message_fingerprint(event.message_id), reason,
        media.attached_for_user, media.staged_path,
    )


def _media_for_user(
    event: InboundWhatsAppEvent, user_id: str
) -> InboundWhatsAppEvent:
    """Keep this message's file only if it was staged for *this* user.

    The pre-check that named a user ran outside the transaction, on a
    deliberately stale read, and the file was copied on the strength of its
    answer. A binding can change in the window — a re-enrollment, a cleared
    identity, a bootstrap latch, a latch that lost its race — and without this
    comparison one user's photograph would be attached to another user's task.
    The window is milliseconds and the case is rare, which is exactly why it
    needs a rule rather than a reader's assumption.

    What it cannot do is un-copy the file, so a mismatch is reported at
    warning naming the stranded copy: nothing downstream will ever mention it
    again, and the bytes are in somebody's workspace.

    **It also catches a record nothing staged at all**, which is the more
    likely way to reach here — the decoder fills `attached_for_user` with `""`
    and only the staging step replaces it, so a caller that skipped that step
    fails this comparison against a user id that is never empty. That is the
    guard rather than an accident of it: a staged path put on a task with no
    inbox copy behind it names a file the sweep deletes ten minutes later.

    A record already carrying an `error` is left alone. It names no copy, so
    there is nothing to compare and nothing stranded, and the honest reading
    of an opted-out sender's refusal is not "a binding changed".
    """
    media = event.media
    if media is None or media.error is not None:
        return event
    if media.attached_for_user == user_id and media.staged_path:
        return event
    if media.staged_path:
        logger.warning(
            "whatsapp.inbound.media_misattached message=%s staged_for=%s "
            "resolved=%s path=%s: the binding changed after the copy was "
            "made, so the file stays in the first user's workspace",
            message_fingerprint(event.message_id), media.attached_for_user,
            user_id, media.staged_path,
        )
    else:
        logger.warning(
            "whatsapp.inbound.media_unstaged message=%s: a media record "
            "reached the transaction with no inbox copy behind it",
            message_fingerprint(event.message_id),
        )
    return replace(
        event,
        media=replace(
            media, staged_path="", mime_type="", byte_count=0,
            error=media_rules.reason(media.kind, "unattributed"),
        ),
    )


def _dispatch_inbound(
    conn, config: Config, event: InboundWhatsAppEvent, user_id: str, binding,
    *, offer_reply=None,
) -> WhatsAppEventResult:
    token = whatsapp_conversation_token(user_id)
    token = db.resolve_room_token(conn, "whatsapp", token) or token
    opted_out = binding is not None and binding.opted_out_at is not None
    late = catch_up.lateness(event.sent_at, config.whatsapp.catch_up_after_seconds)

    if event.message_type in SILENT_TYPES:
        # Acknowledged and recorded, answered by nothing. Each is a change to
        # a message that already had its turn.
        return WhatsAppEventResult(event.message_type, user_id=user_id)

    if event.callback_data is not None:
        if room_veto.is_vetoed(conn, token):
            return WhatsAppEventResult("vetoed", user_id=user_id)
        return _handle_callback(conn, config, event, user_id, token, late=late)

    if event.message_type not in _TEXT_TYPES and event.media is None:
        # **Narrowed at the gate rather than by widening `_TEXT_TYPES`**, whose
        # name would then be a lie: an image is not a text type, it is a type
        # this surface can now read *because a file came with it*. A message
        # whose bytes were staged before the lock was taken falls through to
        # the text path, where its caption is an ordinary message and every
        # gate below applies to it with no new code.
        if opted_out:
            return WhatsAppEventResult("opted_out", user_id=user_id)
        return WhatsAppEventResult(
            "unsupported_type", user_id=user_id,
            response_text=UNSUPPORTED_REPLY,
            response_logical_key=f"unsupported:{event.message_id}",
        )

    text = (event.text or "").strip()
    keyword = text.upper()
    if keyword == "STOP":
        db.set_whatsapp_opt_out(conn, user_id, True)
        return WhatsAppEventResult(
            "stop", user_id=user_id, response_text=STOP_REPLY,
            response_logical_key=f"opt-out:{event.message_id}",
            response_ignores_opt_out=True,
        )
    if keyword == "START":
        db.set_whatsapp_opt_out(conn, user_id, False)
        return WhatsAppEventResult(
            "start", user_id=user_id, response_text=START_REPLY,
            response_logical_key=f"opt-in:{event.message_id}",
        )
    if keyword == "HELP":
        return WhatsAppEventResult(
            "help", user_id=user_id, response_text=HELP_REPLY,
            response_logical_key=f"help:{event.message_id}",
        )

    if room_veto.is_vetoed(conn, token):
        return WhatsAppEventResult("vetoed", user_id=user_id)

    from istota.relay.relays import match_whatsapp_reply

    relay_result = match_whatsapp_reply(conn, config, actor_user_id=user_id, event=event)
    if relay_result is not None:
        return relay_result

    # A reply to a held draft's notice or a parked question, classified ahead.
    # Before the exact-match bare-answer block, which takes what the
    # classifier was not asked, and before task creation, whose cancel it must
    # not cause.
    offer_result = _offer_reply(
        conn, config, event, user_id, token, text, late=late, ahead=offer_reply,
    )
    if offer_result is not None:
        return offer_result

    # Above the opt-out gate, and on the same rule the callback branch is:
    # an answer to a question istota asked is a state change the user
    # deliberately made, so it is applied whatever their delivery preference —
    # only the acknowledgement is a send, and the ledger refuses that. Below
    # the gate, a bare `YES` would be refused while the Yes *button* carrying
    # the same answer was accepted, which is one rule with two answers.
    answer = confirmations.parse_answer(text) if text else None
    if answer is not None:
        resolution = private_chat_resolution(conn, user_id, token)
        other = None
        if not resolution.ambiguous and resolution.task is None:
            other = _other_parked_confirmation(conn, user_id, token)
        if late is not None and (
            resolution.ambiguous or resolution.task is not None or other is not None
        ):
            return _stale_answer(conn, config, event, user_id, text, late)
        if resolution.ambiguous:
            # Nothing is decided: the listing names each question's id.
            turn = record_whatsapp_turn(conn, config, user_id, text, record_only=True)
            listing = confirmations.ambiguity_listing(conn, resolution.ambiguous)
            _ack_in_private_room(conn, user_id, turn.room_token, listing)
            return WhatsAppEventResult(
                "confirmation_ambiguous", user_id=user_id, response_text=listing,
                response_logical_key=f"confirmation-ambiguous:{event.message_id}",
            )
        parked = resolution.task
        if parked is not None:
            refusal = whatsapp_answer_refusal(conn, room_ref=token, task=parked, event=event)
            if refusal is not None:
                return _refused_answer(conn, config, event, user_id, text, refusal)
            turn = record_whatsapp_turn(conn, config, user_id, text, record_only=True)
            response = _answer_in_private_chat(conn, config, parked, answer, user_id, token)
            _ack_in_private_room(conn, user_id, turn.room_token, response)
            return WhatsAppEventResult(
                "confirmation_answer", user_id=user_id, response_text=response,
                response_logical_key=f"confirmation-answer:{event.message_id}",
            )
        if other is not None:
            # Approves and declines nothing: the question stays parked for the
            # bell or `!confirm <id>`. Falling through would make a task whose
            # `cancel_for_conversation` cancels it (#1129).
            turn = record_whatsapp_turn(conn, config, user_id, text, record_only=True)
            response = _not_this_chats_question(conn, other)
            _ack_in_private_room(conn, user_id, turn.room_token, response)
            return WhatsAppEventResult(
                "confirmation_refused", user_id=user_id, response_text=response,
                response_logical_key=f"confirmation-refused:{event.message_id}",
            )

    if not text and event.media is None:
        # Above the opt-out gate, because the spec's step 4 sits above its step
        # 5 and `## Behaviour > Edge cases` names `empty` unconditionally. It
        # also reads better in the dedup row: nothing was withheld from this
        # message, there was nothing in it.
        #
        # An uncaptioned image is not that. Somebody sent a photograph and said
        # nothing about it, which is the most ordinary thing this surface
        # receives — it earns `MEDIA_ONLY_PROMPT` below rather than a
        # disposition meaning the message was blank.
        return WhatsAppEventResult("empty", user_id=user_id)

    if opted_out:
        # Recorded but not acted on. STOP means no outbound WhatsApp, and a
        # task whose only reply route is blocked is an answer nobody reads —
        # as is a command whose whole value is its response.
        return WhatsAppEventResult("opted_out", user_id=user_id)

    if text.startswith("!"):
        if late is not None and catch_up.is_confirmation_command(text):
            return _stale_answer(conn, config, event, user_id, text, late)
        turn = record_whatsapp_turn(conn, config, user_id, text, record_only=True)
        return WhatsAppEventResult(
            "command", user_id=user_id, command_text=text, conversation_token=turn.room_token,
            response_logical_key=f"command:{event.message_id}",
        )

    if event.media is not None and event.media.error is not None:
        # **Below everything a caption can mean, and above the task.** A
        # caption is a message: `STOP` with a failed image still opts out,
        # `!usage` still runs, an answer still answers — each of those is
        # complete without the file, so none of them may be turned into this
        # reply. What is left is a request whose whole subject was the image,
        # which cannot be answered honestly, so it is refused in words that
        # ask for the thing again rather than in words that say photographs
        # are not supported.
        logger.info(
            "whatsapp.inbound.media_failed message=%s reason=%s",
            message_fingerprint(event.message_id), event.media.error,
        )
        return WhatsAppEventResult(
            "media_failed", user_id=user_id,
            response_text={
                "audio": MEDIA_FAILED_AUDIO_REPLY,
                "gif": MEDIA_FAILED_GIF_REPLY,
            }.get(event.media.kind, MEDIA_FAILED_REPLY),
            response_logical_key=f"media-failed:{event.message_id}",
        )

    attachments = (
        [event.media.staged_path] if event.media is not None else []
    )
    body = media_turn_text(text, event.media, attachments)
    turn = record_whatsapp_turn(
        conn, config, user_id, body,
        external_id=event.message_id, attachments=attachments,
        quoted_message_id=event.reply_to_message_id,
    )
    confirmations.cancel_for_conversation(conn, turn.room_token, user_id, by="whatsapp")
    if turn.task_id is not None:
        gather_late_turn(conn, task_id=turn.task_id, late=late)
    return WhatsAppEventResult("task", user_id=user_id, task_id=turn.task_id)


def gather_late_turn(conn, *, task_id: int, late) -> None:
    """Gather a turn into the room's catch-up (#1009; `catch_up.gather`), and
    point the dedup ledger's rows for a folded task at the one answering them."""
    folded = catch_up.gather(conn, task_id=task_id, late=late)
    if folded is not None:
        conn.execute(
            "UPDATE processed_whatsapp SET task_id = ? WHERE task_id = ?",
            (task_id, folded),
        )


def _stale_answer(conn, config, event, user_id, text, late) -> WhatsAppEventResult:
    """Refuse an answer to a parked question that reached us late (#1009).

    The question may have been asked after the answer was typed, so it is
    recorded and acknowledged as stale, never applied.
    """
    return _refused_answer(
        conn, config, event, user_id, text, catch_up.stale_answer_reply(late))


def _refused_answer(conn, config, event, user_id, text, reply) -> WhatsAppEventResult:
    """Record an answer that is not applied, and say why. The question stays open."""
    turn = record_whatsapp_turn(conn, config, user_id, text, record_only=True)
    _ack_in_private_room(conn, user_id, turn.room_token, reply)
    return WhatsAppEventResult(
        "confirmation_stale", user_id=user_id, response_text=reply,
        response_logical_key=f"confirmation-stale:{event.message_id}",
    )


def _offer_reply(
    conn, config, event, user_id, token, text, *, late, ahead,
) -> WhatsAppEventResult | None:
    """Act on the verdict `_classify_replies_ahead` reached for this message,
    inside the batch transaction.

    None, and the message goes on to the bare-answer block and task creation,
    when it was not classified, the verdict is ``other``, or what is open is
    no longer what was classified. A late turn never acts: an approve or
    decline is refused as stale, and so is one that cannot be meant for the
    open question. With more than one thing waiting (a draft's notice beside a
    parked question, or two questions) all are listed and none acts. A question is answered through `_answer_in_private_chat`, the
    path a typed YES takes. A discard runs here; a send is carried out of the
    transaction on ``release_draft_id``, since `drafts.release` commits a
    claim on a connection of its own.
    """
    import functools

    from istota.commands import _visible_recipients
    from istota.i18n import render
    from istota.i18n.languages import language_for
    from istota.mail import draft_answers, drafts
    from istota.rooms import offers as reply_offers

    if ahead is None:
        return None
    _offered, verdict = ahead
    current = reply_offers.recheck(
        conn, ahead, user_id=user_id, surface="whatsapp", room_ref=token,
    )

    def record(rung: str | None = None) -> None:
        # A verdict whose offer closed meanwhile is recorded with neither.
        reply_offers.record_decision(
            conn, user_id=user_id, room_token=token, surface="whatsapp",
            message_ref=event.message_id, verdict=verdict, offers=current, rung=rung,
        )

    if current is None or not verdict.acts:
        record()
        return None
    if late is not None:
        record(reply_offers.RUNG_STALE)
        return _stale_answer(conn, config, event, user_id, text, late)
    reply_key = f"draft-answer:{event.message_id}"

    if current.ambiguous:
        record(reply_offers.RUNG_AMBIGUOUS)
        turn = record_whatsapp_turn(conn, config, user_id, text, record_only=True)
        listing = reply_offers.ambiguity_listing(conn, current)
        _ack_in_private_room(conn, user_id, turn.room_token, listing)
        return WhatsAppEventResult(
            "answer_ambiguous", user_id=user_id, response_text=listing,
            response_logical_key=reply_key,
        )

    task = db.get_task(conn, current.task_ids[0]) if current.draft is None else None
    refusal = (whatsapp_answer_refusal(conn, room_ref=token, task=task, event=event)
               if task is not None else None)
    if refusal is not None:
        record(reply_offers.RUNG_STALE)
        return _refused_answer(conn, config, event, user_id, text, refusal)
    record()
    turn = record_whatsapp_turn(conn, config, user_id, text, record_only=True)
    if task is not None:
        response = _answer_in_private_chat(
            conn, config, task, reply_offers.answer_for(verdict), user_id, token,
        )
        _ack_in_private_room(conn, user_id, turn.room_token, response)
        return WhatsAppEventResult(
            "confirmation_answer", user_id=user_id, response_text=response,
            response_logical_key=f"confirmation-answer:{event.message_id}",
        )
    draft = drafts.get(conn, current.draft.draft_id)
    language = language_for(conn, config, user_id)
    if verdict.answer == reply_offers.DECLINE:
        try:
            drafts.discard(conn, draft.id, by="whatsapp")
            ack = draft_answers.discard_ack(draft, conn=conn, language=language)
        except drafts.DraftError:
            ack = draft_answers.not_waiting_ack(draft, conn=conn, language=language)
        _ack_in_private_room(conn, user_id, turn.room_token, ack)
        return WhatsAppEventResult(
            "draft_discarded", user_id=user_id, response_text=ack,
            response_logical_key=reply_key,
        )
    return WhatsAppEventResult(
        "draft_approved", user_id=user_id, response_logical_key=reply_key,
        conversation_token=turn.room_token,
        release_draft_id=draft.id,
        release_recipients=_visible_recipients(
            draft, t=functools.partial(render.render, conn, language)),
        release_language=language,
    )


def _classify_replies_ahead(
    config: Config, events: Sequence[WhatsAppEvent], *, provider: str,
) -> dict[str, tuple]:
    """The reply classifier's ``(offers, verdict)`` for a batch, keyed by
    message id. Call before the batch's `BEGIN IMMEDIATE`.

    A private-chat message only, never a group's, and only each sender's first
    one in the batch: the ones after it are not stored yet, so neither a
    draft's notice nor a parked question can be seen to be no longer the last
    thing before them. That message is submitted only when it is text with no
    file (an answer would drop the file), not a ``!command`` and not STOP,
    START or HELP, and its sender is already bound (`identity.bound_user`, no
    bootstrap latch). `rooms.offers.classify_ahead` decides the rest.
    `_offer_reply` re-checks the offer in the transaction. Never raises.
    """
    from istota.rooms import offers as reply_offers

    if (not config.email.draft_reply_answers or not config.whatsapp.enabled
            or provider != config.whatsapp.provider):
        return {}
    jobs: list[tuple[str, str, str, str]] = []
    try:
        with db.get_db(config.db_path) as conn:
            seen: set[str] = set()
            for event in events:
                if (not isinstance(event, InboundWhatsAppEvent) or event.group is not None
                        or event.message_type == "group"):
                    continue
                user_id = identity_rules.bound_user(conn, event.from_user, provider=provider)
                if user_id is None or user_id in seen:
                    continue
                seen.add(user_id)
                text = (event.text or "").strip()
                if (event.message_type not in _TEXT_TYPES or event.callback_data is not None
                        or event.media is not None or not event.message_id
                        or len(event.message_id) > 255 or not text or text.startswith("!")
                        or text.upper() in ("STOP", "START", "HELP")):
                    continue
                room = whatsapp_conversation_token(user_id)
                room = db.resolve_room_token(conn, "whatsapp", room) or room
                jobs.append((event.message_id, user_id, room, text))
    except Exception as exc:  # noqa: BLE001 - an unclassified reply is a task
        logger.warning("replies to held answers: the pre-pass failed (%s)", type(exc).__name__)
        return {}
    answers: dict[str, tuple] = {}
    for message_id, user_id, room, text in jobs:
        answer = reply_offers.classify_ahead(
            config, user_id=user_id, surface="whatsapp", room_ref=room, text=text,
        )
        if answer is not None:
            answers[message_id] = answer
    return answers


def _answer_in_private_chat(conn, config, task, answer, user_id, token) -> str:
    """Apply a bare answer typed in the private chat; a relay-held task first
    passes the private-origin check `!confirm` runs for it."""
    if task.whatsapp_confirmation_request_id:
        from istota.relay.relays import private_origin
        from istota.relay.requests import RequestError

        try:
            private_origin(conn, config, actor_user_id=user_id, surface="whatsapp",
                           conversation_token=token)
        except RequestError:
            return "Confirm relay questions from a verified private conversation."
    return confirmations.apply_answer(conn, task, answer, config, by="whatsapp")


def _ack_in_private_room(conn, user_id, room_token, ack):
    """Put a confirmation answer's ack beside the answer, in the private room only."""
    from ..routing import is_private_phone_room

    if is_private_phone_room(conn, "whatsapp", user_id, room_token):
        confirmations.record_ack(conn, room_token, ack=ack, origin_surface="whatsapp")


def _handle_callback(
    conn, config: Config, event: InboundWhatsAppEvent, user_id: str, token: str,
    *, late=None,
) -> WhatsAppEventResult:
    parsed = _parse_callback(event.callback_data or "")
    if parsed is None:
        return WhatsAppEventResult("callback_unmatched", user_id=user_id)
    task_id, choice = parsed
    task = db.get_task(conn, task_id)
    # Three checks, and none of them is redundant. The signed sender says who
    # is answering; the callback data says which question. Ownership is what
    # ties the two together, and the conversation token is what stops a
    # WhatsApp button answering a question parked on another surface — the
    # Path C hazard `_own_parked_confirmation` exists for, arriving by a
    # different door.
    if (
        task is None
        or task.user_id != user_id
        or task.source_type != "whatsapp"
        or task.conversation_token not in _confirmation_tokens(conn, token)
        or task.status != "pending_confirmation"
    ):
        return WhatsAppEventResult("callback_unmatched", user_id=user_id)
    answer = confirmations.parse_answer(choice)
    if answer is None:  # pragma: no cover - `_parse_callback` bounds the choice
        return WhatsAppEventResult("callback_unmatched", user_id=user_id)
    if late is not None:
        return _stale_answer(conn, config, event, user_id, choice, late)
    turn = record_whatsapp_turn(conn, config, user_id, choice, record_only=True)
    response = confirmations.apply_answer(conn, task, answer, config, by="whatsapp")
    _ack_in_private_room(conn, user_id, turn.room_token, response)
    return WhatsAppEventResult(
        "confirmation_answer", user_id=user_id, response_text=response,
        response_logical_key=f"confirmation-answer:{event.message_id}",
    )


def _handle_delivery(
    conn, config: Config, event: WhatsAppDeliveryEvent
) -> WhatsAppEventResult:
    """Apply one status callback to the ledger, inside the batch transaction.

    The monotonic transition, the pricing observation and the billable circuit
    are all `outbound.apply_delivery_event`, which is where the ledger's own
    rules live. What belongs here is only that the alerts it may raise are
    *buffered* rather than pushed: this runs under the batch's
    `BEGIN IMMEDIATE`, and a push from in here would open a second connection
    against the lock this one holds.
    """
    from .outbound import apply_delivery_event

    disposition, _record, pending_alerts = apply_delivery_event(conn, config, event)
    return WhatsAppEventResult(
        disposition,
        user_id=None,
        pending_alerts=pending_alerts,
    )


def _handle_roster(
    conn, config: Config, roster: WhatsAppGroupRoster, *, provider: str,
) -> WhatsAppEventResult:
    """A group's roster, under the inbound gates a group message passes."""
    if not config.whatsapp.enabled:
        return WhatsAppEventResult("unconfigured")
    if provider != config.whatsapp.provider:
        return WhatsAppEventResult("inactive_provider")
    from .groups import apply_roster

    return apply_roster(conn, config, roster)


def _handle_identity_change(
    conn, config: Config, notice: WhatsAppIdentityChange, *, provider: str,
) -> WhatsAppEventResult:
    if not config.whatsapp.enabled:
        return WhatsAppEventResult("unconfigured")
    if provider != config.whatsapp.provider:
        return WhatsAppEventResult("inactive_provider")
    user_id, alerts = holds.note_notice(conn, notice)
    return WhatsAppEventResult(
        "identity_changed" if user_id else "unknown_sender",
        user_id=user_id, pending_alerts=alerts,
    )


def handle_whatsapp_batch(
    conn,
    config: Config,
    events: Sequence[WhatsAppEvent],
    *,
    provider: str = db.WHATSAPP_LEGACY_PROVIDER,
    classified: "Mapping[str, object] | None" = None,
) -> list[WhatsAppEventResult]:
    """Apply every event of one authenticated batch in one transaction.

    ``classified`` maps a group message's id to the speech gate's classifier
    answer, asked by `groups.classify_group_event` before this was called,
    since the model call must not run under the lock taken below. The held
    mail reply classifier is asked here, before the lock, for the same reason
    (`_classify_replies_ahead`), so a caller must not hold a write
    transaction on ``conn`` when it calls this.

    `BEGIN IMMEDIATE` up front, so the write lock is taken before the first
    read the later writes depend on rather than being upgraded halfway through
    — two concurrent batches for one user would otherwise race between the
    binding read and the latch. Any exception propagates to the caller, whose
    context manager rolls back and answers 503; nothing here swallows a
    database error into a 200.

    **`provider` is provenance: which adapter produced these events.** It is
    not `config.whatsapp.provider` read a second time — the two are compared
    against each other in `_handle_inbound`, and collapsing them would make
    the comparison tautological and the inactive-adapter gate inert. The
    caller knows the answer because the caller *is* the adapter's route or
    receiver.

    The default is the only producer that exists today, Meta's signed webhook,
    which keeps every existing caller unchanged. It is a safe default rather
    than a convenient one: a future receiver that forgets to name itself
    claims Cloud provenance, and on the deployment it would be running on —
    a Baileys one — every message it produced would be gated out as inactive
    and create no task. That fails loudly on the first message rather than
    silently resolving principals under the wrong adapter's rules.

    Delivery events take no provider and pass no gate, deliberately: a status
    callback for a message this deployment sent has to settle its ledger row
    whether or not the adapter that sent it is still the active one. That is
    the callback-only case the registry keeps a non-active adapter built for.
    """
    if not events:
        return []
    # Before the lock, for the reason `classified` is asked before it: the
    # model call would hold the write lock for its whole length.
    offer_replies = _classify_replies_ahead(config, events, provider=provider)
    conn.execute("BEGIN IMMEDIATE")
    results: list[WhatsAppEventResult] = []
    for event in events:
        if isinstance(event, WhatsAppDeliveryEvent):
            results.append(_handle_delivery(conn, config, event))
        elif isinstance(event, WhatsAppGroupRoster):
            results.append(_handle_roster(conn, config, event, provider=provider))
        elif isinstance(event, WhatsAppIdentityChange):
            results.append(_handle_identity_change(conn, config, event, provider=provider))
        else:
            message_id = getattr(event, "message_id", "")
            results.append(_handle_inbound(
                conn, config, event, provider=provider,
                classified=(classified or {}).get(message_id),
                offer_reply=offer_replies.get(message_id),
            ))
    return results


# ---------------------------------------------------------------------------
# After the commit
# ---------------------------------------------------------------------------


async def resolve_event_response(
    config: Config, result: WhatsAppEventResult
) -> str | None:
    """The text one committed result owes the sender, if any.

    Runs after the commit, never inside it: `commands.dispatch` opens its own
    connection and several handlers write. Returning the text rather than
    sending it is the stage boundary — the ledger claim, the service-window
    choice and the Cloud API call are stage 3's, and they need a committed
    result to key their logical id off.
    """
    if result.command_text:
        if result.user_id is None:
            return None
        # No registry argument: `dispatch` builds one on demand and
        # `make_registry` does no I/O. An empty one is strictly worse than
        # none — `!route` and its neighbours read it and would report that the
        # deployment has no surfaces at all.
        command = await commands.dispatch(
            config, result.user_id,
            result.conversation_token or whatsapp_conversation_token(result.user_id),
            result.command_text, surface="whatsapp",
        )
        return command.text or None
    if result.number_hold_id is not None and result.user_id is not None:
        # Mails the code, which blocks on SMTP.
        return await asyncio.to_thread(
            holds.issue_challenge, config, result.user_id, result.number_hold_id,
        )
    if result.release_draft_id is not None:
        # The user's approval committed with the batch; the send blocks on
        # SMTP, so it runs off the loop, and its report is the ack.
        from istota.commands import release_draft_reply

        return await asyncio.to_thread(
            release_draft_reply, config, result.release_draft_id,
            result.release_recipients, by="whatsapp", language=result.release_language,
        )
    return result.response_text


def deliver_pending_alerts(config: Config, results: Sequence[WhatsAppEventResult]) -> None:
    """Push the alerts the transaction buffered, with WhatsApp taken out.

    Buffered rather than delivered inline for the reason
    `.claude/rules/notifications.md` gives: the producer holds a write
    transaction, and `deliver_pending` opening a second connection under it
    waits out the full busy timeout and then raises into a never-raises
    contract. The WhatsApp leg is stripped because every alert raised here is
    about WhatsApp being unable to identify or reach somebody — reporting it
    over the failing surface is the loop that rule exists to break.

    The push itself is `transport._alerts.push_off_surface`, shared with the
    SMS surface: the destination filter and the comma-list descriptor are the
    same two lines on both, and a surface spelling that join differently would
    route somewhere wrong rather than fail. Never raises — it runs after the
    response has already gone.
    """
    from .._alerts import push_off_surface

    for result in results:
        for alert in result.pending_alerts:
            push_off_surface(
                config, alert,
                exclude_surface="whatsapp", reference_prefix="whatsapp-alert",
            )


async def deliver_event_responses(
    config: Config, results: Sequence[WhatsAppEventResult]
) -> None:
    """Everything one committed batch owes, after the transaction has closed.

    The alerts first, then each result's own reply through the outbound
    ledger. Both are here rather than in the route because the ordering is a
    property of the batch: an alert is about a message that produced no reply,
    so pushing it after a send would report a failure behind the answer that
    did arrive.

    Every reply is keyed off the *inbound* message id (`help:<id>`,
    `opt-out:<id>`, `command:<id>`, `unsupported:<id>`,
    `confirmation-answer:<id>`, `draft-answer:<id>`, `number-hold:<id>`), which is what makes a redelivered webhook cost
    nothing: the ledger already holds that logical key in a settled state and
    refuses a second send. Never raises — the 200 has already gone out, and a
    reply that cannot be sent is a ledger row and a log line, not a retry Meta
    would drive by resending the whole batch.
    """
    from .outbound import deliver_whatsapp

    try:
        deliver_pending_alerts(config, results)
    except Exception:
        # Its own contract is that it does not raise, and that rests on
        # `push_off_surface`. Guarded anyway, because if it ever did the whole
        # batch's replies below would be skipped — and the inbound claim has
        # already marked those messages processed, so Meta's redelivery reads
        # `duplicate` and they are never sent by anything.
        logger.warning("whatsapp.alert.batch_failed", exc_info=True)
    for result in results:
        try:
            text = await resolve_event_response(config, result)
        except Exception:
            logger.warning("whatsapp.outbound.response_failed", exc_info=True)
            continue
        owner = result.group_post_owner if result.group_post_room else result.user_id
        if not text or not result.response_logical_key or not owner:
            continue
        try:
            await deliver_whatsapp(
                config,
                logical_key=result.response_logical_key,
                user_id=owner,
                text=text,
                task_id=result.task_id,
                ignore_opt_out=result.response_ignores_opt_out,
                ignore_hold=result.response_ignores_hold,
                group_room=result.group_post_room,
            )
        except Exception:
            logger.warning("whatsapp.outbound.response_failed", exc_info=True)
        if result.command_text:
            # The command is already a turn in the room it came from; its reply
            # joins it there only when that is the private chat's room, after
            # the send and whatever the send returned.
            from istota.notifications.delivery import mirror_phone_command_reply

            await asyncio.to_thread(
                mirror_phone_command_reply, config, "whatsapp", owner,
                result.conversation_token, text, result.response_logical_key,
            )
        elif result.release_draft_id is not None:
            # The release's report is known only now, so its ack joins the
            # private room here rather than in the transaction, as a command
            # reply does, keyed on the ledger key so a retry adds no second row.
            from istota.notifications.delivery import mirror_phone_to_room

            await asyncio.to_thread(
                mirror_phone_to_room, config, "whatsapp", owner, text,
                reference_id=result.response_logical_key,
                reference_kind="draft-answer", in_room=result.conversation_token,
            )


__all__ = [
    "MAX_WEBHOOK_BODY",
    "WhatsAppEventResult",
    "WhatsAppWebhookError",
    "deliver_event_responses",
    "deliver_pending_alerts",
    "handle_whatsapp_batch",
    "normalize_payload",
    "parse_webhook",
    "resolve_event_response",
    "verify_subscription",
]
