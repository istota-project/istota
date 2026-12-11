"""Invitations by mail (iMIP, RFC 6047) for Istota's own calendar, and what comes back.

Outbound. An event applied under ``invite`` delivery (`sharing.events`) is
mailed to the first of the user's addresses as an iTIP ``REQUEST`` (RFC 5546),
or ``CANCEL`` once cancelled, from ``[email] bot_email``, which is also the
``ORGANIZER``, so the user's answer comes back to the mailbox the poller reads.
The send goes through `mail.outbound_policy.recipients_require_hold` and
`skills.email.send_email(..., calendar=...)`, the one daemon send path, and
runs after the apply has committed (`deliver_invitations`), never under a
write lock. There is no retry: a failure records ``send_failed`` on the event
and raises a fixed-text ``task_alert``; the next change to the event sends
again. A user with no address gets ``no_address`` and one alert.

Inbound. The poller keeps every calendar part of a message
(`skills.email.Email.calendar_parts`, bounded by `MAX_PARTS` and
`MAX_PART_BYTES`). `find_reply` finds a ``REPLY`` for one of our UIDs; the
poller consumes such a mail whatever it says, and `apply_reply` records the
answer only when the mail authenticated (`_answer_refusal`), came from one of
the event owner's own addresses, and names that address as its only
``ATTENDEE``. `record_invitations` keeps a ``REQUEST`` or ``CANCEL`` someone
else organizes in ``received_invitations``, only when the caller says the mail
was admitted without a hold and authenticated, and only where the
authenticated From is the ``ORGANIZER``; rows are keyed on that sender, so a
sender reaches only rows for events it organizes. Nothing is ever sent back.

Series. A row is one series, ``(user_id, uid, organizer)``, and its
``calendar`` column holds it as a ``VCALENDAR``: the organizer's
``VTIMEZONE``s, at most one master VEVENT (``RRULE``, ``RDATE``, ``EXDATE`` as
sent) and its overrides by ``RECURRENCE-ID``, each an allowlisted copy
(`_component_copy`). `merge_invitation` applies RFC 5546's ordering
(``SEQUENCE``, then ``DTSTAMP``): a master ``REQUEST`` replaces the series,
an override-only ``REQUEST`` or a ``CANCEL`` with ``RECURRENCE-ID`` changes
that occurrence only, and only a ``CANCEL`` of the master cancels the row.
The calendar skill expands the stored series with `ics.expand`. Rows from
before the column were given `legacy_calendar` by a backfill; their
``summary``, ``dtstart`` and the other flat columns are no longer written or
read.

Every text field read here is third-party text. It is bounded on the way in
and fenced by its reader (the calendar skill), never interpolated into a
prompt's system half or a push.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone

from istota.sharing import events

logger = logging.getLogger("istota.sharing.itip")

MAX_PARTS = 4
MAX_PART_BYTES = 256 * 1024

METHODS = ("REQUEST", "REPLY", "CANCEL")
PARTSTATS = ("ACCEPTED", "DECLINED", "TENTATIVE", "DELEGATED", "NEEDS-ACTION")
MAX_RECEIVED_PER_USER = 1000
INVITATIONS_CALENDAR = "feed:invitations"

ALERT_SEND_FAILED = "istota-calendar:send-failed"
ALERT_NO_ADDRESS = "istota-calendar:no-address"

_ADDRESS_RE = re.compile(r"\A[^\s@<>\"\\,;:]{1,64}@[A-Za-z0-9.-]{1,253}\Z")
_UID_MAX_CHARS = 255
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u0085\u2028\u2029]")


_MAX_TIMEZONES = 8
_STATUSES = ("TENTATIVE", "CONFIRMED", "CANCELLED")
_ZONED_PROPERTIES = ("DTSTART", "DTEND", "RECURRENCE-ID", "RDATE", "EXDATE")


@dataclass(frozen=True)
class InvitationComponent:
    """One VEVENT of a ``REQUEST`` or ``CANCEL``: the master or one override."""

    recurrence_id: str | None   # `_stored_time` form: UTC ``...Z``, a date, or floating; None for the master
    this_and_future: bool       # RECURRENCE-ID;RANGE=THISANDFUTURE
    sequence: int
    dtstamp: str | None         # UTC ``...Z``, None when absent or unreadable
    cancelled: bool             # STATUS:CANCELLED, or any component of a CANCEL
    ical: bytes                 # the allowlisted VEVENT, serialized


@dataclass(frozen=True)
class ItipMessage:
    method: str
    uid: str
    sequence: int
    organizer: str | None
    attendees: tuple[tuple[str, str | None], ...]
    summary: str | None = None
    description: str | None = None
    location: str | None = None
    dtstart: str | None = None
    dtend: str | None = None
    all_day: bool = False
    components: tuple[InvitationComponent, ...] = ()
    timezones: tuple[tuple[str, bytes], ...] = ()   # (TZID, serialized VTIMEZONE)


# --- parsing ---------------------------------------------------------------

def _address(value) -> str | None:
    """A calendar user address as a bare lowercase mail address, or None."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower().startswith("mailto:"):
        text = text[7:]
    text = text.strip().lower()
    return text if _ADDRESS_RE.fullmatch(text) else None


