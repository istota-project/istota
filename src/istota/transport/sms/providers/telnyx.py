"""Telnyx webhook verification and outbound SMS adapter."""

from __future__ import annotations

import base64
import json
import os
import re
import time
from collections.abc import Mapping

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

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

_STATUS_MAP: dict[str, SmsDeliveryStatus] = {
    "accepted": "accepted",
    "queued": "queued",
    "sending": "sent",
    "sent": "sent",
    "delivered": "delivered",
    "delivery_unconfirmed": "delivery_unconfirmed",
    "sending_failed": "failed",
    "delivery_failed": "failed",
    "expired": "failed",
}
_OPT_OUT_TYPES: dict[str, SmsOptOutAction] = {
    "STOP": "stop",
    "START": "start",
    "HELP": "help",
}
_STOP_KEYWORDS = frozenset({"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"})
_START_KEYWORDS = frozenset({"START", "UNSTOP"})
_HELP_KEYWORDS = frozenset({"HELP", "INFO"})
# The replay protection, in either direction.
_SIGNATURE_WINDOW_SECONDS = 300
_ED25519_PRIME = 2**255 - 19
# The y coordinates of the points of order 1, 2, 4 and 8.
_LOW_ORDER_Y = frozenset({
    0, 1, _ED25519_PRIME - 1,
    0x05FC536D880238B13933C6D305ACDFD5F098EFF289F4C345B027B2C28F95E826,
    0x7A03AC9277FDC74EC6CC392CFA53202A0F67100D760B3CBA4FD84D3D706A17C7,
})
_PUBLIC_ERROR_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")


TelnyxWebhookError = SmsWebhookError


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TelnyxWebhookError(f"invalid {name}", 400)
    return value


