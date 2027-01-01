"""Invitations for Istota's own calendar (`sharing/itip.py`), and what comes back.

Outbound: an event applied under `invite` delivery is mailed to the user as an
iMIP `REQUEST` (or `CANCEL`) through the send seam, `mail.send.deliver`,
whose message (`skills/email.build_message` with `calendar=`) has a
`text/calendar` part carrying the same method in its Content-Type as in its
body. A hold is refused there, not drafted.

Inbound: `_msg_to_email` keeps every calendar part of a message, bounded. A
`REPLY` for one of our UIDs is always consumed with no task, and applied only
when it authenticates (`_answer_refusal`), comes from the event owner's
address and names that address as its one ATTENDEE. A `REQUEST` or `CANCEL`
from someone else is recorded in `received_invitations` only when the mail
was admitted without a hold, authenticates, and its From is its ORGANIZER.

Stage 1 captured no provider replies, so the REPLY fixtures are built from
RFC 6047 section 2.4 and RFC 5546 section 3.2.3. Every address is on
example.org or example.com.
"""

from __future__ import annotations

import email as email_lib
import email.policy
from datetime import datetime, timezone
from email.message import EmailMessage
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from istota import db
from istota.config import Config, EmailConfig, SiteConfig, UserConfig
from istota.mail.send import OutboundMail
from istota.skills.email import Email, EmailEnvelope, build_message

icalendar = pytest.importorskip("icalendar")

from istota.sharing import events, ics, itip  # noqa: E402

BOT = "istota@example.org"
OWNER = "carol"
OWNER_ADDR = "carol@example.org"
CORRESPONDENT = "dana@example.com"
STRANGER = "mallory@example.com"
AUTHSERV = "mx.example.org"
UID = "7d3f0c52-1c1e-4a57-8f6b-2f1f6c1d9a10@istota.example.org"
OTHER_UID = "b5f4a1d0-0000-4000-8000-000000000001@elsewhere.example.com"


def _pass(domain):
    return (f"{AUTHSERV}; dmarc=pass header.from={domain}",)


def _fail(domain):
    return (f"{AUTHSERV}; dmarc=fail header.from={domain}",)


@pytest.fixture
def config(db_path, tmp_path):
    config = Config()
    config.db_path = db_path
    config.temp_dir = tmp_path / "temp"
    config.temp_dir.mkdir(exist_ok=True)
    config.skills_dir = tmp_path / "skills"
    config.skills_dir.mkdir(exist_ok=True)
    config.bot_name = "Zorg"
    config.site = SiteConfig(hostname="istota.example.org")
    config.email = EmailConfig(
        enabled=True, imap_host="imap.example.org", imap_port=993,
        imap_user="istota", imap_password="pw",  # private-data-ok
        smtp_host="smtp.example.org", smtp_port=587, bot_email=BOT,
        authserv_id=AUTHSERV,
    )
    config.users = {
        OWNER: UserConfig(email_addresses=[OWNER_ADDR],
                          trusted_email_senders=["*@example.com"]),
    }
    return config


def _seed_event(config, *, uid=UID, user=OWNER):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, "block thursday", user, source_type="cli")
        task = db.get_task(conn, task_id)
        events.apply_ops(conn, config, task, [events.upsert_op(uid, create=True, fields={
            "summary": "Tax review", "dtstart": "2026-10-29T13:00:00Z",
            "dtend": "2026-10-29T15:00:00Z", "all_day": False})])
        conn.commit()


def _event(config, uid=UID, user=OWNER):
    with db.get_db(config.db_path) as conn:
        return events.get_event(conn, user, uid)


# --- RFC-built fixtures ----------------------------------------------------

def _reply_ics(*, uid=UID, attendee=OWNER_ADDR, partstat="ACCEPTED", sequence=0,
               attendees=None) -> bytes:
    """A REPLY as RFC 5546 section 3.2.3 shapes it: one ATTENDEE with PARTSTAT."""
    lines = [
        "BEGIN:VCALENDAR", "PRODID:-//Example Corp.//Calendar Client//EN", "VERSION:2.0",
        "METHOD:REPLY", "BEGIN:VEVENT", f"UID:{uid}", f"SEQUENCE:{sequence}",
        "DTSTAMP:20261026T090000Z", "DTSTART:20261029T130000Z", "DTEND:20261029T150000Z",
        "SUMMARY:Tax review", f"ORGANIZER;CN=Zorg:mailto:{BOT}",
    ]
    for address in attendees if attendees is not None else [attendee]:
        lines.append(f"ATTENDEE;PARTSTAT={partstat};CN=Someone:mailto:{address}")
    lines += ["END:VEVENT", "END:VCALENDAR", ""]
    return "\r\n".join(lines).encode()


def _request_ics(*, method="REQUEST", uid=OTHER_UID, organizer=CORRESPONDENT, sequence=0,
                 summary="Quarterly planning", start="20261103T100000Z",
                 end="20261103T110000Z") -> bytes:
    lines = [
        "BEGIN:VCALENDAR", "PRODID:-//Example Corp.//Calendar Server//EN", "VERSION:2.0",
        f"METHOD:{method}", "BEGIN:VEVENT", f"UID:{uid}", f"SEQUENCE:{sequence}",
        "DTSTAMP:20261026T090000Z", f"DTSTART:{start}", f"DTEND:{end}",
        f"SUMMARY:{summary}", "LOCATION:Room 2", f"ORGANIZER;CN=Dana:mailto:{organizer}",
        f"ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{OWNER_ADDR}",
    ]
    if method == "CANCEL":
        lines.append("STATUS:CANCELLED")
    lines += ["END:VEVENT", "END:VCALENDAR", ""]
    return "\r\n".join(lines).encode()


def _calendar_only(ics: bytes) -> bytes:
    """`text/calendar; method=REPLY` alone, as RFC 6047 section 2.4 allows."""
    msg = EmailMessage()
    msg["From"] = OWNER_ADDR
    msg["To"] = BOT
    msg["Subject"] = "Accepted: Tax review"
    msg.set_content(ics.decode(), subtype="calendar", params={"method": "REPLY"})
    return msg.as_bytes()


def _alternative(ics: bytes) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = OWNER_ADDR
    msg["To"] = BOT
    msg["Subject"] = "Accepted: Tax review"
    msg.set_content("Carol has accepted.")
    msg.add_alternative("<p>Carol has accepted.</p>", subtype="html")
    msg.add_alternative(ics.decode(), subtype="calendar", params={"method": "REPLY"})
    return msg


def _mixed(ics: bytes, attachment_type: str) -> bytes:
    """The alternative above inside `multipart/mixed`, plus an `invite.ics` attachment."""
    outer = EmailMessage()
    outer["From"] = OWNER_ADDR
    outer["To"] = BOT
    outer["Subject"] = "Accepted: Tax review"
    outer.make_mixed()
    inner = _alternative(ics)
    for header in ("From", "To", "Subject"):
        del inner[header]
    outer.attach(inner)
    maintype, subtype = attachment_type.split("/")
    outer.add_attachment(ics, maintype=maintype, subtype=subtype, filename="invite.ics")
    return outer.as_bytes()


def _mail_message(raw: bytes):
    from imap_tools import MailMessage

    return MailMessage.from_bytes(raw)


# --- outbound --------------------------------------------------------------

def _sent_messages():
    sent = []

    def _capture(msg, config, recipients=None, sent_folder=None, envelope_from=None):
        sent.append(msg)
        return "none"

    return sent, patch("istota.skills.email._send_smtp", side_effect=_capture)


def _calendar_part(msg):
    parts = [p for p in msg.walk() if p.get_content_type() == "text/calendar"]
    assert len(parts) == 1
    return parts[0]


def _body_method(part) -> str:
    cal = icalendar.Calendar.from_ical(part.get_content())
    return str(cal["METHOD"])


def _built(mail: OutboundMail) -> EmailMessage:
    msg, _ = build_message(mail, from_addr=BOT, domain="example.com")
    return msg


class TestTheOutboundMessage:
    @pytest.mark.parametrize("method", ["REQUEST", "CANCEL"])
    def test_the_content_type_method_is_the_body_method(self, config, method):
        _seed_event(config)
        event = _event(config)
        build = itip.build_request if method == "REQUEST" else itip.build_cancel
        ics = build(event, organizer=BOT, attendee=OWNER_ADDR, organizer_name="Zorg")
        msg = _built(OutboundMail(to=(OWNER_ADDR,), subject="x", body="summary",
                                  calendar=(method, ics)))
        assert msg.get_content_type() == "multipart/alternative"
        part = msg.get_payload()[-1]
        assert part.get_content_type() == "text/calendar"
        assert part.get_param("method") == method
        assert part.get_param("charset").lower() == "utf-8"
        assert _body_method(part) == method
        assert msg.get_payload()[0].get_content_type() == "text/plain"

    def test_the_calendar_part_follows_an_html_part(self, config):
        _seed_event(config)
        ics = itip.build_request(_event(config), organizer=BOT, attendee=OWNER_ADDR)
        msg = _built(OutboundMail(to=(OWNER_ADDR,), subject="x", body="text",
                                  html_body="<p>html</p>", calendar=("REQUEST", ics)))
        types = [p.get_content_type() for p in msg.get_payload()]
        assert types == ["text/plain", "text/html", "text/calendar"]

    def test_a_malformed_method_is_refused(self):
        with pytest.raises(ValueError):
            _built(OutboundMail(to=(OWNER_ADDR,), subject="x", body="y",
                                calendar=("REQUEST\r\nX-Evil: 1", b"BEGIN:VCALENDAR")))

    def test_a_request_names_the_organizer_and_one_attendee(self, config):
        _seed_event(config)
        cal = icalendar.Calendar.from_ical(itip.build_request(
            _event(config), organizer=BOT, attendee=OWNER_ADDR, organizer_name="Zorg"))
        assert str(cal["METHOD"]) == "REQUEST"
        (vevent,) = cal.walk("VEVENT")
        assert str(vevent["UID"]) == UID and int(vevent["SEQUENCE"]) == 0
        assert "DTSTAMP" in vevent
        assert str(vevent["ORGANIZER"]).lower() == f"mailto:{BOT}"
        attendee = vevent["ATTENDEE"]
        assert not isinstance(attendee, list)
        assert str(attendee).lower() == f"mailto:{OWNER_ADDR}"
        assert attendee.params["PARTSTAT"] == "NEEDS-ACTION" and attendee.params["RSVP"] == "TRUE"
        raw = itip.build_request(_event(config), organizer=BOT, attendee=OWNER_ADDR).decode()
        assert "DTSTART:20261029T130000Z" in raw and "VTIMEZONE" not in raw

    def test_a_cancel_is_cancelled(self, config):
        _seed_event(config)
        raw = itip.build_cancel(_event(config), organizer=BOT, attendee=OWNER_ADDR).decode()
        assert "METHOD:CANCEL" in raw and "STATUS:CANCELLED" in raw


