"""A user's own deliveries stop going to a room they have left.

Leaving clears no setting, so an alerts channel, a log channel, a route or a
briefing can go on naming the room, and whoever stayed is then its only reader.
The other half is as important: a room the user is in keeps getting them, also
where no member row says so.
"""

import logging

import pytest

from istota import db, scheduler, user_briefings
from istota.config import (
    BriefingConfig, Config, NextcloudConfig, TalkConfig, UserConfig,
)
from istota.notifications import delivery as notifications
from istota.rooms import scopes
from istota.rooms.scopes import is_current_member
from istota.transport.registry import make_registry
from istota.transport.route_checks import RouteRefused, refuse_unjoined_rooms
from istota.transport.routing import (
    Destination, refuse_shared_rooms, resolve_delivery_plan,
)
from istota.transport.talk.inbound import _sync_talk_roster

ALICE = {"actorType": "users", "actorId": "alice", "displayName": "Alice"}
BOB = {"actorType": "users", "actorId": "bob", "displayName": "Bob"}
BOT = {"actorType": "users", "actorId": "bot", "displayName": "Bot"}
REF = "aliceroom1"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    return Config(
        db_path=path, temp_dir=tmp_path / "temp",
        nextcloud=NextcloudConfig(url="https://cloud.example.com", username="bot",
                                  app_password="secret"),
        talk=TalkConfig(enabled=True, bot_username="bot"),
        users={"alice": UserConfig(display_name="Alice"),
               "bob": UserConfig(display_name="Bob")},
    )


def talk_room(conn, config, roster, *, first="alice", ref=REF):
    """A Talk room as the poller registers it on first sight."""
    room = db.register_bound_room(conn, first, origin="talk", name="Room",
                                  surface="talk", surface_ref=ref).token
    if roster is not None:
        _sync_talk_roster(conn, config, ref, roster, baseline=True)
    return room


def roster_now(conn, config, *people, ref=REF):
    _sync_talk_roster(conn, config, ref, list(people), current=True)


def kept(config, surface, channel, user="alice", **kwargs):
    kwargs.setdefault("purpose", "alert")
    return [
        (d.surface, d.channel) for d in refuse_shared_rooms(
            config, user, [Destination(surface, channel)], **kwargs)
    ]


def left_web_room(config):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "Plans").token
        db.add_web_room_member(conn, room, "bob")
        db.drop_web_room_member(conn, room, "alice")
    return room


def left_talk_room(config):
    with db.get_db(config.db_path) as conn:
        room = talk_room(conn, config, [ALICE, BOT])
        roster_now(conn, config, ALICE, BOB, BOT)
        roster_now(conn, config, BOB, BOT)
        assert not db.room_is_shared(conn, room)
    return room


class TestARoomTheUserLeft:
    def test_a_web_room(self, config, caplog):
        room = left_web_room(config)
        with caplog.at_level(logging.WARNING):
            assert kept(config, "web", room) == []
        assert any("the user is not in it" in r.getMessage() for r in caplog.records)
        assert kept(config, "web", room, user="bob") == [("web", room)]
        assert notifications.send_notification(
            config, "alice", "disk full", surface=f"web:{room}") is False
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0

    def test_a_talk_room_for_alerts_log_and_briefing(self, config):
        config.users["alice"].alerts_channel = REF
        config.users["alice"].log_channel = REF
        room = left_talk_room(config)
        assert kept(config, "talk", REF) == []
        assert kept(config, "web", room) == []
        assert notifications.effective_log_destinations(config, "alice") == []
        assert notifications.send_notification(
            config, "alice", "disk full", purpose="alert") is False
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, user_id="alice", prompt="x", source_type="briefing",
                conversation_token=REF, output_target="talk"))
        assert resolve_delivery_plan(config, task, make_registry(config)) == []

    def test_the_room_the_task_ran_in_still_gets_its_answer(self, config):
        room = left_web_room(config)
        assert kept(config, "web", room, conversation_token=room) == [("web", room)]

    def test_coming_back_resumes_them_without_a_message(self, config):
        room = left_talk_room(config)
        with db.get_db(config.db_path) as conn:
            roster_now(conn, config, ALICE, BOT)
            assert not is_current_member(conn, room, "alice")
        assert kept(config, "talk", REF) == [("talk", REF)]


    @pytest.mark.parametrize("other", [BOB, {
        "actorType": "guests", "actorId": "g1", "displayName": "Visitor"}])
    def test_a_talk_room_left_before_rosters_were_kept(self, config, other):
        """The member row is all that is left of them, and the roster that was
        read since has somebody else on it."""
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, None)
            roster_now(conn, config, other, BOT)
            assert is_current_member(conn, room, "alice")
            assert not db.room_is_shared(conn, room)
        assert kept(config, "talk", REF) == []


