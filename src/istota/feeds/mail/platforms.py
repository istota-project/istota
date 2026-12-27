"""What Mailchimp, Buttondown and beehiiv put around a newsletter they send.

Unlike Substack and Semafor these carry anybody's design, so little is known of
the middle of a mail. What goes: the lines above the title, the "view this in
your browser" and "forwarded by a friend" lines, the sponsor's logo of a beehiiv
mail, and the footer with the address. A mail is known by its links and
pictures. What the patterns do not know stays.
"""

from __future__ import annotations

import html as html_module
import re

from istota.feeds.mail.blocks import Segment, blank, drop_empty_blocks, letters, segments_of

_PLATFORM_RE = re.compile(
    r'(?:href|src)="https?://(?:[a-z0-9-]+\.){0,4}'
    r"(?:list-manage\.com|mailchi\.mp|mcusercontent\.com|mailchimp\.com"
    r"|buttondown\.(?:com|email)|beehiiv\.com)/"
)
_CHROME_PICTURES = (
    "https://cdn-images.mailchimp.com/monkey_rewards/",
    # Buy Me a Coffee puts the sender's photo above every mail.
    "https://cdn.buymeacoffee.com/uploads/profile_pictures/",
)
# LiveIntent's ad slots, on a host name of each sender's own.
_AD_RE = re.compile(r"https?://sli\.[a-z0-9.-]{1,200}/imp\?")

# How far down a title or a "view in browser" line is looked for.
_TOP_SEGMENTS = 8
_FOOTER_SEGMENTS = 16
_FOOTER_LINE_CHARS = 200

_SUBJECT_TAG_RE = re.compile(r"^\s*\[[^\[\]]{1,60}\]\s*")
_BROWSER_RE = re.compile(
    r"(?:.{0,80}\W)?(?:view|read|open|see) (?:it|this(?: e-?mail| newsletter| issue)?)"
    r" (?:in full|online|in (?:your|a|the) (?:web )?browser)\W{0,3}",
    re.IGNORECASE,
)
_FORWARDED_RE = re.compile(
    r"(?:if (?:a friend|someone) forwarded (?:it|this)\b"
    r"|(?:received|got) this (?:e-?mail|newsletter) from a friend\?"
    r"|(?:was )?this (?:e-?mail|newsletter) (?:was )?forwarded to you\?).{0,200}",
    re.IGNORECASE,
)
_SPONSOR_RE = re.compile(
    r"(?:in partnership with|together with|presented by|sponsored by|brought to you by)\W{0,2}",
    re.IGNORECASE,
)
_FOOTER_RE = re.compile(
    r"this e-?mail was sent to\b"
    r"|you(?:['’]re| are) receiving this (?:e-?mail|newsletter) because\b"
    r"|our mailing address is\b"
    r"|want to change how you receive these e-?mails\b"
    r"|update your e-?mail preferences or unsubscribe\b"
    r"|add us to your address book\b"
    r"|share (?:and|&) subscribe\b"
    r"|powered by (?:mailchimp|buttondown|beehiiv)\b",
    re.IGNORECASE,
)
_COPYRIGHT_RE = re.compile(r"(?:copyright\b|©)", re.IGNORECASE)


def is_chrome_picture(src: str) -> bool:
    src = src.strip()
    return src.startswith(_CHROME_PICTURES) or bool(_AD_RE.match(src))


def drop_chrome(out: list[str], subject: str) -> None:
    """Take the service's own parts out of ``out``, a cleaned body, in place."""
    if not any(_PLATFORM_RE.search(piece) for piece in out if piece.startswith("<")):
        return
    segments = segments_of(out)
    dropped = _masthead(segments, subject) | _footer(out, segments)
    for i, segment in enumerate(segments):
        if _FORWARDED_RE.fullmatch(segment.text) or (
            i < _TOP_SEGMENTS and _BROWSER_RE.fullmatch(segment.text)
        ):
            dropped.add(i)
        elif _SPONSOR_RE.fullmatch(segment.text):
            dropped |= _sponsor(segments, i)
    for i in dropped:
        blank(out, segments[i])
    drop_empty_blocks(out)


def _masthead(segments: list[Segment], subject: str) -> set[int]:
    """The heading that says what the subject says, and what stands above it."""
    wanted = letters(_SUBJECT_TAG_RE.sub("", subject))
    if not wanted:
        return set()
    title = next((
        i for i, s in enumerate(segments[:_TOP_SEGMENTS])
        if re.fullmatch("h[1-6]", s.block) and not s.picture and letters(s.text) == wanted
    ), None)
    if title is None:
        return set()
    above = range(title)
    if any(not segments[i].text and not segments[i].picture for i in above):
        # A paragraph up there is the letter itself.
        return {title}
    # The one picture of a mail is kept wherever it stands.
    has_more = any(s.picture for s in segments[title + 1:])
    return {title} | {i for i in above if has_more or not segments[i].picture}


def _sponsor(segments: list[Segment], label: int) -> set[int]:
    """The label and the linked logo below it, or nothing without a logo."""
    after = label + 1
    if after < len(segments) and segments[after].picture and segments[after].href:
        return {label, after}
    return set()


def _footer(out: list[str], segments: list[Segment]) -> set[int]:
    """From the first line of the footer on, where only short lines follow it."""
    start = None
    for i in range(len(segments) - 1, max(-1, len(segments) - 1 - _FOOTER_SEGMENTS), -1):
        if _FOOTER_RE.match(segments[i].text or _opening(out, segments[i])):
            start = i
        if not segments[i].picture and not 0 < len(segments[i].text) <= _FOOTER_LINE_CHARS:
            break
    if start is None:
        return set()
    if start and _COPYRIGHT_RE.match(segments[start - 1].text):
        start -= 1
    return set(range(start, len(segments)))


def _opening(out: list[str], segment: Segment) -> str:
    """How a paragraph begins whose text is too long for :class:`Segment`."""
    words = ""
    for piece in out[segment.start:segment.end]:
        if not piece.startswith("<"):
            words += piece[:100]
        if len(words) >= 100:
            break
    return " ".join(html_module.unescape(words).split())
