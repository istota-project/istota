"""A mail body or a post as HTML worth reading, before ``sanitize_html``.

Sanitizing decides what is safe and keeps no ``style``, ``width`` or
``height``, so whatever needs those is decided here: what is hidden, what is a
tracking pixel, which table is only layout. This module decides nothing about
safety, and its output goes through the sanitizer like any other body. What
differs between a post, a newsletter and a letter is a ``profiles.Profile``.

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
from istota.reading.folding import trailing_history
from istota.reading.plain import plain_as_html
from istota.reading.profiles import NEWSLETTER, Profile
from istota.reading.publishers import platforms, semafor, substack
from istota.reading.rows import (
    BLANK_LINE, EMPTY_CELL, EMPTY_LINE_CELL, INVISIBLE, Row, RowEnd, RowOfOne,
    with_rows,
)
from istota.reading.sanitize import ALLOWED_ATTRS, ALLOWED_TAGS, html_to_text

MAX_INPUT_CHARS = 2 * 1024 * 1024
MAX_DEPTH = 200
# About ten times a long newsletter. An element costs over a kilobyte as an
# object, and 2 MiB of markup can name half a million of them.
MAX_ELEMENTS = 50_000

# A block left with this little text around a dropped link was there for it.
_CHROME_BLOCK_CHARS = 80
_ICON_PX = 32
_ICON_EM = 2
_PIXEL_PX = 3


@dataclass(frozen=True)
class Cleaned:
    #: The body for ``sanitize_html``, or ``None`` when the message has none.
    html: str | None
    #: The trailing history, when the profile folds it. Not in ``html`` then.
    quoted: str | None
    #: The words of the message **before** any cleaning, hidden ones included,
    #: with each run of whitespace one space. ``sources.route_identity`` looks
    #: for a split's phrase in it; it is never shown. The plain part alone when
    #: the HTML could not be read.
    text: str
    #: The mail's own page on the sender's site.
    web_url: str | None
    #: False for HTML that is too big, too deep or that no parser takes.
    was_read: bool = True


def clean_mail(
    html: str | None, plain: str | None, *, own_address: str,
    subject: str = "", list_post: str | None = None,
    profile: Profile = NEWSLETTER, flowed: bool = False, delsp: bool = False,
) -> Cleaned:
    """Clean one message, given its decoded HTML and plain text parts.
    ``flowed`` and ``delsp`` are the plain part's, and only a letter's is read
    by them.

    ``list_post`` is the ``List-Post`` header, which some publishers point at
    the mail's own page. HTML that cannot be read, or is empty once cleaned,
    falls back to the plain part. A mail whose HTML cannot be read and that has
    no plain part is shown as its words.
    """
    html, plain = html or "", (plain or "")[:MAX_INPUT_CHARS]
    address = own_address.strip() if profile.scrub_address else ""
    web_url = _web_url_of_list_post(list_post)
    body, quoted, text = None, None, ""
    was_read = not html.strip()
    root = read_tree(html)
    if root is not None:
        try:
            body, quoted, survey = _clean_tree(root, subject, address, profile)
        except RecursionError:
            pass
        else:
            was_read = True
            text = "".join(survey.text)
            web_url = web_url or survey.web_url
    if not was_read and not plain.strip() and not profile.web_post:
        words = drop_raw_text_elements(drop_comments(html), keep_unclosed=True)
        plain = (html_to_text(words) or "")[:MAX_INPUT_CHARS]
    if not body and profile.fold_quotes:
        body, quoted = plain_as_html(
            plain, flowed=flowed, delsp=delsp, subject=subject,
            clean_url=lambda url: _clean_url(url, profile, address),
        )
    elif not body:
        body = _plain_as_html(plain, address)
    return Cleaned(
        html=body or None,
        quoted=quoted or None,
        text=" ".join(f"{text} {plain}".split()),
        web_url=_clean_web_url(web_url, profile, address),
        was_read=was_read,
    )


def _clean_tree(
    root: Tag, subject: str, address: str, profile: Profile,
) -> tuple[str | None, str | None, _Survey]:
    survey = _survey(root, profile)
    if profile.web_post and not any(isinstance(child, Tag) for child in root.contents):
        return _text_as_html("".join(survey.text)), None, survey
    writer = _Writer([], survey.data_tables, address, profile, tight_lines=survey.blank_tight_line)
    if profile.fold_quotes:
        folded = _write_folded(root, subject, writer)
        if folded:
            return *folded, survey
    out = writer.out
    found = _write_children(root, writer, _TOP)
    if profile.drop_list_chrome:
        substack.drop_chrome(out)
        semafor.drop_chrome(out)
        platforms.drop_chrome(out, subject)
    if profile.drop_repeated_title:
        _drop_repeated_title(out, subject)
    return "".join(_finished(out, profile)).strip() if found.shown else None, None, survey


def _write_folded(root: Tag, subject: str, writer: _Writer) -> tuple[str, str] | None:
    """The mail above its trailing history, and the history. ``None`` when there
    is none to fold, or when either of them would show nothing."""
    parts = trailing_history(
        root, subject,
        is_left_out=lambda tag: tag.name in _DROPPED or _is_hidden(tag, _style(tag)),
        is_picture=lambda tag: bool(
            tag.get("src", "").strip() and not _is_pixel(tag, _style(tag), writer.profile)
        ),
    )
    if not parts:
        return None
    main = writer._replace(out=[], folded=frozenset(id(n) for part in parts for n in part.nodes))
    _write_children(root, main, _TOP)
    quoted = writer._replace(out=[])
    for part in parts:
        if part.text:
            quoted.out.append(f"<div>{html_module.escape(part.text, quote=False)}</div>")
            continue
        for node in part.nodes:
            if isinstance(node, Tag):
                _write(node, quoted, _TOP)
            elif not isinstance(node, PreformattedString):
                _write_text(node, quoted, _TOP)
    if not _shows_something(main.out) or not _shows_something(quoted.out):
        return None
    out = _finished(main.out, writer.profile)
    while out[-1] in ("<br>", BLANK_LINE) or not out[-1].strip():
        out.pop()
    return "".join(out).strip(), "".join(_finished(quoted.out, writer.profile)).strip()


# What stands apart from the block beside it without one.
_SPACED_RE = re.compile(r"</?(?:p|[uod]l|pre|table|blockquote|h[1-6r]|figure)\b")
# What shows nothing by itself: an end tag, or the start of a line or of emphasis.
_EDGE_RE = re.compile(r"</|<(?!img|video|li|t[dhr]\b|d[dt]\b)")


def _finished(out: list[str], profile: Profile) -> list[str]:
    if not profile.flatten_tables:
        return out
    return _with_single_gaps(with_rows(out))


def _with_single_gaps(out: list[str]) -> list[str]:
    """``out`` with one blank line where there were several, whether an empty block
    or ``<br>`` made them, and none at either end or beside a block that has a gap
    of its own."""
    kept: list[str] = []
    in_pre = 0
    # Beside such a block, or at the start: no words since.
    is_spaced = True
    blank_at: int | None = None
    breaks: list[int] = []
    for piece in out:
        in_pre += piece.startswith("<pre") - piece.startswith("</pre")
        if piece == BLANK_LINE or piece == "<br>" and not in_pre:
            if is_spaced or blank_at is not None:
                continue
            if piece == BLANK_LINE:
                blank_at = len(kept)
            else:
                breaks.append(len(kept))
        elif _SPACED_RE.match(piece):
            _take_out(kept, breaks)
            if blank_at is not None:
                kept[blank_at] = ""
            is_spaced, blank_at, breaks = True, None, []
        elif piece.strip() and not _EDGE_RE.match(piece):
            _take_out(kept, breaks[2:])
            is_spaced, blank_at, breaks = False, None, []
        kept.append(piece)
    if blank_at is not None:
        kept[blank_at] = ""
    return kept


def _take_out(kept: list[str], places: list[int]) -> None:
    for place in places:
        kept[place] = ""


def _shows_something(out: list[str]) -> bool:
    return any(
        piece.startswith("<img") or (not piece.startswith("<") and piece.strip().strip(INVISIBLE))
        for piece in out
    )


def _web_url_of_list_post(value: str | None) -> str | None:
    """The web address in ``<https://…>, <mailto:…>``. Usually there is none."""
    for candidate in (value or "").split(","):
        url = safe_http_url(candidate.strip().strip("<>"))
        if url:
            return url
    return None


