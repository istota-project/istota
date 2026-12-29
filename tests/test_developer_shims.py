"""The shims: what `setup_env` writes when a deployment routes builds into a container.

Fifteen small files on the model's `PATH`, each execing a client that speaks the
exec protocol to that user's devbox and exits with the command's real status.
Nothing here contacts anything — the whole point of Design 10 is that this half
of the feature is inert I/O-free file writing, so the tests are file assertions.

**The load-bearing one is `test_shims_are_written_for_a_task_that_selected_nothing`.**
An earlier draft of this design gated the whole container branch on the
`developer` skill being *selected*, and `developer` is a menu skill with no
`always_include` and no `source_types` — it reaches `selected_skills` only via
sticky skills, which is to say on the **second** turn of a conversation. On a
fresh "work on repo X" the shims would have been absent, `npm ci` would have run
host-side, and it would have 403'd at the CONNECT proxy: a feature that silently
did not route on the normal path, failing in a way that reads as flakiness. That
test is the assertion that would have caught it.

The gate that *is* a security decision lives in the executor and is a different
predicate (`"developer" in authorized_skills`); `tests/test_executor_exec_bind.py`
holds that one.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from istota import config as istota_config
from istota import db
from istota.config import (
    Config,
    ContainerConfig,
    DevboxConfig,
    DeveloperConfig,
    SecurityConfig,
)
from istota.credentials.forge_accounts import CommitIdentity
from istota.sandbox.forge_cli import EXIT_CREDENTIAL, EXIT_MISCONFIGURED
from istota.skills.developer import istota_dev, setup_env
from tests.support.developer import scope_for
from tests.support.host_stubs import write_stub

SHIM_DIR_NAME = "exec-shims"


class _Ctx:
    """The shape `dispatch_setup_env_hooks` hands a hook.

    A real `EnvContext` carries more; the hook reads `config`, `task` and
    `user_temp_dir` and nothing else, and building the real one drags in the
    skill index.
    """

    def __init__(self, config, user_temp_dir: Path, user_id: str = "alice", commit_identity=None):
        self.config = config
        self.user_temp_dir = str(user_temp_dir)
        self.task = db.Task(
            id=7, prompt="work on repo x", user_id=user_id,
            source_type="talk", status="running", conversation_token="room-1",
        )
        self.developer = scope_for(config, user_id)
        self.commit_identity = commit_identity
        self.user_resources = []
        self.user_config = None
        self.discovered_calendars = []


def _make_config(tmp_path: Path, *, devbox: bool = True, **container) -> Config:
    repos = tmp_path / "repos"
    repos.mkdir(exist_ok=True)
    config = Config()
    config.developer = DeveloperConfig(
        enabled=True,
        repos_dir=str(repos),
        container=ContainerConfig(**container),
    )
    # Where development work runs is derived, so `[devbox] enabled` is the
    # switch these tests turn.
    config.devbox = DevboxConfig(enabled=devbox, users=["alice"])
    config.security = SecurityConfig(skill_proxy_enabled=True)
    return config


def _run_hook(config: Config, tmp_path: Path, user_id: str = "alice") -> tuple[dict, Path]:
    user_temp = tmp_path / "temp" / user_id
    user_temp.mkdir(parents=True, exist_ok=True)
    env = setup_env(_Ctx(config, user_temp, user_id))
    return env, user_temp


def _shim_dir(user_temp: Path) -> Path:
    return user_temp / ".developer" / SHIM_DIR_NAME


class TestTheCorrectedGate:
    """Design 10, and the finding the whole stage turns on."""

    def test_shims_are_written_for_a_task_that_selected_nothing(self, tmp_path):
        """The first turn of a fresh conversation.

        `setup_env` is dispatched for every skill in the index whatever the task
        selected, and this hook self-gates on configuration alone. Nothing in
        this test mentions a selected skill, because the gate must not consult
        one.
        """
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        assert (_shim_dir(user_temp) / "npm").is_file()

    def test_nothing_is_written_with_the_backend_off(self, tmp_path):
        """A devbox-less deployment is every one that has not opted in: no
        shim, no client, nothing on PATH.

        Not the same claim as "nothing changed" — `repos_dir` became a per-user
        root whether or not a container is in play — but this half of the
        feature is genuinely absent."""
        config = _make_config(tmp_path, devbox=False)

        _, user_temp = _run_hook(config, tmp_path)

        assert not _shim_dir(user_temp).exists()
        assert not (user_temp / ".developer" / "devbox-exec").exists()

    def test_a_shim_left_behind_by_a_previous_task_is_removed(self, tmp_path):
        """`user_temp_dir` persists across tasks. A command taken out of
        `shim_commands` — or a deployment that turned its devbox off — must
        not leave a file on the model's PATH that still execs the client, since
        the shell resolves by name and nothing else would notice."""
        config = _make_config(tmp_path)
        _, user_temp = _run_hook(config, tmp_path)
        assert (_shim_dir(user_temp) / "cargo").is_file()

        config.devbox.enabled = False
        _run_hook(config, tmp_path)

        assert not (_shim_dir(user_temp) / "cargo").exists()

    def test_a_user_with_no_devbox_gets_no_shims(self, tmp_path):
        """#1512: on an install where somebody else has a devbox."""
        config = _make_config(tmp_path)

        env, user_temp = _run_hook(config, tmp_path, user_id="bob")

        assert not _shim_dir(user_temp).exists()
        assert SHIM_DIR_NAME not in env.get("ISTOTA_PATH_PREPEND", "")

    def test_a_user_taken_off_the_list_loses_their_shims(self, tmp_path):
        config = _make_config(tmp_path)
        _, user_temp = _run_hook(config, tmp_path)
        assert (_shim_dir(user_temp) / "node").is_file()

        config.devbox.users = ["bob"]
        _run_hook(config, tmp_path)

        assert not (_shim_dir(user_temp) / "node").exists()

    def test_a_listed_user_keeps_the_shims_with_no_socket(self, tmp_path):
        """Configuration, never availability: a stopped devbox has to fail at
        the shim, not move the build out of the container."""
        config = _make_config(tmp_path, exec_socket_dir=str(tmp_path / "nothing-here"))

        _, user_temp = _run_hook(config, tmp_path)

        assert (_shim_dir(user_temp) / "npm").is_file()

    def test_narrowing_the_list_removes_the_shim_it_dropped(self, tmp_path):
        config = _make_config(tmp_path)
        _, user_temp = _run_hook(config, tmp_path)
        assert (_shim_dir(user_temp) / "yarn").is_file()

        config.developer.container.shim_commands = ["npm"]
        _run_hook(config, tmp_path)

        assert not (_shim_dir(user_temp) / "yarn").exists()
        assert (_shim_dir(user_temp) / "npm").is_file()


