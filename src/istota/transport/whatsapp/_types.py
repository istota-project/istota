"""Plain local records for the WhatsApp Cloud API surface.

Common istota code works with these rather than with PyWa classes or raw Meta
dictionaries. The reason is the same one that keeps PyWa's handler loop out of
the webhook: a PyWa update object carries the raw payload, and a raw payload
carries the message body, the sender's phone number and their BSUID. Bounding
that at one module means the rest of the transport cannot leak it by accident.

`client.py` is the only module that may hold a PyWa object; everything here is
data, so this module imports nothing from the package and nothing from PyWa.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeAlias

WhatsAppMessageKind = Literal["service", "template"]
MediaKind = Literal["image", "audio", "gif"]
"""Which pipeline an inbound file may enter, decided by the declared message type."""
WhatsAppDeliveryStatus = Literal[
    "accepted", "sent", "delivered", "read", "failed",
]

REACHED_META = frozenset({"accepted", "sent", "delivered", "read"})
"""Ledger states meaning Meta took the message.

`accepted` is in it, deliberately: an immediate Cloud API response means Meta
accepted the request, never that a handset received anything. A caller asking
"did this reach the provider" is asking a different question from "did it
arrive", and conflating the two is how a delivered answer gets sent twice.
"""

LOCAL_TERMINAL_STATES = frozenset({
    "window_closed", "budget_exhausted", "billing_blocked",
    "opted_out", "number_held", "unconfigured", "unknown",
})
"""Ledger states no automatic path may leave.

