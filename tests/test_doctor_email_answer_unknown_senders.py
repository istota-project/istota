"""`email.answer_unknown_senders_auth`: answering strangers with no authserv_id."""

from __future__ import annotations

import pytest

from istota import doctor
from istota.config import Config, UserConfig


def _config(users: dict[str, UserConfig], *, authserv_id: str = "", default: bool = False) -> Config:
    config = Config()
    config.email.enabled = True
    config.email.authserv_id = authserv_id
    config.email.answer_unknown_senders_default = default
    config.users = users
    return config


def _check(config: Config) -> doctor.CheckResult:
    return doctor.check_email_answer_unknown_senders_auth(config, probe=False)


def test_it_warns_with_a_count_when_a_user_answers_and_authserv_id_is_unset():
    result = _check(_config({
        "front": UserConfig(answer_unknown_senders="on"),
        "desk": UserConfig(answer_unknown_senders="off"),
        "plain": UserConfig(),
    }))

    assert result.status == doctor.WARN
    assert "1 user(s)" in result.detail
    assert "authserv_id" in result.remedy
    assert "plus address" in result.remedy
    for text in (result.detail, result.remedy):
        assert "front" not in text


def test_the_install_default_counts_for_users_who_never_chose():
    result = _check(_config(
        {"plain": UserConfig(), "desk": UserConfig(answer_unknown_senders="off")},
        default=True,
    ))

    assert result.status == doctor.WARN
    assert "1 user(s)" in result.detail


def test_it_is_ok_with_authserv_id_set():
    result = _check(_config(
        {"front": UserConfig(answer_unknown_senders="on")}, authserv_id="mx.example.com",
    ))

    assert result.status == doctor.OK


@pytest.mark.parametrize("users", [{}, {"plain": UserConfig()}, {
    "desk": UserConfig(answer_unknown_senders="off"),
}])
def test_it_is_ok_when_nobody_answers_unknown_senders(users):
    assert _check(_config(users)).status == doctor.OK


def test_it_skips_with_email_off():
    config = _config({"front": UserConfig(answer_unknown_senders="on")})
    config.email.enabled = False

    assert _check(config).status == doctor.SKIP


def test_it_is_registered_for_the_deployment():
    assert (
        "email.answer_unknown_senders_auth", doctor.check_email_answer_unknown_senders_auth,
    ) in doctor.CHECKS
    assert doctor.CHECK_SCOPES["email.answer_unknown_senders_auth"] == doctor.DEPLOYMENT
    assert _check(_config({})).scope == doctor.DEPLOYMENT
