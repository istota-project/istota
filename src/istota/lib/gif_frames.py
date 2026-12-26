"""Frames out of one GIF-as-MP4, tiled into one still image.

WhatsApp sends a GIF as an MP4 `videoMessage` with `gifPlayback` (ISSUE-647),
and the image pipeline decodes only stills. This turns one such file into one
JPEG holding up to `MAX_FRAMES` frames spread evenly over the clip, tiled left
to right and top to bottom, so the turn still carries exactly one image and
everything downstream (the inbox copy, `prepare_image_attachments`, OCR) is
the photo path unchanged.

**A parser on untrusted input, so it runs in the decode worker's child and
nowhere else** (`sandbox/decode_child.py`), which opens the clip, never under the
batch's write lock. The stream's declared size is refused above
`MAX_FRAME_PIXELS` before the clip is decoded, and the clip above
`MAX_PACKETS` packets or `MAX_SECONDS`. Opening the file can decode a few
frames to probe the stream, and a frame's real size can differ from the
declared one, so each decoded frame is held to the same cap; the probe itself
is bounded only by the child's address-space cap, and only on Linux.

**Two passes, so memory holds `MAX_FRAMES` thumbnails and no more.** The
first demuxes packets without decoding to count the frames; the second decodes
in order and keeps only the chosen ones, each shrunk to `CELL_EDGE` at once.

PyAV ships with the `whisper` extra; without it the child answers
`decoder_missing` and `doctor` says so.
"""

from __future__ import annotations

import math

__all__ = [
    "CELL_EDGE",
    "MAX_FRAMES",
    "MAX_FRAME_PIXELS",
    "MAX_PACKETS",
    "MAX_SECONDS",
    "REFUSALS",
    "ClipRefused",
    "chosen_indexes",
    "tile",
]

#: Frames tiled into the one output image.
MAX_FRAMES = 4
#: The long edge each frame is shrunk to before it is kept.
CELL_EDGE = 512
#: The declared frame size refused before decoding (a 4K frame is 8.3 MP).
MAX_FRAME_PIXELS = 8_294_400
#: Packets counted before the clip is refused; a minute at 30 fps is 1,800.
MAX_PACKETS = 3_000
#: The declared duration refused, where the container states one.
MAX_SECONDS = 120
#: Why a clip gives no still.
REFUSALS = frozenset({"unreadable", "no_video", "too_large", "too_long", "no_frames"})


def chosen_indexes(count: int, wanted: int = MAX_FRAMES) -> list[int]:
    """Up to *wanted* frame indexes spread evenly over *count*, first and last
    included, in order and without repeats."""
    if count <= 0 or wanted <= 0:
        return []
    if count <= wanted:
        return list(range(count))
    if wanted == 1:
        return [count // 2]
    step = (count - 1) / (wanted - 1)
    return sorted({round(i * step) for i in range(wanted)})


class ClipRefused(Exception):
    """A clip with no frames to show. `code` is one of `REFUSALS`."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def tile(open_clip):
    """The tiled frames as a Pillow image. `open_clip` opens the clip anew each call."""
    from PIL import Image

    try:
        with open_clip() as container:
            streams = container.streams.video
            if not streams:
                raise ClipRefused("no_video")
            stream = streams[0]
            width = int(stream.codec_context.width or 0)
            height = int(stream.codec_context.height or 0)
            if width <= 0 or height <= 0:
                raise ClipRefused("unreadable")
            if width * height > MAX_FRAME_PIXELS:
                raise ClipRefused("too_large")
            duration = container.duration
            if duration is not None and duration / 1_000_000 > MAX_SECONDS:
                raise ClipRefused("too_long")
            count = 0
            for packet in container.demux(stream):
                if packet.size:
                    count += 1
                    if count > MAX_PACKETS:
                        raise ClipRefused("too_long")
        wanted = set(chosen_indexes(count))
        if not wanted:
            raise ClipRefused("no_frames")
        kept = []
        with open_clip() as container:
            stream = container.streams.video[0]
            index = 0
            last = max(wanted)
            for frame in container.decode(stream):
                if frame.width * frame.height > MAX_FRAME_PIXELS:
                    raise ClipRefused("too_large")
                if index in wanted:
                    still = frame.to_image()
                    still.thumbnail((CELL_EDGE, CELL_EDGE))
                    kept.append(still.convert("RGB"))
                if index >= last:
                    break
                index += 1
        if not kept:
            raise ClipRefused("no_frames")
    except ClipRefused:
        raise
    except Exception:  # noqa: BLE001 — a decoder failure is the file's, reported as one code
        raise ClipRefused("unreadable") from None

    columns = 1 if len(kept) == 1 else 2
    rows = math.ceil(len(kept) / columns)
    cell_w = max(still.width for still in kept)
    cell_h = max(still.height for still in kept)
    sheet = Image.new("RGB", (cell_w * columns, cell_h * rows), (0, 0, 0))
    for position, still in enumerate(kept):
        row, column = divmod(position, columns)
        sheet.paste(still, (column * cell_w, row * cell_h))
    return sheet
