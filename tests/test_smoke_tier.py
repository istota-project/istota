"""The smoke tier's own wiring, held down without bringing a stack up.

`tests/smoke/` needs Docker and is deselected by default, so everything it
depends on that *can* be checked cheaply is checked here instead — the same
split, and for the same reason, as `tests/test_image_tier.py` one tier below.

Two tests in `TestTheComposeFileIsAddressable` do shell out to
`docker compose config`, which is compose's own parser and the only thing that
applies the interpolation and schema rules a real invocation will. It parses
locally and needs no daemon, so it is fast and always runs. Nothing here builds
an image or starts a container.

The parts worth guarding are the ones whose failure mode is silence: a marker
that stops deselecting (so `uv run pytest` starts building images), a
`wait_ready` that never returns for a service with no health check, a compose
`ps` parser that reads every state as "not started yet", and a probe that builds
a WHERE clause ignoring its filters and therefore matches every row.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from testbed import profiles
from testbed import stack as compose_support
from testbed.probe import WATERMARK_TABLES, Probe
from testbed.services import gitlab
from tests.support.nested_pytest import run_nested_pytest

REPO = Path(__file__).resolve().parents[1]
#: The lean stack: the shipped compose file plus the harness concessions.
COMPOSE_FILE = REPO / "docker" / "docker-compose.yml"
TESTBED_OVERLAY = REPO / "testbed" / "compose" / "testbed.yml"
NEXTCLOUD_OVERLAY = REPO / "testbed" / "compose" / "nextcloud.yml"

#: What the nested collects below walk. A tier guard asserts about the items of
#: one tier, so it need not pay for the whole tree — 26631 items against 278
#: here, and 12s warm against 0.4s (ISSUE-492).
#:
#: The two spellings are not interchangeable, and `tests/smoke/` alone is the
#: trap. With the smoke marker deselected, everything in that directory
#: deselects, pytest exits 5 for an empty collection, and a `returncode == 0`
#: assertion then fails for a reason unrelated to the guard. The wider scope
#: keeps the selected set non-empty while still leaving the marked items
#: collected-then-deselected, which is the state the guard is about.
SMOKE_DIR_ONLY = ["tests/smoke/"]

#: And the wider one covers **every** serial tier, not just this file's own.
#: `SERIAL_TIER_MARKERS` is `("smoke", "full", "testbed")`, and the hook under
#: test raises if *any* selected item carries one of them — so the whole-tree
#: collect this replaced was, incidentally, the only end-to-end witness that
#: `testbed` is deselected by `addopts` too. Scoping to `tests/smoke/` alone
#: silently dropped most of the deselected items and left that marker guarded
#: by nothing. Found in review; the wider scope costs the same 0.4s as the one
#: directory did.
SERIAL_TIER_SCOPE = [
    "tests/smoke/",
    "tests/full/",
    "tests/testbed/",
    "tests/test_smoke_tier.py",
]

# Deliberately not `os.environ`: these checks are about what rides in the
# argument list, and an inherited environment would satisfy them either way.
_MINIMAL_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin"}


def _require_compose_cli() -> None:
    """Skip only when the compose CLI is genuinely absent.

    Not `docker_available()`, which runs `docker info` — a round trip of up to
    15 seconds that gates on a *daemon*. `docker compose config` is a local
    parse: verified against an unreachable `DOCKER_HOST`, it still resolves and
    exits 0. Gating on the daemon would make these two tests both slower and
    stricter than what they actually need.
    """
    import shutil

    if shutil.which("docker") is None:
        pytest.skip("the docker CLI is not installed")


class TestTheMarkerIsWired:
    def test_the_smoke_marker_is_registered_and_deselected_by_default(self):
        body = (REPO / "pyproject.toml").read_text()

        assert '"smoke:' in body, "the smoke marker is not registered"
        assert "not smoke" in body, (
            "smoke is not in the default deselection, so `uv run pytest` would "
            "try to build and start a compose stack"
        )

    def test_the_default_run_collects_nothing_from_the_smoke_directory(self):
        result = _collect(SMOKE_DIR_ONLY)

        assert result.returncode == 5, f"{result.stdout}\n{result.stderr}"
        assert "deselected" in result.stdout, result.stdout

    def test_the_linux_driver_deselects_smoke_too(self):
        """Parity with the tier below, and for the same reason.

        `scripts/test-linux.sh` runs the suite with its own `-m`, which
        *replaces* addopts rather than composing with it. A marker deselected in
        one and not the other runs inside the Linux runner and nowhere else —
        so a stack build would fire in a container with no Docker socket.
        """
        driver = (REPO / "scripts" / "test-linux.sh").read_text()

        assert "not smoke" in driver, (
            "scripts/test-linux.sh does not deselect the smoke marker"
        )

    def test_every_smoke_test_carries_the_marker(self):
        # A file added without `pytestmark` would run in the default suite and
        # hang on a Docker build. The marker is applied at module level, so this
        # is a check that the module-level line is present in each file.
        # Either spelling: the bare mark, or a list that carries it (the email
        # files add their profile beside it).
        marked = re.compile(r"^pytestmark = (\[[^\n]*)?pytest\.mark\.smoke\b", re.M)
        files = sorted((REPO / "tests" / "smoke").glob("test_*.py"))
        assert files, "no smoke tests found; this guard would pass vacuously"
        for path in files:
            assert marked.search(path.read_text()), path


class TestTheXdistGuard:
    """Two halves, because neither covers the other.

    The collection hook catches the `--collect-only` and `--dist` spellings
    before anything is built; `_require_no_xdist` catches a real parallel run,
    which the hook structurally cannot see.
    """

    def test_the_collection_hook_rejects_the_collect_only_spelling(self):
        result = _collect(SMOKE_DIR_ONLY, ["-m", "smoke", "-n", "2"])

        assert result.returncode == 4, (
            f"expected a usage error, got {result.returncode}\n"
            f"{result.stdout}\n{result.stderr}"
        )
        assert "must run with -n0" in result.stdout + result.stderr

    def test_the_guard_does_not_fire_on_the_default_run(self):
        # The direction that would break every ordinary `uv run pytest`: the
        # hook is `trylast` so `-m` deselection has already emptied the serial
        # items by the time it runs. That precondition is about deselection, not
        # about the size of the tree, so the scoped collect witnesses it exactly
        # — across all four serial markers, since the hook reads them all.
        result = _collect(SERIAL_TIER_SCOPE)

        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
        assert "deselected" in result.stdout, (
            "nothing was deselected, so this passed without exercising the "
            f"precondition it is about\n{result.stdout}"
        )

    def test_the_scope_reaches_every_serial_marker(self):
        """The guard above is only as good as what it walks.

        Its verdict is "the hook did not fire", which a scope holding no items
        of a given marker returns just as happily. So this pins that each of
        `SERIAL_TIER_MARKERS` has a directory in the scope — the property that
        made the whole-tree collect worth replacing rather than merely shrinking.
        """
        from tests.conftest import SERIAL_TIER_MARKERS

        for marker in SERIAL_TIER_MARKERS:
            assert f"tests/{marker}/" in SERIAL_TIER_SCOPE, (
                f"the {marker} tier is in SERIAL_TIER_MARKERS but no directory "
                "in SERIAL_TIER_SCOPE collects it, so the default-run guard "
                "cannot see whether addopts still deselects it"
            )

    def test_a_real_xdist_run_is_refused_before_anything_is_built(self):
        """The scenario the collection hook structurally cannot see.

        Under a real `-n 2` the controller never calls
        `pytest_collection_modifyitems` — it holds no items — and xdist clears
        `numprocesses` in the workers so they do not re-fan-out. Every reading
        available to that hook says "not parallel". The refusal happens at
        fixture setup, before `require_docker()` and before any build, so this
        test needs no Docker daemon and costs a fraction of a second.
        """
        result = run_nested_pytest(
            scope=["tests/smoke/test_lean_stack.py::TestTheStackAnswersATask"],
            args=["-q", "--no-header", "-m", "smoke", "-n", "2"],
            cwd=REPO,
        )
        output = result.stdout + result.stderr

        assert result.returncode != 0, f"a real xdist run was not refused\n{output}"
        assert "must run with -n0" in output, output
        assert "xdist worker" in output, output


def _collect(scope: list[str], args: list[str] | None = None):
    """A nested `--collect-only` pytest over `scope`, from the repo root.

    The scope is what keeps this off the whole tree; `run_nested_pytest` carries
    the rest, including turning a breached bound into a failure that names the
    tier rather than a `TimeoutExpired` traceback (ISSUE-492).
    """
    return run_nested_pytest(
        scope=scope,
        args=["--collect-only", "-q", *(args or [])],
        cwd=REPO,
    )


def _lean_env_file(tmp_path: Path, **extra: str) -> Path:
    """The env-file a lean stack boots with, as `stack.lean_env` builds it."""
    environment = compose_support.lean_env(
        {}, image="istota-test/lean:unit", config_dir=tmp_path, secrets_dir=tmp_path / "secrets",
    )
    environment.update(extra)
    compose_support.write_secrets(tmp_path / "secrets", {})
    return compose_support.write_env_file(tmp_path / "compose.env", environment)


class TestTheComposeFileIsAddressable:
    """`docker compose config` is the parser, not a YAML load — it applies the
    interpolation and schema rules the real invocation will."""

    def _config(self, args: list[str], *, env: dict, what: str = "--services") -> subprocess.CompletedProcess:
        return subprocess.run(
            args + ["config", what],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

    def test_the_lean_stack_is_the_shipped_services(self, tmp_path):
        """No Nextcloud, no harness-only service: daemon, web and nginx, the
        stack an operator runs with no profile on."""
        _require_compose_cli()
        args = compose_support.compose_args(
            COMPOSE_FILE, project="cfg-check", env_file=_lean_env_file(tmp_path),
            overlays=[TESTBED_OVERLAY],
        )

        result = self._config(args, env=_MINIMAL_ENV)

        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
        assert sorted(result.stdout.split()) == ["daemon", "nginx", "web"], result.stdout

    def test_the_full_stack_adds_the_fixture(self, tmp_path):
        _require_compose_cli()
        env_file = _lean_env_file(
            tmp_path, POSTGRES_PASSWORD="p", ADMIN_PASSWORD="p", NC_PORT="18080",
            BOT_USER="istota", BOT_PASSWORD="p", USER_NAME="testuser",
            USER_PASSWORD="p", ISTOTA_WEB_CALLBACK_URL="http://localhost:18080/istota/callback",
        )
        args = compose_support.compose_args(
            COMPOSE_FILE, project="cfg-check", env_file=env_file,
            overlays=[TESTBED_OVERLAY, NEXTCLOUD_OVERLAY],
        )

        result = self._config(args, env=_MINIMAL_ENV)

        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
        assert {"nextcloud", "postgres", "redis"} <= set(result.stdout.split())

    def test_the_env_file_alone_satisfies_interpolation(self, tmp_path):
        """The bug this tier actually shipped once, pinned.

        Compose interpolates the file on *every* subcommand, not just `up`. The
        first harness exported `ISTOTA_TEST_CONFIG_DIR` into the environment of
        `up` only, so `ps`, `exec`, `logs` and `down` all failed before touching
        a container: `wait_ready` read "no container yet" until it timed out,
        and `down` — which deliberately swallows failures — left the stack and
        its named volume behind. Two leaked stacks before it was noticed.

        Running `config` with a *minimal* environment is what makes this
        non-vacuous. With the ambient environment inherited it would pass
        whether or not the variable rides in the argument list, which is the
        exact distinction that broke.
        """
        _require_compose_cli()
        from_args = compose_support.compose_args(
            COMPOSE_FILE, project="p", env_file=_lean_env_file(tmp_path),
            overlays=[TESTBED_OVERLAY],
        )
        without = compose_support.compose_args(
            COMPOSE_FILE, project="p", overlays=[TESTBED_OVERLAY],
        )

        assert self._config(from_args, env=_MINIMAL_ENV).returncode == 0
        # And the control: no env file, no ambient variable, so it must fail.
        # Without this half the assertion above proves nothing about where the
        # value came from.
        assert self._config(without, env=_MINIMAL_ENV).returncode != 0

    def test_the_config_dir_and_the_image_are_required_rather_than_defaulted(self):
        # `:?` not `:-`. A default config directory would silently mount some
        # other directory and the daemon would boot with no config, which
        # surfaces as a health-check timeout; an empty image renders a service
        # with no image at all.
        body = TESTBED_OVERLAY.read_text()

        assert "${ISTOTA_TEST_CONFIG_DIR:?" in body, body[:400]
        assert "${ISTOTA_TEST_IMAGE:?" in body, body[:400]


class TestTheImage:
    """Every service built from the istota Dockerfile runs the session's tag.

    A negative control runs a prebuilt image through the same tag variable, and
    the pool passes no `--build` for it, so compose runs the tag as it is
    rather than rebuilding the checkout over it, which would test the correct
    image and pass.
    """

    def _merged(self, tmp_path: Path, image: str) -> dict:
        _require_compose_cli()
        args = compose_support.compose_args(
            COMPOSE_FILE, project="p", env_file=_lean_env_file(tmp_path, ISTOTA_TEST_IMAGE=image),
            overlays=[TESTBED_OVERLAY], compose_profiles=("location",),
        )
        result = subprocess.run(
            args + ["config", "--format", "json"], capture_output=True, text=True,
            timeout=60, env=_MINIMAL_ENV,
        )
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
        return json.loads(result.stdout)

    def test_the_daemon_and_web_run_the_named_tag(self, tmp_path):
        merged = self._merged(tmp_path, "istota-test/no-forge:pinned")

        for name in ("daemon", "web"):
            assert merged["services"][name]["image"] == "istota-test/no-forge:pinned", name

    def test_a_profile_with_its_own_image_is_never_built(self, tmp_path, monkeypatch):
        pool = compose_support.StackPool(
            workdir=tmp_path,
            shape=compose_support.Shape(compose_file=COMPOSE_FILE, image="istota-test/lean:unit"),
        )
        calls: list[dict] = []

        def fake_up(args, *, platform="", env=None, build=True, skip=()):
            calls.append({"build": build, "args": args, "skip": skip})
            raise compose_support.StackError("stop here")

        monkeypatch.setattr(compose_support, "up", fake_up)
        monkeypatch.setattr(compose_support, "down", lambda *a, **k: None)
        monkeypatch.setattr(compose_support, "taken_subnets", lambda: [])
        control = dataclasses.replace(profiles.BASE, image="istota-test/no-forge:pinned")

        with pytest.raises(compose_support.StackError):
            pool.get(control)
        with pytest.raises(compose_support.StackError):
            pool.get(profiles.BASE)

        assert [call["build"] for call in calls] == [False, True]
        # A lean profile that reads no web app starts neither web nor nginx.
        assert calls[1]["skip"] == ("web", "nginx")


class TestThePluginsProfile:
    """A profile with a plugins tree boots with the shipped plugins overlay, as
    `istota-stack` does on a VM with `plugins/installed`; every other one without."""

    PLUGINS_OVERLAY = COMPOSE_FILE.with_name("docker-compose.plugins.yml")

    def _booted(self, tmp_path, monkeypatch, profile) -> tuple[list[str], str]:
        pool = compose_support.StackPool(
            workdir=tmp_path,
            shape=compose_support.Shape(compose_file=COMPOSE_FILE, image="istota-test/lean:unit"),
        )
        seen: list[tuple[list[str], str]] = []

        def fake_up(args, *, platform="", env=None, build=True, skip=()):
            env_file = args[args.index("--env-file") + 1]
            seen.append((args, Path(env_file).read_text()))
            raise compose_support.StackError("stop here")

        monkeypatch.setattr(compose_support, "up", fake_up)
        monkeypatch.setattr(compose_support, "down", lambda *a, **k: None)
        monkeypatch.setattr(compose_support, "taken_subnets", lambda: [])
        with pytest.raises(compose_support.StackError):
            pool.get(profile)
        return seen[0]

    def test_a_tree_adds_the_overlay_and_its_variable(self, tmp_path, monkeypatch):
        tree = tmp_path / "plugins"
        profile = dataclasses.replace(profiles.PLUGINS, plugins_dir=str(tree))
        args, env_file = self._booted(tmp_path, monkeypatch, profile)

        files = [args[i + 1] for i, arg in enumerate(args) if arg == "-f"]
        assert files[:2] == [str(COMPOSE_FILE), str(self.PLUGINS_OVERLAY)]
        assert f"ISTOTA_PLUGINS_DIR={tree}" in env_file.splitlines()

    def test_no_tree_adds_neither(self, tmp_path, monkeypatch):
        args, env_file = self._booted(tmp_path, monkeypatch, profiles.PLUGINS)

        assert str(self.PLUGINS_OVERLAY) not in args
        assert "ISTOTA_PLUGINS_DIR" not in env_file

    def test_the_merged_daemon_binds_the_tree_read_only(self, tmp_path):
        _require_compose_cli()
        tree = tmp_path / "plugins"
        tree.mkdir()
        args = compose_support.compose_args(
            COMPOSE_FILE, project="p",
            env_file=_lean_env_file(tmp_path, ISTOTA_PLUGINS_DIR=str(tree)),
            overlays=[self.PLUGINS_OVERLAY, TESTBED_OVERLAY],
        )
        result = subprocess.run(
            args + ["config", "--format", "json"], capture_output=True, text=True,
            timeout=60, env=_MINIMAL_ENV,
        )
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
        volumes = json.loads(result.stdout)["services"]["daemon"]["volumes"]
        binds = [v for v in volumes if v.get("target") == "/app/plugins"]
        assert len(binds) == 1, volumes
        assert binds[0]["source"] == str(tree) and binds[0]["read_only"] is True, binds


class TestNoUnconfinedGrantInAnyComposeFile:
    """The sandbox grant is the shipped profile pair, never `unconfined`.

    The shipped file carries the run contract, and no test overlay may touch it
    (`tests/test_container_security_profiles.py`). What this keeps out is the
    wider grant the old lean file carried (`seccomp:unconfined`) and its
    AppArmor equivalent, which Stage 1 measured lets a uid-0 exec write VM
    sysctls. A copy across while debugging would otherwise pass every witness:
    unconfined is strictly more permissive than the profiles.
    """

    @pytest.mark.parametrize(
        "compose",
        ["docker/docker-compose.yml", "testbed/compose/testbed.yml", "testbed/compose/nextcloud.yml",
         "testbed/compose/forgejo.yml"],
    )
    @pytest.mark.parametrize(
        "grant",
        ["seccomp:unconfined", "seccomp=unconfined", "apparmor:unconfined",
         "apparmor=unconfined", "privileged:"],
    )
    def test_no_unconfined_grant(self, compose, grant):
        lines = (REPO / compose).read_text().splitlines()
        offenders = [
            f"{number}: {line.strip()}"
            for number, line in enumerate(lines, 1)
            if grant in line and not line.strip().startswith("#")
        ]

        assert not offenders, f"{compose} grants {grant!r}: {offenders}"


class TestTheStackStartsTheWayTheDeploymentDoes:
    def test_the_entrypoint_is_not_bypassed(self):
        """The lean shape used to run `init` and the scheduler itself. It runs
        the shipped entrypoint now, which is what makes a smoke boot a witness
        for it: no overlay gives the daemon service an entrypoint or a command."""
        overlay = yaml.load(TESTBED_OVERLAY.read_text(), Loader=_ComposeLoader)
        assert not {"entrypoint", "command"} & set(overlay["services"]["daemon"])

    def test_the_health_check_asks_for_the_schema_not_the_file(self):
        """A file check is satisfied before `init` has run.

        Anything that opens the DB creates the file, so `test -f` reports
        healthy on a daemon that cannot dispatch. The health check has to name
        a table, on the shipped file and on the overlay that polls it faster.
        """
        for path in (COMPOSE_FILE, TESTBED_OVERLAY):
            body = path.read_text()
            assert "test -f /data/db/istota.db" not in body, path
            assert "sqlite_master" in body and "'tasks'" in body, path


class _ComposeLoader(yaml.SafeLoader):
    """Reads compose's merge tags (`!reset`, `!override`) as their plain value."""


