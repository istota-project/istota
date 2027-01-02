"""A mail as its sender designed it, as a document of its own for a frame.

The sender's styles are kept, so this is not part of a page: the caller serves
``original_document`` from a route of its own with ``original_csp`` as its
policy, and shows it in an ``<iframe sandbox>`` with ``ORIGINAL_SANDBOX``.

Two layers hold on their own. The first is here: ``clean_html`` leaves no
script, form, frame or outside stylesheet in the body, and ``css`` no address in
the sender's styles. The second is the policy, which runs no script and loads
nothing but the caller's own pictures.

Never add ``allow-scripts``: beside ``allow-same-origin`` the frame could take
its own sandbox off.
"""

from __future__ import annotations

import html as html_module
import logging
import re
from dataclasses import dataclass

from istota.lib.html_clean import HAS_NH3, ImageUrl, clean_html, map_images
from istota.reading.css import without_addresses
from istota.reading.sanitize import (
    ALLOWED_PROTOCOLS, ALLOWED_TAGS, REOPENED, filter_attribute_of_mail, is_tangled,
)

logger = logging.getLogger("istota.reading")

# So that the page can read the height of the document. Without scripts in the
# frame it gives the mail nothing.
ORIGINAL_SANDBOX = "allow-same-origin allow-popups allow-popups-to-escape-sandbox"

# Both end up inside a policy, where a space, ";" or "," starts something new.
_IMAGE_SOURCE_RE = re.compile(
    r"https?://[A-Za-z0-9.\-\[\]:]+/istota/api(?:/[A-Za-z0-9_\-]+)+/?"
)


class OriginalUnavailable(RuntimeError):
    """``nh3`` or ``bs4`` is not installed. Both come with the ``feeds`` extra."""


@dataclass(frozen=True)
class OriginalDocument:
    #: A complete document, or ``""`` with ``fell_back``.
    html: str
    #: Pictures that ``image_url`` gave no address for.
    blocked_images: int
    #: Too large or unreadable, so there is no Original to show.
    fell_back: bool


_NO_ORIGINAL = OriginalDocument("", 0, True)


def original_csp(image_source: str) -> str:
    """The ``Content-Security-Policy`` of the response with the document.

    ``image_source`` is the full address of the caller's picture routes, below
    ``/istota/api/``. One that ends in ``/`` allows everything under it, and
    another that one path. ``original_document`` leaves no address in the CSS. If
    one came through, it could request whatever this allows, with the user's
    cookies and any query. So name as little as possible, and no route that
    redirects: a browser compares no path after a redirect. Raises
    ``ValueError`` for anything else, ``'self'`` too.
    """
    if not _IMAGE_SOURCE_RE.fullmatch(image_source):
        raise ValueError("not the address of a picture route")
    return (
        "default-src 'none'; style-src 'unsafe-inline'; "
        f"img-src data: {image_source}; form-action 'none'; base-uri 'none'; "
        f"frame-ancestors 'self'; sandbox {ORIGINAL_SANDBOX}"
    )


_TAGS = frozenset(ALLOWED_TAGS) - {"picture", "source", "video"} | {
    "address", "article", "aside", "bdi", "bdo", "big", "center", "col",
    "colgroup", "font", "footer", "header", "main", "nav", "section", "strike",
    "tt", "wbr",
}
_REOPENED = REOPENED | {"big", "font", "strike", "tt"}
# No `background`: the policy would stop it anyway.
_ATTRIBUTES = {
    "*": {
        "align", "bgcolor", "border", "cellpadding", "cellspacing", "class",
        "dir", "height", "hidden", "id", "lang", "style", "title", "valign",
        "width",
    },
    # `rel` and `target` are ours, whatever the mail says.
    "a": {"href", "rel", "target"},
    "br": {"clear"},
    "col": {"span"},
    "colgroup": {"span"},
    "font": {"color", "face", "size"},
    "hr": {"color", "noshade", "size"},
    "img": {"alt", "hspace", "src", "vspace"},
    "li": {"type", "value"},
    "ol": {"reversed", "start", "type"},
    "table": {"bordercolor", "frame", "rules"},
    "td": {"colspan", "nowrap", "rowspan"},
    "th": {"colspan", "nowrap", "rowspan", "scope"},
    "time": {"datetime"},
    "ul": {"type"},
}
_LINK = {"target": "_blank", "rel": "noopener noreferrer"}
# Any other address would be one in our own app.
_OUTSIDE_RE = re.compile(r"(?:https?:)?[/\\]{2}|mailto:", re.IGNORECASE)


