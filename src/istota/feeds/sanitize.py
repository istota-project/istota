"""HTML sanitization for feed entry content.

``nh3`` does the sanitising, through :mod:`istota.lib.html_clean`. Without it
(an install lacking the ``feeds`` extra) no HTML is kept at all: the body is
reduced to escaped text, because a regex blacklist cannot be made safe
(ISSUE-780).
"""

from __future__ import annotations

import html as html_module
import re
from functools import lru_cache
from urllib.parse import parse_qs, urlparse

from istota.lib.html_clean import HAS_NH3 as _HAS_NH3
from istota.lib.html_clean import clean_html, drop_raw_text_elements


# Tags safe to keep in feed content. Tightening over time is fine, but
# loosening warrants a review.
ALLOWED_TAGS = [
    "a", "abbr", "b", "blockquote", "br", "caption", "cite", "code",
    "dd", "del", "details", "div", "dl", "dt", "em", "figcaption",
    "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img",
    "ins", "kbd", "li", "mark", "ol", "p", "picture", "pre", "q", "s",
    "samp", "small", "source", "span", "strong", "sub", "summary", "sup",
    "table", "tbody", "td", "tfoot", "th", "thead", "time", "tr", "u",
    "ul", "video",
]

ALLOWED_ATTRS = {
    "a": ["href", "title", "rel"],
    "abbr": ["title"],
    "img": ["src", "alt", "title", "loading", "srcset", "sizes"],
    "source": ["src", "srcset", "type", "media"],
    # `loop`/`muted` describe how a clip plays once started and are how a
    # GIF-as-mp4 is authored; they carry no risk. `autoplay` is deliberately
    # absent — a grid of cards that all start playing on scroll is a different
    # thing from letting the reader play one. `width`/`height` stay out too:
    # the card and the reader bound a video with CSS, and a stored width is
    # what made a clip run off the side of its container.
    "video": ["src", "controls", "poster", "preload", "playsinline", "loop", "muted"],
    "time": ["datetime"],
    "th": ["scope"],
}

# Allowed in every URL attribute. `data:` is here for the media tags only;
# `_filter_attribute` keeps it off a link.
ALLOWED_PROTOCOLS = ["http", "https", "mailto", "data"]

# Set by being there, whatever their value.
_BOOLEAN_ATTRS = frozenset({"controls", "playsinline", "loop", "muted"})

LINK_PROTOCOLS = frozenset({"http", "https", "mailto"})
MEDIA_PROTOCOLS = frozenset(ALLOWED_PROTOCOLS)

# What a browser ignores inside a URL scheme (C0 controls, space, DEL), and
# what an older or laxer one might: C1 controls, any other space, a backtick,
# the replacement character.
_URL_IGNORED_RE = re.compile(r"[\x00-\x20\x7f-\xa0\s`\ufffd]+")


def _scheme_allowed(value: str, protocols: frozenset[str]) -> bool:
    """Whether an address is relative or uses one of ``protocols``.

    nh3 hands the value over decoded. It is decoded once more, so that an
    address escaped twice is judged by what it would turn into.
    """
    normalized = _URL_IGNORED_RE.sub("", html_module.unescape(value)).lower()
    scheme, sep, _ = normalized.partition(":")
    if not sep or any(ch in scheme for ch in "/?#"):
        return True
    return scheme in protocols


_SRCSET_ADDRESS_RE = re.compile(r"[\s,]*(\S+)")


def _srcset_candidates(value: str) -> list[str]:
    """The candidates of a ``srcset``, split as a browser splits them.

    Each is an address and its descriptors, up to a comma outside parentheses.
    The address may hold commas of its own, as a ``data:`` URL does.
    """
    candidates = []
    pos = 0
    while True:
        address = _SRCSET_ADDRESS_RE.match(value, pos)
        if address is None:
            return candidates
        pos = address.end()
        if not address.group(1).endswith(","):
            in_parens = False
            while pos < len(value) and (in_parens or value[pos] != ","):
                if value[pos] in "()":
                    in_parens = value[pos] == "("
                pos += 1
        candidate = value[address.start(1):pos].strip().rstrip(",")
        if candidate:
            candidates.append(candidate)


def _allowed_srcset(value: str) -> str | None:
    """``value`` without the candidates whose address may not be loaded."""
    candidates = _srcset_candidates(value)
    # "10:30.jpg" is a file name: a scheme starts with a letter.
    kept = [
        c for c in candidates
        if c[0].isdigit() or _scheme_allowed(c, MEDIA_PROTOCOLS)
    ]
    if len(kept) == len(candidates):
        return value
    return ", ".join(kept) or None


