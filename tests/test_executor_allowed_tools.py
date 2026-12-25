"""`WebFetch` is available to every user, and an operator can take it back.

The native brain's `WebFetch` runs in the daemon's own network namespace,
outside the CONNECT allowlist a `claude_code` task is held to.
That asymmetry used to be answered with an identity gate: `build_allowed_tools`
withheld the tool from a non-admin whatever `[brain.native.web_fetch] enabled`
said, and `NativeBrain._build_tools` filters its in-process tool surface by
exactly the list this function returns.

The gate is gone (ISSUE-449). The egress it was standing in for has its own
policy on the same config block — `allow_hosts`, `block_hosts`,
`extra_blocked_cidrs`, `allowed_ports`, `allow_http`, the built-in SSRF
blocklist and `require_url_provenance` — and that policy binds every caller
identically, which an identity gate does not. `admin_only` keeps the old
posture for a deployment that wants it, and is off by default.

The CLI brains are unaffected either way — they run with
`--dangerously-skip-permissions` and never receive this list as an allowlist.
"""

from pathlib import Path
from unittest.mock import patch

from istota import db
from istota.brain import BrainResult
from istota.config import BrainConfig, Config, SecurityConfig, WebFetchConfig
from istota.executor import build_allowed_tools, build_prompt, execute_task


class TestWebFetchIsNotIdentityScopedByDefault:
    def test_non_admin_has_webfetch(self):
        assert "WebFetch" in build_allowed_tools(is_admin=False, skill_names=[])

    def test_admin_keeps_webfetch(self):
        assert "WebFetch" in build_allowed_tools(is_admin=True, skill_names=[])

    def test_the_default_answer_matches_the_config_default(self):
        """The keyword default and `WebFetchConfig.admin_only` are one answer.

        Two defaults for one decision is the `config_mapper` defect class: the
        dataclass says one thing, a caller's `.get(key, default)` says another,
        and which one a deployment gets depends on whether the block was
        written out. Asserted rather than assumed because the call site passes
        the config value and the keyword default only covers callers that do
        not.
        """
        assert WebFetchConfig().admin_only is False
        assert build_allowed_tools(
            is_admin=False, skill_names=[],
        ) == build_allowed_tools(
            is_admin=False, skill_names=[], web_fetch_admin_only=False,
        )

    def test_the_two_lists_are_identical(self):
        """Nothing at all is scoped by identity here now."""
        assert build_allowed_tools(is_admin=True, skill_names=[]) == (
            build_allowed_tools(is_admin=False, skill_names=[])
        )

    def test_websearch_is_not_scoped_either(self):
        """The two web tools are not the same boundary.

        `WebSearch` runs server-side at the provider and returns titles and
        URLs rather than page bodies, so it grants no egress from this host.
        Asserted so a later reader does not conclude the two moved together for
        the same reason.
        """
        for is_admin in (True, False):
            assert "WebSearch" in build_allowed_tools(
                is_admin=is_admin, skill_names=[],
            )

    def test_skill_names_still_do_not_change_the_list(self):
        base = build_allowed_tools(is_admin=False, skill_names=[])
        assert base == build_allowed_tools(
            is_admin=False, skill_names=["developer", "browse"],
        )


class TestAdminOnlyRestoresTheOldPosture:
    """`admin_only = true` is the operator's way back to the ISSUE-389 gate.

    Read unconditionally rather than only where the task routes to native,
    matching what the identity gate did: the asymmetry it addresses exists on a
    native-default deployment as well as in a room somebody pinned, and a rule
    that applied only to pinned rooms would leave a non-admin with more egress
    on the deployment default than in a pinned room.
    """

    def test_non_admin_loses_webfetch(self):
        assert "WebFetch" not in build_allowed_tools(
            is_admin=False, skill_names=[], web_fetch_admin_only=True,
        )

    def test_admin_keeps_it(self):
        assert "WebFetch" in build_allowed_tools(
            is_admin=True, skill_names=[], web_fetch_admin_only=True,
        )

    def test_webfetch_is_the_only_difference(self):
        admin = build_allowed_tools(
            is_admin=True, skill_names=[], web_fetch_admin_only=True,
        )
        non_admin = build_allowed_tools(
            is_admin=False, skill_names=[], web_fetch_admin_only=True,
        )
        assert set(admin) - set(non_admin) == {"WebFetch"}
        assert set(non_admin) - set(admin) == set()


