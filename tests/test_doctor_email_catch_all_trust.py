"""`email.catch_all_trust`: the doctor counts users whose trust list matches everyone."""

from __future__ import annotations

import pytest

from istota import doctor
from istota.config import Config, UserConfig


def _config(users: dict[str, UserConfig]) -> Config:
    config = Config()
    config.users = users
    return config


def _trusting(*entries: str) -> UserConfig:
    return UserConfig(trusted_email_senders=list(entries))


def _check(config: Config) -> doctor.CheckResult:
    return doctor.check_email_catch_all_trust(config, probe=False)


def test_it_warns_with_a_count_for_catch_all_patterns():
    result = _check(_config({
        "front": _trusting("*"),
        "desk": _trusting("partner@corp.example", "*@*"),
        "named": _trusting("*@partner.example"),
        "none": _trusting(),
    }))

    assert result.status == doctor.WARN
    assert "2 user(s)" in result.detail
    assert "Sending mail" in result.remedy
    for text in (result.detail, result.remedy):
        assert "front" not in text
        assert "desk" not in text
        assert "partner" not in text
        assert "*@*" not in text


def test_with_the_floor_off_the_remedy_points_at_settings():
    config = _config({"front": _trusting("*")})
    config.email.outbound_approval_floor = "off"

    remedy = _check(config).remedy

    assert "Settings, Email, Sending mail" in remedy
    assert "outbound_approval_floor" not in remedy
    assert "unknown senders answered" in remedy


@pytest.mark.parametrize("floor", ["outside_threads", "untrusted", "all"])
def test_with_a_floor_above_off_the_remedy_says_to_lower_it(floor):
    config = _config({"front": _trusting("*")})
    config.email.outbound_approval_floor = floor

    remedy = _check(config).remedy

    assert f"floor is `{floor}`" in remedy
    assert 'outbound_approval_floor = "off"' in remedy
    assert "outbound_approval_default" in remedy
    assert "unknown senders answered" in remedy


@pytest.mark.parametrize("entry", ["*@partner.example", "partner@corp.example"])
def test_a_pattern_naming_a_domain_or_address_is_ok(entry):
    result = _check(_config({"named": _trusting(entry)}))

    assert result.status == doctor.OK


def test_it_is_ok_with_no_users():
    assert _check(_config({})).status == doctor.OK


def test_it_is_registered_for_the_deployment():
    assert ("email.catch_all_trust", doctor.check_email_catch_all_trust) in doctor.CHECKS
    assert doctor.CHECK_SCOPES["email.catch_all_trust"] == doctor.DEPLOYMENT
    assert _check(_config({})).scope == doctor.DEPLOYMENT
