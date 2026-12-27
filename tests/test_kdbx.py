"""`credentials/kdbx.py` against pykeepass, in both directions.

The two share no code, so a file one writes and the other reads the same way is
evidence about the format rather than about either. `tests/support/kdbx_file.py`
builds the variants pykeepass does not write. Where pykeepass has no answer (a
KDBX 3 file with a protected attachment, KeePassXC's name for AES-KDF) the
expected value is written out here.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import logging
import random
import shutil
import struct
import subprocess
import sys

import pytest

from istota.credentials import kdbx
from tests.support import kdbx_file as files
from tests.support.kdbx import create_database
from tests.support.kdbx_file import CHACHA20, PASSWORD, SALSA20, Protector, document, entry, group, string

OTP = "otpauth://totp/x?secret=JBSWY3DPEHPK3PXP"
KEY = bytes(range(200, 232))
CHEAP = {"memory_kib": 64, "iterations": 1, "parallelism": 1}


# --- one shape for what either library read -----------------------------------


def _attachments(item) -> list:
    found = []
    for attachment in item.attachments:
        try:
            found.append((attachment.filename, attachment.data))
        except Exception:
            found.append((attachment.filename, "unreadable"))
    return found


def _entry_view(item, *, history: bool = True) -> dict:
    identifier = item.uuid
    view = {
        "uuid": getattr(identifier, "bytes", identifier),
        "title": item.title, "username": item.username, "password": item.password,
        "url": item.url, "notes": item.notes, "otp": item.otp, "tags": list(item.tags or []),
        "custom": {key: (value, item.is_custom_property_protected(key))
                   for key, value in item.custom_properties.items()},
    }
    if history:
        view["attachments"] = _attachments(item)
        view["history"] = [_entry_view(old, history=False) for old in item.history]
    return view


def _group_view(item) -> dict:
    return {
        "name": item.name, "uuid": getattr(item.uuid, "bytes", item.uuid),
        "entries": [_entry_view(child) for child in item.entries],
        "groups": [_group_view(child) for child in item.subgroups],
    }


def _view(database) -> dict:
    recycled = database.recyclebin_group
    return {"root": _group_view(database.root_group), "recycled": recycled.name if recycled else None,
            "entries": len(list(database.entries))}


def ours(data: bytes, password: str | None = PASSWORD, keyfile: bytes | None = None) -> dict:
    return _view(kdbx.load(data, password=password, keyfile=keyfile))


def theirs(data: bytes, password: str | None = PASSWORD, keyfile: bytes | None = None) -> dict:
    from pykeepass import PyKeePass

    # pykeepass logs what it could not read.
    logging.getLogger("pykeepass").setLevel(logging.CRITICAL)
    return _view(PyKeePass(io.BytesIO(data), password=password,
                           keyfile=io.BytesIO(keyfile) if keyfile is not None else None))


def _load(data: bytes):
    return kdbx.load(data, password=PASSWORD, keyfile=None)


def _only(data: bytes):
    [found] = _load(data).entries
    return found


# --- documents ----------------------------------------------------------------


def _everything(protect: Protector, *, extra: str = "", meta: str = "") -> str:
    """Two groups and every kind of field, protected and not."""
    return document(
        entry(
            string("Title", "portal") + string("UserName", "alice") + string("Password", "zażółć 🎹", protect)
            + string("URL", "https://portal.example/?a=1&amp;b=2") + string("Notes", "one\r\ntwo")
            + string("Plain", " spaced ") + string("Secret", "s", protect)
            + string("Empty", "") + string("EmptySecret", "", protect) + string("otp", OTP, protect)
            + "<Tags>a;b, c</Tags>" + extra)
        + group("Sub", entry(string("Title", "deep") + string("Password", "second", protect), uuid=2)
                + group("Deeper", entry(string("Title", "deepest"), uuid=3), uuid=102), uuid=101),
        meta=meta)


def _references(*refs: int) -> str:
    return "".join(f'<Binary><Key>file{at}</Key><Value Ref="{ref}"/></Binary>' for at, ref in enumerate(refs))


def _assert_everything(view: dict) -> None:
    [portal] = view["root"]["entries"]
    assert portal["password"] == "zażółć 🎹"
    assert (portal["title"], portal["username"], portal["otp"]) == ("portal", "alice", OTP)
    assert portal["url"] == "https://portal.example/?a=1&b=2"
    assert portal["notes"] == "one\ntwo"
    assert portal["tags"] == ["a", "b", " c"]
    assert portal["custom"] == {"Plain": (" spaced ", False), "Secret": ("s", True),
                                "Empty": (None, False), "EmptySecret": (None, True)}
    [sub] = view["root"]["groups"]
    assert (sub["name"], sub["entries"][0]["password"]) == ("Sub", "second")
    assert sub["groups"][0]["entries"][0]["title"] == "deepest"


# --- reading ------------------------------------------------------------------


class TestTheVariantsAFileCanBe:
    @pytest.mark.parametrize("minor", [0, 1])
    @pytest.mark.parametrize("stream", [SALSA20, CHACHA20])
    @pytest.mark.parametrize("compress", [True, False])
    @pytest.mark.parametrize("kdf", ["aes", "argon2d", "argon2id"])
    @pytest.mark.parametrize("cipher", ["aes", "chacha20"])
    def test_kdbx_4(self, cipher, kdf, compress, stream, minor):
        data = files.kdbx4(_everything(Protector(stream)), cipher=cipher, kdf=kdf, compress=compress,
                           stream=stream, minor=minor)
        read = ours(data)
        _assert_everything(read)
        assert read == theirs(data)

    @pytest.mark.parametrize("minor", [0, 1])
    @pytest.mark.parametrize("stream", [SALSA20, CHACHA20])
    @pytest.mark.parametrize("compress", [True, False])
    @pytest.mark.parametrize("cipher", ["aes", "chacha20"])
    def test_kdbx_3(self, cipher, compress, stream, minor):
        data = files.kdbx3(_everything(Protector(stream)), cipher=cipher, compress=compress, stream=stream,
                           minor=minor)
        read = ours(data)
        _assert_everything(read)
        assert read == theirs(data)

    @pytest.mark.parametrize("cipher", ["aes", "chacha20"])
    def test_keepassxcs_name_for_aes_kdf(self, cipher):
        """pykeepass does not know the identifier."""
        _assert_everything(ours(files.kdbx4(_everything(Protector()), cipher=cipher, kdf="aes-keepassxc")))

    def test_the_older_argon2_version(self):
        data = files.kdbx4(_everything(Protector()), argon2_version=0x10)
        assert ours(data) == theirs(data)
        _assert_everything(ours(data))

    @pytest.mark.parametrize("data", [
        lambda: files.kdbx4(_everything(Protector()), block=100),
        lambda: files.kdbx3(_everything(Protector(SALSA20)), block=100),
    ])
    def test_many_blocks(self, data):
        assert ours(data()) == theirs(data())
        _assert_everything(ours(data()))

    def test_the_optional_header_fields(self):
        custom = files.variants(
            files.variant(0x18, "NAME", b"text"), files.variant(0x08, "b", b"\x01"),
            files.variant(0x0C, "i", b"\xff\xff\xff\xff"), files.variant(0x0D, "j", bytes(8)),
            files.variant(0x04, "u", bytes(4)))
        keys = files.kdf_variants("argon2id", extra=files.variant(0x42, "K", b"") + files.variant(0x42, "A", b""))
        data = files.kdbx4(_everything(Protector()), kdf_field=keys, extra_fields=((12, custom), (1, b"comment")))
        assert ours(data) == theirs(data)
        _assert_everything(ours(data))

    def test_a_file_with_no_inner_stream(self):
        xml = document(entry(string("Title", "t") + string("Password", "p")))
        for data in (files.kdbx4(xml, stream=0), files.kdbx3(xml, stream=0)):
            assert ours(data) == theirs(data)
            assert ours(data)["root"]["entries"][0]["password"] == "p"

    def test_a_protected_value_with_no_inner_stream_is_refused(self):
        """It has no reading, and its base64 is not the password."""
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx3(_everything(Protector(SALSA20)), stream=0))

    @pytest.mark.parametrize("make", [files.kdbx4, files.kdbx3])
    def test_twofish_is_named_before_the_key_is_derived(self, make, monkeypatch):
        data = make(_everything(Protector()), cipher="twofish")

        def never(*args, **kwargs):
            raise AssertionError("the key was derived")

        monkeypatch.setattr(kdbx, "_composite_key", never)
        with pytest.raises(kdbx.TwofishError):
            _load(data)


class TestWhatAnEntryHolds:
    def test_attachments_a_reference_used_twice(self):
        data = files.kdbx4(_everything(Protector(), extra=_references(0, 1, 0)), binaries=(b"one", b"\x00two"))
        assert ours(data) == theirs(data)
        assert ours(data)["root"]["entries"][0]["attachments"] == [
            ("file0", b"one"), ("file1", b"\x00two"), ("file2", b"one")]

    def test_kdbx_3_attachments_plain_and_compressed(self):
        packed = files.b64(gzip.compress(b"two"))
        data = files.kdbx3(_everything(
            Protector(SALSA20), extra=_references(0, 1, 0),
            meta=f'<Binaries><Binary ID="0">{files.b64(b"one")}</Binary>'
                 f'<Binary ID="1" Compressed="True">{packed}</Binary></Binaries>'))
        assert ours(data) == theirs(data)
        assert [content for _, content in ours(data)["root"]["entries"][0]["attachments"]] == [b"one", b"two", b"one"]

    def test_a_protected_kdbx_3_attachment_takes_its_share_of_the_stream(self):
        """KeePass writes one for "protect attachments". Skipping it would
        misread every password after it, which is what pykeepass does."""
        protect = Protector(SALSA20)
        meta = f'<Binaries><Binary ID="0" Protected="True" Compressed="True">{protect(b"bytes")}</Binary></Binaries>'
        read = ours(files.kdbx3(_everything(protect, extra=_references(0), meta=meta)))
        _assert_everything(read)
        assert read["root"]["entries"][0]["attachments"] == [("file0", b"bytes")]

    def test_an_unreadable_attachment_does_not_fail_the_file(self):
        """Only the entry's own fields matter to an import."""
        for extra in (_references(7), '<Binary><Key>f</Key><Value>AAAA</Value></Binary>', "<Binary/>"):
            found = _only(files.kdbx4(document(entry(string("Title", "t") + extra))))
            assert found.title == "t"
            with pytest.raises(kdbx.FormatError):
                found.attachments[0].data

    def test_history_and_the_recycle_bin(self):
        protect = Protector()
        data = files.kdbx4(document(
            entry(string("Title", "t") + string("Password", "new", protect) + "<History>"
                  + entry(string("Title", "t") + string("Password", "older", protect))
                  + entry(string("Title", "t") + string("Password", "old", protect)) + "</History>")
            + group("Recycle Bin", entry(string("Title", "gone") + string("Password", "x", protect), uuid=5), uuid=55),
            recycle_bin=55))
        read = ours(data)
        assert read == theirs(data)
        assert read["recycled"] == "Recycle Bin" and read["entries"] == 2
        assert [old["password"] for old in read["root"]["entries"][0]["history"]] == ["older", "old"]

    def test_the_stream_runs_in_document_order(self):
        """History ahead of the fields, and groups ahead of entries."""
        protect = Protector()
        data = files.kdbx4(document(
            group("A", entry(string("Title", "a") + string("Password", "first", protect), uuid=4))
            + entry("<History>" + entry(string("Password", "old", protect)) + "</History>"
                    + string("Title", "b") + string("Password", "last", protect))))
        read = ours(data)
        assert read == theirs(data)
        assert read["root"]["entries"][0]["password"] == "last"

    def test_the_first_of_two_fields_with_one_name_counts(self):
        data = files.kdbx4(document(entry(string("Title", "t") + string("K", "1") + string("K", "2"))))
        assert ours(data) == theirs(data)
        assert _only(data).custom_properties == {"K": "1"}

    def test_odd_but_readable(self):
        protect = Protector()
        wrapped = protect("password-long-enough")
        data = files.kdbx4(document(
            entry(string("Title", " t ") + string("Password", "   ") + string("N", "\n") + "<Tags>;x,;</Tags>")
            + entry("<String><Key>Title</Key></String>" + string("P", "x") + "<Tags/>", uuid=2)
            + entry(string("Title", "<![CDATA[a<b]]>")
                    + '<String><Key>Password</Key><Value Protected="True">'
                      f"\n  {wrapped[:8]}\n  {wrapped[8:]}\n</Value></String>", uuid=3)))
        read = ours(data)
        assert read == theirs(data)
        assert read["root"]["entries"][2]["password"] == "password-long-enough"

    def test_an_otp_field_that_is_there_and_empty(self):
        blank = _only(files.kdbx4(document(entry(string("Title", "t") + string("otp", "")))))
        absent = _only(files.kdbx4(document(entry(string("Title", "t")))))
        assert (blank.otp, blank.has_otp_field) == (None, True)
        assert (absent.otp, absent.has_otp_field) == (None, False)

    def test_a_group_nested_past_pythons_recursion_limit(self):
        depth = sys.getrecursionlimit() + 200
        nested = "<Group><UUID>AA==</UUID>" * depth + entry(string("Title", "t")) + "</Group>" * depth
        assert _only(files.kdbx4(document(nested))).title == "t"