class TestWhatIsOnPath:
    def test_one_shim_per_configured_command_and_each_is_executable(self, tmp_path):
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        for command in config.developer.container.shim_commands:
            path = _shim_dir(user_temp) / command
            assert path.is_file(), f"no shim for {command}"
            assert path.stat().st_mode & stat.S_IXUSR, f"{command} is not executable"

    @pytest.mark.parametrize("absent", ["python3", "python", "make"])
    def test_the_deliberate_absences(self, absent, tmp_path):
        """`python3` because the sandbox starts its own network bridge with it,
        several `developer/skill.md` recipes parse forge output with `python3
        -c`, and the exec client is itself a Python script. `make` because
        shimming a driver inverts routing for everything beneath it: a Makefile
        calling `git`, `gh` or `python3` would get the container's copies."""
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        assert not (_shim_dir(user_temp) / absent).exists()

    def test_an_operator_cannot_shim_the_sandboxs_own_machinery(self, tmp_path):
        """`make` is configurable; `python3` and `git` are not, because a shim
        for either routes machinery the sandbox itself runs into a container
        that has no copy of it — breaking tasks that never touch a build."""
        config = _make_config(tmp_path)
        config.developer.container.shim_commands = list(
            istota_config._parse_container_block(
                {"shim_commands": ["npm", "python3", "git", "make"]}
            )["shim_commands"]
        )

        _, user_temp = _run_hook(config, tmp_path)

        assert (_shim_dir(user_temp) / "make").is_file()
        assert not (_shim_dir(user_temp) / "python3").exists()
        assert not (_shim_dir(user_temp) / "git").exists()

    def test_the_shim_directory_is_on_the_returned_path(self, tmp_path):
        config = _make_config(tmp_path)

        env, user_temp = _run_hook(config, tmp_path)

        entries = env["ISTOTA_PATH_PREPEND"].split(os.pathsep)
        assert str(_shim_dir(user_temp)) in entries

    def test_the_forge_wrappers_keep_their_place_ahead_of_it(self, tmp_path):
        """`.developer` first, so a shim can never shadow `gh` or `glab`."""
        config = _make_config(tmp_path)
        config.developer.gitlab_token = "t" * 20
        config.developer.gitlab_url = "https://gitlab.example.com"

        env, user_temp = _run_hook(config, tmp_path)

        entries = env["ISTOTA_PATH_PREPEND"].split(os.pathsep)
        assert entries == [str(user_temp / ".developer"), str(_shim_dir(user_temp))]
        assert (user_temp / ".developer" / "gh").is_file()
        assert (user_temp / ".developer" / "glab").is_file()

    def test_the_path_entry_arrives_with_no_forge_token_configured(self, tmp_path):
        """A deployment routing builds into the devbox does so whether or not it
        has a forge. Before this the reserved key was set only inside the
        forge-wrapper branch. `.developer` is there too, for `istota-dev`, and
        still first."""
        config = _make_config(tmp_path)

        env, user_temp = _run_hook(config, tmp_path)

        entries = env["ISTOTA_PATH_PREPEND"].split(os.pathsep)
        assert entries == [str(user_temp / ".developer"), str(_shim_dir(user_temp))]


