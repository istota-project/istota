# /// script
# requires-python = ">=3.11"
# dependencies = ["pynacl==1.6.2", "telnyx[webhooks]==4.178.0", "twilio==9.11.1"]
# ///
"""Write `vectors.json`: requests and the Twilio and Telnyx SDKs' verdicts on them.

Neither SDK is a dependency of this project. The block above names what this
script needs, and `uv run` installs that on its own. Regenerate with:

    uv run tests/fixtures/sms_signatures/generate.py

Every token, key, number and host here is made up.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote_plus

import nacl.bindings
from nacl.signing import SigningKey
from telnyx import __version__ as telnyx_version
from telnyx.lib import webhook_verification
from twilio import __version__ as twilio_version
from twilio.request_validator import RequestValidator

NOW = 2_000_000_000
TOKEN = "fake-auth-token"
URL = "https://assistant.example.test/webhooks/sms/twilio"
KEY = SigningKey(b"\x01" * 32)
PUBLIC_KEY = base64.b64encode(bytes(KEY.verify_key)).decode()

LOW_ORDER_KEYS = [
    ("1", "01" + "00" * 31),
    ("2", "ec" + "ff" * 30 + "7f"),
    ("4", "00" * 32),
    ("4, other sign", "00" * 31 + "80"),
    ("8 a", "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"),
    ("8 b", "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"),
    ("4, not canonical", "ed" + "ff" * 30 + "7f"),
    ("1, not canonical", "ee" + "ff" * 30 + "7f"),
]


class Fields(dict):
    def __init__(self, body: str) -> None:
        super().__init__()
        for name, value in parse_qsl(body, keep_blank_values=True):
            self.setdefault(name, []).append(value)

    def getlist(self, name: str) -> list[str]:
        return self[name]


def twilio_vectors() -> list[dict]:
    validator = RequestValidator(TOKEN)
    plain = "&".join([
        "ToCountry=US", "Body=check+the+backup", "From=%2B12025550123", "To=%2B12025550100",
        "MessageSid=SM-inbound", "NumMedia=0",
    ])
    repeated = "MediaUrl0=b&MediaUrl0=a&MediaUrl0=b&Body=x&A="
    unicode_body = f"Body={quote_plus('zażółć 🦊 &=+')}&b=lower&B=upper"
    cases: list[dict] = []

    def add(name: str, body: str, *, signed_url: str = URL, url: str = URL,
            signed_body: str | None = None, signature: str | None = None) -> None:
        if signature is None:
            signature = validator.compute_signature(
                signed_url, Fields(body if signed_body is None else signed_body))
        cases.append({
            "name": name, "auth_token": TOKEN, "url": url, "body": body,
            "signature": signature,
            "accepted": bool(validator.validate(url, Fields(body), signature)),
        })

    add("plain form", plain)
    add("repeated values are signed once each, in order", repeated)
    add("unicode and field names that differ in case", unicode_body)
    add("no fields", "")
    host = "https://assistant.example.test"
    path = "/webhooks/sms/twilio"
    add("signed with the default port, called without", plain, signed_url=f"{host}:443{path}")
    add("signed without a port, called with the default", plain, url=f"{host}:443{path}")
    add("signed with the default port, called with it", plain,
        url=f"{host}:443{path}", signed_url=f"{host}:443{path}")
    add("signed with another port, called with it", plain,
        url=f"{host}:8443{path}", signed_url=f"{host}:8443{path}")
    add("signed without a port, called with another", plain, url=f"{host}:8443{path}")
    add("signed with another port, called without", plain, signed_url=f"{host}:8443{path}")
    add("http, signed with port 80", plain, url=f"http://assistant.example.test{path}",
        signed_url=f"http://assistant.example.test:80{path}")
    add("http, signed with port 443", plain, url=f"http://assistant.example.test{path}",
        signed_url=f"http://assistant.example.test:443{path}")
    add("query string", plain, url=f"{URL}?a=1&b=%2F", signed_url=f"{URL}?a=1&b=%2F")
    add("query string left out of the signature", plain, url=f"{URL}?a=1")
    add("uppercase host", plain, url=f"https://ASSISTANT.example.test{path}",
        signed_url=f"https://ASSISTANT.example.test{path}")
    add("uppercase host signed in lower case", plain, url=f"https://ASSISTANT.example.test{path}")
    userinfo = f"https://user:pass@assistant.example.test{path}"
    add("userinfo", plain, url=userinfo, signed_url=userinfo)
    add("userinfo left out of the signature", plain, url=userinfo)
    good = validator.compute_signature(URL, Fields(plain))
    add("changed value", plain.replace("backup", "backups"), signed_body=plain)
    add("added field", plain + "&Extra=1", signed_body=plain)
    add("added repeat of a value already there", plain + "&NumMedia=0", signed_body=plain)
    add("added repeat with another value", plain + "&NumMedia=1", signed_body=plain)
    add("another host", plain, signed_url=URL.replace("assistant", "other"))
    add("empty signature", plain, signature="")
    add("shortened signature", plain, signature=good[:-1])
    add("padding removed", plain, signature=good.rstrip("="))
    add("trailing space", plain, signature=good + " ")
    add("other case", plain, signature=good.swapcase())
    add("not base64", plain, signature="not a signature")
    add("not ASCII", plain, signature="ż" * 28)
    cases.append({
        "name": "another token", "auth_token": "another-token", "url": URL, "body": plain,
        "signature": good,
        "accepted": bool(RequestValidator("another-token").validate(URL, Fields(plain), good)),
    })
    return cases


def telnyx_vectors() -> list[dict]:
    body = '{"data":{"payload":{"text":"zażółć 🦊"}}}'.encode()
    cases: list[dict] = []

    def add(name: str, *, body: bytes = body, signed_body: bytes | None = None,
            stamp: str | None = str(NOW), signature: str | None = None,
            drop_signature: bool = False, public_key: str = PUBLIC_KEY,
            header: str = "telnyx-signature-ed25519") -> None:
        if signature is None:
            message = (stamp or "").encode() + b"|" + (body if signed_body is None else signed_body)
            signature = base64.b64encode(KEY.sign(message).signature).decode()
        headers: dict[str, str] = {}
        if not drop_signature:
            headers[header] = signature
        if stamp is not None:
            headers["telnyx-timestamp"] = stamp
        try:
            webhook_verification.verify_webhook_signature(body, headers, public_key)
            accepted = True
        # The adapter answered both the same way.
        except (webhook_verification.WebhookVerificationError, UnicodeDecodeError):
            accepted = False
        cases.append({
            "name": name, "public_key": public_key, "now": NOW, "headers": headers,
            "body_base64": base64.b64encode(body).decode(), "accepted": accepted,
        })

    add("genuine")
    add("empty body", body=b"")
    add("header names in another case", header="Telnyx-Signature-Ed25519")
    for age in (-301, -300, 300, 301):
        add(f"timestamp {age:+d} s", stamp=str(NOW + age))
    add("changed body", body=body.replace(b"data", b"date"), signed_body=body)
    add("signed for another time", signature=base64.b64encode(
        KEY.sign(str(NOW - 1).encode() + b"|" + body).signature).decode())
    add("signature by another key", signature=base64.b64encode(
        SigningKey(b"\x02" * 32).sign(str(NOW).encode() + b"|" + body).signature).decode())
    add("signature missing", drop_signature=True)
    add("signature empty", signature="")
    add("timestamp missing", stamp=None)
    add("timestamp empty", stamp="")
    add("timestamp in words", stamp="yesterday")
    add("timestamp with a fraction", stamp=f"{NOW}.0")
    add("timestamp in milliseconds", stamp=str(NOW * 1000))
    add("timestamp of 5000 digits", stamp="1" * 5000)
    add("timestamp with spaces around it", stamp=f" {NOW} ")
    add("signature not base64", signature="!!!not base64!!!")
    add("signature not ASCII", signature="ż" * 88)
    add("signature of 63 bytes", signature=base64.b64encode(b"x" * 63).decode())
    add("signature of 65 bytes", signature=base64.b64encode(b"x" * 65).decode())
    add("signature with bad padding", signature="QUJD" * 21 + "A")
    genuine = base64.b64encode(KEY.sign(str(NOW).encode() + b"|" + body).signature).decode()
    add("signature with a line break inside", signature=genuine[:40] + "\n" + genuine[40:])
    add("public key not base64", public_key="%%%")
    add("public key of 31 bytes", public_key=base64.b64encode(b"k" * 31).decode())
    add("another public key", public_key=base64.b64encode(
        bytes(SigningKey(b"\x03" * 32).verify_key)).decode())
    # Anyone can sign for a low-order key: this signature fits it for about one
    # message in the key's order, so several bodies.
    # R is the curve's base point and S is 1, so that only the key is unusual.
    forged = base64.b64encode(b"\x58" + b"\x66" * 31 + b"\x01" + bytes(31)).decode()
    for order, key in LOW_ORDER_KEYS:
        for number in range(24):
            add(f"forged for the low-order key {order}, body {number}", signature=forged,
                body=b"%d" % number, public_key=base64.b64encode(bytes.fromhex(key)).decode())
    message = str(NOW).encode() + b"|" + body
    low_r = b"\x01" + bytes(31)
    k = nacl.bindings.crypto_core_ed25519_scalar_reduce(
        hashlib.sha512(low_r + bytes(KEY.verify_key) + message).digest())
    scalar = nacl.bindings.crypto_sign_ed25519_sk_to_curve25519(
        bytes(KEY) + bytes(KEY.verify_key))
    a = nacl.bindings.crypto_core_ed25519_scalar_reduce(scalar + bytes(32))
    add("signature by the key with a low-order R", signature=base64.b64encode(
        low_r + nacl.bindings.crypto_core_ed25519_scalar_mul(k, a)).decode())
    add("body that is not UTF-8", body=b"\xff\xfe{}")
    return cases


def main() -> None:
    # Only this module's clock: `time.time` itself belongs to the interpreter.
    webhook_verification.time = SimpleNamespace(time=lambda: NOW)
    path = Path(__file__).with_name("vectors.json")
    path.write_text(json.dumps({
        "generated_by": {"twilio": twilio_version, "telnyx": telnyx_version},
        "twilio": twilio_vectors(),
        "telnyx": telnyx_vectors(),
    }, indent=1, ensure_ascii=True) + "\n")


if __name__ == "__main__":
    main()
