"""What Semafor puts around the items of a briefing it mails.

A briefing is a list of items, each below a "↓" and most with a number. What
goes: the masthead down to the sign-up link, the ads, the share buttons, the
"↓" and the number, the lines that offer another briefing, the sections that
are an offer as a whole, and the footer. A mail is known as Semafor's by its
sign-up link. The patterns are the ones Semafor writes; what they do not know
stays.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from istota.feeds.mail.blocks import Segment, blank, drop_empty_blocks, segments_of

_SITE = "https://semafor.com/"
_DIVIDER = "↓"
_OFFER_SECTIONS = frozenset({"plug", "semafor davos"})
_SIGN_UP_RE = re.compile(r"sign up for our free email briefings\W*", re.IGNORECASE)
_OFFER_RE = re.compile(r"for .+, subscribe to semafor['’]s .+ briefing\.\W*", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\d{1,2}")
_FOOTER_RE = re.compile(r"you['’]re receiving this email because\b", re.IGNORECASE)

_SIZE_RE = re.compile(r"-(\d{1,5})x(\d{1,5})\.")
# The strip that heads a section is over seven times as wide as it is high.
_STRIP_RATIO = 6


def is_chrome_picture(src: str) -> bool:
    """Whether a picture is an ad, a share button, or the logo or a strip."""
    try:
        url = urlsplit(src.strip())
        host = url.hostname
    except ValueError:
        return False
    if host == "sli.semafor.com":
        return True
    if host == "static.semafor.com":
        return url.path.startswith("/_app/static/images/")
    if host == "c.licasd.com":
        return url.path.startswith("/ads/")
    size = _SIZE_RE.search(url.path) if host == "img.semafor.com" else None
    return bool(size and int(size[1]) >= _STRIP_RATIO * int(size[2]))


def drop_chrome(out: list[str]) -> None:
    """Take Semafor's own parts out of ``out``, a cleaned body, in place."""
    segments = segments_of(out)
    masthead = next((
        i for i, s in enumerate(segments)
        if s.href.startswith(_SITE) and _SIGN_UP_RE.fullmatch(s.text)
    ), None)
    if masthead is None:
        return
    for i in _chrome(segments, masthead):
        blank(out, segments[i])
    drop_empty_blocks(out)


def _chrome(segments: list[Segment], masthead: int) -> set[int]:
    dropped = set(range(masthead + 1))
    in_offer = False
    for i in range(masthead + 1, len(segments)):
        text = segments[i].text
        if _FOOTER_RE.match(text):
            dropped.update(range(i, len(segments)))
            break
        starts_item = segments[i - 1].text == _DIVIDER
        if text == _DIVIDER:
            in_offer = False
        elif starts_item:
            in_offer = text.lower() in _OFFER_SECTIONS
        if (
            in_offer
            or text == _DIVIDER
            or (starts_item and _NUMBER_RE.fullmatch(text))
            or _OFFER_RE.fullmatch(text)
        ):
            dropped.add(i)
    return dropped
