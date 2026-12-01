"""Baileys releases on npm, and how far the sidecar's pin trails them (#1010).

The sidecar pins Baileys exactly and installs it from the lockfile, so a newer
release reaches a deployment only through `scripts/bump-baileys.sh`, a merge
and `istota-stack update`. `whatsapp.baileys_release` in doctor reads this to
say when that is due. One unauthenticated GET of the registry's document for
the package, through `lib/fixed_get`, the way `browser/chrome_release.py`
reads Google's.

**Newer means newer on the pinned line**, not newer by date or by npm's
`latest` tag. Baileys publishes two lines: 6.x under `legacy` and 7.x under
`latest`, a stranded `6.17.16` outranks every real 6.7.x by semver, and the
pin is on 7.x because 6.7.x has no PN to LID mapping. So only a release with
the pin's major version counts, and a prerelease counts only while the pin is
one. Versions compare by semver precedence, which is npm's order.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime

from istota.lib import fixed_get

PACKAGE = "@whiskeysockets/baileys"
REGISTRY_URL = "https://registry.npmjs.org/@whiskeysockets%2fbaileys"

#: The full document, which is the one carrying `time`, was about 250 KB in
#: December 2026 and grows with every release. A cut body does not parse.
MAX_BODY_BYTES = 8 << 20

_SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


class RegistryUnavailable(Exception):
    """The registry could not be read; the message is a short reason."""


@dataclass(frozen=True)
class Release:
    text: str
    published: datetime


def version_key(text: str | None) -> tuple | None:
    """A sort key in semver precedence for an exact version, else None.

    A release ranks above its own prereleases; prerelease identifiers compare
    numerically when numeric and as text otherwise, numeric below text, and a
    longer list above its own prefix.
    """
    if not isinstance(text, str):
        return None
    match = _SEMVER.fullmatch(text)
    if match is None:
        return None
    major, minor, patch, pre = match.groups()
    if pre is None:
        tail: tuple = (1,)
    else:
        identifiers = []
        for part in pre.split("."):
            if part.isdigit():
                identifiers.append((0, int(part), ""))
            else:
                identifiers.append((1, 0, part))
        tail = (0, tuple(identifiers))
    return (int(major), int(minor), int(patch), tail)


def _is_prerelease(text: str) -> bool:
    key = version_key(text)
    return key is not None and key[3][0] == 0


def parse_registry(body: bytes) -> list[Release]:
    """Every published, undeprecated version with its publish time.

    Versions come from `versions`, times from `time`: npm keeps a `time` entry
    for a version it has since unpublished, so `time` alone over-reports.
    """
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise RegistryUnavailable("not JSON") from exc
    if not isinstance(data, dict):
        raise RegistryUnavailable("not a package document")
    versions = data.get("versions")
    times = data.get("time")
    if not isinstance(versions, dict) or not isinstance(times, dict):
        raise RegistryUnavailable("no versions listed")
    releases = []
    for text, manifest in versions.items():
        if version_key(text) is None:
            continue
        if isinstance(manifest, dict) and manifest.get("deprecated"):
            continue
        stamp = times.get(text)
        if not isinstance(stamp, str):
            continue
        try:
            published = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if published.tzinfo is None:
            continue
        releases.append(Release(text, published))
    if not releases:
        raise RegistryUnavailable("no release could be read")
    return releases


def fetch_releases(timeout: float = 10.0) -> list[Release]:
    """One unauthenticated GET to the registry, no redirect followed and no proxy consulted."""
    try:
        status, body, _ = fixed_get.get(
            REGISTRY_URL, {"Accept": "application/json"}, timeout, max_body=MAX_BODY_BYTES,
        )
    except Exception as exc:  # noqa: BLE001 - a transport failure of any kind is one answer
        raise RegistryUnavailable(fixed_get.describe_failure(exc)) from exc
    if status != 200:
        raise RegistryUnavailable(f"HTTP {status}")
    return parse_registry(body)


def newer_on_line(pinned: str, releases: list[Release]) -> tuple[Release | None, datetime | None]:
    """The newest release on the pin's line, and since when the pin has been behind.

    Behind since the publish time of the oldest release newer than the pin,
    which is when a bump would first have changed it. `(None, None)` when
    nothing on the line is newer, or the pin is not an exact version.
    """
    pinned_key = version_key(pinned)
    if pinned_key is None:
        return None, None
    with_prereleases = _is_prerelease(pinned)
    newer = []
    for release in releases:
        key = version_key(release.text)
        if key is None or key[0] != pinned_key[0] or key <= pinned_key:
            continue
        if _is_prerelease(release.text) and not with_prereleases:
            continue
        newer.append((key, release))
    if not newer:
        return None, None
    newest = max(newer, key=lambda pair: pair[0])[1]
    since = min(release.published for _, release in newer)
    return newest, since
