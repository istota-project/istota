"""`config_editor.schema` and `config_editor.check`: what the editor may do with
each key, and the subprocess that validates a document."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

from istota import apply as apply_module
from istota.config import PRIVATE_HOST_CONSUMERS, VPN_PARTS, VPN_PROVIDERS, VPN_WHEN_DOWN, Config, ProviderConfig, UserConfig, VpnConfig
from istota.config_editor import check, schema


WILDCARD_TABLES = {("users",): UserConfig(), ("providers",): ProviderConfig()}

#: The `[security]` settings an admin may change without the typed confirmation:
#: sizes, times, counts and housekeeping. A new field goes here or in `RISKY_KEYS`.
SECURITY_NOT_RISKY = frozenset({
    "credential_history_days", "credential_audit_days", "credential_exports_per_day",
    "credential_backup_retention", "credential_broker.scan_max_bytes",
    "credential_broker.leaf_validity_hours", "skill_proxy_timeout", "skill_proxy_timeouts",
    "skill_client_wait_seconds", "vault_fetch_limit_per_task", "vault_writes_per_task",
    "alias_mints_per_task",
    "skill_proxy_max_connections", "skill_proxy_max_concurrent", "skill_proxy_max_output_mb",
    "network_proxy_max_connections", "wallet_requests_per_task", "wallet_fills_per_purchase",
    "wallet_authorization_minutes", "sandbox_cache_dir", "sandbox_cache_sweep_enabled",
    "sandbox_cache_max_gb", "network.allow_pypi",
    "outbound.url_classifier", "outbound.url_classifier_model",
    "outbound.url_classifier_timeout_seconds",
})


def _leaves(owner, prefix: str = "") -> set[str]:
    found = set()
    for field in dataclasses.fields(owner):
        value = getattr(owner, field.name)
        if dataclasses.is_dataclass(value):
            found |= _leaves(value, f"{prefix}{field.name}.")
        else:
            found.add(prefix + field.name)
    return found


def _resolve(path: tuple[str, ...]) -> None:
    node = Config()
    for segment in path:
        if segment == "*":
            assert path[:1] in WILDCARD_TABLES, f"{'.'.join(path)}: no table of named entries"
            node = WILDCARD_TABLES[path[:1]]
            continue
        assert hasattr(node, segment), f"{'.'.join(path)} is not on the Config tree"
        node = getattr(node, segment)


class TestReadOnly:
    def test_every_read_only_path_is_a_field(self):
        for path in schema.READ_ONLY:
            _resolve(path)

    @pytest.mark.parametrize("dotted", [
        "site.hostname", "site.public_hostname", "site.tunnel", "nextcloud.url", "nextcloud.username", "nextcloud.app_password",
        "devbox.network_subnet", "web.enabled", "web.port", "browser.enabled",
        "browser.api_url", "talk.signaling.enabled", "talk.signaling.url",
        "whatsapp.enabled", "whatsapp.provider", "web.session_secret_key",
        "db_path", "workspace_path", "config_path", "users", "admin_users",
        "workspace_mount_path", "nextcloud.dav_prefix",
        "whatsapp.baileys.sidecar_command", "developer.gh_bin_path",
        "developer.glab_bin_path", "developer.tea_bin_path", "skills_dir",
    ])
    def test_the_spec_list_is_read_only_with_a_reason(self, dotted):
        reason = schema.READ_ONLY[tuple(dotted.split("."))]
        assert reason.strip()

    def test_user_briefings_are_retired_for_every_user(self):
        reason = schema.read_only_reason(("users", "alex", "briefings"))
        assert reason and "retired" in reason
        assert schema.editor_kind(("users", "alex", "briefings"), list, []) == "readonly"
        assert schema.read_only_reason(("users", "alex", "timezone")) is None

    @pytest.mark.parametrize("consumer", PRIVATE_HOST_CONSUMERS)
    def test_an_old_private_hosts_key_may_be_removed_and_never_written(self, consumer):
        path = (consumer, "private_hosts")
        assert path in schema.RETIRED
        reason = schema.read_only_reason(path)
        assert "[private_hosts]" in reason and "history entry" in reason
        assert schema.editor_kind(path, list[str], []) == "readonly"

    def test_the_table_itself_stays_editable(self):
        assert schema.read_only_reason(("private_hosts",)) is None
        assert ("private_hosts",) not in schema.RETIRED

    def test_each_host_reason_names_where_it_is_changed(self):
        for path in [("site", "hostname"), ("db_path",), ("browser", "enabled"), ("web", "port")]:
            assert "istota-stack" in schema.READ_ONLY[path]

    @pytest.mark.parametrize("name", ["public_hostname", "tunnel"])
    def test_the_public_address_has_a_verb_of_its_own(self, name):
        assert "istota-stack public-address" in schema.READ_ONLY[("site", name)]
        assert schema.editor_kind(("site", name), str, "") == "readonly"


class TestVpn:
    """Every `[vpn]` setting is edited on the page, and none needs the typed confirmation."""

    @pytest.mark.parametrize("name,declared,value,kind", [
        ("enabled", bool, False, "bool"),
        ("provider", str, "", "choice"),
        ("uses", list[str], list(VPN_PARTS), "multi_choice"),
        ("all_sites", bool, False, "bool"),
        ("hosts", list[str], [], "list"),
        ("direct_hosts", list[str], [], "list"),
        ("when_down", str, "direct", "choice"),
        ("countries", list[str], [], "list"),
        ("cities", list[str], [], "list"),
        ("relays", list[str], [], "list"),
        ("owned_only", bool, False, "bool"),
        ("exits", dict[str, list[str] | dict[str, str]], {}, "table"),
        ("host_exits", dict[str, str], {}, "table"),
        ("address", str, "", "str"),
        ("endpoint", str, "", "str"),
        ("public_key", str, "", "str"),
    ])
    def test_each_setting_has_its_control(self, name, declared, value, kind):
        assert VpnConfig.__dataclass_fields__[name].type == declared
        assert schema.editor_kind(("vpn", name), declared, value) == kind
        assert ("vpn", name) not in schema.RISKY_KEYS

    def test_the_provider_choices_are_the_loader_s_and_unset(self):
        assert schema.choices_for(("vpn", "provider")) == ("", *VPN_PROVIDERS)
        assert "custom" in VPN_PROVIDERS

    def test_the_parts_offered_are_the_loader_s(self):
        assert schema.multi_choices_for(("vpn", "uses")) == VPN_PARTS

    def test_the_answers_to_a_dead_vpn_are_the_loader_s(self):
        assert schema.choices_for(("vpn", "when_down")) == VPN_WHEN_DOWN == ("direct", "block")

    def test_what_the_loader_records_is_not_editable(self):
        assert schema.read_only_reason(("vpn", "emptied_exits"))


class TestRiskyAndTables:
    def test_every_risky_key_is_a_field(self):
        for path in schema.RISKY_KEYS:
            _resolve(path)

    def test_each_security_setting_is_on_one_of_the_two_lists(self):
        risky = {".".join(path[1:]) for path in schema.RISKY_KEYS if path[0] == "security"}
        assert risky.isdisjoint(SECURITY_NOT_RISKY)
        assert risky | SECURITY_NOT_RISKY == _leaves(Config().security)

    @pytest.mark.parametrize("dotted", [
        "security.network.enabled", "security.network.extra_hosts",
        "security.passthrough_env_vars", "security.sandbox_ro_paths",
        "security.credential_broker.enforce_reveal", "security.allow_unsandboxed_multi_user_vaults",
        "brain.native.base_url", "providers.*.base_url", "web.oauth2_userinfo_endpoint",
        "web.oauth2_token_endpoint", "web.auth_throttle_max_ip", "web.auth_throttle_max_email",
        "web.auth_throttle_window_seconds",
    ])
    def test_a_setting_that_lowers_a_protection_is_risky(self, dotted):
        assert tuple(dotted.split(".")) in schema.RISKY_KEYS

    @pytest.mark.parametrize("dotted,marked", [
        ("providers", True), ("providers.local.base_url", True), ("web.auth", True),
        ("providers.local.api_key", False), ("web.port", False),
    ])
    def test_a_field_is_marked_when_an_edit_of_it_can_be_risky(self, dotted, marked):
        assert schema.may_be_risky(tuple(dotted.split("."))) is marked

    def test_the_answer_to_an_address_that_fails_a_check_is_risky(self):
        path = ("security", "outbound", "url_checks")
        assert path in schema.RISKY_KEYS
        assert schema.editor_kind(path, str, "record") == "choice"
        assert schema.choices_for(path) == ("record", "hold")

    def test_any_private_address_grant_is_risky(self):
        assert ("private_hosts",) in schema.RISKY_KEYS
        for consumer in PRIVATE_HOST_CONSUMERS:
            assert (consumer, "private_hosts") not in schema.RISKY_KEYS

    def test_the_mail_gate_defaults_are_risky(self):
        """Each opens a gate for every user who never chose: outbound mail, or
        a stranger's first mail answered without asking (#1325)."""
        assert ("email", "outbound_approval_default") in schema.RISKY_KEYS
        assert ("email", "answer_unknown_senders_default") in schema.RISKY_KEYS

    def test_claiming_a_whole_mail_domain_is_risky(self):
        """On, istota takes all mail for the domain and drops what it does not know."""
        assert ("email", "catchall_domain") in schema.RISKY_KEYS

    def test_granting_a_devbox_the_forge_tokens_is_risky(self):
        assert ("devbox", "forge_users") in schema.RISKY_KEYS

    def test_the_oauth_client_secret_is_risky_by_its_path(self):
        assert ("web", "oauth2_client_secret") in schema.RISKY_KEYS

    @pytest.mark.parametrize("dotted", [
        "models.aliases", "default_briefings", "briefings.shared_blocks",
        "brain.source_type_overrides", "brain.native.model_overrides",
        "brain.native.extra_headers",
    ])
    def test_structured_fields_are_tables(self, dotted):
        assert tuple(dotted.split(".")) in schema.TABLE_PATHS

    def test_a_scalar_list_is_not_a_table(self):
        assert ("disabled_skills",) not in schema.TABLE_PATHS


