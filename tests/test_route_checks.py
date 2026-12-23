"""Save-time route checks outside the web app (`transport/route_checks.py`).

The web profile PUT and the briefing POST reach these through thin wrappers in
`webui.app`, and their own tests are the check that the move changed nothing.
These cover the module directly, as the briefings_config skill calls it: with
`config` passed in rather than read from a module global, and with
`RouteRefused` telling a room or surface refusal from a malformed schedule.
"""

import pytest

from istota import db, user_briefings
from istota.config import Config, UserConfig
from istota.transport import route_checks
from istota.transport.route_checks import RouteRefused, validate_briefing_schedule


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return Config(
        db_path=path,
        users={
            "alice": UserConfig(alerts_channel="alerts-alice"),
            "bob": UserConfig(),
        },
    )


def _talk_room(config, ref, members, *, guest=False):
    with db.get_db(config.db_path) as conn:
        db.register_room(conn, ref, members[0], origin="talk", name=ref)
        db.add_room_binding(conn, ref, "talk", ref)
        for user_id in members:
            db.add_room_member(conn, ref, user_id)
            db.upsert_room_participant(conn, room_token=ref, surface="talk",
                                       surface_ref=user_id, kind="principal",
                                       user_id=user_id)
        if guest:
            db.upsert_room_participant(conn, room_token=ref, surface="talk",
                                       surface_ref="guest/max", kind="guest")


def _payload(**overrides):
    return {"name": "morning", "cron": "0 7 * * *", "output": "talk",
            "conversation_token": "alerts-alice", **overrides}


class TestValidateBriefingSchedule:
    def test_a_valid_schedule_comes_back_cleaned(self, config):
        cleaned = validate_briefing_schedule(
            config, _payload(name=" morning ", title=""), user_id="alice",
            name_required=True,
        )
        assert cleaned == {
            "name": "morning", "cron": "0 7 * * *", "title": "",
            "conversation_token": "alerts-alice", "output": "talk",
            "enabled": True,
        }

    def test_a_schedule_naming_no_output_goes_to_web_chat(self, config):
        # #1414: the one output every user of an install with a web app has.
        config.web.enabled = True
        cleaned = validate_briefing_schedule(
            config, {"name": "morning", "cron": "0 7 * * *"}, user_id="alice",
            name_required=True,
        )
        assert cleaned["output"] == "web"

    def test_a_schedule_naming_only_a_talk_room_goes_to_talk(self, config):
        config.web.enabled = True
        payload = _payload()
        del payload["output"]
        cleaned = validate_briefing_schedule(
            config, payload, user_id="alice", name_required=True,
        )
        assert cleaned["output"] == "talk"

    def test_an_upsert_naming_no_output_keeps_the_stored_one(self, config):
        config.web.enabled = True
        stored, _ = user_briefings.ensure_briefing(
            config.db_path, user_id="alice", name="morning", cron="0 7 * * *", output="email",
        )
        cleaned = validate_briefing_schedule(
            config, {"name": "morning", "cron": "0 8 * * *"}, user_id="alice",
            stored=stored, name_required=True,
        )
        assert cleaned["output"] == "email"

    def test_without_a_web_app_the_default_stays_talk(self, config):
        with pytest.raises(ValueError, match="conversation_token is required"):
            validate_briefing_schedule(
                config, {"name": "morning", "cron": "0 7 * * *"}, user_id="alice",
                name_required=True,
            )

    def test_a_member_room_is_accepted(self, config):
        _talk_room(config, "conv-team", ["alice"])
        validate_briefing_schedule(
            config, _payload(conversation_token="conv-team"), user_id="alice",
            name_required=True,
        )

    def test_a_token_the_user_is_not_in_is_refused(self, config):
        _talk_room(config, "conv-bob", ["bob"])
        with pytest.raises(RouteRefused, match="not one of your conversations"):
            validate_briefing_schedule(
                config, _payload(conversation_token="conv-bob"), user_id="alice",
                name_required=True,
            )

    def test_a_talk_leaf_the_user_is_not_in_is_refused(self, config):
        _talk_room(config, "conv-bob", ["bob"])
        with pytest.raises(RouteRefused, match="not one of your conversations"):
            validate_briefing_schedule(
                config, _payload(output="talk:conv-bob"), user_id="alice",
                name_required=True,
            )

    def test_a_shared_room_is_refused(self, config):
        _talk_room(config, "conv-family", ["alice"], guest=True)
        with pytest.raises(RouteRefused, match="shared with other people"):
            validate_briefing_schedule(
                config, _payload(conversation_token="conv-family"), user_id="alice",
                name_required=True,
            )

    def test_an_unknown_surface_is_refused(self, config):
        with pytest.raises(RouteRefused, match="unknown delivery surface: pigeon"):
            validate_briefing_schedule(
                config, _payload(output="pigeon"), user_id="alice",
                name_required=True,
            )

    def test_a_talk_output_with_no_token_is_not_a_route_refusal(self, config):
        with pytest.raises(ValueError, match="conversation_token is required") as exc:
            validate_briefing_schedule(
                config, _payload(conversation_token=""), user_id="alice",
                name_required=True,
            )
        assert not isinstance(exc.value, RouteRefused)

    @pytest.mark.parametrize("overrides, message", [
        ({"name": ""}, "name is required"),
        ({"cron": ""}, "cron is required"),
        ({"title": "x" * 201}, "200 characters"),
        ({"enabled": "yes"}, "enabled must be a boolean"),
    ])
    def test_a_malformed_schedule_is_a_plain_value_error(self, config, overrides, message):
        with pytest.raises(ValueError, match=message) as exc:
            validate_briefing_schedule(
                config, _payload(**overrides), user_id="alice", name_required=True,
            )
        assert not isinstance(exc.value, RouteRefused)

    def test_an_unchanged_stored_token_on_a_now_shared_room_is_accepted(self, config):
        _talk_room(config, "conv-family", ["alice"])
        user_briefings.ensure_briefing(
            config.db_path, user_id="alice", name="morning", cron="0 7 * * *",
            title="", conversation_token="conv-family", output="talk", enabled=True,
        )
        with db.get_db(config.db_path) as conn:
            db.upsert_room_participant(conn, room_token="conv-family", surface="talk",
                                       surface_ref="guest/max", kind="guest")
        stored = user_briefings.get_briefing(config.db_path, "alice", "morning")
        payload = _payload(conversation_token="conv-family", enabled=False)
        cleaned = validate_briefing_schedule(
            config, payload, user_id="alice", stored=stored, name_required=True,
        )
        assert cleaned["enabled"] is False
        with pytest.raises(RouteRefused, match="shared"):
            validate_briefing_schedule(
                config, payload, user_id="alice", stored=None, name_required=True,
            )


