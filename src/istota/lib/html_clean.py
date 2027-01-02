"""One allowlist pass over HTML somebody else wrote, with ``nh3``.

``nh3`` parses as a browser with scripting on does: a ``<noscript>`` or an
``<iframe>`` holds text, ``<svg>`` and ``<math>`` go with everything in them
(and so does a stray ``<text>``), and ``&copy=2`` in a printed address is a
copyright sign. Feed posts and newsletters are read for their words, links and
pictures, so :func:`clean_html` rewrites those spellings first. The rewriting is
textual and decides nothing about safety: ``nh3`` runs on its result.

``nh3`` comes with the ``feeds`` extra. Without it ``HAS_NH3`` is false and the
caller decides what is left; :func:`drop_raw_text_elements` needs no package.
"""

import logging
import re
from collections.abc import Callable, Collection, Mapping
from html.entities import html5 as _HTML5_REFERENCES
from itertools import islice
from urllib.parse import unquote

try:
    import nh3
    HAS_NH3 = True
except ImportError:
    HAS_NH3 = False

logger = logging.getLogger("istota.lib.html_clean")

AttributeFilter = Callable[[str, str, str], str | None]
ImageUrl = Callable[[str], str | None]

# Dropped with their contents when they are closed. An opening tag alone would
# take the rest of the body with it, and is as likely to be a post that names
# the tag without escaping it. Any other element outside the allowlist loses its
# tags and keeps what is inside.
_DROPPED_WITH_CONTENT = {"script", "style"}
_DROPPED_END_RE = re.compile(r"</(script|style)[\t\n\f\r />]", re.IGNORECASE)

# Left for the parser to know by name although they are removed: these have no
# contents, and the table ones decide where the cells go.
_PARSED_BY_NAME = frozenset({
    "area", "base", "col", "embed", "frame", "input", "link", "meta",
    "param", "source", "track", "wbr", "br", "img",
    "caption", "colgroup", "table", "tbody", "td", "tfoot", "th", "thead", "tr",
})

# Removed blocks leave a newline, or "one</section><section>two" becomes "onetwo".
BLOCKS = frozenset({
    "address", "article", "aside", "blockquote", "dd", "details", "dialog",
    "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form",
    "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "li", "main",
    "nav", "ol", "p", "pre", "section", "ul",
})

# Any other removed element is parsed under a name nothing knows, so that what
# is inside it is read like the markup around it.
_ALIAS = "istota-x-"
_TAG_NAME_RE = re.compile(r"(</?)([A-Za-z][^\t\n\f\r />]*)")
_ALIAS_RE = re.compile(rf"(</?){_ALIAS}")
_ALIASED_BLOCK_RE = re.compile(rf"<(/?){_ALIAS}[a-z0-9]+>")

_MAX_PASSES = 4

_REFERENCE_RE = re.compile(r"&(?:(#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);)?")
# A reference to a control character that _CONTROL_RE names. It shows nothing.
_CONTROL_REFERENCE_RE = re.compile(
    r"&#(?:0*(?:[1-8]|1[124-9]|2[0-9]|3[01])|[xX]0*(?:[1-8bBcCeEfF]|1[0-9a-fA-F]));"
)
_NOT_AN_END_TAG_RE = re.compile(r"</(?=[^A-Za-z>])([^<>]*)")
_OPEN_TAG_RE = re.compile(r"<(?=/?[A-Za-z])")
_QUOTED_VALUE_RE = re.compile(r"""=\s*(?:"[^"]*"|'[^']*')(?!\s*\Z)""")
_CUT_IN_VALUE_RE = re.compile(r"=\s*(?:[\"']|\Z)")

