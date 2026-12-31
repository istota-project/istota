"""The per-user widening of what a weak-surface (SMS) turn keeps (#1127, Stage 2):
the column, the profile field, the refused list, the self PUT and the admin
PATCH, the settings plan, and the one reader `reach_for_task` asks.

Through the real stores and the real HTTP seam. Modelled on
`test_correspondent_scopes_setting.py`; unlike that setting, a user may widen
their own.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from types import SimpleNamespace

import pytest

from istota import cli, db, user_profiles
from istota.executor import _weak_turn_line
from istota.lib import toml_write
from istota.rooms import scopes
from istota.settings_plan import engine
from istota.settings_plan.schema import parse_plan
from istota.transport.sms import sms_conversation_token

from .test_admin_user_api import URL as ADMIN_URL
from .test_admin_user_api import client, configured, session  # noqa: F401 -- shared web fixtures

SCOPES_LOGGER = "istota.rooms.scopes"
REFUSED = [
    "files", "memory", "recall", "memory_search", "developer", "devbox", "email",
    "google_workspace", "wallet", "location", "schedules", "reminders",
    "heartbeat", "tasks", "kv", "scripts", "briefings", "briefings_config",
    "network_access",
]
DEFAULT = {"assignment", "calendar", "markets", "skills", "transcribe", "whisper", "webui"}
INDEX = {
    name: SimpleNamespace(shared_room="private")
    for name in (*DEFAULT, "browse", "relay", "email", "wallet", "location", "kv")
}
PROFILE_URL = "/istota/api/settings/profile"


@pytest.fixture
def install(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    (tmp_path / "admins").write_text("alice\n")
    database = tmp_path / "framework.db"
    db.init_db(database)
    config = tmp_path / "config.toml"
    config.write_text(toml_write.dumps({
        "db_path": str(database), "workspace_path": str(tmp_path / "workspace"),
        "temp_dir": str(tmp_path / "temp"), "default_briefings": [],
        "briefings": {"shared_blocks": []},
    }))
    return config, database


@pytest.fixture(autouse=True)
def _warnings_start_fresh(monkeypatch):
    monkeypatch.setattr(scopes, "_warned_scope_names", set())


def _stored(database, user="alice"):
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT weak_turn_scopes FROM user_profiles WHERE user_id = ?", (user,),
        ).fetchone()
    return row[0] if row else None


def _hand_write(database, raw, user="alice"):
    user_profiles.ensure_profile(database, user)
    with sqlite3.connect(database) as conn:
        conn.execute(
            "UPDATE user_profiles SET weak_turn_scopes = ? WHERE user_id = ?", (raw, user),
        )


def _allowance(database, user="alice", index=INDEX):
    with db.get_db(database) as conn:
        return scopes.weak_turn_scopes(conn, user, skill_index=index)


def _sms_reach(database, user="alice", index=INDEX):
    with db.get_db(database) as conn:
        task_id = db.create_task(
            conn, prompt="what is on tomorrow?", user_id=user, source_type="sms",
            conversation_token=sms_conversation_token(user),
        )
        task = db.get_task(conn, task_id)
        return task, scopes.reach_for_task(conn, task, skill_index=index)


def _invoke(monkeypatch, capsys, config, *arguments):
    monkeypatch.setattr("sys.argv", ["istota", "-c", str(config), *map(str, arguments)])
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    output = capsys.readouterr()
    return code, output.out, output.err


def _preview(install, profile):
    context = engine.Context(install[0])
    plan = parse_plan({"users": {"alice": {"profile": profile}}})
    return context, engine.build_plan(plan, context, engine.Options())


class TestTheRefusedList:
    def test_it_is_the_list_the_spec_fixes(self):
        assert set(user_profiles.WEAK_TURN_REFUSED_SCOPES) == set(REFUSED)

    def test_no_default_scope_is_on_it(self):
        assert not DEFAULT & set(user_profiles.WEAK_TURN_REFUSED_SCOPES)

    def test_a_user_and_an_admin_both_write_it(self):
        assert "weak_turn_scopes" in user_profiles.SELF_EDITABLE_FIELDS
        assert "weak_turn_scopes" in user_profiles.ADMIN_EDITABLE_FIELDS


class TestTheMigration:
    def test_it_is_idempotent_and_leaves_old_rows_null(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        with sqlite3.connect(database) as conn:
            conn.execute("ALTER TABLE user_profiles DROP COLUMN weak_turn_scopes")
        db.init_db(database)
        db.init_db(database)
        with sqlite3.connect(database) as conn:
            db._migrate_weak_turn_scopes(conn)
        assert _stored(database) is None
        assert user_profiles.get_profile(database, "alice").weak_turn_scopes == []
        assert _allowance(database) == DEFAULT

    def test_a_row_written_before_the_migration_ran_passes_the_strict_read(self, install):
        _, database = install
        _hand_write(database, None)
        with sqlite3.connect(database) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM user_profiles").fetchone()
        assert user_profiles._row_to_profile(row, strict=True).weak_turn_scopes == []


class TestTheProfileStore:
    @pytest.mark.parametrize("name", REFUSED)
    def test_no_writer_can_store_a_refused_name(self, install, name):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        with pytest.raises(ValueError, match=name):
            user_profiles.update_profile(database, "alice", weak_turn_scopes=[name])
        with pytest.raises(ValueError, match=name):
            user_profiles.upsert_profile(
                database,
                user_profiles.UserProfile(user_id="alice", weak_turn_scopes=[name]),
            )
        assert not _stored(database) or json.loads(_stored(database)) == []

    @pytest.mark.parametrize("value", ["browse", ["browse", 3], {"browse": True}])
    def test_a_value_that_is_not_a_list_of_strings_is_refused(self, value):
        with pytest.raises(ValueError, match="weak_turn_scopes"):
            user_profiles.validate_weak_turn_scopes(value)

    def test_a_widenable_name_is_stored(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", weak_turn_scopes=["browse", "relay"])
        assert json.loads(_stored(database)) == ["browse", "relay"]
        assert user_profiles.get_profile(database, "alice").weak_turn_scopes == ["browse", "relay"]

    def test_the_correspondent_setting_is_its_own(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", weak_turn_scopes=["browse"])
        assert user_profiles.get_profile(database, "alice").correspondent_scopes == []
        with db.get_db(database) as conn:
            assert "browse" not in scopes.correspondent_scopes(conn, "alice", skill_index=INDEX).scopes


class TestTheReader:
    def test_it_adds_the_widening(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", weak_turn_scopes=["browse"])
        assert _allowance(database) == DEFAULT | {"browse"}

    def test_another_users_row_does_not_apply(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "bob")
        user_profiles.update_profile(database, "bob", weak_turn_scopes=["browse"])
        assert _allowance(database) == DEFAULT

    def test_an_unknown_name_is_dropped_with_one_warning(self, install, caplog):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", weak_turn_scopes=["removed-skill"])
        with caplog.at_level(logging.WARNING, logger=SCOPES_LOGGER):
            first = _allowance(database)
            _allowance(database)
        assert first == DEFAULT
        assert len([r for r in caplog.records if "removed-skill" in r.getMessage()]) == 1

    def test_web_is_not_a_token_here(self, install):
        _, database = install
        _hand_write(database, json.dumps(["web"]))
        assert _allowance(database) == DEFAULT

    @pytest.mark.parametrize("name", REFUSED)
    def test_a_refused_name_in_a_hand_edited_row_is_dropped_with_a_warning(
        self, install, caplog, name,
    ):
        _, database = install
        _hand_write(database, json.dumps([name, "browse"]))
        index = {**INDEX, name: SimpleNamespace(shared_room="private")}
        with caplog.at_level(logging.WARNING, logger=SCOPES_LOGGER):
            first = _allowance(database, index=index)
            _allowance(database, index=index)
        assert name not in first and "browse" in first
        assert len([r for r in caplog.records if repr(name) in r.getMessage()]) == 1

    @pytest.mark.parametrize("raw", ['"browse"', '{"browse": 1}', "not json", '["browse", 3]', "null"])
    def test_a_stored_value_that_is_not_a_list_of_strings_reads_empty(self, install, caplog, raw):
        _, database = install
        _hand_write(database, raw)
        with caplog.at_level(logging.WARNING, logger="istota.user_profiles"):
            allowance = _allowance(database)
        assert allowance == DEFAULT
        assert [r for r in caplog.records if "weak_turn_scopes" in r.getMessage()]

    def test_a_database_without_the_column_reads_the_default(self, tmp_path, caplog):
        conn = sqlite3.connect(tmp_path / "old.db")
        conn.execute("CREATE TABLE user_profiles (user_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO user_profiles VALUES ('alice')")
        with caplog.at_level(logging.WARNING, logger="istota.user_profiles"):
            allowance = scopes.weak_turn_scopes(conn, "alice", skill_index=INDEX)
        conn.close()
        assert allowance == DEFAULT
        assert caplog.records


class TestTheReach:
    def test_a_widened_scope_is_not_withheld_on_an_sms_turn(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", weak_turn_scopes=["browse"])
        _, reach = _sms_reach(database)
        assert reach.weak
        assert "browse" not in reach.withheld
        assert {"email", "wallet", "relay", "files", "memory"} <= reach.withheld
        # Still the weak posture: nothing widened gives back the vault or the profile.
        assert reach.restricted and reach.isolated_browser

    def test_the_prompt_line_names_the_widened_scope(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", weak_turn_scopes=["browse", "relay"])
        task, reach = _sms_reach(database)
        line = _weak_turn_line(task, reach)
        assert "You can also use: browse, relay." in line

    def test_control_with_no_widening_the_line_names_nothing_extra(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        task, reach = _sms_reach(database)
        assert "You can also use" not in _weak_turn_line(task, reach)
        assert "browse" in reach.withheld

    def test_a_whatsapp_turn_ignores_the_setting(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", weak_turn_scopes=["browse"])
        with db.get_db(database) as conn:
            task_id = db.create_task(
                conn, prompt="hi", user_id="alice", source_type="web",
            )
            reach = scopes.reach_for_task(conn, db.get_task(conn, task_id), skill_index=INDEX)
        assert not reach.weak and reach.withheld == frozenset()


def _web_profile(configured, user_id):  # noqa: F811
    return user_profiles.get_profile(configured._config.db_path, user_id)


class TestTheSelfPut:
    async def test_a_user_widens_their_own(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"weak_turn_scopes": ["browse"]})
        assert response.status_code == 200, response.text
        assert _web_profile(configured, "bob").weak_turn_scopes == ["browse"]

    @pytest.mark.parametrize("name", ["email", "files", "reminders", "wallet"])
    async def test_a_refused_name_is_refused_and_named(self, client, configured, name):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(
            PROFILE_URL, json={"weak_turn_scopes": ["browse", name]},
        )
        assert response.status_code == 400
        assert name in response.json()["detail"]
        assert _web_profile(configured, "bob").weak_turn_scopes == []

    async def test_a_managed_value_is_refused(self, client, configured):  # noqa: F811
        with db.get_db(configured._config.db_path) as conn:
            user_profiles.set_managed_fields(conn, "bob", ["weak_turn_scopes"])
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"weak_turn_scopes": ["browse"]})
        assert response.status_code == 409
        assert _web_profile(configured, "bob").weak_turn_scopes == []

    async def test_the_get_returns_the_value_the_options_and_whether_a_number_is_bound(
        self, client, configured,  # noqa: F811
    ):
        user_profiles.update_profile(
            configured._config.db_path, "bob",
            weak_turn_scopes=["browse"], sms_phone_number="+15005550006",
        )
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["weak_turn_scopes"] == ["browse"]
        assert profile["sms_number_bound"] is True
        options = profile["weak_turn_options"]
        assert set(options["defaults"]) <= DEFAULT and "calendar" in options["defaults"]
        offered = set(options["choices"])
        # `browse` is offered only where the browser is configured; this one is not.
        assert {"bookmarks", "feeds"} <= offered
        assert not offered & set(user_profiles.WEAK_TURN_REFUSED_SCOPES)
        assert not offered & DEFAULT
        assert "web" not in offered

    async def test_no_number_bound_says_so(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["sms_number_bound"] is False
        assert profile["weak_turn_scopes"] == []


class TestTheAdminPatch:
    async def test_the_get_offers_what_the_users_own_page_offers(self, client, configured):  # noqa: F811
        options = (await client.get(ADMIN_URL + "/bob")).json()["options"]["weak_turn_options"]
        session(client, configured, "bob")
        own = (await client.get(PROFILE_URL)).json()["profile"]["weak_turn_options"]
        assert options == own
        assert "calendar" in options["defaults"]
        assert {"bookmarks", "feeds"} <= set(options["choices"])
        assert not set(options["choices"]) & set(user_profiles.WEAK_TURN_REFUSED_SCOPES)

    async def test_an_admin_write_reaches_what_a_turn_reads(self, client, configured):  # noqa: F811
        response = await client.patch(ADMIN_URL + "/bob", json={"weak_turn_scopes": ["browse"]})
        assert response.status_code == 200, response.text
        assert response.json()["profile"]["weak_turn_scopes"] == ["browse"]
        with db.get_db(configured._config.db_path) as conn:
            assert "browse" in scopes.weak_turn_scopes(conn, "bob", skill_index=INDEX)

    @pytest.mark.parametrize("name", ["email", "memory", "schedules"])
    async def test_a_refused_name_is_a_field_refusal_and_writes_nothing(
        self, client, configured, name,  # noqa: F811
    ):
        response = await client.patch(ADMIN_URL + "/bob", json={
            "display_name": "Robert", "weak_turn_scopes": ["browse", name],
        })
        assert response.status_code == 400
        body = response.json()
        assert body["fields"] == ["weak_turn_scopes"]
        assert name in body["detail"]
        profile = _web_profile(configured, "bob")
        assert profile.weak_turn_scopes == [] and profile.display_name == "Bob"


class TestTheSettingsPlan:
    def test_apply_writes_and_a_second_apply_changes_nothing(self, install):
        _, database = install
        context, operations = _preview(install, {"weak_turn_scopes": ["browse"]})
        assert engine.execute_plan(operations, context).exit_code == 2
        assert json.loads(_stored(database)) == ["browse"]
        before = database.read_bytes()
        context, operations = _preview(install, {"weak_turn_scopes": ["browse"]})
        assert engine.execute_plan(operations, context).exit_code == 0
        assert database.read_bytes() == before

    @pytest.mark.parametrize("name", ["email", "files", "reminders"])
    def test_a_refused_name_refuses_the_plan(self, install, name):
        _, database = install
        before = database.read_bytes()
        with pytest.raises(engine.ExecutionError, match="validation_error"):
            _preview(install, {"weak_turn_scopes": [name]})
        assert database.read_bytes() == before

    def test_snapshot_emits_it_and_the_snapshot_applies_as_a_noop(self, install, monkeypatch, capsys):
        config, database = install
        context, operations = _preview(install, {"weak_turn_scopes": ["browse"]})
        engine.execute_plan(operations, context)
        code, out, err = _invoke(monkeypatch, capsys, config, "snapshot", "--format", "json",
                                 "--user", "alice")
        assert code == 0, err
        profile = json.loads(out)["users"]["alice"]["profile"]
        assert profile["weak_turn_scopes"] == ["browse"]
        before = database.read_bytes()
        context, operations = _preview(install, {"weak_turn_scopes": profile["weak_turn_scopes"]})
        assert engine.execute_plan(operations, context).exit_code == 0
        assert database.read_bytes() == before

    def test_a_snapshot_of_a_row_never_set_applies_as_a_noop(self, install, monkeypatch, capsys):
        config, database = install
        _hand_write(database, None)
        code, out, err = _invoke(monkeypatch, capsys, config, "snapshot", "--format", "json",
                                 "--user", "alice")
        assert code == 0, err
        assert json.loads(out)["users"]["alice"]["profile"]["weak_turn_scopes"] == []
        context, operations = _preview(install, {"weak_turn_scopes": []})
        assert engine.execute_plan(operations, context).exit_code == 0
        assert _stored(database) is None
