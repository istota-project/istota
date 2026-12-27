"""Calendar operations: CalDAV calendars, and the ICS feeds a user shared with Istota.

A CalDAV calendar is named by its URL and read over the bot account's
credential. A feed is named ``feed:<id>``, is read-only, and is read from the
cache the scheduler keeps (`sharing.ics`), never the network: the skill reads
the framework database host-side, and every text field from a feed is fenced.
Istota's own calendar is named ``istota`` (`sharing.events`): read from the
database, and written by queuing a deferred op that the scheduler applies
once the task succeeds, at most `[sharing] events_per_task` per task.
``feed:invitations`` is the invitations other people mailed the user
(`sharing.itip`, ``received_invitations``): read-only, behind the same gate,
every text field and the organizer fenced. Each row's stored series is
expanded with `sharing.ics.expand` in the display zone, sharing the feeds'
occurrence budget.

Also provides a CLI for calendar operations from Claude Code:
    python -m istota.skills.calendar list [--calendar URL|feed:ID] [--date today|tomorrow|DATE | --week | --start DATE [--end DATE]] [--tz TZ]
    python -m istota.skills.calendar calendars
    python -m istota.skills.calendar create --calendar URL --summary TEXT --start DATETIME [--end DATETIME]
    python -m istota.skills.calendar update --calendar URL --uid UID [--summary TEXT] [--start DT] [--end DT] [--all-day] ...
    python -m istota.skills.calendar delete --calendar URL --uid UID
"""

from __future__ import annotations

import argparse
import logging
import os
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from istota.lib.dav_xml import principal_beside, principal_user
from istota.lib.timezones import offset_name
from istota.skills._cli import parse_and_resolve, run_skill_cli

try:
    import caldav
except ImportError:
    caldav = None

try:
    from icalendar import Calendar, Event
except ImportError:
    Calendar = None
    Event = None

try:
    import recurring_ical_events
except ImportError:
    recurring_ical_events = None

logger = logging.getLogger(__name__)


@dataclass
class CalendarEvent:
    uid: str
    summary: str
    start: datetime
    end: datetime
    location: str | None = None
    description: str | None = None
    all_day: bool = False
    timezone: str | None = None  # Original TZID, None = floating
    classification: str = "PUBLIC"
    attendees: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    # An occurrence of a series: its original start, as the series stores it
    # (an override moved elsewhere still names the start it was moved from).
    recurrence_id: date | datetime | None = None
    recurring: bool = False


def _zone_named(name: str | None, default: tzinfo | None) -> tzinfo | None:
    """The zone a stored name stands for: ``default`` for none or "floating",
    an IANA zone, a fixed offset (``UTC+02:00``), else None."""
    if not name or name == "floating":
        return default
    try:
        return ZoneInfo(name)
    except (ValueError, KeyError):
        pass
    try:
        return datetime.fromisoformat("2000-01-01T00:00:00" + name.removeprefix("UTC")).tzinfo
    except (ValueError, TypeError):
        return None


def event_tzinfo(event: CalendarEvent, default: tzinfo) -> tzinfo | None:
    """The zone ``event``'s wall times are in, or None when it cannot be read.

    `get_events` returns the stored wall time with the stored zone beside it
    (``CalendarEvent.timezone``); a floating event (no zone) is in ``default``.
    """
    return _zone_named(event.timezone, default)


def _instant(wall: datetime, zone_name: str | None, default: tzinfo) -> datetime:
    """``wall``, a time in the zone named ``zone_name``, as a UTC instant.

    The sort key for events whose wall times are in different zones
    (ISSUE-1101, ISSUE-1199). A floating time is in ``default``; one whose
    zone cannot be read is taken as UTC.
    """
    utc = ZoneInfo("UTC")
    if wall.tzinfo is None:
        wall = wall.replace(tzinfo=_zone_named(zone_name, default) or utc)
    return wall.astimezone(utc)


def _sorted_rows(rows: list[dict], tz: str | None) -> list[dict]:
    """Listing rows in time order, whatever zone each row's wall time is in.

    CalDAV and feed rows carry the stored zone's wall time, Istota's own and
    received invitations the user's, so their strings do not sort together
    (ISSUE-1101). Floating rows are in ``tz``.
    """
    default = _zone_named(tz, None) or ZoneInfo("UTC")
    return sorted(
        rows, key=lambda row: _instant(datetime.fromisoformat(row["start"]), row.get("timezone"), default)
    )


def in_zone(event: CalendarEvent, zone: tzinfo) -> CalendarEvent:
    """``event`` with a timed start and end as wall times in ``zone``.

    For anything shown to a user as a clock time or sorted with other events:
    the stored wall time is in whatever zone the organizer's client wrote
    (ISSUE-1101). All-day and floating events, and one whose zone cannot be
    read, come back unchanged.
    """
    if event.all_day or not event.timezone:
        return event
    source = event_tzinfo(event, zone)
    if source is None:
        return event

    def move(value: datetime) -> datetime:
        aware = value.replace(tzinfo=source) if value.tzinfo is None else value
        return aware.astimezone(zone).replace(tzinfo=None)

    return replace(event, start=move(event.start), end=move(event.end))


def _stored_zone_name(dtstart, start_dt) -> str | None:
    """The zone name `CalendarEvent.timezone` records for a timed DTSTART.

    The TZID first, else the tzinfo's own name; None for a floating time. A
    name only this calendar's VTIMEZONE defines (an Exchange display name such
    as "(UTC+01:00) Amsterdam, Berlin, ...") loads nowhere else, so the offset
    icalendar resolved for this occurrence is kept instead (ISSUE-1101).
    """
    if dtstart is None or getattr(start_dt, "tzinfo", None) is None:
        return None
    tzid = dtstart.params.get("TZID") if hasattr(dtstart, "params") else None
    if tzid:
        name = str(tzid)
    elif hasattr(start_dt.tzinfo, "key"):
        name = start_dt.tzinfo.key
    elif str(start_dt.tzinfo) in ("UTC", "utc"):
        name = "UTC"
    else:
        name = str(start_dt.tzinfo)
    if _zone_named(name, None) is None and start_dt.utcoffset() is not None:
        return offset_name(start_dt.utcoffset())
    return name


def _require_caldav():
    if caldav is None:
        raise ImportError("caldav not installed. Install with: uv sync --extra calendar")


def get_caldav_client(url: str, username: str, password: str, *, timeout: int | None = None):
    """Create a CalDAV client. ``timeout`` (seconds) bounds each request."""
    _require_caldav()
    return caldav.DAVClient(url=url, username=username, password=password, timeout=timeout)


def list_calendars(client: caldav.DAVClient) -> list[tuple[str, str]]:
    """List available calendars. Returns list of (name, url) tuples."""
    principal = client.principal()
    calendars = principal.calendars()
    return [(cal.name, str(cal.url)) for cal in calendars]


_OWNER = "{DAV:}owner"
_PRIVILEGE_SET = "{DAV:}current-user-privilege-set"
_OC_READ_ONLY = "{http://owncloud.org/ns}read-only"
_WRITE_PRIVILEGES = ("{DAV:}write", "{DAV:}all")


def _access_props(calendar: caldav.Calendar) -> dict:
    """The calendar's owner, privilege set and ``oc:read-only``, as raw elements.

    caldav 1.x has an element for none of the three (``DAV:owner`` included),
    so each is declared here and the properties come back as unparsed
    elements. A calendar whose properties cannot be read gives ``{}``.
    """
    from caldav.elements.base import BaseElement

    class Owner(BaseElement):
        tag = _OWNER

    class CurrentUserPrivilegeSet(BaseElement):
        tag = _PRIVILEGE_SET

    class ReadOnly(BaseElement):
        tag = _OC_READ_ONLY

    try:
        return calendar.get_properties(
            [Owner(), CurrentUserPrivilegeSet(), ReadOnly()],
            parse_props=False,
        )
    except Exception as exc:
        # Visible, since an empty answer makes the calendar nobody's: a
        # missing caldav element once hid every calendar this way.
        logger.warning("calendar access properties unreadable class=%s", type(exc).__name__)
        return {}


def get_calendar_owner(owner) -> str | None:
    """The user id in a ``DAV:owner`` element, or None when it names no user."""
    return principal_user(owner)


def _owned_by(owner, username: str, principal_url) -> bool:
    """Whether ``owner`` names ``username``'s principal.

    Nextcloud's ``principals/users/<id>`` first; any other server by the
    layout of the connecting account's own principal (ISSUE-962).
    """
    if get_calendar_owner(owner) == username:
        return True
    if principal_url is None:
        return False
    return principal_beside(owner, str(principal_url)) == username