for _tag in ("!reset", "!override"):
    _ComposeLoader.add_constructor(
        _tag,
        lambda loader, node: (
            loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
            else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode)
            else loader.construct_scalar(node)
        ),
    )


class TestComposeArgs:
    def test_the_project_name_is_always_present(self):
        args = compose_support.compose_args(COMPOSE_FILE, project="p")

        assert "--project-name" in args and "p" in args
        assert str(COMPOSE_FILE) in args

    def test_overlays_follow_the_base_file_in_order(self):
        """Compose merges `-f` files left to right, so the order is the meaning.

        An overlay placed *before* the base would be overridden by it rather
        than overriding it — the same file list, the opposite result, and no
        error either way.
        """
        args = compose_support.compose_args(
            COMPOSE_FILE,
            project="p",
            overlays=[Path("/tmp/first.yml"), Path("/tmp/second.yml")],
        )
        files = [args[i + 1] for i, token in enumerate(args) if token == "-f"]

        assert files == [str(COMPOSE_FILE), "/tmp/first.yml", "/tmp/second.yml"]

    def test_no_overlays_leaves_the_argument_list_as_it_was(self):
        """The default path, so the parameter cannot change existing callers."""
        assert compose_support.compose_args(
            COMPOSE_FILE, project="p"
        ) == compose_support.compose_args(COMPOSE_FILE, project="p", overlays=[])

    def test_the_env_file_is_omitted_when_absent(self):
        # Passing `--env-file` with an empty value makes compose fail with a
        # confusing "no such file" rather than falling back to no env file.
        assert "--env-file" not in compose_support.compose_args(
            COMPOSE_FILE, project="p"
        )
        assert "--env-file" in compose_support.compose_args(
            COMPOSE_FILE, project="p", env_file=Path("/tmp/x.env")
        )