class TestBothPathsAreBakedIn:
    """Design 5. A shim runs as a child of the model's own shell, so an
    env-supplied path is a path the model chooses — and an earlier draft baked
    the client path on exactly that reasoning and then introduced the socket as
    an environment variable one section later, which would have let
    `ISTOTA_DEVBOX_EXEC_SOCKET=/tmp/mine npm ci` return a fabricated exit 0 from
    a socket the model wrote.
    """

    def test_the_client_path_and_the_socket_path_are_both_literals(self, tmp_path):
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        body = (_shim_dir(user_temp) / "npm").read_text()
        client = user_temp / ".developer" / "devbox-exec"
        socket = istota_config.exec_socket_path(config, "alice")
        assert str(client) in body
        assert str(socket) in body

    def test_no_environment_variable_carries_either(self, tmp_path):
        """Not "the well-known name is absent" — *no* expansion of anything.

        A shim that read either path from a variable would be defeated by one
        assignment in front of the command, and a check for a particular
        variable name would pass the moment somebody picked a different name.
        """
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        body = (_shim_dir(user_temp) / "npm").read_text()
        code = "\n".join(
            line for line in body.splitlines() if not line.lstrip().startswith("#")
        )
        # `"$@"` is the command's own arguments and is the one expansion a shim
        # legitimately performs.
        assert code.count("$") == code.count('"$@"'), (
            f"a shim expands something other than its arguments:\n{code}"
        )

    def test_no_shim_names_a_devbox_environment_variable(self, tmp_path):
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        for path in _shim_dir(user_temp).iterdir():
            assert "ISTOTA_DEVBOX_EXEC_SOCKET" not in path.read_text()

    def test_the_socket_is_this_users_and_not_the_parent(self, tmp_path):
        """The parent holds every user's socket; mounting or naming it would be
        arbitrary command execution against another user's repositories."""
        config = _make_config(tmp_path)
        config.devbox.users = ["alice", "bob"]

        _, alice_temp = _run_hook(config, tmp_path, user_id="alice")
        _, bob_temp = _run_hook(config, tmp_path, user_id="bob")

        alice = (_shim_dir(alice_temp) / "npm").read_text()
        bob = (_shim_dir(bob_temp) / "npm").read_text()
        assert "/alice/exec.sock" in alice
        assert "/bob/exec.sock" in bob
        assert "/bob/" not in alice

    def test_a_path_with_a_space_survives_quoting(self, tmp_path):
        """The paths are interpolated as shell literals, and a task temp
        directory is operator-configured."""
        spaced = tmp_path / "a dir with spaces"
        spaced.mkdir()
        config = _make_config(tmp_path)
        config.developer.container.exec_socket_dir = str(spaced / "exec")

        _, user_temp = _run_hook(config, tmp_path)

        body = (_shim_dir(user_temp) / "npm").read_text()
        assert "'" in body, "an unquoted path with a space would word-split"


