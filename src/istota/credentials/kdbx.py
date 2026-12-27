"""KeePass files: reads KDBX 3.1, 4.0 and 4.1, writes KDBX 4.0.

Written from the published format (https://keepass.info/help/kb/kdbx.html) and,
for 3.1, checked against the MIT-licensed gokeepasslib. Not derived from
pykeepass or KeePassXC, which are GPL: they are what the tests compare this
with, from the outside.

`load` turns a file into plain objects, `create` starts an empty one, and
`Database.save` writes only what the objects hold, so a loaded file must not be
saved back over its original.

**A file is hostile until its MAC has passed**, and an attacker who knows the
password can make a valid MAC, so everything here is bounded or runs in
`kdbx_worker`: lengths are checked against the bytes that are there,
decompression stops at `MAX_PLAIN_BYTES`, and a document type is refused before
the XML is parsed. The cost of the key derivation is the file's to choose, so
the worker's memory cap and alarm are what bound it.

The exceptions carry fixed text and never anything from the file.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import datetime
import gzip
import hashlib
import hmac
import os
import re
import struct
import uuid
import zlib
from collections.abc import Iterator
from typing import Any
from xml.parsers import expat

import argon2.low_level
from Cryptodome.Cipher import AES, ChaCha20, Salsa20
from lxml import etree

SIGNATURE = bytes.fromhex("03d9a29a67fb4bb5")

AES_CIPHER = bytes.fromhex("31c1f2e6bf714350be5805216afc5aff")
CHACHA20_CIPHER = bytes.fromhex("d6038a2b8b6f4cb5a524339a31dbb59a")
TWOFISH_CIPHER = bytes.fromhex("ad68f29f576f4bb9a36ad47af965346c")

#: KeePass's identifier and KeePassXC's. The derivation is the same.
AES_KDFS = (
    bytes.fromhex("c9d9f39a628a4460bf740d08c18a4fea"),
    bytes.fromhex("7c02bb8279a74ac0927d114a00648238"),
)
ARGON2D = bytes.fromhex("ef636ddf8c29444b91f7a9a403e30a0c")
ARGON2ID = bytes.fromhex("9e298b1956db4773b23dfc3ec6f0a1e6")

NO_STREAM = 0
SALSA20_STREAM = 2
CHACHA20_STREAM = 3
_SALSA20_NONCE = bytes.fromhex("e830094b97205d2a")

#: The most a payload or an attachment may decompress to. An upload is at most
#: 8 MiB, so only a file built to do so reaches it.
MAX_PLAIN_BYTES = 256 * 1024 * 1024
_BLOCK_BYTES = 1024 * 1024

# Outer header fields. 5, 6, 8, 9 and 10 are KDBX 3's, 11 is KDBX 4's.
_END, _CIPHER, _COMPRESSION, _MASTER_SEED = 0, 2, 3, 4
_TRANSFORM_SEED, _TRANSFORM_ROUNDS, _IV = 5, 6, 7
_STREAM_KEY, _START_BYTES, _STREAM_ID, _KDF = 8, 9, 10, 11
# Inner header fields, KDBX 4 alone.
_INNER_STREAM_ID, _INNER_STREAM_KEY, _INNER_BINARY = 1, 2, 3

_HEADER_MAC_INDEX = 0xFFFFFFFFFFFFFFFF

_STANDARD_FIELDS = ("Title", "UserName", "Password", "URL", "Notes")
#: Fields `custom_properties` leaves out and `set_custom_property` refuses.
RESERVED_FIELDS = frozenset((*_STANDARD_FIELDS, "otp"))

#: What XML 1.0 cannot hold.
_NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class CredentialsError(Exception):
    """The password or key file is not this file's."""


class HeaderChecksumError(Exception):
    """The header is not the one the file was written with."""


class PayloadChecksumError(Exception):
    """The content is not what the file was written with."""


class FormatError(Exception):
    """The bytes are not a KDBX file this module reads."""


class NotKdbxError(FormatError):
    """The bytes do not start as a KDBX file."""


class TwofishError(FormatError):
    """The file is encrypted with Twofish."""


# --- bytes --------------------------------------------------------------------


