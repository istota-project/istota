"""The child that decodes one image somebody else made.

`decode_worker` spawns it with a clean environment and, in the daemon, inside a
namespace that shows no data (ISSUE-1506). Every `Image.open` in `src/istota` is here;
`tests/test_image_formats.py` fails on one anywhere else.

One request on stdin, one answer on stdout, each a four-byte length, a JSON
header and raw bytes. A request's header is the operation's parameters and the
bytes after it are the file. An answer is `{"ok": true, "fields", "blobs"}` with the blobs'
lengths, followed by them, or `{"ok": false, "error", "name", "fields"}`, where
`error` is one of `ERRORS` and `name` an exception's class name. No path and no
message text crosses in either direction.

The operations take their limits as parameters, so a number lives with the
caller whose policy it is. Heavy imports are inside the functions: each
operation pays only for its own.
"""

from __future__ import annotations

import io
import json
import math
import re
import signal
import sys

#: What an answer's `error` may be.
ERRORS = frozenset({
    "request", "decoder_missing", "unidentified", "too_many_pixels", "bomb",
    "memory", "failed", "over_cap", "unsupported_format", "clip",
    "ocr_missing", "tesseract_missing", "tesseract_failed",
})

MIB = 1024 * 1024
#: The address space each operation may take, on Linux. A 50 MP picture is
#: 200 MB decoded, and turning, converting and flattening it hold copies.
MEMORY_BYTES = {
    "render": 2048 * MIB,
    "outbound": 2048 * MIB,
    "avatar": 1024 * MIB,
    "resize": 1024 * MIB,
    "clip": 1024 * MIB,
    "ocr": 3072 * MIB,
}
#: The variables an operation takes from the parent's environment.
ENVIRONMENT = {
    # Where Tesseract and its language data are, its thread limits, and
    # `TMPDIR`, because leptonica rewrites a `/tmp` path on macOS. In the
    # namespace a `TMPDIR` that is not there leaves Python on `/tmp`.
    "ocr": ("PATH", "TESSDATA_PREFIX", "OMP_THREAD_LIMIT", "OMP_NUM_THREADS", "TMPDIR"),
}
#: Set for every operation. glibc reserves address space per thread arena, which
#: `RLIMIT_AS` counts, and a decoder may start a thread per core.
FIXED_ENVIRONMENT = {"MALLOC_ARENA_MAX": "2"}
#: A Tesseract language's name: no option, path or `+` list.
LANGUAGE_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,31}")
#: Three a user may choose, and English.
MAX_LANGUAGE_CODES = 4
#: The largest file the child writes, where a decoder or Tesseract spools.
FILE_BYTES = 512 * MIB


class Refused(Exception):
    """An image this operation answers no picture for."""

    def __init__(self, error: str, **fields):
        super().__init__(error)
        self.error = error
        self.fields = fields


# --------------------------------------------------------------------------
# renditions of an attachment (`image_attachments`)
# --------------------------------------------------------------------------

# Decoded Pillow format -> the format the rewrite writes.
#
# TIFF goes to PNG rather than JPEG because a TIFF is more often a scan than a
# photograph. WebP stays WebP: re-encoding a well-compressed WebP
# screenshot to PNG can multiply its size several-fold, which spends the
# encoded-byte budget for nothing.
_OUTPUT_FORMAT_BY_SOURCE = {
    "PNG": "PNG",
    "GIF": "PNG",
    "BMP": "PNG",
    "DIB": "PNG",
    "TIFF": "PNG",
    "WEBP": "WEBP",
    "JPEG": "JPEG",
    "MPO": "JPEG",
    "HEIF": "JPEG",
    "HEIC": "JPEG",
}
_FALLBACK_OUTPUT_FORMAT = "PNG"

# Which colour space a Pillow mode belongs to, for the ICC decision below.
# Alpha is not a colour space, so RGBA sits with RGB; a palette's entries are
# RGB triples, so P does too.
_MODE_FAMILY = {
    "1": "L",
    "L": "L",
    "LA": "L",
    "I": "L",
    "I;16": "L",
    "F": "L",
    "La": "L",
    "P": "RGB",
    "PA": "RGB",
    "RGB": "RGB",
    "RGBA": "RGB",
    "RGBa": "RGB",
    "RGBX": "RGB",
}