class TestStdinAndArguments:
    def test_a_pipe_passes_stdin_and_a_terminal_does_not(self, tmp_path):
        """`[ -t 0 ]` tests exactly the condition the server's refusal was
        written for — keeping a child off the operator's tty under `istota
        serve`. Never setting it silently breaks every pipeline into a shimmed
        command and, under the native Bash tool's pipefail, colours the result
        141."""
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        body = (_shim_dir(user_temp) / "npm").read_text()
        assert "[ -t 0 ]" in body
        lines = [line.strip() for line in body.splitlines() if line.strip().startswith("exec ")]
        assert len(lines) == 2
        terminal, piped = lines
        assert "--stdin" not in terminal
        assert "--stdin" in piped

    def test_a_shim_actually_forwards_the_flag_when_run(self, tmp_path):
        """Executed rather than read. A shim is a shell script and the branch is
        the whole of its logic; asserting on the text alone would pass on a
        script whose `if` was inverted."""
        import subprocess

        config = _make_config(tmp_path)
        _, user_temp = _run_hook(config, tmp_path)
        shim = _shim_dir(user_temp) / "npm"

        # Replace the client with something that reports its own argv, so the
        # shim's branch is what is under test rather than the transport.
        client = user_temp / ".developer" / "devbox-exec"
        client.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        client.chmod(0o755)

        piped = subprocess.run(
            [str(shim), "ci", "--foo bar", "*.js"],
            capture_output=True, text=True, stdin=subprocess.PIPE, check=False,
        )

        argv = piped.stdout.splitlines()
        assert "--stdin" in argv, "a shim reading from a pipe did not forward stdin"
        # An argument carrying a space and one carrying a glob travel verbatim:
        # the shim uses "$@" and the client is exec'd, so nothing re-splits or
        # re-globs them. The tail is asserted whole rather than by membership —
        # word splitting would leave "--foo" and "bar" as two entries, and a
        # membership check on "*.js" would pass on a shell that globbed it into
        # nothing.
        assert argv[-4:] == ["npm", "ci", "--foo bar", "*.js"]


class TestTheCopiedFiles:
    def test_the_client_and_the_protocol_module_are_byte_identical(self, tmp_path):
        """Two files, not one. A single standalone script would put the wire
        format in three places — module, vendored container copy, client — with
        `scripts/sync-devbox-lib.sh` covering only one of them."""
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        source_dir = Path(istota_config.__file__).resolve().parent
        for name, source in (
            ("devbox-exec", "devbox/exec_client.py"),
            ("devbox_exec_protocol.py", "devbox/exec_protocol.py"),
        ):
            copied = (user_temp / ".developer" / name).read_text()
            assert copied == (source_dir / source).read_text(), f"{name} drifted"

    def test_the_protocol_module_keeps_its_import_name(self, tmp_path):
        """The client resolves it as the file beside itself
        (`import devbox_exec_protocol`), so the filename is load-bearing rather
        than cosmetic."""
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        assert (user_temp / ".developer" / "devbox_exec_protocol.py").is_file()

    def test_the_client_is_executable(self, tmp_path):
        config = _make_config(tmp_path)

        _, user_temp = _run_hook(config, tmp_path)

        mode = (user_temp / ".developer" / "devbox-exec").stat().st_mode
        assert mode & stat.S_IXUSR


