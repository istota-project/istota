"""An image the model embedded in a reply, sent as a WhatsApp image (ISSUE-639).

**The declaration is the one web chat already reads**: a markdown image of a
`/chat/files` URL in the answer body (`config/guidelines/web.md`). A phone room
is stored in our `messages` table and rendered in web, so the stored answer
draws the picture there, and this module lifts the same link out of the text at
send time. One spelling, read through `webui.chat_files.chat_file_images`, so
the two surfaces cannot disagree about what counts as an embed.

**The bytes that leave are a copy, never the workspace file.** `stage_image`
resolves the path with `/chat/files`' own rule against the owner's workspace,
opens it with no link followed (`sandbox.attachment_source`), sniffs it, and
has the decode worker re-encode it for the media staging directory: EXIF orientation
applied and then dropped with the rest of the metadata, so a phone photo's GPS
fix and camera serial stay home, and the long edge capped. The sidecar is
handed the staged file's *name*, which it joins under its own staging root.

The caller owns the decision whether a send may carry media at all
(`deliver_whatsapp(attach_media=)`), because only it knows whose turn the text
answers. Everything here is per call and never raises.
"""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...lib import image_sniff
from ...sandbox import decode_worker
from ...webui.chat_files import ChatFileError, chat_file_images, resolve_chat_file
from . import media as media_rules
from ._types import WhatsAppOutboundMedia

if TYPE_CHECKING:
    from ...config import Config

logger = logging.getLogger(__name__)

#: The long edge a sent image is scaled to. WhatsApp recompresses anything
#: larger on the recipient's side, so a bigger file costs upload time against
#: the bridge's send timeout and buys nothing on the phone.
OUTBOUND_MAX_EDGE = 2048

#: What a re-encoded copy may weigh. Well under the sidecar's `MAX_MEDIA_BYTES`
#: (a larger file is refused there) and small enough to upload inside the
#: bridge's send timeout. A PNG over it, a photo of noise or a dense scan, is
#: tried again as JPEG; one with transparency is not sent.
OUTBOUND_MAX_BYTES = 8 * 1024 * 1024

#: The decoder's share of a send, waiting for a slot included.
OUTBOUND_DECODE_SECONDS = 30.0

_OUTPUTS = {"PNG": ("image/png", "png"), "JPEG": ("image/jpeg", "jpg")}

#: What `staged_name`'s random half looks like for an outbound copy. The
#: prefix keeps it apart from an inbound staged name in a log line; the sweep
#: treats both alike.
_OUTBOUND_PREFIX = "out-"

_SOURCE_FORMATS = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


@dataclass(frozen=True)
class ImageSplit:
    """The text with its first embedded image taken out, two ways.

    `with_alt` has every embed replaced by its alt text, which is what goes
    out when no image can: a relative `/chat/files` URL is not a link on a
    phone. `without` drops the first embed and keeps the rest as alt text,
    which is the caption when the image does go.
    """
    path: str | None
    with_alt: str
    without: str


def split_image(text: str) -> ImageSplit:
    """Lift the first `/chat/files` image out of `text`. Never raises."""
    images = chat_file_images(text or "")
    if not images:
        return ImageSplit(None, text, text)
    with_alt: list[str] = []
    without: list[str] = []
    position = 0
    for index, (start, end, label, _path) in enumerate(images):
        with_alt += [text[position:start], label]
        without += [text[position:start], "" if index == 0 else label]
        position = end
    with_alt.append(text[position:])
    without.append(text[position:])
    return ImageSplit(
        images[0][3], "".join(with_alt).strip(), "".join(without).strip(),
    )


def stage_image(
    config: "Config", owner: str, path: str,
) -> WhatsAppOutboundMedia | None:
    """A metadata-free copy of `owner`'s workspace image, staged for the sidecar.

    `None` for anything that should go out as alt text instead: a path
    `/chat/files` would refuse, a link, a file that is not one of the four
    inline raster formats, one over the media cap or the pixel ceiling, a
    full staging directory. Each refusal is a warning naming the reason and
    never the path, which is the user's.
    """
    from ...sandbox.attachment_source import open_attachment  # noqa: PLC0415

    try:
        real = resolve_chat_file(config, owner, path)
        root = config.workspace_root(owner)
        opened = open_attachment(real, roots=[root]) if root is not None else None
    except ChatFileError as exc:
        logger.warning("whatsapp.outbound.media_refused reason=%s", exc.status)
        return None
    except Exception:
        logger.warning("whatsapp.outbound.media_refused reason=resolve", exc_info=True)
        return None
    if opened is None:
        logger.warning("whatsapp.outbound.media_refused reason=not_a_plain_file")
        return None
    fd, _source = opened
    try:
        with os.fdopen(fd, "rb") as handle:
            encoded = _reencode(
                fd, os.fstat(fd).st_size, handle.read(image_sniff.SNIFF_BYTES), config,
            )
    except Exception:
        logger.warning("whatsapp.outbound.media_refused reason=encode", exc_info=True)
        return None
    return _stage_encoded(config, encoded)