def _text(value, limit: int, *, multiline: bool = False) -> str | None:
    if value is None:
        return None
    text = str(value)
    if multiline:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    else:
        text = text.replace("\r", " ").replace("\n", " ")
    text = _CONTROL_RE.sub(" ", text).strip()
    return text[:limit] or None


def _stored_time(value) -> tuple[str | None, bool]:
    """A ``DTSTART``/``DTEND`` as the store keeps it: UTC ``...Z``, a date, or floating time."""
    if value is None:
        return None, False
    moment = getattr(value, "dt", value)
    if isinstance(moment, datetime):
        if moment.tzinfo is not None:
            return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), False
        return moment.replace(microsecond=0).isoformat(), False
    if isinstance(moment, date):
        return moment.isoformat(), True
    return None, False


def _attendees(vevent) -> tuple[tuple[str, str | None], ...]:
    raw = vevent.get("ATTENDEE")
    if raw is None:
        return ()
    items = raw if isinstance(raw, list) else [raw]
    found = []
    for item in items[:64]:
        address = _address(item)
        if address is None:
            # An attendee we cannot read still counts, so a reply naming two
            # people, one unreadable, is not taken for a reply naming one.
            address = ""
        params = getattr(item, "params", {}) or {}
        partstat = str(params.get("PARTSTAT", "") or "").strip().upper() or None
        found.append((address, partstat))
    return tuple(found)


def _sequence(vevent) -> int:
    try:
        return max(0, min(int(str(vevent.get("SEQUENCE", 0))), 2**31 - 1))
    except (TypeError, ValueError):
        return 0


def _component_copy(vevent, *, uid: str, sequence: int, cancelled: bool) -> bytes:
    """The allowlisted copy of one VEVENT that the store keeps.

    ``ORGANIZER`` (the row's sender says it), ``ATTENDEE`` lists, ``VALARM``s
    and every property not named here are left behind.
    """
    from icalendar import Event

    copy = Event()
    copy.add("uid", uid)
    copy.add("sequence", sequence)
    for name in ("DTSTAMP", "DTSTART", "DTEND", "DURATION", "RRULE", "RDATE", "EXDATE",
                 "RECURRENCE-ID"):
        if name in vevent:
            copy[name] = vevent[name]
    status = str(vevent.get("STATUS", "") or "").strip().upper()
    if cancelled:
        status = "CANCELLED"
    if status in _STATUSES:
        copy.add("status", status)
    for name, limit, multiline in (
        ("SUMMARY", events.SUMMARY_MAX_CHARS, False),
        ("DESCRIPTION", events.DESCRIPTION_MAX_CHARS, True),
        ("LOCATION", events.LOCATION_MAX_CHARS, False),
    ):
        text = _text(vevent.get(name), limit, multiline=multiline)
        if text is not None:
            copy.add(name.lower(), text)
    return copy.to_ical()


def _tzids(vevent) -> set[str]:
    """Every ``TZID`` a component's times name."""
    found = set()
    for name in _ZONED_PROPERTIES:
        raw = vevent.get(name)
        if raw is None:
            continue
        for item in raw if isinstance(raw, list) else [raw]:
            tzid = (getattr(item, "params", None) or {}).get("TZID")
            if tzid:
                found.add(str(tzid))
    return found


def _recurrence_id_unreadable(vevent) -> bool:
    """Whether icalendar dropped a ``RECURRENCE-ID`` it could not parse, which leaves the VEVENT looking like a master."""
    return any(name == "RECURRENCE-ID" for name, _ in getattr(vevent, "errors", None) or ())


def _drop_unplaceable(cal) -> None:
    """Remove every VEVENT whose ``RECURRENCE-ID`` did not parse: a broken override, never a master."""
    for component in cal.walk():
        component.subcomponents = [
            c for c in component.subcomponents
            if not (c.name == "VEVENT" and _recurrence_id_unreadable(c))
        ]


_SUB_DAILY = {"SECONDLY", "MINUTELY", "HOURLY"}


def _sub_daily(vevent) -> bool:
    """Whether an ``RRULE`` repeats more often than daily: not a meeting, and expansion walks it from ``DTSTART``."""
    raw = vevent.get("RRULE")
    if raw is None:
        return False
    for rule in raw if isinstance(raw, list) else [raw]:
        freqs = rule.get("FREQ") or []
        for freq in freqs if isinstance(freqs, list) else [freqs]:
            if str(freq).strip().upper() in _SUB_DAILY:
                return True
    return False


def _public_zone(tzid: str) -> bool:
    """Whether icalendar resolves ``tzid`` from a zone database rather than the sender's VTIMEZONE."""
    from icalendar.timezone.windows_to_olson import WINDOWS_TO_OLSON

    from istota.lib.timezones import is_valid_timezone

    clean = tzid.strip("/")
    return is_valid_timezone(clean) or is_valid_timezone(tzid) or clean in WINDOWS_TO_OLSON