class TestARoomTheUserIsIn:
    def test_a_member_from_web_of_a_talk_room(self, config):
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, [BOB, BOT], first="bob")
            db.add_web_room_member(conn, room, "alice")
            assert scopes.reads_room(conn, room, "alice")

    def test_a_room_istota_made_for_the_user(self, config):
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, [ALICE, BOT])
        assert kept(config, "talk", REF) == [("talk", REF)]
        assert kept(config, "web", room) == [("web", room)]

    def test_somebody_added_later_who_never_wrote(self, config):
        """The roster lists them as a guest until their first message."""
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, [BOB, BOT], first="bob")
            roster_now(conn, config, ALICE, BOB, BOT)
            roster_now(conn, config, ALICE, BOT)
            assert not is_current_member(conn, room, "alice")
            assert scopes.reads_room(conn, room, "alice")
            assert not scopes.reads_room(conn, room, "bob")
        assert kept(config, "talk", REF) == [("talk", REF)]

    def test_a_one_to_one_chat(self, config):
        with db.get_db(config.db_path) as conn:
            talk_room(conn, config, None)
        assert kept(config, "talk", REF) == [("talk", REF)]
        assert kept(config, "talk", REF, user="bob") == []

    @pytest.mark.parametrize("roster", [None, [ALICE, BOT]])
    def test_a_room_the_user_hid(self, config, roster):
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, roster)
            db.dismiss_room(conn, room, "alice")
        assert kept(config, "talk", REF) == [("talk", REF)]

    @pytest.mark.parametrize("roster", [None, [ALICE, BOT]])
    def test_a_room_hidden_when_hiding_took_the_membership(self, config, roster):
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, roster)
            db.remove_room_member(conn, room, "alice")
            db.dismiss_room(conn, room, "alice")
            assert not is_current_member(conn, room, "alice")
        assert kept(config, "talk", REF) == [("talk", REF)]
        assert kept(config, "talk", REF, user="bob") == []

    def test_a_roster_read_without_them_settles_such_a_room(self, config):
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, None)
            db.remove_room_member(conn, room, "alice")
            db.dismiss_room(conn, room, "alice")
            _sync_talk_roster(conn, config, REF, [BOT], baseline=True)
        assert kept(config, "talk", REF) == []

    def test_a_hidden_room_with_somebody_else_in_it_is_refused(self, config):
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, None)
            db.remove_room_member(conn, room, "alice")
            db.dismiss_room(conn, room, "alice")
            db.add_room_member(conn, room, "bob")
        assert kept(config, "talk", REF) == []

    def test_a_web_room(self, config):
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "Mine").token
        assert kept(config, "web", room) == [("web", room)]
        assert kept(config, "web", room, user="bob") == []

    @pytest.mark.parametrize("surface", ["sms", "whatsapp"])
    def test_a_private_phone_room(self, config, surface):
        with db.get_db(config.db_path) as conn:
            room = db.register_bound_room(
                conn, "alice", origin=surface, name="Phone",
                surface=surface, surface_ref="alice-chat").token
        assert kept(config, surface, "alice-chat") == [(surface, "alice-chat")]
        assert kept(config, "web", room) == [("web", room)]

    def test_a_token_the_registry_does_not_hold(self, config):
        assert kept(config, "talk", "opaque12") == [("talk", "opaque12")]

    def test_a_pinned_default_room(self, config):
        with db.get_db(config.db_path) as conn:
            talk_room(conn, config, [ALICE, BOT])
            conn.execute("INSERT INTO user_profiles (user_id, default_room) "
                         "SELECT 'alice', token FROM rooms")
        assert notifications.resolve_conversation_token(config, "alice") == REF
        assert kept(config, "talk", REF) == [("talk", REF)]

    def test_a_group_room_whose_group_no_longer_admits_them(self, config, monkeypatch):
        """A group's room follows its group, whatever a roster still says."""
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, [ALICE, BOT])
            db.remove_room_member(conn, room, "alice")
            assert scopes.reads_room(conn, room, "alice")
            monkeypatch.setattr(db, "is_group_owned_room", lambda _room: True)
            assert not scopes.reads_room(conn, room, "alice")


def briefing(room=REF, output="talk"):
    return BriefingConfig(name="morning", cron="* * * * *",
                          conversation_token=room, output=output)


def store(config, item):
    config.users["alice"].briefings = [item]
    user_briefings.ensure_briefing(
        config.db_path, user_id="alice", name=item.name, cron=item.cron,
        conversation_token=item.conversation_token, output=item.output)


