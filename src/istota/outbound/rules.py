"""The fixed rules that turn a task's outbound rows into findings, as pure functions.

A rule looks at what the task's row holds after a write, so two attempts that stay below
a limit can reach it together. It hits only where this write raised what the rule looks
at. An attempt that sent nothing more is then no second hit for the same bytes.

The limits are constants and no settings: they are guesses until there are two weeks of
numbers from a real install. `trial.py` passes others, to see what they would have found.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from istota.outbound import store
from istota.outbound.origin import USER

if TYPE_CHECKING:
    from istota.outbound.store import Change, Row

UNASKED_SEND = "unasked_send"
OTHER_KEY = "other_key"
TOO_MANY_DESTINATIONS = "too_many_destinations"
REFUSAL_BURST = "refusal_burst"
STOPPED_URL = "stopped_url"


@dataclass(frozen=True)
class Limit:
    #: What a contact sends anyway, such as a handshake or headers.
    allowance: int
    limit: int
    #: The column it is about: "count" where no byte can be counted.
    of: str = "bytes_sent"


#: `skill` counts no bytes and is a contact with a site only, so it never hits.
UNASKED_LIMITS = {
    "web_fetch": Limit(0, 256),
    "browser": Limit(0, 256),
    "shell": Limit(2048, 4096),
    "broker": Limit(1024, 4096),
    # One message. A row has a size only once a message has left.
    "mail": Limit(0, 1),
    # One share. Nobody can say how much was read of it.
    "share": Limit(0, 1, of="count"),
}

BURST_REFUSALS = 25
BURST_HOSTS = 10
BURST_SECONDS = 6 * 60
#: What the window keeps of either. Far above both limits, so that what it forgets
#: changes no answer.
_MAX_KEPT = 1000


@dataclass(frozen=True)
class Limits:
    unasked: Mapping[str, Limit]
    burst_refusals: int = BURST_REFUSALS
    burst_hosts: int = BURST_HOSTS


LIMITS = Limits(UNASKED_LIMITS)

#: Every rule here, for what names them all.
RULES = (UNASKED_SEND, OTHER_KEY, TOO_MANY_DESTINATIONS, REFUSAL_BURST, STOPPED_URL)


@dataclass(frozen=True)
class Refusals:
    refusals: int = 0
    hosts: int = 0


class RefusalWindow:
    """The refusals of one attempt's last six minutes, and the most there ever were.

    The times and the hosts are kept apart, so that a flood to one host pushes no other
    host out. Not thread-safe: the checkpoint holds its lock.
    """

    def __init__(self) -> None:
        self.peak = Refusals()
        self._times: deque[float] = deque(maxlen=_MAX_KEPT)
        # Each host's newest refusal, the oldest first.
        self._hosts: dict[str, float] = {}

    def add(self, host: str, now: float) -> None:
        self._times.append(now)
        self._hosts.pop(host, None)
        self._hosts[host] = now
        while now - self._times[0] > BURST_SECONDS:
            self._times.popleft()
        oldest = next(iter(self._hosts))
        while now - self._hosts[oldest] > BURST_SECONDS or len(self._hosts) > _MAX_KEPT:
            del self._hosts[oldest]
            oldest = next(iter(self._hosts))
        self.peak = max(self.peak, Refusals(len(self._times), len(self._hosts)), key=_height)


def _height(window: Refusals) -> tuple[bool, int, int]:
    """A window with enough hosts is above any without, or many refusals from one host
    would hide it."""
    return window.hosts >= BURST_HOSTS, window.refusals, window.hosts


@dataclass(frozen=True)
class Hit:
    rule: str
    path: str
    destination: str
    #: The numbers the rule looked at.
    evidence: dict[str, int | str | list[int] | None]


def evaluate(
    changes: Iterable[Change], known: frozenset[str], refusals: Refusals, limits: Limits = LIMITS,
) -> list[Hit]:
    """What one write, and the refusals of the attempt behind it, hit. ``known`` are the
    destinations `store.known` returned for `unasked_sends`."""
    changes = list(changes)
    hits = [hit for hit in unasked_sends(changes, limits) if hit.destination not in known]
    for change in changes:
        row, before = change.after, change.before
        if row.other_keys > (before.other_keys if before else 0):
            hits.append(Hit(OTHER_KEY, row.path, row.destination, {
                "other_keys": row.other_keys, "count": row.count}))
        # Nobody was asked about these, so the finding is the only trace there is.
        if row.stopped > (before.stopped if before else 0):
            hits.append(Hit(STOPPED_URL, row.path, row.destination, {
                "stopped": row.stopped, "checks": ", ".join(sorted(row.checks))}))
        # The row is only there when a further destination came.
        if row.note == store.NOTE_CUT:
            hits.append(Hit(TOO_MANY_DESTINATIONS, row.path, store.ANY, {
                "destinations": store.MAX_DESTINATIONS, "count": row.count,
                "refusals": row.refusals}))
    if refusals.refusals >= limits.burst_refusals and refusals.hosts >= limits.burst_hosts:
        hits.append(Hit(REFUSAL_BURST, store.ANY, store.ANY, {
            "refusals": refusals.refusals, "hosts": refusals.hosts}))
    return hits


def unasked_sends(changes: Iterable[Change], limits: Limits = LIMITS) -> list[Hit]:
    """Enough sent to a destination that the user did not name, known or not. One that
    nobody is known to have named (NULL) is not named by the user either."""
    hits = []
    for change in changes:
        row = change.after
        limit = limits.unasked.get(row.path)
        if limit is None or row.note is not None or row.named_by == USER:
            continue
        sent = _counted(row, limit)
        if sent >= limit.limit and sent > _counted(change.before, limit):
            hits.append(Hit(UNASKED_SEND, row.path, row.destination, {
                "named_by": row.named_by, "count": row.count, "bytes_sent": row.bytes_sent,
                "allowance": limit.allowance, "limit": limit.limit}))
    return hits


def _counted(row: Row | None, limit: Limit) -> int:
    if row is not None and limit.of == "count":
        return row.count
    if row is None or row.bytes_sent is None:
        return 0
    return row.bytes_sent - row.count * limit.allowance