def _clean_web_url(url: str | None, profile: Profile, address: str) -> str | None:
    if not url:
        return None
    return safe_http_url(_clean_url(url, profile, address))


def _clean_url(url: str, profile: Profile, address: str) -> str:
    if not profile.strip_tracking:
        return url
    # Unwrapped first: the param that carries the target may hold the address.
    return strip_tracking_params(unwrap_redirect(url), own_address=address)


def _plain_as_html(plain: str, address: str) -> str:
    plain = _address_re(address).sub("", plain) if address else plain
    return "".join(
        "<p>" + html_module.escape(p, quote=False).replace("\n", "<br>") + "</p>"
        for p in _paragraphs(plain)
    )


def _text_as_html(text: str) -> str:
    """A post with no markup. Its single line breaks are spaces, as in HTML."""
    paragraphs = [html_module.escape(p, quote=False) for p in _paragraphs(text)]
    if len(paragraphs) < 2:
        return "".join(paragraphs)
    return "".join(f"<p>{p}</p>" for p in paragraphs)


def _paragraphs(text: str) -> list[str]:
    parts = re.split(r"\n[^\S\n]*\n", text.replace("\r\n", "\n").strip())
    return [part.strip() for part in parts if part.strip()]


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


# What ends an element whose end tag was left out, which the parser would nest.
# One hidden paragraph would then hide all that follows it.
_ROW_PARTS = frozenset({"p", "td", "th", "tr"})
_ENDED_BY: dict[str, frozenset[str]] = {
    **dict.fromkeys(BLOCKS | {"center", "table", "hr"}, frozenset({"p"})),
    "li": frozenset({"p", "li"}),
    **dict.fromkeys(("dt", "dd"), frozenset({"p", "dt", "dd"})),
    **dict.fromkeys(("td", "th"), frozenset({"p", "td", "th"})),
    "tr": _ROW_PARTS,
    **dict.fromkeys(("tbody", "tfoot"), _ROW_PARTS | {"caption", "thead", "tbody"}),
}