def _private_zones(cal):
    """``cal`` with each sender-defined VTIMEZONE renamed by its content, re-parsed.

    icalendar caches a VTIMEZONE by TZID for the whole process, first
    definition winning, so two senders' "Customized Time Zone" would share
    one offset. A content-derived TZID keeps them apart and stays the same
    for the same zone sent again.
    """
    from icalendar import Calendar

    renamed: dict[str, str] = {}
    for vtimezone in cal.walk("VTIMEZONE"):
        tzid = str(vtimezone.get("TZID", "") or "")
        if not tzid or tzid in renamed or _public_zone(tzid):
            continue
        digest = hashlib.sha256(vtimezone.to_ical()).hexdigest()[:12]
        renamed[tzid] = f"{tzid}-{digest}"
    if not renamed:
        return cal
    for vtimezone in cal.walk("VTIMEZONE"):
        tzid = str(vtimezone.get("TZID", "") or "")
        if tzid in renamed:
            vtimezone["TZID"] = renamed[tzid]
    for vevent in cal.walk("VEVENT"):
        for name in _ZONED_PROPERTIES:
            raw = vevent.get(name)
            for item in raw if isinstance(raw, list) else [raw]:
                params = getattr(item, "params", None)
                if params and str(params.get("TZID", "")) in renamed:
                    params["TZID"] = renamed[str(params["TZID"])]
    return Calendar.from_ical(cal.to_ical())


def _identity(vevent) -> tuple[str | None, bool, int, str | None]:
    """A VEVENT's recurrence key, ``RANGE=THISANDFUTURE``, ``SEQUENCE`` and UTC ``DTSTAMP``.

    Raises ``ValueError`` for a ``RECURRENCE-ID`` that parsed as something
    other than a date or time. One icalendar could not parse at all is gone
    from the VEVENT; callers drop it with `_recurrence_id_unreadable`.
    """
    raw_rid = vevent.get("RECURRENCE-ID")
    recurrence_id = None
    this_and_future = False
    if raw_rid is not None:
        recurrence_id, _ = _stored_time(raw_rid)
        if recurrence_id is None:
            raise ValueError("unreadable RECURRENCE-ID")
        params = getattr(raw_rid, "params", None) or {}
        this_and_future = str(params.get("RANGE", "") or "").strip().upper() == "THISANDFUTURE"
    dtstamp, _ = _stored_time(vevent.get("DTSTAMP"))
    if dtstamp is not None and not dtstamp.endswith("Z"):
        dtstamp = None
    return recurrence_id, this_and_future, _sequence(vevent), dtstamp


def _status_cancelled(vevent) -> bool:
    return str(vevent.get("STATUS", "") or "").strip().upper() == "CANCELLED"


def _components(cal, method: str, uid: str, organizer: str | None,
                ) -> tuple[tuple[InvitationComponent, ...], tuple[tuple[str, bytes], ...]]:
    """The message's VEVENTs for ``uid`` and ``organizer``, and the zones they name."""
    kept: dict[str | None, InvitationComponent] = {}
    named: set[str] = set()
    for vevent in cal.walk("VEVENT"):
        if str(vevent.get("UID", "") or "").strip() != uid:
            continue
        if vevent.get("ORGANIZER") is not None and _address(vevent.get("ORGANIZER")) != organizer:
            continue
        if _sub_daily(vevent):
            continue
        try:
            recurrence_id, this_and_future, sequence, dtstamp = _identity(vevent)
            cancelled = method == "CANCEL" or _status_cancelled(vevent)
            component = InvitationComponent(
                recurrence_id=recurrence_id, this_and_future=this_and_future,
                sequence=sequence, dtstamp=dtstamp, cancelled=cancelled,
                ical=_component_copy(vevent, uid=uid, sequence=sequence, cancelled=cancelled),
            )
            zones = _tzids(vevent)
        except Exception:  # noqa: BLE001 - one unreadable VEVENT leaves the rest standing
            continue
        # The later of two spellings of one occurrence wins.
        kept.pop(recurrence_id, None)
        kept[recurrence_id] = component
        named |= zones

    timezones: dict[str, bytes] = {}
    for vtimezone in cal.walk("VTIMEZONE"):
        tzid = str(vtimezone.get("TZID", "") or "").strip()
        if (not tzid or tzid not in named or len(tzid) > _UID_MAX_CHARS
                or _CONTROL_RE.search(tzid)):
            continue
        if tzid not in timezones and len(timezones) >= _MAX_TIMEZONES:
            continue
        timezones[tzid] = vtimezone.to_ical()
    master = [kept.pop(None)] if None in kept else []
    return tuple(master + list(kept.values())), tuple(timezones.items())


