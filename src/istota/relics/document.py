"""A relic's HTML as it is served, and what in it a browser would not load.

`compose` puts `storage.js` in front of the relic's own scripts, called with
the saved data, or `compose_for_visitor` with none, for the viewer to hand over. The content policy is in a header, so a script put in the wrong
place could break saving and never the sandbox.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from html.parser import HTMLParser
from pathlib import Path

from istota.relics.store import MAX_DATA_BYTES, MAX_DATA_KEYS

_STORAGE_JS = Path(__file__).with_name("storage.js").read_text(encoding="utf-8")
# The page `relics starter` prints. The mock server puts its stylesheet into the toy relics.
STARTER = Path(__file__).with_name("starter.html")
# From the function on, without the comment above it.
_STORAGE_FUNCTION = _STORAGE_JS[_STORAGE_JS.index("(function"):].rstrip()

# `<!-->` and `<!--->` are whole comments, and `--!>` ends one too.
_COMMENT = re.compile(r"<!--(?:-?>|.*?--!?>)", re.S)

# The viewer keeps the frame inside a phone's safe areas, but WebKit gives the
# frame's page the window's insets, so a page that pads by them would do it twice.
_INSET = re.compile(r"env\(\s*safe-area-inset-(?:top|right|bottom|left)\s*(?:,\s*[\w.%-]*\s*)?\)", re.I)

_MAX_REF_CHARS = 200


def compose(html: str, data: Mapping[str, str]) -> bytes:
    """``html`` with the storage script in front of its own scripts."""
    # Pairs rather than an object, where a key named `__proto__` is not a key.
    # `json.dumps` leaves ASCII only, so nothing but `<` can matter to the parser.
    return _with_storage(html, json.dumps(list(data.items())).replace("<", "\\u003c").replace(">", "\\u003e"))


def compose_for_visitor(html: str) -> bytes:
    """``html`` for somebody who is not its owner: what they saved is in their own browser, not here."""
    return _with_storage(html, "null")


def _with_storage(html: str, saved: str) -> bytes:
    html = _INSET.sub("0px", html)
    at = _script_position(html)
    return (html[:at] + _storage_script(saved) + html[at:]).encode("utf-8")


def _storage_script(saved: str) -> str:
    return f"<script>{_STORAGE_FUNCTION}({saved}, {MAX_DATA_BYTES}, {MAX_DATA_KEYS});</script>"


def _script_position(html: str) -> int:
    """Just after the doctype, or the top when there is none.

    A script before the doctype would put the page in quirks mode. Only what a
    parser allows in front of one is skipped, in a loop because a pattern over
    it backtracks.
    """
    top = 1 if html.startswith("\ufeff") else 0
    at = top
    while at < len(html):
        if html[at] in " \t\n\f\r":
            at += 1
            continue
        if html.startswith("<!--", at):
            comment = _COMMENT.match(html, at)
            if comment is None:
                return top
            at = comment.end()
            continue
        is_doctype = html[at:at + 9].lower() == "<!doctype"
        if is_doctype or html.startswith("<?", at):
            end = html.find(">", at) + 1
            if end == 0:
                return top
            if is_doctype:
                return end
            at = end
            continue
        return top
    return top


_HTML_START = re.compile(r"\ufeff?\s*<[a-zA-Z!?]")


def is_html(text: str) -> bool:
    """Whether ``text`` starts as a page does: with a tag, a comment, a doctype or an XML declaration."""
    return _HTML_START.match(text) is not None


# --- what will not load ------------------------------------------------------

_FRAMES = frozenset({"iframe", "frame", "embed"})
_HREF_LOADS = frozenset({"link", "image", "feimage", "use", "script"})

# Each branch ends at the end of the text too, so nothing is scanned twice.
_CSS = re.compile(
    r"""/\*.*?(?:\*/|\Z)"""
    r"""|@import\s*(?:url\(\s*)?["']?(?P<imported>[^"');\s]*)["']?"""
    r"""|url\(\s*(?:"(?P<double>(?:\\.|[^"\\])*)"|'(?P<single>(?:\\.|[^'\\])*)'|(?P<bare>[^)]*))"""
    r"""|"(?:\\.|[^"\\\n])*|'(?:\\.|[^'\\\n])*""",
    re.S | re.I,
)
_SRCSET_ENTRY = re.compile(r"[\s,]*(\S+)([^,]*)")

