"""A mail body as HTML worth reading, before ``sanitize_html``.

Sanitizing decides what is safe and keeps no ``style``, ``width`` or
``height``, so whatever needs those is decided here: what is hidden, what is a
tracking pixel, which table is only layout. This module decides nothing about
safety, and its output goes through the sanitizer like any other body.

The input is hostile, and is read in the poll's subprocess. Two rules follow.

* **Every pass is linear.** The tree is never edited, because removing an
  element searches its parent's children each time. ``_survey`` reads it once
  and ``_write`` writes the kept parts to a list, cutting the list back when an
  element turns out to hold nothing. The parser gets no comment, declaration or
  unfinished tag, which the standard library's rescans to the end for each.
* **No CSS selectors** (``select``, ``select_one``, ``.css``). They run
  ``soupsieve``, whose patterns are not written for hostile documents.
"""

from __future__ import annotations

import html as html_module
import re
from dataclasses import dataclass, field
from itertools import islice
from typing import NamedTuple
from urllib.parse import quote, urlsplit

from bs4 import BeautifulSoup
from bs4.builder import ParserRejectedMarkup
from bs4.builder._htmlparser import BeautifulSoupHTMLParser, HTMLParserTreeBuilder
from bs4.element import PreformattedString, Tag

from istota.lib.html_clean import (
    BLOCKS,
    drop_comments,
    drop_raw_text_elements,
    escape_plain_text,
)
from istota.lib.mail_links import (
    NOISE_LABEL_RE,
    NOISE_URL_RE,
    WEB_VERSION_LABEL_RE,
    strip_tracking_params,
    unwrap_redirect,
)
from istota.lib.web_url import safe_http_url
from istota.reading.blocks import letters
from istota.reading.publishers import platforms, semafor, substack
from istota.reading.sanitize import ALLOWED_ATTRS, ALLOWED_TAGS

MAX_INPUT_CHARS = 2 * 1024 * 1024
MAX_DEPTH = 200
# About ten times a long newsletter. An element costs over a kilobyte as an
# object, and 2 MiB of markup can name half a million of them.
MAX_ELEMENTS = 50_000

# A block left with this little text around a dropped link was there for it.
_CHROME_BLOCK_CHARS = 80
_ICON_PX = 32


@dataclass(frozen=True)
class Cleaned:
    #: The body for ``sanitize_html``, or ``None`` when the message has none.
    html: str | None
    #: The words of the message **before** any cleaning, hidden ones included,
    #: with each run of whitespace one space. ``sources.route_identity`` looks
    #: for a split's phrase in it; it is never shown. The plain part alone when
    #: the HTML could not be read.
    text: str
    #: The mail's own page on the sender's site.
    web_url: str | None


def clean_mail(
    html: str | None, plain: str | None, *, own_address: str,
    subject: str = "", list_post: str | None = None,
) -> Cleaned:
    """Clean one message, given its decoded HTML and plain text parts.

    A first heading that repeats ``subject`` is left out. ``list_post`` is the
    ``List-Post`` header, which some publishers point at the mail's own page.
    HTML that is too big, too deep or empty once cleaned falls back to the
    plain part.
    """
    html, plain = html or "", (plain or "")[:MAX_INPUT_CHARS]
    address = own_address.strip()
    web_url = _web_url_of_list_post(list_post)
    body, text = None, ""
    root = _parse(html)
    if root is not None:
        try:
            survey = _survey(root)
            out: list[str] = []
            found = _write_children(root, _Writer(out, survey.data_tables, address), _TOP)
        except RecursionError:
            pass
        else:
            substack.drop_chrome(out)
            semafor.drop_chrome(out)
            platforms.drop_chrome(out, subject)
            _drop_repeated_title(out, subject)
            body = "".join(out).strip() if found.shown else None
            text = "".join(survey.text)
            web_url = web_url or survey.web_url
    if not body:
        body = _plain_as_html(plain, address)
    return Cleaned(
        html=body or None,
        text=" ".join(f"{text} {plain}".split()),
        web_url=_clean_web_url(web_url, address),
    )


def _web_url_of_list_post(value: str | None) -> str | None:
    """The web address in ``<https://…>, <mailto:…>``. Usually there is none."""
    for candidate in (value or "").split(","):
        url = safe_http_url(candidate.strip().strip("<>"))
        if url:
            return url
    return None