def parse_itip(part: bytes) -> ItipMessage | None:
    """One calendar part as an iTIP message, or None when it is not one we read.

    Only ``REQUEST``, ``REPLY`` and ``CANCEL`` with a ``VEVENT`` carrying a
    ``UID``. The scalar fields are a recurring series' master's, else the first
    override's. A ``REQUEST`` or ``CANCEL`` also carries every VEVENT with that
    UID and organizer as an allowlisted `InvitationComponent`, and the
    ``VTIMEZONE``s they name. Never raises.
    """
    if not isinstance(part, (bytes, bytearray)) or not part or len(part) > MAX_PART_BYTES:
        return None
    try:
        from icalendar import Calendar

        cal = Calendar.from_ical(bytes(part))
        if getattr(cal, "name", "") != "VCALENDAR":
            return None
        method = str(cal.get("METHOD", "") or "").strip().upper()
        if method not in METHODS:
            return None
        _drop_unplaceable(cal)
        cal = _private_zones(cal)
        vevents = [c for c in cal.walk("VEVENT")]
        if not vevents:
            return None
        masters = [c for c in vevents if c.get("RECURRENCE-ID") is None]
        vevent = (masters or vevents)[0]
        uid = str(vevent.get("UID", "") or "").strip()
        if not uid or len(uid) > _UID_MAX_CHARS or _CONTROL_RE.search(uid) or "\n" in uid:
            return None
        sequence = _sequence(vevent)
        dtstart, all_day = _stored_time(vevent.get("DTSTART"))
        dtend, _ = _stored_time(vevent.get("DTEND"))
        organizer = _address(vevent.get("ORGANIZER"))
        components, timezones = ((), ())
        if method != "REPLY":
            components, timezones = _components(cal, method, uid, organizer)
        return ItipMessage(
            method=method, uid=uid, sequence=sequence,
            organizer=organizer,
            attendees=_attendees(vevent),
            summary=_text(vevent.get("SUMMARY"), events.SUMMARY_MAX_CHARS),
            description=_text(vevent.get("DESCRIPTION"), events.DESCRIPTION_MAX_CHARS,
                              multiline=True),
            location=_text(vevent.get("LOCATION"), events.LOCATION_MAX_CHARS),
            dtstart=dtstart, dtend=dtend, all_day=all_day,
            components=components, timezones=timezones,
        )
    except Exception:  # noqa: BLE001 - third-party bytes; anything unreadable is not iTIP
        return None


# --- building --------------------------------------------------------------

def _build(method: str, event: events.IstotaEvent, *, organizer: str, attendee: str,
           organizer_name: str = "", now: datetime | None = None) -> bytes:
    from icalendar import Calendar, Event, vCalAddress, vText

    cal = Calendar()
    cal.add("prodid", "-//Istota//istota calendar//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", method)
    item = Event()
    item.add("uid", event.uid)
    item.add("sequence", event.sequence)
    item.add("dtstamp", (now or datetime.now(timezone.utc)).replace(microsecond=0))
    item.add("dtstart", events.ical_time(event.dtstart, event.all_day))
    if event.dtend:
        item.add("dtend", events.ical_time(event.dtend, event.all_day))
    item.add("summary", event.summary)
    if event.location:
        item.add("location", event.location)
    if event.description:
        item.add("description", event.description)
    item.add("status", "CANCELLED" if method == "CANCEL" else "CONFIRMED")
    who = vCalAddress(f"mailto:{organizer}")
    if organizer_name:
        who.params["cn"] = vText(organizer_name)
    item["organizer"] = who
    guest = vCalAddress(f"mailto:{attendee}")
    guest.params["role"] = vText("REQ-PARTICIPANT")
    guest.params["partstat"] = vText("NEEDS-ACTION")
    if method == "REQUEST":
        guest.params["rsvp"] = vText("TRUE")
    item.add("attendee", guest, encode=0)
    cal.add_component(item)
    return cal.to_ical()


def build_request(event: events.IstotaEvent, *, organizer: str, attendee: str,
                  organizer_name: str = "", now: datetime | None = None) -> bytes:
    """The event as a ``METHOD:REQUEST`` calendar inviting the one attendee."""
    return _build("REQUEST", event, organizer=organizer, attendee=attendee,
                  organizer_name=organizer_name, now=now)


def build_cancel(event: events.IstotaEvent, *, organizer: str, attendee: str,
                 organizer_name: str = "", now: datetime | None = None) -> bytes:
    """The event as a ``METHOD:CANCEL`` calendar with ``STATUS:CANCELLED``."""
    return _build("CANCEL", event, organizer=organizer, attendee=attendee,
                  organizer_name=organizer_name, now=now)


# --- sending ---------------------------------------------------------------

def _when(event: events.IstotaEvent) -> str:
    if event.all_day:
        return f"On {event.dtstart}" + (f" until {event.dtend} (exclusive)" if event.dtend else "")
    start = event.dtstart.replace("T", " ").rstrip("Z")
    end = (event.dtend or "").replace("T", " ").rstrip("Z")
    return f"From {start} to {end} UTC" if end else f"At {start} UTC"