# The formats where a decode-time scale hint actually saves memory. libjpeg and
# libheif can both downsample while decoding, so a large photograph never fully
# lands in RAM before it is thumbnailed.
_DRAFT_FORMATS = frozenset({"JPEG", "MPO", "HEIF", "HEIC"})


def _open(data: bytes):
    """`data` opened as one of the formats people send; its header alone is read."""
    from PIL import Image

    from istota.lib.image_formats import openable_formats

    return Image.open(io.BytesIO(data), formats=openable_formats())


def _check_pixels(size, limit: int) -> None:
    """Refuse on the declared size, before anything decodes. A per-call check
    and never Pillow's own module global, which other callers in this process
    would share when the tests run this in theirs."""
    pixels = size[0] * size[1]
    if pixels > limit:
        raise Refused("too_many_pixels", pixels=pixels)


def render(data: bytes, params: dict) -> tuple[dict, list[bytes]]:
    """Up to two renditions of one attachment, both from one decode.

    The vision rendition obeys the long edge and the area cap, the OCR one the
    long edge only. `verbatim` answers that the file already is the vision
    rendition, and no blob carries it.
    """
    from PIL import ImageOps

    max_edge, max_area = params["max_edge"], params["max_area"]
    with _open(data) as opened:
        _check_pixels(opened.size, params["max_pixels"])
        source_format = (opened.format or "").upper()
        output_format = _OUTPUT_FORMAT_BY_SOURCE.get(source_format, _FALLBACK_OUTPUT_FORMAT)
        icc = opened.info.get("icc_profile")

        # Read the orientation off the header, before the transpose clears it.
        # A mirror-only orientation changes no dimension, so comparing sizes
        # across the transpose would miss it.
        try:
            orientation = opened.getexif().get(0x0112, 1) or 1
        except Exception:
            orientation = 1

        # Every format, not a GIF special case: TIFF is the standard container
        # for fax and multi-page scanner output. MPO is excluded, and it is the
        # one exclusion worth being explicit about. An ordinary phone photo is
        # frequently MPO, whose second image is a gain map, a depth map or a
        # parallax pair rather than a page. It is still decoded as its first
        # image, which is the picture.
        frames = 1 if source_format == "MPO" else _frame_count(opened)

        if source_format in _DRAFT_FORMATS:
            draft_size = _fit_long_edge(opened.size, max_edge)
            if draft_size != opened.size:
                # Ask the decoder to downsample on the way in, so a 50 MP
                # panorama does not fully decode into RAM before it is
                # thumbnailed. Hinted at the *long-edge* size, which is the
                # larger of the two renditions, and computed pre-transpose
                # because that is the orientation the decoder is about to read.
                # A long-edge box is symmetric under an axis swap, so the hint
                # is the same either way.
                try:
                    opened.draft("RGB", draft_size)
                except Exception:  # pragma: no cover - decoder dependent
                    pass

        decoded = ImageOps.exif_transpose(opened) or opened

        # Both target sizes come off the *transposed* image. Computing them
        # from `opened.size` instead squashes a sideways phone photo back into
        # the source's aspect ratio: the resize below would be handed a
        # landscape box for a portrait image.
        ocr_size = _fit_long_edge(decoded.size, max_edge)
        vision_size = _fit_area(ocr_size, max_area)

        alpha = _has_alpha(decoded)
        vision_keeps_alpha = alpha and output_format in ("PNG", "WEBP")
        lossless = output_format == "WEBP" and _webp_is_lossless(data)

        verbatim = not (
            vision_size != decoded.size
            or output_format != source_format
            or frames > 1
            or orientation not in (0, 1)
        )
        blobs = []
        if not verbatim:
            blobs.append(_save(
                decoded, output_format, vision_size, flatten=not vision_keeps_alpha,
                icc=icc, lossless=lossless, quality=params["jpeg_quality"],
            ))

        # A second rendition when the area cap actually binds, or when the
        # vision rendition kept its alpha: a dark-mode screenshot with a
        # transparent background otherwise reaches Tesseract as whatever the
        # RGB channels hold under the alpha, frequently black on black.
        separate_ocr = ocr_size != vision_size or vision_keeps_alpha
        if separate_ocr:
            blobs.append(_save(
                decoded, output_format, ocr_size, flatten=True,
                icc=icc, lossless=lossless, quality=params["jpeg_quality"],
            ))
        return {
            "source_format": source_format,
            "output_format": output_format,
            "frames": frames,
            "size": list(decoded.size),
            "vision_size": list(vision_size),
            "ocr_size": list(ocr_size),
            "verbatim": verbatim,
            "separate_ocr": separate_ocr,
        }, blobs


