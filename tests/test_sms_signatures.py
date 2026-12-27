"""The adapters' signature checks, held to the providers' own SDKs.

`fixtures/sms_signatures/vectors.json` has requests and what the Twilio and
Telnyx SDKs said of each. `generate.py` beside it wrote the file.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from istota.transport.sms.providers import telnyx, twilio
from tests.support.sms_provider import twilio_signature

VECTORS = json.loads(
    (Path(__file__).parent / "fixtures" / "sms_signatures" / "vectors.json").read_text()
)


def _named(provider: str):
    return pytest.mark.parametrize("vector", VECTORS[provider], ids=lambda v: v["name"])


def _fields(body: str) -> twilio._FormFields:
    values = parse_qs(body, keep_blank_values=True)
    return twilio._FormFields([(n, item) for n, items in values.items() for item in items])


@_named("twilio")
def test_twilio_signature_verdicts_match_the_sdk(vector):
    assert twilio._valid_signature(
        vector["auth_token"], vector["url"], _fields(vector["body"]), vector["signature"],
    ) is vector["accepted"]


@_named("telnyx")
def test_telnyx_signature_verdicts_match_the_sdk(vector, monkeypatch):
    monkeypatch.setattr(telnyx, "time", SimpleNamespace(time=lambda: vector["now"]))
    assert telnyx._valid_signature(
        vector["public_key"], base64.b64decode(vector["body_base64"]), vector["headers"],
    ) is vector["accepted"]


def test_the_vectors_hold_both_verdicts():
    for provider in ("twilio", "telnyx"):
        assert {v["accepted"] for v in VECTORS[provider]} == {True, False}


@pytest.mark.parametrize("name", ["plain form", "repeated values are signed once each, in order"])
def test_the_signer_the_tests_use_is_twilios(name):
    vector = next(v for v in VECTORS["twilio"] if v["name"] == name)
    params = parse_qs(vector["body"], keep_blank_values=True)
    assert twilio_signature(vector["auth_token"], vector["url"], params) == vector["signature"]


@pytest.mark.parametrize("url", ["https://host.example.test:port/", "https://host.example.test:99999/"])
def test_an_address_with_no_usable_port_is_refused(url):
    assert twilio._valid_signature("fake-auth-token", url, _fields("A=1"), "x") is False
