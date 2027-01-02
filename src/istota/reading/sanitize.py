"""HTML sanitization for feed posts and mail.

``nh3`` does the sanitising, through :mod:`istota.lib.html_clean`. Without it
(an install lacking the ``feeds`` extra) no HTML is kept at all: the body is
reduced to escaped text, because a regex blacklist cannot be made safe
(ISSUE-780).
"""

from __future__ import annotations

import html as html_module
import re
from dataclasses import dataclass
from functools import lru_cache

from istota.lib.html_clean import HAS_NH3 as _HAS_NH3
from istota.lib.html_clean import ImageUrl, clean_html, drop_raw_text_elements, map_images


# Tags safe to keep in a body. Tightening over time is fine, but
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
# Which way the text runs. On blocks only, and only as `_DIRECTIONS`.
for _tag in (
    "blockquote", "caption", "dd", "details", "div", "dl", "dt", "figcaption",
    "figure", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ol", "p", "pre",
    "summary", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
):
    ALLOWED_ATTRS.setdefault(_tag, []).append("dir")

# Allowed in every URL attribute. `data:` is here for the media tags only;
# `_filter_attribute` keeps it off a link.
ALLOWED_PROTOCOLS = ["http", "https", "mailto", "data"]

# Set by being there, whatever their value.
_BOOLEAN_ATTRS = frozenset({"controls", "playsinline", "loop", "muted"})
_DIRECTIONS = frozenset({"rtl", "ltr", "auto"})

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
    if name == "dir":
        direction = value.strip().lower()
        return direction if direction in _DIRECTIONS else None
    return value


_CID = frozenset({"cid"})


def filter_attribute_of_mail(tag: str, name: str, value: str) -> str | None:
    """`_filter_attribute`, with ``cid:`` for the pictures."""
    if tag == "img" and name == "src" and _scheme_allowed(value, _CID):
        return value
    return _filter_attribute(tag, name, value)


def sanitize_html(html: str | None, *, keep_cid: bool = False) -> str | None:
    """Sanitise HTML for storage and for serving. Returns None for empty input.

    ``keep_cid`` leaves a picture its ``cid:`` address, for :func:`map_pictures`
    to ask about. Without nh3 the result is escaped text with no markup at all.
    """
    if not html:
        return None
    if not _HAS_NH3:
        return text_only(html)
    if len(html) > _CACHED_BODY_MAX_CHARS:
        return _clean(html, keep_cid)
    return _clean_cached(html, keep_cid)


# The feeds API re-sanitises every stored body it serves, and the web
# reader's page of entries is mostly the bodies its last request served.
# Large bodies (inline `data:` media) stay out so the cache stays small.
_CACHED_BODY_MAX_CHARS = 64 * 1024


@lru_cache(maxsize=256)
def _clean_cached(html: str, keep_cid: bool) -> str:
    return _clean(html, keep_cid)


def _clean(html: str, keep_cid: bool = False) -> str:
    if is_tangled(html):
        return text_only(html) or ""
    cleaned = clean_html(
        html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        url_schemes=[*ALLOWED_PROTOCOLS, *(_CID if keep_cid else ())],
        attribute_filter=filter_attribute_of_mail if keep_cid else _filter_attribute,
    )
    return _drop_leading_blanks(_ensure_video_controls(cleaned))


def map_pictures(html: str, image_url: ImageUrl) -> tuple[str, int]:
    """A sanitized body with its pictures' addresses replaced, and how many are
    blocked, as ``html_clean.map_images``. A blocked one that has no description
    to show in its place is taken out, with whatever held nothing else. Needs nh3."""
    mapped, blocked = map_images(
        html, image_url,
        tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, url_schemes=ALLOWED_PROTOCOLS,
    )
    return _without_unnamed_pictures(mapped) if blocked else mapped, blocked


_ALT_RE = re.compile(r' alt="([^"]*)"')


def has_description(alt: str) -> bool:
    """Whether ``alt`` says something. Dots and numbers stand for a picture as
    little as an empty one."""
    return any(character.isalpha() for character in html_module.unescape(alt))


