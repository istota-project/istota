"""ICS feeds: a calendar a user shares with Istota by its secret address.

The address is a bearer secret. It is entered in the web UI only, stored under
the daemon-owned `secrets` service `sources.SECRET_SERVICE` (key: the source
id) and read only here, by the add route's one validating fetch and by the
scheduler's poll. No verb takes it, no log line names more than its host, and
no `FeedError` carries any part of it.

Every fetch goes through `sandbox.guarded_http.guarded_send`: up to three
redirects, each re-checked, the body capped at `[sharing] ics_max_bytes`, plain
http and private addresses only for a host granted to `sharing` in
`[private_hosts]`. The poll
(`poll_due_feeds`, the `sharing-ics-poll` gate) sends conditional GETs and
backs off with the feeds poller's own schedule; the last good body sits in
`shared_feed_cache`, and a task reads that, never the network.

`expand` turns a cached body into the occurrences in a window, recurrences
included and capped, for the calendar skill, which fences every text field.
A cancelled occurrence is not an occurrence. Received invitations, stored as a
calendar body, are expanded by the same function.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import logging
import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone, tzinfo
from urllib.parse import urlsplit, urlunsplit

from istota.lib.timezones import is_valid_timezone, offset_name
from istota.sandbox import guarded_http, net_guard
from istota.sharing import sources

logger = logging.getLogger("istota.sharing.ics")

KIND = "ics_feed"
MAX_URL_CHARS = 2048
NAME_MAX_CHARS = 120
MAX_REDIRECTS = 3
FETCH_TIMEOUT_SECONDS = 30.0
FETCH_DEADLINE_SECONDS = 90.0
MAX_OCCURRENCES = 2000
# Occurrences generated before the window: expansion walks a rule from
# DTSTART at about 3 µs an occurrence (counting it, then expanding it). A
# daily series from 1900 is 46,365 of them; one from year 1, 739,960. One
# series may walk MAX_WALKED_PER_SERIES and one listing MAX_WALKED, so one
# series that began centuries ago does not cut the rest.
MAX_WALKED_PER_SERIES = 50_000
MAX_WALKED = 200_000
# Proving that a rule matches no date walks it over one repetition of its
# pattern (`_matches_some_date`), up to 0.3 s for a daily one, so a listing
# finds at most this many and cuts every series with a rule after that.
MAX_BARREN_RULES = 4
# Units of each frequency in 400 Gregorian years, after which dates and
# weekdays repeat exactly (146,097 days is 20,871 weeks).
_CYCLE_UNITS = (400, 4800, 20871, 146097, 146097 * 24, 146097 * 1440, 146097 * 86400)
# The longest an erroring feed waits between tries: a provider that is down
# for a week is asked once a day, not every quarter hour.
MAX_BACKOFF_MINUTES = 24 * 60
POLL_BATCH = 200
_MAX_VALIDATOR_CHARS = 256
_HEADERS = {"Accept": "text/calendar, text/plain;q=0.5, */*;q=0.1", "User-Agent": "Istota calendar feed"}


class FeedError(Exception):
    """A feed that could not be added or read, as a fixed reason code and nothing else."""

    def __init__(self, code: str, *, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class FeedInfo:
    name: str | None


@dataclass(frozen=True)
class FeedEvent:
    """One occurrence, shaped like the CalDAV path's: naive wall clock plus its zone."""

    uid: str
    summary: str
    start: datetime
    end: datetime
    location: str | None
    description: str | None
    all_day: bool
    timezone: str | None
    recurring: bool = False


@dataclass
class WalkBudget:
    """What is left of `MAX_WALKED` and `MAX_BARREN_RULES` for one listing; pass one to every `expand` call it makes."""

    remaining: int = field(default_factory=lambda: MAX_WALKED)
    barren_left: int = field(default_factory=lambda: MAX_BARREN_RULES)


@dataclass
class PollReport:
    polled: int = 0
    changed: int = 0
    unchanged: int = 0
    failed: int = 0


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ addresses

def normalize_feed_url(raw: object, *, private_hosts) -> str:
    """The address as stored and fetched: ``webcal`` read as https, no fragment.

    Scheme and host are lowercased; path and query are kept as given, since a
    provider's secret is often in either. ``invalid_url`` for anything that
    is not an http(s) address with a host and no userinfo, ``host_refused``
    for plain http to a host not in ``private_hosts``.
    """
    if not isinstance(raw, str):
        raise FeedError("invalid_url")
    text = raw.strip()
    if not text or len(text) > MAX_URL_CHARS:
        raise FeedError("invalid_url")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise FeedError("invalid_url")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise FeedError("invalid_url") from None
    scheme = parts.scheme.lower()
    if scheme in ("webcal", "webcals"):
        scheme = "https"
    if scheme not in ("http", "https") or not parts.hostname:
        raise FeedError("invalid_url")
    if parts.username is not None or parts.password is not None:
        raise FeedError("invalid_url")
    host = net_guard.normal_host(parts.hostname)
    if not host:
        raise FeedError("invalid_url")
    if scheme == "http" and not net_guard.is_listed(host, private_hosts):
        raise FeedError("host_refused")
    name = f"[{host}]" if ":" in host else host
    netloc = name if port is None or port == guarded_http.default_port(scheme) else f"{name}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def remote_key(normalized_url: str) -> str:
    """The row's identity for a feed: the SHA-256 of its normalized address."""
    return hashlib.sha256(normalized_url.encode()).hexdigest()


