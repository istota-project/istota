"""`hello` → `ToolEnv`, and the proxy merge, with no server and no socket.

Two pure translations that decide what every tool inside the sandbox can see.
The Linux tier measures the consequences; this is where the rules are stated,
because a rule asserted only through a namespace is a rule nobody can read.
"""

import subprocess
import sys
from pathlib import Path

from istota.session.tools import ToolEnv, hello_payload
from istota.sandbox.tool_server import build_env, merge_proxy_env


def _hello(**kw):
    args = dict(
        cwd=Path("/w"),
        subprocess_env=None,
        read_roots=None,
        write_roots=None,
        write_denied_roots=(),
        deferred_dir=None,
        bash_timeout_seconds=120,
        max_output_bytes=30_000,
        max_read_lines=2000,
        max_read_bytes=25_000_000,
        bash_spill_full_output=True,
    )
    args.update(kw)
    return hello_payload(**args)


class TestBuildEnv:
    def test_every_field_crosses(self):
        env = build_env(_hello(
            cwd=Path("/w/alice"),
            subprocess_env={"A": "b"},
            read_roots=(Path("/w/alice"), Path("/mnt/Talk")),
            write_roots=(Path("/w/alice"),),
            write_denied_roots=(Path("/w/alice/.developer"),),
            deferred_dir=Path("/w/alice"),
            bash_timeout_seconds=45,
            bash_max_timeout_seconds=900,
            max_output_bytes=111,
            max_read_lines=222,
            max_read_bytes=333,
            bash_spill_full_output=False,
        ), process_env={})
        assert env.cwd == Path("/w/alice")
        assert env.subprocess_env == {"A": "b"}
        assert env.read_roots == (Path("/w/alice"), Path("/mnt/Talk"))
        assert env.write_roots == (Path("/w/alice"),)
        assert env.write_denied_roots == (Path("/w/alice/.developer"),)
        assert env.deferred_dir == Path("/w/alice")
        assert env.bash_timeout_seconds == 45
        assert env.bash_max_timeout_seconds == 900
        assert env.max_output_bytes == 111
        assert env.max_read_lines == 222
        assert env.max_read_bytes == 333
        assert env.bash_spill_full_output is False

    def test_none_roots_mean_unconfined_not_an_empty_allowlist(self):
        """JSON has no tuple, so both spellings arrive as a list unless `None`
        is carried as `null`. An unconfined dev machine that started refusing
        every read would look like a broken tool rather than a bad
        translation."""
        env = build_env(_hello(), process_env={})
        assert env.read_roots is None and env.confined is False

    def test_no_ceiling_in_the_hello_means_no_ceiling(self):
        assert build_env(_hello(), process_env={}).bash_max_timeout_seconds is None

    def test_the_server_never_builds_a_web_fetch_tool(self):
        """WebFetch stays in the daemon — it is credential-free, its hardening
        is entirely about the IPs it resolves, and a namespace helps with none
        of that. `build_default_tools` keys on this field, so `None` here is
        what keeps the server at exactly six tools."""
        assert build_env(_hello(), process_env={}).web_fetch is None

    def test_a_zero_cap_is_carried_rather_than_replaced_by_the_default(self):
        """`0` means *no cap* on the two content caps, which is the opposite of
        what it means on the retention limits beside them. Reading the frame
        with `or` would turn a deliberate "no cap" into the default silently."""
        env = build_env(_hello(max_read_bytes=0, max_output_bytes=0), process_env={})
        assert env.max_read_bytes == 0
        assert env.max_output_bytes == 0

    def test_the_caps_the_daemon_sends_are_the_ones_it_would_have_used(self):
        """`hello` is now the only thing that decides these, so a second set of
        numbers written into the frame builder would be a silent second default
        the day one of them changes."""
        defaults = ToolEnv(cwd=Path("/w"))
        env = build_env(_hello(), process_env={})
        assert (env.max_output_bytes, env.max_read_lines, env.max_read_bytes) == (
            defaults.max_output_bytes, defaults.max_read_lines, defaults.max_read_bytes,
        )