# --- sending on apply ------------------------------------------------------

def _apply_file(config, ops, *, user=OWNER):
    import json

    from istota.scheduler_deferred import _process_deferred_istota_events

    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, db.create_task(conn, "calendar", user, source_type="cli"))
        conn.commit()
    user_dir = config.temp_dir / "deferred"
    user_dir.mkdir(exist_ok=True)
    (user_dir / f"task_{task.id}_istota_events.json").write_text(json.dumps(ops), encoding="utf-8")
    return _process_deferred_istota_events(config, task, user_dir)


def _create_op(uid=UID):
    return events.upsert_op(uid, create=True, fields={
        "summary": "Tax review", "dtstart": "2026-10-29T13:00:00Z",
        "dtend": "2026-10-29T15:00:00Z", "all_day": False})


def _alerts(config, user=OWNER):
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT dedup_key, title, body FROM notifications WHERE user_id = ? AND source = 'task_alert'",
            (user,),
        ).fetchall()


class TestTheSendOnApply:
    def test_a_create_mails_a_request_and_records_sent(self, config):
        sent, smtp = _sent_messages()
        with smtp, patch("istota.notifications.store.deliver_pending"):
            assert _apply_file(config, [_create_op()]) == 1
        (msg,) = sent
        assert msg["To"] == OWNER_ADDR and BOT in msg["From"]
        assert _body_method(_calendar_part(msg)) == "REQUEST"
        assert _event(config).invite_status == "sent"

    def test_an_update_resends_with_a_higher_sequence_and_a_cancel_cancels(self, config):
        sent, smtp = _sent_messages()
        with smtp:
            _apply_file(config, [_create_op()])
            _apply_file(config, [events.upsert_op(UID, create=False, fields={"summary": "Moved"})])
            _apply_file(config, [events.cancel_op(UID)])
        sequences = []
        methods = []
        for msg in sent:
            cal = icalendar.Calendar.from_ical(_calendar_part(msg).get_content())
            methods.append(str(cal["METHOD"]))
            sequences.append(int(cal.walk("VEVENT")[0]["SEQUENCE"]))
        assert methods == ["REQUEST", "REQUEST", "CANCEL"]
        assert sequences == [0, 1, 2]

    def test_a_failed_send_records_send_failed_and_alerts_with_fixed_text(self, config):
        with patch("istota.skills.email._send_smtp", side_effect=OSError("smtp down: secret")), \
                patch("istota.notifications.delivery.send_notification", return_value=True) as push:
            _apply_file(config, [_create_op()])
        assert _event(config).invite_status == "send_failed"
        ((key, title, body),) = _alerts(config)
        assert key == "istota-calendar:send-failed"
        assert "Tax review" not in title + body and "secret" not in title + body
        assert push.called
        assert all("Tax review" not in str(call) for call in push.call_args_list)

    def test_a_held_invitation_is_not_sent_and_leaves_no_draft(self, config):
        """The seam's ``on_hold="refuse"``: a hold is a failed send, not a draft."""
        config.users[OWNER] = UserConfig(email_addresses=["not an address"])
        sent, smtp = _sent_messages()
        with smtp, patch("istota.notifications.delivery.send_notification", return_value=True):
            _apply_file(config, [_create_op()])
        assert sent == []
        assert _event(config).invite_status == "send_failed"
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM outbound_drafts").fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE source = 'outbound_draft'",
            ).fetchone()[0] == 0

    def test_no_address_stores_the_event_and_alerts_once(self, config):
        config.users[OWNER] = UserConfig(email_addresses=[])
        sent, smtp = _sent_messages()
        with smtp, patch("istota.notifications.delivery.send_notification",
                         return_value=True) as push:
            _apply_file(config, [_create_op()])
            _apply_file(config, [_create_op("second-1@istota.example.org")])
        assert sent == []
        assert _event(config).invite_status == "no_address"
        assert _event(config, "second-1@istota.example.org").invite_status == "no_address"
        assert [row[0] for row in _alerts(config)] == ["istota-calendar:no-address"]
        assert push.call_count == 1

    def test_feed_delivery_sends_nothing(self, config):
        from istota import user_profiles

        user_profiles.ensure_profile(config.db_path, OWNER)
        user_profiles.update_profile(config.db_path, OWNER, calendar_delivery="feed")
        sent, smtp = _sent_messages()
        with smtp:
            _apply_file(config, [_create_op()])
        assert sent == [] and _event(config).invite_status == "feed"

    def test_after_switching_to_the_feed_an_invited_event_still_gets_its_mail(self, config):
        from istota import user_profiles

        sent, smtp = _sent_messages()
        with smtp:
            _apply_file(config, [_create_op()])
            user_profiles.ensure_profile(config.db_path, OWNER)
            user_profiles.update_profile(config.db_path, OWNER, calendar_delivery="feed")
            _apply_file(config, [_create_op("after-1@istota.example.org")])
            _apply_file(config, [events.upsert_op(UID, create=False, fields={"summary": "Moved"})])
            _apply_file(config, [events.cancel_op(UID)])
        methods = [_body_method(_calendar_part(msg)) for msg in sent]
        assert methods == ["REQUEST", "REQUEST", "CANCEL"]
        assert _event(config).invite_status == "sent"
        assert _event(config, "after-1@istota.example.org").invite_status == "feed"

    @pytest.mark.parametrize("read_fails", [True, False])
    def test_a_failed_reach_read_refuses_an_invitation_to_the_bots_address(
        self, config, monkeypatch, read_fails,
    ):
        """`task_mail_limits` answers limited when the grant read raises.

        The apply's own calendar check is held open, so the failure reaches only
        the mail decision; the control sends the same invitation.
        """
        import sqlite3

        from istota.rooms import scopes

        config.users[OWNER] = UserConfig(email_addresses=[BOT])
        monkeypatch.setattr(scopes, "withheld_for_task", lambda *a, **k: frozenset())
        if read_fails:
            def fails(conn, task):
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(scopes, "_egress_for", fails)
        sent, smtp = _sent_messages()
        with smtp, patch("istota.notifications.store.deliver_pending"):
            _apply_file(config, [_create_op()])
        if read_fails:
            assert sent == []
            assert _event(config).invite_status == "send_failed"
        else:
            assert len(sent) == 1
            assert _event(config).invite_status == "sent"

    def test_create_then_cancel_in_one_task_sends_nothing(self, config):
        sent, smtp = _sent_messages()
        with smtp:
            _apply_file(config, [_create_op(), events.cancel_op(UID)])
        assert sent == []


# --- calendar parts and parsing --------------------------------------------

class TestCalendarParts:
    def test_an_inline_part_is_kept(self):
        from istota.skills.email import _msg_to_email

        email = _msg_to_email(_mail_message(_alternative(_reply_ics()).as_bytes()))
        assert len(email.calendar_parts) == 1
        assert b"METHOD:REPLY" in email.calendar_parts[0]

    @pytest.mark.parametrize("kind", ["application/ics", "text/calendar"])
    def test_an_attached_invite_ics_is_kept_beside_the_inline_part(self, kind):
        from istota.skills.email import _msg_to_email

        email = _msg_to_email(_mail_message(_mixed(_reply_ics(), kind)))
        assert len(email.calendar_parts) == 2
        assert all(b"METHOD:REPLY" in part for part in email.calendar_parts)

    def test_count_and_size_are_bounded(self):
        from istota.skills.email import _msg_to_email

        outer = EmailMessage()
        outer["From"] = OWNER_ADDR
        outer["Subject"] = "many"
        outer.set_content("see attached")
        big = b"BEGIN:VCALENDAR\r\nX-PAD:" + b"x" * (itip.MAX_PART_BYTES + 1) + b"\r\nEND:VCALENDAR\r\n"
        outer.add_attachment(big, maintype="text", subtype="calendar", filename="big.ics")
        for n in range(6):
            outer.add_attachment(_reply_ics(sequence=n), maintype="text", subtype="calendar",
                                 filename=f"invite{n}.ics")
        email = _msg_to_email(_mail_message(outer.as_bytes()))
        assert len(email.calendar_parts) == itip.MAX_PARTS == 4
        assert all(len(part) <= itip.MAX_PART_BYTES for part in email.calendar_parts)
        assert [itip.parse_itip(p).sequence for p in email.calendar_parts] == [0, 1, 2, 3]

    def test_a_message_without_calendar_parts_has_none(self):
        from istota.skills.email import _msg_to_email

        msg = EmailMessage()
        msg["From"] = OWNER_ADDR
        msg.set_content("plain")
        assert _msg_to_email(_mail_message(msg.as_bytes())).calendar_parts == ()