class _Reader:
    """Exact reads from `data`: a length past the end, or below zero, is refused."""

    def __init__(self, data: bytes):
        self.data = data
        self.position = 0

    def take(self, count: int) -> bytes:
        end = self.position + count
        if count < 0 or end > len(self.data):
            raise FormatError("truncated")
        taken = self.data[self.position:end]
        self.position = end
        return taken

    def number(self, layout: str) -> int:
        return struct.unpack(layout, self.take(struct.calcsize(layout)))[0]

    def rest(self) -> bytes:
        return self.take(len(self.data) - self.position)


def _sha256(*parts: bytes) -> bytes:
    return hashlib.sha256(b"".join(parts)).digest()


def _base64_or_none(text: str | None) -> bytes | None:
    try:
        return _base64(text)
    except FormatError:
        return None


def _base64(text: str | None) -> bytes:
    """Whitespace allowed, as XML writers break lines; anything else is refused
    rather than skipped."""
    try:
        return base64.b64decode("".join((text or "").split()), validate=True)
    except (binascii.Error, ValueError):
        raise FormatError("base64") from None


def _unpack(layout: str, raw: bytes) -> Any:
    if len(raw) != struct.calcsize(layout):
        raise FormatError("field size")
    return struct.unpack(layout, raw)[0]


def _required(fields: dict[int, bytes], ident: int) -> bytes:
    if ident not in fields:
        raise FormatError("missing header field")
    return fields[ident]


def _gunzip(data: bytes) -> bytes:
    engine = zlib.decompressobj(wbits=31)
    try:
        plain = engine.decompress(data, MAX_PLAIN_BYTES)
    except zlib.error:
        raise FormatError("compressed data") from None
    if not engine.eof:
        if engine.unconsumed_tail or len(plain) >= MAX_PLAIN_BYTES:
            # The same answer the worker's memory cap would give.
            raise MemoryError("decompressed data")
        raise FormatError("compressed data")
    return plain


def _compressed(fields: dict[int, bytes]) -> bool:
    flag = _unpack("<I", _required(fields, _COMPRESSION))
    if flag not in (0, 1):
        raise FormatError("compression")
    return flag == 1


# --- keys ---------------------------------------------------------------------


def _xml_key(data: bytes) -> bytes | None:
    """The key in a KeePass XML key file, or None for any other file."""
    try:
        # No `huge_tree`: libxml2's own limits hold for what may be any file.
        root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True))
    except (etree.LxmlError, ValueError):
        return None
    node = root.find("Key/Data")
    version = (root.findtext("Meta/Version") or "").strip()
    if root.tag != "KeyFile" or node is None:
        return None
    text = "".join((node.text or "").split())
    if not text:
        return None
    if version.startswith("1."):
        return _base64(text)
    if version != "2.0":
        return None
    try:
        key = bytes.fromhex(text)
    except ValueError:
        raise FormatError("key file") from None
    checksum = node.get("Hash")
    if checksum is not None and _sha256(key)[:4].hex() != checksum.strip().lower():
        raise FormatError("key file checksum")
    return key


def _keyfile_key(data: bytes) -> bytes:
    key = _xml_key(data)
    if key is not None:
        return key
    if len(data) == 32:
        return data
    if re.fullmatch(rb"[0-9a-fA-F]{64}", data):
        return bytes.fromhex(data.decode("ascii"))
    return _sha256(data)


def _composite_key(password: str | None, keyfile: bytes | None) -> bytes:
    """An empty password is a component of the key, and no password is not."""
    parts = []
    if password is not None:
        parts.append(_sha256(password.encode("utf-8")))
    if keyfile is not None:
        parts.append(_keyfile_key(keyfile))
    return _sha256(*parts)


def _aes_kdf(key: bytes, seed: bytes, rounds: int) -> bytes:
    """`rounds` of AES-ECB over each half. Encrypting one block over and over
    is CBC over zero blocks with that block as the IV, which stays in C."""
    if len(seed) != 32:
        raise FormatError("key derivation")
    zeros = bytes(16 * 65536)
    halves = []
    for block in (key[:16], key[16:]):
        left = rounds
        while left:
            step = min(left, 65536)
            encrypted = AES.new(seed, AES.MODE_CBC, iv=block).encrypt(zeros[:16 * step])
            block = encrypted[-16:]
            left -= step
        halves.append(block)
    return _sha256(*halves)


