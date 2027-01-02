"""A sender's CSS without the addresses in it.

``without_addresses`` reads the tokens of CSS Syntax Level 3 and copies them as
they were written, except for what can load. That goes whatever it is inside of,
so nothing here has to know which rule or property a browser would accept:

* ``@import``, ``@font-face`` and ``@namespace``, as whole rules
* ``url()`` and every function that takes an address, which become ``none``.
  Most properties take that in place of a picture, so the colour beside it stays.
  A ``url()`` with an embedded PNG, JPEG, GIF or WebP stays too.
* ``attr()`` in any form but ``attr(name)``, as the others can turn what an
  attribute says into more than a string

Names are compared with their escapes read. ``var()`` stays: it puts in whole
tokens, which were read where the property was set, and cannot build a name.

What is written must be read by a browser as it was read here. So nothing is
taken out without something in its place (``ur@import;l(…)``), and a character
that only some browsers count as part of a name becomes one that all do.

Not ``tinycss2``: it is here only through the ``money`` extra, and it writes the
CSS anew from a tree.
"""

from __future__ import annotations

import re

_ESCAPE = r"(?:\\(?:[0-9A-Fa-f]{1,6}[ \t\n]?|[^\n0-9A-Fa-f]|\Z))"
_NAME = rf"(?:[A-Za-z0-9_\-\x80-\U0010ffff]|{_ESCAPE})"
_IDENT = rf"(?:(?:--|-?(?:[A-Za-z_\x80-\U0010ffff]|{_ESCAPE})){_NAME}*+)"
# Up to its quote, the end of the CSS, or a line break, which makes it a bad one.
_STRINGS = {q: rf"{q}[^{q}\\\n]*+(?:\\(?:[\s\S]|\Z)[^{q}\\\n]*+)*+" for q in "\"'"}
_STRING = "|".join(rf"{start}(?:{q}|\Z)" for q, start in _STRINGS.items())


def _spelled(letter: str) -> str:
    codes = "|".join(f"{ord(c):x}" for c in (letter, letter.upper()))
    return rf"(?:\\?{letter}|\\0{{0,4}}(?:{codes})[ \t\n]?)"


# Without quotes it is one token, up to the first ")" whatever comes before that.
_BARE_URL = (
    rf"(?i:{''.join(map(_spelled, 'url'))})\("
    r"""[ \t\n]*+(?!["'])(?P<address>(?:[^)\\]|\\[\s\S]|\\\Z)*+)(?:\)|\Z)"""
)
_TOKEN_RE = re.compile(
    r"(?P<comment>/\*[\s\S]*?(?:\*/|\Z))"
    r"|(?P<space>[ \t\n]+)"
    rf"|(?P<string>{_STRING})"
    rf"|(?P<bad_string>{'|'.join(_STRINGS.values())})"
    r"|(?P<html_comment><!--)|(?P<html_comment_end>-->)"
    rf"|(?P<url>{_BARE_URL})"
    rf"|(?P<number>[+\-]?(?:[0-9]*+\.)?[0-9]++(?:[eE][+\-]?[0-9]++)?(?:%|{_IDENT})?)"
    rf"|(?P<function>{_IDENT}\()|(?P<ident>{_IDENT})"
    rf"|(?P<rule>@{_IDENT})|(?P<hash>\#{_NAME}++)"
    r"|(?P<other>[\s\S])"
)
_ONE_STRING_RE = re.compile(rf"[ \t\n]*+({_STRING})[ \t\n]*+\)")
_ONE_NAME_RE = re.compile(rf"[ \t\n]*+{_IDENT}[ \t\n]*+\)")
_ESCAPE_RE = re.compile(r"\\(?:([0-9A-Fa-f]{1,6})[ \t\n]?|\n|([\s\S])|\Z)")
_VENDOR_RE = re.compile(r"\A-[a-z]+-")

# Without one of these there is no function, rule, escape, tag or comment.
_MAY_MATTER_RE = re.compile(r"[(@\\</]")
_DROPPED_RULES = frozenset({"import", "font-face", "namespace"})
_LOADING = frozenset({
    "url", "src", "image", "image-set", "image-rect", "cross-fade",
    "url-prefix", "domain", "alphaimageloader",
})
_KEPT_ADDRESS_RE = re.compile(
    r"data:image/(?:png|jpeg|jpg|gif|webp)[;,][A-Za-z0-9+/=;,%._\-]*", re.IGNORECASE,
)
# Above ASCII, what CSS Syntax no longer counts as part of a name.
_DISPUTED_RE = re.compile(
    "[\x80-\xb6\xb8-\xbf\xd7\xf7\u037e\u2000-\u200b\u200e-\u203e\u2041-\u206f\u2190-\u2bff"
    "\u2ff0-\u3000\ue000-\uf8ff\ufdd0-\ufdef\ufffe\uffff]"
)
_TAG_OPEN_RE = re.compile(r"(\\[^<])|\\?<")
_CLOSED_BY = {"(": ")", "[": "]", "{": "}"}


