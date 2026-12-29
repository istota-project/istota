"""The developer / commit / code_review document split.

These run against the *real* bundled skill tree rather than synthetic
``SkillMeta`` fixtures. The thing under test is what actually ships in
``src/istota/skills/``, so a fixture that restates the frontmatter would pass
whatever the shipped files happen to say.
"""

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from istota.sandbox import forge_cli
from istota.skills._loader import (
    _BUNDLED_SKILLS_DIR,
    build_disclosure_index,
    expand_companions,
    load_skill_index,
)
from istota.storage import WORKFLOW_EXAMPLE


@pytest.fixture(scope="module")
def bundled_index():
    """The real bundled skill index, with no operator overrides."""
    return load_skill_index(Path("/nonexistent-operator-skills-dir"))


class TestDocumentSplit:
    def test_both_new_skills_load(self, bundled_index):
        assert "commit" in bundled_index
        assert "code_review" in bundled_index

    def test_developer_declares_its_companions(self, bundled_index):
        declared = bundled_index["developer"].companion_skills
        assert set(declared) == {"commit", "code_review", "untrusted_input"}

    def test_expand_companions_returns_all_three(self, bundled_index):
        # Order is the resolver's business; membership is the contract.
        companions = expand_companions(["developer"], bundled_index)
        assert set(companions) == {"commit", "code_review", "untrusted_input"}

    def test_code_review_carries_untrusted_input(self, bundled_index):
        """Findings are model text about a possibly-foreign diff."""
        assert "untrusted_input" in bundled_index["code_review"].companion_skills

    def test_developer_declares_untrusted_input_directly(self, bundled_index):
        """Companion expansion is one level (``_loader.expand_companions``), so
        code_review's own companions are NOT resolved when `developer` is the
        thing being pulled. Declaring it on code_review alone would mean the
        guardrails never arrive on the main path."""
        second_level = expand_companions(["code_review"], bundled_index)
        assert "untrusted_input" in second_level, "precondition: code_review declares it"

        first_level = expand_companions(["developer"], bundled_index)
        assert "untrusted_input" in first_level, (
            "developer must declare untrusted_input itself; one-level expansion "
            "will not reach it through code_review"
        )

    def test_developer_and_code_review_need_the_permission_and_not_an_admin(self, bundled_index):
        for name in ("developer", "code_review", "gitea"):
            assert bundled_index[name].requires_permission == "develop"
            assert bundled_index[name].admin_only is False

    def test_commit_needs_nothing(self, bundled_index):
        """Anybody who can commit needs the scrub rules."""
        assert bundled_index["commit"].admin_only is False
        assert bundled_index["commit"].requires_permission == ""


class TestMenuEntries:
    """`triggers` no longer select anything; `description` is the menu line
    (``_loader.build_disclosure_index``). A skill without one is a blank row."""

    def test_every_bundled_skill_has_a_description(self, bundled_index):
        missing = sorted(n for n, m in bundled_index.items() if not (m.description or "").strip())
        assert missing == [], f"skills with no description (blank menu row): {missing}"

    def test_new_skills_render_a_menu_line(self, bundled_index):
        menu = build_disclosure_index(["commit", "code_review"], bundled_index)
        assert "- commit: " in menu
        assert "- code_review: " in menu
        # A blank description would render as a bare "- name:" with nothing after.
        for name in ("commit", "code_review"):
            entry = next(ln for ln in menu.splitlines() if ln.strip().startswith(f"- {name}:"))
            assert entry.split(f"- {name}:", 1)[1].strip(), f"blank menu line: {entry!r}"


class TestCliFlagMatchesReality:
    """A `cli: true` skill is dispatched as `python -m istota.skills.<name>`
    (``skill_client``) and is added to the proxy's allowlist off the flag alone
    (``executor``). Declaring the flag before the module exists turns a menu
    entry into a ModuleNotFoundError the first time anyone pulls it."""

    def test_cli_skills_are_runnable_as_modules(self, bundled_index):
        broken = []
        for name, meta in sorted(bundled_index.items()):
            if not meta.cli:
                continue
            skill_dir = _BUNDLED_SKILLS_DIR / name
            if not (skill_dir / "__main__.py").exists():
                broken.append(name)
        assert broken == [], (
            "skills declaring `cli: true` with no __main__.py, so "
            f"`python -m istota.skills.<name>` cannot run: {broken}"
        )

    def test_code_review_declares_its_cli(self, bundled_index):
        """The flag is what puts the module in `cli_skills` and so in the
        proxy's allowlist. Stage 1 deliberately withheld it; the module exists
        now, and `test_cli_skills_are_runnable_as_modules` above carries the
        invariant that it stays runnable."""
        assert bundled_index["code_review"].cli is True

    def test_code_review_declares_no_model_credential(self, bundled_index):
        """The reviewer's credentials are `model_caller_env`'s copy, built
        from config and injected into this skill alone; a manifest naming a
        model credential is refused at load (the model-catalogue spec,
        Stage 3), so the manifest declares only the repos directory."""
        specs = {spec.var: spec for spec in bundled_index["code_review"].env_specs}
        assert set(specs) == {"DEVELOPER_REPOS_DIR"}

        repos = specs["DEVELOPER_REPOS_DIR"]
        assert repos.sensitive is False, "a directory path is not a credential"
        assert repos.source == "setup_env", (
            "the value is the caller's own subtree of `developer.repos_dir`, "
            "which only the developer skill's setup_env hook can derive — and "
            "a `from: config` entry here would outrank that hook silently"
        )
        assert repos.config_path == "", (
            "a `from: setup_env` spec resolves to None by design; a config_path "
            "on it reads as a value that is never used"
        )


def _fenced_blocks(body: str):
    """Each ``` block, as its own string. The one fence parser in this file.

    Toggling on `line.startswith` misses an indented fence, which is the normal
    way to put a recipe inside a list item; `developer` has two, in the Error
    Handling bullets. Miss those and every following line is classified
    inversely, so a guard that only inspects runnable lines silently starts
    inspecting prose instead.

    The toggle assumes fences nest nowhere and come in pairs — true of this
    document, and it would break on a heredoc that printed three backticks.
    Kept in one place so that assumption has one home rather than three.
    """
    current, in_fence = [], False
    for line in body.splitlines():
        if line.lstrip().startswith("```"):
            if in_fence:
                yield "\n".join(current)
                current = []
            in_fence = not in_fence
            continue
        if in_fence:
            current.append(line)


def _fenced_lines(body: str):
    """Lines inside ``` blocks — the ones a model will copy and run."""
    for block in _fenced_blocks(body):
        yield from block.splitlines()


class TestReviewerEnvWiring:
    """ISSUE-289. The env manifest is what puts a value in front of the model,
    and the value `glab mr create --reviewer` needs is a username. The old
    `GITLAB_REVIEWER_ID` spec was fed by `developer.gitlab_reviewer_id`, whose
    name asked operators for the numeric user id `glab` rejects."""

    def _specs(self, bundled_index):
        return {spec.var: spec for spec in bundled_index["developer"].env_specs}

    def test_the_reviewer_variable_is_named_for_a_username(self, bundled_index):
        specs = self._specs(bundled_index)
        assert "GITLAB_REVIEWER_ID" not in specs
        assert "GITLAB_REVIEWER" in specs

    def test_the_reviewer_variable_reads_the_username_field(self, bundled_index):
        spec = self._specs(bundled_index)["GITLAB_REVIEWER"]
        assert spec.source == "config"
        assert spec.config_path == "developer.gitlab_reviewer"

    def test_the_reviewer_variable_is_gated_on_being_configured(self, bundled_index):
        """`--reviewer ""` is an error rather than a no-op, so an unconfigured
        reviewer has to be an absent variable, not an empty one."""
        spec = self._specs(bundled_index)["GITLAB_REVIEWER"]
        when = spec.when if isinstance(spec.when, list) else [spec.when]
        assert "developer.enabled" in when
        assert "developer.gitlab_reviewer" in when

    def test_the_retired_id_field_is_no_longer_exported(self, bundled_index):
        """`gitlab_reviewer_id` survives as config — it holds the numeric id,
        which is what its name always claimed — but nothing puts it in the
        model's environment any more."""
        paths = {spec.config_path for spec in bundled_index["developer"].env_specs}
        assert "developer.gitlab_reviewer_id" not in paths