# --- keys ---------------------------------------------------------------------


def _xml_key(version: str, data: str) -> bytes:
    return (f'<?xml version="1.0" encoding="utf-8"?>\n<KeyFile><Meta><Version>{version}</Version></Meta>'
            f"<Key>{data}</Key></KeyFile>").encode()


_HASH = hashlib.sha256(KEY).hexdigest()[:8]
_SPACED = "\n    " + " ".join(KEY.hex()[at:at + 8].upper() for at in range(0, 64, 8)) + "\n  "
_XML_2 = _xml_key("2.0", f'<Data Hash="{_HASH.upper()}">{_SPACED}</Data>')

#: Key files that stand for `KEY`.
KEY_FILES = {
    "raw": KEY,
    "hex": KEY.hex().encode(),
    "hex-upper": KEY.hex().upper().encode(),
    "xml-1.00": _xml_key("1.00", f"<Data>{files.b64(KEY)}</Data>"),
    "xml-1.0-spaced": _xml_key("1.0", f"<Data>\n  {files.b64(KEY)}\n </Data>"),
    "xml-2.0": _XML_2,
    "xml-2.0-lower-hash": _xml_key("2.0", f'<Data Hash="{_HASH}">{KEY.hex()}</Data>'),
    "xml-2.0-doctype": _XML_2.replace(b"?>\n", b"?>\n<!DOCTYPE KeyFile>\n", 1),
    "xml-2.0-bom": b"\xef\xbb\xbf" + _XML_2,
    "xml-1.0-utf-16": _xml_key("1.0", f"<Data>{files.b64(KEY)}</Data>").decode().replace(
        "utf-8", "utf-16").encode("utf-16"),
}
#: Key files that are just bytes, and count as their SHA-256.
OTHER_FILES = {
    "text": b"some words\n",
    "empty": b"",
    "hex-newline": KEY.hex().encode() + b"\n",
    "spaced-64-bytes": b"00 11 22 33 44 55 66 77 " * 2 + b"00 11 22 33 44 5",
    "64-letters": b"g" * 64,
    "image": b'<?xml version="1.0"?><!DOCTYPE svg><svg xmlns="http://www.w3.org/2000/svg"/>',
    "no-data": b"<KeyFile><Meta><Version>1.0</Version></Meta><Key/></KeyFile>",
    "cut-short": _XML_2[:-20],
}


