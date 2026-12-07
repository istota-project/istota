"""The pairing payload vectors are the contract with the iOS reader; the server is the one encoder."""

import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest

from istota.config import Config, SiteConfig
from istota.webui import mobile_auth as mobile

VECTORS = Path(__file__).parent / "fixtures" / "mobile_pairing_v1"
VALID = json.loads((VECTORS / "valid.json").read_text(encoding="utf-8"))
INVALID = json.loads((VECTORS / "invalid.json").read_text(encoding="utf-8"))


def _canonical_server(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("https://") or "?" in value or "#" in value:
        return False
    if not value.isascii():
        return False
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError:
        return False
    if parts.username is not None or not parts.hostname or port == 443:
        return False
    if not parts.path.endswith("/") or parts.path.endswith("//"):
        return False
    rebuilt = f"https://{parts.hostname}{'' if port is None else f':{port}'}{parts.path}"
    return rebuilt == value


def read(raw: str):
    """A reference reader for the vectors, never the server's: it says why a string fails."""
    duplicate = []

    def pairs(items):
        keys = [k for k, _ in items]
        if len(set(keys)) != len(keys):
            duplicate.append(True)
        return dict(items)

    try:
        document = json.loads(raw, object_pairs_hook=pairs)
    except ValueError:
        return "not_pairing"
    if not isinstance(document, dict) or document.get("istota") != "pair":
        return "not_pairing"
    if len(raw) > INVALID["max_length"]:
        return "oversize"
    if duplicate:
        return "duplicate_key"
    if set(document) - {"istota", "v", "server", "code"}:
        return "unknown_key"
    if set(document) != {"istota", "v", "server", "code"}:
        return "missing_key"
    if type(document["v"]) is not int or document["v"] != 1:
        return "version"
    if not _canonical_server(document["server"]):
        return "server"
    if not mobile._valid_proof(document["code"]):
        return "code"
    return (document["server"], document["code"])


@pytest.mark.parametrize("vector", VALID["valid"], ids=lambda v: v["name"])
def test_server_reproduces_every_valid_vector(vector):
    config = Config(site=SiteConfig(hostname=vector["hostname"]))
    assert mobile.pairing_server(config) == vector["server"]
    assert mobile.pairing_payload(vector["server"], vector["code"]) == vector["payload"]
    assert read(vector["payload"]) == (vector["server"], vector["code"])


@pytest.mark.parametrize("vector", VALID["accepted"], ids=lambda v: v["name"])
def test_reader_accepts_other_key_orders(vector):
    assert read(vector["payload"]) == (vector["server"], vector["code"])


@pytest.mark.parametrize("vector", INVALID["invalid"], ids=lambda v: v["name"])
def test_every_invalid_vector_fails_for_its_reason(vector):
    assert read(vector["payload"]) == vector["reason"]


def test_vectors_cover_the_cases_the_spec_names():
    names = {v["name"] for v in INVALID["invalid"]}
    assert {"version 2", "missing code", "extra key", "duplicate key", "http server", "query in server",
            "userinfo in server", "non-canonical path", "short code", "padded code", "oversize",
            "location provisioning payload", "plain URL"} <= names
    hosts = {v["hostname"] for v in VALID["valid"]}
    assert any(not h.isascii() for h in hosts) and any(re.search(r":\d+$", h) and not h.endswith(":443") for h in hosts)


def test_every_payload_is_compact_and_ascii():
    for vector in VALID["valid"]:
        assert vector["payload"].isascii() and " " not in vector["payload"]
        assert json.loads(vector["payload"]) == {"istota": "pair", "v": 1, "server": vector["server"],
                                                 "code": vector["code"]}


@pytest.mark.parametrize("hostname", ["", "localhost:8181", "127.0.0.1", "alice@example.com", "example.com/x",
                                      "example..com", "example.com:0",
                                      # IDNA 2003 would remap these to another domain than browsers resolve.
                                      "stra\u00dfe.example", "a\u200db.example", "\uff45xample.com",
                                      "[2001:db8::1]", "[2001:db8::1]:8443"])
def test_server_refuses_what_is_not_a_public_https_origin(hostname):
    with pytest.raises(ValueError):
        mobile.pairing_server(Config(site=SiteConfig(hostname=hostname)))


@pytest.mark.parametrize("server,code", [
    ("http://example.com/istota/", VALID["valid"][0]["code"]),
    ("https://example.com/istota/", "short"),
    ("https://example.com/istota/", VALID["valid"][0]["code"] + "="),
])
def test_payload_refuses_bad_inputs(server, code):
    with pytest.raises(ValueError):
        mobile.pairing_payload(server, code)