def _calendar_writable(props: dict) -> bool:
    read_only = props.get(_OC_READ_ONLY)
    if read_only is not None and (read_only.text or "").strip().lower() in {"true", "1"}:
        return False
    privileges = props.get(_PRIVILEGE_SET)
    if privileges is None:
        # No privilege set reported: keep the old answer so a server that
        # does not send one is not made read-only.
        return True
    # Only the whole `write` (or `all`) counts: a read-only Nextcloud share
    # still carries `write-properties`.
    for privilege in privileges.findall("{DAV:}privilege"):
        for granted in privilege:
            if granted.tag in _WRITE_PRIVILEGES:
                return True
    return False


def get_calendars_for_user(
    client: caldav.DAVClient,
    username: str,
    *,
    unreadable: list[str] | None = None,
) -> list[tuple[str, str, bool]]:
    """
    Get calendars owned by a specific user.

    Returns list of (name, url, writable) tuples for calendars where the
    DAV owner matches the given username. ``writable`` is what the
    connecting account may do with the calendar. A calendar whose properties
    cannot be read is nobody's; its URL is added to ``unreadable``, for a
    caller that must not take that for having no calendar.
    """
    principal = client.principal()
    calendars = principal.calendars()
    principal_url = getattr(principal, "url", None)

    result = []
    for cal in calendars:
        props = _access_props(cal)
        if not props and unreadable is not None:
            unreadable.append(str(cal.url))
        if not _owned_by(props.get(_OWNER), username, principal_url):
            continue
        result.append((cal.name, str(cal.url), _calendar_writable(props)))

    return result


class CalendarNotFound(LookupError):
    """A calendar URL that is not one of the task user's own calendars."""


def owned_calendars(client: caldav.DAVClient, user_id: str) -> list[tuple[str, str]]:
    """The ``(name, url)`` pairs of the calendars ``user_id`` owns.

    The bot's account sees every calendar any user shared with it, so a skill
    CLI reads only this set (ISSUE-673). Same owner rule as prompt discovery.
    """
    return [(name, url) for name, url, _ in get_calendars_for_user(client, user_id)]


def _calendar_key(url: str) -> tuple[str, str]:
    parts = urlsplit(url.strip())
    return (parts.netloc.lower(), unquote(parts.path).rstrip("/"))


def resolve_owned_calendar(client: caldav.DAVClient, user_id: str, url: str) -> str:
    """Return the discovered URL of ``url`` if ``user_id`` owns it.

    Anything else, a calendar that does not exist included, is one refusal, so
    the answer does not say whether another user's calendar is there.
    """
    wanted_host, wanted_path = _calendar_key(url)
    for _, owned_url in owned_calendars(client, user_id):
        owned_host, owned_path = _calendar_key(owned_url)
        # A bare path names a calendar on the account's own server.
        if owned_path == wanted_path and wanted_host in ("", owned_host):
            return owned_url
    raise CalendarNotFound(f"Calendar not found: {url}")


def get_events(
    client: caldav.DAVClient,
    calendar_url: str,
    start: datetime,
    end: datetime,
) -> list[CalendarEvent]:
    """Get events from a calendar within a date range.

    When the query boundaries are timezone-aware, all-day events are
    post-filtered against the local date range to prevent UTC offset leakage
    (e.g. a Sunday all-day event appearing in a Saturday query because the
    UTC end boundary extends into the next day).
    """
    calendar = client.calendar(url=calendar_url)
    # caldav 1.x: without `event=True` the time range sits on VCALENDAR, which
    # Nextcloud refuses with a 400 before caldav retries. Recurrences are
    # expanded here, not by caldav: the server's expansion turns every time to
    # UTC, and caldav's own skips a series stored after one of its overrides.
    events = calendar.search(start=start, end=end, event=True)

    # Derive local date boundaries for all-day event filtering.
    # All-day events use DATE (no time component), so we compare dates.
    # The query range [start, end) in local time defines which dates are valid.
    # For a single-day query like "tomorrow" (Feb 14 00:00 → Feb 15 00:00),
    # the valid all-day date range is [Feb 14, Feb 15) — i.e. only Feb 14.
    local_start_date = start.date() if isinstance(start, datetime) else start
    local_end_date = end.date() if isinstance(end, datetime) else end

    from istota.sharing.ics import parse_calendar, private_zones

    result = []
    for event in events:
        # Read only: a sender-defined zone renamed by its content, as feeds
        # are, so one cached earlier under the same TZID cannot move it (#1271);
        # parsed as feeds are, so one bad alarm cannot fail the listing (#1275).
        ical = private_zones(parse_calendar(event.data))
        series = _is_series(*_series_parts(ical))
        for component in recurring_ical_events.of(ical).between(start, end):
            if component.name == "VEVENT":
                dtstart = component.get("dtstart")
                dtend = component.get("dtend")

                # Handle all-day events (date vs datetime)
                start_dt = dtstart.dt if dtstart else start
                end_dt = dtend.dt if dtend else start_dt

                all_day = not isinstance(start_dt, datetime)

                event_tz = None if all_day else _stored_zone_name(dtstart, start_dt)

                if all_day:
                    # Filter out all-day events that leaked in due to
                    # UTC offset extending the CalDAV query window.
                    # An all-day event spans [DTSTART, DTEND) as dates.
                    # It overlaps our range if event_start < local_end_date
                    # AND event_end > local_start_date.
                    event_start_date = start_dt if isinstance(start_dt, date) else start_dt.date()
                    event_end_date = end_dt if isinstance(end_dt, date) else end_dt.date()
                    if event_start_date >= local_end_date or event_end_date <= local_start_date:
                        continue

                    start_dt = datetime.combine(start_dt, datetime.min.time())
                    end_dt = datetime.combine(end_dt, datetime.min.time())
                else:
                    # Strip tzinfo for consistent sorting with all-day events
                    if start_dt.tzinfo is not None:
                        start_dt = start_dt.replace(tzinfo=None)
                    if end_dt.tzinfo is not None:
                        end_dt = end_dt.replace(tzinfo=None)

                # recurring_ical_events stamps every occurrence it expands
                # with RECURRENCE-ID, a single event's included, so whether
                # it is a series is read off the stored object.
                recurrence_id = component.get("recurrence-id") if series else None

                result.append(
                    CalendarEvent(
                        uid=str(component.get("uid", "")),
                        summary=str(component.get("summary", "Untitled")),
                        start=start_dt,
                        end=end_dt,
                        location=str(component.get("location", "")) or None,
                        description=str(component.get("description", "")) or None,
                        all_day=all_day,
                        timezone=event_tz,
                        classification=str(component.get("class", "PUBLIC")).upper(),
                        attendees=[str(value) for value in (
                            component.get("attendee", []) if isinstance(component.get("attendee", []), list)
                            else [component.get("attendee")]
                        )],
                        links=[str(component["url"])] if component.get("url") else [],
                        recurrence_id=recurrence_id.dt if recurrence_id is not None else None,
                        recurring=recurrence_id is not None,
                    )
                )

    # Each start is a wall time in its own stored zone, so order by the
    # instant; floating and all-day times are in the query's zone.
    query_zone = getattr(start, "tzinfo", None) or ZoneInfo("UTC")
    result.sort(key=lambda e: _instant(e.start, e.timezone, query_zone))
    return result


def _local_midnight(tz: str | None = None) -> datetime:
    """Get midnight today in the given timezone, as a timezone-aware datetime."""
    if tz:
        zone = ZoneInfo(tz)
        now = datetime.now(zone)
        return datetime(now.year, now.month, now.day, tzinfo=zone)
    else:
        now = datetime.now()
        return datetime(now.year, now.month, now.day)


def local_day(tz: str | None, *, offset: int = 0) -> tuple[datetime, datetime]:
    """Midnight to midnight of the day ``offset`` days from today in ``tz``."""
    start = _local_midnight(tz) + timedelta(days=offset)
    return start, start + timedelta(days=1)


def get_today_events(
    client: caldav.DAVClient, calendar_url: str, tz: str | None = None
) -> list[CalendarEvent]:
    """Get today's events. Pass tz (e.g., 'America/Los_Angeles') for correct local date."""
    return get_events(client, calendar_url, *local_day(tz))


def get_tomorrow_events(
    client: caldav.DAVClient, calendar_url: str, tz: str | None = None
) -> list[CalendarEvent]:
    """Get tomorrow's events. Pass tz (e.g., 'America/Los_Angeles') for correct local date."""
    return get_events(client, calendar_url, *local_day(tz, offset=1))


def get_week_events(
    client: caldav.DAVClient, calendar_url: str, tz: str | None = None
) -> list[CalendarEvent]:
    """Get this week's events. Pass tz (e.g., 'America/Los_Angeles') for correct local date."""
    today = _local_midnight(tz)
    week_end = today + timedelta(days=7)
    return get_events(client, calendar_url, today, week_end)