class TestKeys:
    @pytest.mark.parametrize("name", KEY_FILES)
    def test_each_form_of_a_key_file(self, name):
        form = KEY_FILES[name]
        assert kdbx._keyfile_key(form) == KEY
        out = io.BytesIO()
        create_database(out, password=PASSWORD, keyfile=io.BytesIO(form))
        assert ours(out.getvalue(), PASSWORD, form) == theirs(out.getvalue(), PASSWORD, form)

    @pytest.mark.parametrize("name", OTHER_FILES)
    def test_any_other_file_is_a_key_too(self, name):
        form = OTHER_FILES[name]
        assert kdbx._keyfile_key(form) == hashlib.sha256(form).digest()
        out = io.BytesIO()
        create_database(out, password=PASSWORD, keyfile=io.BytesIO(form))
        assert ours(out.getvalue(), PASSWORD, form) == theirs(out.getvalue(), PASSWORD, form)

    @pytest.mark.parametrize("data", [
        '<Data Hash="00000000">' + KEY.hex() + "</Data>",
        '<Data Hash="' + _HASH + '">zz</Data>',
    ])
    def test_a_damaged_key_file_is_said_to_be_one(self, data):
        with pytest.raises(kdbx.FormatError):
            kdbx._keyfile_key(_xml_key("2.0", data))
        with pytest.raises(kdbx.FormatError):
            kdbx._keyfile_key(_xml_key("1.0", "<Data>!!!</Data>"))

    @pytest.mark.parametrize("password, keyfile", [
        (PASSWORD, None), (PASSWORD, KEY), (None, KEY), ("", None), ("", KEY), ("pass wörd 🎹", None),
    ])
    def test_a_password_a_key_file_or_both(self, password, keyfile):
        """Both ways round. An empty password is not the same as none."""
        made = kdbx.create(password=password, keyfile=keyfile, **CHEAP).save()
        assert theirs(made, password, keyfile) == ours(made, password, keyfile)
        out = io.BytesIO()
        create_database(out, password=password, keyfile=io.BytesIO(keyfile) if keyfile is not None else None)
        assert ours(out.getvalue(), password, keyfile) == theirs(out.getvalue(), password, keyfile)
        for wrong in ((password, b"another key"), ("another", keyfile), (None if password == "" else "", keyfile)):
            with pytest.raises(kdbx.CredentialsError):
                kdbx.load(made, password=wrong[0], keyfile=wrong[1])

    @pytest.mark.parametrize("make", [files.kdbx4, files.kdbx3])
    def test_a_wrong_password(self, make):
        data = make(_everything(Protector()))
        for password in ("wrong", "", None):
            with pytest.raises(kdbx.CredentialsError):
                kdbx.load(data, password=password, keyfile=None)


