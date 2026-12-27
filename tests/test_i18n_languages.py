"""A user's language: tag normalization, the operator's list, the per-user read
and the options the settings page offers (i18n-catalog spec, Stage 1).

Through the real config loader and a real framework database.
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from istota import db, user_profiles
from istota.config import Config, I18nConfig, load_config
from istota.config_mapper import collect_problems
from istota.i18n import languages
from istota.lib import toml_write


@pytest.fixture
def config(tmp_path):
    database = tmp_path / "framework.db"
    db.init_db(database)
    return Config(db_path=database)


def _store(config, user_id, value):
    user_profiles.ensure_profile(config.db_path, user_id)
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE user_profiles SET language = ? WHERE user_id = ?", (value, user_id))


def _language_for(config, user_id):
    with db.get_db(config.db_path) as conn:
        return languages.language_for(conn, config, user_id)


class TestNormalize:
    @pytest.mark.parametrize("raw, tag", [
        ("pl", "pl"),
        ("PL", "pl"),
        ("pt_br", "pt-BR"),
        # Not Babel's own alias for `srp`, which names the other script.
        ("srp-Latn", "sr-Latn"),
        ("por-BR", "pt-BR"),
        ("pt-br", "pt-BR"),
        (" de ", "de"),
        ("zh-hant", "zh-Hant"),
        ("zh-Hant-TW", "zh-Hant-TW"),
        ("sr_latn_rs", "sr-Latn-RS"),
    ])
    def test_a_tag_comes_back_canonical(self, raw, tag):
        assert languages.normalize(raw) == tag

    @pytest.mark.parametrize("raw", ["", None, "   "])
    def test_nothing_is_the_empty_tag(self, raw):
        assert languages.normalize(raw) == ""

    @pytest.mark.parametrize("raw", ["xx", "123", "pl-PL-x", "polish", 5, ["pl"], "p" * 200])
    def test_anything_babel_cannot_parse_is_a_value_error(self, raw):
        with pytest.raises(ValueError):
            languages.normalize(raw)


class TestAllowed:
    def test_english_is_always_first_and_once(self):
        config = Config(i18n=I18nConfig(languages=["pl", "en", "de", "pl"]))
        assert languages.allowed(config) == ("en", "pl", "de")

    def test_an_empty_list_still_offers_english(self):
        assert languages.allowed(Config(i18n=I18nConfig(languages=[]))) == ("en",)

    def test_the_default_list(self):
        assert languages.allowed(Config()) == (
            "en", "cs", "de", "es", "fr", "it", "nl", "pl", "pt", "sv", "uk",
        )


class TestLanguageFor:
    def test_a_listed_stored_language_is_read(self, config):
        _store(config, "alice", "pl")
        assert _language_for(config, "alice") == "pl"

    def test_a_user_who_never_chose_reads_english(self, config):
        user_profiles.ensure_profile(config.db_path, "alice")
        assert _language_for(config, "alice") == "en"

    def test_a_user_with_no_row_reads_english(self, config):
        assert _language_for(config, "ghost") == "en"

    def test_an_unlisted_stored_language_reads_english(self, config):
        # The operator removed it from the list after the user chose it; the
        # row keeps it, so re-listing the language brings the setting back.
        _store(config, "alice", "ja")
        assert _language_for(config, "alice") == "en"
        config.i18n.languages = ["ja"]
        assert _language_for(config, "alice") == "ja"

    def test_switched_off_everyone_reads_english(self, config):
        _store(config, "alice", "pl")
        config.i18n.enabled = False
        assert _language_for(config, "alice") == "en"

    def test_a_hand_edited_value_babel_cannot_parse_reads_english_and_warns_once(
        self, config, caplog, monkeypatch,
    ):
        monkeypatch.setattr(languages, "_warned_users", set())
        _store(config, "alice", "zz hand edited")
        caplog.set_level(logging.WARNING, logger="istota.i18n")
        assert _language_for(config, "alice") == "en"
        assert _language_for(config, "alice") == "en"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "alice" in warnings[0].getMessage()
        assert "zz hand edited" not in warnings[0].getMessage()

    def test_a_database_without_the_column_reads_english(self, tmp_path):
        database = tmp_path / "old.db"
        with sqlite3.connect(database) as conn:
            conn.execute("CREATE TABLE user_profiles (user_id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO user_profiles VALUES ('alice')")
        config = Config(db_path=database)
        with db.get_db(database) as conn:
            assert languages.language_for(conn, config, "alice") == "en"


class TestOptions:
    def test_names_are_each_language_in_its_own_language(self):
        config = Config(i18n=I18nConfig(languages=["pl", "de", "pt-BR"]))
        assert languages.options(config) == [
            {"code": "en", "name": "English"},
            {"code": "pl", "name": "polski"},
            {"code": "de", "name": "Deutsch"},
            {"code": "pt-BR", "name": "português (Brasil)"},
        ]

    def test_switched_off_there_are_none(self):
        assert languages.options(Config(i18n=I18nConfig(enabled=False))) == []

    def test_babel_locale(self):
        assert languages.babel_locale("pt-BR").territory == "BR"


def _load(tmp_path, i18n):
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({"db_path": str(tmp_path / "x.db"), "i18n": i18n}))
    with collect_problems() as problems:
        config = load_config(path, apply_db_overlays=False)
    return config, problems


class TestTheConfigTable:
    def test_defaults(self):
        i18n = Config().i18n
        assert i18n.enabled is True
        assert i18n.model == "general" and i18n.check_model == "classifier"
        assert (i18n.timeout_seconds, i18n.batch_size, i18n.max_strings_per_hour) == (120, 20, 500)

    def test_languages_are_normalized_at_load(self, tmp_path):
        config, problems = _load(tmp_path, {"languages": ["PL", "pt_br", "en"]})
        assert config.i18n.languages == ["pl", "pt-BR", "en"]
        assert problems == []

    def test_an_unparseable_language_fails_the_load_naming_its_position(self, tmp_path):
        with pytest.raises(ValueError, match="entry 2"):
            _load(tmp_path, {"languages": ["pl", "klingonish"]})

    def test_languages_that_are_not_a_list_keep_the_default(self, tmp_path):
        config, problems = _load(tmp_path, {"languages": "pl"})
        assert config.i18n.languages == I18nConfig().languages
        assert [p["path"] for p in problems] == [("i18n", "languages")]

    @pytest.mark.parametrize("key, raw, expected", [
        ("batch_size", 0, 1),
        ("batch_size", 500, 50),
        ("timeout_seconds", 1, 5),
        ("max_strings_per_hour", -1, 500),
    ])
    def test_bounds(self, tmp_path, key, raw, expected):
        config, problems = _load(tmp_path, {key: raw})
        assert getattr(config.i18n, key) == expected
        assert [p["kind"] for p in problems] == ["discarded"]

    def test_zero_strings_per_hour_is_kept(self, tmp_path):
        config, problems = _load(tmp_path, {"max_strings_per_hour": 0})
        assert config.i18n.max_strings_per_hour == 0 and problems == []

    def test_both_models_are_model_picker_fields(self):
        from istota.config_editor import schema

        for key in ("model", "check_model"):
            field = schema.MODEL_FIELDS[("i18n", key)]
            assert field.sources == "any" and field.effort is False