def _kdf_number(kdf: dict[str, Any], name: str) -> int:
    value = kdf.get(name)
    if type(value) is not int or value < 0:
        raise FormatError("key derivation")
    return value


def _kdf_bytes(kdf: dict[str, Any], name: str) -> bytes:
    value = kdf.get(name)
    if not isinstance(value, bytes):
        raise FormatError("key derivation")
    return value


def _derive(key: bytes, kdf: dict[str, Any]) -> bytes:
    """The transformed key. `HashingError` and `MemoryError` leave as they are:
    they say the file's cost is past what this process may spend."""
    ident = _kdf_bytes(kdf, "$UUID")
    if ident in AES_KDFS:
        return _aes_kdf(key, _kdf_bytes(kdf, "S"), _kdf_number(kdf, "R"))
    if ident not in (ARGON2D, ARGON2ID):
        raise FormatError("key derivation")
    salt, version = _kdf_bytes(kdf, "S"), _kdf_number(kdf, "V")
    iterations, parallelism = _kdf_number(kdf, "I"), _kdf_number(kdf, "P")
    memory_kib = _kdf_number(kdf, "M") // 1024
    # Argon2's own numbers are 32 bits wide.
    if memory_kib > 0xFFFFFFFF:
        raise MemoryError("key derivation")
    if max(iterations, parallelism, version) > 0xFFFFFFFF:
        raise FormatError("key derivation")
    return argon2.low_level.hash_secret_raw(
        secret=key, salt=salt, time_cost=iterations, memory_cost=memory_kib,
        parallelism=parallelism, hash_len=32, version=version,
        type=argon2.low_level.Type.D if ident == ARGON2D else argon2.low_level.Type.ID,
    )


# --- KDBX 4's variant dictionary ----------------------------------------------

_VARIANT_NUMBERS = {0x04: "<I", 0x05: "<Q", 0x08: "<?", 0x0C: "<i", 0x0D: "<q"}
_VARIANT_STRING, _VARIANT_BYTES = 0x18, 0x42


def _read_variants(data: bytes) -> dict[str, Any]:
    reader = _Reader(data)
    if reader.number("<H") >> 8 != 1:
        raise FormatError("variant dictionary")
    values: dict[str, Any] = {}
    while kind := reader.number("<B"):
        try:
            name = reader.take(reader.number("<i")).decode("utf-8")
            raw = reader.take(reader.number("<i"))
            if kind in _VARIANT_NUMBERS:
                values[name] = _unpack(_VARIANT_NUMBERS[kind], raw)
            else:
                values[name] = raw.decode("utf-8") if kind == _VARIANT_STRING else raw
        except UnicodeDecodeError:
            raise FormatError("variant dictionary") from None
    return values


def _write_variants(items: list[tuple[int, str, Any]]) -> bytes:
    out = [struct.pack("<H", 0x0100)]
    for kind, name, value in items:
        raw = struct.pack(_VARIANT_NUMBERS[kind], value) if kind in _VARIANT_NUMBERS else value
        encoded = name.encode("utf-8")
        out += [bytes([kind]), struct.pack("<i", len(encoded)), encoded, struct.pack("<i", len(raw)), raw]
    out.append(b"\x00")
    return b"".join(out)


# --- the outer and inner ciphers ----------------------------------------------


def _decrypt(cipher: bytes, key: bytes, iv: bytes, data: bytes) -> bytes:
    """The plain payload, with AES's padding still on it."""
    if cipher == CHACHA20_CIPHER:
        if len(iv) != 12:
            raise FormatError("iv")
        return ChaCha20.new(key=key, nonce=iv).decrypt(data)
    if cipher != AES_CIPHER:
        raise FormatError("cipher")
    if len(iv) != 16:
        raise FormatError("iv")
    if not data or len(data) % 16:
        raise FormatError("truncated")
    return AES.new(key, AES.MODE_CBC, iv=iv).decrypt(data)


def _unpadded(cipher: bytes, plain: bytes) -> bytes:
    if cipher != AES_CIPHER:
        return plain
    count = plain[-1]
    if not 1 <= count <= 16 or plain[-count:] != bytes([count]) * count:
        raise FormatError("padding")
    return plain[:-count]