# --- damage -------------------------------------------------------------------

ERRORS = (kdbx.CredentialsError, kdbx.HeaderChecksumError, kdbx.PayloadChecksumError, kdbx.FormatError)


class TestDamage:
    def test_a_changed_byte_anywhere_in_kdbx_4_is_refused(self):
        data = files.kdbx4(_everything(Protector()))
        for at in range(len(data)):
            damaged = bytearray(data)
            damaged[at] ^= 1 << at % 8
            with pytest.raises(ERRORS):
                _load(bytes(damaged))

    def test_a_changed_byte_in_kdbx_3_is_refused_or_changes_nothing(self):
        """KDBX 3 has no MAC. What it does not cover is the version and the
        padding after the last block."""
        data = files.kdbx3(_everything(Protector(SALSA20)))
        rounds = data.index(b"\x06\x08\x00") + 3
        whole, opened = ours(data), 0
        for at in set(range(len(data))) - set(range(rounds, rounds + 8)):
            damaged = bytearray(data)
            damaged[at] ^= 1 << at % 8
            try:
                read = ours(bytes(damaged))
            except ERRORS:
                continue
            assert read == whole
            opened += 1
        assert opened < 20

    @pytest.mark.parametrize("make", [files.kdbx4, files.kdbx3])
    def test_a_file_cut_short_anywhere_is_refused(self, make):
        data = make(_everything(Protector()))
        for length in range(len(data)):
            with pytest.raises(ERRORS):
                _load(data[:length])

    @pytest.mark.parametrize("data", [b"", b"# only text\n" * 20, bytes.fromhex("03d9a29a65fb4bb5") + bytes(200)])
    def test_another_kind_of_file(self, data):
        with pytest.raises(kdbx.NotKdbxError):
            _load(data)

    @pytest.mark.parametrize("major", [0, 2, 5])
    def test_another_major_version(self, major):
        data = bytearray(files.kdbx4(_everything(Protector())))
        data[10] = major
        with pytest.raises(kdbx.FormatError):
            _load(bytes(data))

    def test_a_kdbx_3_block_out_of_place(self):
        content = gzip.compress(_everything(Protector(SALSA20)).encode())
        blocks = files.hash_blocks(content, 100)
        for at in (0, 10, 45):
            damaged = bytearray(blocks)
            damaged[at] ^= 1
            with pytest.raises(kdbx.PayloadChecksumError):
                _load(files.kdbx3("", blocks=bytes(damaged)))

    def test_a_stale_kdbx_3_header_hash_does_not_matter(self):
        """pykeepass leaves the old one in a file it saves."""
        data = files.kdbx3(_everything(Protector(SALSA20)), header_hash=bytes(32))
        assert ours(data) == theirs(data)
        _assert_everything(ours(data))