def _clean_web_url(url: str | None, address: str) -> str | None:
    if not url:
        return None
    return safe_http_url(_clean_url(url, address))


def _clean_url(url: str, address: str) -> str:
    # Unwrapped first: the param that carries the target may hold the address.
    return strip_tracking_params(unwrap_redirect(url), own_address=address)


def _plain_as_html(plain: str, address: str) -> str:
    plain = _address_re(address).sub("", plain) if address else plain
    paragraphs = re.split(r"\n[^\S\n]*\n", plain.replace("\r\n", "\n").strip())
    return "".join(
        "<p>" + html_module.escape(p.strip(), quote=False).replace("\n", "<br>") + "</p>"
        for p in paragraphs if p.strip()
    )


# -- the tree -----------------------------------------------------------------


class _TooBig(Exception):
    """More nesting or more elements than mail has."""


class _Soup(BeautifulSoup):
    """A tree that stops growing at the limits, before anything walks it."""

    elements = 0

    def pushTag(self, tag: Tag) -> None:
        self.elements += 1
        # The stack holds the document itself as well.
        if self.elements > MAX_ELEMENTS or len(self.tagStack) > MAX_DEPTH:
            raise _TooBig
        super().pushTag(tag)


class _Parser(BeautifulSoupHTMLParser):
    def handle_endtag(self, tag: str, check_already_closed: bool = True) -> None:
        # The check searches a list with an item for every <br> so far, for
        # every end tag. An end tag with nothing open is ignored without it.
        super().handle_endtag(tag, check_already_closed=False)


class _Builder(HTMLParserTreeBuilder):
    def feed(self, markup: str) -> None:
        args, kwargs = self.parser_args
        parser = _Parser(self.soup, *args, **kwargs)
        try:
            parser.feed(markup)
            parser.close()
        except AssertionError as e:
            raise ParserRejectedMarkup(e) from e


_DECLARATION_RE = re.compile(r"<[!?][^>]*>")
# Some of these end the markup for one version of the parser and not another.
_RAW_TEXT_TAG_RE = re.compile(
    r"</?(?:script|style|iframe|noembed|noframes|plaintext|textarea|xmp)(?=[\s/>])[^>]*>",
    re.IGNORECASE,
)
_CUT_TAG_RE = re.compile(r"<(?=[/!?A-Za-z])")


def _parse(html: str) -> BeautifulSoup | None:
    """The tree, or ``None`` when there is none to clean."""
    if not html.strip() or len(html) > MAX_INPUT_CHARS:
        return None
    html = drop_raw_text_elements(drop_comments(html), keep_unclosed=True)
    html = escape_plain_text(html, ALLOWED_TAGS)
    whole = html.rfind(">") + 1
    markup, tail = html[:whole], _CUT_TAG_RE.split(html[whole:], maxsplit=1)[0]
    markup = _RAW_TEXT_TAG_RE.sub(" ", _DECLARATION_RE.sub(" ", markup))
    try:
        return _Soup(
            # The line break, because a short line alone is warned about as
            # what may be a file name.
            markup + tail + "\n",
            builder=_Builder,
            multi_valued_attributes=None,
            store_line_numbers=False,
            string_containers={},
            on_duplicate_attribute="ignore",
        )
    # ValueError: a numeric reference of thousands of digits.
    except (_TooBig, ParserRejectedMarkup, RecursionError, ValueError):
        return None


# -- what an element is -------------------------------------------------------

_TABLE_PARTS = frozenset({"table", "caption", "tr", "td", "th"})
_CELLS = frozenset({"td", "th"})
_ALL_BLOCKS = BLOCKS | _TABLE_PARTS | {"center"}
_DROPPED = frozenset({
    "title", "template", "select", "object", "embed", "input", "button",
    "meta", "link", "base", "col", "colgroup",
})
_TABLE_ONLY = _TABLE_PARTS | {"thead", "tbody", "tfoot"}
_MEDIA = frozenset({"img", "video"})