def queued(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


class TestABriefing:
    @pytest.fixture(autouse=True)
    def _due(self, monkeypatch):
        monkeypatch.setattr(scheduler, "_is_stale_fire", lambda *a, **k: False)

    @pytest.mark.parametrize("channel", ["", REF])
    def test_one_in_a_room_the_user_left_is_not_queued(self, config, caplog, channel):
        """Not even in their own alerts channel, once they left it."""
        config.users["alice"].alerts_channel = channel
        left_talk_room(config)
        store(config, briefing())
        with caplog.at_level(logging.WARNING):
            assert scheduler.check_briefings(config.db_path, config) == []
        assert any("is not one of your rooms" in r.getMessage() for r in caplog.records)
        # The slot is spent, so the refusal is logged once for it.
        with db.get_db(config.db_path) as conn:
            assert db.get_briefing_last_run(conn, "alice", "morning")
            task_id, why = scheduler.run_briefing_now(conn, config, "alice", "morning")
        assert task_id is None
        assert why == f"Briefing 'morning' can't be queued: room '{REF}' is not one of your rooms"
        assert queued(config) == 0

    def test_a_target_the_user_left_is_not_queued(self, config):
        room = left_web_room(config)
        store(config, briefing(room="", output=f"web:{room}"))
        with db.get_db(config.db_path) as conn, pytest.raises(RouteRefused):
            scheduler._create_briefing_task(conn, config, "alice", config.users["alice"].briefings[0])

    def test_a_room_check_that_fails_refuses(self, config, monkeypatch):
        store(config, briefing())
        monkeypatch.setattr(scheduler, "refuse_unjoined_briefing",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("gone")))
        with db.get_db(config.db_path) as conn, pytest.raises(RouteRefused, match="OSError"):
            scheduler._create_briefing_task(conn, config, "alice", briefing())

    @pytest.mark.parametrize("setup", ["in it", "never wrote", "unregistered", "shared"])
    def test_one_in_a_room_the_user_is_in_is_queued(self, config, setup):
        with db.get_db(config.db_path) as conn:
            if setup == "in it":
                talk_room(conn, config, [ALICE, BOT])
            elif setup == "never wrote":
                talk_room(conn, config, [BOB, BOT], first="bob")
                roster_now(conn, config, ALICE, BOT)
            elif setup == "shared":
                talk_room(conn, config, [ALICE, BOB, BOT])
        store(config, briefing())
        assert len(scheduler.check_briefings(config.db_path, config)) == 1

    def test_the_settings_page_and_the_skill_say_why(self, config, monkeypatch):
        from istota.skills import briefings_config
        from istota.transport.route_checks import briefing_room_refusals
        left_talk_room(config)
        store(config, briefing())
        stored = user_briefings.get_briefing(config.db_path, "alice", "morning")
        why = f"room '{REF}' is not one of your rooms"
        assert briefing_room_refusals(config, "alice", [stored]) == {"morning": why}
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        view = briefings_config._schedule_view(config, stored, "UTC")
        assert (view["room_refused"], view["next_run"]) == (why, None)
        with db.get_db(config.db_path) as conn:
            roster_now(conn, config, ALICE, BOT)
        view = briefings_config._schedule_view(config, stored, "UTC")
        assert view["room_refused"] is None and view["next_run"]

    @pytest.mark.parametrize("output", ["web", "email"])
    def test_one_that_names_no_room_is_queued(self, config, output):
        store(config, briefing(room="", output=output))
        assert len(scheduler.check_briefings(config.db_path, config)) == 1


class TestAJobsOwnChannel:
    """A CRON.md job may name its owner's provisioned channels, which need not
    be registered. Once one is, being in it decides."""

    def test_left_is_refused_and_present_is_not(self, config):
        config.users["alice"].log_channel = REF
        with db.get_db(config.db_path) as conn:
            refuse_unjoined_rooms(conn, config, "alice", REF, f"talk:{REF}")
        left_talk_room(config)
        with db.get_db(config.db_path) as conn:
            with pytest.raises(RouteRefused):
                refuse_unjoined_rooms(conn, config, "alice", REF, "")
            roster_now(conn, config, ALICE, BOT)
            refuse_unjoined_rooms(conn, config, "alice", REF, f"talk:{REF}")

    def test_any_other_room_needs_a_member_row(self, config):
        """Without one the job would run with nothing of its owner's."""
        with db.get_db(config.db_path) as conn:
            room = talk_room(conn, config, [BOB, BOT], first="bob")
            roster_now(conn, config, ALICE, BOB, BOT)
            assert scopes.reads_room(conn, room, "alice")
            with pytest.raises(RouteRefused):
                refuse_unjoined_rooms(conn, config, "alice", REF, "")

    def test_another_unregistered_token_stays_refused(self, config):
        with db.get_db(config.db_path) as conn, pytest.raises(RouteRefused):
            refuse_unjoined_rooms(conn, config, "alice", "opaque12", "")