def _inner_stream(ident: int, key: bytes) -> Any:
    """The cipher over protected values, or None in a file that has none."""
    if ident == NO_STREAM:
        return None
    if ident == SALSA20_STREAM:
        return Salsa20.new(key=_sha256(key), nonce=_SALSA20_NONCE)
    if ident == CHACHA20_STREAM:
        material = hashlib.sha512(key).digest()
        return ChaCha20.new(key=material[:32], nonce=material[32:44])
    raise FormatError("inner stream")


# --- KDBX 4's authenticated blocks --------------------------------------------


def _mac(base: bytes, index: int, message: bytes) -> bytes:
    key = hashlib.sha512(struct.pack("<Q", index) + base).digest()
    return hmac.digest(key, message, "sha256")


def _block_mac(base: bytes, index: int, block: bytes) -> bytes:
    return _mac(base, index, struct.pack("<Qi", index, len(block)) + block)


def _read_mac_blocks(reader: _Reader, base: bytes) -> bytes:
    blocks: list[bytes] = []
    while True:
        tag = reader.take(32)
        block = reader.take(reader.number("<i"))
        if not hmac.compare_digest(tag, _block_mac(base, len(blocks), block)):
            raise PayloadChecksumError
        if not block:
            return b"".join(blocks)
        blocks.append(block)


def _write_mac_blocks(payload: bytes, base: bytes) -> bytes:
    blocks = [payload[at:at + _BLOCK_BYTES] for at in range(0, len(payload), _BLOCK_BYTES)]
    out = []
    for index, block in enumerate([*blocks, b""]):
        out += [_block_mac(base, index, block), struct.pack("<i", len(block)), block]
    return b"".join(out)


def _read_hash_blocks(reader: _Reader) -> bytes:
    """KDBX 3's blocks: a number, the block's SHA-256, its size, its bytes. The
    last one is empty with an empty hash."""
    blocks: list[bytes] = []
    while True:
        index = reader.number("<I")
        checksum = reader.take(32)
        block = reader.take(reader.number("<i"))
        expected = _sha256(block) if block else bytes(32)
        if index != len(blocks) or checksum != expected:
            raise PayloadChecksumError
        if not block:
            return b"".join(blocks)
        blocks.append(block)


# --- what a file holds --------------------------------------------------------


def _xml_text(value: str) -> str:
    """`value`, or a refusal of what XML cannot hold in the open."""
    if _NOT_XML.search(value):
        raise ValueError("a KeePass file cannot hold control characters")
    return value


@dataclasses.dataclass
class Field:
    #: None for an empty field in a file.
    value: str | None
    protected: bool = False


class Attachment:
    """A file on an entry. `data` is decompressed when it is read, so an
    attachment nobody asks for costs nothing and cannot fail a read."""

    def __init__(self, filename: str, stored: bytes | None, *, compressed: bool = False):
        self.filename = filename
        self._stored = stored
        self._compressed = compressed

    @property
    def data(self) -> bytes:
        if self._stored is None:
            raise FormatError("attachment")
        return _gunzip(self._stored) if self._compressed else self._stored


def _standard_field(key: str, *, protected: bool = False) -> property:
    """An `Entry` attribute over one field. An empty one reads as None."""
    def read(entry: Entry) -> str | None:
        return entry._get(key)

    def write(entry: Entry, value: str) -> None:
        entry._set(key, value, protected)

    return property(read, write)


