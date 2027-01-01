"""The sites an admin allowed or blocked, as one task reads them.

`site_rules` holds a block for everyone or for one user, and an allow for everyone. One
user's allow is no row here: it is the chat grant in `egress_grants`. A block wins over
every other permission and covers what is below the name; an allow is the exact name.

This module reads, and names no writer, so a skill CLI may import it
(`tests/test_egress_grants.py`).

**`blocking` is the boundary.** A browser, a resolver and a proxy client each read more
spellings of one host than one, and a spelling compared as something else is a way around
a block. So both sides are brought into one form first, and folded further than any one of
them does: that can only cover more. Never use it for an allow.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import sqlite3
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import unquote

from istota.rooms import egress
from istota.sandbox.net_guard import _HOST_NAME, resolved_name

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address

#: An IPv4 address as `inet_aton` and a browser take it: one to four numbers, each
#: decimal, octal or hexadecimal, the last of which fills what is left.
_NUMBERS = re.compile(r"(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+)){0,3}")

#: One label of a name that can be blocked: the letters of `_HOST_NAME`, since a host such
#: as `my_bucket.example.net` is opened too.
_BLOCK_LABEL = re.compile(r"[a-z0-9_-]{1,63}")


@dataclass(frozen=True)
class SiteRules:
    """The rules one task runs with, read once at the start of an attempt."""

    blocked: frozenset[str] = frozenset()
    allowed: frozenset[str] = frozenset()  # for everyone; a user's own are grants

    def blocks(self, host: str) -> bool:
        """Whether a block covers ``host``. With any block there is, also True for what is
        neither a name nor an address: what cannot be compared is not opened."""
        if not self.blocked:
            return False
        if blocking(self.blocked, host) is not None:
            return True
        found = _one_spelling(host)
        return isinstance(found, str) and _HOST_NAME.fullmatch(found) is None


def read(conn: sqlite3.Connection, user_id: str) -> SiteRules:
    """The rules for everyone and the user's own.

    Raises what the database raises. A task whose blocks could not be read must not run.
    """
    blocked: set[str] = set()
    allowed: set[str] = set()
    for host, rule in conn.execute(
        "SELECT host, rule FROM site_rules WHERE user_id IN ('', ?)", (user_id,),
    ):
        if rule == "block":
            blocked.add(host)
        elif _is_public_name(host):
            allowed.add(host)
    return SiteRules(frozenset(blocked), frozenset(allowed))


def blocking(hosts: Iterable[str], host: str) -> str | None:
    """The entry of ``hosts`` that covers ``host``, the widest where several do."""
    asked = _one_spelling(host)
    for entry in sorted(hosts, key=lambda entry: (len(entry), entry)):
        covered = _one_spelling(entry)
        if asked == covered:
            return entry
        if isinstance(asked, str) and isinstance(covered, str) and asked.endswith(f".{covered}"):
            return entry
    return None


def list_rules(conn: sqlite3.Connection) -> list[dict]:
    """Every rule, the newest first."""
    return [dict(row) for row in conn.execute(
        "SELECT host, user_id, rule, note, set_by, set_at FROM site_rules "
        "ORDER BY set_at DESC, host, user_id, rule")]


def block_target(text: object) -> str:
    """The name or address ``text`` names, as a block stores it, or `RequestRefused`.

    Not through `_one_spelling`: a person is shown what is stored, and a form that only a
    resolver reads as an address is refused rather than guessed at.
    """
    # `network_requests` reads these rules itself.
    from istota.rooms.network_requests import RequestRefused

    if not isinstance(text, str):
        raise RequestRefused("invalid_host", "Name one site, such as example.com.")
    name = resolved_name(text.strip())
    address = _literal(name[1:-1] if name.startswith("[") and name.endswith("]") else name)
    if address is not None:
        return str(address)
    try:
        return egress._normal_host(name, label=_BLOCK_LABEL)
    except egress.EntryRefused as exc:
        raise RequestRefused("invalid_host", str(exc)) from None


def _is_public_name(host: str) -> bool:
    """Whether a stored allow is the exact name that the writer stores. One written by
    hand could hold a port, which as a grant means something else."""
    try:
        entry = egress.parse_entry(host)
    except egress.EntryRefused:
        return False
    return entry.kind == "host" and entry.value == host


def _one_spelling(host: str) -> str | _Address:
    """``host`` as an address, or as the one name that every spelling of it comes to."""
    name = resolved_name(_mapped(unquote(str(host).strip()))).strip("[]")
    address = _literal(name.partition("%")[0]) or _from_numbers(name)
    if address is not None:
        return address
    return ".".join(_folded_label(label) for label in name.split("."))


def _literal(text: str) -> _Address | None:
    """An address in its usual form, an IPv4 one inside an IPv6 one taken out."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None:
            return None
        return address.ipv4_mapped or address
    return address


def _from_numbers(name: str) -> ipaddress.IPv4Address | None:
    """`16909060`, `0x1020304` and `1.2.772` as the address they mean."""
    if _NUMBERS.fullmatch(name) is None:
        return None
    # A browser takes an empty hexadecimal number for zero, and `inet_aton` refuses it.
    numbers = ["0" if number == "0x" else number for number in name.split(".")]
    try:
        return ipaddress.IPv4Address(socket.inet_aton(".".join(numbers)))
    except OSError:
        return None


def _mapped(text: str) -> str:
    """``text`` as a browser maps a host: one form of each letter, none that is not drawn.

    Python's `idna` codec does this with Unicode 3.2, so a character from after that goes
    out as a name of its own, where a browser drops it or reads an ASCII letter.
    """
    if text.isascii():
        return text
    folded = unicodedata.normalize("NFKC", text).casefold()
    return unicodedata.normalize("NFKC", "".join(c for c in folded if not _is_dropped(c)))


def _is_dropped(character: str) -> bool:
    return unicodedata.category(character) == "Cf" or "VARIATION SELECTOR" in unicodedata.name(character, "")


def _folded_label(label: str) -> str:
    """An `xn--` label through the same mapping, so that what one side wrote with Unicode
    meets what the other had encoded already. One that comes to no name stays as it is."""
    if not label.startswith("xn--"):
        return label
    try:
        folded = resolved_name(_mapped(label[len("xn--"):].encode("ascii").decode("punycode")))
    except UnicodeError:
        return label
    return folded if _HOST_NAME.fullmatch(folded) else label