def create_event(
    client: caldav.DAVClient,
    calendar_url: str,
    summary: str,
    start: date | datetime,
    end: date | datetime,
    location: str | None = None,
    description: str | None = None,
) -> str:
    """Create a new calendar event. Returns the event UID."""
    import uuid

    calendar = client.calendar(url=calendar_url)

    event = Event()
    event.add("uid", str(uuid.uuid4()))
    event.add("summary", summary)
    event.add("dtstart", start)
    event.add("dtend", end)
    event.add("dtstamp", datetime.now())

    if location:
        event.add("location", location)
    if description:
        event.add("description", description)

    cal = Calendar()
    cal.add("prodid", "-//Istota Bot//istota//EN")
    cal.add("version", "2.0")
    cal.add_component(event)

    calendar.save_event(cal.to_ical().decode("utf-8"))
    return str(event["uid"])


class RecurringEventRefused(ValueError):
    """A write to a recurring event that does not say which occurrences (ISSUE-1189)."""

    def __init__(self, reason: str, error: str):
        super().__init__(error)
        self.reason = reason


_SERIES_PROPERTIES = ("rrule", "rdate", "exrule", "exdate")


def _series_parts(ical) -> tuple:
    """``(master, overrides)`` of a stored object: the VEVENT with no
    RECURRENCE-ID, wherever it is stored, and the ones that have one."""
    master = None
    overrides = []
    for component in ical.walk("VEVENT"):
        if component.get("recurrence-id") is not None:
            overrides.append(component)
        elif master is None:
            master = component
    return master, overrides


def _is_series(master, overrides) -> bool:
    return bool(overrides) or (
        master is not None and ("RRULE" in master or "RDATE" in master)
    )


def _scope_refusal(uid: str, recurrence_id, all_occurrences: bool, series: bool) -> None:
    if recurrence_id is not None and all_occurrences:
        raise ValueError("Pass --recurrence-id or --all-occurrences, not both")
    if recurrence_id is not None and not series:
        raise RecurringEventRefused(
            "not_recurring", f"{uid} is a single event, not a recurring one; leave out --recurrence-id")
    if series and recurrence_id is None and not all_occurrences:
        raise RecurringEventRefused(
            "recurring_event",
            f"{uid} is a recurring event. Pass --recurrence-id with the occurrence's recurrence_id"
            " from `list` to change that one occurrence, or --all-occurrences to change the"
            " whole series.",
        )


def _in_series_zone(value, reference):
    """``value`` on the series' clock: a wall time with no zone is read in the
    zone the series starts in, an aware one converted to it, and a floating
    series stays floating. Dates are left alone."""
    if not isinstance(value, datetime) or not isinstance(reference, datetime):
        return value
    if reference.tzinfo is None:
        return value.replace(tzinfo=None)
    if value.tzinfo is None:
        return value.replace(tzinfo=reference.tzinfo)
    return value.astimezone(reference.tzinfo)


def _same_start(wanted, stored) -> bool:
    """Whether ``wanted`` names the occurrence starting at ``stored``: a wall
    time with no zone is read in ``stored``'s, and a zoned one never names a
    floating occurrence."""
    if isinstance(wanted, datetime) != isinstance(stored, datetime):
        return False
    if isinstance(wanted, datetime):
        if stored.tzinfo is None and wanted.tzinfo is not None:
            return False
        wanted = _in_series_zone(wanted, stored)
    return wanted == stored


def _matching_override(overrides, wanted):
    for override in overrides:
        if _same_start(wanted, override["recurrence-id"].dt):
            return override
    return None


def _generated_start(master, wanted):
    """The start of the occurrence of ``master``'s rule at ``wanted``, as the
    series stores it, or None when the rule (less its EXDATEs) makes none there."""
    if master is None:
        return None
    wanted = _in_series_zone(wanted, master["dtstart"].dt)
    alone = Calendar()
    alone.add_component(master)
    margin = timedelta(days=1)
    window_end = wanted + (margin if isinstance(wanted, datetime) else 2 * margin)
    for occurrence in recurring_ical_events.of(alone).between(wanted - margin, window_end):
        start = occurrence["dtstart"].dt
        if _same_start(wanted, start):
            return start
    return None