# To write one of these characters, nh3 0.3.8 first searches a text or a value
# on to its next "<" or ">", mostly to the end: they are "&" and all whose first
# byte in UTF-8 is that of a no-break space. A mark in front of one is a ">" to
# stop at. A run is short, so that one mark for all of it is enough.
_ESCAPED = r"[&\x80-\xbf]"
_MARK = "\ufdd0"  # not a character: Unicode leaves it to a program's own use
_TEXT_MARK = f"&gt;{_MARK}"
_VALUE_MARK = f">{_MARK}"
_MARK_REFERENCE_RE = re.compile(rf"{_MARK}|&#(?:0*64976|[xX]0*[fF][dD][dD]0);")
_ESCAPED_REFERENCE_RE = re.compile(
    r"[\x80-\xbf]|&(?:#0*(?:38|1[2-8][0-9]|19[01])|#[xX]0*(?:26|[89abAB][0-9a-fA-F])|"
    + "|".join(sorted(
        name[:-1] for name, value in _HTML5_REFERENCES.items()
        if name.endswith(";") and re.match(_ESCAPED, value)
    ))
    + ");"
)
_ESCAPED_REFERENCES_RE = re.compile(rf"(?:{_ESCAPED_REFERENCE_RE.pattern}){{1,64}}")
_ESCAPED_VALUE_RE = re.compile(rf"{_ESCAPED}{{1,64}}")
# The first ones go without: nh3 drops an address with a mark in its host.
_MAX_BARE = 256

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_TAG_OR_CONTROL_RE = re.compile(r"<[^>]*>|[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_html(
    html: str,
    *,
    tags: Collection[str],
    attributes: Mapping[str, Collection[str]],
    url_schemes: Collection[str],
    attribute_filter: AttributeFilter | None = None,
    set_attributes: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    """``html`` with only ``tags`` and ``attributes`` left. Needs ``HAS_NH3``.

    An absolute URL in ``href``, ``src`` or ``poster`` is dropped when its
    scheme is not in ``url_schemes`` or no browser could open it. ``srcset`` is
    not checked. ``attribute_filter`` sees the decoded value of every kept
    attribute after that check, and nothing checks what it returns.
    ``set_attributes`` are written on every element of a tag, over its own.
    """
    tags = set(tags)
    known = tags | _PARSED_BY_NAME
    html = _mark_escaped(escape_plain_text(html, tags))
    last_end = {m.group(1).lower(): m.start() for m in _DROPPED_END_RE.finditer(html)}

    def _alias(match: re.Match) -> str:
        name = match.group(2).lower()
        if name in known or match.start() <= last_end.get(name, -1):
            return match.group(0)
        return match.group(1) + _ALIAS + match.group(2)

    def _filter(tag: str, name: str, value: str) -> str | None:
        if _ALIAS in value:
            value = _ALIAS_RE.sub(r"\1", value)
        return _filter_marked(attribute_filter, tag, name, value)

    options = dict(
        tags=tags | {_ALIAS + name for name in BLOCKS - tags},
        clean_content_tags=_DROPPED_WITH_CONTENT,
        # nh3 allows `title` on every tag unless "*" is given.
        attributes={"*": set(), **{tag: set(names) for tag, names in attributes.items()}},
        attribute_filter=_filter,
        url_schemes=set(url_schemes),
        link_rel=None,
        set_tag_attribute_values=(
            {tag: dict(values) for tag, values in set_attributes.items()}
            if set_attributes else None
        ),
    )
    cleaned = _TAG_NAME_RE.sub(_alias, html)
    # Misnested markup (a link inside a table inside a link) parses differently
    # once written out, so it is read back until it stays the same.
    for _ in range(_MAX_PASSES):
        previous = cleaned
        cleaned = _one_pass(previous, options)
        if cleaned == previous:
            break
    return cleaned.replace(_TEXT_MARK, "")


_IMAGE_ANSWER_RE = re.compile(r"/istota/api/[!-\[\]-~]+")
_KEPT_IMAGE_DATA_RE = re.compile(r"data:image/(?:png|jpeg|jpg|gif|webp)[;,]", re.IGNORECASE)
_ASKED_IMAGE_RE = re.compile(r"(?:https?|cid):", re.IGNORECASE)
# What a browser reads as the "//" of an address without a scheme.
_NO_SCHEME_RE = re.compile(r"[/\\]{2}")
# A browser strips these from the ends of an address, and the next from inside.
_URL_EDGES = "".join(map(chr, range(0x21)))
_URL_BREAKS = {ord(c): None for c in "\t\n\r"}
# Others that load by themselves are not allowed on any tag.
_LOADED_ATTRIBUTES = frozenset({"src", "srcset", "sizes", "poster", "background"})
_LOADING_TAGS = frozenset({"picture", "source", "video"})


def map_images(
    html: str,
    image_url: ImageUrl,
    *,
    tags: Collection[str],
    attributes: Mapping[str, Collection[str]],
    url_schemes: Collection[str],
) -> tuple[str, int]:
    """``html`` with each picture's address replaced, and how many are blocked.

    ``image_url`` gets the address of a web or ``cid:`` picture, once for each,
    and answers with a path below ``/istota/api/``. On any other answer, or when
    it raises, the picture is blocked: it keeps its ``alt`` and has no ``src``.
    Embedded PNG, JPEG, GIF and WebP stay without asking. All else that loads by
    itself is dropped and not counted.

    ``html`` is what :func:`clean_html` made with the same allowlist. That one
    cannot do this, because it runs until the result stays the same and would
    ask about its own answers. Needs ``HAS_NH3``.
    """
    blocked = 0

    def _src(value: str) -> str | None:
        nonlocal blocked
        address = value.strip(_URL_EDGES).translate(_URL_BREAKS)
        if _KEPT_IMAGE_DATA_RE.match(address):
            return address
        if _NO_SCHEME_RE.match(address):
            address = "https://" + address[2:]
        elif not _ASKED_IMAGE_RE.match(address):
            return None
        answer = _answer(image_url, address)
        if answer is None:
            blocked += 1
        return answer

    def _filter(tag: str, name: str, value: str) -> str | None:
        return _src(value) if name == "src" else value

    kept = {
        tag: set(names) - _LOADED_ATTRIBUTES
        for tag, names in attributes.items() if tag not in _LOADING_TAGS
    }
    kept["img"] = kept.get("img", set()) | {"src"}
    mapped = _one_pass(_mark_escaped(html), dict(
        tags=set(tags) - _LOADING_TAGS,
        clean_content_tags=_DROPPED_WITH_CONTENT,
        attributes={"*": set(), **kept},
        attribute_filter=lambda tag, name, value: _filter_marked(_filter, tag, name, value),
        url_schemes=set(url_schemes) | {"http", "https", "cid", "data"},
        link_rel=None,
    ))
    return mapped.replace(_TEXT_MARK, ""), blocked


def _answer(image_url: ImageUrl, address: str) -> str | None:
    """What ``image_url`` answers, when it may be written.

    nh3 keeps the old value when its filter raises, or returns what it cannot
    encode, so neither may happen here.
    """
    try:
        answer = image_url(address)
    except Exception as e:  # noqa: BLE001 — a picture nobody answered for stays blocked
        logger.warning("html_clean: image_url failed: %s", type(e).__name__)
        return None
    if not isinstance(answer, str) or not _IMAGE_ANSWER_RE.fullmatch(answer):
        return None
    path = unquote(re.split(r"[?#]", answer, maxsplit=1)[0])
    return None if ".." in re.split(r"[/\\]", path) else answer


def _filter_marked(
    attribute_filter: AttributeFilter | None, tag: str, name: str, value: str,
) -> str | None:
    """``attribute_filter`` on the value without its marks, which are put back."""
    bare, marked, _ = value.partition(_VALUE_MARK)
    value = value.replace(_VALUE_MARK, "")
    kept = attribute_filter(tag, name, value) if attribute_filter else value
    if not kept or not marked:
        return kept
    # What had no mark gets none: it may be the host of the address.
    start = len(bare) if kept.startswith(bare) else 0
    return kept[:start] + _ESCAPED_VALUE_RE.sub(rf"{_VALUE_MARK}\g<0>", kept[start:])


def _mark_escaped(html: str) -> str:
    """Put a mark in front of what nh3 is slow to write, past the first few.

    Never in front of anything else. nh3 judges the scheme of an address with
    the marks in it, and one before ``&#115;`` would hide a scheme spelled with
    that. For the same reason the body's own marks are replaced.
    """
    html = _MARK_REFERENCE_RE.sub("\ufffd", html)
    start = 0
    if _MAX_BARE:
        bare = list(islice(_ESCAPED_REFERENCE_RE.finditer(html), _MAX_BARE))
        if len(bare) < _MAX_BARE:
            return html
        start = bare[-1].end()
    return html[:start] + _ESCAPED_REFERENCES_RE.sub(rf"{_TEXT_MARK}\g<0>", html[start:])


def _one_pass(html: str, options: dict) -> str:
    cleaned = nh3.clean(html, **options)
    # nh3 escapes `<` and `>` in text and in values, so these match only tags.
    cleaned = _ALIASED_BLOCK_RE.sub(
        lambda m: "" if m.group(1) or not m.start() else "\n", cleaned,
    )
    # A parser drops the first newline of a <pre>, so one that is there now
    # belongs to the text and needs another in front of it.
    cleaned = cleaned.replace("<pre>\n", "<pre>\n\n")
    return replace_control_characters(cleaned)


def replace_control_characters(html: str) -> str:
    """Control characters in the text as ``?``; those inside a tag stay."""
    if not _CONTROL_RE.search(html):
        return html
    return _TAG_OR_CONTROL_RE.sub(
        lambda m: m.group(0) if m.group(0)[0] == "<" else "?", html,
    )


def escape_plain_text(html: str, tags: Collection[str]) -> str:
    """Escape what a parser would eat although the author wrote it as text."""
    # nh3 takes UTF-8, which has no lone surrogates.
    html = html.encode("utf-8", "replace").decode("utf-8")

    def _reference(match: re.Match) -> str:
        name = match.group(1)
        if name and (name[0] == "#" or name + ";" in _HTML5_REFERENCES):
            return match.group(0)
        return "&amp;" + match.group(0)[1:]

    def _slash(match: re.Match) -> str:
        malformed = match.group(1).strip().lower() in tags
        return match.group(0) if malformed else "&lt;/" + match.group(1)

    html = _CONTROL_REFERENCE_RE.sub("", html)
    html = _REFERENCE_RE.sub(_reference, html)
    html = _NOT_AN_END_TAG_RE.sub(_slash, html)  # "I </3 you"

    # "if a <b then c", with no ">" before the end. A tag cut off in or
    # after a quoted value, or after "=", is markup and is left to be dropped.
    last = html.rfind(">") + 1
    opened = _OPEN_TAG_RE.search(html, last)
    if opened:
        tail = html[opened.start():]
        if not _CUT_IN_VALUE_RE.search(_QUOTED_VALUE_RE.sub("", tail)):
            html = html[:opened.start()] + tail.replace("<", "&lt;")
    return html


_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def drop_comments(html: str) -> str:
    """Remove the comments. What follows one that never ends is kept."""
    # Only up to the last comment that ends: the lazy pattern rescans the rest
    # of the body for every one that does not.
    commented, end, rest = html.rpartition("-->")
    return _COMMENT_RE.sub(" ", commented + end) + rest


_RAW_TEXT_OPEN_RE = re.compile(r"<\s*(script|style)(?=[\s/>]|\Z)", re.IGNORECASE)
_RAW_TEXT_CLOSE_RE = {
    name: re.compile(rf"<\s*/\s*{name}(?=[\s/>])[^<>]*>", re.IGNORECASE)
    for name in _DROPPED_WITH_CONTENT
}


def drop_raw_text_elements(html: str, *, keep_unclosed: bool = False) -> str:
    """Remove ``<script>`` and ``<style>`` elements, bodies included.

    A linear scan: a lazy regex rescans to the end of the input for every
    unclosed opening tag, which is quadratic on hostile input. An unclosed
    element runs to the end of the input, as it does in a browser, unless
    ``keep_unclosed`` leaves it where it is.
    """
    parts = []
    pos = 0
    search_from = 0
    never_closed: set[str] = set()
    while True:
        opened = _RAW_TEXT_OPEN_RE.search(html, search_from)
        if opened is None:
            break
        name = opened.group(1).lower()
        closed = (
            None if name in never_closed
            else _RAW_TEXT_CLOSE_RE[name].search(html, opened.end())
        )
        if closed is None:
            if not keep_unclosed:
                parts.append(html[pos:opened.start()])
                return "".join(parts)
            never_closed.add(name)
            search_from = opened.end()
            continue
        parts.append(html[pos:opened.start()])
        parts.append(" ")
        pos = search_from = closed.end()
    parts.append(html[pos:])
    return "".join(parts)