class TestEditorKind:
    @pytest.mark.parametrize("dotted,declared,value,kind", [
        ("security.sandbox_enabled", bool, True, "bool"),
        ("scheduler.poll_interval", int, 2, "int"),
        ("bot_name", str, "Istota", "str"),
        ("module_data_dir", Path, Path("x"), "path"),
        ("disabled_skills", list[str], [], "list"),
        ("web.token_storage", str, "ephemeral", "choice"),
        ("web.auth", list[str], ["email"], "multi_choice"),
        ("email.imap_password", str, "", "secret"),
        ("models.aliases", dict, {}, "table"),
        ("db_path", Path, Path("/x"), "readonly"),
    ])
    def test_kinds(self, dotted, declared, value, kind):
        assert schema.editor_kind(tuple(dotted.split(".")), declared, value) == kind

    def test_an_optional_path_is_a_path(self):
        assert schema.editor_kind(("module_data_dir",), Path | None, None) == "path"

    def test_a_file_credential_that_is_not_secret_is_still_edited_as_one(self):
        """Routing follows file membership, not secrecy."""
        path = ("sms", "telnyx", "public_key")
        assert schema.editor_kind(path, str, "pk") == "secret"
        assert schema.credential_for(path) == {
            "kind": "file", "name": "istota_sms_telnyx_public_key",
        }

    def test_an_identifier_with_no_file_is_a_plain_field(self):
        path = ("sms", "twilio", "account_sid")
        assert schema.credential_for(path) is None
        assert schema.editor_kind(path, str, "AC1") == "str"

    def test_an_inline_credential_is_named_by_its_label(self):
        assert schema.credential_for(("web", "map", "api_key")) == {
            "kind": "inline", "name": "web.map.api_key",
        }

    def test_the_native_headers_are_one_file_credential_edited_as_a_secret(self):
        """A JSON object in its secrets file, so one write-only field, not a table."""
        path = ("brain", "native", "extra_headers")
        assert schema.credential_for(path) == {
            "kind": "file", "name": "istota_brain_native_extra_headers",
        }
        assert schema.editor_kind(path, dict, {}) == "secret"

    def test_choices(self):
        assert "encrypted" in schema.choices_for(("web", "token_storage"))
        assert schema.choices_for(("bot_name",)) is None
        assert "email" in schema.multi_choices_for(("web", "auth"))
        assert schema.multi_choices_for(("bot_name",)) is None