class TestTheNativeToolSurfaceFollows:
    """The scoping is only worth anything because the native brain reads it.

    `build_allowed_tools` returning a shorter list is a fact about a list; what
    makes it a boundary is `_build_tools` filtering on it. Both directions, so
    the assertion cannot pass against a brain that never builds the tool.
    """

    def _brain_and_request(self, is_admin: bool, admin_only: bool = False):
        from istota.brain._types import BrainRequest
        from istota.brain.native import NativeBrain
        from istota.config import NativeBrainConfig

        brain = NativeBrain(NativeBrainConfig(model="m"), provider=object())
        req = BrainRequest(
            prompt="hi",
            allowed_tools=build_allowed_tools(
                is_admin=is_admin,
                skill_names=[],
                web_fetch_admin_only=admin_only,
            ),
            cwd=Path("/tmp"),
            env={},
            timeout_seconds=30,
        )
        return brain, req

    def test_non_admin_native_request_has_the_webfetch_tool(self):
        brain, req = self._brain_and_request(is_admin=False)
        assert "WebFetch" in [t.schema.name for t in brain._build_tools(req)]

    def test_admin_native_request_has_the_webfetch_tool(self):
        brain, req = self._brain_and_request(is_admin=True)
        assert "WebFetch" in [t.schema.name for t in brain._build_tools(req)]

    def test_admin_only_still_withholds_it_from_a_non_admin(self):
        brain, req = self._brain_and_request(is_admin=False, admin_only=True)
        assert "WebFetch" not in [t.schema.name for t in brain._build_tools(req)]


