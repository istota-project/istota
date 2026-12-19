"""The per-user language setting (i18n-catalog spec, Stage 1): the column and
its migration, the profile store, the self PUT and GET, the admin PATCH, the
settings plan and `istota user ensure --language`.

Through the real stores and the real HTTP seam, modelled on
`test_weak_turn_scopes_setting.py`.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from istota import cli, db, user_profiles
from istota.lib import toml_write
from istota.notifications.resolvers import admin_profile_change
from istota.settings_plan import engine
from istota.settings_plan.schema import parse_plan

from .test_admin_user_api import URL as ADMIN_URL
from .test_admin_user_api import client, configured, session  # noqa: F401 -- shared web fixtures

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


def _stored(database, user="alice"):
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT language FROM user_profiles WHERE user_id = ?", (user,),
        ).fetchone()
    return row[0] if row else None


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


class TestTheColumn:
    def test_a_fresh_row_has_none_chosen(self, install):
        _, database = install
        assert user_profiles.ensure_profile(database, "alice").language == ""
        assert _stored(database) == ""

    def test_the_migration_adds_it_to_an_old_database_and_keeps_the_row(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice", display_name="Alice", timezone="Europe/Paris")
        with sqlite3.connect(database) as conn:
            conn.execute("ALTER TABLE user_profiles DROP COLUMN language")
        assert user_profiles.get_profile(database, "alice").language == ""
        db.init_db(database)
        db.init_db(database)
        assert _stored(database) == ""
        profile = user_profiles.get_profile(database, "alice")
        assert (profile.display_name, profile.timezone, profile.language) == (
            "Alice", "Europe/Paris", "",
        )
        user_profiles.update_profile(database, "alice", language="pl")
        db.init_db(database)
        assert user_profiles.get_profile(database, "alice").language == "pl"


class TestTheProfileStore:
    def test_a_user_and_an_admin_both_write_it(self):
        assert "language" in user_profiles.SELF_EDITABLE_FIELDS
        assert "language" in user_profiles.ADMIN_EDITABLE_FIELDS

    def test_an_update_stores_the_normalized_tag(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", language="pt_br")
        assert _stored(database) == "pt-BR"
        user_profiles.update_profile(database, "alice", language="")
        assert _stored(database) == ""

    def test_an_unparseable_tag_is_refused_and_writes_nothing(self, install):
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        with pytest.raises(ValueError):
            user_profiles.update_profile(database, "alice", language="klingonish")
        assert _stored(database) == ""

    def test_an_upsert_carries_it(self, install):
        _, database = install
        user_profiles.upsert_profile(database, user_profiles.UserProfile("alice", language="de"))
        assert user_profiles.get_profile(database, "alice").language == "de"

    def test_a_differently_spelled_same_tag_is_a_noop(self, install):
        _, database = install
        user_profiles.update_profile_with_status(database, "alice", language="pl")
        _, state = user_profiles.update_profile_with_status(database, "alice", language="PL")
        assert state == "noop"

    def test_provisioning_validation_normalizes_and_refuses(self, install):
        _, database = install
        with db.get_db(database) as conn:
            assert user_profiles.validate_provisioning_fields(
                conn, "alice", {"language": "PL"},
            ) == {"language": "pl"}
            with pytest.raises(ValueError):
                user_profiles.validate_provisioning_fields(conn, "alice", {"language": "xx"})

    def test_the_admin_notice_names_the_field(self):
        assert admin_profile_change.PLAN_FIELDS["language"] == "language"


def _web_profile(configured, user_id):  # noqa: F811
    return user_profiles.get_profile(configured._config.db_path, user_id)


class TestTheSelfPut:
    async def test_a_listed_language_is_stored(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"language": "PL"})
        assert response.status_code == 200, response.text
        assert _web_profile(configured, "bob").language == "pl"

    async def test_english_and_clearing_are_accepted(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        for value in ("en", ""):
            response = await client.put(PROFILE_URL, json={"language": value})
            assert response.status_code == 200, response.text
            assert _web_profile(configured, "bob").language == value

    @pytest.mark.parametrize("value", ["ja", "klingonish", 5])
    async def test_an_unlisted_or_unparseable_language_is_refused(
        self, client, configured, value,  # noqa: F811
    ):
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"language": value})
        assert response.status_code == 400
        assert "language must be one of: en, cs" in response.json()["detail"]
        assert _web_profile(configured, "bob").language == ""

    async def test_a_language_the_operator_later_removed_may_be_resubmitted(
        self, client, configured,  # noqa: F811
    ):
        user_profiles.update_profile(configured._config.db_path, "bob", language="ja")
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"language": "ja", "display_name": "Robert"})
        assert response.status_code == 200, response.text
        assert _web_profile(configured, "bob").display_name == "Robert"

    async def test_the_get_returns_the_value_and_the_options(self, client, configured):  # noqa: F811
        user_profiles.update_profile(configured._config.db_path, "bob", language="pl")
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["language"] == "pl"
        options = profile["language_options"]
        assert options[0] == {"code": "en", "name": "English"}
        assert {"code": "pl", "name": "polski"} in options

    async def test_switched_off_the_get_offers_nothing(self, client, configured):  # noqa: F811
        configured._config.i18n.enabled = False
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["language_options"] == []


class TestTheAdminPatch:
    async def test_an_admin_sets_it(self, client, configured):  # noqa: F811
        response = await client.patch(ADMIN_URL + "/bob", json={"language": "de"})
        assert response.status_code == 200, response.text
        assert _web_profile(configured, "bob").language == "de"

    async def test_an_unlisted_language_is_a_field_refusal(self, client, configured):  # noqa: F811
        response = await client.patch(ADMIN_URL + "/bob", json={"language": "ja"})
        assert response.status_code == 400
        assert response.json()["fields"] == ["language"]
        assert _web_profile(configured, "bob").language == ""


class TestTheSettingsPlan:
    def test_apply_writes_the_normalized_tag_and_a_second_apply_changes_nothing(self, install):
        _, database = install
        context, operations = _preview(install, {"language": "pl"})
        assert engine.execute_plan(operations, context).exit_code == 2
        assert _stored(database) == "pl"
        before = database.read_bytes()
        context, operations = _preview(install, {"language": "pl"})
        assert engine.execute_plan(operations, context).exit_code == 0
        assert database.read_bytes() == before

    def test_an_unparseable_tag_refuses_the_plan(self, install):
        _, database = install
        before = database.read_bytes()
        with pytest.raises(engine.ExecutionError, match="validation_error"):
            _preview(install, {"language": "klingonish"})
        assert database.read_bytes() == before

    def test_snapshot_emits_it_and_the_snapshot_applies_as_a_noop(self, install, monkeypatch, capsys):
        config, database = install
        context, operations = _preview(install, {"language": "de"})
        engine.execute_plan(operations, context)
        code, out, err = _invoke(monkeypatch, capsys, config, "snapshot", "--format", "json",
                                 "--user", "alice")
        assert code == 0, err
        profile = json.loads(out)["users"]["alice"]["profile"]
        assert profile["language"] == "de"
        before = database.read_bytes()
        context, operations = _preview(install, {"language": profile["language"]})
        assert engine.execute_plan(operations, context).exit_code == 0
        assert database.read_bytes() == before


class TestUserEnsure:
    def test_the_flag_stores_the_normalized_tag(self, install, monkeypatch, capsys):
        config, database = install
        code, _, err = _invoke(monkeypatch, capsys, config, "user", "ensure",
                               "--name", "alice", "--language", "pt_br")
        assert code == 0, err
        assert _stored(database) == "pt-BR"

    def test_leaving_the_flag_out_keeps_the_choice(self, install, monkeypatch, capsys):
        config, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", language="pl")
        code, _, err = _invoke(monkeypatch, capsys, config, "user", "ensure",
                               "--name", "alice", "--display-name", "Alice")
        assert code == 0, err
        assert _stored(database) == "pl"

    def test_an_unparseable_tag_exits_1_and_writes_nothing(self, install, monkeypatch, capsys):
        config, database = install
        user_profiles.ensure_profile(database, "alice")
        code, _, _ = _invoke(monkeypatch, capsys, config, "user", "ensure",
                             "--name", "alice", "--language", "klingonish")
        assert code == 1
        assert _stored(database) == ""