def _string_model_fields() -> list[tuple[str, ...]]:
    """Every `str` field of the `Config` tree named `model` or `*_model`."""
    import dataclasses
    import typing

    found: list[tuple[str, ...]] = []

    def walk(owner: type, prefix: tuple[str, ...]) -> None:
        hints = typing.get_type_hints(owner)
        for f in dataclasses.fields(owner):
            declared = schema._unwrap_optional(hints.get(f.name))
            path = prefix + (f.name,)
            if dataclasses.is_dataclass(declared):
                walk(declared, path)
            elif declared is str and (f.name == "model" or f.name.endswith("_model")):
                found.append(path)

    walk(Config, ())
    return found


class TestModelFields:
    def test_every_model_path_is_a_string_field(self):
        for path in schema.MODEL_FIELDS:
            _resolve(path)
        for path in schema.MODEL_PATTERN_FIELDS:
            _resolve(path)

    def test_no_model_field_is_left_out(self):
        """A `model` / `*_model` string field is a picker or exempted with a reason."""
        listed = set(schema.MODEL_FIELDS) | set(schema.MODEL_FIELD_EXEMPT)
        missing = [".".join(p) for p in _string_model_fields() if p not in listed]
        assert not missing, f"add these to MODEL_FIELDS or MODEL_FIELD_EXEMPT: {missing}"
        assert all(reason.strip() for reason in schema.MODEL_FIELD_EXEMPT.values())

    @pytest.mark.parametrize("path", sorted(schema.MODEL_FIELDS))
    def test_every_model_path_gets_the_model_editor(self, path):
        assert schema.editor_kind(path, str, "") == "model"

    def test_enabled_gets_the_patterns_editor(self):
        assert schema.editor_kind(("models", "enabled"), list[str] | None, None) == "model_patterns"

    def test_the_deprecated_root_model_stays_a_text_field(self):
        assert schema.editor_kind(("model",), str, "") == "str"

    def test_doctors_internal_fields_are_model_fields(self):
        from istota import doctor

        for _, path in doctor._INTERNAL_MODEL_FIELDS:
            assert path in schema.MODEL_FIELDS
            assert schema.MODEL_FIELDS[path].brain is None


