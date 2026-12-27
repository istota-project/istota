"""The Calendar block reads the owner's connected calendars and Istota's own (#1424)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from istota import db
from istota.briefings import db as bdb
from istota.briefings import ensure_initialised, resolve_for_user
from istota.briefings.generate import assemble_briefing_input
from istota.briefings.shared_blocks import SYSTEM_IDENTITY
from istota.briefings.sources import SourceContext, resolve_source
from istota.config import Config, NextcloudConfig, UserConfig
from istota.skills import calendar

TODAY = datetime(2026, 10, 15, tzinfo=timezone.utc)
MORNING = TODAY + timedelta(hours=8)


def local_midnight(tz=None):
    return MORNING.astimezone(ZoneInfo(tz or "UTC")).replace(hour=0, minute=0, second=0, microsecond=0)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(calendar, "_local_midnight", local_midnight)
    config = Config(
        db_path=tmp_path / "istota.db", workspace_path=tmp_path / "mount", bot_name="Istota",
        users={name: UserConfig(timezone="UTC") for name in ("alice", "bob", "carol")},
    )
    db.init_db(config.db_path)
    return config


def stamp(when):
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_event(cfg, user, summary, *, hour=10, day=0, status="confirmed", all_day=False, uid=None):
    start = TODAY + timedelta(days=day, hours=0 if all_day else hour)
    end = start + (timedelta(days=1) if all_day else timedelta(hours=1))
    times = (start.date().isoformat(), end.date().isoformat()) if all_day else (stamp(start), stamp(end))
    uid = uid or f"{user}-{summary.replace(' ', '-')}@bot.example.com"
    with db.get_db(cfg.db_path) as conn:
        conn.execute(
            "INSERT INTO istota_events (user_id, uid, summary, dtstart, dtend, all_day, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)", (user, uid, summary, *times, int(all_day), status),
        )
    return uid


def connect(cfg, monkeypatch, events=(), *, calendars=1, client_error=None, search_error=None):
    """A CalDAV server on which every user has ``calendars`` calendars holding ``events``."""
    cfg.nextcloud = NextcloudConfig(url="https://nc.example.com", username="istota", app_password="x")
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.calendar.return_value.search.side_effect = search_error
    client.calendar.return_value.search.return_value = [SimpleNamespace(data=(
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//probe//EN\nBEGIN:VEVENT\n"
        f"UID:{uid}\nDTSTART:{start:%Y%m%dT%H%M%SZ}\nDTEND:{start + timedelta(hours=1):%Y%m%dT%H%M%SZ}\n"
        f"SUMMARY:{summary}\nEND:VEVENT\nEND:VCALENDAR\n"
    )) for uid, summary, start in events]
    monkeypatch.setattr(calendar, "get_caldav_client", MagicMock(return_value=client, side_effect=client_error))
    monkeypatch.setattr(calendar, "get_calendars_for_user", lambda _client, _user, **_kw: [
        (f"Work {i}", f"https://nc.example.com/cal/{i}", True) for i in range(calendars)])


def read(cfg, user, config=None, *, now=MORNING):
    with db.get_db(cfg.db_path) as conn:
        return resolve_source("calendar", config or {}, SourceContext(
            app_config=cfg, user_id=user, conn=conn, now=now))


def edition(cfg, user, config=None):
    ctx = resolve_for_user(user, cfg)
    ensure_initialised(ctx, app_config=cfg)
    with bdb.connect(ctx.db_path) as conn:
        block = bdb.add_block(conn, briefing_name="M", title="Calendar", render_mode="structured",
                              directive=None, options={})
        bdb.add_source(conn, block_id=block, kind="calendar", config=config or {})
        conn.commit()
    with db.get_db(cfg.db_path) as conn:
        return assemble_briefing_input(ctx, "M", cfg, conn=conn, now=MORNING)


class TestOneUserOnly:
    def test_each_edition_has_only_its_owners_events(self, cfg):
        add_event(cfg, "alice", "ALICE DENTIST")
        add_event(cfg, "bob", "BOB INTERVIEW")
        alice, bob, carol = (edition(cfg, user).prompt for user in ("alice", "bob", "carol"))
        assert "ALICE DENTIST" in alice and "BOB" not in alice
        assert "BOB INTERVIEW" in bob and "ALICE" not in bob
        assert "ALICE" not in carol and "BOB" not in carol
        assert "No events scheduled" in carol

    def test_the_block_cannot_name_another_user(self, cfg):
        add_event(cfg, "bob", "BOB INTERVIEW")
        named = {"user_id": "bob", "user": "bob", "owner_id": "bob", "calendar": "istota", "username": "bob"}
        assert "BOB" not in edition(cfg, "alice", named).prompt

    def test_an_id_that_is_nobodys_reads_nothing(self, cfg):
        """A shared block is generated as `__system__`, one text for everybody."""
        add_event(cfg, "alice", "ALICE DENTIST")
        add_event(cfg, SYSTEM_IDENTITY, "PLANTED")
        got = read(cfg, SYSTEM_IDENTITY)
        assert not got.ok and got.is_empty

    def test_anothers_event_with_a_connected_uid_changes_nothing(self, cfg, monkeypatch):
        uid = add_event(cfg, "bob", "BOB INTERVIEW", status="cancelled")
        connect(cfg, monkeypatch, [(uid, "Alice's copy", TODAY + timedelta(hours=9))])
        text = read(cfg, "alice").text
        assert "Alice's copy" in text and "BOB" not in text


class TestIstotasCalendar:
    def test_reads_it_with_no_connected_calendar(self, cfg):
        add_event(cfg, "alice", "Dentist", hour=14)
        add_event(cfg, "alice", "Holiday", all_day=True)
        add_event(cfg, "alice", "Called off", status="cancelled")
        add_event(cfg, "alice", "Later", day=1)
        got = read(cfg, "alice")
        assert got.ok and not got.partial
        assert got.text.splitlines() == [
            "**Today's Calendar:**",
            "- All day: Holiday [Istota's calendar]",
            "- 14:00 - 15:00: Dentist [Istota's calendar]",
        ]
        evening = read(cfg, "alice", now=TODAY + timedelta(hours=18)).text
        assert "Later" in evening and "Dentist" not in evening

    def test_shows_times_and_days_on_the_users_clock(self, cfg):
        cfg.users["alice"].timezone = "Pacific/Kiritimati"  # UTC+14
        start = (local_midnight("Pacific/Kiritimati") + timedelta(hours=9)).astimezone(timezone.utc)
        with db.get_db(cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO istota_events (user_id, uid, summary, dtstart, dtend, all_day)"
                " VALUES ('alice', 'k@bot.example.com', 'Swim', ?, ?, 0)",
                (stamp(start), stamp(start + timedelta(hours=1))),
            )
        assert "- 09:00 - 10:00: Swim" in read(cfg, "alice", now=start).text

    def test_mixes_with_connected_events_in_time_order(self, cfg, monkeypatch):
        add_event(cfg, "alice", "Dentist", hour=10)
        connect(cfg, monkeypatch, [("a@x", "Standup", TODAY + timedelta(hours=9)),
                                   ("b@x", "Review", TODAY + timedelta(hours=11))])
        got = read(cfg, "alice")
        assert [line.split(": ")[1] for line in got.text.splitlines()[1:]] == [
            "Standup [Work 0]", "Dentist [Istota's calendar]", "Review [Work 0]"]
        assert not got.partial


class TestInvitationCopies:
    def test_a_mailed_event_shows_once(self, cfg, monkeypatch):
        uid = add_event(cfg, "alice", "Dentist", hour=10)
        connect(cfg, monkeypatch, [(uid, "Dentist", TODAY + timedelta(hours=10))])
        assert read(cfg, "alice").text.count("Dentist") == 1

    def test_the_old_copy_of_a_moved_or_cancelled_event_is_left_out(self, cfg, monkeypatch):
        moved = add_event(cfg, "alice", "Moved", day=3)
        cancelled = add_event(cfg, "alice", "Called off", status="cancelled")
        connect(cfg, monkeypatch, [(moved, "Moved", TODAY + timedelta(hours=10)),
                                   (cancelled, "Called off", TODAY + timedelta(hours=11))])
        assert "No events scheduled" in read(cfg, "alice").text


class TestOneSideFails:
    @pytest.mark.parametrize("failure", [
        {"client_error": RuntimeError("down")}, {"search_error": RuntimeError("down")}])
    def test_caldav_failing_keeps_istotas_events_and_says_so(self, cfg, monkeypatch, failure):
        add_event(cfg, "alice", "Dentist")
        connect(cfg, monkeypatch, **failure)
        got = read(cfg, "alice")
        assert got.ok and got.partial and "Dentist" in got.text
        assert "connected calendars" in got.provenance
        assembled = edition(cfg, "alice")
        assert assembled.manifest["blocks"][0]["source_status"] == "partial"
        (meta,) = assembled.block_meta.values()
        assert meta["notes"] == [f"Calendar: {got.provenance}"]

    def test_istotas_calendar_failing_keeps_connected_events(self, cfg, monkeypatch):
        connect(cfg, monkeypatch, [("a@x", "Standup", TODAY + timedelta(hours=9))])
        with db.get_db(cfg.db_path) as conn:
            conn.execute("DROP TABLE istota_events")
        got = read(cfg, "alice")
        assert got.ok and got.partial and "Standup" in got.text
        assert "Istota's calendar" in got.provenance

    def test_a_calendar_whose_owner_cannot_be_read_is_a_failure(self, cfg, monkeypatch):
        whose = calendar.get_calendars_for_user
        connect(cfg, monkeypatch)
        monkeypatch.setattr(calendar, "get_calendars_for_user", whose)
        client = calendar.get_caldav_client.return_value
        broken = MagicMock()
        broken.get_properties.side_effect = RuntimeError("503")
        client.principal.return_value.calendars.return_value = [broken]
        got = read(cfg, "alice")
        assert not got.ok and got.is_empty
        add_event(cfg, "alice", "Dentist")
        got = read(cfg, "alice")
        assert got.ok and got.partial and "Dentist" in got.text

    def test_no_events_and_a_failure_is_not_an_empty_day(self, cfg, monkeypatch):
        connect(cfg, monkeypatch, client_error=RuntimeError("down"))
        got = read(cfg, "alice")
        assert not got.ok and got.is_empty


def test_a_block_made_once_for_everybody_never_reads_it(cfg):
    from istota.briefings.shared_blocks import _gather_shared, assemble_shared_block_input
    from istota.config import BriefingSharedBlock
    for user in ("alice", "bob", "carol"):
        add_event(cfg, user, f"{user} CANARY")
    source = {"kind": "calendar", "config": {"user_id": "alice"}}
    block = BriefingSharedBlock(name="day", cron="0 6 * * *", title="Day", sources=[source])
    assert assemble_shared_block_input(block, cfg) is None
    # Past the kind check too: the identity it runs as is no user.
    (got,) = _gather_shared(cfg, [source], MORNING)
    assert not got.ok and got.is_empty
