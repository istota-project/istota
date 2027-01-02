"""Profile reconciliation through the real framework store and CLI."""

import json

import pytest

from istota import cli, db, user_profiles
from istota.lib import toml_write
from istota.settings_plan import engine
from istota.settings_plan.schema import parse_plan


@pytest.fixture
def install(tmp_path):
    database = tmp_path / "framework.db"
    db.init_db(database)
    config = tmp_path / "config.toml"
    config.write_text(toml_write.dumps({"db_path": str(database)}))
    return config, database


def preview(install, declarations, **options):
    context = engine.Context(install[0])
    operations = engine.build_plan(parse_plan({"users": declarations}), context, engine.Options(**options))
    return context, operations


def test_profile_preview_apply_and_second_apply_are_read_only_when_unchanged(install):
    config, database = install
    before = database.read_bytes()
    users = {"alice": {"profile": {"display_name": "Alice", "timezone": "Europe/Lisbon"}}}
    context, operations = preview(install, users, dry_run=True)
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 2 and result.restart_required
    assert database.read_bytes() == before
    assert context.config.users["alice"].timezone == "Europe/Lisbon"
    context, operations = preview(install, users)
    assert engine.execute_plan(operations, context).exit_code == 2
    before = database.read_bytes()
    context, operations = preview(install, users)
    assert engine.execute_plan(operations, context).exit_code == 0
    assert database.read_bytes() == before
    assert user_profiles.get_profile(database, "alice").display_name == "Alice"


def test_snapshot_defaults_reset_destination_and_preserve_consent_and_locks(install):
    from istota.settings_plan.profiles import snapshot_profile
    from istota.settings_plan.schema import PROFILE_FIELDS

    _, database = install
    user_profiles.provision_user(database, "alice", {"display_name": "Old", "disabled_modules": ["health"],
                                "max_background_workers": 4, "briefing_email_html": False}, mode="managed")
    user_profiles.update_profile(database, "alice", google_scopes={"gmail": "readonly"})
    desired = snapshot_profile(user_profiles.UserProfile("alice"))
    assert set(desired["profile"]) == set(PROFILE_FIELDS)
    assert desired["profile_mode"] == "update"
    assert "google_scopes" not in desired["profile"] and "enrollment" not in desired
    with db.get_db(database) as conn:
        locks = user_profiles.managed_fields(conn, "alice")
    context, operations = preview(install, {"alice": desired})
    assert engine.execute_plan(operations, context).exit_code == 2
    profile = user_profiles.get_profile(database, "alice")
    assert profile.display_name == "" and profile.disabled_modules == []
    assert profile.max_background_workers == 0 and profile.briefing_email_html is True
    assert profile.google_scopes == {"gmail": "readonly"}
    with db.get_db(database) as conn:
        assert user_profiles.managed_fields(conn, "alice") == locks
    context, operations = preview(install, {"alice": snapshot_profile(profile)})
    assert engine.execute_plan(operations, context).exit_code == 0


def test_managed_and_seed_metadata_do_not_report_settings_changes(install):
    _, database = install
    user_profiles.provision_user(database, "alice", {"display_name": "Alice"})
    context, operations = preview(install, {"alice": {"profile_mode": "managed", "profile": {"display_name": "Alice"}}})
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 0 and not result.restart_required
    with db.get_db(database) as conn:
        assert user_profiles.managed_fields(conn, "alice") == {"display_name"}
    context, operations = preview(install, {"alice": {"profile_mode": "seed", "profile": {"display_name": "Ignored"}}})
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 0 and not result.restart_required
    assert context.profiles["alice"].display_name == "Alice"
    with db.get_db(database) as conn:
        assert user_profiles.managed_fields(conn, "alice") == set()


@pytest.mark.parametrize("profile", [
    {"timezone": "Unknown/Zone"}, {"max_foreground_workers": -1},
    {"disabled_skills": ["nonexistent-skill"]}, {"disabled_modules": ["nonexistent-module"]},
    {"relay_delivery": "unsupported"}, {"calendar_delivery": "both"},
    {"routing": {"invalid-purpose": "email"}},
    {"default_destination": "unknown_surface"},
])
def test_invalid_later_user_refuses_the_whole_plan(install, profile):
    _, database = install
    before = database.read_bytes()
    with pytest.raises(engine.ExecutionError):
        preview(install, {"alice": {"profile": {"display_name": "Alice"}}, "bob": {"profile": profile}})
    assert database.read_bytes() == before