class TestReviewerReachesTheTaskEnvironment:
    """The seam, rather than another read of the manifest.

    Every other test here asserts against the frontmatter or the body text.
    Neither proves the value arrives: the resolution runs through
    ``build_skill_env``, which applies the ``when`` gates and stringifies, and
    that is the path an MR actually depends on.
    """

    def _env(self, bundled_index, tmp_path, **developer_overrides):
        from unittest.mock import MagicMock

        from istota.config import Config, DeveloperConfig
        from istota.skills._env import EnvContext, build_skill_env

        fields = {"enabled": True, "repos_dir": str(tmp_path)}
        fields.update(developer_overrides)
        config = Config()
        config.developer = DeveloperConfig(**fields)
        ctx = EnvContext(
            config=config,
            task=MagicMock(id=1, user_id="alice", conversation_token="room1"),
            user_resources=[],
            user_config=None,
            user_temp_dir=tmp_path / "temp",
            is_admin=True,
        )
        return build_skill_env(["developer"], bundled_index, ctx)

    def test_a_configured_username_arrives_as_gitlab_reviewer(
        self, bundled_index, tmp_path
    ):
        env = self._env(bundled_index, tmp_path, gitlab_reviewer="reviewer-user")
        assert env["GITLAB_REVIEWER"] == "reviewer-user"

    def test_an_unset_reviewer_leaves_the_variable_absent(self, bundled_index, tmp_path):
        """Not empty — absent. `glab mr create --reviewer ""` is an error rather
        than a no-op, and the recipe tests the variable to decide whether to
        build the flag at all."""
        env = self._env(bundled_index, tmp_path, gitlab_reviewer="")
        assert "GITLAB_REVIEWER" not in env

    def test_a_gitea_account_arrives_and_its_address_only_when_set(self, bundled_index, tmp_path):
        """The other two addresses have defaults. An empty one here would tell a
        user with no such server that there is one."""
        def gitea(**fields):
            env = self._env(bundled_index, tmp_path, **fields)
            return {name: value for name, value in env.items() if name.startswith("GITEA_")}

        assert gitea() == {}
        assert gitea(gitea_url="https://git.example.com") == {"GITEA_URL": "https://git.example.com"}
        assert gitea(gitea_url="https://git.example.com", gitea_token="t",
                     gitea_default_owner="acme", gitea_reviewer="bob") == {
            "GITEA_URL": "https://git.example.com", "GITEA_TOKEN": "t",
            "GITEA_DEFAULT_OWNER": "acme", "GITEA_REVIEWER": "bob",
        }

    def test_the_retired_id_reaches_nothing(self, bundled_index, tmp_path):
        env = self._env(
            bundled_index, tmp_path, gitlab_reviewer="", gitlab_reviewer_id="1234567"
        )
        assert "GITLAB_REVIEWER" not in env
        assert "GITLAB_REVIEWER_ID" not in env


