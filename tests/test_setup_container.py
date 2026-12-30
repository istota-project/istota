"""The container half of ``istota setup``: what it writes, and that it loads.

The container ``config.toml`` is written once and then owned by the operator,
so these tests are the whole of what stands between an answer and the key it
should have reached. Each answer is checked against the loaded ``Config``
rather than the text, because the loader is the reader that matters.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
import yaml

from istota import apply, setup_wizard
from istota.config import Config, SchedulerConfig, load_config
from istota.lib import local_models, rclone_conf
from istota.setup_wizard import (
    CONSOLE_SECRETS,
    DAEMON_ONLY_SECRETS,
    SECRET_NAMES,
    TUNNEL_SECRETS,
    VPN_SECRETS,
    ContainerAnswers,
    container_secret_values,
    render_container_config,
    render_stack_env,
    render_host_env,
)

REPO = Path(__file__).resolve().parents[1]
COMPOSE = REPO / "docker" / "docker-compose.yml"


def _full_answers(**overrides) -> ContainerAnswers:
    """Every optional part on, every credential distinct, so an answer that
    lands on the wrong key is told apart from one that lands on the right one."""
    answers = ContainerAnswers(
        bot_name="Zed",
        user_id="alice",
        display_name="Alice Example",
        timezone="Europe/Berlin",
        user_email="alice@example.test",
        hostname="bot.example.test",
        ingress="proxied",
        upstream_proxy="10.0.0.5",
        listen_addr="10.0.0.20",
        listen_port=8080,
        nextcloud_url="http://nextcloud",
        nextcloud_public_url="https://cloud.example.test",
        nextcloud_username="zed-bot",
        nextcloud_app_password="nc-app-password",
        nextcloud_dav_prefix="Shared Files",
        nextcloud_auto_share_bot_dir=False,
        talk_enabled=True,
        oauth_client_id="client-id",
        oauth_client_secret="client-secret",
        brain_kind="native",
        native_provider="local",
        native_provider_kind="openai_compat",
        native_base_url="https://llm.example.test/v1",
        native_model="model-x",
        native_api_key="native-key",
        email_enabled=True,
        imap_host="imap.example.test",
        imap_user="zed@example.test",
        imap_password="imap-password",
        smtp_host="smtp.example.test",
        bot_email="zed@example.test",
        location_enabled=True,
        money_enabled=False,
        developer_enabled=True,
        gitlab_token="gitlab-token",
        github_token="github-token",
        profiles=("browser", "signaling", "whatsapp-baileys"),
        session_secret="s" * 64,
    )
    for key, value in overrides.items():
        setattr(answers, key, value)
    return answers


def _load(tmp_path: Path, text: str, monkeypatch, env: dict[str, str] | None = None):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    for name, value in (env or {}).items():
        if value:
            monkeypatch.setenv(name.upper(), value)
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    return load_config(path)


class TestEveryAnswerReachesItsKey:
    def test_new_setup_does_not_author_legacy_default_copies(self):
        document = tomllib.loads(render_container_config(_full_answers(), inline_credentials=False))
        assert "default_briefings" not in document
        assert all("default_briefings" not in user for user in document.get("users", {}).values())

    def test_the_full_answer_set_loads_with_secrets_from_the_environment(
        self, tmp_path, monkeypatch,
    ):
        a = _full_answers()
        config = _load(
            tmp_path, render_container_config(a, inline_credentials=False),
            monkeypatch, env=container_secret_values(a),
        )

        assert config.bot_name == "Zed"
        assert str(config.db_path) == "/data/db/istota.db"
        assert str(config.workspace_path) == "/mnt/shared"
        assert str(config.workspace_mount_path) == "/mnt/shared"
        written = tomllib.loads(render_container_config(a, inline_credentials=False))
        assert written["workspace_mount_path"] == "/mnt/shared"
        assert "nextcloud_mount_path" not in written
        assert config.security.sandbox_enabled is True
        assert config.security.skill_proxy_enabled is True

        assert config.nextcloud.url == "http://nextcloud"
        assert config.nextcloud.username == "zed-bot"
        assert config.nextcloud.app_password == "nc-app-password"
        assert config.nextcloud.dav_prefix == "Shared Files"
        assert config.nextcloud.auto_share_bot_dir is False
        assert config.talk.enabled is True
        assert config.talk.bot_username == "zed-bot"
        assert config.talk.signaling.enabled is True
        assert config.talk.signaling.url == "http://signaling:8080"

        assert config.brain.kind == "native"
        assert config.brain.native.provider == "local"
        assert config.brain.native.model == "model-x"
        # An operator's own provider: its key is inline, since compose declares
        # secrets by fixed name.
        assert config.providers["local"].kind == "openai_compat"
        assert config.providers["local"].base_url == "https://llm.example.test/v1"
        assert config.providers["local"].api_key == "native-key"
        # Nothing the native brain needs is missing (the CLI half is a
        # per-process answer, `resolve_process_auth`).
        assert "native" not in config.brain.unconfigured

        assert config.email.enabled is True
        assert config.email.imap_host == "imap.example.test"
        assert config.email.imap_user == "zed@example.test"
        assert config.email.imap_password == "imap-password"
        assert config.email.smtp_host == "smtp.example.test"
        assert config.email.bot_email == "zed@example.test"

        assert config.location.enabled is True
        assert config.browser.enabled is True
        assert config.browser.api_url == "http://istota-browser:9223"
        assert config.whatsapp.enabled is True
        assert config.whatsapp.provider == "baileys"

        assert config.developer.enabled is True
        assert config.developer.repos_dir == "/data/repos"
        assert config.developer.gitlab_token == "gitlab-token"
        assert config.developer.github_token == "github-token"
        assert config.developer.gh_bin_path == "/usr/local/lib/istota_forge/gh"

        assert config.web.enabled is True
        assert config.web.auth == ["nextcloud", "email"]
        assert config.web.trusted_proxy_hops == 2
        assert config.web.token_storage == "encrypted"
        assert config.web.session_secret_key == "s" * 64
        assert config.web.oauth2_provider == "https://cloud.example.test"
        assert config.web.oauth2_client_id == "client-id"
        assert config.web.oauth2_client_secret == "client-secret"
        assert config.web.oauth2_token_endpoint == (
            "http://nextcloud/index.php/apps/oauth2/api/v1/token"
        )
        assert config.web.oauth2_redirect_uri == "https://bot.example.test/istota/callback"
        assert config.site.hostname == "bot.example.test"

        user = config.users["alice"]
        assert user.display_name == "Alice Example"
        assert user.timezone == "Europe/Berlin"
        assert user.email_addresses == ["alice@example.test"]
        assert user.disabled_modules == ["money"]

    def test_no_credential_is_in_the_file_when_secrets_are_files(self):
        a = _full_answers()
        text = render_container_config(a, inline_credentials=False)

        for name, value in container_secret_values(a).items():
            if value:
                assert value not in text, name

    def test_inline_credentials_load_without_any_environment(self, tmp_path, monkeypatch):
        a = _full_answers()
        config = _load(tmp_path, render_container_config(a, inline_credentials=True), monkeypatch)

        assert config.nextcloud.app_password == "nc-app-password"
        assert config.providers["local"].api_key == "native-key"
        assert config.email.imap_password == "imap-password"
        assert config.web.oauth2_client_secret == "client-secret"
        assert config.web.session_secret_key == "s" * 64
        assert config.developer.gitlab_token == "gitlab-token"

    def test_local_storage_turns_talk_off_and_keeps_caldav(self, tmp_path, monkeypatch):
        a = ContainerAnswers(
            user_id="bob", caldav_url="https://dav.example.test", caldav_username="bob",
            caldav_password="dav-password", session_secret="t" * 64,
        )
        config = _load(
            tmp_path, render_container_config(a, inline_credentials=False),
            monkeypatch, env=container_secret_values(a),
        )

        assert config.storage_is_nextcloud is False
        assert config.talk.enabled is False
        assert config.caldav.url == "https://dav.example.test"
        assert config.caldav.password == "dav-password"
        assert config.web.auth == ["email"]
        assert config.web.trusted_proxy_hops == 1
        # The network proxy is left at the default, which is on, as on the
        # canonical shape; the wizard does not write the key at all.
        assert config.security.network.enabled is True
        assert "network" not in tomllib.loads(
            render_container_config(a, inline_credentials=False)
        ).get("security", {})

    def test_a_credential_with_toml_syntax_in_it_survives(self, tmp_path, monkeypatch):
        tricky = 'a"b\\c\nd\x1b'
        a = _full_answers(nextcloud_app_password=tricky)
        config = _load(tmp_path, render_container_config(a, inline_credentials=True), monkeypatch)
        assert config.nextcloud.app_password == tricky


class TestTheSecretFilesMatchCompose:
    def _compose(self) -> dict:
        return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))

    def test_compose_declares_exactly_the_wizards_secret_names(self):
        declared = set(self._compose().get("secrets", {}))
        assert declared == set(SECRET_NAMES)

    @pytest.mark.parametrize("service", ["daemon", "web"])
    def test_every_istota_image_service_mounts_every_secret(self, service):
        mounted = self._compose()["services"][service].get("secrets", [])
        # The model-listing key is read by the discovery fetch, which runs in
        # the daemon alone, so `web` never mounts it. The VNC password is the
        # browser's and the console relay's, in `web`, never the daemon's.
        expected = tuple(
            name for name in SECRET_NAMES
            if name not in VPN_SECRETS and name not in TUNNEL_SECRETS and (
                (service == "daemon" and name not in CONSOLE_SECRETS)
                or (service == "web" and name not in DAEMON_ONLY_SECRETS)
            )
        )
        assert sorted(mounted) == sorted(expected)

    def test_web_is_denied_only_the_listing_key_and_the_browser_token(self):
        assert DAEMON_ONLY_SECRETS == {"istota_anthropic_listing_key", "istota_browser_api_token"}

    def test_the_daemon_and_web_are_told_whether_the_vpns_keys_are_set(self):
        services = self._compose()["services"]
        for service in ("daemon", "web"):
            for variable in VPN_SECRETS.values():
                assert services[service]["environment"][variable] == f"${{{variable}:-}}"

    def test_each_secret_file_is_read_from_the_stack_secrets_dir(self):
        for name, spec in self._compose()["secrets"].items():
            assert spec == {"file": f"${{ISTOTA_SECRETS_DIR:-./secrets}}/{name}"}, name

    def test_each_name_is_a_variable_the_daemon_reads(self):
        """A secret file nothing reads is a credential written for nobody.

        The names come back uppercased into the environment by
        `istota-secrets`; every one but the two Claude Code credentials is a
        `load_config` override, and those two are read by the `claude` CLI.
        """
        from istota.config import (
            BUILTIN_PROVIDERS,
            SERVARR_APPS,
            provider_headers_variable,
            provider_key_variable,
            servarr_key_variable,
        )

        source = (REPO / "src" / "istota" / "config.py").read_text(encoding="utf-8")
        # Built per app; tests/test_config_servarr.py loads a key from each.
        servarr = {servarr_key_variable(app) for app in SERVARR_APPS}
        # Built per provider; tests/test_llm_providers.py loads each one.
        providers = {
            variable(provider_id)
            for provider_id in BUILTIN_PROVIDERS
            for variable in (provider_key_variable, provider_headers_variable)
        }
        for name in SECRET_NAMES:
            # The `claude` CLI reads the token. `anthropic_api_key` needs no
            # exemption: `load_config` reads it as `ANTHROPIC_API_KEY`, the
            # transition row of `LEGACY_PROVIDER_SOURCES`.
            if name == "claude_code_oauth_token":
                continue
            # Read as a file and never as a variable.
            if name in DAEMON_ONLY_SECRETS | CONSOLE_SECRETS | TUNNEL_SECRETS | VPN_SECRETS.keys():
                continue
            if name.upper() in servarr | providers:
                continue
            assert f'"{name.upper()}"' in source, name
        assert servarr <= {name.upper() for name in SECRET_NAMES}
        assert providers <= {name.upper() for name in SECRET_NAMES}


def _args(tmp_path: Path, **kw):
    base = dict(
        shape="container", vm_dir=str(tmp_path / "vm"), data_dir=str(tmp_path / "data"),
        yes=True, force=False, user="alice", display_name=None, timezone=None,
        user_email=None, bot_name=None, hostname=None, ingress=None,
        upstream_proxy=None, listen_addr=None, listen_port=None, tls_cert_source=None,
        nextcloud_url=None, nextcloud_public_url=None, nextcloud_user=None,
        nextcloud_dav_prefix=None, no_nextcloud_auto_share=False, no_talk=False,
        workspace=None,
        oauth_client_id=None, no_email_login=False, brain="native",
        native_provider="anthropic", native_provider_kind=None,
        native_base_url=None, native_model="model-x", email=False,
        imap_host=None, imap_user=None, smtp_host=None, bot_email=None, authserv_id=None,
        caldav_url=None, caldav_username=None, location=False, developer=False,
        profile=None, no_money=False, no_health=False, no_feeds=False,
        no_briefings=False, storage=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestTheCliCredential:
    """The CLI's API key is the `anthropic` provider's (`istota_provider_
    anthropic_api_key`), the mode is written, and the model-listing key comes
    from a file and never from the environment (the model-catalogue spec,
    Stage 3)."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        for name in ("ISTOTA_BRAIN_NATIVE_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                     "ISTOTA_PROVIDER_ANTHROPIC_API_KEY", "ISTOTA_ANTHROPIC_LISTING_KEY",
                     "ISTOTA_SETUP_SHAPE"):
            monkeypatch.delenv(name, raising=False)

    def _setup(self, tmp_path, **kw):
        args = _args(tmp_path, brain="claude_code", native_provider=None, native_model=None, **kw)
        assert setup_wizard.run_setup(args, out=lambda *_: None) == 0
        secrets = tmp_path / "vm" / "secrets"
        doc = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        return doc, secrets

    def test_an_api_key_goes_to_the_providers_file_with_the_mode(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_PROVIDER_ANTHROPIC_API_KEY", "cli-key")
        doc, secrets = self._setup(tmp_path)
        assert doc["brain"]["claude_code"]["auth"] == "api_key"
        assert (secrets / "istota_provider_anthropic_api_key").read_text() == "cli-key"
        assert (secrets / "anthropic_api_key").read_text() == ""

    def test_the_legacy_variable_is_read_into_the_current_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "legacy-key")
        doc, secrets = self._setup(tmp_path)
        assert doc["brain"]["claude_code"]["auth"] == "api_key"
        assert (secrets / "istota_provider_anthropic_api_key").read_text() == "legacy-key"

    def test_a_token_is_subscription(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
        doc, secrets = self._setup(tmp_path)
        assert doc["brain"]["claude_code"]["auth"] == "subscription"
        assert (secrets / "istota_provider_anthropic_api_key").read_text() == ""

    def test_a_rerun_carries_a_legacy_key_file_into_the_providers(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "legacy-key")
        self._setup(tmp_path)
        secrets = tmp_path / "vm" / "secrets"
        (secrets / "istota_provider_anthropic_api_key").chmod(0o600)
        (secrets / "istota_provider_anthropic_api_key").write_text("")
        (secrets / "anthropic_api_key").chmod(0o600)
        (secrets / "anthropic_api_key").write_text("stack-legacy")
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        doc, secrets = self._setup(tmp_path, force=True)
        assert (secrets / "istota_provider_anthropic_api_key").read_text() == "stack-legacy"
        assert doc["brain"]["claude_code"]["auth"] == "api_key"

    def test_the_listing_key_comes_from_the_named_file(self, tmp_path, monkeypatch):
        key_file = tmp_path / "listing"
        key_file.write_text("LIST-KEY\n")
        _doc, secrets = self._setup(tmp_path, anthropic_model_listing_key_file=str(key_file))
        assert (secrets / "istota_anthropic_listing_key").read_text() == "LIST-KEY"

    def test_the_listing_key_is_never_read_from_the_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_ANTHROPIC_LISTING_KEY", "FROM-ENV")
        _doc, secrets = self._setup(tmp_path)
        assert (secrets / "istota_anthropic_listing_key").read_text() == ""

    def test_without_a_vm_dir_the_api_key_is_inline(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_PROVIDER_ANTHROPIC_API_KEY", "cli-key")
        args = _args(tmp_path, vm_dir=None, brain="claude_code", native_provider=None, native_model=None)
        assert setup_wizard.run_setup(args, out=lambda *_: None) == 0
        doc = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        assert doc["providers"]["anthropic"]["api_key"] == "cli-key"
        assert doc["brain"]["claude_code"]["auth"] == "api_key"


class TestTheRun:
    @pytest.fixture(autouse=True)
    def _credentials(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)

    def test_it_writes_the_files_with_their_modes(self, tmp_path):
        assert setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None) == 0

        data, vm = tmp_path / "data", tmp_path / "vm"
        config = data / "config" / "config.toml"
        assert _mode(config) == 0o600
        assert _mode(data / ".secret_key") == 0o600
        assert len((data / ".secret_key").read_text()) == 64
        assert "alice" in (data / "config" / "admins").read_text().split()
        assert _mode(vm / "secrets") == 0o700
        for name in SECRET_NAMES:
            assert _mode(vm / "secrets" / name) == 0o400, name
        # The legacy variable is read as native's provider's key, and written
        # to that provider's file; the legacy file is left empty.
        assert (vm / "secrets" / "istota_provider_anthropic_api_key").read_text() == "native-key"
        assert (vm / "secrets" / "istota_brain_native_api_key").read_text() == ""
        assert (vm / "secrets" / "anthropic_api_key").read_text() == ""
        assert 'provider = "anthropic"' in config.read_text()
        assert "native-key" not in config.read_text()
        env = (vm / ".env").read_text()
        assert "COMPOSE_PROFILES=" in env and "ISTOTA_SECRETS_DIR=./secrets" in env
        assert "STORAGE=local" in (vm / "host.env").read_text()

    def test_it_marks_every_resource_unmanaged(self, tmp_path):
        """A fresh setup hands the config, the secrets and the admins to
        whoever edits next; a management plan claims them back on its run."""
        import json

        assert setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None) == 0

        marker = tmp_path / "data" / "config" / "managed.json"
        assert _mode(marker) == 0o600
        entries = json.loads(marker.read_text())
        assert set(entries) == {"config", "secrets", "admins"}
        for entry in entries.values():
            assert (entry["managed"], entry["source"]) == (False, "setup")
            assert entry["at"]

    def test_an_existing_config_is_refused_without_force(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        with pytest.raises(setup_wizard.SetupError, match="already exists"):
            setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)

    def test_a_forced_rerun_keeps_the_master_key_and_the_session_key(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        key = (tmp_path / "data" / ".secret_key").read_text()
        session = (tmp_path / "vm" / "secrets" / "istota_web_session_secret_key").read_text()

        setup_wizard.run_setup(_args(tmp_path, force=True), out=lambda *_: None)

        assert (tmp_path / "data" / ".secret_key").read_text() == key
        assert (
            tmp_path / "vm" / "secrets" / "istota_web_session_secret_key"
        ).read_text() == session

    def test_a_rerun_with_no_answer_keeps_a_working_credential(self, tmp_path, monkeypatch):
        """A credential the re-run was not given is one the operator did not
        mean to remove: `istota-stack setup --force` without the token in the
        environment rewrote every file from the new answers and emptied it."""
        monkeypatch.setenv("ISTOTA_DEVELOPER_GITLAB_TOKEN", "glpat-working")
        setup_wizard.run_setup(_args(tmp_path, developer=True), out=lambda *_: None)
        secret = tmp_path / "vm" / "secrets" / "istota_developer_gitlab_token"
        assert secret.read_text() == "glpat-working"
        monkeypatch.delenv("ISTOTA_DEVELOPER_GITLAB_TOKEN")

        setup_wizard.run_setup(_args(tmp_path, developer=True, force=True), out=lambda *_: None)

        assert secret.read_text() == "glpat-working"
        assert _mode(secret) == 0o400

    def test_a_rerun_with_a_new_answer_replaces_the_credential(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_DEVELOPER_GITLAB_TOKEN", "glpat-working")
        setup_wizard.run_setup(_args(tmp_path, developer=True), out=lambda *_: None)
        monkeypatch.setenv("ISTOTA_DEVELOPER_GITLAB_TOKEN", "glpat-rotated")

        setup_wizard.run_setup(_args(tmp_path, developer=True, force=True), out=lambda *_: None)

        assert (tmp_path / "vm" / "secrets" / "istota_developer_gitlab_token").read_text() == "glpat-rotated"

    def test_a_git_token_is_not_asked_for_and_the_end_says_where_it_goes(self, tmp_path):
        """A person at the terminal enters their own in Settings; one that is
        already in the environment or a secret file still reaches the import."""
        asked: list[str] = []

        def answer(prompt: str) -> str:
            asked.append(prompt)
            return "y" if "developer skill" in prompt else ""

        def answer_secret(prompt: str) -> str:
            asked.append(prompt)
            return ""

        said: list[str] = []
        setup_wizard.run_setup(
            _args(tmp_path, yes=False), input_fn=answer, getpass_fn=answer_secret, out=said.append,
        )

        assert any("developer skill" in prompt for prompt in asked)
        assert not [p for p in asked if "GitLab" in p or "GitHub" in p]
        assert "Settings > Connections" in said[-1]
        assert not (tmp_path / "vm" / "secrets" / "istota_developer_gitlab_token").read_text()

    def test_with_the_developer_skill_off_the_end_names_no_git_account(self, tmp_path):
        said: list[str] = []
        setup_wizard.run_setup(_args(tmp_path), out=said.append)
        assert not [line for line in said if "Git account" in line]

    def test_without_a_vm_dir_credentials_go_into_the_private_config(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path, vm_dir=None), out=lambda *_: None)

        config = tmp_path / "data" / "config" / "config.toml"
        assert 'api_key = "native-key"' in config.read_text()
        assert _mode(config) == 0o600
        assert not (tmp_path / "vm").exists()

    def test_the_image_selects_the_container_half(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SETUP_SHAPE", "container")
        args = _args(tmp_path, shape=None)
        assert setup_wizard.setup_shape(args) == "container"
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE")
        assert setup_wizard.setup_shape(_args(tmp_path, shape=None)) == "container"

    def test_outside_the_image_it_refuses_and_names_the_local_vm(self, tmp_path):
        """The standalone half is gone. Outside the image, with no --vm-dir,
        setup refuses before writing anything and names what replaced it."""
        args = _args(tmp_path, shape=None, vm_dir=None)
        with pytest.raises(setup_wizard.SetupError) as excinfo:
            setup_wizard.run_setup(args, out=lambda *_: None)
        assert "install.sh --local" in str(excinfo.value)
        assert "import-standalone" in str(excinfo.value)
        assert not (tmp_path / "data").exists()

    def test_update_is_no_longer_a_command(self, monkeypatch, capsys):
        from istota import cli

        monkeypatch.setattr("sys.argv", ["istota", "update"])
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 2
        assert "invalid choice: 'update'" in capsys.readouterr().err

    def test_proxied_ingress_without_an_upstream_is_refused(self, tmp_path):
        with pytest.raises(setup_wizard.SetupError, match="upstream"):
            setup_wizard.run_setup(
                _args(tmp_path, hostname="bot.example.test", ingress="proxied"),
                out=lambda *_: None,
            )
        assert not (tmp_path / "data" / "config" / "config.toml").exists()

    def test_proxied_ingress_refuses_a_wildcard_listener(self, tmp_path):
        with pytest.raises(setup_wizard.SetupError, match="0.0.0.0"):
            setup_wizard.run_setup(
                _args(
                    tmp_path, hostname="bot.example.test", ingress="proxied",
                    upstream_proxy="10.0.0.5", listen_addr="0.0.0.0",
                ),
                out=lambda *_: None,
            )

    def test_interactive_answers_reach_the_config(self, tmp_path, monkeypatch):
        """The prompt path, driven end to end with a scripted terminal."""
        answers = iter([
            "", "carol", "Carol", "UTC", "", "localhost", "local",
            "y", "http://nextcloud", "", "", "", "Shared Files", "n", "y", "",
            "claude_code", "n", "n", "y", "y", "y", "y", "n", "", "n", "y", "n", "n",
        ])
        # The last one is the optional model-listing key, left empty.
        secrets = iter(["nc-pass", "oauth-token", ""])
        monkeypatch.delenv("ISTOTA_BRAIN_NATIVE_API_KEY")
        # Every opt-out module asked about, whatever extras this venv has.
        monkeypatch.setattr("istota.modules.module_available", lambda _name: True)
        args = _args(tmp_path, yes=False, user=None, brain=None, native_model=None)
        output = []

        def answer(_prompt):
            assert output[0] == setup_wizard.setup_banner()
            return next(answers)

        assert setup_wizard.run_setup(
            args, input_fn=answer,
            getpass_fn=lambda _prompt: next(secrets), out=output.append,
        ) == 0
        assert output.count(setup_wizard.setup_banner()) == 1

        doc = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        assert doc["users"]["carol"]["display_name"] == "Carol"
        assert doc["nextcloud"]["dav_prefix"] == "Shared Files"
        assert doc["nextcloud"]["auto_share_bot_dir"] is False
        assert doc["brain"]["kind"] == "claude_code"
        assert "signaling" in doc["talk"]
        secrets_dir = tmp_path / "vm" / "secrets"
        assert (secrets_dir / "istota_nextcloud_app_password").read_text() == "nc-pass"
        assert (secrets_dir / "claude_code_oauth_token").read_text() == "oauth-token"

    def test_noninteractive_setup_has_no_banner(self, tmp_path):
        output = []
        assert setup_wizard.run_setup(_args(tmp_path), out=output.append) == 0
        assert "Setup complete." in output
        assert not any("Your personal AI" in line for line in output)


@pytest.mark.parametrize("encoding", ["utf-8", "ascii"])
def test_setup_banner_is_printable_and_fits_a_terminal(encoding):
    banner = setup_wizard.setup_banner(encoding)
    banner.encode(encoding)
    assert r"|_/__/ \__\___/\__\__,_|" in banner
    assert "Your personal AI operating system." in banner
    assert "Setup" in banner
    assert max(map(len, banner.splitlines())) <= 60
    assert len(banner.strip("\n").splitlines()) <= 10
    assert "\x1b" not in banner
    assert ("█" in banner) == (encoding == "utf-8")
    assert ("▓" in banner and "▒" in banner) == (encoding == "utf-8")


class TestTheStackFiles:
    def test_the_env_names_the_profiles_and_no_credential(self):
        a = _full_answers()
        env = render_stack_env(a)
        assert "COMPOSE_PROFILES=browser,signaling,location,whatsapp-baileys" in env
        for value in container_secret_values(a).values():
            if value:
                assert value not in env

    def test_a_rerun_keeps_the_lines_the_operator_added(self):
        existing = (
            "# mine\nCOMPOSE_PROFILES=old\nBOT_PASSWORD=keep-me\n"
            "BROWSER_MEMORY_LIMIT=4G\nCOMPOSE_PROFILES=dup\n"
        )
        text = render_stack_env(_full_answers(), existing)

        assert text.startswith("# mine\n")
        assert "BOT_PASSWORD=keep-me" in text and "BROWSER_MEMORY_LIMIT=4G" in text
        assert text.count("COMPOSE_PROFILES=") == 1
        assert "COMPOSE_PROFILES=browser,signaling,location,whatsapp-baileys" in text
        assert "ISTOTA_SECRETS_DIR=./secrets" in text

    def test_the_host_env_carries_the_ingress_choices(self):
        text = render_host_env(_full_answers())
        values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))
        assert values == {
            "STORAGE": "nextcloud", "INGRESS": "proxied", "DOMAIN": "bot.example.test",
            "TLS_CERT_SOURCE": "", "UPSTREAM_PROXY": "10.0.0.5",
            "LISTEN_ADDR": "10.0.0.20", "LISTEN_PORT": "8080", "RCLONE_REMOTE": "nextcloud",
        }