@pytest.mark.parametrize("field,value", [("email_addresses", ["alice@example.com"]), ("sms_phone_number", "+12025550123")])
def test_conflicts_between_new_users_are_preflight_errors(install, field, value):
    _, database = install
    before = database.read_bytes()
    with pytest.raises(engine.ExecutionError, match="identity_conflict"):
        preview(install, {"alice": {"profile": {field: value}}, "bob": {"profile": {field: value}}})
    assert database.read_bytes() == before


def test_existing_login_identity_is_not_claimable(install):
    from istota.webui.auth import upsert_identity

    _, database = install
    with db.get_db(database) as conn:
        upsert_identity(database, "bob", "bob@example.com", conn=conn, create_profile=True)
    with pytest.raises(engine.ExecutionError, match="profile_refused"):
        preview(install, {"alice": {"profile": {"email_addresses": ["BOB@example.com"]}}})
    assert user_profiles.get_profile(database, "alice") is None


@pytest.mark.parametrize("field,value", [("default_room", "private-bob"), ("default_destination", "web:private-bob"),
                                         ("log_channel", "talk-bob"), ("routing", {"briefing": "talk:talk-bob"})])
def test_destinations_cannot_use_another_users_room(install, field, value):
    _, database = install
    with db.get_db(database) as conn:
        db.register_room(conn, "private-bob", "bob", origin="web")
        db.add_room_binding(conn, "private-bob", "talk", "talk-bob")
    with pytest.raises(engine.ExecutionError, match="validation_error"):
        preview(install, {"alice": {"profile": {field: value}}})


@pytest.mark.parametrize("surface", ["web", "room"])
def test_private_room_destination_succeeds_but_shared_or_revoked_room_fails(install, surface):
    _, database = install
    with db.get_db(database) as conn:
        db.register_room(conn, "private-alice", "alice", origin="web")
    desired = {"alice": {"profile": {"default_destination": surface + ":private-alice"}}}
    context, operations = preview(install, desired)
    with db.get_db(database) as conn:
        db.add_room_member(conn, "private-alice", "bob")
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 1 and result.errors[0]["code"] == "state_changed"
    assert user_profiles.get_profile(database, "alice") is None
    with pytest.raises(engine.ExecutionError, match="validation_error"):
        preview(install, desired)


def test_stale_profile_refuses_but_runtime_timestamp_does_not(install):
    _, database = install
    user_profiles.provision_user(database, "alice", {"display_name": "Original"})
    desired = {"alice": {"profile": {"display_name": "Planned"}}}
    context, operations = preview(install, desired)
    user_profiles.update_profile(database, "alice", timezone="Europe/Lisbon")
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 1 and result.errors[0]["code"] == "state_changed"
    assert user_profiles.get_profile(database, "alice").display_name == "Original"
    context, operations = preview(install, desired)
    with db.get_db(database) as conn:
        conn.execute("UPDATE user_profiles SET updated_at = '2000-01-01' WHERE user_id = 'alice'")
    assert engine.execute_plan(operations, context).exit_code == 2


def test_enrollment_changes_use_shared_cleanup_and_omit_private_report_values(install):
    from istota.settings_plan.report import result_document

    _, database = install
    user_profiles.provision_user(database, "alice", {}, whatsapp_op="set", whatsapp_number="+12025550123")
    with db.get_db(database) as conn:
        conn.execute("UPDATE whatsapp_user_bindings SET jid = 'old-id', last_user_message_at = '2000-01-01' WHERE user_id = 'alice'")
    desired = {"alice": {"enrollment": {"number": "+12025550124", "bsuid": "new-id"}}}
    context, operations = preview(install, desired)
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 2 and result.restart_required
    assert "new-id" not in json.dumps(result_document(result))
    with db.get_db(database) as conn:
        binding = db.get_whatsapp_binding(conn, "alice")
        assert binding.bootstrap_phone_number == "+12025550124"
        assert not binding.jid and binding.last_user_message_at is None
    context, operations = preview(install, desired)
    assert engine.execute_plan(operations, context).exit_code == 0
    context, operations = preview(install, {"alice": {"enrollment": {"clear": True}}})
    assert engine.execute_plan(operations, context).exit_code == 2
    with db.get_db(database) as conn:
        assert db.get_whatsapp_binding(conn, "alice") is None