def _shifted(value, delta: timedelta):
    """``value`` moved by a wall-clock ``delta``, keeping its own zone."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return (value.replace(tzinfo=None) + delta).replace(tzinfo=value.tzinfo)
    return value + delta


def _set(component, name: str, value) -> None:
    component.pop(name, None)
    component.add(name, value)


def _exdates(master) -> list:
    found = master.get("exdate")
    if found is None:
        return []
    groups = found if isinstance(found, list) else [found]
    return [entry.dt for group in groups for entry in group.dts]


def _apply_text(component, name: str, value: str) -> None:
    """Set a text property; an empty location or description removes it."""
    if value or name == "summary":
        component[name] = value
    elif name in component:
        del component[name]


def _apply_changes(component, summary, start, end, location, description) -> None:
    if start is not None and end is None and component.get("dtend") is not None:
        # A new start alone keeps the event's length, rather than leaving
        # an end before the start.
        old_start, old_end = component["dtstart"].dt, component["dtend"].dt
        if isinstance(start, datetime) == isinstance(old_start, datetime) == isinstance(old_end, datetime):
            end = start + (old_end - old_start)
    if start is not None:
        _set(component, "dtstart", start)
    if end is not None:
        component.pop("duration", None)
        _set(component, "dtend", end)
    for name, value in (("summary", summary), ("location", location), ("description", description)):
        if value is not None:
            _apply_text(component, name, value)


def _new_override(master, start):
    """An override of ``master``'s occurrence at ``start``: the master's
    properties, no rule, its own times."""
    override = Event.from_ical(master.to_ical())
    for name in _SERIES_PROPERTIES:
        override.pop(name, None)
    duration = None
    if master.get("dtend") is not None:
        duration = master["dtend"].dt - master["dtstart"].dt
    _set(override, "recurrence-id", start)
    _set(override, "dtstart", start)
    if duration is not None:
        _set(override, "dtend", start + duration)
    _set(override, "dtstamp", datetime.now(ZoneInfo("UTC")))
    return override


def delete_event(
    client: caldav.DAVClient,
    calendar_url: str,
    uid: str,
    *,
    recurrence_id: date | datetime | None = None,
    all_occurrences: bool = False,
) -> bool:
    """Delete an event by UID. Returns True if deleted.

    On a recurring event, ``recurrence_id`` (an occurrence's original start,
    as `get_events` gives it) cancels that one occurrence with an EXDATE, and
    ``all_occurrences`` deletes the series; with neither,
    `RecurringEventRefused` is raised and nothing is written.
    """
    from istota.sharing.ics import read_calendar

    calendar = client.calendar(url=calendar_url)

    try:
        event = calendar.event_by_uid(uid)
    except caldav.error.NotFoundError:
        return False

    ical = read_calendar(event.data)
    master, overrides = _series_parts(ical)
    _scope_refusal(uid, recurrence_id, all_occurrences, _is_series(master, overrides))

    if recurrence_id is None:
        event.delete()
        return True

    override = _matching_override(overrides, recurrence_id)
    if override is not None:
        cancelled = override["recurrence-id"].dt
        ical.subcomponents.remove(override)
    else:
        cancelled = _generated_start(master, recurrence_id)
        if cancelled is None:
            raise RecurringEventRefused(
                "no_such_occurrence", f"{uid} has no occurrence starting at {recurrence_id.isoformat()}")
    if master is None:
        # An object holding only overrides: nothing left once the last goes.
        if not ical.walk("VEVENT"):
            event.delete()
            return True
    else:
        master.add("exdate", cancelled)

    event.data = ical.to_ical().decode("utf-8")
    event.save()
    return True


def get_event_by_uid(
    client: caldav.DAVClient,
    calendar_url: str,
    uid: str,
) -> CalendarEvent | None:
    """Get a single event by UID: a series' master, not one of its overrides.
    Returns None if not found."""
    from istota.sharing.ics import read_calendar

    calendar = client.calendar(url=calendar_url)

    try:
        event = calendar.event_by_uid(uid)
        ical = read_calendar(event.data)
        master, overrides = _series_parts(ical)
        component = master if master is not None else (overrides[0] if overrides else None)
        if component is None:
            return None

        dtstart = component.get("dtstart")
        dtend = component.get("dtend")

        start_dt = dtstart.dt if dtstart else datetime.now()
        end_dt = dtend.dt if dtend else start_dt

        all_day = not isinstance(start_dt, datetime)

        event_tz = None if all_day else _stored_zone_name(dtstart, start_dt)

        if all_day:
            start_dt = datetime.combine(start_dt, datetime.min.time())
            end_dt = datetime.combine(end_dt, datetime.min.time())

        return CalendarEvent(
            uid=str(component.get("uid", "")),
            summary=str(component.get("summary", "Untitled")),
            start=start_dt,
            end=end_dt,
            location=str(component.get("location", "")) or None,
            description=str(component.get("description", "")) or None,
            all_day=all_day,
            timezone=event_tz,
            recurring=_is_series(master, overrides),
        )
    except caldav.error.NotFoundError:
        return None


_TIME_RULE_PARTS = ("BYHOUR", "BYMINUTE", "BYSECOND")


def _rules(master) -> list:
    found = master.get("rrule")
    if found is None:
        return []
    return found if isinstance(found, list) else [found]


def _series_move_delta(master, start, end) -> timedelta:
    """How far a whole-series edit moves the series, on the wall clock, or a
    refusal when it cannot be moved without changing what the rule makes.

    Only the time of day moves. A new day would re-anchor the series there,
    dropping every earlier occurrence, and a rule that fixes its days
    (BYDAY, BYMONTHDAY) would not follow DTSTART at all, so the moved
    EXDATEs and RECURRENCE-IDs would match nothing.
    """
    old_start = master["dtstart"].dt
    timed = isinstance(old_start, datetime)
    first_day = (old_start.date() if timed else old_start).isoformat()
    day_refusal = RecurringEventRefused(
        "series_date_move",
        "A whole-series change keeps the series' days: to change the time of every occurrence,"
        f" pass --start and --end on the series' first day, {first_day}. Moving a series to"
        " other days is not supported; change one occurrence with --recurrence-id instead.",
    )
    for value in (start, end):
        if value is not None and isinstance(value, datetime) != timed:
            raise RecurringEventRefused(
                "series_type_change",
                "A recurring series cannot be switched between all-day and timed;"
                " create a new event and delete this series with --all-occurrences",
            )
    if start is None:
        delta = timedelta(0)
    elif timed:
        if start.date() != old_start.date():
            raise day_refusal
        delta = start.replace(tzinfo=None) - old_start.replace(tzinfo=None)
    elif start != old_start:
        raise day_refusal
    else:
        delta = timedelta(0)
    if end is not None and timed:
        new_start = start if start is not None else old_start
        if not timedelta(0) < end - new_start <= timedelta(days=1):
            raise day_refusal
    if delta:
        pinned = any(part in rule for rule in _rules(master) for part in _TIME_RULE_PARTS)
        if pinned or "RDATE" in master:
            raise RecurringEventRefused(
                "series_rule_pinned",
                "This series' rule or extra dates fix its times, so moving its start would not"
                " move its occurrences; change one occurrence with --recurrence-id instead.",
            )
    return delta


def _update_series(master, overrides, summary, start, end, location, description) -> None:
    """Every occurrence: the master, with the series' exceptions kept attached.

    Moving the series' time moves each EXDATE, RECURRENCE-ID and UNTIL by the
    same wall-clock amount, or the cancelled occurrences would come back and
    the moved ones show twice (ISSUE-1189). An override still at its original
    time moves with the series; one moved elsewhere stays where it was.
    Text changes reach the overrides that still had the master's value.
    """
    delta = _series_move_delta(master, start, end)
    if delta:
        moved = [_shifted(value, delta) for value in _exdates(master)]
        master.pop("exdate", None)
        for value in moved:
            master.add("exdate", value)
        for rule in _rules(master):
            if "UNTIL" in rule:
                rule["UNTIL"] = [_shifted(value, delta) for value in rule["UNTIL"]]
        for override in overrides:
            original = override["recurrence-id"].dt
            stays = override.get("dtstart") is not None and override["dtstart"].dt == original
            _set(override, "recurrence-id", _shifted(original, delta))
            if stays:
                _set(override, "dtstart", _shifted(original, delta))
                if override.get("dtend") is not None:
                    _set(override, "dtend", _shifted(override["dtend"].dt, delta))

    for name, value in (("summary", summary), ("location", location), ("description", description)):
        if value is None:
            continue
        before = str(master.get(name, ""))
        for override in overrides:
            if str(override.get(name, "")) == before:
                _apply_text(override, name, value)
    _apply_changes(master, summary, start, end, location, description)


def update_event(
    client: caldav.DAVClient,
    calendar_url: str,
    uid: str,
    summary: str | None = None,
    start: date | datetime | None = None,
    end: date | datetime | None = None,
    location: str | None = None,
    description: str | None = None,
    *,
    recurrence_id: date | datetime | None = None,
    all_occurrences: bool = False,
) -> bool:
    """Update an existing event. Only provided fields are changed.

    On a recurring event, ``recurrence_id`` (an occurrence's original start,
    as `get_events` gives it) changes that one occurrence through an override,
    and ``all_occurrences`` changes the series; with neither,
    `RecurringEventRefused` is raised and nothing is written. On a series a
    time with no zone is read in the series' zone.

    Returns False if event not found.
    Raises caldav.error.AuthorizationError if calendar is read-only.
    """
    from istota.sharing.ics import read_calendar

    calendar = client.calendar(url=calendar_url)

    try:
        event = calendar.event_by_uid(uid)
    except caldav.error.NotFoundError:
        return False

    ical = read_calendar(event.data)
    master, overrides = _series_parts(ical)
    series = _is_series(master, overrides)
    _scope_refusal(uid, recurrence_id, all_occurrences, series)

    if not series:
        _apply_changes(master, summary, start, end, location, description)
    else:
        reference = (master if master is not None else overrides[0])["dtstart"].dt
        start = _in_series_zone(start, reference)
        end = _in_series_zone(end, reference)
        if recurrence_id is None:
            if master is None:
                raise RecurringEventRefused(
                    "no_series_master",
                    f"{uid} holds single occurrences with no series; change each with --recurrence-id")
            _update_series(master, overrides, summary, start, end, location, description)
        else:
            target = _matching_override(overrides, recurrence_id)
            if target is None:
                original = _generated_start(master, recurrence_id)
                if original is None:
                    raise RecurringEventRefused(
                        "no_such_occurrence",
                        f"{uid} has no occurrence starting at {recurrence_id.isoformat()}")
                target = _new_override(master, original)
                ical.add_component(target)
            _apply_changes(target, summary, start, end, location, description)

    event.data = ical.to_ical().decode("utf-8")
    event.save()
    return True


def format_event_for_display(event: CalendarEvent) -> str:
    """Format an event for human-readable display.

    Prints the wall times as they are, so pass an event through `in_zone` first.
    """
    if event.all_day:
        time_str = "All day"
    else:
        time_str = f"{event.start.strftime('%H:%M')} - {event.end.strftime('%H:%M')}"

    parts = [f"{time_str}: {event.summary}"]
    if event.location:
        parts.append(f"  Location: {event.location}")

    return "\n".join(parts)


def format_day_schedule(events: list[CalendarEvent], date_label: str = "Today") -> str:
    """Format a day's events for display."""
    if not events:
        return f"{date_label}: No events scheduled"

    lines = [f"{date_label}'s schedule:"]
    for event in events:
        lines.append(f"  • {format_event_for_display(event)}")

    return "\n".join(lines)


# =============================================================================
# CLI Interface
# =============================================================================


def _get_client_from_env() -> caldav.DAVClient:
    """Create CalDAV client from environment variables."""
    url = os.environ.get("CALDAV_URL")
    username = os.environ.get("CALDAV_USERNAME")
    password = os.environ.get("CALDAV_PASSWORD")

    if not all([url, username, password]):
        raise ValueError(
            "Missing CalDAV credentials. Required env vars: "
            "CALDAV_URL, CALDAV_USERNAME, CALDAV_PASSWORD"
        )

    return get_caldav_client(url, username, password)


def task_user_id() -> str:
    """The task's user, from the proxy's env; refuses rather than widening.

    The CalDAV credential is the bot's, so without a user every calendar
    shared with the bot would be in reach.
    """
    user_id = os.environ.get("ISTOTA_USER_ID", "").strip()
    if not user_id:
        raise ValueError("ISTOTA_USER_ID is not set; refusing to read calendars without a user")
    return user_id


def _event_to_dict(event: CalendarEvent) -> dict:
    """Convert CalendarEvent to JSON-serializable dict."""
    d = {
        "uid": event.uid,
        "summary": event.summary,
        "start": event.start.isoformat(),
        "end": event.end.isoformat(),
        "location": event.location,
        "description": event.description,
        "all_day": event.all_day,
    }
    if event.timezone:
        d["timezone"] = event.timezone
    else:
        d["timezone"] = "floating"
    d["recurring"] = event.recurring
    if event.recurrence_id is not None:
        d["recurrence_id"] = event.recurrence_id.isoformat()
    return d


def _parse_recurrence_id(value: str) -> date | datetime:
    """``--recurrence-id`` as `list` writes it: a date, or a time with or
    without an offset (without one it is read in the series' zone)."""
    text = value.strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        return datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"Cannot read --recurrence-id {value!r}: pass the recurrence_id `list` gave,"
            " such as 2026-11-02T09:00:00-08:00 or 2026-11-02"
        ) from None