def _message(config, event: events.IstotaEvent, method: str) -> tuple[str, str]:
    bot = config.bot_name or "Istota"
    if method == "CANCEL":
        subject = f"Cancelled: {event.summary}"
        closing = f"{bot} cancelled this event."
    else:
        subject = f"{'Updated' if event.sequence else 'Invitation'}: {event.summary}"
        closing = f"{bot} put this event on its calendar for you. Accept it to add it to yours."
    lines = [event.summary, _when(event)]
    if event.location:
        lines.append(f"Where: {event.location}")
    lines += ["", closing]
    return subject, "\n".join(lines)


def send_invitation(config, conn: sqlite3.Connection, user_id: str,
                    event: events.IstotaEvent, method: str) -> str:
    """Mail one invitation to the user; the ``invite_status`` to record.

    ``conn`` is for the outbound policy's read, which needs the runtime trust
    table; the caller holds no write transaction on it, since this sends.
    """
    user = config.users.get(user_id)
    addresses = [a.strip() for a in (getattr(user, "email_addresses", None) or []) if a and a.strip()]
    if not addresses:
        return "no_address"
    address = addresses[0]
    bot_email = config.email.bot_email
    if not config.email.enabled or not bot_email:
        return "send_failed"

    from istota.mail.outbound_policy import recipients_require_hold
    from istota.mail.support import get_email_config
    from istota.skills.email import send_email

    try:
        hold = recipients_require_hold(config, conn, user_id, [address])
    except Exception:  # noqa: BLE001 - a gate that cannot run sends nothing
        logger.warning("Invitation for user %s not sent: the outbound check failed", user_id)
        return "send_failed"
    if hold is not None:
        logger.warning("Invitation for user %s not sent: held (%s)", user_id, hold)
        return "send_failed"
    build = build_cancel if method == "CANCEL" else build_request
    ics = build(event, organizer=bot_email, attendee=address, organizer_name=config.bot_name or "")
    subject, body = _message(config, event, method)
    try:
        send_email(
            to=address, subject=subject, body=body, config=get_email_config(config),
            from_addr=bot_email, from_name=config.bot_name or "", calendar=(method, ics),
        )
    except Exception as exc:  # noqa: BLE001 - recorded on the event; no retry
        logger.warning(
            "Invitation %s for user %s event %d failed to send (%s)",
            method, user_id, event.id, type(exc).__name__,
        )
        return "send_failed"
    logger.info("Sent invitation %s for user %s event %d", method, user_id, event.id)
    return "sent"


def _alert(conn, user_id: str, kind: str):
    from istota.notifications.resolvers import task_alert

    if kind == "send_failed":
        return task_alert.write(
            conn, user_id, dedup_key=ALERT_SEND_FAILED,
            title="A calendar invitation could not be sent",
            body=(
                "An event was saved to Istota's calendar, but the invitation to your "
                "calendar could not be mailed. The next change to the event sends it again."
            ),
            severity="warning", params={"status": "send_failed"},
        )
    return task_alert.write(
        conn, user_id, dedup_key=ALERT_NO_ADDRESS,
        title="No address for calendar invitations",
        body=(
            "An event was saved to Istota's calendar, but your profile has no email "
            "address to send the invitation to. Add one in Settings, or choose the "
            "calendar feed."
        ),
        severity="warning", params={"status": "no_address"},
    )


def deliver_invitations(config, user_id: str, uids: list[str]) -> None:
    """Send the invitations an apply left owed, after its transaction committed.

    One send per UID, with the event as it now stands: ``CANCEL`` when it is
    cancelled, else ``REQUEST``. Records ``invite_status`` and raises the
    alerts. Never raises.
    """
    from istota import db
    from istota.notifications.store import deliver_pending

    pending = []
    for uid in dict.fromkeys(uids):
        try:
            with db.get_db(config.db_path) as conn:
                event = events.get_event(conn, user_id, uid)
                if event is None:
                    continue
                method = "CANCEL" if event.status == "cancelled" else "REQUEST"
                status = send_invitation(config, conn, user_id, event, method)
            with db.get_db(config.db_path) as conn:
                first_without_address = status == "no_address" and conn.execute(
                    "SELECT 1 FROM istota_events WHERE user_id = ? AND invite_status = 'no_address'",
                    (user_id,),
                ).fetchone() is None
                conn.execute(
                    "UPDATE istota_events SET invite_status = ? WHERE id = ? AND user_id = ?",
                    (status, event.id, user_id),
                )
                if status == "send_failed":
                    pending.append(_alert(conn, user_id, "send_failed"))
                elif first_without_address:
                    pending.append(_alert(conn, user_id, "no_address"))
                conn.commit()
        except Exception:  # noqa: BLE001 - the event stands; only the invitation is lost
            logger.warning("Could not deliver an invitation for user %s", user_id, exc_info=True)
    if pending:
        try:
            deliver_pending(config, pending)
        except Exception:  # noqa: BLE001 - the bell rows stand
            logger.warning("Could not push the invitation alerts for user %s", user_id, exc_info=True)


# --- replies ---------------------------------------------------------------

