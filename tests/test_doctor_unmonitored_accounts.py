"""`accounts.unmonitored`: accounts nobody reads whose notices or mail go nowhere."""

from __future__ import annotations

import sqlite3

import pytest

from istota import db, doctor, user_profiles
from istota.config import Config, EmailConfig, UserConfig

NAME = "accounts.unmonitored"


@pytest.fixture
def config(db_path):
    users = ("alice", "dana", "frontdesk", "bookings")
    for name in users:
        user_profiles.ensure_profile(db_path, name)
    return Config(
        db_path=db_path, admin_users={"dana"}, email=EmailConfig(enabled=True),
        users={name: UserConfig(display_name=name.title(), answer_unknown_senders="on") for name in users},
    )


def _write(config, account, answers_to):
    """Past every check, as a hand-edited row would be."""
    user_profiles.update_profile(config.db_path, account, answers_to=answers_to)


def _check(config):
    return doctor.run_checks(config, only=(NAME,), probe=False)


def test_it_is_registered_as_a_deployment_check():
    assert doctor.CHECK_SCOPES[NAME] == doctor.DEPLOYMENT


def test_an_install_with_no_such_account_sees_no_new_line(config):
    assert _check(config) == []


def test_an_account_that_is_read_and_answers_strangers_is_fine(config):
    _write(config, "frontdesk", "user:alice")
    (result,) = _check(config)
    assert result.status == doctor.OK and result.scope == doctor.DEPLOYMENT


def _disable(config, user_id):
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO web_auth_identities (user_id, email, disabled) VALUES (?, ?, 1)",
                     (user_id, f"{user_id}@example.com"))


@pytest.mark.parametrize("account, answers_to, arrange, said", [
    ("frontdesk", "user:alice", lambda c: _disable(c, "alice"), "nobody receives"),
    ("frontdesk", "group:support", lambda c: None, "nobody receives"),
    ("dana", "user:alice", lambda c: None, "an admin"),
    ("frontdesk", "alice", lambda c: None, "neither a user nor a group"),
    ("frontdesk", "user:alice", lambda c: setattr(c.users["frontdesk"], "answer_unknown_senders", ""),
     "unknown senders"),
])
def test_what_it_warns_about(config, account, answers_to, arrange, said):
    _write(config, account, answers_to)
    arrange(config)
    (result,) = _check(config)
    assert result.status == doctor.WARN
    assert account in result.detail and said in result.detail
    assert "Admin > Users" in result.remedy


def test_unknown_senders_matter_only_where_mail_is_read(config):
    _write(config, "frontdesk", "user:alice")
    config.users["frontdesk"].answer_unknown_senders = ""
    config.email.answer_unknown_senders_default = True
    assert _check(config)[0].status == doctor.OK
    config.email.answer_unknown_senders_default = False
    config.email.enabled = False
    assert _check(config)[0].status == doctor.OK


@pytest.mark.parametrize("answers_to, email, said", [
    ("user:alice", {}, None),
    ("user:alice", {"send_as": "off"}, "send_as is off"),
    ("user:alice", {"catchall_domain": False}, "catchall_domain is off"),
    ("", {}, "its own user reads it"),
    ("", {"enabled": False}, None),
])
def test_an_own_address_that_has_no_effect(config, answers_to, email, said):
    config.email.bot_email = "marvin@bot.example.com"
    config.email.catchall_domain, config.email.send_as = True, "header"
    for name, value in email.items():
        setattr(config.email, name, value)
    user_profiles.update_profile(config.db_path, "frontdesk", answers_to=answers_to, send_from_own_address=True)
    results = _check(config)
    if said is None:
        assert [r.status for r in results] == ([doctor.OK] if answers_to else [])
    else:
        assert results[0].status == doctor.WARN
        assert "frontdesk" in results[0].detail and said in results[0].detail


def test_every_account_and_problem_is_in_one_line(config):
    _write(config, "frontdesk", "user:nobody")
    _write(config, "bookings", "user:alice")
    config.users["bookings"].answer_unknown_senders = "off"
    (result,) = _check(config)
    assert "frontdesk" in result.detail and "bookings" in result.detail


def test_a_long_list_is_cut(config):
    config.email.answer_unknown_senders_default = True
    for n in range(14):
        user_profiles.ensure_profile(config.db_path, f"desk{n:02}")
        _write(config, f"desk{n:02}", "user:nobody")
    (result,) = _check(config)
    assert "desk09" in result.detail and "desk10" not in result.detail
    assert "4 more" in result.detail


def test_without_a_database_it_is_skipped(config, tmp_path):
    config.db_path = tmp_path / "absent.db"
    assert [r.status for r in _check(config)] == [doctor.SKIP]


def test_an_unreadable_table_is_a_warning(config):
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("DROP TABLE user_profiles")
    (result,) = _check(config)
    assert result.status == doctor.WARN and result.remedy