class TestParseItip:
    @pytest.mark.parametrize("shape", ["alone", "alternative", "mixed_application", "mixed_text"])
    def test_every_reply_shape_parses(self, shape):
        from istota.skills.email import _msg_to_email

        ics = _reply_ics()
        raw = {
            "alone": lambda: _calendar_only(ics),
            "alternative": lambda: _alternative(ics).as_bytes(),
            "mixed_application": lambda: _mixed(ics, "application/ics"),
            "mixed_text": lambda: _mixed(ics, "text/calendar"),
        }[shape]()
        parts = _msg_to_email(_mail_message(raw)).calendar_parts
        assert parts
        for part in parts:
            parsed = itip.parse_itip(part)
            assert parsed.method == "REPLY" and parsed.uid == UID and parsed.sequence == 0
            assert parsed.organizer == BOT
            assert parsed.attendees == ((OWNER_ADDR, "ACCEPTED"),)

    def test_a_request_carries_its_fields_in_utc(self):
        parsed = itip.parse_itip(_request_ics(start="20261103T100000", end="20261103T110000"))
        assert parsed.method == "REQUEST" and parsed.organizer == CORRESPONDENT
        assert parsed.summary == "Quarterly planning" and parsed.location == "Room 2"
        utc = itip.parse_itip(_request_ics())
        assert (utc.dtstart, utc.dtend, utc.all_day) == ("2026-11-03T10:00:00Z", "2026-11-03T11:00:00Z", False)

    @pytest.mark.parametrize("raw", [b"", b"not a calendar", b"BEGIN:VCARD\r\nEND:VCARD\r\n",
                                     b"BEGIN:VCALENDAR\r\nMETHOD:REPLY\r\nEND:VCALENDAR\r\n"])
    def test_garbage_is_none(self, raw):
        assert itip.parse_itip(raw) is None

    def test_a_reply_parses_to_its_scalar_fields_and_no_components(self):
        assert itip.parse_itip(_reply_ics()) == itip.ItipMessage(
            method="REPLY", uid=UID, sequence=0, organizer=BOT,
            attendees=((OWNER_ADDR, "ACCEPTED"),), summary="Tax review",
            dtstart="2026-10-29T13:00:00Z", dtend="2026-10-29T15:00:00Z",
        )

    def test_a_series_yields_every_component_as_an_allowlisted_copy(self):
        parsed = itip.parse_itip(_series_ics())
        assert parsed.method == "REQUEST" and parsed.uid == OTHER_UID
        assert parsed.dtstart == "2026-11-02T14:00:00Z"
        keys = [c.recurrence_id for c in parsed.components]
        assert keys == [None, "2026-11-09T14:00:00Z", "2026-11-16T15:00:00Z"]
        master = parsed.components[0]
        assert (master.sequence, master.dtstamp, master.cancelled, master.this_and_future) == (
            2, "2026-10-26T09:00:00Z", False, False)
        text = master.ical.decode()
        assert "RRULE:FREQ=WEEKLY" in text and "RDATE" in text and "EXDATE" in text
        assert "DTSTART;TZID=America/New_York:20261102T090000" in text
        for component in parsed.components:
            ics = component.ical.decode()
            assert ics.startswith("BEGIN:VEVENT")
            for absent in ("ATTENDEE", "ORGANIZER", "VALARM", "X-SECRET", "CONTACT"):
                assert absent not in ics
            assert f"UID:{OTHER_UID}" in ics

    def test_another_uid_or_organizer_is_dropped_and_a_missing_organizer_kept(self):
        parsed = itip.parse_itip(_series_ics(overrides=[
            {"rid": "RECURRENCE-ID:20261109T140000Z", "uid": "someone-else@example.com"},
            {"rid": "RECURRENCE-ID:20261116T140000Z", "organizer": STRANGER},
            {"rid": "RECURRENCE-ID:20261123T140000Z", "organizer": None},
        ]))
        assert [c.recurrence_id for c in parsed.components] == [None, "2026-11-23T14:00:00Z"]

    def test_this_and_future_is_read(self):
        parsed = itip.parse_itip(_series_ics(overrides=[
            {"rid": "RECURRENCE-ID;RANGE=THISANDFUTURE;TZID=America/New_York:20261116T090000"},
        ]))
        (override,) = [c for c in parsed.components if c.recurrence_id]
        assert override.this_and_future and override.recurrence_id == "2026-11-16T14:00:00Z"
        assert "RANGE=THISANDFUTURE" in override.ical.decode()

    def test_one_occurrence_spelled_two_ways_keeps_the_later(self):
        parsed = itip.parse_itip(_series_ics(overrides=[
            {"rid": "RECURRENCE-ID;TZID=America/New_York:20261109T090000", "summary": "first"},
            {"rid": "RECURRENCE-ID:20261109T140000Z", "summary": "second"},
        ]))
        (override,) = [c for c in parsed.components if c.recurrence_id]
        assert "SUMMARY:second" in override.ical.decode()

    def test_every_component_of_a_cancel_is_cancelled(self):
        parsed = itip.parse_itip(_series_ics(method="CANCEL", master=False, overrides=[
            {"rid": "RECURRENCE-ID;TZID=America/New_York:20261109T090000"},
        ]))
        assert parsed.method == "CANCEL"
        (override,) = parsed.components
        assert override.cancelled and override.recurrence_id == "2026-11-09T14:00:00Z"
        assert "STATUS:CANCELLED" in override.ical.decode()
        request = itip.parse_itip(_series_ics())
        assert not any(c.cancelled for c in request.components)

    def test_only_named_timezones_are_kept(self):
        parsed = itip.parse_itip(_series_ics(extra_zones=("Europe/Paris",)))
        assert [tzid for tzid, _ in parsed.timezones] == ["America/New_York"]
        assert parsed.timezones[0][1].startswith(b"BEGIN:VTIMEZONE")
        exdate_only = itip.parse_itip(_series_ics(
            tzid_start=False, extra_zones=("Europe/Paris",), overrides=(),
            exdate="EXDATE;TZID=Europe/Paris:20261109T150000"))
        assert [tzid for tzid, _ in exdate_only.timezones] == ["Europe/Paris"]

    def test_component_text_is_bounded(self):
        parsed = itip.parse_itip(_series_ics(summary="x" * 5000 + "\x07"))
        vevent = icalendar.Event.from_ical(parsed.components[0].ical)
        assert len(str(vevent["SUMMARY"])) == events.SUMMARY_MAX_CHARS
        assert set(str(vevent["SUMMARY"])) == {"x"}


_NEW_YORK = [
    "BEGIN:VTIMEZONE", "TZID:America/New_York",
    "BEGIN:DAYLIGHT", "DTSTART:20070311T020000", "TZOFFSETFROM:-0500", "TZOFFSETTO:-0400",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU", "TZNAME:EDT", "END:DAYLIGHT",
    "BEGIN:STANDARD", "DTSTART:20071104T020000", "TZOFFSETFROM:-0400", "TZOFFSETTO:-0500",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "TZNAME:EST", "END:STANDARD",
    "END:VTIMEZONE",
]


def _zone(tzid: str) -> list[str]:
    if tzid == "America/New_York":
        return list(_NEW_YORK)
    return [
        "BEGIN:VTIMEZONE", f"TZID:{tzid}",
        "BEGIN:STANDARD", "DTSTART:19701025T030000", "TZOFFSETFROM:+0200", "TZOFFSETTO:+0100",
        "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU", "END:STANDARD",
        "END:VTIMEZONE",
    ]


_DEFAULT_OVERRIDES = (
    {"rid": "RECURRENCE-ID;TZID=America/New_York:20261109T090000"},
    {"rid": "RECURRENCE-ID:20261116T150000Z", "organizer": None},
)


def _series_ics(*, method="REQUEST", master=True, overrides=_DEFAULT_OVERRIDES,
                summary="Standup", tzid_start=True, extra_zones=(),
                exdate="EXDATE;TZID=America/New_York:20261123T090000") -> bytes:
    """A weekly series as RFC 5546 section 4.4 shapes one: master, overrides, its zone."""
    lines = ["BEGIN:VCALENDAR", "PRODID:-//Example Corp.//Calendar Server//EN", "VERSION:2.0",
             f"METHOD:{method}"]
    lines += _zone("America/New_York")
    for tzid in extra_zones:
        lines += _zone(tzid)
    if master:
        start = ("DTSTART;TZID=America/New_York:20261102T090000" if tzid_start
                 else "DTSTART:20261102T140000Z")
        end = ("DTEND;TZID=America/New_York:20261102T093000" if tzid_start
               else "DTEND:20261102T143000Z")
        lines += [
            "BEGIN:VEVENT", f"UID:{OTHER_UID}", "SEQUENCE:2", "DTSTAMP:20261026T090000Z",
            start, end, "RRULE:FREQ=WEEKLY;BYDAY=MO", "RDATE:20261205T150000Z", exdate,
            f"SUMMARY:{summary}", "LOCATION:Room 2", "STATUS:CONFIRMED",
            f"ORGANIZER;CN=Dana:mailto:{CORRESPONDENT}",
            f"ATTENDEE;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{OWNER_ADDR}",
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:erin@example.com",
            "CONTACT:Dana, +1-555-0100", "X-SECRET:internal",
            "BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT15M", "DESCRIPTION:Reminder",
            "END:VALARM",
            "END:VEVENT",
        ]
    for override in overrides:
        organizer = override.get("organizer", CORRESPONDENT)
        lines += ["BEGIN:VEVENT", f"UID:{override.get('uid', OTHER_UID)}", "SEQUENCE:2",
                  "DTSTAMP:20261027T090000Z", override["rid"],
                  "DTSTART:20261110T150000Z", "DTEND:20261110T153000Z",
                  f"SUMMARY:{override.get('summary', 'Standup (moved)')}"]
        if organizer:
            lines.append(f"ORGANIZER:mailto:{organizer}")
        lines += [f"ATTENDEE:mailto:{OWNER_ADDR}", "END:VEVENT"]
    lines += ["END:VCALENDAR", ""]
    return "\r\n".join(lines).encode()


# --- merging a message into the stored series ------------------------------

_NY = ZoneInfo("America/New_York")
_WINDOW = (datetime(2026, 11, 1, tzinfo=timezone.utc), datetime(2026, 12, 15, tzinfo=timezone.utc))
_MONDAYS = [datetime(2026, 11, d, 9) for d in (2, 9, 16, 23, 30)] + [datetime(2026, 12, 7, 9)]


