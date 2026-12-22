"""The private push envelope, version 2 (docs/reference/protocols/private-push-v2.md).

The known-answer tests come first: version 2 is only any use if its HPKE
suite is the X-Wing suite the phone opens (CryptoKit's
`XWingMLKEM768X25519_SHA256_AES_GCM_256`), so the KEM and KDF the module seals
with are run against the HPKE working group's published vectors, copied into
tests/fixtures/private_push_v2/xwing_hpke_kat.json with their source.

tests/fixtures/private_push_v2/vectors.json is the contract the iOS app tests
against; every vector in it is re-opened here.
"""

import hashlib
import json
from pathlib import Path

import pytest
from cryptography.hazmat.bindings._rust import openssl as rust_openssl
from cryptography.hazmat.primitives.asymmetric import mlkem
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

from istota.push import envelope

FIXTURES = Path(__file__).parent / "fixtures" / "private_push_v2"
KAT = FIXTURES / "xwing_hpke_kat.json"
VECTORS = FIXTURES / "vectors.json"
BINDING = "3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f"
GENERATION = "AAECAwQFBgcICQoLDA0ODw"
MID = "EBESExQVFhcYGRobHB0eHw"
NOW = 1_800_000_000
CHAT = {"kind": "chat", "room_token": "w8x2k4m9", "room_id": 7,
        "connection_binding": BINDING, "connection_generation": 2}


def _unb64(text: str) -> bytes:
    return envelope.b64url_decode(text)


def _hpke_open(suite, vector, private_key) -> bytes:
    # The vectors carry AAD; the public `Suite.decrypt` takes none, so the
    # binding underneath it is called directly. Push itself uses empty AAD.
    first = vector["encryption_0"]
    return rust_openssl.hpke._decrypt_with_aad(
        suite, bytes.fromhex(vector["enc"]) + bytes.fromhex(first["ct"]), private_key,
        info=bytes.fromhex(vector["info"]), aad=bytes.fromhex(first["aad"]))


@pytest.fixture(scope="module")
def kat():
    return json.loads(KAT.read_text("utf-8"))


# --- Known answers: the suite is X-Wing ---------------------------------------------


def test_kat_fixture_names_its_source(kat):
    source = kat["source"]
    assert source["url"].startswith("https://raw.githubusercontent.com/hpkewg/hpke-pq/")
    assert source["commit"] in source["url"]
    assert len(source["sha256"]) == 64
    assert (kat["xwing"]["kem_id"], kat["xwing"]["kdf_id"], kat["xwing"]["mode"]) == (0x647A, 0x0001, 0)


def test_xwing_seed_expands_to_the_published_public_key(kat):
    vector = kat["xwing"]
    _private, public = envelope.xwing_private_key(bytes.fromhex(vector["skRm"]))
    assert public.hex() == vector["pkRm"]
    assert len(public) == envelope.XWING_PUBLIC_KEY_BYTES == 1216


def test_the_v2_kem_and_kdf_open_the_published_xwing_vector(kat):
    vector = kat["xwing"]
    private, _public = envelope.xwing_private_key(bytes.fromhex(vector["skRm"]))
    suite = Suite(envelope.KEM_V2, envelope.KDF_V2, AEAD.CHACHA20_POLY1305)
    assert len(bytes.fromhex(vector["enc"])) == envelope.KEM_V2.enc_length() == envelope.ENC_BYTES_V2
    assert _hpke_open(suite, vector, private).hex() == vector["encryption_0"]["pt"]


def test_the_xwing_vector_does_not_open_under_another_kem(kat):
    vector = kat["xwing"]
    private, _public = envelope.xwing_private_key(bytes.fromhex(vector["skRm"]))
    flipped = dict(vector, enc=vector["enc"][:-2] + "%02x" % (int(vector["enc"][-2:], 16) ^ 1))
    suite = Suite(envelope.KEM_V2, envelope.KDF_V2, AEAD.CHACHA20_POLY1305)
    with pytest.raises(Exception):
        _hpke_open(suite, flipped, private)


