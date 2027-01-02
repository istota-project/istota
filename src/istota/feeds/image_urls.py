"""Which pictures a feed body names, which of them are the same picture, and
what is stored of a post once its lead picture is taken out."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NamedTuple
from urllib.parse import parse_qs, urlparse

from istota.feeds.models import http_image_url
from istota.reading.sanitize import html_to_text


_IMG_SRC_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)


def extract_images(html: str | None) -> list[str]:
    """Pull all ``<img src="...">`` URLs out of HTML in document order."""
    if not html:
        return []
    return _IMG_SRC_RE.findall(html)


# -- image de-duplication -----------------------------------------------------
#
# Feeds routinely reference the same picture more than once: the Guardian
# emits several ``<media:content>`` variants of one photo at different widths
# (``?width=140`` … ``?width=700``), and WordPress feeds (PetaPixel) embed the
# lead image in the article body while also surfacing it as the hero. The
# helpers below let the RSS poller collapse resolution variants and drop the
# hero copy from the body without touching genuine inline images.

# Query params that only vary the rendered size/signature of an image, never
# its identity. Two URLs that share a path and differ only in these are the
# same image.
_RESIZE_QUERY_KEYS = frozenset(
    {
        "width", "w", "height", "h", "quality", "q", "dpr", "fit", "auto",
        "s", "sig", "signature", "crop", "resize", "size", "fm", "format",
    }
)

_IMG_EXT_RE = re.compile(r"\.(jpe?g|png|gif|webp|avif|bmp|svg|tiff?)$", re.IGNORECASE)

# Tumblr's NPF media URLs put the rendered size in the *path*, not the query,
# and serve the same file from numbered CDN shards:
#
#   https://64.media.tumblr.com/<media-key>/<post-key>-NN/s500x750/<hash>.jpg
#          └ shard                                        └ size    └ content hash
#
# Neither the shard nor the size changes which picture it is, so both are
# normalised away. The filename is a content hash, which is what actually
# identifies the image (ISSUE-162).
_TUMBLR_MEDIA_HOST_RE = re.compile(r"^(?:\d+\.)?media\.tumblr\.com$", re.IGNORECASE)
_TUMBLR_SIZE_SEGMENT_RE = re.compile(r"^s(\d+)x(\d+)$", re.IGNORECASE)


def _tumblr_identity(netloc: str, path: str) -> str:
    """Canonical ``media.tumblr.com`` path with the size segment removed."""
    segments = [
        seg for seg in path.split("/") if not _TUMBLR_SIZE_SEGMENT_RE.match(seg)
    ]
    return "media.tumblr.com" + "/".join(segments)


def image_identity(url: str) -> str:
    """A dedup key that treats resolution variants of one image as equal.

    For a URL whose path ends in an image extension, the identity is
    ``netloc + path`` — the query string (width, quality, CDN signature) is
    ignored, so ``…/3049.jpg?width=140`` and ``…/3049.jpg?width=700`` collapse.
    Tumblr media URLs additionally drop the CDN shard and the ``/sWxH/`` size
    segment, which are the two axes a reblogged photo varies on.
    For anything else (e.g. ``image.php?id=1``) the full URL is the identity,
    so images distinguished purely by query are not wrongly merged.
    """
    if not url:
        return url
    parsed = urlparse(url)
    if _TUMBLR_MEDIA_HOST_RE.match(parsed.netloc):
        return _tumblr_identity(parsed.netloc, parsed.path)
    if _IMG_EXT_RE.search(parsed.path):
        return f"{parsed.netloc}{parsed.path}"
    return url


def _url_width(url: str) -> int:
    """Best-effort pixel width for an image URL (0 when unknown).

    Reads a resize query param (``width=`` / ``w=``) or, for tumblr media
    URLs, the ``/sWxH/`` path segment — so the largest rendition wins when
    variants of one photo collapse.
    """
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    for key in ("width", "w"):
        values = query.get(key)
        if values:
            try:
                return int(values[0])
            except (ValueError, TypeError):
                continue
    if _TUMBLR_MEDIA_HOST_RE.match(parsed.netloc):
        for seg in parsed.path.split("/"):
            match = _TUMBLR_SIZE_SEGMENT_RE.match(seg)
            if match:
                return int(match.group(1))
    return 0


def dedupe_image_variants(urls: list[str]) -> list[str]:
    """Collapse resolution variants of the same image, keeping the widest.

    Order is preserved by first occurrence of each distinct image. Within a
    group of variants the widest (largest ``width=``/``w=``) URL wins, so the
    hero renders at the best available resolution.
    """
    best: dict[str, tuple[int, str]] = {}
    order: list[str] = []
    for url in urls:
        ident = image_identity(url)
        width = _url_width(url)
        if ident not in best:
            best[ident] = (width, url)
            order.append(ident)
        elif width > best[ident][0]:
            best[ident] = (width, url)
    return [best[ident][1] for ident in order]


_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_SRC_ATTR_RE = re.compile(r'src\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_EMPTY_ANCHOR_RE = re.compile(r"<a\b[^>]*>\s*</a>", re.IGNORECASE)
_EMPTY_WRAPPER_RE = re.compile(
    r"<(p|figure|picture|div|span)\b[^>]*>\s*</\1>", re.IGNORECASE
)
# A no-break space beside a removed image counts as empty. One in a block of its
# own is the author's spacing and stays.
_REMOVED = "\x00"
_REMOVED_BESIDE_SPACE_RE = re.compile(
    r"(?<=>)(?:\s|&nbsp;)*\x00(?:\s|&nbsp;|\x00)*(?=</)"
)


def remove_images(html: str | None, urls: list[str]) -> str | None:
    """Remove ``<img>`` tags whose src matches any URL in ``urls``.

    Matching is by :func:`image_identity`, so a body image is dropped even if
    it's stored at a different resolution than the hero. Only the listed
    images are removed — every other inline image stays put. Wrapper elements
    (``<a>``, ``<p class="feature-image">``, ``<figure>``) left empty by the
    removal are cleaned up so no dangling link or blank block remains.
    """
    if not html or not urls:
        return html
    targets = {image_identity(u) for u in urls}

    def _strip(match: re.Match) -> str:
        tag = match.group(0)
        src = _SRC_ATTR_RE.search(tag)
        if src and image_identity(src.group(1)) in targets:
            return _REMOVED
        return tag

    out = _IMG_TAG_RE.sub(_strip, html)
    out = _REMOVED_BESIDE_SPACE_RE.sub("", out).replace(_REMOVED, "")
    # Collapse wrappers our removal emptied; loop for nesting (a → p → figure).
    for _ in range(3):
        collapsed = _EMPTY_ANCHOR_RE.sub("", out)
        collapsed = _EMPTY_WRAPPER_RE.sub("", collapsed)
        if collapsed == out:
            break
        out = collapsed
    return out


# -- what is stored -----------------------------------------------------------


class BodyFields(NamedTuple):
    content_html: str | None
    content_text: str | None
    image_urls: list[str]


def stored_fields(html: str | None, media_images: Sequence[str] = ()) -> BodyFields:
    """What is stored of a sanitized body: its lead image is taken out.

    Hero/gallery images are the lead image (the first one embedded in the body)
    plus ``media_images``, which a feed sends beside the body. We deliberately
    take only the *lead* body image, not every inline image, so images the
    author placed mid-article stay in the body. Resolution variants of one image
    (e.g. the Guardian's ?width=140/460/700) collapse to the widest.
    """
    body_images = extract_images(html)

    # Only a lead image the hero can show is hoisted; any other (a `data:`
    # src the sanitizer admitted) stays in the body rather than vanishing.
    lead = http_image_url(body_images[0]) if body_images else None
    lead_body_image = [lead] if lead else []
    image_urls = dedupe_image_variants([*lead_body_image, *media_images])

    # Drop the hero image(s) from the body so the reader doesn't paint it twice
    # (once as the hero, once at the top of the excerpt). Only images promoted
    # to image_urls are removed; every other inline image is preserved.
    # The raw lead spelling goes in too: an extensionless `//` src keys on the
    # full URL, so its https form alone would not match the body copy.
    hoisted_raw = [body_images[0]] if lead else []
    html = remove_images(html or None, image_urls + hoisted_raw)
    return BodyFields(html, html_to_text(html), image_urls)