class TestTheLocalWorkspace:
    """Local storage is the default, and its workspace is on the state volume."""

    def test_no_nextcloud_is_local_storage_under_data(self, tmp_path, monkeypatch):
        a = _full_answers(nextcloud_url="", oauth_client_id="")
        config = _load(tmp_path, render_container_config(a, inline_credentials=True), monkeypatch)

        assert config.storage_backend == "local"
        assert str(config.workspace_path) == "/data/workspace"
        assert config.workspace_mount_path is None


class TestTheHostFolder:
    """`--storage host-folder`: the local VM's workspace is a folder on the Mac,
    shared in and bound at /mnt/shared. A mount, so the liveness check and the
    backup's guard cover it; not Nextcloud, so the vocabulary is "workspace"."""

    def test_it_writes_the_mount_as_the_workspace_and_no_nextcloud(self, tmp_path, monkeypatch):
        a = _full_answers(nextcloud_url="", oauth_client_id="", host_folder=True)
        text = render_container_config(a, inline_credentials=True)
        config = _load(tmp_path, text, monkeypatch)

        assert str(config.workspace_path) == "/mnt/shared"
        assert str(config.workspace_mount_path) == "/mnt/shared"
        assert config.nextcloud.url == ""
        assert config.storage_is_nextcloud is False
        assert config.storage_backend == "local"
        assert "nextcloud" not in tomllib.loads(text)

    def test_the_host_env_says_host_folder(self):
        a = _full_answers(nextcloud_url="", oauth_client_id="", host_folder=True)
        assert _env(render_host_env(a))["STORAGE"] == "host-folder"

    def test_the_flag_selects_it(self):
        args = SimpleNamespace(yes=True, user="alice", storage="host-folder")
        a = setup_wizard.collect_container_answers(
            args, input_fn=input, out=lambda *_: None, getpass_fn=None,
        )
        assert a.host_folder is True
        assert a.uses_nextcloud is False

    def test_it_is_refused_beside_a_nextcloud(self):
        args = SimpleNamespace(yes=True, user="alice", storage="host-folder",
                               nextcloud_url="https://cloud.example.test")
        with pytest.raises(setup_wizard.SetupError, match="host-folder"):
            setup_wizard.collect_container_answers(
                args, input_fn=input, out=lambda *_: None, getpass_fn=None,
            )

    def test_a_rerun_without_the_flag_keeps_the_folder(self, tmp_path, monkeypatch):
        """A plain `istota-stack setup --force` on the local VM must not move the
        workspace off the user's folder onto the state volume."""
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        assert setup_wizard.run_setup(_args(tmp_path, storage="host-folder"), out=lambda *_: None) == 0
        assert setup_wizard.run_setup(_args(tmp_path, force=True), out=lambda *_: None) == 0

        assert _env((tmp_path / "vm" / "host.env").read_text())["STORAGE"] == "host-folder"
        written = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        assert written["workspace_mount_path"] == "/mnt/shared"

    def test_local_storage_asked_for_explicitly_leaves_the_folder(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        setup_wizard.run_setup(_args(tmp_path, storage="host-folder"), out=lambda *_: None)
        setup_wizard.run_setup(_args(tmp_path, force=True, storage="local"), out=lambda *_: None)

        assert _env((tmp_path / "vm" / "host.env").read_text())["STORAGE"] == "local"


class TestMissedJobsUnderLocalIngress:
    """Local ingress is the local VM, which pauses while the Mac sleeps. A job
    or briefing missed by up to twelve hours runs once on wake, an older one
    is skipped (Stage 1 measured both); a server keeps the dataclass default."""

    def test_local_ingress_catches_up_for_twelve_hours(self, tmp_path, monkeypatch):
        a = _full_answers(ingress="local", hostname="localhost:8080", nextcloud_url="",
                          oauth_client_id="", host_folder=True)
        config = _load(tmp_path, render_container_config(a, inline_credentials=True), monkeypatch)
        assert config.scheduler.cron_max_staleness_minutes == 720

    @pytest.mark.parametrize("ingress", ["direct", "proxied"])
    def test_a_server_keeps_the_default(self, tmp_path, monkeypatch, ingress):
        a = _full_answers(ingress=ingress)
        text = render_container_config(a, inline_credentials=True)
        assert "scheduler" not in tomllib.loads(text)
        default = SchedulerConfig().cron_max_staleness_minutes
        assert _load(tmp_path, text, monkeypatch).scheduler.cron_max_staleness_minutes == default


class TestTheWorkspaceChoice:
    """With Nextcloud, the workspace is the rclone mount by default, or local
    on the state volume when the operator chooses it."""

    @pytest.fixture(autouse=True)
    def _credentials(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", "nc-pass")
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)

    def _run(self, tmp_path, **kw) -> tuple[dict, dict[str, str]]:
        assert setup_wizard.run_setup(_args(tmp_path, **kw), out=lambda *_: None) == 0
        doc = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        host_env = _env((tmp_path / "vm" / "host.env").read_text())
        return doc, host_env

    def test_a_local_workspace_with_nextcloud_loads_as_local_with_talk(self, tmp_path, monkeypatch):
        a = _full_answers(workspace="local", nextcloud_dav_prefix="", nextcloud_auto_share_bot_dir=False)
        config = _load(tmp_path, render_container_config(a, inline_credentials=True), monkeypatch)

        assert config.nextcloud_enabled is True
        assert config.storage_is_nextcloud is False
        assert config.storage_backend == "local"
        assert str(config.workspace_path) == "/data/workspace"
        assert config.workspace_mount_path is None
        assert config.talk.enabled is True
        assert render_host_env(a).count("STORAGE=local") == 1

    def test_a_url_without_the_flag_is_the_mount(self, tmp_path):
        doc, host_env = self._run(tmp_path, nextcloud_url="http://nextcloud")

        assert doc["workspace_path"] == "/mnt/shared"
        assert doc["workspace_mount_path"] == "/mnt/shared"
        assert doc["nextcloud"]["auto_share_bot_dir"] is True
        assert host_env["STORAGE"] == "nextcloud"

    def test_the_local_flag_skips_the_prefix_and_the_share(self, tmp_path):
        doc, host_env = self._run(
            tmp_path, nextcloud_url="http://nextcloud", workspace="local",
            nextcloud_dav_prefix="Shared Files",
        )

        assert doc["workspace_path"] == "/data/workspace"
        assert "workspace_mount_path" not in doc and "nextcloud_mount_path" not in doc
        assert doc["nextcloud"]["url"] == "http://nextcloud"
        assert doc["nextcloud"]["dav_prefix"] == ""
        assert doc["nextcloud"]["auto_share_bot_dir"] is False
        assert doc["talk"]["enabled"] is True
        assert host_env["STORAGE"] == "local"
        assert (tmp_path / "vm" / "secrets" / "istota_nextcloud_app_password").read_text() == "nc-pass"

    def test_answering_local_asks_neither_the_prefix_nor_the_share(self, tmp_path, monkeypatch):
        prompts: list[str] = []
        answers = iter([
            "", "carol", "Carol", "UTC", "", "localhost", "local",
            "y", "http://nextcloud", "", "", "local", "y", "",
            "claude_code", "n", "n", "y", "y", "y", "y", "n", "", "n", "y", "n", "n",
        ])

        def ask(prompt: str) -> str:
            prompts.append(prompt)
            return next(answers)

        monkeypatch.delenv("ISTOTA_BRAIN_NATIVE_API_KEY")
        monkeypatch.setattr("istota.modules.module_available", lambda _name: True)
        args = _args(tmp_path, yes=False, user=None, brain=None, native_model=None)

        assert setup_wizard.run_setup(
            args, input_fn=ask, getpass_fn=lambda _prompt: "", out=lambda *_: None,
        ) == 0

        doc = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        assert doc["workspace_path"] == "/data/workspace"
        assert doc["nextcloud"]["auto_share_bot_dir"] is False
        assert any(p.startswith("Workspace (mount/local)") for p in prompts)
        assert not any("holds the workspace" in p or "over OCS" in p for p in prompts)
        assert _env((tmp_path / "vm" / "host.env").read_text())["STORAGE"] == "local"

    def test_an_unknown_choice_is_refused(self, tmp_path):
        with pytest.raises(setup_wizard.SetupError, match="mount or local"):
            setup_wizard.run_setup(
                _args(tmp_path, nextcloud_url="http://nextcloud", workspace="/srv/files"),
                out=lambda *_: None,
            )
        assert not (tmp_path / "data" / "config" / "config.toml").exists()

    def test_a_mount_without_nextcloud_is_refused(self, tmp_path):
        with pytest.raises(setup_wizard.SetupError, match="needs Nextcloud"):
            setup_wizard.run_setup(_args(tmp_path, workspace="mount"), out=lambda *_: None)

    def test_local_without_nextcloud_is_the_default_local_install(self, tmp_path):
        doc, host_env = self._run(tmp_path, workspace="local")

        assert doc["workspace_path"] == "/data/workspace"
        assert host_env["STORAGE"] == "local"


def _image_default_log_file() -> str:
    dockerfile = (REPO / "docker" / "istota" / "Dockerfile").read_text()
    match = re.search(r"^ENV ISTOTA_DEFAULT_LOG_FILE=(\S+)$", dockerfile, re.M)
    assert match, "the image declares no ISTOTA_DEFAULT_LOG_FILE"
    return match.group(1)


class TestTheAppLog:
    """ISSUE-703: the image's default app log is where the web container reads it."""

    def test_a_setup_config_loads_with_the_image_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_DEFAULT_LOG_FILE", _image_default_log_file())
        config = _load(tmp_path, render_container_config(_full_answers(), inline_credentials=True), monkeypatch)

        assert config.logging.output == "both"
        assert config.logging.file == _image_default_log_file()

    def test_the_file_is_on_the_volume_daemon_and_web_both_mount(self):
        log = Path(_image_default_log_file())
        services = yaml.safe_load(COMPOSE.read_text())["services"]

        for name in ("daemon", "web"):
            mounts = [v for v in services[name]["volumes"] if isinstance(v, str)]
            assert any(m.endswith(f":{setup_wizard.CONTAINER_DATA_DIR}") for m in mounts), name
        assert log.is_relative_to(setup_wizard.CONTAINER_DATA_DIR)

    def test_the_file_is_outside_every_directory_a_task_or_a_sweep_reaches(self):
        log = Path(_image_default_log_file())
        for root in (
            setup_wizard.CONTAINER_TEMP_DIR,
            setup_wizard.CONTAINER_LOCAL_WORKSPACE,
            setup_wizard.CONTAINER_REPOS_DIR,
            # The session transcripts' root, which their sweep prunes.
            str(Path(setup_wizard.CONTAINER_DB_PATH).parent),
        ):
            assert not log.is_relative_to(root), root


def _env(text: str) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in text.splitlines()
        if "=" in line and not line.startswith("#")
    )


class TestWhatNginxPublishes:
    """The two compose port slots nginx is given, per ingress mode."""

    def test_direct_publishes_both_ports_on_every_address(self):
        a = _full_answers(ingress="direct", tls_cert_source="acme")
        values = _env(render_stack_env(a))

        assert values["NGINX_PUBLISH"] == "80:80"
        assert values["NGINX_PUBLISH_TLS"] == "443:443"
        assert _env(render_host_env(a))["TLS_CERT_SOURCE"] == "acme"

    def test_proxied_publishes_the_plain_slot_on_the_private_address(self):
        values = _env(render_stack_env(_full_answers()))

        assert values["NGINX_PUBLISH"] == "10.0.0.20:8080:80"
        assert values["NGINX_PUBLISH_TLS"] == "127.0.0.1::443"

    def test_proxied_with_files_publishes_the_tls_slot_instead(self):
        a = _full_answers(tls_cert_source="files")
        values = _env(render_stack_env(a))

        assert values["NGINX_PUBLISH"] == "127.0.0.1::80"
        assert values["NGINX_PUBLISH_TLS"] == "10.0.0.20:8080:443"
        assert _env(render_host_env(a))["TLS_CERT_SOURCE"] == "files"

    def test_proxied_with_a_self_signed_certificate_publishes_the_tls_slot(self):
        a = _full_answers(tls_cert_source="self-signed")
        values = _env(render_stack_env(a))

        assert values["NGINX_PUBLISH"] == "127.0.0.1::80"
        assert values["NGINX_PUBLISH_TLS"] == "10.0.0.20:8080:443"
        assert _env(render_host_env(a))["TLS_CERT_SOURCE"] == "self-signed"

    def test_a_self_signed_certificate_is_only_for_proxied(self):
        """A public client cannot pin a certificate it was never given."""
        a = _full_answers(ingress="direct", tls_cert_source="self-signed")
        assert _env(render_host_env(a))["TLS_CERT_SOURCE"] != "self-signed"
        args = SimpleNamespace(
            yes=True, user="alice", hostname="bot.example.test", ingress="direct",
            tls_cert_source="self-signed",
        )
        with pytest.raises(setup_wizard.SetupError, match="reverse proxy"):
            setup_wizard.collect_container_answers(
                args, input_fn=input, out=lambda *_: None, getpass_fn=None,
            )

    def test_proxied_takes_self_signed_from_the_flag(self):
        args = SimpleNamespace(
            yes=True, user="alice", hostname="bot.example.test", ingress="proxied",
            upstream_proxy="10.0.0.5", listen_addr="10.0.0.20", listen_port=8080,
            tls_cert_source="self-signed",
        )
        a = setup_wizard.collect_container_answers(
            args, input_fn=input, out=lambda *_: None, getpass_fn=None,
        )
        assert setup_wizard.tls_cert_source(a) == "self-signed"

    def test_local_publishes_loopback_at_the_hostnames_port(self):
        a = _full_answers(ingress="local", hostname="localhost:8282")
        values = _env(render_stack_env(a))

        assert values["NGINX_PUBLISH"] == "127.0.0.1:8282:80"
        assert values["NGINX_PUBLISH_TLS"] == "127.0.0.1::443"
        assert _env(render_host_env(a))["TLS_CERT_SOURCE"] == ""

    @pytest.mark.parametrize("ingress, hostname, domain", [
        ("proxied", "bot.example.test:8443", "bot.example.test"),
        ("direct", "bot.example.test:8443", "bot.example.test"),
        ("proxied", "bot.example.test", "bot.example.test"),
        ("local", "localhost:8282", "localhost:8282"),
    ])
    def test_domain_is_a_bare_name_behind_tls(self, ingress, hostname, domain):
        a = _full_answers(ingress=ingress, hostname=hostname, upstream_proxy="10.0.0.5", listen_addr="10.0.0.20")

        assert _env(render_stack_env(a))["DOMAIN"] == domain
        assert _env(render_host_env(a))["DOMAIN"] == domain
        assert tomllib.loads(render_container_config(a, inline_credentials=False))["site"]["hostname"] == hostname

    @pytest.mark.parametrize("hostname, domain, refused", [
        ("bot.example.test", "bot.example.test", False),
        ("bot.example.test:8443", "bot.example.test", False),
        ("other.example.test:8443", "bot.example.test", True),
        ("other.example.test", "bot.example.test", True),
    ])
    def test_the_preflight_compares_the_hostnames_name_with_domain(self, tmp_path, hostname, domain, refused):
        entrypoint = (REPO / "docker" / "istota" / "entrypoint.sh").read_text()
        preflight = entrypoint.split("""python3 - "$CONFIG_FILE" <<'PY' || exit 78\n""", 1)[1].split("\nPY\n", 1)[0]
        config = tmp_path / "config.toml"
        config.write_text(f'[site]\nhostname = "{hostname}"\n')

        result = subprocess.run(
            [sys.executable, "-", str(config)], input=preflight, text=True, capture_output=True, timeout=60,
            env={**os.environ, "INGRESS": "proxied", "DOMAIN": domain, "PYTHONPATH": str(REPO / "src")},
        )

        assert result.returncode == (1 if refused else 0), result.stderr
        assert ("the stack's DOMAIN" in result.stderr) is refused

    def test_proxied_refuses_acme(self):
        args = SimpleNamespace(
            yes=True, user="alice", hostname="bot.example.test", ingress="proxied",
            upstream_proxy="10.0.0.5", listen_addr="10.0.0.20", listen_port=8080,
            tls_cert_source="acme",
        )

        with pytest.raises(setup_wizard.SetupError, match="never ACME"):
            setup_wizard.collect_container_answers(
                args, input_fn=input, out=lambda *_: None, getpass_fn=None,
            )