def test_the_v2_aead_opens_the_published_aes_256_gcm_vector(kat):
    vector = kat["aes_256_gcm"]
    assert (vector["kem_id"], vector["aead_id"]) == (0x0042, 0x0002)
    private = mlkem.MLKEM1024PrivateKey.from_seed_bytes(bytes.fromhex(vector["skRm"]))
    suite = Suite(KEM.MLKEM1024, KDF.HKDF_SHA384, envelope.AEAD_V2)
    assert _hpke_open(suite, vector, private).hex() == vector["encryption_0"]["pt"]


# --- Seal and open ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def keys():
    sender = Ed25519PrivateKey.generate()
    seed = hashlib.sha256(b"istota private push v2 unit test device seed").digest()
    _private, public = envelope.xwing_private_key(seed)
    return {"sender": sender, "sender_public": sender.public_key(), "seed": seed, "public": public}


def _seal(keys, **overrides):
    args = dict(signing_key=keys["sender"], device_public_key=keys["public"], binding=BINDING,
                generation=GENERATION, mid=MID, now=NOW, alert_title="Istota", title="Sam Example",
                body="Lunch at noon?", badge=3, logical_group="room:w8x2k4m9", target=CHAT, version=2)
    args.update(overrides)
    return envelope.seal(**args)


def _open(keys, payload, **overrides):
    args = dict(device_private_key=keys["seed"], sender_public_key=keys["sender_public"], now=NOW, version=2)
    args.update(overrides)
    return envelope.open_for_tests(payload, **args)


def _reason(keys, payload, **overrides) -> str:
    with pytest.raises(envelope.EnvelopeError) as caught:
        _open(keys, payload, **overrides)
    return caught.value.reason


def _parts(payload: bytes):
    private = json.loads(payload)["istota_private"]
    return _unb64(private["h"]), _unb64(private["c"]), _unb64(private["s"])


def test_v2_round_trip(keys):
    payload, collapse = _seal(keys)
    opened = _open(keys, payload, binding=BINDING, generation=GENERATION)
    assert opened.header["v"] == 2 and opened.plaintext["v"] == 2
    assert opened.header["kid"] == envelope.key_id(keys["public"])
    assert (opened.plaintext["title"], opened.plaintext["body"]) == ("Sam Example", "Lunch at noon?")
    assert opened.plaintext["target"] == CHAT and opened.plaintext["group"] == collapse
    assert collapse == envelope.collapse_id(keys["sender"], BINDING, "room:w8x2k4m9")
    outer = json.loads(payload)
    assert outer["aps"] == {"alert": {"title": "Istota", "body": "You have new activity."},
                            "mutable-content": 1, "sound": "default", "badge": 3}
    for secret in ("Sam Example", "Lunch at noon?", "w8x2k4m9", "room:"):
        assert secret not in payload.decode("utf-8")


def test_v2_info_signature_and_suite_are_as_written(keys):
    payload, _ = _seal(keys)
    header, sealed, signature = _parts(payload)
    message = b"istota-private-push-sign-v2\x00" + len(header).to_bytes(4, "big") + header + sealed
    keys["sender_public"].verify(signature, message)
    private, _public = envelope.xwing_private_key(keys["seed"])
    suite = Suite(KEM.MLKEM768_X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)
    padded = suite.decrypt(sealed, private, info=b"istota-private-push-v2\x00" + header)
    assert len(sealed) == 1120 + len(padded) + 16
    length = int.from_bytes(padded[:4], "big")
    assert json.loads(padded[4:4 + length])["title"] == "Sam Example"


@pytest.mark.parametrize("filler,bucket", [(0, 512), (600, 1024)])
def test_v2_padding_buckets(keys, filler, bucket):
    target = {"kind": "notification", "notification_id": 42, "link": "/istota/x" + "a" * filler}
    payload, _ = _seal(keys, target=target)
    _, sealed, _ = _parts(payload)
    assert len(sealed) == 1120 + bucket + 16
    opened = _open(keys, payload)
    assert len(opened.padded) == bucket and opened.plaintext["target"] == target