# These and the script interfaces below can carry data out of a page in every
# browser but Chromium, where no header closes them, and a relic has no use for
# them (decision 11).
_CONNECTION_HINTS = frozenset({"preconnect", "dns-prefetch", "prefetch", "prerender", "modulepreload"})
_CHANNEL = r"(?:webkit|moz)?RTCPeerConnection|RTCDataChannel|WebTransport"
_CHANNEL_NAME = re.compile(_CHANNEL)
# Comments and strings are matched to be passed over, so that a page about one
# of these is not taken for a page that uses it. `window["WebTransport"]` counts.
_JS_CHANNEL = re.compile(
    r"""//[^\n]*|/\*.*?(?:\*/|\Z)"""
    rf"""|(?<=[\w$)\].])\[\s*["'`](?P<key>{_CHANNEL})["'`]\s*\]"""
    r"""|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?|`(?:\\.|[^`\\])*`?"""
    rf"""|(?<![\w$])(?P<name>{_CHANNEL})(?![\w$])""",
    re.S,
)


def unloadable_refs(html: str) -> list[str]:
    """Everything ``html`` asks a browser for that the document's policy refuses.

    A relic loads what is inside it: `data:` and `blob:` addresses, and a
    script or a stylesheet only as an element's text. Links to other sites are
    not listed. A script that fetches is not found.

    Connection hints and scripts that openly use WebRTC or WebTransport are
    listed as well. That is a help and not a boundary: a script that hides the
    name passes. What confines a relic is `policy`.

    The time this takes can grow with the square of ``html``'s length. For a
    file nobody has vetted, use `check.unloadable`.
    """
    finder = _RefFinder()
    finder.feed(html)
    finder.close()
    finder.finish_text()
    return list(dict.fromkeys(finder.found))


def _is_inline(address: str) -> bool:
    return address.lower().startswith(("data:", "blob:", "#"))


def _described(kind: str, address: str) -> str:
    if len(address) > _MAX_REF_CHARS:
        address = address[:_MAX_REF_CHARS] + "..."
    return f"{kind} {address}"


def _css_refs(css: str) -> Iterator[str]:
    for match in _CSS.finditer(css):
        if match["imported"]:
            # `style-src` has no `data:`, so an import never loads.
            yield _described("@import", match["imported"])
            continue
        address = (match["double"] or match["single"] or match["bare"] or "").strip()
        if address and not _is_inline(address):
            yield _described("url()", address)


def _srcset_refs(value: str) -> Iterator[str]:
    at = 0
    while match := _SRCSET_ENTRY.match(value, at):
        address = match[1]
        # A comma straight after an address ends its entry; there is no size.
        at = match.end(1) if address.endswith(",") else match.end()
        yield address.rstrip(",")


def _channels(script: str) -> Iterator[str]:
    if _CHANNEL_NAME.search(script) is None:
        return
    for match in _JS_CHANNEL.finditer(script):
        if match["name"] or match["key"]:
            yield match["name"] or match["key"]


def _is_script_type(value: str) -> bool:
    """Whether a browser runs a `<script>` of this type, rather than keeping it as data."""
    value = value.strip().lower()
    return value in ("", "module") or "javascript" in value or "ecmascript" in value


def _loads(tag: str, name: str, value: str, rel: str) -> bool:
    """Whether the document's policy lets this attribute's address load."""
    if name == "src" and tag in _FRAMES or name == "data":
        return value.lower() == "about:blank"
    if tag == "script" or (tag == "link" and "stylesheet" in rel):
        return False
    return _is_inline(value)


class _RefFinder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[str] = []
        # The text of the `<style>` or `<script>` being read, and which it is.
        self.text: list[str] | None = None
        self.text_tag = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        kind = next((value or "" for name, value in attrs if name == "type"), "")
        if tag == "style" or (tag == "script" and _is_script_type(kind)):
            self.text, self.text_tag = [], tag
        rel = next((value or "" for name, value in attrs if name == "rel"), "").lower()
        hints = [word for word in rel.split() if word in _CONNECTION_HINTS]
        if tag == "link" and hints:
            self.found.append(_described("<link rel>", " ".join(hints)))
        for name, value in attrs:
            value = (value or "").strip()
            if not value:
                continue
            if name.startswith("on"):
                self.found += [_described(f"<{tag} {name}>", channel) for channel in _channels(value)]
            elif name == "style":
                self.found += _css_refs(value)
            elif name == "srcset":
                self.found += [_described(f"<{tag} srcset>", address)
                               for address in _srcset_refs(value) if not _is_inline(address)]
            elif (
                name in ("src", "poster")
                or (name == "data" and tag == "object")
                or (name in ("href", "xlink:href") and tag in _HREF_LOADS)
            ) and not _loads(tag, name, value, rel):
                self.found.append(_described(f"<{tag} {name}>", value))

    def handle_data(self, data: str) -> None:
        if self.text is not None:
            self.text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == self.text_tag:
            self.finish_text()

    def finish_text(self) -> None:
        if self.text is None:
            return
        text, self.text = "".join(self.text), None
        if self.text_tag == "style":
            self.found += _css_refs(text)
        else:
            self.found += [_described("<script>", channel) for channel in _channels(text)]