def _master(*, sequence=0, stamp="20261026T090000Z", time="090000", extra=()) -> list[str]:
    """A weekly Monday standup in New York, six weeks from 2026-11-02."""
    lines = ["BEGIN:VEVENT", f"UID:{OTHER_UID}", f"SEQUENCE:{sequence}"]
    if stamp:
        lines.append(f"DTSTAMP:{stamp}")
    return lines + [
        f"DTSTART;TZID=America/New_York:20261102T{time}",
        f"DTEND;TZID=America/New_York:20261102T{time[:2]}3000",
        "RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=6", "SUMMARY:Standup",
        f"ORGANIZER:mailto:{CORRESPONDENT}", *extra, "END:VEVENT",
    ]


def _override(day: str, *, sequence=0, stamp="20261027T090000Z", start=None, summary="Moved",
              rid=None, this_and_future=False) -> list[str]:
    """One occurrence of `_master`, by its original New York date, moved to ``start``."""
    if rid is None:
        rng = ";RANGE=THISANDFUTURE" if this_and_future else ""
        rid = f"RECURRENCE-ID{rng};TZID=America/New_York:{day}T090000"
    start = start or f"{day}T090000"
    return ["BEGIN:VEVENT", f"UID:{OTHER_UID}", f"SEQUENCE:{sequence}", f"DTSTAMP:{stamp}", rid,
            f"DTSTART;TZID=America/New_York:{start}", "DURATION:PT30M",
            f"SUMMARY:{summary}", "END:VEVENT"]


def _message(method: str, *vevents: list[str], zones=("America/New_York",)) -> itip.ItipMessage:
    lines = ["BEGIN:VCALENDAR", "PRODID:-//Example Corp.//Calendar Server//EN", "VERSION:2.0",
             f"METHOD:{method}"]
    for tzid in zones:
        lines += _zone(tzid)
    for vevent in vevents:
        lines += vevent
    parsed = itip.parse_itip("\r\n".join(lines + ["END:VCALENDAR", ""]).encode())
    assert parsed is not None and parsed.components
    return parsed


def _fold_row(*messages, stored=None, status=None, sequence=None):
    """``messages`` merged in turn, as the writer would store each result: calendar, status, sequence."""
    for message in messages:
        result = itip.merge_invitation(stored, status, message, sequence=sequence)
        if result is not None:
            stored, status, sequence = result.calendar, result.status, result.sequence
    return stored, status, sequence


def _fold(*messages, stored=None, status=None, sequence=None):
    return _fold_row(*messages, stored=stored, status=status, sequence=sequence)[:2]


def _listed(calendar: bytes) -> list[tuple[datetime, str]]:
    found, cut = ics.expand(calendar, *_WINDOW, display_zone=_NY)
    assert not cut
    return [(event.start, event.summary) for event in found]


def _starts(calendar: bytes) -> list[datetime]:
    return [start for start, _ in _listed(calendar)]


