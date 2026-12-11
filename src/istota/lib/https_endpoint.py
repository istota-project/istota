"""Which `host:port` an https URL names, strictly enough to hand it a credential.

The worktree reaper decides with it whether `git fetch origin` goes only to a
configured forge, and the devbox proxy whether git's credential request is for
the configured forge URL (ISSUE-1148). stdlib-only, imports nothing from `istota`.
"""

from __future__ import annotations

from urllib.parse import urlsplit


def https_host_port(url: str) -> str | None:
    """``host:port`` for a plain https URL, or None for anything else.

    Strict on purpose. Python's parser and libcurl read a backslash and userinfo
    differently, and this answer decides where a credential goes, so a URL they
    could disagree about names nothing. A credential in the URL is refused too.
    The hostname comes back lowercased and the port defaults to 443.
    """
    if any(c == "\\" or not c.isprintable() or c.isspace() for c in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or "@" in parts.netloc or not parts.hostname:
        return None
    return f"{parts.hostname}:{port or 443}"