class TestBodiesDoNotContradict:
    """The three bodies arrive in one response, so a rule stated in one and
    broken in another is a live contradiction the model has to resolve. These
    are the ones that are mechanically checkable."""

    def _body(self, name):
        return (_BUNDLED_SKILLS_DIR / name / "skill.md").read_text()

    @pytest.mark.parametrize("name", ["developer", "commit", "code_review"])
    def test_no_blanket_staging(self, name):
        """`commit` forbids blanket staging; a worktree holds copied .env files
        and stray fixtures, and this repo is public. The first cut of the split
        left a `git add -A` behind in an untouched section of `developer`."""
        body = self._body(name)
        # Only a line that *is* the command counts. Prose forbidding it ("Never
        # `git add -A`") is the point of the rule, not a violation of it.
        offending = [
            line.strip()
            for line in body.splitlines()
            if line.strip().startswith(("git add -A", "git add --all", "git add ."))
        ]
        assert offending == [], f"{name} instructs blanket staging: {offending}"

    def test_a_runnable_skill_does_not_call_itself_unavailable(self, bundled_index):
        """Stage 1 shipped a `code_review` body headed "Status: not yet
        available", telling the model to skip the review and land the work. Turn
        `cli: true` on without rewriting that and the skill is simultaneously
        advertised in the proxy allowlist and documented as nonexistent — the
        model reads the body, so the body wins.
        """
        for name, meta in sorted(bundled_index.items()):
            if not meta.cli:
                continue
            body = self._body(name).lower()
            for claim in ("does not exist yet", "not yet available", "until it lands"):
                assert claim not in body, (
                    f"{name} declares `cli: true` but its body still says {claim!r}"
                )

    def test_code_review_tells_the_model_to_extend_the_bash_timeout(self):
        """The sandboxed model calls the CLI through its own Bash tool, whose
        limit is 120s. A two-agent review on a real diff exceeds that routinely,
        so the tool call dies while the review runs on and is paid for. The
        feature does not work at default settings without this instruction, which
        is why it is a spec requirement and not an implementation detail."""
        body = self._body("code_review")
        assert "timeout" in body.lower()
        assert "istota-skill code_review run" in body

    def test_no_retired_api_wrapper_variables(self):
        """`setup_env` stopped exporting `GITLAB_API_CMD` / `GITHUB_API_CMD`
        when the forge wrapper landed. A body still naming them tells the model
        to run `$GITHUB_API_CMD GET ...`, which expands to the empty string and
        executes `GET` as a command — an unset variable in a shell recipe fails
        as a typo, not as a missing feature."""
        body = self._body("developer")
        for var in ("GITLAB_API_CMD", "GITHUB_API_CMD"):
            assert var not in body, f"developer still references ${var}"

    def test_forge_verbs_are_the_real_cli(self):
        """The point of the wrapper: the model types what a person would type,
        and the full flag surface is reachable."""
        body = self._body("developer")
        for verb in ("gh pr create", "glab mr create", "gh pr checks"):
            assert verb in body, f"developer does not document `{verb}`"

    def test_reviewer_is_requested_not_reviewed(self):
        """The old recipe posted `{"reviewers": [...]}` to
        `POST /repos/:o/:r/pulls/:n/reviews`, which creates a *review*.
        Requesting a reviewer is `.../requested_reviewers`, which the endpoint
        allowlist did not admit — so the correct call was blocked and the wrong
        one never requested anybody. `gh pr create --reviewer` replaces both."""
        body = self._body("developer")
        assert "--reviewer" in body
        for line in _fenced_lines(body):
            assert "/reviews" not in line, (
                f"developer still posts to the pull-request reviews endpoint: {line!r}"
            )

    def test_the_mr_recipe_reads_the_username_reviewer_variable(self):
        """ISSUE-289. `glab mr create --reviewer` resolves by username, and the
        variable the recipe read was called `GITLAB_REVIEWER_ID`, so operators
        set a numeric user id in it. `glab` answers `failed to find user by
        name` and — because the recipe builds the flag rather than failing —
        every agent-authored MR opened with nobody assigned. The variable now
        carries a username and is named for one."""
        body = self._body("developer")
        assert "GITLAB_REVIEWER_ID" not in body, (
            "developer still reads $GITLAB_REVIEWER_ID, which the executor no "
            "longer exports; the flag would be built from an empty value"
        )
        assert "${GITLAB_REVIEWER:-}" in body
        assert "--reviewer $GITLAB_REVIEWER" in body

    def test_does_not_advertise_run_download(self):
        """`gh run download` redirects to a per-request Azure blob shard, and
        the only allowlist entry covering it is `*.blob.core.windows.net` — all
        of Azure Blob Storage, reachable from the sandbox. So the verb must not
        appear in a runnable recipe: it would die at the CONNECT proxy. Naming
        it in prose is required rather than forbidden — the spec asks for the
        reason in writing so the next reader does not "fix" the allowlist."""
        body = self._body("developer")
        for line in _fenced_lines(body):
            assert "gh run download" not in line, (
                f"developer puts `gh run download` in a runnable block: {line!r}"
            )
        assert "gh run download" in body, (
            "developer should say why the verb is unavailable, not stay silent"
        )

    def test_credential_conduct_rule_describes_the_real_mechanism(self):
        """Defect 4. The old rule said tokens "are embedded in helper scripts
        and never exposed as environment variables", then told the model not to
        read them out. Both halves were wrong — there are no token-bearing
        helper scripts any more — and a rule that misdescribes its own mechanism
        teaches the model a false model of the boundary."""
        body = self._body("developer")
        assert "embedded in helper scripts" not in body
        # And the replacement is actually there. Without this, deleting the
        # whole Credentials paragraph leaves the test green, which is the
        # opposite of what defect 4 asks for — the spec says *replace* the
        # rule, so replacement is the property under test.
        assert "not a claim that you would be stopped" in body, (
            "the conduct rule must not imply the model would be prevented"
        )
        assert "accident guard, not a security boundary" in body, (
            "the refused-verb list must not be described as a boundary"
        )

    def test_a_zero_exit_from_an_install_is_not_evidence_it_completed(self):
        """ISSUE-318. `npm install` exits 0 when a package's postinstall binary
        fetch is refused at the network boundary: npm suppresses lifecycle
        script output by default, so the run prints `added N packages`, exits
        0, and leaves an empty cache directory where the browser should be. The
        boundary rule above it is unreachable from there — nothing was printed,
        so there is no host to name and no reason to stop — and the failure
        resurfaces much later as a missing binary in a test run."""
        body = self._body("developer")
        assert "not evidence it completed" in body, (
            "developer must say a zero exit from an install does not prove a "
            "postinstall fetch succeeded"
        )
        assert "--foreground-scripts" in body, (
            "the only way to see a suppressed postinstall error has to be named"
        )
        assert "PUPPETEER_SKIP_DOWNLOAD" in body, (
            "a skip variable is what makes the outcome honest rather than "
            "silently empty; name at least one"
        )

    def test_the_boundary_is_named_in_the_shape_plain_node_reports_it(self):
        """ISSUE-318, second half. The sandbox exports `HTTPS_PROXY`, so npm,
        `uv`, `git` and `curl` are refused at the proxy against a CONNECT they
        name themselves.
        Plain Node does not read proxy environment, so a postinstall script
        written in JS never reaches the proxy: it resolves DNS inside
        `--unshare-net` and fails with `EAI_AGAIN`. That reads as a transient
        DNS problem and invites exactly the retry the boundary rule forbids, so
        the rule has to name the shape as well as the answer."""
        body = self._body("developer")
        assert "EAI_AGAIN" in body, (
            "the boundary rule must name the DNS error shape a plain Node "
            "postinstall reports, or the model reads the refusal as a flake"
        )

    @pytest.mark.parametrize("name", ["developer", "commit", "code_review"])
    def test_no_recipe_runs_a_command_under_a_near_ceiling_timeout(self, name):
        """D3. `timeout 590` inside a 600-second tool cap is the pattern the
        2026-08-20 incident kept hitting: it guarantees a kill at the moment a
        long run might have finished, and discards everything the run produced.
        Four such attempts in forty minutes yielded no coverage at all. The
        body now prescribes a detached run instead, and this is what keeps the
        old pattern from being written back in as an obvious-looking fix.

        Scoped to fenced code, because the prose has to be free to *name* the
        pattern it forbids — a check over the whole body would fail on the
        rule's own explanation of itself. Extraction goes through
        `_fenced_lines`, not a local regex: the D3 recipe's fence is indented
        under a list item, and an anchored `^```` misses every such block while
        still finding enough unindented ones to look like it worked."""
        import re

        near_ceiling = [
            m.group(0)
            for line in _fenced_lines(self._body(name))
            for m in re.finditer(r"\btimeout\s+(\d{3,})\b", line)
            if int(m.group(1)) >= 300
        ]
        assert near_ceiling == [], (
            f"a {name} recipe wraps a command in a near-ceiling timeout: {near_ceiling}"
        )

    def test_the_detached_run_recipe_records_its_exit_status(self):
        """D3, and the rule three bullets above it: the exit status is the
        result. A detached run reports nothing back through the tool call, so
        if the recipe does not write its status to a file there is no way to
        read one — leaving the model to infer pass or fail from log text, which
        is exactly what the pipefail rule exists to forbid.

        Also pins `setsid`. The Bash tool kills its whole process group in a
        `finally` (`session/tools/bash.py`), on the normal return as much as on
        an interrupt, so a merely backgrounded run is dead the moment the call
        that started it finishes — and the recipe would then be a slower way of
        getting nothing."""
        recipe = "\n".join(_fenced_lines(self._body("developer")))
        assert ".check.status" in recipe, "the detached run records no exit status"
        assert "echo $? >" in recipe, "the status file is written without $?"
        assert "setsid" in recipe, (
            "a backgrounded run without its own session is killed by the group "
            "kill when the starting bash call returns"
        )

    def test_the_detached_run_recipe_actually_backgrounds_and_reports(self, tmp_path):
        """Run the recipe's own line rather than describe it.

        Two drafts of this recipe were wrong in the same way and both looked
        right: `&` binds looser than `&&` and looser than `;`, so
        `cd "$D" && cmd &` backgrounds the `cd`, and `cmd > log; echo $? > st &`
        backgrounds only the `echo` and runs the suite in the foreground —
        which is precisely the blocking behaviour the bullet exists to avoid,
        while still producing a correct-looking status file at the end.

        `setsid` is stripped here: it is absent on the macOS dev machines and
        the property it buys (escaping the Bash tool's process-group kill) is
        not observable from a plain pytest run. The pinning assertion above
        covers it."""
        import re
        import subprocess

        line = next(
            (ln for ln in _fenced_lines(self._body("developer")) if "setsid" in ln),
            None,
        )
        assert line is not None, "no detached-run line found in the body"
        # A one-second command exiting 7 stands in for the suite.
        line = line.replace("setsid ", "").strip()
        line = re.sub(r"uv run pytest[^>]*", 'sh -c "sleep 1; exit 7" ', line)
        assert "sleep 1" in line, f"substitution missed the runner: {line!r}"

        poll = f'cd "{tmp_path}" && cat .check.status 2>/dev/null || echo still running'
        script = (
            f'cd "{tmp_path}" || exit 1\n'
            "rm -f .check.status\n"
            f"{line}\n"
            "sleep 0.3\n"
            f'echo "during=$({poll})"\n'
            "sleep 1.5\n"
            f'echo "after=$({poll})"\n'
        )
        out = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, timeout=30
        ).stdout

        # Backgrounded: the poll taken 0.3s in must not already have the answer.
        assert "during=still running" in out, out
        # And the status file carries the exit code, not the log text.
        assert "after=7" in out, out
        assert (tmp_path / ".check.log").exists()

    def test_the_worker_cap_names_the_variable_xdist_actually_reads(self):
        """D2. The cap is only worth stating if it takes effect, and an env var
        the runner does not read fails silently — the suite claims every core
        exactly as before and nothing says so. Asserted against the installed
        xdist rather than against the string, so a rename upstream fails here
        instead of on a shared host under load."""
        from xdist import plugin

        from tests.support.drift import source_of

        source = source_of(plugin)
        assert "PYTEST_XDIST_AUTO_NUM_WORKERS" in source, (
            "xdist no longer reads this variable; the skill's worker cap is inert"
        )
        assert "PYTEST_XDIST_AUTO_NUM_WORKERS" in self._body("developer")

    def test_the_review_body_says_to_commit_first(self):
        """The review resolves a commit range, so a dirty worktree reviews an
        empty diff and comes back clean for the wrong reason. The developer
        body used to carry this as lifecycle step ordering; with the lifecycle
        gone it belongs to the tool that has the property."""
        body = self._body("code_review")
        assert "Commit first" in body
        assert "empty diff" in body

    def test_the_review_body_does_not_mandate_when(self):
        """`code_review` rides as a companion in the same response as
        `developer`, so a mandate here is exactly as binding as one there."""
        body = self._body("code_review")
        assert "Whenever you are asked to" in body
        for mandate in ("unless the change is Fast tier",
                        "Fast-tier changes are not reviewed"):
            assert mandate not in body, (
                f"{mandate!r} re-imposes a review policy, and names a tier the "
                "developer skill no longer defines"
            )
    """The whole reason the split is safe: pulling `developer` from the menu
    delivers all three bodies in the same response, so the commit scrub rules
    and the review gate are never a second round trip the model may skip."""

    def _config(self, tmp_path, monkeypatch, *, user="alice", admins=("alice",)):
        from istota.config import Config, UserConfig

        config = Config(
            db_path=tmp_path / "istota.db",
            temp_dir=tmp_path / "tmp",
            workspace_path=tmp_path,
            bundled_skills_dir=_BUNDLED_SKILLS_DIR,
            skills_dir=tmp_path / "operator_skills",
            users={user: UserConfig()},
            admin_users=set(admins),
        )
        monkeypatch.setattr("istota.config.load_config", lambda *a, **kw: config)
        monkeypatch.setenv("ISTOTA_USER_ID", user)
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        return config

    def test_show_developer_carries_both_companion_bodies(self, tmp_path, monkeypatch, capsys):
        import argparse

        from istota.skills.skills import cmd_show

        self._config(tmp_path, monkeypatch)
        cmd_show(argparse.Namespace(name="developer"))
        out = capsys.readouterr().out

        assert "<!-- companion: commit -->" in out
        assert "<!-- companion: code_review -->" in out
        # Not just the delimiters — the bodies behind them.
        assert "Never `git add -A`" in out
        assert "A `skipped` review is not a clean review." in out
        # And the spine itself.
        assert "machinery, not method" in out

    def test_a_user_with_the_permission_gets_the_same_and_others_are_refused(
        self, tmp_path, monkeypatch, capsys
    ):
        import argparse

        from istota import db, permissions
        from istota.skills.skills import cmd_show

        config = self._config(tmp_path, monkeypatch, user="alice", admins=("boss",))
        for name in ("developer", "code_review"):
            with pytest.raises(SystemExit):
                cmd_show(argparse.Namespace(name=name))
            assert "needs the develop permission" in capsys.readouterr().out

        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            permissions.grant(conn, "user", "alice", "develop", by="boss")
        cmd_show(argparse.Namespace(name="developer"))
        assert "<!-- companion: code_review -->" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# ISSUE-337: the workflow defers, the deployment's mechanics do not.