class TestEnvOverride:
    def test_a_set_non_secret_override_is_named(self):
        assert schema.env_override_for(("web", "auth"), {"ISTOTA_WEB_AUTH": "email"}) == "ISTOTA_WEB_AUTH"

    def test_an_empty_variable_overrides_nothing(self):
        assert schema.env_override_for(("web", "auth"), {"ISTOTA_WEB_AUTH": "  "}) is None

    def test_a_file_credentials_variable_is_never_an_override(self):
        """On the stack every secrets file is exported, so the variable is always set."""
        environ = {"ISTOTA_EMAIL_IMAP_PASSWORD": "x"}
        assert schema.env_override_for(("email", "imap_password"), environ) is None

    def test_a_variable_with_no_secrets_file_is(self):
        environ = {"ISTOTA_SMS_TWILIO_ACCOUNT_SID": "x"}
        assert schema.env_override_for(("sms", "twilio", "account_sid"), environ) == (
            "ISTOTA_SMS_TWILIO_ACCOUNT_SID"
        )

    def test_the_twilio_token_has_a_file_now_so_its_variable_is_not(self):
        environ = {"ISTOTA_SMS_TWILIO_AUTH_TOKEN": "x"}
        assert schema.env_override_for(("sms", "twilio", "auth_token"), environ) is None


def _fake(script: str) -> list[str]:
    return [sys.executable, "-c", script]