def without_addresses(css: str) -> str:
    """``css`` with nothing in it that loads, and no ``<``. For a stylesheet and
    for a ``style`` attribute alike."""
    # As the document will be encoded. Later "?" could part a name.
    css = css.encode("utf-8", "replace").decode("utf-8")
    if not _MAY_MATTER_RE.search(css):
        return css
    css = re.sub(r"\r\n?|\f", "\n", css).replace("\0", "\ufffd")
    out: list[str] = []
    open_blocks: list[str] = []
    pos = 0
    while token := _TOKEN_RE.match(css, pos):
        kind, text, pos = token.lastgroup, token[0], token.end()
        if kind == "comment":
            out.append("/**/")
        elif kind == "html_comment":
            # CSS skips it around a whole sheet, as Outlook writes it. Escaped
            # it would be part of the first selector and take that rule out.
            out.append(" ")
        elif kind == "bad_string":
            out.append(text[0])  # The line break that ends it is the next token.
        elif kind == "url":
            out.append(_address_written(token["address"]))
        elif kind == "function":
            name = _name(text[:-1])
            quoted = _ONE_STRING_RE.match(css, pos) if name == "url" else None
            simple = _ONE_NAME_RE.match(css, pos) if name == "attr" else None
            if quoted:
                out.append(_address_written(quoted[1][1:-1]))
                pos = quoted.end()
            elif simple:
                out.append(_written(text + simple[0]))
                pos = simple.end()
            elif name in _LOADING or name == "attr":
                out.append("none ")
                pos = _end_of_function(css, pos)
            else:
                out.append(_written(text))
                _open_or_close(token, open_blocks)
        elif kind == "rule" and _name(text[1:]) in _DROPPED_RULES:
            out.append("/**/")
            pos = _end_of_rule(css, pos, open_blocks[-1:])
        else:
            out.append(_written(text, is_name=kind not in ("string", "space")))
            _open_or_close(token, open_blocks)
            if text in ("u", "U") and css.startswith("+", pos):
                # Some browsers read "u+a" as one token, and "url(" after it.
                out.append("/**/")
    return "".join(out)


def _end_of_function(css: str, pos: int) -> int:
    open_blocks = [")"]
    while open_blocks and (token := _TOKEN_RE.match(css, pos)):
        pos = token.end()
        _open_or_close(token, open_blocks)
    return pos


def _end_of_rule(css: str, pos: int, parent: list[str]) -> int:
    """Behind the ``;`` or the block that ends the rule, or before the end of
    the block that the rule is in."""
    open_blocks: list[str] = []
    while token := _TOKEN_RE.match(css, pos):
        if not open_blocks and token[0] in parent:
            break
        pos = token.end()
        closed = _open_or_close(token, open_blocks)
        if not open_blocks and (token[0] == ";" or (closed and token[0] == "}")):
            break
    return pos


def _open_or_close(token: re.Match[str], open_blocks: list[str]) -> bool:
    """Whether ``token`` closes the last open block."""
    text = token[0]
    if token.lastgroup == "function":
        open_blocks.append(")")
    elif text in _CLOSED_BY:
        open_blocks.append(_CLOSED_BY[text])
    elif open_blocks and text == open_blocks[-1]:
        open_blocks.pop()
        return True
    return False


def _address_written(address: str) -> str:
    """The ``url()`` of an embedded picture, or what stands for any other. Its
    space keeps it apart from a name that follows at once."""
    address = _decoded(address).strip()
    return f"url({address})" if _KEPT_ADDRESS_RE.fullmatch(address) else "none "


def _written(text: str, *, is_name: bool = True) -> str:
    if is_name:
        text = _DISPUTED_RE.sub("\ufffd", text)
    return _TAG_OPEN_RE.sub(lambda m: m[1] or "\\3c ", text)


def _name(text: str) -> str:
    return _VENDOR_RE.sub("", _decoded(text).lower())


def _decoded(text: str) -> str:
    def character(escape: re.Match[str]) -> str:
        if escape[1]:
            code = int(escape[1], 16)
            return chr(code) if 0 < code < 0x110000 else "\ufffd"
        return escape[2] or ""

    return _ESCAPE_RE.sub(character, text) if "\\" in text else text
