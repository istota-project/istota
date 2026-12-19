"""The deterministic rules a translation passes before it is stored.

`check` runs on every model translation and on every admin's hand-written
text. It answers ``None`` for a usable translation or one code from
`FAILURES`; a string that fails stays English. The rules hold what a
translation may not change: the placeholders code fills in, the protected
strings and ``!commands`` a user types, and the shape of the message. A
translation may not add a link, an address, markup or a line.

`placeholders` is the one parser for ``{name}``, used for the English at
import (`registry._check_registry`) and for every translation here.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import TYPE_CHECKING

from istota.lib.addresses import addresses_in_text

if TYPE_CHECKING:
    from istota.i18n.registry import Template

# The codes `check` returns, in the order it tries them.
CHECKS = (
    "not_text",
    "placeholders",
    "protected",
    "commands",
    "addresses",
    "markup",
    "lines",
    "length",
)

# Every code `i18n_strings.failure` may hold: `check`'s, then the
# translator's and the admin page's.
FAILURES = CHECKS + ("no_answer", "missing", "back_check", "admin_rejected")

# A fixed sentence per code, for the admin page; never an echo of the text.
MESSAGES = {
    "not_text": "The translation is empty or holds a control character.",
    "placeholders": "The translation must keep every {placeholder} exactly, as often as the English has it, and no other braces.",
    "protected": "The translation must keep each protected phrase exactly as the English has it.",
    "commands": "The translation must keep the same !commands as the English.",
    "addresses": "The translation may not add a web address or an email address.",
    "markup": "The translation must use the same markup characters as the English.",
    "lines": "The translation must have as many lines as the English.",
    "length": "The translation is much longer than the English.",
    "no_answer": "The translator gave no usable answer.",
    "missing": "The translator's answer left this string out.",
    "back_check": "Translated back to English, this did not say the same thing.",
    "admin_rejected": "An admin rejected this translation.",
}

PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_COMMAND = re.compile(r"(?<![\w!])![a-z][a-z_-]*")
_URL = re.compile(r"https?://|www\.", re.IGNORECASE)
_MARKUP = ("`", "*", "_", "#", "[", "]", "<", ">", "|")
# Cc is every C0/C1 control; a line or paragraph separator would add a line
# that the `lines` count of "\n" cannot see.
_CONTROL_CATEGORIES = ("Cc", "Zl", "Zp")


def placeholders(text: str) -> Counter[str]:
    """Each ``{name}`` in ``text``, counted. Braces in any other form are not placeholders."""
    return Counter(PLACEHOLDER.findall(text))


def has_stray_brace(text: str) -> bool:
    """Whether ``text`` has a ``{`` or ``}`` outside a ``{name}`` placeholder.

    That covers ``{0}``, ``{a.b}``, ``{a:>3}``, ``{a!r}`` and ``{{``: none
    is a placeholder, and `render.safe_format` would leave each as text.
    """
    rest = PLACEHOLDER.sub("", text)
    return "{" in rest or "}" in rest


def has_control(text: str) -> bool:
    """Whether ``text`` holds a control character other than ``\\n``."""
    return any(
        ch != "\n" and unicodedata.category(ch) in _CONTROL_CATEGORIES for ch in text
    )


def clean(text: str) -> str:
    """The form a translation is stored in: stripped, then NFC."""
    return unicodedata.normalize("NFC", text.strip())


def check(template: Template, text: object) -> str | None:
    """``None`` when ``text`` is a usable translation of ``template``, else a code from `CHECKS`.

    The text is judged in the form it would be stored, `clean`'s.
    """
    if not isinstance(text, str):
        return "not_text"
    candidate = clean(text)
    english = template.english
    if not candidate or has_control(candidate):
        return "not_text"
    if placeholders(candidate) != placeholders(english) or has_stray_brace(candidate):
        return "placeholders"
    for kept in template.protected:
        if candidate.count(kept) != english.count(kept):
            return "protected"
    if set(_COMMAND.findall(candidate)) != set(_COMMAND.findall(english)):
        return "commands"
    if len(_URL.findall(candidate)) > len(_URL.findall(english)):
        return "addresses"
    if len(addresses_in_text(candidate)) > len(addresses_in_text(english)):
        return "addresses"
    for mark in _MARKUP:
        if candidate.count(mark) != english.count(mark):
            return "markup"
    if candidate.count("\n") != english.count("\n"):
        return "lines"
    if len(candidate) > 3 * len(english) + 40:
        return "length"
    return None
