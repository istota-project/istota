"""The names an install answers at: which one a link uses, and which one a request came in at.

An install has one name, `[site] hostname`, or two: a local one may also be
served at `[site] public_hostname`. Every rule that depends on the name takes
it from here, and only ever as one of those two configured names; the `Host`
header picks between them and is never used itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from istota.config import is_loopback_hostname

if TYPE_CHECKING:
    from istota.config import Config


def external_origin(config: Config | None) -> tuple[str, str]:
    """The hostname and scheme to put in a link: the public name when there is one."""
    return site_origins(config)[0]


def request_origin(config: Config | None, host_header: str | None) -> tuple[str, str]:
    """The configured hostname and scheme of the name a request came in at.

    The public name when ``host_header`` is it, else `[site] hostname`, for a
    header naming neither too.
    """
    origins = site_origins(config)
    return origins[0] if is_public_request(config, host_header) else origins[-1]


def site_origins(config: Config | None) -> list[tuple[str, str]]:
    """Every hostname and scheme the web app is served at, the public one first."""
    if not config or not config.site.hostname:
        raise ValueError("site.hostname must be configured when web app is enabled")
    host = config.site.hostname
    origins = [(host, "http" if is_loopback_hostname(host) else "https")]
    if config.site.public_hostname:
        origins.insert(0, (config.site.public_hostname, "https"))
    return origins


def public_hosts(config: Config | None) -> frozenset[str]:
    """The ``Host`` values that mean the public name, lowercased; empty without one."""
    name = config.site.public_hostname if config else ""
    return frozenset({name, f"{name}:443"}) if name else frozenset()


def is_public_request(config: Config | None, host_header: str | None) -> bool:
    """Whether a request with this ``Host`` came in at `[site] public_hostname`."""
    return (host_header or "").strip().lower() in public_hosts(config)


def is_on_the_other_name(config: Config | None, host_header: str | None, address: str) -> bool:
    """Whether ``address`` is at the name of this install the request did not come in at.

    False for an install with one name, and for an address at any name that is
    not the install's own. A loopback address counts on any port, since a
    cookie is held to the host alone.
    """
    if not public_hosts(config):
        return False
    try:
        authority = urlsplit(address).netloc
        local = bool(authority) and is_loopback_hostname(authority.lower())
    except ValueError:
        return False
    return local if is_public_request(config, host_header) else is_public_request(config, authority)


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