@dataclasses.dataclass
class Entry:
    uuid: bytes | None
    fields: dict[str, Field] = dataclasses.field(default_factory=dict)
    tags: list[str] = dataclasses.field(default_factory=list)
    attachments: list[Attachment] = dataclasses.field(default_factory=list)
    history: list[Entry] = dataclasses.field(default_factory=list)

    def _get(self, key: str) -> str | None:
        field = self.fields.get(key)
        return (field.value or None) if field is not None else None

    def _set(self, key: str, value: str, protected: bool) -> None:
        # A protected value is written encrypted, so any text fits.
        self.fields[_xml_text(key)] = Field(value if protected else _xml_text(value), protected)

    title = _standard_field("Title")
    username = _standard_field("UserName")
    password = _standard_field("Password", protected=True)
    url = _standard_field("URL")
    notes = _standard_field("Notes")
    otp = _standard_field("otp", protected=True)

    @property
    def has_otp_field(self) -> bool:
        """Whether the file has an `otp` field at all, blank or not."""
        return "otp" in self.fields

    @property
    def custom_properties(self) -> dict[str, str | None]:
        return {key: field.value for key, field in self.fields.items() if key not in RESERVED_FIELDS}

    def is_custom_property_protected(self, key: str) -> bool:
        return self.fields[key].protected

    def set_custom_property(self, key: str, value: str, protect: bool = False) -> None:
        if key in RESERVED_FIELDS:
            raise ValueError("a custom property cannot take a standard field's name")
        self._set(key, value, protect)

    def delete_custom_property(self, key: str) -> None:
        del self.fields[key]

    def add_attachment(self, filename: str, data: bytes) -> None:
        self.attachments.append(Attachment(_xml_text(filename), data))


@dataclasses.dataclass
class Group:
    uuid: bytes | None
    name: str | None
    entries: list[Entry] = dataclasses.field(default_factory=list)
    subgroups: list[Group] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Database:
    root_group: Group
    recyclebin_group: Group | None = None
    #: The derived key's input and its cost, for `save`.
    composite_key: bytes = dataclasses.field(default=b"", repr=False)
    kdf: dict[str, Any] = dataclasses.field(default_factory=dict, repr=False)

    @property
    def entries(self) -> Iterator[Entry]:
        """Every entry in every group, the recycle bin's included."""
        for group in _walk_groups(self.root_group):
            yield from group.entries

    def add_group(self, parent: Group, name: str) -> Group:
        group = Group(uuid.uuid4().bytes, _xml_text(name))
        parent.subgroups.append(group)
        return group

    def add_entry(self, parent: Group, title: str, username: str, password: str) -> Entry:
        entry = Entry(uuid.uuid4().bytes)
        entry.title, entry.username, entry.password = title, username, password
        parent.entries.append(entry)
        return entry

    def save(self) -> bytes:
        """This database as a KDBX 4.0 file: ChaCha20, `kdf`, gzip."""
        return _write(self)


def _walk_groups(root: Group) -> Iterator[Group]:
    waiting = [root]
    while waiting:
        group = waiting.pop()
        yield group
        waiting.extend(reversed(group.subgroups))


# --- reading ------------------------------------------------------------------


def _refuse_doctype(data: bytes) -> None:
    """No KeePass file has a document type, and one can define entities that
    grow without end, so it is refused before libxml2 sees it."""
    class Done(Exception):
        pass

    def on_doctype(*_args: object) -> None:
        raise FormatError("document type")

    def on_element(*_args: object) -> None:
        raise Done

    parser = expat.ParserCreate("utf-8")
    parser.StartDoctypeDeclHandler = on_doctype
    parser.StartElementHandler = on_element
    try:
        parser.Parse(data, True)
    except Done:
        return
    except expat.ExpatError:
        raise FormatError("xml") from None


def _parse_xml(data: bytes) -> Any:
    _refuse_doctype(data)
    # `huge_tree`, because an attachment is one text node in KDBX 3.
    parser = etree.XMLParser(
        encoding="utf-8", resolve_entities=False, no_network=True, load_dtd=False,
        huge_tree=True, remove_comments=True, remove_pis=True,
    )
    try:
        return etree.fromstring(data, parser)
    except etree.LxmlError:
        raise FormatError("xml") from None


def _is_true(node: Any, attribute: str) -> bool:
    return (node.get(attribute) or "").strip().lower() == "true"


def _decrypt_protected(tree: Any, stream: Any) -> dict[Any, bytes]:
    """The plain bytes of every protected element. One stream runs through all
    of them in document order, so none may be skipped: a KDBX 3 attachment in
    `Meta` and an entry's history take their share like a password does."""
    protected = [node for node in tree.iter() if _is_true(node, "Protected")]
    if protected and stream is None:
        raise FormatError("inner stream")
    return {node: stream.decrypt(_base64(node.text)) for node in protected}


def _element_text(node: Any, plain: dict[Any, bytes]) -> str:
    if node not in plain:
        return node.text or ""
    try:
        return plain[node].decode("utf-8")
    except UnicodeDecodeError:
        raise FormatError("protected value") from None