def remote_host(normalized_url: str) -> str:
    """``host[:port]``, the only part of the address anything shows."""
    parts = urlsplit(normalized_url)
    scheme = parts.scheme
    return guarded_http.host_header(parts.hostname or "", parts.port or guarded_http.default_port(scheme), scheme)


# ----------------------------------------------------------------- validation

# The components a feed or invitation reader uses, by the component they sit in.
_READ_COMPONENTS = {
    None: frozenset({"VCALENDAR"}),
    "VCALENDAR": frozenset({"VEVENT", "VTIMEZONE"}),
    "VTIMEZONE": frozenset({"STANDARD", "DAYLIGHT"}),
}


def read_calendar(text):
    """``Calendar.from_ical``, without the properties of a VEVENT that do not parse.

    icalendar 7 keeps such a property as raw text (`vBroken`), which has no
    ``dt``, and the expansion library refuses the whole body over one. It
    still names each in the component's ``errors``. Every reader of a
    calendar somebody else wrote comes through here.
    """
    from icalendar import Calendar, vBroken

    calendar = Calendar.from_ical(text)
    for component in calendar.walk():
        for name, value in list(component.items()):
            values = value if isinstance(value, list) else [value]
            kept = [item for item in values if not isinstance(item, vBroken)]
            if len(kept) == len(values):
                continue
            if kept:
                component[name] = kept if len(kept) > 1 else kept[0]
            else:
                del component[name]
    return calendar


def _unread_components_removed(text: str) -> str:
    """``text`` without the components no reader here uses, alarms and to-dos among them.

    icalendar passes over an unreadable property of a VEVENT but raises for one in
    any other component, so one bad ``TRIGGER`` made a whole body unreadable
    (#1275). Folded lines are unfolded first, so a folded ``BEGIN`` is seen.
    """
    from icalendar.parser import Contentlines

    kept = []
    open_names: list[str] = []
    skipping = 0
    for line in Contentlines.from_ical(text):
        if not line:
            continue
        name, colon, value = line.partition(":")
        key = name.split(";", 1)[0].strip().upper() if colon else ""
        if skipping:
            if key == "BEGIN":
                skipping += 1
            elif key == "END":
                skipping -= 1
            continue
        if key == "BEGIN":
            component = value.strip().upper()
            if component not in _READ_COMPONENTS.get(open_names[-1] if open_names else None, ()):
                skipping = 1
                continue
            open_names.append(component)
        elif key == "END" and open_names:
            open_names.pop()
        kept.append(line)
    return "\r\n".join(kept) + "\r\n"


def parse_calendar(raw: bytes | str):
    """A feed's or a mailed part's VCALENDAR; raises if it does not parse.

    A body that fails is parsed again without the components no reader
    uses (`_unread_components_removed`), so a bad alarm or to-do costs the
    events nothing. The filter runs only then: it adds about a quarter to
    the parse of a large feed.
    """
    from icalendar.parser_tools import to_unicode

    text = to_unicode(bytes(raw) if isinstance(raw, bytearray) else raw)
    try:
        return read_calendar(text)
    except Exception:  # noqa: BLE001 - icalendar's failures are not one type; the retry raises its own
        return read_calendar(_unread_components_removed(text))


def _parse(raw: bytes):
    text = raw.decode("utf-8", errors="replace").lstrip("﻿").lstrip()
    if not text[:15].upper().startswith("BEGIN:VCALENDAR"):
        raise ValueError("not a calendar")
    calendar = parse_calendar(text)
    if getattr(calendar, "name", "") != "VCALENDAR":
        raise ValueError("not a calendar")
    return calendar


ZONED_PROPERTIES = ("DTSTART", "DTEND", "RECURRENCE-ID", "RDATE", "EXDATE")


def recurrence_id_unreadable(vevent) -> bool:
    """Whether `read_calendar` dropped a ``RECURRENCE-ID`` that did not parse, which leaves the VEVENT looking like a master."""
    return any(name == "RECURRENCE-ID" for name, _ in getattr(vevent, "errors", None) or ())


