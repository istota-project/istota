"""Undoing an HTTP body's ``Content-Encoding`` a bounded piece at a time.

A cap on a body only holds if it is checked before the next piece is expanded.
HTTP clients decode a whole network read through every encoding the header
names and hand over the result, however large. `BodyDecoder` takes the raw
bytes instead and yields at most `PIECE_BYTES` of output at a time, so a caller
that stops between pieces never holds more than its cap plus one piece.

It undoes one gzip or one deflate encoding and nothing else, and a request read
through it says so by sending `ACCEPT_ENCODING`. A stack of encodings, or one it
does not know (``br``, ``zstd``), is `BadEncoding` on the first byte of body,
so an answer with no body is not refused for its header.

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


class BadEncoding(ValueError):
    """An encoding this does not undo, or bytes that are not in it."""


def _codings(header: str | None) -> list[str]:
    names = [name.strip().lower() for name in (header or "").split(",")]
    return [name for name in names if name and name != "identity"]


def _is_zlib_header(head: bytes) -> bool:
    return head[0] & 0x0F == 8 and int.from_bytes(head[:2], "big") % 31 == 0


class BodyDecoder:
    """One body: feed it each raw chunk in order and read the pieces it yields.

    `feed` is lazy, and the next chunk may be fed only once its pieces are used up.
    """

    def __init__(self, content_encoding: str | None) -> None:
        codings = _codings(content_encoding)
        self._coding = codings[0] if codings else ""
        self._readable = len(codings) <= 1 and self._coding in ("", "gzip", "x-gzip", "deflate")
        self._inflate = None
        self._head = b""
        self._trailing = 0

    def feed(self, raw: bytes) -> Iterator[bytes]:
        if not raw:
            return
        if not self._readable:
            raise BadEncoding("unsupported content encoding")
        if not self._coding:
            for start in range(0, len(raw), PIECE_BYTES):
                yield raw[start:start + PIECE_BYTES]
            return
        if self._inflate is None:
            if self._coding == "deflate":
                # Two bytes tell a zlib header from the raw deflate some servers send.
                self._head += raw
                if len(self._head) < 2:
                    return
                raw, self._head = self._head, b""
                wbits = zlib.MAX_WBITS if _is_zlib_header(raw) else _RAW_DEFLATE
            else:
                wbits = _GZIP
            self._inflate = zlib.decompressobj(wbits)
        if self._inflate.eof:
            self._skip_trailing(len(raw))
            return
        while True:
            try:
                piece = self._inflate.decompress(raw, PIECE_BYTES)
            except zlib.error:
                raise BadEncoding("the body does not match its content encoding") from None
            if piece:
                yield piece
            if self._inflate.eof:
                self._skip_trailing(len(self._inflate.unused_data))
                return
            raw = self._inflate.unconsumed_tail
            # A full piece can leave output inside zlib with no input left over.
            if not raw and len(piece) < PIECE_BYTES:
                return

    def _skip_trailing(self, size: int) -> None:
        """Ignore padding after the encoded stream, as clients do, but not without end."""
        self._trailing += size
        if self._trailing > PIECE_BYTES:
            raise BadEncoding("data after the end of the encoded body")