class TestMergeInvitation:
    """`merge_invitation`: RFC 5546's bookkeeping over the stored calendar, no database."""

    def test_rule_1_a_first_request_stores_the_series_and_its_zone(self):
        result = itip.merge_invitation(None, None, _message("REQUEST", _master()))
        assert (result.status, result.sequence) == ("confirmed", 0)
        assert result.calendar.startswith(b"BEGIN:VCALENDAR")
        assert b"TZID:America/New_York" in result.calendar
        assert b"ORGANIZER" not in result.calendar
        assert _starts(result.calendar) == _MONDAYS

    @pytest.mark.parametrize("line", ["EXDATE:junk", "RDATE:junk", "DTSTAMP:junk", "SEQUENCE:junk"])
    def test_a_property_that_does_not_parse_is_not_stored(self, line):
        result = itip.merge_invitation(None, None, _message("REQUEST", _master(extra=[line])))
        assert _starts(result.calendar) == _MONDAYS
        assert b"junk" not in result.calendar
        moved = itip.merge_invitation(
            result.calendar.replace(b"SUMMARY:Standup", f"{line}\r\nSUMMARY:Standup".encode()),
            "confirmed", _message("REQUEST", _override("20261116", start="20261117T100000")))
        assert datetime(2026, 11, 17, 10) in _starts(moved.calendar)
        assert b"junk" not in moved.calendar

    def test_rule_1_a_replay_or_an_older_master_changes_nothing(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=1)))
        assert itip.merge_invitation(stored, status, _message("REQUEST", _master(sequence=1))) is None
        assert itip.merge_invitation(stored, status, _message("REQUEST", _master(sequence=0))) is None
        older_stamp = _message("REQUEST", _master(sequence=1, stamp="20261020T090000Z"))
        assert itip.merge_invitation(stored, status, older_stamp) is None

    def test_rule_1_a_newer_master_replaces_the_series_and_drops_older_overrides(self):
        stored, _ = _fold(
            _message("REQUEST", _master(sequence=0)),
            _message("CANCEL", _override("20261109", sequence=0)),
            _message("REQUEST", _override("20261116", sequence=0, start="20261117T100000")),
        )
        assert datetime(2026, 11, 9, 9) not in _starts(stored)

        update = _message("REQUEST", _master(sequence=2, time="083000",
                                             extra=["EXDATE;TZID=America/New_York:20261109T083000"]))
        result = itip.merge_invitation(stored, "confirmed", update)
        assert (result.status, result.sequence) == ("confirmed", 2)
        assert b"RECURRENCE-ID" not in result.calendar
        assert _starts(result.calendar) == [
            d.replace(minute=30, hour=8) for d in _MONDAYS if d.day != 9]

    def test_rule_1_a_stored_override_newer_than_the_incoming_master_survives(self):
        cancel = _message("CANCEL", _override("20261109", sequence=1, stamp="20261028T090000Z"))
        later_request = _message("REQUEST", _master(sequence=1, stamp="20261029T090000Z"))
        earlier_request = _message("REQUEST", _master(sequence=1, stamp="20261027T090000Z"))

        out_of_order, _ = _fold(cancel, earlier_request)
        assert _starts(out_of_order) == [d for d in _MONDAYS if d.day != 9]

        superseded, _ = _fold(cancel, later_request)
        assert _starts(superseded) == _MONDAYS
        assert b"RECURRENCE-ID" not in superseded

    def test_rule_1_a_newer_request_revives_a_cancelled_series(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=0)),
                               _message("CANCEL", _master(sequence=0)))
        assert status == "cancelled"
        result = itip.merge_invitation(stored, status, _message("REQUEST", _master(sequence=1)))
        assert (result.status, result.sequence) == ("confirmed", 1)

    def test_rule_1_a_request_not_above_the_cancels_sequence_does_not_revive(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=0)))
        cancel = itip.merge_invitation(stored, status, _message("CANCEL", _master(sequence=1)),
                                       sequence=0)
        assert (cancel.status, cancel.sequence) == ("cancelled", 1)
        stale = _message("REQUEST", _master(sequence=1, stamp="20261027T090000Z"))
        assert itip.merge_invitation(cancel.calendar, cancel.status, stale,
                                     sequence=cancel.sequence) is None
        revived = itip.merge_invitation(cancel.calendar, cancel.status,
                                        _message("REQUEST", _master(sequence=2)),
                                        sequence=cancel.sequence)
        assert (revived.status, revived.sequence) == ("confirmed", 2)
        assert _starts(revived.calendar) == _MONDAYS

    def test_rule_2_an_override_moves_one_occurrence_and_keeps_the_master(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=0)))
        moved = _message("REQUEST", _override("20261116", sequence=1, start="20261117T100000"))
        result = itip.merge_invitation(stored, status, moved)
        assert (result.status, result.sequence) == ("confirmed", 0)
        listed = _listed(result.calendar)
        assert (datetime(2026, 11, 17, 10), "Moved") in listed
        assert datetime(2026, 11, 16, 9) not in [start for start, _ in listed]
        assert len(listed) == len(_MONDAYS)

    def test_rule_2_a_stale_or_older_override_is_ignored(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=2)))
        stale = _message("REQUEST", _override("20261116", sequence=1))
        assert itip.merge_invitation(stored, status, stale) is None

        stored, status = _fold(_message("REQUEST", _override("20261116", sequence=2, summary="new",
                                                             stamp="20261028T090000Z")),
                               stored=stored, status=status)
        older = _message("REQUEST", _override("20261116", sequence=2, summary="old",
                                              stamp="20261027T090000Z"))
        assert itip.merge_invitation(stored, status, older) is None
        newer = _message("REQUEST", _override("20261116", sequence=2, summary="newest",
                                              stamp="20261029T090000Z"))
        result = itip.merge_invitation(stored, status, newer)
        assert result.calendar.count(b"RECURRENCE-ID") == 1
        assert (datetime(2026, 11, 16, 9), "newest") in _listed(result.calendar)

    def test_rule_2_an_invitation_to_one_instance_lists_that_instance(self):
        result = itip.merge_invitation(None, None, _message("REQUEST", _override("20261116")))
        assert (result.status, result.sequence) == ("confirmed", 0)
        assert _listed(result.calendar) == [(datetime(2026, 11, 16, 9), "Moved")]

    def test_rule_2_an_override_does_not_revive_a_cancelled_series(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=0)),
                               _message("CANCEL", _master(sequence=0)))
        result = itip.merge_invitation(stored, status, _message("REQUEST", _override("20261116")))
        assert result.status == "cancelled"

    def test_rule_3_a_whole_series_cancel_keeps_the_calendar(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=1)))
        result = itip.merge_invitation(stored, status, _message("CANCEL", _master(sequence=4)),
                                       sequence=1)
        assert (result.status, result.calendar, result.sequence) == ("cancelled", stored, 4)
        assert itip.merge_invitation(result.calendar, result.status,
                                     _message("CANCEL", _master(sequence=4)),
                                     sequence=result.sequence) is None
        assert itip.merge_invitation(stored, status, _message("CANCEL", _master(sequence=0)),
                                     sequence=1) is None

    def test_rule_3_a_later_cancel_raises_a_cancelled_rows_sequence(self):
        stored, status, sequence = _fold_row(
            _message("REQUEST", _master(sequence=0)),
            _message("CANCEL", _master(sequence=1)),
            _message("CANCEL", _master(sequence=3)),
        )
        assert (status, sequence) == ("cancelled", 3)
        sent_between = _message("REQUEST", _master(sequence=2))
        assert itip.merge_invitation(stored, status, sent_between, sequence=sequence) is None

    @pytest.mark.parametrize("instance", ["cancel", "request"])
    def test_rule_3_an_instance_change_keeps_a_cancelled_rows_sequence(self, instance):
        method = "CANCEL" if instance == "cancel" else "REQUEST"
        stored, status, sequence = _fold_row(
            _message("REQUEST", _master(sequence=0)),
            _message("CANCEL", _master(sequence=2)),
        )
        result = itip.merge_invitation(stored, status,
                                       _message(method, _override("20261109", sequence=0)),
                                       sequence=sequence)
        assert b"RECURRENCE-ID" in result.calendar
        assert (result.status, result.sequence) == ("cancelled", 2)
        stale = _message("REQUEST", _master(sequence=1, stamp="20261020T090000Z"))
        assert itip.merge_invitation(result.calendar, result.status, stale,
                                     sequence=result.sequence) is None

    def test_rule_3_a_cancel_with_no_row_stores_a_cancelled_series(self):
        result = itip.merge_invitation(None, None, _message("CANCEL", _master(sequence=3)))
        assert (result.status, result.sequence) == ("cancelled", 3)
        assert itip.merge_invitation(result.calendar, result.status,
                                     _message("REQUEST", _master(sequence=3))) is None

    def test_rule_5_a_cancel_carrying_master_and_instances_is_a_whole_series_cancel(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=0)))
        result = itip.merge_invitation(stored, status, _message(
            "CANCEL", _master(sequence=0), _override("20261109")))
        assert (result.status, result.calendar) == ("cancelled", stored)

    def test_rule_4_an_instance_cancel_removes_that_occurrence_only(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=0)))
        result = itip.merge_invitation(stored, status, _message("CANCEL", _override("20261109")))
        assert (result.status, result.sequence) == ("confirmed", 0)
        assert b"STATUS:CANCELLED" in result.calendar
        assert _starts(result.calendar) == [d for d in _MONDAYS if d.day != 9]

        cancelled_series = itip.merge_invitation(stored, "cancelled",
                                                 _message("CANCEL", _override("20261109")))
        assert cancelled_series.status == "cancelled"

    def test_rule_4_a_this_and_future_cancel_removes_the_rest(self):
        stored, status = _fold(_message("REQUEST", _master(sequence=0)))
        result = itip.merge_invitation(stored, status, _message(
            "CANCEL", _override("20261123", this_and_future=True)))
        assert b"RANGE=THISANDFUTURE" in result.calendar
        assert _starts(result.calendar) == _MONDAYS[:3]

    def test_rule_4_an_instance_cancel_with_no_row_lists_nothing(self):
        cancel = _message("CANCEL", _override("20261109", sequence=1, stamp="20261028T090000Z"))
        result = itip.merge_invitation(None, None, cancel)
        assert result.status == "confirmed" and _starts(result.calendar) == []
        assert itip.merge_invitation(result.calendar, result.status, cancel) is None

    def test_one_occurrence_spelled_two_ways_is_one_override(self):
        stored, status = _fold(_message("REQUEST", _master()),
                               _message("REQUEST", _override("20261109", summary="first")))
        utc = _message("REQUEST", _override("20261109", summary="second", stamp="20261028T090000Z",
                                            rid="RECURRENCE-ID:20261109T140000Z"))
        result = itip.merge_invitation(stored, status, utc)
        assert result.calendar.count(b"RECURRENCE-ID") == 1
        assert (datetime(2026, 11, 9, 9), "second") in _listed(result.calendar)

    def test_one_series_reached_two_ways_is_the_same_bytes(self):
        master = _message("REQUEST", _master(sequence=1, stamp="20261026T090000Z"))
        moved = _message("REQUEST", _override("20261116", sequence=1, stamp="20261028T090000Z",
                                              start="20261117T100000"))
        cancel = _message("CANCEL", _override("20261123", sequence=1, stamp="20261029T090000Z"))
        in_order, _ = _fold(master, moved, cancel)
        reversed_, _ = _fold(cancel, moved, master)
        assert in_order == reversed_
        both = _message("REQUEST", _master(sequence=1, stamp="20261026T090000Z"),
                        _override("20261116", sequence=1, stamp="20261028T090000Z",
                                  start="20261117T100000"))
        assert _fold(both, cancel)[0] == in_order

    def test_zones_follow_the_components_that_name_them(self):
        paris = ["BEGIN:VEVENT", f"UID:{OTHER_UID}", "SEQUENCE:1", "DTSTAMP:20261028T090000Z",
                 "DTSTART;TZID=Europe/Paris:20261102T150000",
                 "DTEND;TZID=Europe/Paris:20261102T153000", "RRULE:FREQ=WEEKLY;COUNT=2",
                 "SUMMARY:Standup", f"ORGANIZER:mailto:{CORRESPONDENT}", "END:VEVENT"]
        stored, status = _fold(_message("REQUEST", _master(sequence=0)))
        result = itip.merge_invitation(stored, status, _message("REQUEST", paris,
                                                                zones=("Europe/Paris",)))
        assert b"TZID:Europe/Paris" in result.calendar
        assert b"TZID:America/New_York" not in result.calendar

    def test_an_unreadable_stored_series_yields_to_a_master_only(self, caplog):
        broken = b"not a calendar at all"
        result = itip.merge_invitation(broken, "confirmed", _message("REQUEST", _master()))
        assert _starts(result.calendar) == _MONDAYS
        assert itip.merge_invitation(broken, "confirmed", _message("CANCEL", _override("20261109")),
                                     row_id=41) is None
        assert "41" in caplog.text and "Moved" not in caplog.text

    def test_a_legacy_row_is_replaced_by_the_next_update(self):
        stored = itip.legacy_calendar(_legacy_row(sequence=2))
        assert itip.merge_invitation(stored, "confirmed", _message("REQUEST", _master(sequence=2))) is None
        result = itip.merge_invitation(stored, "confirmed", _message("REQUEST", _master(sequence=3)))
        assert _starts(result.calendar) == _MONDAYS

    def test_a_reply_changes_nothing(self):
        assert itip.merge_invitation(None, None, itip.parse_itip(_reply_ics())) is None

    def test_the_bounds(self):
        stored, status = _fold(_message("REQUEST", _master()))
        result = itip.merge_invitation(stored, status, _message("REQUEST", _override("20261109")))
        assert itip.within_bounds(result)

        large = itip.MergeResult(calendar=b"x" * (itip.MAX_SERIES_BYTES + 1), status="confirmed",
                                 sequence=0)
        assert not itip.within_bounds(large)

    def test_the_bound_counts_real_overrides(self):
        overrides = [_override(f"2026{m:02d}{d:02d}", rid=f"RECURRENCE-ID:2026{m:02d}{d:02d}T140000Z")
                     for m in range(1, 9) for d in range(1, 29)]
        stored, status = _fold(_message("REQUEST", _master()))
        result = itip.merge_invitation(stored, status, _message("REQUEST", *overrides))
        assert result.calendar.count(b"BEGIN:VEVENT") == 1 + len(overrides)
        assert len(overrides) > itip.MAX_OVERRIDES_PER_SERIES
        assert not itip.within_bounds(result)

    def test_an_override_whose_recurrence_id_does_not_parse_is_dropped_not_promoted(self):
        stored, status = _fold(_message("REQUEST", _master()))
        broken = _override("20261116", stamp="20261029T090000Z", summary="Broken",
                           rid="RECURRENCE-ID:junk")
        message = _message("REQUEST", _override("20261109"), broken)
        assert [c.recurrence_id for c in message.components] == ["2026-11-09T14:00:00Z"]
        result = itip.merge_invitation(stored, status, message)
        listed = _listed(result.calendar)
        assert [start for start, _ in listed] == _MONDAYS
        assert {summary for _, summary in listed} == {"Standup", "Moved"}

    def test_a_stored_override_whose_recurrence_id_does_not_parse_is_not_the_master(self):
        stored, status = _fold(_message("REQUEST", _master()))
        broken = "\r\n".join(_override("20261116", stamp="20261029T090000Z",
                                       rid="RECURRENCE-ID:junk")).encode() + b"\r\n"
        stored = stored.replace(b"END:VCALENDAR", broken + b"END:VCALENDAR")
        newer = _message("REQUEST", _master(stamp="20261028T090000Z", time="100000"))
        result = itip.merge_invitation(stored, status, newer)
        assert _starts(result.calendar) == [d.replace(hour=10) for d in _MONDAYS]


_CUSTOM_TZID = "Customized Time Zone (itip test)"


def _custom_series(offset: str, *, organizer: str, uid: str) -> itip.ItipMessage:
    """A weekly series in an Outlook-style zone whose TZID no zone database knows."""
    lines = [
        "BEGIN:VCALENDAR", "PRODID:-//Example Corp.//Calendar Server//EN", "VERSION:2.0",
        "METHOD:REQUEST",
        "BEGIN:VTIMEZONE", f"TZID:{_CUSTOM_TZID}", "BEGIN:STANDARD", "DTSTART:16010101T000000",
        f"TZOFFSETFROM:{offset}", f"TZOFFSETTO:{offset}", "END:STANDARD", "END:VTIMEZONE",
        "BEGIN:VEVENT", f"UID:{uid}", "SEQUENCE:0", "DTSTAMP:20261026T090000Z",
        f"DTSTART;TZID={_CUSTOM_TZID}:20261102T090000", "DURATION:PT30M",
        "RRULE:FREQ=WEEKLY;COUNT=3", f"EXDATE;TZID={_CUSTOM_TZID}:20261116T090000",
        "SUMMARY:Standup", f"ORGANIZER:mailto:{organizer}", "END:VEVENT",
        "BEGIN:VEVENT", f"UID:{uid}", "SEQUENCE:0", "DTSTAMP:20261027T090000Z",
        f"RECURRENCE-ID;TZID={_CUSTOM_TZID}:20261109T090000",
        f"DTSTART;TZID={_CUSTOM_TZID}:20261109T100000", "DURATION:PT30M",
        "SUMMARY:Moved", "END:VEVENT",
        "END:VCALENDAR", "",
    ]
    parsed = itip.parse_itip("\r\n".join(lines).encode())
    assert parsed is not None and parsed.components
    return parsed