def stage_image_bytes(config: "Config", data: bytes) -> WhatsAppOutboundMedia | None:
    """`stage_image` for an image the daemon made, such as a location share's map.

    The same sniff, re-encode and staging, minus the workspace resolution:
    the bytes are not anybody's file. `None` for anything `stage_image` would
    refuse. Never raises.
    """
    return _stage_encoded(config, reencode_bytes(data, config))


def _stage_encoded(
    config: "Config", encoded: tuple[bytes, str, str] | None,
) -> WhatsAppOutboundMedia | None:
    """Write one re-encoded copy into the media staging directory, or None."""
    if encoded is None:
        return None
    data, mimetype, extension = encoded
    try:
        media_dir = media_rules.ensure_media_dir(media_rules.default_media_dir(config))
        if not media_rules.has_staging_room(media_dir, incoming_bytes=len(data)):
            return None
        name = f"{_OUTBOUND_PREFIX}{secrets.token_hex(8)}.{extension}"
        out = media_rules.open_staged_write(media_dir, name)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(out, view):]
        finally:
            os.close(out)
    except Exception:
        logger.warning("whatsapp.outbound.media_refused reason=stage", exc_info=True)
        return None
    return WhatsAppOutboundMedia(name=name, mimetype=mimetype, kind="image")


def reencode_bytes(
    data: bytes, config: "Config | None" = None,
) -> tuple[bytes, str, str] | None:
    """`_reencode` for bytes already in memory, such as a rendered map. Never raises."""
    try:
        return _reencode(data, len(data), data[: image_sniff.SNIFF_BYTES], config)
    except Exception:
        logger.warning("whatsapp.outbound.media_refused reason=encode", exc_info=True)
        return None


def _reencode(
    source: bytes | int, size: int, head: bytes, config: "Config | None",
) -> tuple[bytes, str, str] | None:
    """`(bytes, mimetype, extension)` for one source, or None.

    The gates run before the decode, as `image_attachments` runs them: the
    size against the media cap and the signature against the inline raster set
    here, and the header's declared pixel count in the decoder, against the
    ceiling the inbound pipeline uses. A PNG stays a PNG where it fits, and one
    with transparency always.
    """
    from ...image_attachments import JPEG_QUALITY, MAX_SOURCE_PIXELS  # noqa: PLC0415

    if size > media_rules.MAX_MEDIA_BYTES:
        logger.warning("whatsapp.outbound.media_refused reason=over_cap bytes=%d", size)
        return None
    source_type = image_sniff.sniff_raster(head)
    if source_type not in _SOURCE_FORMATS:
        logger.warning("whatsapp.outbound.media_refused reason=not_an_image")
        return None
    try:
        answer = decode_worker.decode(
            "outbound", source,
            {
                "max_pixels": MAX_SOURCE_PIXELS,
                "max_edge": OUTBOUND_MAX_EDGE,
                "max_bytes": OUTBOUND_MAX_BYTES,
                "jpeg_quality": JPEG_QUALITY,
                "png": source_type == "image/png",
            },
            timeout=OUTBOUND_DECODE_SECONDS,
            max_output=OUTBOUND_MAX_BYTES + 64 * 1024,
            config=config,
        )
        size_out = decode_worker.size_field(answer.fields, "size")
        output = _OUTPUTS.get(decode_worker.field(answer.fields, "output_format", str))
        if output is None or max(size_out) > OUTBOUND_MAX_EDGE:
            raise decode_worker.DecodeError("protocol")
        mimetype, extension = output
        return decode_worker.image_blob(answer, 0, mimetype, size_out), mimetype, extension
    except decode_worker.DecodeError as exc:
        logger.warning("whatsapp.outbound.media_refused reason=%s", exc.code)
        return None


def discard(config: "Config", staged: WhatsAppOutboundMedia | None) -> None:
    """Remove a staged copy once its send has settled. Never raises.

    The sidecar has read the file by the time an answer arrives, and a send
    that never got one leaves it to `media.prune_media_dir`'s orphan window.
    """
    if staged is None or not media_rules.is_staged_name(staged.name):
        return
    try:
        media_rules.discard_staged(
            media_rules.default_media_dir(config) / staged.name
        )
    except Exception:
        logger.warning("whatsapp.outbound.media_discard_failed", exc_info=True)


__all__ = [
    "ImageSplit", "OUTBOUND_MAX_EDGE", "discard", "reencode_bytes", "split_image",
    "stage_image", "stage_image_bytes",
]