def original_document(
    html: str, *, image_url: ImageUrl, dark_ok: bool = False,
) -> OriginalDocument:
    """``html``, the HTML part of a mail, as a document to serve.

    ``image_url`` decides each picture as in ``render.Options``. A background
    picture is never shown. Most mail is designed for white, so the document is
    light unless ``dark_ok``. Raises ``OriginalUnavailable`` and nothing else.
    """
    if not HAS_NH3:
        raise OriginalUnavailable("nh3 is not installed")
    try:
        from istota.reading.clean import read_tree
    except ImportError as e:
        raise OriginalUnavailable("bs4 is not installed") from e
    try:
        # A lone surrogate could not be sent.
        html = html.encode("utf-8", "replace").decode("utf-8")
        tree = read_tree(html)
        if tree is None or is_tangled(html, reopened=_REOPENED):
            return _NO_ORIGINAL
        page = {name: dict(tag.attrs) for name in ("html", "body") if (tag := tree.find(name))}
        markup, sheets = _without_styles(html)
        body = clean_html(
            markup,
            tags=_TAGS, attributes=_ATTRIBUTES, url_schemes=[*ALLOWED_PROTOCOLS, "cid"],
            attribute_filter=_filter_attribute, set_attributes={"a": _LINK},
        )
        # No pass keeps a <body>, so its attributes go through this one on a <div>
        # around the rest. Around the clean HTML: a stray end tag would close it.
        shown, blocked = map_images(
            f"<div{_page_attributes(**page)}>{body}</div>", image_url,
            tags=_TAGS, attributes=_ATTRIBUTES, url_schemes=ALLOWED_PROTOCOLS,
        )
        return OriginalDocument(_document(shown, sheets, dark_ok), blocked, False)
    except Exception as e:  # noqa: BLE001 — somebody else's input decides what is raised
        logger.warning("reading: no original: %s", type(e).__name__)
        return _NO_ORIGINAL


def _filter_attribute(tag: str, name: str, value: str) -> str | None:
    if name == "href" and not _OUTSIDE_RE.match(value.strip()):
        return None
    if name == "style":
        return without_addresses(value)
    return filter_attribute_of_mail(tag, name, value)


def _document(body: str, sheets: list[str], dark_ok: bool) -> str:
    """``body`` is the ``<div>`` that becomes the ``<body>``."""
    scheme, paper = ("light dark", "") if dark_ok else ("light", "background:#fff;")
    content = body.removeprefix("<div").removesuffix("</div>")
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        # Chromium looks up the host of each link on a page served over http.
        '<meta http-equiv="x-dns-prefetch-control" content="off">'
        # The white is the body's, since a colour on <html> would keep the
        # sender's from reaching the edges of the frame.
        f"<style>html{{color-scheme:{scheme}}}"
        f"body{{{paper}box-sizing:border-box;overflow-x:auto!important}}</style>"
        f"{''.join(sheets)}</head><body{content}</body></html>"
    )


_COLOUR_RE = re.compile(r"#?(?:[0-9a-f]{3}|[0-9a-f]{6})|[a-z]{3,20}", re.IGNORECASE)
_BARE_HEX_RE = re.compile(r"[0-9a-f]{3}|[0-9a-f]{6}", re.IGNORECASE)


def _colour(name: str, value: str | None) -> str:
    value = (value or "").strip()
    if not _COLOUR_RE.fullmatch(value):
        return ""
    return f"{name}:{'#' if _BARE_HEX_RE.fullmatch(value) else ''}{value};"


def _page_attributes(
    html: dict[str, str] | None = None, body: dict[str, str] | None = None,
) -> str:
    """What ``<html>`` and ``<body>`` say about the page."""
    body = body or {}
    kept = {**(html or {}), **body}
    kept["style"] = (
        _colour("background-color", body.get("bgcolor"))
        + _colour("color", body.get("text")) + (body.get("style") or "")
    )
    return "".join(
        f' {name}="{html_module.escape(value)}"'
        for name in ("class", "dir", "id", "lang", "style")
        if (value := _filter_attribute("div", name, kept.get(name) or ""))
    )