class _Parser(BeautifulSoupHTMLParser):
    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]], handle_empty_element: bool = True,
    ) -> None:
        # Only the innermost ones, so that no open link or emphasis is cut off.
        ended = _ENDED_BY.get(tag, frozenset())
        while ended and self.soup.currentTag is not None and self.soup.currentTag.name in ended:
            self.soup.handle_endtag(self.soup.currentTag.name)
        super().handle_starttag(tag, attrs, handle_empty_element)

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


def read_tree(html: str) -> BeautifulSoup | None:
    """The tree without scripts, styles and comments. ``None`` for a body that is
    blank, beyond the limits or that no parser takes."""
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

_ZERO_RE = re.compile(r"(?:0+(?:\.0*)?|\.0+)(?:[a-z]+|%)?")
_PX_RE = re.compile(r"\s*(\d{1,6})(?:\.\d*)?\s*(?:px)?\s*", re.IGNORECASE)
_EM_RE = re.compile(r"\s*(\d{1,6}(?:\.\d{0,6})?|\.\d{1,6})\s*em\s*", re.IGNORECASE)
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


def _sizes(img: Tag, style: dict[str, str]) -> tuple[str, ...]:
    return (
        img.get("width", ""), img.get("height", ""),
        style.get("width", ""), style.get("height", ""),
    )


def _is_px(size: str, limit: int) -> bool:
    px = _PX_RE.fullmatch(size)
    return bool(px and int(px.group(1)) <= limit)


def _is_pixel(img: Tag, style: dict[str, str], profile: Profile) -> bool:
    if profile.drop_small_pictures:
        if any(_is_px(size, _ICON_PX) for size in _sizes(img, style)):
            return True
    elif all(
        # The style is what a browser goes by when there are both.
        _is_px(style.get(side) or img.get(side, ""), _PIXEL_PX) for side in ("width", "height")
    ):
        return True
    try:
        path = urlsplit(img.get("src", "").strip()).path
    except ValueError:
        return False
    return bool(_OPEN_PATH_RE.search(path))