class TestAFileBuiltToDoHarm:
    """Each is made with the right password, so every MAC passes."""

    @pytest.mark.parametrize("field", [2, 3, 4, 7, 11])
    def test_kdbx_4_without_a_header_field(self, field):
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(_everything(Protector()), omit=(field,)))

    @pytest.mark.parametrize("field", [2, 3, 4, 5, 6, 7, 8, 9, 10])
    def test_kdbx_3_without_a_header_field(self, field):
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx3(_everything(Protector(SALSA20)), omit=(field,)))

    @pytest.mark.parametrize("size", [-1, -(2 ** 31), 2 ** 31 - 1])
    def test_a_length_that_is_negative_or_past_the_end(self, size):
        data = bytearray(files.kdbx4(_everything(Protector())))
        data[13:17] = struct.pack("<i", size)
        with pytest.raises(kdbx.FormatError):
            _load(bytes(data))
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(_everything(Protector()), inner=b"\x01" + struct.pack("<i", size)))
        broken = b"\x00\x01\x05" + struct.pack("<i", size) + b"M"
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(_everything(Protector()), kdf_field=broken))

    @pytest.mark.parametrize("cipher, iv", [("chacha20", b"short"), ("aes", bytes(12)), ("chacha20", bytes(16))])
    def test_an_iv_of_the_wrong_size(self, cipher, iv):
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(_everything(Protector()), cipher=cipher, iv=iv))

    @pytest.mark.parametrize("change", [
        {"$UUID": bytes(16)}, {"I": struct.pack("<Q", 2 ** 40)}, {"M": b"1234"}, {"S": b""},
        {"P": struct.pack("<I", 0)}, {"M": bytes(8)},
    ])
    def test_a_key_derivation_that_cannot_run(self, change):
        from argon2.exceptions import HashingError

        with pytest.raises((kdbx.FormatError, HashingError)):
            _load(files.kdbx4(_everything(Protector()), kdf_field=files.kdf_variants("argon2id", **change)))

    @pytest.mark.parametrize("fields", [
        files.variants(),
        files.variants(files.variant(0x42, "$UUID", files.KDFS["argon2id"])),
        # A parameter of another type.
        files.variants(files.variant(0x42, "$UUID", files.KDFS["aes"]), files.variant(0x42, "S", bytes(32)),
                       files.variant(0x42, "R", bytes(8))),
        files.variants(files.variant(0x18, "$UUID", b"text")),
        files.variants(files.variant(0x42, "$UUID", files.KDFS["aes"]), files.variant(0x42, "S", bytes(5)),
                       files.variant(0x05, "R", bytes(8))),
        b"\x00\x02\x00",
    ])
    def test_key_derivation_settings_of_another_shape(self, fields):
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(_everything(Protector()), kdf_field=fields))

    def test_memory_past_what_argon2_can_name(self):
        for memory in (2 ** 43, 2 ** 63):
            fields = files.kdf_variants("argon2id", M=struct.pack("<Q", memory))
            with pytest.raises(MemoryError):
                _load(files.kdbx4(_everything(Protector()), kdf_field=fields))

    def test_decompression_stops_at_the_limit(self, monkeypatch):
        monkeypatch.setattr(kdbx, "MAX_PLAIN_BYTES", 100_000)
        with pytest.raises(MemoryError):
            _load(files.kdbx4("", payload=gzip.compress(bytes(10_000_000))))
        bomb = files.b64(gzip.compress(bytes(10_000_000)))
        data = files.kdbx3(_everything(
            Protector(SALSA20), extra=_references(0),
            meta=f'<Binaries><Binary ID="0" Compressed="True">{bomb}</Binary></Binaries>'))
        with pytest.raises(MemoryError):
            next(iter(_load(data).entries)).attachments[0].data

    def test_compressed_data_cut_short(self):
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4("", payload=gzip.compress(document("").encode())[:-6]))

    @pytest.mark.parametrize("prolog", [
        "<!DOCTYPE KeePassFile>",
        '<!DOCTYPE KeePassFile [<!ENTITY e "text">]>',
        '<!DOCTYPE KeePassFile SYSTEM "file:///etc/passwd">',
        '<!-- a --> <!DOCTYPE KeePassFile [<!ENTITY a "aaaa"><!ENTITY e "&a;&a;&a;">]>',
    ])
    def test_a_document_type_is_refused(self, prolog):
        xml = document(entry(string("Title", "&e;" if "ENTITY e" in prolog else "t")))
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(xml.replace("<KeePassFile>", prolog + "<KeePassFile>")))

    def test_a_key_file_with_entities_is_not_expanded(self):
        bomb = b'<!DOCTYPE KeyFile [<!ENTITY a "' + b"a" * 1000 + b'">]>' + _xml_key(
            "1.0", "<Data>" + "&a;" * 1000 + "</Data>").split(b"\n", 1)[1]
        assert kdbx._keyfile_key(bomb) == hashlib.sha256(bomb).digest()

    @pytest.mark.parametrize("value", ["!!!!", "AAA", "AAAA AAA=x"])
    def test_a_protected_value_that_is_not_base64(self, value):
        """Its length in the stream is unknown, so nothing after it can be read."""
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(document(entry(
                f'<String><Key>Password</Key><Value Protected="True">{value}</Value></String>'))))

    def test_a_protected_value_that_is_not_text(self):
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(document(entry(string("Password", b"\xff\xfe", Protector())))))

    @pytest.mark.parametrize("xml", ["", "<KeePassFile><Meta>", "<KeePassFile><Meta/><Root/></KeePassFile>"])
    def test_no_document(self, xml):
        with pytest.raises(kdbx.FormatError):
            _load(files.kdbx4(xml))

    def test_no_error_carries_text_from_the_file(self):
        secret = "SENTINEL-in-the-file"
        for xml in (f"<KeePassFile><{secret}", document(entry(string("Title", f"&{secret};"))),
                    document(entry(f'<String><Value Protected="True">{secret}</Value></String>'))):
            with pytest.raises(kdbx.FormatError) as caught:
                _load(files.kdbx4(xml))
            assert "SENTINEL" not in str(caught.value) + repr(caught.value.__cause__)


