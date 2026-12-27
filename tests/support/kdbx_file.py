"""KDBX files in any variant the format allows, for `tests/test_kdbx.py`.

Shares no code with `istota.credentials.kdbx`, so a mistake there is not
repeated here; `test_kdbx.py` opens these files with pykeepass as well, which
is what says they are what they claim to be. Costs are kept to a millisecond.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import struct

from argon2.low_level import Type, hash_secret_raw
from Cryptodome.Cipher import AES, ChaCha20, Salsa20

PASSWORD = "fixture-file-password-31"

CIPHERS = {
    "aes": bytes.fromhex("31c1f2e6bf714350be5805216afc5aff"),
    "chacha20": bytes.fromhex("d6038a2b8b6f4cb5a524339a31dbb59a"),
    "twofish": bytes.fromhex("ad68f29f576f4bb9a36ad47af965346c"),
}
KDFS = {
    "aes": bytes.fromhex("c9d9f39a628a4460bf740d08c18a4fea"),
    "aes-keepassxc": bytes.fromhex("7c02bb8279a74ac0927d114a00648238"),
    "argon2d": bytes.fromhex("ef636ddf8c29444b91f7a9a403e30a0c"),
    "argon2id": bytes.fromhex("9e298b1956db4773b23dfc3ec6f0a1e6"),
}
SALSA20, CHACHA20 = 2, 3

SEED, SALT = bytes(range(32)), bytes(range(32, 64))
STREAM_KEY, START = bytes(range(64, 128)), bytes(range(128, 160))


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def composite(password: str | None, key: bytes | None = None) -> bytes:
    """`key` is the key a key file stands for, already read."""
    parts = b""
    if password is not None:
        parts += hashlib.sha256(password.encode("utf-8")).digest()
    return hashlib.sha256(parts + (key or b"")).digest()


def aes_kdf(key: bytes, seed: bytes, rounds: int) -> bytes:
    cipher = AES.new(seed, AES.MODE_ECB)
    for _ in range(rounds):
        key = cipher.encrypt(key)
    return hashlib.sha256(key).digest()


class Protector:
    """The inner stream, handed to a document builder: call it on each
    protected value in document order."""

    def __init__(self, stream: int = CHACHA20, key: bytes = STREAM_KEY):
        if stream == SALSA20:
            self._cipher = Salsa20.new(key=hashlib.sha256(key).digest(), nonce=bytes.fromhex("e830094b97205d2a"))
        else:
            material = hashlib.sha512(key).digest()
            self._cipher = ChaCha20.new(key=material[:32], nonce=material[32:44])

    def __call__(self, value: str | bytes) -> str:
        return b64(self._cipher.encrypt(value.encode("utf-8") if isinstance(value, str) else value))


def string(key: str, value: str, protect: Protector | None = None) -> str:
    """One `<String>`; the value is escaped by the caller where it needs it."""
    body = f'<Value Protected="True">{protect(value)}</Value>' if protect else f"<Value>{value}</Value>"
    return f"<String><Key>{key}</Key>{body}</String>"


def entry(body: str, *, uuid: int = 1) -> str:
    return f"<Entry><UUID>{b64(uuid.to_bytes(16, 'big'))}</UUID>{body}</Entry>"


def group(name: str, body: str, *, uuid: int = 100) -> str:
    return f"<Group><UUID>{b64(uuid.to_bytes(16, 'big'))}</UUID><Name>{name}</Name>{body}</Group>"


def document(body: str, *, meta: str = "", recycle_bin: int = 0) -> str:
    """A whole file's XML around the root group's contents."""
    meta += (f"<RecycleBinEnabled>True</RecycleBinEnabled>"
             f"<RecycleBinUUID>{b64(recycle_bin.to_bytes(16, 'big'))}</RecycleBinUUID>")
    return (f'<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n<KeePassFile><Meta>{meta}</Meta>'
            f'<Root>{group("Root", body, uuid=99)}</Root></KeePassFile>')


def _encrypt(cipher: str, key: bytes, iv: bytes, plain: bytes) -> bytes:
    if cipher == "chacha20":
        return ChaCha20.new(key=key, nonce=iv).encrypt(plain)
    # Twofish keeps AES's envelope: only the header has to say Twofish.
    pad = 16 - len(plain) % 16
    return AES.new(key, AES.MODE_CBC, iv=iv).encrypt(plain + bytes([pad]) * pad)


def _iv(cipher: str) -> bytes:
    return bytes(range(160, 172 if cipher == "chacha20" else 176))


def _argon2(kind: str, key: bytes, version: int) -> bytes:
    return hash_secret_raw(key, SALT, time_cost=1, memory_cost=64, parallelism=1, hash_len=32,
                           type=Type.D if kind == "argon2d" else Type.ID, version=version)


def variant(kind: int, name: str, value: bytes) -> bytes:
    return (bytes([kind]) + struct.pack("<i", len(name)) + name.encode()
            + struct.pack("<i", len(value)) + value)


def variants(*items: bytes) -> bytes:
    return b"\x00\x01" + b"".join(items) + b"\x00"


def kdf_variants(kind: str, *, version: int = 0x13, extra: bytes = b"", **override: bytes) -> bytes:
    if kind.startswith("aes"):
        values = {"$UUID": (0x42, KDFS[kind]), "R": (0x05, struct.pack("<Q", 5)), "S": (0x42, SALT)}
    else:
        values = {
            "$UUID": (0x42, KDFS[kind]), "I": (0x05, struct.pack("<Q", 1)),
            "M": (0x05, struct.pack("<Q", 64 * 1024)), "P": (0x04, struct.pack("<I", 1)),
            "S": (0x42, SALT), "V": (0x04, struct.pack("<I", version)),
        }
    return variants(*(variant(ident, name, override.get(name, value))
                      for name, (ident, value) in values.items()), extra)


def mac(base: bytes, index: int, message: bytes) -> bytes:
    return hmac.digest(hashlib.sha512(struct.pack("<Q", index) + base).digest(), message, "sha256")


def mac_blocks(payload: bytes, base: bytes, size: int) -> bytes:
    out = b""
    for index, block in enumerate([payload[at:at + size] for at in range(0, len(payload), size)] + [b""]):
        out += mac(base, index, struct.pack("<Qi", index, len(block)) + block) + struct.pack("<i", len(block)) + block
    return out


def kdbx4(
    xml: str | bytes, *, minor: int = 0, cipher: str = "chacha20", kdf: str = "argon2id", argon2_version: int = 0x13,
    compress: bool = True, stream: int = CHACHA20, binaries: tuple[bytes, ...] = (), key: bytes | None = None,
    kdf_field: bytes | None = None, extra_fields: tuple[tuple[int, bytes], ...] = (), omit: tuple[int, ...] = (),
    iv: bytes | None = None, inner: bytes | None = None, block: int = 1024 * 1024,
    payload: bytes | None = None,
) -> bytes:
    """A KDBX 4 file. `omit` leaves header fields out, `extra_fields` adds
    some, `inner` replaces the inner header, `payload` the plain content."""
    iv = _iv(cipher) if iv is None else iv
    fields = [
        (2, CIPHERS[cipher]), (3, struct.pack("<I", int(compress))), (4, SEED), (7, iv),
        (11, kdf_variants(kdf, version=argon2_version) if kdf_field is None else kdf_field), *extra_fields,
        (0, b"\r\n\r\n"),
    ]
    header = bytes.fromhex("03d9a29a67fb4bb5") + struct.pack("<HH", minor, 4) + b"".join(
        bytes([ident]) + struct.pack("<i", len(value)) + value for ident, value in fields if ident not in omit)
    raw = composite(PASSWORD) if key is None else key
    transformed = aes_kdf(raw, SALT, 5) if kdf.startswith("aes") else _argon2(kdf, raw, argon2_version)
    base = hashlib.sha512(SEED + transformed + b"\x01").digest()
    if inner is None:
        inner = b"".join(bytes([ident]) + struct.pack("<i", len(value)) + value for ident, value in (
            (1, struct.pack("<I", stream)), (2, STREAM_KEY), *((3, b"\x01" + data) for data in binaries), (0, b"")))
    if payload is None:
        payload = inner + (xml.encode("utf-8") if isinstance(xml, str) else xml)
        payload = gzip.compress(payload) if compress else payload
    body = b""
    # With any other IV there is no such ciphertext, and the header is the test.
    if len(iv) == len(_iv(cipher)):
        body = _encrypt(cipher, hashlib.sha256(SEED + transformed).digest(), iv, payload)
    return (header + hashlib.sha256(header).digest() + mac(base, 0xFFFFFFFFFFFFFFFF, header)
            + mac_blocks(body, base, block))


def hash_blocks(payload: bytes, size: int) -> bytes:
    out, index = b"", 0
    for at in range(0, len(payload), size):
        block = payload[at:at + size]
        out += struct.pack("<I", index) + hashlib.sha256(block).digest() + struct.pack("<i", len(block)) + block
        index += 1
    return out + struct.pack("<I", index) + bytes(32) + struct.pack("<i", 0)


def kdbx3(
    xml: str, *, minor: int = 1, cipher: str = "aes", compress: bool = True, stream: int = SALSA20, rounds: int = 5,
    key: bytes | None = None, extra_fields: tuple[tuple[int, bytes], ...] = (), omit: tuple[int, ...] = (),
    block: int = 1024 * 1024, header_hash: bytes | None = None, blocks: bytes | None = None,
) -> bytes:
    """A KDBX 3 file. The header's hash goes into `Meta`, as KeePass 3.1 puts it."""
    iv = _iv(cipher)
    fields = [
        (2, CIPHERS[cipher]), (3, struct.pack("<I", int(compress))), (4, SEED), (5, SALT),
        (6, struct.pack("<Q", rounds)), (7, iv), (8, STREAM_KEY), (9, START), (10, struct.pack("<I", stream)),
        *extra_fields, (0, b"\r\n\r\n"),
    ]
    header = bytes.fromhex("03d9a29a67fb4bb5") + struct.pack("<HH", minor, 3) + b"".join(
        bytes([ident]) + struct.pack("<H", len(value)) + value for ident, value in fields if ident not in omit)
    if minor >= 1:
        digest = hashlib.sha256(header).digest() if header_hash is None else header_hash
        xml = xml.replace("<Meta>", f"<Meta><HeaderHash>{b64(digest)}</HeaderHash>", 1)
    transformed = aes_kdf(composite(PASSWORD) if key is None else key, SALT, rounds)
    plain = xml.encode("utf-8")
    content = START + (hash_blocks(gzip.compress(plain) if compress else plain, block) if blocks is None else blocks)
    return header + _encrypt(cipher, hashlib.sha256(SEED + transformed).digest(), iv, content)