class TestServiceStateParsing:
    """`compose ps --format json` changed shape between compose versions."""

    def _with_ps_output(self, monkeypatch, stdout: str, returncode: int = 0):
        # Patched on the module under test, not on the stdlib `subprocess`
        # module object — the latter replaces `subprocess.run` process-wide for
        # the duration, which is shared mutable state in an `-n auto` suite.
        def fake_run(args, **kwargs):
            if returncode != 0:
                raise compose_support.ComposeError("ps failed")
            return stdout

        monkeypatch.setattr(compose_support, "_run", fake_run)

    def test_a_json_array_is_understood(self, monkeypatch):
        self._with_ps_output(
            monkeypatch,
            json.dumps([{"Service": "daemon", "State": "running", "Health": "healthy"}]),
        )

        assert compose_support._service_state([], "daemon") == ("running", "healthy")

    def test_one_object_per_line_is_understood(self, monkeypatch):
        """Genuine NDJSON — two objects, one per line.

        The first version of this test fed a *single* JSON object, which
        `json.loads` parses successfully, so it returned through the array
        branch and the newline-delimited fallback it is named for never ran.
        Two objects separated by a newline are not valid JSON as a whole, which
        is what forces the fallback.
        """
        self._with_ps_output(
            monkeypatch,
            json.dumps({"Service": "other", "State": "exited", "Health": ""})
            + "\n"
            + json.dumps({"Service": "daemon", "State": "running", "Health": ""}),
        )

        # And the requested service is selected, not merely the first row.
        assert compose_support._service_state([], "daemon") == ("running", "")

    def test_a_starting_healthcheck_with_an_empty_health_field_is_still_starting(self, monkeypatch):
        """Compose 5.5 leaves `Health` empty on the first poll of a container
        whose healthcheck has not run yet, and says `(health: starting)` only in
        `Status`. Read as "no healthcheck", `wait_ready` returned on a container
        that exited a second later: a root phase refusing to start looked like
        a stack that came up (measured with the run-contract controls)."""
        self._with_ps_output(
            monkeypatch,
            json.dumps([{
                "Service": "daemon", "State": "running", "Health": "",
                "Status": "Up Less than a second (health: starting)",
            }]),
        )

        assert compose_support._service_state([], "daemon") == ("running", "starting")

    def test_an_exited_container_is_reported_as_exited(self, monkeypatch):
        # `wait_ready`'s fast-fail keys on this exact string. It only ever
        # arrives because `ps` is invoked with `--all`; without that flag
        # compose omits stopped containers entirely.
        self._with_ps_output(
            monkeypatch,
            json.dumps([{"Service": "daemon", "State": "exited", "Health": ""}]),
        )

        assert compose_support._service_state([], "daemon") == ("exited", "")

    def test_ps_is_invoked_with_all_so_stopped_containers_are_visible(self, monkeypatch):
        """The flag whose absence made the dead-container path unreachable.

        Without `--all`, a service that crashed at boot reads as absent rather
        than as `exited`, so `wait_ready` cannot fast-fail and instead spends
        its whole 120s timeout before reporting `state='' health=''` — the least
        informative possible description of "it exited immediately".
        """
        seen = {}

        def fake_run(args, **kwargs):
            seen["args"] = args
            return "[]"

        monkeypatch.setattr(compose_support, "_run", fake_run)
        compose_support._service_state(["docker", "compose"], "daemon")

        assert "--all" in seen["args"], seen["args"]

    def test_a_failing_ps_reads_as_empty_rather_than_raising(self, monkeypatch):
        # The branch that turned the env-file bug into a silent timeout: a
        # compose command that fails during interpolation is indistinguishable
        # here from "no container yet". Deliberate — the polling loop must not
        # die on one bad `ps` — but it must not raise either.
        self._with_ps_output(monkeypatch, "", returncode=1)

        assert compose_support._service_state([], "daemon") == ("", "")

    def test_unparseable_output_reads_as_empty_rather_than_raising(self, monkeypatch):
        # A deprecation notice on stdout is neither JSON nor JSON-lines. A
        # decode error escaping into `wait_ready`'s polling loop would replace
        # the timeout-with-logs this module works to produce.
        self._with_ps_output(monkeypatch, "WARNING: something on stdout")

        assert compose_support._service_state([], "daemon") == ("", "")

    def test_no_container_reads_as_empty_not_as_a_crash(self, monkeypatch):
        self._with_ps_output(monkeypatch, "")

        assert compose_support._service_state([], "daemon") == ("", "")


class TestTheChildEnvironmentIsExtendedNotReplaced:
    def test_a_platform_override_keeps_path(self):
        """The bug that made `up(platform=…)` unable to find docker at all.

        `subprocess.run(env={...})` substitutes rather than extends, so building
        the child environment from the override alone leaves no `PATH` — and the
        failure is `FileNotFoundError: docker`, which reads as "Docker is not
        installed" rather than as a harness bug. `HOME` matters too: it is where
        the Docker CLI finds its context and therefore the daemon socket.
        """
        child = compose_support._child_env({"DOCKER_DEFAULT_PLATFORM": "linux/amd64"})

        assert child["DOCKER_DEFAULT_PLATFORM"] == "linux/amd64"
        assert child.get("PATH"), "the override replaced the environment"
        assert child.get("PATH") == os.environ.get("PATH")

    def test_no_override_still_yields_the_real_environment(self):
        assert compose_support._child_env(None).get("PATH") == os.environ.get("PATH")

    def test_up_passes_the_platform_without_dropping_the_environment(self, monkeypatch):
        captured = {}

        def fake_run(args, *, timeout, env=None):
            captured["env"] = compose_support._child_env(env)
            return ""

        monkeypatch.setattr(compose_support, "_run", fake_run)
        compose_support.up(["docker", "compose"], platform="linux/amd64")

        assert captured["env"]["DOCKER_DEFAULT_PLATFORM"] == "linux/amd64"
        assert captured["env"].get("PATH"), "up() would not find docker"


class TestComposeErrorNamesTheSubcommand:
    def test_the_header_says_which_call_failed(self):
        # `args[:4]` is always `docker compose -f <file>`, so every error read
        # identically and none of them said what had actually been run.
        described = compose_support._describe(
            ["docker", "compose", "-f", "/x.yml", "--project-name", "p", "ps", "--all"]
        )

        assert described == "docker compose ps --all", described


class TestWaitReady:
    def test_healthy_is_ready(self, monkeypatch):
        # The only path the lean stack actually takes — its service declares a
        # healthcheck, so the `running`-with-no-health arm never applies to it.
        # Left untested, a change to the literal (or compose renaming the field)
        # would surface only as a 120s timeout in the Docker tier.
        monkeypatch.setattr(
            compose_support,
            "_service_state",
            lambda args, service, env=None: ("running", "healthy"),
        )

        compose_support.wait_ready([], "daemon", timeout=5)

    def test_running_without_a_health_check_is_ready(self, monkeypatch):
        """The case that would otherwise hang for the full timeout.

        A service declaring no `healthcheck` never reports a health status, so
        waiting for "healthy" waits forever on a stack that came up correctly.
        """
        monkeypatch.setattr(
            compose_support, "_service_state", lambda args, service, env=None: ("running", "")
        )

        compose_support.wait_ready([], "daemon", timeout=5)

    def test_running_but_unhealthy_is_not_ready(self, monkeypatch):
        # The inverse, and the reason the two cases cannot be collapsed into
        # "state == running": a container with a health check that is still
        # starting is `running` and not yet usable.
        monkeypatch.setattr(
            compose_support, "_service_state", lambda args, service, env=None: ("running", "starting")
        )
        monkeypatch.setattr(compose_support, "logs", lambda *a, **k: "(logs)")
        monkeypatch.setattr(compose_support, "POLL_INTERVAL", 0.01)

        with pytest.raises(TimeoutError):
            compose_support.wait_ready([], "daemon", timeout=0.05)

    def test_the_timeout_message_carries_the_service_logs(self, monkeypatch):
        """A bare timeout says nothing about why the service did not start.

        By the time the caller could look, teardown has removed the container,
        so the logs have to be captured into the exception at the moment it is
        raised.
        """
        monkeypatch.setattr(
            compose_support, "_service_state", lambda args, service, env=None: ("exited", "")
        )
        monkeypatch.setattr(
            compose_support, "logs", lambda *a, **k: "Traceback: config is malformed"
        )

        with pytest.raises(TimeoutError, match="config is malformed"):
            compose_support.wait_ready([], "daemon", timeout=5)

    def test_an_exited_service_fails_fast_rather_than_waiting_out_the_timeout(
        self, monkeypatch
    ):
        import time

        monkeypatch.setattr(
            compose_support, "_service_state", lambda args, service, env=None: ("exited", "")
        )
        monkeypatch.setattr(compose_support, "logs", lambda *a, **k: "")

        started = time.monotonic()
        with pytest.raises(TimeoutError):
            compose_support.wait_ready([], "daemon", timeout=30)

        assert time.monotonic() - started < 5, "waited out the timeout on a dead service"