class TestPrivateZones:
    """icalendar caches a VTIMEZONE by TZID process-wide, so two senders' custom zones must not share a name."""

    def test_two_organizers_with_one_custom_tzid_keep_their_own_offsets(self):
        utc = ZoneInfo("UTC")
        found = {}
        for offset, organizer, uid in (("+0100", CORRESPONDENT, "berlin@example.com"),
                                       ("-0800", STRANGER, "seattle@example.com")):
            message = _custom_series(offset, organizer=organizer, uid=uid)
            result = itip.merge_invitation(None, None, message)
            assert itip.merge_invitation(result.calendar, result.status, message) is None
            listed, _ = ics.expand(result.calendar, *_WINDOW, display_zone=utc)
            found[offset] = ([e.start for e in listed],
                             [c.recurrence_id for c in message.components])
        assert found["+0100"] == (
            [datetime(2026, 11, 2, 8), datetime(2026, 11, 9, 9)],
            [None, "2026-11-09T08:00:00Z"])
        assert found["-0800"] == (
            [datetime(2026, 11, 2, 17), datetime(2026, 11, 9, 18)],
            [None, "2026-11-09T17:00:00Z"])

    def test_one_zone_sent_twice_is_one_name_and_a_public_zone_keeps_its_own(self):
        first = _custom_series("+0100", organizer=CORRESPONDENT, uid="berlin@example.com")
        again = _custom_series("+0100", organizer=CORRESPONDENT, uid="berlin@example.com")
        assert first.timezones == again.timezones
        ((tzid, _),) = first.timezones
        assert tzid.startswith(f"{_CUSTOM_TZID}-") and tzid != _CUSTOM_TZID
        assert f"TZID={tzid}".encode() in first.components[0].ical
        assert [t for t, _ in _message("REQUEST", _master()).timezones] == ["America/New_York"]


# --- the inbound path ------------------------------------------------------

_UIDS = [9000]


def _poll(config, *, sender, parts=(), auth=(), to=(BOT,), body="Accepted.", subject="Accepted: Tax review"):
    from istota.transport.email.inbound import poll_emails

    _UIDS[0] += 1
    uid = str(_UIDS[0])
    envelope = EmailEnvelope(id=uid, subject=subject, sender=sender,
                             date="Mon, 26 Oct 2026 12:00:00 +0000", is_read=False)
    email = Email(
        id=uid, subject=subject, sender=sender, date="Mon, 26 Oct 2026 12:00:00 +0000",
        body=body, attachments=[], message_id=f"<m{uid}@example.com>", to=tuple(to),
        authentication_results=auth[0] if auth else None,
        authentication_results_all=tuple(auth), calendar_parts=tuple(parts),
    )
    with (
        patch("istota.transport.email.inbound.list_emails", return_value=[envelope]),
        patch("istota.transport.email.inbound.read_email", return_value=email),
        patch("istota.transport.email.inbound.download_attachments", return_value=[]),
        patch("istota.transport.email.inbound._deliver_confirmation_prompts") as prompts,
        patch("istota.transport.email.inbound._deliver_dmarc_alerts"),
        patch("istota.transport.email.inbound.deliver_pending"),
        patch("istota.transport.email.inbound._deliver_answer_acks"),
    ):
        created = poll_emails(config)
    queued = [p for call in prompts.call_args_list for p in call.args[1]]
    return uid, created, queued


def _ledger(config, uid):
    with db.get_db(config.db_path) as conn:
        row = conn.execute(
            "SELECT routing_method, task_id, user_id FROM processed_emails WHERE email_id = ?",
            (uid,)).fetchone()
    return dict(row) if row else None


def _task_count(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks WHERE source_type = 'email'").fetchone()[0]


@pytest.fixture(autouse=True)
def _fresh_volume_state():
    from istota.transport.email import inbound

    inbound._reset_volume_state()
    inbound._reset_dmarc_alert_dedup()
    yield
    inbound._reset_volume_state()
    inbound._reset_dmarc_alert_dedup()


class TestTheReplyIntercept:
    def test_an_authenticated_owner_reply_is_applied_with_no_task(self, config):
        _seed_event(config)
        uid, created, queued = _poll(config, sender=OWNER_ADDR, parts=[_reply_ics()],
                                     auth=_pass("example.org"))
        assert created == [] and queued == [] and _task_count(config) == 0
        assert _ledger(config, uid) == {"routing_method": "itip_reply", "task_id": None, "user_id": OWNER}
        assert _event(config).attendee_status == "ACCEPTED"

    def test_a_reply_in_an_attached_part_after_a_non_calendar_one_applies(self, config):
        _seed_event(config)
        _poll(config, sender=OWNER_ADDR, parts=[b"garbage", _reply_ics(partstat="DECLINED")],
              auth=_pass("example.org"))
        assert _event(config).attendee_status == "DECLINED"

    @pytest.mark.parametrize("case", ["forged_from", "dmarc_fail", "attendee_mismatch",
                                      "two_attendees", "unstamped", "no_authserv_id"])
    def test_an_unauthenticated_or_mismatched_reply_is_consumed_and_not_applied(self, config, case):
        _seed_event(config)
        sender, parts, auth = OWNER_ADDR, [_reply_ics()], _pass("example.org")
        if case == "forged_from":
            sender, auth = STRANGER, _pass("example.com")
            parts = [_reply_ics(attendee=STRANGER)]
        elif case == "dmarc_fail":
            auth = _fail("example.org")
        elif case == "attendee_mismatch":
            parts = [_reply_ics(attendee="someone@example.org")]
        elif case == "two_attendees":
            parts = [_reply_ics(attendees=[OWNER_ADDR, "someone@example.org"])]
        elif case == "unstamped":
            auth = ()
        elif case == "no_authserv_id":
            config.email.authserv_id = ""
        uid, created, queued = _poll(config, sender=sender, parts=parts, auth=auth)
        assert created == [] and queued == [] and _task_count(config) == 0
        assert _ledger(config, uid)["routing_method"] == "itip_reply"
        assert _event(config).attendee_status is None

    def test_a_reply_for_an_unknown_uid_is_ordinary_mail(self, config):
        _seed_event(config)
        uid, created, _ = _poll(config, sender=OWNER_ADDR, auth=_pass("example.org"),
                                parts=[_reply_ics(uid="unknown-1@elsewhere.example.com")])
        assert len(created) == 1
        assert _ledger(config, uid)["routing_method"] != "itip_reply"
        assert _event(config).attendee_status is None

    def test_another_users_event_is_not_applied_by_this_owner(self, config):
        config.users["erin"] = UserConfig(email_addresses=["erin@example.org"])
        _seed_event(config, user="erin")
        _poll(config, sender=OWNER_ADDR, parts=[_reply_ics()], auth=_pass("example.org"))
        assert _event(config, user="erin").attendee_status is None


def _invitations(config, user=OWNER):
    """Each row, with the summary and start of its stored series' first VEVENT."""
    from icalendar import Calendar

    with db.get_db(config.db_path) as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT uid, organizer, sequence, status, calendar FROM received_invitations"
            " WHERE user_id = ? ORDER BY id", (user,)).fetchall()]
    for row in rows:
        (first, *_) = Calendar.from_ical(row.pop("calendar")).walk("VEVENT")
        row["summary"] = str(first["SUMMARY"]) if "SUMMARY" in first else None
        row["dtstart"] = itip._stored_time(first.get("DTSTART"))[0]
    return rows


_WEEKLY_UID = "weekly-standup@example.com"


def _weekly_ics(method, *, sequence, extra=()) -> bytes:
    """#1166's fixture: a weekly standup from Monday 2026-11-02, in UTC."""
    lines = [
        "BEGIN:VCALENDAR", "PRODID:-//Example//EN", "VERSION:2.0", f"METHOD:{method}",
        "BEGIN:VEVENT", f"UID:{_WEEKLY_UID}", f"SEQUENCE:{sequence}", "DTSTAMP:20261101T090000Z",
        *extra,
        "SUMMARY:Weekly standup", f"ORGANIZER:mailto:{CORRESPONDENT}",
        f"ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:{OWNER_ADDR}",
        "END:VEVENT", "END:VCALENDAR", "",
    ]
    return "\r\n".join(lines).encode()


_WEEKLY_SERIES = _weekly_ics("REQUEST", sequence=0, extra=(
    "DTSTART:20261102T090000Z", "DTEND:20261102T093000Z", "RRULE:FREQ=WEEKLY",
))
_ONE_INSTANCE_CANCEL = _weekly_ics("CANCEL", sequence=0, extra=(
    "RECURRENCE-ID:20261109T090000Z",
    "DTSTART:20261109T090000Z", "DTEND:20261109T093000Z", "STATUS:CANCELLED",
))


def _record(conn, *parts, sender=CORRESPONDENT) -> int:
    return itip.record_invitations(conn, OWNER, list(parts), sender=sender, message_id=None)