# -- the sender's stylesheets --------------------------------------------------

# Far more than mail has. What does not fit is left out, by whole sheets.
MAX_STYLE_CHARS = 512 * 1024
MAX_SHEETS = 200
# nh3 compares each attribute of a tag with all before it.
_MAX_ATTRIBUTES = 5000

_TOKEN_RE = re.compile(r"<(?:!--|[!?]|/?[A-Za-z][^\t\n\f\r />]*)")
_COMMENT_END_RE = re.compile(r"-->|--(?<!<!--)!>")
_NAME = r"([^\t\n\f\r />][^\t\n\f\r />=]*+)"
_VALUE = (
    r"""[\t\n\f\r ]*+=[\t\n\f\r ]*+("[^"]*+"|'[^']*+'|(?!["'])[^\t\n\f\r >]*+)"""
)
_ATTRIBUTE_RE = re.compile(f"{_NAME}(?:{_VALUE})?+")
# No end when a quote is never closed: the rest is in that value.
_TAG_END_RE = re.compile(
    rf"(?:[\t\n\f\r /]++|{_NAME}(?:{_VALUE}|(?![\t\n\f\r ]*+=)))*+>"
)
_RAW_TEXT_END_RE = {
    name: re.compile(rf"</{name}(?=[\t\n\f\r />])", re.IGNORECASE)
    for name in ("script", "style", "title")
}


class _TooManyAttributes(Exception):
    """In one tag. No mail has as many."""


def _without_styles(html: str) -> tuple[str, list[str]]:
    """``html`` without its ``<style>`` and ``<title>`` elements, and the former
    as elements for the head.

    Reads tags and comments as a browser does, so a ``<style>`` in a comment,
    a script or an attribute is none. One that is never closed stays where it
    is, and ``clean_html`` shows what is in it. Every step looks on from the
    last, so the time grows with the size only.
    """
    kept: list[str] = []
    sheets: list[str] = []
    size = start = pos = 0
    never_closed: set[str] = set()
    while token := _TOKEN_RE.search(html, pos):
        name = token[0][1:].lower()
        if name == "!--":
            end = _COMMENT_END_RE.search(html, token.start() + 2)  # "<!-->" is whole
            pos = end.end() if end else 0
        elif name in ("!", "?"):
            pos = html.find(">", token.end()) + 1
        else:
            end = _TAG_END_RE.match(html, token.end())
            pos = end.end() if end else 0
            attributes = html[token.end():pos or len(html)]
            if len(attributes) > _MAX_ATTRIBUTES and (
                len(_ATTRIBUTE_RE.findall(attributes)) > _MAX_ATTRIBUTES
            ):
                raise _TooManyAttributes
        if not pos:
            break  # Cut off in the middle of a tag or a comment.
        if name not in _RAW_TEXT_END_RE or name in never_closed:
            continue
        closing = _RAW_TEXT_END_RE[name].search(html, pos)
        end = _TAG_END_RE.match(html, closing.end()) if closing else None
        if closing is None or end is None:
            never_closed.add(name)
            continue
        if name != "script":
            kept.append(html[start:token.start()])
            start = end.end()
        if name == "style" and len(sheets) < MAX_SHEETS:
            text = html[pos:closing.start()]
            if size + len(text) <= MAX_STYLE_CHARS and text.strip():
                size += len(text)
                sheets.append(_sheet(attributes, text))
        pos = end.end()
    kept.append(html[start:])
    return "".join(kept), sheets


def _sheet(attributes: str, text: str) -> str:
    """One ``<style>`` element, or ``""`` for a language other than CSS.

    Each of the sender's stays an element. A comment or a block that one leaves
    open would take the next with it, and ``media`` belongs to one.
    """
    given: dict[str, str] = {}
    for name, value in _ATTRIBUTE_RE.findall(attributes):
        if value[:1] in ('"', "'"):
            value = value[1:-1]
        given.setdefault(name.lower(), html_module.unescape(value))
    if given.get("type", "").strip().lower() not in ("", "text/css"):
        return ""
    media = given.get("media")
    media = f' media="{html_module.escape(media)}"' if media else ""
    return f"<style{media}>{without_addresses(text)}</style>"