def test_seed_fills_only_empty_phone_identities(install):
    _, database = install
    user_profiles.provision_user(database, "alice", {"timezone": "Europe/Lisbon"}, mode="managed")
    context, operations = preview(install, {"alice": {"profile_mode": "seed", "profile": {
        "timezone": "UTC", "sms_phone_number": "+12025550123"}, "enrollment": {"number": "+12025550124"}}})
    assert context.config.users["alice"].timezone == "Europe/Lisbon"
    assert engine.execute_plan(operations, context).exit_code == 2
    assert user_profiles.get_profile(database, "alice").sms_phone_number == "+12025550123"


def test_cli_profile_apply_reports_change_then_noop(install, tmp_path, monkeypatch, capsys):
    config, database = install
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"users": {"alice": {"profile": {"display_name": "Alice"}}}}))
    for expected in (2, 0):
        monkeypatch.setattr("sys.argv", ["istota", "-c", str(config), "apply", "-f", str(plan), "--format", "json"])
        code = 0
        try:
            cli.main()
        except SystemExit as exc:
            code = exc.code
        assert code == expected
        report = json.loads(capsys.readouterr().out)
        assert report["restart_required"] is (expected == 2)


def test_new_user_for_another_section_is_prospective_before_adapter(install):
    context = engine.Context(install[0])
    seen = []
    context.planners["resources"] = lambda plan, user, context, options: seen.append(context.config.users[user].display_name)
    operations = engine.build_plan(parse_plan({"users": {"alice": {"resources": []}}}), context, engine.Options())
    assert seen == ["alice"]
    assert engine.execute_plan(operations, context).exit_code == 2


def test_empty_timezone_is_stored_as_never_chosen_without_perpetual_drift(install):
    """#978: '' clears the zone back to never chosen, and a second apply has
    nothing to do. Readers still run the user on UTC."""
    from istota.settings_plan.profiles import snapshot_profile

    _, database = install
    user_profiles.provision_user(database, "alice", {"timezone": "Europe/Lisbon"})
    desired = {"alice": {"profile": {"timezone": ""}}}
    for expected in (2, 0):
        context, operations = preview(install, desired)
        assert engine.execute_plan(operations, context).exit_code == expected
    profile = user_profiles.get_profile(database, "alice")
    assert profile.timezone == ""
    assert snapshot_profile(profile)["profile"]["timezone"] == ""
    assert context.config.resolve_user_timezone("alice") == "UTC"


def test_identity_claimed_after_preview_refuses_without_creating_user(install):
    _, database = install
    context, operations = preview(install, {"alice": {"profile": {"email_addresses": ["shared@example.com"]}}})
    user_profiles.provision_user(database, "bob", {"email_addresses": ["shared@example.com"]})
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 1 and result.errors[0]["code"] == "state_changed"
    assert user_profiles.get_profile(database, "alice") is None


def test_profile_and_managed_fields_rollback_together(install):
    _, database = install
    user_profiles.provision_user(database, "alice", {"display_name": "Original"})
    context, operations = preview(install, {"alice": {"profile_mode": "managed", "profile": {"display_name": "New"}}})
    with db.get_db(database) as conn:
        conn.execute("CREATE TRIGGER refuse_management BEFORE INSERT ON user_profile_managed_fields BEGIN SELECT RAISE(ABORT, 'failure'); END")
    result = engine.execute_plan(operations, context)
    assert result.exit_code == 1 and not result.changed
    assert user_profiles.get_profile(database, "alice").display_name == "Original"


def test_selected_users_do_not_validate_unselected_destinations(install):
    context, operations = preview(install, {"alice": {"profile": {"default_room": "absent"}}, "bob": {}}, users=["bob"])
    assert set(context.profiles) == {"bob"}
    assert engine.execute_plan(operations, context).exit_code == 2


@pytest.mark.parametrize("enabled", [True, False])
def test_nav_badge_preference_snapshot_apply(install, enabled):
    from istota.settings_plan.profiles import snapshot_profile

    _, database = install
    desired = snapshot_profile(user_profiles.UserProfile("alice", show_nav_unread_badges=enabled))
    assert desired["profile"]["show_nav_unread_badges"] is enabled
    context, operations = preview(install, {"alice": desired})
    assert engine.execute_plan(operations, context).exit_code == 2
    assert user_profiles.get_profile(database, "alice").show_nav_unread_badges is enabled
    context, operations = preview(install, {"alice": desired})
    assert engine.execute_plan(operations, context).exit_code == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_chat_read_on_view_snapshot_apply(install, enabled):
    from istota.settings_plan.profiles import snapshot_profile

    _, database = install
    assert snapshot_profile(user_profiles.UserProfile("alice"))["profile"]["chat_read_on_view"] is True
    desired = snapshot_profile(user_profiles.UserProfile("alice", chat_read_on_view=enabled))
    assert desired["profile"]["chat_read_on_view"] is enabled
    context, operations = preview(install, {"alice": {"profile": {"chat_read_on_view": enabled}}})
    engine.execute_plan(operations, context)
    assert user_profiles.get_profile(database, "alice").chat_read_on_view is enabled
    context, operations = preview(install, {"alice": desired})
    engine.execute_plan(operations, context)
    context, operations = preview(install, {"alice": desired})
    assert engine.execute_plan(operations, context).exit_code == 0