def find_reply(conn: sqlite3.Connection, parts) -> tuple[ItipMessage, events.IstotaEvent] | None:
    """The first ``REPLY`` among ``parts`` whose UID is one of our events, with that event."""
    for part in parts or ():
        parsed = parse_itip(part)
        if parsed is None or parsed.method != "REPLY":
            continue
        row = conn.execute(
            "SELECT user_id FROM istota_events WHERE uid = ?", (parsed.uid,),
        ).fetchone()
        if row is None:
            continue
        event = events.get_event(conn, row[0], parsed.uid)
        if event is not None:
            return parsed, event
    return None


def apply_reply(conn: sqlite3.Connection, config, reply: ItipMessage, event: events.IstotaEvent,
                *, sender: str, refusal: str | None) -> str:
    """Record the attendee's answer when the reply proves it is theirs; a reason code.

    ``refusal`` is the poller's `_answer_refusal` for this mail: None only for
    a DMARC pass under our own ``authserv_id`` aligned with the From. Returns
    ``applied`` or why not, and writes only on ``applied``.
    """
    from istota.mail.support import own_addresses

    if refusal is not None:
        return f"unauthenticated:{refusal}"
    if event.status != "confirmed":
        return "event_cancelled"
    address = (sender or "").strip().lower()
    if not address or address not in own_addresses(config, event.user_id):
        return "not_owner"
    if len(reply.attendees) != 1 or reply.attendees[0][0] != address:
        return "attendee_mismatch"
    partstat = reply.attendees[0][1]
    if partstat not in PARTSTATS:
        return "unknown_partstat"
    conn.execute(
        "UPDATE istota_events SET attendee_status = ? WHERE id = ? AND user_id = ?",
        (partstat, event.id, event.user_id),
    )
    return "applied"


# --- merging a message into the stored series ------------------------------

MAX_OVERRIDES_PER_SERIES = 200
MAX_SERIES_BYTES = 256 * 1024


@dataclass(frozen=True)
class MergeResult:
    calendar: bytes
    status: str        # 'confirmed' | 'cancelled'
    sequence: int


def _newer(a: InvitationComponent, b: InvitationComponent) -> bool:
    """RFC 5546 section 2.1.5: ``SEQUENCE``, then ``DTSTAMP``, a missing stamp the earliest."""
    return (a.sequence, a.dtstamp or "") > (b.sequence, b.dtstamp or "")


def _read_series(stored) -> tuple[InvitationComponent | None, dict[str, InvitationComponent],
                                  dict[str, bytes]]:
    """A stored calendar as its master, its overrides by recurrence key, and its zones; raises when unreadable."""
    from icalendar import Calendar

    cal = Calendar.from_ical(stored)
    if getattr(cal, "name", "") != "VCALENDAR":
        raise ValueError("not a calendar")
    master = None
    overrides: dict[str, InvitationComponent] = {}
    for vevent in cal.walk("VEVENT"):
        if _recurrence_id_unreadable(vevent):
            continue
        recurrence_id, this_and_future, sequence, dtstamp = _identity(vevent)
        component = InvitationComponent(
            recurrence_id=recurrence_id, this_and_future=this_and_future, sequence=sequence,
            dtstamp=dtstamp, cancelled=_status_cancelled(vevent), ical=vevent.to_ical(),
        )
        if recurrence_id is None:
            master = component
        else:
            overrides[recurrence_id] = component
    timezones = {str(tz.get("TZID", "")): tz.to_ical() for tz in cal.walk("VTIMEZONE")}
    return master, overrides, timezones


def _serialize(master: InvitationComponent | None, overrides: dict[str, InvitationComponent],
               timezones: dict[str, bytes]) -> bytes:
    """The series in a fixed order (zones by TZID, master, overrides by key), so equal series are equal bytes.

    A zone no component names is left out.
    """
    from icalendar import Calendar, Component

    ordered = ([master] if master is not None else []) + [overrides[key] for key in sorted(overrides)]
    vevents = [Component.from_ical(component.ical) for component in ordered]
    named: set[str] = set()
    for vevent in vevents:
        named |= _tzids(vevent)
    cal = Calendar()
    cal.add("prodid", "-//Istota//istota calendar//EN")
    cal.add("version", "2.0")
    for tzid in sorted(named & timezones.keys()):
        cal.add_component(Component.from_ical(timezones[tzid]))
    for vevent in vevents:
        cal.add_component(vevent)
    return cal.to_ical()


def _series_sequence(master: InvitationComponent | None,
                     overrides: dict[str, InvitationComponent]) -> int:
    if master is not None:
        return master.sequence
    return max((o.sequence for o in overrides.values()), default=0)


def _apply_overrides(master: InvitationComponent | None, overrides: dict[str, InvitationComponent],
                     incoming: list[InvitationComponent]) -> dict[str, InvitationComponent]:
    """Rule 2: an override applies when not older than the master's update and newer than its stored copy."""
    merged = dict(overrides)
    for component in incoming:
        if master is not None and component.sequence < master.sequence:
            continue
        current = merged.get(component.recurrence_id)
        if current is not None and not _newer(component, current):
            continue
        merged[component.recurrence_id] = component
    return merged