def drop_unplaceable(calendar) -> None:
    """Remove every VEVENT whose ``RECURRENCE-ID`` did not parse: a broken override, never a master."""
    for component in calendar.walk():
        component.subcomponents = [
            c for c in component.subcomponents
            if not (c.name == "VEVENT" and recurrence_id_unreadable(c))
        ]


def _drop_timeless(calendar) -> None:
    """Remove every VEVENT with no ``DTSTART``, which lists nothing and makes the expansion library refuse the body.

    `read_calendar` drops a ``DTSTART`` that does not parse, so one typo
    emptied a whole feed. Not for `itip`: a ``REPLY`` may carry no ``DTSTART``.
    """
    for component in calendar.walk():
        component.subcomponents = [
            c for c in component.subcomponents
            if not (c.name == "VEVENT" and c.get("DTSTART") is None)
        ]


def _public_zone(tzid: str) -> bool:
    """Whether icalendar resolves ``tzid`` from a zone database rather than the sender's VTIMEZONE."""
    from icalendar.timezone.windows_to_olson import WINDOWS_TO_OLSON

    clean = tzid.strip("/")
    return is_valid_timezone(clean) or is_valid_timezone(tzid) or clean in WINDOWS_TO_OLSON


def private_zones(calendar):
    """``calendar`` with each sender-defined VTIMEZONE renamed by its content, re-parsed; itself when it has none.

    icalendar caches a VTIMEZONE by TZID for the whole process, first
    definition winning, so two senders' "Customized Time Zone" would share
    one offset. A content-derived TZID keeps them apart and stays the same
    for the same zone sent again. `itip` stores invitations under it, and
    `expand` applies it to every body it reads, feeds included.
    """
    renamed: dict[str, str] = {}
    for vtimezone in calendar.walk("VTIMEZONE"):
        tzid = str(vtimezone.get("TZID", "") or "")
        if not tzid or tzid in renamed or _public_zone(tzid):
            continue
        digest = hashlib.sha256(vtimezone.to_ical()).hexdigest()[:12]
        renamed[tzid] = f"{tzid}-{digest}"
    if not renamed:
        return calendar
    for vtimezone in calendar.walk("VTIMEZONE"):
        tzid = str(vtimezone.get("TZID", "") or "")
        if tzid in renamed:
            vtimezone["TZID"] = renamed[tzid]
    for vevent in calendar.walk("VEVENT"):
        for name in ZONED_PROPERTIES:
            raw = vevent.get(name)
            for item in raw if isinstance(raw, list) else [raw]:
                params = getattr(item, "params", None)
                if params and str(params.get("TZID", "")) in renamed:
                    params["TZID"] = renamed[str(params["TZID"])]
    return read_calendar(calendar.to_ical())


_ESCAPED = re.compile(r"\\([\\;,nN])")


def validate_feed(raw: bytes) -> FeedInfo:
    """The feed's name if ``raw`` parses as a VCALENDAR; ``not_a_calendar`` otherwise."""
    from icalendar import vUnknown

    if not raw:
        raise FeedError("not_a_calendar")
    try:
        calendar = _parse(raw)
    except Exception:
        raise FeedError("not_a_calendar") from None
    name = calendar.get("X-WR-CALNAME", "")
    # icalendar leaves the escapes in a property it does not know, unless the
    # feed names its type.
    if isinstance(name, vUnknown):
        name = _ESCAPED.sub(lambda m: " " if m[1] in "nN" else m[1], name)
    return FeedInfo(name=" ".join(str(name).split())[:NAME_MAX_CHARS] or None)


# ------------------------------------------------------------------- fetching

def _retry_after(value: str | None) -> int | None:
    if value and value.strip().isdigit():
        return int(value.strip())
    return None


def _fetch(config, url: str, *, etag: str | None = None, last_modified: str | None = None):
    """One guarded GET; the answer for a 200 or 304, `FeedError` for anything else."""
    headers = dict(_HEADERS)
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    with guarded_http.new_client(timeout=FETCH_TIMEOUT_SECONDS) as client:
        try:
            response = guarded_http.guarded_send(
                client, "GET", url,
                private_hosts=config.sharing.private_hosts,
                max_bytes=config.sharing.ics_max_bytes,
                timeout=FETCH_TIMEOUT_SECONDS,
                deadline_seconds=FETCH_DEADLINE_SECONDS,
                max_redirects=MAX_REDIRECTS,
                headers=headers,
            )
        except guarded_http.GuardRefused as exc:
            raise FeedError(exc.code) from None
    if response.status_code in (200, 304):
        return response
    raise FeedError(
        f"http_{response.status_code}",
        retry_after=_retry_after(response.headers.get("retry-after")),
    )


def _validator(value: str | None) -> str | None:
    if value and len(value) <= _MAX_VALIDATOR_CHARS:
        return value
    return None