class TestMergeProxyEnv:
    def test_the_bridge_variables_are_folded_in(self):
        """The whole reason this function exists: `build_bwrap_cmd`'s network
        wrapper sets these on the *server*, and the `subprocess_env` in the
        frame was built by the daemon, which has no bridge and no port."""
        merged = merge_proxy_env(
            {"PATH": "/usr/bin"},
            {"HTTPS_PROXY": "http://127.0.0.1:8118", "HTTP_PROXY": "http://127.0.0.1:8118"},
        )
        assert merged["PATH"] == "/usr/bin"
        assert merged["HTTPS_PROXY"] == "http://127.0.0.1:8118"

    def test_an_empty_no_proxy_is_carried_rather_than_dropped(self):
        """The wrapper sets `NO_PROXY=` to *blank* an inherited exemption list.
        A truthiness test would drop it and silently re-open whatever the
        daemon's own value exempts — which is the one thing an operator setting
        it could not then see."""
        merged = merge_proxy_env({"PATH": "/usr/bin"}, {"NO_PROXY": ""})
        assert "NO_PROXY" in merged and merged["NO_PROXY"] == ""

    def test_the_bridge_value_wins_a_collision(self):
        """Reachability decides this, not precedence in the abstract. The only
        thing that sets a proxy variable on *this* process is the bwrap bridge
        wrapper, and inside `--unshare-net` the bridge on loopback is the only
        proxy a child can reach — so a daemon-side value naming a corporate
        proxy is a host address with no route from in here, and preferring it
        would fail every build with an error naming neither end."""
        merged = merge_proxy_env(
            {"HTTPS_PROXY": "http://corp:3128"},
            {"HTTPS_PROXY": "http://127.0.0.1:8118", "NO_PROXY": ""},
        )
        assert merged["HTTPS_PROXY"] == "http://127.0.0.1:8118"
        assert merged["NO_PROXY"] == ""

    def test_a_daemon_value_survives_where_there_is_no_bridge(self):
        """The other half, and what keeps `passthrough_env_vars` meaningful: no
        wrapper means nothing to merge, so the daemon's value passes through
        untouched rather than being overwritten by an absence."""
        merged = merge_proxy_env({"HTTPS_PROXY": "http://corp:3128"}, {})
        assert merged == {"HTTPS_PROXY": "http://corp:3128"}

    def test_nothing_to_merge_leaves_the_value_alone(self):
        """`None` means "inherit the parent environment" to `ToolEnv`, and on a
        deployment with no network proxy that is already the right answer.
        Returning a dict here would narrow what a direct caller's Bash children
        inherit, for no gain."""
        assert merge_proxy_env(None, {}) is None
        assert merge_proxy_env({"A": "b"}, {}) == {"A": "b"}

    def test_an_emptied_env_stays_empty_and_does_not_become_inheritance(self):
        """`{}` and `None` are opposite instructions, and this is the layer
        between the two places that say so.

        `without_claude_runtime_env` can reduce a task env to `{}`, and both
        `brain/native.py` and `claude_runtime_env.py` spend paragraphs on why
        that must not collapse to `None` — `ToolEnv` reads `None` as "inherit
        the parent environment", and the parent is where the credential came
        from. The hello frame asserts it and `ToolEnv` asserts it; nothing
        asserted it survived the round trip through here.
        """
        assert merge_proxy_env({}, {}) == {}
        # And with a bridge present it gains the proxy and nothing else, rather
        # than materializing the server's whole environment as `None` would.
        assert merge_proxy_env({}, {"HTTPS_PROXY": "http://127.0.0.1:8080"}) == {
            "HTTPS_PROXY": "http://127.0.0.1:8080"
        }

    def test_none_plus_a_bridge_becomes_the_whole_process_environment(self):
        """The one case where `None` cannot survive: the children must get the
        proxy, and the only way to add a key to "inherit everything" is to
        materialize everything."""
        merged = merge_proxy_env(None, {"PATH": "/usr/bin", "HTTPS_PROXY": "http://p:1"})
        assert merged == {"PATH": "/usr/bin", "HTTPS_PROXY": "http://p:1"}

    def test_only_the_three_are_taken(self):
        """Not a general environment copy: the server's own environment is the
        task env plus whatever bwrap's wrapper added, and anything else it
        picked up on the way in is not something to hand the model."""
        merged = merge_proxy_env(
            {"PATH": "/usr/bin"},
            {"HTTPS_PROXY": "http://p:1", "SECRET_TOKEN": "nope"},
        )
        assert "SECRET_TOKEN" not in merged