# --- writing ------------------------------------------------------------------


class TestWriting:
    def _made(self):
        made = kdbx.create(password=PASSWORD, keyfile=KEY, **CHEAP)
        top = made.add_group(made.root_group, "istota & <more>")
        first = made.add_entry(top, "portal ł", "alice", "pass & <word> 🎹")
        first.url, first.notes, first.otp = "https://portal.example/?a=1&b=2", "one\ntwo", OTP
        first.tags = ["a", "istota:nogrant"]
        first.set_custom_property("Plain", " spaced ")
        first.set_custom_property("Secret", "s", protect=True)
        first.set_custom_property("Empty", "", protect=True)
        first.add_attachment("config.toml", b"a = 1\n" * 1000)
        first.add_attachment("empty", b"")
        second = made.add_entry(made.add_group(top, "Sub"), "deep", "", "")
        second.add_attachment("same.toml", b"a = 1\n" * 1000)
        return made

    def test_pykeepass_reads_everything_back(self):
        made = self._made()
        data = made.save()
        read = theirs(data, PASSWORD, KEY)
        assert read == ours(data, PASSWORD, KEY)
        [top] = read["root"]["groups"]
        assert top["name"] == "istota & <more>"
        [first] = top["entries"]
        assert first["password"] == "pass & <word> 🎹" and first["title"] == "portal ł"
        assert (first["url"], first["notes"], first["otp"]) == ("https://portal.example/?a=1&b=2", "one\ntwo", OTP)
        assert first["tags"] == ["a", "istota:nogrant"]
        assert first["custom"] == {"Plain": (" spaced ", False), "Secret": ("s", True), "Empty": (None, True)}
        assert first["attachments"] == [("config.toml", b"a = 1\n" * 1000), ("empty", b"")]
        assert top["groups"][0]["entries"][0]["attachments"] == [("same.toml", b"a = 1\n" * 1000)]

    def test_the_container_and_its_cost(self):
        from pykeepass import PyKeePass

        made = kdbx.create(password=PASSWORD, keyfile=None, memory_kib=128, iterations=3, parallelism=2)
        made.add_entry(made.root_group, "t", "", "SENTINEL-value")
        first, second = made.save(), made.save()
        header = PyKeePass(io.BytesIO(first), password=PASSWORD).kdbx.header.value
        assert (header.major_version, header.minor_version) == (4, 0)
        fields = header.dynamic_header
        assert (fields.cipher_id.data, fields.compression_flags.data.compression) == ("chacha20", True)
        settings = {key: item.value for key, item in fields.kdf_parameters.data.dict.items()}
        assert settings["$UUID"] == files.KDFS["argon2id"]
        assert (settings["M"], settings["I"], settings["P"], settings["V"]) == (128 * 1024, 3, 2, 0x13)
        assert b"SENTINEL" not in first
        # Every seed is new each time, so two saves have nothing to compare.
        assert first[60:100] != second[60:100] and len(settings["S"]) == 32

    def test_a_password_is_protected_inside_the_file_too(self):
        made = self._made()
        xml, _ = kdbx._write_xml(made, kdbx._inner_stream(kdbx.CHACHA20_STREAM, bytes(64)))
        assert b"portal" in xml
        for value in ("pass & <word>", "pass &amp;", OTP, "otpauth"):
            assert value.encode() not in xml

    def test_any_text_fits_a_protected_field_and_no_control_character_an_open_one(self):
        made = kdbx.create(password=PASSWORD, keyfile=None, **CHEAP)
        found = made.add_entry(made.root_group, "t", "", "a\x07\x00b")
        found.set_custom_property("k", "\x1b[0m", protect=True)
        assert _only(made.save()).password == "a\x07\x00b"
        assert _only(made.save()).custom_properties == {"k": "\x1b[0m"}
        for refused in (lambda: found.set_custom_property("k", "\x07"), lambda: made.add_group(made.root_group, "\x00"),
                        lambda: made.add_entry(made.root_group, "\x01", "", ""),
                        lambda: found.add_attachment("\x02", b"")):
            with pytest.raises(ValueError):
                refused()

    @pytest.mark.parametrize("name", sorted(kdbx.RESERVED_FIELDS))
    def test_a_custom_property_cannot_replace_a_standard_field(self, name):
        made = kdbx.create(password=PASSWORD, keyfile=None, **CHEAP)
        with pytest.raises(ValueError):
            made.add_entry(made.root_group, "t", "", "").set_custom_property(name, "x")

    def test_random_databases_survive_both_ways(self):
        chance = random.Random(1517)
        letters = "abcXYZ 09&<>\"'\n\tłé漢🎹;"

        def text(low=0):
            return "".join(chance.choice(letters) for _ in range(chance.randint(low, 30)))

        def name():
            # pykeepass cannot look up a field whose name has a double quote.
            return text(1).replace('"', "'")

        for _ in range(40):
            made = kdbx.create(password=PASSWORD, keyfile=None, **CHEAP)
            groups = [made.root_group]
            for _ in range(chance.randint(0, 5)):
                groups.append(made.add_group(chance.choice(groups), text(1)))
            for _ in range(chance.randint(0, 12)):
                item = made.add_entry(chance.choice(groups), text(1), text(), text())
                item.url, item.notes = text(), text()
                if chance.random() < 0.5:
                    item.otp = text()
                for number in range(chance.randint(0, 4)):
                    item.set_custom_property(f"k{number} {name()}", text(), protect=chance.random() < 0.5)
                for number in range(chance.randint(0, 2)):
                    item.add_attachment(f"f{number}", chance.randbytes(chance.randint(0, 2000)))
            data = made.save()
            assert theirs(data) == ours(data)
            assert ours(data) == _empty_as_none(_view(made))


