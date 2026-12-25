"""Stage-one contracts for the WhatsApp Cloud API surface.

The shape mirrors `tests/test_sms_foundation.py`, because the two surfaces are
the same kind of thing: a non-room, ledger-backed, one-send push transport with
an operator-assigned per-user identity. What differs is what identity *is* —
SMS binds one E.164 number on `user_profiles`, WhatsApp binds a Business-Scoped
User ID on a table of its own — and that difference is what most of the
uniqueness and enrollment cases below are about.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from istota import db, doctor, user_profiles
from istota.webui import admin_config_view
from istota.config import (
    Config,
    WhatsAppCloudConfig,
    WhatsAppConfig,
    WhatsAppTemplateConfig,
    load_config,
    whatsapp_config_errors,
    whatsapp_structural_config_errors,
)

REPO = Path(__file__).resolve().parents[1]


def _write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body)
    return path


def _valid_whatsapp_config() -> str:
    """The nested shape, which is what a config written today looks like.

    The flat spelling every one of these keys had before the adapters landed is
    covered by `TestTheLegacyFlatBlock`, which is the migration's own suite —
    keeping this helper nested is what makes the rest of the file assert about
    the current shape rather than about the compatibility path.
    """
    return """
[site]
hostname = "assistant.example.com"

[whatsapp]
enabled = true
provider = "whatsapp_cloud"
business_phone_number = "+15551234567"

[whatsapp.cloud]
waba_id = "123456789012345"
phone_number_id = "223456789012345"
access_token = "wa-access-token"
app_secret = "wa-app-secret"
verify_token = "wa-verify-token"
graph_api_version = ""
business_timezone = "America/Los_Angeles"
request_timeout_seconds = 10
billing_policy = "free_guard"
monthly_service_attempt_limit = 900

[whatsapp.cloud.proactive_template]
enabled = false
name = ""
language = "en_US"
"""


def _legacy_flat_whatsapp_config() -> str:
    """A `config.toml` written before the surface had adapters.

    Byte-for-byte the shape both shipped generators still render, and the shape
    `_valid_whatsapp_config` was until Stage 3 — no `provider` key, every Cloud
    field flat on `[whatsapp]`.
    """
    return """
[site]
hostname = "assistant.example.com"

[whatsapp]
enabled = true
waba_id = "123456789012345"
phone_number_id = "223456789012345"
business_phone_number = "+15551234567"
access_token = "wa-access-token"
app_secret = "wa-app-secret"
verify_token = "wa-verify-token"
graph_api_version = ""
business_timezone = "America/Los_Angeles"
request_timeout_seconds = 10
billing_policy = "free_guard"
monthly_service_attempt_limit = 900