# Anything naming a run wider than the change, so a new line has to be classified
# rather than slipping past a pattern aimed at today's wording. Two arms are
# deliberate. `verification pass` is here because this document introduced the
# phrase, and a detector knowing only the vocabulary it removed would not see the
# next mandate written in the vocabulary it installed. The quantifier arm is here
# because the likeliest next mandate says "every test in the repository" or "the
# whole test run" and never says "suite" at all. Fenced lines are in scope on
# purpose: a comment in a recipe the model copies is an instruction, and the
# report template's `Tests:` field is inside a fence.
#
# Two arms are forward-looking rather than witnessed by today's body, and are
# marked so nobody removes them as dead. `[\s-]` matches nothing the plain `\s`
# did not, because the body spells it "over the whole repository"; the spec that
# installed the vocabulary spells it "whole-repository", so the next editor may
# too. And `run everything` is here because *this* document now uses
# "everything" as its own word for the wide run ("a reason to widen to
# everything"), which makes it the phrasing a future mandate reaches for while
# saying neither "suite" nor "full". The verb is required so the two existing
# negations, and "everything below applies as written" in the lifecycle, do not
# have to be classified.
_SUITE_MENTION = re.compile(
    r"\bsuites?\b"
    r"|\b(full|whole|entire|complete)[\s-]+(\w+[\s-]+){0,2}(pass|run|suite|tests|repository|tree)\b"
    r"|\bverification pass\b"
    r"|\bevery test\b"
    r"|\ball (of )?(the )?tests\b"
    r"|\bin (its|their) entirety\b"
    r"|\b(run|runs|running|execute|executes)[\s-]+(\w+[\s-]+){0,2}everything\b",
    re.IGNORECASE,
)

# What a line has to carry to count as yielding to the user on the spot.
_DEFERENCE_MARKERS = ("user's own instructions", "USER.md", "CHANNEL.md")

# ...and what a line naming the pass must not do: restate its scope. A pointer
# that grows into "the full verification pass over the whole repository" is the
# restatement coming back.
_SCOPE_WORDS = re.compile(
    r"\b(full|whole|entire)[\s-]+(\w+[\s-]+){0,2}(pass|suite|run|repository|tree)\b|\bevery test\b",
    re.IGNORECASE,
)

_DEFERRED = "deferred default"  # states the default and yields on the same line
_POINTER = "pointer"  # names the pass section 7 defines, without a scope of its own
_NOT_A_MANDATE = "not a mandate"  # a negation, or a fact about the host


def _digest(line):
    import hashlib

    return hashlib.sha256(line.encode()).hexdigest()[:12]


# Every line of the `developer` body allowed to mention a pass over more than the
# change, keyed by a fragment that locates it and a digest that pins the whole of
# it. An allowlist and not a pattern: a regex looking for "must" or "always"
# passes the next mandate phrased differently, which is the failure ISSUE-337 was
# — one bullet stating the rule and six others restating it as an order. The
# digest is what closes the other half, since a fragment match alone lets a
# mandate be appended to a line already on the list; editing one of these lines
# fails here on purpose, and the message carries the replacement digest.
_SUITE_LINES_ALLOWED = [
    (
        _NOT_A_MANDATE,
        "dozens of unrelated red suites",
        "9016c19c3dcf",
        "the shape a shared node_modules fails in; names no run",
    ),
    (
        _NOT_A_MANDATE,
        "not a full suite. The base branch was green",
        "a775ea2767b0",
        "step 3 forbids the baseline pass outright",
    ),
    (
        _POINTER,
        "run the verification pass below once, commit",
        "e10891ce29a1",
        "Fast tier, naming the pass section 7 defines",
    ),
    (
        _POINTER,
        "the verification pass below green before the commit",
        "7b6c79754330",
        "Standard tier, naming the same pass",
    ),
    (
        _POINTER,
        "the verification pass below before and after",
        "f3260296e8cd",
        "Full tier, naming the same pass",
    ),
    (
        _DEFERRED,
        "The pass is the tests covering the change",
        "7647fc36eba9",
        "the single statement of the shipped default",
    ),
    (
        _NOT_A_MANDATE,
        "The static half stays whole",
        "86473d7f3096",
        "why the narrow selection is safe; names a repository-wide run to keep "
        "the linters in it and to decline the tests",
    ),
    (
        _NOT_A_MANDATE,
        "each suite claims the whole box",
        "c02be78e4544",
        "the worker cap: a property of the host, and one of the mechanics",
    ),
    (
        _NOT_A_MANDATE,
        "no longer exits 0 on a suite that failed",
        "426678448812",
        "how pipefail is read; correctness of the answer, not scope",
    ),
    (
        _NOT_A_MANDATE,
        "a long suite might have finished",
        "9f65a12ca012",
        "why a near-ceiling timeout is the wrong fix for a long run",
    ),
    (
        _NOT_A_MANDATE,
        "Say what you ran.",
        "699521a79ead",
        "the honesty rule: it requires the report to say the suite did not run",
    ),
    (
        _NOT_A_MANDATE,
        "prints the whole run and will bury the transcript",
        "65aaf08d4c59",
        "CI log output, not a test run",
    ),
    (
        _POINTER,
        "run a review after the work's verification pass",
        "e5bf1007bad9",
        "the review's place in the order, naming the same pass",
    ),
]

# The eight decisions the spec moves from mandate to default, and the lifecycle
# section each one lives in. Test authoring is the eighth, added during
# implementation: the spec's Context names it in the routine being deferred and
# its split table did not, which stages 1 and 2 each flagged in passing.
_DEFERRED_DECISIONS = {
    "worktree per task": "### 2. Create the worktree, then read back what was made",
    "change tiers": "### 5. Pick a change tier, and say which",
    "when a test gets written": "### 6. Implement, and verify as you go",
    "when tests run, and which": "### 7. The verification budget",
    "commit granularity": "### 8. Commit",
    "whether a review runs": "### 9. Review before landing",
    "an MR or PR rather than a merge": "### 10. Land",
    "report shape": "### 12. Report",
}