All but one are decisions istota made without calling Meta. `unknown` is
the one that matters: a timeout or a lost response means the request may have
reached Meta, and the Cloud API has no application idempotency token that
could settle it — so a resend risks a duplicate private answer, which is worse
than a visible unknown.
"""


@dataclass(frozen=True)
class WhatsAppUserIdentity:
    """Who sent a message, in whichever adapter's terms it arrived.

    **Two durable identities, one per adapter, and exactly one of them is
    authoritative for any given message.** `bsuid` is the Cloud API's, and the
    only one authorization may rest on there. `jid` is Baileys', and the only
    one there. Which field is read is decided by the adapter the event came
    from, never by which happens to be populated — reading whichever is set
    would let a message from one adapter resolve a principal the other
    enrolled, which is the cross-adapter takeover `providers/` exists to keep
    out of common code.

    `wa_id` is absent for a user with a username, so it is an enrollment hint
    rather than an identity, and `username` is display-only — never an
    authentication fallback. Baileys needs no `wa_id` of its own: the
    subscriber number is inside the JID, and `identity.jid_number` is what
    takes it out.

    `lid` is WhatsApp's id for the account behind that number, `""` when the
    message carried none, and `key` the fingerprint of the identity key of that
    account's main phone. They resolve nobody: `holds.note_account` compares
    them with the ones the binding knows (#1384).

    `jid` defaults to `None` so every Cloud construction — the webhook
    normalizer's, and a dozen in the suite — is unchanged by the field's
    arrival.
    """
    bsuid: str
    wa_id: str | None
    username: str | None
    jid: str | None = None
    lid: str = ""
    key: str = ""


@dataclass(frozen=True)
class WhatsAppInboundMedia:
    """A file this message carried, already on disk before any lock is taken.

    The bytes are staged before the transaction opens and the transaction sees
    a path, because a media fetch is a network round trip and one under
    `BEGIN IMMEDIATE` stalls the receiver — and, under `istota serve`, the web
    UI with it. So this record describes a file that already exists rather
    than something still to be fetched.

    **`mime_type` is the *declared* type, and nothing decides anything on
    it.** An earlier version of this paragraph said it was the sniff's answer,
    which no producer can honour: the record is built at decode, before the
    daemon has opened the file, so the only type in hand is the one the
    adapter declared. The sniff is still what is authoritative —
    `media.stage_to_attachment` reads the bytes and names the inbox copy from
    its own answer, because a sender controls what they upload and the file is
    about to be decoded by Pillow and copied into somebody's workspace. This
    field is carried for the log line, so a disagreement between the two is a
    debug matter rather than a decision.

    One consequence, left open deliberately: `stage_to_attachment` returns a
    path and discards the media type it sniffed, so nothing downstream can
    compare the two and the debug line has no site to run at. Giving it a
    `(path, media_type)` return is the change that would close it.

    **`attached_for_user` is the pre-check's answer, not the authoritative
    one.** The unlocked pre-check resolves the sender so the file has an inbox
    to go to; the authoritative resolution happens inside the transaction, and
    a binding can change in between — a re-enrollment, a cleared identity, a
    bootstrap latch, or a latch that loses its race and comes back
    `identity_conflict`. The transaction compares the two and drops the media
    from the event on a mismatch, so it reaches no task and no prompt.

    What that comparison cannot do is un-copy the file: the inbox copy happens
    before the lock is taken, so on a mismatch the bytes are already in the
    first user's workspace and stay there. The spec states the same residual
    and answers it with a warning naming the stranded copy, which is what
    makes it an operator's problem rather than a silent one.

    It lives here rather than on the event because it describes this file's
    destination and means nothing for a message that carried none.

    `error` carries a fixed local reason for a fetch that failed, so a caller
    can answer honestly instead of degrading to "that message type is not
    supported yet". It is **required rather than defaulted**, this module's
    rule for a record's original fields. When `error` is set, `staged_path` is
    `""`.

    **`remote_id` is the one defaulted field, and the rule it follows is
    `waba_id`'s rather than `error`'s.** It names bytes the daemon has *not*
    fetched yet — Meta's media id, read off the callback and handed to
    `client.fetch_media` — so it is Cloud-shaped, and `""` is Baileys' honest
    value: the sidecar holds the decryption keys and has already written the
    file by the time the frame arrives, so there is nothing left to fetch. The
    silent-omission argument that keeps the other fields required does not
    reach it, because a Cloud normalizer that failed to set it produces a
    record nothing can stage, which `webhook._media_for_user` answers with
    `media_failed` — loud, and in front of the user.

    **`kind` is what WhatsApp said the message was** (`imageMessage` or
    `audioMessage`, Cloud's `type`), never what the sniff found: bytes can
    satisfy more than one sniffer, so the declared type decides which pipeline
    the file may enter and `media.stage_to_attachment` only confirms the bytes
    match it. Defaulted to `"image"`, the only kind before audio arrived, so
    every existing construction keeps its meaning.
    """
    staged_path: str
    mime_type: str
    byte_count: int
    attached_for_user: str
    error: str | None
    remote_id: str = ""
    kind: MediaKind = "image"


@dataclass(frozen=True)
class InboundWhatsAppEvent:
    """One inbound message, in whichever adapter's terms it arrived.

    **`waba_id` and `phone_number_id` are Cloud-shaped, and an adapter with no
    Meta account fills them with `""`.** They are the WhatsApp Business
    Account and the business phone number id, and `webhook.normalize_payload`
    checks both against the configured Cloud account *before* it builds the
    record — so past that point nothing reads either, on any path. Baileys has
    no honest value for them, and `baileys_protocol.NO_CLOUD_ACCOUNT` is where
    the empty one is written down with its reasoning.

    They stay **required** rather than gaining a default. A default would let a
    future Cloud path omit one silently, which is the check above going quiet;
    growing a per-adapter record for two fields with no reader is the widening
    Stage 2 of the provider seam declined to make to `WhatsAppProviderCaps` for
    the same reason.
    """
    message_id: str
    waba_id: str
    phone_number_id: str
    from_user: WhatsAppUserIdentity
    message_type: str
    text: str | None
    callback_data: str | None
    reply_to_message_id: str | None
    sent_at: datetime
    #: The file this message carried, or `None` for one that carried none.
    #:
    #: Defaulted so every existing construction — the webhook normalizer's,
    #: the protocol decoder's and the dozens in the suite — is unchanged by
    #: the field's arrival, which is the `jid: str | None = None` precedent
    #: one record up. A caption rides `text` rather than a field of its own,
    #: so every text gate applies to it with no new code.
    media: WhatsAppInboundMedia | None = None
    #: The group this message was posted in, or `None` for a direct chat.
    #: When set, `from_user` is the *sender* inside the group, not the chat.
    group: "WhatsAppGroupContext | None" = None
    #: What an `unsupported` message was, from `media.UNSUPPORTED_LABELS`'
    #: keys (`video`, `sticker`, …), or `None` when the adapter did not say.
    #: A group records the turn under a stand-in naming it (ISSUE-646).
    unsupported_kind: str | None = None
    #: The earlier group message whose file `media` is, when this turn claimed
    #: it (ISSUE-658); `None` when `media` is this message's own.
    claimed_from: str | None = None


@dataclass(frozen=True)
class WhatsAppMention:
    """One `@<id>` token in a group message's body and whom it names.

    WhatsApp writes the mentioned account's LID or number into the body and
    the phone renders a name from the mention list (ISSUE-601). `bot` marks
    the paired account, which crosses with both ids empty.
    """
    token: str
    jid: str = ""
    lid: str = ""
    bot: bool = False


@dataclass(frozen=True)
class WhatsAppGroupContext:
    """Where in a WhatsApp group a message was posted, and how it addressed us.

    Baileys only; Cloud group support is out of scope (multiplayer D6). A
    sender whose number WhatsApp withholds arrives with `sender_lid` alone and
    is a guest (D1): only a phone JID can resolve to an istota user.
    `mentions_bot` is the sidecar's answer, since only it knows the paired
    account's own JIDs. `mentions` is what `groups.render_mentions` rewrites
    the body's `@<id>` tokens from.
    """
    group_jid: str
    sender_lid: str = ""
    mentions_bot: bool = False
    mentions: tuple[WhatsAppMention, ...] = ()


@dataclass(frozen=True)
class WhatsAppGroupMember:
    """One person on a group's roster: phone JID, LID, or both."""
    jid: str
    lid: str = ""
    display_name: str | None = None


@dataclass(frozen=True)
class WhatsAppGroupRoster:
    """A group's roster as the sidecar last read it from `groupMetadata`.

    `bot_present` False means the bot was removed from the group and
    `members` is empty. `added_by` is the phone JID of whoever added the bot,
    when this roster was read because of that add; it is what names the host.
    `complete` False means the sidecar could not carry everyone on the list,
    so a missing person may still be in the group.
    """
    group_jid: str
    subject: str | None
    members: tuple[WhatsAppGroupMember, ...]
    added_by: str = ""
    bot_present: bool = True
    complete: bool = True


@dataclass(frozen=True)
class WhatsAppIdentityChange:
    """WhatsApp's notice that a contact's main phone changed (#1384).

    Baileys only. It names the account by phone JID, LID or both, and says
    nothing about the new key.
    """
    jid: str
    lid: str
    changed_at: datetime


@dataclass(frozen=True)
class WhatsAppDeliveryEvent:
    """One status callback.

    The pricing fields are opaque observed values, stored and never
    interpreted: a status payload is evidence *after* a send, not
    authorization before one, and old conversation-pricing names do not
    describe current cost. `billable = None` means Meta said nothing, which is
    neither free nor paid — and it is the honest answer for an adapter with no
    pricing concept at all, where `False` would assert a fact nobody observed.

    `waba_id`, `phone_number_id` and `recipient_id` follow
    `InboundWhatsAppEvent`'s rule: Cloud-shaped, `""` for an adapter with no
    Meta account, required rather than defaulted. `recipient_id` is read
    nowhere at all — the ledger deliberately stores no destination, since the
    binding is resolved immediately before each send.
    """
    message_id: str
    waba_id: str
    phone_number_id: str
    recipient_id: str
    status: WhatsAppDeliveryStatus
    occurred_at: datetime
    error_code: str | None
    billable: bool | None
    pricing_model: str | None
    pricing_category: str | None
    pricing_type: str | None


@dataclass(frozen=True)
class WhatsAppParkedStatus:
    """A status callback held because the id it names had not landed yet.

    The seven fields `apply_delivery_event` reads, and no others. It is not a
    `WhatsAppDeliveryEvent` with blanks in it: that record carries the
    recipient id, the WABA id and the phone number id, none of which is stored
    when a status is parked, and filling them with empty strings on the way
    back out would put three values in a dataclass that never observed them.
    """
    message_id: str
    status: WhatsAppDeliveryStatus
    error_code: str | None
    billable: bool | None
    pricing_model: str | None
    pricing_category: str | None
    pricing_type: str | None


WhatsAppEvent: TypeAlias = (
    InboundWhatsAppEvent | WhatsAppDeliveryEvent | WhatsAppGroupRoster
    | WhatsAppIdentityChange
)


@dataclass(frozen=True)
class WhatsAppWebhookRequest:
    """One inbound HTTP callback, before any provider has looked at it.

    `SmsWebhookRequest`'s counterpart, one field short: that record carries a
    `public_url` because Twilio signs the URL the request arrived at, and no
    WhatsApp provider does — Meta signs the body alone. A field no adapter
    reads is a field the next one is tempted to fill in with a guess.

    The headers are the request's as received, so a reader looks a name up
    case-insensitively (`http_headers.header_value`) rather than indexing.
    """
    raw_body: bytes
    headers: Mapping[str, str]


@dataclass(frozen=True)
class WhatsAppWebhookResult:
    """What one authenticated callback yielded, and what to answer it with.

    `events` is a tuple rather than the SMS seam's single ``event | None``,
    and that is the one place the two surfaces genuinely differ rather than
    merely being written twice: a Meta callback carries an entry/change/value
    tree that can hold several messages and several statuses, and the whole
    batch is normalized before the common code opens its transaction — so an
    element it cannot read cannot leave earlier elements applied behind a 200
    nobody will retry. An empty tuple is an authenticated callback holding
    nothing this surface models, acknowledged so the provider stops retrying
    and changing nothing.
    """
    events: tuple[WhatsAppEvent, ...]
    response_status: int
    response_content_type: str | None
    response_body: bytes


@dataclass(frozen=True)
class WhatsAppOutboundMedia:
    """One staged file a send carries, named rather than embedded.

    `name` is a single component under the media staging directory
    (`media.is_staged_name`), never a path: the sidecar joins it under its own
    staging root, so the wire cannot name a file anywhere else. The bytes are
    a re-encoded copy with no metadata (`outbound_media.stage_image`), never
    the workspace file itself.

    `caption` is the text that goes with the image. The request's own `text`
    stays the alt-text rendering, which is what a sidecar that cannot read the
    file, or one that predates media, sends instead.
    """
    name: str
    mimetype: str
    kind: Literal["image"] = "image"
    caption: str = ""


@dataclass(frozen=True)
class WhatsAppSendRequest:
    """One Cloud API call, described without a PyWa object in sight.

    `buttons` is a tuple of ``(callback_data, title)`` pairs rather than PyWa
    `Button` instances, for the reason this whole module exists: `outbound.py`
    decides that a confirmation prompt carries Yes and No, and `client.py` is
    the only place allowed to turn that into a PyWa type. The callback data is
    the confirmation id and the choice and nothing else — never an
    authorization secret, since it travels in a WhatsApp message on the
    recipient's own device.
    """
    to: str
    text: str
    kind: WhatsAppMessageKind
    reply_to_message_id: str | None = None
    template_name: str | None = None
    template_language: str | None = None
    buttons: tuple[tuple[str, str], ...] = ()
    media: WhatsAppOutboundMedia | None = None


@dataclass(frozen=True)
class WhatsAppSendResult:
    """Meta accepted the request. Not a delivery, and never read as one."""
    message_id: str
    status: Literal["accepted"] = "accepted"


@dataclass(frozen=True)
class WhatsAppSendFailure:
    """`definite` is the whole point of this record.

    A documented API rejection is definite and the row fails. Anything else —
    a timeout, a lost connection, an unreadable success response, any failure
    after the request may have reached Meta — is ambiguous, and the row goes
    to `unknown` rather than being retried. `safe_reason` is scrubbed local
    text; provider exception text never reaches it.
    """
    definite: bool
    error_code: str | None
    safe_reason: str


WhatsAppSendOutcome: TypeAlias = WhatsAppSendResult | WhatsAppSendFailure


@dataclass(frozen=True)
class WhatsAppDeliveryRecord:
    """One `sent_whatsapp` row, as every caller outside the ledger sees it.

    Deliberately carries neither the rendered body nor the destination: the
    task, notification source or command record already owns the content, and
    the binding is resolved immediately before the send rather than stored.
    `body_chars` and the row's `body_sha256` are what diagnostics get instead.

    `media_staged` is this call's own fact, not the row's: a staged image rode
    the request `deliver_whatsapp` made. A record read back for a settled row
    says False.
    """
    logical_key: str
    status: str
    send_kind: str = "service"
    meta_message_id: str | None = None
    error_code: str | None = None
    body_chars: int = 0
    media_staged: bool = False