def test_v2_buckets_stop_at_1024():
    assert envelope.BUCKETS_V2 == (512, 1024)


def test_worst_case_v2_message_stays_128_bytes_under_the_apns_limit(keys):
    # Everything at its largest: four-byte characters at every cap, the largest
    # badge, a collapse ID, an 11-digit timestamp, and a target that only
    # fits once the text has been cut.
    worst = 0
    for target in (CHAT, {"kind": "notification", "notification_id": 2**53 - 1, "link": "/" + "a" * 2000}):
        payload, _ = _seal(keys, now=99_999_999_999, alert_title="\U0001f600" * 80, title="\U0001d11e" * 80,
                           body="\U0001f600" * 180, badge=envelope.MAX_BADGE, target=target)
        _open(keys, payload, now=99_999_999_999)
        worst = max(worst, len(payload))
    assert worst <= envelope.MAX_APNS_BYTES - 128, worst


def test_v2_text_over_a_bucket_is_cut_body_first(keys):
    payload, _ = _seal(keys, title="\U0001d11e" * 80, body="\U0001f600" * 180)
    opened = _open(keys, payload)
    assert len(opened.padded) == 1024
    assert opened.plaintext["title"] == "\U0001d11e" * 80
    assert 0 < len(opened.plaintext["body"]) < 180
    assert opened.plaintext["target"] == CHAT


def test_v2_refuses_a_v1_sized_device_key(keys):
    with pytest.raises(envelope.EnvelopeError) as caught:
        _seal(keys, device_public_key=X25519PrivateKey.generate().public_key().public_bytes_raw())
    assert caught.value.reason == "seal"


def test_v1_refuses_a_v2_device_key(keys):
    with pytest.raises(envelope.EnvelopeError) as caught:
        _seal(keys, version=1)
    assert caught.value.reason == "seal"


def test_an_unknown_version_is_refused(keys):
    with pytest.raises(ValueError):
        _seal(keys, version=3)


def test_usable_device_key_by_version(keys):
    assert envelope.usable_device_key(keys["public"], version=2)
    assert not envelope.usable_device_key(keys["public"][:-1], version=2)
    assert not envelope.usable_device_key(keys["public"], version=1)
    low_order = keys["public"][:1184] + b"\x00" * 32
    assert not envelope.usable_device_key(low_order, version=2)
    assert not envelope.usable_device_key(b"\xff" * 1216, version=2)


def test_a_v1_envelope_is_refused_by_a_v2_receiver(keys):
    device = X25519PrivateKey.generate()
    payload, _ = envelope.seal(
        signing_key=keys["sender"], device_public_key=device.public_key().public_bytes_raw(), binding=BINDING,
        generation=GENERATION, now=NOW, alert_title="Istota", title="t", body="b", badge=None,
        logical_group=None, target=CHAT)
    assert _reason(keys, payload) == "malformed"


def test_a_v2_envelope_is_refused_by_a_v1_receiver(keys):
    payload, _ = _seal(keys)
    with pytest.raises(envelope.EnvelopeError) as caught:
        envelope.open_for_tests(payload, device_private_key=X25519PrivateKey.generate(),
                                sender_public_key=keys["sender_public"], now=NOW)
    assert caught.value.reason == "malformed"