# ---------------------------------------------------------------------------
# One validator and one writer for both front ends
# ---------------------------------------------------------------------------

#: Every credential's environment name, cleared so the terminal path reads only
#: what a case sets and a developer's shell cannot leak into a comparison.
_CREDENTIAL_ENV = tuple(name.upper() for name in SECRET_NAMES)


@pytest.fixture
def _no_credentials_in_env(monkeypatch):
    for name in _CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("istota.modules.module_available", lambda _name: True)


_WEB_BASE = {
    "user_id": "alice",
    "brain_kind": "native",
    "native_model": "model-x",
    "native_api_key": "native-key",
}

#: (id, terminal flag overrides, web payload overrides, field, message match).
#: Each refusal `collect_container_answers` raised before the validator existed.
_REFUSALS = [
    ("no-user", {"user": None}, {"user_id": ""}, "user_id", "user id is required"),
    ("unknown-ingress", {"ingress": "sideways"}, {"ingress": "sideways"}, "ingress", "Unknown ingress"),
    (
        "proxied-without-upstream",
        {"hostname": "bot.example.test", "ingress": "proxied"},
        {"hostname": "bot.example.test", "ingress": "proxied"},
        "upstream_proxy", "upstream proxy",
    ),
    (
        "proxied-wildcard-listener",
        {"hostname": "bot.example.test", "ingress": "proxied", "upstream_proxy": "10.0.0.5",
         "listen_addr": "0.0.0.0"},
        {"hostname": "bot.example.test", "ingress": "proxied", "upstream_proxy": "10.0.0.5",
         "listen_addr": "0.0.0.0"},
        "listen_addr", "never 0.0.0.0",
    ),
    (
        "proxied-port-out-of-range",
        {"hostname": "bot.example.test", "ingress": "proxied", "upstream_proxy": "10.0.0.5",
         "listen_addr": "10.0.0.20", "listen_port": 70000},
        {"hostname": "bot.example.test", "ingress": "proxied", "upstream_proxy": "10.0.0.5",
         "listen_addr": "10.0.0.20", "listen_port": 70000},
        "listen_port", "between 1 and 65535",
    ),
    (
        "proxied-acme",
        {"hostname": "bot.example.test", "ingress": "proxied", "upstream_proxy": "10.0.0.5",
         "listen_addr": "10.0.0.20", "tls_cert_source": "acme"},
        {"hostname": "bot.example.test", "ingress": "proxied", "upstream_proxy": "10.0.0.5",
         "listen_addr": "10.0.0.20", "tls_cert_source": "acme"},
        "tls_cert_source", "never ACME",
    ),
    (
        "direct-self-signed",
        {"hostname": "bot.example.test", "ingress": "direct", "tls_cert_source": "self-signed"},
        {"hostname": "bot.example.test", "ingress": "direct", "tls_cert_source": "self-signed"},
        "tls_cert_source", "reverse proxy",
    ),
    ("native-with-a-blank-model", {"native_model": " "}, {"native_model": ""}, "native_model", "needs a model"),
    ("native-without-key", {}, {"native_api_key": ""}, "native_api_key", "needs a model"),
    (
        "authserv-id-with-a-version",
        {"email": True, "imap_host": "imap.example.test", "imap_user": "zed@example.test",
         "authserv_id": "mx.example.com 1"},
        {"email_enabled": True, "imap_host": "imap.example.test", "imap_user": "zed@example.test",
         "authserv_id": "mx.example.com 1"},
        "authserv_id", "single name",
    ),
]


class TestOneValidatorForBothFrontEnds:
    """Every refusal the terminal makes is a field error the web setup shows,
    with the same words, so neither front end can grow a rule the other lacks."""

    @pytest.mark.parametrize(
        "flags,payload,field_name,match",
        [case[1:] for case in _REFUSALS], ids=[case[0] for case in _REFUSALS],
    )
    def test_each_refusal_is_the_same_on_both_paths(
        self, tmp_path, monkeypatch, _no_credentials_in_env, flags, payload, field_name, match,
    ):
        if "native_api_key" not in payload:
            monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        with pytest.raises(setup_wizard.SetupError, match=match) as raised:
            setup_wizard.collect_container_answers(
                _args(tmp_path, **flags), input_fn=input, out=lambda *_: None, getpass_fn=None,
            )

        errors = setup_wizard.validate_container_answers(
            setup_wizard.answers_from_payload({**_WEB_BASE, **payload}),
        )

        assert errors[0] == setup_wizard.FieldError(field_name, str(raised.value))

    @pytest.mark.parametrize(
        "profiles,match",
        [(("nope",), "Unknown profile"), (("signaling",), "needs Nextcloud Talk")],
    )
    def test_a_profile_refusal_is_a_field_error_too(
        self, tmp_path, monkeypatch, _no_credentials_in_env, profiles, match,
    ):
        """The web setup offers only the browser, so these two are driven
        through the validator directly rather than through a payload."""
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        with pytest.raises(setup_wizard.SetupError, match=match) as raised:
            setup_wizard.collect_container_answers(
                _args(tmp_path, profile=list(profiles)),
                input_fn=input, out=lambda *_: None, getpass_fn=None,
            )

        errors = setup_wizard.validate_container_answers(
            ContainerAnswers(user_id="alice", profiles=profiles),
        )

        assert errors == [setup_wizard.FieldError("profiles", str(raised.value))]

    def test_the_web_path_gets_every_error_not_only_the_first(self, _no_credentials_in_env):
        a = setup_wizard.answers_from_payload({
            "ingress": "proxied", "hostname": "bot.example.test",
            "brain_kind": "native", "timezone": "Mars/Olympus",
        })

        fields = [e.field for e in setup_wizard.validate_container_answers(a)]

        assert fields == [
            "user_id", "timezone", "upstream_proxy", "listen_addr",
            "native_api_key",
        ]

    def test_an_invalid_timezone_still_falls_back_on_the_terminal(
        self, tmp_path, monkeypatch, _no_credentials_in_env,
    ):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        said: list[str] = []
        a = setup_wizard.collect_container_answers(
            _args(tmp_path, timezone="Mars/Olympus"), input_fn=input,
            out=said.append, getpass_fn=None,
        )
        assert a.timezone == "UTC"
        assert any("not a valid IANA timezone" in line for line in said)

    def test_accepting_the_default_timezone_leaves_it_unchosen(
        self, tmp_path, monkeypatch, _no_credentials_in_env,
    ):
        """#978: Enter at the timezone question is not choosing UTC. The config
        names no zone, so the profile it seeds stores '' and the user's tasks
        get no `ISTOTA_USER_TZ` until they pick one."""
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        said: list[str] = []
        a = setup_wizard.collect_container_answers(
            _args(tmp_path), input_fn=input, out=said.append, getpass_fn=None,
        )
        assert a.timezone == ""
        assert not any("not a valid IANA timezone" in line for line in said)
        assert setup_wizard.validate_container_answers(a) == []
        document = tomllib.loads(render_container_config(a, inline_credentials=True))
        assert "timezone" not in document["users"]["alice"]
        path = tmp_path / "config.toml"
        path.write_text(render_container_config(a, inline_credentials=True))
        assert load_config(path).users["alice"].timezone == ""

    def test_a_calendar_without_its_password_is_dropped_on_the_terminal_and_refused_on_the_web(
        self, tmp_path, monkeypatch, _no_credentials_in_env,
    ):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        a = setup_wizard.collect_container_answers(
            _args(tmp_path, caldav_url="https://dav.example.test", caldav_username="alice"),
            input_fn=input, out=lambda *_: None, getpass_fn=None,
        )
        assert a.caldav_url == ""

        web = setup_wizard.answers_from_payload({
            **_WEB_BASE, "caldav_url": "https://dav.example.test", "caldav_username": "alice",
        })
        assert [e.field for e in setup_wizard.validate_container_answers(web)] == ["caldav_password"]


class TestThePayload:
    def test_an_unknown_key_is_refused_not_ignored(self):
        with pytest.raises(setup_wizard.PayloadError) as raised:
            setup_wizard.answers_from_payload({**_WEB_BASE, "developer_enabled": True})
        assert "developer_enabled" in str(raised.value)

    def test_a_wrong_type_is_a_field_error(self):
        with pytest.raises(setup_wizard.PayloadError) as raised:
            setup_wizard.answers_from_payload({**_WEB_BASE, "email_enabled": "yes", "listen_port": True})
        assert [e.field for e in raised.value.errors] == ["email_enabled", "listen_port"]

    def test_only_the_browser_profile_is_offered(self):
        with pytest.raises(setup_wizard.PayloadError) as raised:
            setup_wizard.answers_from_payload({**_WEB_BASE, "profiles": ["signaling"]})
        assert raised.value.errors[0].field == "profiles"

    def test_every_allowed_key_but_the_storage_choice_is_an_answers_field(self):
        attributes = set(ContainerAnswers.__dataclass_fields__)
        assert set(setup_wizard.WEB_SETUP_FIELDS) - attributes == {"storage"}

    def test_the_storage_choice_decides_not_the_presence_of_a_url(self, _no_credentials_in_env):
        """Switching back to local keeps the Nextcloud fields in the draft;
        they must not be written."""
        nextcloud = {
            "nextcloud_url": "https://cloud.example.test",
            "nextcloud_username": "zed-bot",
            "nextcloud_app_password": "nc-pass",
        }
        local = setup_wizard.answers_from_payload({**_WEB_BASE, **nextcloud, "storage": "local"})
        chosen = setup_wizard.answers_from_payload({**_WEB_BASE, **nextcloud, "storage": "nextcloud"})

        assert local.uses_nextcloud is False
        assert container_secret_values(local)["istota_nextcloud_app_password"] == ""
        assert chosen.uses_nextcloud is True

    def test_nextcloud_chosen_without_an_address_is_a_field_error(self):
        with pytest.raises(setup_wizard.PayloadError) as raised:
            setup_wizard.answers_from_payload({**_WEB_BASE, "storage": "nextcloud"})
        assert raised.value.errors[0].field == "nextcloud_url"

    def test_nextcloud_keeps_the_workspace_on_the_mount_unless_told(self, _no_credentials_in_env):
        nextcloud = {**_WEB_BASE, "storage": "nextcloud", "nextcloud_url": "https://cloud.example.test"}
        mount = setup_wizard.answers_from_payload(nextcloud)
        local = setup_wizard.answers_from_payload({**nextcloud, "workspace": "local"})

        assert mount.workspace_is_mount is True
        assert mount.nextcloud_auto_share_bot_dir is True
        assert local.uses_nextcloud is True
        assert local.workspace_is_mount is False
        assert local.nextcloud_auto_share_bot_dir is False

    def test_an_unknown_workspace_is_a_field_error(self):
        with pytest.raises(setup_wizard.PayloadError) as raised:
            setup_wizard.answers_from_payload({
                **_WEB_BASE, "storage": "nextcloud",
                "nextcloud_url": "https://cloud.example.test", "workspace": "attic",
            })
        assert [e.field for e in raised.value.errors] == ["workspace"]

    def test_a_null_is_an_unanswered_question(self, _no_credentials_in_env):
        a = setup_wizard.answers_from_payload({**_WEB_BASE, "bot_name": None, "timezone": None})
        assert (a.bot_name, a.timezone) == ("Istota", "")


#: (id, terminal flags, terminal environment, web payload): the same answers
#: given to each front end.
_SHAPES = [
    (
        "local-api-key",
        {"bot_name": "Zed", "display_name": "Alice Example", "timezone": "Europe/Berlin",
         "user_email": "alice@example.test", "hostname": "localhost:8080",
         "native_model": "claude-sonnet-4-6", "profile": ["browser"]},
        {"ISTOTA_BRAIN_NATIVE_API_KEY": "native-key"},
        {"bot_name": "Zed", "user_id": "alice", "display_name": "Alice Example",
         "timezone": "Europe/Berlin", "user_email": "alice@example.test",
         "hostname": "localhost:8080", "ingress": "local", "brain_kind": "native",
         "native_base_url": setup_wizard.DEFAULT_ANTHROPIC_BASE_URL,
         "native_model": "claude-sonnet-4-6", "native_api_key": "native-key",
         "profiles": ["browser"]},
    ),
    (
        "direct-nextcloud-email",
        {"hostname": "bot.example.test", "ingress": "direct",
         "nextcloud_url": "https://cloud.example.test/", "nextcloud_user": "zed-bot",
         "email": True, "imap_host": "imap.example.test", "imap_user": "zed@example.test"},
        {"ISTOTA_BRAIN_NATIVE_API_KEY": "native-key",
         "ISTOTA_NEXTCLOUD_APP_PASSWORD": "nc-pass", "ISTOTA_EMAIL_IMAP_PASSWORD": "imap-pass"},
        {**_WEB_BASE, "hostname": "bot.example.test", "ingress": "direct",
         "tls_cert_source": "acme", "storage": "nextcloud",
         "nextcloud_url": "https://cloud.example.test/", "nextcloud_username": "zed-bot",
         "nextcloud_app_password": "nc-pass", "talk_enabled": True,
         "email_enabled": True, "imap_host": "imap.example.test",
         "imap_user": "zed@example.test", "imap_password": "imap-pass"},
    ),
    (
        "nextcloud-local-workspace",
        {"nextcloud_url": "https://cloud.example.test/", "nextcloud_user": "zed-bot",
         "workspace": "local"},
        {"ISTOTA_BRAIN_NATIVE_API_KEY": "native-key", "ISTOTA_NEXTCLOUD_APP_PASSWORD": "nc-pass"},
        {**_WEB_BASE, "storage": "nextcloud", "workspace": "local",
         "nextcloud_url": "https://cloud.example.test/", "nextcloud_username": "zed-bot",
         "nextcloud_app_password": "nc-pass", "talk_enabled": True},
    ),
    (
        "proxied-subscription",
        {"hostname": "bot.example.test", "ingress": "proxied", "upstream_proxy": "10.0.0.5",
         "listen_addr": "10.0.0.20", "listen_port": 8443, "tls_cert_source": "self-signed",
         "brain": "claude_code", "native_model": None},
        {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-token"},
        {"user_id": "alice", "hostname": "bot.example.test", "ingress": "proxied",
         "upstream_proxy": "10.0.0.5", "listen_addr": "10.0.0.20", "listen_port": 8443,
         "tls_cert_source": "self-signed", "brain_kind": "claude_code",
         "claude_code_oauth_token": "oauth-token"},
    ),
    (
        "every-module-off-with-a-calendar",
        {"no_money": True, "no_health": True, "no_feeds": True, "no_briefings": True,
         "caldav_url": "https://dav.example.test", "caldav_username": "alice"},
        {"ISTOTA_BRAIN_NATIVE_API_KEY": "native-key", "ISTOTA_CALDAV_PASSWORD": "dav-pass"},
        {**_WEB_BASE, "money_enabled": False, "health_enabled": False,
         "feeds_enabled": False, "briefings_enabled": False,
         "caldav_url": "https://dav.example.test", "caldav_username": "alice",
         "caldav_password": "dav-pass"},
    ),
]


class TestTheNextcloudMount:
    """A Nextcloud setup stages the VM's rclone.conf and names its remote in
    host.env, so the mount provision.sh installs can start without a hand step."""

    @pytest.fixture(autouse=True)
    def _credentials(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", "nc-app-pass")
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)

    @staticmethod
    def _nextcloud(tmp_path: Path, **kw):
        return _args(
            tmp_path, nextcloud_url="https://cloud.example.test/", nextcloud_user="zed-bot", **kw,
        )

    @staticmethod
    def _host_env(vm: Path) -> dict[str, str]:
        text = (vm / "host.env").read_text()
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))

    def test_a_nextcloud_setup_stages_the_remote_and_names_it(self, tmp_path):
        assert setup_wizard.run_setup(self._nextcloud(tmp_path), out=lambda *_: None) == 0

        vm = tmp_path / "vm"
        conf = vm / "rclone.conf"
        assert _mode(conf) == 0o600
        lines = conf.read_text().splitlines()
        assert lines[:5] == [
            "[nextcloud]",
            "type = webdav",
            "url = https://cloud.example.test/remote.php/dav/files/zed-bot/",
            "vendor = nextcloud",
            "user = zed-bot",
        ]
        obscured = lines[5].removeprefix("pass = ")
        assert obscured != "nc-app-pass"
        assert rclone_conf.reveal(obscured) == "nc-app-pass"
        host_env = self._host_env(vm)
        assert host_env["STORAGE"] == "nextcloud"
        assert host_env["RCLONE_REMOTE"] == "nextcloud"

    def test_the_mount_is_rooted_at_the_dav_prefix(self, tmp_path):
        """The daemon's DAV calls add `dav_prefix`, so the mount has to serve the
        same folder: rooted at the account, a file written through it is at
        `/Users/...` while every DAV read asks `/<prefix>/Users/...`."""
        args = self._nextcloud(tmp_path, nextcloud_dav_prefix="Shared Files")
        assert setup_wizard.run_setup(args, out=lambda *_: None) == 0

        lines = (tmp_path / "vm" / "rclone.conf").read_text().splitlines()
        assert lines[0] == "[nextcloud-root]"
        assert lines[-3:] == ["[nextcloud]", "type = alias", "remote = nextcloud-root:Shared Files"]
        assert self._host_env(tmp_path / "vm")["RCLONE_REMOTE"] == "nextcloud"

    def test_a_rerun_without_the_password_obscures_the_kept_one(self, tmp_path, monkeypatch):
        setup_wizard.run_setup(self._nextcloud(tmp_path), out=lambda *_: None)
        monkeypatch.delenv("ISTOTA_NEXTCLOUD_APP_PASSWORD")

        setup_wizard.run_setup(self._nextcloud(tmp_path, force=True), out=lambda *_: None)

        last = (tmp_path / "vm" / "rclone.conf").read_text().splitlines()[-1]
        assert rclone_conf.reveal(last.removeprefix("pass = ")) == "nc-app-pass"

    def test_a_rerun_with_the_same_answers_keeps_the_file_byte_for_byte(self, tmp_path):
        """`provision.sh --digest` hashes rclone.conf, so a re-run that
        re-obscured the password reprovisioned the VM every time (#720)."""
        conf = tmp_path / "vm" / "rclone.conf"
        setup_wizard.run_setup(self._nextcloud(tmp_path), out=lambda *_: None)
        first = conf.read_bytes()

        setup_wizard.run_setup(self._nextcloud(tmp_path, force=True), out=lambda *_: None)

        assert conf.read_bytes() == first
        assert _mode(conf) == 0o600

    @pytest.mark.parametrize("change", ["password", "url", "username"])
    def test_a_rerun_with_a_changed_answer_rewrites_it(self, tmp_path, monkeypatch, change):
        conf = tmp_path / "vm" / "rclone.conf"
        setup_wizard.run_setup(self._nextcloud(tmp_path), out=lambda *_: None)
        first = conf.read_text()
        answers = {"nextcloud_url": "https://cloud.example.test/", "nextcloud_user": "zed-bot"}
        if change == "password":
            monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", "nc-new-pass")
        elif change == "url":
            answers["nextcloud_url"] = "https://other.example.test/"
        else:
            answers["nextcloud_user"] = "other-bot"

        setup_wizard.run_setup(_args(tmp_path, force=True, **answers), out=lambda *_: None)

        text = conf.read_text()
        assert text != first
        password = rclone_conf.reveal(text.splitlines()[-1].removeprefix("pass = "))
        assert password == ("nc-new-pass" if change == "password" else "nc-app-pass")

    def test_local_storage_stages_no_remote(self, tmp_path):
        assert setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None) == 0

        assert not (tmp_path / "vm" / "rclone.conf").exists()
        assert self._host_env(tmp_path / "vm")["RCLONE_REMOTE"] == ""

    def test_nextcloud_with_a_local_workspace_stages_no_remote(self, tmp_path):
        assert setup_wizard.run_setup(self._nextcloud(tmp_path, workspace="local"), out=lambda *_: None) == 0

        assert not (tmp_path / "vm" / "rclone.conf").exists()
        host_env = self._host_env(tmp_path / "vm")
        assert host_env["STORAGE"] == "local"
        assert host_env["RCLONE_REMOTE"] == ""


def _written(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*")) if path.is_file()
    }


class TestOneWriterForBothFrontEnds:
    @pytest.mark.parametrize(
        "flags,env,payload", [case[1:] for case in _SHAPES], ids=[case[0] for case in _SHAPES],
    )
    def test_the_same_answers_write_the_same_bytes(
        self, tmp_path, monkeypatch, _no_credentials_in_env, flags, env, payload,
    ):
        # The session key, the master key and rclone.conf's IV are the generated
        # values, and managed.json's stamp the clock's.
        monkeypatch.setattr(setup_wizard.secrets, "token_hex", lambda n: "k" * (2 * n))
        monkeypatch.setattr(setup_wizard, "new_vnc_password", lambda: "v" * 8)
        monkeypatch.setattr(rclone_conf, "_new_iv", lambda: b"i" * 16)
        monkeypatch.setattr(apply, "_utc_now", lambda: datetime(2026, 10, 12, tzinfo=timezone.utc))
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        terminal = setup_wizard.collect_container_answers(
            _args(tmp_path, **flags), input_fn=input, out=lambda *_: None, getpass_fn=None,
        )
        web = setup_wizard.answers_from_payload(payload)
        assert setup_wizard.validate_container_answers(terminal) == []
        assert setup_wizard.validate_container_answers(web) == []

        for name, answers in (("terminal", terminal), ("web", web)):
            setup_wizard.write_container_setup(
                answers, data_dir=tmp_path / name / "data", vm_dir=tmp_path / name / "vm",
                out=lambda *_: None,
            )

        terminal_files = _written(tmp_path / "terminal")
        assert {
            "data/config/config.toml", "data/config/admins", "data/config/managed.json",
            "data/.secret_key", "vm/.env", "vm/host.env",
        } | {f"vm/secrets/{name}" for name in SECRET_NAMES} | (
            {"vm/rclone.conf"} if terminal.workspace_is_mount else set()
        ) == set(terminal_files)
        assert _written(tmp_path / "web") == terminal_files

    def test_the_run_writes_through_the_shared_writer(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        monkeypatch.setattr(
            setup_wizard, "write_container_setup",
            lambda a, **kw: calls.append((a.user_id, kw["data_dir"], kw["vm_dir"])),
        )

        assert setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None) == 0

        assert calls == [("alice", tmp_path / "data", tmp_path / "vm")]