def _filter_attribute(tag: str, name: str, value: str) -> str | None:
    """The value to keep, or None. nh3 has already applied the allowlists."""
    if name == "srcset":
        return _allowed_srcset(value)
    if name == "href":
        return value if _scheme_allowed(value, LINK_PROTOCOLS) else None
    if name in ("src", "poster"):
        return value if _scheme_allowed(value, MEDIA_PROTOCOLS) else None
    if name in _BOOLEAN_ATTRS:
        return ""
    return value


def sanitize_html(html: str | None) -> str | None:
    """Sanitise HTML for storage and for serving. Returns None for empty input.

    Without nh3 the result is escaped text with no markup at all.
    """
    if not html:
        return None
    if not _HAS_NH3:
        return _text_only(html)
    if len(html) > _CACHED_BODY_MAX_CHARS:
        return _clean(html)
    return _clean_cached(html)


# The feeds API re-sanitises every stored body it serves, and the web
# reader's page of entries is mostly the bodies its last request served.
# Large bodies (inline `data:` media) stay out so the cache stays small.
_CACHED_BODY_MAX_CHARS = 64 * 1024


@lru_cache(maxsize=256)
def _clean_cached(html: str) -> str:
    return _clean(html)


def _clean(html: str) -> str:
    cleaned = clean_html(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        url_schemes=ALLOWED_PROTOCOLS,
        attribute_filter=_filter_attribute,
    )
    return _drop_leading_blanks(_ensure_video_controls(cleaned))


_LEADING_TAG_RE = re.compile(r'<(/?)([a-z][a-z0-9]*)(?:"[^"]*"|[^">])*>')
# Blank to a reader: spaces, and what mail pads its preview line with.
_LEADING_BLANK_RE = re.compile(r"(?:&nbsp;|[\s\u00ad\u034f\u200b-\u200d\u2060\ufeff])+")
# Media, a rule, a table and preformatted text are content even when empty.
_LEADING_WRAPPERS = frozenset({
    "a", "abbr", "b", "blockquote", "cite", "code", "del", "div", "em", "figcaption",
    "figure", "h1", "h2", "h3", "h4", "h5", "h6", "i", "ins", "li", "mark", "ol", "p",
    "q", "s", "small", "span", "strong", "sub", "sup", "time", "u", "ul",
})


def _drop_leading_blanks(html: str) -> str:
    """Take out the spaces, line breaks and empty elements a body begins with.

    A card shows only the first lines, and a mail often opens with several
    empty ones. Works on nh3's output, so the tags are lower case and closed.
    """
    # The opening tags met so far; the ones still here stand before content.
    opened: list[tuple[str, str]] = []
    pos = 0
    while pos < len(html):
        blank = _LEADING_BLANK_RE.match(html, pos)
        if blank:
            pos = blank.end()
            continue
        tag = _LEADING_TAG_RE.match(html, pos)
        if tag is None:
            break
        closing, name = tag.groups()
        if closing:
            if not opened or opened[-1][0] != name:
                break
            opened.pop()
        elif name in _LEADING_WRAPPERS:
            opened.append((name, tag[0]))
        elif name != "br":
            break
        pos = tag.end()
    return "".join(tag for _, tag in opened) + html[pos:]


_VIDEO_TAG_RE = re.compile(r"<video\b([^>]*)>", re.IGNORECASE)
_CONTROLS_ATTR_RE = re.compile(r"(?:^|\s)controls(?:[\s=]|$)", re.IGNORECASE)


def _ensure_video_controls(html: str) -> str:
    """Give every ``<video>`` a way to be started.

    A clip is routinely authored as an autoplaying muted loop with no
    controls — a GIF-as-mp4 is not meant to look like a video player. Our
    allowlist drops ``autoplay``, so left alone that markup stores as a tag
    nothing can start: a dead black box in the card and the reader.

    Runs after sanitisation, so it only ever sees tags the allowlist already
    passed — escaped ``&lt;video&gt;`` in prose is text by then and does not
    match. ``controls=""`` is how nh3 writes it, so cleaning a stored body
    again changes nothing.
    """
    def _add(match: re.Match) -> str:
        attrs = match.group(1)
        if _CONTROLS_ATTR_RE.search(attrs):
            return match.group(0)
        return f'<video controls=""{attrs}>'

    return _VIDEO_TAG_RE.sub(_add, html)


def _text_only(html: str) -> str | None:
    """The body as escaped text, for an install without nh3."""
    text = html_to_text(drop_raw_text_elements(html))
    if not text:
        return None
    return html_module.escape(text, quote=False)


def html_to_text(html: str | None) -> str | None:
    """Crude HTML-to-text extraction for content_text. Used when feed
    sources only give HTML.

    The result is plain text, so character references are decoded
    (ISSUE-957). Tags go first: an escaped ``&lt;b&gt;`` is text, not markup.
    """
    if not html:
        return None
    text = re.sub(r"<[^>]+>", " ", html)
    text = html_module.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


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
