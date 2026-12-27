"""An SMS provider for the adapter tests: its answers, and Twilio's signatures."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Callable, Mapping

import httpx


def twilio_signature(token: str, url: str, params: Mapping[str, object]) -> str:
    """Twilio's signature of a form, as its documentation describes it.

    Written apart from the adapter's own check. `test_sms_signatures.py` holds
    both to what Twilio's SDK computed.
    """
    signed = url
    for name in sorted(params):
        value = params[name]
        for item in sorted(set(value if isinstance(value, list) else [value])):
            signed += f"{name}{item}"
    return base64.b64encode(
        hmac.new(token.encode(), signed.encode(), hashlib.sha1).digest(),
    ).decode()


def answer_sends(monkeypatch, answer: httpx.Response | Exception | Callable) -> list[httpx.Request]:
    """Give every httpx request `answer`, and return the list of requests made."""
    sent: list[httpx.Request] = []

    def handle(_transport, request: httpx.Request) -> httpx.Response:
        request.read()
        sent.append(request)
        result = answer(request) if callable(answer) else answer
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return sent