def _store_cache(conn: sqlite3.Connection, source_id: int, response, fetched_at: str) -> None:
    conn.execute(
        "INSERT INTO shared_feed_cache (source_id, body, etag, last_modified, fetched_at)"
        " VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET body = excluded.body,"
        " etag = excluded.etag, last_modified = excluded.last_modified,"
        " fetched_at = excluded.fetched_at",
        (source_id, response.content, _validator(response.headers.get("etag")),
         _validator(response.headers.get("last-modified")), fetched_at),
    )


def read_cached(conn: sqlite3.Connection, source_id: int) -> bytes | None:
    """The feed's last good body, or None. The caller has the source from `sources_for_task`."""
    row = conn.execute(
        "SELECT body FROM shared_feed_cache WHERE source_id = ?", (source_id,),
    ).fetchone()
    return bytes(row[0]) if row is not None else None


def cache_times(conn: sqlite3.Connection, source_id: int) -> str | None:
    """When the cached body was fetched, or None."""
    row = conn.execute(
        "SELECT fetched_at FROM shared_feed_cache WHERE source_id = ?", (source_id,),
    ).fetchone()
    return row[0] if row is not None else None


# --------------------------------------------------------------------- adding

def add_feed(conn: sqlite3.Connection, config, user_id: str, url: str) -> int:
    """Subscribe ``user_id`` to the feed at ``url``; its source id.

    Fetches once and validates before anything is written, then writes the
    row, the address and the cache in one transaction. A feed the user
    already has raises `sources.SourceExists` with its id; one they removed is
    reactivated under its old id with the address given now.
    """
    settings = config.sharing
    normalized = normalize_feed_url(url, private_hosts=settings.private_hosts)
    key = remote_key(normalized)
    existing = sources.find_source(conn, user_id, KIND, key)
    if existing is not None and existing.state in sources.REACHABLE_STATES:
        raise sources.SourceExists(existing.id)
    if len(sources.sources_for_user(conn, user_id, kinds=(KIND,))) >= settings.ics_max_feeds_per_user:
        raise FeedError("too_many_feeds")

    response = _fetch(config, normalized)
    if response.status_code != 200:
        # A 304 to a request that named no validator is not an answer.
        raise FeedError(f"http_{response.status_code}")
    info = validate_feed(response.content)
    host = remote_host(normalized)
    extras = {"name": info.name} if info.name else {}
    now = datetime.now(timezone.utc)

    from istota.credentials import store as secrets_store

    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Read again under the write lock: a second add may have landed during the fetch.
        existing = sources.find_source(conn, user_id, KIND, key)
        if existing is not None and existing.state in sources.REACHABLE_STATES:
            raise sources.SourceExists(existing.id)
        if len(sources.sources_for_user(conn, user_id, kinds=(KIND,))) >= settings.ics_max_feeds_per_user:
            raise FeedError("too_many_feeds")
        if existing is not None:
            source_id = existing.id
            sources.set_state(conn, source_id, user_id, "active")
            sources.set_details(conn, source_id, user_id, remote_host=host, extras=extras)
        else:
            source_id = sources.create_source(
                conn, user_id=user_id, kind=KIND, state="active", remote_host=host,
                remote_key=key, access="read", extras=extras,
            )
        secrets_store.set_secret(
            None, user_id, sources.SECRET_SERVICE, str(source_id), normalized, connection=conn,
        )
        _store_cache(conn, source_id, response, _iso(now))
        sources.set_poll_times(
            conn, source_id, user_id, last_ok_at=_iso(now),
            next_poll_at=_iso(now + timedelta(seconds=settings.ics_poll_interval)),
        )
    except BaseException:
        conn.rollback()
        raise
    logger.info("ics_feed_added source=%s user=%s host=%s", source_id, user_id, host)
    return source_id


def remove_feed(conn: sqlite3.Connection, user_id: str, source_id: int) -> bool:
    """Unsubscribe: the row goes to ``revoked`` and takes its address and cache with it."""
    source = sources.get_source(conn, source_id, user_id)
    if source is None or source.kind != KIND or source.state == "revoked":
        return False
    removed = sources.revoke(conn, source_id, user_id, reason="user_removed")
    if removed:
        logger.info("ics_feed_removed source=%s user=%s", source_id, user_id)
    return removed


# -------------------------------------------------------------------- polling

def _due_feeds(conn: sqlite3.Connection, now: datetime) -> list[sources.SharedSource]:
    return sources.due_sources(conn, KIND, _iso(now), limit=POLL_BATCH)


