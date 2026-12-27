"""What Substack puts around a post it mails, taken out so the post is left.

``clean.py`` calls this with the body as a list of tags and texts, one each. A
mail is known as Substack's by the links it holds, not by its sender, since a
publication can send from its own domain.

What goes: everything above the title, the byline up to "READ IN APP", the
offers, the buttons, and all from the Like / Comment / Restack bar on. A post cut
off for readers who do not pay keeps the line that says so. The patterns are
the English ones Substack writes; what they do not know stays.
"""

from __future__ import annotations

import html as html_module
import re
from urllib.parse import unquote

from istota.feeds.mail.blocks import Segment, blank, drop_empty_blocks, segments_of

_PICTURES = "https://substackcdn.com/image/"
_THUMBNAIL_PX = 160
_POST_LINK = "https://substack.com/app-link/post"
_CHAT_LINK = "https://open.substack.com/chat/posts"
_BAR_LINKS = (_POST_LINK, "https://open.substack.com/pub/")

# A byline is a few blocks. Further down, the words are the author's own.
_HEADER_SEGMENTS = 20

_BUTTONS = frozenset({
    "upgrade to paid", "subscribe", "subscribe now", "share", "leave a comment",
    "pledge your support", "refer a friend", "invite friends", "start trial",
    "send a gift", "give a gift subscription", "get more from substack",
    "join chat", "read in app",
})
_CUT_OFF_RE = re.compile(
    r"subscribe to .+ to unlock the rest\.?|keep reading with a .+ free trial", re.IGNORECASE,
)
_OFFER_RE = re.compile(
    r"you['’]re currently a free subscriber to .+"
    r"|invite your friends and earn rewards"
    r"|if you enjoy .+, share it with your friends and earn rewards when they subscribe\."
    r"|thanks for reading.*[!.] subscribe for free to receive new posts.*"
    r"|.+ is a reader-supported publication\. to receive new posts .+",
    re.IGNORECASE,
)
_THREAD_RE = re.compile(r"(.+) just started a thread", re.IGNORECASE)
_CHAT_RE = re.compile(
    r".+ just started a thread|join the chat for .+ now in the .+|from the .+ chat",
    re.IGNORECASE,
)


def is_chrome_picture(src: str) -> bool:
    """Whether a picture is an author's photo, a logo, the thumbnail of a linked
    post or a button.

    Its address says so: ``image/fetch/<transforms>/<source>``. A picture in the
    text is scaled to a width (``w_1100,c_limit``). A photo is not scaled, and
    the small ones are cropped (``w_72,h_72,c_fill``).
    """
    _, found, rest = src.strip().partition(_PICTURES + "fetch/")
    transforms, _, source = rest.partition("/")
    if not found or not source:
        return False
    if unquote(source).startswith("https://substack.com/img/email/"):
        return True
    parts = transforms.split(",")
    width = next((part[2:] for part in parts if part.startswith("w_")), None)
    if width is None:
        return True
    return "c_fill" in parts and width.isdecimal() and int(width[:6]) <= _THUMBNAIL_PX


def drop_chrome(out: list[str]) -> None:
    """Take Substack's own parts out of ``out``, a cleaned body, in place."""
    segments = segments_of(out)
    title = next((
        i for i, s in enumerate(segments) if s.block == "h1" and s.href.startswith(_POST_LINK)
    ), None)
    is_chat = any(s.href.startswith(_CHAT_LINK) for s in segments)
    if title is None and not is_chat:
        return
    dropped = {
        i for i, s in enumerate(segments)
        if (s.href and s.text.lower() in _BUTTONS)
        or _OFFER_RE.fullmatch(s.text)
        or (is_chat and _CHAT_RE.fullmatch(s.text))
    }
    if title is not None:
        dropped |= _around_the_post(segments, title)
    elif is_chat:
        _drop_author_name(out, segments, dropped)
    for i in dropped:
        blank(out, segments[i])
    drop_empty_blocks(out)


def _drop_author_name(out: list[str], segments: list[Segment], dropped: set[int]) -> None:
    """Take out the name a thread's message begins with, which the subject says."""
    started = (_THREAD_RE.fullmatch(s.text) for s in segments)
    author = next((match[1] for match in started if match), None)
    pieces = (
        n for i, s in enumerate(segments) if i not in dropped for n in range(s.start, s.end)
    )
    first = next((n for n in pieces if out[n].strip() and not out[n].startswith("<")), None)
    if author is None or first is None or html_module.unescape(out[first]).strip() != author:
        return
    out[first] = ""
    # The bold or the span it stood in is empty now.
    if 0 < first < len(out) - 1 and out[first + 1].startswith("</"):
        tag = out[first + 1][2:-1]
        if tag not in ("a", "div", "p") and out[first - 1].startswith(f"<{tag}"):
            out[first - 1] = out[first + 1] = ""


def _around_the_post(segments: list[Segment], title: int) -> set[int]:
    count = len(segments)
    picture_follows = any(s.picture for s in segments[title:])
    # The banner has the address of a picture in the text, so it goes by its
    # place, and stays when it is the only one.
    dropped = {i for i in range(title) if picture_follows or not segments[i].picture}

    body = title + 1
    for i in range(body, min(body + _HEADER_SEGMENTS, count)):
        if segments[i].href and segments[i].text.lower() == "read in app":
            has_subtitle = segments[body].block == "h3"
            dropped.update(range(body + has_subtitle, i + 1))
            body = i + 1
            break

    for i in range(body, count):
        segment = segments[i]
        if segment.href.startswith(_BAR_LINKS) and segment.text in ("Like", "Comment", "Restack"):
            dropped.update(range(i, count))
            break
        if segment.block == "h2" and _CUT_OFF_RE.fullmatch(segment.text):
            dropped.update(range(i + 1, count))
            break
    return dropped