_ZERO_RE = re.compile(r"(?:0+(?:\.0*)?|\.0+)(?:[a-z]+|%)?")
_PX_RE = re.compile(r"\s*(\d{1,6})(?:\.\d*)?\s*(?:px)?\s*", re.IGNORECASE)
_OPEN_PATH_RE = re.compile(
    r"/(?:track|tracking|trk|wf|e|ss|mail|email)/o(?:pen)?(?:[/.]|$)"
    r"|/open(?:\.(?:gif|php|aspx?|ashx))?/?$"
    r"|/(?:pixel|px|beacon|spacer|blank|clear|1x1)\.(?:gif|png)$",
    re.IGNORECASE,
)


def _style(tag: Tag) -> dict[str, str]:
    found = {}
    for declaration in tag.get("style", "").lower().split(";"):
        name, _, value = declaration.partition(":")
        found[name.strip()] = value.replace("!important", "").strip()
    return found


def _is_zero(value: str | None) -> bool:
    return bool(value and _ZERO_RE.fullmatch(value))


def _is_hidden(tag: Tag, style: dict[str, str]) -> bool:
    return (
        "hidden" in tag.attrs
        or style.get("display") == "none"
        or style.get("visibility") == "hidden"
        or style.get("mso-hide") == "all"
        or _is_zero(style.get("max-height"))
        or _is_zero(style.get("opacity"))
    )


def _is_unsized(style: dict[str, str], inherited: bool) -> bool:
    """Whether text here has a font size of zero.

    Not a sign of hiding by itself: common mail builders put ``font-size:0`` on
    a cell to close the gaps between its columns, and size the text inside
    again. So it hides the text it reaches, not the element.
    """
    size = style.get("font-size")
    if not size:
        return inherited
    if inherited and size.endswith(("%", "em")) and not size.endswith("rem"):
        return True
    return _is_zero(size)


def _is_pixel(img: Tag, style: dict[str, str]) -> bool:
    sizes = (
        img.get("width", ""), img.get("height", ""),
        style.get("width", ""), style.get("height", ""),
    )
    for size in sizes:
        px = _PX_RE.fullmatch(size)
        if px and int(px.group(1)) <= _ICON_PX:
            return True
    try:
        path = urlsplit(img.get("src", "").strip()).path
    except ValueError:
        return False
    return bool(_OPEN_PATH_RE.search(path))


_HEADING_RE = re.compile(r"<(h[1-6])[ >]")


def _drop_repeated_title(out: list[str], title: str) -> None:
    """Take out the first heading when it says what the subject says, since the
    post has the subject as its title."""
    wanted = letters(title)
    if not wanted:
        return
    for start, piece in enumerate(out):
        heading = _HEADING_RE.match(piece)
        if not heading:
            continue
        closing = f"</{heading[1]}>"
        end = next((i for i in range(start, len(out)) if out[i] == closing), None)
        if end is None:
            return
        words = "".join(p for p in out[start:end] if not p.startswith("<"))
        has_picture = any(p.startswith(("<img", "<video")) for p in out[start:end])
        if not has_picture and letters(html_module.unescape(words)) == wanted:
            out[start:end + 1] = []
        return


class _Label(NamedTuple):
    #: Whether all of the link was read. A long one is not a label.
    whole: bool
    text: str
    #: The text, or for a picture alone its ``alt``.
    name: str


_LABEL_CHARS = 100
_LABEL_NODES = 200


def _label(link: Tag) -> _Label:
    parts: list[str] = []
    alts: list[str] = []
    size = 0
    nodes = list(islice(link.descendants, _LABEL_NODES + 1))
    for node in nodes:
        if isinstance(node, Tag):
            if node.name == "img":
                alts.append(node.get("alt", "")[:_LABEL_CHARS + 1])
            elif node.name in _ALL_BLOCKS or node.name == "br":
                parts.append(" ")
        elif node:
            parts.append(node[:_LABEL_CHARS + 1])
            size += len(node.strip())
        if size > _LABEL_CHARS:
            return _Label(False, "", "")
    text = " ".join("".join(parts).split())
    name = text or " ".join(" ".join(alts)[:_LABEL_CHARS].split())
    return _Label(len(nodes) <= _LABEL_NODES, text, name.strip(" .,:;!|»›>→<«‹←[]()-–—•*"))


# -- reading it once ----------------------------------------------------------


@dataclass
class _Table:
    rows: int = 0
    cells_in_row: int = 0
    columns: int = 0
    headed: bool = False
    holds_blocks: bool = False