class TestTheWithheldCaseIsStated:
    """A withheld tool is said out loud rather than left as an absence.

    Under the identity gate a non-admin on a deployment with no browser service
    got no page-reading line at all: the tool was unregistered and the prompt
    said nothing, so the model had no way to tell the user why reading a page
    did not happen. That silence is the third thing ISSUE-449 asked about, and
    it survives `admin_only`, which is the setting that reintroduces it.

    The sentence is only true where the task would have carried the daemon-side
    tool, which is why the predicate asks the routing question that
    `build_allowed_tools` deliberately does not. `admin_only` only ever removes
    the native brain's own tool; a CLI-brain task keeps the `claude` CLI's
    `WebFetch` whatever the list says, so telling that user they have no fetch
    tool would be an absence asserted where there is none.
    """

    def _config(self, tmp_path, *, kind: str = "native", browser: bool = False,
                **web_fetch) -> Config:
        db.init_db(tmp_path / "t.db")
        config = Config(
            db_path=tmp_path / "t.db",
            skills_dir=tmp_path / "skills",
            bundled_skills_dir=tmp_path / "_empty",
            temp_dir=tmp_path / "temp",
        )
        config.skills_dir.mkdir(parents=True, exist_ok=True)
        config.brain.kind = kind
        config.browser.enabled = browser
        for k, v in web_fetch.items():
            setattr(config.brain.native.web_fetch, k, v)
        return config

    def _task(self):
        from istota import db

        return db.Task(
            id=1, status="running", source_type="talk", user_id="alice",
            prompt="read https://example.com", conversation_token="room1",
        )

    def test_non_admin_is_told_about_webfetch_by_default(self, tmp_path):
        system = build_prompt(
            self._task(), [], self._config(tmp_path), is_admin=False,
        ).system
        assert "Reading web pages: WebFetch fetches a URL" in system

    def test_non_admin_is_told_why_it_is_missing_under_admin_only(self, tmp_path):
        system = build_prompt(
            self._task(), [], self._config(tmp_path, admin_only=True),
            is_admin=False,
        ).system
        assert "restricted to administrators" in system
        assert "Reading web pages: WebFetch fetches a URL" not in system

    def test_an_admin_under_admin_only_is_told_nothing_new(self, tmp_path):
        system = build_prompt(
            self._task(), [], self._config(tmp_path, admin_only=True),
            is_admin=True,
        ).system
        assert "Reading web pages: WebFetch fetches a URL" in system
        assert "restricted to administrators" not in system

    def test_a_disabled_tool_is_not_blamed_on_administrators(self, tmp_path):
        """`enabled = false` is an operator withdrawing the tool from everyone.

        The wording names administrators, so it must not be reached by a
        deployment where the reason is something else. What a non-admin is told
        there is the pre-ISSUE-449 line, which overstates the tool on a native
        deployment with it switched off — that inconsistency predates this
        change, is on the `enabled` axis rather than the identity one, and is
        left alone deliberately rather than papered over here.
        """
        system = build_prompt(
            self._task(), [],
            self._config(tmp_path, enabled=False, admin_only=True),
            is_admin=False,
        ).system
        assert "restricted to administrators" not in system

    def test_the_browser_branch_keeps_its_remedy(self, tmp_path):
        """A deployment with the browse skill up has a working route.

        So the withheld case there drops the WebFetch fallback sentence and
        says nothing further — an absence with a remedy beside it is not the
        silence ISSUE-449 was about.
        """
        system = build_prompt(
            self._task(), [],
            self._config(tmp_path, browser=True, admin_only=True),
            is_admin=False,
        ).system
        assert "prefer the browse skill" in system
        assert "lightweight fallback" not in system
        assert "restricted to administrators" not in system

    def test_a_harnessed_cli_task_is_told_it_has_webfetch(self, tmp_path):
        """The harness offers the daemon-side WebFetch (part 2, Stage 2), so a
        harnessed task gets the native line."""
        config = self._config(tmp_path, kind="claude_code")
        system = build_prompt(self._task(), [], config, is_admin=True).system
        assert "Reading web pages: WebFetch fetches a URL" in system
        assert "no fetch tool" not in system

    def test_a_harnessed_cli_task_with_the_browser_keeps_the_fallback(self, tmp_path):
        config = self._config(tmp_path, kind="claude_code", browser=True)
        system = build_prompt(self._task(), [], config, is_admin=True).system
        assert "prefer the browse skill" in system
        assert "lightweight fallback" in system

    def test_a_harnessed_cli_task_with_webfetch_off_has_no_fetch_tool(self, tmp_path):
        """The CLI's own WebFetch is denied on the harness, so with the
        daemon-side tool switched off there is none."""
        config = self._config(tmp_path, kind="claude_code", enabled=False)
        system = build_prompt(self._task(), [], config, is_admin=True).system
        assert "WebFetch fetches a URL" not in system
        assert "you have no fetch tool on this deployment" in system

    def test_a_harnessed_cli_non_admin_under_admin_only_is_told_why(self, tmp_path):
        """`admin_only` now removes the only fetch tool a CLI task has."""
        config = self._config(tmp_path, kind="claude_code", admin_only=True)
        system = build_prompt(self._task(), [], config, is_admin=False).system
        assert "restricted to administrators" in system
        assert "Reading web pages: WebFetch fetches a URL" not in system

    def test_a_native_task_keeps_its_webfetch(self, tmp_path):
        config = self._config(tmp_path)
        system = build_prompt(self._task(), [], config, is_admin=True).system
        assert "Reading web pages: WebFetch fetches a URL" in system