@pytest.fixture(scope="module")
def _framework_db_template(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("framework_db") / "istota.db"
    connection = sqlite3.connect(path)
    connection.executescript((REPO / "schema.sql").read_text())
    connection.executemany(
        "INSERT INTO tasks (source_type, user_id, prompt, status, conversation_token) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            ("cli", "alice", "first", "completed", None),
            ("cli", "bob", "second", "pending", None),
            ("talk", "alice", "third", "failed", "a-room-token"),
        ],
    )
    connection.commit()
    connection.close()
    return path


@pytest.fixture
def framework_db(_framework_db_template, tmp_path) -> Path:
    """A real SQLite file with the real schema, for the local probe path."""
    path = tmp_path / "istota.db"
    shutil.copyfile(_framework_db_template, path)
    return path


class TestProbe:
    def test_it_refuses_to_be_built_with_neither_access_mode(self):
        # Silently defaulting to one of them would produce a probe that queries
        # the wrong database and reports "no rows" rather than a setup error.
        with pytest.raises(ValueError):
            Probe()

    def test_filters_are_applied_and_not_ignored(self, framework_db):
        probe = Probe(local=framework_db)

        assert len(probe.tasks()) == 3
        assert [t["prompt"] for t in probe.tasks(user_id="alice")] == ["first", "third"]
        assert [t["prompt"] for t in probe.tasks(status="pending")] == ["second"]
        assert [t["prompt"] for t in probe.tasks(source_type="talk")] == ["third"]

    def test_a_task_id_narrows_to_exactly_one_row(self, framework_db):
        """The filter the smoke tier actually needs.

        `user_id` alone is not selective enough against a running daemon: the
        scheduler queues its own work for the same user at startup — a feeds
        poll, a sleep cycle — so a wait filtered on the user returns whichever
        task finished first. The smoke tests came back asserting against a
        `source_type='scheduled'` row before this existed.
        """
        probe = Probe(local=framework_db)

        assert [t["prompt"] for t in probe.tasks(task_id=2)] == ["second"]

    def test_a_conversation_token_narrows_to_a_task_nobody_submitted(
        self, framework_db
    ):
        """What a Talk scenario has instead of a task id.

        The daemon makes the task, not the test, so `submit()` returns no
        handle to filter on — and `source_type='talk'` alone matches every
        earlier scenario's task in a session-scoped stack. A room the test
        created is a room nothing else has ever posted in, which makes its
        token as selective as an id.
        """
        probe = Probe(local=framework_db)

        assert [
            t["prompt"] for t in probe.tasks(conversation_token="a-room-token")
        ] == ["third"]
        assert probe.tasks(conversation_token="a-room-nobody-made") == []

    def test_wait_for_task_honours_a_task_id(self, framework_db, monkeypatch):
        # Task 1 is completed and task 2 is pending. Without the id filter the
        # wait would return task 1 immediately; with it, task 2 must time out.
        monkeypatch.setattr("testbed.probe.POLL_INTERVAL", 0.01)
        probe = Probe(local=framework_db)

        assert probe.wait_for_task(status="completed", task_id=1, timeout=5)["id"] == 1
        with pytest.raises(TimeoutError):
            probe.wait_for_task(status="completed", task_id=2, timeout=0.05)

    def test_filters_combine_rather_than_replace_each_other(self, framework_db):
        probe = Probe(local=framework_db)

        assert [
            t["prompt"] for t in probe.tasks(user_id="alice", source_type="cli")
        ] == ["first"]

    def test_the_filter_value_is_a_parameter_not_interpolated(self, framework_db):
        # A quote in a filter value would end the string and change the query.
        # Nothing here is attacker-controlled, but a probe that broke on a
        # value like that would break confusingly and far from the cause.
        probe = Probe(local=framework_db)

        assert probe.tasks(user_id="o'brien") == []

    def test_wait_for_task_returns_a_task_that_already_reached_the_status(
        self, framework_db
    ):
        probe = Probe(local=framework_db)

        task = probe.wait_for_task(status="completed", user_id="alice", timeout=5)

        assert task["prompt"] == "first"

    def test_wait_for_task_returns_a_failure_instead_of_waiting_it_out(
        self, framework_db
    ):
        """Waiting for `completed` on a task that already failed.

        Spending the whole timeout and then reporting "nothing reached
        completed" throws away the one thing worth knowing — that it failed, and
        with what error. The terminal row comes back and the caller's own
        assertion on `status` is what fails.
        """
        probe = Probe(local=framework_db)

        task = probe.wait_for_task(status="completed", user_id="alice", source_type="talk")

        assert task["status"] == "failed"

    def test_a_suspended_task_counts_as_terminal(self, framework_db):
        """`pending_confirmation` parks a task waiting for a human.

        It will not move on its own, so treating it as non-terminal makes the
        wait burn its whole timeout and then report "nothing reached completed"
        — the exact failure mode the terminal set exists to prevent. The status
        list is in AGENTS.md under "Task Status".
        """
        connection = sqlite3.connect(framework_db)
        connection.execute(
            "INSERT INTO tasks (source_type, user_id, prompt, status) VALUES (?,?,?,?)",
            ("cli", "carol", "awaiting a human", "pending_confirmation"),
        )
        connection.commit()
        connection.close()

        task = Probe(local=framework_db).wait_for_task(
            status="completed", user_id="carol", timeout=5
        )

        assert task["status"] == "pending_confirmation"

    def test_wait_for_task_times_out_when_nothing_is_terminal(self, framework_db, monkeypatch):
        monkeypatch.setattr("testbed.probe.POLL_INTERVAL", 0.01)
        probe = Probe(local=framework_db)

        with pytest.raises(TimeoutError, match="pending"):
            probe.wait_for_task(status="completed", user_id="bob", timeout=0.05)

    def test_task_logs_are_scoped_to_one_task(self, framework_db):
        connection = sqlite3.connect(framework_db)
        connection.executemany(
            "INSERT INTO task_logs (task_id, level, message) VALUES (?, ?, ?)",
            [(1, "info", "for one"), (2, "info", "for two")],
        )
        connection.commit()
        connection.close()

        assert [row["message"] for row in Probe(local=framework_db).task_logs(1)] == [
            "for one"
        ]

    def test_the_local_reader_opens_the_database_read_only(self, framework_db):
        """The daemon is writing this file while the probe reads it.

        A probe that took a write lock could stall the thing it is observing,
        and the resulting failure would appear somewhere else entirely.
        """
        probe = Probe(local=framework_db)

        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            probe.query("DELETE FROM tasks")


class TestTheWatermark:
    """The primitive a negative assertion needs once a stack outlives a test.

    Under a session-scoped pool `sent_emails`, `processed_emails`, `messages`
    and `task_events` are never reset, so "nothing was sent" against an empty
    table is reading the previous test's rows the moment one scenario sends
    anything.
    """

    def test_it_reports_the_highest_id_per_table(self, framework_db):
        mark = Probe(local=framework_db).watermark()

        assert set(mark) == set(WATERMARK_TABLES)
        assert mark["tasks"] == 3

    def test_an_empty_table_reads_zero_rather_than_none(self, framework_db):
        """So `id > mark[...]` is always a valid comparison and no caller has
        to write the null case."""
        assert Probe(local=framework_db).watermark()["sent_emails"] == 0

    def test_rows_above_sees_only_what_came_after_the_mark(self, framework_db):
        probe = Probe(local=framework_db)
        mark = probe.watermark()
        _insert_task(framework_db, "cli", "dave", "after the mark")

        assert [row["prompt"] for row in probe.rows_above(
            "tasks", mark, user_id="dave"
        )] == ["after the mark"]
        # And the rows that were already there stay invisible, which is the
        # half a bare `SELECT * WHERE user_id = ?` would get wrong.
        assert probe.rows_above("tasks", mark, user_id="alice") == []

    def test_the_column_filter_is_required(self, framework_db):
        """A watermark alone still matches rows one of the daemon's eleven
        pollers made during the test, so an assertion written that way fails
        for reasons unrelated to what it is about — and gets called flake."""
        probe = Probe(local=framework_db)

        with pytest.raises(ValueError, match="column filter"):
            probe.rows_above("tasks", probe.watermark())

    def test_a_table_outside_the_list_is_refused(self, framework_db):
        probe = Probe(local=framework_db)

        with pytest.raises(ValueError, match="not watermarked"):
            probe.rows_above("secrets", {}, user_id="alice")

    def test_a_column_that_is_not_an_identifier_is_refused(self, framework_db):
        probe = Probe(local=framework_db)

        with pytest.raises(ValueError, match="column name"):
            probe.rows_above("tasks", {}, **{"1 = 1 --": "x"})

    def test_every_watermarked_table_exists_in_the_shipped_schema(self):
        """`watermark()` is one query over all of them, so a table that is not
        in `schema.sql` fails the whole reset with `no such table` — inside a
        fixture, on every test in the profile."""
        schema = (REPO / "schema.sql").read_text()
        for table in WATERMARK_TABLES:
            assert f"CREATE TABLE IF NOT EXISTS {table} (" in schema, table


def _insert_task(path: Path, source_type: str, user_id: str, prompt: str) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "INSERT INTO tasks (source_type, user_id, prompt, status) VALUES (?, ?, ?, ?)",
        (source_type, user_id, prompt, "completed"),
    )
    connection.commit()
    connection.close()


