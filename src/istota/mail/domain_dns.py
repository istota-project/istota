"""Which domain Istota's mail can use: the MX lookup and the suggested address.

The question goes to the host's own resolver. Asking a public DNS-over-HTTPS
service would tell a third party the name of every install.

A lookup never raises. One that could not be made, for whatever reason, a
missing `dnspython` included, is ``failed``, which is not the same as "no MX":
an MX moved on a wrong answer takes over the mail of everybody at the domain.

Blocking, for at most ``LOOKUP_SECONDS``: a web route calls it in a thread.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from istota.config import EmailAliasConfig, public_hostname_refusal

from .providers import get_provider, mx_matches

logger = logging.getLogger(__name__)

LOOKUP_SECONDS = 4.0

_PRIVATE_SUFFIXES = (".local", ".localdomain", ".lan", ".internal", ".home.arpa", ".test", ".invalid")


@dataclass(frozen=True)
class DomainMail:
    """What DNS says about mail at one name."""

    #: ``mx``, ``none``, ``no_mail`` (a null MX, RFC 7505) or ``failed``.
    state: str
    mx: tuple[str, ...] = ()
    #: The name is a CNAME, beside which DNS allows no MX.
    cname: bool = False


def lookup_domain_mail(domain: str) -> DomainMail:
    """The MX hosts of ``domain``, lowest preference first, and whether it is a CNAME."""
    try:
        import dns.exception  # noqa: PLC0415 - the email extra, absent from a lean install
        import dns.name  # noqa: PLC0415
        import dns.resolver  # noqa: PLC0415
    except ImportError:
        logger.info("mail domain: dnspython is not installed, so no MX lookup")
        return DomainMail("failed")

    deadline = time.monotonic() + LOOKUP_SECONDS

    def ask(rdtype: str) -> list:
        try:
            left = deadline - time.monotonic()
            if left <= 0:
                raise dns.exception.Timeout
            return list(resolver.resolve(name, rdtype, search=False, lifetime=left))
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return []

    try:
        name = dns.name.from_text(domain)
        resolver = dns.resolver.Resolver()
        cname = bool(ask("CNAME"))
        records = sorted(ask("MX"), key=lambda record: record.preference)
    except (dns.exception.DNSException, OSError, ValueError) as exc:
        logger.info("mail domain: the MX lookup failed (%s)", type(exc).__name__)
        return DomainMail("failed")
    hosts = tuple(str(record.exchange).rstrip(".").lower() for record in records)
    if hosts == ("",):
        return DomainMail("no_mail", cname=cname)
    return DomainMail("mx" if hosts else "none", hosts, cname)


Lookup = Callable[[str], DomainMail]


def public_name(name: str) -> str:
    """``name`` without its port where the public can reach it by DNS, lowercased, else empty."""
    name = name.strip().lower().partition(":")[0].rstrip(".")
    if not name or public_hostname_refusal(name) or name.endswith(_PRIVATE_SUFFIXES):
        return ""
    return name


def bot_local_part(bot_name: str) -> str:
    """The bot's name as the part of an address before the @."""
    plain = unicodedata.normalize("NFKD", bot_name).encode("ascii", "ignore").decode().lower()
    plain = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:40].strip("-")
    if not plain or plain in EmailAliasConfig().reserved_local_parts:
        return "istota"
    return plain


def suggest_address(
    *, bot_email: str, bot_name: str, site_name: str, tunnel: str, provider_id: str,
    lookup: Lookup | None = None,
) -> dict:
    """The address to offer for the bot, as ``{state, address, domain, reason, mx}``.

    ``state``: ``offer`` (fill it in, for the person to confirm), ``ask`` (the
    name has an MX this provider entry cannot judge, so the person says whether
    it is theirs), ``elsewhere`` (its mail goes to another provider),
    ``failed`` (could not check) or ``none``. Only ``offer`` and ``ask`` carry
    an address. ``reason`` is why this name: ``own_name``, ``matches``,
    ``no_mail``, ``tunnel`` or ``cname``.
    """
    nothing = {"state": "none", "address": "", "domain": "", "reason": "", "mx": []}
    provider = get_provider(provider_id) or get_provider("")
    name = public_name(site_name)
    if bot_email.strip() or not name or not provider.own_domain:
        return nothing
    local = bot_local_part(bot_name)

    def offer(domain: str, reason: str, *, state: str = "offer", mx: tuple[str, ...] = ()) -> dict:
        return {
            "state": state, "address": f"{local}@{domain}", "domain": domain,
            "reason": reason, "mx": list(mx),
        }

    if tunnel:
        # Before any lookup: Cloudflare answers for a proxied CNAME with
        # addresses, so DNS would say this name could hold an MX.
        return offer(f"mail.{name}", "tunnel")
    found = (lookup or lookup_domain_mail)(name)
    if found.state == "failed":
        return {**nothing, "state": "failed", "domain": name}
    if found.cname:
        return offer(f"mail.{name}", "cname")
    if found.state == "mx":
        if not provider.mx_names:
            return offer(name, "", state="ask", mx=found.mx)
        if mx_matches(provider, found.mx):
            return offer(name, "matches", mx=found.mx)
        return {**nothing, "state": "elsewhere", "domain": name, "mx": list(found.mx)}
    return offer(name, "no_mail" if found.state == "no_mail" else "own_name")


def check_address_domain(address: str, provider_id: str, *, lookup: Lookup | None = None) -> dict:
    """What DNS says about the domain of an address somebody entered, as
    ``{state, domain, mx}``.

    ``state``: ``ok`` (its MX is the chosen provider's), ``elsewhere`` (it is
    another's), ``mx`` (there is one, and this entry names no hosts to compare
    with), ``none``, ``no_mail``, ``cname`` (no MX, and none can be added),
    ``failed``, or empty when there is nothing to look up. A warning at most:
    the person may go on.
    """
    provider = get_provider(provider_id) or get_provider("")
    local, _, domain = address.strip().rpartition("@")
    domain = public_name(domain)
    if not local or not domain or not provider.own_domain:
        return {"state": "", "domain": "", "mx": []}
    found = (lookup or lookup_domain_mail)(domain)
    state = found.state
    if state == "mx" and provider.mx_names:
        state = "ok" if mx_matches(provider, found.mx) else "elsewhere"
    elif state == "none" and found.cname:
        state = "cname"
    return {"state": state, "domain": domain, "mx": list(found.mx)}


def describe(
    *, address: str, bot_email: str, bot_name: str, site_name: str, tunnel: str, provider_id: str,
    lookup: Lookup | None = None,
) -> dict:
    """What a page shows beside the bot's address: the suggestion, and the
    check of the ``address`` in its field.

    ``bot_email`` is the saved one, which alone decides whether to suggest.
    """
    asked: dict[str, DomainMail] = {}

    def once(name: str) -> DomainMail:
        if name not in asked:
            asked[name] = (lookup or lookup_domain_mail)(name)
        return asked[name]

    return {
        "suggestion": suggest_address(
            bot_email=bot_email, bot_name=bot_name, site_name=site_name, tunnel=tunnel,
            provider_id=provider_id, lookup=once,
        ),
        "domain": check_address_domain(address, provider_id, lookup=once),
    }
