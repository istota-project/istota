"""Answering unknown senders and `USER.md` on correspondent turns: the two
per-user settings, how they resolve, and every writer that stores them (the
mail-answer-unknown-senders spec, Stage 1).

The resolvers are plain functions over the config; the writers are the profile
store, the `[users.X]` seed, the self PUT, the admin PATCH and the profile GET,
driven through the real HTTP seam on the admin editor's fixtures. The CLI and
the settings plan have their cases beside their own tests.
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from istota import db, user_profiles
from istota.config import Config, EmailConfig, UserConfig, config_from_document
from istota.mail import correspondence

from .test_admin_user_api import URL as ADMIN_URL
from .test_admin_user_api import client, configured, session  # noqa: F401 -- shared web fixtures

PROFILE_URL = "/istota/api/settings/profile"
FIELDS = ("answer_unknown_senders", "correspondent_user_md")


def _config(default=False, **user):
    config = Config(email=EmailConfig(answer_unknown_senders_default=default))
    config.users = {"alice": UserConfig(**user)}
    return config


class TestAnsweringUnknownSenders:
    def test_off_by_default(self):
        assert Config().email.answer_unknown_senders_default is False
        assert correspondence.answers_unknown_senders(_config(), "alice") is False

    @pytest.mark.parametrize("default", [False, True])
    def test_unset_follows_the_install_default(self, default):
        config = _config(default, answer_unknown_senders="")
        assert correspondence.answers_unknown_senders(config, "alice") is default

    @pytest.mark.parametrize("default", [False, True])
    def test_a_choice_wins_over_the_default(self, default):
        assert correspondence.answers_unknown_senders(
            _config(default, answer_unknown_senders="on"), "alice") is True
        assert correspondence.answers_unknown_senders(
            _config(default, answer_unknown_senders="off"), "alice") is False

    def test_an_unknown_user_follows_the_default(self):
        assert correspondence.answers_unknown_senders(_config(True), "nobody") is True

    def test_a_stored_value_resolves_without_the_snapshot(self):
        config = _config(True)
        assert correspondence.resolve_answer_unknown_senders(config, "off") is False
        assert correspondence.resolve_answer_unknown_senders(config, "") is True


def _loads(config, answering="", user_md=""):
    return correspondence.correspondent_loads_user_md(
        config, answer_unknown_senders=answering, correspondent_user_md=user_md,
        user_id="alice",
    )


class TestUserMdOnCorrespondentTurns:
    """From the two stored values, as the task reads them off the profile row
    (`rooms.scopes.correspondent_scopes`) and the settings page does."""

    def test_on_when_nobody_chose_anything(self):
        assert _loads(_config()) is True

    def test_unset_is_off_when_unknown_senders_are_answered(self):
        assert _loads(_config(), answering="on") is False

    def test_unset_follows_the_install_default_through_answering(self):
        assert _loads(_config(True)) is False
        assert _loads(_config(True), answering="off") is True

    @pytest.mark.parametrize("answering", ["", "on", "off"])
    @pytest.mark.parametrize("default", [False, True])
    def test_a_choice_wins_whatever_answering_says(self, answering, default):
        assert _loads(_config(default), answering, "on") is True
        assert _loads(_config(default), answering, "off") is False

    def test_the_snapshot_is_not_read(self):
        config = _config(answer_unknown_senders="on", correspondent_user_md="off")
        assert _loads(config) is True

    def test_without_a_config_an_unset_answer_reads_as_answering(self):
        assert _loads(None) is False
        assert _loads(None, answering="off") is True
        assert _loads(None, user_md="on") is True

    def test_a_stored_value_resolves_without_the_snapshot(self):
        config = _config()
        assert correspondence.resolve_correspondent_user_md(config, "", answers_unknown=True) is False
        assert correspondence.resolve_correspondent_user_md(config, "on", answers_unknown=True) is True


class TestAnAccountNobodyReads:
    """Its ``USER.md`` holds the instructions for answering its mail."""

    @pytest.mark.parametrize("answered_unknown", [False, True])
    @pytest.mark.parametrize(("user_md", "loads"), [("", True), ("on", True), ("off", False)])
    def test_only_a_choice_leaves_the_profile_out(self, answered_unknown, user_md, loads):
        assert correspondence.correspondent_loads_user_md(
            _config(True), answer_unknown_senders="on", correspondent_user_md=user_md,
            user_id="alice", answered_unknown=answered_unknown, unmonitored=True,
        ) is loads


class TestCase:
    """A stored value in another case is the choice it spells, not unset: an
    unset `correspondent_user_md` loads the profile (#1325 review, finding 4)."""

    def test_off_in_another_case_leaves_the_profile_out(self):
        assert _loads(_config(), user_md="Off") is False
        assert _loads(_config(), user_md=" OFF ") is False

    def test_answering_in_another_case_is_answering(self):
        assert correspondence.answers_unknown_senders(
            _config(answer_unknown_senders="ON"), "alice") is True
        assert _loads(_config(), answering="On") is False


class TestAnUnknownStoredValue:
    def test_reads_as_unset_and_warns_once(self, caplog):
        config = _config(True, answer_unknown_senders="sometimes")
        with caplog.at_level(logging.WARNING, logger="istota.mail.correspondence"):
            assert correspondence.answers_unknown_senders(config, "alice") is True
            assert correspondence.answers_unknown_senders(config, "alice") is True
            assert _loads(config, "sometimes", "maybe") is False
            assert _loads(config, "sometimes", "maybe") is False
        warnings = [r.getMessage() for r in caplog.records]
        assert sum("answer_unknown_senders" in m and "sometimes" in m for m in warnings) == 1
        assert sum("correspondent_user_md" in m and "maybe" in m for m in warnings) == 1


class TestTheProfileStore:
    @pytest.mark.parametrize("value", ["", "on", "off"])
    def test_each_value_round_trips(self, db_path, value):
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(
            db_path, "alice", answer_unknown_senders=value, correspondent_user_md=value,
        )
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.answer_unknown_senders == value
        assert profile.correspondent_user_md == value

    def test_a_new_row_is_unset(self, db_path):
        profile = user_profiles.ensure_profile(db_path, "alice")
        assert (profile.answer_unknown_senders, profile.correspondent_user_md) == ("", "")
        stored = user_profiles.get_profile(db_path, "alice")
        assert (stored.answer_unknown_senders, stored.correspondent_user_md) == ("", "")

    def test_the_row_seeds_from_the_toml_user(self, db_path):
        seed = UserConfig(answer_unknown_senders="on", correspondent_user_md="on")
        user_profiles.ensure_profile(db_path, "alice", seed_from=seed)
        profile = user_profiles.get_profile(db_path, "alice")
        assert (profile.answer_unknown_senders, profile.correspondent_user_md) == ("on", "on")

    def test_the_toml_import_carries_both(self, db_path):
        users = {"alice": UserConfig(answer_unknown_senders="off", correspondent_user_md="on")}
        user_profiles.import_from_user_configs(db_path, users)
        profile = user_profiles.get_profile(db_path, "alice")
        assert (profile.answer_unknown_senders, profile.correspondent_user_md) == ("off", "on")

    def test_the_row_wins_over_the_toml_user(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(
            db_path, "alice", answer_unknown_senders="on", correspondent_user_md="off",
        )
        user = UserConfig(answer_unknown_senders="off", correspondent_user_md="on")
        user_profiles.merge_into_user_config(user_profiles.get_profile(db_path, "alice"), user)
        assert (user.answer_unknown_senders, user.correspondent_user_md) == ("on", "off")

    @pytest.mark.parametrize("field", FIELDS)
    def test_provisioning_refuses_another_value(self, db_path, field):
        with db.get_db(db_path) as conn:
            with pytest.raises(ValueError, match=field):
                user_profiles.validate_provisioning_fields(conn, "alice", {field: "yes"})
            assert user_profiles.validate_provisioning_fields(conn, "alice", {field: "on"}) == {field: "on"}

    @pytest.mark.parametrize("field", FIELDS)
    def test_a_user_and_an_admin_both_write_it(self, field):
        assert field in user_profiles.SELF_EDITABLE_FIELDS
        assert field in user_profiles.ADMIN_EDITABLE_FIELDS


class TestTheSchema:
    def test_an_existing_profile_table_gains_both_columns_unset(self, tmp_path):
        path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(path))
        conn.execute("CREATE TABLE user_profiles (user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '')")
        conn.execute("INSERT INTO user_profiles (user_id, display_name) VALUES ('alice', 'Alice')")
        conn.commit()
        conn.close()

        db.init_db(path)

        conn = sqlite3.connect(str(path))
        row = conn.execute(
            "SELECT answer_unknown_senders, correspondent_user_md FROM user_profiles WHERE user_id = 'alice'"
        ).fetchone()
        conn.close()
        assert row == ("", "")


class TestTheTomlUser:
    def test_both_keys_parse(self, tmp_path):
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text(
            f'db_path = "{tmp_path / "istota.db"}"\n'
            "[email]\nanswer_unknown_senders_default = true\n"
            '[users.alice]\nanswer_unknown_senders = "off"\ncorrespondent_user_md = "on"\n'
        )
        config = load_config(path, apply_db_overlays=False)
        assert config.email.answer_unknown_senders_default is True
        assert config.users["alice"].answer_unknown_senders == "off"
        assert config.users["alice"].correspondent_user_md == "on"

    def test_a_toml_boolean_reads_as_the_choice_it_spells(self, tmp_path):
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text(
            f'db_path = "{tmp_path / "istota.db"}"\n'
            "[users.alice]\nanswer_unknown_senders = true\ncorrespondent_user_md = false\n"
        )
        user = load_config(path, apply_db_overlays=False).users["alice"]
        assert (user.answer_unknown_senders, user.correspondent_user_md) == ("on", "off")

    def test_a_value_in_another_case_reads_as_the_choice(self, tmp_path):
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text(
            f'db_path = "{tmp_path / "istota.db"}"\n'
            '[users.alice]\nanswer_unknown_senders = " On"\ncorrespondent_user_md = "Off"\n'
        )
        user = load_config(path, apply_db_overlays=False).users["alice"]
        assert (user.answer_unknown_senders, user.correspondent_user_md) == ("on", "off")


def _stored(configured, user="bob"):  # noqa: F811
    profile = user_profiles.get_profile(configured._config.db_path, user)
    return profile.answer_unknown_senders, profile.correspondent_user_md


class TestTheSelfPut:
    async def test_a_user_chooses_both(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(
            PROFILE_URL, json={"answer_unknown_senders": "on", "correspondent_user_md": "off"},
        )
        assert response.status_code == 200, response.text
        assert _stored(configured) == ("on", "off")

    async def test_empty_goes_back_to_the_default(self, client, configured):  # noqa: F811
        user_profiles.update_profile(
            configured._config.db_path, "bob", answer_unknown_senders="on", correspondent_user_md="on",
        )
        session(client, configured, "bob")
        response = await client.put(
            PROFILE_URL, json={"answer_unknown_senders": "", "correspondent_user_md": ""},
        )
        assert response.status_code == 200, response.text
        assert _stored(configured) == ("", "")

    @pytest.mark.parametrize("field", FIELDS)
    @pytest.mark.parametrize("value", ["yes", True, None])
    async def test_another_value_is_400(self, client, configured, field, value):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={field: value})
        assert response.status_code == 400
        assert _stored(configured) == ("", "")

    async def test_a_managed_value_is_refused(self, client, configured):  # noqa: F811
        with db.get_db(configured._config.db_path) as conn:
            user_profiles.set_managed_fields(conn, "bob", ["answer_unknown_senders"])
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"answer_unknown_senders": "on"})
        assert response.status_code == 409
        assert _stored(configured) == ("", "")