class TestStackPool:
    """Caching, `fresh`, and teardown — without booting anything.

    `_boot` is the one thing that needs Docker, so it is the one thing replaced.
    Everything above it is bookkeeping whose failure mode is a second stack
    quietly started (twelve seconds and a named volume per test, which is the
    cost the pool exists to remove) or a stack never torn down.
    """

    def _pool(self, tmp_path, monkeypatch) -> tuple:
        pool = compose_support.StackPool(
            workdir=tmp_path,
            shape=compose_support.Shape(compose_file=COMPOSE_FILE, image="istota-test/lean:unit"),
        )
        booted: list = []
        torn_down: list = []

        def fake_boot(profile):
            stack = compose_support.Stack(
                profile=profile,
                args=["docker", "compose", "--project-name", f"p{len(booted)}"],
                services={},
            )
            booted.append(stack)
            return stack

        monkeypatch.setattr(pool, "_boot", fake_boot)
        monkeypatch.setattr(pool, "_teardown", torn_down.append)
        return pool, booted, torn_down

    def test_a_second_request_for_a_profile_reuses_the_running_stack(
        self, tmp_path, monkeypatch
    ):
        pool, booted, _ = self._pool(tmp_path, monkeypatch)

        first = pool.get(profiles.BASE)
        second = pool.get(profiles.BASE)

        assert first is second
        assert len(booted) == 1

    def test_two_profiles_get_two_stacks(self, tmp_path, monkeypatch):
        pool, booted, _ = self._pool(tmp_path, monkeypatch)

        pool.get(profiles.BASE)
        pool.get(profiles.FORGE)

        assert len(booted) == 2

    def test_fresh_neither_adopts_a_running_stack_nor_leaves_one_behind(
        self, tmp_path, monkeypatch
    ):
        """The escape for a test asserting on start-up behaviour.

        Both directions matter. Adopting would hand it a daemon that has been
        up for minutes, which is the one thing it must not have; leaving it
        behind would hand the *next* test a stack that had a private test run
        against it.
        """
        pool, booted, _ = self._pool(tmp_path, monkeypatch)

        shared = pool.get(profiles.BASE)
        private = pool.get(profiles.BASE, fresh=True)
        assert private is not shared

        assert pool.get(profiles.BASE) is shared
        assert len(booted) == 2

    def test_release_tears_down_a_private_stack_and_ignores_a_shared_one(
        self, tmp_path, monkeypatch
    ):
        pool, _, torn_down = self._pool(tmp_path, monkeypatch)

        shared = pool.get(profiles.BASE)
        private = pool.get(profiles.BASE, fresh=True)

        pool.release(shared)
        assert torn_down == []
        pool.release(private)
        assert torn_down == [private]

    def test_close_all_tears_down_everything_it_started(self, tmp_path, monkeypatch):
        pool, _, torn_down = self._pool(tmp_path, monkeypatch)

        shared = pool.get(profiles.BASE)
        other = pool.get(profiles.FORGE)
        private = pool.get(profiles.BASE, fresh=True)

        pool.close_all()

        assert set(map(id, torn_down)) == {id(shared), id(other), id(private)}
        # And it is idempotent, because a session fixture's finalizer runs even
        # when the body already tore down.
        pool.close_all()
        assert len(torn_down) == 3

    def test_one_teardown_raising_does_not_strand_the_rest(
        self, tmp_path, monkeypatch
    ):
        """A stack left running holds a named volume that only the next
        session's sweep reclaims — and the sweep is a backstop, not a plan."""
        pool, _, _ = self._pool(tmp_path, monkeypatch)
        pool.get(profiles.BASE)
        pool.get(profiles.FORGE)
        seen: list = []

        def explode(stack):
            seen.append(stack)
            raise RuntimeError("teardown failed")

        monkeypatch.setattr(pool, "_teardown", explode)
        pool.close_all()

        assert len(seen) == 2

    def test_an_unknown_shape_names_the_shapes_that_exist(self, tmp_path):
        pool = compose_support.StackPool(
            workdir=tmp_path,
            shape=compose_support.Shape(compose_file=COMPOSE_FILE, image="istota-test/lean:unit"),
        )
        nonsense = dataclasses.replace(profiles.BASE, name="odd", shape="medium")

        with pytest.raises(compose_support.StackError, match="'full', 'lean'"):
            pool.get(nonsense)


class TestTheLeanConfig:
    """The lean shape boots from a `config.toml` the testbed writes.

    The config is an input on every shape now, so there is no generator to run
    on the host: the base is what `istota setup` writes for the stack's one user
    (`tests/test_testbed_config.py` holds that equality), and each service and
    the profile add their fragment.
    """

    def test_two_services_claiming_one_key_is_refused(self):
        """Silent last-wins would boot a stack from a config naming the wrong
        service's port, with dict order deciding which."""
        first = _FakeService("first", {"brain": {"native": {"base_url": "http://a"}}})
        second = _FakeService("second", {"brain": {"native": {"base_url": "http://b"}}})

        with pytest.raises(compose_support.StackError, match="base_url"):
            compose_support.lean_config(profiles.BASE, {"first": first, "second": second})

    def test_the_lean_config_claims_no_nextcloud(self):
        """An empty `url` is what makes the lean daemon local-backed, which is a
        shipped install shape. `http://nextcloud` would claim Nextcloud-backed
        storage at a hostname the lean compose file resolves to nothing: a third
        configuration nobody ships."""
        document = compose_support.lean_config(profiles.BASE, {})

        assert document.get("nextcloud", {}).get("url", "") == ""
        assert document["talk"]["enabled"] is False

    def test_every_lean_profile_writes_a_config_the_loader_accepts(
        self, tmp_path, monkeypatch,
    ):
        """Loaded, because the loader is the reader that decides: an unknown key
        is a warning, and a bad value fails the boot rather than this test."""
        from istota.config import load_config

        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
        for profile in profiles.ALL:
            if profile.shape != "lean":
                continue
            directory = tmp_path / profile.name
            # The `verify` profiles need the mail service's `authserv_id`.
            services = {}
            if "mail" in profile.services:
                services["mail"] = _FakeService(
                    "mail", {"email": {"enabled": True, "authserv_id": "mail"}},
                )
            path = compose_support.write_config(
                directory, compose_support.lean_config(profile, services),
            )
            config = load_config(path)
            assert config.users["testuser"], profile.name
            assert (directory / "admins").read_text().split() == ["testuser"]

    def test_the_claude_code_profile_points_the_cli_at_the_scripted_endpoint(self):
        """With the daemon's own default the CLI would call the real API."""
        service = _FakeService("model", {"brain": {"kind": "native"}})
        service.anthropic_container_url = "http://host.docker.internal:4321"

        document = compose_support.lean_config(profiles.CLAUDE_CODE, {"model": service})
        native = compose_support.lean_config(profiles.BASE, {"model": service})

        assert document["brain"]["kind"] == "claude_code"
        assert document["providers"]["anthropic"]["base_url"] == "http://host.docker.internal:4321"
        assert "anthropic" not in native.get("providers", {})

    def test_each_write_mints_its_own_session_key(self):
        one = compose_support.lean_config(profiles.BASE, {})
        two = compose_support.lean_config(profiles.BASE, {})

        assert one["web"]["session_secret_key"] != two["web"]["session_secret_key"]
        assert len(one["web"]["session_secret_key"]) >= 32


class TestTheTomlWriter:
    """The testbed's own TOML writer: the standard library reads TOML but does
    not write it, and this package takes no dependency beyond `cryptography`."""

    def test_a_nested_document_round_trips(self):
        import tomllib

        document = {
            "a": 1,
            "f": 1.5,
            "flag": True,
            "s": 'quote " backslash \\ newline \n escape \x1b tab \t end',
            "list": ["x", "y"],
            "t": {"inner": {"deep": "v"}, "k": False},
            "users": {"with space": {"name": "n"}},
            "empty": {},
        }

        assert tomllib.loads(compose_support.toml_dumps(document)) == document

    def test_an_unsupported_value_is_refused_rather_than_stringified(self):
        from istota.lib.toml_write import TomlWriteError

        with pytest.raises(TomlWriteError, match="cannot write"):
            compose_support.toml_dumps({"x": object()})


class _FakeService:
    def __init__(self, name: str, env: dict) -> None:
        self.name = name
        self._env = env
        #: Attached by a test that cares when `reset` was called relative to
        #: the rest of the sequence; left alone otherwise.
        self.order: list | None = None

    def config(self) -> dict:
        return dict(self._env)

    def reset(self) -> None:
        if self.order is not None:
            self.order.append(f"{self.name}.reset")

    def close(self) -> None:
        pass


class TestContainerSideState:
    """The half of a reset that lives on the far side of the process boundary.

    A host-side stub clears its own recorded calls and rebuilds its own
    repositories; it cannot reach the *checkout* the daemon made. `/data/repos`
    is the worked example, and it is why the ported forge suite failed the first
    time it ran against a shared stack: the second scenario's
    `git clone <url> project` hit a directory that already existed, never
    reached the listener, and reported itself as a forge that was never called.
    """

    def _stack(self, services: dict) -> compose_support.Stack:
        return compose_support.Stack(
            profile=profiles.BASE,
            args=["docker", "compose", "--project-name", "p"],
            services=services,
        )

    def test_the_forge_declares_the_directory_it_configured(self):
        """Declared on the service, so it cannot drift from the `config()` key
        that pointed the daemon there."""
        forge = gitlab.GitLabService(Path("/tmp/unused"))

        assert forge.container_state_paths == (forge.config()["developer"]["repos_dir"],)

    def test_a_service_with_nothing_to_clear_costs_no_exec(self, monkeypatch):
        """Every test pays for this, so the no-op path must not shell out."""
        stack = self._stack({"model": _FakeService("model", {})})
        called: list = []
        monkeypatch.setattr(
            compose_support.Stack, "exec", lambda self, *a, **k: called.append(a)
        )

        stack.clear_container_state()

        assert called == []

    def test_the_declared_paths_reach_the_container_command(self, monkeypatch):
        service = _FakeService("gitlab", {})
        service.container_state_paths = ("/data/repos",)
        stack = self._stack({"gitlab": service})
        seen: list = []

        def fake_exec(self, argv, **kwargs):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(compose_support.Stack, "exec", fake_exec)
        stack.clear_container_state()

        assert seen and seen[0][-1] == "/data/repos"
        assert seen[0][0] == "sh"

    @pytest.mark.parametrize(
        "path",
        [
            "relative/path",
            "/",
            "/data",
            # Two slashes each, so a `count("/") >= 2` shape check admits
            # every one of them. `//` empties the container root, `/data/`
            # and `/data/../data/db` take the database the tier reads all
            # its assertions out of, and `/data/db` is that database.
            "//",
            "/data/",
            "/data/db",
            "/data/config",
            "/data/repos/../db",
        ],
    )
    def test_a_path_that_could_empty_something_important_is_refused(self, path):
        """This runs `rm -rf` inside a container as root. A typo'd `/` or
        `/data` would take the database with it, and the symptom would be a
        stack that stopped answering rather than an error naming the cause."""
        service = _FakeService("gitlab", {})
        service.container_state_paths = (path,)

        with pytest.raises(compose_support.StackError):
            self._stack({"gitlab": service}).container_state_paths()

    def test_the_path_the_forge_declares_is_accepted(self):
        """The guard has to admit the one real caller, or it is just a
        refusal to work."""
        service = _FakeService("gitlab", {})
        service.container_state_paths = ("/data/repos",)

        assert self._stack({"gitlab": service}).container_state_paths() == [
            "/data/repos"
        ]

    def test_the_clearing_command_reaches_dotfiles(self, tmp_path):
        """Driven against a real shell, because the bug it guards against is a
        glob: `rm -rf "$d"/*` leaves `.git` behind, and `.git` is exactly what
        is left in a checkout."""
        scratch = tmp_path / "repos"
        (scratch / "project" / ".git").mkdir(parents=True)
        (scratch / ".hidden").write_text("x")

        subprocess.run(
            ["sh", "-c", compose_support._CLEAR_SCRATCH, "sh", str(scratch)],
            check=True,
        )

        assert scratch.exists(), "the directory itself is a mount point; keep it"
        assert list(scratch.iterdir()) == []

    def test_an_absent_directory_is_not_an_error(self, tmp_path):
        """A profile may declare a path a given image does not create."""
        subprocess.run(
            [
                "sh", "-c", compose_support._CLEAR_SCRATCH, "sh",
                str(tmp_path / "never-made"),
            ],
            check=True,
        )