class TestTheUntrustedInputGuardrailsFollowTheTool:
    """`untrusted_input` is folded in wherever the tool is actually built.

    The predicate used to short-circuit on `is_admin`, which was correct only
    because the tool was withheld on that same axis. It now asks the question
    the fold is about — will this task have the tool — so a non-admin's native
    task gets the inbound-handling guidance it is now able to need.
    """

    def _task(self, **kw):
        from istota import db

        defaults = dict(
            id=1, status="running", source_type="talk", user_id="alice",
            prompt="hi", conversation_token="room1", brain="native",
        )
        defaults.update(kw)
        return db.Task(**defaults)

    def _config(self, tmp_path, **web_fetch) -> Config:
        config = Config(
            db_path=tmp_path / "t.db",
            skills_dir=tmp_path / "skills",
            bundled_skills_dir=tmp_path / "_empty",
            temp_dir=tmp_path / "temp",
        )
        config.skills_dir.mkdir(parents=True, exist_ok=True)
        config.brain.kind = "native"
        for k, v in web_fetch.items():
            setattr(config.brain.native.web_fetch, k, v)
        return config

    def test_non_admin_native_task_folds_it_in(self, tmp_path):
        from istota.executor import _native_web_fetch_enabled

        assert _native_web_fetch_enabled(
            self._task(), self._config(tmp_path), False,
        )

    def test_admin_only_takes_it_back_out_for_a_non_admin(self, tmp_path):
        from istota.executor import _native_web_fetch_enabled

        config = self._config(tmp_path, admin_only=True)
        assert not _native_web_fetch_enabled(self._task(), config, False)
        assert _native_web_fetch_enabled(self._task(), config, True)

    def test_a_disabled_tool_folds_nothing_in_for_anyone(self, tmp_path):
        from istota.executor import _native_web_fetch_enabled

        config = self._config(tmp_path, enabled=False)
        assert not _native_web_fetch_enabled(self._task(), config, True)
        assert not _native_web_fetch_enabled(self._task(), config, False)

    def test_a_harnessed_cli_task_folds_it_in(self, tmp_path):
        """The harness offers the daemon-side tool, so the guardrails follow."""
        from istota.executor import _native_web_fetch_enabled

        config = self._config(tmp_path)
        config.brain.kind = "claude_code"
        task = self._task(brain=None)
        assert _native_web_fetch_enabled(task, config, False)
        config.brain.native.web_fetch.admin_only = True
        assert not _native_web_fetch_enabled(task, config, False)
        assert _native_web_fetch_enabled(task, config, True)

    def test_a_cli_task_with_the_tool_disabled_folds_nothing_in(self, tmp_path):
        from istota.executor import _native_web_fetch_enabled

        config = self._config(tmp_path, enabled=False)
        config.brain.kind = "claude_code"
        assert not _native_web_fetch_enabled(self._task(brain=None), config, True)


class TestTheHarnessWebFetchPolicy:
    """`HarnessSpec.web_fetch`: the native policy where the grant names the tool."""

    def _config(self, **web_fetch) -> Config:
        config = Config()
        for k, v in web_fetch.items():
            setattr(config.brain.native.web_fetch, k, v)
        return config

    def test_granted_and_enabled_gives_the_configured_policy(self):
        from istota.executor import harness_web_fetch_policy

        config = self._config(block_hosts=["blocked.test"], require_url_provenance=True)
        policy = harness_web_fetch_policy(config, ["Read", "WebFetch"])
        assert policy is not None and policy.enabled
        assert policy.block_hosts == ("blocked.test",)
        assert policy.require_url_provenance is True

    def test_a_grant_without_webfetch_gives_none(self):
        from istota.executor import harness_web_fetch_policy

        assert harness_web_fetch_policy(self._config(), ["Read", "Bash"]) is None

    def test_a_disabled_tool_gives_none(self):
        from istota.executor import harness_web_fetch_policy

        config = self._config(enabled=False)
        assert harness_web_fetch_policy(config, ["Read", "WebFetch"]) is None


class _RecordingBrain:
    model_namespace = "anthropic"
    supports_steering = False

    def __init__(self):
        self.requests = []

    def resolve_model_name(self, name):
        return name

    def validate_alias_override(self, name, target):
        return []

    def execute(self, req):
        self.requests.append(req)
        return BrainResult(success=True, result_text="ok", stop_reason="completed")