class TestRunCheck:
    async def test_the_reply_is_read(self):
        script = (
            "import sys, json; sys.stdin.read();"
            "print(json.dumps({'problems': [{'kind': 'discarded', 'path': ['a'], 'message': 'm'}],"
            " 'error': None}))"
        )
        result = await check.run_check({"bot_name": "x"}, command=_fake(script))
        assert result.problems == [{"kind": "discarded", "path": ["a"], "message": "m"}]
        assert result.error is None

    async def test_the_plan_is_fed_on_stdin_as_a_config_section(self):
        script = (
            "import sys, json, tomllib; plan = tomllib.loads(sys.stdin.read());"
            "print(json.dumps({'problems': [], 'error': plan['config']['bot_name']}))"
        )
        result = await check.run_check({"bot_name": "fed"}, command=_fake(script))
        assert result.error == "fed"

    async def test_environ_is_laid_over_the_inherited_environment(self, monkeypatch):
        """A new file credential reaches the check as the variable its file
        becomes, the way the restarted process will read it."""
        monkeypatch.setenv("ISTOTA_CHECK_INHERITED", "kept")
        script = (
            "import sys, json, os; sys.stdin.read();"
            "print(json.dumps({'problems': [], 'error': "
            "os.environ.get('ISTOTA_CHECK_INHERITED', '') + '|' + os.environ.get('ISTOTA_CHECK_NEW', '')}))"
        )
        result = await check.run_check(
            {}, command=_fake(script), environ={"ISTOTA_CHECK_NEW": "laid-over"},
        )
        assert result.error == "kept|laid-over"

    async def test_a_reply_that_is_not_json_is_a_blocking_error(self, caplog):
        result = await check.run_check(
            {"bot_name": "SECRET-STDIN"}, command=_fake("import sys; sys.stdin.read(); print('nope')"),
        )
        assert result.error == check.INCOMPLETE
        assert result.refused
        assert "SECRET-STDIN" not in caplog.text

    async def test_a_reply_of_the_wrong_shape_is_a_blocking_error(self):
        script = "import sys; sys.stdin.read(); print('{\"problems\": 3, \"error\": null}')"
        result = await check.run_check({}, command=_fake(script))
        assert result.error == check.INCOMPLETE

    async def test_a_timeout_is_a_blocking_error(self):
        result = await check.run_check(
            {}, command=_fake("import time; time.sleep(30)"), timeout=0.5,
        )
        assert result.error == check.INCOMPLETE

    async def test_a_document_toml_cannot_write_is_an_error_without_a_process(self):
        result = await check.run_check({"bot_name": object()}, command=["/nonexistent"])
        assert result.error is not None
        assert result.error != check.INCOMPLETE

    async def test_the_real_command_reports_a_discarded_value(self):
        """The seam: the default command is `istota apply --check -f - --json`."""
        result = await check.run_check({"scheduler": {"talk_poll_timeout": 0}})
        assert result.error is None
        assert any(
            problem["kind"] == "discarded" and problem["path"] == ["scheduler", "talk_poll_timeout"]
            for problem in result.problems
        ), result.problems


class TestCheckCurrent:
    async def test_an_unparsable_file_is_an_error_without_a_process(self, monkeypatch):
        async def refuse(*args, **kwargs):
            raise AssertionError("no check should run")

        monkeypatch.setattr(check, "run_check", refuse)
        result = await check.check_current("x = = 1\n", "d-unparsable")
        assert result.error and result.error.startswith("config.toml does not parse")

    async def test_one_check_per_digest(self, monkeypatch):
        calls = []

        async def fake(document, **kwargs):
            calls.append(document)
            return apply_module.CheckResult(problems=[])

        monkeypatch.setattr(check, "run_check", fake)
        check.forget_cached()
        await check.check_current('bot_name = "a"\n', "d1")
        await check.check_current('bot_name = "a"\n', "d1")
        await check.check_current('bot_name = "b"\n', "d2")
        assert calls == [{"bot_name": "a"}, {"bot_name": "b"}]

    async def test_an_incomplete_check_is_not_cached(self, monkeypatch):
        calls = []

        async def fake(document, **kwargs):
            calls.append(document)
            return apply_module.CheckResult(error=check.INCOMPLETE)

        monkeypatch.setattr(check, "run_check", fake)
        check.forget_cached()
        await check.check_current('bot_name = "a"\n', "d3")
        await check.check_current('bot_name = "a"\n', "d3")
        assert len(calls) == 2