class TestARerunStartsFromTheStack:
    """#749: a `setup --force` re-run starts from what the stack's files say,
    not from first-run defaults."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")

    def test_a_yes_rerun_keeps_the_hostname_and_its_port(self, tmp_path, monkeypatch):
        assert setup_wizard.run_setup(
            _args(tmp_path, hostname="localhost:8181", storage="host-folder"), out=lambda *_: None,
        ) == 0
        monkeypatch.delenv("ISTOTA_BRAIN_NATIVE_API_KEY")

        assert setup_wizard.run_setup(
            _args(tmp_path, force=True, user=None, brain=None, native_model=None),
            out=lambda *_: None,
        ) == 0

        env = _env((tmp_path / "vm" / ".env").read_text())
        assert env["NGINX_PUBLISH"] == "127.0.0.1:8181:80"
        assert env["DOMAIN"] == "localhost:8181"
        written = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        assert written["site"]["hostname"] == "localhost:8181"

    def test_a_first_run_without_storage_keeps_a_host_folder_vm(self, tmp_path):
        """With no config there is no prior; host.env's STORAGE is the fallback."""
        vm = tmp_path / "vm"
        vm.mkdir()
        (vm / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\n")

        assert setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None) == 0

        assert _env((vm / "host.env").read_text())["STORAGE"] == "host-folder"

    def test_a_brain_setup_cannot_write_is_refused_by_name(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        config = tmp_path / "data" / "config" / "config.toml"
        config.write_text(config.read_text().replace('kind = "native"', 'kind = "tmux_claude"'))
        before = config.read_bytes()

        with pytest.raises(setup_wizard.SetupError, match=r"brain\.kind = 'tmux_claude'.*Configuration page"):
            setup_wizard.run_setup(_args(tmp_path, force=True, brain=None), out=lambda *_: None)

        assert config.read_bytes() == before

    def test_a_profile_setup_does_not_know_is_refused_by_name(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        env = tmp_path / "vm" / ".env"
        env.write_text(env.read_text().replace("COMPOSE_PROFILES=", "COMPOSE_PROFILES=browser,extra-sidecar"))

        with pytest.raises(setup_wizard.SetupError, match="extra-sidecar"):
            setup_wizard.run_setup(_args(tmp_path, force=True), out=lambda *_: None)

    def test_a_config_that_does_not_parse_falls_back_to_first_run_defaults(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path, hostname="localhost:8181"), out=lambda *_: None)
        config = tmp_path / "data" / "config" / "config.toml"
        config.write_text("this is [not toml\n")
        said: list[str] = []

        assert setup_wizard.run_setup(_args(tmp_path, force=True), out=said.append) == 0

        assert any("does not parse" in line and "first-run defaults" in line for line in said)
        assert tomllib.loads(config.read_text())["site"]["hostname"] == "localhost"

    def test_two_admins_with_user_blocks_are_not_guessed_between(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        config_dir = tmp_path / "data" / "config"
        (config_dir / "admins").write_text("alice\nbob\n")
        config = config_dir / "config.toml"
        config.write_text(config.read_text() + '\n[users.bob]\ndisplay_name = "Bob"\n')

        assert setup_wizard.prior_answers(tmp_path / "data", tmp_path / "vm").user_id == ""
        assert setup_wizard.prior_user_ids(tomllib.loads(config.read_text()), config_dir / "admins") == [
            "alice", "bob",
        ]
        with pytest.raises(setup_wizard.SetupError, match="user id is required"):
            setup_wizard.run_setup(_args(tmp_path, force=True, user=None), out=lambda *_: None)

    def test_a_rerun_backs_the_config_up_and_keeps_the_newest_ten(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        config = tmp_path / "data" / "config" / "config.toml"
        first = config.read_bytes()
        for day in range(1, 12):
            stale = config.with_name(f"config.toml.bak.202601{day:02d}T000000.000000Z")
            stale.write_text("old\n")

        assert setup_wizard.run_setup(_args(tmp_path, force=True), out=lambda *_: None) == 0

        backups = sorted(config.parent.glob("config.toml.bak.*"))
        assert len(backups) == 10
        assert backups[-1].read_bytes() == first
        assert _mode(backups[-1]) == 0o600
        assert not config.with_name("config.toml.bak.20260101T000000.000000Z").exists()

    def test_a_rerun_leaves_a_backups_credentials_alone(self, tmp_path, monkeypatch):
        """Setup reads its answers from the variables the scrub would read, so a
        set variable says nothing about a secret file (ISSUE-769)."""
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        config = tmp_path / "data" / "config" / "config.toml"
        older = config.with_name("config.toml.bak.20260101T000000.000000Z")
        older.write_text('[nextcloud]\napp_password = "old"\n')
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", "new")

        assert setup_wizard.run_setup(_args(tmp_path, force=True), out=lambda *_: None) == 0

        assert older.read_text() == '[nextcloud]\napp_password = "old"\n'

    def test_a_first_run_writes_no_backup(self, tmp_path):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        assert not list((tmp_path / "data" / "config").glob("config.toml.bak.*"))


def _forwarding_vm(tmp_path: Path, port: str = "8181") -> Path:
    """A local VM's staged vm-dir: host.env as the Mac's `create` writes it."""
    vm = tmp_path / "vm"
    vm.mkdir(exist_ok=True)
    (vm / "host.env").write_text(
        f"STORAGE=host-folder\nINGRESS=local\nHOST_LOOPBACK_BLOCK=1\nLOCAL_FORWARD_PORT={port}\n"
    )
    return vm


class TestTheForwardedPort:
    """The local VM's nginx publishes on the port Lima forwards, which only
    the Mac knows and writes into host.env as LOCAL_FORWARD_PORT."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")

    @pytest.mark.parametrize("value, port", [
        ("8181", 8181), ("80", 80), ("", 0), ("eighty", 0), ("0", 0), ("08181", 0), ("70000", 0), ("-1", 0),
    ])
    def test_forwarded_port_reads_host_env(self, tmp_path, value, port):
        assert setup_wizard.forwarded_port(_forwarding_vm(tmp_path, value)) == port

    def test_no_host_env_or_no_vm_dir_is_no_forward(self, tmp_path):
        assert setup_wizard.forwarded_port(None) == 0
        assert setup_wizard.forwarded_port(tmp_path) == 0

    def test_the_749_rerun_keeps_publishing_on_the_forward(self, tmp_path, monkeypatch):
        """#749 as reported: a VM made with `--port 8181`, set up, then
        `setup --force --yes`. nginx must stay on 8181, which Lima forwards."""
        vm = _forwarding_vm(tmp_path)
        assert setup_wizard.run_setup(_args(tmp_path, hostname="localhost:8181"), out=lambda *_: None) == 0
        monkeypatch.delenv("ISTOTA_BRAIN_NATIVE_API_KEY")

        assert setup_wizard.run_setup(
            _args(tmp_path, force=True, user=None, brain=None, native_model=None),
            out=lambda *_: None,
        ) == 0

        env = _env((vm / ".env").read_text())
        assert env["NGINX_PUBLISH"] == "127.0.0.1:8181:80"
        assert env["DOMAIN"] == "localhost:8181"
        host = _env((vm / "host.env").read_text())
        assert host["LOCAL_FORWARD_PORT"] == "8181"
        assert host["STORAGE"] == "host-folder"

    def test_a_first_run_defaults_the_hostname_to_the_forward(self, tmp_path):
        vm = _forwarding_vm(tmp_path)
        assert setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None) == 0
        env = _env((vm / ".env").read_text())
        assert env["DOMAIN"] == "localhost:8181"
        assert env["NGINX_PUBLISH"] == "127.0.0.1:8181:80"

    def test_the_interactive_default_is_the_forward(self, tmp_path):
        _forwarding_vm(tmp_path)
        prompts: list[str] = []

        def answer(prompt: str) -> str:
            prompts.append(prompt)
            return ""

        setup_wizard.collect_container_answers(
            _args(tmp_path, yes=False), input_fn=answer, out=lambda *_: None,
            getpass_fn=lambda _p: "", forwarded_port=8181,
        )
        assert any(p.startswith("Public hostname") and "[localhost:8181]" in p for p in prompts), prompts

    @pytest.mark.parametrize("hostname", ["localhost:8080", "localhost", "127.0.0.1:9000"])
    def test_a_local_hostname_on_another_port_is_refused(self, tmp_path, hostname):
        _forwarding_vm(tmp_path)
        with pytest.raises(
            setup_wizard.SetupError, match=r"This VM's port forward is 8181; use localhost:8181\.",
        ):
            setup_wizard.run_setup(_args(tmp_path, hostname=hostname), out=lambda *_: None)
        assert not (tmp_path / "data" / "config" / "config.toml").exists()

    def test_a_rerun_of_a_vm_set_up_on_the_wrong_port_is_refused(self, tmp_path, monkeypatch):
        """A stack set up before the forward was known (bare localhost, so 8080)
        is told the port to use rather than being re-published on 8080 again."""
        setup_wizard.run_setup(_args(tmp_path, hostname="localhost"), out=lambda *_: None)
        _forwarding_vm(tmp_path)
        with pytest.raises(setup_wizard.SetupError, match="use localhost:8181"):
            setup_wizard.run_setup(_args(tmp_path, force=True), out=lambda *_: None)

    def test_direct_ingress_is_not_held_to_the_forward(self, tmp_path):
        vm = _forwarding_vm(tmp_path)
        assert setup_wizard.run_setup(
            _args(tmp_path, hostname="istota.example.com", ingress="direct"), out=lambda *_: None,
        ) == 0
        assert _env((vm / ".env").read_text())["NGINX_PUBLISH"] == "80:80"

    def test_the_validator_holds_the_rule_for_both_front_ends(self):
        a = setup_wizard.ContainerAnswers(user_id="alice", hostname="localhost:8080", forwarded_port=8181)
        assert [(e.field, e.message) for e in setup_wizard.validate_container_answers(a)] == [
            ("hostname", "This VM's port forward is 8181; use localhost:8181."),
        ]
        a.hostname = "localhost:8181"
        assert setup_wizard.validate_container_answers(a) == []
        a.hostname, a.forwarded_port = "localhost:8080", 0
        assert setup_wizard.validate_container_answers(a) == []

    def test_the_forward_is_written_nowhere_by_setup(self, tmp_path):
        """host.env's key is the Mac's: setup reads it and owns no line of it."""
        a = setup_wizard.ContainerAnswers(user_id="alice", hostname="localhost:8181", forwarded_port=8181)
        b = setup_wizard.ContainerAnswers(user_id="alice", hostname="localhost:8181")
        assert "LOCAL_FORWARD_PORT" not in setup_wizard.host_env_values(a)
        assert setup_wizard.host_env_values(a) == setup_wizard.host_env_values(b)
        assert setup_wizard.stack_env_values(a) == setup_wizard.stack_env_values(b)
        assert setup_wizard.container_config_document(a, inline_credentials=False) == (
            setup_wizard.container_config_document(b, inline_credentials=False)
        )


#: First-run answer sets for the identity table: (id, answers). Each is
#: written once, then re-run with no flags; every file must come out the same.
def _wireguard_key(byte: int) -> str:
    """A made-up key. Built here because gitleaks refuses a literal one."""
    return base64.b64encode(bytes([byte]) * 32).decode()


_VPN_KEY, _VPN_PSK, _VPN_PEER = (_wireguard_key(byte) for byte in (17, 34, 51))
_MULLVAD = dict(
    vpn_enabled=True, vpn_provider="mullvad", vpn_hosts=("example.com", "example.org"),
    vpn_countries=("Poland",), vpn_cities=("Warsaw",), vpn_address="10.64.0.2/32",
    vpn_private_key=_VPN_KEY,
)
_LOCAL_TOKEN = dict(hostname="localhost", ingress="local", claude_code_oauth_token="oauth-token")

_FIRST_RUNS = [
    ("local-host-folder-native", dict(
        hostname="localhost:8181", ingress="local", host_folder=True, brain_kind="native",
        native_base_url="https://llm.example.test/v1", native_model="model-x",
        native_api_key="native-key", profiles=("browser",))),
    ("local-state-volume-token", dict(
        hostname="localhost", ingress="local", claude_code_oauth_token="oauth-token",
        display_name="Alice Example", timezone="Europe/Berlin", user_email="alice@example.test",
        money_enabled=False, feeds_enabled=False)),
    ("direct-acme-api-key", dict(
        hostname="bot.example.test", ingress="direct", tls_cert_source="acme",
        anthropic_api_key="api-key")),
    ("direct-files", dict(
        hostname="bot.example.test", ingress="direct", tls_cert_source="files",
        claude_code_oauth_token="oauth-token")),
    ("proxied-self-signed", dict(
        hostname="bot.example.test", ingress="proxied", upstream_proxy="10.0.0.5",
        listen_addr="10.0.0.20", listen_port=8443, tls_cert_source="self-signed",
        claude_code_oauth_token="oauth-token")),
    ("proxied-plain", dict(
        hostname="bot.example.test", ingress="proxied", upstream_proxy="10.0.0.5,10.0.0.6",
        listen_addr="10.0.0.20", listen_port=8080, tls_cert_source="",
        claude_code_oauth_token="oauth-token")),
    ("nextcloud-mount-prefix-oauth-signaling", dict(
        hostname="bot.example.test", ingress="direct", nextcloud_url="https://cloud.example.test",
        nextcloud_public_url="https://files.example.test", nextcloud_username="zed-bot",
        nextcloud_app_password="nc-pass", nextcloud_dav_prefix="Shared Files",
        nextcloud_auto_share_bot_dir=False, oauth_client_id="client-id",
        oauth_client_secret="client-secret", email_login=False,
        claude_code_oauth_token="oauth-token", profiles=("signaling", "whatsapp-baileys"))),
    ("nextcloud-local-workspace-no-talk", dict(
        hostname="localhost:8080", ingress="local", nextcloud_url="https://cloud.example.test",
        nextcloud_public_url="https://cloud.example.test", nextcloud_app_password="nc-pass",
        workspace="local", nextcloud_auto_share_bot_dir=False, talk_enabled=False,
        claude_code_oauth_token="oauth-token")),
    ("email-ports-authserv-calendar", dict(
        hostname="localhost", ingress="local", claude_code_oauth_token="oauth-token",
        email_enabled=True, imap_host="imap.example.test", imap_port=143,
        imap_user="zed@example.test", imap_password="imap-pass", smtp_host="smtp.example.test",
        smtp_port=465, bot_email="bot@example.test", authserv_id="mx.example.test",
        caldav_url="https://dav.example.test", caldav_username="alice",
        caldav_password="dav-pass")),
    ("email-provider-and-catchall-kept", dict(
        hostname="bot.example.test", ingress="direct", claude_code_oauth_token="oauth-token",
        email_enabled=True, email_provider="purelymail", imap_host="imap.purelymail.com",
        imap_user="istota@bot.example.test", imap_password="imap-pass",
        smtp_host="smtp.purelymail.com", smtp_port=465, bot_email="istota@bot.example.test",
        prior_mail_domain="bot.example.test", email_kept={
            "catchall_domain": True, "send_as": "header",
            "alias": {"recipient_headers": ["X-Original-To"], "max_aliases_per_user": 50}})),
    ("email-off-alias-kept", dict(
        _LOCAL_TOKEN, email_kept={"alias": {"local_part_length": 16}})),
    ("developer-location-every-module-off", dict(
        hostname="localhost", ingress="local", claude_code_oauth_token="oauth-token",
        developer_enabled=True, gitlab_token="gitlab-token", github_token="github-token",
        location_enabled=True, money_enabled=False, health_enabled=False,
        feeds_enabled=False, briefings_enabled=False, profiles=("browser", "whatsapp-baileys"))),
    ("local-openrouter-with-tiers", dict(
        hostname="localhost", ingress="local", brain_kind="native", native_provider="openrouter",
        native_model="vendor/model-x", native_api_key="native-key",
        native_model_fast="vendor/small", native_model_smart="vendor/model-x:high")),
    ("vpn-named-provider", dict(_LOCAL_TOKEN, **_MULLVAD)),
    ("vpn-off-with-everything-kept", dict(
        _LOCAL_TOKEN, **{**_MULLVAD, "vpn_enabled": False, "vpn_relays": ("pl-waw-wg-101",),
                         "vpn_endpoint": "192.0.2.10:51820", "vpn_preshared_key": _VPN_PSK})),
    ("vpn-relays-beside-a-country", dict(
        _LOCAL_TOKEN, **{**_MULLVAD, "vpn_relays": ("pl-waw-wg-101", "pl-waw-wg-102")})),
    ("vpn-no-sites-no-exit", dict(
        _LOCAL_TOKEN, **{**_MULLVAD, "vpn_hosts": (), "vpn_countries": (), "vpn_cities": ()})),
    ("vpn-all-sites", dict(
        _LOCAL_TOKEN, **{**_MULLVAD, "vpn_all_sites": True, "vpn_direct_hosts": ("bank.example",)})),
    ("vpn-airvpn", dict(_LOCAL_TOKEN, **{**_MULLVAD, "vpn_provider": "airvpn", "vpn_preshared_key": _VPN_PSK})),
    ("vpn-windscribe-by-city", dict(
        _LOCAL_TOKEN, **{**_MULLVAD, "vpn_provider": "windscribe", "vpn_countries": ()})),
    ("vpn-custom", dict(
        _LOCAL_TOKEN, vpn_enabled=True, vpn_provider="custom", vpn_hosts=("example.com",),
        vpn_address="10.64.0.2/32", vpn_endpoint="192.0.2.10:51820", vpn_public_key=_VPN_PEER,
        vpn_private_key=_VPN_KEY, vpn_preshared_key=_VPN_PSK)),
    ("public-address-by-tunnel", dict(
        _LOCAL_TOKEN, hostname="localhost:8181", public_hostname="istota.example.com", tunnel="cloudflare")),
    ("public-address-behind-a-front", dict(
        _LOCAL_TOKEN, hostname="localhost:8181", public_hostname="istota.example.com")),
]


def _bare_args(tmp_path: Path, **kw) -> SimpleNamespace:
    """`istota setup --vm-dir … --force` and nothing else: every answer unasked."""
    return SimpleNamespace(
        shape="container", vm_dir=str(tmp_path / "vm"), data_dir=str(tmp_path / "data"),
        force=True, **kw,
    )


class TestARerunWritesWhatIsThere:
    """The inverse reader held in step with the writer: a re-run with no
    flags, `--yes` or Enter at every prompt, rewrites every file byte for byte
    (the new config backup aside). A field the writer gains without the
    reader fails here."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        # Every module toggle is recorded, whatever extras this venv has.
        monkeypatch.setattr("istota.modules.module_available", lambda _name: True)

    @staticmethod
    def _first_run(tmp_path: Path, fields: dict) -> dict[str, bytes]:
        a = ContainerAnswers(user_id="alice", **fields)
        assert setup_wizard.validate_container_answers(a) == []
        setup_wizard.write_container_setup(
            a, data_dir=tmp_path / "data", vm_dir=tmp_path / "vm", out=lambda *_: None,
        )
        return _written(tmp_path)

    @staticmethod
    def _without_backups(files: dict[str, bytes]) -> dict[str, bytes]:
        return {name: data for name, data in files.items() if ".bak." not in name}

    @pytest.mark.parametrize(
        "fields", [case[1] for case in _FIRST_RUNS], ids=[case[0] for case in _FIRST_RUNS],
    )
    def test_a_yes_rerun_writes_the_same_bytes(self, tmp_path, fields):
        before = self._first_run(tmp_path, fields)

        assert setup_wizard.run_setup(_bare_args(tmp_path, yes=True), out=lambda *_: None) == 0

        after = _written(tmp_path)
        assert self._without_backups(after) == before
        assert [name for name in after if ".bak." in name] != []

    @pytest.mark.parametrize(
        "fields", [case[1] for case in _FIRST_RUNS], ids=[case[0] for case in _FIRST_RUNS],
    )
    def test_enter_at_every_prompt_writes_the_same_bytes(self, tmp_path, fields):
        before = self._first_run(tmp_path, fields)

        assert setup_wizard.run_setup(
            _bare_args(tmp_path, yes=False), input_fn=lambda _prompt: "",
            getpass_fn=lambda _prompt: "", out=lambda *_: None,
        ) == 0

        assert self._without_backups(_written(tmp_path)) == before

    def test_the_prompts_offer_the_current_values(self, tmp_path):
        self._first_run(tmp_path, dict(_FIRST_RUNS[0][1], bot_name="Zed"))
        prompts: list[str] = []
        secret_prompts: list[str] = []

        def ask(prompt: str) -> str:
            prompts.append(prompt)
            return ""

        def ask_secret(prompt: str) -> str:
            secret_prompts.append(prompt)
            return ""

        said: list[str] = []
        setup_wizard.run_setup(
            _bare_args(tmp_path, yes=False), input_fn=ask, getpass_fn=ask_secret, out=said.append,
        )

        assert "Bot name [Zed]: " in prompts
        assert "Public hostname (as browsers reach it) [localhost:8181]: " in prompts
        assert "Ingress (direct/proxied/local) [local]: " in prompts
        assert "Model backend (claude_code/native) [native]: " in prompts
        assert "Main model [model-x]: " in prompts
        assert "Run the browser container? [Y/n]: " in prompts
        assert "API key (Enter keeps the current one): " in secret_prompts
        # The user is kept and shown, not asked; nor are their settings.
        assert not any("user id" in p or "Timezone" in p or "money module" in p for p in prompts)
        assert any("First admin: alice" in line for line in said)

    def test_a_credential_with_nothing_stored_still_says_skip(self, tmp_path):
        self._first_run(tmp_path, dict(_FIRST_RUNS[1][1]))
        secret_prompts: list[str] = []

        def ask_secret(prompt: str) -> str:
            secret_prompts.append(prompt)
            return ""

        setup_wizard.run_setup(
            _bare_args(tmp_path, yes=False), input_fn=lambda _prompt: "",
            getpass_fn=ask_secret, out=lambda *_: None,
        )

        assert "Claude Code OAuth token (Enter keeps the current one): " in secret_prompts
        assert not any("Anthropic API key" in p for p in secret_prompts)

    def test_a_new_answer_still_replaces_the_prior(self, tmp_path, monkeypatch):
        self._first_run(tmp_path, dict(_FIRST_RUNS[0][1]))
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "rotated-key")

        setup_wizard.run_setup(
            _bare_args(tmp_path, yes=True, hostname="localhost:9090"), out=lambda *_: None,
        )

        # This case's endpoint is an operator's own provider (no secret file),
        # so the rotated key is written inline on its table.
        written = tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())
        assert written["providers"]["native"]["api_key"] == "rotated-key"
        assert _env((tmp_path / "vm" / ".env").read_text())["NGINX_PUBLISH"] == "127.0.0.1:9090:80"


class TestTheMailboxQuestions:
    """The provider, the ports and the address in the terminal, and what a
    re-run keeps of `[email]`."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)

    @staticmethod
    def _dns(monkeypatch, **answers):
        """What DNS says, by domain; any other name is a failed lookup."""
        from istota.mail import domain_dns

        asked = []

        def lookup(name):
            asked.append(name)
            return domain_dns.DomainMail(**answers.get(name.replace(".", "_"), {"state": "failed"}))

        monkeypatch.setattr(domain_dns, "lookup_domain_mail", lookup)
        return asked

    @staticmethod
    def _email(tmp_path: Path) -> dict:
        return tomllib.loads((tmp_path / "data" / "config" / "config.toml").read_text())["email"]

    @staticmethod
    def _asked(tmp_path: Path, answers: dict[str, str], *, hostname="istota.example.com", **kw):
        """An interactive first run: `answers` by the start of the prompt, Enter to the rest."""
        prompts: list[str] = []
        said: list[str] = []

        def ask(prompt: str) -> str:
            prompts.append(prompt)
            return next((value for part, value in answers.items() if prompt.startswith(part)), "")

        code = setup_wizard.run_setup(
            _bare_args(tmp_path, yes=False, user="alice", hostname=hostname, **{"email": True, **kw}),
            input_fn=ask, getpass_fn=lambda _prompt: "", out=said.append,
        )
        assert code == 0
        return prompts, "\n".join(said)

    def test_a_provider_fills_the_servers_in_and_shows_its_steps(self, tmp_path, monkeypatch):
        asked = self._dns(monkeypatch, istota_example_com={"state": "none"})
        prompts, said = self._asked(tmp_path, {"Mail provider": "purelymail"})

        assert "IMAP host [imap.purelymail.com]: " in prompts
        assert "IMAP port [993]: " in prompts and "SMTP port [465]: " in prompts
        assert "IMAP user [istota@istota.example.com]: " in prompts
        assert "The bot's email address [istota@istota.example.com]: " in prompts
        table = self._email(tmp_path)
        assert table["provider"] == "purelymail" and table["smtp_port"] == 465
        assert table["bot_email"] == table["imap_user"] == "istota@istota.example.com"
        assert "catchall_domain" not in table

        assert "https://purelymail.com/docs/routing" in said and "not documented" in said
        assert "it has to be set up for Istota's domain first" in said
        assert "Only for catch-all mode" in said and "Setup leaves catch-all mode off" in said
        assert "Use it only if nobody else has mail at istota.example.com" in said
        assert "use mail.istota.example.com in its place" in said
        assert set(asked) == {"istota.example.com"}

    def test_the_steps_for_catchall_come_after_the_heading_that_says_so(self):
        from istota.mail.providers import get_provider

        lines = setup_wizard.mail_provider_lines(get_provider("migadu"))
        heading = next(i for i, line in enumerate(lines) if "Only for catch-all mode" in line)
        assert any("/guides/catchall/" in line for line in lines[heading:])
        assert not any("/guides/catchall/" in line for line in lines[:heading])
        personal = "\n".join(setup_wizard.mail_provider_lines(get_provider("gmail")))
        assert "Only for catch-all mode" not in personal and "A catch-all for the domain: no" in personal

    def test_the_address_can_be_any_other(self, tmp_path, monkeypatch):
        self._dns(monkeypatch, istota_example_com={"state": "none"},
                  bot_example_com={"state": "mx", "mx": ("mx.example.net",)})
        _prompts, said = self._asked(
            tmp_path, {"Mail provider": "fastmail", "IMAP user": "istota@bot.example.com"})
        assert self._email(tmp_path)["bot_email"] == "istota@bot.example.com"
        assert "Warning: the MX of bot.example.com is mx.example.net" in said

    def test_a_name_in_use_elsewhere_is_not_offered(self, tmp_path, monkeypatch):
        self._dns(monkeypatch, istota_example_com={"state": "mx", "mx": ("mx.example.net",)})
        prompts, said = self._asked(tmp_path, {"Mail provider": "fastmail"})
        assert "IMAP user: " in prompts
        assert "already has its mail at another server (mx.example.net)" in said

    @pytest.mark.parametrize("answer, offered", [("y", True), ("", False)])
    def test_an_mx_that_may_be_theirs_is_asked_about(self, tmp_path, monkeypatch, answer, offered):
        self._dns(monkeypatch, istota_example_com={"state": "mx", "mx": ("mx.example.net",)})
        prompts, said = self._asked(tmp_path, {"Is that the server the bot will use?": answer})
        assert "already has a mail server: mx.example.net" in said
        assert ("IMAP user [istota@istota.example.com]: " in prompts) is offered

    def test_a_failed_lookup_says_so_and_offers_nothing(self, tmp_path):
        prompts, said = self._asked(tmp_path, {})
        assert "Could not check whether istota.example.com already has mail" in said
        assert "IMAP user: " in prompts

    def test_a_local_install_is_asked_as_before(self, tmp_path, monkeypatch):
        asked = self._dns(monkeypatch)
        prompts, said = self._asked(tmp_path, {}, hostname="localhost")
        assert asked == [] and "Suggested address" not in said and "IMAP user: " in prompts

    def test_a_rerun_with_an_address_is_offered_no_other(self, tmp_path, monkeypatch):
        asked = self._dns(monkeypatch, bot_example_com={"state": "mx", "mx": ("mx.example.net",)})
        TestARerunWritesWhatIsThere._first_run(tmp_path, dict(
            hostname="istota.example.com", ingress="direct", claude_code_oauth_token="oauth-token",
            email_enabled=True, imap_host="mail.example.net", imap_user="istota@bot.example.com",
            bot_email="istota@bot.example.com"))
        _prompts, said = self._asked(tmp_path, {})
        assert "Suggested address" not in said and asked == ["bot.example.com"]
        assert self._email(tmp_path)["bot_email"] == "istota@bot.example.com"

    @pytest.mark.parametrize("name", ["imap_port", "smtp_port"])
    @pytest.mark.parametrize("port", [0, 70000])
    def test_a_port_that_is_none_is_refused(self, name, port):
        a = ContainerAnswers(user_id="alice", email_enabled=True, **{name: port})
        assert [e.field for e in setup_wizard.validate_container_answers(a)] == [name]
        a.email_enabled = False
        assert setup_wizard.validate_container_answers(a) == []

    _KEPT = {
        "catchall_domain": True, "send_as": "header", "shared_address": "shared",
        "alias": {"recipient_headers": ["X-Original-To"], "reserved_local_parts": ["postmaster", "sales"]},
    }

    def _catchall_stack(self, tmp_path: Path) -> dict[str, bytes]:
        return TestARerunWritesWhatIsThere._first_run(tmp_path, dict(
            hostname="istota.example.com", ingress="direct", claude_code_oauth_token="oauth-token",
            email_enabled=True, email_provider="migadu", imap_host="imap.migadu.com",
            imap_user="istota@bot.example.com", smtp_host="smtp.migadu.com", smtp_port=465,
            bot_email="istota@bot.example.com", prior_mail_domain="bot.example.com", email_kept=self._KEPT))

    def test_two_reruns_leave_the_mailbox_settings_as_they_are(self, tmp_path):
        """One pass can hide a value that is lost on the second."""
        before = self._catchall_stack(tmp_path)
        for _run in range(2):
            assert setup_wizard.run_setup(_bare_args(tmp_path, yes=True), out=lambda *_: None) == 0
            assert TestARerunWritesWhatIsThere._without_backups(_written(tmp_path)) == before
        table = self._email(tmp_path)
        assert table["provider"] == "migadu" and {name: table[name] for name in self._KEPT} == self._KEPT

    def test_what_a_rerun_keeps_reaches_the_loader(self, tmp_path, monkeypatch):
        self._catchall_stack(tmp_path)
        text = (tmp_path / "data" / "config" / "config.toml").read_text()
        email = _load(tmp_path, text, monkeypatch).email
        assert email.catchall_domain is True and email.alias.recipient_headers == ["X-Original-To"]
        assert email.send_as == "header" and email.shared_address == "shared"

    @pytest.mark.parametrize("change", [
        dict(bot_email="istota@other.example.com"), dict(imap_user="bot", bot_email="bot"),
    ])
    def test_another_mail_domain_ends_catchall_mode_and_says_so(self, tmp_path, change):
        """The flag says every address at the domain is Istota's, which nobody
        has said of the new one."""
        self._catchall_stack(tmp_path)
        said: list[str] = []
        assert setup_wizard.run_setup(_bare_args(tmp_path, yes=True, **change), out=said.append) == 0
        table = self._email(tmp_path)
        assert "catchall_domain" not in table and "send_as" not in table
        assert table["alias"] == self._KEPT["alias"]
        assert "Catch-all mode is turned off" in "\n".join(said)
        assert "raw message" not in "\n".join(said)

    def test_another_address_at_the_same_domain_keeps_it(self, tmp_path):
        self._catchall_stack(tmp_path)
        said: list[str] = []
        setup_wizard.run_setup(
            _bare_args(tmp_path, yes=True, bot_email="Other@BOT.example.com"), out=said.append)
        assert self._email(tmp_path)["catchall_domain"] is True
        assert "Catch-all mode" not in "\n".join(said)
        assert "still has the bot's own address in the raw message" in "\n".join(said)

    def test_email_off_ends_it_too_and_keeps_the_alias_settings(self, tmp_path):
        self._catchall_stack(tmp_path)
        _prompts, said = self._asked(tmp_path, {"Enable email": "n"}, hostname=None, email=False)
        assert "Catch-all mode is turned off too" in said
        assert self._email(tmp_path) == {"enabled": False, "alias": self._KEPT["alias"]}
        assert setup_wizard.run_setup(_bare_args(tmp_path, yes=True), out=lambda *_: None) == 0

    def test_an_address_the_kept_settings_reserve_is_refused(self, tmp_path):
        """Written, it would stop the next re-run."""
        self._catchall_stack(tmp_path)
        with pytest.raises(setup_wizard.SetupError, match="reserved_local_parts holds 'sales'"):
            setup_wizard.run_setup(
                _bare_args(tmp_path, yes=True, bot_email="sales@bot.example.com"), out=lambda *_: None)

    def test_a_provider_from_a_later_release_survives_a_rerun(self, tmp_path):
        before = TestARerunWritesWhatIsThere._first_run(tmp_path, dict(
            _LOCAL_TOKEN, email_enabled=True, email_provider="someone_new", imap_host="mail.example.net",
            smtp_host="mail.example.net", imap_user="istota@bot.example.com", bot_email="istota@bot.example.com"))
        for yes in (True, False):
            assert setup_wizard.run_setup(
                _bare_args(tmp_path, yes=yes), input_fn=lambda _p: "", getpass_fn=lambda _p: "",
                out=lambda *_: None) == 0
            assert TestARerunWritesWhatIsThere._without_backups(_written(tmp_path)) == before

    def test_the_parser_has_the_flags(self, monkeypatch, capsys):
        from istota import cli

        seen = []
        monkeypatch.setattr(setup_wizard, "run_setup", lambda args, **_kw: seen.append(args) or 0)
        argv = ["istota", "setup", "--yes", "--email", "--email-provider", "purelymail",
                "--imap-port", "1993", "--smtp-port", "2465"]
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as done:
            cli.main()
        assert done.value.code in (0, None)
        assert (seen[0].email_provider, seen[0].imap_port, seen[0].smtp_port) == ("purelymail", 1993, 2465)
        monkeypatch.setattr(sys, "argv", [*argv[:5], "nobody"])
        with pytest.raises(SystemExit):
            cli.main()
        assert "self_hosted" in capsys.readouterr().err and len(seen) == 1


#: A re-run's flags for each ingress that serves the install at its own name.
_OWN_ADDRESS = {
    "direct": dict(hostname="istota.example.net", ingress="direct"),
    "proxied": dict(hostname="istota.example.net", ingress="proxied", upstream_proxy="10.0.0.5",
                    listen_addr="10.0.0.20"),
}


class TestAPublicAddressAcrossARerun:
    """Setup asks nothing about the public address: a re-run keeps it with
    `local` ingress, and ends it with the others, where the daemon and nginx
    refuse the name (spec: public-address, "What keeps it")."""

    TOKEN = "istota_cloudflare_tunnel_token"

    @pytest.fixture
    def stack(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        TestARerunWritesWhatIsThere._first_run(tmp_path, dict(_FIRST_RUNS)["public-address-by-tunnel"])
        _replace_secret(tmp_path, self.TOKEN, "stub-token")
        return tmp_path

    @staticmethod
    def _site(root: Path) -> dict:
        return tomllib.loads((root / "data" / "config" / "config.toml").read_text())["site"]

    def _run(self, root: Path, *, interactive=False, **flags) -> str:
        said: list[str] = []
        assert setup_wizard.run_setup(
            _bare_args(root, yes=not interactive, **flags), input_fn=lambda _prompt: "",
            getpass_fn=lambda _prompt: "", out=said.append,
        ) == 0
        return "\n".join(said)

    @pytest.mark.parametrize("interactive", [False, True])
    def test_the_stored_token_is_kept_too(self, stack, interactive):
        before = _written(stack)
        self._run(stack, interactive=interactive)
        assert TestARerunWritesWhatIsThere._without_backups(_written(stack)) == before
        assert (stack / "vm" / "secrets" / self.TOKEN).read_text() == "stub-token"

    @pytest.mark.parametrize("interactive", [False, True])
    @pytest.mark.parametrize("ingress", _OWN_ADDRESS)
    def test_an_address_of_its_own_ends_it_and_says_so(self, stack, monkeypatch, ingress, interactive):
        said = self._run(stack, interactive=interactive, **_OWN_ADDRESS[ingress])
        assert self._site(stack) == {"hostname": "istota.example.net"}
        assert "https://istota.example.com" in said and "forget-token" in said, said
        # As `public-address off` leaves it: kept, and named.
        assert (stack / "vm" / "secrets" / self.TOKEN).read_text() == "stub-token"
        assert "stub-token" not in said
        config = _load(stack, (stack / "data" / "config" / "config.toml").read_text(), monkeypatch)
        assert (config.site.public_hostname, config.site.tunnel) == ("", "")

    def test_a_front_of_their_own_has_no_token_to_speak_of(self, stack):
        config = stack / "data" / "config" / "config.toml"
        config.write_text(config.read_text().replace('tunnel = "cloudflare"\n', ""))
        said = self._run(stack, **_OWN_ADDRESS["direct"])
        assert "https://istota.example.com" in said and "forget-token" not in said

    def test_with_no_public_address_nothing_is_said(self, stack):
        self._run(stack, **_OWN_ADDRESS["direct"])
        assert "public address" not in self._run(stack)

    def test_a_local_name_that_is_not_localhost_ends_it(self, stack, monkeypatch):
        """The loader takes a public name only beside `localhost`."""
        said = self._run(stack, hostname="istota.example.net", ingress="local")
        assert self._site(stack) == {"hostname": "istota.example.net"}
        assert "https://istota.example.com" in said
        _load(stack, (stack / "data" / "config" / "config.toml").read_text(), monkeypatch)

    def test_another_local_port_keeps_it(self, stack):
        self._run(stack, hostname="localhost:9090")
        assert self._site(stack) == {
            "hostname": "localhost:9090", "public_hostname": "istota.example.com", "tunnel": "cloudflare"}

    @pytest.mark.parametrize("old,new", [
        ('"istota.example.com"', '"https://istota.example.com"'), ('"istota.example.com"', "7"),
        ('"cloudflare"', "true"),
    ])
    def test_one_the_daemon_refuses_is_refused_by_name(self, stack, old, new):
        config = stack / "data" / "config" / "config.toml"
        config.write_text(config.read_text().replace(old, new))
        before = config.read_bytes()
        with pytest.raises(setup_wizard.SetupError, match="istota-stack public-address"):
            self._run(stack)
        assert config.read_bytes() == before


def _replace_secret(root: Path, name: str, value: str) -> None:
    path = root / "vm" / "secrets" / name
    path.unlink()
    path.write_text(value)


class TestTheVpn:
    """`[vpn]` and its two keys through setup: optional, checked by the
    loader's own rules, and kept by a re-run."""

    _FLAGS = dict(vpn_provider="mullvad", vpn_address="10.64.0.2/32",
                  vpn_host=["example.com"], vpn_country=["Poland"])

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        monkeypatch.setattr("istota.modules.module_available", lambda _name: True)

    @staticmethod
    def _stack(tmp_path: Path, **vpn) -> None:
        a = ContainerAnswers(user_id="alice", **_LOCAL_TOKEN, **vpn)
        setup_wizard.write_container_setup(
            a, data_dir=tmp_path / "data", vm_dir=tmp_path / "vm", out=lambda *_: None,
        )

    @staticmethod
    def _config(tmp_path: Path) -> Path:
        return tmp_path / "data" / "config" / "config.toml"

    def _table(self, tmp_path: Path) -> dict | None:
        return tomllib.loads(self._config(tmp_path).read_text()).get("vpn")

    @staticmethod
    def _key(tmp_path: Path, which: str = "private") -> str:
        return (tmp_path / "vm" / "secrets" / f"istota_vpn_wireguard_{which}_key").read_text()

    @staticmethod
    def _rerun(tmp_path: Path, **kw) -> list[str]:
        said: list[str] = []
        assert setup_wizard.run_setup(_bare_args(tmp_path, yes=True, **kw), out=said.append) == 0
        return said

    @staticmethod
    def _asked(tmp_path: Path, answers: dict[str, str], keys: dict[str, str] | None = None, **kw):
        """An interactive run: `answers` and `keys` by a part of the prompt."""
        prompts: list[str] = []
        said: list[str] = []

        def reply(table):
            def ask(prompt: str) -> str:
                prompts.append(prompt)
                return next((value for part, value in table.items() if part in prompt), "")
            return ask

        code = setup_wizard.run_setup(
            _bare_args(tmp_path, yes=False, **kw), input_fn=reply({"user id": "alice", **answers}),
            getpass_fn=reply(keys or {}), out=said.append,
        )
        assert code == 0
        return prompts, said

    def test_every_setting_reaches_the_loader(self, tmp_path, monkeypatch):
        a = ContainerAnswers(user_id="alice", **{
            **_MULLVAD, "vpn_uses": ("feeds",), "vpn_when_down": "block", "vpn_relays": ("pl-waw-wg-101",), "vpn_endpoint": "192.0.2.10:51820",
            "vpn_public_key": _VPN_PEER,
        })
        vpn = _load(tmp_path, render_container_config(a, inline_credentials=True), monkeypatch).vpn
        for name in ("enabled", *setup_wizard.VPN_SETTINGS):
            answer = getattr(a, f"vpn_{name}")
            assert getattr(vpn, name) == (list(answer) if isinstance(answer, tuple) else answer), name
        settings = {f for f in type(vpn).__dataclass_fields__} - {"enabled", "emptied_exits"}
        assert {*setup_wizard.VPN_SETTINGS, *setup_wizard.VPN_KEPT} == settings

    def test_an_unanswered_vpn_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_KEY)
        assert setup_wizard.run_setup(
            _args(tmp_path, brain="claude_code", native_provider=None, native_model=None),
            out=lambda *_: None,
        ) == 0
        assert self._table(tmp_path) is None
        assert self._key(tmp_path) == ""

    def test_declining_on_the_terminal_writes_nothing(self, tmp_path):
        prompts, _said = self._asked(tmp_path, {})
        assert any("through a VPN? [y/N]" in p for p in prompts)
        assert not any("VPN provider" in p or "PrivateKey" in p for p in prompts)
        assert self._table(tmp_path) is None
        assert self._key(tmp_path) == ""

    def test_the_flags_and_the_environment_turn_it_on(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_KEY)
        self._rerun(tmp_path, user="alice", vpn_city=["Warsaw"], **self._FLAGS)
        assert self._table(tmp_path) == {
            "enabled": True, "provider": "mullvad", "hosts": ["example.com"],
            "countries": ["Poland"], "cities": ["Warsaw"], "address": "10.64.0.2/32",
        }
        assert self._key(tmp_path) == _VPN_KEY
        assert _mode(tmp_path / "vm" / "secrets" / "istota_vpn_wireguard_private_key") == 0o400

    def test_the_questions_and_the_flags_write_the_same(self, tmp_path, monkeypatch):
        prompts, said = self._asked(
            tmp_path / "asked",
            {"through a VPN?": "y", "VPN provider": "mullvad", "Address line": "10.64.0.2/32",
             "Websites": "example.com, example.org", "Country": "Poland", "browser container": "n"},
            {"PrivateKey": _VPN_KEY},
        )
        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_KEY)
        self._rerun(
            tmp_path / "flags", user="alice", **{**self._FLAGS, "vpn_host": ["example.com", "example.org"]},
        )
        assert self._config(tmp_path / "asked").read_bytes() == self._config(tmp_path / "flags").read_bytes()
        assert self._key(tmp_path / "asked") == self._key(tmp_path / "flags") == _VPN_KEY
        assert not any("Endpoint" in p or "City" in p for p in prompts)
        everything = "\n".join([*prompts, *said])
        assert _VPN_KEY not in everything
        assert "gluetun" not in everything.lower()

    def test_a_custom_server_is_asked_for_and_no_country_is(self, tmp_path):
        prompts, _said = self._asked(
            tmp_path,
            {"through a VPN?": "y", "VPN provider": "custom", "Address line": "10.64.0.2/32",
             "Endpoint line": "192.0.2.10:51820", "PublicKey line": _VPN_PEER, "Websites": "example.com"},
            {"PrivateKey": _VPN_KEY, "PresharedKey": _VPN_PSK},
        )
        assert self._table(tmp_path) == {
            "enabled": True, "provider": "custom", "hosts": ["example.com"], "address": "10.64.0.2/32",
            "endpoint": "192.0.2.10:51820", "public_key": _VPN_PEER,
        }
        assert self._key(tmp_path, "preshared") == _VPN_PSK
        assert not any("Country" in p or "City" in p for p in prompts)

    def test_a_new_private_key_does_not_keep_the_old_preshared_one(self, tmp_path, monkeypatch):
        self._stack(tmp_path, **_MULLVAD, vpn_preshared_key=_VPN_PSK)
        self._rerun(tmp_path)
        assert self._key(tmp_path, "preshared") == _VPN_PSK
        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_PEER)
        self._rerun(tmp_path)
        assert self._key(tmp_path) == _VPN_PEER
        assert self._key(tmp_path, "preshared") == ""

    def test_windscribe_is_asked_for_a_city(self, tmp_path):
        prompts, _said = self._asked(
            tmp_path,
            {"through a VPN?": "y", "VPN provider": "windscribe", "Address line": "10.64.0.2/32",
             "Websites": "example.com", "City": "Warsaw"},
            {"PrivateKey": _VPN_KEY},
        )
        assert self._table(tmp_path)["cities"] == ["Warsaw"]
        assert not any("Country" in p for p in prompts)

    def test_all_is_every_website_with_the_ones_to_leave_out(self, tmp_path, monkeypatch):
        self._asked(
            tmp_path / "asked",
            {"through a VPN?": "y", "VPN provider": "mullvad", "Address line": "10.64.0.2/32",
             "or all": "All", "directly anyway": "bank.example", "Country": "Poland", "browser container": "n"},
            {"PrivateKey": _VPN_KEY},
        )
        table = self._table(tmp_path / "asked")
        assert table["all_sites"] is True and table["direct_hosts"] == ["bank.example"]
        assert "hosts" not in table

        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_KEY)
        self._rerun(tmp_path / "flags", user="alice",
                    **{**self._FLAGS, "vpn_host": ["all"], "vpn_direct_host": ["bank.example"]})
        assert self._table(tmp_path / "flags") == table
        self._rerun(tmp_path / "flags", vpn_host=["example.com"], vpn_direct_host=["none"])
        table = self._table(tmp_path / "flags")
        assert table["hosts"] == ["example.com"]
        assert not table.get("all_sites") and not table.get("direct_hosts")

    def test_the_parts_that_use_it_are_asked_for(self, tmp_path, monkeypatch):
        answers = {"through a VPN?": "y", "VPN provider": "mullvad", "Address line": "10.64.0.2/32",
                   "Websites to read through": "example.com", "Country": "Poland", "browser container": "n"}
        keys = {"PrivateKey": _VPN_KEY}
        prompts, said = self._asked(tmp_path / "asked", {**answers, "What uses the VPN": "browser, feeds"}, keys)
        assert self._table(tmp_path / "asked")["uses"] == ["browser", "feeds"]
        assert any("What uses the VPN" in p and p.endswith("[all]: ") for p in prompts)
        assert any("reads directly" in line for line in said)

        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_KEY)
        flags = tmp_path / "flags"
        self._rerun(flags, user="alice", vpn_use=["browser", "feeds"], **self._FLAGS)
        assert self._table(flags) == self._table(tmp_path / "asked")
        self._rerun(flags)
        assert self._table(flags)["uses"] == ["browser", "feeds"]
        # None is written out, since a config without the key means every part.
        said = self._rerun(flags, vpn_use=["none"])
        assert self._table(flags)["uses"] == []
        assert any("Nothing uses the VPN" in line for line in said)
        prompts, _said = self._asked(flags, {})
        assert any("What uses the VPN" in p and p.endswith("[none]: ") for p in prompts)
        assert self._table(flags)["uses"] == []
        self._rerun(flags, vpn_use=["all"])
        assert "uses" not in self._table(flags)

    def test_what_reads_do_when_it_stays_down_is_asked_for(self, tmp_path, monkeypatch):
        answers = {"through a VPN?": "y", "VPN provider": "mullvad", "Address line": "10.64.0.2/32",
                   "Websites to read through": "example.com", "Country": "Poland", "browser container": "n"}
        keys = {"PrivateKey": _VPN_KEY}
        prompts, said = self._asked(tmp_path / "asked", {**answers, "VPN stays down": "block"}, keys)
        assert self._table(tmp_path / "asked")["when_down"] == "block"
        assert any("VPN stays down" in p and p.endswith("[direct]: ") for p in prompts)
        assert any("fail open" in line for line in said) and any("fail closed" in line for line in said)

        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_KEY)
        flags = tmp_path / "flags"
        self._rerun(flags, user="alice", vpn_when_down="block", **self._FLAGS)
        assert self._table(flags) == self._table(tmp_path / "asked")
        prompts, _said = self._asked(flags, {})
        assert any("VPN stays down" in p and p.endswith("[block]: ") for p in prompts)
        assert self._table(flags)["when_down"] == "block"
        # The default is not written, as an unset key is the same.
        self._rerun(flags, vpn_when_down="direct")
        assert "when_down" not in self._table(flags)

    def test_the_default_for_a_dead_vpn_is_the_loader_s(self):
        from istota.config import VpnConfig

        assert ContainerAnswers(user_id="alice").vpn_when_down == VpnConfig().when_down

    def test_a_wrong_answer_is_asked_again(self, tmp_path):
        addresses = iter(["nonsense", "10.64.0.2/32"])
        said: list[str] = []

        def answer(prompt: str) -> str:
            if "Address line" in prompt:
                return next(addresses)
            return {"First": "alice", "Read ": "y", "VPN p": "mullvad"}.get(prompt[:5], "")

        setup_wizard.run_setup(
            _bare_args(tmp_path, yes=False), input_fn=answer,
            getpass_fn=lambda prompt: _VPN_KEY if "PrivateKey" in prompt else "", out=said.append,
        )
        assert self._table(tmp_path)["address"] == "10.64.0.2/32"
        assert any("is not one IPv4 address" in line for line in said)

    def test_a_missing_key_leaves_it_off_on_the_terminal_and_is_refused_with_yes(self, tmp_path):
        _prompts, said = self._asked(
            tmp_path / "asked",
            {"through a VPN?": "y", "VPN provider": "mullvad", "Address line": "10.64.0.2/32"},
        )
        table = self._table(tmp_path / "asked")
        assert table["enabled"] is False and table["address"] == "10.64.0.2/32"
        assert any("The VPN stays off" in line for line in said)

        with pytest.raises(setup_wizard.SetupError, match="ISTOTA_VPN_WIREGUARD_PRIVATE_KEY"):
            self._rerun(tmp_path / "yes", user="alice", **self._FLAGS)
        assert not self._config(tmp_path / "yes").exists()

    @pytest.mark.parametrize("change,field_name,match", [
        (dict(vpn_provider=""), "vpn_provider", "provider is not set"),
        (dict(vpn_provider="nobody"), "vpn_provider", "not a known provider"),
        (dict(vpn_address=""), "vpn_address", "address is not set"),
        (dict(vpn_address="fd00::2/128"), "vpn_address", "IPv6"),
        (dict(vpn_uses=("browser", "calendar")), "vpn_uses", "calendar"),
        (dict(vpn_when_down="closed"), "vpn_when_down", "direct or block"),
        (dict(vpn_when_down=""), "vpn_when_down", "direct or block"),
        (dict(vpn_hosts=("example.com", "https://example.org/")), "vpn_hosts", "https://example.org/"),
        (dict(vpn_countries=("P0land",)), "vpn_countries", "P0land"),
        (dict(vpn_cities=("Warsaw;",)), "vpn_cities", "Warsaw;"),
        (dict(vpn_relays=("PL_1",)), "vpn_relays", "PL_1"),
        (dict(vpn_provider="windscribe"), "vpn_countries", "windscribe"),
        (dict(vpn_provider="custom", vpn_public_key=_VPN_PEER), "vpn_endpoint", "IPv4 address and port"),
        (dict(vpn_provider="custom", vpn_endpoint="192.0.2.10:51820"), "vpn_public_key", "public key"),
        (dict(vpn_private_key=""), "vpn_private_key", "private key"),
        (dict(vpn_provider="airvpn"), "vpn_preshared_key", "preshared key"),
    ])
    def test_each_refusal_is_on_its_own_field(self, change, field_name, match):
        a = ContainerAnswers(user_id="alice", **{**_MULLVAD, **change})
        errors = setup_wizard.validate_container_answers(a)
        assert [e.field for e in errors] == [field_name]
        assert match in errors[0].message
        a.vpn_enabled = False
        assert setup_wizard.validate_container_answers(a) == []

    def test_a_wildcard_is_a_website_name(self):
        a = ContainerAnswers(user_id="alice", **{**_MULLVAD, "vpn_hosts": ("*.example.com", "*.pl")})
        assert setup_wizard.validate_container_answers(a) == []
        a.vpn_hosts = ("*",)
        assert [e.field for e in setup_wizard.validate_container_answers(a)] == ["vpn_hosts"]

    def test_a_yes_run_refuses_what_the_validator_refuses(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_KEY)
        for change, match in (
            ({"vpn_provider": "nobody"}, "not a known provider"),
            ({"vpn_host": ["https://example.org/"]}, "host name alone"),
            ({"vpn_use": ["calendar"]}, "browser, web_fetch or feeds"),
            ({"vpn_when_down": "closed"}, "direct or block"),
            ({"vpn_provider": "windscribe"}, "windscribe"),
        ):
            with pytest.raises(setup_wizard.SetupError, match=match):
                self._rerun(tmp_path, user="alice", **{**self._FLAGS, **change})
        with pytest.raises(setup_wizard.SetupError, match="--vpn-provider"):
            self._rerun(tmp_path, user="alice", vpn_host=["example.com"])
        with pytest.raises(setup_wizard.SetupError, match="--no-vpn"):
            self._rerun(tmp_path, user="alice", no_vpn=True, **self._FLAGS)

    def test_a_key_pasted_in_the_wrong_place_is_neither_repeated_nor_logged(self, caplog):
        caplog.set_level(logging.DEBUG)
        for change in (
            dict(vpn_provider=_VPN_KEY), dict(vpn_address=_VPN_KEY), dict(vpn_hosts=(_VPN_KEY,)),
            dict(vpn_countries=(f"PrivateKey = {_VPN_KEY}",)), dict(vpn_relays=(_VPN_KEY,)),
            dict(vpn_provider="custom", vpn_endpoint=_VPN_KEY),
        ):
            errors = setup_wizard.validate_container_answers(
                ContainerAnswers(user_id="alice", **{**_MULLVAD, **change}),
            )
            assert errors
            assert not any(_VPN_KEY in e.message for e in errors)
        assert caplog.records == []

    def test_a_rerun_keeps_what_an_operator_wrote_by_hand(self, tmp_path):
        self._stack(tmp_path)
        config = self._config(tmp_path)
        by_hand = {
            "enabled": False, "provider": "mullvad", "hosts": ["bad host", "Example.com"],
            "relays": ["pl-waw-wg-101"], "address": "10.64.0.2", "public_key": _VPN_PEER,
        }
        config.write_text(config.read_text() + (
            '\n[vpn]\nprovider = "mullvad"\nhosts = ["bad host", "Example.com"]\n'
            f'relays = ["pl-waw-wg-101"]\naddress = "10.64.0.2"\npublic_key = "{_VPN_PEER}"\nenabled = false\n'
        ))
        key = tmp_path / "vm" / "secrets" / "istota_vpn_wireguard_private_key"
        key.unlink()
        key.write_text(_VPN_KEY + "\n")

        said = self._rerun(tmp_path)

        assert self._table(tmp_path) == by_hand
        assert self._key(tmp_path).strip() == _VPN_KEY
        assert _VPN_KEY not in "\n".join(said)

    def test_a_setting_of_the_wrong_type_is_refused_not_dropped(self, tmp_path):
        self._stack(tmp_path)
        config = self._config(tmp_path)
        config.write_text(config.read_text() + '\n[vpn]\nhosts = "example.com"\n')
        before = config.read_bytes()
        with pytest.raises(setup_wizard.SetupError, match=r"\[vpn\] hosts .* not a list of strings"):
            self._rerun(tmp_path)
        assert config.read_bytes() == before

    def test_turning_it_off_and_on_again_keeps_the_settings_and_the_keys(self, tmp_path):
        self._stack(tmp_path, **_MULLVAD, vpn_preshared_key=_VPN_PSK)
        before = self._table(tmp_path)

        self._rerun(tmp_path, no_vpn=True)
        assert self._table(tmp_path) == {**before, "enabled": False}
        self._rerun(tmp_path, vpn_provider="mullvad")
        assert self._table(tmp_path) == before
        assert (self._key(tmp_path), self._key(tmp_path, "preshared")) == (_VPN_KEY, _VPN_PSK)

    def test_the_stored_keys_are_offered_and_never_shown(self, tmp_path):
        self._stack(tmp_path, **_MULLVAD)
        prompts, said = self._asked(tmp_path, {})
        assert "The key on its PrivateKey line (Enter keeps the current one): " in prompts
        assert "Country it leaves from, by its English name, or any [Poland]: " in prompts
        assert _VPN_KEY not in "\n".join([*prompts, *said])

    def test_another_provider_needs_new_keys_and_drops_the_old_ones(self, tmp_path, monkeypatch):
        self._stack(tmp_path, **{**_MULLVAD, "vpn_provider": "airvpn"}, vpn_preshared_key=_VPN_PSK)
        change = dict(vpn_provider="mullvad", vpn_address="10.64.0.9/32")
        with pytest.raises(setup_wizard.SetupError, match="needs the private key"):
            self._rerun(tmp_path, **change)
        assert self._key(tmp_path) == _VPN_KEY

        monkeypatch.setenv("ISTOTA_VPN_WIREGUARD_PRIVATE_KEY", _VPN_PEER)
        self._rerun(tmp_path, **change)
        assert self._key(tmp_path) == _VPN_PEER
        assert self._key(tmp_path, "preshared") == ""
        assert self._table(tmp_path)["hosts"] == ["example.com", "example.org"]

    def test_a_new_country_drops_the_city_and_the_relays(self, tmp_path):
        self._stack(tmp_path, **_MULLVAD, vpn_relays=("pl-waw-wg-101",))
        self._rerun(tmp_path, vpn_country=["Germany"])
        table = self._table(tmp_path)
        assert table["countries"] == ["Germany"]
        assert "cities" not in table and "relays" not in table

        self._asked(tmp_path, {"Country": "any"})
        assert "countries" not in self._table(tmp_path)

    # One relay is no Mullvad name: setup asks nothing about these, so it judges nothing.
    _EXITS = {"vpn_owned_only": True, "vpn_exits": {
        "malmo": ["se-mma-wg-101", "bad"], "oslo": {"country": "Norway"},
        "york": {"country": "USA", "city": "New York NY"}}, "vpn_host_exits": {"*.pl": "malmo"}}

    def test_a_rerun_carries_the_named_exits(self, tmp_path):
        self._stack(tmp_path, **_MULLVAD, **self._EXITS)
        self._rerun(tmp_path, vpn_host=["example.net"])
        table = self._table(tmp_path)
        assert table["exits"] == self._EXITS["vpn_exits"] and table["host_exits"] == {"*.pl": "malmo"}
        assert table["owned_only"] is True
        prompts, _said = self._asked(tmp_path, {})
        assert self._table(tmp_path) == table
        assert not any("exits" in p or "owned" in p for p in prompts)

    @pytest.mark.parametrize("provider,kept", [("mullvad", True), ("airvpn", False)])
    def test_another_provider_forgets_owned_only(self, tmp_path, provider, kept):
        a = ContainerAnswers(user_id="alice", **_MULLVAD, vpn_owned_only=True)
        setup_wizard.set_vpn_provider(a, provider)
        assert a.vpn_owned_only is kept
        base = ContainerAnswers(user_id="alice", **_MULLVAD, vpn_owned_only=True)
        payload = {**setup_wizard.payload_from_answers(base), "vpn_provider": provider}
        assert setup_wizard.answers_from_payload(payload, base=base).vpn_owned_only is kept

    def test_owned_only_with_a_provider_that_has_no_owners_is_refused(self, tmp_path):
        """Only a config edited by hand has it, and setup has no question to show it at."""
        a = ContainerAnswers(user_id="alice", **{**_MULLVAD, "vpn_provider": "nordvpn"}, vpn_owned_only=True)
        errors = setup_wizard.validate_container_answers(a)
        assert [e.field for e in errors] == ["vpn_provider"]
        assert "owned_only" in errors[0].message and "mullvad" in errors[0].message

    @pytest.mark.parametrize("settings,said_so", [
        ({}, True),
        ({"vpn_host_exits": {"*.pl": "malmo"}, "vpn_uses": ("feeds",)}, False),
        ({"vpn_exits": {"malmo": ["se-mma-wg-101"]}}, False),
        ({"vpn_exits": {"malmo": ["se-mma-wg-101"]}, "vpn_uses": ("feeds",)}, True),
    ])
    def test_a_named_exit_counts_as_a_use_of_the_vpn(self, tmp_path, settings, said_so):
        self._stack(tmp_path, **{**_MULLVAD, "vpn_hosts": ()}, **settings)
        _prompts, said = self._asked(tmp_path, {})
        assert ("nothing uses the VPN until you add one" in "\n".join(said)) is said_so

    @pytest.mark.parametrize("name,written,wants", [
        ("exits", 'exits = "malmo"', "a table of lists of strings"),
        ("exits", 'exits = { malmo = "se-mma-wg-101" }', "a table of lists of strings"),
        ("exits", "exits = { malmo = [1] }", "a table of lists of strings"),
        ("exits", "exits = { malmo = { country = 1 } }", "a table of lists of strings"),
        ("owned_only", 'owned_only = "yes"', "true or false, without quotes"),
        ("host_exits", "host_exits = { pl = 1 }", "a table of strings"),
    ])
    def test_named_exits_of_the_wrong_type_are_refused_not_dropped(self, tmp_path, name, written, wants):
        self._stack(tmp_path)
        config = self._config(tmp_path)
        config.write_text(config.read_text() + f"\n[vpn]\n{written}\n")
        with pytest.raises(setup_wizard.SetupError, match=rf"\[vpn\] {name} .* not {wants}"):
            self._rerun(tmp_path)

    def test_another_provider_is_refused_while_there_are_named_exits(self, tmp_path):
        """Dropped, their sites would be read directly and nothing would say so."""
        a = ContainerAnswers(user_id="alice", **{**_MULLVAD, "vpn_provider": "nordvpn"}, **self._EXITS)
        errors = setup_wizard.validate_container_answers(a)
        assert [e.field for e in errors] == ["vpn_provider"]
        assert "exits" in errors[0].message and "mullvad" in errors[0].message
        a.vpn_provider = "mullvad"
        assert setup_wizard.validate_container_answers(a) == []

    def test_a_web_rerun_carries_it_without_asking(self, tmp_path):
        self._stack(tmp_path, **_MULLVAD, **self._EXITS, vpn_preshared_key=_VPN_PSK)
        before = _written(tmp_path)
        prior = setup_wizard.prior_answers(tmp_path / "data", tmp_path / "vm")
        a = setup_wizard.answers_from_payload(setup_wizard.payload_from_answers(prior), base=prior)
        setup_wizard.write_container_setup(
            a, data_dir=tmp_path / "data", vm_dir=tmp_path / "vm", out=lambda *_: None,
        )
        assert _written(tmp_path) == before

    def test_the_parser_has_every_flag_and_none_for_a_key(self, monkeypatch):
        from istota import cli

        seen = []
        monkeypatch.setattr(setup_wizard, "run_setup", lambda args, **_kw: seen.append(args) or 0)
        argv = ["istota", "setup", "--yes", "--vpn-provider", "custom", "--vpn-address", "a",
                "--vpn-endpoint", "e", "--vpn-public-key", "p", "--vpn-when-down", "block"]
        for name in ("use", "host", "direct-host", "country", "city", "relay"):
            argv += [f"--vpn-{name}", "one", f"--vpn-{name}", "two"]
        monkeypatch.setattr(sys, "argv", argv)
        try:
            cli.main()
        except SystemExit as exc:
            assert not exc.code
        assert seen[0].vpn_provider == "custom" and seen[0].vpn_relay == ["one", "two"]
        assert seen[0].no_vpn is False
        assert {n for n in vars(seen[0]) if "vpn" in n} == {
            "vpn_provider", "vpn_address", "vpn_endpoint", "vpn_public_key", "no_vpn",
            "vpn_use", "vpn_when_down", "vpn_host", "vpn_direct_host", "vpn_country", "vpn_city", "vpn_relay",
        }