def _read_entry(element: Any, binaries: dict[str, Attachment], plain: dict[Any, bytes]) -> Entry:
    entry = Entry(_base64_or_none(element.findtext("UUID")))
    for node in element.iterfind("String"):
        value = node.find("Value")
        field = Field(None)
        if value is not None:
            field = Field(_element_text(value, plain) or None, _is_true(value, "Protected"))
        # The first of two fields with one name counts.
        entry.fields.setdefault(node.findtext("Key") or "", field)
    tags = element.findtext("Tags")
    entry.tags = tags.replace(",", ";").split(";") if tags else []
    for node in element.iterfind("Binary"):
        value = node.find("Value")
        ref = value.get("Ref") if value is not None else None
        binary = binaries.get(ref) if ref is not None else None
        stored, compressed = (binary._stored, binary._compressed) if binary is not None else (None, False)
        entry.attachments.append(Attachment(node.findtext("Key") or "", stored, compressed=compressed))
    return entry


def _read_group(element: Any, binaries: dict[str, Attachment], plain: dict[Any, bytes]) -> Group:
    """The group and everything below it. A loop, not a recursion: the file
    chooses the depth."""
    root = Group(None, None)
    waiting = [(element, root)]
    while waiting:
        node, group = waiting.pop()
        group.uuid = _base64_or_none(node.findtext("UUID"))
        group.name = node.findtext("Name") or None
        for item in node.iterfind("Entry"):
            entry = _read_entry(item, binaries, plain)
            entry.history = [_read_entry(old, binaries, plain) for old in item.iterfind("History/Entry")]
            group.entries.append(entry)
        for item in node.iterfind("Group"):
            subgroup = Group(None, None)
            group.subgroups.append(subgroup)
            waiting.append((item, subgroup))
    return root


def _read_meta_binaries(tree: Any, plain: dict[Any, bytes]) -> dict[str, Attachment]:
    """KDBX 3's attachments. A protected one is never compressed, whatever its
    attribute says."""
    binaries = {}
    for node in tree.iterfind("Meta/Binaries/Binary"):
        if node in plain:
            binary = Attachment("", plain[node])
        else:
            binary = Attachment("", _base64_or_none(node.text), compressed=_is_true(node, "Compressed"))
        binaries[node.get("ID")] = binary
    return binaries


def _build(tree: Any, binaries: dict[str, Attachment], plain: dict[Any, bytes]) -> Database:
    root = tree.find("Root/Group")
    if root is None:
        raise FormatError("no root group")
    database = Database(_read_group(root, binaries, plain))
    ident = _base64_or_none(tree.findtext("Meta/RecycleBinUUID"))
    if ident:
        database.recyclebin_group = next(
            (group for group in _walk_groups(database.root_group) if group.uuid == ident), None,
        )
    return database


def _read_fields(reader: _Reader, size: str) -> dict[int, bytes]:
    fields: dict[int, bytes] = {}
    while True:
        ident = reader.number("<B")
        fields[ident] = reader.take(reader.number(size))
        if ident == _END:
            return fields


def _load_4(reader: _Reader, fields: dict[int, bytes], key: bytes) -> Database:
    header = reader.data[:reader.position]
    if reader.take(32) != _sha256(header):
        raise HeaderChecksumError
    header_mac = reader.take(32)
    seed = _required(fields, _MASTER_SEED)
    transformed = _derive(key, _read_variants(_required(fields, _KDF)))
    base = hashlib.sha512(seed + transformed + b"\x01").digest()
    if not hmac.compare_digest(header_mac, _mac(base, _HEADER_MAC_INDEX, header)):
        raise CredentialsError
    payload = _read_mac_blocks(reader, base)
    cipher = _required(fields, _CIPHER)
    plain = _unpadded(cipher, _decrypt(cipher, _sha256(seed, transformed), _required(fields, _IV), payload))
    inner = _Reader(_gunzip(plain) if _compressed(fields) else plain)
    stream_id: int | None = None
    stream_key: bytes | None = None
    binaries: dict[str, Attachment] = {}
    while ident := _read_inner_field(inner):
        kind, value = ident
        if kind == _INNER_STREAM_ID:
            stream_id = _unpack("<I", value)
        elif kind == _INNER_STREAM_KEY:
            stream_key = value
        elif kind == _INNER_BINARY:
            # The first byte is flags, and entries name a binary by its position.
            binaries[str(len(binaries))] = Attachment("", value[1:])
    if stream_id is None or stream_key is None:
        raise FormatError("missing header field")
    tree = _parse_xml(inner.rest())
    return _build(tree, binaries, _decrypt_protected(tree, _inner_stream(stream_id, stream_key)))


