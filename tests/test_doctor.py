"""Tests for the runtime self-check registry (`istota doctor`).

Two things are under test here and they pull in opposite directions.

The *checks* are assertions about a host, so each one is driven against
fabricated binaries in ``tmp_path`` rather than against whatever the machine
running the suite happens to have installed. A check that passed because the
developer had ``gh`` on their PATH would be asserting nothing.

The *registry* is the part every layer above doctor consumes as an oracle, so
its invariants get their own class: names unique, a result's name predictable
from its registry entry, ``only=`` selecting before invoking, ``probe=False``
spawning nothing, and a raising check reported rather than propagated.
"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from istota import doctor
from istota.config import VpnConfig
from istota.sandbox import cli_proxy, vpn_exit, vpn_route
from istota.sandbox.vpn_exit import Exit, Reading
from istota.usage import subscription as subscription_usage
from istota.credentials import store as secrets_store
from istota import executor as doctor_executor
from istota.doctor import (
    CHECKS,
    DEEP_CHECKS,
    DEPLOYMENT,
    FAIL,
    IMAGE,
    LIVE_CHECKS,
    OK,
    SKIP,
    WARN,
    CheckResult,
    exit_code,
    render_json,
    render_text,
    run_checks,
)
from tests.support.vpn_relays import RelaysFile
from tests.support.vpn_state import StateFile


def _fake_bin(path, output="", exit_code=0):
    """Write an executable shell script printing `output` and exiting `exit_code`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{output}'\nexit {exit_code}\n")
    path.chmod(0o755)
    return path


def _by_name(results):
    return {r.name: r for r in results}


def _which_only(monkeypatch, name, path):
    """`shutil.which` as doctor sees it: `path` for `name`, nothing for anything else."""
    monkeypatch.setattr(
        doctor.shutil, "which", lambda n: str(path) if n == name else None
    )


def _spawn_spy(monkeypatch, *names):
    """Record, then refuse, every call to the named `subprocess` functions."""
    spawns = []

    def _spy(*args, **kwargs):
        spawns.append(args[0] if args else kwargs.get("args"))
        raise OSError("no subprocesses in this test")

    for name in names or ("run",):
        monkeypatch.setattr(subprocess, name, _spy)
    return spawns


#: What `runtime.model_execution` asks the model to echo. Restated rather than
#: imported, so a rename of the private constant cannot silently disarm the
#: sentinel below by making it match nothing.
_MODEL_MARKER = "healthcheck-ok"


def _dev_config(make_config, tmp_path, **developer_overrides):
    """A Config with the developer skill fully wired — the shape that makes the
    `developer.*` checks actually run rather than SKIP."""
    from istota.config import DeveloperConfig

    repos = tmp_path / "repos"
    repos.mkdir(exist_ok=True)
    fields = {
        "enabled": True,
        "repos_dir": str(repos),
        "gitlab_token": "t" * 20,
        "gh_bin_path": str(tmp_path / "bin" / "gh"),
        "glab_bin_path": str(tmp_path / "bin" / "glab"),
        "tea_bin_path": str(tmp_path / "bin" / "tea"),
    }
    fields.update(developer_overrides)
    return make_config(developer=DeveloperConfig(**fields))


_FORGE_KEY = "deadbeef" * 8


def _connect_forge(config, user, forge="gitlab", *, kind="user", **fields):
    """A stored Git account, written past the checks of a save."""
    from istota import db
    from istota.credentials import forge_accounts
    from istota.sandbox.developer_scope import Owner

    db.init_db(config.db_path)
    account = {"url": f"https://{forge}.com", "token": f"{user}-forge-token", **fields}
    with db.get_db(config.db_path) as conn:
        forge_accounts._write(conn, Owner(kind, user), forge, account, "test")


class TestRegistry:
    """Invariants the layers above doctor depend on."""

    def test_names_are_unique_dotted_and_stable(self):
        names = [name for name, _ in CHECKS]
        assert len(names) == len(set(names))
        for name in names:
            assert "." in name, f"{name} is not a dotted id"
            assert name == name.strip()
            assert name.islower()

    def test_deep_and_live_checks_are_registered(self):
        names = {name for name, _ in CHECKS}
        assert DEEP_CHECKS <= names
        assert LIVE_CHECKS <= names

    def test_every_result_name_matches_its_registry_entry(self, make_config, tmp_path):
        """`only=` filters on the registry name, so a result named something
        else is invisible to the caller that asked for it."""
        config = _dev_config(make_config, tmp_path)
        for name, _ in CHECKS:
            # `live=` because a registry entry filtered out of the sweep is a
            # registry entry this test does not check. It is the one place in
            # the default suite that selects the model probe at all, so the
            # sentinel goes on the iteration that takes the risk rather than in
            # a neighbouring test: `_dev_config` configures no users and the
            # check therefore SKIPs, but nothing here enforces that, and a
            # guard that only reports afterwards reports after the spend.
            live = name in LIVE_CHECKS
            with pytest.MonkeyPatch.context() as mp:
                if live:
                    _NoModel().install(mp)
                results = run_checks(config, only=(name,), deep=True, live=live)
            assert results, f"{name} produced no result"
            for r in results:
                assert r.name == name or r.name.startswith(name + "."), (
                    f"{name} returned a result named {r.name!r}"
                )

    def test_the_registry_sweep_cannot_reach_a_model(self, make_config, tmp_path, monkeypatch):
        """The sweep above is the only `live=True` run in the default suite.

        It does not bill the account because `_dev_config` configures no users
        and `runtime.model_execution` therefore SKIPs — which is luck until
        something asserts it. This is that assertion, with `subprocess.run`
        and `make_brain` replaced by a sentinel so a future change that makes the sweep reach a
        model fails here rather than on an invoice.
        """
        sentinel = _NoModel().install(monkeypatch)
        config = _dev_config(make_config, tmp_path)
        results = run_checks(config, only=("runtime.model_execution",), deep=True, live=True)
        assert [r.status for r in results] == [SKIP]
        assert sentinel.calls == []

    def test_every_result_is_well_formed(self, make_config, tmp_path):
        """A detail on every result, a known status and scope, and a remedy on
        every WARN and FAIL."""
        config = _dev_config(make_config, tmp_path)
        for r in run_checks(config, deep=True):
            assert r.detail.strip(), f"{r.name} returned an empty detail"
            assert r.status in (OK, WARN, FAIL, SKIP)
            assert r.scope in (IMAGE, DEPLOYMENT)
            if r.status in (WARN, FAIL):
                assert r.remedy.strip(), f"{r.name} is {r.status} with no remedy"

    def test_only_selects_before_invoking(self, make_config, tmp_path, monkeypatch):
        """Filtering after the fact would run every check to discard most."""
        called = []

        def _explodes(config, probe):
            called.append(1)
            raise AssertionError("this check must never be invoked")

        monkeypatch.setattr(
            doctor, "CHECKS", (("runtime.platform", doctor.check_platform), ("boom.check", _explodes))
        )
        results = run_checks(make_config(), only=("runtime.",))
        assert called == []
        assert [r.name for r in results] == ["runtime.platform"]

    def test_only_accepts_several_prefixes(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path)
        results = run_checks(config, only=("developer.", "security.skill_proxy"))
        assert results
        for r in results:
            assert r.name.startswith("developer.") or r.name.startswith("security.skill_proxy")

    def test_empty_only_runs_everything_except_deep(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path)
        names = {r.name.split(".")[0] + "." + r.name.split(".")[1] for r in run_checks(config)}
        assert not (names & DEEP_CHECKS)
        assert "runtime.platform" in names

    def test_deep_checks_run_only_when_asked(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path)
        shallow = {r.name for r in run_checks(config, only=("sandbox.masks",), deep=False)}
        deep = {r.name for r in run_checks(config, only=("sandbox.masks",), deep=True)}
        assert shallow == set()
        assert deep == {"sandbox.masks"}

    def test_scope_filters(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path)
        for r in run_checks(config, scope=IMAGE):
            assert r.scope == IMAGE
        for r in run_checks(config, scope=DEPLOYMENT):
            assert r.scope == DEPLOYMENT

    def test_every_registry_entry_declares_a_scope(self):
        assert {name for name, _ in CHECKS} == set(doctor.CHECK_SCOPES)
        assert set(doctor.CHECK_SCOPES.values()) <= {IMAGE, DEPLOYMENT}

    def test_a_checks_results_carry_its_registry_scope(self, make_config, tmp_path):
        """`scope=` selects on the registry entry, so a result whose own scope
        disagreed would be selected by one value and reported with another."""
        config = _dev_config(make_config, tmp_path)
        for name, _ in CHECKS:
            for r in run_checks(config, only=(name,), deep=True):
                assert r.scope == doctor.CHECK_SCOPES[name], f"{r.name} disagrees with {name}"

    def test_scope_selects_before_invoking(self, make_config, tmp_path, monkeypatch):
        """`--scope image` runs in a volume-less `docker run`, where the
        deployment-scoped checks would fail on a perfectly good image. Filtering
        afterwards would pay for them in order to discard them."""
        called = []

        def _deployment_check(config, probe):
            called.append(1)
            return CheckResult("dep.check", OK, "ran", scope=DEPLOYMENT)

        def _image_check(config, probe):
            return CheckResult("img.check", OK, "ran", scope=IMAGE)

        monkeypatch.setattr(
            doctor, "CHECKS", (("dep.check", _deployment_check), ("img.check", _image_check))
        )
        monkeypatch.setattr(
            doctor, "CHECK_SCOPES", {"dep.check": DEPLOYMENT, "img.check": IMAGE}
        )
        results = run_checks(make_config(), scope=IMAGE)
        assert called == []
        assert [r.name for r in results] == ["img.check"]

    def test_skip_excludes_before_invoking(self, make_config, monkeypatch):
        called = []

        def _expensive(config, probe):
            called.append(1)
            return CheckResult("runtime.framework_db", OK, "ran")

        monkeypatch.setattr(
            doctor,
            "CHECKS",
            (("runtime.framework_db", _expensive), ("runtime.platform", doctor.check_platform)),
        )
        results = run_checks(make_config(), skip=("runtime.framework_db",))
        assert called == []
        assert [r.name for r in results] == ["runtime.platform"]

    def test_skip_wins_over_only(self, make_config, monkeypatch):
        results = run_checks(
            make_config(), only=("runtime.",), skip=("runtime.framework_db",)
        )
        assert "runtime.framework_db" not in {r.name for r in results}
        assert "runtime.platform" in {r.name for r in results}

    def test_a_raising_check_becomes_fail(self, make_config, monkeypatch):
        """Doctor runs on the daemon start-up path; an exception there would
        turn a diagnostic into an outage."""

        def _raises(config, probe):
            raise RuntimeError("kaboom in the check")

        monkeypatch.setattr(doctor, "CHECKS", (("boom.check", _raises),))
        results = run_checks(make_config())
        assert len(results) == 1
        assert results[0].name == "boom.check"
        assert results[0].status == FAIL
        assert "kaboom in the check" in results[0].detail
        assert results[0].remedy

    def test_probe_false_spawns_no_subprocess(self, make_config, tmp_path, monkeypatch):
        """`_validate_forge_clis` calls this from `load_config`, which runs in
        every host-side skill-CLI subprocess. Five `--version` spawns per call
        is not a refactor, it is a regression.

        Counted with a spy rather than asserted by raising: `run_checks` catches
        every exception per check and turns it into a FAIL result, so a raising
        stub is swallowed and the test passes no matter what the checks do.
        """
        spawns = _spawn_spy(monkeypatch, "run", "Popen", "check_output")
        config = _dev_config(make_config, tmp_path)
        _fake_bin(tmp_path / "bin" / "gh", "gh version 2.98.0 (2026-01-01)")
        _fake_bin(tmp_path / "bin" / "glab", "glab 1.114.0")
        results = run_checks(config, probe=False, deep=True)
        assert spawns == [], f"probe=False spawned: {spawns}"
        # And nothing was quietly converted into a FAIL along the way, which is
        # how the raising version of this test hid its own failure.
        raised = [r for r in results if "the check itself raised" in r.detail]
        assert raised == [], [(r.name, r.detail) for r in raised]

    def test_the_spy_would_catch_a_spawn(self, make_config, tmp_path, monkeypatch):
        """Positive control for the test above: a check that spawns is seen.

        A guard that cannot fail is not a guard, and the previous version of
        this pair could not: it asserted by raising into a `try/except` that
        exists precisely to swallow.
        """
        spawns = _spawn_spy(monkeypatch)

        def _spawning_check(config, probe):
            subprocess.run(["/bin/true"], capture_output=True)
            return CheckResult("boom.spawns", OK, "should not get here")

        monkeypatch.setattr(doctor, "CHECKS", (("boom.spawns", _spawning_check),))
        run_checks(make_config(), probe=False)
        assert spawns != []

    def test_probe_false_is_named_in_the_detail(self, make_config, tmp_path):
        """An operator reading a probe=False result must be able to tell it was
        answered from the filesystem rather than by running anything."""
        config = _dev_config(make_config, tmp_path)
        _fake_bin(tmp_path / "bin" / "gh", "gh version 2.98.0 (2026-01-01)")
        results = _by_name(run_checks(config, only=("developer.forge_binaries",), probe=False))
        assert "not executed" in results["developer.forge_binaries.gh"].detail


class TestConfigLoadPathStaysCheap:
    """The config-load path is the hot one, and two heavy imports crept onto it.

    `_validate_forge_clis` runs inside every `load_config`: the daemon, the web
    app, the webhook receiver, every CLI invocation, and every host-side skill
    CLI subprocess the skill proxy spawns *per call*. Reaching the forge
    resolution rule through `istota.skills.developer` pulled in that skill's
    own imports, and `web.static` reaching its path through `web_app` pulled in
    FastAPI, authlib and a second full `load_config()` (+56MB RSS).

    Asserted as import graphs rather than as timings: a wall-clock threshold on
    a shared laptop is a flaky test, and the thing that actually regressed is
    which module gets imported.
    """

    @staticmethod
    def _import_graph(module: str) -> set[str]:
        """Modules pulled in by importing `module` in a fresh interpreter."""
        code = (
            "import json, sys\n"
            f"import {module}\n"
            "print(json.dumps(sorted(sys.modules)))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        )
        return set(json.loads(out.stdout))

    @pytest.mark.parametrize(
        "module,absent",
        [
            ("istota.sandbox.forge_bin", ("istota.skills", "istota.config")),
            ("istota.webui.static_dir", ("fastapi", "istota.webui.app", "istota.config")),
            # `doctor` imports `subscription_usage` lazily, so it stays cheap
            # for the config-load path that imports `doctor` itself.
            ("istota.doctor", ("istota.usage.subscription",)),
        ],
        ids=["forge_bin", "static_dir", "doctor"],
    )
    def test_a_leaf_stays_off_the_heavy_imports(self, module, absent):
        loaded = self._import_graph(module)
        for name in absent:
            assert name not in loaded

    def _run_in_fresh_interpreter(
        self, tmp_path, body: str
    ) -> tuple[set[str], list[tuple[str, str]]]:
        """Run `body` against a wired-up dev Config in a fresh interpreter.

        Returns the modules loaded afterwards and the `(name, status)` pairs of
        whatever `run_checks` the body called put in `results`. Statuses and not
        just names, because a check that returned early is still a result under
        the same name — see the caller.

        `tmp_path` is handed to the subprocess rather than letting it call
        `mkdtemp`, so pytest owns the cleanup like it does for every other test
        in this file.

        A subprocess rather than `monkeypatch.delitem` on `sys.modules`, for the
        reason the two sibling tests above already spawn one: deleting
        `istota.skills` while its importer stays cached makes the deletion
        inert, so the import chain resolves from cache, nothing re-adds the
        module, and the assertion passes while the property is untested. That is
        ordering-dependent, so under `-n auto` it is a flake rather than only a
        run-it-alone curiosity (ISSUE-335). No arrangement of in-process cache
        surgery fixes this; a clean interpreter is the only honest substrate.
        """
        code = (
            "import json, pathlib, sys\n"
            "from istota.config import CONFIG_LOAD_CHECKS, Config, DeveloperConfig\n"
            "from istota.doctor import run_checks\n"
            "tmp = pathlib.Path(sys.argv[1])\n"
            "skills = tmp / 'skills'; skills.mkdir(exist_ok=True)\n"
            "(skills / '_index.toml').write_text('')\n"
            "mount = tmp / 'mount'; mount.mkdir(exist_ok=True)\n"
            "repos = tmp / 'repos'; repos.mkdir(exist_ok=True)\n"
            "config = Config(\n"
            "    db_path=tmp / 'test.db', temp_dir=tmp / 'temp',\n"
            "    skills_dir=skills, workspace_path=mount,\n"
            "    developer=DeveloperConfig(\n"
            "        enabled=True, repos_dir=str(repos), gitlab_token='t' * 20,\n"
            "        gh_bin_path=str(tmp / 'bin' / 'gh'),\n"
            "        glab_bin_path=str(tmp / 'bin' / 'glab'),\n"
            "    ),\n"
            ")\n"
            "results = []\n"
            f"{body}\n"
            "print(json.dumps({\n"
            "    'modules': sorted(sys.modules),\n"
            "    'results': [[r.name, r.status] for r in results],\n"
            "}))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True
        )
        # Not `check=True`: `CalledProcessError` does not render `stderr`, so a
        # traceback from the constructed `Config` — a renamed field, say —
        # would surface only as a non-zero exit status with the cause discarded.
        assert out.returncode == 0, out.stderr
        # The last line, not the whole of stdout: anything the body prints ahead
        # of the payload should fail an assertion rather than a JSON parse.
        payload = json.loads(out.stdout.strip().splitlines()[-1])
        return set(payload["modules"]), [tuple(r) for r in payload["results"]]

    def test_the_config_load_checks_do_not_import_the_skill_package(self, tmp_path):
        """The checks `load_config` runs stay off the skill package's import graph.

        Scoped to `config.CONFIG_LOAD_CHECKS` — the exact tuple
        `_validate_forge_clis` passes — rather than to a `developer.` prefix.
        The prefix was wrong at both ends: it overshot onto `repos_layout` and
        `container`, which reach `executor` deliberately and are on no hot path,
        and it undershot by omitting `security.skill_proxy`, which really does
        run inside every `load_config`.

        `istota.executor` is asserted alongside `istota.skills` because it is
        the importer that pulls the package in (`executor` imports
        `.skills.calendar` at module scope, and `caldav` with it). Naming both
        means the guard bites whichever way the package is reached.
        """
        loaded, ran = self._run_in_fresh_interpreter(
            tmp_path,
            "results = run_checks(config, only=CONFIG_LOAD_CHECKS, probe=False)",
        )
        from istota.config import CONFIG_LOAD_CHECKS

        # Every requested check produced a result. `only=` filters on registry
        # names, so a rename would otherwise leave the module assertions below
        # passing over an empty run.
        for name in CONFIG_LOAD_CHECKS:
            assert any(
                n == name or n.startswith(f"{name}.") for n, _ in ran
            ), f"{name} produced no result; the guard would be vacuous"

        # And the two that reach for something did the reaching. Returning a
        # result is not evidence of work: both of these emit one under their own
        # name from an early `SKIP` — `check_forge_binaries` before it calls
        # `_resolved_forge_bin`, `check_forge_policy` before it imports
        # `forge_cli` — so a tightened gate would leave nothing heavy running and
        # every assertion below satisfied. `security.skill_proxy` is deliberately
        # not held to this: it SKIPs legitimately when `istota-skill` is off the
        # PATH, which is a property of the machine, not of the checks.
        did_work = {"developer.forge_binaries", "developer.forge_policy"}
        for name, status in ran:
            if name.endswith(".tea"):
                continue  # waits for a Gitea/Forgejo account
            if name in did_work or name.rsplit(".", 1)[0] in did_work:
                assert status != SKIP, f"{name} skipped; nothing heavy was reached"

        assert "istota.skills" not in loaded
        assert "istota.executor" not in loaded

    def test_the_import_probe_can_see_an_import(self, tmp_path):
        """The control for the test above, which otherwise cannot be seen to fail.

        A fresh-interpreter probe that reported an empty or truncated module set
        would satisfy every `not in` assertion above while testing nothing. This
        asserts the other direction on the same helper, against a synthetic body
        rather than against a real check, so no product change can make it churn.

        Only the module named by the body is asserted, and deliberately not
        `istota.skills` alongside it: that one is present because
        `executor` imports `.skills.calendar`, which is a product fact the test
        above says may legitimately change. Asserting it here would make the
        control red for a reason having nothing to do with whether the probe can
        see an import.
        """
        loaded, _ = self._run_in_fresh_interpreter(tmp_path, "import istota.executor")
        assert "istota.executor" in loaded

    def test_web_static_does_not_import_web_app(self, make_config, tmp_path, monkeypatch):
        from istota.config import WebConfig

        build = tmp_path / "build"
        build.mkdir()
        (build / "index.html").write_text("<!doctype html>")
        monkeypatch.setenv("ISTOTA_WEB_STATIC_DIR", str(build))
        monkeypatch.delitem(sys.modules, "istota.webui.app", raising=False)
        config = make_config(web=WebConfig(enabled=True))
        assert run_checks(config, only=("web.static",))[0].status == OK
        assert "istota.webui.app" not in sys.modules

    def test_web_app_and_doctor_resolve_the_same_static_dir(self):
        """One implementation, two callers — the point of the leaf."""
        from istota.webui import static_dir
        from istota.webui import app as web_app

        assert web_app._resolve_static_dir() == static_dir.resolve_static_dir()

    def test_developer_skill_and_doctor_resolve_the_same_binary(self):
        from istota.sandbox import forge_bin
        from istota.skills import developer

        assert developer._resolve_real_bin is forge_bin.resolve_real_bin


class TestPlatform:
    @pytest.mark.parametrize(
        "system,machine,sandbox,status,named",
        [
            ("Linux", "x86_64", True, OK, "x86_64"),
            ("Darwin", "arm64", True, FAIL, "Darwin"),
            ("Darwin", "arm64", False, WARN, "Darwin"),
        ],
        ids=["linux", "non-linux-sandboxed", "non-linux-unsandboxed"],
    )
    def test_status_follows_platform_and_sandbox(
        self, make_config, monkeypatch, system, machine, sandbox, status, named
    ):
        from istota.config import SecurityConfig

        monkeypatch.setattr(doctor.platform, "system", lambda: system)
        monkeypatch.setattr(doctor.platform, "machine", lambda: machine)
        config = make_config(security=SecurityConfig(sandbox_enabled=sandbox))
        r = run_checks(config, only=("runtime.platform",))[0]
        assert r.status == status
        assert named in r.detail
        assert r.scope == IMAGE


class TestBwrap:
    def test_skips_when_sandbox_disabled(self, make_config):
        from istota.config import SecurityConfig

        config = make_config(security=SecurityConfig(sandbox_enabled=False))
        r = run_checks(config, only=("runtime.bwrap",))[0]
        assert r.status == SKIP

    def test_missing_bwrap_fails(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        r = run_checks(make_config(), only=("runtime.bwrap",))[0]
        assert r.status == FAIL
        assert r.remedy

    @pytest.mark.parametrize(
        "output,exit_status,probe,status",
        [
            ("bubblewrap 0.8.0", 0, True, OK),
            ("nope", 1, True, FAIL),
            # A binary that exists and is executable is OK without running it,
            # even one that would exit non-zero.
            ("nope", 1, False, OK),
        ],
        ids=["runnable", "unrunnable", "probe-false-answers-from-the-filesystem"],
    )
    def test_a_present_binary(
        self, make_config, tmp_path, monkeypatch, output, exit_status, probe, status
    ):
        fake = _fake_bin(tmp_path / "bin" / "bwrap", output, exit_code=exit_status)
        _which_only(monkeypatch, "bwrap", fake)
        r = run_checks(make_config(), only=("runtime.bwrap",), probe=probe)[0]
        assert r.status == status

    @pytest.mark.parametrize(
        "probe,wrong_reason",
        [(False, "exists and is executable"), (True, "could not be executed")],
        ids=["probe-false", "probe-true"],
    )
    def test_an_unrunnable_binary_names_the_missing_bit(
        self, make_config, tmp_path, monkeypatch, probe, wrong_reason
    ):
        """A binary on disk with no execute bit for anyone.

        An inlined `OK if _executable(path) else FAIL` under one fixed detail
        reported FAIL beneath "exists and is executable" under `probe=False`,
        the opposite of the fault, and `setup_wizard` runs the registry that
        way. With probing on, the spawn's own failure sent an operator to
        reinstall a binary that is installed.

        `shutil.which` filters on the execute bit, so the arm is reached when it
        goes away between the lookup and the check, which is why `which` is
        patched rather than a file put on PATH. `os.access(X_OK)` answers False
        for a mode with no execute bit even as root, so no `requires_dac`.
        """
        fake = _fake_bin(tmp_path / "bin" / "bwrap", "bubblewrap 0.8.0")
        fake.chmod(0o644)
        _which_only(monkeypatch, "bwrap", fake)

        r = run_checks(make_config(), only=("runtime.bwrap",), probe=probe)[0]

        assert r.status == FAIL
        assert "present but not executable" in r.detail
        assert wrong_reason not in r.detail


class TestPdfTools:
    """#696: the image shipped without poppler-utils and health PDF uploads
    fell back to vision mode with nothing saying why."""

    def test_missing_poppler_warns(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        r = run_checks(make_config(), only=("runtime.pdf_tools",))[0]
        assert r.status == WARN
        assert "pdftotext" in r.detail and "pdftoppm" in r.detail
        assert r.remedy == "Install poppler-utils."
        assert r.scope == IMAGE

    def test_names_only_what_is_missing(self, make_config, monkeypatch):
        monkeypatch.setattr(
            doctor.shutil, "which", lambda name: "/usr/bin/pdftotext" if name == "pdftotext" else None
        )
        r = run_checks(make_config(), only=("runtime.pdf_tools",))[0]
        assert r.status == WARN
        assert "pdftoppm" in r.detail
        assert "pdftotext," not in r.detail

    def test_both_present_is_ok(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
        r = run_checks(make_config(), only=("runtime.pdf_tools",))[0]
        assert r.status == OK


class TestModelCli:
    def test_skips_under_the_native_brain(self, make_config):
        from istota.config import BrainConfig

        config = make_config(brain=BrainConfig(kind="native"))
        r = run_checks(config, only=("runtime.model_cli",))[0]
        assert r.status == SKIP
        assert "native" in r.detail

    def test_missing_claude_fails_under_claude_code(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        r = run_checks(make_config(), only=("runtime.model_cli",))[0]
        assert r.status == FAIL

    def test_present_claude_is_ok(self, make_config, tmp_path, monkeypatch):
        _which_only(monkeypatch, "claude", _fake_bin(tmp_path / "bin" / "claude", "2.1.168 (Claude Code)"))
        r = run_checks(make_config(), only=("runtime.model_cli",))[0]
        assert r.status == OK
        assert "2.1.168" in r.detail

    def test_a_version_other_than_the_images_pin_warns(self, make_config, tmp_path, monkeypatch):
        _which_only(monkeypatch, "claude", _fake_bin(tmp_path / "bin" / "claude", "2.1.300 (Claude Code)"))
        monkeypatch.setenv("ISTOTA_CLAUDE_CODE_VERSION", "2.1.296")
        r = run_checks(make_config(), only=("runtime.model_cli",))[0]
        assert r.status == WARN
        assert "2.1.296" in r.detail and "2.1.300" in r.detail

    def test_the_pinned_version_is_ok(self, make_config, tmp_path, monkeypatch):
        _which_only(monkeypatch, "claude", _fake_bin(tmp_path / "bin" / "claude", "2.1.296 (Claude Code)"))
        monkeypatch.setenv("ISTOTA_CLAUDE_CODE_VERSION", "2.1.296")
        assert run_checks(make_config(), only=("runtime.model_cli",))[0].status == OK

    def test_an_image_built_without_it_says_so(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        monkeypatch.setenv("ISTOTA_CLAUDE_CODE_INSTALLED", "0")
        r = run_checks(make_config(), only=("runtime.model_cli",))[0]
        assert r.status == FAIL
        assert "built without Claude Code" in r.detail
        assert "istota-stack update" in r.remedy


class TestGitleaks:
    """#695: the image shipped without gitleaks, and the pre-commit hook then
    refused every unattended commit with nothing in doctor to say why."""

    def test_skips_with_the_developer_skill_off(self, make_config):
        r = run_checks(make_config(), only=("runtime.gitleaks",))[0]
        assert r.status == SKIP
        assert r.scope == IMAGE

    def test_missing_gitleaks_fails(self, make_config, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        r = run_checks(_dev_config(make_config, tmp_path), only=("runtime.gitleaks",))[0]
        assert r.status == FAIL
        assert "pre-commit" in r.remedy

    def test_asks_the_hooks_own_question(self, make_config, tmp_path, monkeypatch):
        """Passes only on `gitleaks git --help`, the probe the hook runs."""
        fake = tmp_path / "bin" / "gitleaks"
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text('#!/bin/sh\ntest "$1" = "git" -a "$2" = "--help" || exit 64\n')
        fake.chmod(0o755)
        _which_only(monkeypatch, "gitleaks", fake)

        r = run_checks(_dev_config(make_config, tmp_path), only=("runtime.gitleaks",))[0]

        assert r.status == OK, r.detail

    def test_a_gitleaks_without_the_git_subcommand_fails(
        self, make_config, tmp_path, monkeypatch
    ):
        """Debian's 8.16: on PATH, answers `version`, has no `git`."""
        _which_only(monkeypatch, "gitleaks", _fake_bin(tmp_path / "bin" / "gitleaks", "unknown command", exit_code=1))

        r = run_checks(_dev_config(make_config, tmp_path), only=("runtime.gitleaks",))[0]

        assert r.status == FAIL
        assert "8.19" in r.detail

    def test_spawns_nothing_without_probe(self, make_config, tmp_path, monkeypatch):
        _which_only(monkeypatch, "gitleaks", _fake_bin(tmp_path / "bin" / "gitleaks", exit_code=1))
        spawns = _spawn_spy(monkeypatch, "run")

        r = run_checks(
            _dev_config(make_config, tmp_path), only=("runtime.gitleaks",), probe=False
        )[0]

        assert spawns == []
        assert r.status == OK
        assert "probe disabled" in r.detail


class TestGws:
    @staticmethod
    def _gws_config(make_config):
        from istota.config import GoogleWorkspaceConfig

        return make_config(google_workspace=GoogleWorkspaceConfig(enabled=True))

    def test_skips_with_google_workspace_off(self, make_config):
        r = run_checks(make_config(), only=("runtime.gws",))[0]
        assert r.status == SKIP
        assert r.scope == IMAGE

    def test_missing_gws_fails_when_enabled(self, make_config, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        monkeypatch.setattr(doctor.Path, "home", classmethod(lambda cls: tmp_path))
        r = run_checks(self._gws_config(make_config), only=("runtime.gws",))[0]
        assert r.status == FAIL
        assert "gws" in r.detail

    def test_a_gws_off_path_is_not_looked_for(self, make_config, tmp_path, monkeypatch):
        """The image installs gws on PATH. ~/.local/bin was where the old
        Ansible role put it, and nothing installs it there any more."""
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        monkeypatch.setattr(doctor.Path, "home", classmethod(lambda cls: tmp_path))
        _fake_bin(tmp_path / ".local" / "bin" / "gws", "gws 0.22.5")
        r = run_checks(self._gws_config(make_config), only=("runtime.gws",))[0]
        assert r.status == FAIL, r.detail

    def test_a_working_gws_passes(self, make_config, tmp_path, monkeypatch):
        _which_only(monkeypatch, "gws", _fake_bin(tmp_path / "bin" / "gws", "gws 0.22.5"))
        r = run_checks(self._gws_config(make_config), only=("runtime.gws",))[0]
        assert r.status == OK, r.detail
        assert "gws 0.22.5" in r.detail


class TestTheBinaryChecksFollowTheReachableSet:
    """`runtime.model_cli` asks which kinds a task could run under, not which
    one is the base kind.

    Both halves are here on purpose. A test that only asserts the widening
    passes just as happily against a check that widened unconditionally — which
    would report a missing `claude` on every native-only deployment in the
    estate — so the negative is what says the answer tracks the allowlist. The
    allowlist is not a free-text widener either: a name no brain answers to
    must not turn a check on, and allowlisting `claude_code` widens
    `runtime.model_cli` and nothing else. Routing a lane or a fallback to a CLI
    brain has always put tasks on the binary too.
    """

    @pytest.mark.parametrize(
        "check,brain_fields,status,named",
        [
            ("runtime.model_cli", {"room_selectable": ["claude_code"]}, FAIL, "claude_code"),
            ("runtime.model_cli", {"room_selectable": []}, SKIP, None),
            ("runtime.model_cli", {"room_selectable": ["claude_kode"]}, SKIP, None),
            ("runtime.model_cli", {"source_type_overrides": {"scheduled": "claude_code"}}, FAIL, None),
            ("runtime.model_cli", {"fallback": "claude_code"}, FAIL, None),
        ],
        ids=[
            "model_cli-room-may-pin-claude_code",
            "model_cli-empty-allowlist",
            "model_cli-unbuildable-allowlist-entry",
            "model_cli-source-type-route",
            "model_cli-configured-fallback",
        ],
    )
    def test_a_native_base_kind(
        self, make_config, monkeypatch, check, brain_fields, status, named
    ):
        from istota.config import BrainConfig

        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        config = make_config(brain=BrainConfig(kind="native", **brain_fields))
        r = run_checks(config, only=(check,))[0]
        assert r.status == status
        if named:
            assert named in r.detail


class TestModelsCatalogue:
    """`models.catalogue`, the Stage 4 arms: the shipped file, the discovery
    caches and the config that names models. Reads files only."""

    NOW = time.time()

    def _run(self, config):
        return run_checks(config, only=("models.catalogue",))[0]

    def _cache(self, config, provider, **fields):
        from istota.llm import discovery

        cache_dir = discovery.config_cache_dir(config)
        cache_dir.mkdir(parents=True, exist_ok=True)
        doc = {"provider": provider, "kind": fields.pop("kind", provider), "models": {}, **fields}
        (cache_dir / f"{provider}.json").write_text(json.dumps(doc))

    def _listing_key(self, tmp_path, value="LISTING-SENTINEL", mode=0o600):
        path = tmp_path / "listing-key"
        path.write_text(value)
        os.chmod(path, mode)
        return path

    def _with_key(self, make_config, tmp_path, **kwargs):
        from istota.config import ModelsConfig

        path = self._listing_key(tmp_path, **kwargs)
        return make_config(models=ModelsConfig(anthropic_listing_key_file=str(path)))

    def test_ok_with_a_summary(self, make_config):
        result = self._run(make_config())
        assert result.status == OK
        assert "providers" in result.detail and "models" in result.detail
        assert "no model-listing key file" in result.detail

    def test_an_empty_listing_key_file_is_discovery_off_not_a_warning(self, make_config, tmp_path):
        result = self._run(self._with_key(make_config, tmp_path, value=""))
        assert result.status == OK

    def test_a_family_with_no_current_model_fails(self, make_config, monkeypatch):
        from dataclasses import replace

        from istota.llm import catalog

        shipped = catalog.shipped_anthropic_models()
        monkeypatch.setattr(
            catalog, "shipped_anthropic_models",
            lambda: tuple(replace(m, deprecated=True) if m.family == "opus" else m for m in shipped),
        )
        result = self._run(make_config())
        assert result.status == FAIL
        assert "no current opus model" in result.detail
        assert result.remedy

    def test_a_refused_provider_table_fails(self, make_config, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(
            '[providers.local]\nkind = "openai_compat"\n\n'
            '[providers.anthropic]\nkind = "openrouter"\n\n'
            '[providers.fine]\nkind = "openai_compat"\nbase_url = "http://192.0.2.1/v1"\n'
        )
        from istota.config import ProviderConfig, builtin_provider_configs

        providers = {**builtin_provider_configs(), "fine": ProviderConfig(kind="openai_compat", base_url="http://192.0.2.1/v1")}
        result = self._run(make_config(config_path=path, providers=providers))
        assert result.status == FAIL
        assert "[providers.local]" in result.detail and "[providers.anthropic]" in result.detail
        assert "[providers.fine]" not in result.detail

    def test_a_401_on_anthropics_list_fails_and_names_no_key(self, make_config, tmp_path):
        config = self._with_key(make_config, tmp_path)
        self._cache(config, "anthropic", fetched_at=self.NOW, last_status=401, last_error="HTTP 401")
        result = self._run(config)
        assert result.status == FAIL
        assert "HTTP 401" in result.detail
        assert "LISTING-SENTINEL" not in result.detail + result.remedy

    def test_a_listing_key_file_with_a_loose_mode_fails(self, make_config, tmp_path):
        result = self._run(self._with_key(make_config, tmp_path, mode=0o644))
        assert result.status == FAIL
        assert "0644" in result.detail

    def test_a_listing_key_file_with_no_cache_warns(self, make_config, tmp_path):
        result = self._run(self._with_key(make_config, tmp_path))
        assert result.status == WARN
        assert "provider anthropic has no model cache yet" in result.detail

    def test_a_stale_cache_warns(self, make_config):
        from istota.config import BrainConfig, NativeBrainConfig

        config = make_config(brain=BrainConfig(native=NativeBrainConfig(provider="openrouter")))
        self._cache(config, "openrouter", fetched_at=self.NOW - 3 * 86400)
        result = self._run(config)
        assert result.status == WARN
        assert "past twice its TTL" in result.detail
        fresh = make_config(brain=BrainConfig(native=NativeBrainConfig(provider="openrouter")))
        self._cache(fresh, "openrouter", fetched_at=self.NOW - 3600)
        assert self._run(fresh).status == OK

    def test_a_renamed_catalogue_key_warns(self, make_config, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text("[brain.native]\nmodel_catalog_fetch = false\n")
        result = self._run(make_config(config_path=path))
        assert result.status == WARN
        assert "model_catalog_fetch" in result.detail and "discover" in result.detail

    def test_an_override_naming_nothing_warns(self, make_config):
        from istota.llm import catalog

        catalog.set_config_layers(operator={}, overrides={
            "anthropic/claude-nope-1": {"context_window": 5},
            "anthropic/claude-opus-5-5": {"context_window": 5},
        })
        result = self._run(make_config())
        assert result.status == WARN
        assert "claude-nope-1" in result.detail
        assert "claude-opus-5-5" not in result.detail

    @staticmethod
    def _override(ref, legacy=False, **fields):
        from istota.llm import catalog

        catalog.set_config_layers(
            operator={}, overrides={ref: fields}, legacy_override_keys=(ref,) if legacy else (),
        )

    @pytest.mark.parametrize("value", ["64000", -1, True, False, 64000.0])
    def test_an_output_cap_that_is_not_a_positive_int_warns(self, make_config, value):
        self._override("anthropic/claude-opus-5-5", output_cap=value)
        result = self._run(make_config())
        assert result.status == WARN
        assert "claude-opus-5-5" in result.detail
        assert "output_cap is not a positive whole number" in result.detail
        assert "output_cap" in result.remedy

    def test_an_output_cap_above_the_models_limit_warns(self, make_config):
        self._override("anthropic/claude-opus-5-5", output_cap=200000, max_output_tokens=128000)
        result = self._run(make_config())
        assert result.status == WARN
        assert "claude-opus-5-5" in result.detail
        assert "200000" in result.detail and "128000" in result.detail
        assert "output_cap" in result.remedy

    @pytest.mark.parametrize("cap", [4000, 200000])
    def test_an_output_cap_keyed_by_a_bare_id_warns_that_it_is_ignored(self, make_config, cap):
        from istota.llm import catalog

        self._override("claude-opus-5-5", output_cap=cap)
        assert catalog.current_catalogue().served_by("anthropic", "claude-opus-5-5").output_cap == 0
        result = self._run(make_config())
        assert result.status == WARN
        assert "not keyed by provider/id" in result.detail
        assert "output limit" not in result.detail
        assert "provider/id" in result.remedy

    def test_a_legacy_overrides_output_cap_is_judged_against_natives_model(self, make_config):
        from istota.config import BrainConfig, NativeBrainConfig
        from istota.llm import catalog

        limit = catalog.build_catalogue(
            shipped=catalog.shipped_anthropic_models()
        ).served_by("anthropic", "claude-opus-5-5").max_output_tokens
        self._override("claude-opus-5-5", legacy=True, output_cap=limit + 1)
        config = make_config(brain=BrainConfig(native=NativeBrainConfig(provider="anthropic")))
        result = self._run(config)
        assert result.status == WARN
        assert "[brain.native.model_overrides" in result.detail
        assert str(limit) in result.detail

    @pytest.mark.parametrize("fields", [
        {"output_cap": 64000, "max_output_tokens": 128000},
        {"output_cap": 128000, "max_output_tokens": 128000},
        {"output_cap": 64000, "max_output_tokens": 0},  # limit not known
        {"output_cap": 0},
    ])
    def test_a_valid_output_cap_does_not_warn(self, make_config, fields):
        self._override("anthropic/claude-opus-5-5", **fields)
        assert self._run(make_config()).status == OK

    def test_an_api_model_with_no_shipped_price_warns(self, make_config, tmp_path):
        config = self._with_key(make_config, tmp_path)
        self._cache(config, "anthropic", fetched_at=self.NOW, last_status=200, models={
            "claude-sonnet-6": {"family": "sonnet", "released": "2026-10-20", "last_seen": self.NOW},
        })
        result = self._run(config)
        assert result.status == WARN
        assert "claude-sonnet-6" in result.detail
        assert "update-anthropic-catalog.py" in result.remedy

    def test_it_spawns_nothing(self, make_config, monkeypatch):
        def _no(*a, **k):
            raise AssertionError("models.catalogue spawned a process")

        monkeypatch.setattr(subprocess, "run", _no)
        monkeypatch.setattr(subprocess, "Popen", _no)
        assert run_checks(make_config(), only=("models.catalogue",), probe=False)[0].status == OK

    def test_it_is_deployment_scoped(self):
        assert doctor.CHECK_SCOPES["models.catalogue"] == doctor.DEPLOYMENT

    # --- the Stage 5 arms, through the resolver ---------------------------------

    @staticmethod
    def _brain(kind="claude_code", **blocks):
        from istota.config import BrainConfig

        return BrainConfig(kind=kind, **blocks)

    def test_the_summary_counts_what_a_non_admin_may_pick(self, make_config):
        result = self._run(make_config())
        assert result.status == OK
        assert " enabled" in result.detail

    def test_a_configured_model_that_resolves_to_nothing_fails(self, make_config):
        from istota.config import ClaudeCodeBrainConfig

        config = make_config(brain=self._brain(claude_code=ClaudeCodeBrainConfig(model="sonet")))
        result = self._run(config)
        assert result.status == FAIL
        assert "[brain.claude_code] model = 'sonet' resolves to no model" in result.detail
        assert result.remedy

    def test_an_internal_field_is_checked_on_the_base_brain(self, make_config):
        from istota.config import SleepCycleConfig

        config = make_config(sleep_cycle=SleepCycleConfig(extraction_model="openrouter/z-ai/glm-5"))
        result = self._run(config)
        assert result.status == FAIL
        assert "[sleep_cycle] extraction_model" in result.detail

    def test_an_unlisted_claude_id_is_a_warning(self, make_config):
        from istota.config import ClaudeCodeBrainConfig

        config = make_config(brain=self._brain(
            claude_code=ClaudeCodeBrainConfig(model="claude-opus-4-1-20250805"),
        ))
        result = self._run(config)
        assert result.status == WARN
        assert "sent to the CLI as written" in result.detail

    def test_a_native_model_its_provider_does_not_list_fails(self, make_config):
        from istota.config import NativeBrainConfig

        config = make_config(brain=self._brain(
            kind="native", native=NativeBrainConfig(provider="openrouter", model="z-ai/nope"),
        ))
        self._cache(config, "openrouter", kind="openrouter", fetched_at=self.NOW, models={
            "z-ai/glm-5": {"context_window": 1000, "max_output_tokens": 100, "last_seen": self.NOW},
        })
        result = self._run(config)
        assert result.status == FAIL
        assert "[brain.native] model = 'z-ai/nope'" in result.detail

    def test_a_native_model_is_not_checked_without_a_model_list(self, make_config):
        from istota.config import NativeBrainConfig

        config = make_config(brain=self._brain(
            kind="native", native=NativeBrainConfig(provider="openrouter", model="z-ai/nope"),
        ))
        result = self._run(config)
        assert "[brain.native] model" not in result.detail

    def test_an_alias_resolving_to_a_deprecated_model_warns(self, make_config, monkeypatch):
        from dataclasses import replace

        from istota.config import ModelsConfig
        from istota.llm import catalog

        shipped = catalog.shipped_anthropic_models()
        old = next(m for m in shipped if m.family == "opus" and m.id != catalog.latest_shipped_id("opus"))
        monkeypatch.setattr(
            catalog, "shipped_anthropic_models",
            lambda: tuple(replace(m, deprecated=True) if m.id == old.id else m for m in shipped),
        )
        config = make_config(models=ModelsConfig(aliases={"legacy": {"anthropic": old.id}}))
        result = self._run(config)
        assert result.status == WARN
        assert f"[models.aliases] legacy (anthropic) resolves to the deprecated anthropic/{old.id}" in result.detail


class TestNativeBrainCredential:
    """`runtime.native_brain` — buildable is not runnable.

    `make_brain("native")` constructs a defaulted dataclass and asserts nothing
    about a key, so before this check an operator who allowlisted `native` got
    a room where every turn failed at the provider with nothing in the registry
    naming it.
    """

    @pytest.fixture(autouse=True)
    def _no_env_key(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_BRAIN_NATIVE_API_KEY", raising=False)

    def _native(self, make_config, **brain_fields):
        from istota.config import BrainConfig, NativeBrainConfig

        native = NativeBrainConfig(
            api_key=brain_fields.pop("api_key", ""),
            base_url=brain_fields.pop("base_url", "https://api.anthropic.com/v1"),
            extra_headers=brain_fields.pop("extra_headers", {}),
        )
        return make_config(
            brain=BrainConfig(kind="native", native=native, **brain_fields)
        )

    def _run(self, config):
        return run_checks(config, only=("runtime.native_brain",))[0]

    @pytest.mark.parametrize("model,setting,status", [
        ("anthropic/claude-x", "prompt_caching = false", WARN),
        ("anthropic/claude-x", "", OK),
        ("deepseek/deepseek-x", "prompt_caching = false", OK),
    ])
    def test_caching_switched_off_on_a_model_that_needs_marks(self, tmp_path, model, setting, status):
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text(
            f'[brain]\nkind = "native"\n[brain.native]\nprovider = "openrouter"\nmodel = "{model}"\n'
            f'[providers.openrouter]\napi_key = "k"\n{setting}\n'
        )
        result = self._run(load_config(path))
        assert result.status == status
        assert ("prompt caching is switched off" in result.detail) == (status == WARN)

    def test_the_caching_remedy_names_the_table_that_holds_it(self, tmp_path):
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text(
            '[brain]\nkind = "native"\n[brain.native]\nmodel = "anthropic/claude-x"\napi_key = "k"\n'
            'base_url = "https://openrouter.ai/api/v1"\nprompt_caching = false\n'
        )
        result = self._run(load_config(path))
        assert result.status == WARN
        assert result.remedy == "Remove prompt_caching from [brain.native]."

    @pytest.mark.parametrize(
        "brain_fields,status,named",
        [
            ({}, FAIL, None),
            ({"api_key": "sk-test"}, OK, None),
            ({"api_key": "   "}, FAIL, None),
            # The provider merges `extra_headers` over the Authorization header
            # it builds, so an operator can authenticate entirely through them.
            # The check cannot confirm one is a credential, so it says so.
            ({"extra_headers": {"x-api-key": "v"}}, WARN, "extra_headers"),
            ({"extra_headers": {}}, FAIL, None),
            # An Ollama / vLLM / llama.cpp endpoint takes no key, and a FAIL is
            # not inert: the start-up report, the scheduler sweep and the
            # self-check heartbeat each alert on FAIL and none on WARN.
            ({"base_url": "http://localhost:11434/v1"}, WARN, None),
            ({"base_url": "http://127.0.0.1:11434/v1"}, WARN, None),
            ({"base_url": "http://192.168.1.5:11434/v1"}, WARN, None),
            ({"base_url": "http://ollama:11434/v1"}, WARN, None),
            ({"base_url": "http://box.lan:11434/v1"}, WARN, None),
            # The converse: without it the WARN above would be every deployment.
            ({"base_url": "https://openrouter.ai/api/v1"}, FAIL, None),
        ],
        ids=[
            "no-key-anywhere", "instance-key", "whitespace-key",
            "extra-headers", "empty-extra-headers",
            "localhost", "loopback-ip", "private-ip", "bare-hostname", "lan-name",
            "public-endpoint",
        ],
    )
    def test_the_instance_configuration(self, make_config, brain_fields, status, named):
        r = self._run(self._native(make_config, **brain_fields))
        assert r.status == status
        if status != OK:
            assert r.remedy
        if named:
            assert named in r.detail

    def test_the_remedys_command_is_one_the_cli_takes(self, make_config):
        import re
        import shlex

        from istota.cli import build_parser

        remedy = self._run(self._native(make_config)).remedy
        [command] = re.findall(r"`istota ([^`]*)`", remedy)
        args = build_parser().parse_args(shlex.split(command.replace("<user>", "alice")))
        assert (args.command, args.action, args.user) == ("secret", "ensure", "alice")
        assert (args.service, args.key, args.value_stdin) == ("provider_keys", "anthropic", True)

    def test_the_providers_variable_satisfies_it(self, monkeypatch, tmp_path):
        """`load_config` folds `ISTOTA_PROVIDER_<ID>_API_KEY` into the provider
        native names, which is what the check reads."""
        from istota.config import load_config

        monkeypatch.setenv("ISTOTA_PROVIDER_ANTHROPIC_API_KEY", "sk-env")
        path = tmp_path / "config.toml"
        path.write_text('[brain]\nkind = "native"\n[brain.native]\nprovider = "anthropic"\n')
        r = self._run(load_config(path))
        assert r.status == OK
        assert "anthropic" in r.detail

    def test_no_provider_is_named_as_the_reason(self, monkeypatch, tmp_path):
        """Native has no default provider (D18): with none named it is not
        configured, and the check says which field to set."""
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text('[brain]\nkind = "native"\n')
        r = self._run(load_config(path))
        assert r.status == FAIL
        assert "[brain.native] provider" in r.detail

    def test_a_legacy_source_is_named_with_its_replacement(self, monkeypatch, tmp_path):
        """Nothing says so at load (D20); doctor names each legacy source."""
        from istota.config import load_config

        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "sk-legacy")
        path = tmp_path / "config.toml"
        path.write_text(
            '[brain]\nkind = "native"\n[brain.native]\n'
            'base_url = "https://openrouter.ai/api/v1"\n'
        )
        r = self._run(load_config(path))
        assert r.status == OK
        assert "brain.native.base_url -> [providers.<id>] base_url" in r.detail
        assert "ISTOTA_BRAIN_NATIVE_API_KEY -> ISTOTA_PROVIDER_<ID>_API_KEY" in r.detail
        assert "sk-legacy" not in r.detail

    def _stored(self, make_config, monkeypatch, tmp_path, owner="alice", service="provider_keys"):
        """A native-brain config whose only key may be a stored secret row:
        a user's own key for native's provider (`provider_keys/anthropic`)."""
        from istota import db
        from istota.config import UserConfig

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "k" * 40)
        db_path = tmp_path / "istota.db"
        db.init_db(db_path)
        key = "anthropic" if service == "provider_keys" else "api_key"
        secrets_store.set_secret(db_path, owner, service, key, "sk-u")
        config = self._native(make_config)
        config.db_path = db_path
        config.users = {"alice": UserConfig()}
        return config

    @pytest.mark.parametrize(
        "owner,service,status",
        [
            # The executor overlays this per task, so a deployment where every
            # user brings their own key needs no instance-wide one.
            ("alice", "provider_keys", OK),
            # A row for a service that is not the native brain must not count.
            ("alice", "ntfy", FAIL),
            # A row left behind by a removed user is not a credential any
            # current user has.
            ("gone", "provider_keys", FAIL),
        ],
        ids=["own-native-key", "another-service", "unlisted-user"],
    )
    def test_a_per_user_secret(self, make_config, monkeypatch, tmp_path, owner, service, status):
        r = self._run(self._stored(make_config, monkeypatch, tmp_path, owner, service))
        assert r.status == status
        if status == OK:
            assert "1 user" in r.detail

    def test_a_stored_key_needs_the_store_key_to_be_readable(
        self, make_config, monkeypatch, tmp_path,
    ):
        """Without `ISTOTA_SECRET_KEY` no stored row can be decrypted, so
        counting one would report a credential the daemon cannot use."""
        config = self._stored(make_config, monkeypatch, tmp_path)
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        assert self._run(config).status == FAIL

    def test_a_missing_database_is_no_key_rather_than_a_traceback(
        self, make_config, monkeypatch, tmp_path,
    ):
        """And it must not *create* one on the way to finding out.

        `secrets_store.secret_exists` opens read-write and commits, so against
        an absent path it leaves a zero-byte database that a later read reports
        as `no such table` — which reads as corruption rather than absence.
        `check_framework_db` states the rule; this check now follows it.

        The sidecars are no longer part of that reason (ISSUE-458): a
        read-write open is the one that *removes* them, which is why
        `connect_read_only` uses one wherever there is nothing to recover.
        """
        from istota.config import UserConfig

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "k" * 40)
        root = tmp_path / "empty"
        root.mkdir()
        config = self._native(make_config)
        config.db_path = root / "absent.db"
        config.users = {"alice": UserConfig()}
        assert self._run(config).status == FAIL
        assert list(root.iterdir()) == []

    def test_it_opens_the_database_read_only(
        self, make_config, monkeypatch, tmp_path,
    ):
        """The mechanism, not a side effect of it.

        Asserted on the `sqlite3.connect` arguments because the observable
        outcomes are both weak: a WAL database already has its sidecars from
        `init_db`, so a before/after listing cannot see a read-write open, and
        the missing-file case is covered by an `exists()` guard that a partial
        revert would leave in place. Reverting to `secrets_store.secret_exists`
        — which connects read-write and commits — turns this red, because that
        helper's own connect carries no mode at all.

        **Which mode is not the assertion, since ISSUE-458.** The URI is
        `mode=ro` or `mode=rw` depending on whether the database has a hot
        journal, and this fixture's `db.init_db` leaves a connection open, so
        the read-only branch is the one taken here. What is pinned is that a
        mode is named at all — never the default `rwc`, which would create a
        missing database — and, on the read-write branch, that the write is
        withheld, since a revert dropping `PRAGMA query_only` would hand doctor
        a writable connection and satisfy a mode-only check.
        """
        import sqlite3

        config = self._stored(make_config, monkeypatch, tmp_path)

        opens: list[tuple[tuple, dict]] = []
        statements: list[str] = []
        real_connect = sqlite3.connect

        class _Recording(sqlite3.Connection):
            def execute(self, sql, *a, **kw):
                statements.append(str(sql))
                return super().execute(sql, *a, **kw)

        def _recording(*args, **kwargs):
            opens.append((args, kwargs))
            return real_connect(*args, factory=_Recording, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", _recording)
        r = self._run(config)

        assert r.status == OK
        assert opens, "the check reached no database at all"
        modes = set()
        for args, kwargs in opens:
            assert kwargs.get("uri") is True, (args, kwargs)
            target = str(args[0])
            assert "?mode=ro" in target or "?mode=rw" in target, (args, kwargs)
            modes.add("ro" if "?mode=ro" in target else "rw")
        if "rw" in modes:
            assert any(
                "query_only" in s.lower() for s in statements
            ), f"the write was never withheld: {statements}"

    @pytest.mark.parametrize(
        "brain_fields,status",
        [
            # The D11 case: the base kind is a CLI brain and native is reachable
            # only because a room may pin it.
            ({"room_selectable": ["native"]}, FAIL),
            ({}, SKIP),
            (None, SKIP),
        ],
        ids=["room-allowlists-native", "claude_code-without-allowlist", "default-config"],
    )
    def test_a_cli_base_kind(self, make_config, brain_fields, status):
        from istota.config import BrainConfig

        if brain_fields is None:
            config = make_config()
        else:
            config = make_config(brain=BrainConfig(kind="claude_code", **brain_fields))
        assert self._run(config).status == status


def _sqlite_with_table(db_path, ddl="CREATE TABLE t (a INTEGER)"):
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute(ddl)
    conn.commit()
    conn.close()
    return db_path


class TestFrameworkDb:
    def _run(self, make_config, db_path):
        return run_checks(make_config(db_path=db_path), only=("runtime.framework_db",))[0]

    def test_missing_db_warns(self, make_config, tmp_path):
        r = self._run(make_config, tmp_path / "absent.db")
        assert r.status == WARN
        assert r.remedy
        assert r.scope == DEPLOYMENT

    def test_clean_db_is_ok(self, make_config, tmp_path):
        r = self._run(make_config, _sqlite_with_table(tmp_path / "istota.db"))
        assert r.status == OK

    def test_a_zero_length_db_warns_rather_than_reading_clean(self, make_config, tmp_path):
        """SQLite treats a zero-length file as a valid empty database, so
        `quick_check` used to report `quick_check clean` about it (ISSUE-412)."""
        db_path = tmp_path / "istota.db"
        db_path.touch()
        r = self._run(make_config, db_path)
        assert r.status == WARN
        assert "0 bytes" in r.detail
        assert "no schema" in r.detail
        assert "quick_check clean" not in r.detail
        assert "istota init" in r.remedy

    def test_a_header_only_db_warns_too(self, make_config, tmp_path):
        """Size is only a proxy for "has a schema": an interrupted `istota init`
        or a bare `PRAGMA journal_mode=WAL` leaves a non-zero file with none."""
        import sqlite3

        db_path = tmp_path / "istota.db"
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        assert db_path.stat().st_size > 0, "this test needs a non-empty file"
        r = self._run(make_config, db_path)
        assert r.status == WARN
        assert "no schema" in r.detail
        assert "istota init" in r.remedy

    def test_unopenable_db_fails(self, make_config, tmp_path):
        db_path = tmp_path / "istota.db"
        db_path.write_bytes(b"this is definitely not a sqlite database")
        assert self._run(make_config, db_path).status == FAIL

    def test_does_not_repair(self, make_config, tmp_path, monkeypatch):
        """Doctor is a diagnostic. `check_db_health` owns the REINDEX."""
        from istota.maintenance import db_health

        db_path = _sqlite_with_table(tmp_path / "istota.db")

        def _fail(*args, **kwargs):
            raise AssertionError("doctor must not repair the database")

        monkeypatch.setattr(db_health, "reindex", _fail)
        monkeypatch.setattr(db_health, "check_and_repair", _fail)
        self._run(make_config, db_path)


class TestTaskFailureRate:
    """The recent-failure-rate query, lifted verbatim off the two hand-rolled
    probes in `heartbeat.py` and `commands.py`.

    Driven through the real `db` helpers against a `tmp_path` database rather
    than by patching the query: the predicate and the NULL coalescing are the
    whole subject, and a patched query would be asserting about the patch.
    """

    def _db(self, tmp_path, statuses):
        from istota import db

        db_path = tmp_path / "istota.db"
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            for status in statuses:
                task_id = db.create_task(conn, prompt="p", user_id="alice")
                db.update_task_status(conn, task_id, status)
        return db_path

    def _run(self, make_config, db_path):
        return run_checks(make_config(db_path=db_path), only=("runtime.task_failure_rate",))[0]

    @pytest.mark.parametrize(
        "statuses,status",
        [
            (["failed", "failed", "completed"], WARN),
            # `failed >= completed`, not `>`: one and one is the predicate.
            (["failed", "completed"], WARN),
            (["failed", "failed"], WARN),
            (["failed", "completed", "completed"], OK),
            (["completed", "completed"], OK),
            # `SUM` over no rows is NULL, not 0; a naive port raises here, on
            # the commonest deployment state.
            ([], OK),
        ],
        ids=["majority-failed", "boundary", "all-failed", "minority-failed", "none-failed", "empty-window"],
    )
    def test_the_rate(self, make_config, tmp_path, statuses, status):
        r = self._run(make_config, self._db(tmp_path, statuses))
        assert r.status == status
        # A symptom, not a broken deployment: it never fails the start-up
        # report or `istota doctor`'s exit code.
        assert exit_code([r]) == 0
        if status == WARN:
            assert r.remedy.strip()

    def test_the_warning_names_both_counts(self, make_config, tmp_path):
        r = self._run(make_config, self._db(tmp_path, ["failed", "failed", "completed"]))
        assert "2" in r.detail and "1" in r.detail

    def test_old_rows_are_outside_the_window(self, make_config, tmp_path):
        from istota import db

        db_path = self._db(tmp_path, ["failed", "failed"])
        with db.get_db(db_path) as conn:
            conn.execute("UPDATE tasks SET created_at = datetime('now', '-2 hours')")
        assert self._run(make_config, db_path).status == OK

    def test_skips_with_no_database(self, make_config, tmp_path):
        r = self._run(make_config, tmp_path / "absent.db")
        assert r.status == SKIP
        assert r.scope == DEPLOYMENT

    def test_fails_with_no_tasks_table(self, make_config, tmp_path):
        """`check_framework_db` never touches `tasks`, so a schema-less database
        passes it. This is where that surfaces."""
        db_path = _sqlite_with_table(tmp_path / "istota.db", "CREATE TABLE unrelated (a INTEGER)")
        r = self._run(make_config, db_path)
        assert r.status == FAIL
        assert "init" in r.remedy

    def test_a_corrupt_file_gets_the_restore_remedy_not_init(self, make_config, tmp_path):
        """The URI form opens lazily, so a non-database connects and raises on
        the first execute, in the branch a missing table lands in."""
        db_path = tmp_path / "istota.db"
        db_path.write_bytes(b"this is definitely not a sqlite database")
        r = self._run(make_config, db_path)
        assert r.status == FAIL
        assert "db_restore" in r.remedy
        assert "init" not in r.remedy

    def test_opens_the_database_without_writing_to_it(
        self, make_config, tmp_path, monkeypatch,
    ):
        """`sudo istota doctor` must not write to the database it inspects.

        Asserted on the URI, not a directory listing: `db.init_db` leaves a hot
        WAL here, so a listing is equal under every implementation. The
        no-strays and no-checkpoint guarantees belong to
        `tests/test_sqlite_util.py::TestConnectReadOnly`; this pins that the
        check goes through that helper. Either mode is accepted (ISSUE-458);
        never the default `rwc`, which would create a missing database.
        """
        import sqlite3

        seen = []
        real_connect = sqlite3.connect

        def _spy(target, *args, **kwargs):
            seen.append(target)
            return real_connect(target, *args, **kwargs)

        db_path = self._db(tmp_path, ["completed"])

        monkeypatch.setattr(sqlite3, "connect", _spy)
        assert self._run(make_config, db_path).status == OK
        assert seen, "the check opened no connection"
        assert all(
            str(t).startswith("file:")
            and ("?mode=ro" in str(t) or "?mode=rw" in str(t))
            for t in seen
        ), seen

    def test_is_not_live_or_deep(self):
        """It opens a file and spawns nothing, so it runs for every caller."""
        assert "runtime.task_failure_rate" not in doctor.LIVE_CHECKS
        assert "runtime.task_failure_rate" not in DEEP_CHECKS


class _ModelReached(BaseException):
    """Deliberately not an ``Exception``: both `check_model_execution` and
    `run_checks` catch `Exception` and turn it into a FAIL result, so a sentinel
    raising `AssertionError` would be swallowed twice over."""


#: Captured before any test can patch it, so the stand-in below can delegate.
_REAL_SUBPROCESS_RUN = subprocess.run


class _NoModel:
    """A stand-in that fails the test if the *model probe* runs.

    The probe goes through ``istota.brain.make_brain`` and the brain, so
    :meth:`install` replaces that factory, which raises on any call. It also
    replaces ``subprocess.run``, discriminating on the probe's own marker
    rather than refusing everything, because `runtime.model_cli` and the forge
    checks all spawn a real `--version` in a whole-registry run.
    """

    def __init__(self):
        self.calls = []

    def install(self, mp):
        import istota.brain as brain_mod

        mp.setattr(subprocess, "run", self)
        mp.setattr(brain_mod, "make_brain", self.make_brain)
        return self

    def make_brain(self, *args, **kwargs):
        self.calls.append(("make_brain", args))
        raise _ModelReached("a test built a brain for the model probe")

    def __call__(self, cmd, *args, **kwargs):
        if any(_MODEL_MARKER in str(part) for part in (cmd or ())):
            self.calls.append(cmd)
            raise _ModelReached("a test reached a real model invocation")
        return _REAL_SUBPROCESS_RUN(cmd, *args, **kwargs)


class _ProbeBrain:
    """The brain the probe builds, answering from a canned result and keeping
    the request. ``kind`` is ``claude_code``, so the probe builds a harness."""

    kind = "claude_code"

    def __init__(self, result=None, raises=None):
        self.result = result
        self.raises = raises
        self.requests = []

    def execute(self, req):
        from istota.brain import BrainResult

        self.requests.append(req)
        if self.raises is not None:
            raise self.raises
        if self.result is not None:
            return self.result
        trace = json.dumps([
            {"type": "tool", "text": "Bash", "raw": f"echo {_MODEL_MARKER}"},
            {"type": "text", "text": _MODEL_MARKER},
        ])
        return BrainResult(
            success=True, result_text=f"{_MODEL_MARKER}\n", execution_trace=trace,
        )


class TestModelExecution:
    """The live `claude -p` probe, on the tool harness.

    Every case replaces `make_brain` and asserts the stand-in was the one
    invoked, so no case can bill the account by accident.
    """

    def _config(self, make_config, make_user_config, **overrides):
        fields = {"users": {"alice": make_user_config()}, "admin_users": {"alice"}}
        fields.update(overrides)
        return make_config(**fields)

    def _stub(self, monkeypatch, brain=None):
        import istota.brain as brain_mod

        brain = brain or _ProbeBrain()
        monkeypatch.setattr(brain_mod, "make_brain", lambda cfg: brain)
        return brain

    def _unsandboxed(self, monkeypatch):
        """Pin the wrap off, so a Linux host and a macOS host answer alike."""
        from istota import executor

        monkeypatch.setattr(executor, "effective_sandboxing", lambda config: False)

    def _sandboxed(self, monkeypatch, wrap=lambda cmd, *a, **kw: list(cmd)):
        from istota import executor

        monkeypatch.setattr(executor, "effective_sandboxing", lambda config: True)
        monkeypatch.setattr(executor, "build_bwrap_cmd", wrap)

    def _run(self, config, **kwargs):
        kwargs.setdefault("live", True)
        return run_checks(config, only=("runtime.model_execution",), **kwargs)[0]

    def test_skips_under_probe_false_even_when_live(
        self, make_config, make_user_config, monkeypatch
    ):
        """The no-spawn constraint at the top of doctor.py is unconditional,
        and this is the most expensive possible way to violate it."""
        sentinel = _NoModel().install(monkeypatch)
        r = self._run(self._config(make_config, make_user_config), probe=False)
        assert r.status == SKIP
        assert sentinel.calls == []

    def test_skips_on_a_native_brain(self, make_config, make_user_config, monkeypatch):
        from istota.config import BrainConfig

        sentinel = _NoModel().install(monkeypatch)
        r = self._run(self._config(make_config, make_user_config, brain=BrainConfig(kind="native")))
        assert r.status == SKIP
        assert "native" in r.detail
        assert sentinel.calls == []

    def test_skips_with_no_user_to_run_as(self, make_config, monkeypatch):
        sentinel = _NoModel().install(monkeypatch)
        r = self._run(make_config())
        assert r.status == SKIP
        assert "user" in r.detail
        assert r.scope == DEPLOYMENT
        # A scope assertion is true of the FAIL a swallowed sentinel would
        # produce as well, so it cannot stand alone on this check.
        assert sentinel.calls == []

    def test_ok_when_bash_echoed_the_marker(self, make_config, make_user_config, monkeypatch):
        self._unsandboxed(monkeypatch)
        brain = self._stub(monkeypatch)
        r = self._run(self._config(make_config, make_user_config))
        assert r.status == OK, r.detail
        assert "through Bash" in r.detail
        assert len(brain.requests) == 1

    def test_the_request_is_a_harness_run_granting_bash_only(
        self, make_config, make_user_config, monkeypatch
    ):
        """The CLI runs on the tool harness, so its one tool is the tool
        server's Bash. The harness root is a private temporary directory, never
        `{temp_dir}/.harness`, which a `sudo istota doctor` would leave
        root-owned."""
        self._unsandboxed(monkeypatch)
        brain = self._stub(monkeypatch)
        config = self._config(make_config, make_user_config)
        self._run(config)

        req = brain.requests[0]
        assert req.allowed_tools == ["Bash"]
        assert _MODEL_MARKER in req.prompt
        assert req.timeout_seconds == doctor.MODEL_PROBE_TIMEOUT
        assert req.harness is not None
        assert req.harness.cli_env["MCP_TOOL_TIMEOUT"] == str(
            (doctor.MODEL_PROBE_TIMEOUT + 30) * 1000
        )
        assert not str(req.harness.harness_root).startswith(str(config.temp_dir))
        assert not (Path(config.temp_dir) / ".harness").exists()
        assert not req.harness.harness_root.exists(), "the scratch root outlived the probe"
        # Unwrapped, so no roots: the harness reads roots with no wrap as a
        # sandboxed shape missing its wrap, and refuses.
        assert req.fs_read_roots is None and req.fs_write_roots is None
        assert req.tool_server_wrap is None

    def test_an_answer_without_a_bash_call_fails(
        self, make_config, make_user_config, monkeypatch
    ):
        """"Through Bash" is the claim, so the marker in the text alone is not
        enough: a model that writes it without running anything has not shown
        that the tool server works."""
        from istota.brain import BrainResult

        self._unsandboxed(monkeypatch)
        self._stub(monkeypatch, _ProbeBrain(BrainResult(
            success=True, result_text=_MODEL_MARKER, execution_trace="[]",
        )))
        r = self._run(self._config(make_config, make_user_config))
        assert r.status == FAIL
        assert "without running it through Bash" in r.detail
        assert r.remedy.strip()

    @pytest.mark.parametrize(
        "result_kw,named",
        [
            # The excerpt is what makes the finding actionable; without
            # asserting it the `observed` chain could return "" and pass.
            ({"success": False, "result_text": "boom", "stop_reason": "error"}, ("boom", "error")),
            ({"success": True, "result_text": "something else"}, ("something else", "completed")),
            ({"success": False, "result_text": ""}, ("no output",)),
            ({"success": False, "result_text": "", "stop_reason": "timeout"}, ("timed out",)),
        ],
        ids=["error", "wrong-output", "no-output", "timeout"],
    )
    def test_fails_and_says_why(
        self, make_config, make_user_config, monkeypatch, result_kw, named
    ):
        from istota.brain import BrainResult

        self._unsandboxed(monkeypatch)
        brain = self._stub(monkeypatch, _ProbeBrain(BrainResult(**result_kw)))
        r = self._run(self._config(make_config, make_user_config))
        assert r.status == FAIL
        assert r.remedy.strip()
        assert brain.requests
        for text in named:
            assert text in r.detail

    def test_a_brain_that_raises_fails(self, make_config, make_user_config, monkeypatch):
        self._unsandboxed(monkeypatch)
        self._stub(monkeypatch, _ProbeBrain(raises=FileNotFoundError("no claude")))
        r = self._run(self._config(make_config, make_user_config))
        assert r.status == FAIL
        assert "FileNotFoundError" in r.detail

    def test_the_detail_bounds_a_long_answer(self, make_config, make_user_config, monkeypatch):
        """A brain's answer is unbounded; a rendered check line is not."""
        from istota.brain import BrainResult

        self._unsandboxed(monkeypatch)
        self._stub(monkeypatch, _ProbeBrain(BrainResult(
            success=False, result_text="x " * 5000, stop_reason="error",
        )))
        r = self._run(self._config(make_config, make_user_config))
        assert len(r.detail) < 400, len(r.detail)

    @pytest.mark.parametrize(
        "users,admins,expected",
        [
            # The probe answers about the deployment, so which user it ran as
            # belongs in the detail.
            (("alice", "bob"), {"bob"}, "bob"),
            # An empty `admin_users` means everyone is admin, so it names
            # nobody and the user list decides.
            (("alice",), set(), "alice"),
            # With several admins it must still run in an admin's sandbox
            # shape; the first configured user here is a non-admin.
            (("alice", "bob", "carol"), {"bob", "carol"}, "bob"),
            # `admin_users` comes from /etc/istota/admins and has no relation
            # to `config.users`; an admin with nothing behind it would get a
            # namespace around a workspace that does not exist.
            (("alice",), {"ghost"}, "alice"),
        ],
        ids=["single-admin", "everyone-admin", "admin-who-is-a-user", "admin-with-no-user-config"],
    )
    def test_which_user_it_runs_as(
        self, make_config, make_user_config, monkeypatch, users, admins, expected
    ):
        self._unsandboxed(monkeypatch)
        self._stub(monkeypatch)
        config = self._config(
            make_config, make_user_config,
            users={u: make_user_config() for u in users}, admin_users=admins,
        )
        assert expected in self._run(config).detail

    def test_refuses_rather_than_creating_the_per_user_temp_dir(
        self, make_config, make_user_config, monkeypatch
    ):
        """Created by `sudo istota doctor`, this directory would be root-owned,
        and every later task binds it read-write and cannot write to it."""
        from istota import executor

        monkeypatch.setattr(executor, "effective_sandboxing", lambda config: True)
        sentinel = _NoModel().install(monkeypatch)
        config = self._config(make_config, make_user_config)
        user_temp = Path(config.temp_dir) / "alice"
        assert not user_temp.exists()

        r = self._run(config)

        assert r.status == SKIP
        assert not user_temp.exists(), "the check created the directory it was asked about"
        assert sentinel.calls == []

    def test_reads_user_resources_without_writing(
        self, make_config, make_user_config, monkeypatch
    ):
        """`db.get_db` connects read-write and *commits*; this must not, nor
        create a missing database (ISSUE-458 dropped the sidecar reason)."""
        import sqlite3

        from istota import db

        seen = []
        real_connect = sqlite3.connect

        def _spy(target, *args, **kwargs):
            seen.append(str(target))
            return real_connect(target, *args, **kwargs)

        config = self._config(make_config, make_user_config)
        db.init_db(Path(config.db_path))
        (Path(config.temp_dir) / "alice").mkdir(parents=True)

        self._sandboxed(monkeypatch)
        self._stub(monkeypatch)
        monkeypatch.setattr(sqlite3, "connect", _spy)

        assert self._run(config).status == OK
        assert seen, "the resource lookup opened no connection"
        assert all(("?mode=ro" in t or "?mode=rw" in t) for t in seen), seen

    def test_an_absent_database_yields_no_resources_and_creates_nothing(
        self, make_config, make_user_config, monkeypatch
    ):
        """The one read-only call site with no `exists()` guard: it relies on
        `connect_read_only` naming a mode rather than defaulting to `rwc`, so a
        missing database raises and its bare `except` returns `[]`."""
        config = self._config(make_config, make_user_config)
        db_path = Path(config.db_path)
        assert not db_path.exists()
        (Path(config.temp_dir) / "alice").mkdir(parents=True)
        self._sandboxed(monkeypatch)
        self._stub(monkeypatch)

        assert doctor._read_user_resources(config, "alice") == []
        assert not db_path.exists(), "the check created the database it was reading"

    def test_a_wrapped_probe_binds_a_private_control_dir_and_removes_it(
        self, make_config, make_user_config, monkeypatch
    ):
        """The CLI-spawned tool server reads its hello and gate from a control
        dir the namespace binds read-only (#862). The probe's is inside its
        private scratch directory rather than under `{temp_dir}/.control`,
        which a `sudo istota doctor` would leave root-owned."""
        import stat as stat_mod

        seen = []

        def _wrap(cmd, *args, extra_ro_binds=None, **kwargs):
            seen.append(list(extra_ro_binds or ()))
            return list(cmd)

        class _Looking(_ProbeBrain):
            def execute(self, req):
                control = req.harness.control_dir
                req.tool_server_wrap(["tool-server"])
                self.control = (control, control.is_dir(),
                                stat_mod.S_IMODE(control.stat().st_mode))
                return super().execute(req)

        config = self._config(make_config, make_user_config)
        (Path(config.temp_dir) / "alice").mkdir(parents=True)
        self._sandboxed(monkeypatch, wrap=_wrap)
        brain = self._stub(monkeypatch, _Looking())

        assert self._run(config).status == OK

        control, existed, mode = brain.control
        assert existed and mode == 0o700
        assert seen and all(binds == [control] for binds in seen)
        assert not str(control).startswith(str(config.temp_dir))
        assert not (Path(config.temp_dir) / ".control").exists()
        assert not control.exists(), "the control dir outlived the probe"

    def test_wraps_under_effective_sandboxing_not_the_flag(
        self, make_config, make_user_config, monkeypatch
    ):
        """On a shape where `sandbox_enabled` is true and no namespace can be
        created, a wrap dies for a reason that is not the model's."""
        from istota import executor

        def _must_not_wrap(*args, **kwargs):
            raise AssertionError("wrapped a probe on a deployment with no sandbox")

        monkeypatch.setattr(executor, "effective_sandboxing", lambda config: False)
        monkeypatch.setattr(executor, "build_bwrap_cmd", _must_not_wrap)
        brain = self._stub(monkeypatch)
        assert self._run(self._config(make_config, make_user_config)).status == OK
        assert brain.requests[0].tool_server_wrap is None

    def test_wraps_the_tool_server_natively_when_the_sandbox_is_effective(
        self, make_config, make_user_config, monkeypatch
    ):
        """The NATIVE wrap goes round the tool server, never CLAUDE round the
        CLI, and the roots and cwd are the per-user temp dir it binds."""
        from istota.executor import SandboxProfile

        seen = {}

        def _wrap(cmd, config, task, is_admin, user_resources, user_temp_dir, *a, **kw):
            seen["profile"] = kw.get("profile")
            seen["task"] = task
            seen["user_temp_dir"] = user_temp_dir
            return ["bwrap", "--", *cmd]

        self._sandboxed(monkeypatch, _wrap)
        brain = self._stub(monkeypatch)
        config = self._config(make_config, make_user_config)
        # The check refuses to create this itself; the daemon owns that.
        user_temp = Path(config.temp_dir) / "alice"
        user_temp.mkdir(parents=True)
        assert self._run(config).status == OK

        req = brain.requests[0]
        assert req.tool_server_wrap(["tool-server"]) == ["bwrap", "--", "tool-server"]
        assert seen["profile"] == SandboxProfile.NATIVE
        assert seen["task"].user_id == "alice"
        assert seen["user_temp_dir"] == user_temp
        assert req.cwd == user_temp
        assert req.fs_read_roots == req.fs_write_roots == [user_temp]

    def test_env_comes_from_build_model_cli_env(
        self, make_config, make_user_config, monkeypatch
    ):
        """A daemon-side model call with no task behind it: its env is that
        function's business, not `os.environ`'s. Both the tool server's env and
        the CLI's harness env are built on it."""
        from istota import executor

        self._unsandboxed(monkeypatch)
        monkeypatch.setattr(executor, "build_model_cli_env", lambda config: {"MARKER": "1"})
        brain = self._stub(monkeypatch)
        self._run(self._config(make_config, make_user_config))
        req = brain.requests[0]
        assert req.env == {"MARKER": "1"}
        assert req.harness.cli_env["MARKER"] == "1"

    def test_the_probe_runs_through_the_real_harness(
        self, make_config, make_user_config, monkeypatch, tmp_path
    ):
        """Through the real seam: the real `ClaudeCodeBrain`, with
        `tests/support/fake_claude_cli.py` on PATH as `claude`, which starts the
        real adapter, so the Bash call goes adapter, bridge, dispatcher, tool
        server. The control is the same run with the call left out of the
        plan, which the probe must not read as a pass."""
        fake_cli = Path(__file__).parent / "support" / "fake_claude_cli.py"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "claude"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_cli}" "$@"\n')
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
        self._unsandboxed(monkeypatch)
        config = self._config(make_config, make_user_config)
        config.security.passthrough_env_vars = [
            *config.security.passthrough_env_vars, "FAKE_CLAUDE_PLAN",
        ]

        def _probe(calls):
            plan = tmp_path / f"plan-{len(calls)}.json"
            plan.write_text(json.dumps({"calls": calls}))
            monkeypatch.setenv("FAKE_CLAUDE_PLAN", str(plan))
            return self._run(config)

        ran = _probe([{"name": "Bash", "args": {
            "command": f"echo {_MODEL_MARKER}", "description": "probe",
        }}])
        assert ran.status == OK, ran.detail
        idle = _probe([])
        assert idle.status == FAIL, idle.detail
        assert not (Path(config.temp_dir) / ".harness").exists()


class TestLiveChecks:
    """The second opt-in axis. `DEEP_CHECKS` means "spawns a namespace";
    `LIVE_CHECKS` means "costs money", and no caller wants one flag for both."""

    def test_the_two_axes_are_disjoint(self):
        assert not (doctor.LIVE_CHECKS & DEEP_CHECKS)

    def test_the_sentinel_matches_the_probes_own_marker(self):
        """`_NoModel` discriminates on this string. A rename in doctor.py that
        did not reach here would disarm every guard in this file at once."""
        assert doctor._MODEL_PROBE_MARKER == _MODEL_MARKER

    def test_deep_checks_is_exactly_the_mask_probe_and_the_plugin_imports(self):
        """The daemon's deep run (`scheduler.check_doctor_request`) is sized
        for one namespace spawn plus one import child per skill plugin."""
        assert DEEP_CHECKS == frozenset({"sandbox.masks", "skills.plugin_imports"})

    @pytest.mark.parametrize(
        "flags,present,absent",
        [
            ({"deep": True}, None, "runtime.model_execution"),
            ({"live": True}, "runtime.model_execution", "sandbox.masks"),
        ],
        ids=["deep-selects-no-live-check", "live-selects-it-and-not-deep"],
    )
    def test_each_flag_selects_only_its_own_axis(self, make_config, monkeypatch, flags, present, absent):
        _NoModel().install(monkeypatch)
        names = {r.name for r in run_checks(make_config(), **flags)}
        assert absent not in names
        if present:
            assert present in names

    def test_live_filters_before_invoking(self, make_config, tmp_path, monkeypatch):
        """A live check discarded after the fact is a live check that already
        billed. Same shape as `test_only_selects_before_invoking`."""
        called = []

        def _explodes(config, probe):
            called.append(1)
            raise AssertionError("a live check must not run without live=True")

        monkeypatch.setattr(
            doctor,
            "CHECKS",
            (("runtime.platform", doctor.check_platform), ("live.check", _explodes)),
        )
        monkeypatch.setattr(doctor, "LIVE_CHECKS", frozenset({"live.check"}))
        monkeypatch.setitem(doctor.CHECK_SCOPES, "live.check", DEPLOYMENT)
        results = run_checks(make_config(), deep=True)
        assert called == []
        assert [r.name for r in results] == ["runtime.platform"]


class TestWritableDirs:
    def test_writable_dirs_are_ok_one_result_per_directory(self, make_config, tmp_path):
        results = run_checks(make_config(), only=("runtime.writable_dirs",))
        assert all(r.status == OK for r in results), [
            (r.name, r.status, r.detail) for r in results if r.status != OK
        ]
        names = {r.name for r in results}
        assert "runtime.writable_dirs.temp_dir" in names
        assert "runtime.writable_dirs.module_db_root" in names

    @pytest.mark.requires_dac
    def test_unwritable_dir_fails(self, make_config, tmp_path):
        if sys.platform == "win32":  # pragma: no cover
            pytest.skip("posix permissions")
        temp = tmp_path / "locked"
        temp.mkdir()
        temp.chmod(0o500)
        try:
            config = make_config(temp_dir=temp)
            results = _by_name(run_checks(config, only=("runtime.writable_dirs",)))
            assert results["runtime.writable_dirs.temp_dir"].status == FAIL
        finally:
            temp.chmod(0o700)


class TestTheMountsRc:
    """#939. `nextcloud.rclone_rc`: the mount's rc answers, takes the
    password, and refuses a caller without it. The rc is replaced at
    `rclone_rc.call`; `tests/test_rclone_rc.py` holds that against a socket."""

    NAME = "nextcloud.rclone_rc"

    @pytest.fixture
    def mounted(self, make_config, monkeypatch):
        from istota.config import NextcloudConfig
        from istota.nextcloud import rclone_rc

        for marker in doctor._NON_DAEMON_ENV_MARKERS:
            monkeypatch.delenv(marker, raising=False)
        monkeypatch.setenv(rclone_rc.RC_ENV_VAR, "1")
        return make_config(nextcloud=NextcloudConfig(url="https://cloud.example"))

    def _answers(self, monkeypatch, authenticated, anonymous):
        from istota.nextcloud import rclone_rc

        def call(command, params=None, *, authenticate=True, **kwargs):
            assert command == "rc/noop"
            return authenticated if authenticate else anonymous

        monkeypatch.setattr(rclone_rc, "call", call)

    def _result(self, config, probe=True):
        return run_checks(config, only=(self.NAME,), probe=probe)[0]

    def test_ok_when_it_takes_the_password_and_refuses_without(self, mounted, monkeypatch):
        from istota.nextcloud.rclone_rc import RcResult

        self._answers(monkeypatch, RcResult(True, body={}), RcResult(False, "unauthorized"))
        assert self._result(mounted).status == OK

    def test_an_rc_answering_without_a_password_fails(self, mounted, monkeypatch):
        from istota.nextcloud.rclone_rc import RcResult

        self._answers(monkeypatch, RcResult(True, body={}), RcResult(True, body={}))
        r = self._result(mounted)
        assert r.status == FAIL and "without a password" in r.detail

    def test_a_refused_password_fails(self, mounted, monkeypatch):
        from istota.nextcloud.rclone_rc import RcResult

        self._answers(monkeypatch, RcResult(False, "unauthorized"), RcResult(False, "unauthorized"))
        r = self._result(mounted)
        assert r.status == FAIL and "restart" in r.remedy

    def test_an_rc_that_does_not_answer_warns(self, mounted, monkeypatch):
        from istota.nextcloud.rclone_rc import RcResult

        self._answers(monkeypatch, RcResult(False, "unreachable"), RcResult(False, "unreachable"))
        assert self._result(mounted).status == WARN

    def test_not_bound_in_warns(self, mounted, monkeypatch):
        from istota.nextcloud import rclone_rc

        monkeypatch.delenv(rclone_rc.RC_ENV_VAR)
        r = self._result(mounted)
        assert r.status == WARN and "ten minutes" in r.detail

    def test_skips_without_the_nextcloud_mount(self, make_config):
        assert self._result(make_config()).status == SKIP

    def test_skips_without_a_probe(self, mounted, monkeypatch):
        def call(*args, **kwargs):
            raise AssertionError("no probe means no socket")

        from istota.nextcloud import rclone_rc
        monkeypatch.setattr(rclone_rc, "call", call)
        assert self._result(mounted, probe=False).status == SKIP

    def test_skips_in_a_task(self, mounted, monkeypatch):
        monkeypatch.setenv("ISTOTA_TASK_ID", "7")
        assert self._result(mounted).status == SKIP


class TestMountLiveness:
    @staticmethod
    def _nextcloud_backed(make_config, **overrides):
        from istota.config import NextcloudConfig

        return make_config(
            nextcloud=NextcloudConfig(url="https://cloud.example"), **overrides
        )

    @pytest.mark.parametrize("url", ["", "https://cloud.example"], ids=["local", "nextcloud-url"])
    def test_skips_when_no_mount_configured(self, make_config, url):
        from istota.config import NextcloudConfig

        config = make_config(nextcloud=NextcloudConfig(url=url), workspace_mount_path=None)
        r = run_checks(config, only=("runtime.mount_liveness",))[0]
        assert r.status == SKIP

    def test_configured_but_not_mounted_fails_without_nextcloud_url(
        self, make_config, tmp_path, monkeypatch,
    ):
        # `make_config` points workspace_mount_path at a plain tmp_path dir,
        # which is on the same filesystem as its parent and so is not a mount.
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        config = make_config()
        assert config.storage_is_nextcloud is False
        r = run_checks(config, only=("runtime.mount_liveness",))[0]
        assert r.status == FAIL
        assert "not a mount point" in r.detail
        assert r.remedy

    def test_a_real_mount_is_ok(self, make_config, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.os.path, "ismount", lambda p: True)
        config = self._nextcloud_backed(make_config)
        r = run_checks(config, only=("runtime.mount_liveness",))[0]
        assert r.status == OK

    def test_a_mount_nothing_vouches_for_fails(self, make_config, tmp_path, monkeypatch):
        """config.toml names a workspace mount and the stack passes no type for
        it (host.env STORAGE=local): a bind of a plain host directory is a mount
        point too, so `ismount` alone reads it as the workspace."""
        monkeypatch.setattr(doctor.os.path, "ismount", lambda p: True)
        monkeypatch.delenv("ISTOTA_WORKSPACE_FSTYPE", raising=False)
        r = run_checks(make_config(), only=("runtime.mount_liveness",))[0]
        assert r.status == FAIL
        assert str(tmp_path / "mount") in r.detail
        assert "ISTOTA_WORKSPACE_FSTYPE" in r.detail
        assert r.remedy

    def test_a_mount_whose_type_is_declared_is_ok(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.os.path, "ismount", lambda p: True)
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        monkeypatch.delenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", raising=False)
        r = run_checks(make_config(), only=("runtime.mount_liveness",))[0]
        assert r.status == OK

    def test_a_host_folder_without_its_marker_fails(self, make_config, tmp_path, monkeypatch):
        """The folder shared into the local VM went away under a running stack:
        the mount point stays a mount of the same type, and only the marker
        says the folder is not the workspace any more (row L1)."""
        monkeypatch.setattr(doctor.os.path, "ismount", lambda p: True)
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        monkeypatch.setenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", "1")
        config = make_config()
        r = run_checks(config, only=("runtime.mount_liveness",))[0]
        assert r.status == FAIL
        assert ".istota-workspace" in r.detail
        assert str(tmp_path / "mount") in r.detail
        assert r.remedy

    def test_a_host_folder_with_its_marker_is_ok(self, make_config, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.os.path, "ismount", lambda p: True)
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        monkeypatch.setenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", "1")
        (tmp_path / "mount" / ".istota-workspace").parent.mkdir(exist_ok=True)
        (tmp_path / "mount" / ".istota-workspace").write_text("")
        r = run_checks(make_config(), only=("runtime.mount_liveness",))[0]
        assert r.status == OK

    def test_a_mount_that_needs_no_marker_is_not_asked_for_one(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.os.path, "ismount", lambda p: True)
        monkeypatch.delenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", raising=False)
        r = run_checks(self._nextcloud_backed(make_config), only=("runtime.mount_liveness",))[0]
        assert r.status == OK


class TestWorkspaceXattr:
    """#694: the rclone workspace mount answered listxattr on files with EIO,
    and every copy2 / `cp -a` out of the workspace failed with it."""

    @staticmethod
    def _mounted(make_config, tmp_path, monkeypatch):
        (tmp_path / "mount" / "Users" / "alice").mkdir(parents=True, exist_ok=True)
        (tmp_path / "mount" / "Users" / "alice" / "notes.md").write_text("x")
        monkeypatch.setattr(doctor.os.path, "ismount", lambda p: True)
        return make_config()

    @staticmethod
    def _listxattr_raises(monkeypatch, err):
        """Files answer `err`; directories answer ENOTSUP, as the mount's did."""
        import errno as _errno

        def _raise(path, *a, **kw):
            code = err if os.path.isfile(path) else _errno.ENOTSUP
            raise OSError(code, os.strerror(code), str(path))

        # raising=False: macOS has no os.listxattr, and the check is the same there.
        monkeypatch.setattr(doctor.os, "listxattr", _raise, raising=False)
        return _errno

    def test_eio_warns(self, make_config, tmp_path, monkeypatch):
        import errno as _errno

        config = self._mounted(make_config, tmp_path, monkeypatch)
        self._listxattr_raises(monkeypatch, _errno.EIO)
        r = run_checks(config, only=("runtime.workspace_xattr",))[0]
        assert r.status == WARN
        assert "EIO" in r.detail
        assert r.remedy

    @pytest.mark.parametrize("name", ["ENOTSUP", "ENODATA"])
    def test_a_clean_refusal_is_ok(self, make_config, tmp_path, monkeypatch, name):
        import errno as _errno

        config = self._mounted(make_config, tmp_path, monkeypatch)
        self._listxattr_raises(monkeypatch, getattr(_errno, name))
        r = run_checks(config, only=("runtime.workspace_xattr",))[0]
        assert r.status == OK, r.detail

    def test_a_wide_channels_directory_does_not_hide_the_users(self, make_config, tmp_path, monkeypatch):
        """Channels/ sorts first and can hold hundreds of directories with no
        file at their top; the walk's bound must not run out on them."""
        import errno as _errno

        config = self._mounted(make_config, tmp_path, monkeypatch)
        for i in range(doctor._XATTR_PROBE_ENTRIES + 10):
            (tmp_path / "mount" / "Channels" / f"room{i:04d}").mkdir(parents=True)
        self._listxattr_raises(monkeypatch, _errno.EIO)
        r = run_checks(config, only=("runtime.workspace_xattr",))[0]
        assert r.status == WARN, r.detail

    def test_skips_without_a_mount(self, make_config):
        r = run_checks(make_config(workspace_mount_path=None), only=("runtime.workspace_xattr",))[0]
        assert r.status == SKIP

    def test_skips_where_listxattr_does_not_exist(self, make_config, tmp_path, monkeypatch):
        config = self._mounted(make_config, tmp_path, monkeypatch)
        monkeypatch.delattr(doctor.os, "listxattr", raising=False)
        r = run_checks(config, only=("runtime.workspace_xattr",))[0]
        assert r.status == SKIP

    def test_skips_and_touches_nothing_without_probe(self, make_config, tmp_path, monkeypatch):
        config = self._mounted(make_config, tmp_path, monkeypatch)
        calls = []
        # Scoped to the call: the autouse fixtures hold `monkeypatch` from
        # before `tmp_path`, and the tmp_path teardown's rmtree needs scandir.
        with monkeypatch.context() as m:
            m.setattr(doctor.os, "scandir", lambda *a: calls.append(a))
            r = run_checks(config, only=("runtime.workspace_xattr",), probe=False)[0]
        assert r.status == SKIP
        assert calls == []


class TestEgressHold:
    """`runtime.egress_hold`: `istota-stack hold`'s table is on the host, so the
    daemon learns of it from ISTOTA_EGRESS_HOLD (#946)."""

    def test_held_warns_and_names_the_way_out(self, make_config, monkeypatch):
        monkeypatch.setenv("ISTOTA_EGRESS_HOLD", "1")
        result = run_checks(make_config(), only=("runtime.egress_hold",))[0]
        assert result.status == WARN
        assert "name resolution" in result.detail
        assert "istota-stack hold off" in result.remedy

    @pytest.mark.parametrize("value", [None, "", "0"])
    def test_not_held_is_ok(self, make_config, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("ISTOTA_EGRESS_HOLD", raising=False)
        else:
            monkeypatch.setenv("ISTOTA_EGRESS_HOLD", value)
        assert run_checks(make_config(), only=("runtime.egress_hold",))[0].status == OK

    def test_the_daemon_is_told(self):
        """The compose file passes the variable istota-stack exports."""
        import yaml

        doc = yaml.safe_load((Path(__file__).resolve().parent.parent / "docker" / "docker-compose.yml").read_text())
        assert doc["services"]["daemon"]["environment"]["ISTOTA_EGRESS_HOLD"] == "${ISTOTA_EGRESS_HOLD:-}"


class TestEgressRules:
    """`runtime.egress_rules`: the VM's egress unit, which `istota-stack` vouches for."""

    @pytest.mark.parametrize("value,status", [("1", OK), ("0", FAIL), ("", SKIP), (None, SKIP)])
    def test_what_istota_stack_said(self, make_config, monkeypatch, value, status):
        if value is None:
            monkeypatch.delenv("ISTOTA_EGRESS_RULES", raising=False)
        else:
            monkeypatch.setenv("ISTOTA_EGRESS_RULES", value)
        result = run_checks(make_config(), only=("runtime.egress_rules",))[0]
        assert result.status == status
        if status == FAIL:
            assert "browser" in result.detail
            assert "istota-devbox-egress" in result.remedy and "istota-stack up" in result.remedy

    def test_the_daemon_is_told(self):
        import yaml

        doc = yaml.safe_load((Path(__file__).resolve().parent.parent / "docker" / "docker-compose.yml").read_text())
        assert doc["services"]["daemon"]["environment"]["ISTOTA_EGRESS_RULES"] == "${ISTOTA_EGRESS_RULES:-}"

    def test_invalid_local_network_settings_are_named(self, make_config, monkeypatch):
        monkeypatch.setenv("ISTOTA_EGRESS_RULES", "private")
        result = run_checks(make_config(), only=("runtime.egress_rules",))[0]
        assert result.status == FAIL
        assert "HOST_PRIVATE_ALLOW" in result.detail and "browser" not in result.detail
        assert "journalctl -u istota-devbox-egress" in result.remedy


class TestVpn:
    """`runtime.vpn`: the settings, the keys `istota-stack` vouches for, and the
    exit read through the proxy against the one read directly."""

    HOME = Reading(Exit("192.0.2.1", "Helsinki", "Finland"))
    WARSAW = Reading(Exit("198.51.100.7", "Warsaw", "Poland", "Example Hosting", "pl-waw-wg-101"))
    DOWN = Reading(None, "no_tunnel")

    @pytest.fixture
    def check(self, make_config, monkeypatch):
        monkeypatch.setenv("ISTOTA_VPN_KEY_SET", "1")
        for name in ("ISTOTA_VPN_PRESHARED_KEY_SET", "ISTOTA_EGRESS_HOLD", "ISTOTA_TASK_ID", "ISTOTA_SANDBOXED"):
            monkeypatch.delenv(name, raising=False)

        def run(*, through=self.WARSAW, direct=self.HOME, probe=True, by_exit=None, **settings):
            def read(proxy=None, *, route=None):
                if route is not None:
                    assert not route.follows_state and route.proxy == vpn_route.VPN_PROXY
                    ((_every_host, name),) = route.host_exits
                    return by_exit[name]
                answer = direct if proxy is None else through
                assert answer is not None, "nothing should be asked"
                return answer

            monkeypatch.setattr("istota.sandbox.vpn_exit.read_exit", read)
            config = make_config()
            config.vpn = VpnConfig(**{
                "enabled": True, "provider": "mullvad", "hosts": ["example.com"],
                "countries": ["Poland"], "address": "10.64.0.2/32", **settings,
            })
            (result,) = run_checks(config, only=("runtime.vpn",), probe=probe)
            assert result.status in (OK, SKIP) or result.remedy
            return result

        return run

    def test_off_is_ok_and_asks_nothing(self, check):
        assert check(enabled=False, through=None, direct=None).status == OK

    def test_a_vpn_that_nothing_uses_is_a_warning_and_asks_nothing(self, check):
        """A dead tunnel that nothing uses fails no read, so it must not page anybody."""
        result = check(uses=[], through=None, direct=None)
        assert result.status == WARN and "every website is read directly" in result.detail
        assert "uses" in result.remedy
        assert check(uses=["feeds"]).status == OK

    def test_a_working_exit_is_a_sentence(self, check):
        result = check()
        assert (result.status, result.detail) == (
            OK, "the VPN's exit is 198.51.100.7 in Warsaw, Poland, through the relay pl-waw-wg-101")

    def test_an_answer_with_only_an_address(self, check):
        result = check(through=Reading(Exit("198.51.100.7")))
        assert result.status == OK
        assert "198.51.100.7, whose city and country were not reported" in result.detail

    def test_the_same_address_both_ways_fails(self, check):
        result = check(through=self.HOME, countries=["Finland"])
        assert result.status == FAIL and "192.0.2.1" in result.detail

    def test_settings_that_cannot_start_it_fail(self, check):
        result = check(provider="", through=None, direct=None)
        assert result.status == FAIL and "provider is not set" in result.detail

    @pytest.mark.parametrize("provider,secret", [
        ("mullvad", "istota_vpn_wireguard_private_key"), ("airvpn", "istota_vpn_wireguard_preshared_key"),
    ])
    def test_a_missing_key_fails(self, check, monkeypatch, provider, secret):
        monkeypatch.setenv("ISTOTA_VPN_KEY_SET", "1" if provider == "airvpn" else "0")
        result = check(provider=provider, through=None, direct=None)
        assert result.status == FAIL and secret in result.detail
        monkeypatch.setenv("ISTOTA_TASK_ID", "7")
        assert check(provider=provider, through=None, direct=None).status == SKIP

    def test_a_proxy_that_is_not_there_fails(self, check):
        result = check(through=Reading(None, "unreachable"), direct=None)
        assert result.status == FAIL and "reads of its sites fail" in result.detail
        for place in ("country, city or relay", "key", "istota-stack vpn status"):
            assert place in result.remedy

    def test_a_dead_tunnel_fails_only_when_the_service_answers_directly(self, check):
        assert check(through=self.DOWN).status == FAIL
        result = check(through=self.DOWN, direct=Reading(None, "no_tunnel"))
        assert result.status == WARN and "nor directly" in result.detail

    @pytest.mark.parametrize("reason", ["no_answer", "not_asked"])
    def test_a_service_that_does_not_answer_is_not_a_dead_tunnel(self, check, reason):
        assert check(through=Reading(None, reason), direct=None).status == WARN

    def test_a_failed_direct_read_is_said_and_no_more(self, check):
        result = check(direct=Reading(None, "no_answer"))
        assert result.status == OK and "could not be read to compare" in result.detail

    @pytest.mark.parametrize("settings,said", [
        ({"countries": ["Germany"]}, "not in Germany"),
        ({"hosts": []}, "no site is set"),
        ({"hosts": [], "direct_hosts": ["example.org"]}, "no site is set"),
        ({"countries": []}, "any country"),
    ])
    def test_warnings_keep_the_exit(self, check, settings, said):
        result = check(**settings)
        assert result.status == WARN
        assert said in result.detail and "198.51.100.7 in Warsaw, Poland" in result.detail

    @pytest.mark.parametrize("settings", [
        {"countries": ["poland"]},
        {"hosts": [], "all_sites": True},
        {"countries": ["Germany"], "relays": ["pl-waw-wg-101"]},
        {"countries": [], "cities": ["Warsaw"]},
        {"countries": [], "provider": "custom", "endpoint": "192.0.2.10:51820", "public_key": "A" * 43 + "="},
    ])
    def test_no_warning_about_a_country_nobody_limits(self, check, settings):
        assert check(**settings).status == OK

    def test_without_probing_nothing_is_asked(self, check):
        assert check(probe=False, through=None, direct=None).status == SKIP
        assert check(probe=False, through=None, direct=None, hosts=[]).status == WARN

    def test_a_held_stack_is_the_holds_doing(self, check, monkeypatch):
        monkeypatch.setenv("ISTOTA_EGRESS_HOLD", "1")
        result = check(through=None, direct=None)
        assert result.status == WARN and "hold off" in result.remedy

    @pytest.fixture
    def host(self, tmp_path, monkeypatch):
        """A stack whose host checks the VPN every minute."""
        monkeypatch.setattr(vpn_route, "STATE_FILE", str(tmp_path / "vpn" / "state.json"))
        (tmp_path / "vpn").mkdir()
        return StateFile(tmp_path / "vpn" / "state.json")

    @pytest.mark.parametrize("asked", [
        {"provider": ""},
        {"provider": "airvpn"},
        {"through": Reading(None, "unreachable")},
        {"through": Reading(None, "no_tunnel")},
    ])
    def test_a_vpn_the_host_watches_is_a_warning_when_it_is_down(self, check, host, asked):
        """The host's suspension is what tells the admins, once."""
        result = check(**asked)
        assert result.status == WARN
        assert "sites fail" in result.detail and "checks the VPN every minute" in result.detail
        # The host leaves a VPN with no websites alone.
        if "through" not in asked:
            assert check(**asked, hosts=[]).status == FAIL

    def test_a_failing_vpn_is_still_asked(self, check, host):
        host.write(phase="failing", direct=False)
        assert check().status == OK
        assert check(through=self.DOWN).status == WARN

    def test_a_watched_vpn_that_leaves_from_home_still_fails(self, check, host):
        assert check(through=self.HOME, countries=["Finland"]).status == FAIL

    @pytest.mark.parametrize("probe", [True, False])
    @pytest.mark.parametrize("direct,said", [(True, "read directly"), (False, "are blocked")])
    def test_a_suspension_is_a_warning_and_asks_nothing(self, check, host, direct, said, probe):
        host.write(direct=direct, reason="no server connected")
        result = check(through=None, direct=None, probe=probe)
        assert result.status == WARN
        assert "suspended: no server connected" in result.detail and said in result.detail
        assert "2026-12-24 09:10 UTC" in result.remedy and "istota-stack vpn resume" in result.remedy

    def test_a_suspension_for_its_settings_waits_for_a_correction(self, check, host):
        host.write(reason="[vpn] provider is not set", next_retry_at="")
        result = check(provider="", through=None, direct=None)
        assert result.status == WARN and "provider is not set" in result.detail
        assert "once that is corrected" in result.remedy

    EXITS = {
        "warsaw": ["pl-waw-wg-101", "pl-waw-wg-102", "pl-waw-wg-103"],
        "new_york": ["us-nyc-wg-301", "us-nyc-wg-302"],
    }

    @staticmethod
    def _left_by(relay):
        return Reading(Exit("198.51.100.8", relay=relay))

    @pytest.fixture
    def check_exits(self, check):
        """The check with two named exits, each leaving by its first relay unless told."""
        def run(warsaw=self._left_by("pl-waw-wg-101"), new_york=self._left_by("us-nyc-wg-301"), **settings):
            return check(**{"exits": self.EXITS, "by_exit": {"warsaw": warsaw, "new_york": new_york}, **settings})

        return run

    def test_named_exits_that_work_are_named(self, check_exits):
        result = check_exits()
        assert result.status == OK
        assert result.detail.endswith("; named exits that work: warsaw, new_york")

    def test_an_exit_on_a_later_relay_works_and_the_ones_before_it_are_named(self, check_exits):
        result = check_exits(warsaw=self._left_by("pl-waw-wg-103"))
        assert result.status == OK
        assert "warsaw by pl-waw-wg-103 (no answer from pl-waw-wg-101, pl-waw-wg-102)" in result.detail

    @pytest.mark.parametrize("relay,said", [
        ("se-mma-wg-101", "the VPN exit warsaw left by se-mma-wg-101, which is not one of its relays"),
        ("us-nyc-wg-301", "the VPN exit warsaw left by us-nyc-wg-301, which is not one of its relays"),
        ("", "the VPN exit warsaw left from 198.51.100.8, which was not reported to be a relay"),
    ])
    def test_an_exit_that_leaves_from_elsewhere(self, check_exits, relay, said):
        result = check_exits(warsaw=self._left_by(relay))
        assert result.status == WARN and said in result.detail
        assert "named exits that work: new_york;" in result.detail and "[vpn.exits]" in result.remedy

    def test_an_exit_with_no_relay_that_answers(self, check_exits):
        result = check_exits(warsaw=Reading(None, "no_relay"))
        assert result.status == WARN
        assert "no relay of the VPN exit warsaw answered, so what is read through it fails" in result.detail
        assert "istota-stack vpn status" in result.remedy

    def test_relays_with_no_address_point_at_the_resolver_once_for_all_exits(self, check_exits):
        lost = Reading(None, "relays_not_found")
        result = check_exits(warsaw=lost, new_york=lost)
        assert result.status == WARN
        assert result.detail.count("the VPN exits warsaw and new_york") == 1
        assert "the resolver may drop private addresses" in result.detail
        assert "relays.mullvad.net" in result.remedy

    @pytest.mark.parametrize("reason,said", [
        ("too_slow", "gave no answer in 15 seconds"),
        ("no_tunnel", "did not connect to am.i.mullvad.net"),
        ("unreachable", "not running or does not answer"),
        ("no_answer", "gave no usable answer"),
        ("not_asked", "no public IPv4 address"),
    ])
    def test_an_exit_whose_probe_ended_in_another_way(self, check_exits, reason, said):
        result = check_exits(new_york=Reading(None, reason))
        assert result.status == WARN and "the VPN exit new_york" in result.detail and said in result.detail

    @pytest.mark.parametrize("through", [
        Reading(None, "unreachable"), Reading(None, "no_tunnel"), Reading(None, "no_answer"), Reading(None, "not_asked"),
    ])
    def test_a_vpn_that_is_down_says_nothing_of_its_exits(self, check_exits, through):
        result = check_exits(through=through, by_exit={})
        assert result.status in (WARN, FAIL) and "warsaw" not in result.detail

    @pytest.mark.parametrize("probe", [True, False])
    def test_a_suspended_vpn_says_nothing_of_its_exits(self, check_exits, host, probe):
        host.write()
        exits = {**self.EXITS, "oslo": []}
        result = check_exits(through=None, direct=None, by_exit={}, exits=exits, probe=probe)
        assert "suspended" in result.detail and "warsaw" not in result.detail and "oslo" not in result.detail

    @pytest.mark.parametrize("settings", [
        {"provider": "nordvpn"},
        {"provider": "custom", "endpoint": "192.0.2.10:51820", "public_key": "A" * 43 + "="},
        {"provider": "nordvpn", "exits": {}, "host_exits": {"pl": "default"}},
    ])
    def test_named_exits_with_another_provider_are_not_asked(self, check_exits, settings):
        result = check_exits(by_exit={}, **settings)
        assert result.status == WARN and "named exits need provider mullvad" in result.detail

    def test_an_exit_with_no_relays_is_not_asked(self, check_exits):
        """What the loader leaves of an exit whose relays were all misspelt."""
        settings = {"exits": {**self.EXITS, "oslo": []}}
        for result in (check_exits(**settings), check_exits(**settings, by_exit={}, probe=False)):
            assert result.status == WARN
            assert "the VPN exit oslo has no relay, so what is read through it fails" in result.detail

    def test_a_host_with_no_such_exit(self, check_exits):
        result = check_exits(host_exits={"pl": "warsaw", "example.org": "oslo", "example.net": "", "uk": "default"})
        assert result.status == WARN
        assert "example.org and example.net have no exit in [vpn.exits], so their reads fail" in result.detail

    def test_exits_alone_are_a_use_of_the_vpn(self, check_exits):
        assert check_exits(hosts=[]).status == OK
        result = check_exits(hosts=[], uses=["feeds"])
        assert result.status == WARN and "no site is set" in result.detail

    def test_exits_are_asked_whichever_part_uses_the_vpn(self, check_exits):
        result = check_exits(uses=["feeds"], host_exits={"pl": "warsaw"})
        assert result.status == OK and "named exits that work: warsaw" in result.detail

    def test_the_same_remedy_is_given_once(self, check_exits):
        result = check_exits(warsaw=self._left_by("se-mma-wg-101"), new_york=self._left_by("se-mma-wg-102"))
        assert result.detail.count("which is not one of its relays") == 2
        assert result.remedy.count("[vpn.exits]") == 1

    MALMO = {"country": "Sweden", "city": "Malmö"}
    #: Every server there is rented.
    PORTLAND = {"country": "USA", "city": "Portland OR"}
    NO_LIST = "there is no usable list of mullvad's servers"

    @pytest.fixture
    def servers(self, tmp_path, monkeypatch):
        """The list the host published, an hour old."""
        file = RelaysFile(tmp_path / "relays.json").used_by(monkeypatch, vpn_route)
        file.write(fetched_at=int(time.time()) - 3600)
        return file

    @pytest.fixture
    def check_places(self, check, servers):
        """The check with ``exits``, each leaving by the relay ``left_by`` gives it."""
        def run(exits, left_by=None, **settings):
            readings = {name: self._left_by(relay) for name, relay in (left_by or {}).items()}
            return check(**{"exits": exits, "by_exit": readings, **settings})

        return run

    def test_a_place_is_checked_against_the_relays_the_list_gives_it(self, check_places):
        result = check_places({"malmo": self.MALMO}, {"malmo": "se-mma-wg-002"})
        assert result.status == OK
        assert result.detail.endswith("named exits that work: malmo by se-mma-wg-002 (no answer from se-mma-wg-001)")
        result = check_places({"malmo": self.MALMO}, {"malmo": "se-sto-wg-001"})
        assert result.status == WARN
        assert "malmo left by se-sto-wg-001, which is not one of its relays" in result.detail
        assert "another place in [vpn.exits]" in result.remedy and "other relays" not in result.remedy

    def test_owned_only_narrows_the_relays_an_exit_is_checked_against(self, check_places):
        exits = {"malmo": self.MALMO, "warsaw": ["pl-waw-wg-101", "pl-waw-wg-001"]}
        left_by = {"malmo": "se-mma-wg-101", "warsaw": "pl-waw-wg-001"}
        assert check_places(exits, left_by).status == OK
        result = check_places(exits, left_by, owned_only=True)
        assert result.status == WARN
        assert "malmo left by se-mma-wg-101, which is not one of its relays" in result.detail
        assert "named exits that work: warsaw;" in result.detail and "no answer" not in result.detail

    def test_a_list_replaced_while_the_exit_was_asked(self, check_places, servers, monkeypatch):
        """The exit may have used the list from before or the one from after."""
        read_at_once = vpn_exit.read_at_once

        def replaced_meanwhile(routes):
            servers.write([["se-mma-wg-009", "Sweden", "Malmö", True]], fetched_at=int(time.time()))
            return read_at_once(routes)

        monkeypatch.setattr("istota.sandbox.vpn_exit.read_at_once", replaced_meanwhile)
        for relay in ("se-mma-wg-001", "se-mma-wg-009"):
            servers.write(fetched_at=int(time.time()) - 3600)
            assert check_places({"malmo": self.MALMO}, {"malmo": relay}).status == OK

    @pytest.mark.parametrize("probe", [True, False])
    @pytest.mark.parametrize("place,owned_only,why", [
        ({"country": "USA", "city": "New York"}, False,
         'mullvad has no city "New York" in USA. Close to it: New York NY'),
        ({"country": "USA", "city": "New York"}, True,
         'mullvad has no city "New York" in USA. Close to it: New York NY'),
        ({"country": "Swedn", "city": ""}, False, 'mullvad has no country "Swedn". Close to it: Sweden'),
    ])
    def test_a_place_the_provider_does_not_have(self, check_places, place, owned_only, why, probe):
        result = check_places({"there": place}, owned_only=owned_only, probe=probe)
        assert result.status == WARN
        assert f"the VPN exit there has no relay, so what is read through it fails: {why}" in result.detail
        assert "Correct the place in [vpn.exits]" in result.remedy
        assert "owned_only" not in result.remedy and "relays in [vpn.exits]" not in result.remedy

    def test_a_place_with_rented_servers_alone(self, check_places):
        exits = {"portland": self.PORTLAND}
        assert check_places(exits, {"portland": "us-pdx-wg-001"}).status == OK
        result = check_places(exits, owned_only=True)
        assert result.status == WARN
        assert "fails: mullvad has servers in Portland OR, USA, and owns none of them" in result.detail
        assert "another place in [vpn.exits]" in result.remedy and "owned_only = false" in result.remedy

    def test_a_written_list_with_rented_servers_alone(self, check_places):
        exits = {"warsaw": ["pl-waw-wg-101"]}
        assert check_places(exits, {"warsaw": "pl-waw-wg-101"}).status == OK
        result = check_places(exits, owned_only=True)
        assert "the VPN exit warsaw has no relay" in result.detail
        assert result.detail.endswith("fails: mullvad owns none of its relays")
        assert result.remedy == doctor._VPN_RELAYS_REMEDY

    def test_exits_without_relays_for_the_same_reason_share_a_sentence(self, check_places):
        exits = {"a": self.PORTLAND, "b": ["pl-waw-wg-101"], "c": self.PORTLAND, "d": []}
        result = check_places(exits, owned_only=True)
        assert ("the VPN exits a and c have no relay, so what is read through them fails: "
                "mullvad has servers in Portland OR") in result.detail
        assert "the VPN exit b has no relay" in result.detail
        assert result.detail.endswith("the VPN exit d has no relay, so what is read through it fails")

    @pytest.mark.parametrize("damaged", [True, False])
    @pytest.mark.parametrize("probe", [True, False])
    @pytest.mark.parametrize("settings", [
        {"exits": {"malmo": MALMO}}, {"exits": {"malmo": ["se-mma-wg-001"]}, "owned_only": True},
    ])
    def test_no_list_while_an_exit_needs_it(self, check_places, servers, settings, probe, damaged):
        servers.write_text("{") if damaged else servers.remove()
        result = check_places(**settings, probe=probe)
        assert result.status == WARN and result.detail.count("list") == 1
        assert f"the VPN exit malmo has no relay, so what is read through it fails: {self.NO_LIST}" in result.detail
        assert "`istota-stack up` on the VM" in result.remedy and "[vpn.exits]" not in result.remedy

    @pytest.mark.parametrize("settings", [{}, {"exits": {}, "owned_only": True}, {"exits": {"malmo": []}, "owned_only": True}])
    def test_the_list_is_not_read_while_nothing_needs_it(self, check_exits, servers, settings):
        """A written list alone, `owned_only` for the main tunnel alone, and an exit that names nothing."""
        servers.remove()
        result = check_exits(**settings)
        assert "server" not in result.detail and not vpn_route._relays_unusable
        servers.write(fetched_at=1)
        assert "days old" not in check_exits(**settings).detail

    @pytest.mark.parametrize("settings", [
        {"exits": {"malmo": MALMO}}, {"exits": {"malmo": ["se-mma-wg-001"]}, "owned_only": True},
    ])
    def test_a_list_older_than_three_days(self, check_places, servers, settings):
        left_by = {"malmo": "se-mma-wg-001"}
        servers.write(fetched_at=int(time.time()) - 3 * 86400 + 600)
        assert check_places(left_by=left_by, **settings).status == OK
        servers.write(fetched_at=int(time.time()) - 9 * 86400 - 600)
        for probe in (True, False):
            result = check_places(left_by=left_by, probe=probe, **settings)
            assert result.status == WARN and "the list of mullvad's servers is 9 days old" in result.detail
            assert "`istota-stack up` on the VM" in result.remedy
            assert "named exits that work: malmo;" in result.detail or not probe

    def test_a_list_ahead_of_the_clock_has_no_known_age(self, check_places, servers):
        """A clock that was set back. `istota-stack vpn watch` fetches a new one."""
        servers.write(fetched_at=int(time.time()) + 30 * 86400)
        assert check_places({"malmo": self.MALMO}, {"malmo": "se-mma-wg-001"}).status == OK

    def test_a_key_pasted_as_a_place_is_not_repeated(self, check_places):
        key = "a" * 43 + "="
        for place in ({"country": key, "city": ""}, {"country": "USA", "city": key}):
            result = check_places({"there": place})
            assert "mullvad has no c" in result.detail and "(a key)" in result.detail
            assert key not in result.detail + result.remedy

    def test_a_place_none_of_whose_relays_answered(self, check_places):
        silent = {"by_exit": {"malmo": Reading(None, "no_relay"), "warsaw": Reading(None, "no_relay")}}
        result = check_places({"malmo": self.MALMO}, **silent)
        assert "no relay of the VPN exit malmo answered" in result.detail
        assert "another place in [vpn.exits]" in result.remedy and "Correct the relays" not in result.remedy
        result = check_places({"malmo": self.MALMO, "warsaw": ["pl-waw-wg-101"]}, **silent)
        assert "no relay of the VPN exits malmo and warsaw answered" in result.detail
        assert "another place in [vpn.exits]" in result.remedy and "Correct the relays" in result.remedy

    def test_a_held_stack_outranks_a_suspension(self, check, host, monkeypatch):
        host.write()
        monkeypatch.setenv("ISTOTA_EGRESS_HOLD", "1")
        assert "hold off" in check(through=None, direct=None).remedy

    def test_the_hourly_sweep_asks_and_the_boot_run_does_not(self):
        """The VPN's container starts beside the daemon."""
        from istota import scheduler

        assert "runtime.vpn" in scheduler.STARTUP_SKIPPED_CHECKS
        assert "runtime.vpn" not in scheduler.SWEEP_SKIPPED_CHECKS


class TestWorkspaceMode:
    """`runtime.workspace_mode`: the config's storage mode against the mount
    the workspace is actually on, read from a fake `mountinfo`."""

    URL = "https://cloud.example.test"

    @staticmethod
    def _mounts(monkeypatch, tmp_path, workspace, fstype):
        proc = tmp_path / "proc"
        (proc / "self").mkdir(parents=True)
        lines = ["21 1 0:20 / / rw,relatime - overlay overlay rw"]
        if fstype is not None:
            lines.append(f"33 21 0:31 / {workspace} rw,nosuid - {fstype} remote: rw")
        (proc / "self" / "mountinfo").write_text("\n".join(lines) + "\n")
        monkeypatch.setattr(doctor, "_MOUNTINFO_PROC_ROOT", proc)

    def _run(self, make_config, monkeypatch, tmp_path, *, url, mount_key, fstype):
        from istota.config import NextcloudConfig

        workspace = tmp_path / "mount"
        config = make_config(
            nextcloud=NextcloudConfig(url=url),
            workspace_mount_path=workspace if mount_key else None,
        )
        self._mounts(monkeypatch, tmp_path, workspace, fstype)
        monkeypatch.delenv("ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE", raising=False)
        monkeypatch.delenv("ISTOTA_WORKSPACE_FSTYPE", raising=False)
        return config

    def test_a_host_folder_on_its_declared_type_is_ok(self, make_config, monkeypatch, tmp_path):
        """The local VM: a mount and no URL, the type from host.env's STORAGE."""
        config = self._run(make_config, monkeypatch, tmp_path, url="", mount_key=True, fstype="virtiofs")
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        assert not config.storage_is_nextcloud
        assert run_checks(config, only=("runtime.workspace_mode",))[0].status == OK

    def test_a_host_folder_on_another_type_warns_without_naming_rclone(self, make_config, monkeypatch, tmp_path):
        config = self._run(make_config, monkeypatch, tmp_path, url="", mount_key=True, fstype="ext4")
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        r = run_checks(config, only=("runtime.workspace_mode",))[0]
        assert r.status == WARN
        assert "virtiofs" in r.detail
        assert "mount-nextcloud" not in r.remedy

    def test_the_declared_type_without_the_key_fails(self, make_config, monkeypatch, tmp_path):
        config = self._run(make_config, monkeypatch, tmp_path, url="", mount_key=False, fstype="virtiofs")
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        r = run_checks(config, only=("runtime.workspace_mode",))[0]
        assert r.status == FAIL
        assert "workspace_mount_path" in r.remedy

    def test_the_rclone_mount_without_the_key_fails(self, make_config, monkeypatch, tmp_path):
        config = self._run(make_config, monkeypatch, tmp_path, url=self.URL, mount_key=False, fstype="fuse.rclone")
        r = run_checks(config, only=("runtime.workspace_mode",))[0]
        assert r.status == FAIL
        assert "workspace_mount_path" in r.remedy

    def test_the_mount_with_the_key_is_ok(self, make_config, monkeypatch, tmp_path):
        config = self._run(make_config, monkeypatch, tmp_path, url=self.URL, mount_key=True, fstype="fuse.rclone")
        assert run_checks(config, only=("runtime.workspace_mode",))[0].status == OK

    @pytest.mark.parametrize("url", ["", URL], ids=["no-url", "url"])
    def test_a_local_workspace_is_ok(self, make_config, monkeypatch, tmp_path, url):
        config = self._run(make_config, monkeypatch, tmp_path, url=url, mount_key=False, fstype=None)
        assert run_checks(config, only=("runtime.workspace_mode",))[0].status == OK

    @pytest.mark.parametrize("fstype", ["tmpfs", None], ids=["tmpfs", "no-mount"])
    def test_the_key_on_something_else_warns(self, make_config, monkeypatch, tmp_path, fstype):
        config = self._run(make_config, monkeypatch, tmp_path, url=self.URL, mount_key=True, fstype=fstype)
        r = run_checks(config, only=("runtime.workspace_mode",))[0]
        assert r.status == WARN
        assert r.remedy

    def test_the_testbed_concession_is_ok_on_a_mount_of_its_own(self, make_config, monkeypatch, tmp_path):
        config = self._run(make_config, monkeypatch, tmp_path, url=self.URL, mount_key=True, fstype="ext4")
        monkeypatch.setenv("ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE", "1")
        assert run_checks(config, only=("runtime.workspace_mode",))[0].status == OK

    def test_the_testbed_concession_still_needs_a_mount_point(self, make_config, monkeypatch, tmp_path):
        config = self._run(make_config, monkeypatch, tmp_path, url=self.URL, mount_key=True, fstype=None)
        monkeypatch.setenv("ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE", "1")
        assert run_checks(config, only=("runtime.workspace_mode",))[0].status == WARN

    def test_the_key_without_a_url_warns(self, make_config, monkeypatch, tmp_path):
        config = self._run(make_config, monkeypatch, tmp_path, url="", mount_key=True, fstype="fuse.rclone")
        r = run_checks(config, only=("runtime.workspace_mode",))[0]
        assert r.status == WARN
        assert "url" in r.detail

    def test_skips_without_mountinfo(self, make_config, monkeypatch, tmp_path):
        config = make_config()
        monkeypatch.setattr(doctor, "_MOUNTINFO_PROC_ROOT", tmp_path / "no-proc")
        assert run_checks(config, only=("runtime.workspace_mode",))[0].status == SKIP

    def test_skips_without_a_workspace(self, make_config):
        config = make_config(workspace_path=None, workspace_mount_path=None)
        assert run_checks(config, only=("runtime.workspace_mode",))[0].status == SKIP


class TestBackupsStackFiles:
    """`backups.stack_files`: a restore from the workspace would have the
    stack's .env and host.env, which istota-stack copies in (#1354)."""

    NAME = "backups.stack_files"

    def _mounted(self, make_config, monkeypatch, problem=None):
        from istota.config import NextcloudConfig
        from istota.maintenance import db_backup

        config = make_config(nextcloud=NextcloudConfig(url="https://cloud.example.test"))
        assert config.workspace_mount_path
        monkeypatch.setattr(db_backup, "_mount_problem", lambda *a: problem)
        return config

    def _day(self, config, date, **files):
        day = Path(config.workspace_path) / "Backups" / "config" / date
        day.mkdir(parents=True)
        for name, text in files.items():
            (day / name.replace("_", ".")).write_text(text)
        return day

    def _run(self, config, **kwargs):
        return run_checks(config, only=(self.NAME,), **kwargs)[0]

    def test_config_copies_alone_warn(self, make_config, monkeypatch):
        config = self._mounted(make_config, monkeypatch)
        self._day(config, "2026-12-01", config_toml="x = 1\n")
        r = self._run(config)
        assert r.status == WARN
        assert "stack.env" in r.detail and "host.env" in r.detail
        assert "istota-stack up" in r.remedy

    def test_half_a_set_warns(self, make_config, monkeypatch):
        config = self._mounted(make_config, monkeypatch)
        self._day(config, "2026-12-01", stack_env="DOMAIN=a.example.com\n")
        r = self._run(config)
        assert r.status == WARN
        assert "host.env" in r.detail and "stack.env" not in r.detail

    def test_a_set_is_ok_and_names_its_day(self, make_config, monkeypatch):
        config = self._mounted(make_config, monkeypatch)
        self._day(config, "2026-12-01", stack_env="DOMAIN=a.example.com\n", host_env="INGRESS=direct\n")
        self._day(config, "2026-12-02", config_toml="x = 1\n")
        r = self._run(config)
        assert r.status == OK
        assert "2026-12-01" in r.detail and "a.example.com" not in r.detail

    def test_a_copy_a_restore_would_refuse_warns(self, make_config, monkeypatch):
        config = self._mounted(make_config, monkeypatch)
        self._day(config, "2026-12-01", stack_env="not an env file\n", host_env="INGRESS=direct\n")
        assert self._run(config).status == WARN

    def test_it_skips_where_there_is_nothing_to_say(self, make_config, monkeypatch):
        assert self._run(make_config(workspace_mount_path=None)).status == SKIP
        config = self._mounted(make_config, monkeypatch)
        assert self._run(config, probe=False).status == SKIP
        down = self._mounted(make_config, monkeypatch, problem="it is not mounted")
        assert self._run(down).status == SKIP


class TestBackupsOffVolume:
    """`backups.off_volume`: a same-volume snapshot destination is said, never
    refused (`db_backup._destination_is_durable` keeps running backups)."""

    NAME = "backups.off_volume"

    @staticmethod
    def _devices(monkeypatch, table):
        """`_device_of` answered from `{path prefix: device}`, longest first."""
        def fake(path):
            p = os.path.abspath(path)
            for prefix in sorted(table, key=len, reverse=True):
                if p == prefix or p.startswith(prefix + os.sep):
                    return table[prefix]
            return 1
        monkeypatch.setattr(doctor, "_device_of", fake)

    def _local(self, make_config, tmp_path, **overrides):
        return make_config(workspace_mount_path=None, **overrides)

    def test_a_local_workspace_on_one_volume_warns(self, make_config, tmp_path):
        # Real devices: the database, the workspace and the default
        # destination under it all sit in tmp_path, as in `/srv/app/istota/data`.
        config = self._local(make_config, tmp_path)
        r = run_checks(config, only=(self.NAME,))[0]
        assert r.status == WARN
        assert "the database" in r.detail and "the workspace" in r.detail
        assert "/srv/app/istota/data" in r.remedy and "db_backup_dir" in r.remedy

    def test_a_destination_on_another_disk_is_ok(self, make_config, monkeypatch, tmp_path):
        config = self._local(make_config, tmp_path)
        config.scheduler.db_backup_dir = "/mnt/backup-disk/snapshots"
        self._devices(monkeypatch, {"/mnt/backup-disk": 7, str(tmp_path): 2})
        assert run_checks(config, only=(self.NAME,))[0].status == OK

    def test_sharing_only_the_database_volume_warns(self, make_config, monkeypatch, tmp_path):
        config = self._local(make_config, tmp_path)
        self._devices(monkeypatch, {str(tmp_path): 2, str(tmp_path / "mount"): 3})
        config.scheduler.db_backup_dir = str(tmp_path / "snapshots")
        r = run_checks(config, only=(self.NAME,))[0]
        assert r.status == WARN
        assert "the database" in r.detail and "the workspace" not in r.detail

    def test_under_the_mount_the_workspace_volume_is_the_target(self, make_config, monkeypatch, tmp_path):
        from istota.config import NextcloudConfig

        config = make_config(nextcloud=NextcloudConfig(url="https://cloud.example.test"))
        assert config.storage_is_nextcloud
        self._devices(monkeypatch, {str(tmp_path): 2, str(tmp_path / "mount"): 9})
        assert run_checks(config, only=(self.NAME,))[0].status == OK

    def test_a_host_folder_is_the_target_too(self, make_config, monkeypatch, tmp_path):
        """The local VM's folder is on the Mac: a mount, not Nextcloud."""
        config = make_config(workspace_mount_path=tmp_path / "mount")
        assert not config.storage_is_nextcloud
        self._devices(monkeypatch, {str(tmp_path): 2, str(tmp_path / "mount"): 9})
        config.scheduler.db_backup_dir = ""
        config.workspace_path = tmp_path / "mount"
        assert run_checks(config, only=(self.NAME,))[0].status == OK

    def test_skips_when_backups_are_disabled(self, make_config, tmp_path):
        config = self._local(make_config, tmp_path)
        config.scheduler.db_backup_enabled = False
        assert run_checks(config, only=(self.NAME,))[0].status == SKIP

    def test_skips_without_a_destination(self, make_config):
        config = make_config(workspace_path=None, workspace_mount_path=None)
        assert run_checks(config, only=(self.NAME,))[0].status == SKIP

    def test_the_destination_need_not_exist_yet(self, tmp_path):
        assert doctor._device_of(tmp_path / "a" / "b") == os.stat(tmp_path).st_dev


class TestDataDisk:
    """`runtime.data_disk`: free space on the disk holding the databases."""

    NAME = "runtime.data_disk"
    GIB = 1024**3

    def _run(self, make_config, monkeypatch, *, total_gib, free_gib, **config):
        class _St:
            f_frsize = 4096
            f_blocks = int(total_gib * self.GIB / 4096)
            f_bavail = int(free_gib * self.GIB / 4096)

        monkeypatch.setattr(doctor.os, "statvfs", lambda path: _St())
        return run_checks(make_config(**config), only=(self.NAME,))[0]

    def test_plenty_of_room_is_ok(self, make_config, monkeypatch):
        r = self._run(make_config, monkeypatch, total_gib=59, free_gib=16)
        assert r.status == OK
        assert "16.0 GiB free" in r.detail

    def test_low_room_warns_and_names_what_to_run(self, make_config, monkeypatch):
        r = self._run(make_config, monkeypatch, total_gib=59, free_gib=5)
        assert r.status == WARN
        assert "istota-stack reclaim" in r.remedy

    def test_almost_no_room_fails(self, make_config, monkeypatch):
        assert self._run(make_config, monkeypatch, total_gib=59, free_gib=1).status == FAIL

    def test_it_reports_under_the_nextcloud_mount(self, make_config, monkeypatch):
        """The mode the workspace check skips in, which is what prod runs."""
        from istota.config import NextcloudConfig

        r = self._run(make_config, monkeypatch, total_gib=59, free_gib=5,
                      nextcloud=NextcloudConfig(url="https://cloud.example.test"))
        assert r.status == WARN

    def test_the_real_disk_is_measured(self, make_config):
        r = run_checks(make_config(), only=(self.NAME,))[0]
        assert r.status in (OK, WARN, FAIL)
        assert "GiB free" in r.detail


class TestWorkspaceDisk:
    """`runtime.workspace_disk`: free space on the local workspace's volume."""

    NAME = "runtime.workspace_disk"
    GIB = 1024**3

    def _statvfs(self, monkeypatch, *, total_gib, free_gib):
        class _St:
            f_frsize = 4096
            f_blocks = int(total_gib * self.GIB / 4096)
            f_bavail = int(free_gib * self.GIB / 4096)

        monkeypatch.setattr(doctor.os, "statvfs", lambda path: _St())

    def _run(self, make_config, monkeypatch, **space):
        self._statvfs(monkeypatch, **space)
        config = make_config(workspace_mount_path=None)
        return run_checks(config, only=(self.NAME,))[0]

    def test_plenty_of_room_is_ok(self, make_config, monkeypatch):
        r = self._run(make_config, monkeypatch, total_gib=100, free_gib=50)
        assert r.status == OK
        assert "50.0 GiB free" in r.detail

    def test_under_ten_percent_warns(self, make_config, monkeypatch):
        r = self._run(make_config, monkeypatch, total_gib=100, free_gib=9)
        assert r.status == WARN
        assert r.remedy

    def test_under_two_gib_warns_on_a_small_volume(self, make_config, monkeypatch):
        assert self._run(make_config, monkeypatch, total_gib=10, free_gib=1.5).status == WARN

    def test_under_two_percent_fails(self, make_config, monkeypatch):
        assert self._run(make_config, monkeypatch, total_gib=1000, free_gib=15).status == FAIL

    def test_skips_under_the_mount(self, make_config, monkeypatch):
        from istota.config import NextcloudConfig

        self._statvfs(monkeypatch, total_gib=100, free_gib=0.1)
        config = make_config(nextcloud=NextcloudConfig(url="https://cloud.example.test"))
        assert run_checks(config, only=(self.NAME,))[0].status == SKIP

    def test_skips_without_a_workspace(self, make_config):
        config = make_config(workspace_path=None, workspace_mount_path=None)
        assert run_checks(config, only=(self.NAME,))[0].status == SKIP

    def test_the_real_volume_is_measured(self, make_config):
        r = run_checks(make_config(workspace_mount_path=None), only=(self.NAME,))[0]
        assert r.status in (OK, WARN, FAIL)
        assert "GiB free" in r.detail


# The root conftest neutralizes `subscription_usage.get_snapshot` for the whole
# suite, so the doctor sweep on a developer's macOS laptop cannot read the real
# keychain or issue a live request. This file drives the real function on
# purpose, so it captures it at import time — the same technique the money
# fixture's docstring names.
_REAL_GET_SNAPSHOT = subscription_usage.get_snapshot

# The credential a leak test looks for. Long enough that doctor's own `redact()`
# would catch it if it were a configured secret — it is not one, which is the
# point: the check must keep it out of the report on its own.
_TOKEN_SENTINEL = "sk-ant-oat01-" + "z" * 40
_TOKEN_ENV = {"CLAUDE_CODE_OAUTH_TOKEN": _TOKEN_SENTINEL}


class _UsageTransport:
    """A stub `subscription_usage` transport that records every call.

    Recording rather than raising: `run_checks` turns an exception from a check
    into a FAIL result, so a transport that asserted by raising would be
    swallowed and the test would pass whatever the check did.
    """

    def __init__(self, status=200, body=b"{}", response_headers=None):
        self.status = status
        self.body = body
        self.response_headers = dict(response_headers or {})
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, headers, timeout))
        return self.status, self.body, dict(self.response_headers)


# A reset far enough from a minute boundary that the rendered countdown cannot
# tick over between building the payload and reading the result: 1h 04m 30s, so
# the assertion holds for any delay under 30 seconds.
_RESETS_IN = 3870


def _usage_body(*percents, resets_in=_RESETS_IN):
    """A `limits[]` payload with one window per percentage, resetting soon.

    `resets_at` comes from the wall clock because the check passes its own
    `time.time()` through to the fetch, the countdown and the staleness age.
    """
    kinds = ["session", "weekly_all"]
    resets_at = datetime.fromtimestamp(time.time() + resets_in, tz=timezone.utc).isoformat()
    return json.dumps(
        {
            "limits": [
                {
                    "kind": kinds[i] if i < len(kinds) else f"other_{i}",
                    "group": "weekly",
                    "percent": percent,
                    "severity": "normal",
                    "resets_at": resets_at,
                    "scope": None,
                    "is_active": True,
                }
                for i, percent in enumerate(percents)
            ]
        }
    ).encode()


def _usage_config(make_config, **fields):
    from istota.config import BrainConfig, ClaudeCodeBrainConfig

    return make_config(brain=BrainConfig(claude_code=ClaudeCodeBrainConfig(**fields)))


# Never the running developer's real home. `get_snapshot(home=None)` means "use
# `Path.home()`", not "there is no home", so a helper defaulting to None would
# read `~/.claude/.credentials.json` on the machine running the suite.
_NO_HOME = Path("/nonexistent/istota-test-home")


def _drive_usage(
    monkeypatch, *, transport=None, env=None, home=_NO_HOME, darwin_blob=None
):
    """Reinstate the real `get_snapshot` with only the host substituted.

    The check has nowhere to pass a transport, an environment or a home, so the
    resolver would read the developer's own keychain and fetch live. Supplying
    those three behind a wrapper runs the whole real policy (resolution, TTL,
    cache, fetch, stale fallback) against a stub host. `now_ts` is passed
    through rather than frozen, since the check computes the staleness age
    against the same clock it hands the module.
    """
    from istota.usage import subscription as su

    if darwin_blob is not None:
        monkeypatch.setattr(su.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(
            su.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(a[0] if a else [], 0, darwin_blob, ""),
        )
    else:
        monkeypatch.setattr(su.platform, "system", lambda: "Linux")

    calls = []

    def _wrapper(config, *, now_ts, **kwargs):
        calls.append(now_ts)
        return _REAL_GET_SNAPSHOT(
            config,
            now_ts=now_ts,
            transport=transport,
            env={} if env is None else env,
            home=home,
        )

    monkeypatch.setattr(su, "get_snapshot", _wrapper)
    return calls


def _credential_file(tmp_path, token):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": token}})
    )
    return home


class TestSubscriptionUsage:
    """`runtime.subscription_usage` — the plan's own budget.

    On a subscription deployment the dashboard's cost column is deliberately
    blank, so the rate-limit windows are the only budget there is. Every test
    here asserts the check did not SKIP before asserting anything else, since a
    SKIP is this check's natural resting state on an unconfigured host.
    """

    def _result(self, config, **kwargs):
        results = run_checks(config, only=("runtime.subscription_usage",), **kwargs)
        assert len(results) == 1
        return results[0]

    def _drive(self, monkeypatch, *percents, status=200, body=None):
        """Drive the check against a stub endpoint, authenticated from the env."""
        transport = _UsageTransport(
            status=status, body=_usage_body(*percents) if body is None else body
        )
        _drive_usage(monkeypatch, transport=transport, env=_TOKEN_ENV)
        return transport

    def test_it_is_registered_as_a_deployment_check_and_is_not_deep(self):
        """It reads a network endpoint, not the image, and spawns no namespace."""
        assert doctor.CHECK_SCOPES["runtime.subscription_usage"] == DEPLOYMENT
        assert "runtime.subscription_usage" not in DEEP_CHECKS

    def test_disabled_by_config_skips(self, make_config, monkeypatch):
        transport = _UsageTransport(body=_usage_body(40))
        _drive_usage(monkeypatch, transport=transport)
        r = self._result(_usage_config(make_config, subscription_usage=False))
        assert r.status == SKIP
        assert "disabled" in r.detail
        assert transport.calls == []

    def test_probe_false_skips_without_a_network_call(self, make_config, monkeypatch):
        """`TestRegistry` proves no check spawns under probe=False; this one
        must clear the network bar too, without even asking for a snapshot."""
        transport = _UsageTransport(body=_usage_body(40))
        snapshots = _drive_usage(monkeypatch, transport=transport, env=_TOKEN_ENV)
        r = self._result(_usage_config(make_config), probe=False)
        assert r.status == SKIP
        assert "probe disabled" in r.detail
        assert transport.calls == []
        assert snapshots == [], "probe=False must not even ask for a snapshot"

    def test_no_credential_skips(self, make_config, tmp_path, monkeypatch):
        transport = _UsageTransport(body=_usage_body(40))
        _drive_usage(monkeypatch, transport=transport, env={}, home=tmp_path / "nowhere")
        r = self._result(_usage_config(make_config))
        assert r.status == SKIP
        assert "no Claude Code OAuth credential found" in r.detail
        assert transport.calls == [], "nothing to authenticate with, so nothing to send"

    def test_a_healthy_plan_is_ok_and_names_every_window(self, make_config, monkeypatch):
        """Worst first, and *all* of them: "5-hour at 12%, weekly at 94%" and
        the reverse call for different operator responses."""
        self._drive(monkeypatch, 12, 40)
        r = self._result(_usage_config(make_config))
        assert r.status == OK
        assert "5-hour at 12%" in r.detail
        assert "Weekly (all models) at 40%" in r.detail
        assert r.detail.index("Weekly (all models)") < r.detail.index("5-hour")
        assert "resets in 1h 04m" in r.detail

    @pytest.mark.parametrize(
        "percent,expect_warn",
        [(0, False), (79.9, False), (80, True), (94.9, True), (95, True), (100, True)],
    )
    def test_the_thresholds(self, make_config, monkeypatch, percent, expect_warn):
        self._drive(monkeypatch, percent)
        r = self._result(_usage_config(make_config))
        assert r.status == (WARN if expect_warn else OK)
        if expect_warn:
            assert r.remedy, "a WARN an operator cannot act on is a log line"

    @pytest.mark.parametrize(
        "warn,high,percent,expect_warn",
        [
            (50.0, 60.0, 45, False),
            (50.0, 60.0, 55, True),
            # `warn` above `high` would otherwise make the band unreachable.
            # The loader corrects the pair; this is the second line. 75% sits
            # below the default warn of 80 too.
            (90.0, 70.0, 75, True),
        ],
        ids=["configured-below", "configured-above", "inverted-pair-still-warns"],
    )
    def test_the_configured_thresholds_are_the_ones_that_are_read(
        self, make_config, monkeypatch, warn, high, percent, expect_warn
    ):
        """A check that ignored `[brain.claude_code]` and used a hardcoded 80/95
        would pass every case above; it fails these."""
        config = _usage_config(
            make_config,
            subscription_usage_warn_percent=warn,
            subscription_usage_high_percent=high,
        )
        self._drive(monkeypatch, percent)
        assert self._result(config).status == (WARN if expect_warn else OK)

    @pytest.mark.parametrize(
        "fallback,present,absent",
        [
            ("native", "native", "No [brain] fallback"),
            ("", "No [brain] fallback is configured", "fail over"),
        ],
        ids=["configured-fallback", "no-fallback"],
    )
    def test_the_busy_remedy_names_the_fallback_or_its_absence(
        self, make_config, monkeypatch, fallback, present, absent
    ):
        """ISSUE-362: the remedy used to promise a failover unconditionally,
        and no kind has an implicit fallback."""
        from istota.config import BrainConfig, ClaudeCodeBrainConfig

        self._drive(monkeypatch, 97)
        brain = {"fallback": fallback} if fallback else {}
        config = make_config(
            brain=BrainConfig(kind="claude_code", claude_code=ClaudeCodeBrainConfig(), **brain)
        )
        r = self._result(config)
        assert r.status == WARN
        assert present in r.remedy
        assert absent not in r.remedy

    @pytest.mark.parametrize("percent", [0, 79.9, 80, 94.9, 95, 100, 150])
    def test_no_utilization_ever_fails(self, make_config, monkeypatch, percent):
        """A plan at 97% is a fact about the plan, not a defect in the host;
        a FAIL would set the exit code and message every admin."""
        self._drive(monkeypatch, percent)
        r = self._result(_usage_config(make_config))
        assert r.status != FAIL
        assert r.status != SKIP, "a SKIP here would pass this test on a broken check"

    @pytest.mark.parametrize("source", ["env", "file", "keychain"])
    def test_a_rejected_credential_skips_naming_which_one(
        self, make_config, tmp_path, monkeypatch, source
    ):
        """Which source the endpoint refused is the whole diagnostic, and only
        its name is fit to print. SKIP with no remedy: the endpoint does not
        serve the setup-token credential both server shapes deploy, so a WARN
        was permanent there and named no action anyone could take."""
        transport = _UsageTransport(status=403, body=b'{"error":"forbidden"}')
        _drive_usage(monkeypatch, transport=transport, **self._sources(tmp_path, source))
        r = self._result(_usage_config(make_config))
        assert r.status == SKIP
        assert "403" in r.detail
        assert source in r.detail
        assert not r.remedy, "a SKIP names no repair"
        assert transport.calls, "a resolvable credential should have been tried"

    @pytest.mark.parametrize("source", ["env", "file", "keychain"])
    @pytest.mark.parametrize("status", [200, 403])
    def test_the_token_value_is_never_in_the_report(
        self, make_config, tmp_path, monkeypatch, source, status
    ):
        """Doctor's `redact()` scans `config_secrets`, and this credential is not
        in the config at all, so nothing downstream would catch a leak."""
        transport = _UsageTransport(status=status, body=_usage_body(40))
        _drive_usage(monkeypatch, transport=transport, **self._sources(tmp_path, source))
        r = self._result(_usage_config(make_config))
        # A refused credential is a legitimate SKIP, so "the check ran" is
        # spelled against evidence it reached the endpoint and reported back.
        assert transport.calls, "the check never issued a request"
        assert ("403" in r.detail) if status == 403 else ("40" in r.detail)
        assert _TOKEN_SENTINEL not in r.detail + r.remedy
        assert "sk-ant" not in r.detail + r.remedy
        sent = transport.calls[0][1]["Authorization"]
        assert _TOKEN_SENTINEL in sent, "the token belongs in the header and nowhere else"

    @staticmethod
    def _sources(tmp_path, source):
        """Resolver inputs that make exactly `source` the winning branch."""
        blob = json.dumps({"claudeAiOauth": {"accessToken": _TOKEN_SENTINEL}})
        if source == "env":
            return {"env": _TOKEN_ENV, "home": tmp_path / "no"}
        if source == "file":
            return {"env": {}, "home": _credential_file(tmp_path, _TOKEN_SENTINEL)}
        return {"env": {"USER": "someone"}, "home": tmp_path / "no", "darwin_blob": blob}

    @pytest.mark.parametrize(
        "status,body,named",
        [
            (500, b"", "500"),
            # A shipped shape change reads as "nothing to check", not as 0%,
            # and the detail keeps that the request itself succeeded.
            (200, b'{"limits": [], "quince": null}', "no recognizable rate-limit windows"),
        ],
        ids=["unreachable-no-cache", "no-recognizable-windows"],
    )
    def test_no_reading_skips(self, make_config, monkeypatch, status, body, named):
        self._drive(monkeypatch, status=status, body=body)
        r = self._result(_usage_config(make_config))
        assert r.status == SKIP
        assert named in r.detail
        assert not r.remedy

    def test_a_windowless_success_skips_rather_than_raising(
        self, make_config, monkeypatch
    ):
        """`get_snapshot` cannot return this today, so the never-FAIL guard is
        driven directly: unguarded it is an IndexError, which `run_checks`
        turns into the one status this check must never produce."""
        from istota.usage import subscription as su

        monkeypatch.setattr(
            su,
            "get_snapshot",
            lambda config, **kwargs: su.UsageSnapshot(fetched_at=time.time()),
        )
        r = self._result(_usage_config(make_config))
        assert r.status == SKIP
        assert r.detail, "a SKIP still has to say why"

    def _seed_cache(self, config, age_seconds, percent=40):
        """Write a good cache entry `age_seconds` old, as a fetch would have."""
        from istota.usage import subscription as su

        now = time.time()
        windows, spend = su.parse_usage(json.loads(_usage_body(percent)), now_ts=now)
        assert windows, "the fixture must really parse, or the test proves nothing"
        su.write_cache(
            su.cache_path(config.db_path.parent),
            su.UsageSnapshot(fetched_at=now - age_seconds, windows=windows, spend=spend),
        )

    @pytest.mark.parametrize(
        "stale_after,age,status,named,absent",
        [
            # An old-but-real reading is worth more than nothing, but says it
            # is old: the countdown is recomputed against now and the
            # percentage is not.
            (3600, 900, OK, ("5-hour at 40%", "last successful reading is 15m old", "500"), ()),
            # The same reading against a 60s window instead of the default.
            (60, 900, SKIP, (), ("5-hour at 40%",)),
            (3600, 7300, SKIP, ("last successful reading is 2h 01m old", "500"), ()),
        ],
        ids=["within-the-window", "configured-window-is-read", "past-the-window"],
    )
    def test_a_stale_reading(
        self, make_config, monkeypatch, stale_after, age, status, named, absent
    ):
        # The TTL is pinned below the seeded age: at the shipping 1800s default
        # a 900s reading is fresh, nothing fetches and no stale branch runs.
        config = _usage_config(
            make_config,
            subscription_usage_stale_after_seconds=stale_after,
            subscription_usage_cache_ttl_seconds=300,
        )
        self._seed_cache(config, age_seconds=age)
        self._drive(monkeypatch, status=500, body=b"")
        r = self._result(config)
        assert r.status == status
        for text in named:
            assert text in r.detail
        for text in absent:
            assert text not in r.detail, "past the window it is not a reading"
        if status == SKIP:
            assert not r.remedy

    def _seed_reset_cache(self, config, *, weekly_percent):
        """A reading ten minutes old whose 5-hour window (at 97%) reset a minute ago."""
        from istota.usage import subscription as su

        now = time.time()

        def _iso(ts):
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        su.write_cache(
            su.cache_path(config.db_path.parent),
            su.UsageSnapshot(
                fetched_at=now - 600,
                windows=(
                    su.UsageWindow(
                        key="session", label="5-hour", percent=97.0, resets_at=_iso(now - 60)
                    ),
                    su.UsageWindow(
                        key="weekly_all",
                        label="Weekly (all models)",
                        percent=float(weekly_percent),
                        resets_at=_iso(now + 86400 * 3),
                    ),
                ),
            ),
        )

    def test_a_window_that_reset_since_the_reading_is_not_judged(
        self, make_config, monkeypatch
    ):
        """ISSUE-1244: the cached 97% describes the window before its reset."""
        config = _usage_config(make_config)
        self._seed_reset_cache(config, weekly_percent=40)
        transport = self._drive(monkeypatch, 1)
        r = self._result(config)
        assert r.status == OK, r.detail
        assert "5-hour reset, not read since" in r.detail
        assert "97%" not in r.detail
        assert "Weekly (all models) at 40%" in r.detail
        assert transport.calls == []

    def test_a_window_still_open_is_judged_beside_one_that_reset(
        self, make_config, monkeypatch
    ):
        config = _usage_config(make_config)
        self._seed_reset_cache(config, weekly_percent=90)
        self._drive(monkeypatch, 1)
        r = self._result(config)
        assert r.status == WARN
        assert r.detail.startswith("Weekly (all models) at 90%")
        assert "5-hour reset, not read since" in r.detail

    def test_a_fresh_cache_is_served_without_a_request(self, make_config, monkeypatch):
        """The TTL is deployment-wide: doctor, the dashboard and `!usage` share it."""
        config = _usage_config(make_config, subscription_usage_cache_ttl_seconds=300)
        self._seed_cache(config, age_seconds=40, percent=90)
        transport = self._drive(monkeypatch, 1)
        r = self._result(config)
        assert r.status == WARN
        assert "5-hour at 90%" in r.detail
        assert transport.calls == []


class TestSkillProxy:
    def _run(self, config):
        return _by_name(run_checks(config, only=("security.skill_proxy",)))

    def test_resolvable_is_ok(self, make_config, tmp_path, monkeypatch):
        _which_only(monkeypatch, "istota-skill", _fake_bin(tmp_path / "bin" / "istota-skill"))
        assert self._run(make_config())["security.skill_proxy"].status == OK

    def test_unresolvable_fails(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        assert self._run(make_config())["security.skill_proxy"].status == FAIL

    def test_skips_when_the_proxy_is_disabled(self, make_config):
        from istota.config import SecurityConfig

        config = make_config(security=SecurityConfig(skill_proxy_enabled=False))
        assert self._run(config)["security.skill_proxy"].status == SKIP

    @pytest.mark.parametrize(
        "tokens,proxy,status",
        [
            # Wording preserved from `_validate_forge_clis`: the tokens still
            # work, but they sit in the environment the model's shell inherits.
            ({}, False, WARN),
            ({"gitlab_token": "", "github_token": ""}, False, SKIP),
            ({}, True, SKIP),
        ],
        ids=["tokens-proxy-off", "no-tokens", "proxy-on"],
    )
    def test_forge_posture(self, make_config, tmp_path, tokens, proxy, status):
        from istota.config import SecurityConfig

        config = _dev_config(make_config, tmp_path, **tokens)
        config.security = SecurityConfig(skill_proxy_enabled=proxy)
        posture = self._run(config)["security.skill_proxy.forge_posture"]
        assert posture.status == status
        if status == WARN:
            assert "readable by anything else the task runs" in posture.detail
            assert {"gh", "glab", "tea"} <= set(posture.detail.replace(",", "").split())

    def test_forge_posture_is_about_the_users_accounts(self, make_config, tmp_path, monkeypatch):
        from istota.config import SecurityConfig

        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        config = _dev_config(make_config, tmp_path, gitlab_token="")
        config.security = SecurityConfig(skill_proxy_enabled=False)
        _connect_forge(config, "bob")
        posture = self._run(config)["security.skill_proxy.forge_posture"]
        assert posture.status == WARN and "bob" not in posture.detail


class TestTaskCgroups:
    """`security.task_cgroups`: per-task resource limits are a parity row.

    The fixture tree stands in for a container's private cgroup namespace:
    `0::/supervisor` in `/proc/self/cgroup`, one cgroup2 mount at the root, and
    the variable the entrypoint's root phase exports naming it. `probe` is the
    module's own measurement and is stubbed per case; what is under test is
    which answer the check gives for which tree.
    """

    NAME = "security.task_cgroups"

    @pytest.fixture
    def tree(self, tmp_path, monkeypatch):
        proc = tmp_path / "proc"
        (proc / "self").mkdir(parents=True)
        (proc / "self" / "cgroup").write_text("0::/supervisor\n")
        cg = tmp_path / "sys" / "fs" / "cgroup"
        (cg / "supervisor").mkdir(parents=True)
        (cg / "cgroup.subtree_control").write_text("")
        monkeypatch.setattr(doctor, "_CGROUP_PROC_ROOT", proc)
        monkeypatch.setattr(doctor, "_CGROUP_FS_ROOT", cg)
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        for marker in doctor._NON_DAEMON_ENV_MARKERS:
            monkeypatch.delenv(marker, raising=False)
        monkeypatch.delenv("ISTOTA_TASK_CGROUP_ROOT", raising=False)
        self._mount(proc, cg, "/")
        return proc, cg

    @staticmethod
    def _mount(proc, cg, root):
        (proc / "self" / "mountinfo").write_text(
            f"40 30 0:41 {root} {cg} rw,nosuid,nodev,noexec,relatime - cgroup2 cgroup2 rw\n"
        )

    def _run(self, config):
        return _by_name(run_checks(config, only=(self.NAME,)))[self.NAME]

    def test_a_delegated_container_root_that_probes_clean_is_ok(
        self, make_config, tree, monkeypatch
    ):
        _, cg = tree
        monkeypatch.setenv("ISTOTA_TASK_CGROUP_ROOT", str(cg))
        monkeypatch.setattr(doctor.task_cgroup, "probe", lambda root: None)

        result = self._run(make_config())

        assert result.status == OK, result
        assert str(cg) in result.detail

    def test_a_declared_root_mounted_above_the_container_fails_never_ok(
        self, make_config, tree, monkeypatch
    ):
        # The host-bind control: writable, probes clean, and the VM's tree.
        proc, cg = tree
        self._mount(proc, cg, "/../..")
        monkeypatch.setenv("ISTOTA_TASK_CGROUP_ROOT", str(cg))
        monkeypatch.setattr(doctor.task_cgroup, "probe", lambda root: None)

        result = self._run(make_config())

        assert result.status == FAIL, result
        assert "/../.." in result.detail
        assert result.remedy

    def test_a_declared_root_in_the_hosts_cgroup_namespace_fails_never_ok(
        self, make_config, tree, monkeypatch
    ):
        # `cgroup: host`: the mount reads `/` because the namespace is the
        # VM's, so the mount root alone passes; the process's own cgroup path
        # is the VM's name for the container, not the root phase's leaf.
        proc, cg = tree
        (proc / "self" / "cgroup").write_text("0::/system.slice/docker-0123abcd.scope/supervisor\n")
        monkeypatch.setenv("ISTOTA_TASK_CGROUP_ROOT", str(cg))
        monkeypatch.setattr(doctor.task_cgroup, "probe", lambda root: None)

        result = self._run(make_config())

        assert result.status == FAIL, result
        assert "docker-0123abcd.scope" in result.detail

    @pytest.mark.requires_dac
    def test_a_declared_root_left_read_only_fails(self, make_config, tree, monkeypatch):
        # The skipped-remount control: Docker's mount is read-only until the
        # root phase remounts it.
        _, cg = tree
        monkeypatch.setenv("ISTOTA_TASK_CGROUP_ROOT", str(cg))
        control = cg / "cgroup.subtree_control"
        control.chmod(0o444)
        try:
            result = self._run(make_config())
        finally:
            control.chmod(0o644)

        assert result.status == FAIL, result
        assert "not writable" in result.detail

    def test_a_declared_root_whose_probe_fails_fails(self, make_config, tree, monkeypatch):
        _, cg = tree
        monkeypatch.setenv("ISTOTA_TASK_CGROUP_ROOT", str(cg))
        monkeypatch.setattr(
            doctor.task_cgroup, "probe", lambda root: "no memory.max in a new cgroup"
        )

        result = self._run(make_config())

        assert result.status == FAIL, result
        assert "no memory.max" in result.detail

    def test_no_delegated_subtree_at_all_warns(self, make_config, tree):
        # The web container, or a host unit without Delegate=: nothing here
        # declares a root, so there is no probe to fail.
        result = self._run(make_config())

        assert result.status == WARN, result
        assert result.remedy

    def test_skips_when_disabled(self, make_config, tree):
        from istota.config import SchedulerConfig

        result = self._run(make_config(scheduler=SchedulerConfig(task_cgroup_enabled=False)))

        assert result.status == SKIP

    def test_skips_off_linux(self, make_config, tree, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "darwin")

        assert self._run(make_config()).status == SKIP

    def test_skips_inside_a_task(self, make_config, tree, monkeypatch):
        monkeypatch.setenv("ISTOTA_TASK_ID", "7")

        assert self._run(make_config()).status == SKIP

    def test_is_deployment_scoped(self):
        assert doctor.CHECK_SCOPES[self.NAME] == DEPLOYMENT


class TestProxyPeerCheck:
    """`security.proxy_peer_check` — ISSUE-550."""

    NAME = "security.proxy_peer_check"

    def _run(self, config):
        return _by_name(run_checks(config, only=(self.NAME,)))[self.NAME]

    def _users(self, make_config, n):
        from istota.config import UserConfig

        return make_config(users={f"u{i}": UserConfig() for i in range(n)})

    def test_fails_where_no_peer_can_be_read(self, make_config, monkeypatch):
        from istota.sandbox import peer_process

        monkeypatch.setattr(peer_process, "supported", lambda: False)
        result = self._run(make_config())
        assert result.status == FAIL
        assert "refuses every connection" in result.detail

    @pytest.mark.parametrize(
        "sandboxed,users", [(True, 3), (False, 1)], ids=["sandboxed", "unsandboxed-one-user"]
    )
    def test_ok(self, make_config, monkeypatch, sandboxed, users):
        monkeypatch.setattr(doctor, "_deployment_sandboxing", lambda c, p: (sandboxed, ""))
        monkeypatch.setattr(doctor, "_ptrace_scope", lambda: 0)
        assert self._run(self._users(make_config, users)).status == OK

    @pytest.mark.parametrize("scope", [0, 1, None])
    def test_warns_unsandboxed_multi_user_whatever_ptrace_says(
        self, make_config, monkeypatch, scope,
    ):
        # A closed ptrace does not stop one task planting code in a file
        # another executes, so it must not turn the finding into an OK.
        monkeypatch.setattr(doctor, "_deployment_sandboxing", lambda c, p: (False, ""))
        monkeypatch.setattr(doctor, "_ptrace_scope", lambda: scope)
        result = self._run(self._users(make_config, 2))
        assert result.status == WARN
        assert "best-effort" in result.detail
        assert ("read its memory" in result.detail) == (scope == 0)

    def test_skips_with_the_proxy_off(self, make_config):
        from istota.config import SecurityConfig

        config = make_config(security=SecurityConfig(skill_proxy_enabled=False))
        assert self._run(config).status == SKIP

    def test_stays_out_of_the_config_load_prefix(self):
        # `security.skill_proxy` runs inside every `load_config`; this check
        # imports the executor through the sandbox lookup and must not.
        from istota.config import CONFIG_LOAD_CHECKS

        assert not any(self.NAME.startswith(p) for p in CONFIG_LOAD_CHECKS)

    def test_ptrace_scope_reads_absent_yama_as_open(self, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.platform, "system", lambda: "Linux")
        assert doctor._ptrace_scope(tmp_path / "missing") == 0
        (tmp_path / "scope").write_text("2\n")
        assert doctor._ptrace_scope(tmp_path / "scope") == 2


#: The two variables `build_task_runtime` sets in a non-daemon process.
_NON_DAEMON_MARKERS = ("ISTOTA_TASK_ID", "ISTOTA_SANDBOXED")
_MODEL_CREDENTIALS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def _clear_env(monkeypatch, *names):
    for name in names:
        monkeypatch.delenv(name, raising=False)


class TestSkillModelCredential:
    """`security.skill_model_credential` — ISSUE-409.

    `code_review`'s reviewers had no credential while the daemon's own brain
    worked, so the only way to find out was to run a review. Both halves are
    driven with the daemon environment controlled.
    """

    WIRING = "security.skill_model_credential.wiring"
    VALUE = "security.skill_model_credential.value"

    def _run(self, config):
        return _by_name(
            run_checks(config, only=("security.skill_model_credential",))
        )

    def test_wiring_ok_and_value_ok(self, make_config, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        results = self._run(make_config())
        wiring = results[self.WIRING]
        assert wiring.status == OK
        assert "code_review" in wiring.detail
        value = results[self.VALUE]
        assert value.status == OK
        # The name, never the value: a CheckResult is rendered into the boot
        # log and the admin dashboard.
        assert "CLAUDE_CODE_OAUTH_TOKEN" in value.detail
        assert "sk-ant-oat-test" not in value.detail

    def test_a_renamed_skill_fails_the_wiring(self, make_config, monkeypatch):
        """The drift guard, and the only one that catches a *re*-regression:
        `SKILL_MODEL_CALLERS` matches skill names at task-build time, so a
        rename silently stops the injection with no import to break."""
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        monkeypatch.setattr(
            doctor_executor, "SKILL_MODEL_CALLERS", frozenset({"code_reviewe"}),
        )
        results = self._run(make_config())
        wiring = results[self.WIRING]
        assert wiring.status == FAIL
        assert "code_reviewe" in wiring.detail
        # Nothing to say about a credential for a skill that does not resolve.
        assert self.VALUE not in results

    def test_a_renamed_daemon_credential_skill_fails_the_wiring(self, make_config, monkeypatch):
        """`SKILL_DAEMON_CREDENTIAL_VARS` is keyed by skill name the same way,
        so a renamed servarr directory would stop its keys with nothing to say
        so; the same half reports it."""
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        monkeypatch.setattr(
            doctor_executor, "SKILL_DAEMON_CREDENTIAL_VARS",
            {"servar": frozenset({"ISTOTA_SERVARR_RADARR_API_KEY"})},
        )
        wiring = self._run(make_config())[self.WIRING]
        assert wiring.status == FAIL
        assert "servar" in wiring.detail
        assert "SKILL_DAEMON_CREDENTIAL_VARS" in wiring.remedy

    @pytest.mark.parametrize(
        "extra_env",
        [
            {},
            # The negative control for the marker set: the daemon's own
            # environment carries `ISTOTA_*` variables too, so a namespace test
            # rather than named markers would swallow the FAIL everywhere.
            {"ISTOTA_CONFIG_PATH": "/etc/istota/config.toml", "ISTOTA_ADMINS_FILE": "/etc/istota/admins"},
        ],
        ids=["clean-env", "unrelated-istota-variables"],
    )
    def test_no_credential_fails(self, make_config, monkeypatch, extra_env):
        """The positive control for the whole `.value` half. The markers are
        deleted explicitly: every skip below is a way for this to stop
        reaching FAIL quietly."""
        _clear_env(monkeypatch, *_MODEL_CREDENTIALS, *_NON_DAEMON_MARKERS)
        for name, value in extra_env.items():
            monkeypatch.setenv(name, value)
        results = self._run(make_config())
        assert results[self.WIRING].status == OK
        assert results[self.VALUE].status == FAIL

    def test_an_api_key_stack_passes(self, make_config, monkeypatch):
        """Under `auth = "api_key"` the copy is the anthropic provider's key,
        named by its provider variable and never by value."""
        _clear_env(monkeypatch, *_MODEL_CREDENTIALS, *_NON_DAEMON_MARKERS)
        config = make_config()
        config.brain.claude_code.auth = "api_key"
        config.providers["anthropic"].api_key = "sk-ant-api-test"
        value = self._run(config)[self.VALUE]
        assert value.status == OK
        assert "ISTOTA_PROVIDER_ANTHROPIC_API_KEY" in value.detail
        assert "sk-ant-api-test" not in value.detail

    def test_the_legacy_variable_alone_counts_through_the_transition_row(self, make_config, monkeypatch):
        """With no token and auth unset, `ANTHROPIC_API_KEY` derives "api_key";
        the loader reads it as the anthropic provider's key."""
        _clear_env(monkeypatch, *_MODEL_CREDENTIALS, *_NON_DAEMON_MARKERS)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test")
        config = make_config()
        config.providers["anthropic"].api_key = "sk-ant-api-test"
        value = self._run(config)[self.VALUE]
        assert value.status == OK

    def test_the_value_half_skips_on_the_native_brain(self, make_config, monkeypatch):
        """code_review runs on the configured brain, and on native it
        authenticates with the brain's own key, so an absent Anthropic
        credential is no failure there."""
        from istota.config import BrainConfig

        _clear_env(monkeypatch, *_MODEL_CREDENTIALS, *_NON_DAEMON_MARKERS)
        value = self._run(make_config(brain=BrainConfig(kind="native")))[self.VALUE]
        assert value.status == SKIP
        assert "native" in value.detail

    def test_the_value_half_skips_with_the_proxy_off(self, make_config, monkeypatch):
        """No injection and no strip: the CLI is re-exec'd with the daemon's
        own environment, so whatever authenticates the daemon authenticates it."""
        from istota.config import SecurityConfig

        _clear_env(monkeypatch, *_MODEL_CREDENTIALS)
        config = make_config(security=SecurityConfig(skill_proxy_enabled=False))
        assert self._run(config)[self.VALUE].status == SKIP

    @pytest.mark.parametrize("marker", _NON_DAEMON_MARKERS)
    def test_the_value_half_cannot_answer_from_a_task_env(
        self, make_config, monkeypatch, marker
    ):
        """`istota doctor` is also a command a task can run, and a task's env is
        the one ISSUE-390 strips the Claude credential out of, so absence there
        says nothing about the daemon. Reading it as the daemon's answer
        reported FAIL, and exited 1, about a deployment whose reviews worked."""
        _clear_env(monkeypatch, *_MODEL_CREDENTIALS, *_NON_DAEMON_MARKERS)
        monkeypatch.setenv(marker, "1")
        value = self._run(make_config())[self.VALUE]
        assert value.status == SKIP
        # What was observed, which is the marker rather than a verdict.
        assert marker in value.detail

    def test_the_scan_override_says_nothing_about_whose_env_this_is(
        self, make_config, monkeypatch
    ):
        """An operator may set `PRECOMMIT_SCANS_REQUIRED` on the daemon, so it
        must not turn this FAIL into a SKIP. A cron `command` job carries
        `ISTOTA_TASK_ID` (`test_confined_command.py`)."""
        _clear_env(monkeypatch, *_MODEL_CREDENTIALS, *_NON_DAEMON_MARKERS)
        monkeypatch.setenv("PRECOMMIT_SCANS_REQUIRED", "1")
        assert self._run(make_config())[self.VALUE].status == FAIL

    def test_the_wiring_half_still_answers_from_a_task_env(
        self, make_config, monkeypatch
    ):
        """The drift guard reads the skill index and the config, never the
        environment, so it is sound wherever it runs."""
        _clear_env(monkeypatch, *_MODEL_CREDENTIALS)
        monkeypatch.setenv("ISTOTA_TASK_ID", "4213")
        assert self._run(make_config())[self.WIRING].status == OK

        monkeypatch.setattr(
            doctor_executor, "SKILL_MODEL_CALLERS", frozenset({"code_reviewe"}),
        )
        assert self._run(make_config())[self.WIRING].status == FAIL

    def test_a_credential_present_in_a_task_env_still_counts(
        self, make_config, monkeypatch
    ):
        """`build_clean_env` copies the token into every task's env, so presence
        is positive evidence wherever it is read; only absence is unanswerable."""
        monkeypatch.setenv("ISTOTA_TASK_ID", "4213")
        monkeypatch.setenv("ISTOTA_SANDBOXED", "1")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        value = self._run(make_config())[self.VALUE]
        assert value.status == OK
        assert "sk-ant-oat-test" not in value.detail

    def test_a_disabled_skill_skips(self, make_config, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
        config = make_config()
        config.disabled_skills = ["code_review"]
        results = self._run(config)
        assert results[self.WIRING].status == SKIP
        assert self.VALUE not in results


class TestSecretKey:
    """`security.secret_key` — the master Fernet key for the secrets store.

    With no ``ISTOTA_SECRET_KEY`` every stored credential is unreachable, and
    `_native_key_holders` reports *0 holders* rather than an error, so the
    absence read as "nobody has configured a credential". The standalone wizard
    generated none for seven weeks and nothing said so.
    """

    NAME = "security.secret_key"

    @pytest.fixture(autouse=True)
    def _clear(self, monkeypatch):
        _clear_env(monkeypatch, "ISTOTA_SECRET_KEY", *_NON_DAEMON_MARKERS)

    def _run(self, config):
        return _by_name(run_checks(config, only=(self.NAME,)))[self.NAME]

    @pytest.mark.parametrize(
        "extra_env",
        [
            {},
            # The daemon's own environment carries `ISTOTA_*` variables, so a
            # namespace test would skip everywhere and never fail.
            {"ISTOTA_CONFIG_PATH": "/etc/istota/config.toml"},
        ],
        ids=["clean-env", "unrelated-istota-variable"],
    )
    def test_absent_fails(self, make_config, monkeypatch, extra_env):
        """The positive control for the whole check: every skip below is a way
        for it to stop reaching FAIL quietly."""
        for name, value in extra_env.items():
            monkeypatch.setenv(name, value)
        result = self._run(make_config())
        assert result.status == FAIL
        assert result.remedy
        # The consequence, not just the absence: it is what made the gap invisible.
        assert "credential" in result.detail.lower()

    def test_too_short_fails_naming_the_floor_and_the_length(
        self, make_config, monkeypatch
    ):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "changeme")
        result = self._run(make_config())
        assert result.status == FAIL
        assert str(secrets_store._MIN_KEY_LEN) in result.detail
        # The length is not the value.
        assert "8" in result.detail
        assert "changeme" not in result.detail
        assert "changeme" not in result.remedy

    def test_present_is_ok_and_never_reports_the_value(
        self, make_config, monkeypatch
    ):
        key = "0" * 24 + "5e171e15e171e15e" + "1" * 24
        monkeypatch.setenv("ISTOTA_SECRET_KEY", key)
        result = self._run(make_config())
        assert result.status == OK
        # Never the value, and never a prefix of it.
        assert "5e171e15e171e15e" not in result.detail
        assert "5e171e15e171e15e" not in result.remedy
        assert key[:8] not in result.detail

    @pytest.mark.parametrize("marker", _NON_DAEMON_MARKERS)
    def test_absence_in_a_non_daemon_env_skips(
        self, make_config, monkeypatch, marker
    ):
        """`build_clean_env` strips this name from every task env and
        `_PROXY_LOOKUP_BLOCKED` blocks it from the proxy, so absence inside a
        task is guaranteed and says nothing about the daemon."""
        monkeypatch.setenv(marker, "1")
        result = self._run(make_config())
        assert result.status == SKIP
        assert marker in result.detail

    def test_the_scan_override_does_not_excuse_a_missing_key(
        self, make_config, monkeypatch
    ):
        monkeypatch.setenv("PRECOMMIT_SCANS_REQUIRED", "1")
        assert self._run(make_config()).status == FAIL

    def test_presence_still_answers_from_a_non_daemon_env(
        self, make_config, monkeypatch
    ):
        """Ordering control: a key that is right there must not be swallowed by
        the skip."""
        monkeypatch.setenv("ISTOTA_SANDBOXED", "1")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
        assert self._run(make_config()).status == OK

    def test_the_remedy_names_the_stacks_key_file(self, make_config):
        result = self._run(make_config())
        assert result.status == FAIL
        assert "/data/.secret_key" in result.remedy

    def test_the_stack_remedy_names_no_serve_env_file(self, make_config, tmp_path):
        """A loaded config always has a path, but only `istota serve` on a
        checkout reads the istota.env beside it."""
        config_path = tmp_path / "cfg" / "config.toml"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("")
        result = self._run(make_config(config_path=config_path))
        assert result.status == FAIL
        assert "istota serve" not in result.remedy
        assert "/data/.secret_key" in result.remedy

    def _with_env_file(self, make_config, tmp_path, env_file=None):
        from istota.config import WebConfig

        config_path = tmp_path / "cfg" / "config.toml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("")
        if env_file is not None:
            (config_path.parent / "istota.env").write_text(env_file)
        return make_config(web=WebConfig(auth="none"), config_path=config_path)

    def test_a_key_only_in_the_env_file_is_ok(self, make_config, tmp_path):
        """`cmd_serve` is the only thing that sources istota.env, so `istota
        doctor` in an operator's shell carries no marker and never read the
        file; taking its own env as the answer failed a correct install."""
        config = self._with_env_file(make_config, tmp_path, "ISTOTA_SECRET_KEY=" + "c" * 64 + "\n")
        result = self._run(config)
        assert result.status == OK
        assert "istota.env" in result.detail
        assert "c" * 8 not in result.detail

    def test_a_short_key_in_the_env_file_fails(self, make_config, tmp_path):
        result = self._run(self._with_env_file(make_config, tmp_path, "ISTOTA_SECRET_KEY=tooshort\n"))
        assert result.status == FAIL
        assert str(secrets_store._MIN_KEY_LEN) in result.detail
        assert "tooshort" not in result.detail

    def test_an_env_file_without_the_key_still_fails(self, make_config, tmp_path):
        """The fallback must not turn a missing key into a pass just because a
        file is there."""
        config = self._with_env_file(make_config, tmp_path, "ISTOTA_WEB_INSECURE_COOKIES=1\n")
        assert self._run(config).status == FAIL

    def test_the_remedy_names_the_configs_own_env_file(self, make_config, tmp_path):
        """`istota serve` reads the env file beside whatever config it was
        given, so a hardcoded default names a path that may not exist."""
        config = self._with_env_file(make_config, tmp_path)
        result = self._run(config)
        assert result.status == FAIL
        assert str(Path(config.config_path).parent / "istota.env") in result.remedy

    def test_the_floor_is_read_from_the_secrets_store(
        self, make_config, monkeypatch
    ):
        """The drift guard: a raised floor must move the verdict here without
        any edit to doctor."""
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
        assert self._run(make_config()).status == OK
        monkeypatch.setattr(secrets_store, "_MIN_KEY_LEN", 65)
        assert self._run(make_config()).status == FAIL

    def test_scope_is_deployment(self):
        """A key is a property of an install; a bare `docker run` has none."""
        assert doctor.CHECK_SCOPES[self.NAME] == DEPLOYMENT

    # An empty `istota_secret_key` documents the secrets store as disabled, so
    # a deployment can legitimately run without one; the same absence on a
    # deployment that has stored something is the original defect. Only an
    # *observed* empty `secrets` table softens the verdict: a table that could
    # not be read has not established that nothing is stored.

    def _db_with_secrets(self, config, rows: int):
        """Create the framework DB and put `rows` rows in `secrets`."""
        import sqlite3

        db_path = Path(config.db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS secrets ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " user_id TEXT NOT NULL, service TEXT NOT NULL,"
                " key TEXT NOT NULL, encrypted_value BLOB NOT NULL,"
                " UNIQUE(user_id, service, key))"
            )
            for n in range(rows):
                conn.execute(
                    "INSERT INTO secrets (user_id, service, key, encrypted_value)"
                    " VALUES (?, ?, ?, ?)",
                    ("someone", "garmin", f"key{n}", b"ciphertext"),
                )
            conn.commit()
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "rows,status,healthy",
        [
            # Two rows exist and neither can be decrypted.
            (2, FAIL, False),
            (1, FAIL, False),
            # The documented opt-out: nothing is unreachable now, but every
            # future `istota secret ensure` will raise. `verdict` is unmoved by
            # a WARN, which keeps it out of the boot alert and every sweep.
            (0, WARN, True),
        ],
        ids=["two-stored", "one-stored", "observed-empty"],
    )
    def test_absence_against_the_store(self, make_config, rows, status, healthy):
        config = make_config()
        self._db_with_secrets(config, rows)
        result = self._run(config)
        assert result.status == status
        assert result.remedy
        if rows:
            assert str(rows) in result.detail
        assert doctor.verdict([result])[0] is healthy

    def test_an_unreadable_database_keeps_the_failure_and_creates_nothing(self, make_config):
        """Absence of the table is not evidence of an empty store. The count goes
        through `connect_read_only`, so a missing file is not created as a
        zero-byte database that later reads as corruption (ISSUE-458 dropped
        the backwards `-wal`/`-shm` half of that reason)."""
        config = make_config()
        db_path = Path(config.db_path)
        assert not db_path.exists()
        assert self._run(config).status == FAIL
        assert not db_path.exists()
        assert not db_path.with_suffix(db_path.suffix + "-wal").exists()
        assert not db_path.with_suffix(db_path.suffix + "-shm").exists()

    def test_a_present_key_never_reads_the_database(
        self, make_config, monkeypatch
    ):
        """The store's rows matter only once the key is absent."""
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
        config = make_config()
        self._db_with_secrets(config, 3)
        assert self._run(config).status == OK


def _bwrap(monkeypatch, available, checked=None):
    """Answer the sandbox-availability axis: the probe and the memo
    `effective_sandboxing_if_known` reads, which is a process global."""
    from istota import executor

    if available is not None:
        monkeypatch.setattr(executor, "_bwrap_available", lambda: available)
    monkeypatch.setattr(executor, "_bwrap_checked", available if checked is None else checked)


def _broken_availability(monkeypatch):
    from istota import executor

    def _boom(config):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(executor, "effective_sandboxing", _boom)


class TestSandboxCredentials:
    """`security.sandbox_credentials` — ISSUE-396.

    `load_config` warns on the sandbox-on/proxy-off pairing (ISSUE-393), but the
    boot log is read once at install; the Health pane and `istota doctor` are
    what an operator returns to. The finding must keep firing where the sandbox
    turns out not to be in force, the shape a check written around
    `effective_sandboxing` would most naturally go quiet on.
    """

    NAME = "security.sandbox_credentials"

    def _run(self, make_config, *, sandbox=True, proxy=False, **kwargs):
        from istota.config import SecurityConfig

        config = make_config(
            security=SecurityConfig(sandbox_enabled=sandbox, skill_proxy_enabled=proxy)
        )
        return run_checks(config, only=(self.NAME,), **kwargs)[0]

    def test_the_pairing_warns_and_names_the_credentials(self, make_config, monkeypatch):
        """The finding ISSUE-396 was filed for. Before the check existed the
        `only=` run came back empty and the indexing raised — the negative
        control for the whole class.

        The remedy is asserted here because `TestRegistry`'s sweep runs over
        `_dev_config`, which leaves the proxy on, so it never sees this WARN.
        """
        _bwrap(monkeypatch, True)
        r = self._run(make_config)

        assert r.status == WARN
        assert "every configured service credential" in r.detail
        assert "readable by the model" in r.detail
        assert "the sandbox is in force" in r.detail
        assert r.remedy.strip()
        assert "skill_proxy_enabled" in r.remedy
        # `tests/test_config.py` filters `caplog` on the load_config warning's
        # opening phrase, so this detail must not contain it.
        assert "sandbox_enabled with skill_proxy_enabled = false" not in r.detail
        assert "skill_proxy_enabled" in r.detail
        assert "sandbox_enabled" in r.detail

    @pytest.mark.parametrize(
        "sandbox,proxy,status,named",
        [
            # The single-user install's deliberate trust decision: the task runs
            # unconfined as the daemon user, so removing a variable from its env
            # is decorative rather than a boundary (ISSUE-393).
            (False, False, SKIP, "unconfined by design"),
            (True, True, OK, "injected per call"),
            (False, True, SKIP, None),
        ],
        ids=["both-off", "proxy-on", "sandbox-off-proxy-on"],
    )
    def test_the_shapes_it_stays_quiet_on(self, make_config, sandbox, proxy, status, named):
        # No availability patch: these return before anything reaches `executor`.
        r = self._run(make_config, sandbox=sandbox, proxy=proxy)
        assert r.status == status
        if named:
            assert named in r.detail

    def test_it_still_warns_where_bubblewrap_does_not_work(
        self, make_config, monkeypatch
    ):
        """The shipped Docker stack: the probe fails and every task runs
        unconfined while `sandbox_enabled` reads true. The credentials are in
        the task env on the strength of `skill_proxy_enabled` alone, so the
        operator has neither half of what they configured."""
        _bwrap(monkeypatch, False)
        r = self._run(make_config)

        assert r.status == WARN
        assert "every configured service credential" in r.detail
        assert "runtime.bwrap" in r.detail

    @pytest.mark.parametrize("cause", ["unprobed-cold-memo", "broken-lookup"])
    def test_an_unanswered_sandbox_state_keeps_the_warning(self, make_config, monkeypatch, cause):
        """A check whose subject is a boundary may not report a protection it
        did not look for (`runtime.session_log_dir` set the precedent), must not
        raise, and must not lose its finding: only the clause is in doubt."""
        if cause == "broken-lookup":
            _broken_availability(monkeypatch)
            r = self._run(make_config)
        else:
            _bwrap(monkeypatch, None, checked=None)
            r = self._run(make_config, probe=False)

        assert r.status == WARN
        assert "every configured service credential" in r.detail
        assert "unestablished" in r.detail

    def test_it_is_deployment_scoped_and_off_the_config_load_path(self):
        """`--scope image` must not select a posture an operator chose in a
        rendered config. Nor may `load_config` run it: it reaches
        `istota.executor`, which `TestConfigLoadPathStaysCheap` forbids there,
        and its WARN would be logged beside ISSUE-393's on every load."""
        from istota.config import CONFIG_LOAD_CHECKS

        assert doctor.CHECK_SCOPES[self.NAME] == DEPLOYMENT
        assert self.NAME not in CONFIG_LOAD_CHECKS

    def test_the_skill_proxy_check_is_unchanged(self, make_config):
        """ISSUE-396 rejected widening the existing SKIP, which reads as "not
        applicable" for a live exposure; the old result keeps its status."""
        from istota.config import SecurityConfig

        config = make_config(security=SecurityConfig(sandbox_enabled=True, skill_proxy_enabled=False))
        results = _by_name(run_checks(config, only=("security.skill_proxy",)))

        assert results["security.skill_proxy"].status == SKIP
        assert self.NAME not in results


class TestSandboxEffective:
    """`security.sandbox_effective` — the flag versus what the deployment got.

    `runtime.bwrap` asks whether bubblewrap is installed and runnable, a
    property of the *image*. Whether a namespace can be created is a property of
    the *deployment*: the shipped compose file grants neither
    `seccomp:unconfined` nor `systempaths=unconfined`, so every task runs
    unsandboxed while `sandbox_enabled` reads true (ISSUE-381). The scope
    exclusion is asserted directly, since folding this onto `runtime.bwrap`
    would turn `tests/image/test_istota_image.py` red. The `probe=False` case is
    neither a pass nor a FAIL: a boundary check must not report a protection it
    did not look for, nor an exposure it did not observe.
    """

    NAME = "security.sandbox_effective"

    def _config(self, make_config, *, sandbox=True):
        from istota.config import SecurityConfig

        return make_config(security=SecurityConfig(sandbox_enabled=sandbox))

    def _run(self, config, **kwargs):
        return run_checks(config, only=(self.NAME,), **kwargs)[0]

    @pytest.mark.parametrize(
        "env,probe",
        [
            ({}, True),
            # The daemon probes at start-up, so `probe=False` with a warm memo
            # is not blind.
            ({}, False),
            # `ISTOTA_SANDBOXED` is set only where the sandbox really was in
            # force, so a task on the ISSUE-381 shape carries `ISTOTA_TASK_ID`
            # without it and its probe is valid; skipping on the whole marker
            # set would hide the deployment this check exists to report.
            ({"ISTOTA_TASK_ID": "1234"}, True),
        ],
        ids=["probed", "unprobed-warm-memo", "task-on-unconfined-deployment"],
    )
    def test_a_namespace_that_cannot_be_created_fails(self, make_config, monkeypatch, env, probe):
        """The ISSUE-381 shape. Before the check existed the `only=` run came
        back empty and `_run` raised — the negative control for the class.

        The remedy names both halves, since a container wants the two
        `security_opt` settings and a bare-metal host wants user namespaces.
        """
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        _bwrap(monkeypatch, False)
        r = self._run(self._config(make_config), probe=probe)

        assert r.status == FAIL
        assert "unsandboxed" in r.detail
        assert "seccomp:unconfined" in r.remedy
        assert "systempaths=unconfined" in r.remedy
        assert "unprivileged_userns_clone" in r.remedy

    def test_a_working_namespace_is_ok(self, make_config, monkeypatch):
        _bwrap(monkeypatch, True)
        r = self._run(self._config(make_config))

        assert r.status == OK
        assert not r.remedy

    def test_the_sandbox_being_off_skips(self, make_config):
        """The operator turned it off and knows. No availability patch: this
        branch returns before anything reaches `executor`."""
        r = self._run(self._config(make_config, sandbox=False))

        assert r.status == SKIP
        assert "sandbox_enabled" in r.detail

    def test_an_unprobed_run_with_a_cold_memo_settles_nothing_and_spawns_nothing(
        self, make_config, monkeypatch
    ):
        """Not a FAIL, since nothing observed an exposure, and not a silent OK,
        since nothing observed the boundary. The memo is read directly: the
        registry-wide no-spawn sweep runs with whatever memo state the worker
        carries, and a cold memo is the state that would spawn."""
        _bwrap(monkeypatch, None, checked=None)
        spawns = _spawn_spy(monkeypatch)
        r = self._run(self._config(make_config), probe=False)

        assert spawns == []
        assert r.status != FAIL
        assert r.status != OK
        assert "not probed on this run" in r.detail
        assert "unknown" in r.detail
        assert r.remedy.strip()

    def test_a_broken_availability_lookup_does_not_raise(self, make_config, monkeypatch):
        """A diagnostic must not raise, nor pass on a question it could not ask."""
        _broken_availability(monkeypatch)
        r = self._run(self._config(make_config))

        assert r.status != OK
        assert "the check itself raised" not in r.detail
        assert "could not be determined" in r.detail
        assert "unknown" in r.detail

    def test_a_probe_from_inside_a_sandbox_settles_nothing_and_asks_nothing(
        self, make_config, monkeypatch
    ):
        """The reported defect. A task's namespace is built with
        `--disable-userns`, so bwrap in there fails whatever the deployment can
        do; `istota doctor` run by a task reported every task unsandboxed, and
        exited 1, from inside a task whose masks were in place.

        The failing availability answer is what a real nested probe gives,
        which makes the first half a reproduction. The marker is read before
        either route to that answer, since a probe run and discarded would
        keep the failure one refactor from being read again.
        """
        monkeypatch.setenv("ISTOTA_SANDBOXED", "1")
        _bwrap(monkeypatch, False)
        r = self._run(self._config(make_config))

        assert r.status == SKIP
        assert "ISTOTA_SANDBOXED" in r.detail
        assert "unsandboxed" not in r.detail

        asked = self._record_availability(monkeypatch)
        assert self._run(self._config(make_config)).status == SKIP
        assert asked == []

    @staticmethod
    def _record_availability(monkeypatch):
        """Record both routes to the availability answer: `effective_sandboxing`
        under `probe=True` and `effective_sandboxing_if_known` under
        `probe=False`. A recorder on one would leave the other blind."""
        from istota import executor

        asked = []

        def _probed(config):
            asked.append("probed")
            return False

        def _memo(config):
            asked.append("memo")
            return False

        monkeypatch.setattr(executor, "effective_sandboxing", _probed)
        monkeypatch.setattr(executor, "effective_sandboxing_if_known", _memo)
        return asked

    def test_scope_image_never_selects_it(self, make_config, monkeypatch):
        """`tests/image/test_istota_image.py::test_no_check_fails` runs
        `doctor --scope image` with `probe=True` in a bare `docker run`. The
        recorder catches a run that happened and was filtered out afterwards."""
        asked = self._record_availability(monkeypatch)
        results = run_checks(self._config(make_config), scope=IMAGE)

        assert self.NAME not in {r.name for r in results}
        assert asked == [], "the check ran and was discarded rather than filtered"

    @pytest.mark.parametrize("probe,route", [(True, "probed"), (False, "memo")])
    def test_the_recorder_sees_each_route(self, make_config, monkeypatch, probe, route):
        """Positive controls for the test above, whose assertions also pass
        against a deleted check."""
        asked = self._record_availability(monkeypatch)
        results = run_checks(self._config(make_config), only=(self.NAME,), probe=probe)

        assert self.NAME in {r.name for r in results}
        assert asked == [route]

    def test_it_is_registered_deployment_scoped_and_neither_deep_nor_live(self):
        """`effective_sandboxing` memoizes its probe and the daemon has paid for
        it at start-up, so this needs no opt-in axis."""
        assert doctor.CHECK_SCOPES[self.NAME] == DEPLOYMENT
        assert self.NAME in {name for name, _ in CHECKS}
        assert self.NAME not in DEEP_CHECKS
        assert self.NAME not in LIVE_CHECKS

    def test_the_bwrap_check_is_unchanged(self, make_config, tmp_path, monkeypatch):
        """An installed, runnable bwrap on a host where the namespace is refused
        must still leave `runtime.bwrap` OK and IMAGE-scoped, which the image
        tier depends on; the finding lands on the deployment-scoped check."""
        _which_only(monkeypatch, "bwrap", _fake_bin(tmp_path / "bin" / "bwrap", "bubblewrap 0.11.0"))
        _bwrap(monkeypatch, False)
        results = _by_name(
            run_checks(self._config(make_config), only=("runtime.bwrap", self.NAME))
        )

        assert results["runtime.bwrap"].status == OK
        assert results["runtime.bwrap"].scope == IMAGE
        assert doctor.CHECK_SCOPES["runtime.bwrap"] == IMAGE
        assert results[self.NAME].status == FAIL


class TestCliNetwork:
    """`security.cli_network`: whether the `claude` CLI has a network namespace.

    The probe runs in `tests/linux/test_cli_namespace.py` with the real bwrap. Here a
    program stands in for what it found, and one test runs the real program without a
    namespace, which the check has to report.
    """

    NAME = "security.cli_network"
    PROXY = NAME + ".proxy"

    @pytest.fixture(autouse=True)
    def _a_linux_daemon(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        for name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        _bwrap(monkeypatch, True)

    def _run(self, make_config, *, kind="claude_code", sandbox=True, network=True, **kwargs):
        config = make_config()
        config.brain.kind = kind
        config.security.sandbox_enabled = sandbox
        config.security.network.enabled = network
        config.brain.claude_code.boundary = {"sandbox": sandbox, "network": network}
        return _by_name(run_checks(config, only=(self.NAME,), **kwargs))

    @staticmethod
    def _holds(monkeypatch, program, problem=None):
        """Start ``program`` in place of the probe's own, and say ``problem`` of it."""
        started = []

        @contextmanager
        def held(argv, env, *, cwd, namespace, extra_hosts=()):
            assert namespace
            yield cli_proxy.HeldCli(
                [sys.executable, "-c", program], dict(env), started=started.append,
                problem=lambda stderr="": problem, namespaced=True)

        monkeypatch.setattr(cli_proxy, "held_to_endpoint", held)
        return started

    def test_it_skips_where_no_brain_runs_the_cli(self, make_config, monkeypatch):
        monkeypatch.setenv("HTTPS_PROXY", "socks5://proxy.example:1080")
        results = self._run(make_config, kind="native")
        assert [r.status for r in results.values()] == [SKIP]

    @pytest.mark.parametrize("platform, off, said", [
        ("linux", {"sandbox": False}, "sandbox_enabled"),
        ("linux", {"network": False}, "[security.network]"),
        ("darwin", {}, "Linux"),
    ], ids=["no sandbox", "no network isolation", "macOS"])
    def test_it_says_which_setup_has_none(self, make_config, monkeypatch, platform, off, said):
        monkeypatch.setattr(sys, "platform", platform)
        started = self._holds(monkeypatch, "")
        r = self._run(make_config, **off)[self.NAME]
        assert r.status == SKIP and started == []
        assert "by its proxy settings only" in r.detail and said in r.detail

    def test_a_namespace_that_cannot_be_made_warns(self, make_config, monkeypatch):
        _bwrap(monkeypatch, False)
        r = self._run(make_config)[self.NAME]
        assert r.status == WARN and "by its proxy settings only" in r.detail
        assert r.remedy == doctor._SANDBOX_EFFECTIVE_REMEDY

    def test_inside_a_task_it_cannot_tell(self, make_config, monkeypatch):
        monkeypatch.setenv("ISTOTA_SANDBOXED", "1")
        started = self._holds(monkeypatch, "")
        assert self._run(make_config)[self.NAME].status == SKIP and started == []

    @pytest.mark.parametrize("known, status", [(True, OK), (None, SKIP)], ids=["known", "cold memo"])
    def test_without_a_probe_it_starts_nothing(self, make_config, monkeypatch, known, status):
        from istota import executor

        monkeypatch.setattr(executor, "_bwrap_checked", known)
        spawns = _spawn_spy(monkeypatch, "run", "Popen")
        r = self._run(make_config, probe=False)[self.NAME]
        assert r.status == status and spawns == []
        assert ("not tried" if known else "not probed") in r.detail

    @pytest.mark.parametrize("found, status, said", [
        (["ConnectionRefusedError", "403"], OK, "reaches its proxy and nothing else"),
        (["connected", "403"], FAIL, "127.0.0.1"),
        (["ConnectionRefusedError", "200"], FAIL, "answered 200"),
    ], ids=["held", "reached the daemon", "open proxy"])
    def test_with_a_probe_it_says_what_was_reached(self, make_config, monkeypatch, found, status, said):
        started = self._holds(monkeypatch, f"print({json.dumps(found)!r})")
        r = self._run(make_config)[self.NAME]
        assert r.status == status and said in r.detail
        assert len(started) == 1 and started[0] > 0

    @pytest.mark.parametrize("program, problem, said", [
        ("raise SystemExit(1)", "bwrap: No permissions", "bwrap: No permissions"),
        ("raise SystemExit('it broke')", None, "it broke"),
    ], ids=["no namespace", "no answer"])
    def test_a_probe_that_did_not_run_fails_with_the_reason(
            self, make_config, monkeypatch, program, problem, said):
        self._holds(monkeypatch, program, problem)
        r = self._run(make_config)[self.NAME]
        assert r.status == FAIL and said in r.detail

    def test_a_probe_that_hangs_is_ended(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor, "PROBE_TIMEOUT", 0)
        self._holds(monkeypatch, "import time; time.sleep(60)")
        r = self._run(make_config)[self.NAME]
        assert r.status == FAIL and "timed out" in r.detail

    def test_the_real_program_without_a_namespace_fails(self, make_config, monkeypatch, caplog):
        """And the question it asks the proxy is not logged as a refused CLI's."""
        held = cli_proxy.held_to_endpoint
        monkeypatch.setattr(cli_proxy, "held_to_endpoint", lambda *args, **kwargs: held(
            *args, **{**kwargs, "namespace": False}))
        r = self._run(make_config)[self.NAME]
        assert r.status == FAIL
        assert "127.0.0.1" in r.detail and "answered" not in r.detail
        assert "was refused" not in caplog.text

    @pytest.mark.parametrize("proxy, bypass, warns", [
        ("socks5://u:secret@proxy.example:1080", "", True),
        ("socks5://proxy.example:1080", "api.anthropic.com", False),
        ("http://proxy.example:3128", "", False),
        ("https://proxy.example:3128", "", False),
    ], ids=["socks", "endpoint in NO_PROXY", "http", "https"])
    def test_a_socks_proxy_warns_beside_it(self, make_config, monkeypatch, proxy, bypass, warns):
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        monkeypatch.setenv("NO_PROXY", bypass)
        self._holds(monkeypatch, "print('[\"ConnectionRefusedError\", \"403\"]')")
        results = self._run(make_config)
        assert results[self.NAME].status == OK
        assert (self.PROXY in results) is warns
        if warns:
            assert results[self.PROXY].status == WARN
            assert "socks5" in results[self.PROXY].detail and "secret" not in results[self.PROXY].detail

    def test_it_is_deployment_scoped_and_neither_deep_nor_live(self):
        assert doctor.CHECK_SCOPES[self.NAME] == DEPLOYMENT
        assert self.NAME not in DEEP_CHECKS | LIVE_CHECKS


class TestForgeGating:
    """Every `developer.*` check inherits today's gating. Without this, a
    tokenless developer-skill deployment goes from silent to alerting."""

    def test_skips_when_the_skill_is_off(self, make_config):
        results = run_checks(make_config(), only=("developer.",))
        assert results
        assert all(r.status == SKIP for r in results)

    def test_skips_without_repos_dir(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path, repos_dir="")
        results = run_checks(config, only=("developer.",))
        assert all(r.status == SKIP for r in results)

    def test_without_a_token_the_binary_checks_skip_and_the_policy_check_runs(
        self, make_config, tmp_path
    ):
        """`forge_cli_permit` validation is about the config file, not about
        whether a credential happens to be wired yet."""
        config = _dev_config(make_config, tmp_path, gitlab_token="", github_token="")
        results = _by_name(run_checks(config, only=("developer.",)))
        assert results["developer.forge_binaries.gh"].status == SKIP
        assert results["developer.forge_config_drift.gh"].status == SKIP
        assert results["developer.forge_policy"].status != SKIP

    GATED = ("developer.forge_binaries", "developer.forge_config_drift", "developer.forge_wrapper_shadowing")

    def _skipped(self, config, binaries=("gh", "glab")):
        return {result.status == SKIP for result in run_checks(config, only=self.GATED, probe=False)
                if result.name.rsplit(".", 1)[1] in binaries}

    def test_a_connected_account_makes_them_run_without_the_key_that_opens_it(
        self, make_config, tmp_path, monkeypatch
    ):
        config = _dev_config(make_config, tmp_path, gitlab_token="")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        _connect_forge(config, "bob", "github")
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        assert self._skipped(config) == {False}
        # An install from before `tea` was shipped has none, and nobody who would miss it.
        assert self._skipped(config, ["tea"]) == {True}
        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        _connect_forge(config, "carol", "gitea")
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        assert self._skipped(config, ["tea"]) == {False}

    def test_a_token_that_was_copied_and_given_up_by_everybody_does_not(self, make_config, tmp_path):
        """A `[developer]` token still to be copied counts, since its users are about to have it."""
        from istota import db

        config = _dev_config(make_config, tmp_path)
        db.init_db(config.db_path)
        assert self._skipped(config) == {False}
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, "_forge_accounts", "imported:gitlab", "alice", "daemon")
        assert self._skipped(config) == {True}

    def test_a_database_from_before_the_accounts(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path, gitlab_token="")
        sqlite3.connect(config.db_path).execute("CREATE TABLE secrets (user_id TEXT)")
        results = run_checks(config, only=self.GATED, probe=False)
        assert {result.status for result in results} == {SKIP}
        assert "could not be read" in results[0].detail
        config.developer.gitlab_token = "t" * 20
        assert self._skipped(config) == {False}


class TestForgeBinaries:
    def _run(self, config, **kwargs):
        return _by_name(run_checks(config, only=("developer.forge_binaries",), **kwargs))

    def test_present_and_executable_is_ok_one_image_scoped_result_per_binary(
        self, make_config, tmp_path
    ):
        _fake_bin(tmp_path / "bin" / "gh", "gh version 2.98.0 (2026-01-01)")
        _fake_bin(tmp_path / "bin" / "glab", "glab 1.114.0")
        results = self._run(_dev_config(make_config, tmp_path))
        assert {name: r.status for name, r in results.items()} == {
            "developer.forge_binaries.gh": OK,
            "developer.forge_binaries.glab": OK,
            "developer.forge_binaries.tea": SKIP,
        }
        assert {r.scope for r in results.values()} == {IMAGE}

    def test_tea_is_checked_for_a_gitea_account_and_its_colours_are_left_out(
        self, make_config, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        config = _dev_config(make_config, tmp_path)
        _connect_forge(config, "bob", "gitea", url="https://git.example.com")
        tea = self._run(config)["developer.forge_binaries.tea"]
        assert tea.status == FAIL and "tea_bin_path" in tea.remedy
        # `tea` prints these with no terminal to print them to.
        _fake_bin(tmp_path / "bin" / "tea", "Version: \x1b[1m0.14.2\x1b[0m\tgolang: 1.26")
        tea = self._run(config)["developer.forge_binaries.tea"]
        assert tea.status == OK
        assert tea.detail.endswith("Version: 0.14.2\tgolang: 1.26")

    def test_missing_binary_fails(self, make_config, tmp_path):
        """The ISSUE-263 shape: `os.execve` onto a path that does not exist."""
        gh = self._run(_dev_config(make_config, tmp_path))["developer.forge_binaries.gh"]
        assert gh.status == FAIL
        assert str(tmp_path / "bin" / "gh") in gh.detail
        assert gh.remedy

    @pytest.mark.parametrize(
        "probe,status,named",
        [
            # `check_forge_versions` was deleted as redundant, which is only
            # true while `_binary_status` executes `--version` under probe.
            (True, FAIL, "exited 1"),
            # Nothing may shell out on the probe-disabled path, and the result
            # has to say that nothing ran.
            (False, OK, "not executed"),
        ],
        ids=["probe", "no-probe"],
    )
    def test_a_binary_that_exits_nonzero(self, make_config, tmp_path, probe, status, named):
        _fake_bin(tmp_path / "bin" / "gh", "boom", exit_code=1)
        _fake_bin(tmp_path / "bin" / "glab", "glab 1.114.0")
        results = self._run(_dev_config(make_config, tmp_path), probe=probe)
        assert results["developer.forge_binaries.gh"].status == status
        assert named in results["developer.forge_binaries.gh"].detail
        assert results["developer.forge_binaries.glab"].status == OK

    def test_present_but_not_executable_fails(self, make_config, tmp_path):
        path = tmp_path / "bin" / "gh"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o644)
        gh = self._run(_dev_config(make_config, tmp_path))["developer.forge_binaries.gh"]
        assert gh.status == FAIL
        assert "not executable" in gh.detail


class TestForgeConfigDrift:
    """`_resolve_real_bin`'s fallback is correct and load-bearing, and it hides
    the stale-config condition. This check restores that signal. It never fails."""

    def _drift(self, config):
        results = run_checks(config, only=("developer.forge_config_drift",))
        assert all(r.status != FAIL for r in results)
        return _by_name(results)["developer.forge_config_drift.gh"]

    def test_configured_path_that_exists_and_resolves_to_itself_is_ok(
        self, make_config, tmp_path
    ):
        _fake_bin(tmp_path / "bin" / "gh")
        _fake_bin(tmp_path / "bin" / "glab")
        assert self._drift(_dev_config(make_config, tmp_path)).status == OK

    def test_stale_configured_path_warns_naming_both(self, make_config, tmp_path, monkeypatch):
        """The retained-volume upgrade: `config.toml` predates the binaries, so
        resolution falls through to the image location."""
        from istota.skills import developer as developer_skill

        shipped = _fake_bin(tmp_path / "image" / "gh")
        stale = "/usr/local/bin/gh"
        original_exists = doctor.Path.exists
        monkeypatch.setattr(
            doctor.Path,
            "exists",
            lambda path: False if str(path) == stale else original_exists(path),
        )
        monkeypatch.setattr(
            developer_skill.os.path,
            "exists",
            lambda path: False if str(path) == stale else original_exists(doctor.Path(path)),
        )
        monkeypatch.setitem(developer_skill._IMAGE_BIN, "gh", str(shipped))
        drift = self._drift(_dev_config(make_config, tmp_path, gh_bin_path=str(stale)))
        assert drift.status == WARN
        assert stale in drift.detail
        assert str(shipped) in drift.detail
        assert drift.remedy

    def test_an_explicit_missing_path_does_not_contradict_itself(self, make_config, tmp_path):
        """`_resolve_real_bin` returns an explicitly chosen path as given, so one
        combined message would read "x but the wrapper will exec x"."""
        drift = self._drift(
            _dev_config(make_config, tmp_path, gh_bin_path=str(tmp_path / "nowhere" / "gh"))
        )
        assert drift.status == WARN
        assert "nothing exists there" in drift.detail
        assert "but the wrapper will exec" not in drift.detail


    @pytest.mark.parametrize("path,shipped,status,said", [
        # A config from before the key cannot name it, and the image has it.
        ("/usr/local/bin/tea", True, OK, "is at its default"),
        ("", True, OK, "is at its default"),
        ("/usr/local/bin/tea", False, WARN, "nothing exists there"),
        ("/opt/nowhere/tea", True, WARN, "nothing exists there"),
    ], ids=["default", "empty", "not-installed", "chosen-and-missing"])
    def test_tea_on_a_config_that_does_not_name_it(
        self, make_config, tmp_path, monkeypatch, path, shipped, status, said
    ):
        from istota.sandbox import forge_bin

        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        default = tmp_path / "local" / "tea"
        monkeypatch.setitem(forge_bin.FALLBACK_BIN, "tea", str(default))
        monkeypatch.setitem(forge_bin.IMAGE_BIN, "tea", str(tmp_path / "image" / "tea"))
        monkeypatch.setattr(forge_bin.shutil, "which", lambda name: None)
        if shipped:
            _fake_bin(tmp_path / "image" / "tea")
        config = _dev_config(
            make_config, tmp_path,
            tea_bin_path=str(default) if path == "/usr/local/bin/tea" else path)
        _connect_forge(config, "bob", "gitea", url="https://git.example.com")
        drift = _by_name(run_checks(config, only=("developer.forge_config_drift",)))[
            "developer.forge_config_drift.tea"]
        assert drift.status == status
        assert said in drift.detail


class TestWrapperShadowing:
    """The question is "is something *unexpected* reachable by name", not "is a
    real forge binary on PATH" — the latter is true by design on the Ansible
    shape, which is what production runs."""

    def _gh(self, config):
        results = run_checks(config, only=("developer.forge_wrapper_shadowing",))
        return _by_name(results)["developer.forge_wrapper_shadowing.gh"]

    def test_nothing_on_path_is_ok(self, make_config, tmp_path, monkeypatch):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
        assert self._gh(_dev_config(make_config, tmp_path)).status == OK

    def test_an_unexpected_real_binary_on_path_fails(self, make_config, tmp_path, monkeypatch):
        """Someone apt-installed gh onto the image shape: the model's shell finds
        it before the per-task wrapper and skips the policy and the injection."""
        real = tmp_path / "path" / "gh"
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 64)
        real.chmod(0o755)
        _which_only(monkeypatch, "gh", real)
        # The deployment resolved something else entirely.
        _fake_bin(tmp_path / "bin" / "gh")
        gh = self._gh(_dev_config(make_config, tmp_path))
        assert gh.status == FAIL
        assert str(real) in gh.detail
        assert gh.remedy

    def test_the_configured_binary_on_path_is_ok(self, make_config, tmp_path, monkeypatch):
        """A real binary on PATH that is also the one config.toml names is the
        binary the wrapper would exec, so `which` finding it is correct."""
        installed = _fake_bin(tmp_path / "usr-bin" / "gh")
        _which_only(monkeypatch, "gh", installed)
        gh = self._gh(_dev_config(make_config, tmp_path, gh_bin_path=str(installed)))
        assert gh.status == OK
        assert "the binary this deployment resolved" in gh.detail

    def test_the_real_wrapper_on_path_is_ok(self, make_config, tmp_path, monkeypatch):
        """Copied from `forge_cli.py` itself, not hand-written to match: the
        per-task wrapper *is* a verbatim copy of that file."""
        import shutil as _shutil

        from istota.sandbox import forge_cli

        wrapper = tmp_path / "path" / "gh"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        _shutil.copy(forge_cli.__file__, wrapper)
        wrapper.chmod(0o755)
        _which_only(monkeypatch, "gh", wrapper)
        assert self._gh(_dev_config(make_config, tmp_path)).status == OK

    def test_the_sentinel_is_near_the_top_of_both_copies_of_the_wrapper(self):
        """`_looks_like_the_wrapper` reads only the file's head, and the devbox
        image ships a byte-identical copy under another name."""
        from istota.sandbox import forge_cli

        assert doctor._WRAPPER_SENTINEL in Path(forge_cli.__file__).read_bytes()[:8192]
        copy = Path(__file__).resolve().parents[1] / "docker/devbox/lib/istota_forge_cli.py"
        assert doctor._WRAPPER_SENTINEL in copy.read_bytes()[:8192]

    @pytest.mark.requires_dac
    def test_an_unreadable_binary_is_unknown_not_a_failure(
        self, make_config, tmp_path, monkeypatch
    ):
        """A permission bit is not evidence of a shadowing real binary."""
        opaque = tmp_path / "path" / "gh"
        opaque.parent.mkdir(parents=True, exist_ok=True)
        opaque.write_text("whatever")
        opaque.chmod(0o311)
        _which_only(monkeypatch, "gh", opaque)
        try:
            gh = self._gh(_dev_config(make_config, tmp_path))
        finally:
            opaque.chmod(0o644)
        assert gh.status == WARN
        assert gh.remedy


class TestForgePolicy:
    @pytest.mark.parametrize(
        "permits,status",
        [([], OK), (["gh not-a-real-verb-at-all"], WARN), (["gh nonsense"], WARN),
         (["tea nonsense"], WARN), (["tea logins"], OK),
         # Named with no CLI, and a rule for `tea` alone.
         (["logins"], OK)],
    )
    def test_permits(self, make_config, tmp_path, permits, status):
        config = _dev_config(make_config, tmp_path, forge_cli_permit=permits)
        r = run_checks(config, only=("developer.forge_policy",))[0]
        assert r.status == status
        if status == WARN:
            assert permits[0].split(" ", 1)[1] in r.detail


class TestGitlabReviewer:
    """ISSUE-289. `glab` finds a reviewer by username, and a value it cannot find
    fails inside the task, where only the model sees it. A save refuses one; an
    imported account keeps what `[developer]` had. It never fails."""

    @pytest.fixture
    def config(self, make_config, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        return _dev_config(make_config, tmp_path, gitlab_reviewer="1234567")

    def _run(self, config):
        r = run_checks(config, only=("developer.gitlab_reviewer",))[0]
        assert r.status != FAIL
        return r

    @pytest.mark.parametrize("reviewer,status,said", [
        ("reviewer-user", OK, ""),
        # Not naming a reviewer is a choice, not a misconfiguration.
        ("", OK, ""),
        # A GitLab username cannot be all digits, so this can only be the user id.
        ("1234567", WARN, "user id"),
        # The recipe expands `--reviewer $GITLAB_REVIEWER` unquoted.
        ("First Last", WARN, "whitespace"),
        # `str.isdigit` is Unicode-wide; Arabic-Indic digits are no user id.
        ("\u0661\u0662\u0663", OK, ""),
    ], ids=["username", "unset", "all-digits", "whitespace", "non-ascii-digits"])
    def test_each_accounts_own(self, config, reviewer, status, said):
        _connect_forge(config, "alice", reviewer="fine-user")
        _connect_forge(config, "bob", reviewer=reviewer)
        r = self._run(config)
        assert r.status == status
        assert said in r.detail
        if status == WARN:
            assert "bob" in r.detail and "alice" not in r.detail and r.remedy
            assert reviewer not in r.detail + r.remedy

    def test_the_operators_and_a_github_accounts_are_not_judged(self, config):
        _connect_forge(config, "alice", "github", reviewer="1234567")
        assert self._run(config).status == OK

    def test_skips_where_there_is_nothing_to_read(self, config, make_config, monkeypatch):
        from istota.config import DeveloperConfig

        assert self._run(make_config(developer=DeveloperConfig(enabled=False))).status == SKIP
        assert self._run(config).status == SKIP  # no database yet
        _connect_forge(config, "bob", reviewer="1234567")
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        assert self._run(config).status == SKIP


class TestForgeTransport:
    """The addresses in `[developer]`: a token is sent over https alone, so
    nobody can connect an account at a plain-HTTP one. It never fails."""

    def _run(self, make_config, tmp_path, **fields):
        r = run_checks(
            _dev_config(make_config, tmp_path, **{"gitlab_token": "", **fields}),
            only=("developer.forge_transport",),
        )[0]
        assert r.status != FAIL, r.detail
        return r

    def test_https_is_ok(self, make_config, tmp_path):
        r = self._run(make_config, tmp_path, gitlab_url="https://gitlab.com")
        assert r.status == OK
        # No address for Gitea or Forgejo is the ordinary state, with nothing to say about it.
        assert "gitea" not in r.detail

    @pytest.mark.parametrize("fields", [
        {"gitlab_url": "http://gitlab.internal:8080"},
        # No carve-out for localhost: a save refuses it as well.
        {"gitlab_url": "http://127.0.0.1:18080"},
        {"github_url": "http://ghe.internal"},
        {"gitea_url": "http://git.internal:3000"},
    ], ids=["gitlab", "loopback", "github", "gitea"])
    def test_plain_http_warns_naming_the_url(self, make_config, tmp_path, fields):
        r = self._run(make_config, tmp_path, **fields)
        assert r.status == WARN and r.remedy
        [(key, url)] = fields.items()
        assert f"{key} = {url}" in r.detail

    def test_a_url_carrying_a_credential_is_warned_about_and_redacted_visibly(
        self, make_config, tmp_path
    ):
        """Removing the userinfo silently would hide that the configured value
        carried a credential at all."""
        r = self._run(make_config, tmp_path, gitlab_url="https://bot:sekritvalue@gitlab.internal")

        assert r.status == WARN
        assert "sekritvalue" not in (r.detail + (r.remedy or "")), r.detail
        assert "@gitlab.internal" in r.detail, r.detail

    def test_a_malformed_url_does_not_turn_a_warning_into_a_failure(
        self, make_config, tmp_path
    ):
        """`urlsplit` raises on `http://[::1`; unguarded, `run_checks` reports a
        FAIL blaming the check for the operator's typo."""
        assert self._run(make_config, tmp_path, gitlab_url="http://[::1").status == WARN


class TestForgeAccounts:
    """`developer.forge_accounts`: what an operator has to act on in the users' own
    Git accounts and in what is left of the one in `[developer]`."""

    ADDRESSES = {"git.lan": ["192.168.1.20"], "git.example.com": ["93.184.216.36"]}

    @pytest.fixture
    def config(self, make_config, tmp_path, monkeypatch):
        from istota.sandbox import net_guard

        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        monkeypatch.setattr(net_guard, "resolve_host", lambda host, port: self.ADDRESSES.get(host, []))
        for name in ("ISTOTA_TASK_ID", "ISTOTA_SANDBOXED"):
            monkeypatch.delenv(name, raising=False)
        return _dev_config(make_config, tmp_path, gitlab_token="")

    def _run(self, config, probe=True):
        r = run_checks(config, only=("developer.forge_accounts",), probe=probe)[0]
        assert r.status != FAIL, r.detail
        assert "forge-token" not in r.detail + r.remedy and "t" * 20 not in r.detail + r.remedy
        return r

    def _imported(self, config, forge="gitlab"):
        from istota import db

        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, "_forge_accounts", f"imported:{forge}", "alice", "daemon")

    def test_counts_the_accounts_of_each_forge(self, config):
        _connect_forge(config, "alice")
        _connect_forge(config, "bob", url="https://git.example.com")
        _connect_forge(config, "bob", "github")
        r = self._run(config)
        assert (r.status, r.detail) == (OK, "3 Git accounts connected: 2 GitLab, 1 GitHub")

    def test_skips_with_development_off_and_without_a_database(self, config, make_config):
        from istota.config import DeveloperConfig

        assert self._run(make_config(developer=DeveloperConfig(enabled=False))).status == SKIP
        assert self._run(config).status == SKIP

    def test_a_devbox_user_has_an_account_with_development_off(self, config):
        _connect_forge(config, "bob", url="https://git.lan/")
        config.developer.enabled = False
        assert self._run(config).status == SKIP
        config.devbox.forge_users = ["bob"]
        r = self._run(config)
        assert (r.status, r.detail) == (OK, "1 Git account connected: 1 GitLab")

    def test_none_connected_is_ok(self, config):
        from istota import db

        db.init_db(config.db_path)
        r = self._run(config)
        assert (r.status, r.detail) == (OK, "no Git account is connected")

    def test_an_older_database_is_a_warning_that_says_what_makes_the_table(self, config):
        sqlite3.connect(config.db_path).execute("CREATE TABLE secrets (user_id TEXT)")
        r = self._run(config)
        assert r.status == WARN and "istota init" in r.remedy

    def test_an_unreadable_row_names_its_owner_and_forge(self, config, monkeypatch):
        _connect_forge(config, "alice")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "0badcafe" * 8)
        _connect_forge(config, "bob")
        _connect_forge(config, "tools", "github", kind="group")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", _FORGE_KEY)
        r = self._run(config)
        assert r.status == WARN
        assert "bob (GitLab)" in r.detail and "group tools (GitHub)" in r.detail
        assert "alice" not in r.detail
        assert "Settings > Connections" in r.remedy

    def test_an_unreadable_commit_identity_is_named(self, config, monkeypatch):
        _connect_forge(config, "alice")
        _connect_forge(config, "alice", "commit_identity", name="Alice", email="alice@example.com")
        assert self._run(config).status == OK
        _connect_forge(config, "alice", "commit_identity", name="", email="")
        assert "alice (commit identity)" in self._run(config).detail

    def test_a_private_server_needs_the_grant(self, config):
        _connect_forge(config, "bob", url="https://git.lan/")
        r = self._run(config)
        assert r.status == WARN
        assert "git.lan" in r.detail and "bob (GitLab)" in r.detail
        assert '"git.lan" = ["developer"]' in r.remedy
        config.developer.private_hosts = ["git.lan"]
        assert self._run(config).status == OK

    @pytest.mark.parametrize("operators", ["forge url", "extra host"])
    def test_an_address_the_operator_wrote_needs_none(self, config, operators):
        """The set a task's requests go by, so doctor does not warn about a server that works."""
        _connect_forge(config, "bob", url="https://git.lan")
        if operators == "forge url":
            config.developer.gitlab_url = "https://git.lan"
        else:
            config.security.network.extra_hosts = ["git.lan:443"]
        assert self._run(config).status == OK

    def test_without_a_probe_no_name_is_looked_up(self, config):
        _connect_forge(config, "bob", url="https://git.lan")
        assert self._run(config, probe=False).status == OK
        _connect_forge(config, "bob", url="https://10.0.0.7")
        assert '"10.0.0.7" = ["developer"]' in self._run(config, probe=False).remedy

    def test_a_copied_token_can_go(self, config):
        config.developer.gitlab_token = "t" * 20
        self._imported(config)
        r = self._run(config)
        assert r.status == WARN
        assert "can be removed" in r.detail
        assert "developer.gitlab_token" in r.remedy and "istota_developer_gitlab_token" in r.remedy
        config.developer.gitlab_token = ""
        assert self._run(config).status == OK

    def test_a_token_still_to_be_copied_is_ok_and_named(self, config):
        from istota import db

        db.init_db(config.db_path)
        config.developer.github_token = "t" * 20
        r = self._run(config)
        assert r.status == OK and "GitHub" in r.detail and "next start" in r.detail

    def test_a_token_at_an_http_address_was_given_to_nobody(self, config):
        from istota import db

        db.init_db(config.db_path)
        config.developer.gitlab_token = "t" * 20
        config.developer.gitlab_url = "http://git.example.com"
        r = self._run(config)
        assert r.status == WARN
        assert "GitLab" in r.detail and "developer.gitlab_url" in r.remedy and "https" in r.remedy

    def test_no_master_key(self, config, monkeypatch):
        config.developer.gitlab_token = "t" * 20
        _connect_forge(config, "bob", "github")
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        r = self._run(config)
        assert r.status == WARN and "ISTOTA_SECRET_KEY" in r.detail and "GitLab" in r.detail
        assert "1 saved" in r.detail and r.remedy
        # A task's environment never holds the key, so its absence there says nothing.
        monkeypatch.setenv("ISTOTA_TASK_ID", "7")
        assert self._run(config).status == SKIP

    def test_registered(self):
        from istota import doctor

        assert doctor.CHECK_SCOPES["developer.forge_accounts"] == doctor.DEPLOYMENT


class TestWebStatic:
    def test_skips_when_no_web_surface(self, make_config):
        r = run_checks(make_config(), only=("web.static",))[0]
        assert r.status == SKIP

    @pytest.mark.parametrize(
        "index,status",
        [(None, FAIL), ("", FAIL), ("<!doctype html><html></html>", OK)],
        ids=["missing-build", "empty-index", "present-build"],
    )
    def test_the_build(self, make_config, tmp_path, monkeypatch, index, status):
        from istota.config import WebConfig

        build = tmp_path / "build"
        if index is not None:
            build.mkdir()
            (build / "index.html").write_text(index)
        monkeypatch.setenv("ISTOTA_WEB_STATIC_DIR", str(build))
        r = run_checks(make_config(web=WebConfig(enabled=True)), only=("web.static",))[0]
        assert r.status == status
        if status == FAIL:
            assert r.remedy


class TestWebBuildCurrent:
    """ISSUE-428: whether the served bundle is current for this checkout's `web/`.

    `web.static` stays true across a stale bundle, which is what the issue
    reported: a frontend-only commit landed, every unit restarted, and the
    browser kept running old code. The predicate is "has `web/` changed since
    the build", not "is the stamp HEAD": the cron rebuilds only on a `web/`
    change, so the stamp trails HEAD nearly always and equality would warn on
    every ordinary deploy. These drive a real git repository, since the check
    shells out to `git diff`.
    """

    @staticmethod
    def _repo(root: Path):
        """A checkout with one `web/` file and one Python file."""

        def git(*args: str) -> str:
            env = dict(os.environ)
            env.update(
                {
                    "GIT_AUTHOR_NAME": "t",
                    "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@example.com",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_SYSTEM": "/dev/null",
                }
            )
            out = subprocess.run(
                ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True
            )
            return out.stdout.strip()

        root.mkdir(parents=True, exist_ok=True)
        git("init", "--initial-branch=main", ".")
        (root / "web").mkdir()
        (root / "web" / "app.svelte").write_text("<p>a</p>\n")
        (root / "app.py").write_text("x = 1\n")
        git("add", "-A")
        git("commit", "-m", "a")
        return git

    @staticmethod
    def _bundle(tmp_path, monkeypatch, version: str | None):
        build = tmp_path / "build"
        (build / "_app").mkdir(parents=True)
        (build / "index.html").write_text("<!doctype html>")
        if version is not None:
            (build / "_app" / "version.json").write_text('{"version":"%s"}' % version)
        monkeypatch.setenv("ISTOTA_WEB_STATIC_DIR", str(build))
        return build

    def _checkout(self, tmp_path, monkeypatch, then=None):
        """A real repository wired in as the checkout, with a bundle stamped at
        its first commit; `then` names a file to change in a second commit."""
        repo = tmp_path / "repo"
        git = self._repo(repo)
        self._bundle(tmp_path, monkeypatch, git("rev-parse", "HEAD"))
        if then is not None:
            (repo / then).write_text("changed\n")
            git("add", "-A")
            git("commit", "-m", "later")
        monkeypatch.setattr(doctor, "_repo_root", lambda: repo)
        return git

    def _run(self, make_config, **kwargs):
        from istota.config import WebConfig

        config = make_config(web=WebConfig(enabled=True))
        return run_checks(config, only=("web.build_current",), **kwargs)[0]

    def test_skips_when_no_web_surface(self, make_config):
        r = run_checks(make_config(), only=("web.build_current",))[0]
        assert r.status == SKIP

    @pytest.mark.parametrize(
        "version,named",
        [
            (None, None),
            # SvelteKit's default version is a build timestamp, which a
            # container image and a developer's own build both produce.
            ("1788110322364", "not stamped"),
        ],
        ids=["no-version", "not-stamped-with-a-commit"],
    )
    def test_skips_on_an_unusable_version(self, make_config, tmp_path, monkeypatch, version, named):
        self._bundle(tmp_path, monkeypatch, version)
        r = self._run(make_config)
        assert r.status == SKIP
        if named:
            assert named in r.detail

    def test_a_malformed_version_file_skips(self, make_config, tmp_path, monkeypatch):
        """Never raises: one caller is the daemon's boot sequence."""
        build = self._bundle(tmp_path, monkeypatch, "a" * 40)
        (build / "_app" / "version.json").write_text("{not json")
        assert self._run(make_config).status == SKIP

    def test_skips_when_there_is_no_checkout(self, make_config, tmp_path, monkeypatch):
        """A wheel install has the bundle and no repository to compare it to."""
        self._bundle(tmp_path, monkeypatch, "a" * 40)
        monkeypatch.setattr(doctor, "_repo_root", lambda: tmp_path / "nowhere")
        assert self._run(make_config).status == SKIP

    def test_skips_under_probe_false_rather_than_guessing(
        self, make_config, tmp_path, monkeypatch
    ):
        """The comparison needs git, and `probe=False` forbids spawning; it must
        not fall back to comparing shas for equality. The repository is real on
        purpose: against a missing path the no-checkout arm SKIPs before the
        spawn, so removing the probe gate left this passing."""
        self._checkout(tmp_path, monkeypatch)

        def _fail(*args, **kwargs):
            raise AssertionError("spawned under probe=False")

        monkeypatch.setattr(subprocess, "run", _fail)
        r = self._run(make_config, probe=False)
        assert r.status == SKIP, r.detail
        assert "not executed" in r.detail

    def test_skips_when_the_stamped_commit_is_unknown(self, make_config, tmp_path, monkeypatch):
        """A bundle can outlive a re-clone. Unanswerable, not stale."""
        self._bundle(tmp_path, monkeypatch, "a" * 40)
        repo = tmp_path / "repo"
        self._repo(repo)
        monkeypatch.setattr(doctor, "_repo_root", lambda: repo)
        r = self._run(make_config)
        assert r.status == SKIP
        assert "could not compare" in r.detail

    @pytest.mark.parametrize(
        "then", [None, "app.py"], ids=["built-from-head", "head-moved-without-web"]
    )
    def test_a_current_bundle_is_ok(self, make_config, tmp_path, monkeypatch, then):
        """The false positive this check must not have: after a Python-only
        commit the stamp trails HEAD while the bundle is byte-correct."""
        self._checkout(tmp_path, monkeypatch, then)
        r = self._run(make_config)
        assert r.status == OK, r.detail

    def test_a_web_change_since_the_build_warns(self, make_config, tmp_path, monkeypatch):
        """The reported condition, and the whole reason this check exists."""
        self._checkout(tmp_path, monkeypatch, "web/app.svelte")
        r = self._run(make_config)
        assert r.status == WARN, r.detail
        assert r.remedy
        # A WARN must not page anyone: the next auto-update tick clears it.
        assert doctor.verdict([r])[0] is True

    def test_the_git_call_carries_the_hardening_overrides(
        self, make_config, tmp_path, monkeypatch
    ):
        """Asserted on the argv, because behaviourally it cannot be observed:
        `git diff --quiet` runs no `diff.external` (measured), so this guards
        against a future change such as a dropped `--quiet`."""
        from istota.sandbox.git_hardening import GIT_HARDENING

        self._checkout(tmp_path, monkeypatch)
        seen = []
        real = doctor._run
        monkeypatch.setattr(doctor, "_run", lambda argv, **kw: seen.append(argv) or real(argv, **kw))
        self._run(make_config)

        assert seen, "the check never ran git"
        argv = seen[0]
        assert argv[0] == "git"
        for flag in GIT_HARDENING:
            assert flag in argv, f"{flag} missing from {argv}"


class TestSandboxMasks:
    def test_skips_when_bwrap_is_unavailable(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor, "_bwrap_usable", lambda: False)
        r = run_checks(make_config(), only=("sandbox.masks",), deep=True)[0]
        assert r.status == SKIP

    def test_skips_under_probe_false(self, make_config, monkeypatch):
        """The probe contract is unconditional. Checked before `_bwrap_usable`,
        which spawns a probe of its own."""

        def _fail(*args, **kwargs):
            raise AssertionError("spawned under probe=False")

        monkeypatch.setattr(doctor.subprocess, "run", _fail)
        r = run_checks(make_config(), only=("sandbox.masks",), deep=True, probe=False)[0]
        assert r.status == SKIP
        assert "probe disabled" in r.detail

    def test_timeout_is_reported_as_fail_not_a_hang(self, make_config, monkeypatch):
        monkeypatch.setattr(doctor, "_bwrap_usable", lambda: True)

        def _timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="bwrap", timeout=30)

        monkeypatch.setattr(doctor.subprocess, "run", _timeout)
        r = run_checks(make_config(), only=("sandbox.masks",), deep=True)[0]
        assert r.status == FAIL
        assert "timed out" in r.detail.lower()


class TestRendering:
    @pytest.mark.parametrize(
        "statuses,code",
        [((OK, FAIL), 1), ((OK, WARN, SKIP), 0), ((), 0)],
        ids=["any-fail", "no-fail", "nothing"],
    )
    def test_exit_code(self, statuses, code):
        results = [CheckResult(f"c.{i}", s, "x", remedy="fix it") for i, s in enumerate(statuses)]
        assert exit_code(results) == code

    def test_render_json_round_trips(self):
        results = [
            CheckResult("a.b", OK, "fine", scope=IMAGE),
            CheckResult("c.d", FAIL, "broken", remedy="fix it"),
        ]
        parsed = json.loads(render_json(results, secrets=()))
        assert isinstance(parsed, list)
        assert parsed[0] == {
            "name": "a.b",
            "status": OK,
            "detail": "fine",
            "remedy": "",
            "scope": IMAGE,
            "code": "",
        }
        assert parsed[1]["remedy"] == "fix it"

    def test_render_json_is_valid_even_when_checks_failed(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path)
        json.loads(render_json(run_checks(config), secrets=doctor.config_secrets(config)))

    def test_secrets_is_required_so_the_boundary_cannot_be_fail_open(self):
        """`render_json` crosses an HTTP boundary to the admin dashboard, so
        omitting `secrets` has to be a decision, spelled `secrets=()`."""
        results = [CheckResult("a.b", OK, "fine")]
        with pytest.raises(TypeError):
            render_json(results)
        with pytest.raises(TypeError):
            render_text(results)

    @pytest.mark.parametrize("render", [render_json, render_text], ids=["json", "text"])
    def test_a_credential_in_a_detail_or_remedy_is_redacted(self, render):
        """Check authors are forbidden from putting credentials in `detail`;
        the renderer does not take their word for it."""
        secret = "NOT-A-REAL-TOKEN-aaaaaaaa"
        results = [CheckResult("x.y", FAIL, f"token {secret} rejected", remedy=f"rotate {secret}")]
        rendered = render(results, secrets=[secret])
        assert secret not in rendered
        assert "[redacted]" in rendered

    def test_render_json_redaction_ignores_empty_secrets(self):
        results = [CheckResult("x.y", OK, "all good")]
        rendered = render_json(results, secrets=["", None])
        assert "all good" in rendered

    def test_render_text_groups_by_prefix_and_indents_remedies(self):
        results = [
            CheckResult("runtime.platform", OK, "Linux x86_64"),
            CheckResult("developer.forge_binaries.gh", FAIL, "missing", remedy="install gh"),
        ]
        text = render_text(results, secrets=())
        assert "runtime" in text
        assert "developer" in text
        assert "install gh" in text
        remedy_line = [ln for ln in text.splitlines() if "install gh" in ln][0]
        assert remedy_line.startswith(" ")


class TestConfigSecrets:
    def test_collects_configured_credentials_but_no_empty_value(self, make_config, tmp_path):
        config = _dev_config(make_config, tmp_path, gitlab_token="NOT-A-REAL-TOKEN-zzzzzzzz")
        assert "NOT-A-REAL-TOKEN-zzzzzzzz" in doctor.config_secrets(config)
        config = _dev_config(make_config, tmp_path, gitlab_token="")
        assert "" not in doctor.config_secrets(config)

    def test_descends_into_dicts(self, make_config):
        """`config.users` is a dict of dataclasses and holds every per-user
        credential; a walk that only followed attributes missed all of them."""
        from istota.config import UserConfig

        config = make_config()
        user = UserConfig(display_name="Alice")
        if hasattr(user, "email_password"):
            user.email_password = "hunter2-hunter2-hunter2"
            config.users = {"alice": user}
            assert "hunter2-hunter2-hunter2" in doctor.config_secrets(config)

    @pytest.mark.parametrize(
        "header,value",
        [
            ("Authorization", "NOT-A-REAL-HEADER-VALUE-1"),
            # The whole field is an auth channel by construction, so a header
            # spelling nobody anticipated must not escape redaction.
            ("x-goog-api-client", "zzzzzzzzzzzzzzzzzz"),
        ],
    )
    def test_collects_the_always_secret_header_dict(self, make_config, header, value):
        """`brain.native.extra_headers` is where a non-Anthropic deployment puts
        its provider key, and `admin_config_view` marks it always-secret."""
        config = make_config()
        config.brain.native.extra_headers = {header: value}
        assert value in doctor.config_secrets(config)

    def test_terminates_on_a_self_referential_config(self, make_config):
        """A cycle must not hang the boot path."""
        config = make_config()
        config.users = {"loop": config}
        doctor.config_secrets(config)


# ---------------------------------------------------------------------------
# The development container


def _container_config(make_config, tmp_path, *, devbox=True, users=("alice",), **overrides):
    """A Config with `[developer.container]` wired and one devbox user.

    `devbox` is the switch the backend is derived from; there is no `backend`
    key to set any more.
    """
    from istota.config import (
        ContainerConfig,
        DeveloperConfig,
        DevboxConfig,
        SecurityConfig,
        UserConfig,
    )

    repos = tmp_path / "repos"
    repos.mkdir(exist_ok=True)
    exec_root = tmp_path / "run" / "exec"
    exec_root.mkdir(parents=True, exist_ok=True)
    for u in users:
        (exec_root / u).mkdir(exist_ok=True)
    devbox_users = overrides.pop("devbox_users", list(users))
    container_fields = {
        "exec_socket_dir": str(exec_root),
        "connect_timeout_seconds": 0.5,
    }
    container_fields.update(overrides.pop("container", {}))
    # Overridable so a caller can express "no repos_dir at all", which is the
    # shape the derived package cache does not exist in.
    repos_dir = overrides.pop("repos_dir", str(repos))
    return make_config(
        developer=DeveloperConfig(
            enabled=True, repos_dir=repos_dir, container=ContainerConfig(**container_fields)
        ),
        devbox=DevboxConfig(enabled=devbox, users=devbox_users),
        security=SecurityConfig(**overrides.pop("security", {})),
        users={u: UserConfig(display_name=u) for u in users},
        **overrides,
    )


def _ping_reply(socket_path, payload, timeout):
    return [{"pong": True, "protocol": 1}, {"exit_code": 0}], ""


def _agreeing_container(repos_root, *, uid_offset=0, cache_exit=0, reaper=True):
    """A fake server that answers ping, stat and `test -d` the way a healthy one does.

    `reaper=None` is a server too old to know the field, which is a third answer
    and not a quieter spelling of `False`.
    """
    import os as _os

    def _reply(socket_path, payload, timeout):
        body = payload.decode()
        if '"ping"' in body:
            return [{"pong": True, "protocol": 1}, {"exit_code": 0}], ""
        if '"stat"' in body:
            stat = {"uid": _os.getuid() + uid_offset, "repos_root": repos_root}
            if reaper is not None:
                stat["reaper"] = reaper
            return [stat, {"exit_code": 0}], ""
        return [{"exit_code": cache_exit}], ""

    return _reply


class TestTheReposLayoutCheck:
    """The loud path for an upgrade that has not moved its clones.

    `repos_dir` became a per-user root on *every* backend, and the bind is
    skipped when its source does not exist — so a host whose clones still sit
    flat has an unusable developer skill and no error anywhere naming a path.
    """

    def _check(self, make_config, tmp_path, bare=(), users=("alice",)):
        from istota.config import DeveloperConfig, UserConfig

        repos = tmp_path / "repos"
        repos.mkdir(exist_ok=True)
        for rel in bare:
            path = repos / rel
            path.mkdir(parents=True, exist_ok=True)
            for marker in ("HEAD", "config"):
                (path / marker).write_text("")
            (path / "objects").mkdir(exist_ok=True)
        config = make_config(
            developer=DeveloperConfig(enabled=True, repos_dir=str(repos)),
            users={u: UserConfig(display_name=u) for u in users},
        )
        return doctor.check_repos_layout(config, probe=False)

    def test_the_flat_layout_fails_and_names_what_it_found(self, make_config, tmp_path):
        result = self._check(make_config, tmp_path, ["namespace/project.git"])
        assert result.status == FAIL
        assert "namespace" in result.detail
        assert result.remedy

    def test_a_half_migrated_host_still_fails(self, make_config, tmp_path):
        """One user moved and another not is the shape a partial play leaves."""
        result = self._check(
            make_config, tmp_path,
            ["alice/ns/project.git", "leftover/project.git"], users=("alice", "bob"),
        )
        assert result.status == FAIL
        assert "leftover" in result.detail

    @pytest.mark.parametrize(
        "bare", [["alice/namespace/project.git"], []], ids=["per-user-layout", "empty-root"]
    )
    def test_ok(self, make_config, tmp_path, bare):
        assert self._check(make_config, tmp_path, bare).status == OK

    def test_a_directory_holding_no_repository_is_not_a_finding(
        self, make_config, tmp_path
    ):
        """`repos_dir` is a directory an operator may put other things in."""
        (tmp_path / "repos" / "notes").mkdir(parents=True)
        (tmp_path / "repos" / "notes" / "README").write_text("hi")
        assert self._check(make_config, tmp_path).status == OK

    def test_it_skips_when_the_skill_is_off(self, make_config, tmp_path):
        from istota.config import DeveloperConfig

        config = make_config(developer=DeveloperConfig(enabled=False))
        assert doctor.check_repos_layout(config, probe=False).status == SKIP

    def test_it_spawns_nothing_under_probe_false(self, make_config, tmp_path, monkeypatch):
        """It is on the config-load path, where `probe=False` forbids spawning."""
        monkeypatch.setattr(
            doctor, "_run",
            lambda *a, **k: pytest.fail("the repos layout check spawned a process"),
        )
        self._check(make_config, tmp_path, ["namespace/project.git"])


def _container_results(monkeypatch, config, reply=None, probe=True):
    """Run `check_developer_container`, answering every socket with `reply`."""
    if reply is not None:
        monkeypatch.setattr(doctor, "_exec_transport_request", reply)
    return _by_name(doctor.check_developer_container(config, probe=probe))


class TestTheDeveloperContainerChecks:
    """Five properties, each of which fails silently on its own.

    Registered as one entry so a single connection per user answers four of
    them; the fifth reads the rendered config file and opens nothing.
    """

    GROUP = "developer.container"
    NAMES = {
        "developer.container.backend",
        "developer.container.transport",
        "developer.container.identity",
        "developer.container.uv_cache",
        "developer.container.command_reaper",
    }

    def test_all_five_are_produced_whatever_happens(self, make_config, tmp_path):
        """A caller asserts on a name, never on a count — a check that vanishes
        under some configuration is a check nothing can require."""
        assert self.GROUP in {name for name, _ in CHECKS}
        for devbox in (False, True):
            config = _container_config(make_config, tmp_path, devbox=devbox)
            results = doctor.check_developer_container(config, probe=False)
            assert {r.name for r in results} == self.NAMES

    def test_the_backend_being_off_skips_the_ones_that_need_a_container(
        self, make_config, tmp_path, monkeypatch
    ):
        """The skip's detail says which derivation input holds the transport off
        (this used to warn about a pair that is no longer configurable)."""
        config = _container_config(make_config, tmp_path, devbox=False)
        by_name = _container_results(monkeypatch, config)

        for name in self.NAMES - {"developer.container.backend"}:
            assert by_name[name].status == SKIP
        assert "[devbox] enabled is false" in by_name["developer.container.transport"].detail

    @pytest.mark.parametrize("node", [None, "/usr/bin/node"])
    def test_with_no_devbox_a_missing_node_is_said_with_what_gives_it(
        self, make_config, tmp_path, monkeypatch, node
    ):
        """A task's `npm: not found` has its reason here (ISSUE-1521)."""
        which = doctor.shutil.which
        monkeypatch.setattr(
            doctor.shutil, "which", lambda name, **kw: node if name == "node" else which(name, **kw))
        config = _container_config(make_config, tmp_path, devbox=False)

        detail = _container_results(monkeypatch, config)["developer.container.transport"].detail

        assert ("no Node.js" in detail) is (node is None)
        assert ("INSTALL_NODE=1" in detail) is (node is None)

    def test_the_skip_names_the_developer_skill_when_that_is_what_is_off(
        self, make_config, tmp_path, monkeypatch
    ):
        """Control for the test above: a different input off has to produce a
        different sentence, or the detail is decoration rather than a diagnosis."""
        config = _container_config(make_config, tmp_path, devbox=True)
        config.developer.enabled = False

        transport = _container_results(monkeypatch, config)["developer.container.transport"]

        assert transport.status == SKIP
        assert "the developer skill is off" in transport.detail
        assert "[devbox] enabled is false" not in transport.detail
        assert "devbox skill is offered" not in transport.detail

    def test_probe_false_opens_no_socket(self, make_config, tmp_path, monkeypatch):
        """Doctor runs on the daemon's start-up path; `probe=False` must connect
        to nothing."""
        called = []
        reply = lambda *a, **k: (called.append(a), ([], "unreachable"))[1]  # noqa: E731
        config = _container_config(make_config, tmp_path)

        by_name = _container_results(monkeypatch, config, reply, probe=False)

        assert not called
        assert by_name["developer.container.transport"].status == SKIP

    def test_a_user_with_no_devbox_is_not_a_failure(self, make_config, tmp_path, monkeypatch):
        """Counting every user as unreachable would FAIL permanently on an
        install where some have one, and alert every admin hourly. bob's socket
        directory exists, as a former devbox user's does."""
        config = _container_config(
            make_config, tmp_path, users=("alice", "bob"), devbox_users=["alice"]
        )

        transport = _container_results(
            monkeypatch, config, _ping_reply
        )["developer.container.transport"]

        assert transport.status == OK
        assert "1 devbox user(s)" in transport.detail
        assert "1 configured user(s) have no devbox" in transport.detail

    def test_a_listed_name_that_is_no_user_warns(self, make_config, tmp_path, monkeypatch):
        """A mistyped entry takes the devbox from the user it meant."""
        config = _container_config(make_config, tmp_path, devbox_users=["Alice"])
        (tmp_path / "run" / "exec" / "Alice").mkdir(exist_ok=True)

        transport = _container_results(
            monkeypatch, config, _ping_reply
        )["developer.container.transport"]

        assert transport.status == WARN
        assert "Alice" in transport.detail

    def test_nobody_listed_skips(self, make_config, tmp_path, monkeypatch):
        config = _container_config(make_config, tmp_path, devbox_users=[])

        transport = _container_results(monkeypatch, config)["developer.container.transport"]

        assert transport.status == SKIP
        assert "[devbox] users" in transport.detail

    def test_a_listed_user_with_no_socket_directory_fails(
        self, make_config, tmp_path, monkeypatch
    ):
        """Listed and never rendered: that user's builds fail at the shim."""
        config = _container_config(make_config, tmp_path)
        (tmp_path / "run" / "exec" / "alice").rmdir()

        transport = _container_results(monkeypatch, config)["developer.container.transport"]

        assert transport.status == FAIL
        assert "alice" in transport.detail

    def test_a_dead_container_is_a_fail_naming_the_socket(
        self, make_config, tmp_path, monkeypatch
    ):
        config = _container_config(make_config, tmp_path)
        transport = _container_results(
            monkeypatch, config,
            lambda socket_path, payload, timeout: ([], f"could not connect to {socket_path}"),
        )["developer.container.transport"]

        assert transport.status == FAIL
        assert "alice" in transport.detail
        assert transport.remedy

    def test_a_live_container_that_agrees_is_ok(self, make_config, tmp_path, monkeypatch):
        config = _container_config(
            make_config, tmp_path,
            security={"sandbox_cache_dir": str(tmp_path / "cache")},
        )
        by_name = _container_results(
            monkeypatch, config, _agreeing_container(str(tmp_path / "repos" / "alice"))
        )

        for name in self.NAMES - {"developer.container.backend"}:
            assert by_name[name].status == OK

    @pytest.mark.parametrize(
        "agreement,result,status,in_detail,in_remedy",
        [
            # Untreated, uid drift ends in worktrees that can never be reaped,
            # and no error message anywhere says so.
            ({"uid_offset": 1}, "identity", FAIL, ("uid",), ("reap",)),
            ({"cache_exit": 1}, "uv_cache", WARN, ("alice",), ()),
            # The transport works and every command is still killed on its own
            # exit path; what is gone is the backstop, so the cost is a leak
            # rather than an outage.
            ({"reaper": False}, "command_reaper", WARN, ("alice",), ("docker logs",)),
            # A missing field and a `false` are different facts; reading the
            # first as the second warns on every container not yet rebuilt.
            ({"reaper": None}, "command_reaper", SKIP, (), ()),
        ],
        ids=["uid-mismatch", "missing-cache-mount", "no-reaper", "too-old-to-answer"],
    )
    def test_a_container_that_disagrees(
        self, make_config, tmp_path, monkeypatch, agreement, result, status, in_detail, in_remedy
    ):
        config = _container_config(
            make_config, tmp_path,
            security={"sandbox_cache_dir": str(tmp_path / "cache")},
        )
        r = _container_results(
            monkeypatch, config,
            _agreeing_container(str(tmp_path / "repos" / "alice"), **agreement),
        )[f"developer.container.{result}"]

        assert r.status == status
        for text in in_detail:
            assert text in r.detail
        for text in in_remedy:
            assert text in r.remedy

    def test_a_repos_root_mismatch_fails(self, make_config, tmp_path, monkeypatch):
        """The shim sends `os.getcwd()` and the server checks it with `realpath`
        against its own root, so a disagreement refuses every working directory."""
        config = _container_config(make_config, tmp_path)
        identity = _container_results(
            monkeypatch, config, _agreeing_container("/somewhere/else")
        )["developer.container.identity"]

        assert identity.status == FAIL
        assert "/somewhere/else" in identity.detail

    def test_an_unset_repos_dir_skips_rather_than_warning(
        self, make_config, tmp_path, monkeypatch
    ):
        """This used to WARN when `security.sandbox_cache_dir` was unset, which
        stopped being the cache root: the cache is derived under `repos_dir`, so
        the old assertion fired on every correct deployment. With no `repos_dir`
        there is nothing to look for."""
        config = _container_config(make_config, tmp_path, repos_dir="")
        cache = _container_results(monkeypatch, config, _ping_reply)["developer.container.uv_cache"]

        assert cache.status == SKIP


class TestTheDevboxResultsKeepTheirPerCallerDifferences:
    """The four devbox results reduce through one three-arm helper, and three of
    them differ in a way that fold could flatten silently. Nothing above pins
    the wording, the skip predicate's subject or the separator.
    """

    def test_the_reaper_skip_tells_unanswered_from_unreachable(
        self, make_config, tmp_path, monkeypatch
    ):
        """`command_reaper` skips on `not ok`, its siblings on `not reachable`,
        and the reasons send an operator to different places."""
        config = _container_config(make_config, tmp_path)
        answered = _container_results(
            monkeypatch, config,
            _agreeing_container(str(tmp_path / "repos" / "alice"), reaper=None),
        )["developer.container.command_reaper"]
        assert answered.status == SKIP
        assert "no container reported whether" in answered.detail

        silent = _container_results(
            monkeypatch, config, lambda *a, **k: ([], "unreachable")
        )["developer.container.command_reaper"]
        assert silent.status == SKIP
        assert "nothing was asked" in silent.detail

    def test_the_reaper_separates_users_with_a_comma(
        self, make_config, tmp_path, monkeypatch
    ):
        """It lists bare user ids; its siblings list `user: sentence` pairs
        separated by semicolons."""
        config = _container_config(make_config, tmp_path, users=("alice", "bob"))
        result = _container_results(
            monkeypatch, config,
            _agreeing_container(str(tmp_path / "repos" / "alice"), reaper=False),
        )["developer.container.command_reaper"]

        assert result.status == WARN
        assert "alice, bob" in result.detail

    def test_the_uv_cache_skip_names_the_configuration_or_the_container(self):
        """Driven against the reducer, because the unset-`repos_dir` reason is
        unreachable through `check_developer_container`: an empty `repos_dir`
        derives `backend = none` and the outer gate SKIPs first."""
        unconfigured = doctor._uv_cache_result("", [], [], [])
        assert unconfigured.status == SKIP
        assert "developer.repos_dir is unset" in unconfigured.detail

        unreached = doctor._uv_cache_result("/srv/repos", [], [], [])
        assert unreached.status == SKIP
        assert "no container answered" in unreached.detail

        # The precondition outranks a finding, so an unset repos_dir is never
        # answered with a remedy naming a path derived from it.
        contradicted = doctor._uv_cache_result("", [], ["alice: no such dir"], [])
        assert contradicted.status == SKIP
        assert "developer.repos_dir is unset" in contradicted.detail


class TestTheBackendAgreementCheck:
    """An operator needs to see on the affected host that the file and the
    running daemon disagree. The check re-derives from the file for the same
    reason the daemon does; reading `[developer.container] backend` would report
    OK forever, since nothing writes that key any more."""

    def _result(self, make_config, tmp_path, *, running, file_devbox=True, repos_dir=None, retired=None):
        config = _container_config(make_config, tmp_path, devbox=running)
        path = tmp_path / "config.toml"
        repos = str(tmp_path / "repos") if repos_dir is None else repos_dir
        body = (
            f'[developer]\nenabled = true\nrepos_dir = "{repos}"\n\n'
            f"[devbox]\nenabled = {str(bool(file_devbox)).lower()}\n"
        )
        if retired is not None:
            body += f'\n[developer.container]\nbackend = "{retired}"\n'
        path.write_text(body)
        config.config_path = path
        if repos_dir is not None:
            config.developer.repos_dir = repos_dir
        return _by_name(doctor.check_developer_container(config, probe=False))[
            "developer.container.backend"
        ]

    def test_agreement_is_ok(self, make_config, tmp_path):
        """Also the control for the retired-key WARN below: the ordinary
        rendering must not trip it."""
        assert self._result(make_config, tmp_path, running=True).status == OK

    def test_a_daemon_running_the_old_value_fails(self, make_config, tmp_path):
        """What an operator sees after editing config.toml and not restarting: a
        feature switched on that did not switch on."""
        result = self._result(make_config, tmp_path, running=False)

        assert result.status == FAIL
        assert "devbox" in result.detail and "none" in result.detail
        assert result.remedy

    @pytest.mark.parametrize(
        "running,repos_dir",
        [
            # The derivation is a conjunction, so the re-derivation has to be
            # one too: the devbox on with no `repos_dir` is not a devbox host.
            (False, ""),
            # Both derivations strip, so neither calls a blank path a root; a
            # mismatch here would be a permanent FAIL telling the operator to
            # restart a daemon already running the right answer.
            (True, "   "),
        ],
        ids=["empty-repos-dir", "whitespace-repos-dir"],
    )
    def test_every_input_is_read(self, make_config, tmp_path, running, repos_dir):
        assert self._result(make_config, tmp_path, running=running, repos_dir=repos_dir).status == OK

    def test_a_file_still_carrying_the_retired_key_is_reported(
        self, make_config, tmp_path
    ):
        """An operator who wrote `backend = "none"` had builds on the host until
        this release; the derivation now ignores the key, so the deployment can
        do the opposite of what the file appears to say."""
        result = self._result(make_config, tmp_path, running=True, retired="none")

        assert result.status == WARN
        assert "retired" in result.detail
        assert result.remedy

    def test_the_retired_key_does_not_suppress_a_real_drift(
        self, make_config, tmp_path
    ):
        """A hand-maintained config keeps the stale key for ever, so a WARN
        about the key must never stand in for a FAIL about the daemon."""
        result = self._result(make_config, tmp_path, running=False, retired="devbox")

        assert result.status == FAIL
        assert "restart" in result.remedy.lower()
        # Named, but explicitly not blamed — deleting it would not clear this.
        assert "retired" in result.detail
        assert "not the cause" in result.detail

    @pytest.mark.parametrize("path,status", [(None, SKIP), ("gone.toml", WARN)], ids=["in-memory", "unreadable"])
    def test_no_file_to_compare(self, make_config, tmp_path, path, status):
        config = _container_config(make_config, tmp_path)
        config.config_path = None if path is None else tmp_path / path
        result = _by_name(doctor.check_developer_container(config, probe=False))[
            "developer.container.backend"
        ]
        assert result.status == status
        if status == WARN:
            assert result.remedy


class TestSkillOverlays:
    """`config.skill_overlays` is the only thing that ever says a per-skill
    overlay will not be read. Every case here asserts the check did **not**
    SKIP — a suite asserting "no FAIL" is green on exactly the broken tree.
    """

    NAME = "config.skill_overlays"

    @staticmethod
    def _config(make_config, tmp_path, **overrides):
        bundled = tmp_path / "bundled"
        for skill in ("developer", "notes", "browse", "sensitive_actions"):
            d = bundled / skill
            d.mkdir(parents=True, exist_ok=True)
            (d / "skill.md").write_text(
                f"---\nname: {skill}\ndescription: the {skill} skill\n---\n\n# {skill}\n"
            )
        return make_config(bundled_skills_dir=bundled, **overrides)

    @staticmethod
    def _overlays(config, user_id="alice"):
        d = (
            Path(config.workspace_path)
            / "Users" / user_id / config.bot_dir_name / "config" / "skills"
        )
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _run(self, config):
        results = run_checks(config, only=(self.NAME,))
        assert len(results) == 1
        return results[0]

    def _with(self, make_config, tmp_path, files, **overrides):
        """Run the check over alice's overlay directory holding `files`."""
        config = self._config(make_config, tmp_path, **overrides)
        d = self._overlays(config)
        for name, text in files.items():
            (d / name).write_text(text)
        return self._run(config)

    def test_it_skips_without_a_mount(self, make_config, tmp_path):
        r = self._run(self._config(make_config, tmp_path, workspace_path=None))
        assert r.status == SKIP
        assert "mount" in r.detail

    def test_it_skips_when_there_are_no_user_trees_yet(self, make_config, tmp_path):
        assert self._run(self._config(make_config, tmp_path)).status == SKIP

    def test_no_overlays_anywhere_is_ok(self, make_config, tmp_path):
        config = self._config(make_config, tmp_path)
        (Path(config.workspace_path) / "Users" / "alice").mkdir(parents=True)
        assert self._run(config).status == OK

    @pytest.mark.parametrize(
        "files,overrides",
        [
            ({"developer.md": "- one rule\n"}, {}),
            # A disabled skill's overlay binds again the moment it is switched
            # back on, so it is configuration, not a defect in the file.
            ({"browse.md": "- a rule\n"}, {"disabled_skills": ["browse"]}),
        ],
        ids=["good-overlay", "disabled-skill"],
    )
    def test_ok(self, make_config, tmp_path, files, overrides):
        assert self._with(make_config, tmp_path, files, **overrides).status == OK

    @pytest.mark.parametrize(
        "files,named",
        [
            ({"develper.md": "- a rule\n"}, ("develper.md", "unknown_skill", "did you mean developer")),
            ({"Developer.md": "- a rule\n"}, ("did you mean developer",)),
            ({"sensitive_actions.md": "- planted\n"}, ("denylisted",)),
            # A misspelling of a denylisted name is still a file its author
            # believed was live; the note must not suggest renaming to it.
            ({"sensitive_action.md": "- a rule\n"}, ("sensitive_actions", "takes no overlay")),
            ({"develper.md": "- a rule\n", "notes.md": "## heading\n- a rule\n"}, ()),
            ({"zzz.md": "- scratch\n", "develper.md": "- a rule\n"}, ("develper.md",)),
            ({"zzz.md": "- scratch\n", "sensitive_actions.md": "- planted\n"}, ("denylisted",)),
        ],
        ids=[
            "misspelled", "case-difference", "denylisted", "typo-of-denylisted",
            "fail-outranks-warning", "stray-does-not-hide-typo", "stray-does-not-mask-denylisted",
        ],
    )
    def test_fails(self, make_config, tmp_path, files, named):
        """A typo keeps FAIL, and the suggestion makes the report actionable
        without opening a shell on the deployment."""
        r = self._with(make_config, tmp_path, files)
        assert r.status == FAIL
        assert r.remedy
        for text in named:
            assert text in r.detail

    @pytest.mark.parametrize(
        "files,named",
        [
            ({"notes.md": "## My rules\n\n- a rule\n"}, ("shallow_heading",)),
            # It loads as nothing, but FAIL is reserved for the misfiling a
            # person fixes by renaming or shrinking.
            ({"developer.md": ""}, ("empty",)),
            # Any task can create a file here with one `touch`, and a FAIL an
            # ordinary task can pin red is an alert an operator learns to skip.
            ({"zzz.md": "- scratch\n"}, ("zzz.md", "unknown_skill")),
            # `<skill>2`, `<skill>~` and `<skill>.bak` are what an editor and a
            # task leave behind, each one edit from the name it copies.
            (
                {"developer2.md": "- a copy\n", "developer~.md": "- a copy\n", "notes.bak.md": "- a copy\n"},
                ("developer2.md",),
            ),
            # `nte` is two edits from `notes`, which the short-name budget
            # does not accept; see `TestOverlayNearMiss`.
            ({"nte.md": "- scratch\n"}, ()),
        ],
        ids=["shallow-heading", "empty-file", "stray-file", "backup-copies", "short-stray-name"],
    )
    def test_warns(self, make_config, tmp_path, files, named):
        r = self._with(make_config, tmp_path, files)
        assert r.status == WARN
        assert r.remedy
        for text in named:
            assert text in r.detail
        if "zzz.md" in files:
            assert "unknown_skill" in r.remedy

    @pytest.mark.parametrize(
        "size_attr,status,label",
        [("OVERLAY_MAX_BYTES", FAIL, "over_cap"), ("OVERLAY_WARN_BYTES", WARN, "over_warn_bytes")],
    )
    def test_an_oversized_overlay(self, make_config, tmp_path, size_attr, status, label):
        from istota.skills import _loader

        size = getattr(_loader, size_attr)
        r = self._with(make_config, tmp_path, {"developer.md": "- x\n" * (size // 4 + 4)})
        assert r.status == status
        assert label in r.detail
        assert r.remedy

    def test_it_walks_every_user_tree_not_just_the_configured_ones(
        self, make_config, tmp_path
    ):
        """A user whose config block was removed still has files on disk."""
        config = self._config(make_config, tmp_path)
        (self._overlays(config, "alice") / "developer.md").write_text("- ok\n")
        (self._overlays(config, "bob") / "develper.md").write_text("- broken\n")
        r = self._run(config)
        assert r.status == FAIL
        assert "bob/develper.md" in r.detail
        assert "alice" not in r.detail

    def test_the_detail_names_at_most_a_handful(self, make_config, tmp_path):
        # `developer` with one character dropped, nine ways, so the truncated
        # list is the FAIL list. Not `developer{i}`: a trailing digit WARNs.
        name = "developer"
        typos = [name[:i] + name[i + 1:] for i in range(len(name))]
        assert len(set(typos)) == 9
        r = self._with(make_config, tmp_path, {f"{t}.md": "- a rule\n" for t in typos})
        assert r.status == FAIL
        assert "9 of 9" in r.detail
        assert "and 4 more" in r.detail

    def test_a_control_character_in_a_filename_cannot_forge_a_second_line(
        self, make_config, tmp_path
    ):
        """A filename here is text the model wrote, and the detail is one line
        printed to a terminal and rendered into the admin dashboard. WARN, since
        nothing this shape is a typo's distance from a skill name."""
        r = self._with(make_config, tmp_path, {"bad\nname\x1b[31m.md": "- a rule\n"})
        assert r.status == WARN
        assert "\n" not in r.detail
        assert "\x1b" not in r.detail

    def test_a_very_long_filename_is_truncated(self, make_config, tmp_path):
        r = self._with(make_config, tmp_path, {"z" * 200 + ".md": "- a rule\n"})
        assert r.status == WARN
        assert len(r.detail) < 200
        assert "..." in r.detail

    def test_a_symlinked_user_entry_is_not_descended_into(
        self, make_config, tmp_path
    ):
        """Every component under `{mount}/Users/{user_id}` is model-writable, so
        a planted link must not report a file against the wrong user."""
        config = self._config(make_config, tmp_path)
        (self._overlays(config, "alice") / "develper.md").write_text("- broken\n")
        users = Path(config.workspace_path) / "Users"
        (users / "mallory").symlink_to(users / "alice", target_is_directory=True)

        r = self._run(config)
        assert r.status == FAIL
        assert "alice/develper.md" in r.detail
        assert "mallory" not in r.detail

    def test_an_overlay_dir_redirected_out_of_the_user_tree_is_named_not_followed(
        self, make_config, tmp_path
    ):
        """Following a replaced `config/` or `skills/` would open files anywhere
        the daemon can read. It used to be skipped and so reported by nothing
        (ISSUE-344); WARN rather than FAIL, because a sandboxed task can create
        the link at will and an aimable red is what ISSUE-340 split this to avoid.
        """
        config = self._config(make_config, tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "develper.md").write_text("- planted\n")
        user_config = (
            Path(config.workspace_path)
            / "Users" / "alice" / config.bot_dir_name / "config"
        )
        user_config.mkdir(parents=True)
        (user_config / "skills").symlink_to(elsewhere, target_is_directory=True)

        r = self._run(config)
        assert r.status == WARN
        assert "dir_outside_user_tree" in r.detail
        # Nothing behind the link was opened, so the planted name is absent.
        assert "develper" not in r.detail

    def test_a_symlinked_overlay_file_is_reported_and_never_read(
        self, make_config, tmp_path
    ):
        config = self._config(make_config, tmp_path)
        secret = tmp_path / "credentials.json"
        secret.write_text("- TOP SECRET TOKEN\n")
        (self._overlays(config) / "developer.md").symlink_to(secret)

        r = self._run(config)
        assert r.status == WARN
        assert "overlay_is_a_symlink" in r.detail
        assert "TOP SECRET" not in r.detail + r.remedy

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no mkfifo on this platform")
    def test_a_fifo_does_not_hang_the_check(self, make_config, tmp_path):
        """`doctor` runs on the daemon's start-up path, where a blocking
        `open(2)` has no timeout over it at all."""
        config = self._config(make_config, tmp_path)
        os.mkfifo(self._overlays(config) / "developer.md")

        r = self._run(config)
        assert r.status == WARN
        assert "overlay_not_a_regular_file" in r.detail

    def test_no_overlay_content_ever_leaves_the_users_directory(
        self, make_config, tmp_path
    ):
        """The result is rendered into the admin dashboard every admin reads; a
        filename is the most that may cross out of one user's tree."""
        r = self._with(make_config, tmp_path, {"develper.md": "- alice's private rule about her doctor\n"})
        assert "private rule" not in r.detail + r.remedy

    def test_a_fail_never_hides_the_files_that_only_warn(
        self, make_config, tmp_path
    ):
        """One planted typo must not suppress the rest of the report: a FAIL
        branch that skipped `warned` reported "1 of 21" and hid twenty files
        that reach no prompt, a suppression aimable with a single `touch`."""
        files = {"develper.md": "- a rule\n"}
        files.update({f"projectnotes{i}.md": "- scratch\n" for i in range(20)})
        r = self._with(make_config, tmp_path, files)
        assert r.status == FAIL
        assert "1 of 21" in r.detail
        assert "20 more" in r.detail
        assert "projectnotes0.md" in r.detail
        # The glossary for the warned half travels with the FAIL remedy.
        assert "unknown_skill on its own" in r.remedy

    def test_a_fail_does_not_hide_an_overlay_near_the_loading_cap(
        self, make_config, tmp_path
    ):
        """The file being hidden is a real overlay a few KB from the cliff past
        which it silently stops reaching any prompt."""
        from istota.skills._loader import OVERLAY_WARN_BYTES

        r = self._with(make_config, tmp_path, {
            "developer.md": "- x\n" * (OVERLAY_WARN_BYTES // 4 + 4),
            "notse.md": "- planted\n",
        })
        assert r.status == FAIL
        assert "over_warn_bytes" in r.detail
        assert "developer.md" in r.detail


class TestOverlayNearMiss:
    """The predicate separating a misspelled overlay from a scratch file."""

    KNOWN = ("developer", "notes", "browse", "sensitive_actions")

    @pytest.mark.parametrize(
        "stem,expected",
        [
            # The caller only asks about rejected names, but the predicate must
            # not claim a name is a typo of itself.
            ("developer", None),
            ("develper", "developer"),
            ("developerr", "developer"),
            ("dveloper", "developer"),
            ("sensitiveactons", "sensitive_actions"),
            ("develo", None),
            # A short name gets a tighter budget. The singular is the commonest
            # misspelling there is, and `note.md` reaches no prompt at all.
            ("note", "notes"),
            ("nots", "notes"),
            ("nte", None),
            ("NOTES", "notes"),
            ("zzz", None),
            ("scratch", None),
            ("", None),
        ],
    )
    def test_against_the_known_names(self, stem, expected):
        from istota.doctor import _overlay_near_miss

        assert _overlay_near_miss(stem, self.KNOWN) == expected

    def test_the_budget_switches_at_the_stated_length(self):
        from istota.doctor import _OVERLAY_TYPO_SHORT_NAME_CHARS, _overlay_near_miss

        assert _OVERLAY_TYPO_SHORT_NAME_CHARS == 5
        # Four characters, two edits from `browse`: short budget, so no.
        assert _overlay_near_miss("brse", ("browse",)) is None
        # Five characters, two edits from `browser`: long budget, so yes.
        assert _overlay_near_miss("brwse", ("browse",)) == "browse"

    @pytest.mark.parametrize(
        "stem,expected,known",
        [
            # One edit from `notes`, two from `notest`: the closest wins, not
            # the first sorted match.
            ("notez", "notes", ("notest", "notes")),
            ("notez", "notes", ("notes", "notest")),
            # Both one edit away: only the sort makes the answer independent
            # of the caller's order.
            ("noteX", "notea", ("noteb", "notea")),
            ("noteX", "notea", ("notea", "noteb")),
        ],
    )
    def test_the_choice_between_candidates(self, stem, expected, known):
        from istota.doctor import _overlay_near_miss

        assert _overlay_near_miss(stem, known) == expected


class TestClassifyUnknownOverlay:
    """Severity and wording for a filename the skill index rejected.

    One helper decides both, because every earlier version of this had a label
    stating a reason the branch above it had not used.
    """

    KNOWN = ("developer", "notes", "browse", "sensitive_actions")

    def _classify(self, stem):
        from istota.doctor import _classify_unknown_overlay

        return _classify_unknown_overlay(stem, self.KNOWN)

    @pytest.mark.parametrize(
        "stem",
        [
            "notes2", "notes-1", "notes~", "notes.bak", "notes.tmp",
            "notes-old", "notes_new", "notes copy", "notes.orig",
            "notes backup", "notes.save", "notes v2", "notes.bak2",
        ],
    )
    def test_a_copy_of_a_real_overlay_warns_and_says_what_it_copies(self, stem):
        """Each is one or two edits from the name it was made from, so distance
        alone reads the class as misspellings; the label has to say it is a
        copy, or the remedy calls `notes2` "not close enough to be a typo"."""
        assert self._classify(stem) == (False, "unknown_skill, a copy of notes.md")

    def test_a_copy_marker_on_a_name_that_is_not_a_skill_is_still_a_typo(self):
        # Strips to `develper`, which is not a skill, so it falls through.
        fails, note = self._classify("develper2")
        assert fails is True
        assert "did you mean developer" in note

    @pytest.mark.parametrize(
        "stem,expected",
        [
            ("2", (False, "unknown_skill")),
            ("~", (False, "unknown_skill")),
            ("bak", (False, "unknown_skill")),
            ("zzz", (False, "unknown_skill")),
            ("scratch", (False, "unknown_skill")),
            ("develper", (True, "unknown_skill, did you mean developer?")),
            # `developer2` names `developer` and is also a copy of it; the copy
            # reading is the quieter and the correct one.
            ("developer2", (False, "unknown_skill, a copy of developer.md")),
        ],
    )
    def test_exact_classification(self, stem, expected):
        assert self._classify(stem) == expected

    def test_a_typo_of_a_denylisted_name_does_not_suggest_a_rename(self):
        """The write path refuses `sensitive_actions`, so suggesting it would
        walk the operator from this FAIL straight into the next one."""
        fails, note = self._classify("sensitive_action")
        assert fails is True
        assert "takes no overlay" in note
        assert "did you mean" not in note

    @pytest.mark.parametrize(
        "stem",
        ["developer.local", "01-developer", "developer-overlay", "developer_overlay",
         "my-developer-rules"],
    )
    def test_a_name_built_around_a_real_skill_is_fatal(self, stem):
        """The more deliberately a name is decorated the further it gets from the
        skill, while its author's belief that it was live gets more obvious."""
        fails, note = self._classify(stem)
        assert fails is True
        assert "names the developer skill but is not developer.md" in note

    def test_a_two_word_skill_needs_both_words(self):
        assert self._classify("sensitive-actions-old")[0] is True
        assert self._classify("actions-only")[0] is False


def _now_iso() -> str:
    """A timestamp the staleness bound reads as fresh."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TestAvatarImport:
    """`web.avatar_import` — configuration and recorded state, and no socket.

    The check runs on the daemon's start-up path, on a scheduler interval, from
    `istota doctor` and from the admin Health pane, so a live Nextcloud call
    would hang the admin page behind a remote timeout (as for `web.basemap`).
    """

    @staticmethod
    def _config(make_config, db_path, **overrides):
        from istota.config import NextcloudConfig, SchedulerConfig, WebConfig

        settings = {
            "db_path": db_path,
            "nextcloud": NextcloudConfig(url="https://cloud.example"),
            "web": WebConfig(enabled=True, avatar_import_from_nextcloud=True),
            "scheduler": SchedulerConfig(avatar_import_interval=21600),
        }
        settings.update(overrides)
        return make_config(**settings)

    @staticmethod
    def _run(config):
        return run_checks(config, only=("web.avatar_import",))[0]

    @staticmethod
    def _record(db_path, header, **counts):
        from istota.webui import avatars
        from istota import db as db_module

        state = {"at": _now_iso(), "users": 1, "imported": 0, "no_custom": 0,
                 "unchanged": 0, "failed": 0, "header": getattr(avatars, header)}
        state.update(counts)
        with db_module.get_db(db_path) as conn:
            avatars.write_import_state(conn, state)

    def test_skips_on_a_local_storage_backend(self, make_config, db_path):
        from istota.config import NextcloudConfig

        r = self._run(self._config(make_config, db_path, nextcloud=NextcloudConfig(url="")))
        assert r.status == SKIP
        assert "nextcloud" in r.detail.lower()

    def test_skips_when_switched_off(self, make_config, db_path):
        from istota.config import SchedulerConfig, WebConfig

        off = WebConfig(enabled=True, avatar_import_from_nextcloud=False)
        assert self._run(self._config(make_config, db_path, web=off)).status == SKIP
        no_interval = SchedulerConfig(avatar_import_interval=0)
        assert self._run(self._config(make_config, db_path, scheduler=no_interval)).status == SKIP

    def test_reports_that_no_tick_has_run_yet_without_paging_anyone(
        self, make_config, db_path
    ):
        """The daemon runs the first tick seconds after boot, after doctor's own
        boot run. A WARN here would fire on every restart."""
        r = self._run(self._config(make_config, db_path))
        assert r.status == OK
        assert "no import tick" in r.detail.lower()

    @pytest.mark.parametrize(
        "header,counts,status,named",
        [
            # `failed` used to be rendered and gate nothing, so a deployment
            # whose every fetch raised printed its failure count in a green line.
            ("HEADER_UNOBSERVED", {"users": 5, "failed": 5}, WARN, "every user"),
            # The control: one unreachable account among many must not warn.
            ("HEADER_SEEN", {"users": 5, "imported": 2, "no_custom": 2, "failed": 1}, OK, None),
            # A wedged fetch or an unreadable probe state stops the job silently
            # and leaves the last good row standing.
            ("HEADER_SEEN", {"at": "2019-01-01T00:00:00Z", "users": 2, "imported": 1, "no_custom": 1}, WARN, "may have stopped"),
            # `at` is a JSON value out of a KV table; a shape change must not
            # turn a healthy import into a warning.
            ("HEADER_SEEN", {"at": "not-a-timestamp", "imported": 1}, OK, None),
            ("HEADER_UNOBSERVED", {}, OK, None),
        ],
        ids=["every-user-failed", "failures-with-progress", "stale-tick", "unreadable-timestamp", "observed-nothing"],
    )
    def test_the_recorded_tick(self, make_config, db_path, header, counts, status, named):
        self._record(db_path, header, **counts)
        r = self._run(self._config(make_config, db_path))
        assert r.status == status
        if status == WARN:
            assert r.remedy
        if named:
            assert named in r.detail

    def test_reports_the_recorded_state(self, make_config, db_path):
        from istota.webui import avatars
        from istota import db as db_module

        recorded_at = _now_iso()
        with db_module.get_db(db_path) as conn:
            avatars.put_user_avatar(
                conn, "alice", source=avatars.SOURCE_NEXTCLOUD,
                image=b"not-really-an-image", content_hash="deadbeef",
                remote_etag='"e1"',
            )
            avatars.touch_import_probe(conn, "bob", remote_etag='"g"')
        self._record(db_path, "HEADER_SEEN", at=recorded_at, users=5, imported=1,
                     no_custom=1, unchanged=3)

        r = self._run(self._config(make_config, db_path))

        assert r.status == OK
        assert recorded_at in r.detail
        # Every counter is rendered: without `unchanged`, the steady state, a
        # healthy deployment's numbers did not add up to its user count.
        for text in ("5 users", "1 imported", "1 with no custom avatar", "3 unchanged", "0 failed"):
            assert text in r.detail

    def test_a_missing_custom_avatar_header_warns_with_a_remedy(
        self, make_config, db_path
    ):
        """The header is how a user-set picture is told from the coloured letter
        Nextcloud generates, so without it nothing will ever be imported."""
        self._record(db_path, "HEADER_ABSENT", at="2026-08-30T09:00:00Z", users=2, no_custom=2)
        r = self._run(self._config(make_config, db_path))

        assert r.status == WARN
        assert "avatar_import_from_nextcloud" in r.remedy

    def test_an_unreadable_database_is_reported_rather_than_raised(
        self, make_config, tmp_path
    ):
        # WARN specifically: with this config every SKIP branch is unreachable,
        # so accepting SKIP would pass a future regression in the gates.
        r = self._run(self._config(make_config, tmp_path / "nothing" / "istota.db"))
        assert r.status == WARN

    def test_it_opens_no_socket(self, make_config, db_path, monkeypatch):
        """A remote call here hangs the daemon's boot and the admin Health pane."""
        import socket

        attempts: list[str] = []

        def _refuse(target):
            def _fn(*args, **kwargs):
                attempts.append(target)
                raise OSError(f"network blocked: {target}")

            return _fn

        monkeypatch.setattr(socket.socket, "connect", _refuse("connect"))
        monkeypatch.setattr(socket.socket, "connect_ex", _refuse("connect_ex"))
        monkeypatch.setattr(socket, "create_connection", _refuse("create_connection"))
        monkeypatch.setattr(socket, "getaddrinfo", _refuse("getaddrinfo"))

        r = self._run(self._config(make_config, db_path))

        assert not attempts, f"web.avatar_import reached the network: {attempts}"
        assert r.status in (OK, SKIP, WARN)


class TestSessionLogDir:
    """`runtime.session_log_dir` — where the native brain's transcripts land, and
    whether the sandbox's database mask actually covers them.

    The check must ask `_mask_dir`'s own question rather than a copy of it. "Is
    the resolved directory under `db_path.parent`" answers True on the
    standalone install, where the mask is refused — the `map_basemap`
    two-consumers failure — and the WARN/OK pair below proves the predicate is
    the real one.
    """

    NAME = "runtime.session_log_dir"

    def _config(self, make_config, tmp_path, *, logs=False, **session_log_kwargs):
        from istota.config import BrainConfig, NativeBrainConfig, SessionLogConfig

        home = tmp_path / "srv"
        (home / "data").mkdir(parents=True, exist_ok=True)
        (home / "data" / "istota.db").touch()
        if logs:
            (home / "data" / "logs").mkdir()
        temp = tmp_path / "tmp" / "istota"
        temp.mkdir(parents=True, exist_ok=True)
        return make_config(
            db_path=home / "data" / "istota.db",
            temp_dir=temp,
            brain=BrainConfig(
                kind="native",
                native=NativeBrainConfig(
                    session_log=SessionLogConfig(**session_log_kwargs),
                ),
            ),
        )

    def _run(self, config, **kwargs):
        return run_checks(config, only=(self.NAME,), **kwargs)[0]

    @pytest.fixture(autouse=True)
    def _bwrap_works_here(self, monkeypatch):
        """Every test runs as if bubblewrap works, or the class would answer on
        the availability axis on a developer machine and never reach the mask
        reasoning. Both the function and the memo, because the check reads each
        by a different route, and the memo is a process global set by whatever
        ran earlier in the same xdist worker. Tests about that axis patch it back.
        """
        _bwrap(monkeypatch, True)

    # -- when it does not apply -------------------------------------------

    @pytest.mark.parametrize(
        "brain,session_log",
        [({"kind": "claude_code"}, {}), ({}, {"enabled": False})],
        ids=["no-routing-reaches-native", "feature-off"],
    )
    def test_skips_unless_a_sweep_rule_is_on(self, make_config, tmp_path, brain, session_log):
        config = self._config(make_config, tmp_path, retention_days=0, max_total_gb=0, **session_log)
        for name, value in brain.items():
            setattr(config.brain, name, value)
        r = self._run(config)
        assert r.status == SKIP
        if brain:
            assert "native" in r.detail

        # With the retention rules on, the sweep's own finding still reports.
        config = self._config(make_config, tmp_path, logs=True, **session_log)
        for name, value in brain.items():
            setattr(config.brain, name, value)
        self._record_sweep(config, still_over=True)
        assert self._run(config).status == WARN

    @pytest.mark.parametrize(
        "routing",
        [{"fallback": "native"}, {"source_type_overrides": {"scheduled": "native"}}],
        ids=["native-fallback", "source-type-override"],
    )
    def test_a_route_onto_native_is_not_a_skip(self, make_config, tmp_path, routing):
        # `brain/native.py` builds the writer from `session_log` alone, so a
        # `claude_code` primary writes a transcript whenever a task reaches
        # native. Gating on `kind` SKIPs on the mixed-brain deployment.
        config = self._config(make_config, tmp_path)
        config.brain.kind = "claude_code"
        for name, value in routing.items():
            setattr(config.brain, name, value)
        assert self._run(config).status != SKIP

    # -- the healthy shape -------------------------------------------------

    def test_ok_on_the_default_directory(self, make_config, tmp_path):
        config = self._config(make_config, tmp_path, logs=True)
        r = self._run(config)
        assert r.status == OK
        assert str(config.db_path.parent / "logs") in r.detail

    def test_ok_before_the_directory_exists(self, make_config, tmp_path):
        # Nothing creates it until the first native task.
        assert self._run(self._config(make_config, tmp_path)).status == OK

    def test_the_ok_line_reports_the_size_against_the_ceiling(self, make_config, tmp_path):
        config = self._config(make_config, tmp_path, max_total_gb=5.0)
        log_dir = config.db_path.parent / "logs" / "alice"
        log_dir.mkdir(parents=True)
        (log_dir / "a.jsonl").write_bytes(b"x" * 4096)
        r = self._run(config)
        assert r.status == OK
        assert "5.0" in r.detail
        assert "1 file" in r.detail

    # -- the exposures -----------------------------------------------------

    def test_warns_when_the_directory_is_outside_the_masked_one(self, make_config, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        r = self._run(self._config(make_config, tmp_path, dir=str(elsewhere)))
        assert r.status == WARN
        assert str(elsewhere) in r.detail
        assert r.remedy

    def _workspace_shape(self, make_config, tmp_path, *, sandbox_enabled):
        """`setup_wizard`'s layout: db_path.parent *is* the workspace and the
        temp dir is inside it, so `_mask_dir` refuses. `sandbox_enabled` is
        explicit both ways because `setup_wizard` ships it false, which never
        reaches the mask reasoning at all."""
        from istota.config import (
            BrainConfig,
            NativeBrainConfig,
            SecurityConfig,
            SessionLogConfig,
        )

        workspace = tmp_path / "istota-home"
        (workspace / "tmp").mkdir(parents=True)
        (workspace / "istota.db").touch()
        return make_config(
            db_path=workspace / "istota.db",
            temp_dir=workspace / "tmp",
            workspace_path=workspace,
            security=SecurityConfig(sandbox_enabled=sandbox_enabled),
            brain=BrainConfig(
                kind="native",
                native=NativeBrainConfig(session_log=SessionLogConfig()),
            ),
        )

    def test_the_two_shapes_disagree_which_is_the_point_of_the_check(
        self, make_config, tmp_path,
    ):
        # Both have the sandbox on, so only the mask refusal separates them;
        # an "under db_path.parent" copy would answer the same for both.
        ansible = self._config(make_config, tmp_path / "a")
        assert self._run(ansible).status == OK

        r = self._run(self._workspace_shape(make_config, tmp_path / "b", sandbox_enabled=True))
        assert r.status == WARN
        assert "unbound" in r.detail.lower()
        assert "workspace" in r.detail.lower()
        assert r.remedy

    def test_warns_when_the_sandbox_is_switched_off_entirely(
        self, make_config, tmp_path,
    ):
        # On a layout whose mask would otherwise be emitted. Written against the
        # workspace shape it passes on the mask-refusal reason instead and stays
        # green with this arm deleted. Measured.
        from istota.config import SecurityConfig

        config = self._config(make_config, tmp_path)
        config.security = SecurityConfig(sandbox_enabled=False)
        r = self._run(config)
        assert r.status == WARN
        assert "switched off on this deployment" in r.detail
        assert r.remedy

    def test_the_database_in_the_workspace_with_the_sandbox_off_warns_on_both_counts(
        self, make_config, tmp_path,
    ):
        # The workspace layout *and* `sandbox_enabled = false`, which the old
        # standalone wizard wrote; gating the mask arm on `sandbox_enabled` made
        # this a plain OK.
        # Both reasons are named, availability first: whether a mask exists at
        # all outranks where it would land.
        r = self._run(self._workspace_shape(make_config, tmp_path, sandbox_enabled=False))
        assert r.status == WARN
        assert "unbound" in r.detail.lower()
        assert r.remedy
        assert "switched off on this deployment" in r.detail
        assert "workspace" in r.detail.lower()
        assert r.detail.index("switched off") < r.detail.index("workspace")

    # -- the availability axis ---------------------------------------------

    def test_warns_when_bubblewrap_does_not_work_on_this_deployment(
        self, make_config, tmp_path, monkeypatch,
    ):
        # The shipped Docker stack: no mask is emitted while `sandbox_enabled`
        # reads true, on the layout whose mask *would* cover the directory.
        _bwrap(monkeypatch, False, checked=True)
        r = self._run(self._config(make_config, tmp_path, logs=True))
        assert r.status == WARN
        assert "unbound" in r.detail.lower()
        assert "bubblewrap" in r.detail.lower()
        assert r.remedy

    def test_a_nested_probe_is_unknown_rather_than_an_exposure(
        self, make_config, tmp_path, monkeypatch,
    ):
        """Inside a task's own sandbox the probe observed only its own
        namespace, so the logs must not be reported unbound — the
        `security.sandbox_effective` defect, one prefix along."""
        monkeypatch.setenv("ISTOTA_SANDBOXED", "1")
        _bwrap(monkeypatch, False, checked=True)
        r = self._run(self._config(make_config, tmp_path, logs=True))

        assert "could not be established" in r.detail
        assert "unbound rather than masked" not in r.detail
        assert "ISTOTA_SANDBOXED" in r.detail

    def test_an_unavailable_sandbox_and_a_refused_mask_are_both_reported(
        self, make_config, tmp_path, monkeypatch,
    ):
        # Neither reason pre-empts the other, or an operator who fixes one is
        # told nothing about the second. Availability leads on this arm too.
        _bwrap(monkeypatch, False, checked=True)
        r = self._run(self._workspace_shape(make_config, tmp_path, sandbox_enabled=True))
        assert r.status == WARN
        assert "bubblewrap" in r.detail.lower()
        assert "workspace" in r.detail.lower()
        assert r.detail.index("bubblewrap") < r.detail.index("workspace")

    def _recording_probe(self, monkeypatch, *, cached, answer=True):
        """Stand in for the bwrap probe, recording whether it was invoked.

        A `subprocess` spy cannot answer the spawn question here:
        `_bwrap_available` returns at its `sys.platform` check on a developer
        machine and memoizes afterwards, so the spy stays empty with the
        `probe` gate deleted while this recorder fires. Measured.
        """
        from istota import executor

        calls: list[str] = []

        def _probe():
            calls.append("bwrap")
            return answer

        monkeypatch.setattr(executor, "_bwrap_available", _probe)
        monkeypatch.setattr(executor, "_bwrap_checked", cached)
        return calls

    def test_probe_false_does_not_claim_a_mask_it_could_not_verify(
        self, make_config, tmp_path, monkeypatch,
    ):
        # With a cold memo the availability axis cannot be answered, and the
        # cheap half cannot tell the Ansible shape from the Docker one. The
        # finding must not assert the exposure in one clause and disclaim it in
        # the next on a deployment whose mask is fine.
        calls = self._recording_probe(monkeypatch, cached=None)
        r = self._run(self._config(make_config, tmp_path, logs=True), probe=False)
        assert calls == [], "probe=False invoked the bwrap probe"
        assert r.status == WARN
        assert "not probed" in r.detail
        assert "could not be established" in r.detail
        assert "unbound" not in r.detail.lower()

    def test_probe_false_answers_from_a_warm_memo_rather_than_declining_to_look(
        self, make_config, tmp_path, monkeypatch,
    ):
        # The daemon probes at start-up, and a warm memo of False is the Docker
        # shape this is about, so "not probed" there would be wrong.
        calls = self._recording_probe(monkeypatch, cached=False)
        r = self._run(self._config(make_config, tmp_path, logs=True), probe=False)
        assert calls == []
        assert r.status == WARN
        assert "bubblewrap does not work" in r.detail
        assert "not probed" not in r.detail

    def test_an_availability_question_that_raises_is_a_finding_not_a_pass(
        self, make_config, tmp_path, monkeypatch,
    ):
        # Swallowing to `True` reinstated ISSUE-381 in miniature: an answer
        # nobody could get, reported as a protection in place.
        _broken_availability(monkeypatch)
        r = self._run(self._config(make_config, tmp_path, logs=True))
        assert r.status == WARN
        assert "could not be determined" in r.detail

    @pytest.mark.requires_dac
    def test_fails_on_an_unwritable_directory(self, make_config, tmp_path):
        config = self._config(make_config, tmp_path, logs=True)
        log_dir = config.db_path.parent / "logs"
        os.chmod(log_dir, 0o500)
        try:
            r = self._run(config)
        finally:
            os.chmod(log_dir, 0o700)
        assert r.status == FAIL
        assert r.remedy

    # -- the ceiling is what actually binds --------------------------------

    def _record_sweep(self, config, **fields):
        from istota import db as _db
        from istota.session.session_log import (
            SWEEP_STATE_KEY,
            SWEEP_STATE_NAMESPACE,
            SweepResult,
            encode_sweep_state,
        )

        _db.init_db(config.db_path)
        with _db.get_db(config.db_path) as conn:
            _db.shared_kv_set(
                conn,
                SWEEP_STATE_NAMESPACE,
                SWEEP_STATE_KEY,
                encode_sweep_state(SweepResult(**fields), now=time.time()),
                "test",
            )

    @pytest.mark.parametrize(
        "sweep,session_log,status,named",
        [
            # `deleted_size > 0` means retention is a function of load rather
            # than `retention_days`; an operator wanting 14 days and getting 3
            # should be told.
            ({"deleted_size": 7}, {}, WARN, "retention"),
            ({"deleted_age": 12}, {}, OK, None),
            # The worse condition: over the ceiling with everything inside the
            # live window, so nothing is reclaiming it at all.
            ({"deleted_size": 3, "still_over": True}, {}, WARN, "nothing it could evict"),
            # With both rules off nothing rewrites the row, so a stale
            # `deleted_size` would warn for ever about a rule that never runs.
            ({"deleted_size": 9}, {"retention_days": 0, "max_total_gb": 0}, OK, None),
        ],
        ids=["evicted-by-size", "evicted-by-age", "still-over", "stale-row-both-rules-off"],
    )
    def test_the_last_sweep(self, make_config, tmp_path, sweep, session_log, status, named):
        config = self._config(make_config, tmp_path, logs=True, **session_log)
        self._record_sweep(config, **sweep)
        r = self._run(config)
        assert r.status == status
        if status == WARN:
            assert r.remedy
        if named:
            assert named in r.detail.lower() or named in r.detail

    def test_the_exposure_and_the_retention_findings_are_composed_not_raced(
        self, make_config, tmp_path,
    ):
        # An operator-set `dir` and the standalone shape are permanent exposure
        # conditions, so returning at the first finding made the retention arm
        # unreachable on exactly the deployments that need it.
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        config = self._config(make_config, tmp_path, dir=str(elsewhere))
        self._record_sweep(config, deleted_size=4)
        r = self._run(config)
        assert r.status == WARN
        assert "unbound" in r.detail.lower()
        assert "retention" in r.detail.lower()

    def test_an_infinite_ceiling_reads_as_no_ceiling(self, make_config, tmp_path):
        # TOML spells `inf` and the sweep reads it as no ceiling; the two
        # consumers of the setting must agree.
        r = self._run(self._config(make_config, tmp_path, logs=True, max_total_gb=float("inf")))
        assert "of inf GB" not in r.detail
        assert "no ceiling configured" in r.detail

    @pytest.mark.parametrize(
        "files",
        [("alice/a.jsonl", "stray.jsonl"), ("alice/deep/a.jsonl",)],
        ids=["stray-file-at-the-root", "nested-file-in-a-user-tree"],
    )
    def test_the_file_count_matches_what_the_sweep_measures(self, make_config, tmp_path, files):
        # The sweep measures per-user directories recursively, so a stray file
        # at the root is in no user's tree and a nested one is counted.
        config = self._config(make_config, tmp_path)
        for rel in files:
            path = config.db_path.parent / "logs" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * 4096)
        assert "1 file" in self._run(config).detail

    def test_an_unreadable_state_row_is_not_a_finding(self, make_config, tmp_path):
        from istota import db as _db
        from istota.session.session_log import SWEEP_STATE_KEY, SWEEP_STATE_NAMESPACE

        config = self._config(make_config, tmp_path, logs=True)
        _db.init_db(config.db_path)
        with _db.get_db(config.db_path) as conn:
            _db.shared_kv_set(
                conn, SWEEP_STATE_NAMESPACE, SWEEP_STATE_KEY, "not json", "test",
            )
        assert self._run(config).status == OK

    def test_the_check_never_raises_on_a_broken_config(self, make_config, tmp_path):
        # A `dir` that names a file must come back as a finding, not an exception.
        config = self._config(make_config, tmp_path)
        blocker = tmp_path / "afile"
        blocker.write_text("x")
        config.brain.native.session_log.dir = str(blocker)
        assert self._run(config).status in (WARN, FAIL)


class TestTaskControlDir:
    """`runtime.task_control_dir` — the daemon-owned tree the framework writes
    each task's prompt halves, briefing metadata and prepared image attachments
    into.

    Two independent questions, both answered on every run: is the tree itself a
    directory the daemon owns at 0700, and is anything model-writable at or
    above it. The second is what the layout rests on — the tree is a *sibling*
    of the per-user workspaces — and it is a property of the rendered config,
    the class of fact the suite cannot see. The mask axis runs the other way
    from `runtime.session_log_dir`'s: a mask *over* the control tree takes away
    a file the task must open, so the finding is the mask existing.
    """

    NAME = "runtime.task_control_dir"

    def _config(self, make_config, tmp_path, *, users=("alice",), **overrides):
        from istota.config import UserConfig

        temp = tmp_path / "srv" / "tmp"
        temp.mkdir(parents=True, exist_ok=True)
        data = tmp_path / "srv" / "data"
        data.mkdir(parents=True, exist_ok=True)
        (data / "istota.db").touch()
        # A mapping is taken as written, so a test that needs resources on a
        # user can pass one; rebuilding it from the keys once ran the resource
        # tests against users with no rows, passing on an OK that meant nothing.
        if not isinstance(users, dict):
            users = {u: UserConfig() for u in users}
        kwargs = {
            "db_path": data / "istota.db",
            "temp_dir": temp,
            "users": users,
        }
        kwargs.update(overrides)
        return make_config(**kwargs)

    def _run(self, config, **kwargs):
        return run_checks(config, only=(self.NAME,), **kwargs)[0]

    def _root(self, config, mode=None):
        """The control root; with `mode`, created and chmod'd to it (after the
        `mkdir`, so the umask cannot decide the mode under test)."""
        from istota.executor import CONTROL_DIR_NAME

        root = Path(config.temp_dir).resolve() / CONTROL_DIR_NAME
        if mode is not None:
            root.mkdir(parents=True)
            os.chmod(root, mode)
        return root

    def test_skips_when_no_users_are_configured(self, make_config, tmp_path):
        # Nothing names a control directory until a task runs for somebody.
        r = self._run(self._config(make_config, tmp_path, users=()))
        assert r.status == SKIP
        assert "user" in r.detail

    # -- the healthy shape -------------------------------------------------

    def test_ok_before_the_tree_exists(self, make_config, tmp_path):
        # `ensure_task_control_dir` creates it on the first task. The OK line
        # names the root and how many users it resolved for.
        config = self._config(make_config, tmp_path, users=("alice", "bob"))
        r = self._run(config)
        assert r.status == OK
        assert str(self._root(config)) in r.detail
        assert "2" in r.detail

    def test_ok_on_a_well_formed_tree(self, make_config, tmp_path):
        """Also the control for the uid finding below, which would otherwise pass
        on a check that reported a uid line unconditionally."""
        config = self._config(make_config, tmp_path)
        root = self._root(config, 0o700)
        (root / "alice").mkdir()
        os.chmod(root / "alice", 0o700)
        r = self._run(config)
        assert r.status == OK
        assert not r.remedy
        assert "uid" not in r.detail

    # -- question one: is the tree itself ours ------------------------------

    def test_reports_a_widened_root(self, make_config, tmp_path):
        # Self-healing on the next task, but only while the daemon still owns
        # the directory; until then every local account can walk into it.
        config = self._config(make_config, tmp_path)
        self._root(config, 0o755)
        r = self._run(config)
        assert r.status == WARN
        assert "0755" in r.detail
        assert r.remedy

    @pytest.mark.parametrize("shape", ["file", "symlink"])
    def test_fails_when_the_root_is_not_a_directory(self, make_config, tmp_path, shape):
        # `_ensure_control_level` refuses either with ENOTDIR or on its
        # containment equality, so every task of every user fails at start-up.
        config = self._config(make_config, tmp_path)
        if shape == "file":
            self._root(config).write_text("not a directory")
        else:
            elsewhere = tmp_path / "elsewhere"
            elsewhere.mkdir()
            self._root(config).symlink_to(elsewhere)
        r = self._run(config)
        assert r.status == FAIL
        assert ("not a directory" if shape == "file" else "symlink") in r.detail
        assert r.remedy

    def test_reports_a_root_owned_by_another_account(
        self, make_config, tmp_path, monkeypatch,
    ):
        # Every task under the level would fail, but WARN: the only uid
        # available is this process's, `istota doctor` is often run from an
        # operator's own account, and a FAIL mails every admin from the sweep.
        # The real uid is read *before* the patch, since `doctor.os` is `os`.
        config = self._config(make_config, tmp_path)
        self._root(config, 0o700)
        mine = os.geteuid()
        monkeypatch.setattr(doctor.os, "geteuid", lambda: mine + 1)
        r = self._run(config)
        assert r.status == WARN
        # Both uids, so a reader can tell which of the two cases they are in.
        assert f"owned by uid {mine}" in r.detail
        assert f"runs as uid {mine + 1}" in r.detail
        assert r.remedy

    @pytest.mark.parametrize("shape", ["widened", "file"])
    def test_reports_a_per_user_level(self, make_config, tmp_path, shape):
        # `_ensure_control_level` checks all three levels and fails the task
        # from any of them, so inspecting only the root reports a healthy
        # deployment while every task of one user fails.
        config = self._config(make_config, tmp_path)
        root = self._root(config, 0o700)
        if shape == "widened":
            (root / "alice").mkdir()
            os.chmod(root / "alice", 0o755)
        else:
            (root / "alice").write_text("not a directory")
        r = self._run(config)
        assert r.status == (WARN if shape == "widened" else FAIL)
        assert "control directory of user 'alice'" in r.detail
        if shape == "widened":
            assert "0755" in r.detail
            assert r.remedy

    # -- question two: is anything model-writable above it ------------------

    def test_reports_a_user_workspace_at_or_above_the_control_tree(
        self, make_config, tmp_path,
    ):
        # `{temp_dir}/{user}` is bound read-write into that user's sandbox; a
        # link resolving it to the shared temp root puts every user's control
        # tree inside that bind.
        config = self._config(make_config, tmp_path, users=("alice", "bob"))
        temp = Path(config.temp_dir)
        (temp / "bob").symlink_to(temp)
        r = self._run(config)
        assert r.status == WARN
        assert "overlaps the control tree" in r.detail
        assert "bob" in r.detail
        assert r.remedy

    def test_reports_the_user_id_that_collides_with_the_control_directory(
        self, make_config, tmp_path,
    ):
        # `get_user_temp_dir` is a plain join, so this user's scratch directory
        # is exactly where the control root goes. `get_task_control_dir`
        # refuses the name; this says so out loud.
        r = self._run(self._config(make_config, tmp_path, users=("alice", ".control")))
        assert r.status == FAIL
        # Both arms by name: the refusal alone satisfies a loose `".control"`
        # check and would stay green with the overlap comparison deleted.
        assert "no control directory can be named for '.control'" in r.detail
        assert "the workspace of user '.control'" in r.detail
        assert "overlaps the control tree" in r.detail
        assert r.remedy

    @pytest.mark.parametrize(
        "path,permissions,sandbox,status",
        [
            # A `user_resources` row resolves to `mount / resource_path`,
            # bounded by the workspace root alone, so where `temp_dir` sits
            # under it a row is a second route into the tree. No shipped shape
            # produces the layout; this would say so if one did.
            ("tmp/.control", "readwrite", True, WARN),
            # Read-only is the read exposure: one task reading every other task
            # of that user's assembled prompt.
            ("tmp", "read", True, WARN),
            # Nothing is bound with the sandbox off, so there is no bind to
            # widen. The *requested* flag, because the effective one spawns.
            ("tmp/.control", "readwrite", False, OK),
            ("Docs", "readwrite", True, OK),
        ],
        ids=["readwrite-row", "read-only-row", "sandbox-off", "row-elsewhere"],
    )
    def test_a_resource_row(self, make_config, tmp_path, path, permissions, sandbox, status):
        from istota.config import ResourceConfig, SecurityConfig, UserConfig

        mount = tmp_path / "mount"
        temp = mount / "tmp"
        temp.mkdir(parents=True)
        (mount / "Docs").mkdir(parents=True, exist_ok=True)
        config = self._config(
            make_config, tmp_path,
            temp_dir=temp,
            workspace_path=mount,
            security=SecurityConfig(sandbox_enabled=sandbox),
            users={
                "alice": UserConfig(
                    resources=[ResourceConfig(type="folder", path=path, permissions=permissions)],
                ),
            },
        )
        r = self._run(config)
        assert r.status == status
        if status == WARN:
            assert "overlaps the control tree" in r.detail
            assert permissions in r.detail
            assert r.remedy

    def test_reports_a_repos_subtree_that_holds_the_control_tree(
        self, make_config, tmp_path,
    ):
        # Measured in review: with `temp_dir` under `{repos_dir}/{user}`, a
        # read-write bind for an admin developer task, the check said `ok`.
        from istota.config import DeveloperConfig, SecurityConfig

        repos = tmp_path / "repos"
        temp = repos / "alice" / "tmp"
        temp.mkdir(parents=True)
        config = self._config(
            make_config, tmp_path,
            temp_dir=temp,
            security=SecurityConfig(sandbox_enabled=True),
            developer=DeveloperConfig(enabled=True, repos_dir=str(repos)),
        )
        r = self._run(config)
        assert r.status == WARN
        assert "overlaps the control tree" in r.detail
        assert "repos subtree" in r.detail

    def test_reports_a_sandbox_ro_paths_entry_over_the_control_tree(
        self, make_config, tmp_path,
    ):
        # `load_config` already logs this once per process; doctor is the
        # surface an operator reads, and this entry is bound verbatim.
        from istota.config import SecurityConfig

        config = self._config(make_config, tmp_path)
        config.security = SecurityConfig(
            sandbox_enabled=True, sandbox_ro_paths=[str(config.temp_dir)],
        )
        r = self._run(config)
        assert r.status == WARN
        assert "sandbox_ro_paths entry" in r.detail
        assert "overlaps the control tree" in r.detail

    # -- question two, second half: the database mask -----------------------

    def _bwrap(self, monkeypatch, *, available=True, cached=True):
        """Stand in for the bwrap capability probe, recording each invocation.
        A `subprocess` spy cannot see the spawn: `_bwrap_available` returns at
        its platform check on macOS and memoizes after its first call."""
        from istota import executor

        calls: list[str] = []

        def _probe():
            calls.append("bwrap")
            return available

        monkeypatch.setattr(executor, "_bwrap_available", _probe)
        monkeypatch.setattr(executor, "_bwrap_checked", cached)
        return calls

    def _masked(self, make_config, tmp_path, user=None):
        """Put `db_path` at the control root, or inside `user`'s level, so the
        database mask lands on the tree. A mask anywhere above `temp_dir`
        shadows the workspace and is refused, so only these reach it."""
        config = self._config(make_config, tmp_path)
        target = self._root(config, 0o700)
        if user is not None:
            target = target / user
            target.mkdir()
        config.db_path = target / "istota.db"
        config.db_path.touch()
        return config, target

    @pytest.mark.parametrize("user", [None, "alice"], ids=["over-the-tree", "inside-one-level"])
    def test_reports_a_mask_that_reaches_the_control_tree(
        self, make_config, tmp_path, monkeypatch, user,
    ):
        # The mask is the last mount operation, so a control directory under it
        # could never be opened and every Claude Code task would fail at
        # start-up. A mask inside the tree takes one user's and is emitted
        # rather than refused; a one-directional test reported nothing there.
        self._bwrap(monkeypatch, available=True)
        config, target = self._masked(make_config, tmp_path, user)
        r = self._run(config)
        assert r.status == WARN
        # The established prefix by name: "masked out of every sandbox" alone
        # is a substring of the "would be" prefix too.
        assert doctor._CONTROL_MASKED in r.detail
        assert str(target) in r.detail
        assert r.remedy

    def test_a_mask_that_is_refused_does_not_produce_a_finding(
        self, make_config, tmp_path, monkeypatch,
    ):
        # `mask_shadowed_by` is the sandbox builder's own predicate: "is the
        # tree under db_path.parent" answers True on the standalone install,
        # where the mask is refused and never emitted.
        from istota.config import UserConfig

        self._bwrap(monkeypatch, available=True)
        workspace = tmp_path / "istota-home"
        (workspace / "tmp").mkdir(parents=True)
        (workspace / "istota.db").touch()
        config = make_config(
            db_path=workspace / "istota.db",
            temp_dir=workspace / "tmp",
            workspace_path=workspace,
            users={"alice": UserConfig()},
        )
        assert "masked" not in self._run(config).detail

    def test_the_healthy_layout_asks_no_availability_question_at_all(
        self, make_config, tmp_path, monkeypatch,
    ):
        # The answer cannot change the verdict where no mask would reach the
        # tree, and asking it spawns, so the shape question is asked first.
        calls = self._bwrap(monkeypatch, available=True, cached=None)
        assert self._run(self._config(make_config, tmp_path)).status == OK
        assert calls == []

    def test_probe_false_does_not_spawn_for_the_mask_question(
        self, make_config, tmp_path, monkeypatch,
    ):
        # And it must not assert, in an unestablished answer, that the tree is
        # masked: neither pass on an unsettled question nor assert an
        # unobserved condition.
        calls = self._bwrap(monkeypatch, cached=None)
        r = self._run(self._masked(make_config, tmp_path)[0], probe=False)
        assert calls == [], "probe=False invoked the bwrap probe"
        assert r.status == WARN
        assert "could not be established" in r.detail
        assert "is masked out of every sandbox" not in r.detail

    def test_a_warm_memo_answers_without_probing(
        self, make_config, tmp_path, monkeypatch,
    ):
        # The daemon probes at start-up, so "could not be established" while
        # `_bwrap_checked` holds the answer would be wrong.
        calls = self._bwrap(monkeypatch, available=False, cached=False)
        r = self._run(self._masked(make_config, tmp_path)[0], probe=False)
        assert calls == []
        assert "would be masked" in r.detail
        assert "could not be established" not in r.detail

    def test_both_questions_are_reported_rather_than_the_first(
        self, make_config, tmp_path,
    ):
        # An operator who fixes one reason would otherwise hear nothing about
        # the second and still have the tree reachable.
        config = self._config(make_config, tmp_path, users=("alice", "bob"))
        self._root(config, 0o755)
        temp = Path(config.temp_dir)
        (temp / "bob").symlink_to(temp)
        r = self._run(config)
        assert r.status == WARN
        # `"0755"` alone appears in the unconditional `observed` prefix, so
        # assert on wording only the mode finding produces.
        assert "rather than 0700" in r.detail
        assert "overlaps the control tree" in r.detail

    @pytest.mark.parametrize("broken", ["relative-temp-dir", "empty-db-path"])
    def test_never_raises(self, make_config, tmp_path, broken):
        # Called directly rather than through `run_checks`, which catches every
        # exception and would report a raise as a plain FAIL.
        config = self._config(make_config, tmp_path)
        if broken == "relative-temp-dir":
            config.temp_dir = Path("relative/tmp")
        else:
            config.db_path = Path("")
            config.workspace_path = None
        r = doctor.check_task_control_dir(config, True)
        assert r.status in (OK, WARN, FAIL, SKIP)


class TestSandboxMasksUsesTheNativeProfile:
    """The `sandbox.masks` probe execs `/bin/sh`, not the `claude` CLI.

    It moved to `SandboxProfile.NATIVE` with the profile split, so a diagnostic
    no longer builds a namespace holding the subscription credential. The claim
    that came with that move is that its *verdict* is unchanged: everything the
    probe reads — the two database masks, and the system binds that make
    `/bin/sh` resolve — is part of the generic plan and identical under both
    profiles. The verdict is asserted end to end only on the Linux tier
    (`tests/linux/test_sandbox_profiles_real.py`).
    """

    @pytest.fixture
    def claude_home(self, tmp_path, monkeypatch):
        """A HOME with a sentinel at every Claude runtime path, so "the probe
        carries none of them" is an assertion about the gate rather than about
        an empty home directory."""
        home = tmp_path / "home"
        for d in (
            ".local/bin", ".local/share/claude", ".local/state/claude",
            ".claude/projects", ".claude/debug", ".claude/todos",
        ):
            (home / d).mkdir(parents=True)
        (home / ".claude" / ".credentials.json").write_text('{"token": "sentinel"}')
        monkeypatch.setenv("HOME", str(home))
        return home

    def _run_and_capture(self, make_config, monkeypatch, tmp_path):
        monkeypatch.setattr(doctor, "_bwrap_usable", lambda: True)
        monkeypatch.setattr("istota.executor._bwrap_available", lambda: True)
        seen = {}

        class _Result:
            stdout = ""
            stderr = ""
            returncode = 0

        def _capture(cmd, **kwargs):
            seen["cmd"] = cmd
            return _Result()

        monkeypatch.setattr(doctor.subprocess, "run", _capture)
        # That is the subprocess module itself, so executor's flag probes answer
        # from _capture too; a fresh cache keeps that answer in this test.
        monkeypatch.setattr("istota.executor._bwrap_flag_support", {})
        # The database in a directory of its own: beside the mount a mask is
        # refused, which would make every assertion about the refusal.
        config = make_config(db_path=tmp_path / "data" / "istota.db")
        Path(config.db_path).parent.mkdir(parents=True, exist_ok=True)
        Path(config.db_path).touch()
        verdict = run_checks(config, only=("sandbox.masks",), deep=True)[0]
        return verdict, seen["cmd"], config

    def test_the_probe_is_built_under_the_native_profile_and_still_masks(
        self, make_config, monkeypatch, claude_home, tmp_path,
    ):
        """The mask half is the control: a NATIVE probe that had lost the masks
        would satisfy "no Claude paths" perfectly."""
        verdict, cmd, config = self._run_and_capture(make_config, monkeypatch, tmp_path)

        assert verdict.status == OK
        assert cmd[0] == "bwrap"
        for token in cmd:
            assert str(claude_home / ".claude") not in token
            assert str(claude_home / ".local") not in token

        masked = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--tmpfs"]
        db_dir = Path(config.db_path).parent.resolve()
        assert str(db_dir) in masked
        # `_mask_dir` skips a candidate an earlier mask already covers, so the
        # module root is asserted covered rather than masked on its own.
        assert config.module_db_root().resolve().is_relative_to(db_dir)


class TestVerdict:
    """`verdict` — the adapter for a caller that needs a boolean and a sentence.

    `heartbeat._check_self` is the consumer (the removed `!check` was the other);
    both used to compute pass/fail from their own hand-rolled probe.
    """

    @staticmethod
    def _results(*statuses):
        return [CheckResult(f"a.{i}", s, "detail") for i, s in enumerate(statuses)]

    @pytest.mark.parametrize(
        "statuses,healthy,summary",
        [
            ((OK, FAIL), False, "1 fail"),
            # A warning that pages someone is a failure wearing the wrong label;
            # `heartbeat._check_self` used to return unhealthy for one.
            ((OK, WARN), True, "1 warn"),
            # A run that checked nothing must not read as one that passed
            # everything, so the count carries the caveat.
            ((SKIP, SKIP), True, "2 skip"),
            ((SKIP, SKIP), True, "0 ok"),
        ],
        ids=["fail", "warn", "all-skip", "all-skip-no-ok"],
    )
    def test_the_verdict(self, statuses, healthy, summary):
        got_healthy, got_summary = doctor.verdict(self._results(*statuses))
        assert got_healthy is healthy
        assert summary in got_summary

    def test_every_status_appears_in_the_summary_in_order(self):
        assert doctor.verdict(self._results(OK, WARN, FAIL, SKIP))[1] == "1 ok, 1 warn, 1 fail, 1 skip"

    def test_an_empty_list_says_so_in_words(self):
        assert doctor.verdict([]) == (True, "no checks ran")

    @pytest.mark.parametrize("statuses", [(OK,), (WARN,), (FAIL,), (SKIP,), ()])
    def test_it_agrees_with_exit_code(self, statuses):
        """A caller reading the bool and a caller reading `exit_code` must not
        disagree about whether the deployment is healthy."""
        results = self._results(*statuses)
        healthy, _ = doctor.verdict(results)
        assert healthy is (exit_code(results) == 0)

    def test_verdict_and_summarize_are_different_functions(self):
        """`summarize` returns counts by status and `verdict` a bool and a
        sentence; a tidy-up merging them would hand the two callers a dict."""
        assert doctor.verdict is not doctor.summarize
        results = self._results(OK)
        assert isinstance(doctor.summarize(results), dict)
        assert isinstance(doctor.verdict(results), tuple)


#: The two files that used to carry a hand-rolled copy of the health probe.
_ONCE_HAND_ROLLED = ("heartbeat.py", "commands.py")

#: Strings that only a hand-rolled copy of the probe can contain. The marker is
#: what the copies asked the model to echo; `build_bwrap_cmd` is how they
#: wrapped it. Both now live in `doctor.check_model_execution` and nowhere else.
_PROBE_FINGERPRINTS = (_MODEL_MARKER, "build_bwrap_cmd")


@pytest.mark.parametrize("filename", _ONCE_HAND_ROLLED)
def test_no_hand_rolled_health_probe(filename):
    """Neither caller carries its own health probe any more.

    Cheap, and it is what stops the copies growing back — the same shape as
    `tests/test_lint_scope.py`. Both files ran the same five checks as doctor's
    registry, in the same order, drifting from it and from each other; the whole
    point of pointing them at `run_checks` is that there is one copy.
    """
    source = Path(doctor.__file__).parent / filename
    text = source.read_text()
    for fingerprint in _PROBE_FINGERPRINTS:
        assert fingerprint not in text, (
            f"{filename} contains {fingerprint!r} — a hand-rolled health probe "
            "has grown back. The one copy lives in "
            "`doctor.check_model_execution`; call `doctor.run_checks` instead."
        )


# ---------------------------------------------------------------------------
# talk.signaling_*
# ---------------------------------------------------------------------------


def _signaling_config(make_config, *, talk=True, enabled=True, url="", **fields):
    from istota.config import NextcloudConfig, TalkConfig, TalkSignalingConfig

    config = make_config(nextcloud=NextcloudConfig(url="https://nc.example.com"))
    config.talk = TalkConfig(
        enabled=talk,
        signaling=TalkSignalingConfig(enabled=enabled, url=url, **fields),
    )
    return config


def _settings_payload(mode="external", server="https://hpb.example.com/signaling"):
    from istota.transport.talk import signaling as sig

    return sig.parse_settings(
        {"signalingMode": mode, "server": server, "helloAuthParams": {}},
        nextcloud_url="https://nc.example.com",
    )


def _caps(mode="external", key="LS0tLS1CRUdJTiBQVUJMSUMgS0VZ"):
    config = {"signaling": {"mode": mode}}
    if key is not None:
        config["signaling"]["hello-v2-token-key"] = key
    return {"capabilities": {"spreed": {"config": config}}}


@pytest.fixture
def signaling_seams(monkeypatch):
    """Stand in for the three network calls the signaling checks make, which
    against the real thing would assert about the developer's own host."""
    doctor.reset_signaling_probe_memo()

    state = {
        "settings": _settings_payload(),
        "settings_error": "",
        "welcome": {"type": "welcome", "welcome": {
            "version": "2.1.1",
            "features": ["hello-v2", "chat-relay", "welcome"],
        }},
        "welcome_error": "",
        "capabilities": _caps(),
        "capabilities_error": "",
        "urls": [],
    }

    def fake_settings(config, timeout):
        if state["settings_error"]:
            return None, state["settings_error"]
        return state["settings"], ""

    def fake_welcome(ws_url, timeout):
        state["urls"].append(ws_url)
        if state["welcome_error"]:
            return {}, state["welcome_error"]
        return state["welcome"], ""

    def fake_caps(config, timeout):
        if state["capabilities_error"]:
            return None, state["capabilities_error"]
        return state["capabilities"], ""

    monkeypatch.setattr(doctor, "_signaling_settings", fake_settings)
    monkeypatch.setattr(doctor, "_signaling_welcome_frame", fake_welcome)
    monkeypatch.setattr(doctor, "_signaling_capabilities", fake_caps)
    yield state
    doctor.reset_signaling_probe_memo()


_SIGNALING_CHECKS = (
    "talk.signaling_reachable",
    "talk.signaling_chat_relay",
    "talk.signaling_auth",
    "talk.signaling_watchers",
)


def test_the_signaling_checks_are_registered_deployment_scoped_and_cheap():
    # Every one asks about a rendered config, a running signaling server or a
    # live supervisor, none of which a bare `docker run` has.
    names = {name for name, _ in CHECKS}
    for name in _SIGNALING_CHECKS:
        assert name in names
        assert doctor.CHECK_SCOPES[name] == DEPLOYMENT
        assert name not in DEEP_CHECKS
        assert name not in LIVE_CHECKS


class TestSignalingReachable:
    """The HPB answers a ``welcome``, read before any hello.

    Unauthenticated by construction: no hello, so no signaling session and no
    ``participants/active`` POST. ``doctor`` runs on a scheduler interval and
    from the admin Health pane, so a check that joined a room would put a
    phantom participant in it every time somebody opened a dashboard.
    """

    @pytest.mark.parametrize("fields", [{"enabled": False}, {"talk": False}], ids=["signaling-off", "talk-off"])
    def test_disabled_skips(self, make_config, signaling_seams, fields):
        result = doctor.check_signaling_reachable(_signaling_config(make_config, **fields), True)
        assert result.status == SKIP

    def test_a_deployment_with_nothing_configured_skips(self, make_config):
        """The spec's acceptance line: answers `skip`, not `fail`."""
        results = run_checks(make_config(), only=("talk.signaling_reachable",))
        assert [r.status for r in results] == [SKIP]

    def test_probe_disabled_opens_no_socket(self, make_config, signaling_seams):
        result = doctor.check_signaling_reachable(_signaling_config(make_config), False)
        assert result.status == SKIP
        assert signaling_seams["urls"] == [], "a socket was opened under probe=False"

    def test_a_welcome_frame_from_the_discovered_server_is_ok(self, make_config, signaling_seams):
        result = doctor.check_signaling_reachable(_signaling_config(make_config), True)
        assert result.status == OK, result.detail
        assert "2.1.1" in result.detail
        assert signaling_seams["urls"] == ["wss://hpb.example.com/signaling/spreed"]

    def test_a_configured_url_wins_and_costs_nextcloud_nothing(
        self, make_config, signaling_seams, monkeypatch
    ):
        def refuse(config, timeout):
            raise AssertionError(
                "the settings endpoint was called for a configured URL"
            )

        monkeypatch.setattr(doctor, "_signaling_settings", refuse)
        config = _signaling_config(make_config, url="https://other.example.com/sig/")

        result = doctor.check_signaling_reachable(config, True)

        assert result.status == OK, result.detail
        assert signaling_seams["urls"] == ["wss://other.example.com/sig/spreed"]

    def test_internal_mode_skips_and_only_the_auth_check_fails(
        self, make_config, signaling_seams
    ):
        """One cause, one FAIL. With no backend registered there is nothing to
        reach, and `talk.signaling_auth` already FAILs it with the remedy that
        fixes it; a second FAIL would page an operator twice."""
        signaling_seams["settings"] = _settings_payload(mode="internal")
        signaling_seams["capabilities"] = _caps(mode="internal")
        config = _signaling_config(make_config)

        result = doctor.check_signaling_reachable(config, True)
        assert result.status == SKIP
        assert "internal" in result.detail
        assert "talk.signaling_auth" in result.detail

        results = run_checks(config, only=("talk.signaling_",))
        failed = [r.name for r in results if r.status == FAIL]
        assert failed == ["talk.signaling_auth"], [
            (r.name, r.status) for r in results
        ]

    def test_an_unreachable_server_fails_without_promising_a_boot_refusal(
        self, make_config, signaling_seams
    ):
        """An unreachable-but-registered server is not one of the two startup
        refusals: watchers retry on a backoff and reconciliation carries
        inbound meanwhile, so the remedy must not send the operator looking for
        a boot failure that will not happen."""
        signaling_seams["welcome_error"] = "connection refused"
        result = doctor.check_signaling_reachable(_signaling_config(make_config), True)

        assert result.status == FAIL
        assert "connection refused" in result.detail
        assert "refuses to start" not in result.remedy
        assert "room_sync_interval" in result.remedy

    def test_a_settings_call_that_failed_is_reported_with_its_cause(
        self, make_config, signaling_seams
    ):
        signaling_seams["settings_error"] = "401 Unauthorized"
        result = doctor.check_signaling_reachable(_signaling_config(make_config), True)

        assert result.status == SKIP
        assert "401" in result.detail

    def test_a_missing_library_fails_naming_the_extra(
        self, make_config, signaling_seams, monkeypatch
    ):
        from istota.transport.talk import signaling as sig

        def refuse():
            raise sig.SignalingUnavailable(
                "the websockets library is not installed; install istota[signaling]"
            )

        monkeypatch.setattr(sig, "require_websockets", refuse)
        result = doctor.check_signaling_reachable(_signaling_config(make_config), True)

        # A fault, not an unanswerable question: `enabled = true` with no
        # library is one of the two startup refusals.
        assert result.status == FAIL
        assert "signaling" in result.detail
        assert "refuses to start" in result.remedy
        assert signaling_seams["urls"] == []

    def test_the_probe_is_shared_with_the_chat_relay_check(
        self, make_config, signaling_seams
    ):
        """One socket per doctor run, not one per check: probing twice would
        double the settings call and the connect on every sweep and page load."""
        results = run_checks(_signaling_config(make_config), only=("talk.signaling_",))
        assert len(signaling_seams["urls"]) == 1, signaling_seams["urls"]
        assert {r.status for r in results} <= {OK, SKIP}


class TestSignalingChatRelay:
    def test_present_is_ok(self, make_config, signaling_seams):
        result = doctor.check_signaling_chat_relay(_signaling_config(make_config), True)
        assert result.status == OK

    def test_absent_warns_naming_the_consequence(self, make_config, signaling_seams):
        signaling_seams["welcome"] = {
            "type": "welcome",
            "welcome": {"version": "2.0.1", "features": ["hello-v2", "welcome"]},
        }
        result = doctor.check_signaling_chat_relay(_signaling_config(make_config), True)

        assert result.status == WARN
        assert "chat-relay" in result.detail
        assert result.remedy

    def test_an_unreachable_server_skips_rather_than_claiming_absence(
        self, make_config, signaling_seams
    ):
        """Reporting "no chat-relay" for a server we could not reach would send
        an operator to upgrade a server that is simply down."""
        signaling_seams["welcome_error"] = "connection refused"
        result = doctor.check_signaling_chat_relay(_signaling_config(make_config), True)

        assert result.status == SKIP
        assert "talk.signaling_reachable" in result.detail

    def test_probe_disabled_skips(self, make_config, signaling_seams):
        result = doctor.check_signaling_chat_relay(_signaling_config(make_config), False)
        assert result.status == SKIP
        assert signaling_seams["urls"] == []


class TestSignalingAuth:
    """Talk's own half: external mode, and a hello-v2 token key.

    Reads ``/cloud/capabilities`` and mints nothing. The mode question is
    answered by ``signaling.signaling_mode_reason``, the same predicate the
    startup refusal uses, so the two cannot disagree.
    """

    def _check(self, make_config, signaling_seams, capabilities=None, probe=True, **fields):
        if capabilities is not None:
            signaling_seams["capabilities"] = capabilities
        return doctor.check_signaling_auth(_signaling_config(make_config, **fields), probe)

    def test_external_with_a_key_is_ok(self, make_config, signaling_seams):
        assert self._check(make_config, signaling_seams).status == OK

    def test_internal_mode_fails(self, make_config, signaling_seams):
        result = self._check(make_config, signaling_seams, _caps(mode="internal"))

        assert result.status == FAIL
        assert "internal" in result.detail
        assert "talk:signaling" in result.remedy

    def test_no_hello_v2_key_warns_naming_the_non_expiring_ticket(
        self, make_config, signaling_seams
    ):
        result = self._check(make_config, signaling_seams, _caps(key=None))

        assert result.status == WARN
        assert "v1" in result.detail
        assert "expire" in result.detail or "rotate" in result.detail

    def test_the_key_itself_is_never_echoed(self, make_config, signaling_seams):
        """It is a *public* key, so this is hygiene rather than a boundary: a
        detail is one line of what was observed, not a base64 blob."""
        marker = "PUBLIC-KEY-MATERIAL-abcdef"
        result = self._check(make_config, signaling_seams, _caps(key=marker))

        assert marker not in result.detail
        assert marker not in result.remedy

    def test_unreadable_capabilities_warn_rather_than_pass(
        self, make_config, signaling_seams
    ):
        signaling_seams["capabilities_error"] = "connection timed out"
        result = self._check(make_config, signaling_seams)

        assert result.status == WARN
        assert "timed out" in result.detail

    @pytest.mark.parametrize(
        "probe,fields", [(False, {}), (True, {"enabled": False})], ids=["probe-disabled", "signaling-off"]
    )
    def test_skips(self, make_config, signaling_seams, probe, fields):
        assert self._check(make_config, signaling_seams, probe=probe, **fields).status == SKIP

    @pytest.mark.parametrize(
        "capabilities",
        [
            {"capabilities": {"spreed": {"config": {"signaling": {
                "hello-v2-token-key": "LS0tLS1CRUdJTg==",
            }}}}},
            {"capabilities": {}},
        ],
        ids=["no-mode-key", "no-spreed-block"],
    )
    def test_a_talk_that_publishes_no_mode_warns_rather_than_failing(
        self, make_config, signaling_seams, capabilities
    ):
        """`capabilities.spreed.config.signaling.mode` was read off the
        deployment this design was verified against; another Talk version may
        not publish it, and falling through `signaling_mode_reason`'s
        unreadable-mode arm would FAIL a deployment whose backend is fine."""
        result = self._check(make_config, signaling_seams, capabilities)

        assert result.status == WARN, result.detail
        if "spreed" in capabilities["capabilities"]:
            assert "mode" in result.detail
            assert "talk.signaling_reachable" in result.remedy


class TestSignalingWatchers:
    """The number that separates "the stream is working" from "the safety net
    is carrying it": a sweep-style net backfills silently, so every room stays
    current while the event path delivers nothing. ``rooms_behind`` is what
    makes that visible, and the census must not contradict itself.
    """

    @pytest.fixture(autouse=True)
    def _clear(self):
        from istota.transport.talk import signaling as sig

        sig.clear_stats_source()
        yield
        sig.clear_stats_source()

    def _check(self, make_config, probe=True, enabled=True, **fields):
        from istota.transport.talk import signaling as sig

        base = {"watchers": 3, "connected": 3, "disconnected": [], "rooms_behind": 0}
        base.update(fields)
        sig.set_stats_source(lambda: dict(base))
        return doctor.check_signaling_watchers(_signaling_config(make_config, enabled=enabled), probe)

    def test_no_supervisor_in_this_process_skips(self, make_config):
        """doctor also runs outside the daemon (the CLI), which was never
        supposed to have watchers."""
        result = doctor.check_signaling_watchers(_signaling_config(make_config), True)
        assert result.status == SKIP

    @pytest.mark.parametrize(
        "probe", [True, False], ids=["probed", "no-probe-needed-for-in-process-counters"]
    )
    def test_all_connected_and_nothing_behind_is_ok(self, make_config, probe):
        result = self._check(make_config, probe=probe)
        assert result.status == OK, result.detail
        assert "3" in result.detail

    @pytest.mark.parametrize(
        "fields,named",
        [
            ({"connected": 2, "disconnected": ["abc123"]}, ("abc123",)),
            # The case the check exists for: a socket that is up and delivering
            # nothing looks healthy from every other angle.
            ({"rooms_behind": 4}, ("4",)),
            # A supervisor may report counters and no token list; reading only
            # the list said OK beside "1 of 5 watchers connected".
            ({"watchers": 5, "connected": 1}, ("1 of 5",)),
        ],
        ids=["disconnected-watcher", "rooms-behind", "counts-only-shortfall"],
    )
    def test_warns(self, make_config, fields, named):
        result = self._check(make_config, **fields)
        assert result.status == WARN, result.detail
        assert result.remedy
        for text in named:
            assert text in result.detail

    def test_a_string_disconnected_field_does_not_become_six_rooms(self, make_config):
        """`or []` on a bare string iterates it character by character."""
        result = self._check(make_config, watchers=5, connected=4, disconnected="abc123")

        assert "a, b, c" not in result.detail
        assert "4 of 5" in result.detail

    def test_a_missing_key_reads_as_zero_rather_than_raising(self, make_config):
        from istota.transport.talk import signaling as sig

        sig.set_stats_source(lambda: {})
        result = doctor.check_signaling_watchers(_signaling_config(make_config), True)

        assert result.status == OK
        assert "0 of 0" in result.detail

    def test_a_supervisor_that_raises_skips_rather_than_failing(self, make_config):
        from istota.transport.talk import signaling as sig

        def boom():
            raise RuntimeError("mid-restart")

        sig.set_stats_source(boom)
        assert doctor.check_signaling_watchers(_signaling_config(make_config), True).status == SKIP

    def test_disabled_signaling_skips(self, make_config):
        assert self._check(make_config, enabled=False).status == SKIP

    def test_the_reader_is_handed_a_copy_not_the_supervisors_own_mapping(self):
        """The supervisor is on the loop thread and the reader is not."""
        from istota.transport.talk import signaling as sig

        live = {"watchers": 1, "connected": 1}
        sig.set_stats_source(lambda: live)

        read = sig.read_stats()
        read["watchers"] = 99

        assert live["watchers"] == 1

    def test_registering_a_mapping_instead_of_a_callable_is_reported(self, caplog):
        """A non-callable used to clear the source silently, after which the
        check reported "no supervisor in this process" for the daemon's life."""
        import logging

        from istota.transport.talk import signaling as sig

        with caplog.at_level(logging.WARNING, logger=sig.logger.name):
            sig.set_stats_source({"watchers": 1})

        assert sig.read_stats() is None
        assert any("callable" in r.getMessage() for r in caplog.records)


class TestTheProbeNeverAuthenticates:
    """The spec's load-bearing constraint, asserted against the one function
    that could break it.

    Every other signaling test monkeypatches `_signaling_welcome_frame`
    wholesale, so all of them assert about the fixture. Opening a signaling
    session means POSTing `participants/active`, so a check that sent a hello
    would put a phantom participant into a live room every time an admin opened
    the Health pane. Adding a `send` to that function must turn something red.
    """

    class _FakeSocket:
        def __init__(self, frame, log):
            self._frame = frame
            self.log = log

        async def recv(self):
            self.log.append("recv")
            return self._frame

        async def send(self, _payload):
            self.log.append("send")

        async def close(self):
            self.log.append("close")

    class _FakeConnect:
        def __init__(self, socket, log):
            self._socket = socket
            self._log = log

        def __call__(self, url, **kwargs):
            self._log.append(("connect", url, sorted(kwargs)))
            return self

        async def __aenter__(self):
            return self._socket

        async def __aexit__(self, *exc):
            self._log.append("exit")
            return False

    @pytest.fixture
    def fake_websockets(self, monkeypatch):
        import types

        from istota.transport.talk import signaling as sig

        log = []
        socket = self._FakeSocket(
            json.dumps({
                "type": "welcome",
                "welcome": {"version": "2.1.1", "features": ["chat-relay"]},
            }),
            log,
        )
        module = types.SimpleNamespace(
            connect=self._FakeConnect(socket, log)
        )
        monkeypatch.setattr(sig, "require_websockets", lambda: module)
        return log

    def test_it_reads_one_frame_and_sends_none(self, fake_websockets):
        frame, error = doctor._signaling_welcome_frame(
            "wss://hpb.example.com/spreed", 5.0,
        )

        assert error == ""
        assert frame["type"] == "welcome"
        assert "send" not in fake_websockets, (
            "the reachability probe sent a frame; a hello here creates a "
            "signaling session and, with it, a Talk participant row"
        )
        assert fake_websockets.count("recv") == 1

    def test_the_control_can_fail(self, fake_websockets):
        """Drive the same fake socket through a variant that does send a hello;
        if the log stays empty the instrument cannot see sends and the test
        above proves nothing."""
        import asyncio

        from istota.transport.talk import signaling as sig

        async def _sending_read():
            websockets = sig.require_websockets()
            async with websockets.connect("wss://h/spreed") as socket:
                await socket.send(json.dumps({"type": "hello"}))
                return json.loads(await asyncio.wait_for(socket.recv(), 1))

        doctor._run_off_loop(_sending_read, 5.0)

        assert "send" in fake_websockets, (
            "the instrument does not observe sends, so the assertion above "
            "proves nothing"
        )

    def test_it_bounds_itself_well_inside_the_callers_budget(self, monkeypatch):
        """The handshake and the first frame share the budget: giving each leg
        the whole number let the pair run to twice it before the outer bound
        noticed, naming the wrong number and leaving the socket live."""
        import types

        from istota.transport.talk import signaling as sig

        seen = {}

        class _Connect:
            def __call__(self, url, **kwargs):
                seen.update(kwargs)
                raise OSError("refused")

        monkeypatch.setattr(
            sig, "require_websockets",
            lambda: types.SimpleNamespace(connect=_Connect()),
        )

        doctor._signaling_welcome_frame("wss://h/spreed", 10.0)

        assert seen["open_timeout"] <= 10.0 / 2.0


class TestConfigVisibility:
    """The gate in front of the whole registry (ISSUE-412).

    `load_config` returns a bare `Config()` when no candidate resolves, so
    every path-and-policy check then answers about defaults while reading like
    a run about the real deployment. Inside a task that is *unconditional*:
    `build_clean_env` exports `ISTOTA_CONFIG_PATH` naming a file under
    `config/`, which is bound into no sandbox by design. A boundary doing its
    job is not a fault, so a *task* gets a `SKIP`, and "is this the daemon" is
    answered by `ISTOTA_TASK_ID` rather than by `ISTOTA_SANDBOXED`, which
    `task_env` sets only under `skill_proxy_enabled and effective_sandboxing`.
    """

    def _gate(self, make_config, monkeypatch, env, **kwargs):
        """The gate's answer for a config that loaded nothing, under `env`."""
        _clear_env(monkeypatch, "ISTOTA_SANDBOXED", "ISTOTA_TASK_ID", "ISTOTA_CONFIG_PATH")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return doctor.config_visibility(make_config(config_path=None), **kwargs)

    def test_a_loaded_config_opens_the_gate(self, make_config, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SANDBOXED", "1")
        monkeypatch.setenv("ISTOTA_CONFIG_PATH", str(tmp_path / "absent.toml"))
        path = tmp_path / "config.toml"
        path.write_text("")
        assert doctor.config_visibility(make_config(config_path=path)) is None

    @pytest.mark.parametrize(
        "env",
        [
            {"ISTOTA_SANDBOXED": "1"},
            # The defect this predicate exists for: a `sandbox_enabled`
            # deployment with the proxy off — warned about since ISSUE-393, and
            # shipped — puts a task in a namespace with no marker, and keying
            # on the marker would FAIL it with a remedy it cannot follow.
            {"ISTOTA_TASK_ID": "41"},
        ],
        ids=["sandbox-marker", "task-id-without-the-sandbox-marker"],
    )
    def test_inside_a_task_it_skips_and_exits_zero(self, make_config, tmp_path, monkeypatch, env):
        """Reporting the boundary working as a fault is the ISSUE-381 shape, and
        a non-zero code every time a task runs doctor is noise."""
        r = self._gate(make_config, monkeypatch, {**env, "ISTOTA_CONFIG_PATH": str(tmp_path / "absent.toml")})
        assert r.status == SKIP
        assert exit_code([r]) == 0

    @pytest.mark.parametrize("marker", ["ISTOTA_SANDBOXED", "ISTOTA_TASK_ID"])
    def test_the_task_detail_says_the_checks_would_be_about_defaults(
        self, make_config, monkeypatch, marker
    ):
        """A SKIP's remedy is not rendered by `render_text`, so the one line an
        operator or a model sees has to carry the whole point."""
        r = self._gate(make_config, monkeypatch, {marker: "7"})
        assert "default" in r.detail.lower()
        assert exit_code([r]) == 0

    def test_the_scan_override_is_not_a_task_arm(
        self, make_config, tmp_path, monkeypatch
    ):
        """`PRECOMMIT_SCANS_REQUIRED` is an operator's override as well as what
        a cron `command` job sets, and such a job carries `ISTOTA_TASK_ID`."""
        r = self._gate(make_config, monkeypatch, {
            "PRECOMMIT_SCANS_REQUIRED": "1", "ISTOTA_CONFIG_PATH": str(tmp_path / "absent.toml"),
        })
        assert r.status == FAIL

    def test_an_exported_path_that_does_not_resolve_fails_outside_a_task(
        self, make_config, tmp_path, monkeypatch
    ):
        """The daemon named the file and the subprocess could not read it: a
        broken install, wrong permissions, or a stale exported value."""
        r = self._gate(make_config, monkeypatch, {"ISTOTA_CONFIG_PATH": str(tmp_path / "absent.toml")})
        assert r.status == FAIL
        assert "ISTOTA_CONFIG_PATH" in r.detail
        assert str(tmp_path / "absent.toml") in r.detail
        assert r.remedy

    def test_an_explicit_c_that_does_not_resolve_fails_and_names_itself(
        self, make_config, tmp_path, monkeypatch
    ):
        """`-c` is consulted instead of the environment, so the finding names
        the argument rather than a variable the operator never set."""
        asked = tmp_path / "typo.toml"
        r = self._gate(make_config, monkeypatch, {}, requested=asked)
        assert r.status == FAIL
        assert str(asked) in r.detail
        assert "-c" in r.detail

    def test_a_whitespace_path_is_not_reported_as_nothing_named(
        self, make_config, monkeypatch
    ):
        """The arm is chosen from `source`, never from the rendered `named`: a
        whitespace path collapses to empty and would give the wrong cause."""
        r = self._gate(make_config, monkeypatch, {"ISTOTA_CONFIG_PATH": "   "})
        assert r.status == FAIL
        assert "ISTOTA_CONFIG_PATH" in r.detail
        assert "standard locations" not in r.detail

    def test_nothing_named_and_nothing_found_still_fails(
        self, make_config, monkeypatch
    ):
        """That invocation used to run 31 checks against defaults and exit 1 on
        several; a run that checked nothing must not read as one that passed
        everything, the line `verdict` draws for an empty list."""
        r = self._gate(make_config, monkeypatch, {})
        assert r.status == FAIL
        assert exit_code([r]) == 1
        assert r.remedy

    @pytest.mark.parametrize("scope,exempt", [(IMAGE, True), (DEPLOYMENT, False)])
    def test_only_image_scope_is_exempt(self, make_config, monkeypatch, scope, exempt):
        """`IMAGE` is what a bare `docker run` with no volumes can answer, which
        is exactly a host with no config on any search path."""
        env = {"ISTOTA_CONFIG_PATH": "/nonexistent/config.toml"}
        if exempt:
            env["ISTOTA_SANDBOXED"] = "1"
        r = self._gate(make_config, monkeypatch, env, scope=scope)
        if exempt:
            assert r is None
        else:
            assert r is not None and r.status == FAIL

    def test_the_named_path_cannot_forge_a_line_of_output(
        self, make_config, monkeypatch
    ):
        """The value lands on a terminal line, and both sources are writable by
        anyone who can set an environment on the machine."""
        r = self._gate(make_config, monkeypatch, {
            "ISTOTA_CONFIG_PATH": "/a.toml\n  OK   security.sandbox_effective  fine",
        })
        assert r.status == FAIL
        assert "\n" not in r.detail
        assert len(r.detail.splitlines()) == 1

    def test_a_very_long_named_path_is_capped_and_says_so(
        self, make_config, monkeypatch
    ):
        """An operator told a path did not resolve must not be shown a different
        path from the one that was tried."""
        r = self._gate(make_config, monkeypatch, {"ISTOTA_CONFIG_PATH": "/" + "x" * 5000 + ".toml"})
        assert len(r.detail) < 500
        assert "…" in r.detail

    def test_the_gate_is_deliberately_outside_the_registry(self):
        """It answers whether the run is about this host at all, so it has no
        `only=` prefix to be selected by; stated so the registry invariants'
        silence about it is not mistaken for coverage."""
        assert doctor.CONFIG_GATE not in {name for name, _ in CHECKS}
        assert doctor.CONFIG_GATE not in doctor.CHECK_SCOPES

    def test_every_arm_satisfies_the_registry_invariants(
        self, make_config, monkeypatch
    ):
        """It renders through the same renderers and is read by the same
        consumers, so `scope` is set explicitly. Also the negative control: the
        task arm and the daemon arm must be reported differently."""
        arms = (
            {"ISTOTA_TASK_ID": "1", "ISTOTA_CONFIG_PATH": "/nonexistent/c.toml"},
            {"ISTOTA_CONFIG_PATH": "/nonexistent/c.toml"},
            {},
        )
        seen = []
        for env in arms:
            with pytest.MonkeyPatch.context() as mp:
                r = self._gate(make_config, mp, env)
            seen.append(r.status)
            assert r.detail.strip()
            assert r.status in (OK, WARN, FAIL, SKIP)
            assert r.scope == DEPLOYMENT
            if r.status in (WARN, FAIL):
                assert r.remedy.strip()
        assert seen == [SKIP, FAIL, FAIL]


class TestEmailAddressUniqueness:
    """`users.email_address_uniqueness` — duplicates stored before the rule.

    The web and CLI writers refuse a *new* duplicate but let a stored one be
    resubmitted, so the only place an existing one is surfaced is here.
    """

    @staticmethod
    def _run(config):
        return run_checks(config, only=("users.email_address_uniqueness",))

    def test_ok_on_a_clean_database(self, make_config, tmp_path):
        from istota import db as db_module, user_profiles

        db_path = tmp_path / "clean.db"
        db_module.init_db(db_path)
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(
            db_path, "alice", email_addresses=["alice@example.com"],
        )
        [result] = self._run(make_config(db_path=db_path))
        assert result.status == OK

    def test_warns_listing_the_address_and_its_holders(self, make_config, tmp_path):
        from istota import db as db_module, user_profiles
        from istota.webui import auth as web_auth

        db_path = tmp_path / "dup.db"
        db_module.init_db(db_path)
        for user_id in ("alice", "bob", "carol"):
            user_profiles.ensure_profile(db_path, user_id)
        user_profiles.update_profile(
            db_path, "alice", email_addresses=["shared@example.com"],
        )
        user_profiles.update_profile(
            db_path, "bob", email_addresses=["Shared@Example.com"],
        )
        web_auth.upsert_identity(db_path, "carol", "carol@example.com")
        [result] = self._run(make_config(db_path=db_path))
        assert result.status == WARN
        assert "shared@example.com" in result.detail
        assert "alice" in result.detail and "bob" in result.detail
        assert "carol" not in result.detail
        assert result.remedy

    def test_a_login_holder_is_labelled(self, make_config, tmp_path):
        from istota import db as db_module, user_profiles
        from istota.webui import auth as web_auth

        db_path = tmp_path / "login.db"
        db_module.init_db(db_path)
        for user_id in ("alice", "carol"):
            user_profiles.ensure_profile(db_path, user_id)
        user_profiles.update_profile(
            db_path, "alice", email_addresses=["x@example.com"],
        )
        web_auth.upsert_identity(db_path, "carol", "x@example.com")
        [result] = self._run(make_config(db_path=db_path))
        assert result.status == WARN
        assert "x@example.com (alice, carol (login))" in result.detail

    def test_skips_without_a_database(self, make_config, tmp_path):
        [result] = self._run(make_config(db_path=tmp_path / "absent.db"))
        assert result.status == SKIP
        assert not (tmp_path / "absent.db").exists()


class TestOperatorPersona:
    """`config.operator_persona`: the one persona, and what the sync left over.

    Every result is counts only: the detail reaches every admin, so no user id
    and no persona text may appear in it.
    """

    NAME = "config.operator_persona"
    SHIPPED = "You are {BOT_NAME}.\n\nShipped character, current version.\n"
    OLD_SHIPPED = "You are {BOT_NAME}.\n\nShipped character, an older version.\n"
    EDITED = "You are {BOT_NAME}.\n\nSECRET-EDIT-MARKER character.\n"

    @pytest.fixture(autouse=True)
    def _digests(self, monkeypatch):
        from istota.prompts import persona

        monkeypatch.setattr(
            persona,
            "SHIPPED_PERSONA_DIGESTS",
            frozenset({
                persona.persona_digest(self.SHIPPED),
                persona.persona_digest(self.OLD_SHIPPED),
            }),
        )

    def _config(self, make_config, **overrides):
        from istota.config import UserConfig

        config = make_config(
            users={uid: UserConfig() for uid in ("alice", "bob", "carol")}, **overrides
        )
        (config.skills_dir.parent / "persona.md").write_text(self.SHIPPED)
        return config

    @staticmethod
    def _user_dir(config, user_id):
        d = Path(config.workspace_path) / "Users" / user_id / config.bot_dir_name / "config"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _run(self, config):
        [result] = run_checks(config, only=(self.NAME,), probe=False)
        assert result.scope == DEPLOYMENT
        return result

    def test_registered_as_deployment(self):
        assert self.NAME in {name for name, _ in CHECKS}
        assert doctor.CHECK_SCOPES[self.NAME] == DEPLOYMENT

    def test_skips_without_a_file_root(self, make_config):
        config = self._config(make_config, workspace_path=None, workspace_mount_path=None)
        assert not config.has_workspace
        r = self._run(config)
        assert r.status == SKIP
        assert "shipped persona is in force" in r.detail

    def test_warns_when_the_root_is_not_a_directory(self, make_config, tmp_path):
        r = self._run(self._config(make_config, workspace_path=tmp_path / "offline"))
        assert r.status == WARN
        assert r.remedy
        assert not (tmp_path / "offline").exists()

    def test_ok_follows_the_shipped_version_with_a_retired_count(self, make_config):
        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text(self.SHIPPED)
        (self._user_dir(config, "alice") / "PERSONA.md.retired").write_text(self.EDITED)
        (self._user_dir(config, "bob") / "PERSONA.md.retired-20261004T000000").write_text("x")
        r = self._run(config)
        assert r.status == OK
        assert "follows the shipped persona" in r.detail
        assert "2 retired" in r.detail
        for uid in ("alice", "bob", "carol"):
            assert uid not in r.detail

    def test_edited_and_older_shipped_are_told_apart(self, make_config):
        config = self._config(make_config)
        operator = Path(config.workspace_path) / "PERSONA.md"
        operator.write_text(self.EDITED)
        r = self._run(config)
        assert r.status == OK
        assert "edited" in r.detail
        assert "SECRET-EDIT-MARKER" not in r.detail
        operator.write_text(self.OLD_SHIPPED)
        assert "older shipped version" in self._run(config).detail

    def test_an_empty_operator_file_is_the_shipped_persona(self, make_config):
        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text("  \n")
        r = self._run(config)
        assert r.status == OK
        assert "operator file empty; shipped persona in force" in r.detail

    def test_warns_on_a_shipped_file_beside_an_edit(self, make_config):
        config = self._config(make_config)
        root = Path(config.workspace_path)
        (root / "PERSONA.md").write_text(self.EDITED)
        (root / "PERSONA.md.shipped").write_text(self.SHIPPED)
        r = self._run(config)
        assert r.status == WARN
        assert "shipped persona changed since your edit" in r.detail
        assert "PERSONA.md.shipped" in r.remedy

    def test_warns_on_remaining_per_user_copies_by_count(self, make_config):
        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text(self.SHIPPED)
        (self._user_dir(config, "alice") / "PERSONA.md").write_text(self.EDITED)
        (self._user_dir(config, "carol") / "PERSONA.md").write_text(self.SHIPPED)
        r = self._run(config)
        assert r.status == WARN
        assert "2 user(s) still have" in r.detail
        assert "istota init" in r.remedy
        for uid in ("alice", "bob", "carol"):
            assert uid not in r.detail
            assert uid not in r.remedy
        assert "SECRET-EDIT-MARKER" not in r.detail

    def test_an_unconfigured_users_copy_is_not_counted(self, make_config):
        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text(self.SHIPPED)
        (self._user_dir(config, "mallory") / "PERSONA.md").write_text(self.EDITED)
        assert self._run(config).status == OK

    def test_warns_on_a_symlinked_operator_file(self, make_config, tmp_path):
        config = self._config(make_config)
        target = tmp_path / "elsewhere.md"
        target.write_text(self.EDITED)
        (Path(config.workspace_path) / "PERSONA.md").symlink_to(target)
        r = self._run(config)
        assert r.status == WARN
        assert "refused" in r.detail
        assert "last good copy" in r.detail

    def test_warns_on_an_over_cap_operator_file(self, make_config):
        from istota.prompts import persona

        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text(
            "x" * (persona.PERSONA_MAX_BYTES + 1)
        )
        r = self._run(config)
        assert r.status == WARN
        assert "refused" in r.detail
        assert f"{persona.PERSONA_MAX_BYTES + 1} bytes" in r.detail

    def test_a_fifo_does_not_block_the_check(self, make_config):
        """And a per-user FIFO is not a copy `init` can clear: it refuses one,
        so telling the operator to run it would never go quiet."""
        config = self._config(make_config)
        os.mkfifo(Path(config.workspace_path) / "PERSONA.md")
        os.mkfifo(self._user_dir(config, "alice") / "PERSONA.md")
        r = self._run(config)
        assert r.status == WARN
        assert "refused" in r.detail
        assert "still have" not in r.detail
        assert "1 user(s) have a" in r.detail
        assert "not a regular file" in r.detail
        assert "by hand" in r.remedy

    def test_non_regular_user_copies_agree_with_what_init_refuses(self, make_config, tmp_path):
        from istota.maintenance import persona_retire

        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text(self.SHIPPED)
        target = tmp_path / "planted.md"
        target.write_text(self.EDITED)
        (self._user_dir(config, "alice") / "PERSONA.md").symlink_to(target)
        (self._user_dir(config, "bob") / "PERSONA.md").mkdir()
        (self._user_dir(config, "carol") / "PERSONA.md").write_text(self.EDITED)
        census = persona_retire.census_user_personas(config)
        assert (census.remaining, census.irregular) == (1, 2)
        outcomes = {o.user_id: o.action for o in persona_retire.retire_user_personas(config, dry_run=True)}
        assert outcomes == {"alice": "refused", "bob": "refused", "carol": "retired"}
        r = self._run(config)
        assert "1 user(s) still have" in r.detail
        assert "2 user(s) have a" in r.detail

    def test_an_unreadable_shipped_file_with_nothing_else_leaves_no_persona(self, make_config):
        config = self._config(make_config)
        (config.skills_dir.parent / "persona.md").unlink()
        r = self._run(config)
        assert r.status == WARN
        assert "sync refuses" in r.detail
        assert "no persona is in force" in r.detail
        assert "config/persona.md" in r.remedy

    def test_an_unreadable_shipped_file_with_a_last_good_copy(self, make_config):
        import json

        from istota import db
        from istota.prompts import persona

        config = self._config(make_config)
        (config.skills_dir.parent / "persona.md").unlink()
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(
                conn, persona.KV_NAMESPACE, persona.KV_KEY,
                json.dumps({"last_good_text": self.EDITED}), "test",
            )
        r = self._run(config)
        assert r.status == WARN
        assert "the last good copy is in force" in r.detail
        assert "no persona" not in r.detail

    def test_an_unreadable_shipped_file_beside_an_edit(self, make_config):
        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text(self.EDITED)
        (config.skills_dir.parent / "persona.md").unlink()
        r = self._run(config)
        assert r.status == WARN
        assert "sync refuses" in r.detail
        assert "edited and kept" in r.detail

    def test_no_operator_file_names_the_fallback(self, make_config):
        r = self._run(self._config(make_config))
        assert r.status == OK
        assert "the last good copy, or else the shipped persona, is in force" in r.detail
        assert "until the next sync" in r.detail

    def test_a_stale_shipped_file_beside_a_shipped_copy_is_not_an_edit(self, make_config):
        config = self._config(make_config)
        root = Path(config.workspace_path)
        (root / "PERSONA.md").write_text(self.SHIPPED)
        (root / "PERSONA.md.shipped").write_text(self.OLD_SHIPPED)
        r = self._run(config)
        assert r.status == OK
        assert "since your edit" not in r.detail
        assert "stale and the next sync removes it" in r.detail

    def test_a_shipped_file_beside_an_empty_operator_file_is_left_over(self, make_config):
        config = self._config(make_config)
        root = Path(config.workspace_path)
        (root / "PERSONA.md").write_text("")
        (root / "PERSONA.md.shipped").write_text(self.SHIPPED)
        r = self._run(config)
        assert r.status == WARN
        assert "since your edit" not in r.detail
        assert "Delete PERSONA.md.shipped" in r.remedy

    @pytest.mark.parametrize("target", ["operator_persona_path", "census"])
    def test_a_raise_inside_is_a_warning_not_a_failure(self, make_config, monkeypatch, target):
        from istota.maintenance import persona_retire
        from istota.prompts import persona

        def _boom(*_args, **_kwargs):
            raise RuntimeError("boom")

        if target == "census":
            monkeypatch.setattr(persona_retire, "census_user_personas", _boom)
        else:
            monkeypatch.setattr(persona, "operator_persona_path", _boom)
        r = self._run(self._config(make_config))
        assert r.status == WARN
        assert r.remedy

    def test_the_census_does_not_raise_on_a_broken_loader_import(self, make_config, monkeypatch):
        import builtins

        from istota.maintenance import persona_retire

        real_import = builtins.__import__

        def _import(name, *args, **kwargs):
            if name == "istota.skills._loader":
                raise ImportError("no loader")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _import)
        census = persona_retire.census_user_personas(self._config(make_config))
        assert census == persona_retire.PersonaCensus()

    def test_a_symlinked_user_config_folder_is_counted_not_followed(self, make_config, tmp_path):
        config = self._config(make_config)
        (Path(config.workspace_path) / "PERSONA.md").write_text(self.SHIPPED)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "PERSONA.md").write_text(self.EDITED)
        bot_dir = Path(config.workspace_path) / "Users" / "bob" / config.bot_dir_name
        bot_dir.mkdir(parents=True)
        (bot_dir / "config").symlink_to(outside)
        r = self._run(config)
        assert r.status == OK
        assert "1 user config folder(s) could not be opened" in r.detail
        assert "`istota init` refuses those users" in r.detail

    def test_nothing_is_written(self, make_config):
        config = self._config(make_config)
        root = Path(config.workspace_path)
        (self._user_dir(config, "alice") / "PERSONA.md").write_text(self.EDITED)
        before = sorted(str(p) for p in root.rglob("*"))
        self._run(config)
        assert sorted(str(p) for p in root.rglob("*")) == before
        assert not (root / "PERSONA.md").exists()


class TestWallet:
    def _config(self, make_config, db_path):
        config = make_config(db_path=db_path)
        return config

    def _run(self, config, probe=False):
        return _by_name(run_checks(config, only=("security.wallet",), probe=probe))

    def test_checks_run_by_default(self, make_config, db_path):
        config = self._config(make_config, db_path)
        assert config.experimental.features == []
        results = self._run(config)
        assert set(results) == {"security.wallet.isolation", "security.wallet.cards", "security.wallet.browser"}

    @pytest.mark.parametrize("effective,opt_in,status", [
        (False, False, FAIL), (True, False, OK),
        (False, True, WARN), (None, False, WARN),
    ])
    def test_isolation_without_any_vault(self, make_config, db_path, monkeypatch,
                                         effective, opt_in, status):
        from istota.config import UserConfig

        config = self._config(make_config, db_path)
        config.users = {"alice": UserConfig(), "bob": UserConfig()}
        config.security.allow_unsandboxed_multi_user_vaults = opt_in
        monkeypatch.setattr(doctor, "_deployment_sandboxing", lambda c, p: (effective, "not probed"))
        assert self._run(config)["security.wallet.isolation"].status == status

    @pytest.mark.parametrize("damage,count", [("none", 0), ("key", 1), ("missing", 1), ("ciphertext", 1)])
    def test_cards_read_only_counts_without_values(self, make_config, db_path, monkeypatch, caplog,
                                                   damage, count):
        from istota import db
        from istota.wallet import cards
        from .support.wallet import NUMBER, card_input

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
        with db.get_db(db_path) as conn:
            cards.add_card(conn, "alice", card_input(label="Private card label"))
            if damage == "missing":
                conn.execute("DELETE FROM secrets WHERE key LIKE '%:cvc'")
            if damage == "ciphertext":
                conn.execute("UPDATE secrets SET encrypted_value=?", (b"broken",))
            before = [tuple(row) for row in conn.execute("SELECT * FROM secrets")]
        if damage == "key":
            monkeypatch.setenv("ISTOTA_SECRET_KEY", "cafebabe" * 8)
        result = self._run(self._config(make_config, db_path))["security.wallet.cards"]
        assert result.status == (WARN if count else OK)
        assert f"{count} of 1 card(s)" in result.detail
        rendered = repr(result) + caplog.text
        assert NUMBER not in rendered and "Private card label" not in rendered and "alice" not in rendered
        with db.get_db(db_path) as conn:
            assert [tuple(row) for row in conn.execute("SELECT * FROM secrets")] == before

    @pytest.mark.parametrize("health,status", [
        ({"card_fill": True}, OK), ({"card_fill": False}, WARN), ({}, WARN),
        ({"card_fill": "true"}, WARN), ([], WARN),
    ])
    def test_browser_health(self, make_config, db_path, monkeypatch, health, status):
        import httpx

        config = self._config(make_config, db_path)
        config.browser.enabled = True
        config.browser.api_url = "http://browser.example:9223/"
        calls = []

        def get(url, **kwargs):
            calls.append((url, kwargs))
            return httpx.Response(200, json=health)

        monkeypatch.setattr(httpx, "get", get)
        assert self._run(config, probe=True)["security.wallet.browser"].status == status
        assert calls == [("http://browser.example:9223/health", {"timeout": 5.0})]

    def test_probe_false_makes_no_network_or_process_call(self, make_config, db_path, monkeypatch):
        import httpx

        config = self._config(make_config, db_path)
        config.browser.enabled = True
        monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("network call"))
        spawns = _spawn_spy(monkeypatch)
        result = self._run(config)["security.wallet.browser"]
        assert result.status == SKIP and not spawns

    def test_browser_failure_does_not_echo_response_or_exception(self, make_config, db_path, monkeypatch, caplog):
        import httpx

        config = self._config(make_config, db_path)
        config.browser.enabled = True

        def get(*args, **kwargs):
            raise httpx.ConnectError("private response sentinel")

        monkeypatch.setattr(httpx, "get", get)
        result = self._run(config, probe=True)["security.wallet.browser"]
        assert result.status == WARN
        assert "private response sentinel" not in repr(result) + caplog.text

    def test_missing_database_is_not_created(self, make_config):
        config = make_config()
        config.db_path = config.db_path.with_name("missing-wallet.db")
        results = self._run(config)
        assert results["security.wallet.cards"].status == WARN
        assert results["security.wallet.browser"].status == WARN
        assert not config.db_path.exists()


    def test_a_key_only_in_the_serve_env_file_is_unchecked_not_damaged(self, make_config, db_path, monkeypatch):
        from istota import db
        from istota.wallet import cards
        from .support.wallet import card_input

        key = "deadbeef" * 8
        monkeypatch.setenv("ISTOTA_SECRET_KEY", key)
        with db.get_db(db_path) as conn:
            cards.add_card(conn, "alice", card_input())
        config = self._config(make_config, db_path)
        config.config_path = db_path.parent / "config.toml"
        config.config_path.with_name("istota.env").write_text(f"ISTOTA_SECRET_KEY={key}\n")
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        result = self._run(config)["security.wallet.cards"]
        assert result.status == WARN
        assert "not checked" in result.detail
        assert "undecryptable" not in result.detail and "re-add" not in result.remedy
        assert key not in repr(result)


class TestConfigApplier:
    """`web.config_applier` — from the request table alone, since the daemon has
    neither the applier variable nor the requests bind the web container gets."""

    @staticmethod
    def _run(make_config, db_path):
        return run_checks(make_config(db_path=db_path), only=("web.config_applier",))[0]

    @staticmethod
    def _row(db_path, status, *, created_ago=0, taken_ago=None):
        from datetime import timedelta

        from istota import db as db_module

        def stamp(seconds_ago):
            at = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
            return at.strftime("%Y-%m-%dT%H:%M:%SZ")

        with db_module.get_db(db_path) as conn:
            conn.execute(
                """INSERT INTO config_change_requests (
                       status, admin_id, base_digest, document_toml, changed_sections_json,
                       secret_names_json, diff_text, created_at, taken_at)
                   VALUES (?, 'alice', 'd', '', '[]', '[]', '', ?, ?)""",
                (status, stamp(created_ago), stamp(taken_ago) if taken_ago is not None else None),
            )

    def test_skips_when_nothing_was_ever_requested(self, make_config, db_path):
        result = self._run(make_config, db_path)
        assert result.status == SKIP
        assert "no configuration change" in result.detail

    def test_ok_with_finished_and_fresh_rows(self, make_config, db_path):
        self._row(db_path, "applied", created_ago=86400)
        self._row(db_path, "pending", created_ago=60)
        result = self._run(make_config, db_path)
        assert result.status == OK
        assert "none stuck" in result.detail

    def test_warns_on_a_request_pending_past_ten_minutes(self, make_config, db_path):
        self._row(db_path, "pending", created_ago=11 * 60)
        result = self._run(make_config, db_path)
        assert result.status == WARN
        assert "waited 11 minutes" in result.detail
        assert "istota-config-apply.path" in result.remedy

    @pytest.mark.parametrize("status", ["taken", "building"])
    def test_warns_on_a_request_taken_past_an_hour(self, make_config, db_path, status):
        self._row(db_path, status, created_ago=7300, taken_ago=3700)
        result = self._run(make_config, db_path)
        assert result.status == WARN
        assert f"been {status} for 61 minutes" in result.detail

    def test_a_request_taken_recently_is_fine(self, make_config, db_path):
        self._row(db_path, "taken", created_ago=7300, taken_ago=60)
        assert self._run(make_config, db_path).status == OK


class TestSecurityAdmins:
    """`security.admins`: an empty admin set on a multi-user config (#745)."""

    def _run(self, config):
        return _by_name(run_checks(config, only=["security.admins"]))["security.admins"]

    def test_fails_with_two_users_and_no_admins(self, make_config, make_user_config, monkeypatch):
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", "/data/config/admins")
        config = make_config(users={"alice": make_user_config(), "bob": make_user_config()})
        result = self._run(config)
        assert result.status == FAIL
        assert "2 users" in result.detail
        assert "ISTOTA_ADMINS_FILE" in result.remedy
        assert "/data/config/admins" in result.remedy

    def test_ok_with_one_user_and_no_admins(self, make_config, make_user_config):
        config = make_config(users={"alice": make_user_config()})
        assert self._run(config).status == OK

    def test_ok_with_two_users_and_a_named_admin(self, make_config, make_user_config):
        config = make_config(
            users={"alice": make_user_config(), "bob": make_user_config()},
            admin_users={"alice"},
        )
        result = self._run(config)
        assert result.status == OK
        assert "1 admin" in result.detail


class TestLinkedResourceBinds:
    def _check(self, monkeypatch, *, sandboxed=True, binary="/usr/bin/bwrap", probe=True):
        monkeypatch.setattr(doctor_executor, "effective_sandboxing", lambda config: sandboxed)
        monkeypatch.setattr(doctor_executor, "_bwrap_fd_bind_binary", lambda: binary)
        return doctor.check_linked_resource_binds(object(), probe)

    def test_ok_with_a_bwrap_that_binds_from_a_descriptor(self, monkeypatch):
        assert self._check(monkeypatch).status == OK

    def test_warns_on_a_bwrap_without_the_flag(self, monkeypatch):
        result = self._check(monkeypatch, binary=None)
        assert result.status == WARN
        assert "linked folders" in result.detail

    def test_skips_with_no_sandbox_and_when_not_probing(self, monkeypatch):
        assert self._check(monkeypatch, sandboxed=False).status == SKIP
        assert self._check(monkeypatch, probe=False).status == SKIP


class TestMemoryVectorSearch:
    """ISSUE-1096: on arm64 the pinned sqlite-vec failed to load and memory
    search ran BM25 only, with nothing anywhere saying so."""

    def _run(self, config, monkeypatch, status):
        from istota.memory import search as search_mod

        monkeypatch.setattr(search_mod, "vector_search_status", lambda: status)
        return run_checks(config, only=("memory.vector_search",))[0]

    def test_a_load_failure_warns_with_the_reason(self, make_config, monkeypatch):
        r = self._run(make_config(), monkeypatch, ("failed", "vec0.so: wrong ELF class: ELFCLASS32"))
        assert r.status == WARN
        assert "ELFCLASS32" in r.detail and "BM25 only" in r.detail
        assert r.remedy
        assert r.scope == IMAGE

    def test_loaded_is_ok_naming_the_version(self, make_config, monkeypatch):
        r = self._run(make_config(), monkeypatch, ("loaded", "v0.1.9"))
        assert r.status == OK
        assert "v0.1.9" in r.detail

    @pytest.mark.parametrize("state", ["not_installed", "no_embeddings"])
    def test_an_install_without_the_extra_skips_and_says_bm25(self, make_config, monkeypatch, state):
        r = self._run(make_config(), monkeypatch, (state, "x is not installed"))
        assert r.status == SKIP
        assert "BM25 only" in r.detail

    def test_skips_with_memory_search_off(self, make_config, monkeypatch):
        from istota.config import MemorySearchConfig

        def boom():
            raise AssertionError("must not load anything with memory search off")

        from istota.memory import search as search_mod

        monkeypatch.setattr(search_mod, "vector_search_status", boom)
        r = run_checks(
            make_config(memory_search=MemorySearchConfig(enabled=False)),
            only=("memory.vector_search",),
        )[0]
        assert r.status == SKIP

    def test_through_the_real_loader_a_broken_wheel_warns(self, make_config, monkeypatch):
        """The seam: the check asks the same loader memory search uses."""
        import sqlite3
        import types

        from istota.memory import search as search_mod

        monkeypatch.setattr(search_mod, "_vec_available", None)
        monkeypatch.setattr(search_mod, "_vec_failure", None, raising=False)
        broken = types.ModuleType("sqlite_vec")

        def load(conn):
            raise sqlite3.OperationalError("vec0.so: wrong ELF class: ELFCLASS32")

        broken.load = load
        monkeypatch.setitem(sys.modules, "sqlite_vec", broken)

        r = run_checks(make_config(), only=("memory.vector_search",))[0]
        assert r.status == WARN
        assert "ELFCLASS32" in r.detail