_PIECE_RE = re.compile(r"<(/?)([a-z][a-z0-9]*)[^>]*>|[^<]+|<")
_VOID = frozenset({"br", "hr", "img", "source"})
_KEPT_EMPTY = frozenset({"table", "thead", "tbody", "tfoot", "tr", "td", "th"})


@dataclass
class _Opened:
    place: int
    is_filled: bool
    held_picture: bool = False


def _without_unnamed_pictures(html: str) -> str:
    """Works on nh3's output, in which every tag is closed and ``<`` stands in no
    text and no value."""
    out: list[str] = []
    opened = [_Opened(0, True)]
    for piece in _PIECE_RE.finditer(html):
        name = piece[2]
        out.append(piece[0])
        if name == "img" and ' src="' not in piece[0]:
            alt = _ALT_RE.search(piece[0])
            if not alt or not has_description(alt[1]):
                out.pop()
                opened[-1].held_picture = True
                continue
        if name is None or name in _VOID:
            opened[-1].is_filled = opened[-1].is_filled or bool(name or piece[0].strip())
        elif not piece[1]:
            opened.append(_Opened(len(out) - 1, name in _KEPT_EMPTY))
        elif len(opened) > 1:
            closed = opened.pop()
            if closed.held_picture and not closed.is_filled:
                out[closed.place] = out[-1] = ""
                opened[-1].held_picture = True
            else:
                opened[-1].is_filled = True
    return "".join(out)


_TEXT_VIEW_TAGS = ["a", "br", "p", "blockquote", "pre", "ul", "ol", "li", "hr"]


def sanitize_text_view(html: str) -> str:
    """The last pass over what ``text_view.as_text_view`` made of a sanitized
    body. Needs nh3."""
    return clean_html(
        html,
        tags=_TEXT_VIEW_TAGS,
        attributes={tag: ALLOWED_ATTRS[tag] for tag in _TEXT_VIEW_TAGS if tag in ALLOWED_ATTRS},
        url_schemes=ALLOWED_PROTOCOLS,
        attribute_filter=_filter_attribute,
    )


# nh3 looks through all that is open for an end tag, and opens an inline element
# nobody closed again in every block that follows, so a few kilobytes can take it
# minutes or gigabytes. No post comes near these; one that does is its words.
_MAX_NESTING = 1000
_MAX_REOPENED = 2_000_000
_TAG_RE = re.compile(r"<(/?)([A-Za-z][^\t\n\f\r />]*)")
REOPENED = frozenset({"a", "b", "code", "em", "i", "s", "small", "strong", "u"})
# Closed by the next one, or never open.
_NOT_NESTED = frozenset({
    "area", "base", "br", "col", "dd", "dt", "embed", "hr", "img", "input", "li",
    "link", "meta", "option", "p", "param", "source", "tbody", "td", "tfoot",
    "th", "thead", "tr", "track", "wbr",
})


def is_tangled(html: str, *, reopened: frozenset[str] = REOPENED) -> bool:
    """``reopened`` names the elements above that the allowlist keeps. A removed
    one is parsed under another name, and not reopened."""
    opened: dict[str, int] = {}
    tags = nesting = inline = most_inline = 0
    for tag in _TAG_RE.finditer(html):
        tags += 1
        name = tag[2].lower()
        if name in _NOT_NESTED:
            continue
        if not tag[1]:
            opened[name] = opened.get(name, 0) + 1
            step = 1
        elif opened.get(name):
            opened[name] -= 1
            step = -1
        else:
            continue
        nesting += step
        if nesting > _MAX_NESTING:
            return True
        if name in reopened:
            inline += step
            most_inline = max(most_inline, inline)
    return most_inline * tags > _MAX_REOPENED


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


def text_only(html: str) -> str | None:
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
    # Only up to the last ">": after it the pattern matches nothing, and looks
    # to the end of the text for every "<".
    end = html.rfind(">") + 1
    text = re.sub(r"<[^>]+>", " ", html[:end]) + html[end:]
    text = html_module.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None