class TestTheServerDoesNotImportTheSkillsPackage:
    """The tool server loads no `istota.skills` module at all.

    The server is spawned once per **task attempt**, inside the sandbox, so
    whatever it imports is paid for every time. Loading no skill module is what
    keeps a skill's client libraries out of it.

    This is why `git_hardening.py`, `forge_bin.py` and `lib/untrusted.py` live
    outside `skills/` (`.claude/rules/sandbox.md`).

    Asserted as a module set rather than a duration: membership is
    deterministic where a timing bound is flaky, and a function-scope import
    added to dodge this would move the same cost into the agent loop instead of
    removing it — so the probe imports the module *and* builds the tools.

    **`scripts/qt` cannot select this test.** It runs in a subprocess, and
    testmon sees no source lines through one, so a change reintroducing the
    `istota.skills` import is caught by the full run rather than by the edit
    loop. `.claude/rules/testing.md` already names that class; this joins it
    rather than being a new gap.
    """

    #: Imported for the tool-construction half below. `build_default_tools`
    #: only appends WebFetch when a policy is set, so a probe that merely
    #: imported the module would not reach `make_web_fetch_tool`'s body.
    PROBE = (
        "import sys\n"
        "import istota.sandbox.tool_server\n"
        "from pathlib import Path\n"
        "from istota.session.tools import ToolEnv, WebFetchPolicy, build_default_tools\n"
        "env = ToolEnv(cwd=Path('.'), web_fetch=WebFetchPolicy(enabled=True))\n"
        "names = [t.schema.name for t in build_default_tools(env)]\n"
        "assert 'WebFetch' in names, names\n"
        "print(','.join(sorted(m for m in sys.modules if m.startswith('istota.skills'))))\n"
    )

    def test_no_skills_module_is_loaded(self):
        proc = subprocess.run(
            [sys.executable, "-c", self.PROBE],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        # The last line only. Taking the whole of stdout would read a banner or
        # a stray import-time `print` as loaded skill modules, and report "the
        # tool server now imports the skills package" naming nonsense.
        tail = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        loaded = [m for m in tail.split(",") if m]
        assert loaded == [], (
            "the tool server now imports the skills package: " + ", ".join(loaded)
        )


class TestTheSkillsPackageImportsNoSkill:
    """Every skill CLI runs `istota/skills/__init__.py` before its own module.

    So an import there is paid for by every `istota-skill` call, whichever
    skill it names. A module set rather than a duration, and invisible to
    `scripts/qt`, for the reasons given on the class above.
    """

    @staticmethod
    def _loaded_by(module: str) -> set[str]:
        probe = f"import sys\nimport {module}\nprint(','.join(sorted(sys.modules)))\n"
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        loaded = set(proc.stdout.strip().splitlines()[-1].split(","))
        assert module in loaded
        return loaded

    def test_the_package_loads_no_submodule(self):
        loaded = self._loaded_by("istota.skills")
        assert sorted(m for m in loaded if m.startswith("istota.skills.")) == []
        assert "caldav" not in loaded

    def test_a_skill_does_not_load_the_calendar_or_email_skill(self):
        loaded = self._loaded_by("istota.skills.kv")
        assert not loaded & {"caldav", "istota.skills.calendar", "istota.skills.email"}