def merge_invitation(stored: bytes | None, status: str | None, message: ItipMessage, *,
                     sequence: int | None = None, row_id: int | None = None) -> MergeResult | None:
    """The series after ``message``, or None when the message changes nothing.

    ``stored``, ``status`` and ``sequence`` are the row's ``calendar``,
    ``status`` and ``sequence``, all None when there is no row (a None
    ``sequence`` reads as the stored series'). The RFC 5546 bookkeeping, with
    no database:

    1. A ``REQUEST`` with a master newer than the stored one replaces the
       series with the message's components, keeping each stored override
       newer than the incoming master, and confirms it. While the row is
       cancelled its ``SEQUENCE`` must also be above the row's, which a
       whole-series cancel set to its own.
    2. A ``REQUEST`` of overrides only applies each one not older than the
       stored master's ``SEQUENCE`` and newer than its stored copy.
    3. A ``CANCEL`` with a master cancels the series when its ``SEQUENCE`` is
       at least the row's; the calendar is kept and the row's sequence
       becomes the cancel's. While cancelled, no message lowers it.
    4. A ``CANCEL`` of overrides only is rule 2 with every override cancelled
       (the parser marked them); the status is not changed.

    Does not check `MAX_OVERRIDES_PER_SERIES` or `MAX_SERIES_BYTES`; the
    writer does, with `within_bounds`. ``row_id`` only names the row in the
    warning for a stored calendar that no longer parses.
    """
    if message.method not in ("REQUEST", "CANCEL") or not message.components:
        return None
    incoming_master = next((c for c in message.components if c.recurrence_id is None), None)
    incoming_overrides = [c for c in message.components if c.recurrence_id is not None]

    master: InvitationComponent | None = None
    overrides: dict[str, InvitationComponent] = {}
    timezones: dict[str, bytes] = {}
    unreadable = False
    if stored is not None:
        try:
            master, overrides, timezones = _read_series(stored)
        except Exception:  # noqa: BLE001 - written by this function; handled per rule below
            unreadable = True
            logger.warning("Received invitation %s: the stored series does not parse", row_id)
    if unreadable and incoming_master is None:
        return None
    row_sequence = sequence if sequence is not None else _series_sequence(master, overrides)
    before = (None if stored is None or unreadable
              else (_serialize(master, overrides, timezones), status, row_sequence))

    new_status = status if status in ("confirmed", "cancelled") else "confirmed"
    new_sequence = None
    if message.method == "CANCEL" and incoming_master is not None:
        if master is None and not overrides:
            master, overrides = incoming_master, {c.recurrence_id: c for c in incoming_overrides}
            timezones = dict(message.timezones)
        elif incoming_master.sequence < row_sequence:
            return None
        new_status = "cancelled"
        new_sequence = incoming_master.sequence
    elif incoming_master is not None:
        if master is not None and not _newer(incoming_master, master):
            return None
        if status == "cancelled" and incoming_master.sequence <= row_sequence:
            return None
        kept = {key: o for key, o in overrides.items() if _newer(o, incoming_master)}
        fresh = {c.recurrence_id: c for c in incoming_overrides}
        for key, override in kept.items():
            if key not in fresh or _newer(override, fresh[key]):
                fresh[key] = override
        master, overrides = incoming_master, fresh
        timezones = {**timezones, **dict(message.timezones)}
        new_status = "confirmed"
    else:
        overrides = _apply_overrides(master, overrides, incoming_overrides)
        timezones = {**timezones, **dict(message.timezones)}

    calendar = _serialize(master, overrides, timezones)
    if new_sequence is None:
        new_sequence = _series_sequence(master, overrides)
    if new_status == "cancelled":
        # Rule 3's revival check reads the row's sequence, so nothing may lower it.
        new_sequence = max(new_sequence, row_sequence)
    if before == (calendar, new_status, new_sequence):
        return None
    return MergeResult(calendar=calendar, status=new_status, sequence=new_sequence)


def within_bounds(result: MergeResult) -> bool:
    """Whether a merged series is small enough to store."""
    if len(result.calendar) > MAX_SERIES_BYTES:
        return False
    # Our own serialization: a property name always starts a line, never a folded one.
    return result.calendar.count(b"\nRECURRENCE-ID") <= MAX_OVERRIDES_PER_SERIES


# --- invitations other people send -----------------------------------------

def _legacy_time(value: str, all_day: bool):
    """One of the three forms `_stored_time` writes, back as an iCalendar value; raises on any other."""
    if all_day or value.endswith("Z"):
        return events.ical_time(value, all_day)
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None or "T" not in value:
        raise ValueError("not a stored floating time")
    return moment


