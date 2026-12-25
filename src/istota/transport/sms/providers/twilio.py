"""Twilio webhook verification and outbound SMS adapter."""

from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import parse_qsl

from requests.exceptions import RequestException
from twilio.base.exceptions import TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from ....config import Config
from ._types import (
    MAX_WEBHOOK_BODY,
    InboundSmsEvent,
    SmsDeliveryEvent,
    SmsDeliveryStatus,
    SmsOptOutAction,
    SmsProviderAdapter,
    SmsSendFailure,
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
    validator: RequestValidator,
    account_sid: str,
    messaging_service_sid: str,
    service_numbers: frozenset[str],
) -> SmsWebhookResult:
    fields = _parse_fields(request)
    signature = header_value(request.headers, "x-twilio-signature")
    if not signature or not validator.validate(request.public_url, fields, signature):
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


def _send(client: Client, config: Config, request: SmsSendRequest):
    try:
        message = client.messages.create(
            to=request.to_number,
            from_=request.preferred_from_number,
            body=request.text,
            messaging_service_sid=config.sms.twilio.messaging_service_sid,
            status_callback=request.status_callback_url,
        )
        message_sid = str(getattr(message, "sid", "") or "")
        if not message_sid:
            return SmsSendFailure(False, None, False, "delivery outcome unknown")
        status = _STATUS_MAP.get(str(getattr(message, "status", "") or "").lower())
        if status is None:
            return SmsSendFailure(False, None, False, "delivery outcome unknown")
        raw_segments = getattr(message, "num_segments", None)
        try:
            segments = int(raw_segments) if raw_segments not in (None, "") else None
        except (TypeError, ValueError):
            segments = None
        return SmsSendResult(message_sid, status, segments)
    except TwilioRestException as exc:
        code = str(exc.code) if exc.code is not None else None
        return SmsSendFailure(True, code, code == "21610", "provider rejected message")
    except RequestException:
        return SmsSendFailure(False, None, False, "delivery outcome unknown")
    except Exception:
        return SmsSendFailure(False, None, False, "delivery outcome unknown")


def build_adapter(config: Config) -> SmsProviderAdapter:
    """Build a Twilio adapter whose exceptions never cross its boundary."""
    twilio = config.sms.twilio
    validator = RequestValidator(twilio.auth_token)
    http_client = TwilioHttpClient(
        timeout=config.sms.request_timeout_seconds,
        max_retries=0,
    )
    client = Client(
        twilio.api_key_sid,
        twilio.api_key_secret,
        twilio.account_sid,
        http_client=http_client,
    )

    def parse(request: SmsWebhookRequest) -> SmsWebhookResult:
        return _parse_webhook(
            request,
            validator=validator,
            account_sid=twilio.account_sid,
            messaging_service_sid=twilio.messaging_service_sid,
            service_numbers=frozenset(config.sms.service_numbers),
        )

    def send(request: SmsSendRequest):
        return _send(client, config, request)

    return SmsProviderAdapter(name="twilio", parse_webhook=parse, send=send)


__all__ = ["TwilioWebhookError", "build_adapter"]