def _save(decoded, output_format: str, size, *, flatten, icc, lossless, quality) -> bytes:
    """One rendition at `size`, in `output_format`."""
    from PIL import Image

    prepared = _to_output_mode(decoded, output_format, flatten=flatten)
    if prepared.size != tuple(size):
        prepared = prepared.resize(size, Image.Resampling.LANCZOS)

    kwargs: dict = {}
    icc = _icc_for(icc, decoded, output_format, flatten=flatten)
    if icc:
        kwargs["icc_profile"] = icc
    if output_format == "JPEG":
        kwargs.update(quality=quality, optimize=True)
    elif output_format == "PNG":
        kwargs["optimize"] = True
    elif output_format == "WEBP":
        # Match the source's own compression rather than always writing
        # lossless. Encoding a *lossy* WebP photo losslessly inflates it about
        # thirtyfold on the same pixels (measured 21 KB at quality 85 against
        # 637 KB lossless), which alone cuts a send's capacity from twenty
        # images to nine against the encoded-byte budget. A lossless screenshot
        # re-encoded lossily gets ringing on every glyph edge, and it is the
        # OCR rendition that then reads it.
        if lossless:
            kwargs["lossless"] = True
        else:
            kwargs["quality"] = quality
    return _encode(prepared, output_format, **kwargs)


def _target_mode(decoded, output_format: str, *, flatten: bool) -> str:
    """The mode a rendition will be written in, decided in one place.

    Named separately from the conversion below because the ICC decision needs
    the answer without doing the work.
    """
    if _has_alpha(decoded) and not flatten and output_format in ("PNG", "WEBP"):
        return "RGBA"
    if output_format in ("PNG", "JPEG") and decoded.mode in ("L", "1", "I;16", "I"):
        # A grayscale scan stays grayscale rather than tripling its decoded
        # buffer for the resize and forfeiting its grayscale ICC profile for
        # nothing. WebP stays out: it has no native grayscale.
        return "L"
    return "RGB"


def _to_output_mode(decoded, output_format: str, *, flatten: bool):
    """Normalize the mode *before* any resize, which is load-bearing.

    `Image.resize` silently replaces the resampling filter with NEAREST for
    modes "P" and "1", so a palette GIF or a bilevel scan reaching the resize
    in its own mode is downscaled by point sampling.
    """
    from PIL import Image

    mode = _target_mode(decoded, output_format, flatten=flatten)

    if _has_alpha(decoded) and mode != "RGBA":
        rgba = decoded.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.split()[3])
        return flat if mode == "RGB" else flat.convert(mode)
    if decoded.mode == mode:
        return decoded
    return decoded.convert(mode)


def _webp_is_lossless(data: bytes) -> bool:
    """Whether a WebP file holds a lossless bitstream.

    Pillow does not report this — `Image.open(...).info` is identical for both
    — and the difference is thirtyfold in the output, so it is read off the
    container: a RIFF chunk of `VP8L` is lossless, `VP8 ` is lossy, and `VP8X`
    is an extended header whose real bitstream chunk follows it.

    Defaults to lossy when the chunks do not say, which is the safe direction:
    guessing lossy costs a mild quality loss, while guessing lossless costs an
    order of magnitude of the byte budget and evicts other images from the send
    outright.
    """
    head = data[:4096]
    if head[:4] != b"RIFF" or head[8:12] != b"WEBP":
        return False

    offset = 12
    while offset + 8 <= len(head):
        fourcc = head[offset : offset + 4]
        if fourcc == b"VP8L":
            return True
        if fourcc == b"VP8 ":
            return False
        size = int.from_bytes(head[offset + 4 : offset + 8], "little")
        # Chunks are padded to an even length.
        offset += 8 + size + (size & 1)
    return False