def legacy_calendar(row) -> bytes:
    """A received row's flat columns as a calendar holding one master VEVENT.

    For rows recorded before the ``calendar`` column: ``DTSTAMP`` is
    ``received_at``, no ``STATUS`` is written (the row's ``status`` says it),
    and a row with no ``dtstart`` gets a VEVENT with no times, which lists
    nothing. Raises ``ValueError`` on a time `_stored_time` never wrote.
    """
    from icalendar import Calendar, Event

    all_day = bool(row["all_day"])
    item = Event()
    item.add("uid", row["uid"])
    item.add("sequence", int(row["sequence"] or 0))
    item.add("dtstamp", events._stamp(row["received_at"]))
    if row["dtstart"]:
        item.add("dtstart", _legacy_time(row["dtstart"], all_day))
        if row["dtend"]:
            item.add("dtend", _legacy_time(row["dtend"], all_day))
    for name in ("summary", "description", "location"):
        if row[name]:
            item.add(name, row[name])
    cal = Calendar()
    cal.add("prodid", "-//Istota//istota calendar//EN")
    cal.add("version", "2.0")
    cal.add_component(item)
    return cal.to_ical()


def _stored_bytes(value) -> bytes | None:
    """The ``calendar`` column as bytes; it is written as TEXT."""
    if value is None:
        return None
    return value.encode() if isinstance(value, str) else bytes(value)


def record_invitation(conn: sqlite3.Connection, user_id: str, parsed: ItipMessage, *,
                      sender: str, message_id: str | None) -> bool:
    """Merge one ``REQUEST`` or ``CANCEL`` whose ORGANIZER is the authenticated sender.

    The row's series goes through `merge_invitation`; a result past
    `within_bounds` is not applied and the row keeps its previous series.
    Writes ``calendar``, ``status``, ``sequence``, ``message_id`` and
    ``received_at``; the six flat columns from before the series are no longer
    written. True when a row was written. The caller decides admission and
    authentication.
    """
    organizer = (sender or "").strip().lower()
    if parsed.method not in ("REQUEST", "CANCEL") or not organizer or parsed.organizer != organizer:
        return False
    existing = conn.execute(
        "SELECT id, sequence, status, calendar FROM received_invitations"
        " WHERE user_id = ? AND uid = ? AND organizer = ?",
        (user_id, parsed.uid, organizer),
    ).fetchone()
    if existing is None:
        count = conn.execute(
            "SELECT COUNT(*) FROM received_invitations WHERE user_id = ?", (user_id,),
        ).fetchone()[0]
        if count >= MAX_RECEIVED_PER_USER:
            logger.warning("User %s has %d received invitations; a new one was not kept", user_id, count)
            return False
        result = merge_invitation(None, None, parsed)
    else:
        stored = _stored_bytes(existing["calendar"])
        result = merge_invitation(stored, existing["status"], parsed,
                                  sequence=existing["sequence"], row_id=existing["id"])
    if result is None:
        return False
    if not within_bounds(result):
        logger.warning(
            "Received invitation for user %s, row %s: the merged series passes its bounds;"
            " not applied", user_id, existing["id"] if existing is not None else "new",
        )
        return False
    fields = (result.calendar.decode(), result.status, result.sequence,
              (message_id or "")[:998] or None)
    if existing is None:
        conn.execute(
            "INSERT INTO received_invitations (user_id, uid, organizer, calendar, status, sequence,"
            " message_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, parsed.uid, organizer, *fields),
        )
    else:
        conn.execute(
            "UPDATE received_invitations SET calendar = ?, status = ?, sequence = ?,"
            " message_id = ?, received_at = datetime('now') WHERE id = ?",
            (*fields, existing["id"]),
        )
    return True


def record_invitations(conn: sqlite3.Connection, user_id: str, parts, *, sender: str,
                       message_id: str | None) -> int:
    """Every invitation among ``parts`` `record_invitation` keeps; the count written.

    A part is applied once per message by the digest of its bytes, so the
    inline copy and the attached ``invite.ics`` of one mail count once, while
    two different overrides at one ``SEQUENCE`` are both applied.
    """
    written = 0
    seen: set[str] = set()
    for part in parts or ():
        if not isinstance(part, (bytes, bytearray)):
            continue
        digest = hashlib.sha256(bytes(part)).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        parsed = parse_itip(part)
        if parsed is None:
            continue
        if record_invitation(conn, user_id, parsed, sender=sender, message_id=message_id):
            written += 1
    return written


@dataclass(frozen=True)
class ReceivedInvitation:
    uid: str
    organizer: str
    calendar: bytes | None   # the stored series; None reads as no events


def invitations_for_user(conn: sqlite3.Connection, user_id: str) -> list[ReceivedInvitation]:
    """The user's confirmed received invitations, oldest row first."""
    rows = conn.execute(
        "SELECT uid, organizer, calendar FROM received_invitations"
        " WHERE user_id = ? AND status = 'confirmed' ORDER BY id",
        (user_id,),
    ).fetchall()
    return [
        ReceivedInvitation(
            uid=r["uid"], organizer=r["organizer"],
            calendar=_stored_bytes(r["calendar"]),
        )
        for r in rows
    ]