@pytest.mark.parametrize("field,value", [
    ("answer_unknown_senders", "on"), ("correspondent_user_md", "on"), ("mail_model", "fast:low"),
])
def test_correspondence_settings_snapshot_apply(install, field, value):
    from istota.settings_plan.profiles import snapshot_profile

    _, database = install
    assert snapshot_profile(user_profiles.UserProfile("alice"))["profile"][field] == ""
    desired = snapshot_profile(user_profiles.UserProfile("alice", **{field: value}))
    assert desired["profile"][field] == value
    context, operations = preview(install, {"alice": desired})
    assert engine.execute_plan(operations, context).exit_code == 2
    assert getattr(user_profiles.get_profile(database, "alice"), field) == value
    context, operations = preview(install, {"alice": desired})
    assert engine.execute_plan(operations, context).exit_code == 0


@pytest.mark.parametrize("field", ["answer_unknown_senders", "correspondent_user_md"])
def test_correspondence_settings_plan_refuses_another_value(install, field):
    _, database = install
    before = database.read_bytes()
    with pytest.raises(engine.ExecutionError):
        preview(install, {"alice": {"profile": {field: "true"}}})
    assert database.read_bytes() == before


@pytest.fixture
def admins(tmp_path, monkeypatch):
    path = tmp_path / "admins"
    path.write_text("dana\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(path))


def test_answers_to_snapshot_apply_with_a_keeper_from_the_same_plan(install, admins):
    from istota.settings_plan.profiles import snapshot_profile

    _, database = install
    snapshot = snapshot_profile(user_profiles.UserProfile("desk"))["profile"]
    assert (snapshot["answers_to"], snapshot["send_from_own_address"]) == ("", False)
    # `desk` is planned and written before the keeper it names.
    declared = {"desk": {"profile": {"answers_to": "user:wren", "send_from_own_address": True}}, "wren": {"profile": {"display_name": "Wren"}}}
    context, operations = preview(install, declared)
    assert engine.execute_plan(operations, context).exit_code == 2
    desk = user_profiles.get_profile(database, "desk")
    assert (desk.answers_to, desk.send_from_own_address) == ("user:wren", True)
    context, operations = preview(install, {"desk": snapshot_profile(desk)})
    assert engine.execute_plan(operations, context).exit_code == 0


@pytest.mark.parametrize(("user", "fields", "refused"), [
    ("desk", {"answers_to": "user:nobody"}, "answers_to"),
    ("desk", {"answers_to": "user:alice", "answers_to_room": "tok"}, "answers_to_room"),
    ("dana", {"answers_to": "user:alice"}, "answers_to"),
])
def test_answers_to_plan_refusal_names_the_field(install, admins, user, fields, refused):
    _, database = install
    user_profiles.provision_user(database, "alice", {})
    before = database.read_bytes()
    with pytest.raises(engine.ExecutionError) as raised:
        preview(install, {user: {"profile": fields}})
    assert raised.value.path == ["users", user, "profile", refused]
    assert database.read_bytes() == before


def test_a_stored_answers_to_counts_users_the_config_file_does_not_list(install, admins):
    _, database = install
    user_profiles.provision_user(database, "alice", {})
    context, operations = preview(install, {"desk": {"profile": {"answers_to": "user:alice"}}})
    assert engine.execute_plan(operations, context).exit_code == 2
    assert user_profiles.get_profile(database, "desk").answers_to == "user:alice"


def test_chat_read_on_view_plan_rejects_a_non_boolean():
    from istota.settings_plan.schema import SchemaError
    with pytest.raises(SchemaError):
        parse_plan({"users": {"alice": {"profile": {"chat_read_on_view": "yes"}}}})


def test_push_preferences_plan_and_snapshot_preserve_booleans(install):
    from istota.settings_plan.profiles import snapshot_profile
    fields = {"push_inbox_categories": {"confirmation": False}, "push_chat_alerts": "off", "push_preview": False}
    context, operations = preview(install, {"alice": {"profile": fields}})
    assert engine.execute_plan(operations, context).exit_code == 2
    profile = user_profiles.get_profile(install[1], "alice")
    assert profile.push_inbox_categories == {"confirmation": False}
    context, operations = preview(install, {"alice": snapshot_profile(profile)})
    assert engine.execute_plan(operations, context).exit_code == 0


@pytest.mark.parametrize("value", [{"confirmation": "false"}, {"unknown": False}, []])
def test_push_category_plan_rejects_invalid_values(value):
    from istota.settings_plan.schema import SchemaError
    with pytest.raises(SchemaError):
        parse_plan({"users": {"alice": {"profile": {"push_inbox_categories": value}}}})


def _plan_notices(database, user):
    with db.get_db(database) as conn:
        return [dict(zip(("source", "dedup_key", "title", "body"), row)) for row in conn.execute(
            "SELECT source, dedup_key, title, body FROM notifications WHERE user_id = ?", (user,))]


def _handoffs(database):
    from istota.notifications.store import HANDOFF_NAMESPACE

    with db.get_db(database) as conn:
        return conn.execute("SELECT COUNT(*) FROM shared_kv WHERE namespace = ?", (HANDOFF_NAMESPACE,)).fetchone()[0]


def test_an_apply_that_changes_an_existing_profile_tells_the_user(install):
    """ISSUE-1003: a stale snapshot plan put back a timezone the travel follow had
    set, and switched the follow off, and nobody was told."""
    _, database = install
    user_profiles.provision_user(database, "alice", {"display_name": "Alice", "timezone": "Europe/Warsaw",
                                                     "timezone_follow_location": True})
    plan = {"alice": {"profile": {"display_name": "Alice", "timezone": "America/Los_Angeles",
                                  "timezone_follow_location": False}}}
    context, operations = preview(install, plan, dry_run=True)
    engine.execute_plan(operations, context)
    assert _plan_notices(database, "alice") == []

    context, operations = preview(install, plan)
    assert engine.execute_plan(operations, context).exit_code == 2
    [notice] = _plan_notices(database, "alice")
    assert notice["source"] == "admin_profile_change"
    assert notice["dedup_key"] == "plan:timezone+timezone_follow_location"
    assert "timezone and travel timezone setting" in notice["body"]
    # The push follows alert routing, which can reach a shared room: names only.
    assert "Los_Angeles" not in notice["body"] and "Warsaw" not in notice["body"]
    assert _handoffs(database) == 1

    context, operations = preview(install, plan)
    assert engine.execute_plan(operations, context).exit_code == 0
    assert len(_plan_notices(database, "alice")) == 1


def test_a_managed_apply_says_the_fields_are_now_locked(install):
    _, database = install
    user_profiles.provision_user(database, "alice", {"timezone": "Europe/Warsaw"})
    context, operations = preview(install, {"alice": {"profile_mode": "managed",
                                                      "profile": {"timezone": "America/Los_Angeles"}}})
    assert engine.execute_plan(operations, context).exit_code == 2
    [notice] = _plan_notices(database, "alice")
    assert "Settings no longer changes them" in notice["body"]
    assert "set them again" not in notice["body"]


def test_a_seed_apply_that_fills_an_empty_field_sends_no_notice(install):
    _, database = install
    user_profiles.provision_user(database, "alice", {"display_name": "Alice"})
    context, operations = preview(install, {"alice": {"profile_mode": "seed",
                                                      "profile": {"sms_phone_number": "+12025550123"}}})
    assert engine.execute_plan(operations, context).exit_code == 2
    assert user_profiles.get_profile(database, "alice").sms_phone_number == "+12025550123"
    assert _plan_notices(database, "alice") == []
    assert _handoffs(database) == 0


def test_an_apply_that_creates_a_profile_sends_no_notice(install):
    _, database = install
    context, operations = preview(install, {"bob": {"profile": {"timezone": "Europe/Lisbon"}}})
    assert engine.execute_plan(operations, context).exit_code == 2
    assert _plan_notices(database, "bob") == []
    assert _handoffs(database) == 0


def test_every_plan_profile_field_has_words_for_the_notice():
    from istota.notifications.resolvers import admin_profile_change
    from istota.settings_plan.schema import PROFILE_FIELDS

    assert set(PROFILE_FIELDS) | {"enrollment"} == set(admin_profile_change.PLAN_FIELDS)
