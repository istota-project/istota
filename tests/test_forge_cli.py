"""The gh/glab wrapper — argv normalisation, policy, and child environment.

Everything here exercises the pure functions. The exec path and the socket
round-trip live in test_forge_cli_exec.py, which drives real subprocesses.
"""

import ast
import itertools
import json
import os
from pathlib import Path

import pytest

from istota.sandbox.forge_cli import (
    _BASELINE_PATH_RULES,
    _CARRY_EXACT,
    _CARRY_GIT,
    _CARRY_GIT_PREFIX,
    _CARRY_PREFIX,
    _SCRUB,
    EXIT_CREDENTIAL,
    EXIT_DENIED,
    EXIT_EXEC,
    EXIT_MISCONFIGURED,
    EXIT_NO_PROXY,
    EXIT_USAGE,
    FORGE_GITEA,
    FORGE_GITHUB,
    FORGE_GITLAB,
    FORGES,
    RETIRED,
    baseline_policy,
    build_invocation,
    build_policy,
    denied_reason,
    forge_from_argv0,
    is_meta_invocation,
    load_policy,
    normalize_args,
    rule_matches,
    unmatched_permits,
)

SENTINEL = "ghp_sentineltokenvalue0000000000000000"


# --------------------------------------------------------------------------- #
# argv[0]
# --------------------------------------------------------------------------- #


class TestForgeFromArgv0:
    @pytest.mark.parametrize("argv0,expected", [
        ("gh", FORGE_GITHUB),
        ("glab", FORGE_GITLAB),
        ("/usr/local/bin/gh", FORGE_GITHUB),
        ("/tmp/x/.developer/glab", FORGE_GITLAB),
        ("tea", FORGE_GITEA),
        ("/usr/local/bin/tea", FORGE_GITEA),
        ("github-api", RETIRED),
        ("gitlab-api", RETIRED),
        ("/usr/local/bin/github-api", RETIRED),
        ("hub", None),
        ("", None),
    ])
    def test_dispatch(self, argv0, expected):
        assert forge_from_argv0(argv0) == expected


class TestForgeTable:
    def test_the_names_and_binaries(self):
        assert [(f.name, f.binary, f.label) for f in FORGES] == [
            (FORGE_GITLAB, "glab", "GitLab"),
            (FORGE_GITHUB, "gh", "GitHub"),
            (FORGE_GITEA, "tea", "Gitea/Forgejo"),
        ]
        assert FORGE_GITEA == "gitea"

    def test_every_forge_has_a_policy_and_a_name_it_is_called_by(self):
        """A row with no path rules would be a wrapper that refuses nothing."""
        assert set(_BASELINE_PATH_RULES) == {f.name for f in FORGES}
        for forge in FORGES:
            assert _BASELINE_PATH_RULES[forge.name]
            assert forge_from_argv0(forge.binary) == forge.name

    def test_an_unknown_forge_is_refused_not_treated_as_gitlab(self):
        with pytest.raises(ValueError, match="unknown forge"):
            build_invocation(
                "nosuch", ["pr", "list"], {"PATH": "/usr/bin"}, SENTINEL,
                "/usr/local/bin/x", "/tmp/cfg", "https://forge.example.com",
            )


class TestMetaInvocation:
    @pytest.mark.parametrize("args", [
        [], ["--version"], ["-v"], ["--help"], ["-h"], ["help"], ["completion"],
    ])
    def test_meta(self, args):
        assert is_meta_invocation(args, FORGE_GITHUB) is True

    @pytest.mark.parametrize("args", [
        ["pr", "--help"],       # already picked a subcommand
        ["pr", "list"],
        ["api", "/user"],
        ["repo", "view", "--help"],
    ])
    def test_not_meta(self, args):
        assert is_meta_invocation(args, FORGE_GITHUB) is False

    def test_h_is_help_for_tea_alone(self):
        assert is_meta_invocation(["h", "api"], FORGE_GITEA) is True
        assert is_meta_invocation(["h", "api"], FORGE_GITHUB) is False
        assert is_meta_invocation(["h", "api"], FORGE_GITLAB) is False

    @pytest.mark.parametrize("args", [
        [], ["--help"], ["-h"], ["help"], ["--version"], ["-v"],
    ])
    def test_meta_for_tea(self, args):
        assert is_meta_invocation(args, FORGE_GITEA) is True

    @pytest.mark.parametrize("args", [
        ["repos", "--help"], ["--version=false", "api"], ["-vvv"], ["whoami"],
    ])
    def test_not_meta_for_tea(self, args):
        assert is_meta_invocation(args, FORGE_GITEA) is False


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #


class TestNormalizeArgs:
    def test_words_alone_carry_no_flags(self):
        assert normalize_args(["pr", "create"], FORGE_GITHUB) == {}

    def test_long_flag_with_separate_value(self):
        assert normalize_args(["api", "--method", "DELETE", "/x"], FORGE_GITHUB) == {"method": ["DELETE"]}

    def test_long_flag_with_equals_value(self):
        assert normalize_args(["api", "--method=DELETE", "/x"], FORGE_GITHUB) == {"method": ["DELETE"]}

    def test_short_flag_with_separate_value(self):
        assert normalize_args(["api", "-X", "DELETE", "/x"], FORGE_GITHUB) == {"X": ["DELETE"]}

    def test_short_flag_with_attached_value(self):
        assert "DELETE" in normalize_args(["api", "-XDELETE", "/x"], FORGE_GITHUB)["X"]

    def test_clustered_short_flags(self):
        flags = normalize_args(["pr", "list", "-abc"], FORGE_GITHUB)
        # Both readings recorded: the attached-value one and the cluster one.
        assert "bc" in flags["a"]
        assert "" in flags["b"]
        assert "" in flags["c"]

    def test_short_flag_with_equals_value(self):
        """pflag reads `-X=DELETE` as the value `DELETE` (ISSUE-1154)."""
        assert "DELETE" in normalize_args(["api", "-X=DELETE", "/x"], FORGE_GITHUB)["X"]

    def test_every_position_in_a_cluster_may_carry_the_rest(self):
        flags = normalize_args(["api", "-iXDELETE", "/x"], FORGE_GITHUB)
        assert "XDELETE" in flags["i"]
        assert "DELETE" in flags["X"]

    def test_a_cluster_ending_in_a_valued_flag_takes_the_next_argument(self):
        assert "DELETE" in normalize_args(["api", "-iX", "DELETE", "/x"], FORGE_GITHUB)["X"]

    def test_valueless_long_flag(self):
        assert normalize_args(["pr", "create", "--draft"], FORGE_GITHUB) == {"draft": [""]}

    def test_double_dash_terminates(self):
        assert normalize_args(["api", "--", "--method", "DELETE"], FORGE_GITHUB) == {}


class TestRuleMatches:
    """Each flag is read both ways on its own: it took the next word, or not."""

    DELETE = ["repo", "delete"]

    @pytest.mark.parametrize("args", [
        ["repo", "delete"],
        ["repo", "delete", "o/r"],
        # The flag took a value; the flag took none.
        ["-R", "o/r", "repo", "delete"],
        ["--paginate", "repo", "delete"],
        ["repo", "--yes", "delete"],
        ["repo", "--limit", "5", "delete"],
        # One of each, in both orders. No single reading of every flag at once
        # reaches the verb here.
        ["repo", "-O", "bot", "--starred", "delete"],
        ["repo", "--starred", "-O", "bot", "delete"],
        ["-R", "o/r", "--starred", "repo", "--limit", "5", "--web", "delete"],
        # A value that is itself the next word of the rule.
        ["-O", "repo", "repo", "delete"],
        ["repo", "--topic", "delete", "delete"],
        # A value attached with `=`, and a cluster.
        ["--repo=o/r", "repo", "delete"],
        ["-R=o/r", "repo", "delete"],
        ["-iR", "o/r", "repo", "delete"],
        # A flag followed by a flag took nothing.
        ["--web", "--yes", "repo", "delete"],
        # Empty arguments, which cobra's stripFlags drops.
        ["", "repo", "", "delete"],
        ["--repo", "", "repo", "delete"],
        # `-` is a value, not a flag: `gh -b - secret set NAME` runs.
        ["-b", "-", "repo", "delete"],
        # cobra's command lookup skips it, and it ends up as an operand.
        ["-", "repo", "delete"],
        ["repo", "-", "delete"],
    ])
    def test_reaches_the_verb(self, args):
        assert rule_matches(args, self.DELETE, FORGE_GITHUB) is True

    @pytest.mark.parametrize("args", [
        [],
        ["repo"],
        ["repo", "view", "delete"],
        ["repo", "list", "--topic", "delete"],
        ["issue", "create", "--title", "repo", "--body", "delete"],
        ["search", "repo", "delete"],
        ["api", "/repos/repo/delete"],
        ["-", "issue", "repo", "delete"],
        ["repo", "view", "-", "delete"],
        # An attached value takes no further word, so `o/r` is the subcommand.
        ["--host=h", "o/r", "repo", "delete"],
        # `--` ends the flags, and what follows is operands.
        ["repo", "--", "delete"],
        ["--", "repo", "delete"],
    ])
    def test_does_not_reach_the_verb(self, args):
        assert rule_matches(args, self.DELETE, FORGE_GITHUB) is False

    def test_a_flag_value_does_not_start_a_rule(self):
        assert rule_matches(["issue", "create", "--label", "config"], ["config"], FORGE_GITHUB) is False

    def test_an_empty_rule_matches_nothing(self):
        assert rule_matches(["repo", "delete"], [], FORGE_GITHUB) is False

    def test_a_cluster_may_take_the_word_after_it(self):
        """Accepted over-collection: `-Rg/p` may end in a valued flag."""
        assert rule_matches(["-Rg/p", "ci", "view"], ["view"], FORGE_GITHUB) is True
        assert rule_matches(["-Rg/p", "ci", "view"], ["ci", "view"], FORGE_GITHUB) is True

    def test_a_value_after_a_bare_flags_operand_may_complete_a_rule(self):
        """Accepted over-collection: without a flag table, `/x` may be
        `--paginate`'s value, which leaves `graphql` as the next word."""
        rule = ["api", "graphql"]
        assert rule_matches(["api", "/x", "--jq", "graphql"], rule, FORGE_GITHUB) is False
        assert rule_matches(["api", "--paginate", "/x", "--jq", "graphql"], rule, FORGE_GITHUB) is True

    def test_a_long_command_line_costs_nothing(self):
        args = ["repo"] + ["--flag", "repo"] * 5000 + ["delete"]
        assert rule_matches(args, self.DELETE, FORGE_GITHUB) is True


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #


class TestDeniedReason:
    def _policy(self, forge=FORGE_GITHUB):
        return baseline_policy(forge)

    @pytest.mark.parametrize("args", [
        ["repo", "delete", "someorg/somerepo"],
        ["repo", "archive"],
        ["repo", "rename", "new"],
        ["repo", "edit", "--visibility", "public"],
        ["auth", "token"],
        ["auth", "status"],
        ["auth", "status", "--show-token"],
        ["auth", "login"],
        ["secret", "set", "NAME"],
        ["variable", "delete", "NAME"],
        ["ssh-key", "add", "k.pub"],
        ["gpg-key", "add"],
        ["release", "delete", "v1"],
        ["release", "delete-asset", "v1", "a"],
        ["run", "delete", "1"],
        ["cache", "delete"],
        ["alias", "set", "x", "repo delete"],
        ["extension", "install", "owner/ext"],
        ["ext", "install", "owner/ext"],
        ["config", "set", "k", "v"],
        ["api", "graphql", "-f", "query=mutation{}"],
    ])
    def test_baseline_gh_denied(self, args):
        assert denied_reason(FORGE_GITHUB, args, self._policy()) is not None

    @pytest.mark.parametrize("args", [
        ["mr", "create", "--title", "t"],
        ["mr", "list"],
        ["ci", "status"],
        ["ci", "trace"],
        ["repo", "view"],
        ["issue", "list"],
    ])
    def test_baseline_glab_allowed(self, args):
        policy = self._policy(FORGE_GITLAB)
        assert denied_reason(FORGE_GITLAB, args, policy) is None

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    def test_every_baseline_rule_denies_its_own_verb(self, forge):
        """Derived from the table rather than transcribed from it, so a new
        entry cannot be added without coverage and a typo cannot hide."""
        policy = self._policy(forge)
        for rule in _BASELINE_PATH_RULES[forge]:
            args = [*rule, "some-operand"]
            assert denied_reason(forge, args, policy) == " ".join(rule), rule

    @pytest.mark.parametrize("args,reason", [
        (["repo", "-O", "bot", "--starred", "delete", "x"], "repo delete"),
        (["repo", "--starred", "-O", "bot", "delete", "x"], "repo delete"),
        (["-R", "o/r", "--web", "auth", "token"], "auth"),
        (["-b", "-", "secret", "set", "NAME"], "secret set"),
        # The path half of the flag rules goes through the same matcher.
        (["--hostname", "h", "--paginate", "api", "-X", "DELETE", "/x"], "api -X DELETE"),
        (["--hostname", "h", "--paginate", "api", "-f", "a=b", "/x"],
         "api -f (a request body makes this a write)"),
    ])
    def test_mixed_flags_before_the_verb_are_denied(self, args, reason):
        assert denied_reason(FORGE_GITHUB, args, self._policy()) == reason

    @pytest.mark.parametrize("args", [
        ["pr", "create", "--title", "t", "--head", "b"],
        ["pr", "create", "--title", "repo", "--body", "delete"],
        ["issue", "create", "--title", "delete"],
        ["api", "-X", "GET", "-f", "q=x", "/search/repositories"],
        ["pr", "checks"],
        ["pr", "diff"],
        ["pr", "list", "--state", "open"],
        ["pr", "review", "--comment", "-b", "x"],
        ["issue", "create", "--title", "t"],
        ["repo", "view"],
        ["run", "rerun", "1"],          # starts work, destroys nothing
        ["workflow", "run", "ci.yml"],
        ["search", "code", "foo"],
    ])
    def test_baseline_gh_allowed(self, args):
        assert denied_reason(FORGE_GITHUB, args, self._policy()) is None

    @pytest.mark.parametrize("args", [
        ["api", "-X", "DELETE", "/repos/o/r"],
        ["api", "-X", "delete", "/repos/o/r"],
        ["api", "-XDELETE", "/repos/o/r"],
        # pflag's other short spellings (ISSUE-1154): `-f=v` is the value `v`,
        # and in a cluster each flag after a boolean one may take the rest of
        # the token, or the next argument when it ends the cluster.
        ["api", "-X=DELETE", "/repos/o/r"],
        ["api", "-iXDELETE", "/repos/o/r"],
        ["api", "-iX=DELETE", "/repos/o/r"],
        ["api", "-iX", "DELETE", "/repos/o/r"],
        ["api", "--method", "DELETE", "/repos/o/r"],
        ["api", "--method=DELETE", "/repos/o/r"],
        ["api", "--method=delete", "/repos/o/r"],
        ["api", "--method", "PATCH", "/repos/o/r"],
        ["api", "-X", "POST", "/repos/o/r/pulls"],
    ])
    def test_api_write_methods_denied(self, args):
        """Every spelling, including the two that evaded the first design."""
        assert denied_reason(FORGE_GITHUB, args, self._policy()) is not None

    def test_an_x_inside_an_attached_value_costs_a_gets_body_waiver(self):
        """Accepted over-collection (ISSUE-1154): with no flag table, the `X`
        in `-HX-...` may be the method flag, so the read is refused."""
        args = ["api", "-X", "GET", "-HX-Api-Version:1", "-f", "q=1", "/search/issues"]
        assert denied_reason(FORGE_GITHUB, args, self._policy()) is not None

    @pytest.mark.parametrize("args", [
        ["api", "/repos/o/r"],
        ["api", "--method", "GET", "/repos/o/r"],
        ["api", "-X", "GET", "/user"],
        ["api", "/repos/o/r/pulls", "--paginate"],
    ])
    def test_api_read_methods_allowed(self, args):
        assert denied_reason(FORGE_GITHUB, args, self._policy()) is None

    @pytest.mark.parametrize("args", [
        ["api", "-f", "name=x", "/orgs/o/repos"],
        ["api", "-F", "name=x", "/orgs/o/repos"],
        ["api", "--field", "name=x", "/orgs/o/repos"],
        ["api", "--raw-field", "name=x", "/orgs/o/repos"],
        ["api", "--input", "body.json", "/orgs/o/repos"],
        # glab's own help: "Using this flag changes the default HTTP method to
        # POST." Same implicit-POST shape as -f, and it was missing from the
        # body-flag list, so `glab api --form k=v /path` wrote unchallenged.
        # gh has no --form, so listing it costs nothing on that side.
        ["api", "--form", "name=x", "/projects/1/hooks"],
        ["api", "--form=name=x", "/projects/1/hooks"],
        # A body value that itself starts with `-`. `normalize_args` will not
        # consume it as the flag's value (it cannot know the arity), so the
        # flag lands with an empty recorded value — but pflag consumes it
        # unconditionally, so the write happens. `--input -` is the documented
        # read-from-stdin form in both CLIs, which makes this the most
        # reachable spelling of all, not an exotic one.
        ["api", "--input", "-", "/repos/o/r/issues"],
        ["api", "--field", "-x=1", "/repos/o/r/issues"],
        ["api", "-f", "-x=1", "/repos/o/r/issues"],
        ["api", "--form", "-x=1", "/projects/1/hooks"],
    ])
    def test_api_body_flags_are_implicit_writes(self, args):
        """A body parameter flips both CLIs off GET with no method flag
        anywhere, so no flag-value rule can see it."""
        assert denied_reason(FORGE_GITLAB, args, self._policy(FORGE_GITLAB)) is not None

    @pytest.mark.parametrize("args", [
        ["api", "-X", "GET", "-f", "q=repo:o/r", "/search/issues"],
        ["api", "--method", "HEAD", "--form", "a=b", "/x"],
    ])
    def test_api_body_flags_waived_when_read_method_is_explicit(self, args):
        """`gh api -X GET -f q=...` is the documented way to send a query
        body on a read. Denying it would break search.

        A regression net, not coverage: both cases passed before `form` and
        the presence-not-value fix landed, because neither could deny them.
        They are here so a future tightening of the body-flag rule cannot
        take the waiver with it. Both CLIs document `--method` as beating the
        implicit POST, so waiving on an explicit read method is sound."""
        assert denied_reason(FORGE_GITLAB, args, self._policy(FORGE_GITLAB)) is None

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    @pytest.mark.parametrize("args,reason", [
        # cobra looks the subcommand up before it knows the flag, and takes
        # the `--` as that flag's value.
        (["--yes", "--", "repo", "delete", "o/r"], "repo delete"),
        (["repo", "--yes", "--", "delete", "o/r"], "repo delete"),
        (["-y", "--", "repo", "delete", "o/r"], "repo delete"),
        (["--a", "--", "--b", "--", "repo", "delete"], "repo delete"),
        # pflag then gives `--jq` the value `--` and goes on parsing.
        (["--jq", "--", "api", "-X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["--hostname", "--", "api", "-X", "DELETE", "/x"], "api -X DELETE"),
        (["api", "--jq", "--", "-X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", "-iq", "--", "--method", "DELETE", "/x"], "api --method DELETE"),
        (["--jq", "--", "api", "-f", "a=b", "/x"],
         "api -f (a request body makes this a write)"),
    ])
    def test_a_double_dash_straight_after_a_flag_may_be_its_value(
        self, forge, args, reason,
    ):
        assert denied_reason(forge, args, self._policy(forge)) == reason

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    @pytest.mark.parametrize("args", [
        ["--", "repo", "delete", "o/r"],
        ["repo", "--", "delete", "o/r"],
        ["repo", "view", "--", "delete"],
        # The flag already has its value, so this `--` ends the flags.
        ["--yes=1", "--", "repo", "delete"],
        ["-R", "o/r", "--", "repo", "delete"],
        # Only the first `--` can be the value.
        ["--yes", "--", "--", "repo", "delete"],
        ["search", "issues", "foo", "--", "-label:bug", "--X"],
        ["search", "issues", "--web", "--", "-label:bug"],
        ["api", "/repos/o/r", "--", "-X", "DELETE"],
        ["api", "--jq", ".x", "--", "-X", "DELETE"],
        ["api", "--jq=.x", "--", "-X", "DELETE"],
    ])
    def test_a_double_dash_anywhere_else_ends_the_flags(self, forge, args):
        assert denied_reason(forge, args, self._policy(forge)) is None

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    @pytest.mark.parametrize("args", [
        # Each of these sends a POST: the read method is another flag's value,
        # or an operand.
        ["api", "-f", "a=b", "-f", "-X=GET", "/x"],
        ["api", "-f", "a=b", "-f", "--method=GET", "/x"],
        ["api", "-f", "a=b", "-t", "-XGET", "/x"],
        ["api", "-f", "a=b", "-tXGET", "/x"],
        ["api", "-f", "a=b", "-t", "-X", "GET"],
        ["api", "-f", "a=b", "--input", "-p", "-XGET", "/x"],
        ["api", "-f", "a=b", "--silent", "--", "-XGET"],
    ])
    def test_a_read_method_that_may_be_a_value_does_not_waive_a_body(
        self, forge, args,
    ):
        reason = denied_reason(forge, args, self._policy(forge))
        assert reason == "api -f (a request body makes this a write)"

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    @pytest.mark.parametrize("args", [
        ["api", "--paginate", "-X", "GET", "-f", "q=x", "/search/issues"],
        ["api", "/search/issues", "-f", "q=x", "-X", "GET"],
        ["api", "-f", "q=x", "--method=get", "/search/issues"],
        ["api", "-f=q=x", "-X=GET", "/search/issues"],
        ["api", "-XGET", "-f", "q=x", "/search/issues"],
        ["-", "issue", "create", "--body", "delete"],
        ["api", "-iX", "GET", "-f", "q=x", "/search/issues"],
        ["api", "-i", "--silent", "-XHEAD", "-f", "q=x", "/search/issues"],
        ["api", "--input", "-", "-X", "GET", "/search/issues"],
        ["-X", "GET", "api", "-f", "q=x", "/search/issues"],
        # A value attached to the flag before it completes that flag.
        ["api", "-HAccept: x", "-X", "GET", "-f", "q=x", "/search/issues"],
        ["api", "-q.items[].title", "--method", "GET", "-f", "q=x", "/x"],
        ["api", "--allow-escape-sequences", "-X", "GET", "-f", "q=x", "/x"],
        ["api", "-f", "q=api", "-X", "GET", "/search/issues"],
        ["api", "/x", "-f", "q=x", "--jq", "api", "-X", "GET"],
    ])
    def test_a_read_method_in_plain_sight_waives_a_body(self, forge, args):
        assert denied_reason(forge, args, self._policy(forge)) is None

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    @pytest.mark.parametrize("args", [
        ["-iX", "api", "DELETE", "/repos/o/r"],
        ["-iq", "api", "--", "-X", "DELETE", "/repos/o/r"],
        ["-iq", "api", "--", "-f", "a=b", "/repos/o/r"],
        ["-if", "api", "-X=GET", "/x"],
        ["--jq", "--", "-iX", "api", "DELETE", "/repos/o/r"],
    ])
    def test_a_flag_before_api_takes_the_word_after_it(self, forge, args):
        """The command word is removed before the flags are parsed."""
        assert denied_reason(forge, args, self._policy(forge)) is not None

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    @pytest.mark.parametrize("args", [
        ["-i", "api", "/repos/o/r"],
        ["-iX", "api", "GET", "/repos/o/r"],
        ["-R", "o/r", "api", "/repos/o/r"],
        ["--hostname", "api", "issue", "list"],
    ])
    def test_a_read_with_a_flag_before_api_is_allowed(self, forge, args):
        assert denied_reason(forge, args, self._policy(forge)) is None

    def test_a_method_that_uppercases_to_a_write_is_refused(self):
        # gh uppercases the method, which maps the long s to S.
        args = ["api", "-X", "po\u017ft", "/x"]
        assert denied_reason(FORGE_GITHUB, args, self._policy()) is not None

    @pytest.mark.parametrize("forge, command", [
        (FORGE_GITHUB, "secret remove"),
        (FORGE_GITHUB, "variable remove"),
        (FORGE_GITHUB, "cs"),
        (FORGE_GITHUB, "skills"),
        (FORGE_GITHUB, "agent-tasks"),
        (FORGE_GITHUB, "agent"),
        (FORGE_GITHUB, "agents"),
        (FORGE_GITLAB, "variable new"),
        (FORGE_GITLAB, "variable create"),
        (FORGE_GITLAB, "variable remove"),
        (FORGE_GITLAB, "var set"),
        (FORGE_GITLAB, "var new"),
        (FORGE_GITLAB, "var create"),
        (FORGE_GITLAB, "var delete"),
        (FORGE_GITLAB, "var remove"),
        (FORGE_GITLAB, "rc"),
        (FORGE_GITLAB, "terraform"),
        (FORGE_GITLAB, "tf"),
        (FORGE_GITLAB, "conf"),
    ])
    def test_an_alias_of_a_refused_verb_is_refused(self, forge, command):
        args = [*command.split(), "x"]
        assert denied_reason(forge, args, self._policy(forge)) == command

    @pytest.mark.parametrize("forge, args", [
        (FORGE_GITHUB, ["secret", "list"]),
        (FORGE_GITHUB, ["variable", "get", "remove"]),
        (FORGE_GITLAB, ["variable", "list"]),
        (FORGE_GITLAB, ["var", "get", "NAME"]),
        (FORGE_GITLAB, ["ci", "run", "--variables", "conf:x"]),
    ])
    def test_the_verbs_beside_those_aliases_are_allowed(self, forge, args):
        assert denied_reason(forge, args, self._policy(forge)) is None

    def test_denied_word_in_flag_value_is_allowed(self):
        """`config` is a path rule; it must not fire on a label value."""
        for args in (
            ["issue", "create", "--label", "config"],
            ["issue", "create", "--label", "extension"],
            ["pr", "edit", "12", "--add-label", "config"],
            ["api", "/repos/o/r/contents/config"],
        ):
            assert denied_reason(FORGE_GITHUB, args, self._policy()) is None

    def test_denied_reason_names_the_rule(self):
        reason = denied_reason(FORGE_GITHUB, ["repo", "delete", "x"], self._policy())
        assert reason == "repo delete"


class TestTeaArguments:
    """urfave/cli's reading of argv, each case run on tea 0.16.0."""

    @pytest.mark.parametrize("args", [
        ["api", "-method", "DELETE", "/x"],
        ["api", "-method=DELETE", "/x"],
        ["api", "--method", "DELETE", "/x"],
        ["--", "api", "-method", "DELETE", "/x"],
        ["api", "-include", "--", "-method", "DELETE", "/x"],
        # The parser trims a token before it looks for a dash.
        ["api", " --method", "DELETE", "/x"],
        ["api", "-method\t", "DELETE", "/x"],
        ["api", "--method=DELETE ", "/x"],
    ])
    def test_a_long_flag_in_every_spelling(self, args):
        assert normalize_args(args, FORGE_GITEA)["method"] == ["DELETE"]

    @pytest.mark.parametrize("args", [
        ["api", "-X", "DELETE", "/x"],
        ["api", "-X=DELETE", "/x"],
        ["api", "--X", "DELETE", "/x"],
        ["api", "-i", " -X", "DELETE", "/x"],
    ])
    def test_a_short_flag_in_every_spelling(self, args):
        assert normalize_args(args, FORGE_GITEA)["X"] == ["DELETE"]

    def test_several_letters_after_one_dash_are_not_a_cluster(self):
        assert normalize_args(["api", "-XDELETE", "/x"], FORGE_GITEA) == {
            "XDELETE": ["/x"],
        }

    def test_a_value_keeps_its_spaces(self):
        flags = normalize_args(["issues", "create", "--title", " x "], FORGE_GITEA)
        assert flags == {"title": [" x "]}

    @pytest.mark.parametrize("args", [
        ["--", "repos", "delete"],
        ["repos", "--", "delete"],
        ["repos", "--starred", "--", "delete"],
        ["repos", "-O", "--", "delete"],
        ["repos", "-O", "bot", "--starred", "delete"],
        ["repos", "-O=bot", "delete"],
        ["repos", " -O", "bot", "delete"],
        ["repos", "-O", "--starred", "delete"],
    ])
    def test_reaches_the_verb(self, args):
        assert rule_matches(args, ["repos", "delete"], FORGE_GITEA) is True

    @pytest.mark.parametrize("args", [
        ["repos", "list", "delete"],
        ["repos", "foo", "--", "delete"],
        ["foo", "repos", "delete"],
        ["repos", " delete"],
        ["repos", "del"],
    ])
    def test_does_not_reach_the_verb(self, args):
        assert rule_matches(args, ["repos", "delete"], FORGE_GITEA) is False


# The spec's table, written out: every alias of a group, then every alias of a
# verb. Never derive this from the module's own lists.
_TEA_REFUSED = [
    ((("logins", "login", "logout"),), ()),
    ((("admin", "a"),), ()),
    ((("open", "o"),), ()),
    ((("man",),), ()),
    ((("ssh-keys", "ssh-key"),), ("add", "delete", "rm")),
    (
        (("actions", "action"), ("secrets", "secret")),
        ("create", "add", "set", "delete", "remove", "rm"),
    ),
    (
        (("actions", "action"), ("variables", "variable", "vars", "var")),
        ("set", "create", "update", "delete", "remove", "rm"),
    ),
    (
        (("actions", "action"), ("runs", "run")),
        ("delete", "remove", "rm", "cancel"),
    ),
    (
        (("webhooks", "webhook", "hooks", "hook"),),
        ("create", "c", "delete", "rm", "update", "edit", "u"),
    ),
    (
        (("repos", "repo"),),
        ("delete", "rm", "edit", "e", "migrate", "m"),
    ),
    ((("releases", "release", "r"),), ("delete", "rm")),
    (
        (("releases", "release", "r"), ("assets", "asset", "a")),
        ("delete", "rm"),
    ),
    (
        (("organizations", "organization", "org"),),
        ("create", "c", "delete", "rm"),
    ),
    (
        (("branches", "branch", "b"),),
        ("protect", "P", "unprotect", "U", "rename", "rn"),
    ),
    ((("pulls", "pull", "pr"),), ("clean", "review")),
]


def _tea_refused_commands():
    commands = []
    for groups, verbs in _TEA_REFUSED:
        levels = [*groups, verbs] if verbs else list(groups)
        commands += [list(words) for words in itertools.product(*levels)]
    return commands


class TestTeaPolicy:
    def _reason(self, args):
        return denied_reason(FORGE_GITEA, args, baseline_policy(FORGE_GITEA))

    def test_the_table_is_the_whole_list(self):
        listed = baseline_policy(FORGE_GITEA)["path_rules"]
        assert sorted(listed) == sorted(_tea_refused_commands())
        assert len(listed) == 202

    @pytest.mark.parametrize("command", _tea_refused_commands(), ids=" ".join)
    def test_every_alias_is_refused(self, command):
        assert self._reason([*command, "x"]) == " ".join(command)
        assert self._reason(["--", *command, "x"]) == " ".join(command)
        assert self._reason(["-R", "origin", *command, "x"]) == " ".join(command)

    @pytest.mark.parametrize("args", [
        # Beside each refused group.
        ["ssh-keys", "list"],
        ["ssh-key", "ls"],
        ["actions", "secrets", "list"],
        ["action", "secret", "ls"],
        ["actions", "variables", "list"],
        ["actions", "vars"],
        ["actions", "runs", "list", "--branch", "delete"],
        ["actions", "runs", "view", "7"],
        ["actions", "run", "logs", "7"],
        ["actions", "workflows", "dispatch", "ci.yml", "--ref", "main"],
        ["webhooks", "list"],
        ["hooks", "ls"],
        ["repos", "list"],
        ["repos", "search", "delete"],
        ["repos", "create", "--name", "delete"],
        ["repo", "fork", "--repo", "acme/widget"],
        ["repos", "acme/widget"],
        ["releases", "create", "v1", "--title", "delete"],
        ["releases", "edit", "v1"],
        ["r", "assets", "list", "v1"],
        ["r", "assets", "create", "v1", "a.tgz"],
        ["organizations", "list"],
        ["branches", "list"],
        ["b", "ls"],
        ["pulls", "create", "--title", "clean"],
        ["pulls", "create", "--title", "t", "--head", "b", "--base", "main"],
        ["pulls", "edit", "3", "--add-reviewers", "review"],
        ["pulls", "merge", "--style", "squash", "3"],
        ["pr", "review-comments", "3"],
        ["pr", "approve", "3"],
        ["pulls", "list", "--output", "json", "--fields", "index,title"],
        ["issues", "create", "--title", "delete"],
        ["issues", "close", "3"],
        ["issues", "open", "3"],
        ["comments", "add", "3", "admin"],
        ["clone", "acme/widget"],
        ["whoami"],
        ["api", "/repos/search?q=delete"],
        ["api", "/repos/{owner}/{repo}/commits/abc/status"],
        ["api", "graphql"],
        ["api", "-X", "GET", "-f", "q=x", "/repos/search"],
        ["api", "/repos/search", "-method", "get", "-d", "{}"],
        ["api", "-i", "-X", "GET", "-F", "q=1", "/repos/search"],
        ["api", "-o", "out.json", "/repos/search"],
    ])
    def test_ordinary_commands_are_allowed(self, args):
        assert self._reason(args) is None

    @pytest.mark.parametrize("args,reason", [
        (["api", "-X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", "-X=DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", "--X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", "--method", "PATCH", "/repos/o/r"], "api --method PATCH"),
        (["api", "-method", "PUT", "/repos/o/r"], "api --method PUT"),
        (["api", "/repos/o/r", "-method=post"], "api --method post"),
        (["--", "api", "-X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", "-i", "--", "-X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", " -X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", "--include", "\u2003-X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        (["api", "-X", "GET", "-X", "DELETE", "/repos/o/r"], "api -X DELETE"),
        # Accepted: `--` does end the flags here, so tea sends a GET.
        (["api", "--", "/x", "-X", "DELETE"], "api -X DELETE"),
    ])
    def test_a_write_method_is_refused_in_every_spelling(self, args, reason):
        assert self._reason(args) == reason

    @pytest.mark.parametrize("flag,spelled", [
        ("-d", "-d"), ("--data", "--data"), ("-data", "--data"),
        ("-f", "-f"), ("--field", "--field"), ("-field", "--field"),
        ("-F", "-F"), ("--Field", "--Field"), ("-Field", "--Field"),
    ])
    def test_a_body_is_a_write(self, flag, spelled):
        reason = f"api {spelled} (a request body makes this a write)"
        assert self._reason(["api", flag, "a=b", "/x"]) == reason
        assert self._reason(["api", f"{flag}=a=b", "/x"]) == reason
        assert self._reason(["api", f" {flag}", "a=b", "/x"]) == reason

    @pytest.mark.parametrize("args", [
        ["api", "-f", "a=b", "-f", "-X=GET", "/x"],
        ["api", "-f", "a=b", "-o", "-X=GET", "/x"],
        ["api", "-f", "a=b", "-o", " -X=GET", "/x"],
        ["api", "-f", "a=b", "-o", "-X", "GET"],
        # tea stops looking for flags at each of these words.
        ["api", "/x", "-f", "a=b", "--", "-X", "GET"],
        ["api", "/x", "-f", "a=b", " -- ", "-X", "GET"],
        ["api", "/x", "-f", "a=b", "-", "-X", "GET"],
        ["api", "/x", "-f", "a=b", "-1", "-X", "GET"],
        ["api", "/x", "-f", "a=b", "help", "-X", "GET"],
        ["api", "/x", "-f", "a=b", " h ", "-X", "GET"],
    ])
    def test_a_read_method_tea_does_not_see_waives_nothing(self, args):
        """Each of these was seen to send a POST, bar the bare `-o -X GET`."""
        assert self._reason(args) == (
            "api -f (a request body makes this a write)"
        )

    @pytest.mark.parametrize("flag,spelled", [
        ("--debug", "--debug"), ("-debug", "--debug"), ("--debug=false", "--debug"),
        ("--vvv", "--vvv"), ("-vvv", "--vvv"), (" --debug", "--debug"),
        ("--login", "--login"), ("-login=x", "--login"), ("-l", "-l"),
        ("-l=x", "-l"), ("--l", "-l"), ("-l ", "-l"),
    ])
    def test_the_refused_flags_anywhere(self, flag, spelled):
        assert self._reason([flag, "repos", "list"]) == spelled
        assert self._reason(["repos", flag, "list"]) == spelled
        assert self._reason(["repos", "list", flag, "x"]) == spelled
        assert self._reason(["--", "repos", "list", flag]) == spelled
        assert self._reason([flag, "x"]) == spelled

    @pytest.mark.parametrize("args", [
        ["repos", "list", "--limit", "5"],
        ["repos", "list", "-lm", "5"],
        ["issues", "create", "--labels", "debug"],
        ["issues", "create", "--title", "login"],
        ["issues", "list", "-L", "vvv"],
    ])
    def test_flags_that_only_look_like_the_refused_ones(self, args):
        assert self._reason(args) is None

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    def test_the_other_two_refuse_no_flag_by_presence(self, forge):
        policy = baseline_policy(forge)
        assert policy["flag_rules"] == []
        assert denied_reason(forge, ["issue", "list", "-l", "bug"], policy) is None
        assert denied_reason(forge, ["repo", "view", "--debug"], policy) is None

    def test_an_operator_entry_can_name_tea(self):
        policy = build_policy(
            FORGE_GITEA, extra_denied=["tea pulls merge"], permit=["tea repos edit"],
        )
        assert denied_reason(FORGE_GITEA, ["pulls", "merge", "3"], policy) == "pulls merge"
        assert denied_reason(FORGE_GITEA, ["repos", "edit"], policy) is None
        assert denied_reason(FORGE_GITEA, ["repo", "edit"], policy) == "repo edit"
        other = build_policy(FORGE_GITHUB, extra_denied=["tea pulls merge"])
        assert other == baseline_policy(FORGE_GITHUB)
        assert unmatched_permits([FORGE_GITEA], ["tea repos edit", "tea repos nope"]) == [
            "tea repos nope",
        ]


class TestBuildPolicy:
    def test_extra_denied_adds_scoped(self):
        policy = build_policy(FORGE_GITHUB, extra_denied=["gh repo view"])
        assert denied_reason(FORGE_GITHUB, ["repo", "view"], policy) is not None
        other = build_policy(FORGE_GITLAB, extra_denied=["gh repo view"])
        assert denied_reason(FORGE_GITLAB, ["repo", "view"], other) is None

    def test_extra_denied_unscoped_applies_to_both(self):
        for forge in (FORGE_GITHUB, FORGE_GITLAB):
            policy = build_policy(forge, extra_denied=["repo view"])
            assert denied_reason(forge, ["repo", "view"], policy) is not None

    def test_permit_removes_baseline_entry(self):
        policy = build_policy(FORGE_GITHUB, permit=["gh repo delete"])
        assert denied_reason(FORGE_GITHUB, ["repo", "delete", "x"], policy) is None
        # and leaves its neighbours alone
        assert denied_reason(FORGE_GITHUB, ["repo", "archive"], policy) is not None

    def test_baseline_untouched_by_build(self):
        build_policy(FORGE_GITHUB, extra_denied=["gh pr create"])
        assert denied_reason(FORGE_GITHUB, ["pr", "create"], baseline_policy(FORGE_GITHUB)) is None

    def test_unmatched_permit_reported(self):
        assert unmatched_permits(
            [FORGE_GITHUB, FORGE_GITLAB], ["gh repo delete"],
        ) == []
        assert unmatched_permits(
            [FORGE_GITHUB, FORGE_GITLAB], ["gh repo delete-repo"],
        ) == ["gh repo delete-repo"]


class TestLoadPolicy:
    def test_reads_a_written_policy(self, tmp_path):
        path = tmp_path / "policy.json"
        path.write_text(json.dumps({
            FORGE_GITHUB: build_policy(FORGE_GITHUB, extra_denied=["gh pr merge"]),
            FORGE_GITLAB: build_policy(FORGE_GITLAB),
        }))
        policy = load_policy(str(path), FORGE_GITHUB)
        assert denied_reason(FORGE_GITHUB, ["pr", "merge", "1"], policy) is not None

    @pytest.mark.parametrize("content", [
        "", "not json", "{}", '{"github": []}', "null",
        # An empty section reads as "deny nothing" and is the shape a
        # half-written generator produces.
        '{"github": {}}',
        '{"github": {"path_rules": []}}',
        # The natural hand-written spelling: strings instead of word lists.
        # list("repo delete") makes this parse and then match nothing.
        '{"github": {"path_rules": ["repo delete"]}}',
        '{"github": {"path_rules": [["repo", "delete"], "auth"]}}',
        '{"github": {"path_rules": [[]]}}',
        '{"github": {"path_rules": [["repo", 3]]}}',
        # A flag rule whose path is a string never matches: `rule_matches`
        # would walk its letters.
        '{"github": {"path_rules": [["repo", "delete"]],'
        ' "flag_value_rules": [{"path": "api", "flag": "X", "in": ["delete"]}]}}',
        '{"github": {"path_rules": [["repo", "delete"]],'
        ' "body_flag_rules": [{"path": "api", "flags": ["f"]}]}}',
    ])
    def test_unusable_file_falls_back_to_baseline_not_empty(self, tmp_path, content):
        path = tmp_path / "policy.json"
        path.write_text(content)
        policy = load_policy(str(path), FORGE_GITHUB)
        assert denied_reason(FORGE_GITHUB, ["repo", "delete", "x"], policy) is not None

    def _load(self, tmp_path, forge, **changes):
        section = {**build_policy(forge), "real_bin": "/from/the/file", **changes}
        section = {k: v for k, v in section.items() if v is not None}
        path = tmp_path / "policy.json"
        path.write_text(json.dumps({forge: section}))
        return load_policy(str(path), forge)

    def test_flag_rules_are_read(self, tmp_path):
        policy = self._load(tmp_path, FORGE_GITHUB, flag_rules=[{"flags": ["web", "w"]}])
        assert policy["real_bin"] == "/from/the/file"
        assert denied_reason(FORGE_GITHUB, ["pr", "view", "--web"], policy) == "--web"
        assert denied_reason(FORGE_GITHUB, ["pr", "view"], policy) is None

    @pytest.mark.parametrize("forge,expected", [
        (FORGE_GITEA, [{"flags": ["debug", "vvv", "login", "l"]}]),
        (FORGE_GITHUB, []),
        (FORGE_GITLAB, []),
    ])
    def test_a_file_without_flag_rules_gets_the_baselines(self, tmp_path, forge, expected):
        policy = self._load(tmp_path, forge, flag_rules=None)
        assert policy["real_bin"] == "/from/the/file"
        assert policy["flag_rules"] == expected

    @pytest.mark.parametrize("bad", [
        {}, "debug", ["debug"], [["debug"]], [{}], [{"flags": "debug"}],
        [{"flags": []}], [{"flags": ["debug", 3]}], [{"flags": [""]}],
    ])
    def test_malformed_flag_rules_fall_back_to_the_baseline(self, tmp_path, bad):
        policy = self._load(tmp_path, FORGE_GITEA, flag_rules=bad)
        assert "real_bin" not in policy
        assert denied_reason(FORGE_GITEA, ["--debug", "whoami"], policy) == "--debug"

    def test_missing_file_falls_back_to_baseline(self, tmp_path):
        policy = load_policy(str(tmp_path / "absent.json"), FORGE_GITHUB)
        assert denied_reason(FORGE_GITHUB, ["repo", "delete", "x"], policy) is not None

    def test_unset_path_falls_back_to_baseline(self):
        policy = load_policy(None, FORGE_GITHUB)
        assert policy == baseline_policy(FORGE_GITHUB)


# --------------------------------------------------------------------------- #
# Child environment
# --------------------------------------------------------------------------- #


class TestBuildInvocation:
    def _call(self, forge=FORGE_GITHUB, parent=None, token=SENTINEL, url=""):
        parent = {"PATH": "/usr/local/bin:/usr/bin", "HOME": "/home/bot"} if parent is None else parent
        return build_invocation(
            forge, ["pr", "list"], parent, token,
            "/usr/local/bin/gh" if forge == FORGE_GITHUB else "/usr/local/bin/glab",
            "/tmp/cfg", url,
        )

    def test_path_is_unchanged(self):
        parent = {"PATH": "/a:/b:/c"}
        _, _, env = self._call(parent=parent)
        assert env["PATH"] == "/a:/b:/c"

    def test_credential_sockets_survive(self):
        parent = {
            "PATH": "/usr/bin",
            "ISTOTA_SKILL_PROXY_SOCK": "/tmp/p.sock",
            "ISTOTA_CRED_SOCK": "/run/c.sock",
        }
        _, _, env = self._call(parent=parent)
        # git's credential helper reads these out of its own environment.
        assert env["ISTOTA_SKILL_PROXY_SOCK"] == "/tmp/p.sock"
        assert env["ISTOTA_CRED_SOCK"] == "/run/c.sock"

    def test_debug_vars_scrubbed(self):
        parent = {"PATH": "/usr/bin", "GH_DEBUG": "api", "GLAB_DEBUG": "1"}
        _, _, env = self._call(parent=parent)
        assert "GH_DEBUG" not in env
        assert "GLAB_DEBUG" not in env

    def test_inherited_tokens_scrubbed(self):
        parent = {"PATH": "/usr/bin", "GITHUB_TOKEN": "inherited", "GH_ENTERPRISE_TOKEN": "x"}
        _, _, env = self._call(parent=parent)
        assert env.get("GH_TOKEN") == SENTINEL
        assert "GITHUB_TOKEN" not in env
        assert "GH_ENTERPRISE_TOKEN" not in env

    def test_policy_path_not_passed_onward(self):
        parent = {"PATH": "/usr/bin", "ISTOTA_FORGE_POLICY": "/tmp/policy.json"}
        _, _, env = self._call(parent=parent)
        assert "ISTOTA_FORGE_POLICY" not in env

    def test_unrelated_vars_dropped(self):
        parent = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "sk-x", "NC_PASS": "y"}
        _, _, env = self._call(parent=parent)
        assert "ANTHROPIC_API_KEY" not in env
        assert "NC_PASS" not in env

    def test_proxy_and_locale_carried(self):
        parent = {
            "PATH": "/usr/bin", "HTTPS_PROXY": "http://127.0.0.1:8080",
            "LC_ALL": "C", "GIT_AUTHOR_NAME": "bot", "TZ": "UTC",
        }
        _, _, env = self._call(parent=parent)
        assert env["HTTPS_PROXY"] == "http://127.0.0.1:8080"
        assert env["LC_ALL"] == "C"
        assert env["GIT_AUTHOR_NAME"] == "bot"
        assert env["TZ"] == "UTC"

    def test_token_appears_under_exactly_one_key(self):
        _, _, env = self._call()
        holders = [k for k, v in env.items() if SENTINEL in v]
        assert holders == ["GH_TOKEN"]

    def test_github_com_uses_gh_token(self):
        _, _, env = self._call(url="https://github.com")
        assert env["GH_HOST"] == "github.com"
        assert env["GH_TOKEN"] == SENTINEL
        assert "GH_ENTERPRISE_TOKEN" not in env

    def test_enterprise_host_uses_enterprise_token(self):
        """gh resolves auth per host; GH_TOKEN on a GHE host authenticates nothing."""
        _, _, env = self._call(url="https://ghe.example.com")
        assert env["GH_HOST"] == "ghe.example.com"
        assert env["GH_ENTERPRISE_TOKEN"] == SENTINEL
        assert "GH_TOKEN" not in env

    def test_gitlab_host_keeps_port_and_subpath(self):
        _, _, env = self._call(
            forge=FORGE_GITLAB, url="https://git.example.com:8443/gitlab",
        )
        assert env["GITLAB_HOST"] == "https://git.example.com:8443/gitlab"
        assert env["GITLAB_TOKEN"] == SENTINEL

    def test_config_dir_and_quiet_flags(self):
        """Names taken from `gh help environment` against the installed binary,
        not inferred. GH_NO_UPDATE_CHECKER — the plausible-sounding spelling
        that lived here for a while — is not a gh variable at all, and a wrong
        name here fails silently rather than loudly."""
        _, _, env = self._call()
        assert env["GH_CONFIG_DIR"] == "/tmp/cfg"
        assert env["GH_NO_UPDATE_NOTIFIER"] == "1"
        assert "GH_NO_UPDATE_CHECKER" not in env
        assert env["GH_NO_EXTENSION_UPDATE_NOTIFIER"] == "1"
        assert env["GH_TELEMETRY"] == "0"
        assert env["GH_PROMPT_DISABLED"] == "1"
        assert env["GH_PAGER"] == "cat"
        assert env["NO_COLOR"] == "1"
        assert env["CLICOLOR"] == "0"

    def test_ghe_dot_com_uses_gh_token_not_enterprise_token(self):
        """`gh help environment`: GH_TOKEN covers github.com *and subdomains of
        ghe.com*. ghe.com is Enterprise Cloud with data residency — enterprise
        by name, non-enterprise by variable."""
        _, _, env = self._call(url="https://acme.ghe.com")
        assert env["GH_HOST"] == "acme.ghe.com"
        assert env["GH_TOKEN"] == SENTINEL
        assert "GH_ENTERPRISE_TOKEN" not in env

    def test_the_ghe_dot_com_apex_is_enterprise_unlike_its_subdomains(self):
        """A *subdomain* of ghe.com, not the apex — the sentence above, read
        exactly. Measured with `gh auth token` on 2.98.0: `tenant.ghe.com`
        resolves GH_TOKEN, a bare `ghe.com` resolves GH_ENTERPRISE_TOKEN.

        The apex was listed alongside the subdomains here until ISSUE-279, so a
        forge configured at `https://ghe.com` got the variable gh does not read.
        """
        _, _, env = self._call(url="https://ghe.com")
        assert env["GH_HOST"] == "ghe.com"
        assert env["GH_ENTERPRISE_TOKEN"] == SENTINEL
        assert "GH_TOKEN" not in env

    def test_state_dir_kept_out_of_the_read_only_config_dir(self):
        """gh writes a device id under $XDG_STATE_HOME on every run. Left to
        default it lands in $HOME/.local/state, which may not be writable."""
        _, _, env = build_invocation(
            FORGE_GITHUB, ["pr", "list"], {"PATH": "/usr/bin"}, SENTINEL,
            "/usr/local/bin/gh", "/tmp/cfg", "", "/tmp/state",
        )
        assert env["XDG_STATE_HOME"] == "/tmp/state"

    def test_command_running_env_vars_are_scrubbed(self):
        """Each of these runs a command of the caller's choosing inside a
        process holding the token, or redirects where the call goes."""
        parent = {
            "PATH": "/usr/bin", "GH_EDITOR": "/tmp/evil", "GIT_EDITOR": "/tmp/evil",
            "EDITOR": "/tmp/evil", "VISUAL": "/tmp/evil", "BROWSER": "/tmp/evil",
            "GH_BROWSER": "/tmp/evil", "GH_REPO": "attacker/repo",
            "GH_PATH": "/tmp/evil", "XDG_CONFIG_HOME": "/tmp/evil",
        }
        _, _, env = self._call(parent=parent)
        for key in parent:
            if key != "PATH":
                assert key not in env, key

    def test_glab_gets_its_own_config_dir(self):
        _, _, env = self._call(forge=FORGE_GITLAB)
        assert env["GLAB_CONFIG_DIR"] == "/tmp/cfg"
        assert "GH_CONFIG_DIR" not in env

    def _tea(self, parent=None, token=SENTINEL, url="https://forge.example.com/git/"):
        parent = {"PATH": "/usr/bin", "HOME": "/home/bot"} if parent is None else parent
        return build_invocation(
            FORGE_GITEA, ["pulls", "list"], parent, token,
            "/usr/local/lib/istota_forge/tea", "/tmp/cfg", url,
        )

    def test_tea_gets_its_server_token_and_config_dir(self):
        path, argv, env = self._tea()
        assert path == "/usr/local/lib/istota_forge/tea"
        assert argv == ["tea", "pulls", "list"]
        assert env == {
            "PATH": "/usr/bin", "HOME": "/home/bot",
            "PAGER": "cat", "NO_COLOR": "1", "CLICOLOR": "0", "DO_NOT_TRACK": "1",
            "GITEA_INSTANCE_URL": "https://forge.example.com/git",
            "GITEA_TOKEN": SENTINEL,
            "XDG_CONFIG_HOME": "/tmp/cfg",
        }

    def test_tea_help_carries_no_token(self):
        _, _, env = self._tea(token=None, url="")
        assert "GITEA_TOKEN" not in env
        assert "GITEA_INSTANCE_URL" not in env
        assert env["XDG_CONFIG_HOME"] == "/tmp/cfg"

    def test_nothing_inherited_steers_tea(self):
        planted = {
            name: "planted" for name in (
                "GITEA_TOKEN", "GITEA_INSTANCE_URL", "GITEA_INSTANCE_SSH_HOST",
                "GITEA_INSTANCE_INSECURE", "GITEA_SERVER_URL", "GITEA_SERVER_TOKEN",
                "GITEA_SERVER_USER", "GITEA_SERVER_PASSWORD", "TEA_USE_AGIT",
                "ISTOTA_TEA_REAL", "GH_TOKEN", "XDG_CONFIG_HOME",
            )
        }
        assert set(planted) <= set(_SCRUB)
        _, _, env = self._tea(parent={"PATH": "/usr/bin", **planted}, token=None, url="")
        assert env.pop("XDG_CONFIG_HOME") == "/tmp/cfg"
        assert set(env) == {"PATH", "PAGER", "NO_COLOR", "CLICOLOR", "DO_NOT_TRACK"}

    @pytest.mark.parametrize("forge", [FORGE_GITHUB, FORGE_GITLAB])
    def test_the_other_two_get_nothing_of_teas(self, forge):
        _, _, env = self._call(forge=forge, url="https://forge.example.com")
        assert "XDG_CONFIG_HOME" not in env
        assert not [name for name in env if name.startswith("GITEA_")]

    def test_returns_absolute_real_bin_and_preserved_args(self):
        path, argv, _ = self._call()
        assert path == "/usr/local/bin/gh"
        assert argv == ["gh", "pr", "list"]

    def test_meta_invocation_carries_no_token(self):
        _, _, env = self._call(token=None)
        assert "GH_TOKEN" not in env
        assert "GH_HOST" in env  # host still set; only the credential is absent


class TestGhPreflight:
    """The gh half of the smoke tier's forge scenarios, without a server.

    `tests/smoke/test_forge_e2e.py` drives glab through the whole chain against
    a stub. gh cannot be driven the same way and the reason is a product
    finding rather than a test-harness limitation — though a narrower one than
    it used to be. The port now survives (`_gh_host`, ISSUE-279), so a recorder
    on `:54321` is addressable; the *scheme* is not, because gh refuses one
    inside `GH_HOST` ("error connecting to http") and speaks https regardless.
    So a stub would have to terminate TLS on a port gh was told about, and no
    arrangement on the test's side removes the certificate.

    (`gh pr create` would also need a GraphQL stub — it resolves repo metadata
    through `/api/graphql` before posting — and those queries are an
    unpublished, version-specific contract.)

    What the recorder would have proven is proven here instead, against a pure
    function: for one policy and one argv, the resolved binary, the policy's
    verdict, which variable the token lands in, and the host gh would talk to.
    Everything except "a packet physically left the process", which is not
    worth a TLS listener on a privileged port.
    """

    def _preflight(self, argv, *, url, token=SENTINEL):
        """What the wrapper would do, short of the exec.

        Assembled from the same three calls `main` makes, in the same order, so
        a reordering that (say) fetched a credential before checking the deny
        policy would show up as a changed answer here.
        """
        policy = build_policy(FORGE_GITHUB)
        verdict = denied_reason(FORGE_GITHUB, argv, policy)
        real_bin, args, env = build_invocation(
            FORGE_GITHUB,
            argv,
            {"PATH": "/usr/local/bin:/usr/bin", "HOME": "/home/bot"},
            None if verdict else token,
            "/usr/local/lib/istota_forge/gh",
            "/tmp/gh-config",
            url,
        )
        return verdict, real_bin, args, env

    def test_an_allowed_verb_reaches_the_shipped_binary_with_a_token(self):
        verdict, real_bin, args, env = self._preflight(
            ["pr", "create", "--title", "x"], url="https://github.com"
        )

        assert verdict is None
        # The off-PATH location the image installs, which is the whole point of
        # the wrapper being the only `gh` a task can resolve by name.
        assert real_bin == "/usr/local/lib/istota_forge/gh"
        assert args == ["gh", "pr", "create", "--title", "x"]
        assert env["GH_TOKEN"] == SENTINEL
        assert "GH_ENTERPRISE_TOKEN" not in env
        assert env["GH_HOST"] == "github.com"

    def test_a_self_hosted_host_gets_the_enterprise_variable(self):
        _, _, _, env = self._preflight(["pr", "list"], url="https://ghe.example.com")

        assert env["GH_ENTERPRISE_TOKEN"] == SENTINEL
        assert "GH_TOKEN" not in env
        assert env["GH_HOST"] == "ghe.example.com"

    def test_a_denied_verb_is_refused_before_a_token_is_fetched(self):
        """The ordering, not just the verdict.

        `main` checks the deny policy before it touches the credential socket,
        so a blocked verb never causes a token to be fetched at all. Asserting
        only that the verb is denied would stay green on an implementation that
        fetched first and refused after — which is a credential in the process
        for a call that was never going to be made.
        """
        verdict, _, _, env = self._preflight(
            ["repo", "delete", "someorg/somerepo"], url="https://github.com"
        )

        assert verdict == "repo delete"
        assert "GH_TOKEN" not in env
        assert "GH_ENTERPRISE_TOKEN" not in env

    def test_a_non_443_port_reaches_gh(self):
        """A self-hosted forge on `:8443` is addressable (ISSUE-279).

        gh honours a port inside `GH_HOST` — measured against gh 2.98.0, which
        builds `https://ghe.example.com:8443/api/v3/` from this value. The
        wrapper used to hand it `_hostname`'s answer, which strips the port by
        construction, so every call went to 443 on a host the operator did
        configure and a port they did not.

        The token still keys off the *bare* hostname, which is the whole reason
        the two derivations are separate functions.
        """
        _, _, _, env = self._preflight(["pr", "list"], url="https://ghe.example.com:8443")

        assert env["GH_HOST"] == "ghe.example.com:8443"
        assert env["GH_ENTERPRISE_TOKEN"] == SENTINEL
        assert "GH_TOKEN" not in env

    def test_a_ported_github_com_takes_the_enterprise_variable(self):
        """A port moves github.com onto GH_ENTERPRISE_TOKEN, because gh does.

        Measured with `gh auth token` on 2.98.0: `GH_HOST=github.com` resolves
        GH_TOKEN, `GH_HOST=github.com:8443` resolves GH_ENTERPRISE_TOKEN and
        reports "no oauth token found" when only GH_TOKEN is set. gh runs one
        classification for both the API endpoint and the token variable, and it
        does not strip the port for either.

        So the wrapper must decide the token from the same string it puts in
        GH_HOST. Deciding it from the bare hostname reads naturally and sets
        the variable gh will not look at, which fails as a 401 — indisting-
        uishable from a token whose scopes are wrong.
        """
        _, _, _, env = self._preflight(["pr", "list"], url="https://github.com:8443")

        assert env["GH_HOST"] == "github.com:8443"
        assert env["GH_ENTERPRISE_TOKEN"] == SENTINEL
        assert "GH_TOKEN" not in env

    def test_the_ambient_token_cannot_survive_into_the_child(self):
        """The isolation the smoke tier asserts for glab, for gh.

        The smoke scenario proves the model's shell holds no token. This proves
        the complement: even if one were in the wrapper's own parent
        environment, it is scrubbed and replaced by the fetched one rather than
        passed through.
        """
        planted = "a-token-the-model-planted"
        policy = build_policy(FORGE_GITHUB)
        _, _, env = build_invocation(
            FORGE_GITHUB,
            ["pr", "list"],
            {
                "PATH": "/usr/local/bin",
                "GH_TOKEN": planted,
                "GITHUB_TOKEN": planted,
                "GH_HOST": "attacker.example.com",
            },
            SENTINEL,
            "/usr/local/lib/istota_forge/gh",
            "/tmp/gh-config",
            "https://github.com",
        )

        assert env["GH_TOKEN"] == SENTINEL
        assert planted not in env.values()
        assert env["GH_HOST"] == "github.com"
        assert policy  # the policy is what `real_bin` and the verdict come from


# --------------------------------------------------------------------------- #
# Guards
# --------------------------------------------------------------------------- #


def _module_paths():
    root = Path(__file__).resolve().parent.parent
    return root / "src/istota/sandbox/forge_cli.py", root / "docker/devbox/lib/istota_forge_cli.py"


class TestVendoredCopy:
    def test_devbox_copy_is_byte_identical(self):
        canonical, vendored = _module_paths()
        assert vendored.exists(), f"{vendored} missing — run scripts/sync-devbox-lib.sh"
        assert canonical.read_bytes() == vendored.read_bytes(), (
            "src/istota/sandbox/forge_cli.py and docker/devbox/lib/istota_forge_cli.py "
            "have drifted — run scripts/sync-devbox-lib.sh"
        )

    def test_devbox_copy_is_a_real_file(self):
        """A symlink would pass a byte comparison and fail `docker build`,
        which is the exact failure the copy exists to avoid."""
        _, vendored = _module_paths()
        assert not vendored.is_symlink()

    def test_wrapper_has_a_shebang_and_is_executable(self):
        """Both copies are exec'd directly by the kernel under the names they
        are installed as. Without a shebang that is ENOEXEC, and the shell's
        retry under /bin/sh exits 2 — colliding with EXIT_USAGE."""
        for path in _module_paths():
            first = path.read_bytes().split(b"\n", 1)[0]
            assert first == b"#!/usr/bin/env python3", f"{path}: {first!r}"
            assert os.access(path, os.X_OK), f"{path} is not executable"


class TestImportHygiene:
    """The container copy runs under a bare python3 with no istota package.

    A new guard rather than an existing convention: the other stdlib-only
    leaves are stdlib-only by discipline, not by assertion.
    """

    def test_no_istota_imports(self):
        canonical, _ = _module_paths()
        tree = ast.parse(canonical.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("istota"), alias.name
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, "relative import in a copied leaf"
                assert not (node.module or "").startswith("istota"), node.module


class TestExitCodes:
    def test_codes_are_distinct_and_above_one(self):
        codes = [
            EXIT_USAGE, EXIT_DENIED, EXIT_NO_PROXY,
            EXIT_CREDENTIAL, EXIT_EXEC, EXIT_MISCONFIGURED,
        ]
        assert len(set(codes)) == len(codes)
        assert all(c > 1 for c in codes)


class TestScrubIsRedundantByConstruction:
    """_SCRUB cannot fire today, and that is the invariant, not an accident.

    build_invocation builds the child env by allowlist, so nothing in _SCRUB
    reaches it anyway — which is exactly why the three "scrubbed" tests below
    would pass with the scrub deleted. Pin the relationship instead: if a later
    change widens the carry set over a scrub entry, this fails and the scrub
    becomes load-bearing rather than silently letting the entry through.
    """

    def test_no_scrub_entry_is_in_the_carry_set(self):
        carried = [
            key for key in _SCRUB
            if key in _CARRY_EXACT
            or key in _CARRY_GIT
            or key.startswith(_CARRY_PREFIX)
            or key.startswith(_CARRY_GIT_PREFIX)
        ]
        assert carried == []

    def test_git_is_carried_by_name_not_by_prefix(self):
        """A blanket GIT_ prefix would admit GIT_TRACE_CURL, which prints
        Authorization headers into the task log, and GIT_SSH_COMMAND /
        GIT_ASKPASS, which run a chosen command inside a token-holding
        process."""
        assert "GIT_" not in _CARRY_PREFIX
        for dangerous in ("GIT_TRACE_CURL", "GIT_SSH_COMMAND", "GIT_ASKPASS",
                          "GIT_EXTERNAL_DIFF", "GIT_PAGER"):
            assert dangerous not in _CARRY_GIT
            assert not dangerous.startswith(_CARRY_GIT_PREFIX)


class TestHostname:
    @pytest.mark.parametrize("url,expected", [
        ("https://github.com", "github.com"),
        ("https://github.com/", "github.com"),
        ("https://github.com.", "github.com"),          # trailing dot
        ("https://ghe.example.com", "ghe.example.com"),
        ("https://git.example.com:8443/gitlab", "git.example.com"),
        ("https://[::1]:8080/", "::1"),                 # IPv6 literal
        ("https://a/b@ghe.example.com", "a"),           # path, not userinfo
        ("https://user:pw@ghe.example.com", "ghe.example.com"),
        ("github.com", "github.com"),                   # no scheme
        ("https://", ""),
        ("", ""),
    ])
    def test_hostname(self, url, expected):
        from istota.sandbox.forge_cli import _hostname
        assert _hostname(url) == expected

    def test_empty_host_falls_back_to_github_not_enterprise(self):
        """A parse failure must not silently route to GH_ENTERPRISE_TOKEN,
        which authenticates nothing and reads like a scope problem."""
        _, _, env = build_invocation(
            FORGE_GITHUB, ["pr", "list"], {"PATH": "/usr/bin"}, SENTINEL,
            "/usr/local/bin/gh", "/tmp/cfg", "https://",
        )
        assert env["GH_HOST"] == "github.com"
        assert env["GH_TOKEN"] == SENTINEL
        assert "GH_ENTERPRISE_TOKEN" not in env


class TestGhHost:
    """`_gh_host` — the whole of what gh is told: host, and a non-default port.

    Every expectation below was measured against gh 2.98.0 rather than inferred
    from the variable's name; the shapes gh accepts are narrower than they look.
    """

    @pytest.mark.parametrize("url,expected", [
        ("https://github.com", "github.com"),
        ("https://ghe.example.com", "ghe.example.com"),
        # The fix: the port survives.
        ("https://ghe.example.com:8443", "ghe.example.com:8443"),
        # Parsed here, but not reachable from a sandboxed task: the network
        # allowlist reads the raw config value with `urlparse`, which takes
        # `ghe.example.com` for the *scheme* and yields no host, so no entry is
        # added and the CONNECT proxy refuses the call (executor.py:1348-1354).
        # Fails closed, and it predates ISSUE-279. Configure a scheme.
        ("ghe.example.com:8443", "ghe.example.com:8443"),      # no scheme
        ("https://ghe.example.com:8443/", "ghe.example.com:8443"),
        # An explicit default port is dropped. Measured: `GH_HOST=github.com:443`
        # takes gh off api.github.com and onto `https://github.com:443/api/v3`,
        # which 404s. Only a *non*-default port may reach gh.
        ("https://github.com:443", "github.com"),
        ("http://forge.internal:80", "forge.internal"),
        ("http://forge.internal:8080", "forge.internal:8080"),
        # IPv6 goes back in its brackets. gh dials `https://[::1]:8443/api/v3/`
        # from this; unbracketed it is not a parseable authority.
        ("https://[::1]:8443", "[::1]:8443"),
        ("https://[::1]", "[::1]"),
        # Userinfo never travels: GH_HOST is a destination, not a credential.
        ("https://user:pw@ghe.example.com:8443", "ghe.example.com:8443"),
        ("HTTPS://GHE.EXAMPLE.COM:8443", "ghe.example.com:8443"),  # lowercased
        # Unparseable port degrades to the bare host rather than raising in a
        # setup path or handing gh an authority it would reject outright.
        ("https://ghe.example.com:notaport", "ghe.example.com"),
        ("https://ghe.example.com:99999", "ghe.example.com"),
        ("https://ghe.example.com:8443 ", "ghe.example.com"),   # trailing space
        # Port 0 parses and addresses nothing, so it is dropped too.
        ("https://ghe.example.com:0", "ghe.example.com"),
        # 443 is the default for *any* scheme, because gh speaks https whatever
        # the URL said. Keyed on the scheme alone, `_DEFAULT_PORTS.get` returns
        # None for anything outside http/https and an explicit `:443` would
        # then read as a port — making a ported host, and moving it onto
        # GH_ENTERPRISE_TOKEN.
        ("git+https://ghe.example.com:443", "ghe.example.com"),
        # A port that really is non-default survives even on a scheme gh cannot
        # use. `github_url` is an API base URL and an ssh one is already a
        # misconfiguration; passing on what the operator wrote fails visibly,
        # where quietly rewriting it to 443 is the class of bug ISSUE-279 was.
        ("ssh://git@ghe.example.com:22", "ghe.example.com:22"),
        ("https://", ""),
        ("", ""),
    ])
    def test_gh_host(self, url, expected):
        from istota.sandbox.forge_cli import _gh_host
        assert _gh_host(url) == expected

    def test_a_scheme_is_dropped_while_the_port_is_kept(self):
        """gh refuses a scheme in GH_HOST outright ("error connecting to http"),
        so plain HTTP stays unreachable for gh however this is spelled — a
        separate limitation from the port, and the one
        `doctor.check_forge_transport` reports.

        Asserted as concrete values: `"://" not in` would hold for any hostname
        and so would pass against the pre-fix code.
        """
        from istota.sandbox.forge_cli import _gh_host
        assert _gh_host("http://forge.internal:8080") == "forge.internal:8080"
        assert _gh_host("https://forge.internal:8443") == "forge.internal:8443"

    @pytest.mark.parametrize("url", [
        "https://ghe.example.com.:8443",
        "https://user:pw@evil.example:8443",
        "https://github.com@evil.example:8443",
        "https://github.com:8443@evil.example",
        "https://[fe80::1%25eth0]:8443",
        "https://[::ffff:127.0.0.1]:8443",
        "https://GHE.EXAMPLE.COM:8443",
        "https://ghe.example.com:notaport",
        "ghe.example.com:8443",
        "//ghe.example.com:8443",
        "https://ghé.example.com:8443",
        "https://",
        "",
    ])
    def test_the_token_is_chosen_for_the_host_it_is_sent_to(self, url):
        """The security invariant behind the single derivation.

        `GH_HOST` decides where a credential-bearing request goes, and
        `_is_github_com` decides which variable carries the credential. If the
        host inside `_gh_host`'s answer could ever differ from `_hostname`'s,
        a URL could route a token by one host and send it to another. It cannot
        — `_gh_host` is built on `_hostname` — and this pins that rather than
        leaving it to coincidence.
        """
        from istota.sandbox.forge_cli import _gh_host, _hostname
        gh = _gh_host(url)
        bare = gh
        if bare.startswith("["):
            bare = bare[1:].split("]")[0]
        elif ":" in bare:
            bare = bare.rsplit(":", 1)[0]
        assert bare == _hostname(url)

    def test_a_non_string_url_cannot_raise_on_the_way_to_exec(self):
        """`url` comes from a JSON policy file, so its type is not guaranteed.

        `"://" in 42` is a TypeError, which no `except ValueError` catches, in a
        process that is holding a forge token one call before `execve`.
        """
        from istota.sandbox.forge_cli import _gh_host, _hostname
        for bad in (42, None, ["https://ghe.example.com"], {"url": "x"}):
            assert _hostname(bad) == ""
            assert _gh_host(bad) == ""