class TestInboundInvitations:
    def test_a_request_from_its_organizer_is_recorded_and_the_mail_still_processed(self, config):
        _, created, queued = _poll(config, sender=CORRESPONDENT, to=("istota+carol@example.org",),
                                   parts=[_request_ics()], auth=_pass("example.com"),
                                   subject="Invitation: Quarterly planning", body="Join us")
        assert len(created) == 1 and queued == []
        (row,) = _invitations(config)
        assert row == {"uid": OTHER_UID, "organizer": CORRESPONDENT, "sequence": 0,
                       "status": "confirmed", "summary": "Quarterly planning",
                       "dtstart": "2026-11-03T10:00:00Z"}

    def test_a_request_whose_from_is_not_its_organizer_is_not_recorded(self, config):
        _, created, _ = _poll(config, sender=CORRESPONDENT, to=("istota+carol@example.org",),
                              parts=[_request_ics(organizer="boss@example.com")],
                              auth=_pass("example.com"))
        assert len(created) == 1
        assert _invitations(config) == []

    def test_a_held_request_is_not_recorded(self, config):
        _, created, queued = _poll(config, sender="stranger@elsewhere.example.org",
                                   to=("istota+carol@example.org",),
                                   parts=[_request_ics(organizer="stranger@elsewhere.example.org")],
                                   auth=_pass("elsewhere.example.org"))
        assert len(created) == 1 and len(queued) == 1
        assert _invitations(config) == []

    def test_a_request_answered_without_asking_is_not_recorded(self, config):
        """Answering unknown senders runs the stranger's mail without a hold,
        and still records no invitation, as held mail never did."""
        config.users[OWNER].answer_unknown_senders = "on"
        config.email.stranger_classifier = False
        stranger = "stranger@elsewhere.example.org"
        uid, created, queued = _poll(config, sender=stranger, to=("istota+carol@example.org",),
                                     parts=[_request_ics(organizer=stranger)],
                                     auth=_pass("elsewhere.example.org"))
        assert len(created) == 1 and queued == []
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT answered_unknown FROM processed_emails"
                                " WHERE email_id = ?", (uid,)).fetchone()[0] == 1
        assert _invitations(config) == []

    def test_an_unauthenticated_request_is_not_recorded(self, config):
        _poll(config, sender=CORRESPONDENT, to=("istota+carol@example.org",),
              parts=[_request_ics()], auth=_fail("example.com"))
        assert _invitations(config) == []

    def test_sequence_decides_and_a_cancel_cancels(self, config):
        def send(**kw):
            _poll(config, sender=CORRESPONDENT, to=("istota+carol@example.org",),
                  parts=[_request_ics(**kw)], auth=_pass("example.com"))

        send(sequence=2, summary="Planning v2")
        send(sequence=1, summary="Planning v1, late")
        assert [(r["sequence"], r["summary"]) for r in _invitations(config)] == [(2, "Planning v2")]
        send(sequence=3, summary="Planning v3")
        assert [(r["sequence"], r["summary"]) for r in _invitations(config)] == [(3, "Planning v3")]
        send(method="CANCEL", sequence=4)
        assert [(r["sequence"], r["status"]) for r in _invitations(config)] == [(4, "cancelled")]

    def test_cancelling_one_occurrence_keeps_the_series(self, db_path):
        """#1166: a CANCEL carrying RECURRENCE-ID cancelled the whole series."""
        with db.get_db(db_path) as conn:
            assert itip.record_invitations(conn, OWNER, [_WEEKLY_SERIES], sender=CORRESPONDENT,
                                           message_id=None) == 1
            itip.record_invitations(conn, OWNER, [_ONE_INSTANCE_CANCEL], sender=CORRESPONDENT,
                                    message_id=None)
            conn.commit()
            row = conn.execute("SELECT status FROM received_invitations").fetchone()
        assert row["status"] == "confirmed"

    @pytest.mark.parametrize("freq", ["SECONDLY", "MINUTELY", "HOURLY"])
    def test_a_sub_daily_rule_is_not_kept(self, db_path, freq):
        """Expansion walks from DTSTART, so a dense rule from years back stalls every listing."""
        dense = _weekly_ics("REQUEST", sequence=0, extra=(
            "DTSTART:20200101T000000Z", "DTEND:20200101T000500Z", f"RRULE:FREQ={freq}",
        ))
        assert itip.parse_itip(dense).components == ()
        with db.get_db(db_path) as conn:
            assert _record(conn, dense) == 0
            assert _record(conn, _WEEKLY_SERIES.replace(b"FREQ=WEEKLY", b"FREQ=DAILY")) == 1
            conn.commit()
            (row,) = conn.execute("SELECT calendar FROM received_invitations").fetchall()
        assert "RRULE:FREQ=DAILY" in row["calendar"]

    def test_a_rule_matching_no_date_is_dropped_at_storage(self, db_path, caplog):
        """#1274: every listing walked it to year 9999, 2 to 4 s each."""
        never = _weekly_ics("REQUEST", sequence=0, extra=(
            "DTSTART:20200101T090000Z", "DTEND:20200101T093000Z",
            "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
        ))
        with caplog.at_level("INFO", logger="istota.sharing.itip"), db.get_db(db_path) as conn:
            assert _record(conn, never) == 1
            conn.commit()
            (row,) = conn.execute("SELECT calendar FROM received_invitations").fetchall()
        assert "RRULE" not in row["calendar"] and "DTSTART:20200101T090000Z" in row["calendar"]
        assert OWNER in caplog.text and "match no date" in caplog.text

    def test_a_master_with_more_such_rules_than_a_listing_checks_is_not_kept(self, db_path):
        never = _weekly_ics("REQUEST", sequence=0, extra=(
            "DTSTART:20200101T090000Z", "DTEND:20200101T093000Z",
            *[f"RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY={day}" for day in (30, 31, 30, 31, 30)],
        ))
        assert itip.parse_itip(never).components == ()
        with db.get_db(db_path) as conn:
            assert _record(conn, never) == 0

    def test_the_reply_intercept_checks_no_rule(self, monkeypatch):
        """It runs on every calendar part of every mail, before any sender or DMARC check."""
        checks = []
        monkeypatch.setattr(ics, "_matches_some_date", lambda *a: checks.append(1) or False)
        assert itip.parse_itip(_WEEKLY_SERIES, components=False).components == ()
        assert checks == []

    def test_duplicate_masters_in_one_part_check_only_the_one_kept(self, db_path, monkeypatch):
        """Each copy cost up to four checks, about a second each, linear in a 256 KiB part."""
        real = ics._matches_some_date
        checks = []
        monkeypatch.setattr(ics, "_matches_some_date", lambda *a: checks.append(1) or real(*a))
        master = "\r\n".join([
            "BEGIN:VEVENT", f"UID:{_WEEKLY_UID}", "SEQUENCE:0", "DTSTAMP:20261101T090000Z",
            "DTSTART:20200101T090000Z", "DTEND:20200101T093000Z",
            *[f"RRULE:FREQ=YEARLY;BYMONTH={m};BYMONTHDAY=31" for m in (2, 4, 6, 9)],
            "SUMMARY:Weekly standup", f"ORGANIZER:mailto:{CORRESPONDENT}", "END:VEVENT",
        ])
        part = _WEEKLY_SERIES.replace(
            f"BEGIN:VEVENT\r\nUID:{_WEEKLY_UID}".encode(),
            ("\r\n".join([master] * 30) + f"\r\nBEGIN:VEVENT\r\nUID:{_WEEKLY_UID}").encode(), 1)
        parsed = itip.parse_itip(part)
        assert len(checks) <= ics.MAX_BARREN_RULES
        assert parsed.dropped_rules == 0 and "RRULE:FREQ=WEEKLY" in parsed.components[0].ical.decode()

    def test_an_alarm_with_an_unreadable_trigger_does_not_lose_the_invitation(self, db_path):
        """#1275: icalendar raised for the whole part, so the invitation was silently not recorded."""
        alarmed = _WEEKLY_SERIES.replace(
            b"END:VEVENT", b"BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:junk\r\nEND:VALARM\r\nEND:VEVENT")
        assert b"TRIGGER:junk" in alarmed
        with db.get_db(db_path) as conn:
            assert _record(conn, alarmed) == 1
            conn.commit()
            (row,) = conn.execute("SELECT calendar FROM received_invitations").fetchall()
        assert "RRULE:FREQ=WEEKLY" in row["calendar"] and "VALARM" not in row["calendar"]

    def test_an_override_only_request_moves_one_occurrence_and_keeps_the_master(self, db_path):
        moved = _weekly_ics("REQUEST", sequence=0, extra=(
            "RECURRENCE-ID:20261116T090000Z",
            "DTSTART:20261117T100000Z", "DTEND:20261117T103000Z",
        ))
        with db.get_db(db_path) as conn:
            assert _record(conn, _WEEKLY_SERIES) == 1
            assert _record(conn, moved) == 1
            conn.commit()
            row = conn.execute("SELECT status, sequence, calendar FROM received_invitations").fetchone()
        assert (row["status"], row["sequence"]) == ("confirmed", 0)
        found, _ = ics.expand(row["calendar"].encode(), datetime(2026, 11, 9, tzinfo=timezone.utc),
                              datetime(2026, 11, 30, tzinfo=timezone.utc))
        assert [e.start for e in found] == [
            datetime(2026, 11, 9, 9), datetime(2026, 11, 17, 10), datetime(2026, 11, 23, 9)]

    def test_a_whole_series_cancel_cancels_and_only_a_later_request_revives(self, db_path):
        def status():
            return tuple(conn.execute(
                "SELECT status, sequence FROM received_invitations").fetchone())

        with db.get_db(db_path) as conn:
            _record(conn, _WEEKLY_SERIES)
            assert _record(conn, _weekly_ics("CANCEL", sequence=1, extra=(
                "DTSTART:20261102T090000Z", "STATUS:CANCELLED"))) == 1
            assert status() == ("cancelled", 1)
            stale = _weekly_ics("REQUEST", sequence=1, extra=(
                "DTSTART:20261102T090000Z", "DTEND:20261102T093000Z", "RRULE:FREQ=WEEKLY"))
            assert _record(conn, stale) == 0 and status() == ("cancelled", 1)
            later = _weekly_ics("REQUEST", sequence=2, extra=(
                "DTSTART:20261102T090000Z", "DTEND:20261102T093000Z", "RRULE:FREQ=WEEKLY"))
            assert _record(conn, later) == 1 and status() == ("confirmed", 2)

    def test_one_part_inline_and_attached_is_applied_once(self, db_path):
        with db.get_db(db_path) as conn, \
                patch.object(itip, "record_invitation", wraps=itip.record_invitation) as record:
            assert _record(conn, _WEEKLY_SERIES, _WEEKLY_SERIES) == 1
        assert record.call_count == 1

    def test_two_overrides_at_one_sequence_both_apply(self, db_path):
        def moved(day):
            return _weekly_ics("REQUEST", sequence=0, extra=(
                f"RECURRENCE-ID:202611{day}T090000Z",
                f"DTSTART:202611{day}T110000Z", f"DTEND:202611{day}T113000Z"))

        with db.get_db(db_path) as conn:
            _record(conn, _WEEKLY_SERIES)
            assert _record(conn, moved("16"), moved("23")) == 2
            calendar = conn.execute("SELECT calendar FROM received_invitations").fetchone()[0]
        assert calendar.count("RECURRENCE-ID") == 2

    def test_the_flat_columns_are_no_longer_written(self, db_path):
        with db.get_db(db_path) as conn:
            _record(conn, _request_ics(), sender=CORRESPONDENT)
            _record(conn, _request_ics(sequence=1, summary="Planning v2"), sender=CORRESPONDENT)
            row = conn.execute(
                "SELECT summary, description, location, dtstart, dtend, all_day, calendar"
                " FROM received_invitations").fetchone()
        assert tuple(row)[:6] == (None, None, None, None, None, 0)
        assert "Planning v2" in row["calendar"]

    def test_a_series_past_its_bounds_is_not_applied(self, db_path, monkeypatch, caplog):
        with db.get_db(db_path) as conn:
            _record(conn, _WEEKLY_SERIES)
            before = conn.execute("SELECT id, calendar FROM received_invitations").fetchone()
            monkeypatch.setattr(itip, "MAX_SERIES_BYTES", 64)
            later = _weekly_ics("REQUEST", sequence=1, extra=(
                "DTSTART:20261102T100000Z", "DTEND:20261102T103000Z", "RRULE:FREQ=WEEKLY"))
            with caplog.at_level("WARNING", logger="istota.sharing.itip"):
                assert _record(conn, later) == 0
            after = conn.execute("SELECT calendar FROM received_invitations").fetchone()[0]
        assert after == before["calendar"]
        (message,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert OWNER in message and f"row {before['id']}" in message
        assert "standup" not in message.lower()

    def test_a_sender_cannot_replace_another_organizers_row(self, config):
        _poll(config, sender=CORRESPONDENT, to=("istota+carol@example.org",),
              parts=[_request_ics(sequence=1)], auth=_pass("example.com"))
        _poll(config, sender="eve@example.com", to=("istota+carol@example.org",),
              parts=[_request_ics(organizer="eve@example.com", method="CANCEL", sequence=9)],
              auth=_pass("example.com"))
        rows = {(r["organizer"], r["status"]) for r in _invitations(config)}
        assert (CORRESPONDENT, "confirmed") in rows


class TestTheReceivedStore:
    def test_delete_for_user_removes_received_invitations(self, config):
        _poll(config, sender=CORRESPONDENT, to=("istota+carol@example.org",),
              parts=[_request_ics()], auth=_pass("example.com"))
        with db.get_db(config.db_path) as conn:
            events.delete_for_user(conn, OWNER)
            conn.commit()
        assert _invitations(config) == []

    def test_text_is_bounded(self, config):
        with db.get_db(config.db_path) as conn:
            parsed = itip.parse_itip(_request_ics(summary="x" * 5000))
            assert itip.record_invitation(conn, OWNER, parsed, sender=CORRESPONDENT,
                                          message_id="<a@example.com>")
            conn.commit()
        (row,) = _invitations(config)
        assert len(row["summary"]) == events.SUMMARY_MAX_CHARS


def _legacy_row(**overrides) -> dict:
    row = {"id": 1, "uid": OTHER_UID, "sequence": 2, "summary": "Quarterly planning",
           "description": "Bring numbers", "location": "Room 2",
           "dtstart": "2026-11-03T10:00:00Z", "dtend": "2026-11-03T11:00:00Z", "all_day": 0,
           "received_at": "2026-10-26 09:00:00"}
    row.update(overrides)
    return row


_DAY_START = datetime(2026, 11, 3, tzinfo=timezone.utc)
_DAY_END = datetime(2026, 11, 4, tzinfo=timezone.utc)


class TestLegacyCalendar:
    """A row's flat columns as one master VEVENT, listed as the old reader listed them."""

    def _expand(self, row, zone=timezone.utc):
        return ics.expand(itip.legacy_calendar(row), _DAY_START, _DAY_END, display_zone=zone)

    def test_a_utc_time_lists_in_the_display_zone(self):
        (event,), cut = self._expand(_legacy_row(), ZoneInfo("Europe/Berlin"))
        assert not cut
        assert (event.start, event.end) == (datetime(2026, 11, 3, 11), datetime(2026, 11, 3, 12))
        assert event.timezone == "Europe/Berlin" and not event.all_day
        assert (event.uid, event.summary, event.location, event.description) == (
            OTHER_UID, "Quarterly planning", "Room 2", "Bring numbers")
        assert not event.recurring

    def test_a_utc_time_lists_in_utc_without_a_zone(self):
        (event,), _ = self._expand(_legacy_row())
        assert (event.start, event.end) == (datetime(2026, 11, 3, 10), datetime(2026, 11, 3, 11))
        assert event.timezone == "UTC"

    def test_a_floating_time_lists_as_written(self):
        row = _legacy_row(dtstart="2026-11-03T10:00:00", dtend="2026-11-03T11:30:00")
        (event,), _ = self._expand(row, ZoneInfo("Europe/Berlin"))
        assert (event.start, event.end) == (datetime(2026, 11, 3, 10), datetime(2026, 11, 3, 11, 30))
        assert event.timezone is None and not event.all_day

    def test_an_all_day_row_lists_on_its_date(self):
        row = _legacy_row(dtstart="2026-11-03", dtend="2026-11-04", all_day=1)
        (event,), _ = self._expand(row, ZoneInfo("Europe/Berlin"))
        assert event.all_day
        assert (event.start, event.end) == (datetime(2026, 11, 3), datetime(2026, 11, 4))

    def test_a_row_with_no_start_lists_nothing(self):
        assert self._expand(_legacy_row(dtstart=None, dtend=None)) == ([], False)

    def test_sequence_and_stamp_are_carried_and_no_status_is_written(self):
        from icalendar import Calendar

        calendar = Calendar.from_ical(itip.legacy_calendar(_legacy_row()))
        (vevent,) = calendar.walk("VEVENT")
        assert int(vevent["SEQUENCE"]) == 2
        assert vevent["DTSTAMP"].dt == datetime(2026, 10, 26, 9, tzinfo=timezone.utc)
        assert "STATUS" not in vevent and "RRULE" not in vevent and "ORGANIZER" not in vevent

    @pytest.mark.parametrize("value", ["2026-11-03T10:00:00+02:00", "next tuesday"])
    def test_a_value_the_store_never_wrote_raises(self, value):
        with pytest.raises(ValueError):
            itip.legacy_calendar(_legacy_row(dtstart=value))


def _calendars(path):
    with db.get_db(path) as conn:
        return {r["uid"]: r["calendar"] for r in conn.execute(
            "SELECT uid, calendar FROM received_invitations ORDER BY id")}


def _insert_flat(path, uid, **overrides):
    """A row as an image from before the `calendar` column wrote it."""
    row = _legacy_row(uid=uid, **overrides)
    with db.get_db(path) as conn:
        conn.execute(
            "INSERT INTO received_invitations (user_id, uid, organizer, sequence, summary,"
            " description, location, dtstart, dtend, all_day, received_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (OWNER, uid, CORRESPONDENT, row["sequence"], row["summary"], row["description"],
             row["location"], row["dtstart"], row["dtend"], row["all_day"], row["received_at"]),
        )
        conn.commit()