def _icc_for(icc, decoded, output_format: str, *, flatten: bool):
    """The profile to write with this rendition, or None if it no longer fits."""
    if not icc:
        return None
    target = _target_mode(decoded, output_format, flatten=flatten)
    return icc if _icc_still_applies(decoded.mode, target) else None


def _icc_still_applies(source_mode: str, target_mode: str) -> bool:
    """Whether the source's ICC profile still describes the rendition.

    A profile characterizes a colour space, not a file, so carrying one across
    a conversion that changed the space is worse than dropping it: a CMYK scan
    converted to RGB would ship its CMYK profile on an RGB JPEG, and every
    colour-managed consumer renders that wrong. Alpha is not a colour space, so
    RGBA to RGB keeps it; grayscale to RGB does not.
    """
    return _MODE_FAMILY.get(source_mode, source_mode) == _MODE_FAMILY.get(
        target_mode, target_mode
    )


def _fit_long_edge(size, max_edge: int) -> tuple[int, int]:
    width, height = size
    if max(width, height) <= max_edge:
        return (width, height)
    scale = max_edge / max(width, height)
    return (max(1, int(width * scale)), max(1, int(height * scale)))


def _fit_area(size, max_area: int) -> tuple[int, int]:
    width, height = size
    if width * height <= max_area:
        return (width, height)
    scale = math.sqrt(max_area / (width * height))
    return (max(1, int(width * scale)), max(1, int(height * scale)))


def _has_alpha(image) -> bool:
    # "La" and "RGBa" are the premultiplied forms. They matter beyond
    # completeness: Pillow refuses every conversion out of "La", so an image in
    # that mode missing from this list takes the plain-convert path and comes
    # back to the user as "it could not be prepared (ValueError)" rather than
    # being flattened.
    return image.mode in ("RGBA", "LA", "PA", "La", "RGBa") or "transparency" in image.info


def _frame_count(image) -> int:
    try:
        return int(getattr(image, "n_frames", 1) or 1)
    except Exception:  # pragma: no cover - decoder dependent
        return 1


# --------------------------------------------------------------------------
# the other pictures
# --------------------------------------------------------------------------


def outbound(data: bytes, params: dict) -> tuple[dict, list[bytes]]:
    """A metadata-free copy for a WhatsApp send (`transport/whatsapp/outbound_media`).

    A PNG stays a PNG, since a screenshot or a chart takes JPEG ringing on every
    edge; anything else becomes a JPEG unless it carries transparency.
    """
    from PIL import Image, ImageOps

    from istota.lib.image_formats import IMAGE_FORMATS

    edge, cap = params["max_edge"], params["max_bytes"]
    with Image.open(io.BytesIO(data), formats=IMAGE_FORMATS) as opened:
        _check_pixels(opened.size, params["max_pixels"])
        # Scaled before anything else touches the pixels: `thumbnail` decodes a
        # JPEG at a reduced scale, so a 50 MP photo is never held whole. The
        # transpose after it still reads the orientation, which the resize
        # leaves in `info`.
        opened.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        picture = ImageOps.exif_transpose(opened)
    alpha = picture.mode in ("RGBA", "LA", "PA") or (
        picture.mode == "P" and "transparency" in picture.info
    )
    picture = picture.convert("RGBA" if alpha else "RGB")
    # Cleared rather than trusted to stay behind: some Pillow writers fall back
    # to `info` (PNG takes its EXIF and ICC from there), and nothing from the
    # source's metadata is meant to reach the copy.
    picture.info = {}
    fields = {"size": list(picture.size), "output_format": "PNG"}
    if params["png"] or alpha:
        encoded = _encode(picture, "PNG", optimize=True)
        if len(encoded) <= cap:
            return fields, [encoded]
        if alpha:
            raise Refused("over_cap")
    encoded = _encode(picture, "JPEG", optimize=True, quality=params["jpeg_quality"])
    if len(encoded) > cap:
        raise Refused("over_cap")
    return {**fields, "output_format": "JPEG"}, [encoded]