class TestTheBodyPrescribesNoWorkflow:
    """ISSUE-337 made the developer skill's routine a default that yields. The
    routine is now **gone**: the body is machinery only, and the process is the
    caller's to ask for.

    That is a stronger property than deference and it needs guarding, because
    the natural way to answer "the model did not run tests" is to put a rule
    back in here — which re-ships one contributor's habits to every install,
    which is what ISSUE-337 was filed about. A workflow belongs in `USER.md`,
    in `config/skills/developer.md`, or in a project room's `CHANNEL.md`.

    The audit reads the `developer` body alone, while a menu pull delivers
    `commit` and `code_review` in the same response. Both still state their own
    rules; those two bodies stay out of scope here."""

    def _body(self) -> str:
        return (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()

    def test_there_is_no_lifecycle_section(self):
        body = self._body()
        for banned in ("## The Job Lifecycle", "### 7. The verification budget",
                       "### 9. Review before landing", "### 12. Report",
                       "### 5. Pick a change tier"):
            assert banned not in body, (
                f"{banned!r} is back in the developer body; a workflow belongs "
                "in USER.md or in the user's developer overlay, not here"
            )

    def test_it_says_it_is_machinery_rather_than_method(self):
        assert "machinery, not method" in self._body()

    def test_it_says_tests_and_reviews_are_asked_for(self):
        """The single sentence the whole trim rests on. Without it the absence
        of a workflow reads as an omission the model should fill in."""
        body = self._body()
        assert "run tests and reviews when you are asked to" in body

    def test_it_names_every_place_a_workflow_can_come_from(self):
        """Naming only `USER.md` was the pre-overlay answer and sends a coding
        workflow into the file read on every task, coding or not."""
        body = self._body()
        for home in ("USER.md", "config/skills/developer.md", "CHANNEL.md"):
            assert home in body, f"the body never tells the model to look in {home}"

    def test_the_mechanics_still_do_not_yield(self):
        """The other half. A body that yields on everything would let a task
        talk itself past the forge boundary or a delete path."""
        body = self._body()
        assert "does **not** yield" in body or "What does **not** yield" in body
        for mechanic in ("forge boundary", "CONNECT allowlist", "credential rules",
                         "delete path"):
            assert mechanic in body, f"{mechanic!r} is no longer named as non-negotiable"

    def test_no_surviving_test_or_review_mandate(self):
        """Scans for the imperative forms that would re-impose a process.

        The last two were an Error Handling bullet ("Tests fail: Fix the code
        and re-run. Do not push failing tests.") that survived ISSUE-337
        because this list named only the mandates that change removed."""
        body = self._body()
        for phrase in (
            "Do not push failing tests",
            "Fix the code and re-run",
            "always run the full suite",
            "run a review before",
            "must run the tests",
            "Unless the change is Fast tier",
            "Commit in coherent steps rather than one lump",
        ):
            assert phrase not in body, (
                f"{phrase!r} re-imposes a workflow the skill no longer owns"
            )

    def test_the_cap_is_not_stated_as_a_number(self):
        """The body said "600 seconds" three times. Nothing in istota sets that:
        it is the Claude Code harness's ceiling, while NativeBrain's bash tool
        defaults to `bash_timeout_seconds = 120` — so on a deployment with
        `fallback = "native"` a task planned against 600 is killed at 120 with
        nothing to show, which is the exact failure the advice exists to stop."""
        body = self._body()
        assert "600" not in body, (
            "a specific tool-call ceiling is back in the body; it depends on "
            "which brain is driving and on what the caller passed"
        )
        assert "Do not plan against a specific number of seconds" in body



_REPO_ROOT = Path(__file__).resolve().parents[1]
_USER_RULES_DOC = _REPO_ROOT / "docs" / "how-to" / "extend" / "set-your-developer-workflow.md"


def _example_section(heading: str) -> str:
    """The text under one `##` heading of the seeded `examples/WORKFLOW.md`."""
    start = WORKFLOW_EXAMPLE.index("\n", WORKFLOW_EXAMPLE.index(heading)) + 1
    rest = WORKFLOW_EXAMPLE[start:]
    following = re.search(r"^#{1,2} ", rest, re.MULTILINE)
    return rest[: following.start()] if following else rest


def _pasteable_block(doc: str) -> str:
    """The fenced markdown block a reader copies out of the docs file.

    Scoping the audit to the block rather than to the whole page is what makes
    it mean something: prose above it can mention a decision in passing, and a
    reader who pastes the block still gets nothing for it.

    The fence is matched on its own run length rather than with an `index` for
    three backticks. The page's outer fence is four, precisely so the block can
    contain a three-backtick one, and a substring search finds the inner fence
    first the moment anyone adds one — silently narrowing the audit to whatever
    is above it. Two fences, or none, is an assertion rather than a `ValueError`
    out of `str.index`, which reads as broken harness rather than a missing
    block."""
    fences = re.findall(r"^(`{3,})markdown$\n(.*?)^\1$", doc, re.MULTILINE | re.DOTALL)
    assert len(fences) == 1, (
        f"the docs page has {len(fences)} fenced markdown blocks, not one; "
        "the audit below cannot tell which is the block a reader pastes"
    )
    return fences[0][1]


class TestTheVocabularyIsWrittenDownForUsers:
    """Stage 4. The skill stopped ordering eight decisions and now yields on
    each of them, which is only usable by someone who knows the eight exist.
    Two artifacts say so — `docs/how-to/extend/set-your-developer-workflow.md`, the
    block a person pastes into `USER.md` to get the pre-337 routine back, and
    the seeded `examples/WORKFLOW.md` every user's bot folder carries — and
    both are read here against `_DEFERRED_DECISIONS`, the same list the body
    audit above uses. One list, so a ninth deferred decision cannot be added
    to the skill while the two documents keep describing eight.

    The match is on the decision's own name, case-insensitively, because both
    artifacts use it as the label of the bullet that explains it. That couples
    the wording of a label to the wording of the list, deliberately: renaming a
    decision here fails until both documents are renamed with it."""

    def _doc(self):
        return _USER_RULES_DOC.read_text()

    @pytest.mark.parametrize("decision", sorted(_DEFERRED_DECISIONS))
    def test_the_pasteable_block_names_every_deferred_decision(self, decision):
        """The page's whole claim is that pasting the block restores the
        pre-337 workflow. A decision missing from it is one the paster silently
        keeps the new default for, having been told otherwise.

        Naming is all this holds. That a line carries the *pre-337 answer* is
        checked only for the one decision whose default actually changed, in
        the test below; the other seven kept theirs, so a wrong answer there
        would be a wrong answer about the shipped default too, and the body
        audit above is what holds that."""
        block = _pasteable_block(self._doc())
        assert decision.lower() in block.lower(), (
            f"the block a reader pastes into USER.md says nothing about "
            f"{decision!r}, so pasting it does not restore that decision"
        )

    @pytest.mark.parametrize("decision", sorted(_DEFERRED_DECISIONS))
    def test_the_seeded_example_names_every_deferred_decision(self, decision):
        """`examples/WORKFLOW.md` is the vocabulary rather than an answer: a
        decision it omits is one the user never learns they may set.

        Scoped to the section that is the vocabulary, not to the whole file.
        The file ends with an illustrative three-line workflow, and one of its
        lines repeats a decision's name — so a whole-file search reported
        "worktree per task" present with its vocabulary bullet deleted, which
        is the one decision most likely to be trimmed as obvious."""
        section = _example_section("## What you can set")
        assert decision.lower() in section.lower(), (
            f"the seeded examples/WORKFLOW.md never names {decision!r} where it "
            "lists what a user may set, so a user reading it does not know that "
            "decision is theirs to make"
        )

    def test_the_pasteable_block_restores_the_full_suite(self):
        """"When tests run, and which" is the only deferred decision whose
        default changed rather than merely losing its mandate, so it is the
        only one where naming the decision and restoring the old answer come
        apart. A block that names it and asks for the new narrow pass restores
        nothing, while the page's heading still promises the old routine."""
        block = _pasteable_block(self._doc())
        line = next(
            ln for ln in block.splitlines()
            if ln.lower().startswith("- when tests run, and which")
        )
        assert "suite" in line.lower(), (
            "the block's test-scope line does not ask for a suite, so pasting "
            f"it leaves the post-337 default in place: {line!r}"
        )

    def test_the_seeded_example_names_every_file_and_the_tie_break(self):
        """Naming one file leaves half the workflows nowhere to go — `USER.md`
        alone has no per-project scope, `CHANNEL.md` alone reaches no task from
        the 1:1, and the per-skill overlay is now the usual home — and naming
        them without the tie-break leaves a user who wrote two unable to
        predict which one a task will follow."""
        assert "USER.md" in WORKFLOW_EXAMPLE
        assert "CHANNEL.md" in WORKFLOW_EXAMPLE
        assert "config/skills/developer.md" in WORKFLOW_EXAMPLE
        assert "`CHANNEL.md` wins" in WORKFLOW_EXAMPLE, (
            "the example names both memory files and never says which wins "
            "when they disagree"
        )

    def test_the_seeded_example_claims_no_precedence_the_overlay_does_not_have(self):
        """The overlay's own label scopes its precedence to the skill's body and
        says nothing about `USER.md` — it sits later in the prompt, but position
        is not a stated rule. A vocabulary page that invents an ordering there
        teaches a precedence the system does not implement."""
        assert "Write each decision in one place." in WORKFLOW_EXAMPLE
        for invented in ("overlay over `USER.md`", "`USER.md` over the overlay",
                         "`CHANNEL.md` over the overlay"):
            assert invented not in WORKFLOW_EXAMPLE, (
                f"the example asserts {invented!r}, which nothing implements"
            )

    def test_the_seeded_example_says_the_mechanics_do_not_yield(self):
        """The one thing a vocabulary page can get dangerously wrong is
        implying the whole skill is negotiable. Section 12's split is the
        answer and the example has to carry it."""
        assert "do not yield" in WORKFLOW_EXAMPLE

    def test_the_docs_page_says_the_defaults_need_no_paste(self):
        """The page exists for the minority who want the old routine. A reader
        who wants the shipped defaults must not come away thinking there is
        something to install."""
        doc = self._doc()
        assert "paste nothing" in doc.lower(), (
            "the page never says that a user wanting the shipped defaults does "
            "nothing at all"
        )

    def test_the_docs_page_points_at_both_files(self):
        doc = self._doc()
        assert "USER.md" in doc
        assert "CHANNEL.md" in doc


class TestLoadBudget:
    """Goal 5: the split grows what a coding task loads, so the ceiling is
    stated rather than assumed. Parity with the pre-split single file is not
    achievable — `developer` sheds ~52 lines and gains more than that back.

    The ceiling is whatever `.claude/rules/skills.md` documents as the
    contract; this number tracks that one and never leads it. It sat at 675
    here, below the figure the rules file stated, and four fixes to the recipes
    landing in one week (ISSUE-264, -267, -268, -269) ran it out. Fitting them
    meant deleting reviewed content from a recipe the model executes, so the
    test moved to the documented number rather than the recipes shrinking to an
    undocumented one.

    700 → 715 for ISSUE-264, by the procedure the paragraph above prescribes:
    the rules file first, then this. The rule that a test runner's exit status
    is not readable through a pipe costs twelve net lines, and the same
    reasoning applies — a fifth recipe fix in the same week says the figure was
    set below what the recipes cost, not that this fix is too expensive. Raise
    it again the same way, and only that way.

    715 → 730 for Track D of the host-robustness spec, by the same procedure:
    the rules file first, then this. Three rules the 2026-08-20 outage paid
    for and the recipe had no equivalent of — cap the runner's worker count on
    a shared host, run anything that might outlast the 600-second tool call
    detached rather than under `timeout 590`, and never re-run a full suite a
    timeout killed. Twelve net lines, the same order as ISSUE-264's.

    730 → 735 for ISSUE-291, same procedure again: the rules file first, then
    this. The clone recipe never set `core.hooksPath`, so every bare clone the
    skill made ran no pre-commit hooks — the repository's own credential scan
    was inert in exactly the checkouts the agent commits from. Five net lines,
    the smallest of these raises, and the one where a recipe kept short would
    have left a security control silently absent rather than merely unstated.

    735 -> 760 for ISSUE-288, same procedure, and the largest of these raises --
    the only one adding a policy rather than a recipe line. Nothing reaped a
    task's worktree, so `repos_dir` accumulated gigabyte checkouts and "when
    does this go away" was a judgement call each time. The body now states the
    retention rule `worktree_reaper.py` applies, says never to clean up after
    another task (the task that made it may still be running, which the model
    cannot see and the reaper can), names `git worktree lock` as the hatch, and
    corrects the cleanup recipe from `branch -d` -- which consults HEAD, and this
    clone's HEAD deliberately points at a deleted ref (ISSUE-125), so it failed
    on every branch including the merged ones. Twenty-five net lines. Cutting it
    further means dropping either the criteria, and then uncommitted work in a
    worktree looks safe when it is not, or the `--main` warning, which is the
    recurrence guard for the stray checkout that prompted the entry.

    760 -> 761 for ISSUE-304, one net line and the smallest raise there can be,
    by the same procedure: the rules file first, then this. npm, PyPI and
    crates.io are now reachable from a task and nothing else is, so an install
    that fetches from elsewhere -- `node-gyp` headers, Playwright browsers, a
    GitHub release asset -- is refused at the CONNECT boundary. From where the
    model sits that is indistinguishable from a flaky network, and the recipe
    directly above the new line tells it to install per worktree, so without it
    the model retries an install that cannot succeed until the task's budget is
    gone. `docs/reference/sandbox.md` carries the operator-facing half; the
    model never reads that file.

    761 -> 763 for ISSUE-318, two net lines against that same paragraph,
    because naming the boundary turned out not to be enough to reach the model.
    `npm install` exits 0 when a package's postinstall binary fetch is refused
    there: npm hides lifecycle-script output, so the run prints `added N
    packages` and leaves an empty cache directory, and the ISSUE-304 line never
    fires because nothing was printed and there is no host to name. The second
    of the two covers the error's shape rather than the answer -- the sandbox
    exports `HTTPS_PROXY`, so npm, `uv`, `git` and `curl` are refused at the
    proxy against a `CONNECT` they name themselves, while plain Node ignores
    proxy environment and fails at DNS with
    `EAI_AGAIN`, which reads as a flake and invites exactly the retry the rule
    forbids. Neither point is deducible from the line already there, and both
    were paid for by a task that installed Puppeteer, saw exit 0, and found the
    browser missing at run time.

    763 -> 776 for the development container, same procedure again: the rules
    file first, then this. Thirteen net lines, and the first raise that adds a
    section rather than a rule. On a `[developer.container] backend = "devbox"`
    deployment the package managers and language runtimes run inside the user's
    container, and each of the four consequences is a failure the model cannot
    read out of the error it gets. A file outside the repos root is "no such
    file or directory" from a command that worked one directory over. An
    absolute `.venv/bin/<tool>` is a missing interpreter. A backgrounded dev
    server is gone with no message at all. And 120-123 are statuses no program
    produces, one of which (123) means the command's fate is unknown and has to
    be reported as neither success nor failure. Cutting the section means
    picking which of those the model finds out by guessing.

    The two raises above are independent and both landed: 761 -> 763 on main
    for ISSUE-318, and this branch's +13 on top of it. The number is the sum
    rather than either one, which is what the merge of the two bodies measures.

    ISSUE-337 is the first change to come through without a raise. It removed
    the mandates and added the deference rule, the selection ladder and the
    report's `Workflow:` field for no net lines, which is the trade a change
    that deletes orders should be able to make. What it leaves behind is worth
    knowing before the next edit: the bundle is at 776 of 776, so the next line
    added anywhere in the three bodies raises the budget, rules file first.

    776 -> 610, the first reduction, by the same procedure applied downwards:
    the rules file first, then this. Most of the raises above paid for defects
    in shell recipes the model copied (ISSUE-125, -264, -269, -291), and those
    recipes are now `istota-dev`, a program installed into the sandbox, so the
    body describes four verbs and their exit statuses instead of carrying the
    script. The developer body went from 472 to 393 lines with an Issues
    section added; the three bodies measured 585, and the ceiling is that
    rounded up to 590 plus 20, so a small fix lands without a raise and a
    recipe written back in does not.
    """

    BUDGET_LINES = 610

    def test_three_bodies_fit_the_budget(self):
        total = 0
        per_skill = {}
        for name in ("developer", "commit", "code_review"):
            body = (_BUNDLED_SKILLS_DIR / name / "skill.md").read_text()
            lines = len(body.splitlines())
            per_skill[name] = lines
            total += lines
        assert total <= self.BUDGET_LINES, (
            f"three-body bundle is {total} lines, over the {self.BUDGET_LINES} "
            f"budget: {per_skill}"
        )

    def test_the_rules_file_states_the_same_number(self):
        """A7. The procedure every raise above followed — the rules file
        first, then this — was a convention nothing checked, and a number
        raised only here is a budget that has stopped meaning anything. The
        reason for a raise lives in prose that cannot be asserted on; that the
        prose was written at all can be."""
        rules = Path(__file__).resolve().parents[1] / ".claude" / "rules" / "skills.md"
        stated = re.findall(r"(\d+)-line budget", rules.read_text())
        assert stated == [str(self.BUDGET_LINES)], (
            f"`.claude/rules/skills.md` states {stated or 'no'} budget(s), not "
            f"exactly [{self.BUDGET_LINES!r}]. Raise it there first, with the reason "
            "beside the other raises, and only then here. A second figure left "
            "behind by an earlier raise is the same defect as a missing one: the "
            "file then contradicts itself about what the contract is"
        )


def _fenced_block(body: str, marker: str) -> str:
    """The whole ``` block containing `marker`.

    `_extract` takes a start line and a stop line, which needs a stop token
    appearing nowhere earlier in the block. The GitLab recipe has none worth
    relying on — `fi` is a substring of `confirm`, `exit 1` occurs twice — so
    the fence is the safer unit to lift.
    """
    hits = [b for b in _fenced_blocks(body) if marker in b]
    assert len(hits) == 1, (
        f"expected exactly one fenced block containing {marker!r}, got {len(hits)}"
    )
    return hits[0]


def _stanza_through(block: str, marker: str, closer: str) -> str:
    """From the line containing `marker` through the first line that is exactly
    `closer`. The guards in this document end in one of two ways: a `fi` closing
    an `if`, or a `}` closing a `|| { … }` block."""
    lines = block.splitlines()
    start = next(i for i, line in enumerate(lines) if marker in line)
    end = next(i for i in range(start, len(lines)) if lines[i].strip() == closer)
    return "\n".join(lines[start:end + 1])


@pytest.fixture
def glab_153(tmp_path) -> Path:
    """A `glab` shaped like the 1.53 in the Debian archive: `-F json`, no `--jq`.

    The Docker image pins glab 1.114, which does have `--jq`; the Ansible path
    installs whatever trixie ships, which does not. A recipe in the body has to
    run on both, so the stub is the older one — and it rejects `--jq` the way
    the real binary does, so reverting a recipe to the `gh` idiom fails here
    and not only in the text guard.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "glab"
    stub.write_text(
        "#!/bin/sh\n"
        "json=\n"
        'for arg in "$@"; do\n'
        "    case \"$arg\" in\n"
        "        --jq|--jq=*|-q)\n"
        '            echo "unknown flag: $arg" >&2\n'
        "            exit 1 ;;\n"
        "        json) json=1 ;;\n"
        "    esac\n"
        "done\n"
        # Real glab defaults to `-F text`, so a recipe that stopped asking for
        # JSON would get prose and the parse would die. Refuse it here too,
        # rather than handing back well-formed JSON the real binary never sent.
        'if [ -z "$json" ]; then\n'
        '    echo "glab stub: expected -F json" >&2\n'
        "    exit 1\n"
        "fi\n"
        'if [ -n "${GLAB_STUB_FAIL:-}" ]; then\n'
        '    echo "glab: could not reach the instance" >&2\n'
        "    exit 1\n"
        "fi\n"
        'printf "%s" "${GLAB_STUB_JSON:-}"\n'
    )
    stub.chmod(0o755)
    # The recipes shell out to `python3`; pin it to the interpreter running the
    # suite rather than depending on what the host happens to have on PATH.
    (bin_dir / "python3").symlink_to(sys.executable)
    return bin_dir


def _run_recipe(fragment: str, bin_dir: Path, **env) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", fragment],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", **env},
    )


class TestGlabFieldReads:
    """ISSUE-268. `glab` grew `--jq` well after the version the Ansible path
    installs, so every glab field read written in the `gh` idiom exits `unknown
    flag` — including the namespace check whose whole job is to stop a push
    reaching the wrong project."""

    def _body(self) -> str:
        return (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()

    def test_no_runnable_glab_line_uses_a_gh_only_filter_flag(self):
        """The seven originals. `gh` keeps `--jq`/`-q`; glab must not borrow it.

        Comments are skipped deliberately: the fix puts the reason *why* glab
        has no `--jq` in a comment beside the recipe, and a guard that could not
        tell an explanation from an invocation would forbid saying so.
        """
        # Join backslash continuations first. The document writes multi-line glab
        # invocations that way (`glab mr create`), so a flag parked on a
        # continuation line sits on a line with no `glab` in it and would slip
        # past a per-line scan — the exact regression this guard exists to catch.
        for block in _fenced_blocks(self._body()):
            for line in re.sub(r"\\\n\s*", " ", block).splitlines():
                if "glab" not in line or line.lstrip().startswith("#"):
                    continue
                assert "--jq" not in line, (
                    f"developer filters glab output with gh's flag: {line.strip()!r}"
                )
                # `-q` is the short form and fails the same way. Match it as a
                # whole argument, not a substring, so `--quiet` and a `-q` inside
                # a quoted expression are not mistaken for it.
                assert "-q" not in line.split(), (
                    f"developer filters glab output with gh's short flag: "
                    f"{line.strip()!r}"
                )

    def test_prose_does_not_promise_glab_a_jq_flag(self):
        """The generalization the six lesser recipes were written from. Left
        standing it regenerates them the next time someone adds a field read."""
        assert "`--json`/`-F json` plus `--jq`/`-q`" not in self._body(), (
            "the claim that produced all seven broken recipes is back in the body"
        )

    def test_every_piping_recipe_sets_pipefail_before_it_pipes(self):
        """Reading a glab field means a pipeline, and a pipeline's exit status is
        the last command's — so a glab that exits non-zero *after* printing is
        masked by a python3 that parsed what it printed.

        Every fence that pipes, not just the namespace check: each fence is a
        separate Bash tool call and shell options do not survive between them, so
        `set -o pipefail` in one buys the others nothing.
        """
        piping = [
            block
            for block in _fenced_blocks(self._body())
            if any("| python3" in line for line in block.splitlines())
        ]
        assert piping, "no piped recipe found — the guard is inspecting nothing"

        for block in piping:
            lines = block.splitlines()
            pipefail = next(
                (i for i, line in enumerate(lines) if "set -o pipefail" in line), None
            )
            first_pipe = next(i for i, line in enumerate(lines) if "| python3" in line)
            assert pipefail is not None, (
                f"a recipe pipes without setting pipefail: {lines[first_pipe].strip()!r}"
            )
            assert pipefail < first_pipe, (
                f"pipefail is set after the pipeline it governs: "
                f"{lines[first_pipe].strip()!r}"
            )

    @pytest.mark.parametrize(
        "marker", ["MR_IID=$(glab mr view", "PIPELINE_ID=$(glab ci list"]
    )
    def test_captures_feeding_a_later_command_abort_on_failure(self, marker, glab_153):
        """`MR_IID` and `PIPELINE_ID` are read here and consumed later. An empty
        one is not inert: `glab mr view ""` and `glab mr merge "" --yes` fall back
        to the current branch's merge request, so a swallowed read acts on
        something nobody named — the namespace check's original defect again.

        Run rather than pattern-matched: asserting the line ends in `|| {` would
        equally accept `|| { echo "oops"; }`, a guard that announces the failure
        and then carries on.
        """
        stanza = _stanza_through(
            _fenced_block(self._body(), marker), marker, "}"
        )
        proc = _run_recipe("set -o pipefail\n" + stanza, glab_153, GLAB_STUB_FAIL="1")

        assert proc.returncode != 0, (
            f"glab failed and the capture carried on: {stanza!r}"
        )

    def test_merge_fence_rechecks_the_id_it_did_not_set(self, glab_153):
        """The capture and the merge live in different fences, and a fence is its
        own `bash -c`. A guard in the capturing shell therefore protects nothing
        at the point of use, so the merging fence has to re-check for itself."""
        block = _fenced_block(self._body(), 'glab mr merge "$MR_IID"')
        guard = next(
            (line for line in block.splitlines() if "MR_IID" in line and "-n " in line),
            None,
        )
        assert guard is not None, "the merging fence never checks that MR_IID is set"

        proc = _run_recipe(guard, glab_153)
        assert proc.returncode != 0, (
            "an unset MR_IID did not stop the fence that merges on it"
        )


class TestCredentialFreeConfigs:
    """ISSUE-270. A credential in a git config routes around the credential
    helper the skill registers, and every worktree cut from the clone inherits
    it. `git remote -v` and `git config --list` then print it into the model's
    context as a matter of routine. The daemon strips these on the way in
    (`istota.sandbox.git_remote_scrub`); the body has to state the invariant, and
    the model's own check is `istota-dev`'s, run by `clone` and `worktree` and
    tested in `tests/test_istota_dev.py` against the same cases as the scrub.
    It used to be an awk recipe in the body, run here as a fragment."""

    def _body(self) -> str:
        return (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()

    def test_the_invariant_is_stated(self):
        assert "**A remote URL never carries a credential.**" in self._body(), (
            "the clone/push recipes are the step that would otherwise bake one in"
        )

    def test_the_body_never_shows_a_credentialed_url(self):
        """The cheapest way to teach the model the wrong thing is an example.
        No line of the body may carry a `scheme://user:secret@host` shape."""
        for i, line in enumerate(self._body().splitlines(), 1):
            assert not re.search(r"://[^/@\s]+:[^/@\s]+@", line), (
                f"developer/skill.md:{i} shows a credentialed URL: {line!r}"
            )

    def test_the_body_says_exit_3_is_a_stop(self):
        body = self._body()
        assert "**A credential in the repository's own config is a stop.**" in body
        assert "exit 3" in body


class TestTheBodyUsesTheHelper:
    """The repository recipes moved into `istota-dev` (developer helper
    commands spec). The recipes' defects were shell defects a model retyping
    them could make again; these guard against a recipe being written back in
    beside the verb that replaced it, and against the body and the program
    disagreeing about what an exit status means."""

    def _body(self) -> str:
        return (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()

    @pytest.mark.parametrize("verb", ["clone", "worktree", "show", "verify-remote"])
    def test_every_verb_is_documented(self, verb):
        assert f"istota-dev {verb} " in self._body()

    @pytest.mark.parametrize("recipe", [
        "git clone --bare",
        "remote set-head origin -a",
        "config --list --includes",
        "worktree add -b",
        "glab repo view -F json",
        "gh repo view --json nameWithOwner",
    ])
    def test_no_retired_recipe_is_back(self, recipe):
        lines = [ln for ln in _fenced_lines(self._body()) if recipe in ln]
        assert lines == [], f"a recipe istota-dev replaced is back in a fence: {lines}"

    def test_both_merge_request_recipes_verify_the_remote(self):
        body = self._body()
        for marker in ("glab mr create", "gh pr create"):
            block = _fenced_block(body, marker)
            # A bare `|| exit` keeps the helper's status, so 3 (a credential
            # in origin) does not arrive as 1 (a mismatch).
            assert re.search(r"istota-dev verify-remote \S+ \|\| exit\s", block), (
                f"the {marker!r} recipe pushes without checking origin first"
            )

    def test_the_exit_table_matches_the_program(self):
        from istota.skills.developer import istota_dev

        section = _section(self._body(), "## Error Handling")
        table = section[section.index("`istota-dev` has exit statuses"):]
        rows = re.findall(r"^\| (\d) \|", table, re.MULTILINE)
        codes = sorted(
            value for name, value in vars(istota_dev).items()
            if name.startswith("EXIT_") and isinstance(value, int)
        )
        assert [int(r) for r in rows] == codes


class TestIssueCommands:
    """Issue tracking on both forges, each spelling checked against the help of
    the glab the deployment pins (1.114) and the Debian archive's 1.53."""

    def _issues(self) -> str:
        body = (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()
        return _section(body, "## Issues")

    def test_glab_issue_list_reads_json_with_the_capital_o(self):
        """On `glab issue list`, and only there, `-F` is `--output-format` and
        takes `details`, `ids` or `urls`, on 1.53 and 1.114 alike. `-F json`
        is refused, which is the spelling every other glab read here uses."""
        lines = [ln for ln in _fenced_lines(self._issues()) if "glab issue list" in ln]
        assert lines, "the Issues section lists no GitLab issues"
        for line in lines:
            assert "-O json" in line and "-F json" not in line, line

    def test_glab_issue_note_takes_no_subcommand(self):
        """`mr note` grew a `create` subcommand by 1.114; `issue note` did not."""
        assert "glab issue note N -m" in self._issues()
        assert "glab issue note create" not in self._issues()

    def test_close_never_delete(self):
        issues = self._issues()
        assert "never delete one" in issues
        assert "issue delete" not in "\n".join(_fenced_lines(issues))

    def test_the_quick_reference_has_the_issue_rows(self):
        body = (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()
        for row in ("| File an issue |", "| Read an issue |",
                    "| Comment on an issue |", "| Close an issue |"):
            assert row in body


def _tea_calls(shell: str) -> list[list[str]]:
    """The arguments of every `tea` a piece of shell runs, `$(...)` included."""
    calls = []
    for line in shell.replace("\\\n", " ").splitlines():
        for found in re.finditer(r"(?:^|[;|&(])\s*tea\s", line):
            lexer = shlex.shlex(line[found.end():], posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            call = []
            for token in lexer:
                if set(token) <= set("();<>|&"):
                    break
                call.append(token)
            calls.append(call)
    return calls


class TestTheGiteaBody:
    """What `gitea` tells the model to run has to pass the wrapper it runs through."""

    @staticmethod
    def _body() -> str:
        return (_BUNDLED_SKILLS_DIR / "gitea" / "skill.md").read_text()

    @staticmethod
    def _verdict(call: list[str]) -> str | None:
        forge = forge_cli.forge_from_argv0("/x/tea")
        assert not forge_cli.is_meta_invocation(call, forge), call
        return forge_cli.denied_reason(forge, call, forge_cli.baseline_policy(forge))

    def test_every_command_in_a_recipe_is_allowed(self):
        calls = [call for block in _fenced_blocks(self._body()) for call in _tea_calls(block)]
        # Every line that names the program is one the parser above found.
        named = [ln for ln in _fenced_lines(self._body()) if re.search(r"(?<!\w)tea ", ln.split("#")[0])]
        assert len(calls) == len(named) > 15
        assert {tuple(call[:2]) for call in calls} >= {
            ("pulls", "create"), ("pulls", "edit"), ("pulls", "merge"), ("actions", "runs"),
            ("comments", "add"), ("issues", "close"),
        }
        assert {call[0]: self._verdict(call) for call in calls if self._verdict(call)} == {}

    def test_the_check_sees_a_refused_command(self):
        block = 'X=$(tea api -X DELETE "/repos/{owner}/{repo}" | cat)\ntrue && tea repos \\\n  delete a/b'
        calls = _tea_calls(block)
        assert calls == [["api", "-X", "DELETE", "/repos/{owner}/{repo}"], ["repos", "delete", "a/b"]]
        assert all(self._verdict(call) for call in calls)

    def test_a_command_named_in_the_text_is_refused_only_where_it_says_so(self):
        spans = re.findall(r"`tea ([^`]+)`", re.sub(r"```.*?```", "", self._body(), flags=re.DOTALL))
        assert spans
        assert {s for s in spans if self._verdict(shlex.split(s))} == {"logins"}

    def test_the_recipe_checks_origin_and_the_statuses_are_the_wrappers(self):
        assert re.search(r"istota-dev verify-remote \S+ \|\| exit\s", _fenced_block(self._body(), "tea pulls create"))
        named = {int(n) for n in re.findall(r"\*\*Exit (\d)\*\*", self._body())}
        assert named == {forge_cli.EXIT_DENIED, forge_cli.EXIT_CREDENTIAL, forge_cli.EXIT_MISCONFIGURED}

    def test_developer_points_at_it(self):
        body = (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()
        cli = _section(body, "## The Forge CLIs")
        assert "`$GITEA_URL`" in cli and "istota-skill skills show gitea" in cli
        for status in ("Exit 3", "Exit 4 or 5", "Exit 2"):
            assert f"**{status} from `gh` / `glab` / `tea`" in body


def _section(body: str, heading: str) -> str:
    """One `##`/`###` section: the heading through the next heading of any depth."""
    start = body.index(heading)
    rest = body[start + len(heading) :]
    nxt = re.search(r"^#{2,4} ", rest, re.MULTILINE)
    return rest[: nxt.start()] if nxt else rest


# Anything whose exit status *is* the verification result. A pipe on one of
# these is the failure this class exists to stop.
_TEST_RUNNERS = (
    "pytest",
    "vitest",
    "jest",
    "go test",
    "npm test",
    "npm run check",
    "npm run lint",
    "npm --prefix",
    "make check",
    "just check",
    "tox",
    "ruff check",
    "tsc",
    "svelte-check",
)


class TestVerificationBudgetKeepsTheExitStatus:
    """ISSUE-264. Section 7 is entirely about *shrinking* test output — quiet
    flags, `-x`, one command one output — and every one of those instructions
    pushes toward a pipeline. A pipeline reports the status of its last command,
    so `pytest … | tail` exits 0 on a suite that failed and the run reads as
    green. That happened twice in one month; the real result was caught by
    reading the output, which is luck rather than method.

    The document already knows this — the worktree recipe carries the same
    lesson about `cmd | sed || echo main` — but it is attached to a different
    command five sections away from the one where it costs the most. A rule of
    this shape only holds where the tempting command is written.
    """

    # Prints *and* fails. A stand-in that only failed would let a non-zero exit
    # caused by the plumbing — an unwritable path, a missing `tail` — pass for
    # the status the recipe is supposed to be carrying.
    FAILING_RUN = "sh -c 'echo SUITE_OUTPUT_MARKER; exit 1'"

    def _body(self) -> str:
        return (_BUNDLED_SKILLS_DIR / "developer" / "skill.md").read_text()

    def _run_fence(self, marker: str, work_dir: Path) -> subprocess.CompletedProcess:
        """The fence containing `marker`, run with the suite swapped out.

        `WORK_DIR` is passed because the capture recipe writes under it: two
        developer tasks can be in section 7 at once, so an absolute shared path
        would show one job the other's failures — and under `-n auto` the same
        collision lands inside this suite.
        """
        block = _fenced_block(self._body(), marker)
        return _run_recipe(
            block.replace("uv run pytest -q --no-header", self.FAILING_RUN),
            Path("/nonexistent"),
            WORK_DIR=str(work_dir),
        )

    def test_the_budget_says_a_pipe_discards_the_test_status(self):
        """The one line the entry asked for, in section 7 rather than in a
        general principles section elsewhere."""
        budget = _section(self._body(), "### Running something that takes a while")
        assert "pipefail" in budget, (
            "the verification budget tells the model to trim test output and "
            "never says a pipe discards the status it is trimming"
        )

    def test_the_budget_shows_a_pipeline_that_carries_the_runners_status(self, tmp_path):
        """Run rather than pattern-matched. Asserting that `set -o pipefail`
        appears above a pipe would equally accept it appearing in a *different*
        Bash call, which buys the pipeline nothing — options do not survive
        between fences."""
        proc = self._run_fence("| tail -n 20", tmp_path)

        assert "SUITE_OUTPUT_MARKER" in proc.stdout, (
            f"the recipe never produced the run's output: {proc.stderr!r}"
        )
        assert proc.returncode != 0, (
            "the recipe trims a failing suite's output and still exits 0 — "
            "which is the defect it is supposed to demonstrate away"
        )

    def test_the_budget_shows_a_capture_that_survives_a_shell_without_pipefail(self, tmp_path):
        """The second remedy. `pipefail` is not set in every shell the model
        gets, so the entry asked for the capture-and-check form too."""
        proc = self._run_fence("STATUS=$?", tmp_path)

        assert "SUITE_OUTPUT_MARKER" in proc.stdout, (
            f"the recipe never read the log back: {proc.stderr!r}"
        )
        assert proc.returncode != 0, "the capture recipe swallowed a failing suite's status"

    def test_the_report_names_the_status_the_pass_was_read_from(self):
        """Second line of defence. `Tests: full suite green` is the sentence a
        human acts on, so the template has to ask where "green" came from."""
        report = _section(self._body(), "### Running something that takes a while")
        assert "exit status" in report, (
            "the report template accepts a claim of a green suite without "
            "naming the exit status it was read from"
        )

    def test_no_recipe_pipes_a_test_runner_without_pipefail(self):
        """The document must not model the habit it forbids. Scoped to runners,
        because their exit status *is* the answer — unlike a `git` read whose
        output is the answer.

        Backslash continuations are joined first, as
        `test_no_runnable_glab_line_uses_a_gh_only_filter_flag` does: section 7
        tells the model to chain the linters and the tests into one invocation,
        which is written across lines, and a runner parked on a line carrying no
        `|` would slip a per-line scan.
        """
        inspected = []
        for block in _fenced_blocks(self._body()):
            lines = re.sub(r"\\\n\s*", " ", block).splitlines()
            pipefail = next(
                (i for i, line in enumerate(lines) if "set -o pipefail" in line), None
            )
            for i, line in enumerate(lines):
                if line.lstrip().startswith("#") or "|" not in line:
                    continue
                left = line.split("|")[0]
                runner = next((r for r in _TEST_RUNNERS if r in left), None)
                if runner is None:
                    continue
                inspected.append(line.strip())
                assert pipefail is not None and pipefail < i, (
                    f"developer pipes `{runner}` with no pipefail above it, so "
                    f"the suite's status is discarded: {line.strip()!r}"
                )

        # Without this the guard is green on a document that deleted the very
        # recipe ISSUE-264 asked it to keep. Same reason as the `assert piping`
        # in `test_every_piping_recipe_sets_pipefail_before_it_pipes`.
        assert inspected, "no piped test-runner line found — the guard is inspecting nothing"

    def test_scratch_work_is_sent_to_disk_and_the_caches_are_left_alone(self):
        """The sandbox's `/tmp` is a tmpfs. One task moved uv's cache and its
        trial installs there and held 2.8 GB of the host's memory."""
        section = _section(self._body(), "### Where scratch work goes")
        assert "`/tmp` is memory" in section
        assert "$DEVELOPER_REPOS_DIR/scratch-$ISTOTA_TASK_ID" in section
        task_env = (_BUNDLED_SKILLS_DIR.parent / "sandbox" / "task_env.py").read_text()
        for name in ("UV_CACHE_DIR", "XDG_CACHE_HOME", "npm_config_cache", "ISTOTA_TASK_ID"):
            assert name in section
            assert f'"{name}"' in task_env, f"the skill names {name}, which no task is given"
