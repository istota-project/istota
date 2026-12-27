"""The document languages setting (ISSUE-1522): the column and its migration,
the profile store, the self PUT and GET, the admin PATCH, the settings plan,
`istota user ensure --document-language` and what doctor says.

Modelled on `test_language_setting.py`, whose install and helpers it shares.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from istota import db, doctor, user_profiles
from istota.config import DEFAULT_I18N_LANGUAGES, Config, I18nConfig
from istota.i18n import document_languages
from istota.notifications.resolvers import admin_profile_change
from istota.settings_plan import engine

from .support import tesseract_packs
from .test_admin_user_api import URL as ADMIN_URL
from .test_admin_user_api import client, configured, session  # noqa: F401 -- shared web fixtures
from .test_language_setting import _invoke, _preview, _web_profile, install  # noqa: F401 -- shared install

PROFILE_URL = "/istota/api/settings/profile"


@pytest.fixture(autouse=True)
def _packs(monkeypatch):
    tesseract_packs.install(monkeypatch)


def _stored(database, user="alice"):
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            "SELECT document_languages FROM user_profiles WHERE user_id = ?", (user,),
        ).fetchone()
    return json.loads(row[0]) if row else None


class TestTheColumn:
    def test_a_fresh_row_has_none(self, install):  # noqa: F811
        _, database = install
        assert user_profiles.ensure_profile(database, "alice").document_languages == []
        assert _stored(database) == []

    def test_the_migration_adds_it_to_an_old_database_and_keeps_the_row(self, install):  # noqa: F811
        _, database = install
        user_profiles.ensure_profile(database, "alice", display_name="Alice")
        user_profiles.update_profile(database, "alice", language="pl")
        with sqlite3.connect(database) as conn:
            conn.execute("ALTER TABLE user_profiles DROP COLUMN document_languages")
        # Before the migration an old row still loads, and is read as unset.
        assert user_profiles.get_profile(database, "alice").document_languages == []
        config = Config(db_path=database)
        assert document_languages.resolve(config, "alice").codes == ("pol", "eng")
        db.init_db(database)
        db.init_db(database)
        profile = user_profiles.get_profile(database, "alice")
        assert (profile.display_name, profile.language, profile.document_languages) == ("Alice", "pl", [])
        user_profiles.update_profile(database, "alice", document_languages=["de"])
        db.init_db(database)
        assert _stored(database) == ["de"]


class TestTheProfileStore:
    def test_a_user_and_an_admin_both_write_it(self):
        assert "document_languages" in user_profiles.SELF_EDITABLE_FIELDS
        assert "document_languages" in user_profiles.ADMIN_EDITABLE_FIELDS

    def test_an_update_stores_canonical_tags_in_order(self, install):  # noqa: F811
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", document_languages=["zh-TW", "PL", "pol"])
        assert _stored(database) == ["zh-Hant", "pl"]
        user_profiles.update_profile(database, "alice", document_languages=[])
        assert _stored(database) == []

    @pytest.mark.parametrize("value", [["klingonish"], ["de", "../x"], ["pl", "de", "cs", "uk"], "pl"])
    def test_a_bad_list_is_refused_and_writes_nothing(self, install, value):  # noqa: F811
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        with pytest.raises(ValueError):
            user_profiles.update_profile(database, "alice", document_languages=value)
        assert _stored(database) == []

    def test_the_same_list_spelled_otherwise_is_a_noop_and_another_order_is_not(self, install):  # noqa: F811
        _, database = install
        user_profiles.update_profile_with_status(database, "alice", document_languages=["pl", "de"])
        for value, state in ((["PL", "deu"], "noop"), (["de", "pl"], "updated")):
            assert user_profiles.update_profile_with_status(
                database, "alice", document_languages=value,
            )[1] == state

    def test_an_upsert_carries_it(self, install):  # noqa: F811
        _, database = install
        user_profiles.upsert_profile(database, user_profiles.UserProfile("alice", document_languages=["de"]))
        assert user_profiles.get_profile(database, "alice").document_languages == ["de"]

    def test_the_admin_notice_names_the_field(self):
        assert admin_profile_change.PLAN_FIELDS["document_languages"] == "document languages"


class TestTheSelfPut:
    async def test_installed_languages_are_stored(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"document_languages": ["uk", "PL"]})
        assert response.status_code == 200, response.text
        assert _web_profile(configured, "bob").document_languages == ["uk", "pl"]
        response = await client.put(PROFILE_URL, json={"document_languages": []})
        assert response.status_code == 200, response.text
        assert _web_profile(configured, "bob").document_languages == []

    @pytest.mark.parametrize("value,said", [
        (["uz-AF"], "no text recognition data for: uz-Arab"), (["xyz"], "no text recognition data for: xyz"),
        (["klingonish"], "not a language tag"), (["pl", "de", "cs", "uk"], "at most 3"), ("pl", "must be a list"),
    ])
    async def test_anything_else_is_refused(self, client, configured, value, said):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"document_languages": value})
        assert response.status_code == 400
        assert said in response.json()["detail"]
        assert _web_profile(configured, "bob").document_languages == []

    async def test_one_whose_data_is_gone_may_stay_or_go(self, client, configured, monkeypatch):  # noqa: F811
        user_profiles.update_profile(configured._config.db_path, "bob", document_languages=["uk", "de"])
        tesseract_packs.install(monkeypatch, "eng", "pol")
        session(client, configured, "bob")
        for value, status in ((["pl", "uk"], 200), (["pl"], 200), (["uk"], 400)):
            response = await client.put(PROFILE_URL, json={"document_languages": value})
            assert response.status_code == status, response.text
        assert _web_profile(configured, "bob").document_languages == ["pl"]

    async def test_without_tesseract_the_page_loads_and_only_keeps_or_clears(
        self, client, configured, monkeypatch,  # noqa: F811
    ):
        user_profiles.update_profile(configured._config.db_path, "bob", document_languages=["uk", "de"])
        tesseract_packs.missing(monkeypatch)
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        assert profile["document_languages"] == ["uk", "de"]
        assert profile["document_language_options"] == []
        for value, status in ((["de", "uk"], 200), (["pl"], 400), (["de"], 200), ([], 200)):
            response = await client.put(PROFILE_URL, json={"document_languages": value})
            assert response.status_code == status, response.text

    async def test_the_get_offers_what_is_installed_not_what_istota_speaks(self, client, configured):  # noqa: F811
        configured._config.i18n.languages = ["en"]
        session(client, configured, "bob")
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        offered = {option["code"]: option for option in profile["document_language_options"]}
        assert offered["pl"] == {"code": "pl", "name": "Polish"}
        # Two scripts of one language are told apart, and so is the likely one.
        assert offered["zh"]["name"] == "Chinese (Simplified)"
        assert offered["zh-Hant"]["name"] == "Chinese (Traditional)"
        assert offered["sr"]["name"] == "Serbian (Cyrillic)"
        assert offered["grc"] == {"code": "grc", "name": "Ancient Greek"}
        # Variants, and one CLDR has no name for, are named by code only.
        assert not {"osd", "jpn_vert", "spa_old", "frk"} & set(offered)
        names = [option["name"].casefold() for option in profile["document_language_options"]]
        assert names == sorted(names)
        assert profile["document_languages_max"] == 3


    async def test_a_stored_variant_is_offered_so_it_does_not_read_as_missing(self, client, configured):  # noqa: F811
        session(client, configured, "bob")
        response = await client.put(PROFILE_URL, json={"document_languages": ["spa_old", "frk"]})
        assert response.status_code == 200, response.text
        profile = (await client.get(PROFILE_URL)).json()["profile"]
        offered = {option["code"]: option["name"] for option in profile["document_language_options"]}
        assert (offered["spa_old"], offered["frk"]) == ("spa_old", "frk")
        assert "jpn_vert" not in offered


class TestTheAdminPatch:
    async def test_an_admin_sets_it_and_a_bad_one_is_a_field_refusal(self, client, configured):  # noqa: F811
        response = await client.patch(ADMIN_URL + "/bob", json={"document_languages": ["de"]})
        assert response.status_code == 200, response.text
        assert response.json()["profile"]["document_languages"] == ["de"]
        response = await client.patch(ADMIN_URL + "/bob", json={"document_languages": ["xx"]})
        assert response.status_code == 400
        assert response.json()["fields"] == ["document_languages"]
        assert _web_profile(configured, "bob").document_languages == ["de"]


class TestTheSettingsPlan:
    def test_apply_then_snapshot_then_apply(self, install, monkeypatch, capsys):  # noqa: F811
        config, database = install
        context, operations = _preview(install, {"document_languages": ["uk", "DE"]})
        assert engine.execute_plan(operations, context).exit_code == 2
        assert _stored(database) == ["uk", "de"]
        code, out, err = _invoke(monkeypatch, capsys, config, "snapshot", "--format", "json", "--user", "alice")
        assert code == 0, err
        profile = json.loads(out)["users"]["alice"]["profile"]
        assert profile["document_languages"] == ["uk", "de"]
        before = database.read_bytes()
        context, operations = _preview(install, {"document_languages": profile["document_languages"]})
        assert engine.execute_plan(operations, context).exit_code == 0
        assert database.read_bytes() == before

    def test_a_plan_from_before_the_field_leaves_it_alone(self, install):  # noqa: F811
        _, database = install
        user_profiles.ensure_profile(database, "alice")
        user_profiles.update_profile(database, "alice", document_languages=["uk"])
        context, operations = _preview(install, {"language": "pl"})
        assert engine.execute_plan(operations, context).exit_code == 2
        assert _stored(database) == ["uk"]

    @pytest.mark.parametrize("value", [["klingonish"], ["pl", "de", "cs", "uk"]])
    def test_a_bad_list_refuses_the_plan(self, install, value):  # noqa: F811
        _, database = install
        before = database.read_bytes()
        with pytest.raises(engine.ExecutionError, match="validation_error"):
            _preview(install, {"document_languages": value})
        assert database.read_bytes() == before


class TestUserEnsure:
    def test_the_flag_repeats_replaces_and_clears(self, install, monkeypatch, capsys):  # noqa: F811
        config, database = install
        for arguments, stored in (
            (("--document-language", "uk", "--document-language", "pt_br"), ["uk", "pt"]),
            (("--display-name", "Alice"), ["uk", "pt"]),
            (("--document-language", "de"), ["de"]),
            (("--document-language", ""), []),
        ):
            code, _, err = _invoke(monkeypatch, capsys, config, "user", "ensure", "--name", "alice", *arguments)
            assert code == 0, err
            assert _stored(database) == stored

    def test_show_and_ensure_print_it(self, install, monkeypatch, capsys):  # noqa: F811
        config, _ = install
        _, out, _ = _invoke(monkeypatch, capsys, config, "user", "ensure", "--name", "alice",
                            "--language", "pl", "--document-language", "de", "--document-language", "pl")
        assert "language: pl" in out and "document_languages: de, pl" in out
        _, out, _ = _invoke(monkeypatch, capsys, config, "user", "show", "--name", "alice")
        shown = json.loads(out)
        assert (shown["language"], shown["document_languages"]) == ("pl", ["de", "pl"])

    @pytest.mark.parametrize("tags", [("klingonish",), ("pl", "de", "cs", "uk")])
    def test_a_bad_one_exits_1_and_writes_nothing(self, install, monkeypatch, capsys, tags):  # noqa: F811
        config, database = install
        user_profiles.ensure_profile(database, "alice")
        flags = [part for tag in tags for part in ("--document-language", tag)]
        code, _, _ = _invoke(monkeypatch, capsys, config, "user", "ensure", "--name", "alice", *flags)
        assert code == 1
        assert _stored(database) == []


class TestDoctor:
    NAME = "runtime.document_languages"

    @pytest.fixture
    def config(self, db_path, monkeypatch):
        monkeypatch.setattr(doctor, "shutil", SimpleNamespace(which=lambda name: f"/usr/bin/{name}"))
        return Config(db_path=db_path, i18n=I18nConfig(languages=["en", "pl"]))

    def _choose(self, config, user_id, *tags):
        user_profiles.ensure_profile(config.db_path, user_id)
        user_profiles.update_profile(config.db_path, user_id, document_languages=list(tags))

    def test_it_is_registered_as_a_deployment_check(self):
        assert self.NAME in dict(doctor.CHECKS)
        assert doctor.CHECK_SCOPES[self.NAME] == doctor.DEPLOYMENT

    def test_all_installed_is_ok(self, config):
        self._choose(config, "alice", "uk", "grc")
        result = doctor.check_document_languages(config, False)
        assert result.status == doctor.OK, result.detail

    def test_debians_packages_cover_the_shipped_languages(self, config):
        config.i18n.languages = list(DEFAULT_I18N_LANGUAGES)
        assert doctor.check_document_languages(config, False).status == doctor.OK

    def test_a_users_or_an_offered_language_without_data_warns(self, config, monkeypatch):
        tesseract_packs.install(monkeypatch, "eng", "deu")
        self._choose(config, "alice", "uk", "de")
        self._choose(config, "bob", "uk")
        result = doctor.check_document_languages(config, False)
        assert result.status == doctor.WARN
        assert "pl, uk (2 users)" in result.detail
        # A count, not a name: the report reaches the admin page and the log.
        assert "alice" not in result.detail + result.remedy

    def test_translation_off_asks_for_the_users_languages_only(self, config, monkeypatch):
        tesseract_packs.install(monkeypatch, "eng")
        config.i18n.enabled = False
        assert doctor.check_document_languages(config, False).status == doctor.OK

    def test_no_tesseract_is_a_skip_and_a_silent_one_warns(self, config, monkeypatch):
        tesseract_packs.missing(monkeypatch)
        assert doctor.check_document_languages(config, False).status == doctor.WARN
        monkeypatch.setattr(doctor, "shutil", SimpleNamespace(which=lambda name: None))
        assert doctor.check_document_languages(config, False).status == doctor.SKIP

    def test_an_old_database_warns_and_does_not_raise(self, config):
        with sqlite3.connect(config.db_path) as conn:
            conn.execute("ALTER TABLE user_profiles DROP COLUMN document_languages")
        assert doctor.check_document_languages(config, False).status == doctor.WARN
