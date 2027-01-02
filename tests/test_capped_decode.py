"""`lib.capped_decode`: one bounded reader for encoded HTTP bodies."""

from __future__ import annotations

import gzip
import os
import tracemalloc
import zlib

import pytest

from istota.lib.capped_decode import PIECE_BYTES, BadEncoding, BodyDecoder


def _read(encoding, chunks):
    decoder = BodyDecoder(encoding)
    pieces = [piece for chunk in chunks for piece in decoder.feed(chunk)]
    assert all(0 < len(piece) <= PIECE_BYTES for piece in pieces)
    return b"".join(pieces)


def _raw_deflate(data):
    compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
    return compressor.compress(data) + compressor.flush()


DATA = b"line of text\n" * 20_000 + os.urandom(100_000) + b"\0" * 300_000


@pytest.mark.parametrize("encoding,encoded", [
    (None, DATA), ("", DATA), ("identity", DATA), ("identity, gzip", gzip.compress(DATA)),
    ("gzip", gzip.compress(DATA)), (" X-GZIP ", gzip.compress(DATA)),
    ("deflate", zlib.compress(DATA)), ("deflate", _raw_deflate(DATA)),
], ids=["none", "empty", "identity", "identity-gzip", "gzip", "x-gzip", "zlib", "raw-deflate"])
@pytest.mark.parametrize("split", ["bytes", "small", "whole"])
def test_a_body_comes_back_whole_however_it_is_split(encoding, encoded, split):
    if split == "bytes":
        chunks = [*(encoded[i:i + 1] for i in range(50)), encoded[50:]]
    elif split == "small":
        chunks = [encoded[i:i + 1000] for i in range(0, len(encoded), 1000)]
    else:
        chunks = [encoded]
    assert _read(encoding, chunks) == DATA


@pytest.mark.parametrize("extra", [-1, 0, 1, PIECE_BYTES])
def test_output_that_fills_a_piece_exactly_is_not_held_back(extra):
    data = b"a" * (PIECE_BYTES + extra)
    assert _read("gzip", [gzip.compress(data)]) == data


@pytest.mark.parametrize("encoding", ["br", "zstd", "compress", "gzip, gzip", "deflate, gzip", "gzip, br"])
def test_anything_but_one_known_encoding_is_refused(encoding):
    with pytest.raises(BadEncoding):
        _read(encoding, [b"\x0b\x02\x80"])


def test_an_answer_with_no_body_is_not_refused_for_its_header():
    assert _read("br", [b"", b""]) == b""


def test_bytes_that_are_not_in_the_named_encoding_are_refused():
    for encoding in ("gzip", "deflate"):
        with pytest.raises(BadEncoding):
            _read(encoding, [b"\xff<html>plain</html>"])


def test_padding_after_the_stream_is_ignored_and_a_flood_of_it_is_not():
    body = gzip.compress(b"ok")
    assert _read("gzip", [body + b"\0" * 10, b"\0" * 10]) == b"ok"
    decoder = BodyDecoder("gzip")
    with pytest.raises(BadEncoding):
        for chunk in (body, *[b"\0" * 4096] * 100):
            list(decoder.feed(chunk))


def test_a_reader_that_stops_holds_no_more_than_a_piece():
    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    encoded = b"".join(compressor.compress(b"\0" * (1 << 20)) for _ in range(100)) + compressor.flush()
    tracemalloc.start()
    try:
        first = next(BodyDecoder("gzip").feed(encoded))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(first) == PIECE_BYTES
    assert peak < 2 * 1024 * 1024


def test_only_a_whole_body_with_nothing_after_it_is_finished():
    body = gzip.compress(b"one")
    for raw, finished in ((b"", True), (body[:1], False), (body[:-1], False), (body, True),
                          (body + b"\0", False), (body + b"\0" + body, False),
                          (body + body[:-1], False), (body + body, True)):
        decoder = BodyDecoder("gzip")
        list(decoder.feed(raw))
        assert decoder.finished is finished
    plain = BodyDecoder(None)
    list(plain.feed(b"text"))
    assert plain.finished


@pytest.mark.parametrize("name", ["utf-8", "none", "binary"])
def test_a_name_that_is_no_encoding_is_ignored(name):
    assert b"".join(BodyDecoder(name).feed(b"<rss/>")) == b"<rss/>"


@pytest.mark.parametrize("size", [1, 7, 10**6])
def test_every_member_of_a_gzip_body_is_read(size):
    second = os.urandom(200_000) if size > 7 else b"B" * 300
    body = gzip.compress(b"A" * 10) + gzip.compress(second) + b"\0" * 20
    decoder = BodyDecoder("gzip")
    out = b"".join(piece for start in range(0, len(body), size)
                   for piece in decoder.feed(body[start:start + size]))
    assert out == b"A" * 10 + second