def _recurrence_scope(args) -> dict:
    """The keyword arguments `update_event` and `delete_event` take for scope."""
    scope: dict = {"all_occurrences": bool(getattr(args, "all_occurrences", False))}
    if getattr(args, "recurrence_id", None) is not None:
        scope["recurrence_id"] = _parse_recurrence_id(args.recurrence_id)
    return scope


def _scoped_result(args, result: dict) -> dict:
    if getattr(args, "recurrence_id", None) is not None:
        result["recurrence_id"] = args.recurrence_id
    if getattr(args, "all_occurrences", False):
        result["all_occurrences"] = True
    return result


def _parse_date(date_str: str, tz: str | None = None) -> datetime:
    """Parse a date string into a datetime at midnight, timezone-aware if tz provided."""
    zone = ZoneInfo(tz) if tz else None

    if date_str.lower() == "today":
        if zone:
            now = datetime.now(zone)
            return datetime(now.year, now.month, now.day, tzinfo=zone)
        else:
            now = datetime.now()
            return datetime(now.year, now.month, now.day)
    elif date_str.lower() == "tomorrow":
        if zone:
            now = datetime.now(zone)
            tomorrow = now + timedelta(days=1)
            return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=zone)
        else:
            now = datetime.now()
            tomorrow = now + timedelta(days=1)
            return datetime(tomorrow.year, tomorrow.month, tomorrow.day)
    else:
        # Parse YYYY-MM-DD format
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        if zone:
            return dt.replace(tzinfo=zone)
        return dt


