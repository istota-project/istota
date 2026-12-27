"""Twilio webhook verification and outbound SMS adapter."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from collections.abc import Iterator
from urllib.parse import parse_qsl, urlsplit

import httpx

from ....config import Config
from ._http import post_once
from ._types import (
    MAX_WEBHOOK_BODY,
    InboundSmsEvent,
    SmsDeliveryEvent,
    SmsDeliveryStatus,
    SmsOptOutAction,
    SmsProviderAdapter,
    SmsSendFailure,
    SmsSendOutcome,
    SmsSendRequest,
    SmsSendResult,
    SmsWebhookError,
    SmsWebhookRequest,
    SmsWebhookResult,
    header_value,
)

# A message with ten media files has about 40 fields.
MAX_FORM_FIELDS = 100

_TWIML_RESPONSE = b'<?xml version="1.0" encoding="UTF-8"?><Response></Response>'
_STATUS_MAP: dict[str, SmsDeliveryStatus] = {
    "accepted": "accepted",
    "scheduled": "accepted",
    "queued": "queued",
    "sending": "sent",
    "sent": "sent",
    "delivered": "delivered",
    "read": "delivered",
    "undelivered": "failed",
    "failed": "failed",
    "canceled": "failed",
}
_OPT_OUT_TYPES: dict[str, SmsOptOutAction] = {
    "STOP": "stop",
    "START": "start",
    "HELP": "help",
}
_STOP_KEYWORDS = frozenset({"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"})
_START_KEYWORDS = frozenset({"START", "UNSTOP"})
_HELP_KEYWORDS = frozenset({"HELP", "INFO"})


TwilioWebhookError = SmsWebhookError


class _FormFields:
    """Minimal multi-dict preserving every signed form field and value."""

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._values: dict[str, list[str]] = {}
        for name, value in pairs:
            self._values.setdefault(name, []).append(value)

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __getitem__(self, name: str) -> str:
        values = self.getlist(name)
        if not values:
            raise KeyError(name)
        return values[-1]

    def get(self, name: str, default: str = "") -> str:
        values = self.getlist(name)
        return values[-1] if values else default

    def getlist(self, name: str) -> list[str]:
        return list(self._values.get(name, ()))


def _parse_fields(request: SmsWebhookRequest) -> _FormFields:
    content_type = header_value(request.headers, "content-type").partition(";")[0].strip()
    if content_type.casefold() != "application/x-www-form-urlencoded":
        raise TwilioWebhookError("unsupported content type", 415)
    if len(request.raw_body) > MAX_WEBHOOK_BODY:
        raise TwilioWebhookError("webhook body too large", 413)
    try:
        body = request.raw_body.decode("utf-8", errors="strict")
        pairs = parse_qsl(
            body, keep_blank_values=True, strict_parsing=True, max_num_fields=MAX_FORM_FIELDS,
        )
    except (UnicodeDecodeError, ValueError):
        raise TwilioWebhookError("invalid form body", 400) from None
    return _FormFields(pairs)


def _valid_signature(auth_token: str, url: str, fields: _FormFields, signature: str) -> bool:
    """Whether Twilio signed this form for this address.

    The HMAC is over the address and every field, sorted, a repeated value
    counting once. Twilio may sign the address with its port or without.
    """
    try:
        address = urlsplit(url)
        port = address.port
    except ValueError:
        return False
    if port:
        without_port = address._replace(netloc=address.netloc.split(":")[0]).geturl()
        with_port = address.geturl()
    else:
        without_port = address.geturl()
        default_port = 443 if address.scheme == "https" else 80
        with_port = address._replace(netloc=f"{address.netloc}:{default_port}").geturl()
    signed_fields = "".join(
        name + value
        for name in sorted(fields)
        for value in sorted(set(fields.getlist(name)))
    )
    # Bytes: `compare_digest` raises on a str that is not ASCII, and the
    # sender chose this one.
    presented = signature.encode("utf-8", "surrogatepass")
    valid = False
    for candidate in (without_port, with_port):
        digest = hmac.new(
            auth_token.encode(), (candidate + signed_fields).encode(), hashlib.sha1,
        ).digest()
        valid |= hmac.compare_digest(base64.b64encode(digest), presented)
    return valid


def _required(fields: _FormFields, name: str) -> str:
    value = fields.get(name)
    if not value:
        raise TwilioWebhookError("missing required form field")
    return value


def _integer(fields: _FormFields, name: str, *, default: int | None) -> int | None:
    raw = fields.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise TwilioWebhookError("invalid numeric form field", 400) from None
    if value < 0:
        raise TwilioWebhookError("invalid numeric form field", 400)
    return value


def _opt_out_action(fields: _FormFields) -> SmsOptOutAction | None:
    explicit = fields.get("OptOutType").strip().upper()
    if explicit:
        action = _OPT_OUT_TYPES.get(explicit)
        if action is None:
            raise TwilioWebhookError("invalid opt-out type", 400)
        return action
    keyword = fields.get("Body").strip().upper()
    if keyword in _STOP_KEYWORDS:
        return "stop"
    if keyword in _START_KEYWORDS:
        return "start"
    if keyword in _HELP_KEYWORDS:
        return "help"
    return None


def _delivery_status(value: str) -> SmsDeliveryStatus | None:
    """Map a Twilio status, or ``None`` for one this adapter does not model.

    ``None`` rather than a refusal. Twilio emits statuses this map does not
    carry (`partially_delivered`, `receiving`), and a 400 makes Twilio retry
    the same body to the same 400 for as long as it keeps trying. An unknown
    status is acknowledged and dropped: it advances nothing, which is the
    correct effect for a state the ledger has no column for.
    """
    return _STATUS_MAP.get(value.strip().lower())


def _parse_webhook(
    request: SmsWebhookRequest,
    *,
    auth_token: str,
    account_sid: str,
    messaging_service_sid: str,
    service_numbers: frozenset[str],
) -> SmsWebhookResult:
    fields = _parse_fields(request)
    signature = header_value(request.headers, "x-twilio-signature")
    if not signature or not _valid_signature(
        auth_token, request.public_url, fields, signature,
    ):
        raise TwilioWebhookError("invalid signature")
    if fields.get("AccountSid") != account_sid:
        raise TwilioWebhookError("unexpected account")
    if fields.get("MessagingServiceSid") != messaging_service_sid:
        raise TwilioWebhookError("unexpected messaging service")
    message_sid = _required(fields, "MessageSid")
    # An inbound message is identified by `SmsStatus=received`, not by the
    # *absence* of a status field. Twilio sends `SmsStatus` on the incoming
    # webhook and has widened that parameter set before; discriminating on
    # "MessageStatus is missing" meant that the day it starts arriving on an
    # inbound webhook, `_delivery_status("received")` raises and every inbound
    # message is refused with a 400 — the whole surface dead, and no fixture
    # here able to see it, because the fixtures do not send the field either.
    # Reading the positive marker first fails safe in that direction.
    if fields.get("SmsStatus").strip().lower() == "received":
        callback_status = ""
    else:
        callback_status = fields.get("MessageStatus")
    if callback_status:
        if fields.get("From") not in service_numbers:
            raise TwilioWebhookError("unexpected sending number")
        status = _delivery_status(callback_status)
        if status is None:
            return SmsWebhookResult(None, 204, None, b"")
        error_code = fields.get("ErrorCode") or None
        event = SmsDeliveryEvent(
            provider="twilio",
            provider_event_id=None,
            provider_message_id=message_sid,
            status=status,
            error_code=error_code,
            reported_segments=_integer(fields, "NumSegments", default=None),
            opted_out=error_code == "21610",
        )
        return SmsWebhookResult(event, 204, None, b"")

    if fields.get("To") not in service_numbers:
        raise TwilioWebhookError("unexpected receiving number")
    event = InboundSmsEvent(
        provider="twilio",
        provider_event_id=None,
        provider_message_id=message_sid,
        from_number=_required(fields, "From"),
        to_number=_required(fields, "To"),
        text=fields.get("Body"),
        media_count=_integer(fields, "NumMedia", default=0) or 0,
        opt_out_action=_opt_out_action(fields),
    )
    return SmsWebhookResult(event, 200, "application/xml", _TWIML_RESPONSE)


def _api_host() -> str:
    """Twilio's API host, in the edge and region the environment names."""
    edge = os.environ.get("TWILIO_EDGE", "")
    region = os.environ.get("TWILIO_REGION", "") or (edge and "us1")
    return ".".join(part for part in ("api", edge, region, "twilio.com") if part)