class TestCalendarBackfill:
    def test_init_db_fills_a_null_calendar_once_and_again_after_a_rollback(self, db_path):
        _insert_flat(db_path, "first@example.com")
        assert _calendars(db_path) == {"first@example.com": None}

        db.init_db(db_path)
        filled = _calendars(db_path)["first@example.com"]
        assert filled == itip.legacy_calendar(_legacy_row(uid="first@example.com")).decode()

        db.init_db(db_path)
        assert _calendars(db_path) == {"first@example.com": filled}

        _insert_flat(db_path, "after-rollback@example.com", dtstart="2026-11-05", dtend=None,
                     all_day=1)
        db.init_db(db_path)
        calendars = _calendars(db_path)
        assert calendars["first@example.com"] == filled
        assert calendars["after-rollback@example.com"] is not None

    def test_a_row_it_cannot_build_is_left_null_and_the_rest_filled(self, db_path, caplog):
        _insert_flat(db_path, "bad@example.com", dtstart="next tuesday")
        _insert_flat(db_path, "good@example.com")
        db.init_db(db_path)
        calendars = _calendars(db_path)
        assert calendars["bad@example.com"] is None
        assert calendars["good@example.com"] is not None
        assert "next tuesday" not in caplog.text

    def test_a_recorded_invitation_is_never_left_without_a_calendar(self, config):
        def record(ics):
            with db.get_db(config.db_path) as conn:
                assert itip.record_invitation(conn, OWNER, itip.parse_itip(ics),
                                              sender=CORRESPONDENT, message_id="<a@example.com>")
                conn.commit()
            return _calendars(config.db_path)[OTHER_UID]

        first = record(_request_ics(sequence=1))
        (event,), _ = ics.expand(first.encode(), _DAY_START, _DAY_END)
        assert event.start == datetime(2026, 11, 3, 10)

        moved = record(_request_ics(sequence=2, start="20261103T140000Z", end="20261103T150000Z"))
        (event,), _ = ics.expand(moved.encode(), _DAY_START, _DAY_END)
        assert event.start == datetime(2026, 11, 3, 14)

        assert record(_request_ics(method="CANCEL", sequence=3)) == moved
        assert [(r["sequence"], r["status"]) for r in _invitations(config)] == [(3, "cancelled")]


def test_parsing_uses_no_raw_header_text():
    """The parser reads the part it is given, never a header; a REPLY in a
    Subject line is not a REPLY."""
    raw = email_lib.message_from_string(
        "Subject: METHOD:REPLY\n\nhello", policy=email.policy.default)
    assert itip.parse_itip(raw.as_bytes()) is None