def _empty_as_none(value):
    """A made database as it reads once saved: an empty field reads as None,
    and every line end as one newline."""
    if isinstance(value, dict):
        return {key: _empty_as_none(item) for key, item in value.items()}
    if isinstance(value, tuple) and value and value[0] == "" and len(value) == 2 and isinstance(value[1], bool):
        return (None, value[1])
    if isinstance(value, list):
        return [_empty_as_none(item) for item in value]
    return value


# --- KeePassXC ----------------------------------------------------------------

KEEPASSXC = shutil.which("keepassxc-cli")


@pytest.mark.skipif(KEEPASSXC is None, reason="keepassxc-cli is not installed")
class TestKeePassXC:
    def _run(self, *args, password=PASSWORD):
        ran = subprocess.run([KEEPASSXC, *args], input=f"{password}\n".encode(), capture_output=True, timeout=60)
        assert ran.returncode == 0, ran.stderr.decode()
        return ran.stdout

    def test_it_opens_what_we_write(self, tmp_path):
        made = kdbx.create(password=PASSWORD, keyfile=KEY, memory_kib=8192, iterations=1, parallelism=1)
        item = made.add_entry(made.add_group(made.root_group, "istota"), "portal", "alice", "zażółć & 🎹")
        item.otp, item.tags, item.url = OTP, ["one", "two"], "https://portal.example"
        item.set_custom_property("Secret", "protected value", protect=True)
        item.add_attachment("config.toml", bytes(range(256)))
        path, key = tmp_path / "made.kdbx", tmp_path / "made.keyx"
        path.write_bytes(made.save())
        key.write_bytes(KEY)
        entry_path = ("-q", "-k", str(key), str(path), "istota/portal")
        shown = self._run("show", "-s", "-a", "password", "-a", "UserName", "-a", "Tags", "-a", "Secret", *entry_path)
        assert shown.decode().splitlines() == ["zażółć & 🎹", "alice", "one,two", "protected value"]
        assert len(self._run("show", "-t", *entry_path).strip()) == 6
        saved = tmp_path / "saved"
        self._run("attachment-export", *entry_path, "config.toml", str(saved))
        assert saved.read_bytes() == bytes(range(256))

    def test_we_open_what_it_writes(self, tmp_path):
        path = tmp_path / "theirs.kdbx"
        ran = subprocess.run([KEEPASSXC, "db-create", "-q", "-p", "-t", "100", str(path)],
                             input=f"{PASSWORD}\n{PASSWORD}\n".encode(), capture_output=True, timeout=60)
        assert ran.returncode == 0, ran.stderr.decode()
        ran = subprocess.run([KEEPASSXC, "add", "-q", "-u", "alice", "-p", str(path), "portal"],
                             input=f"{PASSWORD}\nzażółć\nzażółć\n".encode(), capture_output=True, timeout=60)
        assert ran.returncode == 0, ran.stderr.decode()
        attached = tmp_path / "note.bin"
        attached.write_bytes(b"\x00note")
        self._run("attachment-import", "-q", str(path), "portal", "note.bin", str(attached))
        found = _only(path.read_bytes())
        assert (found.title, found.username, found.password) == ("portal", "alice", "zażółć")
        assert found.attachments[0].data == b"\x00note"


def test_base64_of_nothing_is_nothing():
    assert kdbx._base64(None) == kdbx._base64(" \n") == b""
    assert kdbx._base64(base64.b64encode(b"x").decode() + "\n") == b"x"
