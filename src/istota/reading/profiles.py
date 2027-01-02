"""What each kind of outside body goes through in ``clean.py``.

Hidden elements, tracking pixels and emoji pictures are handled the same for
all. These are the rules that help one kind and would take content out of
another.
"""

from __future__ import annotations

from dataclasses import dataclass

ALL_MEDIA = frozenset({"img", "picture", "source", "video"})


@dataclass(frozen=True)
class Profile:
    name: str
    #: Unsubscribe and web-version links, and the publishers' own parts.
    drop_list_chrome: bool
    #: A first heading that repeats the subject.
    drop_repeated_title: bool
    #: The reader's own address, in text and in links.
    scrub_address: bool
    #: Redirects unwrapped, ``utm_`` and the like dropped.
    strip_tracking: bool
    #: The quoted history at the end goes to ``Reading.quoted_html``, and a
    #: plain part is read for its quotes and links (``plain.py``).
    fold_quotes: bool
    media: frozenset[str]
    #: A picture with any side of 32 px or less. Otherwise only one of 3 by 3.
    drop_small_pictures: bool
    #: A table with blocks in its cells is layout.
    flatten_tables: bool
    #: Each block is a line that a person typed: a blank one is kept, as in a mail
    #: of ``div`` lines or of Outlook's paragraphs without a margin, and the text
    #: view breaks such lines without starting a paragraph.
    keep_lines: bool
    #: A link with no site, which in a mail can only point into our own app. Its
    #: words stay.
    drop_relative_links: bool
    #: Written for a web page, with no plain part beside it. Text with no markup
    #: is split into paragraphs, a picture may have a ``srcset`` alone, and a
    #: body the cleaner cannot read is only sanitized.
    web_post: bool


#: RSS, Atom and Are.na.
POST = Profile(
    name="post",
    drop_list_chrome=False,
    drop_repeated_title=False,
    scrub_address=False,
    strip_tracking=True,
    fold_quotes=False,
    media=ALL_MEDIA,
    drop_small_pictures=False,
    flatten_tables=False,
    keep_lines=False,
    drop_relative_links=False,
    web_post=True,
)

#: Mail sent to a list.
NEWSLETTER = Profile(
    name="newsletter",
    drop_list_chrome=True,
    drop_repeated_title=True,
    scrub_address=True,
    strip_tracking=True,
    fold_quotes=False,
    media=ALL_MEDIA,
    drop_small_pictures=True,
    flatten_tables=True,
    keep_lines=False,
    drop_relative_links=True,
    web_post=False,
)

#: Mail from a person, and every other mail that is not to a list.
LETTER = Profile(
    name="letter",
    drop_list_chrome=False,
    drop_repeated_title=False,
    scrub_address=False,
    strip_tracking=True,
    fold_quotes=True,
    media=frozenset({"img"}),
    drop_small_pictures=False,
    flatten_tables=True,
    keep_lines=True,
    drop_relative_links=True,
    web_post=False,
)