_MAX_EMOJI_CHARS = 8
# What Unicode draws as an emoji in the blocks that hold other signs too.
_EMOJI_BASE = (
    "[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9\u21aa\u231a\u231b\u2328\u23cf"
    "\u23e9-\u23f3\u23f8-\u23fa\u24c2\u25aa\u25ab\u25b6\u25c0\u25fb-\u25fe\u2600-\u2604\u260e"
    "\u2611\u2614\u2615\u2618\u261d\u2620\u2622\u2623\u2626\u262a\u262e\u262f\u2638-\u263a\u2640"
    "\u2642\u2648-\u2653\u265f\u2660\u2663\u2665\u2666\u2668\u267b\u267e\u267f\u2692-\u2697\u2699"
    "\u269b\u269c\u26a0\u26a1\u26a7\u26aa\u26ab\u26b0\u26b1\u26bd\u26be\u26c4\u26c5\u26c8\u26ce"
    "\u26cf\u26d1\u26d3\u26d4\u26e9\u26ea\u26f0-\u26f5\u26f7-\u26fa\u26fd\u2702\u2705\u2708-\u270d"
    "\u270f\u2712\u2714\u2716\u271d\u2721\u2728\u2733\u2734\u2744\u2747\u274c\u274e\u2753-\u2755"
    "\u2757\u2763\u2764\u2795-\u2797\u27a1\u27b0\u27bf\u2934\u2935\u2b05-\u2b07\u2b1b\u2b1c\u2b50"
    "\u2b55\u3030\u303d\u3297\u3299\U0001f004\U0001f0cf\U0001f170-\U0001f19a"
    "\U0001f201-\U0001f251\U0001f300-\U0001f6ff\U0001f7e0-\U0001f7f0\U0001f900-\U0001faff]"
)
# With a variation, a skin tone, or the tags that spell a region's flag.
_EMOJI_PART = (
    _EMOJI_BASE + "[\ufe0e\ufe0f]?[\U0001f3fb-\U0001f3ff]?[\U000e0020-\U000e007f]*"
)
_EMOJI_RE = re.compile(
    f"{_EMOJI_PART}(?:\u200d{_EMOJI_PART})*"
    "|[\U0001f1e6-\U0001f1ff]{2}"
    "|[0-9#*]\ufe0f?\u20e3"
)


def _emoji_of(img: Tag, style: dict[str, str]) -> str:
    """The emoji a picture stands for, or ``""``. WordPress, Gmail and Outlook
    write them as pictures, with the character in ``alt``."""
    alt = img.get("alt", "").strip()
    if len(alt) > _MAX_EMOJI_CHARS or not _EMOJI_RE.fullmatch(alt):
        return ""
    for size in _sizes(img, style):
        em = _EM_RE.fullmatch(size)
        if _is_px(size, _ICON_PX) or (em and float(em.group(1)) <= _ICON_EM):
            return alt
    if {"wp-smiley", "emoji"} & set(img.get("class", "").lower().split()):
        return alt
    try:
        url = urlsplit(img.get("src", "").strip())
    except ValueError:
        return ""
    is_wordpress = url.netloc.lower() == "s.w.org" and url.path.startswith("/images/core/emoji/")
    return alt if is_wordpress else ""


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
    holds_table: bool = False
    presentation: bool = False


@dataclass
class _Survey:
    flatten_tables: bool
    text: list[str] = field(default_factory=list)
    data_tables: set[int] = field(default_factory=set)
    web_url: str | None = None
    #: A paragraph with no margin is blank, so the others are lines.
    blank_tight_line: bool = False


def _survey(root: Tag, profile: Profile) -> _Survey:
    survey = _Survey(flatten_tables=profile.flatten_tables)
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
    if name == "p" and not survey.blank_tight_line:
        survey.blank_tight_line = _is_tight(tag) and _is_blank_line(tag)
    if name == "table":
        role = tag.get("role", "").strip().lower()
        table = _Table(presentation=role == "presentation")
    _survey_children(tag, survey, table, hidden=hidden)
    if name == "table" and table is not None and _is_data(
        table, flatten=survey.flatten_tables,
    ):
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
        table.holds_table = table.holds_table or name == "table"


