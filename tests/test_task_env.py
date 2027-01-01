"""Direct tests for ``task_env.build_task_runtime``.

The block this covers used to be ~320 lines inside ``execute_task``, reachable
only by driving a whole task. The properties below are the ones the ordering
inside it exists for, and each was previously asserted (where it was asserted
at all) several hundred lines away from the line that establishes it.
"""

import os
from pathlib import Path

import pytest

from istota import executor
from istota.sandbox import network_proxy
from istota.sandbox import skill_proxy
from istota.sandbox import task_env
from istota.config import Config, CredentialBrokerConfig, DevboxConfig, NetworkConfig, SecurityConfig
from istota.rooms.site_rules import SiteRules
from istota.skills._types import EnvSpec, SkillMeta
from tests.support.developer import dev_bin


@pytest.fixture
def runtime_inputs(tmp_path, make_task):
    """The non-config half of ``build_task_runtime``'s arguments."""
    user_temp_dir = tmp_path / "temp" / "testuser"
    user_temp_dir.mkdir(parents=True)
    control_dir = tmp_path / "temp" / ".control" / "testuser" / "task_1"
    control_dir.mkdir(parents=True)
    return {
        "task": make_task(id=1, user_id="testuser"),
        "user_temp_dir": user_temp_dir,
        "control_dir": control_dir,
        "task_attempt": 1,
        "selected_skills": [],
        "skill_index": {},
        "is_admin": True,
        "user_resources": [],
        "user_config": None,
        "site_rules": SiteRules(),
        "discovered_calendars": [],
    }


def _config(tmp_path, **security):
    # The broker is on by default; the cases that are about it say so.
    sec = {"sandbox_enabled": True, "skill_proxy_enabled": True,
           "credential_broker": CredentialBrokerConfig(enabled=False, enforce_reveal=False)}
    sec.update(security)
    # The database directory is a subdirectory rather than `tmp_path` itself:
    # `resolve_sandbox_cache_dir` refuses a cache root under it, and the cache
    # test below puts one beside it.
    (tmp_path / "db").mkdir(exist_ok=True)
    return Config(
        db_path=tmp_path / "db" / "test.db",
        temp_dir=tmp_path / "temp",
        workspace_path=tmp_path / "mount",
        security=SecurityConfig(**sec),
        devbox=DevboxConfig(enabled=False),
    )


def _skill(name, *specs, cli=True):
    return SkillMeta(name=name, description="x", cli=cli, env_specs=list(specs))


class TestTheDevboxVariables:
    def _env(self, tmp_path, runtime_inputs, monkeypatch, users):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.devbox = DevboxConfig(enabled=True, users=users)
        return task_env.build_task_runtime(config, **runtime_inputs).env

    def test_a_listed_user_has_them(self, tmp_path, runtime_inputs, monkeypatch):
        env = self._env(tmp_path, runtime_inputs, monkeypatch, ["testuser"])
        assert env["ISTOTA_DEVBOX_CONTAINER"] == "devbox-testuser"
        assert "ISTOTA_DEVBOX_MAX_OUTPUT_BYTES" in env

    def test_a_user_with_no_devbox_does_not(self, tmp_path, runtime_inputs, monkeypatch):
        env = self._env(tmp_path, runtime_inputs, monkeypatch, ["bob"])
        assert not [name for name in env if name.startswith("ISTOTA_DEVBOX_")]