class TestInFlightExcludesTheRetryLadder:
    """The one query that decides whether a session-scoped stack wedges itself.

    A task that fails goes back on the scheduler's ladder as `pending` with
    `scheduled_for` one, four, then sixteen minutes out. Counting that as busy
    makes every later reset in the profile wait out a backoff it cannot
    shorten, and sixteen minutes outlives the session — so the failure lands as
    a setup error on tests that had nothing to do with it.

    Driven against a real SQLite file through the probe's local mode, because
    the comparison happens in SQLite's own `datetime('now')` and a Python
    reimplementation of it here would prove nothing about the SQL that ships.
    """

    def _stack_over(self, db: Path) -> compose_support.Stack:
        stack = compose_support.Stack(
            profile=profiles.BASE,
            args=["docker", "compose", "--project-name", "p"],
            services={},
        )
        stack.probe = Probe(local=db)
        return stack

    def test_a_row_scheduled_in_the_future_is_not_busy(self, framework_db):
        connection = sqlite3.connect(framework_db)
        connection.execute(
            "INSERT INTO tasks (source_type, user_id, prompt, status, "
            "attempt_count, scheduled_for) VALUES ('cli', 'dave', 'retry me', "
            "'pending', 1, datetime('now', '+4 minutes'))"
        )
        connection.commit()
        connection.close()

        stack = self._stack_over(framework_db)
        # The control, in the test, because without it this assertion is
        # satisfied by a row that was never written. The status-only reading —
        # which is what this used to be — puts the retry row in the result.
        status_only = [
            row
            for row in stack.probe.tasks()
            if row["status"] in compose_support.IN_FLIGHT
        ]
        assert "retry me" in [row["prompt"] for row in status_only]

        busy = stack.in_flight()

        assert [row["prompt"] for row in busy] == ["second"], (
            "the retry row was counted as in flight, which is what wedges the "
            "profile for the length of its backoff"
        )

    def test_a_row_scheduled_in_the_past_is_busy(self, framework_db):
        """The other direction: a backoff that has elapsed is real work, and
        skipping it would let a scenario script over a task about to run."""
        connection = sqlite3.connect(framework_db)
        connection.execute(
            "INSERT INTO tasks (source_type, user_id, prompt, status, "
            "attempt_count, scheduled_for) VALUES ('cli', 'dave', 'due now', "
            "'pending', 1, datetime('now', '-1 minutes'))"
        )
        connection.commit()
        connection.close()

        busy = self._stack_over(framework_db).in_flight()

        assert "due now" in [row["prompt"] for row in busy]

    def test_an_unscheduled_pending_row_is_busy(self, framework_db):
        """The ordinary case — a freshly submitted task has no
        `scheduled_for`, and `NULL <= datetime('now')` is NULL, not true."""
        busy = self._stack_over(framework_db).in_flight()

        assert [row["prompt"] for row in busy] == ["second"]

    def test_terminal_rows_are_never_busy(self, framework_db):
        busy = self._stack_over(framework_db).in_flight()

        assert {row["status"] for row in busy} <= {"pending", "locked", "running"}


class TestStackReset:
    """The orchestration, with the two things that need a container faked out.

    What is being pinned is the *order* and the *loop*, both of which are the
    stage's whole point and neither of which any container-backed run would
    report clearly when it broke: a stolen turn shows up as an assertion about
    a merge request opened on behalf of a different task.
    """

    def _stack(self, monkeypatch, *, busy_sequence, endpoint=None, services=None):
        endpoint = endpoint or _FakeEndpoint()
        stack = compose_support.Stack(
            profile=profiles.BASE,
            args=["docker", "compose", "--project-name", "p"],
            services={"model": endpoint, **(services or {})},
        )
        order: list = []
        pending = list(busy_sequence)

        def fake_in_flight(self):
            order.append("in_flight")
            return pending.pop(0) if pending else []

        monkeypatch.setattr(compose_support.Stack, "in_flight", fake_in_flight)
        monkeypatch.setattr(
            compose_support.Stack,
            "reset_framework_state",
            lambda self: order.append("framework") or (0, 0, 0, 0),
        )
        monkeypatch.setattr(
            compose_support.Stack,
            "clear_container_state",
            lambda self: order.append("clear_container"),
        )
        monkeypatch.setattr(
            compose_support.Probe, "watermark", lambda self: {"tasks": 7}
        )
        monkeypatch.setattr(compose_support, "POLL_INTERVAL", 0.01)
        endpoint.order = order
        return stack, order, endpoint

    def test_the_script_is_installed_after_everything_slow(self, monkeypatch):
        """Order, and it is the whole reason `reset` is not four lines.

        `script` protects the swap with the barrier and nothing protects it
        afterwards. Installing the turns and *then* spending seconds rebuilding
        a repository and clearing a container directory leaves this test's turn
        0 exposed for exactly as long as the rest takes — the defect the
        barrier exists to close, moved a few lines later.
        """
        forge = _FakeService("gitlab", {})
        stack, order, _ = self._stack(
            monkeypatch, busy_sequence=[[], []], services={"gitlab": forge}
        )
        forge.order = order

        stack.reset([{"text": "answer"}])

        assert order.index("framework") < order.index("gitlab.reset")
        assert order.index("gitlab.reset") < order.index("clear_container")
        assert order.index("clear_container") < order.index("rescript")

    def test_the_model_is_not_reset_by_the_service_loop(self, monkeypatch):
        """`ScriptedEndpoint.reset()` empties the script, so running it after
        `script` would throw this test's turns away — and running it before
        would be undone anyway."""
        stack, order, endpoint = self._stack(monkeypatch, busy_sequence=[[], []])

        stack.reset([{"text": "answer"}])

        assert "model.reset" not in order
        assert endpoint.turns == [{"text": "answer"}]

    def test_it_returns_the_watermark(self, monkeypatch):
        stack, _, _ = self._stack(monkeypatch, busy_sequence=[[], []])

        assert stack.reset([{"text": "answer"}]) == {"tasks": 7}

    def test_a_service_that_cannot_reset_is_named_as_a_harness_condition(
        self, monkeypatch
    ):
        """A service's own exception type is not one the fixture translates.

        The `stack` fixture turns `StackError` and `TimeoutError` into a
        `pytest.fail(..., pytrace=False)` naming the condition, and anything
        else into a fixture traceback attributed to whichever test happened to
        be next — which is precisely the wrong test. `NextcloudService.reset`
        raises its own `NextcloudError` when a room survives, and it is the
        first service reset that can fail at all.
        """
        broken = _FakeService("nextcloud", {})

        def refuse():
            raise RuntimeError("a room survived")

        broken.reset = refuse
        stack, _, _ = self._stack(
            monkeypatch, busy_sequence=[[], []], services={"nextcloud": broken}
        )

        with pytest.raises(compose_support.StackError) as failure:
            stack.reset([{"text": "answer"}])

        assert "nextcloud" in str(failure.value)
        assert "a room survived" in str(failure.value)

    def test_a_stack_error_from_a_service_is_not_wrapped_twice(self, monkeypatch):
        broken = _FakeService("gitlab", {})

        def refuse():
            raise compose_support.StackError("the forge said no")

        broken.reset = refuse
        stack, _, _ = self._stack(
            monkeypatch, busy_sequence=[[], []], services={"gitlab": broken}
        )

        with pytest.raises(compose_support.StackError) as failure:
            stack.reset([{"text": "answer"}])

        assert str(failure.value) == "the forge said no"

    def test_a_task_appearing_after_the_swap_makes_it_try_again(self, monkeypatch):
        """The half the barrier structurally cannot see: a poller created the
        row while the table was being read, and it has not called yet."""
        appeared = [{"id": 41, "status": "pending"}]
        stack, order, endpoint = self._stack(
            # quiesce(clean) -> swap -> re-read(busy) -> quiesce(clean)
            # -> swap -> re-read(clean)
            monkeypatch,
            busy_sequence=[[], appeared, [], []],
        )

        stack.script([{"text": "answer"}], timeout=5)

        assert order.count("rescript") == 2

    def test_a_refusal_at_the_barrier_makes_it_try_again(self, monkeypatch):
        """The half the re-read cannot see: the request arrived *during* the
        swap, so no row was ever visible in between."""
        endpoint = _FakeEndpoint(refuse_once=True)
        stack, order, _ = self._stack(
            monkeypatch, busy_sequence=[[], [], [], []], endpoint=endpoint
        )

        stack.script([{"text": "answer"}], timeout=5)

        assert order.count("rescript") == 2

    def test_a_turn_served_before_the_scenario_submitted_makes_it_try_again(
        self, monkeypatch
    ):
        """The third hole, which neither of the other two covers.

        A poller's task created, served and finished entirely between the
        barrier dropping and the table being read — one `docker compose exec`
        round trip, so hundreds of milliseconds. `rescript` zeroes `served`, so
        a non-zero reading afterwards is exact: this scenario has not submitted
        anything, so any turn served is not its own.
        """
        endpoint = _FakeEndpoint(serve_once=True)
        stack, order, _ = self._stack(
            monkeypatch, busy_sequence=[[], [], [], []], endpoint=endpoint
        )

        stack.script([{"text": "answer"}], timeout=5)

        assert order.count("rescript") == 2

    def test_it_times_out_naming_the_ids_still_in_flight(self, monkeypatch):
        """A harness condition, and the message is the whole of its value."""
        stuck = [{"id": 99, "status": "running"}]
        stack, _, _ = self._stack(
            monkeypatch, busy_sequence=[stuck] * 40
        )

        with pytest.raises(TimeoutError, match="99"):
            stack.script([{"text": "answer"}], timeout=0.2)

    def test_an_expired_deadline_still_reports_what_it_saw(self, monkeypatch):
        """`while time.monotonic() < deadline` skips the body entirely on an
        already-expired deadline and then raises claiming work was in flight
        with an empty list — the least useful thing it could say."""
        stuck = [{"id": 99, "status": "running"}]
        stack, _, _ = self._stack(monkeypatch, busy_sequence=[stuck] * 40)

        with pytest.raises(TimeoutError, match="99"):
            stack._quiesce(deadline=time.monotonic() - 1)