def _read_inner_field(reader: _Reader) -> tuple[int, bytes] | None:
    ident = reader.number("<B")
    value = reader.take(reader.number("<i"))
    return None if ident == _END else (ident, value)


def _load_3(reader: _Reader, fields: dict[int, bytes], key: bytes) -> Database:
    seed = _required(fields, _MASTER_SEED)
    start = _required(fields, _START_BYTES)
    rounds = _unpack("<Q", _required(fields, _TRANSFORM_ROUNDS))
    stream = _inner_stream(_unpack("<I", _required(fields, _STREAM_ID)), _required(fields, _STREAM_KEY))
    transformed = _aes_kdf(key, _required(fields, _TRANSFORM_SEED), rounds)
    plain = _decrypt(
        _required(fields, _CIPHER), _sha256(seed, transformed), _required(fields, _IV), reader.rest(),
    )
    # KDBX 3 has no MAC: that the payload starts as the header says is the only
    # sign that the key is right. The padding is not looked at, because the blocks
    # say where they end.
    if len(start) != 32 or not hmac.compare_digest(plain[:32], start):
        raise CredentialsError
    content = _read_hash_blocks(_Reader(plain[32:]))
    # `Meta/HeaderHash` is not compared: some programs change a file and leave
    # the old one in it, and such a file is whole.
    tree = _parse_xml(_gunzip(content) if _compressed(fields) else content)
    plain_values = _decrypt_protected(tree, stream)
    return _build(tree, _read_meta_binaries(tree, plain_values), plain_values)


def load(data: bytes, *, password: str | None, keyfile: bytes | None) -> Database:
    """The file `data`, opened. Raises the errors above, `MemoryError`, or
    argon2's `HashingError` for a derivation past this process's memory."""
    reader = _Reader(data)
    if data[:len(SIGNATURE)] != SIGNATURE:
        raise NotKdbxError("signature")
    reader.take(len(SIGNATURE))
    _minor, major = reader.number("<H"), reader.number("<H")
    if major not in (3, 4):
        raise FormatError("version")
    fields = _read_fields(reader, "<i" if major == 4 else "<H")
    if fields.get(_CIPHER) == TWOFISH_CIPHER:
        raise TwofishError("cipher")
    key = _composite_key(password, keyfile)
    return _load_4(reader, fields, key) if major == 4 else _load_3(reader, fields, key)


# --- writing ------------------------------------------------------------------


def create(*, password: str | None, keyfile: bytes | None, memory_kib: int, iterations: int,
           parallelism: int) -> Database:
    """An empty database whose file will cost Argon2id at these settings."""
    return Database(
        Group(uuid.uuid4().bytes, "Root"),
        composite_key=_composite_key(password, keyfile),
        kdf={"$UUID": ARGON2ID, "V": 0x13, "I": iterations, "M": memory_kib * 1024, "P": parallelism},
    )


def _header_field(ident: int, value: bytes) -> bytes:
    return bytes([ident]) + struct.pack("<i", len(value)) + value


def _now() -> str:
    """Seconds since the year 1, as KDBX 4 writes a time."""
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime(1, 1, 1, tzinfo=datetime.timezone.utc)
    return base64.b64encode(struct.pack("<q", int(since.total_seconds()))).decode("ascii")


def _child(parent: Any, tag: str, text: str = "") -> Any:
    node = etree.SubElement(parent, tag)
    node.text = text
    return node


def _write_times(parent: Any, now: str) -> None:
    times = _child(parent, "Times")
    for name in ("CreationTime", "LastModificationTime", "LastAccessTime", "ExpiryTime"):
        _child(times, name, now)
    _child(times, "Expires", "False")
    _child(times, "UsageCount", "0")
    _child(times, "LocationChanged", now)