[whatsapp.proactive_template]
enabled = false
name = ""
language = "en_US"
"""


def _ready_config() -> Config:
    """A `Config` object that passes every local WhatsApp readiness rule."""
    cfg = Config()
    cfg.site.hostname = "assistant.example.com"
    cfg.whatsapp = WhatsAppConfig(
        enabled=True,
        provider="whatsapp_cloud",
        business_phone_number="+15551234567",
        cloud=WhatsAppCloudConfig(
            waba_id="123456789012345",
            phone_number_id="223456789012345",
            access_token="wa-access-token",
            app_secret="wa-app-secret",
            verify_token="wa-verify-token",
            business_timezone="America/Los_Angeles",
        ),
    )
    return cfg


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class TestWhatsAppConfig:
    def test_complete_free_guard_config_loads(self, tmp_path):
        cfg = load_config(_write_config(tmp_path, _valid_whatsapp_config()))

        assert cfg.whatsapp.enabled is True
        assert cfg.whatsapp.cloud.waba_id == "123456789012345"
        assert cfg.whatsapp.cloud.phone_number_id == "223456789012345"
        assert cfg.whatsapp.business_phone_number == "+15551234567"
        assert cfg.whatsapp.cloud.billing_policy == "free_guard"
        assert cfg.whatsapp.cloud.monthly_service_attempt_limit == 900
        assert cfg.whatsapp.cloud.business_timezone == "America/Los_Angeles"
        assert cfg.whatsapp.cloud.proactive_template.enabled is False

    def test_complete_paid_config_with_a_template_loads(self, tmp_path):
        body = (
            _valid_whatsapp_config()
            .replace('billing_policy = "free_guard"', 'billing_policy = "allow_paid"')
            .replace(
                'enabled = false\nname = ""\nlanguage = "en_US"',
                'enabled = true\nname = "istota_result"\nlanguage = "en_US"',
            )
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.cloud.billing_policy == "allow_paid"
        assert cfg.whatsapp.cloud.proactive_template.enabled is True
        assert cfg.whatsapp.cloud.proactive_template.name == "istota_result"
        assert cfg.whatsapp.cloud.proactive_template.language == "en_US"

    def test_the_three_secrets_load_from_the_environment(self, tmp_path, monkeypatch):
        """The Ansible/Docker/standalone route in: `secrets.env` and friends
        deliver these, and `config.toml` renders them empty on purpose."""
        monkeypatch.setenv("ISTOTA_WHATSAPP_ACCESS_TOKEN", "access-from-env")
        monkeypatch.setenv("ISTOTA_WHATSAPP_APP_SECRET", "secret-from-env")
        monkeypatch.setenv("ISTOTA_WHATSAPP_VERIFY_TOKEN", "verify-from-env")
        body = (
            _valid_whatsapp_config()
            .replace('access_token = "wa-access-token"\n', "")
            .replace('app_secret = "wa-app-secret"\n', "")
            .replace('verify_token = "wa-verify-token"\n', "")
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.cloud.access_token == "access-from-env"
        assert cfg.whatsapp.cloud.app_secret == "secret-from-env"
        assert cfg.whatsapp.cloud.verify_token == "verify-from-env"

    @pytest.mark.parametrize(
        "policy", ["", "free", "paid", "allow-paid", "FREE_GUARD", "unlimited"],
    )
    def test_an_unknown_billing_policy_fails_the_load(self, tmp_path, policy):
        """One of the stage's four named starting failures.

        The policy decides whether a send may ever cost money, so a value the
        code does not recognise must not resolve to a default in either
        direction — `free_guard` would silently disable a paid mode the
        operator asked for, and `allow_paid` would silently authorise spend.
        """
        body = _valid_whatsapp_config().replace(
            'billing_policy = "free_guard"', f'billing_policy = "{policy}"'
        )

        with pytest.raises(ValueError, match="WhatsApp"):
            load_config(_write_config(tmp_path, body))

    def test_an_unknown_billing_policy_fails_even_while_disabled(self, tmp_path):
        """`sms.provider` learned this: a misspelling in a *disabled* block
        loaded cleanly and then killed a process that built the registry
        unconditionally."""
        body = _valid_whatsapp_config().replace(
            "enabled = true", "enabled = false"
        ).replace('billing_policy = "free_guard"', 'billing_policy = "gratis"')

        with pytest.raises(ValueError, match="WhatsApp"):
            load_config(_write_config(tmp_path, body))

    @pytest.mark.parametrize(
        "old, new",
        [
            ('waba_id = "123456789012345"', 'waba_id = ""'),
            ('waba_id = "123456789012345"', 'waba_id = "waba-123"'),
            ('phone_number_id = "223456789012345"', 'phone_number_id = ""'),
            ('phone_number_id = "223456789012345"', 'phone_number_id = "+15551234567"'),
            ('business_phone_number = "+15551234567"', 'business_phone_number = ""'),
            (
                'business_phone_number = "+15551234567"',
                'business_phone_number = "555-123-4567"',
            ),
            ('business_timezone = "America/Los_Angeles"', 'business_timezone = ""'),
            (
                'business_timezone = "America/Los_Angeles"',
                'business_timezone = "Mars/Olympus_Mons"',
            ),
            ("request_timeout_seconds = 10", "request_timeout_seconds = 0"),
            ("request_timeout_seconds = 10", "request_timeout_seconds = 31"),
            ("monthly_service_attempt_limit = 900", "monthly_service_attempt_limit = 0"),
            (
                "monthly_service_attempt_limit = 900",
                "monthly_service_attempt_limit = 1001",
            ),
            ('graph_api_version = ""', 'graph_api_version = "23.0"'),
            ('graph_api_version = ""', 'graph_api_version = "latest"'),
        ],
    )
    def test_enabled_config_rejects_invalid_structural_values(self, tmp_path, old, new):
        with pytest.raises(ValueError, match="WhatsApp"):
            load_config(_write_config(tmp_path, _valid_whatsapp_config().replace(old, new)))

    @pytest.mark.parametrize("version", ["v23", "v23.0", ""])
    def test_an_explicit_graph_version_is_accepted_with_its_v(self, tmp_path, version):
        body = _valid_whatsapp_config().replace(
            'graph_api_version = ""', f'graph_api_version = "{version}"'
        )

        assert load_config(_write_config(tmp_path, body)).whatsapp.cloud.graph_api_version == version

    def test_a_template_is_refused_in_free_guard_mode(self, tmp_path):
        body = _valid_whatsapp_config().replace(
            'enabled = false\nname = ""\nlanguage = "en_US"',
            'enabled = true\nname = "istota_result"\nlanguage = "en_US"',
        )

        with pytest.raises(ValueError, match="allow_paid"):
            load_config(_write_config(tmp_path, body))

    @pytest.mark.parametrize(
        "template",
        [
            'enabled = true\nname = ""\nlanguage = "en_US"',
            'enabled = true\nname = "istota_result"\nlanguage = ""',
            'enabled = true\nname = "Istota Result"\nlanguage = "en_US"',
            'enabled = true\nname = "istota_result"\nlanguage = "english"',
        ],
    )
    def test_partial_or_malformed_template_config_is_refused(self, tmp_path, template):
        body = (
            _valid_whatsapp_config()
            .replace('billing_policy = "free_guard"', 'billing_policy = "allow_paid"')
            .replace('enabled = false\nname = ""\nlanguage = "en_US"', template)
        )

        with pytest.raises(ValueError, match="WhatsApp"):
            load_config(_write_config(tmp_path, body))

    def test_paid_mode_accepts_an_unlimited_local_cap(self, tmp_path):
        body = (
            _valid_whatsapp_config()
            .replace('billing_policy = "free_guard"', 'billing_policy = "allow_paid"')
            .replace(
                "monthly_service_attempt_limit = 900",
                "monthly_service_attempt_limit = 0",
            )
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.cloud.monthly_service_attempt_limit == 0

    def test_paid_mode_still_refuses_a_negative_cap(self, tmp_path):
        body = (
            _valid_whatsapp_config()
            .replace('billing_policy = "free_guard"', 'billing_policy = "allow_paid"')
            .replace(
                "monthly_service_attempt_limit = 900",
                "monthly_service_attempt_limit = -1",
            )
        )

        with pytest.raises(ValueError, match="WhatsApp"):
            load_config(_write_config(tmp_path, body))

    @pytest.mark.parametrize(
        "name",
        ["x" * 300, "/etc/passwd", "../../etc/passwd", "leapseconds", ""],
    )
    def test_a_hostile_timezone_name_is_refused_rather_than_raised(
        self, tmp_path, name
    ):
        """`ZoneInfo` resolves the value as a path under the tzdata
        directories, so a long name raises `ENAMETOOLONG` rather than
        `ZoneInfoNotFoundError` — which escaped `load_config` as a traceback
        carrying the venv path."""
        body = _valid_whatsapp_config().replace(
            'business_timezone = "America/Los_Angeles"',
            f'business_timezone = "{name}"',
        )

        with pytest.raises(ValueError, match="WhatsApp"):
            load_config(_write_config(tmp_path, body))

    def test_missing_credentials_are_reported_rather_than_failing_the_load(
        self, tmp_path
    ):
        """Same rule as `sms_credential_errors`, for the same deployment shape.

        Under `istota_use_environment_file` the Ansible role renders the
        secrets empty on purpose and delivers them through
        `/etc/<ns>/secrets.env`, which a plain `command:`/`script:` task cannot
        read. Raising here fails the play on a config the daemon would have
        loaded fine.
        """
        body = (
            _valid_whatsapp_config()
            .replace('access_token = "wa-access-token"', 'access_token = ""')
            .replace('app_secret = "wa-app-secret"', 'app_secret = ""')
            .replace('verify_token = "wa-verify-token"', 'verify_token = ""')
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.enabled is True
        assert whatsapp_structural_config_errors(cfg) == []
        errors = " ".join(whatsapp_config_errors(cfg))
        assert "access_token" in errors
        assert "app_secret" in errors
        assert "verify_token" in errors

    def test_a_disabled_block_keeps_the_documented_defaults(self, tmp_path):
        cfg = load_config(_write_config(tmp_path, "[whatsapp]\n"))

        assert cfg.whatsapp.enabled is False
        assert cfg.whatsapp.cloud.billing_policy == "free_guard"
        assert cfg.whatsapp.cloud.monthly_service_attempt_limit == 900
        assert cfg.whatsapp.cloud.request_timeout_seconds == 10
        assert cfg.whatsapp.cloud.business_timezone == "UTC"
        assert cfg.whatsapp.cloud.graph_api_version == ""
        assert cfg.whatsapp.cloud.proactive_template.language == "en_US"

    def test_the_example_config_documents_the_section(self):
        text = (REPO / "config" / "config.example.toml").read_text()
        assert "[whatsapp]" in text
        assert "[whatsapp.cloud.proactive_template]" in text
        assert "[whatsapp.baileys]" in text
        # The deprecation has to be findable by an operator reading the file.
        assert "DEPRECATED" in text


# ---------------------------------------------------------------------------
# Per-provider structural validation
# ---------------------------------------------------------------------------


class TestValidationIsPerProvider:
    """Only the selected adapter's rules run, and that is the whole of it.

    Before the split every Meta rule ran on every deployment, so an enabled
    `baileys` block failed the load naming `waba_id` — an error about an
    account the deployment deliberately has not got.
    """

    def _baileys(self, extra: str = "") -> str:
        return (
            "[site]\n"
            'hostname = "assistant.example.com"\n'
            "\n"
            "[whatsapp]\n"
            "enabled = true\n"
            'provider = "baileys"\n' + extra
        )

    def test_a_baileys_deployment_needs_no_meta_account(self, tmp_path):
        cfg = load_config(_write_config(tmp_path, self._baileys()))

        assert cfg.whatsapp.provider == "baileys"
        assert cfg.whatsapp.cloud.waba_id == ""
        assert whatsapp_structural_config_errors(cfg) == []

    def test_a_baileys_deployment_needs_no_credential_in_the_file(self, tmp_path):
        """The paired session on disk is this adapter's credential, so the
        credential report — which names Meta's three secrets — must not fire
        for it either.

        Not cosmetic: `outbound._gate` records `unconfigured` for any non-empty
        `whatsapp_config_errors`, so a report that named the wrong adapter's
        credentials would refuse every Baileys send for want of a token that
        deployment has no use for.
        """
        cfg = load_config(_write_config(tmp_path, self._baileys()))

        assert whatsapp_config_errors(cfg) == []

    def test_a_cloud_deployment_still_reports_its_three_secrets(self, tmp_path):
        """The control on the line above: the same report, the other provider,
        the opposite answer."""
        body = _valid_whatsapp_config().replace(
            'access_token = "wa-access-token"', 'access_token = ""'
        )

        errors = " ".join(whatsapp_config_errors(
            load_config(_write_config(tmp_path, body))
        ))

        assert "access_token" in errors

    def test_a_bad_cloud_value_is_refused_only_once_cloud_is_selected(self, tmp_path):
        """The discriminating pair: one file, two providers, opposite answers.

        Under `baileys` nothing reads `billing_policy`, so a bad one is not a
        fact about this deployment. Switching the provider is the moment it
        becomes one, and then the same file stops loading — loud rather than
        quiet, which is what makes the narrowing acceptable.
        """
        body = self._baileys("\n[whatsapp.cloud]\nbilling_policy = \"gratis\"\n")

        cfg = load_config(_write_config(tmp_path, body))
        assert whatsapp_structural_config_errors(cfg) == []

        with pytest.raises(ValueError, match="billing_policy"):
            load_config(_write_config(
                tmp_path, body.replace('provider = "baileys"',
                                       'provider = "whatsapp_cloud"'),
            ))

    def test_baileys_checks_the_number_it_is_given_and_demands_none(self, tmp_path):
        """The reverse of the Cloud arm, and the reason is the reverse too: a
        paired session carries its own number, so an absent one is not a
        broken deployment — while a malformed one is still a typo worth
        refusing, since everything that routes to this surface compares E.164
        strings."""
        cfg = load_config(_write_config(tmp_path, self._baileys()))
        assert cfg.whatsapp.business_phone_number == ""
        assert whatsapp_structural_config_errors(cfg) == []

        with pytest.raises(ValueError, match="business_phone_number"):
            load_config(_write_config(
                tmp_path,
                self._baileys('business_phone_number = "555 1234"\n'),
            ))

    def test_a_cloud_deployment_still_demands_the_whole_account(self, tmp_path):
        """The Cloud arm is unchanged in both directions, which is what makes
        the split a narrowing of *scope* rather than of strictness."""
        body = (
            "[site]\n"
            'hostname = "assistant.example.com"\n'
            "\n"
            "[whatsapp]\n"
            "enabled = true\n"
            'provider = "whatsapp_cloud"\n'
            'business_phone_number = "+15551234567"\n'
        )

        with pytest.raises(ValueError, match="waba_id"):
            load_config(_write_config(tmp_path, body))

    def test_a_disabled_block_with_a_bad_number_still_loads(self, tmp_path):
        """A config that loaded before this stage has to load after it.

        The Cloud arm reaches `_is_e164` only once the transport is enabled, so
        a disabled block with a placeholder number has always loaded. The
        Baileys arm is what a config that names no provider now takes, so an
        ungated check there fails a load nobody changed — in the daemon, the
        web app, the webhook receiver and every skill CLI spawn alike.
        """
        body = self._baileys('business_phone_number = "555 1234"\n').replace(
            "enabled = true", "enabled = false",
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.enabled is False
        assert whatsapp_structural_config_errors(cfg) == []

    def test_the_baileys_block_loads_its_own_two_fields(self, tmp_path):
        body = self._baileys(
            "\n[whatsapp.baileys]\n"
            'session_dir = "/srv/app/istota/data/wa-session"\n'
            'library_version = "6.7.18"\n'
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.baileys.session_dir == "/srv/app/istota/data/wa-session"
        assert cfg.whatsapp.baileys.library_version == "6.7.18"


# ---------------------------------------------------------------------------
# The legacy flat block
# ---------------------------------------------------------------------------


class TestTheLegacyFlatBlock:
    """A `config.toml` written before the surface had adapters keeps working.

    Two separate claims, and the tests are grouped by which one they are
    about. The *fields* move into `[whatsapp.cloud]` unconditionally, so a
    value an operator wrote is never silently unread. The *provider* defaults
    to `whatsapp_cloud` only where the flat block carries evidence of a Meta
    account — which is what stops the new `baileys` default from taking an
    existing deployment's webhook away, and what stops every shipped render
    from being read as a Cloud deployment for ever.
    """

    def test_a_flat_block_loads_as_cloud_with_its_fields_nested(self, tmp_path):
        cfg = load_config(_write_config(tmp_path, _legacy_flat_whatsapp_config()))

        assert cfg.whatsapp.provider == "whatsapp_cloud"
        assert cfg.whatsapp.enabled is True
        assert cfg.whatsapp.business_phone_number == "+15551234567"
        assert cfg.whatsapp.cloud.waba_id == "123456789012345"
        assert cfg.whatsapp.cloud.phone_number_id == "223456789012345"
        assert cfg.whatsapp.cloud.access_token == "wa-access-token"
        assert cfg.whatsapp.cloud.business_timezone == "America/Los_Angeles"
        assert whatsapp_structural_config_errors(cfg) == []
        assert whatsapp_config_errors(cfg) == []

    def test_the_flat_template_sub_table_moves_with_the_scalars(self, tmp_path):
        """The entry easiest to leave out of the key list, and the one both
        generators render explicitly — so forgetting it would put
        `[whatsapp.proactive_template]` in the unknown-key report of every
        deployment there is."""
        body = (
            _legacy_flat_whatsapp_config()
            .replace('billing_policy = "free_guard"', 'billing_policy = "allow_paid"')
            .replace(
                'enabled = false\nname = ""\nlanguage = "en_US"',
                'enabled = true\nname = "istota_result"\nlanguage = "en_US"',
            )
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.cloud.proactive_template.enabled is True
        assert cfg.whatsapp.cloud.proactive_template.name == "istota_result"

    def test_the_flat_keys_are_not_reported_as_unrecognised(self, tmp_path, caplog):
        """A migrated key is *removed* from the table as well as copied.

        Left behind it would land in `report_unknown`'s one-line warning, which
        is exactly the noise a compatibility path exists to prevent — and on
        every Ansible and Docker deployment at once, since both still render
        the flat shape.
        """
        with caplog.at_level("WARNING"):
            load_config(_write_config(tmp_path, _legacy_flat_whatsapp_config()))

        unknown = [r for r in caplog.records if "unrecognised" in r.getMessage()]
        assert unknown == []

    def test_an_explicit_provider_is_never_overridden(self, tmp_path):
        """The judgement is only ever made for a config that makes none.

        A deployment that kept its Cloud block while switching to Baileys — the
        SMS "keep the old provider until its callbacks settle" rule — said what
        it wanted, and the flat values must not talk it back out of it.
        """
        body = _legacy_flat_whatsapp_config().replace(
            "enabled = true", 'enabled = true\nprovider = "baileys"', 1,
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "baileys"
        # The fields still move: a value nobody reads is better than a value
        # nobody can find.
        assert cfg.whatsapp.cloud.waba_id == "123456789012345"

    def test_a_nested_value_wins_over_the_flat_spelling_of_the_same_key(
        self, tmp_path,
    ):
        body = _legacy_flat_whatsapp_config() + (
            "\n[whatsapp.cloud]\n"
            'waba_id = "999999999999999"\n'
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.cloud.waba_id == "999999999999999"
        assert cfg.whatsapp.cloud.phone_number_id == "223456789012345"

    def test_a_flat_block_with_no_meta_values_is_not_read_as_cloud(self, tmp_path):
        """The rule that decides whether the default flip is safe or breaks
        every deployment there is.

        Both shipped generators render the whole flat block unconditionally, so
        a deployment that has never heard of WhatsApp still writes
        `waba_id = ""` and the rest at their defaults. Keying the migration on
        a key's *presence* would read all of those as Cloud deployments.
        """
        body = (
            "[whatsapp]\n"
            "enabled = false\n"
            'waba_id = ""\n'
            'phone_number_id = ""\n'
            'business_phone_number = ""\n'
            'access_token = ""\n'
            'app_secret = ""\n'
            'verify_token = ""\n'
            'graph_api_version = ""\n'
            'business_timezone = "UTC"\n'
            "request_timeout_seconds = 10\n"
            'billing_policy = "free_guard"\n'
            "monthly_service_attempt_limit = 900\n"
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "baileys"

    def test_the_ids_alone_are_enough_where_the_credentials_are_out_of_band(
        self, tmp_path,
    ):
        """Under `istota_use_environment_file` the Ansible role renders no
        credential lines at all and delivers the three through `secrets.env` —
        so on that shape the two ids are the whole signal, which is why the
        migration is not keyed on the credentials alone."""
        body = (
            _legacy_flat_whatsapp_config()
            .replace('access_token = "wa-access-token"\n', "")
            .replace('app_secret = "wa-app-secret"\n', "")
            .replace('verify_token = "wa-verify-token"\n', "")
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "whatsapp_cloud"

    def test_a_credential_alone_is_also_enough(self, tmp_path):
        """The hand-written and Docker shapes, where a token can be set before
        the ids are. Such a config does not load while enabled — it has no
        `waba_id` — but it must not change *meaning* on the day it gets one."""
        body = (
            "[whatsapp]\n"
            "enabled = false\n"
            'access_token = "wa-access-token"\n'
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "whatsapp_cloud"
        assert cfg.whatsapp.cloud.access_token == "wa-access-token"

    def test_an_unquoted_id_is_still_a_signal(self, tmp_path):
        """A hand-written `waba_id = 1234` is a Cloud config with a missing
        pair of quotes; reading it as "no signal" would take the deployment's
        webhook away over a TOML nicety."""
        body = "[whatsapp]\nenabled = false\nwaba_id = 123456789012345\n"

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "whatsapp_cloud"
        assert cfg.whatsapp.cloud.waba_id == "123456789012345"

    def test_the_documented_migration_does_not_change_the_adapter(self, tmp_path):
        """The trap the first version of this shipped with.

        `config.example.toml` tells an operator to move the Cloud keys under
        `[whatsapp.cloud]`. With the signal read off the *flat* keys only,
        doing exactly that removed the last one, dropped the signal, and
        converted a working Cloud deployment into a Baileys install — webhook
        unmounted, every send `unconfigured`, and doctor reporting OK about it.
        Where a Meta id is written is a spelling; that it is a Meta id is not.
        """
        from istota.config import whatsapp_webhooks_enabled

        body = (
            "[site]\n"
            'hostname = "assistant.example.com"\n'
            "\n"
            "[whatsapp]\n"
            "enabled = true\n"
            'business_phone_number = "+15551234567"\n'
            "\n"
            "[whatsapp.cloud]\n"
            'waba_id = "123456789012345"\n'
            'phone_number_id = "223456789012345"\n'
            'access_token = "wa-access-token"\n'
            'app_secret = "wa-app-secret"\n'
            'verify_token = "wa-verify-token"\n'
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "whatsapp_cloud"
        assert whatsapp_webhooks_enabled(cfg) is True

    def test_a_nested_block_at_its_defaults_is_not_a_signal(self, tmp_path):
        """The control on the line above: reading the nested table must not
        make every config that merely *has* the section a Cloud one."""
        body = (
            "[whatsapp]\n"
            "enabled = false\n"
            "\n"
            "[whatsapp.cloud]\n"
            'waba_id = ""\n'
            'billing_policy = "free_guard"\n'
            "request_timeout_seconds = 10\n"
        )

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "baileys"

    def test_a_numeric_zero_is_not_a_signal(self, tmp_path):
        """`0` is the numeric spelling of an unset id, and the rule this is
        built on is non-empty values."""
        body = "[whatsapp]\nenabled = false\nwaba_id = 0\n"

        cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.provider == "baileys"

    def test_a_cloud_key_that_is_not_a_table_is_left_for_the_walk_to_report(
        self, tmp_path, caplog,
    ):
        """Overwriting it would take the operator's value away and report
        nothing; `apply_section` already has the right words for it."""
        body = '[whatsapp]\nenabled = false\ncloud = "not-a-table"\nwaba_id = "1"\n'

        with caplog.at_level("WARNING"):
            cfg = load_config(_write_config(tmp_path, body))

        assert cfg.whatsapp.cloud.waba_id == ""
        assert any("must be a table" in r.getMessage() for r in caplog.records)

    def test_a_config_with_no_whatsapp_block_at_all_takes_the_new_default(
        self, tmp_path,
    ):
        cfg = load_config(_write_config(tmp_path, '[site]\nhostname = "x.example.com"\n'))

        assert cfg.whatsapp.provider == "baileys"
        assert cfg.whatsapp.enabled is False


# ---------------------------------------------------------------------------
# Dependency
# ---------------------------------------------------------------------------


class TestPyWaDependency:
    def test_the_pin_is_a_bounded_four_x_range_without_the_server_extra(self):
        manifest = tomllib.loads((REPO / "pyproject.toml").read_text())
        extras = manifest["project"]["optional-dependencies"]

        assert extras["whatsapp"] == ["pywa>=4.4,<5"]
        assert "istota[whatsapp]" in extras["all"]
        assert "istota[whatsapp]" in extras["test"]

    def test_the_installed_release_is_the_four_x_line(self):
        import pywa

        assert pywa.__version__.startswith("4.")


# ---------------------------------------------------------------------------
# Local client types
# ---------------------------------------------------------------------------


class TestWhatsAppTypes:
    def test_the_normalized_records_are_frozen(self):
        from istota.transport.whatsapp._types import (
            InboundWhatsAppEvent,
            WhatsAppSendFailure,
            WhatsAppUserIdentity,
        )

        identity = WhatsAppUserIdentity(bsuid="US.1", wa_id="15551234567", username=None)
        with pytest.raises(dataclasses.FrozenInstanceError):
            identity.bsuid = "US.2"

        assert dataclasses.is_dataclass(InboundWhatsAppEvent)
        failure = WhatsAppSendFailure(
            definite=False, error_code=None, safe_reason="delivery state unknown",
        )
        assert failure.definite is False

    def test_a_send_result_is_acceptance_and_never_delivery(self):
        from istota.transport.whatsapp._types import WhatsAppSendResult

        assert WhatsAppSendResult(message_id="wamid.1").status == "accepted"

    def test_the_ledger_states_name_every_local_terminal(self):
        from istota.transport.whatsapp._types import (
            LOCAL_TERMINAL_STATES,
            REACHED_META,
        )

        assert LOCAL_TERMINAL_STATES == frozenset({
            "window_closed", "budget_exhausted", "billing_blocked",
            "opted_out", "unconfigured", "unknown", "number_held",
        })
        assert REACHED_META == frozenset({"accepted", "sent", "delivered", "read"})


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


class TestWhatsAppSchemaMigration:
    def _partial_unique_indexes(self, conn, table: str) -> dict[str, int]:
        return {
            row[1]: row[4]
            for row in conn.execute(f"PRAGMA index_list({table})")
        }

    def test_an_old_database_gains_every_table_and_partial_unique_index(self, tmp_path):
        """One of the stage's four named starting failures.

        The database on the deployment host predates all four tables, so the
        claim is about `init_db` on an *existing* file, not about a fresh one.
        """
        path = tmp_path / "old.db"
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TABLE user_profiles ("
                "user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL DEFAULT '')"
            )
            conn.execute("INSERT INTO user_profiles (user_id) VALUES ('alice')")

        db.init_db(path)

        with db.get_db(path) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            binding_indexes = self._partial_unique_indexes(conn, "whatsapp_user_bindings")
            processed = {r[1] for r in conn.execute("PRAGMA table_info(processed_whatsapp)")}
            sent = {r[1] for r in conn.execute("PRAGMA table_info(sent_whatsapp)")}
            runtime = {r[1] for r in conn.execute("PRAGMA table_info(whatsapp_runtime)")}
            binding = {r[1] for r in conn.execute("PRAGMA table_info(whatsapp_user_bindings)")}

        assert {
            "whatsapp_user_bindings", "processed_whatsapp",
            "sent_whatsapp", "whatsapp_runtime",
        } <= tables
        for name in (
            "idx_whatsapp_binding_phone",
            "idx_whatsapp_binding_bsuid",
            "idx_whatsapp_binding_jid",
            "idx_whatsapp_binding_send_id",
        ):
            assert binding_indexes[name] == 1, f"{name} is not unique"
        assert {
            "user_id", "bootstrap_phone_number", "bsuid", "jid", "lid", "provider",
            "send_id", "username",
            "opted_out_at", "last_user_message_at", "enrolled_at", "last_seen_at",
            "updated_at",
            # The hold on a number set up on another phone (#1384).
            "identity_key", "held_at", "hold_reason", "hold_id", "hold_lid",
            "hold_key", "hold_bsuid", "hold_replied_at", "number_confirmed_at",
        } == binding
        assert {
            "id", "message_id", "user_id", "task_id", "disposition",
            "message_type", "received_at",
        } == processed
        assert {
            "logical_key", "meta_message_id", "send_kind", "status", "error_code",
            "body_chars", "body_sha256", "quota_month", "billable",
            "pricing_model", "pricing_category", "pricing_type",
            "claimed_at", "attempted_at",
        } <= sent
        # Exact rather than a subset, so a column arriving here is a decision
        # somebody made rather than one that rode in. The seven `pairing_*` are
        # the pairing request channel (`.claude/rules/whatsapp.md`), added to
        # this same table because it is the deployment-wide singleton and a
        # pairing request is deployment-wide state; `db.WHATSAPP_PAIRING_COLUMNS`
        # is where they are declared for the migration.
        assert runtime == {
            "singleton", "billing_blocked_at", "billing_message_id", "updated_at",
        } | set(db.WHATSAPP_PAIRING_COLUMNS)

    def test_the_ledger_keeps_no_body_or_destination(self, tmp_path):
        """The task, notification or command record already owns the content,
        and the destination is resolved immediately before the send."""
        path = tmp_path / "fresh.db"
        db.init_db(path)

        with db.get_db(path) as conn:
            sent = {r[1] for r in conn.execute("PRAGMA table_info(sent_whatsapp)")}
            processed = {r[1] for r in conn.execute("PRAGMA table_info(processed_whatsapp)")}

        assert not {"body", "text", "to", "recipient_id", "send_id", "bsuid"} & sent
        assert not {"body", "text", "bsuid", "from_number", "username"} & processed

    def test_the_ledger_refuses_two_rows_for_one_logical_output(self, tmp_path):
        path = tmp_path / "fresh.db"
        db.init_db(path)

        with db.get_db(path) as conn:
            for _ in range(2):
                try:
                    conn.execute(
                        "INSERT INTO sent_whatsapp (logical_key, user_id, send_kind, "
                        "status, body_chars, body_sha256, created_at, updated_at) "
                        "VALUES ('task-result:7', 'alice', 'service', 'pending', 3, "
                        "'abc', datetime('now'), datetime('now'))"
                    )
                except sqlite3.IntegrityError as exc:
                    assert "logical_key" in str(exc)
                    break
            else:
                pytest.fail("a second row for one logical output was accepted")

    def test_an_inbound_message_id_can_be_claimed_only_once(self, tmp_path):
        """The whole of inbound deduplication rests on this one constraint."""
        path = tmp_path / "fresh.db"
        db.init_db(path)
        insert = (
            "INSERT INTO processed_whatsapp (message_id, user_id, disposition, "
            "message_type, received_at) VALUES ('wamid.1', 'alice', 'received', "
            "'text', datetime('now'))"
        )

        with db.get_db(path) as conn:
            conn.execute(insert)
            with pytest.raises(sqlite3.IntegrityError, match="message_id"):
                conn.execute(insert)

    def test_one_meta_message_id_maps_to_one_ledger_row(self, tmp_path):
        """A status webhook is matched to a row by this id, so two rows
        carrying it would make the delivery state ambiguous. Rows with no id
        yet are the ordinary pre-send state and must not collide."""
        path = tmp_path / "fresh.db"
        db.init_db(path)

        def row(key, meta_id):
            return (
                "INSERT INTO sent_whatsapp (logical_key, meta_message_id, user_id, "
                "send_kind, status, body_chars, body_sha256, created_at, updated_at) "
                f"VALUES ('{key}', {meta_id}, 'alice', 'service', 'pending', 3, "
                "'abc', datetime('now'), datetime('now'))"
            )

        with db.get_db(path) as conn:
            conn.execute(row("a", "NULL"))
            conn.execute(row("b", "NULL"))
            conn.execute(row("c", "'wamid.1'"))
            with pytest.raises(sqlite3.IntegrityError, match="meta_message_id"):
                conn.execute(row("d", "'wamid.1'"))

    def test_the_runtime_circuit_is_a_singleton(self, tmp_path):
        path = tmp_path / "fresh.db"
        db.init_db(path)

        with db.get_db(path) as conn:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO whatsapp_runtime (singleton, updated_at) "
                    "VALUES (2, datetime('now'))"
                )


# ---------------------------------------------------------------------------
# Bindings
# ---------------------------------------------------------------------------


class TestWhatsAppBindingStore:
    def _db(self, tmp_path) -> Path:
        path = tmp_path / "istota.db"
        db.init_db(path)
        return path

    def test_a_bootstrap_number_enrolls_and_reads_back(self, tmp_path):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number="+15551234567")
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding is not None
        assert binding.user_id == "alice"
        assert binding.bootstrap_phone_number == "+15551234567"
        assert binding.bsuid == ""
        assert binding.send_id == ""
        assert binding.enrolled_at is None

    def test_an_explicit_bsuid_can_be_assigned_with_the_number(self, tmp_path):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(
                conn, "alice",
                bootstrap_phone_number="+15551234567",
                bsuid="US.1234567890",
            )
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding.bsuid == "US.1234567890"
        assert binding.enrolled_at is not None

    def test_changing_the_number_clears_a_learned_identity(self, tmp_path):
        """A recycled or reassigned bootstrap number must not carry the old
        principal's WhatsApp identity with it."""
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(
                conn, "alice",
                bootstrap_phone_number="+15551234567",
                bsuid="US.1234567890",
                send_id="send-1",
            )
            db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number="+15557654321")
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding.bootstrap_phone_number == "+15557654321"
        assert binding.bsuid == ""
        assert binding.send_id == ""

    def test_changing_the_number_keeps_a_bsuid_supplied_in_the_same_call(self, tmp_path):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(
                conn, "alice", bootstrap_phone_number="+15551234567", bsuid="US.1",
            )
            db.set_whatsapp_binding(
                conn, "alice", bootstrap_phone_number="+15557654321", bsuid="US.2",
            )
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding.bootstrap_phone_number == "+15557654321"
        assert binding.bsuid == "US.2"

    def _bind_with_state(self, conn, user_id="alice", **fields):
        """A binding carrying the state a live conversation leaves behind."""
        db.set_whatsapp_binding(conn, user_id, **fields)
        conn.execute(
            "UPDATE whatsapp_user_bindings SET last_user_message_at = ?, "
            "last_seen_at = ?, opted_out_at = ? WHERE user_id = ?",
            ("2026-09-11 10:00:00", "2026-09-11 10:00:00",
             "2026-09-01 00:00:00", user_id),
        )

    @pytest.mark.parametrize(
        "change",
        [
            {"bootstrap_phone_number": "+15557654321"},
            {"bsuid": "US.2"},
            {"bootstrap_phone_number": "+15557654321", "bsuid": "US.2"},
            {"bootstrap_phone_number": "+15557654321", "bsuid": ""},
        ],
        ids=["number", "bsuid", "both", "number-and-cleared-bsuid"],
    )
    def test_an_identity_change_discards_the_previous_holders_state(
        self, tmp_path, change
    ):
        """`last_user_message_at` is the one that matters: it is the sole
        input to the 24-hour service window, so inheriting it would let a
        free-form message go to somebody who never wrote in. `send_id` is a
        principal, and the opt-out belongs to whoever set it."""
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            self._bind_with_state(
                conn,
                bootstrap_phone_number="+15551234567",
                bsuid="US.1",
                send_id="send-1",
                username="old-name",
            )
            db.set_whatsapp_binding(conn, "alice", **change)
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding.send_id == ""
        assert binding.username == ""
        assert binding.last_user_message_at is None
        assert binding.last_seen_at is None
        assert binding.opted_out_at is None

    def test_an_unchanged_identity_keeps_its_conversation_state(self, tmp_path):
        """The control for the case above: latching a send id on an inbound
        event must not reset the window it was just observed through."""
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            self._bind_with_state(
                conn, bootstrap_phone_number="+15551234567", bsuid="US.1",
            )
            db.set_whatsapp_binding(conn, "alice", send_id="send-1")
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding.send_id == "send-1"
        assert binding.last_user_message_at == "2026-09-11 10:00:00"
        assert binding.opted_out_at == "2026-09-01 00:00:00"

    def test_a_replacement_bsuid_is_a_new_enrollment(self, tmp_path):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(
                conn, "alice", bootstrap_phone_number="+15551234567", bsuid="US.1",
            )
            conn.execute(
                "UPDATE whatsapp_user_bindings SET enrolled_at = '2020-01-01 00:00:00' "
                "WHERE user_id = 'alice'"
            )
            db.set_whatsapp_binding(conn, "alice", bsuid="US.2")
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding.enrolled_at != "2020-01-01 00:00:00"

    def test_unsetting_the_number_with_no_identity_left_is_refused(self, tmp_path):
        """`--whatsapp-number ""` would otherwise leave a row naming a user
        and no way to reach or recognise them, which is what
        `--clear-whatsapp` is for."""
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number="+15551234567")
            with pytest.raises(ValueError, match="clear-whatsapp"):
                db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number="")
            assert (
                db.get_whatsapp_binding(conn, "alice").bootstrap_phone_number
                == "+15551234567"
            )

    def test_reset_clears_only_the_learned_identity(self, tmp_path):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(
                conn, "alice",
                bootstrap_phone_number="+15551234567",
                bsuid="US.1",
                send_id="send-1",
            )
            db.reset_whatsapp_identity(conn, "alice")
            binding = db.get_whatsapp_binding(conn, "alice")

        assert binding.bootstrap_phone_number == "+15551234567"
        assert binding.bsuid == ""
        assert binding.send_id == ""
        assert binding.enrolled_at is None
        # The same discard set `set_whatsapp_binding` applies, so the two
        # paths cannot disagree about what a learned identity is.
        assert binding.last_user_message_at is None
        assert binding.opted_out_at is None

    def test_reset_refuses_a_binding_with_no_bootstrap_number_left(self, tmp_path):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(conn, "alice", bsuid="US.1")
            with pytest.raises(ValueError, match="bootstrap"):
                db.reset_whatsapp_identity(conn, "alice")

    def test_clear_removes_the_whole_binding(self, tmp_path):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number="+15551234567")
            assert db.clear_whatsapp_binding(conn, "alice") is True
            assert db.get_whatsapp_binding(conn, "alice") is None
            assert db.clear_whatsapp_binding(conn, "alice") is False

    @pytest.mark.parametrize(
        "field, first, second, message",
        [
            ("bootstrap_phone_number", "+15551234567", "+15551234567", "phone number"),
            ("bsuid", "US.1234567890", "US.1234567890", "BSUID"),
            ("send_id", "send-1", "send-1", "send id"),
        ],
    )
    def test_each_identity_is_unique_across_users(
        self, tmp_path, field, first, second, message
    ):
        """One of the stage's four named starting failures.

        Each of these three decides which Istota user an authenticated inbound
        event may act as, so a second user holding the same value is a
        principal takeover rather than a duplicate row.
        """
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(conn, "alice", **{field: first})
            with pytest.raises(ValueError, match=message) as excinfo:
                db.set_whatsapp_binding(conn, "bob", **{field: second})

        assert "UNIQUE constraint" not in str(excinfo.value)
        with db.get_db(path) as conn:
            assert db.get_whatsapp_binding(conn, "bob") is None

    def test_unbound_users_do_not_collide_on_empty_identities(self, tmp_path):
        """The partial indexes exist for exactly this: `''` is the unbound
        value on three columns at once, and a plain UNIQUE would let the
        second user with no identity fail."""
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(conn, "alice", username="alice-wa")
            db.set_whatsapp_binding(conn, "bob", username="bob-wa")

            assert db.get_whatsapp_binding(conn, "alice").username == "alice-wa"
            assert db.get_whatsapp_binding(conn, "bob").username == "bob-wa"

    def test_deleting_a_profile_takes_the_binding_with_it(self, tmp_path):
        """An orphan binding keeps a deleted user's number and BSUID reserved
        and leaves a live principal an inbound event can still resolve to.
        `sms_phone_number` needs no equivalent: it is a column on the row."""
        path = self._db(tmp_path)
        user_profiles.ensure_profile(path, "alice")
        with db.get_db(path) as conn:
            db.set_whatsapp_binding(
                conn, "alice", bootstrap_phone_number="+15551234567", bsuid="US.1",
            )

        assert user_profiles.delete_profile(path, "alice") is True

        with db.get_db(path) as conn:
            assert db.get_whatsapp_binding(conn, "alice") is None
            # And the identity is free for whoever the operator binds next.
            db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15551234567")

    @pytest.mark.parametrize(
        "number",
        ["15551234567", "+05551234567", "+1555 123 4567", "+1234567",
         "+1234567890123456"],
    )
    def test_a_bootstrap_number_is_exact_e164_or_refused(self, tmp_path, number):
        path = self._db(tmp_path)

        with db.get_db(path) as conn:
            with pytest.raises(ValueError, match="E.164"):
                db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number=number)


# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------


class TestWhatsAppMasking:
    def test_a_phone_number_keeps_only_its_last_four_digits(self):
        assert user_profiles.mask_phone_number("+15551234567") == "+*******4567"
        assert user_profiles.mask_sms_phone_number("+15551234567") == "+*******4567"
        assert user_profiles.mask_phone_number("") == ""

    def test_an_identifier_is_shown_as_a_one_way_fingerprint(self):
        fingerprint = user_profiles.mask_whatsapp_identifier("US.1234567890")

        assert fingerprint
        assert "1234567890" not in fingerprint
        assert len(fingerprint) <= 16
        assert fingerprint == user_profiles.mask_whatsapp_identifier("US.1234567890")
        assert fingerprint != user_profiles.mask_whatsapp_identifier("US.1234567891")
        assert user_profiles.mask_whatsapp_identifier("") == ""


# ---------------------------------------------------------------------------
# Operator commands
# ---------------------------------------------------------------------------


def _ensure_args(config_path: Path, **overrides) -> SimpleNamespace:
    defaults = {
        "config": str(config_path),
        "name": "alice",
        "display_name": None,
        "tz": None,
        "email": None,
        "trusted_sender": None,
        "quiet_sender": None,
        "log_channel": None,
        "alerts_channel": None,
        "max_foreground_workers": None,
        "max_background_workers": None,
        "disabled_skill": None,
        "disabled_module": None,
        "default_destination": None,
        "default_room": None,
        "route": None,
        "outbound_approval": None,
        "external_turn_display": None,
        "default_briefings": None,
        "briefing_email_html": None,
        "timezone_follow_location": None,
        "sms_number": None,
        "clear_sms_number": False,
        "whatsapp_number": None,
        "whatsapp_bsuid": None,
        "clear_whatsapp": False,
        "reset_whatsapp_identity": False,
        "confirm_whatsapp_number": False,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestWhatsAppOperatorCommands:
    def _setup(self, tmp_path) -> tuple[Path, Path]:
        path = tmp_path / "istota.db"
        db.init_db(path)
        config_path = _write_config(tmp_path, f'db_path = "{path}"\n')
        return path, config_path

    def test_user_ensure_enrolls_and_prints_nothing_identifying(self, tmp_path, capsys):
        from istota.cli import cmd_user_ensure

        path, config_path = self._setup(tmp_path)

        cmd_user_ensure(_ensure_args(
            config_path,
            whatsapp_number="+15551234567",
            whatsapp_bsuid="US.1234567890",
        ))
        output = capsys.readouterr().out

        assert "+15551234567" not in output
        assert "US.1234567890" not in output
        assert "+*******4567" in output
        with db.get_db(path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")
        assert binding.bootstrap_phone_number == "+15551234567"
        assert binding.bsuid == "US.1234567890"

    def test_user_ensure_resets_and_clears(self, tmp_path, capsys):
        from istota.cli import cmd_user_ensure

        path, config_path = self._setup(tmp_path)
        cmd_user_ensure(_ensure_args(
            config_path,
            whatsapp_number="+15551234567",
            whatsapp_bsuid="US.1234567890",
        ))

        cmd_user_ensure(_ensure_args(config_path, reset_whatsapp_identity=True))
        with db.get_db(path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")
        assert binding.bootstrap_phone_number == "+15551234567"
        assert binding.bsuid == ""

        cmd_user_ensure(_ensure_args(config_path, clear_whatsapp=True))
        with db.get_db(path) as conn:
            assert db.get_whatsapp_binding(conn, "alice") is None
        capsys.readouterr()

    def test_user_ensure_confirms_a_number_on_hold(self, tmp_path, capsys):
        """The admin's way out of the hold (#1384), and what it says without one."""
        from istota.cli import cmd_user_ensure

        path, config_path = self._setup(tmp_path)
        cmd_user_ensure(_ensure_args(config_path, whatsapp_number="+15551234567"))
        with db.get_db(path) as conn:
            db.set_whatsapp_hold(
                conn, "alice", hold_id="h1", reason="key", key="b" * 64,
            )
        cmd_user_ensure(_ensure_args(config_path))
        assert "whatsapp_hold: since" in capsys.readouterr().out

        cmd_user_ensure(_ensure_args(config_path, confirm_whatsapp_number=True))
        output = capsys.readouterr().out
        assert "whatsapp: hold ended" in output and "STATE: updated" in output
        with db.get_db(path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")
        assert (binding.held_at, binding.identity_key) == (None, "b" * 64)

        cmd_user_ensure(_ensure_args(config_path, confirm_whatsapp_number=True))
        assert "whatsapp: was not on hold" in capsys.readouterr().out

    def test_a_whatsapp_only_change_reports_a_state_the_role_acts_on(
        self, tmp_path, capsys
    ):
        """`ansible/tasks/main.yml` keys `changed_when` off this line.

        The binding lives in its own table, so `update_profile_with_status`
        answers `noop` about a call that enrolled a number — and a `noop`
        suppresses the scheduler and web restart handlers, leaving both
        processes holding a config snapshot that predates the enrollment.
        Adding `whatsapp_number:` to inventory is what makes this reachable.
        """
        from istota.cli import cmd_user_ensure

        _, config_path = self._setup(tmp_path)
        cmd_user_ensure(_ensure_args(config_path, display_name="Alice"))
        capsys.readouterr()

        cmd_user_ensure(_ensure_args(config_path, whatsapp_number="+15551234567"))
        assert "STATE: updated" in capsys.readouterr().out

        # A re-run of the same deploy asks for what is already there, and the
        # role must see that as `noop` or every deploy restarts both units.
        cmd_user_ensure(_ensure_args(config_path, whatsapp_number="+15551234567"))
        assert "STATE: noop" in capsys.readouterr().out

        cmd_user_ensure(_ensure_args(config_path, clear_whatsapp=True))
        assert "STATE: updated" in capsys.readouterr().out

        cmd_user_ensure(_ensure_args(config_path, clear_whatsapp=True))
        assert "STATE: noop" in capsys.readouterr().out

    def test_the_state_compare_covers_every_column_but_updated_at(self):
        """A column added later must not be invisible to the STATE verdict.

        `_whatsapp_binding_state` names its fields, and a name list only ever
        covers the ones its author thought of. The failure is silent and it is
        the one the function exists to prevent: a write that moved the row
        reports `noop`, the role's `changed_when` reads no change, and the
        restart handlers are suppressed. `user_id` is excluded because it is
        the key rather than a value, `updated_at` because it moves on every
        write including one that changed nothing.
        """
        from dataclasses import fields

        from istota.cli import _whatsapp_binding_state

        binding = db.WhatsAppBinding(
            user_id="alice",
            bootstrap_phone_number="+15551234567",
            bsuid="US.1234567890",
            send_id="send-1",
            username="alice-wa",
            opted_out_at=None,
            last_user_message_at=None,
            enrolled_at=None,
            last_seen_at=None,
            updated_at="2026-01-01T00:00:00",
        )

        assert len(_whatsapp_binding_state(binding)) == len(fields(binding)) - 2

    def test_a_profile_change_still_outranks_the_binding_verdict(
        self, tmp_path, capsys
    ):
        """`created` must not be overwritten by the binding's own `updated`."""
        from istota.cli import cmd_user_ensure

        _, config_path = self._setup(tmp_path)

        cmd_user_ensure(_ensure_args(
            config_path, display_name="Alice", whatsapp_number="+15551234567",
        ))

        assert "STATE: created" in capsys.readouterr().out

    def test_a_bad_number_exits_without_writing(self, tmp_path):
        from istota.cli import cmd_user_ensure

        path, config_path = self._setup(tmp_path)

        with pytest.raises(SystemExit):
            cmd_user_ensure(_ensure_args(config_path, whatsapp_number="555-1234"))

        with db.get_db(path) as conn:
            assert db.get_whatsapp_binding(conn, "alice") is None

    def test_a_database_without_the_tables_does_not_traceback(self, tmp_path):
        """`user ensure` reads the binding on every invocation, whatever flags
        were passed, and the Ansible role runs it per user on every deploy. A
        checkout that lands before the migration must not crash a command that
        has already written the profile row."""
        from istota.cli import cmd_user_ensure, cmd_user_show

        path, config_path = self._setup(tmp_path)
        with db.get_db(path) as conn:
            for table in (
                "whatsapp_user_bindings", "processed_whatsapp",
                "sent_whatsapp", "whatsapp_runtime",
            ):
                conn.execute(f"DROP TABLE {table}")

        cmd_user_ensure(_ensure_args(config_path, display_name="Alice"))
        cmd_user_show(SimpleNamespace(config=str(config_path), name="alice"))

    def test_an_unmigrated_database_refuses_a_binding_write_by_message(
        self, tmp_path, capsys
    ):
        """The read tolerates a missing table; the write must not, and the
        difference is who asked.

        `user ensure` reads the binding on every invocation, so a deploy that
        lands the code before the migration must not crash a command nobody
        pointed at WhatsApp — that is the case above. A command carrying
        `--whatsapp-number` did ask, so a missing table is a real error the
        operator has to see. What it must not be is a traceback out of a
        command that has already committed the profile row: the role runs this
        per user and would report a stack trace on a half-applied task.
        """
        from istota.cli import cmd_user_ensure

        path, config_path = self._setup(tmp_path)
        with db.get_db(path) as conn:
            conn.execute("DROP TABLE whatsapp_user_bindings")

        with pytest.raises(SystemExit):
            cmd_user_ensure(_ensure_args(config_path, whatsapp_number="+15551234567"))

        assert "istota init" in capsys.readouterr().err

    def test_user_show_returns_the_complete_binding_for_operator_automation(
        self, tmp_path, capsys
    ):
        """`user show` already returns the full `sms_phone_number`; it is the
        private operator surface the spec exempts."""
        from istota.cli import cmd_user_ensure, cmd_user_show

        path, config_path = self._setup(tmp_path)
        cmd_user_ensure(_ensure_args(
            config_path, whatsapp_number="+15551234567", whatsapp_bsuid="US.1",
        ))
        capsys.readouterr()

        cmd_user_show(SimpleNamespace(config=str(config_path), name="alice"))
        payload = json.loads(capsys.readouterr().out)

        assert payload["whatsapp"]["bootstrap_phone_number"] == "+15551234567"
        assert payload["whatsapp"]["bsuid"] == "US.1"

    @pytest.mark.parametrize(
        "flags",
        [
            ["--whatsapp-number", "+15551234567", "--clear-whatsapp"],
            ["--whatsapp-bsuid", "US.1", "--clear-whatsapp"],
            ["--clear-whatsapp", "--reset-whatsapp-identity"],
            ["--whatsapp-number", "+15551234567", "--reset-whatsapp-identity"],
        ],
    )
    def test_conflicting_assignment_flags_are_refused_by_the_parser(
        self, monkeypatch, flags
    ):
        from istota import cli

        monkeypatch.setattr(
            sys, "argv", ["istota", "user", "ensure", "--name", "alice", *flags],
        )
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 2

    def test_number_and_bsuid_may_be_supplied_together(self, monkeypatch, tmp_path):
        """Explicit enrollment is the documented shape for a username-only
        user, who cannot bootstrap by phone."""
        from istota import cli

        path, config_path = self._setup(tmp_path)
        monkeypatch.setattr(sys, "argv", [
            "istota", "-c", str(config_path), "user", "ensure", "--name", "alice",
            "--whatsapp-number", "+15551234567", "--whatsapp-bsuid", "US.1",
        ])

        cli.main()

        with db.get_db(path) as conn:
            binding = db.get_whatsapp_binding(conn, "alice")
        assert binding.bsuid == "US.1"


class TestWhatsAppBillingCircuit:
    def test_the_circuit_starts_open_and_unblock_clears_a_recorded_block(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)

        with db.get_db(path) as conn:
            assert db.whatsapp_billing_block(conn) is None
            db.block_whatsapp_billing(conn, "wamid.first-billable")
            blocked = db.whatsapp_billing_block(conn)

        assert blocked is not None
        assert blocked.billing_message_id == "wamid.first-billable"

        with db.get_db(path) as conn:
            assert db.clear_whatsapp_billing_block(conn) is True
            assert db.whatsapp_billing_block(conn) is None
            assert db.clear_whatsapp_billing_block(conn) is False

    def test_a_second_block_does_not_overwrite_the_first_evidence(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)

        with db.get_db(path) as conn:
            db.block_whatsapp_billing(conn, "wamid.first")
            db.block_whatsapp_billing(conn, "wamid.second")
            blocked = db.whatsapp_billing_block(conn)

        assert blocked.billing_message_id == "wamid.first"

    def test_the_cli_unblocks_and_reports_the_evidence(self, tmp_path, capsys):
        """The private operator command shows the Meta message id in full.
        It is the only place the id is readable — this same call clears the
        row it lives on — and it is what the operator matches against the
        Meta billing page. Every general surface fingerprints it instead."""
        from istota.cli import cmd_whatsapp_billing_unblock

        path = tmp_path / "istota.db"
        db.init_db(path)
        config_path = _write_config(tmp_path, f'db_path = "{path}"\n')
        with db.get_db(path) as conn:
            db.block_whatsapp_billing(conn, "wamid.evidence")

        cmd_whatsapp_billing_unblock(SimpleNamespace(config=str(config_path)))
        output = capsys.readouterr().out

        assert "wamid.evidence" in output
        with db.get_db(path) as conn:
            assert db.whatsapp_billing_block(conn) is None

    def test_the_status_verb_reads_the_evidence_without_clearing_it(
        self, tmp_path, capsys,
    ):
        """The read-only half, and the reason it exists.

        The remedy is *check Meta billing, then unblock* — and the id needed
        for the first step used to be obtainable only by doing the second,
        since `clear_whatsapp_billing_block` takes the evidence with the
        block. The alert body and doctor's remedy both point here.
        """
        from istota.cli import cmd_whatsapp_billing_status

        path = tmp_path / "istota.db"
        db.init_db(path)
        config_path = _write_config(tmp_path, f'db_path = "{path}"\n')
        with db.get_db(path) as conn:
            db.block_whatsapp_billing(conn, "wamid.evidence")

        cmd_whatsapp_billing_status(SimpleNamespace(config=str(config_path)))
        output = capsys.readouterr().out

        assert "wamid.evidence" in output
        with db.get_db(path) as conn:
            assert db.whatsapp_billing_block(conn) is not None

    def test_the_status_verb_says_when_the_row_gates_nothing(self, tmp_path, capsys):
        # The row outlives the policy that reads it: switching to `allow_paid`
        # is one of the two documented ways to clear the circuit.
        from istota.cli import cmd_whatsapp_billing_status

        path = tmp_path / "istota.db"
        db.init_db(path)
        config_path = _write_config(
            tmp_path,
            f'db_path = "{path}"\n\n[whatsapp]\nbilling_policy = "allow_paid"\n',
        )
        with db.get_db(path) as conn:
            db.block_whatsapp_billing(conn, "wamid.evidence")

        cmd_whatsapp_billing_status(SimpleNamespace(config=str(config_path)))

        assert "not enforced" in capsys.readouterr().out

    def test_unblocking_an_open_circuit_says_so_without_inventing_evidence(
        self, tmp_path, capsys
    ):
        from istota.cli import cmd_whatsapp_billing_unblock

        path = tmp_path / "istota.db"
        db.init_db(path)
        config_path = _write_config(tmp_path, f'db_path = "{path}"\n')

        cmd_whatsapp_billing_unblock(SimpleNamespace(config=str(config_path)))

        assert "not blocked" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Redaction and masking in operator surfaces
# ---------------------------------------------------------------------------


class TestWhatsAppSecretRedaction:
    @pytest.mark.parametrize(
        "dotted", ["whatsapp.cloud.access_token", "whatsapp.cloud.app_secret", "whatsapp.cloud.verify_token"],
    )
    def test_every_credential_is_redacted(self, dotted):
        """One of the stage's four named starting failures."""
        cfg = Config()
        target = cfg
        *path, leaf = dotted.split(".")
        for part in path:
            target = getattr(target, part)
        setattr(target, leaf, "WHATSAPP-SENTINEL-SECRET")

        payload = admin_config_view.build_config_view(cfg)
        fields = {
            field["key"]: field
            for section in payload["sections"]
            for field in section["fields"]
        }

        assert "WHATSAPP-SENTINEL-SECRET" not in json.dumps(payload, default=str)
        assert fields[dotted]["secret"] is True
        assert fields[dotted]["set"] is True

    def test_the_business_number_is_masked_rather_than_rendered(self):
        cfg = Config()
        cfg.whatsapp = WhatsAppConfig(
            enabled=True,
            business_phone_number="+15559876543",
            cloud=WhatsAppCloudConfig(
                waba_id="123456789012345",
                phone_number_id="223456789012345",
                access_token="wa-access-token",
                app_secret="wa-app-secret",
                verify_token="wa-verify-token",
            ),
        )

        payload = admin_config_view.build_config_view(cfg)
        rendered = json.dumps(payload, default=str)
        fields = {
            field["key"]: field
            for section in payload["sections"]
            for field in section["fields"]
        }

        assert "+15559876543" not in rendered
        assert fields["whatsapp.business_phone_number"]["value"] == "+*******6543"
        assert "wa-access-token" not in rendered
        assert "wa-app-secret" not in rendered
        assert "wa-verify-token" not in rendered

    def test_the_identifiers_stay_visible_to_the_operator(self):
        """WABA and phone number ids are identifiers rather than secrets. The
        admin configuration page is the operator's own surface, and an id they
        cannot read is an id they cannot check against the Meta portal."""
        cfg = Config()
        cfg.whatsapp = WhatsAppConfig(
            cloud=WhatsAppCloudConfig(waba_id="123456789012345"),
        )

        fields = {
            field["key"]: field
            for section in admin_config_view.build_config_view(cfg)["sections"]
            for field in section["fields"]
        }

        assert fields["whatsapp.cloud.waba_id"]["value"] == "123456789012345"


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


def _seed_whatsapp_attempts(cfg, send_kind: str, count: int) -> None:
    """`count` claimed rows of `send_kind` in the config's current WABA month."""
    from istota.transport.whatsapp.outbound import quota_month

    month = quota_month(cfg)
    with db.get_db(cfg.db_path) as conn:
        for index in range(count):
            conn.execute(
                "INSERT INTO sent_whatsapp (logical_key, user_id, send_kind, "
                "status, body_chars, body_sha256, quota_month, claimed_at, "
                "created_at, updated_at) VALUES (?, 'alice', ?, 'accepted', 1, "
                "'x', ?, datetime('now'), datetime('now'), datetime('now'))",
                (f"task-result:{send_kind}:{index}", send_kind, month),
            )


class TestWhatsAppDoctorReadiness:
    def _results(self, cfg):
        return {
            result.name: result
            for result in doctor.run_checks(cfg, only=("whatsapp.",), probe=False)
        }

    def test_a_disabled_transport_is_skipped(self):
        results = self._results(Config())

        assert results
        assert all(result.status == doctor.SKIP for result in results.values())

    def test_a_complete_configuration_reports_ready(self):
        results = self._results(_ready_config())

        assert results["whatsapp.common"].status == doctor.OK
        detail = results["whatsapp.common"].detail.lower()
        assert "free_guard" in detail
        assert "deliver" not in detail

    def _baileys_config(self) -> Config:
        cfg = Config()
        cfg.site.hostname = "assistant.example.com"
        cfg.whatsapp = WhatsAppConfig(enabled=True, provider="baileys")
        return cfg

    def test_a_baileys_deployment_is_not_told_it_lacks_metas_credentials(self):
        """It declares none, so there is nothing to be missing."""
        result = self._results(self._baileys_config())["whatsapp.common"]

        assert result.status == doctor.OK
        assert "credential" not in result.detail.lower()

    def test_a_leftover_cloud_credential_does_not_fail_a_baileys_deployment(self):
        """The arm that made this worth fixing here rather than deferring.

        One or two of the three set is the shape of a deployment migrating off
        Cloud, and of a stale `secrets.env` entry still arriving through the
        `ISTOTA_WHATSAPP_*` overrides — which land whatever the provider is. The
        partial-credential arm reads that as a real mistake and returns FAIL, so
        `istota doctor` exited 1 and the hourly sweep alerted every admin about
        an adapter the deployment does not run.
        """
        cfg = self._baileys_config()
        cfg.whatsapp.cloud.app_secret = "left-over-from-the-cloud-era"

        result = self._results(cfg)["whatsapp.common"]

        assert result.status == doctor.OK

    def test_a_partial_cloud_credential_set_still_fails_under_cloud(self):
        """The control: the same shape, the other provider, the verdict the
        partial-set rule exists for."""
        cfg = _ready_config()
        cfg.whatsapp.cloud.app_secret = ""

        result = self._results(cfg)["whatsapp.common"]

        assert result.status == doctor.FAIL
        assert "app_secret" in result.detail

    def test_the_ready_line_claims_no_meta_facts_under_another_adapter(self):
        """Billing policy, quota month, cap and template are all Cloud facts
        and none governs a Baileys send."""
        detail = self._results(self._baileys_config())["whatsapp.common"].detail

        assert "baileys" in detail
        for meta_fact in ("free_guard", "quota month", "template"):
            assert meta_fact not in detail

    def test_missing_fields_are_named_without_their_values(self):
        cfg = _ready_config()
        cfg.whatsapp.cloud.access_token = ""
        cfg.whatsapp.cloud.app_secret = ""
        cfg.whatsapp.business_phone_number = "+15551234567"

        result = self._results(cfg)["whatsapp.common"]

        assert result.status == doctor.FAIL
        assert "access_token" in result.detail
        assert "app_secret" in result.detail
        assert "+15551234567" not in str(result)
        assert result.remedy

    def test_a_configured_secret_is_never_rendered(self):
        cfg = _ready_config()
        cfg.whatsapp.cloud.verify_token = "WHATSAPP-SENTINEL-SECRET"
        cfg.whatsapp.cloud.waba_id = ""

        result = self._results(cfg)["whatsapp.common"]

        assert result.status == doctor.FAIL
        assert "WHATSAPP-SENTINEL-SECRET" not in str(result)

    def test_credentials_absent_from_this_process_warn_rather_than_fail(self):
        """The Ansible shape: `config.toml` carries no secret and
        `secrets.env` delivers all three to the units. An operator running
        `istota doctor` from their own shell is reading an environment the
        daemon has and they do not, so a FAIL would report a working
        deployment as broken."""
        cfg = _ready_config()
        cfg.whatsapp.cloud.access_token = ""
        cfg.whatsapp.cloud.app_secret = ""
        cfg.whatsapp.cloud.verify_token = ""

        result = self._results(cfg)["whatsapp.common"]

        assert result.status == doctor.WARN
        assert result.remedy
        assert doctor.verdict([result])[0] is True

    def test_a_partial_credential_set_is_still_a_failure(self):
        """No delivery mechanism supplies one of three, so this is a real
        mistake rather than an environment this process cannot see."""
        cfg = _ready_config()
        cfg.whatsapp.cloud.app_secret = ""

        result = self._results(cfg)["whatsapp.common"]

        assert result.status == doctor.FAIL
        assert "app_secret" in result.detail
        assert "access_token" not in result.detail

    def test_the_template_state_is_reported_as_configured_only(self):
        """Meta owns approval, pause and category, so the local check may only
        report what the operator configured — never that a template will send."""
        cfg = _ready_config()
        cfg.whatsapp.cloud.billing_policy = "allow_paid"
        cfg.whatsapp.cloud.proactive_template = WhatsAppTemplateConfig(
            enabled=True, name="istota_result", language="en_US",
        )

        detail = self._results(cfg)["whatsapp.common"].detail.lower()

        assert "istota_result" in detail
        assert "approved" not in detail

    def test_the_billing_check_reports_a_closed_circuit_and_the_months_spend(
        self, tmp_path,
    ):
        cfg = _ready_config()
        cfg.db_path = tmp_path / "istota.db"
        db.init_db(cfg.db_path)

        result = self._results(cfg)["whatsapp.billing"]

        assert result.status == doctor.OK
        assert "circuit closed" in result.detail
        assert "0 service attempts" in result.detail

    def test_an_open_circuit_warns_and_fingerprints_its_evidence(self, tmp_path):
        """An open circuit refuses every send on a perfectly-configured
        deployment, so `whatsapp.common` reading `ready` says nothing about it.

        `WARN` rather than `FAIL`: the circuit is the guard doing its job, and
        exiting 1 over a deliberate protective trip trains an operator to stop
        reading the exit status. The evidence is fingerprinted because a
        `CheckResult` reaches the boot log and the admin Health pane.
        """
        cfg = _ready_config()
        cfg.db_path = tmp_path / "istota.db"
        db.init_db(cfg.db_path)
        with db.get_db(cfg.db_path) as conn:
            db.block_whatsapp_billing(conn, "wamid.billable.1")

        result = self._results(cfg)["whatsapp.billing"]

        assert result.status == doctor.WARN
        assert "wamid.billable.1" not in result.detail
        assert "billing-unblock" in result.remedy

    def test_an_exhausted_cap_warns_rather_than_reporting_a_closed_circuit(
        self, tmp_path,
    ):
        """The terminal state of the cap, which is silent everywhere else.

        `is_whatsapp_configured` answers False once the cap is spent, so the
        heartbeat skips the surface without writing an alert and only a
        task-driven send still reaches `_claim` to record `budget_exhausted`.
        Reporting `OK` at the cap would leave a dead surface, an empty inbox
        and a green check.
        """
        cfg = _ready_config()
        cfg.whatsapp.cloud.monthly_service_attempt_limit = 2
        cfg.db_path = tmp_path / "istota.db"
        db.init_db(cfg.db_path)
        _seed_whatsapp_attempts(cfg, "service", 2)

        result = self._results(cfg)["whatsapp.billing"]

        assert result.status == doctor.WARN
        assert "cap is spent" in result.detail
        assert cfg.whatsapp.cloud.business_timezone in result.remedy

    def test_a_stale_circuit_is_not_a_warning_under_paid_billing(self, tmp_path):
        # Switching to `allow_paid` is one of the two documented ways to clear
        # the circuit, and after it nothing reads the row: warning permanently
        # about a refusal that does not happen, with a remedy already applied,
        # is worse than saying nothing.
        cfg = _ready_config()
        cfg.whatsapp.cloud.billing_policy = "allow_paid"
        cfg.db_path = tmp_path / "istota.db"
        db.init_db(cfg.db_path)
        with db.get_db(cfg.db_path) as conn:
            db.block_whatsapp_billing(conn, "wamid.billable.1")

        result = self._results(cfg)["whatsapp.billing"]

        assert result.status == doctor.OK
        assert "not enforced" in result.detail

    def test_template_attempts_are_reported_as_the_unbounded_path(self, tmp_path):
        # The cap is named for service attempts and counts only those, so a
        # paid deployment's template volume is visible nowhere else.
        cfg = _ready_config()
        cfg.whatsapp.cloud.billing_policy = "allow_paid"
        cfg.db_path = tmp_path / "istota.db"
        db.init_db(cfg.db_path)
        _seed_whatsapp_attempts(cfg, "template", 3)

        detail = self._results(cfg)["whatsapp.billing"].detail

        assert "3 template attempts" in detail
        assert "does not bound" in detail

    def test_a_missing_database_is_skipped_rather_than_created(self, tmp_path):
        # A diagnostic that opens a database into existence leaves the
        # zero-byte file `check_framework_db` later reports as corruption.
        cfg = _ready_config()
        cfg.db_path = tmp_path / "absent" / "istota.db"

        result = self._results(cfg)["whatsapp.billing"]

        assert result.status == doctor.SKIP
        assert not cfg.db_path.exists()

    def test_an_unreadable_ledger_is_unanswered_rather_than_clear(self, tmp_path):
        # A reader must not call a boundary closed on a question it could not
        # settle: a database with no `sent_whatsapp` table is a migration gap,
        # not evidence that the circuit is shut.
        cfg = _ready_config()
        cfg.db_path = tmp_path / "istota.db"
        cfg.db_path.write_bytes(b"")

        result = self._results(cfg)["whatsapp.billing"]

        assert result.status == doctor.WARN
        assert "could not be read" in result.detail