def avatar(data: bytes, params: dict) -> tuple[dict, list[bytes]]:
    """A square WebP profile picture (`webui/avatars`)."""
    from PIL import Image, ImageOps

    edge = params["edge"]
    with _open(data) as img:
        _check_pixels(img.size, params["max_pixels"])
        fmt = (img.format or "").upper()
        if fmt not in params["formats"]:
            raise Refused("unsupported_format", format=fmt)
        if fmt == "JPEG":
            # Ask libjpeg to downsample at decode time, so a large photograph
            # does not fully decode into RAM before being thumbnailed.
            img.draft("RGB", (edge, edge))
        img = ImageOps.exif_transpose(img)

        # The mode is normalized before the resize for `_to_output_mode`'s
        # reason, and it puts the alpha flatten at full resolution, which is
        # where it belongs: downscaling RGBA first bleeds the colour under
        # transparent pixels into the edges, since Pillow does not premultiply.
        if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
            # Flatten onto white. WebP transparency over the two themes'
            # different surfaces reads as a hole.
            img = img.convert("RGBA")
            flat = Image.new("RGB", img.size, (255, 255, 255))
            flat.paste(img, mask=img.split()[3])
            img = flat
        elif img.mode not in ("RGB", "L"):
            img = img.convert("RGB")

        # A centre crop to square, not a letterbox: every render site is a
        # square box, and a letterboxed portrait in a 33px chip is unreadable.
        img = ImageOps.fit(
            img, (edge, edge), Image.Resampling.LANCZOS, centering=(0.5, 0.5),
        )

        # `exif_transpose` writes the source EXIF back onto its result and
        # `resize` copies `info` forward. Whether the WebP writer reads them
        # from `info` is Pillow's to change, and the failure mode of trusting it
        # is a photograph's GPS coordinates served to every co-member.
        for key in ("exif", "icc_profile", "xmp", "XML:com.adobe.xmp"):
            img.info.pop(key, None)
        return {}, [_encode(img, "WEBP", quality=params["quality"], method=params["method"])]


def resize(data: bytes, params: dict) -> tuple[dict, list[bytes]]:
    """A browser capture at another size, in its own format (`skills/browse`).

    A palette or bilevel image is resampled nearest-neighbour instead of
    Lanczos, since Lanczos on an indexed mode either loses the palette or
    refuses, and keeping the mode is what lets the result be saved back in its
    own format.
    """
    from PIL import Image

    from istota.lib.image_formats import IMAGE_FORMATS

    with Image.open(io.BytesIO(data), formats=IMAGE_FORMATS) as image:
        resample = (
            Image.Resampling.NEAREST
            if image.mode in ("P", "1")
            else Image.Resampling.LANCZOS
        )
        return {}, [_encode(image.resize(tuple(params["size"]), resample), image.format or "PNG")]


def clip(data: bytes, params: dict) -> tuple[dict, list[bytes]]:
    """Frames of a GIF-as-MP4 tiled into one JPEG (`lib/gif_frames`)."""
    try:
        import av
    except ImportError:
        raise Refused("decoder_missing") from None
    from istota.lib import gif_frames

    try:
        sheet = gif_frames.tile(lambda: av.open(io.BytesIO(data), mode="r"))
    except gif_frames.ClipRefused as exc:
        raise Refused("clip", reason=exc.code) from None
    return {"size": list(sheet.size)}, [_encode(sheet, "JPEG", quality=85)]


