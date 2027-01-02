"""Whether an address somebody else wrote is one a browser may be given."""

from __future__ import annotations

from urllib.parse import urlsplit


def safe_http_url(url: str | None) -> str | None:
    """The URL with surrounding whitespace removed, if it is http(s) with a
    host; otherwise None (ISSUE-774).

    Every feed-supplied URL that can become an ``href`` or a ``src`` passes
    through here, on the way in (the poller) and on the way out (the routes'
    serializer, the CLI and the OPML export, for rows stored before this
    check). The scheme is parsed rather than prefix-matched, and a URL holding
    any control character is refused outright: browsers drop tabs and newlines
    anywhere in a URL, so ``java\tscript:`` is ``javascript:`` to them.
    """
    if not isinstance(url, str):
        return None
    candidate = url.strip()
    if not candidate:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return None
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return candidate