def _rejection_code(response: httpx.Response) -> str | None:
    """Twilio's error code, or the HTTP status when its answer has none."""
    try:
        code = response.json().get("code", response.status_code)
    except Exception:
        code = response.status_code
    return None if code is None else str(code)


def _send(config: Config, request: SmsSendRequest) -> SmsSendOutcome:
    twilio = config.sms.twilio
    try:
        response = post_once(
            f"https://{_api_host()}/2010-04-01/Accounts/{twilio.account_sid}/Messages.json",
            timeout=config.sms.request_timeout_seconds,
            auth=(twilio.api_key_sid, twilio.api_key_secret),
            form={
                "To": request.to_number,
                "StatusCallback": request.status_callback_url,
                "From": request.preferred_from_number,
                "MessagingServiceSid": twilio.messaging_service_sid,
                "Body": request.text,
            },
        )
        if not response.is_success:
            code = _rejection_code(response)
            return SmsSendFailure(True, code, code == "21610", "provider rejected message")
        message = response.json()
        message_sid = str(message.get("sid") or "")
        status = _STATUS_MAP.get(str(message.get("status") or "").lower())
        if not message_sid or status is None:
            return SmsSendFailure(False, None, False, "delivery outcome unknown")
        try:
            segments = int(message.get("num_segments"))
        except (OverflowError, TypeError, ValueError):
            segments = None
        return SmsSendResult(message_sid, status, segments)
    except Exception:
        return SmsSendFailure(False, None, False, "delivery outcome unknown")


def build_adapter(config: Config) -> SmsProviderAdapter:
    """Build a Twilio adapter whose exceptions never cross its boundary."""
    twilio = config.sms.twilio

    def parse(request: SmsWebhookRequest) -> SmsWebhookResult:
        return _parse_webhook(
            request,
            auth_token=twilio.auth_token,
            account_sid=twilio.account_sid,
            messaging_service_sid=twilio.messaging_service_sid,
            service_numbers=frozenset(config.sms.service_numbers),
        )

    def send(request: SmsSendRequest) -> SmsSendOutcome:
        return _send(config, request)

    return SmsProviderAdapter(name="twilio", parse_webhook=parse, send=send)


__all__ = ["TwilioWebhookError", "build_adapter"]
