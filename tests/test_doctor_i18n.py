"""`i18n.catalog`: how far each language in use is translated (i18n-catalog spec, Stage 3).

A survey: counts per language, never a translation, and no repair.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from istota import db, doctor
from istota.config import Config, I18nConfig
from istota.i18n import registry, store
from istota.i18n.registry import Template

NAME = "i18n.catalog"
NOW = datetime.now(timezone.utc)

SENT = Template(id="draft.ack.sent", english="Draft {id} was sent.")
NOTHING = Template(id="draft.ack.nothing", english="Nothing is waiting for your answer.")
POLISH_SENT = "Szkic {id} został wysłany."
POLISH_NOTHING = "Nic nie czeka na Twoją odpowiedź."


@pytest.fixture
def templates(monkeypatch):
    monkeypatch.setattr(registry, "TEMPLATES", registry._check_registry([SENT, NOTHING]))


@pytest.fixture
def config(db_path):
    return Config(db_path=db_path, i18n=I18nConfig(languages=["en", "pl"]))


def _set_language(config, user_id, language):
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO user_profiles (user_id, language) VALUES (?, ?)", (user_id, language))


def _ok(config, template, text):
    with db.get_db(config.db_path) as conn:
        store.store_ok(conn, "pl", template, text, origin="model", model="general")


def _fail(config, template, times, *, status="rejected", failure="placeholders"):
    with db.get_db(config.db_path) as conn:
        for n in range(times):
            store.store_failure(conn, "pl", template, status=status, failure=failure,
                                model="general", now=NOW - timedelta(days=3 - n))


def _check(config):
    return doctor.check_i18n_catalog(config, False)


def test_it_is_registered_as_a_deployment_check():
    assert NAME in dict(doctor.CHECKS)
    assert doctor.CHECK_SCOPES[NAME] == doctor.DEPLOYMENT


def test_disabled_is_a_skip(templates, config):
    config.i18n.enabled = False
    _set_language(config, "alice", "pl")
    assert _check(config).status == doctor.SKIP


def test_no_language_in_use_is_a_skip(templates, config):
    _set_language(config, "alice", "en")
    _set_language(config, "bob", "fi")
    assert _check(config).status == doctor.SKIP


def test_no_database_is_a_skip(templates, tmp_path):
    config = Config(db_path=tmp_path / "absent.db")
    assert _check(config).status == doctor.SKIP
    assert not (tmp_path / "absent.db").exists()


def test_every_template_translated_is_ok(templates, config):
    _set_language(config, "alice", "pl")
    _ok(config, SENT, POLISH_SENT)
    _ok(config, NOTHING, POLISH_NOTHING)
    result = _check(config)
    assert result.status == doctor.OK
    assert "pl" in result.detail and "2 ok" in result.detail


def test_strings_still_to_try_are_ok_with_counts(templates, config):
    _set_language(config, "alice", "pl")
    _ok(config, SENT, POLISH_SENT)
    _fail(config, NOTHING, 1, status="failed", failure="no_answer")
    result = _check(config)
    assert result.status == doctor.OK
    assert "1 ok" in result.detail and "1 failed" in result.detail


def test_a_string_the_job_gave_up_on_warns(templates, config):
    _set_language(config, "alice", "pl")
    _ok(config, SENT, POLISH_SENT)
    _fail(config, NOTHING, store.MAX_ATTEMPTS)
    result = _check(config)
    assert result.status == doctor.WARN
    assert "1 rejected" in result.detail
    assert "Admin" in result.remedy and "Languages" in result.remedy
    assert POLISH_SENT not in result.detail + result.remedy


def test_an_admin_rejection_is_counted_and_does_not_warn(templates, config):
    _set_language(config, "alice", "pl")
    _ok(config, SENT, POLISH_SENT)
    _ok(config, NOTHING, POLISH_NOTHING)
    with db.get_db(config.db_path) as conn:
        store.reject(conn, "pl", NOTHING.id, "root")
    result = _check(config)
    assert result.status == doctor.OK
    assert "1 rejected" in result.detail