def test_v2_tampering_fails_the_signature(keys):
    payload, _ = _seal(keys)
    outer = json.loads(payload)
    header, sealed, signature = _parts(payload)
    outer["istota_private"]["c"] = envelope.b64url(sealed[:-1] + bytes([sealed[-1] ^ 1]))
    tampered = json.dumps(outer, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert _reason(keys, tampered) == "signature"


def test_v2_wrong_device_key(keys):
    payload, _ = _seal(keys)
    other = hashlib.sha256(b"istota private push v2 unit test other seed").digest()
    assert _reason(keys, payload, device_private_key=other) == "device_key"


# --- The fixture vectors ------------------------------------------------------------------


@pytest.fixture(scope="module")
def vectors():
    return json.loads(VECTORS.read_text("utf-8"))


def _vector_keys(vectors, device_name, sender_name):
    seed = _unb64(vectors["keys"][device_name]["private_raw"])
    return seed, Ed25519PublicKey.from_public_bytes(_unb64(vectors["keys"][sender_name]["public_raw"]))


def test_v2_vector_keys_are_derived_from_their_labels(vectors):
    for name, entry in vectors["keys"].items():
        private_raw = _unb64(entry["private_raw"])
        assert private_raw == hashlib.sha256(entry["label"].encode("utf-8")).digest(), name
        assert "test" in entry["label"]
        if entry["type"] == "ed25519":
            public = Ed25519PrivateKey.from_private_bytes(private_raw).public_key().public_bytes_raw()
        else:
            assert entry["type"] == "xwing"
            _private, public = envelope.xwing_private_key(private_raw)
        assert _unb64(entry["public_raw"]) == public, name
        assert entry["key_id"] == envelope.key_id(public), name


def test_v2_vectors_cover_what_the_protocol_requires(vectors):
    assert vectors["version"] == 2
    positive, negative = vectors["positive"], vectors["negative"]
    assert {v["padded_length"] for v in positive} == set(envelope.BUCKETS_V2)
    assert any(json.loads(v["header"])["collapse"] is None for v in positive)
    assert any(json.loads(v["header"])["badge"] is None for v in positive)
    assert any(json.loads(v["plaintext"])["target"] == {"kind": "inbox"} for v in positive)
    assert any(any(ord(c) > 127 for c in json.loads(v["plaintext"])["body"]) for v in positive)
    assert max(len(v["apns_payload"].encode("utf-8")) for v in positive) <= envelope.MAX_APNS_BYTES - 128
    reasons = {v["expected_error"] for v in negative}
    assert {"signature", "device_key", "sender_key", "lifetime", "version", "duplicate_key", "padding",
            "inner_mismatch", "decrypt", "malformed", "expired"} <= reasons


def test_every_v2_vector_is_parametrized(vectors):
    assert len(vectors["positive"]) == 6
    assert len(vectors["negative"]) == 14


@pytest.mark.parametrize("index", range(6))
def test_every_positive_v2_vector_opens(vectors, index):
    vector = vectors["positive"][index]
    seed, sender = _vector_keys(vectors, vector["device_key"], vector["sender_key"])
    payload = vector["apns_payload"].encode("utf-8")
    opened = envelope.open_for_tests(payload, device_private_key=seed, sender_public_key=sender,
                                     now=vector["now"], binding=vector["binding"],
                                     generation=vector["generation"], version=2)
    assert opened.header_bytes == vector["header"].encode("utf-8") == _unb64(vector["header_b64"])
    assert opened.plaintext == json.loads(vector["plaintext"])
    assert len(opened.padded) == vector["padded_length"]
    private = json.loads(payload)["istota_private"]
    assert (private["h"], private["c"], private["s"]) == (
        vector["header_b64"], vector["enc_ciphertext_b64"], vector["signature_b64"])
    assert _unb64(vector["enc_b64"]) == _unb64(private["c"])[:1120]
    assert _unb64(vector["info_b64"]) == b"istota-private-push-v2\x00" + opened.header_bytes
    sender_private = Ed25519PrivateKey.from_private_bytes(
        _unb64(vectors["keys"][vector["sender_key"]]["private_raw"]))
    group = vector["logical_group"]
    expected = None if group is None else envelope.collapse_id(sender_private, vector["binding"], group)
    assert opened.header["collapse"] == opened.plaintext["group"] == vector["collapse_id"] == expected


@pytest.mark.parametrize("index", range(14))
def test_every_negative_v2_vector_fails_for_its_stated_reason(vectors, index):
    vector = vectors["negative"][index]
    seed, sender = _vector_keys(vectors, vector["device_key"], vector["sender_key"])
    with pytest.raises(envelope.EnvelopeError) as caught:
        envelope.open_for_tests(vector["apns_payload"].encode("utf-8"), device_private_key=seed,
                                sender_public_key=sender, now=vector["now"], version=2)
    assert caught.value.reason == vector["expected_error"], vector["name"]