class TestTheServarrKeys:
    """The arr keys arrive in the daemon's environment from stack secret files,
    and `build_clean_env` is an allowlist that carries none of them. They reach
    the servarr CLI the way the model credentials reach `code_review`: copied
    into that skill's entry of the per-skill map, never into the shared
    snapshot or the model's env, and blocked from lookup by name."""

    VAR = "ISTOTA_SERVARR_RADARR_API_KEY"

    def _inputs(self, runtime_inputs):
        return {
            **runtime_inputs,
            "skill_index": {"servarr": _skill("servarr"), "kv": _skill("kv")},
        }

    def test_the_servarr_skill_gets_the_key_from_the_daemon_env(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv(self.VAR, "arr-key-test")
        runtime = task_env.build_task_runtime(_config(tmp_path), **self._inputs(runtime_inputs))

        proxy = runtime.proxy_ctx
        assert proxy.credential_env[self.VAR] == "arr-key-test"
        assert self.VAR in proxy.skill_credential_map["servarr"]

    def test_every_skill_cli_is_told_which_apps_the_daemon_holds_keys_for(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        """#771/#772: names only, in the shared snapshot, so the `skills` CLI
        and every other config loader know the key exists without holding it."""
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv(self.VAR, "arr-key-test")
        monkeypatch.delenv("ISTOTA_SERVARR_SONARR_API_KEY", raising=False)
        runtime = task_env.build_task_runtime(_config(tmp_path), **self._inputs(runtime_inputs))

        base = runtime.proxy_ctx.base_env
        assert base["ISTOTA_SERVARR_DAEMON_KEYED"] == "radarr"
        assert "arr-key-test" not in base.values()
        assert "ISTOTA_SERVARR_DAEMON_KEYED" not in runtime.env

    def test_no_other_skill_gets_it(self, tmp_path, runtime_inputs, monkeypatch):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv(self.VAR, "arr-key-test")
        runtime = task_env.build_task_runtime(_config(tmp_path), **self._inputs(runtime_inputs))

        proxy = runtime.proxy_ctx
        assert self.VAR not in proxy.skill_credential_map.get("kv", set())
        assert self.VAR not in proxy.base_env

    def test_the_model_env_never_has_it(self, tmp_path, runtime_inputs, monkeypatch):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv(self.VAR, "arr-key-test")
        runtime = task_env.build_task_runtime(_config(tmp_path), **self._inputs(runtime_inputs))

        assert self.VAR not in runtime.env
        assert "arr-key-test" not in runtime.env.values()

    def test_it_is_never_fetchable_over_the_socket(self, tmp_path, runtime_inputs, monkeypatch):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv(self.VAR, "arr-key-test")
        runtime = task_env.build_task_runtime(_config(tmp_path), **self._inputs(runtime_inputs))

        assert self.VAR not in runtime.proxy_ctx.allowed_credentials

    def test_a_task_that_cannot_run_the_skill_gets_nothing(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv(self.VAR, "arr-key-test")
        runtime_inputs = {**runtime_inputs, "skill_index": {"kv": _skill("kv")}}
        runtime = task_env.build_task_runtime(_config(tmp_path), **runtime_inputs)

        assert "servarr" not in runtime.proxy_ctx.skill_credential_map

    def test_nothing_is_injected_when_the_daemon_has_no_key(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv(self.VAR, "")
        runtime = task_env.build_task_runtime(_config(tmp_path), **self._inputs(runtime_inputs))

        assert self.VAR not in runtime.proxy_ctx.credential_env

    def test_the_four_names_are_the_loader_s_and_blocked_from_lookup(self):
        from istota.config import SERVARR_APPS, servarr_key_variable

        names = {servarr_key_variable(app) for app in SERVARR_APPS}
        assert executor.SKILL_DAEMON_CREDENTIAL_VARS["servarr"] == names
        assert names <= executor._PROXY_LOOKUP_BLOCKED

    @pytest.mark.parametrize("skill", ["browse", "markets"])
    def test_the_browser_token_goes_to_the_skills_that_call_the_api(self, skill):
        """#884: the daemon's copy, for a CLI the model runs but cannot read."""
        assert executor.SKILL_DAEMON_CREDENTIAL_VARS[skill] == {"ISTOTA_BROWSER_API_TOKEN"}
        assert "ISTOTA_BROWSER_API_TOKEN" in executor._PROXY_LOOKUP_BLOCKED

    def test_a_lookup_over_the_socket_is_refused(self, tmp_path):
        """Through a real proxy, with the allowlist the task runtime builds:
        even a skill that declared the key `sensitive` in its manifest would
        not make it fetchable, because `derive_lookup_allowlist` subtracts
        `_PROXY_LOOKUP_BLOCKED`, and the endpoint serves only that allowlist."""
        import json
        import socket
        import tempfile

        declares_it = _skill("declares_it", EnvSpec(
            var=self.VAR, source="config", config_path="servarr", sensitive=True,
        ))
        allowed = executor.derive_lookup_allowlist(["declares_it"], {"declares_it": declares_it})
        assert self.VAR not in allowed
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            sock_path = Path(directory) / "s"
            with skill_proxy.SkillProxy(
                sock_path, {self.VAR: "arr-key-test"}, {}, allowed_credentials=allowed,
            ):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(10)
                    sock.connect(str(sock_path))
                    sock.sendall((json.dumps({"type": "credential", "name": self.VAR}) + "\n").encode())
                    with sock.makefile("rb") as stream:
                        reply = json.loads(stream.readline())
        assert "value" not in reply
        assert reply.get("reason") == "not_authorized_credential"


class TestTheSkillModules:
    """The proxy is handed which package runs each skill it may run, one entry
    per name, and refuses a name missing from it (spec: external-skill-packages)."""

    def test_one_module_per_runnable_skill(self, tmp_path, runtime_inputs, monkeypatch):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        plugin = SkillMeta(
            name="example", description="x", cli=True, module="example_plugin", origin="plugin",
        )
        runtime_inputs = {**runtime_inputs, "skill_index": {
            "kv": _skill("kv"), "example": plugin, "notes": _skill("notes", cli=False),
        }}
        proxy = task_env.build_task_runtime(_config(tmp_path), **runtime_inputs).proxy_ctx

        assert proxy.skill_modules == {"kv": "istota.skills.kv", "example": "example_plugin"}
        assert set(proxy.skill_modules) == proxy.allowed_skills

    def test_a_withheld_skill_has_no_module(self, tmp_path, runtime_inputs, monkeypatch):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        runtime_inputs = {
            **runtime_inputs,
            "skill_index": {"kv": _skill("kv"), "email": _skill("email")},
            "withheld_scopes": frozenset({"email"}),
        }
        proxy = task_env.build_task_runtime(_config(tmp_path), **runtime_inputs).proxy_ctx

        assert set(proxy.skill_modules) == proxy.allowed_skills == {"kv"}

    def test_the_plugins_are_named_so_they_get_no_credential_channel(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        plugin = SkillMeta(
            name="example", description="x", cli=True, module="example_plugin", origin="plugin",
        )
        overridden = SkillMeta(
            name="example_two", description="x", cli=True, module="example_two_plugin",
            origin="operator",
        )
        runtime_inputs = {**runtime_inputs, "skill_index": {
            "kv": _skill("kv"), "example": plugin, "example_two": overridden,
        }}
        proxy = task_env.build_task_runtime(_config(tmp_path), **runtime_inputs).proxy_ctx

        assert proxy.plugin_skills == frozenset({"example", "example_two"})


class TestTheNativeReviewersProvider:
    """`code_review` builds the native brain from its own `load_config`, so its
    provider's key and headers reach it as `model_caller_env`'s copy, built
    from config: `ISTOTA_PROVIDER_<ID>_API_KEY` and `_EXTRA_HEADERS`, to that
    skill alone, never fetchable."""

    KEY_VAR = "ISTOTA_PROVIDER_OPENROUTER_API_KEY"
    HEADERS_VAR = "ISTOTA_PROVIDER_OPENROUTER_EXTRA_HEADERS"

    def _inputs(self, runtime_inputs):
        return {
            **runtime_inputs,
            "skill_index": {"code_review": _skill("code_review"), "kv": _skill("kv")},
        }

    def _native(self, tmp_path):
        config = _config(tmp_path)
        config.brain.kind = "native"
        config.brain.native.provider = "openrouter"
        config.providers["openrouter"].api_key = "or-key-test"
        config.providers["openrouter"].extra_headers = {"X-Title": "header-test"}
        return config

    def test_code_review_gets_its_providers_key_and_headers(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        runtime = task_env.build_task_runtime(self._native(tmp_path), **self._inputs(runtime_inputs))

        proxy = runtime.proxy_ctx
        assert proxy.credential_env[self.KEY_VAR] == "or-key-test"
        assert proxy.credential_env[self.HEADERS_VAR] == '{"X-Title": "header-test"}'
        for var in (self.KEY_VAR, self.HEADERS_VAR):
            assert var in proxy.skill_credential_map["code_review"]
            assert var not in proxy.skill_credential_map.get("kv", set())
            assert var not in runtime.env
            assert var not in proxy.base_env
            assert var not in proxy.allowed_credentials

    def test_no_daemon_env_copy_is_left_for_it(self):
        assert "code_review" not in executor.SKILL_DAEMON_CREDENTIAL_VARS


class TestTheSandboxedMarker:
    """``ISTOTA_SANDBOXED`` reaches the model and not the host-side CLIs."""

    def test_the_marker_is_in_env_and_not_in_the_proxy_snapshot(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # `proxy_base_env` is snapshotted before the marker is set, because the
        # proxy runs skills host-side where the marker would be a lie.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.env["ISTOTA_SANDBOXED"] == "1"
        assert runtime.proxy_ctx is not None
        assert "ISTOTA_SANDBOXED" not in runtime.proxy_ctx.base_env

    def test_no_marker_when_bwrap_is_unavailable(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "ISTOTA_SANDBOXED" not in runtime.env

    def test_no_marker_when_the_proxy_is_off(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # The marker means "the socket is how you run a skill"; with no socket
        # setting it would fail every skill CLI.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path, skill_proxy_enabled=False)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "ISTOTA_SANDBOXED" not in runtime.env
        assert runtime.proxy_ctx is None
        assert runtime.proxy_sock is None


class TestTheClaudeRuntimeCredential:
    def test_neither_env_carries_the_oauth_token(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # ISSUE-390: the token is declared in no manifest, so neither
        # credential split removes it; `without_claude_runtime_env` does.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.proxy_ctx is not None
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in runtime.proxy_ctx.base_env
        # Nor in the model's env: the CLI gets it from its own env builder
        # (cli-brain-tools part 2, Stage 5). The mode's name stays.
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in runtime.env
        assert "sk-ant-oat-test" not in runtime.env.values()
        assert runtime.env["ISTOTA_CLI_AUTH"] == "subscription"

    def test_the_one_skill_that_calls_a_model_gets_it_back(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # `code_review` spawns the `claude` CLI of its own, so the strip above
        # left it unauthenticated (every review came back `review_failed`).
        # It comes back scoped to that skill, from config, not from the
        # model's env, which has not carried it since Stage 5 of
        # cli-brain-tools part 2.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        config = _config(tmp_path)
        runtime_inputs = {
            **runtime_inputs,
            "selected_skills": ["code_review", "kv"],
            "skill_index": {
                "code_review": _skill("code_review"),
                "kv": _skill("kv"),
            },
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        proxy = runtime.proxy_ctx
        assert proxy is not None
        assert proxy.credential_env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-test"
        assert "CLAUDE_CODE_OAUTH_TOKEN" in proxy.skill_credential_map["code_review"]
        # Out of the shared base env and out of the model's own.
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in proxy.base_env
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in runtime.env

    def test_no_other_skill_gets_it(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        config = _config(tmp_path)
        runtime_inputs = {
            **runtime_inputs,
            "selected_skills": ["code_review", "kv"],
            "skill_index": {
                "code_review": _skill("code_review"),
                "kv": _skill("kv"),
            },
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "CLAUDE_CODE_OAUTH_TOKEN" not in (
            runtime.proxy_ctx.skill_credential_map.get("kv", set())
        )

    def test_it_is_never_fetchable_over_the_socket(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # `credential-fetch` is scoped by a union allowlist rather than per
        # skill, so anything in it is readable by anything holding the socket
        # — the model included. Injection is scoped; a lookup would not be.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        config = _config(tmp_path)
        runtime_inputs = {
            **runtime_inputs,
            "selected_skills": ["code_review"],
            "skill_index": {"code_review": _skill("code_review")},
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "CLAUDE_CODE_OAUTH_TOKEN" not in runtime.proxy_ctx.allowed_credentials

    def test_a_skill_the_task_cannot_run_gets_nothing(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # Gated on what the proxy will run for this task (`cli_skills`), since
        # the manifest declares no credential to authorize the skill by.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        config = _config(tmp_path)
        runtime_inputs = {
            **runtime_inputs,
            "selected_skills": [],
            "skill_index": {"code_review": _skill("code_review", cli=False)},
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "code_review" not in runtime.proxy_ctx.skill_credential_map

    def test_an_api_key_deployment_is_authenticated_from_config(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # `build_model_cli_env` runs *inside* the skill subprocess and builds
        # the CLI env from that process's own config: the copy carries the
        # mode and the `anthropic` provider's key under its provider variable.
        # The model's own env carries no key at all.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-the-daemon-env")
        config = _config(tmp_path)
        config.brain.claude_code.auth = "api_key"
        config.providers["anthropic"].api_key = "sk-ant-api-test"
        runtime_inputs = {
            **runtime_inputs,
            "selected_skills": ["code_review"],
            "skill_index": {"code_review": _skill("code_review")},
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        proxy = runtime.proxy_ctx
        assert proxy.credential_env["ISTOTA_PROVIDER_ANTHROPIC_API_KEY"] == "sk-ant-api-test"
        assert proxy.credential_env["ISTOTA_CLI_AUTH"] == "api_key"
        assert "ISTOTA_PROVIDER_ANTHROPIC_API_KEY" in proxy.skill_credential_map["code_review"]
        assert "ISTOTA_PROVIDER_ANTHROPIC_API_KEY" not in proxy.allowed_credentials
        # Never in the shared snapshot: it reaches one skill, not all of them.
        assert "ISTOTA_PROVIDER_ANTHROPIC_API_KEY" not in proxy.base_env
        assert "ANTHROPIC_API_KEY" not in proxy.base_env
        assert "ANTHROPIC_API_KEY" not in runtime.env
        assert "ANTHROPIC_BASE_URL" not in runtime.env
        assert "sk-ant-api-test" not in runtime.env.values()
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in runtime.env
        assert runtime.env["ISTOTA_CLI_AUTH"] == "api_key"

    def test_nothing_is_injected_when_the_daemon_has_no_token(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        config = _config(tmp_path)
        runtime_inputs = {
            **runtime_inputs,
            "selected_skills": ["code_review"],
            "skill_index": {"code_review": _skill("code_review")},
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        # An empty string is not a credential: injecting one gives the CLI
        # something to authenticate with that cannot work.
        #
        # Asserted over the credential names rather than as `not
        # credential_env`, which is what this said until ISSUE-410 put the
        # scoped *reachability* names through the same dict. Emptiness was
        # never the claim — it was true by accident of nothing else living
        # there — and a deployment with a `NO_PROXY` set now legitimately puts
        # one in, as does every test in this suite, since
        # `tests/support/env_isolation.py` forces that name into `os.environ`.
        from istota.llm.providers import is_model_credential_name

        proxy = runtime.proxy_ctx
        assert not [name for name in proxy.credential_env if is_model_credential_name(name)]
        assert not [
            name for name in proxy.skill_credential_map.get("code_review", set())
            if is_model_credential_name(name)
        ]


class TestTheOrderOfTheTwoCredentialSplits:
    def test_a_var_declared_both_ways_goes_to_the_proxy_only_bucket(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # `_split_credential_env` is called proxy-only first and the second
        # call operates on the residue, so a var declared both `proxy_only`
        # and `sensitive` never reaches `credential_env`.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.nextcloud.app_password = "fixture-app-password"
        spec = EnvSpec(
            var="BOTH_WAYS",
            source="config",
            config_path="nextcloud.app_password",
            sensitive=True,
            proxy_only=True,
        )
        runtime_inputs = {
            **runtime_inputs,
            "skill_index": {"bothways": _skill("bothways", spec)},
            "selected_skills": ["bothways"],
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.proxy_ctx is not None
        assert "BOTH_WAYS" not in runtime.env
        assert "BOTH_WAYS" not in runtime.proxy_ctx.credential_env
        assert runtime.proxy_ctx.base_env["BOTH_WAYS"] == (
            "fixture-app-password"
        )

    def test_a_sensitive_only_var_goes_to_the_credential_bucket(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # The control for the case above: without `proxy_only` the same var
        # survives the first split and is taken by the second.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.nextcloud.app_password = "fixture-app-password"
        spec = EnvSpec(
            var="SECRET_ONLY",
            source="config",
            config_path="nextcloud.app_password",
            sensitive=True,
        )
        runtime_inputs = {
            **runtime_inputs,
            "skill_index": {"secretonly": _skill("secretonly", spec)},
            "selected_skills": ["secretonly"],
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.proxy_ctx is not None
        assert "SECRET_ONLY" not in runtime.env
        assert runtime.proxy_ctx.credential_env["SECRET_ONLY"] == (
            "fixture-app-password"
        )
        assert "SECRET_ONLY" not in runtime.proxy_ctx.base_env


def _code_review_inputs(runtime_inputs):
    return {
        **runtime_inputs,
        "selected_skills": ["code_review"],
        "skill_index": {"code_review": _skill("code_review")},
    }


class TestTheReachabilityNames:
    """How a host-side skill CLI learns to reach anything (ISSUE-410).

    The second half of ISSUE-409. ``build_model_cli_env`` tops its allowlist up
    from ``os.environ``, which is the daemon's own for every daemon-side caller
    and is ``proxy_base_env`` for the one that is not — ``code_review``, which
    runs as a subprocess the skill proxy spawned — so the loop was reading the
    wrong environment. ISSUE-409 put the credential names in reach; these are
    what was left, and without them a deployment behind an outbound proxy, a
    private CA or a gateway authenticates and then fails at connect or at the
    handshake.

    **They do not all go to the same place**, and the two halves are asserted
    apart because the axis is the whole point: a trust store path only ever
    adds a CA, so it is shared, while a proxy URL redirects traffic and can
    carry userinfo, so it is scoped to the skills that call a model.

    Each case sets a value on the daemon side and observes that same value on
    the other. Asserting only that a name is *present* passes just as well
    against a deployment that sets nothing, which is the failure this whole
    group is a second instance of.

    One ambient fact worth knowing before reading a failure here:
    ``tests/support/env_isolation.py`` deliberately *forces* ``NO_PROXY`` and
    ``no_proxy`` into ``os.environ`` for every test in the suite, so those two
    names are present unless a case deletes them.
    """

    def test_the_tls_names_reach_every_host_side_cli(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/private-ca.pem")
        monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/etc/ssl/node-ca.pem")
        monkeypatch.setenv("CURL_CA_BUNDLE", "/etc/ssl/curl-ca.pem")
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        base = runtime.proxy_ctx.base_env
        assert base["SSL_CERT_FILE"] == "/etc/ssl/private-ca.pem"
        assert base["NODE_EXTRA_CA_CERTS"] == "/etc/ssl/node-ca.pem"
        assert base["CURL_CA_BUNDLE"] == "/etc/ssl/curl-ca.pem"

    def test_what_vouches_for_the_workspace_mount_reaches_them(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        """`memory_search reindex` asks `storage.workspace_mount_problem`, which
        reads a host folder as undeclared without these."""
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        monkeypatch.setenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", "1")

        runtime = task_env.build_task_runtime(_config(tmp_path), **runtime_inputs)

        assert runtime.proxy_ctx.base_env["ISTOTA_WORKSPACE_FSTYPE"] == "virtiofs"
        assert runtime.proxy_ctx.base_env["ISTOTA_WORKSPACE_MARKER_REQUIRED"] == "1"

    def test_the_proxy_triple_does_not_reach_every_host_side_cli(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # The regression this split exists to avoid. `browse` calls
        # `BROWSER_API_URL` — `http://localhost:9223` by default — over an
        # httpx client with `trust_env=True`, which honours `HTTP_PROXY` and
        # does not exempt loopback. A shared egress proxy would send that
        # internal call at the proxy, which answers 403 or 405, on a
        # deployment where it works today.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("HTTPS_PROXY", "http://egress.example:3128")
        monkeypatch.setenv("HTTP_PROXY", "http://egress.example:3128")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example/v1")
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        base = runtime.proxy_ctx.base_env
        assert "HTTPS_PROXY" not in base
        assert "HTTP_PROXY" not in base
        assert "ANTHROPIC_BASE_URL" not in base

    def test_the_proxy_triple_reaches_the_model_calling_skill(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("HTTPS_PROXY", "http://egress.example:3128")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example/v1")
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(
            config, **_code_review_inputs(runtime_inputs)
        )

        proxy = runtime.proxy_ctx
        assert proxy.credential_env["HTTPS_PROXY"] == (
            "http://egress.example:3128"
        )
        assert "HTTPS_PROXY" in proxy.skill_credential_map["code_review"]
        # The gateway URL is not read from the daemon's environment any more:
        # the child derives it from the `anthropic` provider's config.
        assert "ANTHROPIC_BASE_URL" not in proxy.credential_env

    def test_no_other_skill_gets_the_proxy_triple(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("HTTPS_PROXY", "http://egress.example:3128")
        config = _config(tmp_path)
        runtime_inputs = {
            **runtime_inputs,
            "selected_skills": ["code_review", "kv"],
            "skill_index": {
                "code_review": _skill("code_review"),
                "kv": _skill("kv"),
            },
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "HTTPS_PROXY" not in (
            runtime.proxy_ctx.skill_credential_map.get("kv", set())
        )

    def test_the_proxy_triple_is_never_fetchable_over_the_socket(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # A proxy URL can carry basic-auth userinfo, and `allowed_credentials`
        # is a union anything holding the socket can fetch by name — the model
        # included. Injection is scoped; a lookup would not be.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("HTTPS_PROXY", "http://user:pw@egress.example:3128")
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(
            config, **_code_review_inputs(runtime_inputs)
        )

        assert "HTTPS_PROXY" not in runtime.proxy_ctx.allowed_credentials
        assert "ANTHROPIC_BASE_URL" not in runtime.proxy_ctx.allowed_credentials

    def test_nothing_arrives_when_the_daemon_sets_nothing(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # The negative control for both halves. Without it every assertion
        # above is equally true of an env carrying the name for some other
        # reason, which is how the first half of this went unnoticed.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        names = (
            *executor.SKILL_CLI_TLS_VARS,
            *executor.SKILL_MODEL_REACHABILITY_VARS,
        )
        for name in names:
            monkeypatch.delenv(name, raising=False)
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(
            config, **_code_review_inputs(runtime_inputs)
        )

        proxy = runtime.proxy_ctx
        for name in names:
            assert name not in proxy.base_env, name
            assert name not in proxy.credential_env, name

    def test_an_empty_no_proxy_is_carried(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # Presence, not truthiness: `NO_PROXY=` blanks an inherited exemption
        # list, so dropping it is a behaviour change rather than a no-op. This
        # is also what separates `skill_model_reachability` from
        # `skill_model_credentials`, which drops an empty value on purpose.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("NO_PROXY", "")
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(
            config, **_code_review_inputs(runtime_inputs)
        )

        assert runtime.proxy_ctx.credential_env["NO_PROXY"] == ""

    def test_a_name_the_credential_split_took_is_not_put_back(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # The top-up fills gaps; it does not overrule a decision made
        # elsewhere. A manifest declaring one of these `sensitive` has moved
        # it to the per-skill map on purpose, and re-adding it from the
        # daemon's environment would undo that silently — putting it in front
        # of every host-side CLI instead of the one that declared it.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/from-the-daemon.pem")
        config = _config(tmp_path)
        config.nextcloud.app_password = "fixture-app-password"
        spec = EnvSpec(
            var="SSL_CERT_FILE",
            source="config",
            config_path="nextcloud.app_password",
            sensitive=True,
        )
        runtime_inputs = {
            **runtime_inputs,
            "skill_index": {"certskill": _skill("certskill", spec)},
            "selected_skills": ["certskill"],
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        proxy = runtime.proxy_ctx
        assert proxy.credential_env["SSL_CERT_FILE"] == (
            "fixture-app-password"
        )
        assert "SSL_CERT_FILE" not in proxy.base_env

    def test_the_three_name_lists_are_disjoint(self):
        # The scoped reachability names are merged into the same dict as the
        # credentials and injected through the same per-skill map, and the
        # shared TLS names land in `proxy_base_env` first. A name on two of
        # these lists would be handled twice under two different rules —
        # notably the empty-value rule, which differs between them.
        from istota.llm.providers import is_model_credential_name

        tls = set(executor.SKILL_CLI_TLS_VARS)
        reach = set(executor.SKILL_MODEL_REACHABILITY_VARS)
        assert not tls & reach
        assert not [name for name in tls | reach if is_model_credential_name(name)]

    def test_the_scoped_names_are_blocked_from_lookup_by_name(self):
        # `_PROXY_LOOKUP_BLOCKED` is the endpoint-side half of the same rule
        # the `allowed_credentials` assertion above checks from the outside,
        # so the two do not depend on each other's ordering.
        assert executor.SKILL_MODEL_REACHABILITY_VARS <= (
            executor._PROXY_LOOKUP_BLOCKED
        )

    def test_the_reviewer_env_built_inside_the_subprocess_carries_them(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # The seam the whole change exists for. `build_model_cli_env` runs
        # *inside* the skill subprocess, so its `os.environ` is what the proxy
        # handed that subprocess — the shared snapshot plus this skill's own
        # injected names. Its existing top-up loop is what carries them the
        # last hop into the `claude -p` each reviewer spawns; nothing in that
        # function changed, only what its environment has to offer.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("HTTPS_PROXY", "http://egress.example:3128")
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/etc/ssl/private-ca.pem")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example/v1")
        config = _config(tmp_path)
        config.brain.claude_code.auth = "api_key"
        config.providers["anthropic"].api_key = "sk-ant-api-test"
        config.providers["anthropic"].base_url = "https://gateway.example"

        runtime = task_env.build_task_runtime(
            config, **_code_review_inputs(runtime_inputs)
        )

        # Stand exactly where the skill CLI stands: `skill_proxy` builds its
        # env as the base snapshot plus the names mapped to that skill.
        proxy = runtime.proxy_ctx
        cli_env = dict(proxy.base_env)
        for var in proxy.skill_credential_map["code_review"]:
            cli_env[var] = proxy.credential_env[var]
        monkeypatch.setattr(os, "environ", cli_env)
        # The child loads its own config, which here is the same file; its
        # mode comes from the copy's `ISTOTA_CLI_AUTH`.
        from istota.llm.providers import resolve_process_auth
        child = Config(
            db_path=config.db_path, temp_dir=config.temp_dir,
            security=config.security, providers=config.providers,
        )
        resolve_process_auth(child, cli_env)
        reviewer_env = executor.build_model_cli_env(child)

        assert reviewer_env["HTTPS_PROXY"] == "http://egress.example:3128"
        assert reviewer_env["REQUESTS_CA_BUNDLE"] == "/etc/ssl/private-ca.pem"
        assert reviewer_env["ANTHROPIC_BASE_URL"] == "https://gateway.example"
        assert reviewer_env["ANTHROPIC_API_KEY"] == "sk-ant-api-test"


class TestThePathPrepend:
    def test_the_hook_key_is_consumed_and_never_reaches_the_model(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # A task-temp directory on `proxy_base_env`'s PATH would be a
        # host-side code-execution path; the reserved key is applied to `env`
        # after the snapshot and merged into neither.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        prepend = str(runtime_inputs["user_temp_dir"] / ".developer")
        monkeypatch.setattr(
            "istota.skills._env.dispatch_setup_env_hooks",
            lambda selected, index, ctx, **_: {
                executor.HOOK_PATH_PREPEND_KEY: prepend,
                "PLAIN_HOOK_VAR": "value",
            },
        )
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert executor.HOOK_PATH_PREPEND_KEY not in runtime.env
        assert runtime.proxy_ctx is not None
        assert executor.HOOK_PATH_PREPEND_KEY not in runtime.proxy_ctx.base_env
        assert runtime.env["PATH"].startswith(prepend + ":")
        # The snapshot was taken before the prepend was applied.
        assert not runtime.proxy_ctx.base_env["PATH"].startswith(prepend)
        # An ordinary hook var still merges into both.
        assert runtime.env["PLAIN_HOOK_VAR"] == "value"


class TestTheNetworkProxyGate:
    def test_no_proxy_without_the_sandbox(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # The network gate reads `security.sandbox_enabled` and the sandboxed
        # marker reads `effective_sandboxing`. Two different questions.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path, sandbox_enabled=False)
        config.security.network = NetworkConfig(enabled=True)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.net_proxy_ctx is None
        assert runtime.net_proxy_sock is None

    def test_a_proxy_when_both_are_on(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.security.network = NetworkConfig(enabled=True)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.net_proxy_ctx is not None
        assert runtime.net_proxy_sock is not None

    def test_extra_hosts_reach_the_proxy_as_private_grants(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        """An `extra_hosts` entry the operator wrote may be a LAN address."""
        from istota.config import load_config

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        path = tmp_path / "config.toml"
        path.write_text(
            '[security.network]\nextra_hosts = ["192.0.2.10:8080", "Git.LAN:443"]\n'
        )
        config = _config(tmp_path)
        config.security.network = load_config(path).security.network

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.net_proxy_ctx.private_hosts == frozenset({"192.0.2.10", "git.lan"})

    def test_the_retired_private_hosts_key_is_warned_about_and_ignored(
        self, tmp_path, runtime_inputs, monkeypatch, caplog,
    ):
        import logging

        from istota.config import load_config

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        caplog.set_level(logging.WARNING, logger="istota.config")
        path = tmp_path / "config.toml"
        path.write_text('[security.network]\nprivate_hosts = ["git.lan"]\n')
        config = _config(tmp_path)
        config.security.network = load_config(path).security.network
        messages = [r.getMessage() for r in caplog.records if "private_hosts" in r.getMessage()]
        assert len(messages) == 1 and "extra_hosts" in messages[0]

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.net_proxy_ctx.private_hosts == frozenset()

    def test_the_network_gate_ignores_the_bwrap_probe(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # `sandbox_enabled` on with no bwrap: no `ISTOTA_SANDBOXED`, but the
        # network proxy is still constructed, because the gate is the flag.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
        config = _config(tmp_path)
        config.security.network = NetworkConfig(enabled=True)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "ISTOTA_SANDBOXED" not in runtime.env
        assert runtime.net_proxy_ctx is not None


class TestBothManagersAreReturnedUnentered:
    """The one property the spec names as the thing not to tidy away.

    The `ExitStack` lives in `execute_task` and must stay there: the proxies
    have to be live across the primary call, the reroute and the fallback
    call. A `with` inside the builder would close them before the brain ran.
    """

    def test_neither_proxy_was_started(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # Records `start`/`stop` rather than probing for the socket file. The
        # socket is not a discriminating probe: `SkillProxy.stop` unlinks it,
        # so a builder "tidied" into `with SkillProxy(...)` would leave no
        # socket behind either and the absence would read as never-entered.
        calls = []
        for cls, name in (
            (skill_proxy.SkillProxy, "skill"),
            (network_proxy.NetworkProxy, "net"),
        ):
            for verb in ("start", "stop"):
                monkeypatch.setattr(
                    cls, verb,
                    (lambda n, v: lambda self, *a, **k: calls.append((n, v)))(
                        name, verb,
                    ),
                )
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.security.network = NetworkConfig(enabled=True)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.proxy_ctx is not None
        assert runtime.net_proxy_ctx is not None
        assert calls == []

        # The control: entering one *is* observable through the recorder, so
        # an empty list above means never-entered rather than never-recorded.
        with runtime.proxy_ctx:
            pass
        assert calls == [("skill", "start"), ("skill", "stop")]

    def test_neither_socket_exists_yet(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # Weaker than the recorder above and kept for the plainer claim: the
        # builder has bound nothing on the filesystem.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.security.network = NetworkConfig(enabled=True)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.proxy_sock is not None
        assert not runtime.proxy_sock.exists()
        assert runtime.net_proxy_sock is not None
        assert not runtime.net_proxy_sock.exists()


class TestTheRestOfTheReturnedRuntime:
    def test_the_control_directory_is_the_read_only_bind(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.extra_ro_binds == [runtime_inputs["control_dir"]]

    def test_authorized_skills_is_a_frozenset_including_the_selected(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        runtime_inputs = {
            **runtime_inputs,
            "skill_index": {"plain": _skill("plain")},
            "selected_skills": ["plain"],
        }

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert isinstance(runtime.authorized_skills, frozenset)
        assert "plain" in runtime.authorized_skills

    def test_the_task_identity_vars_are_set(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        runtime_inputs = {**runtime_inputs, "task_attempt": 3}

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.env["ISTOTA_TASK_ID"] == "1"
        assert runtime.env["ISTOTA_USER_ID"] == "testuser"
        assert runtime.env["ISTOTA_DEFERRED_DIR"] == str(
            runtime_inputs["user_temp_dir"]
        )
        # Withheld from the model, handed to the proxy: `tasks transcript`
        # treats it as the floor that hides the live transcript.
        assert "ISTOTA_TASK_ATTEMPT" not in runtime.env
        assert runtime.proxy_ctx is not None
        assert runtime.proxy_ctx.base_env["ISTOTA_TASK_ATTEMPT"] == "3"

    def test_both_workspace_names_carry_the_workspace_path(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        expected = str(config.workspace_path)
        assert runtime.env["ISTOTA_WORKSPACE_PATH"] == expected
        assert runtime.env["NEXTCLOUD_MOUNT_PATH"] == expected

    def test_the_database_path_never_reaches_the_model(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        # Split outside the proxy branch: an operator who turned the proxy off
        # has not made it acceptable to hand the model a path to every user's
        # data.
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path, skill_proxy_enabled=False)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "ISTOTA_DB_PATH" not in runtime.env


class TestTheCacheRedirect:
    def test_the_caches_move_off_the_root_tmpfs_under_confinement(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        (tmp_path / "caches").mkdir()
        config.security.sandbox_cache_dir = str(tmp_path / "caches")

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.env["UV_CACHE_DIR"].endswith("/uv")
        assert runtime.env["npm_config_cache"].endswith("/npm")
        assert Path(runtime.env["XDG_CACHE_HOME"]).name == "testuser"
        # HF_HOME is pinned back to the read-only bind rather than following
        # XDG, which would orphan a pre-warmed model cache.
        assert runtime.env["HF_HOME"].endswith(".cache/huggingface")

    def test_no_cache_vars_without_confinement(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
        config = _config(tmp_path)
        config.security.sandbox_cache_dir = str(tmp_path / "caches")

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "UV_CACHE_DIR" not in runtime.env
        assert "npm_config_cache" not in runtime.env


class TestTheClientWaitExport:
    """ISSUE-450: `security.skill_client_wait_seconds` reaches both ends of the
    socket from the one config field. The proxy takes it as a constructor
    argument — never from the environment variable, which lives where the model
    can rewrite it — and the sandboxed client reads the export."""

    def test_the_wait_reaches_both_sides_of_the_socket(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path, skill_client_wait_seconds=900)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.env["ISTOTA_SKILL_CLIENT_WAIT"] == "900"
        assert runtime.proxy_ctx.client_wait_seconds == 900

    def test_the_resource_limits_reach_both_proxies(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        """#890: from the config fields, per task."""
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(
            tmp_path,
            skill_proxy_max_connections=5, skill_proxy_max_concurrent=3,
            skill_proxy_max_output_mb=2, network_proxy_max_connections=7,
        )

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.proxy_ctx._server.max_connections == 5
        assert runtime.proxy_ctx.max_output_bytes == 2 * 1024 * 1024
        assert runtime.net_proxy_ctx._server.max_connections == 7
        for _ in range(3):
            assert runtime.proxy_ctx._skill_slots.acquire(blocking=False)
        assert not runtime.proxy_ctx._skill_slots.acquire(blocking=False)

    def test_the_export_goes_through_the_proxy_own_coercion(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        """One parse feeds both ends. A raw `str()` of a value the loader
        never coerced — a float set programmatically — exports "1200.9",
        which the client's strict `int()` rejects back to 600 while the proxy
        truncates to 1200: the proxy then honours a longer wait than the
        client arms, the exact inversion the margin exists to prevent."""
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.security.skill_client_wait_seconds = 1200.9

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert runtime.env["ISTOTA_SKILL_CLIENT_WAIT"] == "1200"

    def test_no_export_without_the_proxy(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        """With the proxy off there is no socket and no client wait to arm; an
        export would name a bound nothing enforces."""
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path, skill_proxy_enabled=False)

        runtime = task_env.build_task_runtime(config, **runtime_inputs)

        assert "ISTOTA_SKILL_CLIENT_WAIT" not in runtime.env


def test_runtime_freezes_empty_credential_snapshot(tmp_path, runtime_inputs):
    from istota import db
    from istota.credentials.broker import grants
    from istota.credentials.broker.bindings import put_binding, parse_binding
    config = _config(tmp_path)
    db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        identifier = db.create_task(conn, user_id="testuser", source_type="talk", prompt="test",
                                    conversation_token="room-a")
        runtime_inputs["task"] = db.get_task(conn, identifier)
    task_env.build_task_runtime(config, **runtime_inputs)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT credential_grants_initialized FROM tasks WHERE id=?", (identifier,)).fetchone()[0] == 1
        put_binding(conn, "testuser", "portal", parse_binding("https://portal.example", {}, []))
        grants.put_grant(conn, "testuser", "portal")
    task_env.build_task_runtime(config, **runtime_inputs)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM credential_task_grants").fetchone()[0] == 0


class TestBrokerTrustSplit:
    def test_trust_only_enters_sandbox_wrapper(self, tmp_path, runtime_inputs, monkeypatch):
        from istota.config import CredentialBrokerConfig
        from istota.sandbox.plan import SandboxProfile
        from istota.sandbox.tool_server import merge_proxy_env
        import shlex

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        # The proxy env carries the daemon's own trust store (ISSUE-410) under
        # the same name, so what must stay out is the bundle's value, not the key.
        import certifi
        daemon_bundle = certifi.where()
        monkeypatch.setenv("SSL_CERT_FILE", daemon_bundle)
        config = _config(tmp_path, credential_broker=CredentialBrokerConfig(enabled=True))
        runtime = task_env.build_task_runtime(config, **runtime_inputs)
        assert runtime.sandbox_env
        bundle_paths = set(runtime.sandbox_env.values())
        assert all(k not in runtime.env for k in runtime.sandbox_env)
        assert not bundle_paths & set(runtime.proxy_ctx.base_env.values())
        assert not bundle_paths & set(runtime.proxy_ctx.credential_env.values())
        assert runtime.proxy_ctx.base_env.get("SSL_CERT_FILE") == daemon_bundle
        for path in runtime.sandbox_env.values():
            assert Path(path).is_relative_to(runtime_inputs["control_dir"])
            assert "PRIVATE KEY" not in Path(path).read_text()
        for profile in (SandboxProfile.NATIVE,):
            argv = executor.build_bwrap_cmd(
                ["echo", "ok"], config, runtime_inputs["task"], runtime.developer, [],
                runtime_inputs["user_temp_dir"], net_proxy_sock=runtime.net_proxy_sock,
                extra_ro_binds=runtime.extra_ro_binds, profile=profile,
                sandbox_env=runtime.sandbox_env,
            )
            shell = argv[argv.index("-c") + 1]
            for key, value in runtime.sandbox_env.items():
                assert f"{key}={value}" in shlex.split(shell)
            assert "ca-key.pem" not in " ".join(argv)
        assert merge_proxy_env({}, runtime.sandbox_env) == runtime.sandbox_env

    def test_the_first_task_grants_what_exists_once(self, tmp_path, runtime_inputs, monkeypatch, make_task):
        """Grants were never consulted with the broker off, so an install that
        turns it on has none; the first task grants each bound entry once, and
        an entry the user declined stays ungranted."""
        import certifi
        from istota import db
        from istota.credentials.broker import bindings, grants

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
        config = _config(tmp_path, credential_broker=CredentialBrokerConfig())
        db.init_db(config.db_path)
        binding = bindings.parse_binding("https://portal.example", {}, [])
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, "x", "testuser", source_type="talk",
                                     conversation_token="room1")
            for name in ("portal", "declined"):
                bindings.put_binding(conn, "testuser", name, binding)
            conn.execute("INSERT INTO istota_kv (user_id, namespace, key, value) VALUES (?, ?, ?, ?)",
                         ("testuser", grants.NAMESPACE, grants.AUTO_GRANT_PREFIX + "declined",
                          grants.AUTO_GRANT_DECLINED))
            conn.commit()
        runtime_inputs["task"] = make_task(id=task_id, user_id="testuser", source_type="talk",
                                           conversation_token="room1")
        task_env.build_task_runtime(config, **runtime_inputs)
        with db.get_db(config.db_path) as conn:
            assert grants.get_grant(conn, "testuser", "portal") is not None
            assert grants.get_grant(conn, "testuser", "declined") is None
            # Once: a grant the user deletes afterwards is not restored.
            grants.delete_grant(conn, "testuser", "portal")
            conn.commit()
        task_env.build_task_runtime(config, **runtime_inputs)
        with db.get_db(config.db_path) as conn:
            assert grants.get_grant(conn, "testuser", "portal") is None

    def test_disabled_has_no_ca_or_bundle(self, tmp_path, runtime_inputs):
        config = _config(tmp_path)
        runtime = task_env.build_task_runtime(config, **runtime_inputs)
        assert runtime.sandbox_env == {}
        assert not (config.db_path.parent / "credential-broker").exists()

    def test_ca_refuses_a_sandbox_bound_state_dir(self, tmp_path, runtime_inputs):
        from istota.config import CredentialBrokerConfig
        config = _config(tmp_path, credential_broker=CredentialBrokerConfig(enabled=True))
        config.db_path = runtime_inputs["user_temp_dir"] / "test.db"
        with pytest.raises(ValueError, match="sandbox"):
            task_env.build_task_runtime(config, **runtime_inputs)


def _connect_forge(config, monkeypatch, forge, user="testuser"):
    from istota import db
    from istota.credentials import forge_accounts
    from istota.sandbox import service_http
    from istota.sandbox.developer_scope import Owner

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: [])
    with db.get_db(config.db_path) as conn:
        forge_accounts.save_account(conn, config, Owner("user", user), forge,
                                    {"url": "https://git.example.com", "token": "fixture-forge-password"}, actor=user)


@pytest.mark.parametrize("forge", ["gitlab", "gitea"])
@pytest.mark.parametrize("proxy_enabled", [True, False])
def test_broker_strips_forge_tokens_without_requiring_skill_proxy(
    tmp_path, runtime_inputs, proxy_enabled, forge, caplog, monkeypatch,
):
    token = f"{forge.upper()}_TOKEN"
    from istota import db
    from istota.credentials.broker.bindings import get_binding
    config = _config(tmp_path, skill_proxy_enabled=proxy_enabled,
                     credential_broker=CredentialBrokerConfig(enabled=True))
    config.security.network.enabled = False
    config.developer.enabled = True
    config.developer.repos_dir = str(tmp_path / "repos")
    runtime_inputs["skill_index"] = {"developer": _skill("developer", EnvSpec(
        var=token, source="config", config_path=f"developer.{forge}_token", sensitive=True,
    ))}
    runtime_inputs["selected_skills"] = ["developer"]
    db.init_db(config.db_path)
    _connect_forge(config, monkeypatch, forge)
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, user_id="testuser", prompt="test", source_type="talk", conversation_token="room-a")
        runtime_inputs["task"] = db.get_task(conn, task_id)
    runtime = task_env.build_task_runtime(config, **runtime_inputs)
    with db.get_db(config.db_path) as conn:
        assert get_binding(conn, "testuser", f"forge.{forge}") is not None
    assert "placeholders cannot authenticate" in caplog.text
    assert token not in runtime.env
    if runtime.proxy_ctx:
        assert token not in runtime.proxy_ctx.base_env


class TestTheGrantSnapshotJoinsTheCallersTransaction:
    """`execute_task_interactive` holds a write transaction across the run; a
    second connection's BEGIN IMMEDIATE there waited 30s and failed the task."""

    def test_the_snapshot_is_taken_on_the_callers_connection(self, tmp_path, runtime_inputs):
        from istota import db

        config = _config(tmp_path)
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, prompt="p", user_id="testuser", source_type="cli")
            assert conn.in_transaction
            runtime_inputs["task"] = db.get_task(conn, task_id)
            task_env.build_task_runtime(config, conn=conn, **runtime_inputs)
        with db.get_db(config.db_path) as conn:
            row = conn.execute(
                "SELECT credential_grants_initialized FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
        assert row[0] == 1


class TestTheUsersTimezone:
    """#977: every task learns the user's zone under the name skill tasks
    already used, read from the live profile so it follows travel (ISSUE-099).
    A zone the server cannot load is left out rather than handed on."""

    def _runtime(self, tmp_path, runtime_inputs, monkeypatch, zone, **kwargs):
        from istota import db, user_profiles

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        db.init_db(config.db_path)
        user_profiles.ensure_profile(config.db_path, "testuser", timezone=zone)
        return task_env.build_task_runtime(config, **runtime_inputs, **kwargs)

    def test_the_model_and_every_skill_cli_get_it(self, tmp_path, runtime_inputs, monkeypatch):
        runtime = self._runtime(tmp_path, runtime_inputs, monkeypatch, "Europe/Warsaw")
        assert runtime.env["ISTOTA_USER_TZ"] == "Europe/Warsaw"
        assert runtime.proxy_ctx.base_env["ISTOTA_USER_TZ"] == "Europe/Warsaw"

    def test_an_explicit_utc_is_handed_on(self, tmp_path, runtime_inputs, monkeypatch):
        runtime = self._runtime(tmp_path, runtime_inputs, monkeypatch, "UTC")
        assert runtime.env["ISTOTA_USER_TZ"] == "UTC"

    def test_a_zone_the_server_cannot_load_is_left_out_and_logged(
        self, tmp_path, runtime_inputs, monkeypatch, caplog,
    ):
        with caplog.at_level("WARNING", logger="istota.sandbox.task_env"):
            runtime = self._runtime(tmp_path, runtime_inputs, monkeypatch, "Mars/Olympus")
        assert "ISTOTA_USER_TZ" not in runtime.env
        assert "ISTOTA_USER_TZ" not in runtime.proxy_ctx.base_env
        assert any(
            "testuser" in r.getMessage() and "Mars/Olympus" in r.getMessage()
            for r in caplog.records
        )

    def test_a_user_who_never_chose_a_zone_gets_none_and_a_warning(
        self, tmp_path, runtime_inputs, monkeypatch, caplog,
    ):
        """#978: a script told to stop when the variable is missing must not run
        on a UTC nobody chose. The prompt's clock still reads UTC."""
        from istota import db, user_profiles

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        db.init_db(config.db_path)
        user_profiles.ensure_profile(config.db_path, "testuser")
        task_env._UNSET_TZ_WARNED.discard("testuser")
        with caplog.at_level("WARNING", logger="istota.sandbox.task_env"):
            runtime = task_env.build_task_runtime(config, **runtime_inputs)
            again = task_env.build_task_runtime(config, **runtime_inputs)
        for built in (runtime, again):
            assert "ISTOTA_USER_TZ" not in built.env
            assert "ISTOTA_USER_TZ" not in built.proxy_ctx.base_env
        warned = [
            r for r in caplog.records
            if "testuser" in r.getMessage() and "never chose" in r.getMessage()
        ]
        assert len(warned) == 1
        _, prompt_zone = executor._resolve_user_tz(config, "testuser")
        assert prompt_zone == "UTC"

    def test_the_callers_connection_is_used(self, tmp_path, runtime_inputs, monkeypatch):
        """A caller holding a write transaction sees its own uncommitted row."""
        from istota import db, user_profiles

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        db.init_db(config.db_path)
        user_profiles.ensure_profile(config.db_path, "testuser", timezone="UTC")
        with db.get_db(config.db_path) as conn:
            user_profiles.update_profile(
                config.db_path, "testuser", conn=conn, timezone="Asia/Tokyo",
            )
            runtime = task_env.build_task_runtime(config, conn=conn, **runtime_inputs)
            conn.rollback()
        assert runtime.env["ISTOTA_USER_TZ"] == "Asia/Tokyo"

    def test_a_research_task_gets_the_zone_its_prompt_names(
        self, tmp_path, runtime_inputs, monkeypatch, make_task,
    ):
        """`__briefings__` has no profile; its prompt header reads
        `shared_block_timezone`, and the variable has to say the same."""
        from istota import db

        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        config = _config(tmp_path)
        config.briefings.shared_block_timezone = "Europe/Warsaw"
        db.init_db(config.db_path)
        runtime_inputs["task"] = make_task(
            id=1, user_id="__briefings__", source_type="shared_block_research",
        )
        runtime = task_env.build_task_runtime(config, **runtime_inputs)
        assert runtime.env["ISTOTA_USER_TZ"] == "Europe/Warsaw"
        _, prompt_zone = executor._resolve_user_tz(
            config, "__briefings__", task=runtime_inputs["task"],
        )
        assert prompt_zone == "Europe/Warsaw"

    def test_an_inherited_value_does_not_survive_a_bad_zone(
        self, tmp_path, runtime_inputs, monkeypatch,
    ):
        """A passthrough copy of the daemon's own variable would otherwise be
        what a script read when the user's zone is refused."""
        monkeypatch.setenv("ISTOTA_USER_TZ", "Europe/Paris")
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        from istota import db, user_profiles

        config = _config(tmp_path, passthrough_env_vars=["ISTOTA_USER_TZ"])
        db.init_db(config.db_path)
        user_profiles.ensure_profile(config.db_path, "testuser", timezone="Mars/Olympus")
        assert executor.build_clean_env(config)["ISTOTA_USER_TZ"] == "Europe/Paris"
        runtime = task_env.build_task_runtime(config, **runtime_inputs)
        assert "ISTOTA_USER_TZ" not in runtime.env
        assert "ISTOTA_USER_TZ" not in runtime.proxy_ctx.base_env


class TestAUsersOwnGitAccount:
    """Every task has its own user's Git account or none, and never the operator's."""

    OPERATOR = ("operator-lab-token", "operator-hub-token", "operator-lab", "operator-ns",
                "operator-reviewer", "operator-hub", "operator-org")

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, monkeypatch, make_task):
        import certifi
        from istota import db
        from istota.sandbox import net_guard
        from istota.skills._loader import load_skill_index

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        self.addresses = {"git.lan": ["192.168.1.20"], "forge.internal": ["10.0.0.7"]}
        monkeypatch.setattr(net_guard, "resolve_host", lambda host, port: self.addresses.get(host, []))
        self.tmp_path, self.make_task = tmp_path, make_task
        self.index = load_skill_index(Path("config/skills"), Path("src/istota/skills"))
        config = self.config = _config(tmp_path, credential_broker=CredentialBrokerConfig(enabled=True))
        config.admin_users = {"alice", "bob"}
        dev = config.developer
        dev.enabled, dev.repos_dir = True, str(tmp_path / "repos")
        dev.gitlab_url = "https://forge.internal"
        dev.gitlab_token, dev.github_token = self.OPERATOR[:2]
        dev.gitlab_username, dev.gitlab_default_namespace, dev.gitlab_reviewer = self.OPERATOR[2:5]
        dev.github_username, dev.github_default_owner = self.OPERATOR[5:]
        db.init_db(config.db_path)

    def _connect(self, user, forge="gitlab", **fields):
        from istota import db
        from istota.credentials import forge_accounts
        from istota.sandbox.developer_scope import Owner

        fields = {"url": f"https://git.{user}.example", "token": f"{user}-token", "username": f"{user}-bot",
                  "default_owner": f"{user}-team", "reviewer": f"{user}-reviewer", **fields}
        with db.get_db(self.config.db_path) as conn:
            forge_accounts.save_account(conn, self.config, Owner("user", user), forge, fields, actor=user)

    def _run(self, user, withheld=frozenset(), **kwargs):
        from istota import db

        temp, control = self.tmp_path / "temp" / user, self.tmp_path / "control" / user
        for path in (temp, control):
            path.mkdir(parents=True, exist_ok=True)
        with db.get_db(self.config.db_path) as conn:
            task_id = db.create_task(conn, user_id=user, prompt="p", source_type="talk",
                                     conversation_token="room-a")
        self.temp, self.dev_bin = temp, dev_bin(temp, task_id)
        return task_env.build_task_runtime(
            self.config, self.make_task(id=task_id, user_id=user, conversation_token="room-a"),
            user_temp_dir=temp, control_dir=control, task_attempt=1, selected_skills=["developer"],
            skill_index=self.index, is_admin=self.config.is_admin(user), user_resources=[],
            user_config=None, site_rules=SiteRules(), withheld_scopes=withheld, **kwargs)

    def _held(self, runtime):
        """Everything a task or its brokers were given, as text: both environments,
        every file, the broker's and the proxy's own copies of the config."""
        proxy, network = runtime.proxy_ctx, runtime.net_proxy_ctx
        files = [path.read_text() for path in sorted(self.temp.rglob("*")) if path.is_file()]
        accounts = [(a.url, a.token, a.username, a.default_owner, a.reviewer)
                    for a in network.broker.forge_accounts.values()]
        configs = [value for config in (network.broker.config, proxy.config)
                   for name, value in vars(config.developer).items() if name.startswith(("git", "hub"))]
        return repr((runtime.env, proxy.base_env, proxy.credential_env, proxy.skill_credential_map,
                     files, accounts, configs, sorted(network.allowed_hosts)))

    def test_two_admins_have_their_own_and_never_the_others(self):
        self._connect("alice")
        self._connect("bob")
        for user, other in (("alice", "bob"), ("bob", "alice")):
            runtime = self._run(user)
            assert runtime.env["GITLAB_URL"] == f"https://git.{user}.example"
            assert runtime.env["GITLAB_REVIEWER"] == f"{user}-reviewer"
            assert runtime.env["GITLAB_DEFAULT_NAMESPACE"] == f"{user}-team"
            assert runtime.env["GIT_CONFIG_KEY_0"] == f"credential.https://git.{user}.example.helper"
            assert f" {user}-bot\n" in (self.dev_bin / "git-credential-helper").read_text()
            assert f"git.{user}.example:443" in runtime.net_proxy_ctx.allowed_hosts
            assert runtime.net_proxy_ctx.broker.forge_accounts["gitlab"].token == f"{user}-token"
            held = self._held(runtime)
            assert f"{user}-token" in held
            assert f"{user}-token" not in repr((runtime.env, runtime.proxy_ctx.base_env))
            assert other not in held
            assert not [value for value in self.OPERATOR if value in held]

    def test_the_raw_token_is_in_the_proxys_env_alone_with_the_broker_off(self):
        self.config.security.credential_broker = CredentialBrokerConfig(enabled=False, enforce_reveal=False)
        self._connect("alice")
        runtime = self._run("alice")
        assert runtime.proxy_ctx.credential_env["GITLAB_TOKEN"] == "alice-token"
        assert "GITHUB_TOKEN" not in runtime.proxy_ctx.credential_env
        assert "alice-token" not in repr((runtime.env, runtime.proxy_ctx.base_env))

    def test_an_admin_without_an_account_keeps_public_clones_and_has_no_token(self):
        self._connect("alice")
        runtime = self._run("bob")
        assert {"registry.npmjs.org:443", "forge.internal:443", "github.com:443"} <= (
            runtime.net_proxy_ctx.allowed_hosts)
        assert "forge.internal" in (self.dev_bin / "istota-dev.json").read_text()
        assert runtime.net_proxy_ctx.broker.forge_accounts == {}
        assert not {"GITLAB_TOKEN", "GITHUB_TOKEN"} & {*runtime.env, *runtime.proxy_ctx.credential_env}
        held = self._held(runtime)
        assert "alice" not in held
        assert not [value for value in self.OPERATOR if value in held]

    def test_a_user_with_the_permission_uses_their_own(self):
        """Nobody but an admin could have a token before; theirs is not the operator's."""
        from istota import db, permissions

        self.config.admin_users = {"alice"}
        self._connect("bob")
        self.config.security.credential_broker = CredentialBrokerConfig(enabled=False, enforce_reveal=False)
        assert self._run("bob").proxy_ctx.credential_env.get("GITLAB_TOKEN") is None
        with db.get_db(self.config.db_path) as conn:
            permissions.grant(conn, "user", "bob", "develop", by="alice")
        runtime = self._run("bob")
        assert runtime.proxy_ctx.credential_env["GITLAB_TOKEN"] == "bob-token"
        assert runtime.env["GITLAB_REVIEWER"] == "bob-reviewer"

    def test_a_task_that_may_not_develop_holds_no_account_and_leaves_the_binding(self):
        """The rows are the user's, and another of their tasks may be using them."""
        from istota import db
        from istota.credentials.broker.bindings import get_binding

        self._connect("alice")
        runtime = self._run("alice", withheld=frozenset({"developer"}))
        assert runtime.net_proxy_ctx.broker.forge_accounts == {}
        assert "alice-token" not in self._held(runtime)
        with db.get_db(self.config.db_path) as conn:
            assert get_binding(conn, "alice", "forge.gitlab")["hosts"] == ["git.alice.example"]

    def test_the_binding_is_the_accounts_as_they_are_now(self, monkeypatch):
        """A disconnect while the task is starting leaves no row for a missing account."""
        from istota import db
        from istota.credentials import forge_accounts
        from istota.credentials.broker.bindings import get_binding
        from istota.sandbox.developer_scope import Owner

        self._connect("alice")
        load = forge_accounts.load_accounts

        def disconnected_after_the_read(config, owner, *, connection=None):
            accounts = load(config, owner, connection=connection)
            with db.get_db(config.db_path) as conn:
                forge_accounts.delete_account(conn, config, owner, "gitlab", actor="alice")
            return accounts

        monkeypatch.setattr(task_env, "load_accounts", disconnected_after_the_read)
        runtime = self._run("alice")
        assert runtime.net_proxy_ctx.broker.forge_accounts["gitlab"].token == "alice-token"
        with db.get_db(self.config.db_path) as conn:
            assert get_binding(conn, "alice", "forge.gitlab") is None
        assert load(self.config, Owner("user", "alice")) == {}

    def _json(self, name):
        import json

        return json.loads((self.dev_bin / name).read_text())

    def test_a_gitea_account_reaches_git_the_wrapper_and_the_prompt_variables(self):
        self._connect("alice", "gitea", url="https://git.alice.example/forge")
        runtime = self._run("alice")
        assert {name: value for name, value in runtime.env.items() if name.startswith("GITEA_")} == {
            "GITEA_URL": "https://git.alice.example/forge", "GITEA_DEFAULT_OWNER": "alice-team",
            "GITEA_REVIEWER": "alice-reviewer",
        }
        assert runtime.env["GIT_CONFIG_KEY_0"] == "credential.https://git.alice.example/forge.helper"
        assert "git.alice.example:443" in runtime.net_proxy_ctx.allowed_hosts
        assert self._json("forge-policy.json")["gitea"]["url"] == "https://git.alice.example/forge"
        assert self._json("istota-dev.json")["forges"]["gitea"] == {
            "url": "https://git.alice.example/forge"}

    def test_without_a_gitea_server_a_task_is_told_of_none(self):
        self._connect("alice")
        runtime = self._run("alice")
        assert not [name for name in runtime.env if name.startswith("GITEA_")]
        assert set(self._json("istota-dev.json")["forges"]) == {"gitlab", "github"}

    def test_a_task_after_a_disconnect_has_no_helper(self):
        from istota import db
        from istota.credentials import forge_accounts
        from istota.sandbox.developer_scope import Owner

        for forge in ("gitlab", "github", "gitea"):
            self._connect("alice", forge, url=f"https://{forge}.alice.example")
        self._run("alice")
        assert len(list(self.dev_bin.glob("git-credential-helper*"))) == 3
        with db.get_db(self.config.db_path) as conn:
            for forge in ("gitlab", "github", "gitea"):
                forge_accounts.delete_account(conn, self.config, Owner("user", "alice"), forge, actor="alice")
        runtime = self._run("alice")
        assert not list(self.dev_bin.glob("git-credential-helper*"))
        assert "GIT_CONFIG_COUNT" not in runtime.env

    def _skill_job(self, monkeypatch, skill="feeds"):
        """A module's scheduled job, as the scheduler runs it; the env its CLI was given."""
        import json
        import subprocess

        from istota import db, scheduler

        seen = {}

        def child(cmd, **kwargs):
            seen["env"] = dict(kwargs["env"])
            seen["files"] = [path.name for path in dev_bin(self.config.temp_dir / "alice", task_id).iterdir()]
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        monkeypatch.setattr(scheduler, "_run_capture", child)
        with db.get_db(self.config.db_path) as conn:
            task_id = db.create_task(conn, user_id="alice", prompt="", source_type="cli")
        ok, message = scheduler._execute_skill_task(self.make_task(
            id=task_id, user_id="alice", source_type="cli", skill=skill,
            skill_args=json.dumps(["run-scheduled"])), self.config)
        assert ok, message
        return seen

    def test_a_job_beside_a_running_task_leaves_its_logins_and_tools(self, monkeypatch):
        """A job whose skill wants no Git account runs the same hook, in the same
        temp directory, with no account in its config."""
        import shutil
        import subprocess

        self.config.temp_dir = self.tmp_path / "temp"
        self._connect("alice")
        env = self._run("alice").env
        tools = {name: shutil.which(name, path=env["PATH"]) for name in ("gh", "glab", "tea", "istota-dev")}
        assert all(tools.values()), tools
        helper = env["GIT_CONFIG_VALUE_0"]
        before = subprocess.run([helper, "get"], capture_output=True, text=True, check=True).stdout
        assert "username=alice-bot" in before

        self._skill_job(monkeypatch)

        assert {name: shutil.which(name, path=env["PATH"]) for name in tools} == tools
        after = subprocess.run([helper, "get"], capture_output=True, text=True, check=True).stdout
        assert after == before

    def test_a_skill_job_takes_its_own_files_away_when_it_ends(self, monkeypatch):
        self.config.temp_dir = self.tmp_path / "temp"
        seen = self._skill_job(monkeypatch)
        assert "istota-dev" in seen["files"]
        assert not list((self.config.temp_dir / "alice" / ".developer").iterdir())

    def _identity(self, runtime):
        env = runtime.env
        pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                 for i in range(int(env.get("GIT_CONFIG_COUNT", 0)))}
        return pairs.get("user.name"), pairs.get("user.email")

    def test_commits_carry_the_identity_of_the_tasks_own_user(self):
        """With or without an account, and only where the task may do development."""
        from istota import db
        from istota.credentials import forge_accounts
        from istota.sandbox.developer_scope import Owner

        with db.get_db(self.config.db_path) as conn:
            for user in ("alice", "carol"):
                forge_accounts.save_identity(
                    conn, Owner("user", user), user.title(), f"{user}@example.com", actor=user)
        assert self._identity(self._run("alice")) == ("Alice", "alice@example.com")
        self._connect("alice")
        assert self._identity(self._run("alice")) == ("Alice", "alice@example.com")
        assert self._identity(self._run("bob")) == (None, None)
        for runtime in (self._run("carol"), self._run("alice", withheld=frozenset({"developer"}))):
            assert "GIT_CONFIG_COUNT" not in runtime.env
            assert "@example.com" not in repr((runtime.env, runtime.proxy_ctx.base_env))

    @pytest.mark.parametrize("forge", ["gitlab", "gitea"])
    def test_a_private_forge_needs_the_grant_or_the_operators_own_address(self, forge):
        def reaches(runtime, host):
            proxy = runtime.net_proxy_ctx
            assert f"{host}:443" in proxy.allowed_hosts
            try:
                return bool(network_proxy.checked_addresses(host, 443, private_hosts=proxy.private_hosts))
            except network_proxy.UpstreamRefused:
                return False

        setattr(self.config.developer, f"{forge}_url", "https://forge.internal")
        self.config.developer.private_hosts = ["git.lan"]
        self._connect("alice", forge, url="https://git.lan")
        assert reaches(self._run("alice"), "git.lan")
        # Withdrawing the grant withdraws the reach, whatever was allowed at the save.
        self.config.developer.private_hosts = []
        assert not reaches(self._run("alice"), "git.lan")
        self._connect("bob", forge, url="https://forge.internal")
        assert reaches(self._run("bob"), "forge.internal")
        self._connect("alice", forge, url="https://git.alice.example")
        assert "git.alice.example" not in self._run("alice").net_proxy_ctx.private_hosts

    def test_a_limited_job_gets_no_private_host_from_an_account(self):
        self.config.developer.private_hosts = ["git.lan"]
        self._connect("alice", url="https://git.lan")
        runtime = self._run("alice", egress_hosts=frozenset({"git.lan"}))
        assert "git.lan" not in runtime.net_proxy_ctx.private_hosts
        assert self._run("alice", egress_hosts=frozenset({"news.example"})).net_proxy_ctx.allowed_hosts == {
            "news.example:443"}