class TestTheBriefingCron:
    """ISSUE-1089: a cron the scheduler cannot evaluate was stored as given, and
    raised out of `check_briefings` for every user after the next restart."""

    @pytest.mark.parametrize("cron", ["every morning", "0 6 * *", "61 6 * * *", "0 0 31 2 *",
                                      "0 0 1 1 * 0 2001"])
    def test_a_cron_the_scheduler_cannot_run_is_refused(self, config, cron):
        with pytest.raises(ValueError, match="cron") as raised:
            validate_briefing_schedule(
                config, _payload(cron=cron), user_id="alice", name_required=True,
            )
        assert not isinstance(raised.value, RouteRefused)

    def test_an_unchanged_stored_cron_is_not_rejudged(self, config):
        # A row stored before the check can still be switched off or re-routed.
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO briefing_configs (user_id, name, cron_expression, "
                "conversation_token, components, output) "
                "VALUES ('alice', 'morning', '0 6 * *', 'alerts-alice', '{}', 'talk')"
            )
        stored = user_briefings.get_briefing(config.db_path, "alice", "morning")
        cleaned = validate_briefing_schedule(
            config, _payload(cron="0 6 * *", enabled=False), user_id="alice",
            stored=stored, name_required=True,
        )
        assert cleaned["cron"] == "0 6 * *" and cleaned["enabled"] is False


class TestTheFamily:
    def test_route_tokens_are_the_channels_plus_member_rooms(self, config):
        _talk_room(config, "conv-team", ["alice"])
        _talk_room(config, "conv-bob", ["bob"])
        assert route_checks.talk_route_tokens(config, "alice") == {
            "alerts-alice", "conv-team",
        }

    def test_no_config_checks_nothing(self):
        route_checks.validate_talk_route_token(None, "conv-anything", "alice")
        route_checks.validate_descriptor_rooms(None, "web:room-anything", "alice")

    def test_a_web_room_the_user_is_not_in_is_refused(self, config):
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "bob", "bobs")
        with pytest.raises(ValueError, match="is not one of your rooms"):
            route_checks.validate_descriptor_rooms(config, f"web:{room.token}", "alice")


class TestDeliverableSurfaces:
    """What a page may offer a user as a destination (#1414)."""

    def test_nothing_set_up_leaves_web_chat(self, config):
        config.email.enabled = True
        config.talk.enabled = True
        config.nextcloud.url = ""
        assert route_checks.deliverable_surfaces(config, "alice") == ["web"]

    def test_each_surface_the_user_has_is_listed(self, config, monkeypatch):
        from istota.credentials import store

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        store.set_secret(config.db_path, "alice", "ntfy", "topic", "alice-topic")
        config.email.enabled = True
        config.users["alice"].email_addresses = ["alice@example.com"]
        config.talk.enabled = True
        config.nextcloud.url = "https://cloud.example.com"

        assert route_checks.deliverable_surfaces(config, "alice") == [
            "email", "ntfy", "talk", "web"]
        # Bob has no topic and no address. Talk needs no channel of his: the
        # room is picked beside it.
        assert route_checks.deliverable_surfaces(config, "bob") == ["talk", "web"]

    def test_looking_does_not_mark_the_topic_as_used(self, config, monkeypatch):
        from istota.credentials import store

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        store.set_secret(config.db_path, "alice", "ntfy", "topic", "alice-topic")
        assert "ntfy" in route_checks.deliverable_surfaces(config, "alice")
        with db.get_db(config.db_path) as conn:
            row = conn.execute("SELECT last_accessed_at FROM secrets").fetchone()
        assert row[0] is None

    def test_a_probe_that_raises_drops_its_surface_alone(self, config, monkeypatch):
        from istota.notifications import delivery

        real = delivery.is_channel_configured

        def probe(cfg, user_id, surface):
            if surface == "email":
                raise RuntimeError("store unreadable")
            return real(cfg, user_id, surface)

        config.email.enabled = True
        config.users["alice"].email_addresses = ["alice@example.com"]
        monkeypatch.setattr(delivery, "is_channel_configured", probe)
        assert route_checks.deliverable_surfaces(config, "alice") == ["web"]