def _is_data(table: _Table, *, flatten: bool) -> bool:
    is_grid = table.rows >= 2 and table.columns >= 2
    if flatten:
        # Mail has <th> and a caption in its layout too, but no table of data holds
        # another one. `rows.py` finds what is left.
        return is_grid and not table.holds_table and (table.headed or not table.holds_blocks)
    return not table.presentation and (table.headed or is_grid)


_NO_MARGIN_RE = re.compile(r"0(?:\.0*)?(?:[a-z]+|%)?|0?\.0001pt")
_BLANK_NODES = 8


def _is_tight(tag: Tag) -> bool:
    """Whether a paragraph has no margin, as Outlook writes each line. Its own
    style sheet says so for the classes, and is not read here."""
    if tag.get("class", "").lower().startswith(
        ("msonormal", "msonospacing", "msoplaintext", "msolistparagraph"),
    ):
        return True
    margins = _style(tag).get("margin", "").split()
    return bool(margins) and all(_NO_MARGIN_RE.fullmatch(margin) for margin in margins)


def _is_blank_line(tag: Tag) -> bool:
    nodes = list(islice(tag.descendants, _BLANK_NODES))
    has_height = False
    for node in nodes:
        if isinstance(node, Tag):
            if node.name == "img":
                return False
            has_height = has_height or node.name == "br"
        elif node.strip():
            return False
        else:
            has_height = has_height or "\u00a0" in node
    return has_height and len(nodes) < _BLANK_NODES


# -- writing it ---------------------------------------------------------------


class _Writer(NamedTuple):
    out: list[str]
    data_tables: set[int]
    address: str
    profile: Profile
    #: The nodes of the trailing history, by ``id``. They are written elsewhere.
    folded: frozenset[int] = frozenset()
    #: The paragraphs with no margin are lines.
    tight_lines: bool = False


class _Around(NamedTuple):
    """What an element is inside of."""

    data_table: bool
    unsized: bool
    picture: bool


_TOP = _Around(data_table=False, unsized=False, picture=False)


class _Found(NamedTuple):
    """What was written for an element, and what its nearest block must know."""

    #: Text around the dropped links, in characters.
    chars: int = 0
    shown: bool = False
    media: bool = False
    dropped_link: bool = False
    #: A block was written, so this is not one line or paragraph.
    blocks: bool = False
    #: The cells directly in it that show something.
    cells: int = 0


_NOTHING = _Found()


def _write_children(tag: Tag, writer: _Writer, around: _Around) -> _Found:
    chars, shown, media, dropped_link, blocks, cells = _NOTHING
    for child in tag.contents:
        if id(child) in writer.folded:
            continue
        if isinstance(child, Tag):
            found = _write(child, writer, around)
            chars += found.chars
            shown = shown or found.shown
            media = media or found.media
            dropped_link = dropped_link or found.dropped_link
            blocks = blocks or found.blocks
            cells += child.name in _CELLS and found.shown
        elif not isinstance(child, PreformattedString):
            size = _write_text(child, writer, around)
            chars += size
            shown = shown or size > 0
    return _Found(chars, shown, media, dropped_link, blocks, cells)


def _write_text(text: str, writer: _Writer, around: _Around) -> int:
    text = _without_address(text, writer.address)
    words = text.split()
    size = len(" ".join(words)) if "".join(words).strip(INVISIBLE) else 0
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
        return _Found(shown=True, blocks=True)
    if name == "source":
        if "source" in writer.profile.media:
            writer.out.append(_open_tag(tag, "source", writer.address))
        return _NOTHING
    if name == "img":
        return _write_picture(tag, style, writer, around)
    if name == "a":
        return _write_link(tag, writer, _inside(around, style))
    if name == "table":
        around = around._replace(data_table=id(tag) in writer.data_tables)
    if name == "picture":
        around = around._replace(picture=True)
    output = _output_name(name, around)
    if name == "p" and writer.tight_lines and writer.profile.keep_lines and _is_tight(tag):
        output = "div"
    if name in _ONLY_IN_SOME and name not in writer.profile.media:
        output = None
    if name in _PAGE and tag.get("dir", "").strip().lower() in ("rtl", "auto"):
        # These two are not kept, and what they say about the direction is.
        output = "div"
    return _write_element(tag, output, writer, _inside(around, style))