def ocr(data: bytes, params: dict) -> tuple[dict, list[bytes]]:
    """What Tesseract reads: the word table's text and confidence, or the plain text."""
    from istota.lib import ocr_leaf

    lang = _language_argument(params.get("languages"))
    if ocr_leaf.pytesseract is None:
        raise Refused("ocr_missing")
    with _open(data) as opened:
        # pytesseract saves the image under its own format and refuses these
        # two. A copy has no `format`, so it is saved as PNG, with its mode and
        # transparency kept.
        image = opened.copy() if opened.format in ("HEIF", "MPO") else opened
        try:
            if params["words"]:
                return ocr_leaf.read_words(image, preprocess=params["preprocess"], lang=lang), []
            return {"text": ocr_leaf.read_text(image, lang=lang)}, []
        except ocr_leaf.pytesseract.TesseractNotFoundError:
            raise Refused("tesseract_missing") from None
        except ocr_leaf.pytesseract.TesseractError:
            raise Refused("tesseract_failed") from None


def _language_argument(codes) -> str | None:
    """Tesseract's `-l` value for a list of codes, None for none.

    The parent picks them from the installed ones; this holds them to a shape
    that cannot be anything but a name (ISSUE-1522).
    """
    if codes is None or codes == []:
        return None
    if (
        not isinstance(codes, list)
        or len(codes) > MAX_LANGUAGE_CODES
        or not all(isinstance(code, str) and LANGUAGE_CODE.fullmatch(code) for code in codes)
    ):
        raise Refused("request")
    return "+".join(codes)


def _encode(picture, output_format: str, **options) -> bytes:
    out = io.BytesIO()
    picture.save(out, output_format, **options)
    return out.getvalue()


# --------------------------------------------------------------------------
# the protocol
# --------------------------------------------------------------------------

OPERATIONS = {
    "render": render, "outbound": outbound, "avatar": avatar, "resize": resize,
    "clip": clip, "ocr": ocr,
}


def pack(header: dict, *blobs: bytes) -> bytes:
    raw = json.dumps(header, separators=(",", ":")).encode("ascii")
    return b"".join((len(raw).to_bytes(4, "big"), raw, *blobs))


def unpack(raw: bytes) -> tuple[dict, memoryview]:
    """The header and what follows it. Raises `ValueError` on anything else."""
    length = int.from_bytes(raw[:4], "big")
    if len(raw) < 4 or len(raw) - 4 < length:
        raise ValueError("short message")
    header = json.loads(raw[4 : 4 + length].decode("ascii"))
    if not isinstance(header, dict):
        raise ValueError("not an object")
    return header, memoryview(raw)[4 + length :]


def _failure(error: str, name: str = "", **fields) -> bytes:
    return pack({"ok": False, "error": error, "name": name, "fields": fields})


def serve(op: str, raw: bytes) -> bytes:
    """The answer to one request. Never raises for anything an image can do."""
    try:
        params, data = unpack(raw)
        operation = OPERATIONS[op]
    except (ValueError, KeyError, RecursionError):
        return _failure("request")
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:
        return _failure("decoder_missing")
    try:
        fields, blobs = operation(bytes(data), params)
    except Refused as exc:
        return _failure(exc.error, **exc.fields)
    except UnidentifiedImageError:
        return _failure("unidentified", "UnidentifiedImageError")
    except Image.DecompressionBombError:
        # Pillow raises this above roughly 179 MP, whatever ceiling the caller
        # named. By name, so the very largest declared images are refused for
        # having too many pixels rather than reported as corrupt.
        return _failure("bomb", "DecompressionBombError")
    except MemoryError:
        return _failure("memory", "MemoryError")
    except Exception as exc:  # noqa: BLE001 - any decoder failure is an answer
        return _failure("failed", type(exc).__name__)
    return pack(
        {"ok": True, "fields": fields, "blobs": [len(blob) for blob in blobs]}, *blobs,
    )


def _limit(op: str, deadline: int) -> None:
    # The default SIGALRM disposition ends the process even inside a decoder's
    # C code, so a child whose parent died still exits.
    signal.alarm(deadline)
    if not sys.platform.startswith("linux"):
        return
    import resource

    memory = MEMORY_BYTES[op]
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_BYTES, FILE_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def main(argv: list[str] | None = None) -> int:
    op, deadline = sys.argv[1:] if argv is None else argv
    _limit(op, max(1, int(deadline)))
    answer = serve(op, sys.stdin.buffer.read())
    sys.stdout.buffer.write(answer)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
