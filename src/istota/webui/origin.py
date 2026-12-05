"""Configured public origin, shared by web redirects and operator links."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from istota.config import Config


def external_origin(config: Config | None) -> tuple[str, str]:
    """Return hostname and scheme without trusting request headers."""
    if not config or not config.site.hostname:
        raise ValueError("site.hostname must be configured when web app is enabled")
    host = config.site.hostname
    # A bare `::1` has no name to urlsplit, and is taken as written.
    bare = urlsplit(f"//{host}").hostname or host
    scheme = "http" if bare in ("localhost", "127.0.0.1", "::1") else "https"
    return host, scheme


#: The path the SvelteKit app is served under (`web/svelte.config.js`).
WEB_UI_BASE_PATH = "/istota"


def web_ui_url(config: Config | None) -> str | None:
    """The web UI's public address, or None when it has none to link to.

    None when the web UI is off or `site.hostname` is unset, so a caller that
    puts the address in front of a user never hands out a relative link.
    """
    if not config or not config.web.enabled:
        return None
    try:
        host, scheme = external_origin(config)
    except ValueError:
        return None
    return f"{scheme}://{host}{WEB_UI_BASE_PATH}"
