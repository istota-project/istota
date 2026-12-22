"""Regenerate the vectors: `uv run python tests/fixtures/mobile_pairing_v1/generate.py`.

The payload strings are written out here by hand rather than produced by
`istota.webui.mobile_auth`, so the files stay an independent statement of the
format: tests/test_mobile_pairing_vectors.py holds the encoder to them byte
for byte. Every code is base64url(SHA-256(label)) of its public label.
"""

import base64
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).parent


def code(n: int) -> str:
    digest = hashlib.sha256(b"istota mobile pairing v1 test code %d" % n).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def payload(server: str, value: str) -> str:
    return '{"istota":"pair","v":1,"server":"' + server + '","code":"' + value + '"}'


VALID = [
    ("plain host", "example.com", "https://example.com/istota/", 1),
    ("subdomain", "istota.example.org", "https://istota.example.org/istota/", 2),
    ("internationalized host in xn-- form", "bücher.example", "https://xn--bcher-kva.example/istota/", 3),
    ("custom port", "example.com:8443", "https://example.com:8443/istota/", 4),
    ("default port omitted", "example.com:443", "https://example.com/istota/", 5),
    ("host lowercased", "Istota.Example.COM", "https://istota.example.com/istota/", 6),
]

# Payloads the server never emits but a reader must accept: key order is free.
ACCEPTED = [
    ("keys in another order", '{"code":"' + code(7) + '","server":"https://example.com/istota/","v":1,"istota":"pair"}',
     "https://example.com/istota/", 7),
]

C = code(1)
LONG_PATH = "https://example.com/" + "a" * 1000 + "/"
INVALID = [
    # Not a pairing payload at all: a reader hands these on to its other scanners.
    ("plain URL", "https://example.com/istota/", "not_pairing"),
    ("location provisioning payload",
     '{"v":1,"endpoint":"https://example.com/istota/api/location/ingest","token":"' + code(2) + '"}', "not_pairing"),
    ("other istota value", '{"istota":"pairs","v":1,"server":"https://example.com/istota/","code":"' + C + '"}',
     "not_pairing"),
    ("JSON array", '["pair",1]', "not_pairing"),
    # Pairing payloads that a reader refuses.
    ("version 2", '{"istota":"pair","v":2,"server":"https://example.com/istota/","code":"' + C + '"}', "version"),
    ("version as a string", '{"istota":"pair","v":"1","server":"https://example.com/istota/","code":"' + C + '"}',
     "version"),
    ("version as a float", '{"istota":"pair","v":1.0,"server":"https://example.com/istota/","code":"' + C + '"}',
     "version"),
    ("missing code", '{"istota":"pair","v":1,"server":"https://example.com/istota/"}', "missing_key"),
    ("missing server", '{"istota":"pair","v":1,"code":"' + C + '"}', "missing_key"),
    ("extra key", '{"istota":"pair","v":1,"server":"https://example.com/istota/","code":"' + C + '","user":"alice"}',
     "unknown_key"),
    ("duplicate key",
     '{"istota":"pair","v":1,"server":"https://example.com/istota/","code":"' + C + '","code":"' + code(2) + '"}',
     "duplicate_key"),
    ("http server", payload("http://example.com/istota/", C), "server"),
    ("query in server", payload("https://example.com/istota/?next=x", C), "server"),
    ("fragment in server", payload("https://example.com/istota/#x", C), "server"),
    ("userinfo in server", payload("https://alice@example.com/istota/", C), "server"),
    ("non-canonical path", payload("https://example.com/istota", C), "server"),
    ("doubled trailing slash", payload("https://example.com/istota//", C), "server"),
    ("uppercase host", payload("https://Example.com/istota/", C), "server"),
    ("explicit default port", payload("https://example.com:443/istota/", C), "server"),
    ("unicode host", payload("https://bücher.example/istota/", C), "server"),
    ("server not a string", '{"istota":"pair","v":1,"server":5,"code":"' + C + '"}', "server"),
    ("short code", payload("https://example.com/istota/", C[:42]), "code"),
    ("long code", payload("https://example.com/istota/", C + "A"), "code"),
    ("padded code", payload("https://example.com/istota/", C + "="), "code"),
    ("standard base64 alphabet", payload("https://example.com/istota/", "+" + C[1:]), "code"),
    # base64url of 32 bytes ends in a character with two zero low bits; "J" is 9 (0b001001).
    ("non-canonical final character", payload("https://example.com/istota/", C[:42] + "J"), "code"),
    ("code not a string", '{"istota":"pair","v":1,"server":"https://example.com/istota/","code":null}', "code"),
    ("oversize", payload(LONG_PATH, C), "oversize"),
]


def main() -> None:
    valid = {
        "description": "Istota mobile pairing v1 payloads the server emits. `hostname` is [site] hostname; "
                       "`server` is the canonical base built from it; `payload` is the exact QR string. "
                       "See README.md and docs/reference/protocols/mobile-pairing-v1.md.",
        "version": 1,
        "valid": [{"name": n, "hostname": h, "server": s, "code": code(i), "payload": payload(s, code(i))}
                  for n, h, s, i in VALID],
        "accepted": [{"name": n, "payload": p, "server": s, "code": code(i)} for n, p, s, i in ACCEPTED],
    }
    invalid = {
        "description": "Istota mobile pairing v1 strings a reader must not sign in with. `not_pairing` means "
                       "the string is not a pairing payload and goes to the reader's other scanners; every "
                       "other reason is a pairing payload the reader refuses.",
        "version": 1,
        "max_length": 1024,
        "invalid": [{"name": n, "payload": p, "reason": r} for n, p, r in INVALID],
    }
    for name, document in (("valid.json", valid), ("invalid.json", invalid)):
        (HERE / name).write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