class TestConcurrentTasksForOneUser:
    """The worker pool is *threads in one process*, and they share `user_temp_dir`.

    A temp name keyed on the pid is therefore the same name for both, and a
    sweep that unlinked everything outside `keep` would take the other writer's
    in-flight file. Either way `_install_exec_transport` catches the OSError and
    returns "", so the loser's whole `setup_env` output is discarded by
    `dispatch_setup_env_hooks` — no shims and no credential helper — and its
    `npm ci` runs host-side and 403s at the CONNECT proxy. That reads as a flaky
    network, which is the symptom this feature exists to remove.
    """

    def test_two_threads_writing_at_once_both_get_their_shims(self, tmp_path):
        import threading

        config = _make_config(tmp_path)
        user_temp = tmp_path / "temp" / "alice"
        user_temp.mkdir(parents=True)

        start = threading.Barrier(6)
        failures: list[BaseException] = []

        def _work():
            try:
                start.wait(timeout=10)
                for _ in range(4):
                    env = setup_env(_Ctx(config, user_temp))
                    # The shim directory, not just the key: `.developer`
                    # is on the prepend for every admin task now, so the key
                    # alone no longer shows the shim install succeeded.
                    entries = env.get("ISTOTA_PATH_PREPEND", "").split(os.pathsep)
                    if str(_shim_dir(user_temp)) not in entries:
                        raise AssertionError("the hook returned no shim PATH entry")
            except BaseException as exc:  # noqa: BLE001 - reported, not swallowed
                failures.append(exc)

        threads = [threading.Thread(target=_work) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert not failures, failures
        for command in config.developer.container.shim_commands:
            assert (_shim_dir(user_temp) / command).is_file(), command

    def test_a_sweep_leaves_another_writers_temp_file_alone(self, tmp_path):
        """Directly, rather than by winning a race: a dot-prefixed file in the
        shim directory is somebody's half-written shim."""
        from istota.skills.developer import _remove_shims

        config = _make_config(tmp_path)
        _, user_temp = _run_hook(config, tmp_path)
        in_flight = _shim_dir(user_temp) / ".npm.abc123"
        in_flight.write_text("half a shim")

        _remove_shims(_shim_dir(user_temp), keep={"npm"})

        assert in_flight.is_file()
        assert not (_shim_dir(user_temp) / "cargo").exists()


class TestItContactsNothing:
    def test_no_socket_is_opened(self, tmp_path, monkeypatch):
        """`setup_env` runs for every skill on every task, so a round trip here
        would sit in front of every Talk reply, every briefing, every cron row
        and every heartbeat tick — and a devbox outage would become a failed
        briefing. That is the ISSUE-288 shape, and it is why Design 10 deleted
        the setup-time ping in favour of a `doctor` check."""
        import socket as socket_module

        opened: list = []
        real_socket = socket_module.socket

        class _Watched(real_socket):  # type: ignore[misc, valid-type]
            def connect(self, address):  # noqa: ANN001
                opened.append(address)
                raise AssertionError(f"setup_env opened a socket to {address}")

        monkeypatch.setattr(socket_module, "socket", _Watched)
        config = _make_config(tmp_path)

        _run_hook(config, tmp_path)

        assert not opened

    def test_a_task_with_no_user_writes_no_shims(self, tmp_path):
        """The heartbeat builds a task with no user id. There is no per-user
        socket to name, so there is nothing honest to write."""
        config = _make_config(tmp_path)
        user_temp = tmp_path / "temp" / "none"
        user_temp.mkdir(parents=True)
        ctx = _Ctx(config, user_temp, user_id="")

        setup_env(ctx)

        assert not _shim_dir(user_temp).exists()


class TestTheRepositoryHelper:
    """`istota-dev` and its config file, installed whenever the task has a
    repos subtree, with or without a forge token, with or without a devbox."""

    def _hook(self, tmp_path, *, admin=True, **developer):
        config = _make_config(tmp_path, devbox=False)
        for key, value in developer.items():
            setattr(config.developer, key, value)
        user_temp = tmp_path / "temp" / "alice"
        user_temp.mkdir(parents=True, exist_ok=True)
        ctx = _Ctx(config, user_temp)
        ctx.developer = scope_for(config, "alice", admin)
        return setup_env(ctx), user_temp / ".developer"

    def test_the_helper_and_its_config_are_written_at_their_modes(self, tmp_path):
        _, dev_bin = self._hook(tmp_path)

        helper = dev_bin / "istota-dev"
        cfg = dev_bin / "istota-dev.json"
        assert stat.S_IMODE(helper.stat().st_mode) == 0o700
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
        assert helper.read_text() == Path(istota_dev.__file__).read_text()

    def test_developer_is_on_the_prepend_with_no_token_and_no_devbox(self, tmp_path):
        """Public repositories need no token. Before this the prepend was set
        only by the forge-token branch and the exec-transport branch."""
        env, dev_bin = self._hook(tmp_path)

        assert env["ISTOTA_PATH_PREPEND"].split(os.pathsep) == [str(dev_bin)]

    def test_the_config_names_the_emitted_repos_dir(self, tmp_path):
        env, dev_bin = self._hook(
            tmp_path, gitlab_url="https://gitlab.example.com/", github_url="",
            gitea_url="https://git.example.com/forge/",
        )

        cfg = json.loads((dev_bin / "istota-dev.json").read_text())
        assert cfg["repos_dir"] == env["DEVELOPER_REPOS_DIR"]
        assert cfg["version"] == istota_dev.CONFIG_VERSION
        assert cfg["bot_dir"] == "istota"
        assert cfg["forges"] == {
            "gitlab": {"url": "https://gitlab.example.com"},
            "gitea": {"url": "https://git.example.com/forge"},
        }

    def test_a_forge_url_with_userinfo_is_redacted_and_still_refused(self, tmp_path):
        """The value must not land in a file the sandbox reads, and the helper
        must still stop on it rather than clone from the bare host."""
        secret = "s3cr3t-value"
        _, dev_bin = self._hook(
            tmp_path, gitlab_url=f"https://bot:{secret}@gitlab.example.com",
        )

        assert secret not in (dev_bin / "istota-dev.json").read_text()
        with pytest.raises(istota_dev.Stop) as stop:
            istota_dev.load_config(dev_bin / "istota-dev.json")
        assert stop.value.code == istota_dev.EXIT_CREDENTIAL

    def test_the_installed_copy_runs_against_its_config(self, tmp_path):
        """Through the real seam: the copy, run by an isolated `python3 -I`,
        finds the config beside itself and resolves the repository under the
        task's subtree."""
        env, dev_bin = self._hook(tmp_path, github_url="")
        proc = subprocess.run(
            [sys.executable, "-I", str(dev_bin / "istota-dev"),
             "worktree", "gitlab:acme/widget", "fix-thing"],
            capture_output=True, text=True, timeout=60,
            env={"PATH": os.environ.get("PATH", ""), "ISTOTA_TASK_ID": "7",
                 "DEVELOPER_REPOS_DIR": env["DEVELOPER_REPOS_DIR"]},
        )

        assert proc.returncode == istota_dev.EXIT_MISSING, proc.stdout + proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["error"] == (
            f"no bare clone at {env['DEVELOPER_REPOS_DIR']}/acme/widget.git"
        )

    def test_a_non_admin_gets_no_helper_and_a_stale_one_is_removed(self, tmp_path):
        _, dev_bin = self._hook(tmp_path)
        assert (dev_bin / "istota-dev").is_file()

        env, dev_bin = self._hook(tmp_path, admin=False)

        assert not (dev_bin / "istota-dev").exists()
        assert not (dev_bin / "istota-dev.json").exists()
        assert "ISTOTA_PATH_PREPEND" not in env

    def test_an_unparseable_forge_url_is_still_redacted(self, tmp_path):
        secret = "s3cr3t-value"
        _, dev_bin = self._hook(tmp_path, gitlab_url=f"https://bot:{secret}@[::1")

        assert secret not in (dev_bin / "istota-dev.json").read_text()

    def test_wrappers_left_by_a_token_configured_task_are_removed(self, tmp_path):
        """`.developer` is on PATH whenever there is a repos subtree, so a
        wrapper from an earlier task must not stay reachable once the tokens
        are gone."""
        _, dev_bin = self._hook(
            tmp_path, gitlab_token="t" * 20, gitlab_url="https://gitlab.example.com",
        )
        names = ("gh", "glab", "tea", "github-api", "gitlab-api", "forge-policy.json")
        assert all((dev_bin / name).is_file() for name in names)

        env, dev_bin = self._hook(tmp_path, gitlab_token="")

        assert not [name for name in names if (dev_bin / name).exists()]
        assert (dev_bin / "istota-dev").is_file()
        assert env["ISTOTA_PATH_PREPEND"].split(os.pathsep) == [str(dev_bin)]


class TestTheGitCredentialHelpers:
    """The username is typed by a user, and the helper is a shell script."""

    def _answer(self, tmp_path, **developer):
        config = _make_config(tmp_path, devbox=False)
        config.security.credential_broker.enabled = True
        config.developer.gitea_url = "https://git.example.com"
        for name, value in developer.items():
            setattr(config.developer, name, value)
        env, _ = _run_hook(config, tmp_path)
        proc = subprocess.run([env["GIT_CONFIG_VALUE_0"], "get"], capture_output=True, text=True,
                              cwd=tmp_path, env={"PATH": os.environ["PATH"]})
        assert (proc.returncode, proc.stderr) == (0, "")
        return proc.stdout.splitlines()

    @pytest.mark.parametrize("forge", ["gitlab", "github", "gitea"])
    @pytest.mark.parametrize("name", [
        "a;touch pwned", "$(touch pwned)", "`touch pwned`", "it's \\n %s", "two  spaces", "-n",
    ])
    def test_a_username_is_data(self, tmp_path, forge, name):
        lines = self._answer(tmp_path, **{f"{forge}_token": "t", f"{forge}_username": name})
        assert lines == [f"username={name}", "password={{cred:forge." + forge + "}}"]
        assert not (tmp_path / "pwned").exists()

    @pytest.mark.parametrize("forge, name", [
        ("gitlab", "oauth2"), ("github", "x-access-token"), ("gitea", "x-access-token"),
    ])
    def test_no_username_is_the_forges_own_for_a_token(self, tmp_path, forge, name):
        assert self._answer(tmp_path, **{f"{forge}_token": "t", f"{forge}_username": ""})[0] == (
            f"username={name}")

    def test_a_forge_with_no_address_gets_no_helper(self, tmp_path):
        """`credential..helper` would be a key for every host."""
        config = _make_config(tmp_path, devbox=False)
        config.developer.gitea_token = "t"
        env, user_temp = _run_hook(config, tmp_path)
        assert "GIT_CONFIG_COUNT" not in env
        assert not (user_temp / ".developer/git-credential-helper-gitea").exists()


class TestTheInstalledTea:
    """The hook's own files, run: the wrapper it installed, the policy it wrote and
    the config directory it seeded, in front of a stand-in for the real `tea`."""

    def _run(self, tmp_path, *args, broker, **developer):
        real = tmp_path / "real-tea"
        write_stub(real, """#!/bin/sh
echo "$*|$GITEA_INSTANCE_URL|$GITEA_TOKEN|$XDG_CONFIG_HOME"
""")
        config = _make_config(tmp_path, devbox=False)
        config.security.credential_broker.enabled = broker
        config.developer.tea_bin_path = str(real)
        for name, value in developer.items():
            setattr(config.developer, name, value)
        env, user_temp = _run_hook(config, tmp_path)
        proc = subprocess.run(
            ["tea", *args], capture_output=True, text=True,
            env={"PATH": env["ISTOTA_PATH_PREPEND"] + os.pathsep + os.environ["PATH"],
                 "HOME": str(tmp_path), "ISTOTA_SKILL_PROXY_SOCK": str(tmp_path / "no-socket")},
        )
        return proc, user_temp / ".developer"

    def test_it_runs_with_the_account_and_the_seeded_config(self, tmp_path):
        proc, dev_bin = self._run(
            tmp_path, "pulls", "list", broker=True,
            gitea_url="https://git.example.com/forge/", gitea_token="t",
        )
        cfg = dev_bin / "gitea-config"
        assert (proc.returncode, proc.stdout, proc.stderr) == (
            0, f"pulls list|https://git.example.com/forge|{{{{cred:forge.gitea}}}}|{cfg}\n", "")
        seeded = cfg / "tea" / "config.yml"
        assert stat.S_IMODE(seeded.stat().st_mode) == 0o600
        assert seeded.read_text() == ""

    @pytest.mark.parametrize("broker", [True, False])
    @pytest.mark.parametrize("url, code, says", [
        ("", EXIT_MISCONFIGURED, "developer.gitea_url"),
        ("https://git.example.com", EXIT_CREDENTIAL, "no Gitea/Forgejo account is connected"),
    ])
    def test_a_user_of_another_forge_is_told_where_to_connect(
        self, tmp_path, broker, url, code, says,
    ):
        proc, _ = self._run(tmp_path, "pulls", "list", broker=broker,
                            gitlab_token="t", gitea_url=url)
        assert (proc.returncode, proc.stdout) == (code, "")
        assert says in proc.stderr
        assert "Settings > Connections, Git accounts" in proc.stderr
        assert proc.stderr.count("\n") == 1


class TestTheCommitIdentity:
    """The user's name and email for commits, given to git as config pairs."""

    ALICE = CommitIdentity("Alice", "alice@example.com")

    def _env(self, tmp_path, *forges, identity=ALICE):
        config = _make_config(tmp_path, devbox=False)
        for forge in forges:
            setattr(config.developer, f"{forge}_url", f"https://{forge}.com/")
            setattr(config.developer, f"{forge}_token", "t")
        user_temp = tmp_path / "temp" / "alice"
        user_temp.mkdir(parents=True, exist_ok=True)
        return setup_env(_Ctx(config, user_temp, commit_identity=identity))

    @pytest.fixture
    def git(self, tmp_path):
        """git as the task's shell runs it, in a repository with an identity of its own."""
        repo = tmp_path / "repo"
        repo.mkdir()

        def run(env, *args):
            base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}
            return subprocess.run(["git", *args], cwd=repo, env={**base, **env}, check=True,
                                  capture_output=True, text=True).stdout.strip()

        run({}, "init", "-q")
        run({}, "config", "user.name", "Repo")
        run({}, "config", "user.email", "repo@example.com")
        return run

    def _commit(self, git, env, *options):
        git(env, *options, "commit", "-q", "--allow-empty", "-m", "m")
        return git({}, "log", "-1", "--format=%an <%ae>|%cn <%ce>").split("|")

    @pytest.mark.parametrize("identity", [None, ALICE])
    @pytest.mark.parametrize("forges", [(), ("github",), ("gitea",), ("gitlab", "github", "gitea")])
    def test_git_reads_every_pair(self, tmp_path, git, forges, identity):
        env = self._env(tmp_path, *forges, identity=identity)
        keys = [f"credential.https://{forge}.com.helper" for forge in forges]
        keys += ["user.name", "user.email"] if identity else []
        listed = git(env, "config", "--list", "--name-only", "--show-scope").splitlines()
        assert [line for line in listed if line.startswith("command")] == [f"command\t{key}" for key in keys]
        assert env.get("GIT_CONFIG_COUNT") == (str(len(keys)) if keys else None)
        assert len([name for name in env if name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]) == 2 * len(keys)

    def test_a_commit_has_the_users_name_and_not_the_repositorys(self, tmp_path, git):
        assert self._commit(git, self._env(tmp_path, "gitlab")) == ["Alice <alice@example.com>"] * 2

    def test_without_an_identity_the_repositorys_own_still_decides(self, tmp_path, git):
        env = self._env(tmp_path, "gitlab", identity=None)
        assert self._commit(git, env) == ["Repo <repo@example.com>"] * 2

    def test_a_command_can_still_name_another(self, tmp_path, git):
        env = self._env(tmp_path)
        assert self._commit(git, env, "-c", "user.email=bob@example.com") == ["Alice <bob@example.com>"] * 2
        author = {"GIT_AUTHOR_NAME": "Bob", "GIT_AUTHOR_EMAIL": "bob@example.com"}
        assert self._commit(git, {**env, **author}) == ["Bob <bob@example.com>", "Alice <alice@example.com>"]
        assert not [name for name in env if name.startswith(("GIT_AUTHOR", "GIT_COMMITTER"))]
