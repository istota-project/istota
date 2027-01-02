"""Undoing an HTTP body's ``Content-Encoding`` a bounded piece at a time.

A cap on a body only holds if it is checked before the next piece is expanded.
HTTP clients decode a whole network read through every encoding the header
names and hand over the result, however large. `BodyDecoder` takes the raw
bytes instead and yields at most `PIECE_BYTES` of output at a time, so a caller
that stops between pieces never holds more than its cap plus one piece.

It undoes one gzip or one deflate encoding and nothing else, and a request read
through it says so by sending `ACCEPT_ENCODING`. A stack of encodings, or one of
`_REFUSED` (``br``, ``zstd``), is `BadEncoding` on the first byte of body, so
an answer with no body is not refused for its header. A name that is no
encoding at all (``utf-8``, ``none``) is ignored, as HTTP clients do.

stdlib-only, imports nothing from istota: vendored byte for byte into
``docker/browser/lib/istota_capped_decode.py`` by ``scripts/sync-devbox-lib.sh``.
"""

from __future__ import annotations

import zlib
from collections.abc import Iterator

ACCEPT_ENCODING = "gzip, deflate"
PIECE_BYTES = 64 * 1024

_GZIP = 16 + zlib.MAX_WBITS
_RAW_DEFLATE = -zlib.MAX_WBITS
_GZIP_MAGIC = b"\x1f\x8b"

_READ = frozenset({"gzip", "x-gzip", "deflate"})
#: The other registered content codings, with the aliases seen for them.
_REFUSED = frozenset({
    "br", "zstd", "compress", "x-compress", "dcb", "dcz", "exi", "pack200-gzip",
    "aes128gcm", "bzip2", "x-bzip2", "xz", "lzma",
})


class BadEncoding(ValueError):
    """An encoding this does not undo, or bytes that are not in it."""


def _codings(header: str | None) -> list[str]:
    names = [name.strip().lower() for name in (header or "").split(",")]
    return [name for name in names if name in _READ or name in _REFUSED]


def _is_zlib_header(head: bytes) -> bool:
    return head[0] & 0x0F == 8 and int.from_bytes(head[:2], "big") % 31 == 0


class BodyDecoder:
    """One body: feed it each raw chunk in order and read the pieces it yields.

    `feed` is lazy, and the next chunk may be fed only once its pieces are used up.
    """

    def __init__(self, content_encoding: str | None) -> None:
        codings = _codings(content_encoding)
        self._coding = codings[0] if codings else ""
        self._readable = len(codings) <= 1 and self._coding not in _REFUSED
        self._inflate = None
        self._begun = False
        self._ended = False
        self._head = b""
        self._trailing = 0

    @property
    def finished(self) -> bool:
        """Whether a body that ends here is whole, with nothing after it. True when nothing was fed."""
        return self._inflate is None and not self._head and not self._ended

    def feed(self, raw: bytes) -> Iterator[bytes]:
        if not raw:
            return
        if not self._readable:
            raise BadEncoding("unsupported content encoding")
        if not self._coding:
            for start in range(0, len(raw), PIECE_BYTES):
                yield raw[start:start + PIECE_BYTES]
            return
        raw, self._head = self._head + raw, b""
        while raw and not self._ended:
            if self._inflate is None:
                # Two bytes tell a zlib header from raw deflate, and another
                # gzip member from padding.
                if len(raw) < 2:
                    self._head = raw
                    return
                if self._begun and (self._coding == "deflate" or raw[:2] != _GZIP_MAGIC):
                    self._ended = True
                    break
                self._begun = True
                self._inflate = zlib.decompressobj(self._wbits(raw))
            yield from self._inflated(raw)
            if not self._inflate.eof:
                return
            raw, self._inflate = self._inflate.unused_data, None
        # Padding after the encoded body is ignored, but not without end.
        self._trailing += len(raw)
        if self._trailing > PIECE_BYTES:
            raise BadEncoding("data after the end of the encoded body")

    def _wbits(self, head: bytes) -> int:
        if self._coding != "deflate":
            return _GZIP
        return zlib.MAX_WBITS if _is_zlib_header(head) else _RAW_DEFLATE

    def _inflated(self, raw: bytes) -> Iterator[bytes]:
        while True:
            try:
                piece = self._inflate.decompress(raw, PIECE_BYTES)
            except zlib.error:
                raise BadEncoding("the body does not match its content encoding") from None
            if piece:
                yield piece
            raw = self._inflate.unconsumed_tail
            # A full piece can leave output inside zlib with no input left over.
            if self._inflate.eof or (not raw and len(piece) < PIECE_BYTES):
                return