def _write_entry(parent: Any, entry: Entry, stream: Any, binaries: list[bytes], now: str) -> None:
    element = _child(parent, "Entry")
    _child(element, "UUID", base64.b64encode(entry.uuid or uuid.uuid4().bytes).decode("ascii"))
    if entry.tags:
        _child(element, "Tags", _xml_text(";".join(entry.tags)))
    _write_times(element, now)
    for key, field in entry.fields.items():
        node = _child(element, "String")
        _child(node, "Key", key)
        value = field.value or ""
        if field.protected:
            encrypted = stream.encrypt(value.encode("utf-8"))
            _child(node, "Value", base64.b64encode(encrypted).decode("ascii")).set("Protected", "True")
        else:
            _child(node, "Value", value)
    for attachment in entry.attachments:
        data = attachment.data
        if data not in binaries:
            binaries.append(data)
        node = _child(element, "Binary")
        _child(node, "Key", attachment.filename)
        _child(node, "Value").set("Ref", str(binaries.index(data)))


def _write_group(parent: Any, group: Group, stream: Any, binaries: list[bytes], now: str) -> None:
    element = _child(parent, "Group")
    _child(element, "UUID", base64.b64encode(group.uuid or uuid.uuid4().bytes).decode("ascii"))
    _child(element, "Name", group.name or "")
    _write_times(element, now)
    _child(element, "IsExpanded", "True")
    # In document order, which is the order the inner stream runs in.
    for entry in group.entries:
        _write_entry(element, entry, stream, binaries, now)
    for subgroup in group.subgroups:
        _write_group(element, subgroup, stream, binaries, now)


def _write_xml(database: Database, stream: Any) -> tuple[bytes, list[bytes]]:
    now = _now()
    tree = etree.Element("KeePassFile")
    meta = _child(tree, "Meta")
    _child(meta, "Generator", "Istota")
    _child(meta, "DatabaseName", "Istota")
    protection = _child(meta, "MemoryProtection")
    for name in _STANDARD_FIELDS:
        _child(protection, f"Protect{name}", str(name == "Password"))
    _child(meta, "RecycleBinEnabled", "True")
    _child(meta, "RecycleBinUUID", base64.b64encode(bytes(16)).decode("ascii"))
    root = _child(tree, "Root")
    binaries: list[bytes] = []
    _write_group(root, database.root_group, stream, binaries, now)
    _child(root, "DeletedObjects")
    return etree.tostring(tree, xml_declaration=True, encoding="utf-8", standalone=True), binaries


def _write(database: Database) -> bytes:
    seed, iv, stream_key = os.urandom(32), os.urandom(12), os.urandom(64)
    kdf = {**database.kdf, "S": os.urandom(32)}
    header = b"".join((
        SIGNATURE, struct.pack("<HH", 0, 4),
        _header_field(_CIPHER, CHACHA20_CIPHER),
        _header_field(_COMPRESSION, struct.pack("<I", 1)),
        _header_field(_MASTER_SEED, seed),
        _header_field(_IV, iv),
        _header_field(_KDF, _write_variants([
            (_VARIANT_BYTES, "$UUID", kdf["$UUID"]), (_VARIANT_BYTES, "S", kdf["S"]),
            (0x04, "V", kdf["V"]), (0x05, "I", kdf["I"]), (0x05, "M", kdf["M"]), (0x04, "P", kdf["P"]),
        ])),
        _header_field(_END, b"\r\n\r\n"),
    ))
    xml, binaries = _write_xml(database, _inner_stream(CHACHA20_STREAM, stream_key))
    inner = b"".join((
        _header_field(_INNER_STREAM_ID, struct.pack("<I", CHACHA20_STREAM)),
        _header_field(_INNER_STREAM_KEY, stream_key),
        *(_header_field(_INNER_BINARY, b"\x01" + data) for data in binaries),
        _header_field(_END, b""),
    ))
    transformed = _derive(database.composite_key, kdf)
    base = hashlib.sha512(seed + transformed + b"\x01").digest()
    payload = ChaCha20.new(key=_sha256(seed, transformed), nonce=iv).encrypt(gzip.compress(inner + xml))
    return b"".join((
        header, _sha256(header), _mac(base, _HEADER_MAC_INDEX, header), _write_mac_blocks(payload, base),
    ))