@dataclass
class _Survey:
    text: list[str] = field(default_factory=list)
    data_tables: set[int] = field(default_factory=set)
    web_url: str | None = None


def _survey(root: Tag) -> _Survey:
    survey = _Survey()
    _survey_children(root, survey, None, hidden=False)
    return survey


def _survey_children(tag: Tag, survey: _Survey, table: _Table | None, *, hidden: bool) -> None:
    for child in tag.contents:
        if isinstance(child, Tag):
            _survey_tag(child, survey, table, hidden=hidden)
        elif not isinstance(child, PreformattedString):
            survey.text.append(child)


def _survey_tag(tag: Tag, survey: _Survey, table: _Table | None, *, hidden: bool) -> None:
    name = tag.name
    if name in _DROPPED:
        return
    is_block = name in _ALL_BLOCKS or name == "br"
    if is_block:
        survey.text.append(" ")
    hidden = hidden or _is_hidden(tag, _style(tag))
    if name == "a" and survey.web_url is None:
        label = _label(tag)
        if label.whole and WEB_VERSION_LABEL_RE.match(label.name):
            survey.web_url = safe_http_url(tag.get("href"))
    if table is not None and not hidden:
        _note_in_table(table, name)
    if name == "table":
        table = _Table()
    _survey_children(tag, survey, table, hidden=hidden)
    if name == "table" and table is not None and _is_data(table):
        survey.data_tables.add(id(tag))
    if is_block:
        survey.text.append(" ")


def _note_in_table(table: _Table, name: str) -> None:
    if name == "tr":
        table.rows += 1
        table.cells_in_row = 0
    elif name in _CELLS:
        table.cells_in_row += 1
        table.columns = max(table.columns, table.cells_in_row)
        table.headed = table.headed or name == "th"
    elif name == "caption":
        table.headed = True
    elif name in _ALL_BLOCKS:
        table.holds_blocks = True


def _is_data(table: _Table) -> bool:
    return table.headed or (
        table.rows >= 2 and table.columns >= 2 and not table.holds_blocks
    )


# -- writing it ---------------------------------------------------------------


class _Writer(NamedTuple):
    out: list[str]
    data_tables: set[int]
    address: str


class _Around(NamedTuple):
    """What an element is inside of."""

    data_table: bool
    unsized: bool


_TOP = _Around(data_table=False, unsized=False)


class _Found(NamedTuple):
    """What was written for an element, and what its nearest block must know."""

    #: Text around the dropped links, in characters.
    chars: int = 0
    shown: bool = False
    media: bool = False
    dropped_link: bool = False


_NOTHING = _Found()


def _write_children(tag: Tag, writer: _Writer, around: _Around) -> _Found:
    chars, shown, media, dropped_link = _NOTHING
    for child in tag.contents:
        if isinstance(child, Tag):
            found = _write(child, writer, around)
            chars += found.chars
            shown = shown or found.shown
            media = media or found.media
            dropped_link = dropped_link or found.dropped_link
        elif not isinstance(child, PreformattedString):
            size = _write_text(child, writer, around)
            chars += size
            shown = shown or size > 0
    return _Found(chars, shown, media, dropped_link)


# Drawn as nothing. Mail pads its hidden preview text and its spacers with them.
_INVISIBLE = "\u00ad\u034f\u200b\u200c\u200d\u2060\ufeff"


def _write_text(text: str, writer: _Writer, around: _Around) -> int:
    text = _without_address(text, writer.address)
    words = text.split()
    size = len(" ".join(words)) if "".join(words).strip(_INVISIBLE) else 0
    if size and around.unsized:
        return 0
    writer.out.append(html_module.escape(text, quote=False))
    return size


def _write(tag: Tag, writer: _Writer, around: _Around) -> _Found:
    name = tag.name
    style = _style(tag)
    if name in _DROPPED or _is_hidden(tag, style):
        return _NOTHING
    if name == "br":
        writer.out.append("<br>")
        return _NOTHING
    if name == "hr":
        writer.out.append("<hr>")
        return _Found(shown=True)
    if name == "source":
        writer.out.append(_open_tag(tag, "source", writer.address))
        return _NOTHING
    if name == "img":
        src = tag.get("src", "")
        if (
            not src.strip() or _is_pixel(tag, style)
            or substack.is_chrome_picture(src) or semafor.is_chrome_picture(src)
            or platforms.is_chrome_picture(src)
        ):
            return _NOTHING
        writer.out.append(_open_tag(tag, "img", writer.address))
        return _Found(shown=True, media=True)
    if name == "a":
        return _write_link(tag, writer, _inside(around, style))
    if name == "table":
        around = around._replace(data_table=id(tag) in writer.data_tables)
    return _write_element(tag, _output_name(name, around), writer, _inside(around, style))