def _parse_datetime(dt_str: str) -> datetime:
    """Parse datetime string in various formats."""
    formats = [
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(dt_str, fmt)
        except ValueError:
            continue
    raise ValueError(f"Cannot parse datetime: {dt_str}. Use format: YYYY-MM-DD HH:MM")


def _parse_all_day_date(date_str: str) -> date:
    """Parse the date value used by an all-day event."""
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(
            f"Cannot parse all-day date: {date_str}. Use format: YYYY-MM-DD"
        ) from exc


# `list` without --calendar fans out over every calendar and feed, so a window
# is refused past this rather than cut short. 400 covers a 395-day mirror job.
MAX_LIST_RANGE_DAYS = 400


class ListRangeRefused(ValueError):
    def __init__(self, reason: str, error: str):
        super().__init__(error)
        self.reason = reason


def _get_date_range(args) -> tuple[datetime, datetime, str]:
    """Compute (start, end, label) from --start/--end, --week or --date flags."""
    range_start = getattr(args, "start", None)
    range_end = getattr(args, "end", None)
    if range_end is not None and range_start is None:
        raise ListRangeRefused("end_without_start", "--end needs --start")
    if range_end is not None:
        start = _parse_date(range_start, args.tz)
        last_day = _parse_date(range_end, args.tz)
        if last_day < start:
            raise ListRangeRefused("end_before_start", f"--end {range_end} is before --start {range_start}")
        if (last_day - start).days + 1 > MAX_LIST_RANGE_DAYS:
            raise ListRangeRefused(
                "range_too_long", f"The range is limited to {MAX_LIST_RANGE_DAYS} days; split it into shorter ones",
            )
        label = f"{start.date().isoformat()}..{last_day.date().isoformat()}"
        return start, last_day + timedelta(days=1), label
    if range_start is not None:
        start = _parse_date(range_start, args.tz)
        return start, start + timedelta(days=1), range_start
    if getattr(args, "week", False):
        start = _parse_date("today", args.tz)
        end = start + timedelta(days=7)
        return start, end, "week"
    start = _parse_date(args.date, args.tz)
    end = start + timedelta(days=1)
    return start, end, args.date


FEED_PREFIX = "feed:"
FEED_LABEL = "calendar feed"


def is_feed_calendar(calendar: str | None) -> bool:
    """Whether ``--calendar`` names a feed rather than a CalDAV URL; no URL starts so."""
    return bool(calendar) and calendar.strip().lower().startswith(FEED_PREFIX)


@dataclass
class SharedFeed:
    calendar: str
    host: str
    name: str | None
    state: str
    last_reason: str | None
    fetched_at: str | None
    body: bytes | None


def _caldav_configured() -> bool:
    return all(os.environ.get(var) for var in ("CALDAV_URL", "CALDAV_USERNAME", "CALDAV_PASSWORD"))


def _withheld_from_env() -> set[str]:
    from istota.sandbox.host_paths import WITHHELD_SCOPES_VAR

    raw = os.environ.get(WITHHELD_SCOPES_VAR, "")
    return {part.strip() for part in raw.split(",") if part.strip()}


@dataclass
class _TaskContext:
    config: object
    db_path: object
    task_id: int
    skill_index: dict


def _task_context() -> _TaskContext | None:
    """The calling task's config and database, or None where only CalDAV can be in reach.

    None with no task (an operator's shell), with ``calendar`` in the
    withheld scopes, or with no database. Each caller then reads the task's
    own row and checks it is this user's (`_own_task`).
    """
    try:
        task_id = int(os.environ.get("ISTOTA_TASK_ID", "") or 0)
    except ValueError:
        task_id = 0
    if task_id <= 0 or "calendar" in _withheld_from_env():
        return None

    from pathlib import Path

    from istota.config import load_config
    from istota.skills._loader import load_skill_index

    config = load_config()
    db_path = Path(os.environ.get("ISTOTA_DB_PATH") or config.db_path)
    if not db_path.exists():
        return None
    skill_index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    return _TaskContext(config=config, db_path=db_path, task_id=task_id, skill_index=skill_index)


def _own_task(conn, context: _TaskContext, user_id: str):
    from istota import db

    task = db.get_task(conn, context.task_id)
    return task if task is not None and task.user_id == user_id else None


def shared_feeds(user_id: str) -> list[SharedFeed]:
    """The feeds the calling task may read, with their cached bodies.

    Through `sharing.sources.sources_for_task`, on the task's own row, so a
    guest's turn and a task nobody asked in a shared room read none. No task
    (an operator's shell) or a row for another user reads none either.
    """
    context = _task_context()
    if context is None:
        return []

    from istota import db
    from istota.sharing import ics, sources

    with db.get_db(context.db_path) as conn:
        task = _own_task(conn, context, user_id)
        if task is None:
            return []
        found = sources.sources_for_task(conn, task, kind="ics_feed", skill_index=context.skill_index)
        return [
            SharedFeed(
                calendar=f"{FEED_PREFIX}{source.id}", host=source.remote_host,
                name=source.extras.get("name"), state=source.state,
                last_reason=source.last_reason,
                fetched_at=ics.cache_times(conn, source.id),
                body=ics.read_cached(conn, source.id),
            )
            for source in found
        ]


def _feed_event_dict(event, calendar: str) -> dict:
    """A feed occurrence in `_event_to_dict`'s shape, its provider's text fenced."""
    from istota.lib.untrusted import frame_untrusted

    return {
        "calendar": calendar,
        "uid": event.uid,
        "summary": frame_untrusted(event.summary, FEED_LABEL),
        "start": event.start.isoformat(),
        "end": event.end.isoformat(),
        "location": frame_untrusted(event.location, FEED_LABEL) or None,
        "description": frame_untrusted(event.description, FEED_LABEL) or None,
        "all_day": event.all_day,
        "timezone": event.timezone or "floating",
        "recurring": event.recurring,
        "read_only": True,
    }


def _note_truncated(notes: dict, calendar: str) -> None:
    """Record in a listing's notes that ``calendar`` was cut at the occurrence budget."""
    from istota.sharing import ics

    notes["truncated"] = True
    notes.setdefault("truncated_calendars", []).append(calendar)
    notes["occurrence_limit"] = ics.MAX_OCCURRENCES


def _feed_events(feeds: list[SharedFeed], start: datetime, end: datetime, *,
                 walk=None) -> tuple[list[dict], dict]:
    """Every feed's occurrences in the window, against one shared cap and one `ics.WalkBudget`."""
    from istota.sharing import ics

    events: list[dict] = []
    notes: dict = {}
    budget = ics.MAX_OCCURRENCES
    walk = ics.WalkBudget() if walk is None else walk
    for feed in feeds:
        if feed.state == "error" or feed.body is None:
            notes.setdefault("feed_errors", []).append({
                "calendar": feed.calendar, "host": feed.host,
                "reason": feed.last_reason or "not_fetched", "cached_at": feed.fetched_at,
            })
        if feed.body is None:
            continue
        found, cut = ics.expand(feed.body, start, end, limit=max(budget, 0), walk=walk)
        budget -= len(found)
        if cut:
            _note_truncated(notes, feed.calendar)
        events.extend(_feed_event_dict(event, feed.calendar) for event in found)
    return events, notes


def _refuse_feed_write(calendar: str) -> dict | None:
    if is_feed_calendar(calendar):
        return {
            "status": "error", "reason": "read_only_calendar",
            "error": f"{calendar} is a calendar shared with Istota by its feed address; it is read-only",
        }
    return None


ISTOTA_CALENDAR = "istota"


def is_istota_calendar(calendar: str | None) -> bool:
    return bool(calendar) and calendar.strip().lower() == ISTOTA_CALENDAR


def _istota_refusal(reason: str, error: str) -> dict:
    return {"status": "error", "reason": reason, "error": error}


def _istota_reach(user_id: str):
    """``(context, task)`` when this task may use Istota's calendar, else None.

    The feeds' gate: the ``calendar`` scope, on the task's own row.
    """
    context = _task_context()
    if context is None or "calendar" not in context.skill_index:
        return None

    from istota import db
    from istota.rooms import scopes as room_scopes

    with db.get_db(context.db_path) as conn:
        task = _own_task(conn, context, user_id)
        if task is None:
            return None
        if "calendar" in room_scopes.withheld_for_task(conn, task, skill_index=context.skill_index):
            return None
    return context, task


_UTC = ZoneInfo("UTC")
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _shown_time(value: str, all_day: bool, tz: str | None) -> datetime:
    """A stored time as the listing shows it: a date at midnight, or the moment in ``tz`` (UTC without)."""
    if all_day:
        return datetime.combine(date.fromisoformat(value), datetime.min.time())
    moment = datetime.strptime(value, _UTC_FORMAT).replace(tzinfo=_UTC)
    if tz:
        moment = moment.astimezone(ZoneInfo(tz))
    return moment.replace(tzinfo=None)


def istota_events(user_id: str, start: datetime, end: datetime, tz: str | None) -> list[dict] | None:
    """Istota's own calendar's events in the window, or None where the calendar is not in reach."""
    reach = _istota_reach(user_id)
    if reach is None:
        return None
    context, _task = reach

    from istota import db

    with db.get_db(context.db_path) as conn:
        return istota_events_between(conn, user_id, start, end, tz)


def istota_events_between(conn, user_id: str, start: datetime, end: datetime, tz: str | None) -> list[dict]:
    """``user_id``'s confirmed events on Istota's own calendar in the window.

    Asks no reach: the caller has settled whose calendar it is. The skill
    comes through `istota_events`; a personal briefing passes its owner.
    """
    from istota.sharing import events as istota_cal

    window_start = start.astimezone(_UTC)
    window_end = end.astimezone(_UTC)
    first_day = start.date()
    last_day = end.date()
    rows = istota_cal.events_for_user(conn, user_id)
    shown = []
    for event in rows:
        ends_at = event.dtend or event.dtstart
        if event.all_day:
            overlaps = (date.fromisoformat(event.dtstart) < last_day
                        and date.fromisoformat(ends_at) > first_day)
        else:
            begins = datetime.strptime(event.dtstart, _UTC_FORMAT).replace(tzinfo=_UTC)
            ends = datetime.strptime(ends_at, _UTC_FORMAT).replace(tzinfo=_UTC)
            overlaps = begins < window_end and ends > window_start
        if not overlaps:
            continue
        shown.append({
            "calendar": ISTOTA_CALENDAR,
            "uid": event.uid,
            "summary": event.summary,
            "start": _shown_time(event.dtstart, event.all_day, tz).isoformat(),
            "end": _shown_time(ends_at, event.all_day, tz).isoformat(),
            "location": event.location,
            "description": event.description,
            "all_day": event.all_day,
            "timezone": "floating" if event.all_day else (tz or "UTC"),
        })
    return shown


INVITATIONS_CALENDAR = "feed:invitations"


def is_invitations_calendar(calendar: str | None) -> bool:
    return bool(calendar) and calendar.strip().lower() == INVITATIONS_CALENDAR


def received_invitations(user_id: str, start: datetime, end: datetime, tz: str | None, *,
                         limit: int | None = None, walk=None) -> tuple[list[dict], bool] | None:
    """Invitations other people sent the user (`sharing.itip`), expanded in the window, fenced.

    ``(rows, cut)``, or None where the calendar scope is not in reach, the
    gate Istota's own calendar uses. Each stored series is expanded in the
    display zone (``tz``, else UTC), oldest row first, against one budget of
    ``limit`` occurrences (`ics.MAX_OCCURRENCES` when None) and one
    ``walk`` (`ics.WalkBudget`, a fresh one when None); ``cut`` says one ran
    out. Every text field and the organizer are third-party text.
    """
    reach = _istota_reach(user_id)
    if reach is None:
        return None
    context, _task = reach

    from istota import db
    from istota.lib.untrusted import frame_untrusted
    from istota.sharing import ics, itip

    zone = _zone_named(tz, _UTC) or _UTC
    window_start = start if start.tzinfo is not None else start.replace(tzinfo=zone)
    window_end = end if end.tzinfo is not None else end.replace(tzinfo=zone)
    budget = ics.MAX_OCCURRENCES if limit is None else limit
    walk = ics.WalkBudget() if walk is None else walk
    with db.get_db(context.db_path) as conn:
        rows = itip.invitations_for_user(conn, user_id)
    shown = []
    cut = False
    for row in rows:
        if row.calendar is None:
            continue
        found, row_cut = ics.expand(row.calendar, window_start, window_end,
                                    limit=max(budget, 0), display_zone=zone, walk=walk)
        budget -= len(found)
        cut = cut or row_cut
        organizer = frame_untrusted(row.organizer, FEED_LABEL)
        shown.extend({**_feed_event_dict(event, INVITATIONS_CALENDAR), "organizer": organizer}
                     for event in found)
    return shown, cut


def _op_file(context: _TaskContext):
    from pathlib import Path

    from istota.sharing import events as istota_cal

    deferred = os.environ.get("ISTOTA_DEFERRED_DIR", "")
    if not deferred:
        return None
    return Path(deferred) / f"task_{context.task_id}_{istota_cal.DEFERRED_SUFFIX}.json"


def _read_ops(path) -> list:
    from istota.sandbox import deferred

    try:
        ops = deferred.read_json(path)
    except (ValueError, UnicodeDecodeError, OSError, RecursionError):
        return []
    return ops if isinstance(ops, list) else []


def _known_istota_event(conn, user_id: str, uid: str, ops: list) -> dict | None:
    """An event's fields as this task leaves them: the stored row, then this task's queued ops."""
    from istota.sharing import events as istota_cal

    stored = istota_cal.get_event(conn, user_id, uid)
    state = None
    if stored is not None and stored.status == "confirmed":
        state = {
            "summary": stored.summary, "description": stored.description,
            "location": stored.location, "dtstart": stored.dtstart, "dtend": stored.dtend,
            "all_day": stored.all_day,
        }
    for op in ops:
        if not isinstance(op, dict) or op.get("uid") != uid:
            continue
        if op.get("op") == istota_cal.OP_CANCEL:
            state = None
        elif op.get("op") == istota_cal.OP_UPSERT and isinstance(op.get("fields"), dict):
            if op.get("create") is True:
                state = dict(op["fields"])
            elif state is not None:
                state.update(op["fields"])
    return state


def _queue_istota_op(user_id: str, build) -> dict:
    """Append one op to this task's ``istota_events`` file, within the cap.

    ``build(conn, ops, config)`` returns the op or a refusal. The scheduler
    applies the file after the task succeeds and counts the cap again there.
    """
    from istota import db

    reach = _istota_reach(user_id)
    if reach is None:
        return _istota_refusal("source_not_in_scope", "Istota's calendar is not available to this task")
    context, _task = reach
    path = _op_file(context)
    if path is None:
        return _istota_refusal("not_in_task", "Istota's calendar is written only from a task")
    cap = max(int(context.config.sharing.events_per_task), 0)
    ops = _read_ops(path)
    if len(ops) >= cap:
        return _istota_refusal(
            "event_limit", f"This task has reached its limit of {cap} changes to Istota's calendar",
        )
    with db.get_db(context.db_path) as conn:
        op = build(conn, ops, context.config)
    if "status" in op:
        return op
    ops.append(op)
    from istota.sandbox import deferred
    deferred.write_json(path, ops)
    return {"status": "ok", "calendar": ISTOTA_CALENDAR, "uid": op["uid"], "queued": True,
            "note": "Saved to Istota's calendar when this task finishes."}


def _istota_time(value: str, all_day: bool, tz: str | None, *, end: bool = False) -> str:
    """A CLI time as the store keeps it: a date, or UTC. An all-day end is inclusive on the CLI."""
    if all_day:
        day = _parse_all_day_date(value)
        return (day + timedelta(days=1)).isoformat() if end else day.isoformat()
    moment = _parse_datetime(value).replace(tzinfo=ZoneInfo(tz))
    return moment.astimezone(_UTC).strftime(_UTC_FORMAT)


def _istota_create(args, user_id: str) -> dict:
    from istota.sharing import events as istota_cal

    if not args.all_day and args.end is None:
        raise ValueError("Timed events require --end")
    if not args.all_day and not args.tz:
        return _istota_refusal("tz_required", "Pass --tz for a timed event on Istota's calendar")
    fields = {
        "summary": args.summary,
        "description": args.description or None,
        "location": args.location or None,
        "dtstart": _istota_time(args.start, args.all_day, args.tz),
        "dtend": _istota_time(args.end or args.start, args.all_day, args.tz, end=True),
        "all_day": bool(args.all_day),
    }
    try:
        istota_cal.check_fields(fields)
    except istota_cal.EventError as exc:
        return _istota_refusal(exc.code, "That event cannot be put on Istota's calendar")

    def build(conn, ops, config):
        return istota_cal.upsert_op(istota_cal.new_uid(config.site.link_hostname), create=True, fields=fields)

    result = _queue_istota_op(user_id, build)
    if result["status"] == "ok":
        result.update({"summary": args.summary, "start": fields["dtstart"], "end": fields["dtend"],
                       "all_day": bool(args.all_day)})
    return result


def _istota_update(args, user_id: str) -> dict:
    from istota.sharing import events as istota_cal

    changes: dict = {}
    if args.summary is not None:
        changes["summary"] = args.summary
    if args.all_day and (args.start is not None or args.end is not None):
        if args.start is None or args.end is None:
            raise ValueError("An all-day update requires both --start and --end")
        changes.update(dtstart=_istota_time(args.start, True, None),
                       dtend=_istota_time(args.end, True, None, end=True), all_day=True)
    elif args.start is not None or args.end is not None:
        if not args.tz:
            return _istota_refusal("tz_required", "Pass --tz for a timed event on Istota's calendar")
        if args.start is not None:
            changes["dtstart"] = _istota_time(args.start, False, args.tz)
        if args.end is not None:
            changes["dtend"] = _istota_time(args.end, False, args.tz)
        changes["all_day"] = False
    if args.clear_location:
        changes["location"] = None
    elif args.location is not None:
        changes["location"] = args.location
    if args.clear_description:
        changes["description"] = None
    elif args.description is not None:
        changes["description"] = args.description
    if not changes:
        return {"status": "error", "error": "No fields to update. Provide at least one of --summary, --start, --end, --location, --description, --clear-location, --clear-description."}

    def build(conn, ops, config):
        current = _known_istota_event(conn, user_id, args.uid, ops)
        if current is None:
            return _istota_refusal("event_not_found", f"Event not found: {args.uid}")
        try:
            istota_cal.check_fields({**current, **changes})
        except istota_cal.EventError as exc:
            return _istota_refusal(exc.code, "That change cannot be made to the event")
        return istota_cal.upsert_op(args.uid, create=False, fields=changes)

    result = _queue_istota_op(user_id, build)
    if result["status"] == "ok":
        result["updated_fields"] = list(changes)
    return result


def _istota_delete(args, user_id: str) -> dict:
    from istota.sharing import events as istota_cal

    def build(conn, ops, config):
        if _known_istota_event(conn, user_id, args.uid, ops) is None:
            return _istota_refusal("event_not_found", f"Event not found: {args.uid}")
        return istota_cal.cancel_op(args.uid)

    result = _queue_istota_op(user_id, build)
    if result["status"] == "ok":
        result["deleted"] = True
    return result


def cmd_list(args) -> dict:
    """List calendar events."""
    try:
        start, end, label = _get_date_range(args)
    except ListRangeRefused as exc:
        return {"status": "error", "reason": exc.reason, "error": str(exc)}
    user_id = task_user_id()

    if args.calendar and is_istota_calendar(args.calendar):
        found = istota_events(user_id, start, end, args.tz)
        if found is None:
            raise CalendarNotFound(f"Calendar not found: {args.calendar}")
        found = _sorted_rows(found, args.tz)
        return {"status": "ok", "calendar": ISTOTA_CALENDAR, "date": label,
                "event_count": len(found), "events": found}

    if args.calendar and is_invitations_calendar(args.calendar):
        received = received_invitations(user_id, start, end, args.tz)
        if received is None:
            raise CalendarNotFound(f"Calendar not found: {args.calendar}")
        found, cut = received
        notes: dict = {}
        if cut:
            _note_truncated(notes, INVITATIONS_CALENDAR)
        found = _sorted_rows(found, args.tz)
        return {"status": "ok", "calendar": INVITATIONS_CALENDAR, "date": label,
                "event_count": len(found), "events": found, **notes}

    if args.calendar and is_feed_calendar(args.calendar):
        wanted = args.calendar.strip().lower()
        feeds = [feed for feed in shared_feeds(user_id) if feed.calendar == wanted]
        if not feeds:
            raise CalendarNotFound(f"Calendar not found: {args.calendar}")
        events, notes = _feed_events(feeds, start, end)
        events = _sorted_rows(events, args.tz)
        return {
            "status": "ok", "calendar": wanted, "date": label,
            "event_count": len(events), "events": events, **notes,
        }

    from istota.sharing import ics

    feeds = [] if args.calendar else shared_feeds(user_id)
    own = None if args.calendar else istota_events(user_id, start, end, args.tz)
    walk = ics.WalkBudget()
    feed_events, notes = _feed_events(feeds, start, end, walk=walk)
    if own is not None:
        # Invitations spend what the feeds left of the occurrence and walk budgets.
        remaining = max(ics.MAX_OCCURRENCES - len(feed_events), 0)
        received = received_invitations(user_id, start, end, args.tz, limit=remaining, walk=walk)
        if received is not None:
            rows, cut = received
            own = own + rows
            if cut:
                _note_truncated(notes, INVITATIONS_CALENDAR)
    if (feeds or own is not None) and not _caldav_configured():
        # No CalDAV in this task: the bot account's credential is not here,
        # and nothing here asks for it. Feeds, Istota's own calendar and the
        # invitations it was sent only.
        events = feed_events + (own or [])
        events = _sorted_rows(events, args.tz)
        return {"status": "ok", "date": label, "event_count": len(events), "events": events, **notes}

    # ISSUE-101: close DAVClient so its pooled connections are released.
    with _get_client_from_env() as client:
        if not args.calendar:
            all_events = []
            for name, url in owned_calendars(client, user_id):
                try:
                    events = get_events(client, url, start, end)
                    for e in events:
                        all_events.append({
                            "calendar": name,
                            **_event_to_dict(e),
                        })
                except Exception:
                    continue  # Skip calendars we can't read

            all_events.extend(feed_events)
            all_events.extend(own or [])
            all_events = _sorted_rows(all_events, args.tz)
            return {
                "status": "ok",
                "date": label,
                "event_count": len(all_events),
                "events": all_events,
                **notes,
            }

        calendar_url = resolve_owned_calendar(client, user_id, args.calendar)
        events = get_events(client, calendar_url, start, end)

        return {
            "status": "ok",
            "calendar": args.calendar,
            "date": label,
            "event_count": len(events),
            "events": [_event_to_dict(e) for e in events],
        }


def cmd_calendars(args) -> dict:
    """The calendars this task can read: CalDAV ones, then feeds."""
    from istota.lib.untrusted import frame_untrusted

    user_id = task_user_id()
    calendars: list[dict] = []
    if _caldav_configured():
        # ISSUE-101: close DAVClient so its pooled connections are released.
        with _get_client_from_env() as client:
            for name, url, writable in get_calendars_for_user(client, user_id):
                calendars.append({
                    "calendar": url, "kind": "caldav", "name": name, "writable": writable,
                })
    for feed in shared_feeds(user_id):
        calendars.append({
            "calendar": feed.calendar, "kind": "feed", "host": feed.host,
            "name": frame_untrusted(feed.name, FEED_LABEL) or None,
            "writable": False, "state": feed.state, "last_reason": feed.last_reason,
            "cached_at": feed.fetched_at,
        })
    reach = _istota_reach(user_id)
    if reach is not None:
        config = reach[0].config
        calendars.append({
            "calendar": ISTOTA_CALENDAR, "kind": "istota",
            "name": f"{config.bot_name}'s calendar",
            "writable": config.sharing.events_per_task > 0,
        })
        calendars.append({
            "calendar": INVITATIONS_CALENDAR, "kind": "invitations",
            "name": "Invitations sent to you by mail",
            "writable": False,
        })
    return {"status": "ok", "calendar_count": len(calendars), "calendars": calendars}


def cmd_create(args) -> dict:
    """Create a calendar event."""
    refusal = _refuse_feed_write(args.calendar)
    if refusal:
        return refusal
    if is_istota_calendar(args.calendar):
        return _istota_create(args, task_user_id())
    if args.all_day:
        start = _parse_all_day_date(args.start)
        inclusive_end = _parse_all_day_date(args.end) if args.end else start
        if inclusive_end < start:
            raise ValueError("All-day end date cannot be before start date")
        end = inclusive_end + timedelta(days=1)
    else:
        if args.end is None:
            raise ValueError("Timed events require --end")
        start = _parse_datetime(args.start)
        end = _parse_datetime(args.end)

    if args.tz and not args.all_day:
        tz = ZoneInfo(args.tz)
        start = start.replace(tzinfo=tz)
        end = end.replace(tzinfo=tz)

    user_id = task_user_id()
    # ISSUE-101: close DAVClient so its pooled connections are released.
    with _get_client_from_env() as client:
        uid = create_event(
            client,
            resolve_owned_calendar(client, user_id, args.calendar),
            summary=args.summary,
            start=start,
            end=end,
            location=args.location,
            description=args.description,
        )

    return {
        "status": "ok",
        "uid": uid,
        "summary": args.summary,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "all_day": args.all_day,
    }


def cmd_delete(args) -> dict:
    """Delete a calendar event."""
    refusal = _refuse_feed_write(args.calendar)
    if refusal:
        return refusal
    if is_istota_calendar(args.calendar):
        if args.recurrence_id is not None:
            return _istota_refusal(
                "not_recurring", "Events on Istota's calendar are single events; leave out --recurrence-id")
        return _istota_delete(args, task_user_id())
    scope = _recurrence_scope(args)
    user_id = task_user_id()
    # ISSUE-101: close DAVClient so its pooled connections are released.
    with _get_client_from_env() as client:
        calendar_url = resolve_owned_calendar(client, user_id, args.calendar)
        try:
            deleted = delete_event(client, calendar_url, args.uid, **scope)
        except RecurringEventRefused as exc:
            return {"status": "error", "reason": exc.reason, "error": str(exc)}

    if deleted:
        return _scoped_result(args, {"status": "ok", "uid": args.uid, "deleted": True})
    else:
        return {"status": "error", "error": f"Event not found: {args.uid}"}


def cmd_update(args) -> dict:
    """Update a calendar event."""
    refusal = _refuse_feed_write(args.calendar)
    if refusal:
        return refusal
    if is_istota_calendar(args.calendar):
        if args.recurrence_id is not None:
            return _istota_refusal(
                "not_recurring", "Events on Istota's calendar are single events; leave out --recurrence-id")
        return _istota_update(args, task_user_id())
    kwargs: dict = {}
    if args.summary is not None:
        kwargs["summary"] = args.summary

    if args.all_day and (args.start is not None or args.end is not None):
        if args.start is None or args.end is None:
            raise ValueError("An all-day update requires both --start and --end")
        start = _parse_all_day_date(args.start)
        inclusive_end = _parse_all_day_date(args.end)
        if inclusive_end < start:
            raise ValueError("All-day end date cannot be before start date")
        kwargs["start"] = start
        kwargs["end"] = inclusive_end + timedelta(days=1)
    elif args.start is not None:
        dt = _parse_datetime(args.start)
        if args.tz:
            dt = dt.replace(tzinfo=ZoneInfo(args.tz))
        kwargs["start"] = dt
    if not args.all_day and args.end is not None:
        dt = _parse_datetime(args.end)
        if args.tz:
            dt = dt.replace(tzinfo=ZoneInfo(args.tz))
        kwargs["end"] = dt

    # --clear-location passes "" to delete the property; --location sets it
    if args.clear_location:
        kwargs["location"] = ""
    elif args.location is not None:
        kwargs["location"] = args.location

    if args.clear_description:
        kwargs["description"] = ""
    elif args.description is not None:
        kwargs["description"] = args.description

    if not kwargs:
        return {"status": "error", "error": "No fields to update. Provide at least one of --summary, --start, --end, --location, --description, --clear-location, --clear-description."}

    scope = _recurrence_scope(args)
    user_id = task_user_id()
    # ISSUE-101: close DAVClient so its pooled connections are released.
    with _get_client_from_env() as client:
        calendar_url = resolve_owned_calendar(client, user_id, args.calendar)
        try:
            updated = update_event(client, calendar_url, args.uid, **kwargs, **scope)
        except RecurringEventRefused as exc:
            return {"status": "error", "reason": exc.reason, "error": str(exc)}

    if updated:
        return _scoped_result(args, {"status": "ok", "uid": args.uid, "updated_fields": list(kwargs.keys())})
    else:
        return {"status": "error", "error": f"Event not found: {args.uid}"}


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.calendar",
        description="Calendar operations CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # list
    p_list = sub.add_parser("list", aliases=["agenda"], help="List calendar events")
    p_list.add_argument(
        "--calendar", "-c",
        help="Calendar URL, feed:ID or istota, as `calendars` lists them (omit to query all)",
    )
    date_group = p_list.add_mutually_exclusive_group()
    date_group.add_argument(
        "--date", "-d", default="today",
        help="Date to query: 'today', 'tomorrow', or YYYY-MM-DD (default: today)"
    )
    date_group.add_argument(
        "--week", "-w", action="store_true", default=False,
        help="Show events for the next 7 days"
    )
    date_group.add_argument(
        "--start",
        help="First day of a range: 'today', 'tomorrow', or YYYY-MM-DD (alone, that one day)"
    )
    # Outside the group, which allows only one of its members. --end without
    # --start is refused by _get_date_range, and that covers --date and --week.
    p_list.add_argument(
        "--end",
        help=f"Last day of the range, inclusive; needs --start (at most {MAX_LIST_RANGE_DAYS} days)"
    )
    p_list.add_argument("--tz", help="Timezone (e.g., America/Los_Angeles)")

    sub.add_parser("calendars", help="List the calendars this task can read")

    # create
    p_create = sub.add_parser("create", help="Create a calendar event")
    p_create.add_argument("--calendar", "-c", required=True, help="Calendar URL, or istota")
    p_create.add_argument("--summary", "-s", required=True, help="Event title")
    p_create.add_argument(
        "--start", required=True,
        help="Start time, or date with --all-day"
    )
    p_create.add_argument(
        "--end",
        help="End time, or inclusive end date with --all-day (defaults to start date)"
    )
    p_create.add_argument("--all-day", action="store_true", help="Create an all-day event using YYYY-MM-DD dates")
    p_create.add_argument("--location", "-l", help="Event location")
    p_create.add_argument("--description", help="Event description")
    p_create.add_argument("--tz", help="Timezone for start/end times (e.g., America/Los_Angeles)")

    # delete
    p_delete = sub.add_parser("delete", help="Delete a calendar event")
    p_delete.add_argument("--calendar", "-c", required=True, help="Calendar URL, or istota")
    p_delete.add_argument("--uid", required=True, help="Event UID to delete")
    _add_recurrence_scope(p_delete)

    # update
    p_update = sub.add_parser("update", help="Update a calendar event")
    p_update.add_argument("--calendar", "-c", required=True, help="Calendar URL, or istota")
    p_update.add_argument("--uid", required=True, help="Event UID to update")
    p_update.add_argument("--summary", "-s", help="New event title")
    p_update.add_argument("--start", help="New start time (YYYY-MM-DD HH:MM)")
    p_update.add_argument("--end", help="New end time (YYYY-MM-DD HH:MM)")
    p_update.add_argument("--all-day", action="store_true", help="Treat start/end as YYYY-MM-DD dates; end is inclusive")
    p_update.add_argument("--location", "-l", help="New event location")
    p_update.add_argument("--description", help="New event description")
    p_update.add_argument("--tz", help="Timezone for start/end times (e.g., America/Los_Angeles)")
    p_update.add_argument("--clear-location", action="store_true", default=False, help="Remove location")
    p_update.add_argument("--clear-description", action="store_true", default=False, help="Remove description")
    _add_recurrence_scope(p_update)

    return parser


def _add_recurrence_scope(parser) -> None:
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--recurrence-id",
        help="One occurrence of a recurring event: the recurrence_id `list` gave for it",
    )
    scope.add_argument(
        "--all-occurrences", action="store_true", default=False,
        help="Every occurrence of a recurring event",
    )


def main(argv=None):
    parser = build_parser()
    args = parse_and_resolve(parser, argv)

    commands = {
        "list": cmd_list,
        "agenda": cmd_list,  # alias — natural name an LLM reaches for
        "calendars": cmd_calendars,
        "create": cmd_create,
        "delete": cmd_delete,
        "update": cmd_update,
    }

    run_skill_cli(commands, args)


if __name__ == "__main__":
    main()
