"""Which formats an image is opened as.

`Image.open` tries every decoder Pillow has unless it is given `formats=`, and
Pillow has some forty, most for files nobody sends. Each call site passes the
list here; `tests/test_image_formats.py` fails on one that does not. It covers
`image_attachments.IMAGE_EXTENSIONS`. A multi-picture phone photo (MPO) opens
as JPEG and needs no name of its own.
"""

import logging

logger = logging.getLogger("istota.image_formats")

__all__ = ["IMAGE_FORMATS", "openable_formats"]

#: What Pillow decodes itself. `ocr_leaf.IMAGE_FORMATS` is a copy, held equal by a test.
IMAGE_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "BMP", "TIFF")


def openable_formats() -> tuple[str, ...]:
    """`IMAGE_FORMATS`, plus HEIF where pillow-heif is installed.

    Registers its opener. That writes to dicts global to the process; it is
    idempotent and each write is atomic, so any thread may call it.
    """
    from PIL import Image

    try:
        import pillow_heif  # type: ignore[import-not-found]

        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("HEIF opener unavailable: %s", type(exc).__name__)
    # Pillow raises KeyError for a format nothing is registered under.
    return (*IMAGE_FORMATS, "HEIF") if "HEIF" in Image.OPEN else IMAGE_FORMATS