class TestResetFrameworkState:
    """The one place this harness writes to a live database."""

    def _stack(self, monkeypatch, counts, *, exit_code=0, stdout="1 2 3 4\n"):
        stack = compose_support.Stack(
            profile=profiles.BASE,
            args=["docker", "compose", "--project-name", "p"],
            services={},
        )
        execs: list = []
        monkeypatch.setattr(
            compose_support.Probe, "query", lambda self, sql, params=None: [counts]
        )

        def fake_exec(self, argv, **kwargs):
            execs.append(argv)
            return subprocess.CompletedProcess(argv, exit_code, stdout, "")

        monkeypatch.setattr(compose_support.Stack, "exec", fake_exec)
        return stack, execs

    def test_a_clean_database_costs_no_exec(self, monkeypatch):
        """The guard is worth more than it looks: the write is `uv run python
        -c` importing istota, one to two seconds, against a per-test budget of
        six-tenths of a second. On a profile with no mail and no failed task
        the answer is always no."""
        stack, execs = self._stack(
            monkeypatch, {"parked": 0, "retries": 0, "trusted": 0, "flags": 0}
        )

        assert stack.reset_framework_state() == (0, 0, 0, 0)
        assert execs == []

    @pytest.mark.parametrize("dirty", ["parked", "retries", "trusted", "flags"])
    def test_any_one_of_the_four_is_enough_to_run_it(self, monkeypatch, dirty):
        counts = {"parked": 0, "retries": 0, "trusted": 0, "flags": 0}
        counts[dirty] = 1
        stack, execs = self._stack(monkeypatch, counts)

        assert stack.reset_framework_state() == (1, 2, 3, 4)
        assert len(execs) == 1

    def test_a_failed_write_is_raised_rather_than_read_as_zero(self, monkeypatch):
        """Swallowing it would leave a wedged room or a trusted sender in
        place and report a clean reset, which is the cross-test dependency
        this method exists to prevent."""
        stack, _ = self._stack(
            monkeypatch,
            {"parked": 1, "retries": 0, "trusted": 0, "flags": 0},
            exit_code=1,
        )

        with pytest.raises(compose_support.StackError, match="framework state"):
            stack.reset_framework_state()

    def test_the_write_goes_through_the_daemons_own_functions(self):
        """Not hand-written SQL. The harness must not become a second
        implementation of a status transition."""
        body = compose_support._RESET_FRAMEWORK_STATE

        assert "db.cancel_task(" in body
        assert "db.remove_trusted_sender(" in body
        assert "sender_flags.clear(" in body
        assert "UPDATE" not in body and "DELETE" not in body

    @staticmethod
    def _database_with_flags(path: Path) -> None:
        from istota import db

        db.init_db(path)
        with db.get_db(path) as conn:
            conn.executemany(
                "INSERT INTO email_sender_flags (user_id, sender, task_id, reason) "
                "VALUES (?, ?, ?, 'other')",
                [
                    ("alice", "mallory@example.com", 1),
                    ("alice", "mallory@example.com", 2),
                    ("bob", "mallory@example.com", 3),
                ],
            )

    def test_a_flag_alone_is_dirty_on_the_real_schema(self, monkeypatch, tmp_path):
        """The SQL and the guard's key list are two sites, and a column added
        to the SQL only never triggers a reset. So the query runs for real."""
        path = tmp_path / "istota.db"
        self._database_with_flags(path)
        stack, execs = self._stack(monkeypatch, {})

        def real_query(_probe, sql, params=None):
            connection = sqlite3.connect(path)
            connection.row_factory = sqlite3.Row
            try:
                return [dict(row) for row in connection.execute(sql, params or [])]
            finally:
                connection.close()

        monkeypatch.setattr(compose_support.Probe, "query", real_query)

        stack.reset_framework_state()

        assert len(execs) == 1

    def test_the_write_clears_every_flag_in_a_fresh_interpreter(self, tmp_path):
        """Fresh, because it is `python -c` in the container: an import cycle
        the suite's own import order hides would stop every smoke reset."""
        path = tmp_path / "istota.db"
        self._database_with_flags(path)
        repo = Path(__file__).resolve().parents[1]

        result = subprocess.run(
            [sys.executable, "-c", compose_support._RESET_FRAMEWORK_STATE, str(path)],
            capture_output=True, text=True, timeout=120, cwd=repo,
            env={**os.environ, "PYTHONPATH": str(repo / "src")},
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == "0 0 0 3"
        connection = sqlite3.connect(path)
        try:
            assert connection.execute(
                "SELECT COUNT(*) FROM email_sender_flags"
            ).fetchone() == (0,)
        finally:
            connection.close()


class _FakeEndpoint:
    """Enough of `ScriptedEndpoint` for the reset loop, and no more."""

    name = "model"

    def __init__(self, *, refuse_once: bool = False, serve_once: bool = False) -> None:
        self.turns: list | None = None
        self.refused = 0
        self.served = 0
        self.order: list = []
        self._refuse_once = refuse_once
        self._serve_once = serve_once

    @contextlib.contextmanager
    def barrier(self):
        if self._refuse_once:
            self._refuse_once = False
            self.refused += 1
        yield

    def rescript(self, turns) -> None:
        self.order.append("rescript")
        self.turns = list(turns)
        self.served = 0
        if self._serve_once:
            self._serve_once = False
            self.served = 1

    def reset(self) -> None:
        self.order.append("model.reset")

    def config(self) -> dict:
        return {}

    def close(self) -> None:
        pass


class TestTheReposIsolationPathsAgree:
    """`tests/smoke/test_sandbox_repos_isolation.py` restates three container
    paths as literals so the scenario reads as one thing. This is what keeps the
    restatement honest, and it runs in the default suite because it needs no
    Docker — inside the smoke tier it would only go red on a run somebody was
    already making for another reason.

    Every one of these is a way for the scenario to assert about a directory
    nothing binds, which is the shape that passes for the wrong reason: a path
    the daemon never heard of is missing from the sandbox exactly as reliably as
    one the split removed.
    """

    SOURCE = REPO / "tests" / "smoke" / "test_sandbox_repos_isolation.py"

    def test_the_probe_root_is_the_repos_dir_the_profile_configures(self):
        from testbed.services.gitlab import CONTAINER_REPOS_DIR

        source = self.SOURCE.read_text()

        assert f'REPOS_DIR = "{CONTAINER_REPOS_DIR}"' in source, (
            "the scenario's REPOS_DIR literal no longer matches what the forge "
            "service renders into ISTOTA_DEVELOPER_REPOS_DIR, so every "
            "assertion in it runs against a directory nothing binds"
        )

    def test_the_cache_name_is_the_one_the_daemon_derives(self):
        """The cache is derived rather than configured now, so the scenario's
        literal answers to `executor` rather than to a profile."""
        from istota.executor import SANDBOX_CACHE_ROOT_NAME

        source = self.SOURCE.read_text()

        assert f'CACHE_NAME = "{SANDBOX_CACHE_ROOT_NAME}"' in source, (
            "the scenario looks for the package cache under a name the daemon "
            "does not derive, so `own_writable` and the hardlink assertion are "
            "about a directory that was never created"
        )

    def test_the_scenario_runs_on_a_profile_that_configures_a_repos_dir(self):
        """A stack with no `developer.repos_dir` binds nothing under it, and
        every absence the scenario asserts is then free."""
        source = self.SOURCE.read_text()
        declared = [p for p in profiles.ALL if f"profiles.{p.name.upper()}.name" in source]

        assert declared, "the scenario declares no profile from testbed.profiles"
        assert all("gitlab" in p.services for p in declared), (
            "the scenario's profile runs no forge service, so nothing renders "
            "ISTOTA_DEVELOPER_REPOS_DIR and there is no repos tree at all"
        )

    def test_the_probe_asks_about_a_user_the_stack_does_not_have(self):
        """The missing subtree has to be somebody else's.

        `Stack.submit` defaults to `testuser`, so a probe naming that user would
        read the task's own subtree — which is bound — and the assertion would
        be about the wrong directory in the direction that fails loudly rather
        than the one that passes quietly. The own/other pair is what makes the
        two halves of the scenario a comparison.
        """
        source = self.SOURCE.read_text()

        assert 'OWN_USER = "testuser"' in source
        assert 'OTHER_USER = "someone-else"' in source


class TestTheForgeScenarioClonesIntoTheBoundSubtree:
    """`tests/smoke/test_forge_e2e.py` must clone where the sandbox actually binds.

    `developer.repos_dir` is a root of per-user subtrees and `build_bwrap_cmd`
    binds `{repos_dir}/{user_id}`, never the root. The root still *exists* inside
    the namespace — bwrap creates it on the ephemeral root tmpfs as the bind's
    parent — so a `git clone` into it succeeds, reaches the network, and is gone
    by the next Bash call, which gets a fresh sandbox. That is ISSUE-338: the
    happy path cloned into `/data/repos`, the `cd` in the following turn failed
    with "No such file or directory", and `glab` never ran at all. The symptom
    was an absence of REST calls, which reads as a broken forge chain rather
    than as a checkout that evaporated.

    Nothing about that is visible without Docker, and it cost an hour to find,
    so the drift is caught here instead. `TestTheReposIsolationPathsAgree` is the
    same idea for the neighbouring scenario; that one was written after the split
    and got the layout right, which is exactly why only this file went stale.

    The scripts are read off the module rather than out of the file text. A
    textual scan matches this class's own explanation of the bug as readily as
    the bug, which is how the first draft of it went red on a fixed file — and a
    guard that cannot tell prose from a command is one somebody silences.

    Proven able to fail: with the scripts reverted to `cd /data/repos` and
    `cd /data/repos/project`, both tests here go red — the first naming the
    literal, the second the missing `$DEVELOPER_REPOS_DIR`. Recorded because
    `.claude/rules/testbed.md` is explicit that reading a test tells you almost
    nothing about whether it can fail.

    `_scripts` names the two multi-turn scripts one by one. A rename fails
    loudly through `getattr`; a *third* script added later is unguarded until
    somebody adds it here, which is the known limit of this class.
    """

    @staticmethod
    def _scripts() -> dict[str, str]:
        from tests.smoke import test_forge_e2e as scenario

        return {
            name: getattr(scenario, name)
            for name in ("_CLONE_AND_PUSH", "_OPEN_MR")
        }

    def test_no_script_names_the_repos_root_as_a_literal_path(self):
        """Anywhere in the script, not only after `cd`.

        A `cd` scan states the rule too narrowly to hold it: the identical drift
        re-enters as `git clone {url} /data/repos/project` or `git -C
        /data/repos …`, neither of which is a `cd`, and both of which reproduce
        ISSUE-338 exactly. The root is not a string a correct script has any use
        for — `$DEVELOPER_REPOS_DIR` is how you name the part that is bound — so
        the honest rule is that the literal does not appear at all, and it needs
        no per-verb knowledge to enforce.
        """
        from testbed.services.gitlab import CONTAINER_REPOS_DIR

        for name, script in self._scripts().items():
            assert CONTAINER_REPOS_DIR not in script, (
                f"{name} names the repos root {CONTAINER_REPOS_DIR} as a "
                "literal. The sandbox binds only the task's own subtree under "
                "it, so anything written to the root lands on bwrap's "
                "ephemeral root tmpfs and is gone by the next Bash call "
                "(ISSUE-338). Use $DEVELOPER_REPOS_DIR"
            )

    def test_every_script_takes_the_checkout_root_from_the_daemon(self):
        """`$DEVELOPER_REPOS_DIR` rather than a literal, and that is the point.

        The developer skill's `setup_env` is the one place that knows the
        layout, and it exports the answer — which is also the recipe `skill.md`
        gives the model. A scenario reading that variable needs no update the
        next time the layout moves; a scenario restating the path is what went
        stale here. It buys one assertion for free, too: `set -u` aborts if the
        variable was never exported, so the scripts fail loudly rather than
        cloning somewhere else.
        """
        for name, script in self._scripts().items():
            assert "$DEVELOPER_REPOS_DIR" in script, (
                f"{name} names no checkout root the daemon derives, so it "
                "works against a path it chose rather than the bound one"
            )


class TestTheToolOutputInDiagnostics:
    """`Stack.tool_output`, which every failing scenario now prints.

    Needs no container: it is a string transform over what the endpoint
    recorded. That matters most for the scrub — the assertion it protects is
    `test_the_token_is_injected_without_the_model_ever_holding_it`, which fires
    exactly when a credential reached the conversation, so a report that
    rendered it verbatim would publish the secret it had just caught.
    """

    class _Endpoint:
        def __init__(self, results):
            self._results = results

        def tool_results(self):
            return list(self._results)

    class _Exploding:
        def tool_results(self):
            raise RuntimeError("the endpoint is gone")

    def _stack(self, results, *, env=None, services=None) -> compose_support.Stack:
        stack = compose_support.Stack(
            profile=profiles.BASE,
            args=["docker", "compose", "--project-name", "p"],
            services=services or {},
            env=env,
        )
        stack.services["model"] = (
            results
            if hasattr(results, "tool_results")
            else self._Endpoint(results)
        )
        return stack

    def test_each_call_is_its_own_labelled_block(self):
        rendered = self._stack(["first", "second"]).tool_output()

        assert "[call 0]\nfirst" in rendered
        assert "[call 1]\nsecond" in rendered

    def test_no_tool_calls_says_so_rather_than_rendering_empty(self):
        """An empty string in a failure report reads as "nothing went wrong
        here", which for this seam is the opposite of the truth."""
        assert self._stack([]).tool_output() == "(the model made no tool calls)"

    def test_an_over_long_block_keeps_both_ends(self):
        """The Bash tool truncates at the head and appends its notice and exit
        code at the tail, so a tail-only window shows the notice and nothing
        that produced it."""
        text = "START" + ("x" * 5000) + "END"

        rendered = self._stack([text]).tool_output(per_call=100)

        assert "START" in rendered
        assert "END" in rendered
        assert "chars elided" in rendered
        assert "x" * 200 not in rendered

    def test_a_block_under_the_cap_is_untouched(self):
        rendered = self._stack(["short and whole"]).tool_output(per_call=100)

        assert "chars elided" not in rendered
        assert "short and whole" in rendered

    def test_a_credential_from_the_compose_environment_is_scrubbed(self):
        env = {"ISTOTA_DEVELOPER_GITLAB_TOKEN": "s3cr3t-value", "USER_NAME": "bob"}

        rendered = self._stack(
            ["the token was s3cr3t-value and the user was bob"], env=env
        ).tool_output()

        assert "s3cr3t-value" not in rendered
        assert "<ISTOTA_DEVELOPER_GITLAB_TOKEN>" in rendered
        # Only the credential-shaped keys; a scrub that ate everything would
        # make the report useless rather than safe.
        assert "bob" in rendered

    def test_a_stub_credential_is_scrubbed_on_the_lean_shape(self):
        """The lean shape renders its config on the host and passes no compose
        environment, so the env half of the scrub is empty there — which is
        precisely the shape the forge scenarios run on."""

        class _Stub:
            credential = "forge-token-value"

        rendered = self._stack(
            ["glab used forge-token-value"], services={"gitlab": _Stub()}
        ).tool_output()

        assert "forge-token-value" not in rendered
        assert "<gitlab credential>" in rendered

    def test_a_failing_endpoint_is_reported_rather_than_raising(self):
        """`diagnostics` runs only when something already failed; a render that
        raises replaces the diagnosis with a harness traceback."""
        rendered = self._stack(self._Exploding()).tool_output()

        assert "unavailable" in rendered
        assert "the endpoint is gone" in rendered


class TestTheForgeScenarioFailureMarkers:
    """`assert_every_command_succeeded`'s predicate, in the default suite.

    Only Docker-gated scenarios call the helper, but what it does is match strings,
    and two of its branches are ones no scenario exercises today: the SIGPIPE
    exit that must *not* count as a failure, and the spawn-failure body that
    carries no bracketed marker at all. A branch nothing runs is a branch that
    is wrong whenever somebody finally reaches it.
    """

    @staticmethod
    def _failed(text: str) -> bool:
        from tests.support.forge_flow import FAILURE_MARKERS, is_sigpipe_only

        return (
            any(marker in text for marker in FAILURE_MARKERS)
            and not is_sigpipe_only(text)
        )

    def test_a_clean_command_is_not_a_failure(self):
        assert not self._failed("+ git push\nEverything up-to-date\n")

    def test_a_non_zero_exit_is_a_failure(self):
        assert self._failed("+ cd /nowhere\nNo such file or directory\n[exit code: 1]")

    def test_an_annotated_sigpipe_is_not_a_failure(self):
        """`pipefail` is on for every command the daemon runs, so a correct
        `… | head -1` makes bash exit 141. The tool annotates that one rather
        than treating it as a fault, and so must this."""
        from istota.sandbox.shell_exec import SIGPIPE_EXIT, SIGPIPE_NOTE

        assert not self._failed(f"yes | head -1\ny\n[exit code: {SIGPIPE_EXIT}] {SIGPIPE_NOTE}")

    def test_a_bare_141_without_the_note_is_still_a_failure(self):
        """The note is what distinguishes the two, so a command that genuinely
        returned 141 must not be excused by the exit code alone."""
        assert self._failed("[exit code: 141]")

    def test_a_sigpipe_alongside_a_real_failure_is_a_failure(self):
        from istota.sandbox.shell_exec import SIGPIPE_EXIT, SIGPIPE_NOTE

        text = (
            f"[exit code: {SIGPIPE_EXIT}] {SIGPIPE_NOTE}\n[command timed out after 5s]"
        )
        assert self._failed(text)

    def test_a_command_that_never_started_is_a_failure(self):
        """The Bash tool's one failure return with no bracketed marker.

        It is what an unusable bwrap, a refused namespace or a bad cwd looks
        like — the first thing this file's header tells you to suspect, and the
        thing a marker-only checker cannot see.
        """
        assert self._failed("Failed to start command: [Errno 2] No such file or directory")

    def test_the_markers_match_what_the_bash_tool_actually_emits(self):
        """Restated strings, held against their source.

        Every marker here is a literal copied out of the tool. A checker whose
        literals have drifted reports every scenario clean, which is the exact
        shape of failure this tier keeps producing.
        """
        from tests.support.forge_flow import FAILURE_MARKERS

        source = (REPO / "src" / "istota" / "session" / "tools" / "bash.py").read_text()

        for marker in FAILURE_MARKERS:
            assert marker in source, (
                f"{marker!r} is no longer a string the Bash tool emits, so "
                "the scenario checker is looking for something that never "
                "appears"
            )