def _inside(around: _Around, style: dict[str, str]) -> _Around:
    return around._replace(unsized=_is_unsized(style, around.unsized))


def _output_name(name: str, around: _Around) -> str | None:
    """The tag to write, or ``None`` for the contents alone."""
    if name in _TABLE_ONLY and not around.data_table:
        return "div" if name in _TABLE_PARTS else None
    if name in ALLOWED_TAGS:
        return name
    return "div" if name in _ALL_BLOCKS else None


def _write_element(
    tag: Tag, name: str | None, writer: _Writer, around: _Around,
) -> _Found:
    out = writer.out
    start = len(out)
    out.append(_open_tag(tag, name, writer.address) if name else "")
    found = _write_children(tag, writer, around)
    if name == "video":
        found = found._replace(shown=True, media=True)
    if tag.name not in _ALL_BLOCKS:
        if name and found.shown:
            out.append(f"</{name}>")
        else:
            # Its tags only: a space or a line break in it still parts words.
            out[start] = ""
        return found
    is_chrome = (
        found.dropped_link and not found.media and found.chars <= _CHROME_BLOCK_CHARS
    )
    if found.shown and not is_chrome:
        out.append(f"</{name}>")
        return found._replace(dropped_link=False)
    if around.data_table and name in _CELLS:
        # The cells after it keep their column.
        del out[start + 1:]
        out.append(f"</{name}>")
    else:
        del out[start:]
    return _NOTHING


def _write_link(tag: Tag, writer: _Writer, around: _Around) -> _Found:
    label = _label(tag)
    href = _link_target(tag.get("href", "").strip(), writer.address)
    if label.whole:
        if NOISE_LABEL_RE.match(label.name) or WEB_VERSION_LABEL_RE.match(label.name):
            return _Found(dropped_link=True)
        if href is None and not label.text:
            return _Found(dropped_link=True)
    out = writer.out
    if not href:
        found = _write_children(tag, writer, around)
        if href is None and label.whole:
            # Known by its address alone, so the words stay for the sentence
            # they may be part of ("click here to unsubscribe"). They do not
            # save the block.
            return found._replace(chars=0, dropped_link=True)
        # A link nobody closed holds the rest of the message.
        return found
    start = len(out)
    title = _attribute("title", tag.get("title"), writer.address)
    out.append(f'<a href="{html_module.escape(href)}"{title}>')
    found = _write_children(tag, writer, around)
    if found.shown:
        out.append("</a>")
    else:
        out[start] = ""
    return found


def _link_target(href: str, address: str) -> str | None:
    """Where a link goes, ``""`` for one that leads nowhere worth keeping, or
    ``None`` for newsletter chrome."""
    # Before the search: a campaign name may hold any word.
    if NOISE_URL_RE.search(strip_tracking_params(href)):
        return None
    href = _clean_url(href, address)
    if NOISE_URL_RE.search(href):
        return None
    if address and href.lower().startswith("mailto:") and _address_re(address).search(href):
        return ""
    return href


def _open_tag(tag: Tag, name: str, address: str) -> str:
    attributes = "".join(
        _attribute(key, tag.get(key), address) for key in ALLOWED_ATTRS.get(name, ())
    )
    return f"<{name}{attributes}>"


def _attribute(name: str, value: str | None, address: str) -> str:
    if value is None:
        return ""
    if name in ("alt", "title"):
        value = _without_address(value, address)
    return f' {name}="{html_module.escape(value)}"'


def _address_re(address: str) -> re.Pattern:
    spellings = "|".join(re.escape(s) for s in (address, quote(address, safe="")))
    return re.compile(rf"(?<![\w.+-])(?:{spellings})(?![\w-])", re.IGNORECASE)


def _without_address(text: str, address: str) -> str:
    if not address or address.partition("@")[2].lower() not in text.lower():
        return text
    return _address_re(address).sub("", text)