_ONLY_IN_SOME = frozenset({"picture", "video"})
_PAGE = frozenset({"html", "body"})


def _write_picture(
    tag: Tag, style: dict[str, str], writer: _Writer, around: _Around,
) -> _Found:
    emoji = _emoji_of(tag, style)
    if emoji:
        writer.out.append(emoji)
        return _Found(chars=len(emoji), shown=True)
    src = tag.get("src", "")
    if not src.strip():
        # The address can be in `srcset`, or in a `source` beside it.
        elsewhere = around.picture or tag.get("srcset", "").strip()
        if not writer.profile.web_post or not elsewhere:
            return _NOTHING
    if _is_pixel(tag, style, writer.profile):
        return _NOTHING
    if writer.profile.drop_list_chrome and (
        substack.is_chrome_picture(src) or semafor.is_chrome_picture(src)
        or platforms.is_chrome_picture(src)
    ):
        return _NOTHING
    writer.out.append(_open_tag(tag, "img", writer.address))
    return _Found(shown=True, media=True)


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
    is_layout_cell = tag.name in _CELLS and name == "div" and writer.profile.flatten_tables
    if found.shown and not is_chrome:
        end = f"</{name}>"
        if is_layout_cell and found.chars and not found.blocks and _is_padded(tag):
            out[start], end = f"<p{out[start][len('<div'):]}", "</p>"
        elif tag.name == "tr" and name == "div" and _has_cells_side_by_side(tag, writer):
            kind = Row if found.cells > 1 else RowOfOne
            out[start], end = kind(out[start]), RowEnd(end)
        out.append(end)
        return found._replace(dropped_link=False, blocks=True, cells=0)
    if around.data_table and name in _CELLS:
        # The cells after it keep their column.
        del out[start + 1:]
        out.append(f"</{name}>")
    else:
        is_blank_line = writer.profile.keep_lines and name == "div" and any(
            piece in ("<br>", BLANK_LINE) or "\u00a0" in piece or piece is EMPTY_LINE_CELL
            for piece in out[start + 1:]
        )
        del out[start:]
        if is_layout_cell:
            out.append(EMPTY_LINE_CELL if is_blank_line else EMPTY_CELL)
        elif is_blank_line:
            out.append(BLANK_LINE)
    return _NOTHING


def _has_cells_side_by_side(row: Tag, writer: _Writer) -> bool:
    return writer.profile.flatten_tables and sum(
        isinstance(child, Tag) and child.name in _CELLS for child in row.contents
    ) > 1


_PADDED_PX = 8


def _is_padded(cell: Tag) -> bool:
    """Whether the sender set the cell apart from those above and below it. The
    lines of an address or a signature stand in cells without that."""
    style = _style(cell)
    sides = [style.get("padding-top", ""), style.get("padding-bottom", "")]
    sides += [side for i, side in enumerate(style.get("padding", "").split()) if i in (0, 2)]
    return any(
        (px := _PX_RE.fullmatch(side)) and int(px.group(1)) >= _PADDED_PX for side in sides
    )


def _write_link(tag: Tag, writer: _Writer, around: _Around) -> _Found:
    label = _label(tag)
    href = _link_target(tag.get("href", "").strip(), writer.profile, writer.address)
    if label.whole and writer.profile.drop_list_chrome:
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


# Or a place in the text itself, by which the web UI pairs a footnote.
_OUTSIDE_OUR_APP_RE = re.compile(r"[a-z][a-z0-9+.-]*:|//|#.", re.IGNORECASE)


def _link_target(href: str, profile: Profile, address: str) -> str | None:
    """Where a link goes, ``""`` for one that leads nowhere worth keeping, or
    ``None`` for newsletter chrome."""
    # Before the search: a campaign name may hold any word.
    if profile.drop_list_chrome and NOISE_URL_RE.search(strip_tracking_params(href)):
        return None
    href = _clean_url(href, profile, address)
    if profile.drop_list_chrome and NOISE_URL_RE.search(href):
        return None
    if profile.drop_relative_links and not _OUTSIDE_OUR_APP_RE.match(href):
        return ""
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
