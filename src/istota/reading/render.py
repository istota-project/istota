"""The one way in: somebody else's body as HTML the web UI can show.

``render`` cleans by the profile of its source and ends in ``sanitize_html``.
It does not raise on any input. What cannot be cleaned is shown as its plain
part, or as its words.

``clean.py`` needs ``bs4`` and the sanitizer ``nh3``, both from the ``feeds``
extra, and core code imports this package on installs without them. So nothing
here imports ``clean`` at the top, and without the two a body is escaped text.
"""

from __future__ import annotations

import html as html_module
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from istota.lib.html_clean import HAS_NH3, replace_control_characters
from istota.reading.profiles import Profile
from istota.reading.sanitize import (
    html_to_text, map_pictures, sanitize_html, sanitize_text_view, text_only,
)
from istota.reading.text_view import as_text_view

if TYPE_CHECKING:
    from istota.reading.clean import Cleaned

logger = logging.getLogger("istota.reading")


@dataclass(frozen=True)
class Body:
    html: str | None
    plain: str | None
    #: ``Content-Type: text/plain; format=flowed``, and its ``delsp=yes``. Only
    #: a letter's plain part is read by them.
    plain_flowed: bool = False
    plain_delsp: bool = False


@dataclass(frozen=True)
class Options:
    profile: Profile
    view: Literal["clean", "text"] = "clean"
    #: Without it a mail forwarded with Outlook is folded like a reply.
    subject: str = ""
    own_address: str = ""
    list_post: str | None = None
    #: Asked once for each picture of the web or of the mail (``cid:``), with its
    #: address. Answers with the address to write, a path below
    #: ``/istota/api/``, or with ``None`` to block the picture. Without it the
    #: pictures keep their addresses. The text view has none and does not ask.
    image_url: Callable[[str], str | None] | None = None


@dataclass(frozen=True)
class Reading:
    #: Sanitized.
    html: str
    #: The trailing history, sanitized, when the profile folds it. ``""`` when
    #: there is none.
    quoted_html: str
    #: All words before cleaning, as ``clean.Cleaned.text``.
    text: str
    web_url: str | None
    #: Pictures of ``html`` and ``quoted_html`` that ``Options.image_url`` gave
    #: no address for.
    blocked_images: int
    #: The HTML could not be read, so the plain part is shown.
    fell_back: bool


def render(body: Body, options: Options) -> Reading:
    """``body`` cleaned and sanitized."""
    try:
        cleaned = _clean(body, options)
        if cleaned is None:
            return _words_only(body, options.profile)
        html, text = cleaned.html, cleaned.text
        fell_back = not cleaned.was_read
        all_hidden = not html and bool(text)
        if options.profile.web_post and (fell_back or all_hidden):
            # A page's own script may reveal a body it hides, and here none
            # runs. Sanitizing alone loses nothing.
            html = sanitize_html(body.html)
            text, fell_back = html_to_text(html) or "", False
        shown, blocked = _shown(html, options)
        quoted, blocked_in_quoted = _shown(cleaned.quoted, options)
        return Reading(
            html=shown,
            quoted_html=quoted,
            text=text,
            web_url=cleaned.web_url,
            blocked_images=blocked + blocked_in_quoted,
            fell_back=fell_back,
        )
    except Exception as e:  # noqa: BLE001 — somebody else's input decides what is raised
        _log_failure(e)
        return _words_only(body, options.profile)


def _shown(html: str | None, options: Options) -> tuple[str, int]:
    """Cleaned HTML in the view that was asked for, and how many of its pictures
    are blocked. Ends in the sanitizer."""
    if options.view == "text":
        return sanitize_text_view(as_text_view(
            sanitize_html(html) or "", join_lines=options.profile.keep_lines,
        )), 0
    if options.image_url is None:
        return sanitize_html(html) or "", 0
    return map_pictures(sanitize_html(html, keep_cid=True) or "", options.image_url)


def _clean(body: Body, options: Options) -> Cleaned | None:
    """The cleaned body, or ``None`` without the packages it takes."""
    if not HAS_NH3:
        return None
    try:
        from istota.reading.clean import clean_mail
    except ImportError:
        return None
    try:
        return clean_mail(
            body.html, body.plain, own_address=options.own_address,
            subject=options.subject, list_post=options.list_post,
            profile=options.profile, flowed=body.plain_flowed, delsp=body.plain_delsp,
        )
    except Exception as e:  # noqa: BLE001 — as in `render`
        _log_failure(e)
    plain = clean_mail(
        None, body.plain, own_address=options.own_address, subject=options.subject,
        profile=options.profile, flowed=body.plain_flowed, delsp=body.plain_delsp,
    )
    return replace(plain, was_read=not body.html)


def _words_only(body: Body, profile: Profile) -> Reading:
    """Escaped text, which needs no sanitizer and has no pictures."""
    plain = (body.plain or "").strip()
    html = html_module.escape(plain, quote=False) or text_only(body.html or "") or ""
    # What nh3 would have replaced. A lone surrogate could not be stored.
    html = replace_control_characters(html.encode("utf-8", "replace").decode("utf-8"))
    return Reading(
        html=html,
        quoted_html="",
        text=" ".join(html_module.unescape(html).split()),
        web_url=None,
        blocked_images=0,
        fell_back=bool(body.html) and not profile.web_post,
    )


def _log_failure(error: Exception) -> None:
    # The type alone: the message of an exception can quote the body.
    logger.warning("reading: cleaning failed: %s", type(error).__name__)