def _required_text(values: Mapping[str, object], name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value:
        raise TelnyxWebhookError("missing required event field", 400)
    return value


def _objects(value: object, name: str) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        raise TelnyxWebhookError(f"invalid {name}", 400)
    result: list[Mapping[str, object]] = []
    for item in value:
        result.append(_mapping(item, name))
    return result


def _phone(values: Mapping[str, object], name: str) -> str:
    return _required_text(_mapping(values.get(name), name), "phone_number")


def _recipient(payload: Mapping[str, object]) -> Mapping[str, object]:
    recipients = _objects(payload.get("to"), "recipient list")
    if len(recipients) != 1:
        raise TelnyxWebhookError("invalid recipient list", 400)
    return recipients[0]


def _opt_out_action(payload: Mapping[str, object]) -> SmsOptOutAction | None:
    explicit = payload.get("autoresponse_type")
    if explicit not in (None, ""):
        if not isinstance(explicit, str):
            raise TelnyxWebhookError("invalid opt-out type", 400)
        action = _OPT_OUT_TYPES.get(explicit.strip().upper())
        if action is None:
            raise TelnyxWebhookError("invalid opt-out type", 400)
        return action
    text = payload.get("text", "")
    keyword = text.strip().upper() if isinstance(text, str) else ""
    if keyword in _STOP_KEYWORDS:
        return "stop"
    if keyword in _START_KEYWORDS:
        return "start"
    if keyword in _HELP_KEYWORDS:
        return "help"
    return None


def _delivery_status(value: object) -> SmsDeliveryStatus:
    if not isinstance(value, str):
        raise TelnyxWebhookError("missing delivery status", 400)
    status = _STATUS_MAP.get(value.strip().lower())
    if status is None:
        raise TelnyxWebhookError("unsupported message status", 400)
    return status


def _public_error(value: object) -> str | None:
    if value in (None, ""):
        return None
    code = str(value)
    return code if _PUBLIC_ERROR_CODE.fullmatch(code) else None


def _first_error_code(payload: Mapping[str, object]) -> str | None:
    errors = payload.get("errors")
    if not isinstance(errors, list):
        return None
    for item in errors:
        if isinstance(item, Mapping):
            code = _public_error(item.get("code"))
            if code is not None:
                return code
    return None


def _nonnegative_integer(value: object) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return result if result >= 0 else None


def _parse_event(
    body: Mapping[str, object],
    *,
    messaging_profile_id: str,
    service_numbers: frozenset[str],
) -> SmsWebhookResult:
    data = _mapping(body.get("data"), "event data")
    event_id = _required_text(data, "id")
    event_type = _required_text(data, "event_type")
    payload = _mapping(data.get("payload"), "event payload")
    if _required_text(payload, "messaging_profile_id") != messaging_profile_id:
        raise TelnyxWebhookError("unexpected messaging profile")
    message_id = _required_text(payload, "id")
    recipient = _recipient(payload)

    if event_type == "message.received":
        to_number = _required_text(recipient, "phone_number")
        if to_number not in service_numbers:
            raise TelnyxWebhookError("unexpected receiving number")
        from_number = _phone(payload, "from")
        text = payload.get("text", "")
        if not isinstance(text, str):
            raise TelnyxWebhookError("invalid message text", 400)
        media = _objects(payload.get("media", []), "media list")
        event = InboundSmsEvent(
            provider="telnyx",
            provider_event_id=event_id,
            provider_message_id=message_id,
            from_number=from_number,
            to_number=to_number,
            text=text,
            media_count=len(media),
            opt_out_action=_opt_out_action(payload),
        )
    elif event_type in {"message.sent", "message.finalized"}:
        from_number = _phone(payload, "from")
        if from_number not in service_numbers:
            raise TelnyxWebhookError("unexpected sending number")
        error_code = _first_error_code(payload)
        event = SmsDeliveryEvent(
            provider="telnyx",
            provider_event_id=event_id,
            provider_message_id=message_id,
            status=_delivery_status(recipient.get("status")),
            error_code=error_code,
            reported_segments=_nonnegative_integer(payload.get("parts")),
            opted_out=error_code == "40300",
        )
    else:
        raise TelnyxWebhookError("unsupported event type", 400)
    return SmsWebhookResult(event, 204, None, b"")


def _weak_point(point: bytes) -> bool:
    """Whether an encoded Ed25519 point is of low order or not canonical.

    Anyone can sign for such a key, and OpenSSL does not refuse it.
    """
    y = int.from_bytes(point, "little") & (2**255 - 1)
    return y >= _ED25519_PRIME or y in _LOW_ORDER_Y


def _valid_signature(public_key: str, raw_body: bytes, headers: Mapping[str, str]) -> bool:
    """Whether Telnyx signed this body, within the last or next five minutes.

    The Ed25519 signature is over ``<timestamp>|<body>``.
    """
    signature = header_value(headers, "telnyx-signature-ed25519")
    timestamp = header_value(headers, "telnyx-timestamp")
    if not signature or not timestamp:
        return False
    try:
        if abs(int(time.time()) - int(timestamp)) > _SIGNATURE_WINDOW_SECONDS:
            return False
        raw_body.decode("utf-8")
        key, signed = base64.b64decode(public_key), base64.b64decode(signature)
        if _weak_point(key) or _weak_point(signed[:32]):
            return False
        Ed25519PublicKey.from_public_bytes(key).verify(
            signed, timestamp.encode() + b"|" + raw_body,
        )
    except (InvalidSignature, ValueError):
        return False
    return True


def _parse_webhook(
    request: SmsWebhookRequest,
    *,
    public_key: str,
    messaging_profile_id: str,
    service_numbers: frozenset[str],
) -> SmsWebhookResult:
    content_type = header_value(request.headers, "content-type").partition(";")[0].strip()
    if content_type.casefold() != "application/json":
        raise TelnyxWebhookError("unsupported content type", 415)
    if len(request.raw_body) > MAX_WEBHOOK_BODY:
        raise TelnyxWebhookError("webhook body too large", 413)
    if not _valid_signature(public_key, request.raw_body, request.headers):
        raise TelnyxWebhookError("invalid signature")
    try:
        body = json.loads(request.raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TelnyxWebhookError("invalid json body", 400) from None
    return _parse_event(
        _mapping(body, "event body"),
        messaging_profile_id=messaging_profile_id,
        service_numbers=service_numbers,
    )


def _response_status(message: Mapping[str, object]) -> SmsDeliveryStatus | None:
    recipients = message.get("to")
    if not isinstance(recipients, list) or len(recipients) != 1:
        return None
    recipient = recipients[0]
    value = recipient.get("status") if isinstance(recipient, Mapping) else None
    if not isinstance(value, str):
        return None
    return _STATUS_MAP.get(value.strip().lower())


def _rejection_code(response: httpx.Response) -> str | None:
    try:
        return _first_error_code(response.json())
    except Exception:
        return None


def _messages_url() -> str:
    base = os.environ.get("TELNYX_BASE_URL") or "https://api.telnyx.com/v2"
    return base.rstrip("/") + "/messages"


def _send(config: Config, request: SmsSendRequest) -> SmsSendOutcome:
    telnyx = config.sms.telnyx
    try:
        response = post_once(
            _messages_url(),
            timeout=config.sms.request_timeout_seconds,
            headers={"Authorization": f"Bearer {telnyx.api_key}"},
            json={
                "to": request.to_number,
                "encoding": request.encoding,
                "from": request.preferred_from_number,
                "messaging_profile_id": telnyx.messaging_profile_id,
                "text": request.text,
                "type": "SMS",
                "use_profile_webhooks": False,
                "webhook_url": request.status_callback_url,
            },
        )
        if not response.is_success:
            code = _rejection_code(response)
            return SmsSendFailure(True, code, code == "40300", "provider rejected message")
        message = response.json()["data"]
        message_id = str(message.get("id") or "")
        status = _response_status(message)
        if not message_id or status is None:
            return SmsSendFailure(False, None, False, "delivery outcome unknown")
        return SmsSendResult(
            message_id, status, _nonnegative_integer(message.get("parts")),
        )
    except Exception:
        return SmsSendFailure(False, None, False, "delivery outcome unknown")


def build_adapter(config: Config) -> SmsProviderAdapter:
    """Build a Telnyx adapter whose exceptions never cross its boundary."""
    telnyx = config.sms.telnyx

    def parse(request: SmsWebhookRequest) -> SmsWebhookResult:
        return _parse_webhook(
            request,
            public_key=telnyx.public_key,
            messaging_profile_id=telnyx.messaging_profile_id,
            service_numbers=frozenset(config.sms.service_numbers),
        )

    def send(request: SmsSendRequest) -> SmsSendOutcome:
        return _send(config, request)

    return SmsProviderAdapter(name="telnyx", parse_webhook=parse, send=send)


__all__ = ["TelnyxWebhookError", "build_adapter"]