def _base_minutes(config) -> int:
    return max(1, -(-int(config.sharing.ics_poll_interval) // 60))


def _next_after_failure(config, error_count: int, code: str, retry_after: int | None,
                        now: datetime) -> datetime:
    from istota.feeds.poller import _backoff_interval, _rate_limit_interval

    base = _base_minutes(config)
    if code == "http_429":
        minutes = _rate_limit_interval(base, retry_after)
    else:
        minutes = _backoff_interval(base, error_count, MAX_BACKOFF_MINUTES)
    return now + timedelta(minutes=minutes)


def _poll_one(config, source: sources.SharedSource, now: datetime) -> str:
    """Fetch one feed and record the result; ``changed``, ``unchanged`` or ``failed``."""
    from istota import db
    from istota.credentials import store as secrets_store

    with db.get_db(config.db_path) as conn:
        try:
            url = secrets_store.get_secret(
                None, source.user_id, sources.SECRET_SERVICE, str(source.id),
                connection=conn, touch=False, strict=True,
            )
        except Exception:
            url = False
        if url is None:
            sources.revoke(conn, source.id, source.user_id, reason="secret_missing")
            conn.commit()
            logger.warning("ics_poll source=%s reason=secret_missing", source.id)
            return "failed"
        validators = conn.execute(
            "SELECT etag, last_modified FROM shared_feed_cache WHERE source_id = ?", (source.id,),
        ).fetchone()

    code, retry_after, response, info = None, None, None, None
    if url is False:
        code = "secret_unreadable"
    else:
        try:
            response = _fetch(
                config, url,
                etag=validators[0] if validators else None,
                last_modified=validators[1] if validators else None,
            )
            if response.status_code == 200:
                info = validate_feed(response.content)
        except FeedError as exc:
            code, retry_after = exc.code, exc.retry_after

    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = sources.get_source(conn, source.id, source.user_id)
        if current is None or current.state not in sources.REACHABLE_STATES:
            conn.commit()
            return "failed"
        if code is not None:
            sources.set_state(conn, source.id, source.user_id, "error", reason=code)
            nxt = _next_after_failure(config, current.error_count + 1, code, retry_after, now)
            sources.set_poll_times(conn, source.id, source.user_id, next_poll_at=_iso(nxt))
            conn.commit()
            logger.info("ics_poll source=%s host=%s reason=%s", source.id, source.remote_host, code)
            return "failed"
        if current.state == "error":
            sources.set_state(conn, source.id, source.user_id, "active")
        outcome = "unchanged"
        if response.status_code == 200:
            _store_cache(conn, source.id, response, _iso(now))
            extras = dict(current.extras)
            if info.name:
                extras["name"] = info.name
            else:
                extras.pop("name", None)
            sources.set_details(conn, source.id, source.user_id, extras=extras)
            outcome = "changed"
        sources.set_poll_times(
            conn, source.id, source.user_id, last_ok_at=_iso(now),
            next_poll_at=_iso(now + timedelta(seconds=config.sharing.ics_poll_interval)),
        )
        conn.commit()
        return outcome


def poll_due_feeds(config, now: datetime | None = None) -> PollReport:
    """Fetch every feed that is due, one at a time; never raises.

    One feed's failure is recorded on its row and the loop goes on. Nothing is
    polled without the master key, since every address is encrypted with it
    and reading none would look like every secret gone.
    """
    from istota import db
    from istota.credentials import store as secrets_store

    report = PollReport()
    now = now or datetime.now(timezone.utc)
    try:
        if not secrets_store.secret_key_available():
            return report
        with db.get_db(config.db_path) as conn:
            due = _due_feeds(conn, now)
    except Exception as exc:  # noqa: BLE001 - the gate never raises
        logger.warning("ics_poll_scan_failed class=%s", type(exc).__name__)
        return report
    for source in due:
        try:
            outcome = _poll_one(config, source, now)
        except Exception as exc:  # noqa: BLE001 - one feed never stops the others
            logger.warning("ics_poll_failed source=%s class=%s", source.id, type(exc).__name__)
            outcome = "failed"
        report.polled += 1
        setattr(report, outcome, getattr(report, outcome) + 1)
    return report


# ------------------------------------------------------------------ expansion

def _as_reference(value, reference: datetime) -> datetime:
    """``value`` (a date or datetime) in a form comparable with ``reference``."""
    if not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    if reference.tzinfo is None:
        return value.replace(tzinfo=None)
    if value.tzinfo is None:
        return value.replace(tzinfo=reference.tzinfo)
    return value


def _zone_name(prop, value: datetime) -> str | None:
    """The zone a timed occurrence is named by: its TZID where a zone database loads it, else its offset.

    A sender-defined zone (an Outlook "Customized Time Zone", or one
    `private_zones` renamed) loads nowhere else, so its offset at this
    occurrence is the name the calendar skill can read, as on the CalDAV path.
    """
    tzid = prop.params.get("TZID") if hasattr(prop, "params") else None
    if value.tzinfo is None:
        return str(tzid) if tzid else None
    name = str(tzid) if tzid else _display_name(value.tzinfo)
    if not is_valid_timezone(name) and value.utcoffset() is not None:
        return offset_name(value.utcoffset())
    return name


def _text(component, name: str) -> str | None:
    value = component.get(name)
    return str(value) if value is not None and str(value) else None


def _series_uids(calendar) -> set[str]:
    """UIDs that are series: a rule or RDATE on the master, or any override.

    Read off the body, since `recurring_ical_events` stamps RECURRENCE-ID on
    a single event's occurrence too. The calendar skill's `_is_series` is the
    same rule for one CalDAV object.
    """
    uids = set()
    for component in calendar.walk("VEVENT"):
        if any(name in component for name in ("RECURRENCE-ID", "RRULE", "RDATE")):
            uids.add(str(component.get("UID", "")))
    return uids


def _display_name(zone: tzinfo) -> str:
    key = getattr(zone, "key", None)
    if key:
        return key
    name = str(zone)
    return "UTC" if name.upper() == "UTC" else name


def _event(component, *, recurring: bool = False, display_zone: tzinfo | None = None) -> FeedEvent:
    dtstart = component.get("DTSTART")
    dtend = component.get("DTEND")
    start = dtstart.dt
    all_day = not isinstance(start, datetime)
    end = dtend.dt if dtend is not None else (start + timedelta(days=1) if all_day else start)
    zone = None
    if all_day:
        start = datetime.combine(start, time.min)
        end = datetime.combine(end if not isinstance(end, datetime) else end.date(), time.min)
    elif display_zone is not None and start.tzinfo is not None:
        zone = _display_name(display_zone)
        start = start.astimezone(display_zone).replace(tzinfo=None)
        if isinstance(end, datetime):
            end = end.astimezone(display_zone).replace(tzinfo=None) if (
                end.tzinfo is not None) else end.replace(tzinfo=None)
        else:
            end = datetime.combine(end, time.min)
    else:
        zone = _zone_name(dtstart, start)
        start = start.replace(tzinfo=None)
        if isinstance(end, datetime):
            end = end.astimezone(dtstart.dt.tzinfo).replace(tzinfo=None) if (
                end.tzinfo is not None and dtstart.dt.tzinfo is not None) else end.replace(tzinfo=None)
        else:
            end = datetime.combine(end, time.min)
    return FeedEvent(
        uid=str(component.get("UID", "")),
        summary=_text(component, "SUMMARY") or "Untitled",
        start=start, end=end,
        location=_text(component, "LOCATION"),
        description=_text(component, "DESCRIPTION"),
        all_day=all_day, timezone=zone,
        recurring=recurring,
    )


def is_cancelled(component) -> bool:
    return str(component.get("STATUS", "") or "").strip().upper() == "CANCELLED"


def _rule(text: str, first: datetime):
    from dateutil.rrule import rrulestr

    try:
        return rrulestr(text, dtstart=first)
    except (ValueError, TypeError, OverflowError):
        pass
    # An UNTIL in a form DTSTART's does not take; without it the count can only be higher.
    kept = [part for part in text.split(";") if not part.strip().upper().startswith("UNTIL=")]
    try:
        return rrulestr(";".join(kept), dtstart=first)
    except (ValueError, TypeError, OverflowError):
        return None


def _instant(value, reference: datetime) -> datetime:
    """``value`` (a date or datetime) as a point that sorts across zones: in UTC where it has one."""
    moment = _as_reference(value, reference)
    return moment.astimezone(timezone.utc) if moment.tzinfo is not None else moment


def _sequence(component) -> int:
    try:
        return int(component.get("SEQUENCE", -1))
    except (TypeError, ValueError):
        return -1


def _masters(calendar) -> list:
    """The VEVENT `recurring_ical_events` expands a rule from, per UID: no RECURRENCE-ID, the first highest SEQUENCE.

    An override's own RRULE is never expanded, so it is not counted.
    """
    chosen: dict[str, object] = {}
    for component in calendar.walk("VEVENT"):
        if "RRULE" not in component or "RECURRENCE-ID" in component:
            continue
        uid = str(component.get("UID", ""))
        if uid not in chosen or _sequence(component) > _sequence(chosen[uid]):
            chosen[uid] = component
    return list(chosen.values())


def _matches_some_date(rule, first: datetime) -> bool:
    """Whether ``rule`` from ``first`` ever yields, decided without walking it from ``first``.

    dateutil looks for a rule's next occurrence period by period up to year
    9999 and stops early only on an occurrence, ``UNTIL`` and ``COUNT``
    included, so a rule that matches no date (``BYMONTH=2;BYMONTHDAY=30``)
    is walked to 9999 without returning control (#1274). Dates and weekdays
    repeat every 400 years, so the rule moved forward by whole such cycles
    yields the same occurrences moved; walked near 9999 over one repetition
    of its pattern, with no ``UNTIL`` or ``COUNT``, it yields at once or
    never. A walk that fails at the calendar's end has found nothing.

    A sub-daily rule whose every ``BYSETPOS`` lies past the candidates one
    period holds (``FREQ=HOURLY;BYSETPOS=2``) is decided without a walk:
    dateutil cannot skip such periods, and 400 years of hours took 13 s.
    """
    from dateutil.rrule import HOURLY, MINUTELY

    try:
        freq, interval = int(rule._freq), max(int(rule._interval), 1)
        if freq >= HOURLY and rule._bysetpos:
            per_period = 1
            if freq <= MINUTELY:
                per_period = len(rule._bysecond or (0,))
            if freq == HOURLY:
                per_period *= len(rule._byminute or (0,))
            if all(abs(int(p)) > per_period for p in rule._bysetpos):
                return False
        repetition = 400 * (interval // math.gcd(interval, _CYCLE_UNITS[freq]))
        cycles = max((9999 - repetition - first.year) // 400, 0)
        moved = rule.replace(dtstart=first.replace(year=first.year + 400 * cycles), until=None, count=None)
        return next(iter(moved), None) is not None
    except (ValueError, TypeError, OverflowError, IndexError, AttributeError):
        return False


def _walk_to(master, start: datetime, cap: int, walk: WalkBudget) -> tuple[int, list, list]:
    """Walk ``master``'s rules to ``start`` with dateutil, counting no further than ``cap + 1``.

    Returns the count, the rules that make no occurrence at all, and one
    iterator per rule positioned at its first occurrence at or after
    ``start``, as `_instant` points. A rule is checked for a date first, and
    one with none is taken from ``walk.barren_left`` rather than walked;
    with none of those left, no rule is checked and the count reads as over.
    RDATEs are not counted: there are only as many as the body holds.
    """
    dtstart = master.get("DTSTART")
    if dtstart is None:
        return 0, [], []
    first = dtstart.dt
    if not isinstance(first, datetime):
        first = datetime.combine(first, time.min)
    reference = _as_reference(start, first)
    raw = master.get("RRULE")
    walked = 0
    barren = []
    heads = []
    for recur in raw if isinstance(raw, list) else [raw]:
        rule = _rule(recur.to_ical().decode(), first)
        if rule is None:
            continue
        if walk.barren_left <= 0:
            walked = cap + 1
            break
        if not _matches_some_date(rule, first):
            walk.barren_left -= 1
            barren.append(recur)
            continue
        occurrences = iter(rule)
        try:
            for occurrence in occurrences:
                if occurrence >= reference:
                    heads.append(_instant(o, start) for o in itertools.chain([occurrence], occurrences))
                    break
                walked += 1
                if walked > cap:
                    break
        except (ValueError, TypeError, OverflowError):
            continue
        if walked > cap:
            break
    return walked, barren, heads


def drop_barren_rules(vevent) -> int | None:
    """Remove ``vevent``'s rules that match no date; how many, or None past `MAX_BARREN_RULES` of them.

    The invitation path's check at storage, so a stored series never holds
    one (`_matches_some_date`).
    """
    dtstart = vevent.get("DTSTART")
    if dtstart is None or "RRULE" not in vevent:
        return 0
    first = dtstart.dt
    if not isinstance(first, datetime):
        first = datetime.combine(first, time.min)
    walked, barren, _ = _walk_to(vevent, first, MAX_WALKED_PER_SERIES, WalkBudget())
    if walked > MAX_WALKED_PER_SERIES:
        return None
    if barren:
        _drop_rules(vevent, barren)
    return len(barren)


def _drop_rules(component, rules: list) -> None:
    """Remove ``rules`` from ``component``'s RRULEs."""
    raw = component.get("RRULE")
    kept = [recur for recur in (raw if isinstance(raw, list) else [raw]) if not any(recur is r for r in rules)]
    del component["RRULE"]
    if kept:
        component["RRULE"] = kept if len(kept) > 1 else kept[0]


def _plan(calendar, start: datetime, end: datetime, walk: WalkBudget, room: int) -> tuple[datetime, bool]:
    """Bound what expanding ``calendar`` between ``start`` and ``end`` will cost; the stop and whether a series was cut.

    Each series' walk to ``start`` is counted, in body order, and a series
    past `MAX_WALKED_PER_SERIES` or what ``walk`` has left is left out,
    charged what counting it walked. The stop is ``end``, or the start of
    the occurrence after the first ``room`` in the window, so a dense rule
    over a long window is never built whole. A rule matching no date at
    all (``BYMONTH=2;BYMONTHDAY=30``) is dropped and never walked from its
    ``DTSTART`` (`_matches_some_date`); past `MAX_BARREN_RULES` of those,
    every series with a rule is left out as cut.
    """
    over: set[str] = set()
    heads = []
    for master in _masters(calendar):
        cap = min(walk.remaining, MAX_WALKED_PER_SERIES)
        walked, barren, positioned = _walk_to(master, start, cap, walk)
        walk.remaining = max(walk.remaining - walked, 0)
        if walked > cap:
            over.add(str(master.get("UID", "")))
            continue
        if barren:
            _drop_rules(master, barren)
            logger.info("ics_rules_dropped reason=no_date count=%d", len(barren))
        heads.extend(positioned)
    if over:
        for holder in calendar.walk():
            holder.subcomponents = [
                c for c in holder.subcomponents
                if not (c.name == "VEVENT" and str(c.get("UID", "")) in over)
            ]
    stop = _instant(end, start)
    counted = 0
    try:
        for moment in heapq.merge(*heads):
            if moment >= stop:
                break
            counted += 1
            if counted > room:
                stop = moment
                break
    except (ValueError, TypeError, OverflowError):
        pass
    return stop, bool(over)


def expand(raw: bytes, start: datetime, end: datetime, *,
           limit: int = MAX_OCCURRENCES,
           display_zone: tzinfo | None = None,
           walk: WalkBudget | None = None) -> tuple[list[FeedEvent], bool]:
    """The occurrences starting before ``end`` that are under way at or after ``start``.

    A rule is expanded from its ``DTSTART``, so the cost is the occurrences
    before ``start`` plus those in the window, and `_plan` bounds both
    before anything is expanded: the walk before the window per series and
    by ``walk``, one `WalkBudget` per listing (a fresh one when None), and
    the window to the first ``limit`` occurrences and a cancelled run's
    worth more. The window is then expanded in one pass, since the
    library's ``after()`` walks a rule's history again for every step it
    takes. A series cut, or a window shortened, reads as cut, and so does
    reaching ``limit``: the second value says a cut was reached. A body
    that does not parse reads as no events and cut, since something was
    left out; one that fails only on an alarm, a to-do or another component
    no reader uses is read without it (`parse_calendar`). An all-day
    event is kept only on the dates the window covers, as the CalDAV path
    does, so a UTC offset cannot pull in the next day's. A ``STATUS:CANCELLED``
    occurrence is left out; past ``MAX_OCCURRENCES`` of those in a row the
    listing ends as cut, so a dense cancelled run is bounded too.

    Every body gets the invitation path's guards first: a VEVENT whose
    RECURRENCE-ID did not parse is dropped (`drop_unplaceable`), as is one
    with no DTSTART (`_drop_timeless`), and a
    sender-defined VTIMEZONE is renamed by its content (`private_zones`),
    since icalendar caches zones by TZID for the whole process, first
    definition winning. A sub-daily rule is kept, unlike `itip`'s: a feed is
    the user's choice, and `_plan` bounds what it costs.

    With ``display_zone``, a timed occurrence with a zone is converted to it
    and named by it; floating and all-day ones are left as written. Without
    it, a zone no database loads is named by its offset (`_zone_name`).
    """
    if walk is None:
        walk = WalkBudget()
    try:
        calendar = _parse(raw)
        drop_unplaceable(calendar)
        _drop_timeless(calendar)
        calendar = private_zones(calendar)
        series = _series_uids(calendar)
        stop, truncated = _plan(calendar, start, end, walk, limit + MAX_OCCURRENCES + 1)
        import recurring_ical_events
        query = recurring_ical_events.of(calendar, components=["VEVENT"])
    except Exception as exc:  # noqa: BLE001 - third-party bytes; the listing says it left them out
        logger.info("ics_expand_unreadable class=%s", type(exc).__name__)
        return [], True
    if stop < _instant(end, start):
        truncated = True
    first_day = start.date()
    last_day = end.date()
    events: list[FeedEvent] = []
    skipped = 0
    try:
        found = query.between(start, stop)
        found.sort(key=lambda c: _instant(c["DTSTART"].dt, start) if "DTSTART" in c else stop)
        for component in found:
            dtstart = component.get("DTSTART")
            if dtstart is None:
                continue
            value = dtstart.dt
            if _instant(value, start) >= stop:
                break
            if not isinstance(value, datetime):
                dtend = component.get("DTEND")
                last = dtend.dt if dtend is not None else value + timedelta(days=1)
                last = last.date() if isinstance(last, datetime) else last
                if value >= last_day or last <= first_day:
                    continue
            if is_cancelled(component):
                skipped += 1
                if skipped > MAX_OCCURRENCES:
                    truncated = True
                    break
                continue
            skipped = 0
            if len(events) >= limit:
                truncated = True
                break
            uid = str(component.get("UID", ""))
            events.append(_event(component, recurring=uid in series, display_zone=display_zone))
    except Exception as exc:  # noqa: BLE001 - a malformed rule ends the listing, not the read
        logger.info("ics_expand_stopped class=%s", type(exc).__name__)
    return events, truncated