class TestTheBrowserPrompt:
    """Decided 2026-10-12: the browser is on by default in the interactive
    wizard; a `--yes` run without `--profile` still runs without it."""

    def test_enter_at_the_browser_prompt_runs_it(self, tmp_path, _no_credentials_in_env):
        prompts: list[str] = []

        def answer(prompt: str) -> str:
            prompts.append(prompt)
            return "carol" if "user id" in prompt else ""

        a = setup_wizard.collect_container_answers(
            _args(tmp_path, yes=False, user=None, brain=None, native_model=None),
            input_fn=answer, out=lambda *_: None, getpass_fn=lambda _prompt: "",
        )

        assert any("browser container? [Y/n]" in p for p in prompts)
        assert a.profiles == ("browser",)

    def test_a_yes_run_without_a_profile_has_no_browser(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        a = setup_wizard.collect_container_answers(
            _args(tmp_path), input_fn=input, out=lambda *_: None, getpass_fn=None,
        )
        assert a.profiles == ()


class TestTheSenderCheck:
    """ISSUE-746: setup asks for the mail server's authserv-id. A value reads
    the server's verdict; without one, mail from a user's own address is held
    (#1412, `tests/test_new_install_sender_match.py`)."""

    _EMAIL = {"email": True, "imap_host": "imap.example.test", "imap_user": "zed@example.test"}

    def _written(self, tmp_path, monkeypatch, a: ContainerAnswers):
        return _load(tmp_path, render_container_config(a, inline_credentials=True), monkeypatch)

    def test_an_authserv_id_turns_on_verify(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        a = setup_wizard.collect_container_answers(
            _args(tmp_path, **self._EMAIL, authserv_id=" mx.example.test "),
            input_fn=input, out=lambda *_: None, getpass_fn=None,
        )

        config = self._written(tmp_path, monkeypatch, a)

        assert config.email.authserv_id == "mx.example.test"
        assert config.email.confirm_sender_match == "verify"
        assert config.email.dmarc_canary_warn_on_missing is True

    def test_no_authserv_id_holds_mail_from_the_users_own_address(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        a = setup_wizard.collect_container_answers(
            _args(tmp_path, **self._EMAIL), input_fn=input, out=lambda *_: None, getpass_fn=None,
        )

        written = tomllib.loads(render_container_config(a, inline_credentials=True))["email"]
        config = self._written(tmp_path, monkeypatch, a)

        assert "authserv_id" not in written
        assert config.email.confirm_sender_match == "gate"
        assert config.email.dmarc_canary_warn_on_missing is False

    def test_it_is_not_written_without_email(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")
        a = setup_wizard.collect_container_answers(
            _args(tmp_path, authserv_id="mx.example.test"),
            input_fn=input, out=lambda *_: None, getpass_fn=None,
        )
        assert a.authserv_id == ""
        assert tomllib.loads(render_container_config(a, inline_credentials=True))["email"] == {"enabled": False}

    def test_the_question_says_what_it_is_and_where_to_find_it(self, tmp_path, _no_credentials_in_env):
        prompts: list[str] = []
        said: list[str] = []

        def answer(prompt: str) -> str:
            prompts.append(prompt)
            if "user id" in prompt:
                return "carol"
            if "Enable email" in prompt:
                return "y"
            if "authserv-id" in prompt:
                return "mx.example.test"
            return ""

        a = setup_wizard.collect_container_answers(
            _args(tmp_path, yes=False, user=None, brain=None, native_model=None),
            input_fn=answer, out=said.append, getpass_fn=lambda _prompt: "",
        )

        assert a.authserv_id == "mx.example.test"
        explanation = "\n".join(said)
        assert "Authentication-Results" in explanation
        assert "before the first semicolon" in explanation
        assert "raw" in explanation and "source" in explanation
        assert "From:" in explanation

    def test_the_web_payload_carries_it_with_email_only(self, _no_credentials_in_env):
        on = setup_wizard.answers_from_payload({
            **_WEB_BASE, "email_enabled": True, "imap_host": "imap.example.test",
            "authserv_id": " mx.example.test ",
        })
        off = setup_wizard.answers_from_payload({**_WEB_BASE, "authserv_id": "mx.example.test"})

        assert on.authserv_id == "mx.example.test"
        assert off.authserv_id == ""


class TestThePrompts:
    """The terminal wizard's prompt helpers, which the container half kept when
    the standalone half went."""

    def test_yes_no_empty_takes_the_default(self):
        assert setup_wizard._ask_yes_no(lambda _p: "", "Q?", True) is True
        assert setup_wizard._ask_yes_no(lambda _p: "", "Q?", False) is False

    def test_yes_no_re_asks_rather_than_reading_as_no(self):
        """On a default-Yes prompt a typo used to flip *away* from the `[Y/n]`
        just printed and disable a module durably."""
        answers = iter(["yeah", "1", "y"])
        said: list[str] = []
        assert setup_wizard._ask_yes_no(lambda _p: next(answers), "Q?", True, out=said.append) is True
        assert any("answer y or n" in line for line in said)

    def test_yes_no_is_bounded_and_falls_back_to_the_default(self):
        calls: list[str] = []

        def ask(prompt):
            calls.append(prompt)
            return "maybe"

        assert setup_wizard._ask_yes_no(ask, "Q?", True) is True
        assert len(calls) == 3

    def test_port_re_asks_on_a_non_number_and_out_of_range(self):
        answers = iter(["me@example.test", "70000", "9000"])
        said: list[str] = []
        assert setup_wizard._ask_port(lambda _p: next(answers), "Port", 8080, out=said.append) == 9000
        assert any("whole number" in line for line in said)
        assert any("not a usable port" in line for line in said)

    def test_port_gives_up_on_the_default_rather_than_looping(self):
        assert setup_wizard._ask_port(lambda _p: "nope", "Port", 8080) == 8080


class TestTheModuleQuestions:
    """``_collect_modules`` on the container path: an unavailable module is
    left alone, and an explicit flag beats unavailability."""

    def _collect(self, monkeypatch, *, interactive, **flags):
        monkeypatch.setattr("istota.modules.module_available", lambda name: name != "money")
        asked: list[str] = []
        out: list[str] = []
        a = ContainerAnswers()
        args = SimpleNamespace(**{
            f"no_{m}": flags.get(f"no_{m}", False)
            for m in ("money", "health", "feeds", "briefings")
        })

        def input_fn(prompt):
            asked.append(prompt)
            return ""

        setup_wizard._collect_modules(
            a, args, interactive=interactive, input_fn=input_fn, out=out.append,
        )
        return a, asked, out

    def test_an_unavailable_module_is_neither_asked_about_nor_recorded(self, monkeypatch):
        """Recording it as disabled would turn a missing extra into a stored
        decision that outlives installing it."""
        a, asked, out = self._collect(monkeypatch, interactive=True)
        assert not any("money module" in p for p in asked)
        assert any("health module" in p for p in asked)
        assert a.money_enabled is True
        assert any("money module's optional dependencies" in line for line in out)

    def test_an_explicit_flag_still_wins_over_unavailability(self, monkeypatch):
        a, _, _ = self._collect(monkeypatch, interactive=False, no_money=True)
        assert a.money_enabled is False


class TestTheAdminsFile:
    """``_ensure_admins_file`` only ever creates, and asks the reader."""

    def test_an_existing_file_not_naming_the_user_is_never_widened(self, tmp_path):
        path = tmp_path / "admins"
        existing = "# hand-edited\nbob\n"
        path.write_text(existing)
        out: list[str] = []
        setup_wizard._ensure_admins_file(path, "alice", out=out.append)
        assert path.read_text() == existing
        # Refusing silently would lock the user out with no way to know why.
        assert any("does not name 'alice'" in line for line in out)

    def test_the_membership_test_is_load_admin_users(self, tmp_path):
        """Writer and reader must not drift on what a line means."""
        path = tmp_path / "admins"
        existing = "# owner\n\n  alice  \n"
        path.write_text(existing)
        out: list[str] = []
        setup_wizard._ensure_admins_file(path, "alice", out=out.append)
        assert path.read_text() == existing
        assert out == []

    def test_a_missing_file_is_created_naming_the_user(self, tmp_path):
        from istota.config import load_admin_users

        path = tmp_path / "admins"
        setup_wizard._ensure_admins_file(path, "alice", out=lambda *_: None)
        assert load_admin_users(str(path)) == {"alice"}


class TestTheRerunSnapshot:
    """`istota setup --snapshot` / `--restore`: what an abandoned web re-run
    puts back. uid 10001's work, since root acts on nothing under config/ or
    secrets/."""

    @pytest.fixture
    def stack(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        setup_wizard.write_container_setup(
            ContainerAnswers(user_id="alice", **_FIRST_RUNS[0][1]),
            data_dir=tmp_path / "data", vm_dir=tmp_path / "vm", out=lambda *_: None,
        )
        return tmp_path

    @staticmethod
    def _what_restore_covers(tmp_path: Path) -> dict[str, bytes]:
        config = tmp_path / "data" / "config"
        files = {
            name: (config / name).read_bytes()
            for name in ("config.toml", "managed.json") if (config / name).exists()
        }
        for path in sorted((tmp_path / "vm" / "secrets").iterdir()):
            files[f"secrets/{path.name}"] = path.read_bytes()
        return files

    @staticmethod
    def _run(tmp_path: Path, **kw) -> int:
        args = SimpleNamespace(
            shape="container", vm_dir=str(tmp_path / "vm"), data_dir=str(tmp_path / "data"), **kw,
        )
        return setup_wizard.run_setup(args, out=lambda *_: None)

    def test_a_round_trip_puts_back_what_a_finish_changed(self, stack):
        snapshot = stack / "data" / "config" / ".setup-rerun"
        before = self._what_restore_covers(stack)

        assert self._run(stack, snapshot=str(snapshot)) == 0
        assert _mode(snapshot) == 0o700
        assert all(_mode(p) == 0o600 for p in snapshot.rglob("*") if p.is_file())

        config = stack / "data" / "config" / "config.toml"
        config.write_text('bot_name = "changed"\n')
        (stack / "data" / "config" / "managed.json").write_text("{}\n")
        secrets_dir = stack / "vm" / "secrets"
        (secrets_dir / "istota_brain_native_api_key").unlink()
        setup_wizard._write_secret_file(secrets_dir / "istota_email_imap_password", "new")
        setup_wizard._write_secret_file(secrets_dir / "something_new", "extra")

        assert self._run(stack, restore=str(snapshot)) == 0

        assert self._what_restore_covers(stack) == before
        assert not (secrets_dir / "something_new").exists()
        assert _mode(config) == 0o600
        assert _mode(secrets_dir / "istota_brain_native_api_key") == 0o400
        assert not snapshot.exists()

    def test_a_managed_file_the_snapshot_lacks_is_removed(self, stack):
        managed = stack / "data" / "config" / "managed.json"
        managed.unlink()
        snapshot = stack / "data" / "config" / ".setup-rerun"
        setup_wizard.snapshot_for_rerun(snapshot, stack / "data", stack / "vm" / "secrets")
        managed.write_text("{}\n")

        setup_wizard.restore_rerun_snapshot(snapshot, stack / "data", stack / "vm" / "secrets")

        assert not managed.exists()

    @pytest.mark.parametrize("linked", ["secrets/istota_caldav_password", "config.toml"])
    def test_a_link_is_refused_and_nothing_is_taken(self, stack, linked):
        target = stack / "elsewhere"
        target.write_text("not setup's\n")
        path = (stack / "vm" / linked) if linked.startswith("secrets/") else (stack / "data" / "config" / linked)
        path.unlink()
        path.symlink_to(target)
        snapshot = stack / "data" / "config" / ".setup-rerun"

        with pytest.raises(setup_wizard.SetupError, match="link"):
            setup_wizard.snapshot_for_rerun(snapshot, stack / "data", stack / "vm" / "secrets")
        assert not snapshot.exists()
        assert [p.name for p in snapshot.parent.iterdir() if p.name.startswith(".setup-rerun")] == []

    def test_an_earlier_snapshot_is_not_overwritten(self, stack):
        snapshot = stack / "data" / "config" / ".setup-rerun"
        setup_wizard.snapshot_for_rerun(snapshot, stack / "data", stack / "vm" / "secrets")
        kept = (snapshot / "config.toml").read_bytes()
        (stack / "data" / "config" / "config.toml").write_text('bot_name = "half-written"\n')

        with pytest.raises(setup_wizard.SetupError, match="--restore"):
            setup_wizard.snapshot_for_rerun(snapshot, stack / "data", stack / "vm" / "secrets")
        assert (snapshot / "config.toml").read_bytes() == kept

    def test_restore_refuses_a_directory_that_is_not_a_snapshot(self, stack):
        empty = stack / "data" / "config" / ".setup-rerun"
        empty.mkdir()
        before = self._what_restore_covers(stack)

        with pytest.raises(setup_wizard.SetupError, match="snapshot"):
            setup_wizard.restore_rerun_snapshot(empty, stack / "data", stack / "vm" / "secrets")
        assert self._what_restore_covers(stack) == before

    def test_the_cli_parses_both_flags(self, stack, monkeypatch, capsys):
        from istota import cli

        snapshot = stack / "data" / "config" / ".setup-rerun"
        for flag in ("--snapshot", "--restore"):
            monkeypatch.setattr("sys.argv", [
                "istota", "setup", flag, str(snapshot),
                "--vm-dir", str(stack / "vm"), "--data-dir", str(stack / "data"),
            ])
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
            assert excinfo.value.code == 0, capsys.readouterr().err
        assert not snapshot.exists()

    def test_both_at_once_is_refused(self, stack):
        snapshot = str(stack / "snap")
        with pytest.raises(setup_wizard.SetupError, match="--snapshot"):
            self._run(stack, snapshot=snapshot, restore=snapshot)


class TestAnInstallMovedIntoTheApp:
    """`istota setup --desktop-app`: a local install moved into the Mac app
    (`restore` or `import-standalone` with `--appliance`) gets what a new app
    install's setup writes, added to what is there: host.env's
    ISTOTA_DESKTOP_APP, the session-cookie value `stack_env_values` derives for
    local ingress, and `local_code` in `[web] auth`, written through apply's
    config planner. Everything else in the three files is kept."""

    ANSWERS = dict(user_id="alice", hostname="localhost:8181", ingress="local", host_folder=True,
                   brain_kind="native", native_base_url="https://llm.example.test/v1",
                   native_model="model-x", native_api_key="native-key")

    @pytest.fixture
    def stack(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        setup_wizard.write_container_setup(
            ContainerAnswers(**self.ANSWERS), data_dir=tmp_path / "data", vm_dir=tmp_path / "vm",
            out=lambda *_: None,
        )
        env = tmp_path / "vm" / ".env"
        # A command-line install set up before local ingress wrote 1, and a line of the operator's.
        env.write_text(env.read_text().replace("ISTOTA_WEB_INSECURE_COOKIES=1", "ISTOTA_WEB_INSECURE_COOKIES=0")
                       + "BROWSER_MEM_LIMIT=2g\n")
        host = tmp_path / "vm" / "host.env"
        host.write_text(host.read_text() + "HOST_LOOPBACK_ALLOW=11434\n")
        self._user(tmp_path, "alice", identity=True)
        return tmp_path

    @staticmethod
    def _user(tmp_path: Path, user_id: str, *, identity: bool) -> None:
        from istota import db, user_profiles
        from istota.webui import auth as web_auth
        db_path = tmp_path / "data" / "db" / "istota.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db.init_db(db_path)
        user_profiles.ensure_profile(db_path, user_id)
        if identity:
            web_auth.upsert_identity(db_path, user_id, f"{user_id}@example.com")

    @staticmethod
    def _run(tmp_path: Path, out=None) -> int:
        args = SimpleNamespace(shape="container", vm_dir=str(tmp_path / "vm"),
                               data_dir=str(tmp_path / "data"), desktop_app=True)
        return setup_wizard.run_setup(args, out=out or (lambda *_: None))

    @staticmethod
    def _config(tmp_path: Path) -> Path:
        return tmp_path / "data" / "config" / "config.toml"

    def test_it_gets_what_a_new_app_install_has(self, stack, monkeypatch):
        assert self._run(stack) == 0
        new_install = ContainerAnswers(**self.ANSWERS, desktop_app=True)
        loaded = _load(stack, self._config(stack).read_text(), monkeypatch)
        assert loaded.web.auth == new_install.web_auth == ["local_code", "email"]
        assert setup_wizard.desktop_app(stack / "vm")
        env = _env((stack / "vm" / ".env").read_text())
        assert env["ISTOTA_WEB_INSECURE_COOKIES"] == setup_wizard.stack_env_values(new_install)[
            "ISTOTA_WEB_INSECURE_COOKIES"] == "1"
        assert env["BROWSER_MEM_LIMIT"] == "2g"
        host = _env((stack / "vm" / "host.env").read_text())
        assert host["HOST_LOOPBACK_ALLOW"] == "11434" and host["INGRESS"] == "local"
        assert list(self._config(stack).parent.glob("config.toml.bak.*")), "the old config was not kept"

    def test_a_setting_setup_does_not_own_is_kept(self, stack, monkeypatch):
        config = self._config(stack)
        config.write_text(config.read_text() + "\n[briefings]\nnewsletter_max_links_per_source = 7\n")
        assert self._run(stack) == 0
        loaded = _load(stack, config.read_text(), monkeypatch)
        assert loaded.briefings.newsletter_max_links_per_source == 7
        assert loaded.web.auth == ["local_code", "email"]

    @pytest.mark.parametrize("tunnel", ['tunnel = "cloudflare"\n', ""])
    def test_a_public_address_comes_along(self, stack, monkeypatch, tunnel):
        config = self._config(stack)
        config.write_text(config.read_text().replace(
            "[site]\n", f'[site]\npublic_hostname = "istota.example.com"\n{tunnel}'))
        assert self._run(stack) == 0
        loaded = _load(stack, config.read_text(), monkeypatch)
        assert loaded.web.auth == ["local_code", "email"]
        assert (loaded.site.hostname, loaded.site.public_hostname, loaded.site.tunnel) == (
            "localhost:8181", "istota.example.com", "cloudflare" if tunnel else "")

    def test_it_does_not_make_the_config_a_plans(self, stack):
        """The edit leaves the line saying who wrote the file (#1371)."""
        first = self._config(stack).read_text().splitlines()[0]
        assert "written once by `istota setup`" in first
        assert self._run(stack) == 0
        assert self._config(stack).read_text().splitlines()[0] == first

    def test_a_second_run_changes_nothing(self, stack):
        assert self._run(stack) == 0
        files = [self._config(stack), stack / "vm" / ".env", stack / "vm" / "host.env"]
        before = [path.read_bytes() for path in files]
        backups = sorted(self._config(stack).parent.glob("config.toml.bak.*"))
        assert self._run(stack) == 0
        assert [path.read_bytes() for path in files] == before
        assert sorted(self._config(stack).parent.glob("config.toml.bak.*")) == backups

    def test_a_config_that_cannot_take_codes_keeps_its_login(self, stack):
        """A hostname the codes are refused for: the config stays as it was and
        says why; the env files still change, since neither needs the codes."""
        config = self._config(stack)
        config.write_text(config.read_text().replace('"localhost:8181"', '"bot.example.test"'))
        before = config.read_bytes()
        said: list[str] = []
        assert self._run(stack, out=said.append) == 0
        assert config.read_bytes() == before
        assert any("login codes" in line for line in said), said
        assert setup_wizard.desktop_app(stack / "vm")
        assert _env((stack / "vm" / ".env").read_text())["ISTOTA_WEB_INSECURE_COOKIES"] == "1"

    @staticmethod
    def _forwarding(stack: Path, port: str) -> None:
        host = stack / "vm" / "host.env"
        host.write_text(host.read_text() + f"LOCAL_FORWARD_PORT={port}\n")

    @pytest.mark.parametrize("hostname", ["localhost", "localhost:8181"])
    def test_a_localhost_hostname_takes_the_forwarded_port(self, stack, monkeypatch, hostname):
        """An older install's `[site] hostname` is a bare `localhost`, or names
        a port other than the one Lima forwards; the app opens the forwarded
        one, so that is the address the codes are for."""
        config = self._config(stack)
        config.write_text(config.read_text().replace('"localhost:8181"', f'"{hostname}"'))
        self._forwarding(stack, "8080")
        assert self._run(stack) == 0
        loaded = _load(stack, config.read_text(), monkeypatch)
        assert loaded.site.hostname == "localhost:8080"
        assert loaded.web.auth == ["local_code", "email"]

    def test_a_bare_localhost_with_no_forwarded_port_says_why(self, stack):
        config = self._config(stack)
        config.write_text(config.read_text().replace('"localhost:8181"', '"localhost"'))
        before = config.read_bytes()
        said: list[str] = []
        assert self._run(stack, out=said.append) == 0
        assert config.read_bytes() == before
        assert any("Not turning on the app's login codes" in line and "hostname" in line for line in said), said

    def test_a_hostname_that_is_not_localhost_says_why(self, stack):
        config = self._config(stack)
        config.write_text(config.read_text().replace('"localhost:8181"', '"bot.example.test"'))
        self._forwarding(stack, "8080")
        said: list[str] = []
        assert self._run(stack, out=said.append) == 0
        assert any("bot.example.test" in line and "hostname" in line for line in said), said
        assert "bot.example.test" in config.read_text()

    @pytest.mark.parametrize("case", ["no database", "two users", "no web identity"])
    def test_codes_wait_for_one_user_with_a_web_identity(self, stack, case):
        """`istota web login-code` with no --user signs in the one user with a
        profile, through their web identity; without one, codes would only
        fail, so the config keeps its login and says why."""
        if case == "no database":
            (stack / "data" / "db" / "istota.db").unlink()
        elif case == "two users":
            self._user(stack, "bob", identity=True)
        else:
            from istota import db
            with db.get_db(stack / "data" / "db" / "istota.db") as conn:
                conn.execute("DELETE FROM web_auth_identities")
        config = self._config(stack)
        before = config.read_bytes()
        said: list[str] = []
        assert self._run(stack, out=said.append) == 0
        assert config.read_bytes() == before
        assert any("Not turning on the app's login codes" in line for line in said), said
        assert setup_wizard.desktop_app(stack / "vm")

    def test_no_login_stays_no_login(self, stack):
        config = self._config(stack)
        config.write_text(re.sub(r"(?m)^auth = .*$", 'auth = ["none"]', config.read_text()))
        before = config.read_bytes()
        said: list[str] = []
        assert self._run(stack, out=said.append) == 0
        assert config.read_bytes() == before
        assert any("login codes" in line for line in said), said

    def test_only_a_local_install_is_the_apps(self, stack):
        host = stack / "vm" / "host.env"
        host.write_text(host.read_text().replace("INGRESS=local", "INGRESS=direct"))
        files = [self._config(stack), stack / "vm" / ".env", host]
        before = [path.read_bytes() for path in files]
        with pytest.raises(setup_wizard.SetupError, match="local"):
            self._run(stack)
        assert [path.read_bytes() for path in files] == before

    def test_without_a_config_there_is_nothing_to_move(self, stack):
        self._config(stack).unlink()
        with pytest.raises(setup_wizard.SetupError, match="config.toml"):
            self._run(stack)


class TestMovingTheLocalPort:
    """`istota setup --forwarded-port N`: the Mac's `set-port` (#1363). The
    port moves in config.toml, `.env` and host.env, and nothing else does."""

    ANSWERS = dict(user_id="alice", hostname="localhost:8181", ingress="local", host_folder=True,
                   brain_kind="native", native_base_url="https://llm.example.test/v1",
                   native_model="model-x", native_api_key="native-key")

    @pytest.fixture
    def stack(self, tmp_path, monkeypatch, _no_credentials_in_env):
        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        self._write(tmp_path)
        return tmp_path

    def _write(self, root: Path, **answers) -> None:
        setup_wizard.write_container_setup(
            ContainerAnswers(**{**self.ANSWERS, **answers}), data_dir=root / "data", vm_dir=root / "vm",
            out=lambda *_: None,
        )
        env = root / "vm" / ".env"
        env.write_text(env.read_text() + "BROWSER_MEM_LIMIT=2g\n")
        host = root / "vm" / "host.env"
        host.write_text(host.read_text() + "HOST_LOOPBACK_ALLOW=11434\nLOCAL_FORWARD_PORT=8181\n")

    @staticmethod
    def _files(root: Path) -> list[Path]:
        return [root / "data" / "config" / "config.toml", root / "vm" / ".env", root / "vm" / "host.env"]

    @staticmethod
    def _run(root: Path, port: int = 8282, *, out=lambda *_: None, **extra) -> int:
        args = SimpleNamespace(shape="container", vm_dir=str(root / "vm"), data_dir=str(root / "data"),
                               forwarded_port=port, **extra)
        return setup_wizard.run_setup(args, out=out)

    @pytest.mark.parametrize("site", [
        {"public_hostname": "istota.example.com"},
        {"public_hostname": "istota.example.com", "tunnel": "cloudflare"},
        {},
    ])
    def test_a_public_address_stays_and_a_front_is_told_its_new_target(self, stack, site):
        """The tunnel reaches nginx inside the stack, so only a front the
        person runs has anything to change."""
        config = self._files(stack)[0]
        config.write_text(config.read_text().replace(
            "[site]\n", "[site]\n" + "".join(f'{key} = "{value}"\n' for key, value in site.items())))
        said: list[str] = []
        assert self._run(stack, out=said.append) == 0
        assert tomllib.loads(config.read_text())["site"] == {"hostname": "localhost:8282", **site}
        front = [line for line in said if "istota.example.com" in line]
        if site and "tunnel" not in site:
            assert len(front) == 1 and "http://127.0.0.1:8282" in front[0], said
        else:
            assert front == []

    def test_only_the_port_moves(self, stack):
        config, env, host = self._files(stack)
        config.write_text(
            config.read_text().replace('hostname = "localhost:8181"',
                                       'hostname = "localhost:8181"\nother = "kept"')
            + "\n[briefings]\nnewsletter_max_links_per_source = 7\n"
        )
        document = tomllib.loads(config.read_text())
        old_env, old_host = _env(env.read_text()), _env(host.read_text())
        others = {path: path.read_bytes() for path in stack.rglob("*")
                  if path.is_file() and path not in self._files(stack)}

        assert self._run(stack) == 0

        document["site"]["hostname"] = "localhost:8282"
        assert tomllib.loads(config.read_text()) == document
        assert config.read_text().startswith("# Istota configuration, written once by `istota setup`")
        fresh = setup_wizard.stack_env_values(ContainerAnswers(**{**self.ANSWERS, "hostname": "localhost:8282"}))
        assert _env(env.read_text()) == {**old_env, "DOMAIN": fresh["DOMAIN"],
                                         "NGINX_PUBLISH": fresh["NGINX_PUBLISH"]}
        assert fresh["NGINX_PUBLISH"] == "127.0.0.1:8282:80"
        assert _env(host.read_text()) == {**old_host, "DOMAIN": fresh["DOMAIN"], "LOCAL_FORWARD_PORT": "8282"}
        assert {path: path.read_bytes() for path in others} == others
        backup = list(config.parent.glob("config.toml.bak.*"))
        assert len(backup) == 1 and 'hostname = "localhost:8181"' in backup[0].read_text()

    def test_a_value_the_loader_only_warns_about_does_not_stop_it(self, stack):
        """The daemon runs on such a config, so moving its port must work."""
        config = self._files(stack)[0]
        config.write_text(config.read_text().replace("[scheduler]", '[scheduler]\npoll_interval = "often"', 1))
        assert 'poll_interval = "often"' in config.read_text()
        assert self._run(stack) == 0
        document = tomllib.loads(config.read_text())
        assert document["site"]["hostname"] == "localhost:8282"
        assert document["scheduler"]["poll_interval"] == "often"

    @pytest.mark.parametrize(("uri", "moved"), [
        ("http://localhost:8181/istota/callback", "http://localhost:8282/istota/callback"),
        ("http://127.0.0.1:8181/istota/callback", "http://127.0.0.1:8282/istota/callback"),
        ("https://bot.example.test/istota/callback", "https://bot.example.test/istota/callback"),
    ])
    def test_a_nextcloud_redirect_at_this_install_moves_and_another_stays(self, stack, uri, moved):
        config = self._files(stack)[0]
        document = tomllib.loads(config.read_text())
        document["web"]["oauth2_redirect_uri"] = uri
        header = apply.setup_config_header(inline_credentials=False)
        config.write_text(apply.render_config(document, header=header))
        assert self._run(stack) == 0
        text = config.read_text()
        assert tomllib.loads(text)["web"]["oauth2_redirect_uri"] == moved
        assert text.split("\n", 1)[0] == header.split("\n", 1)[0]

    def test_a_second_run_changes_nothing(self, stack):
        assert self._run(stack) == 0
        before = {path: path.read_bytes() for path in stack.rglob("*") if path.is_file()}
        assert self._run(stack) == 0
        assert {path: path.read_bytes() for path in stack.rglob("*") if path.is_file()} == before

    @pytest.mark.parametrize("case", ["other ingress", "no config", "broken config", "force", "port 0"])
    def test_a_refusal_changes_nothing(self, stack, case):
        config, _env_path, host = self._files(stack)
        extra, port = {}, 8282
        if case == "other ingress":
            host.write_text(host.read_text().replace("INGRESS=local", "INGRESS=proxied"))
        elif case == "no config":
            config.unlink()
        elif case == "broken config":
            config.write_text("not toml [")
        elif case == "force":
            extra = {"force": True}
        else:
            port = 0
        before = {path: path.read_bytes() for path in stack.rglob("*") if path.is_file()}
        with pytest.raises(setup_wizard.SetupError):
            self._run(stack, port, **extra)
        assert {path: path.read_bytes() for path in stack.rglob("*") if path.is_file()} == before


class TestThePublicAddress:
    """`istota setup --public-address NAME`: `istota-stack public-address` (spec:
    public-address). Two keys of `[site]` change and nothing else does."""

    NAME = "istota.example.com"
    ANSWERS = TestMovingTheLocalPort.ANSWERS
    NEXTCLOUD = dict(auth=["nextcloud"], oauth2_client_id="client", oauth2_issuer="https://cloud.example.org")

    @pytest.fixture
    def stack(self, tmp_path, monkeypatch, _no_credentials_in_env):
        from istota.webui import auth as web_auth

        monkeypatch.delenv("ISTOTA_SETUP_SHAPE", raising=False)
        setup_wizard.write_container_setup(
            ContainerAnswers(**self.ANSWERS), data_dir=tmp_path / "data", vm_dir=tmp_path / "vm",
            out=lambda *_: None,
        )
        TestAnInstallMovedIntoTheApp._user(tmp_path, "alice", identity=True)
        web_auth.set_password(self._db(tmp_path), "alice", "a long enough passphrase")
        return tmp_path

    @staticmethod
    def _db(root: Path) -> Path:
        return root / "data" / "db" / "istota.db"

    @staticmethod
    def _config(root: Path) -> Path:
        return root / "data" / "config" / "config.toml"

    def _edit(self, root: Path, **tables: dict) -> None:
        document = tomllib.loads(self._config(root).read_text())
        for table, values in tables.items():
            document.setdefault(table, {}).update(values)
        self._config(root).write_text(apply.render_config(document, header="# mine\n"))

    def _run(self, root: Path, name: str | None = NAME, front: str | None = "cloudflare", *, off=False,
             **extra) -> tuple[int, str]:
        lines: list[str] = []
        args = SimpleNamespace(shape="container", vm_dir=str(root / "vm"), data_dir=str(root / "data"),
                               public_address=None if off else name, public_front=None if off else front,
                               no_public_address=off, **extra)
        return setup_wizard.run_setup(args, out=lines.append), "\n".join(lines)

    def _refused(self, root: Path, *args, **kwargs) -> str:
        before = {path: path.read_bytes() for path in root.rglob("*.toml*")}
        with pytest.raises(setup_wizard.SetupRefusal) as raised:
            self._run(root, *args, **kwargs)
        assert {path: path.read_bytes() for path in root.rglob("*.toml*")} == before
        assert raised.value.exit_code == 78
        return str(raised.value)

    def test_two_keys_change_and_the_rest_and_the_comment_stay(self, stack):
        config = self._config(stack)
        config.write_text(config.read_text() + "\n[briefings]\nnewsletter_max_links_per_source = 7\n")
        before, document = config.read_text(), tomllib.loads(config.read_text())
        others = {path: path.read_bytes() for path in (stack / "vm").rglob("*") if path.is_file()}

        assert self._run(stack)[0] == setup_wizard.PUBLIC_ADDRESS_CHANGED == 3

        document["site"].update(public_hostname=self.NAME, tunnel="cloudflare")
        assert tomllib.loads(config.read_text()) == document
        assert config.read_text().splitlines()[0] == before.splitlines()[0]
        assert {path: path.read_bytes() for path in others} == others
        assert [path.read_text() for path in config.parent.glob("config.toml.bak.*")] == [before]
        assert self._run(stack)[0] == 0
        assert len(list(config.parent.glob("config.toml.bak.*"))) == 1

        assert self._run(stack, front="proxy")[0] == 3
        del document["site"]["tunnel"]
        assert tomllib.loads(config.read_text()) == document

        assert self._run(stack, off=True)[0] == 3
        assert tomllib.loads(config.read_text()) == tomllib.loads(before)
        assert self._run(stack, off=True) == (0, "")

    def test_a_name_is_kept_in_lower_case(self, stack):
        assert self._run(stack, "Istota.Example.COM")[0] == 3
        assert tomllib.loads(self._config(stack).read_text())["site"]["public_hostname"] == self.NAME

    def test_what_a_tunnel_needs_next(self, stack):
        said = self._run(stack)[1]
        assert self.NAME in said and "http://istota:8080" in said
        assert "callback" not in said

    def test_what_a_front_of_their_own_has_to_do(self, stack):
        said = self._run(stack, front="proxy")[1]
        for needed in ("http://127.0.0.1:8181", "Host header", "X-Forwarded-For", "X-Forwarded-Proto", "Terminate TLS"):
            assert needed in said, said

    @pytest.mark.parametrize("front", ["cloudflare", "proxy"])
    def test_the_nextcloud_client_needs_the_names_redirect(self, stack, front):
        self._edit(stack, web=self.NEXTCLOUD)
        assert f"https://{self.NAME}/istota/callback" in self._run(stack, front=front)[1]

    @pytest.mark.parametrize("name", ["istota", "https://istota.example.com", "istota.example.com:443", "10.0.0.1", "a.localhost"])
    def test_a_name_that_is_none(self, stack, name):
        self._refused(stack, name)

    @pytest.mark.parametrize("ingress", ["direct", "proxied"])
    def test_an_install_with_an_address_of_its_own(self, stack, ingress):
        host = stack / "vm" / "host.env"
        host.write_text(host.read_text().replace("INGRESS=local", f"INGRESS={ingress}"))
        assert ingress in self._refused(stack)

    def test_a_config_whose_hostname_is_not_local(self, stack):
        self._edit(stack, site={"hostname": "istota.example.net"}, web={"auth": ["email"]})
        self._refused(stack)

    def test_nextclouds_own_name_with_folder_shares_on(self, stack):
        self._edit(stack, nextcloud={"url": f"https://{self.NAME}"}, sharing={"ocm": {"enabled": True}})
        self._refused(stack)
        assert self._run(stack, "bot.example.com")[0] == 3

    def test_a_config_that_does_not_load(self, stack):
        self._edit(stack, web={"auth": ["no such method"]})
        self._refused(stack)

    def test_a_name_in_the_file_that_is_wrong_can_be_corrected_or_removed(self, stack):
        self._edit(stack, site={"public_hostname": "https://wrong"})
        assert self._run(stack, off=True)[0] == 3
        self._edit(stack, site={"public_hostname": "https://wrong"})
        assert self._run(stack)[0] == 3

    # --- somebody has to be able to sign in from outside ---

    def test_nobody_has_a_password_and_no_mail_is_sent(self, stack):
        from istota.webui import auth as web_auth

        self._db(stack).unlink()
        TestAnInstallMovedIntoTheApp._user(stack, "alice", identity=True)
        assert "istota auth set-password alice" in self._refused(stack)
        # With mail on, a code or a link gets them in.
        self._edit(stack, email={
            "enabled": True, "imap_host": "imap.example.com", "smtp_host": "smtp.example.com",
            "imap_user": "bot@example.com", "bot_email": "bot@example.com"})
        assert self._run(stack)[0] == 3
        self._edit(stack, email={"enabled": False})
        web_auth.set_password(self._db(stack), "alice", "a long enough passphrase")
        assert self._run(stack, front="proxy")[0] == 3

    @pytest.mark.parametrize("gone", ["disabled", "no profile"])
    def test_an_account_that_cannot_sign_in_does_not_count(self, stack, gone):
        import sqlite3

        from istota.webui import auth as web_auth

        if gone == "disabled":
            web_auth.set_disabled(self._db(stack), "alice", True)
        else:
            with sqlite3.connect(self._db(stack)) as conn:
                conn.execute("DELETE FROM user_profiles")
        assert "istota auth add" in self._refused(stack)

    def test_only_the_local_codes(self, stack):
        self._edit(stack, web={"auth": ["local_code"]})
        assert "email" in self._refused(stack)

    def test_nextcloud_sign_in_is_enough_when_it_is_set_up(self, stack):
        self._db(stack).unlink()
        self._edit(stack, web={**self.NEXTCLOUD, "oauth2_client_id": ""})
        self._refused(stack)
        self._edit(stack, web=self.NEXTCLOUD)
        assert self._run(stack)[0] == 3

    @pytest.mark.parametrize("state", ["absent", "not a database"])
    def test_accounts_that_cannot_be_read(self, stack, state):
        self._db(stack).unlink()
        if state != "absent":
            self._db(stack).write_text("SENTINEL" * 200)
        assert "could not be read" in self._refused(stack)
        assert self._db(stack).exists() == (state != "absent")

    @pytest.mark.parametrize("extra", [{"web": True}, {"force": True}])
    def test_it_goes_with_no_other_mode(self, stack, extra):
        with pytest.raises(setup_wizard.SetupError):
            self._run(stack, **extra)

    @pytest.mark.parametrize("args,code", [
        (["--public-address", NAME, "--public-front", "proxy"], 3), (["--no-public-address"], 0),
        (["--public-address", "istota", "--public-front", "proxy"], 78), (["--public-address", NAME], 1),
        (["--no-public-address", "--public-front", "proxy"], 1), (["--public-address", NAME, "--no-public-address"], 1),
        (["--public-front", "proxy"], 1),
    ])
    def test_the_cli_and_its_exit_codes(self, stack, monkeypatch, capsys, args, code):
        from istota import cli

        monkeypatch.setattr("sys.argv", ["istota", "setup", "--shape", "container", "--vm-dir", str(stack / "vm"),
                                         "--data-dir", str(stack / "data"), *args])
        with pytest.raises(SystemExit) as raised:
            cli.main()
        assert raised.value.code == code, capsys.readouterr().err


class TestTheSpeechModel:
    """`[transcription] model`, asked on both front ends and written only when it
    is not the code's default."""

    CUSTOM = "maker/some-gguf/some-Q8_0.gguf"

    @pytest.fixture(autouse=True)
    def _key(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "native-key")

    @staticmethod
    def _document(root: Path) -> dict:
        return tomllib.loads((root / "data" / "config" / "config.toml").read_text())

    def test_yes_takes_the_default_and_says_so(self, tmp_path):
        output = []
        setup_wizard.run_setup(_args(tmp_path), out=output.append)
        assert "transcription" not in self._document(tmp_path)
        said = " ".join(output)
        assert "Speech model: cohere-2b, 1.4 GB to download" in said and "--speech-model" in said

    def test_a_small_machine_starts_from_the_small_one(self, tmp_path, monkeypatch):
        monkeypatch.setattr("istota.skills.whisper.models.get_total_memory_gb", lambda: 3.8)
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        assert self._document(tmp_path)["transcription"] == {"model": "cohere-nano"}
        assert setup_wizard.answers_from_payload(_WEB_BASE).speech_model == "cohere-nano"

    def test_memory_that_cannot_be_read_changes_nothing(self, monkeypatch):
        def fails():
            raise OSError("no /proc")

        monkeypatch.setattr("istota.skills.whisper.models.get_total_memory_gb", fails)
        assert setup_wizard.suggested_speech_model() == ContainerAnswers().speech_model == Config().transcription.model

    @pytest.mark.parametrize(("flag", "written"), [
        ("off", ""), ("cohere-nano", "cohere-nano"), (CUSTOM, CUSTOM), ("cohere-2b", None),
    ])
    def test_the_flag(self, tmp_path, flag, written):
        setup_wizard.run_setup(_args(tmp_path, speech_model=flag), out=lambda *_: None)
        assert self._document(tmp_path).get("transcription") == (None if written is None else {"model": written})

    def test_a_name_that_is_not_one_is_refused_and_says_what_is(self, tmp_path):
        with pytest.raises(setup_wizard.SetupError, match="--speech-model.*cohere-2b, cohere-nano"):
            setup_wizard.run_setup(_args(tmp_path, speech_model="whisper-small"), out=lambda *_: None)

    @pytest.mark.parametrize("model", ["", "cohere-nano", CUSTOM])
    def test_a_rerun_keeps_it_byte_for_byte(self, tmp_path, monkeypatch, model):
        """On a machine that would suggest another one."""
        setup_wizard.run_setup(_args(tmp_path, speech_model=model or "off"), out=lambda *_: None)
        config = tmp_path / "data" / "config" / "config.toml"
        before = config.read_bytes()
        monkeypatch.setattr("istota.skills.whisper.models.get_total_memory_gb", lambda: 3.8)
        prior = setup_wizard.prior_answers(tmp_path / "data", tmp_path / "vm")
        assert prior.speech_model == model
        payload = setup_wizard.payload_from_answers(prior)
        assert payload["speech_model"] == model
        del payload["speech_model"]
        assert setup_wizard.answers_from_payload(payload, base=prior).speech_model == model
        setup_wizard.run_setup(_args(tmp_path, force=True), out=lambda *_: None)
        assert config.read_bytes() == before

    def test_a_rerun_reads_a_config_that_does_not_name_one(self, tmp_path, monkeypatch):
        setup_wizard.run_setup(_args(tmp_path), out=lambda *_: None)
        monkeypatch.setattr("istota.skills.whisper.models.get_total_memory_gb", lambda: 3.8)
        assert setup_wizard.prior_answers(tmp_path / "data", tmp_path / "vm").speech_model == "cohere-2b"

    @pytest.mark.parametrize(("typed", "answer"), [
        ("", "cohere-2b"), ("off", ""), ("cohere-nano", "cohere-nano"), (CUSTOM, CUSTOM),
    ])
    def test_the_terminal_question(self, typed, answer):
        a, output = ContainerAnswers(), []
        setup_wizard._collect_speech_model(
            a, lambda _name: None, input_fn=lambda _prompt: typed, out=output.append,
            interactive=True, first_run=True,
        )
        assert a.speech_model == answer
        said = " ".join(" ".join(output).split())
        assert "1.4 GB to download, 2 GB of memory" in said and "0.5 GB to download, 1.1 GB of memory" in said
        for language in local_models.COHERE_LANGUAGES.values():
            assert language in said
        assert max(map(len, output)) <= 79

    def test_the_web_answers(self):
        assert setup_wizard.answers_from_payload({**_WEB_BASE, "speech_model": ""}).speech_model == ""
        refused = setup_wizard.answers_from_payload({**_WEB_BASE, "speech_model": "other"})
        assert "speech_model" in [e.field for e in setup_wizard.validate_container_answers(refused)]

    def test_a_typing_mistake_is_asked_again(self):
        a, output, typed = ContainerAnswers(), [], iter(["cohere", "cohere-nano"])
        setup_wizard._collect_speech_model(
            a, lambda _name: None, input_fn=lambda _prompt: next(typed), out=output.append,
            interactive=True, first_run=True,
        )
        assert a.speech_model == "cohere-nano" and "'cohere' is not a speech model" in output[-1]
