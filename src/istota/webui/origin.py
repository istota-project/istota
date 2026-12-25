"""The names an install answers at: which one a link uses, and which one a request came in at.

An install has one name, `[site] hostname`, or two: a local one may also be
served at `[site] public_hostname`. Every rule that depends on the name takes
it from here, and only ever as one of those two configured names; the `Host`
header picks between them and is never used itself.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from istota.config import is_loopback_hostname
from istota.sandbox.net_guard import resolved_name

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
    """The ``Host`` values a browser at the public name sends, lowercased; empty without one."""
    name = config.site.public_hostname if config else ""
    return frozenset({name, f"{name}:443"}) if name else frozenset()


def is_public_request(config: Config | None, host_header: str | None) -> bool:
    """Whether a request with this ``Host`` came in at `[site] public_hostname`.

    Whatever its port, and with a root dot too: a front matches the name alone
    and passes the rest on, and such a request must not get the local rules.
    """
    name = config.site.public_hostname if config else ""
    host = re.sub(r":[0-9]*$", "", (host_header or "").strip().lower())
    return bool(name) and host.removesuffix(".") == name


def proxy_hops(config: Config | None, host_header: str | None) -> int:
    """How many trusted proxies stand in front of a request with this ``Host``.

    One more at the public name: the tunnel, or the person's own. Without it
    everybody there is one address, and shares one rate limit.
    """
    hops = config.web.trusted_proxy_hops if config else 0
    return hops + 1 if hops > 0 and is_public_request(config, host_header) else hops


def is_on_the_other_name(config: Config | None, host_header: str | None, address: str) -> bool:
    """Whether ``address`` is at the name of this install the request did not come in at.

    False for an install with one name, and for an address at any name that is
    not the install's own. A loopback address counts on any port, since a
    cookie is held to the host alone; the public name on another port is a
    front of the operator's.
    """
    if not public_hosts(config):
        return False
    try:
        authority = urlsplit(address).netloc
        local = bool(authority) and is_loopback_hostname(authority.lower())
    except ValueError:
        return False
    return local if is_public_request(config, host_header) else authority.lower() in public_hosts(config)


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


def own_hosts(config: Config | None) -> tuple[str, ...]:
    """The install's names as a task's web tools refuse them: bare, lowercase, in ``xn--`` form.

    A loopback name is left out, since those tools refuse every loopback address
    and say so. `sandbox.net_guard.is_own_host` compares a host with these, and
    `istota-stack` reads the same names for the browser's container.
    """
    try:
        names = [host for host, _scheme in site_origins(config) if not is_loopback_hostname(host)]
        return tuple(resolved_name(urlsplit(f"//{name}").hostname or name) for name in names)
    except ValueError:
        return ()
