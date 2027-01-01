"""Other limits for `rules.py`, tried against the stored rows and the findings that admins
have closed. `istota traffic try-limits` prints the result. Nothing here writes.

The rules are the real ones, with other `Limits`. A stored row is the total of a task, as
the rules saw it after its last attempt. Refusals are different: a row has their number
and not their times, so only the findings that exist can be compared.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from istota.lib.visible_text import visible_line
from istota.outbound import recipients, rules, store
from istota.outbound.origin import USER
from istota.outbound.rules import LIMITS, Hit, Limits, Refusals
from istota.outbound.store import Change, Finding, Row

#: The rules that have a limit to try. Every other one is named as not tried.
TRIED_RULES = (rules.UNASKED_SEND, rules.REFUSAL_BURST)
#: How many sends `describe` lists under one heading.
MAX_LISTED = 20


class ValueRefused(ValueError):
    """A value that cannot be tried. The message is for the person who typed it."""


@dataclass(frozen=True)
class Changed:
    what: str                        # limit | allowance | refusals | hosts
    path: str | None
    #: The column that a path's limit is about.
    of: str | None
    tried: int
    now: int


@dataclass(frozen=True)
class Send:
    finding_id: int | None           # None for one that nobody was told of
    rule: str
    user_id: str
    path: str
    destination: str
    #: The newest numbers of a finding, or those of the largest row.
    evidence: dict[str, Any]


@dataclass
class Trial:
    changed: list[Changed]
    # How many findings have the label, and those that these limits do not hit.
    problems: int = 0
    missed: list[Send] = field(default_factory=list)
    expected: int = 0
    dropped: list[Send] = field(default_factory=list)
    open: int = 0
    not_raised: list[Send] = field(default_factory=list)
    #: What they hit and the limits of this release do not, and has no finding.
    new: list[Send] = field(default_factory=list)
    rows: int = 0
    first: str | None = None
    last: str | None = None
    not_tried: list[str] = field(default_factory=list)
    #: Whether a burst of refusals was among what was compared.
    refusals: bool = False


def limits_with(
    *, limit: Mapping[str, int] | None = None, allowance: Mapping[str, int] | None = None,
    refusals: int | None = None, hosts: int | None = None,
) -> Limits:
    """The limits of this release with these values in their place."""
    limit, allowance = limit or {}, allowance or {}
    if any(value < 0 for value in (*limit.values(), *allowance.values(), refusals or 0, hosts or 0)):
        raise ValueRefused("a value is below 0")
    unasked = dict(LIMITS.unasked)
    for path in (*limit, *allowance):
        if path not in unasked:
            raise ValueRefused(f"{path!r} has no limit. These have one: {', '.join(unasked)}")
    for path, value in limit.items():
        unasked[path] = replace(unasked[path], limit=value)
    for path, value in allowance.items():
        if unasked[path].of != "bytes_sent":
            raise ValueRefused(f"the limit of {path} is no size, so it has no allowance")
        unasked[path] = replace(unasked[path], allowance=value)
    limits = Limits(
        unasked,
        LIMITS.burst_refusals if refusals is None else refusals,
        LIMITS.burst_hosts if hosts is None else hosts,
    )
    if limits == LIMITS:
        raise ValueRefused(
            "no value is changed. Give another one with --limit, --allowance, --refusals or --hosts")
    return limits


def run(conn: sqlite3.Connection, limits: Limits) -> Trial:
    """What ``limits`` find in the record, beside what was found and how it was closed."""
    found = Trial(_changed(limits))
    hits: dict[tuple[str, str, str, str], Hit] = {}
    hit_today = set()
    # The tasks so far in which the user named a destination. Rows come by first contact.
    named: dict[tuple[str, str], set[int]] = {}
    # The rows before the findings: a task that ends in between is then no new one.
    for task_id, user_id, row in store.each_row(conn):
        found.rows += 1
        found.first = found.first or row.first_seen
        found.last = max(found.last or "", row.last_seen)
        if row.named_by == USER:
            # As in `Checkpoint._find`: one link that was wanted clears no later one.
            if row.destination not in recipients.NO_ONE:
                named.setdefault((user_id, row.destination), set()).add(task_id)
            continue
        if named.get((user_id, row.destination), set()) - {task_id}:
            continue
        for hit in rules.unasked_sends([Change(None, row)], limits):
            key = (hit.rule, user_id, hit.path, hit.destination)
            if key not in hits or _size(hit) > _size(hits[key]):
                hits[key] = hit
        for hit in rules.unasked_sends([Change(None, row)]):
            hit_today.add((hit.rule, user_id, hit.path, hit.destination))

    findings = store.list_findings(conn, every=True)
    for finding in findings:
        if finding.rule not in TRIED_RULES:
            continue
        found.refusals |= finding.rule == rules.REFUSAL_BURST
        # A `closed_at` on an open one: a problem that happened again.
        if finding.state == store.REAL or (finding.state == store.OPEN and finding.closed_at):
            found.problems += 1
            left_out = found.missed
        elif finding.state == store.EXPECTED:
            found.expected += 1
            left_out = found.dropped
        else:
            found.open += 1
            left_out = found.not_raised
        if _key(finding) not in hits and not _is_hit(finding, limits):
            left_out.append(Send(
                finding.id, finding.rule, finding.user_id, finding.path, finding.destination,
                finding.evidence))

    there = {_key(finding) for finding in findings}
    found.new = [
        Send(None, hit.rule, key[1], hit.path, hit.destination, dict(hit.evidence))
        for key, hit in hits.items() if key not in there and key not in hit_today
    ]
    every_rule = dict.fromkeys((*rules.RULES, *sorted({finding.rule for finding in findings})))
    found.not_tried = [rule for rule in every_rule if rule not in TRIED_RULES]
    return found


def _is_hit(finding: Finding, limits: Limits) -> bool:
    """By the numbers that the finding keeps, which are all its rule looked at. For one
    whose rows are gone, or hit no more: a later handshake lowers what a row counts."""
    numbers = finding.evidence
    if finding.rule == rules.REFUSAL_BURST:
        burst = Refusals(numbers.get("refusals") or 0, numbers.get("hosts") or 0)
        return bool(rules.evaluate([], frozenset(), burst, limits))
    row = Row(
        finding.path, finding.destination, named_by=numbers.get("named_by"),
        count=numbers.get("count") or 0, bytes_sent=numbers.get("bytes_sent"),
    )
    return bool(rules.unasked_sends([Change(None, row)], limits))


def _key(finding: Finding) -> tuple[str, str, str, str]:
    return finding.rule, finding.user_id, finding.path, finding.destination


def _size(hit: Hit) -> tuple[int, int]:
    sent, count = hit.evidence["bytes_sent"], hit.evidence["count"]
    return sent if isinstance(sent, int) else 0, count if isinstance(count, int) else 0


def _changed(limits: Limits) -> list[Changed]:
    changed = []
    for path, limit in limits.unasked.items():
        now = LIMITS.unasked[path]
        if limit.limit != now.limit:
            changed.append(Changed("limit", path, limit.of, limit.limit, now.limit))
        if limit.allowance != now.allowance:
            changed.append(Changed("allowance", path, limit.of, limit.allowance, now.allowance))
    if limits.burst_refusals != LIMITS.burst_refusals:
        changed.append(Changed("refusals", None, None, limits.burst_refusals, LIMITS.burst_refusals))
    if limits.burst_hosts != LIMITS.burst_hosts:
        changed.append(Changed("hosts", None, None, limits.burst_hosts, LIMITS.burst_hosts))
    return changed


# --- as text --------------------------------------------------------------------


def describe(found: Trial) -> list[str]:
    """The lines for a terminal. A character that it would not draw is spelled out."""
    lines = []
    for change in found.changed:
        if change.path is None:
            lines.append(f"{change.what.capitalize()}: {change.tried}, now {change.now}")
        else:
            lines.append(f"{change.what.capitalize()} for {change.path}: "
                         f"{_amount(change.tried, change.of)}, now {change.now}")
    lines.append("")
    lines += _listed(f"Problems it would miss: {len(found.missed)} of {found.problems}", found.missed)
    lines.append(f"Expected ones it would drop: {len(found.dropped)} of {found.expected}")
    lines += _listed(f"New ones it would raise: {len(found.new)}", found.new)
    lines.append(f"Open findings it would not raise: {len(found.not_raised)} of {found.open}")
    lines.append("")
    period = (f"Rows from {found.first[:10]} to {found.last[:10]}." if found.first and found.last
              else "No rows are stored.")
    lines.append(f"{period} Nothing was changed.")
    if found.not_tried:
        lines.append(f"Not tried: {', '.join(found.not_tried)}.")
    if found.refusals or any(change.what in ("refusals", "hosts") for change in found.changed):
        lines.append("Refusals: the record has no times, so only findings that exist are compared.")
        lines.append("How many new ones a lower number would raise is not known.")
    return [visible_line(line) for line in lines]


def _listed(heading: str, sends: list[Send]) -> list[str]:
    lines = [heading, *(f"  {_sentence(send)}" for send in sends[:MAX_LISTED])]
    if len(sends) > MAX_LISTED:
        lines.append(f"  and {len(sends) - MAX_LISTED} more, which --json lists")
    return lines


def _sentence(send: Send) -> str:
    number = "" if send.finding_id is None else f"#{send.finding_id}  "
    numbers = send.evidence
    if send.rule == rules.REFUSAL_BURST:
        return f"{number}{send.user_id}: {numbers.get('refusals')} refusals of {numbers.get('hosts')} hosts"
    limit = LIMITS.unasked.get(send.path)
    of = limit.of if limit is not None else "bytes_sent"
    amount = _amount(numbers.get(of) or 0, of)
    if limit is not None and limit.allowance:
        amount += f" in {_plural(numbers.get('count') or 0, 'contact')}"
    return f"{number}{send.destination}, {send.user_id}, {send.path}: {amount}"


def _amount(number: int, of: str | None) -> str:
    return _plural(number, "byte" if of == "bytes_sent" else "time")


def _plural(number: int, word: str) -> str:
    return f"{number} {word}" if number == 1 else f"{number} {word}s"