class TestAPersonalBriefingHasNoTools:
    """The daemon gathers a briefing's sources before the model starts, so the
    model only formats text. Through `execute_task`, because the request is the
    only thing a brain reads: an empty list is what keeps it text-only."""

    def _config(self, tmp_path, *, kind="claude_code", fallback=None):
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        skills_dir = tmp_path / "config" / "skills"
        skills_dir.mkdir(parents=True)
        return Config(
            db_path=db_path,
            skills_dir=skills_dir,
            temp_dir=tmp_path / "temp",
            workspace_path=tmp_path / "workspace",
            model="claude-sonnet-4-6",
            security=SecurityConfig(skill_proxy_enabled=False),
            brain=BrainConfig(kind=kind, fallback=fallback),
        )

    def _request(self, tmp_path, config, source_type, user_id="alice"):
        (tmp_path / "temp" / user_id).mkdir(parents=True)
        brain = _RecordingBrain()
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(
                conn, prompt="do the thing", user_id=user_id, source_type=source_type,
            )
            task = db.get_task(conn, task_id)
            with patch("istota.executor.make_brain", return_value=brain):
                execute_task(task, config, [], conn=conn)
        assert brain.requests, "the brain was never called"
        return brain.requests[-1]

    def test_a_briefing_request_has_no_tools_and_no_harness(self, tmp_path):
        req = self._request(tmp_path, self._config(tmp_path), "briefing")
        assert req.allowed_tools == []
        assert req.harness is None

    def test_a_text_only_cli_request_has_the_cli_env(self, tmp_path, monkeypatch):
        """With no harness the CLI's env is `req.env`, so it has to be a CLI env
        and not the task's, which holds no credential by design."""
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-cli-credential")
        monkeypatch.setenv("ISTOTA_CLI_AUTH", "subscription")
        req = self._request(tmp_path, self._config(tmp_path), "briefing")
        assert req.env.get("CLAUDE_CODE_OAUTH_TOKEN") == "the-cli-credential"
        assert req.env.get("CLAUDE_CODE_DISABLE_ATTACHMENTS") == "1"

    def test_an_ordinary_task_env_still_holds_no_cli_credential(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-cli-credential")
        monkeypatch.setenv("ISTOTA_CLI_AUTH", "subscription")
        req = self._request(tmp_path, self._config(tmp_path), "scheduled")
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in req.env
        assert req.harness.cli_env.get("CLAUDE_CODE_OAUTH_TOKEN") == "the-cli-credential"

    def test_a_tasks_request_carries_the_vpns_hosts_for_either_brain(self, tmp_path):
        config = self._config(tmp_path)
        config.vpn.enabled = True
        config.vpn.hosts = ["listed.example"]
        req = self._request(tmp_path, config, "scheduled")
        assert req.vpn.hosts == ("listed.example",)
        assert req.harness.web_fetch.vpn_hosts == ("listed.example",)
        config.vpn.uses = ["browser", "feeds"]
        req = self._request(tmp_path, config, "scheduled", user_id="bob")
        assert req.vpn.hosts == req.harness.web_fetch.vpn_hosts == ()

    def test_a_tasks_request_carries_the_installs_own_names_for_either_brain(self, tmp_path):
        config = self._config(tmp_path)
        config.site.hostname = "localhost:8181"
        config.site.public_hostname = "istota.example.com"
        req = self._request(tmp_path, config, "scheduled")
        assert req.own_hosts == req.harness.web_fetch.own_hosts == ("istota.example.com",)

    def test_a_native_fallback_to_the_cli_reuses_a_request_with_no_harness(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-cli-credential")
        monkeypatch.setenv("ISTOTA_CLI_AUTH", "subscription")
        config = self._config(tmp_path, kind="native", fallback="claude_code")
        req = self._request(tmp_path, config, "briefing")
        assert req.allowed_tools == []
        assert req.harness is None
        assert req.env.get("CLAUDE_CODE_OAUTH_TOKEN") == "the-cli-credential"

    def test_the_system_half_names_no_tools(self, tmp_path):
        req = self._request(tmp_path, self._config(tmp_path), "briefing")
        system = req.composed_system_prompt_path.read_text()
        assert "## Available tools" not in system
        assert "## Important rules" in system

    def test_an_ordinary_task_keeps_its_tools_and_section(self, tmp_path):
        req = self._request(tmp_path, self._config(tmp_path), "scheduled")
        assert "Bash" in req.allowed_tools
        assert req.harness is not None
        assert "## Available tools" in req.composed_system_prompt_path.read_text()

    def test_group_briefing_research_keeps_its_tools(self, tmp_path):
        config = self._config(tmp_path)
        config.browser.enabled = True
        with patch("istota.executor.public_posture_refusal", return_value=None):
            req = self._request(
                tmp_path, config, "group_briefing_research", user_id="__briefings__",
            )
        assert "Bash" in req.allowed_tools
        assert "## Available tools" in req.composed_system_prompt_path.read_text()