class TestTheAdminPatch:
    async def test_an_admin_writes_both(self, client, configured):  # noqa: F811
        response = await client.patch(
            ADMIN_URL + "/bob", json={"answer_unknown_senders": "off", "correspondent_user_md": "on"},
        )
        assert response.status_code == 200, response.text
        assert _stored(configured) == ("off", "on")
        profile = response.json()["profile"]
        assert profile["answer_unknown_senders"] == "off"
        assert profile["correspondent_user_md"] == "on"

    @pytest.mark.parametrize("field", FIELDS)
    async def test_another_value_is_400_naming_the_field(self, client, configured, field):  # noqa: F811
        response = await client.patch(ADMIN_URL + "/bob", json={field: "sometimes"})
        assert response.status_code == 400
        assert response.json()["fields"] == [field]

    async def test_the_options_name_the_choices_and_the_default(self, client, configured):  # noqa: F811
        configured._config.email.answer_unknown_senders_default = True
        options = (await client.get(ADMIN_URL + "/bob")).json()["options"]
        assert options["answer_unknown_senders"] == ["", "on", "off"]
        assert options["correspondent_user_md"] == ["", "on", "off"]
        assert options["answer_unknown_senders_default"] is True


class TestTheGet:
    async def test_unset_resolves_from_the_install_default(self, client, configured):  # noqa: F811
        configured._config.email.answer_unknown_senders_default = True
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["answer_unknown_senders"] == ""
        assert profile["correspondent_user_md"] == ""
        assert profile["answer_unknown_senders_default"] is True
        assert profile["answer_unknown_senders_effective"] is True
        assert profile["correspondent_user_md_default"] is False
        assert profile["correspondent_user_md_effective"] is False

    async def test_a_saved_choice_is_what_the_next_read_resolves(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        assert (await client.put(
            PROFILE_URL, json={"answer_unknown_senders": "on", "correspondent_user_md": "on"},
        )).status_code == 200
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["answer_unknown_senders"] == "on"
        assert profile["answer_unknown_senders_default"] is False
        assert profile["answer_unknown_senders_effective"] is True
        assert profile["correspondent_user_md_default"] is False
        assert profile["correspondent_user_md_effective"] is True


def _mail_model(configured, user="bob"):  # noqa: F811
    return user_profiles.get_profile(configured._config.db_path, user).mail_model


def _native(config):
    """Mail on the native brain with Anthropic as its provider, OpenRouter beside it."""
    source = config_from_document({
        "brain": {"kind": "native", "native": {
            "provider": "anthropic", "providers": ["openrouter"], "model": "claude-sonnet-5-5"}},
        "providers": {"anthropic": {"api_key": "test-key"}, "openrouter": {"api_key": "test-key"}},
    })
    config.brain, config.providers = source.brain, source.providers


class TestTheModelForMail:
    """What may be stored in `mail_model`, by whom, and what is offered."""

    CHOICES = "/istota/api/settings/mail-model-choices"

    @pytest.mark.parametrize("value,stored", [
        ("", ""), (None, ""), (" fast ", "fast"), ("fast:low", "fast:low"), ("default", ""),
    ])
    def test_what_is_stored(self, value, stored):
        assert correspondence.mail_model_selection(_config(), value, is_admin=False) == stored

    @pytest.mark.parametrize("value", ["no-such-model", "fast:enormous", 3, True])
    def test_what_is_refused(self, value):
        with pytest.raises(ValueError):
            correspondence.mail_model_selection(_config(), value, is_admin=True)

    def test_a_model_of_another_provider_is_refused(self):
        config = _config()
        _native(config)
        with pytest.raises(ValueError, match="provider"):
            correspondence.mail_model_selection(
                config, "openrouter/anthropic/claude-sonnet-5.5", is_admin=True)

    async def test_a_user_sets_it_and_reads_it_back(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"mail_model": "fast"})
        assert response.status_code == 200, response.text
        assert (await client.get(PROFILE_URL)).json()["profile"]["mail_model"] == "fast"
        assert (await client.put(PROFILE_URL, json={"mail_model": ""})).status_code == 200
        assert _mail_model(configured) == ""

    async def test_a_user_outside_their_set_is_refused(self, client, configured):  # noqa: F811
        configured._config.models.enabled = ["claude-sonnet-5-5"]
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"mail_model": "claude-opus-4-8"})
        assert response.status_code == 400
        assert _mail_model(configured) == ""

    async def test_an_admins_pick_may_be_saved_again_by_the_user(self, client, configured):  # noqa: F811
        configured._config.models.enabled = ["claude-sonnet-5-5"]
        response = await client.patch(ADMIN_URL + "/bob", json={"mail_model": "claude-opus-4-8"})
        assert response.status_code == 200, response.text
        assert _mail_model(configured) == "claude-opus-4-8"
        session(client, configured, "bob")
        response = await client.put(
            PROFILE_URL, json={"mail_model": "claude-opus-4-8", "correspondent_user_md": "on"})
        assert response.status_code == 200, response.text

    async def test_an_admins_bad_value_names_the_field(self, client, configured):  # noqa: F811
        response = await client.patch(ADMIN_URL + "/bob", json={"mail_model": "no-such-model"})
        assert response.status_code == 400
        assert response.json()["fields"] == ["mail_model"]

    async def test_the_choices_are_of_one_provider(self, client, configured):  # noqa: F811
        """An admin's catalogue spans every provider, and only one can be stored here."""
        _native(configured._config)
        response = await client.get(self.CHOICES)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["model_aliases"]
        assert {model["provider"] for model in body["models"]} == {"anthropic"}

    async def test_the_choices_need_a_session(self, client, configured):  # noqa: F811
        client.cookies.clear()
        assert (await client.get(self.CHOICES)).status_code == 401
