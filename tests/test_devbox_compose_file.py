"""`istota devbox compose-file`: the stack's devbox services, from the config.

The render replaces the Ansible role's Jinja template for the one deployment
shape. What matters most is the mount table, because it is the boundary the
credential proxy now rests on: user U's credential socket volume is mounted
into U's devbox and the daemon container, and into nothing else.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from istota.config import Config, ContainerConfig, DeveloperConfig, DevboxConfig
from istota.devbox import compose_file
from istota.executor import SANDBOX_CACHE_NPM, SANDBOX_CACHE_UV

REPO = Path(__file__).resolve().parent.parent
SHIPPED_COMPOSE = REPO / "docker" / "docker-compose.yml"


def _config(users=("alice", "bob"), **devbox) -> Config:
    config = Config()
    config.developer = DeveloperConfig(
        enabled=True,
        repos_dir="/data/repos",
        devbox_proxy_socket_dir="/data/devbox/cred",
        container=ContainerConfig(exec_socket_dir="/data/devbox/exec"),
    )
    config.devbox = DevboxConfig(enabled=True, users=list(users), **devbox)
    return config


def _doc(config: Config, state_dir: str | None = None) -> dict:
    text = compose_file.render_devbox_compose(config, state_dir)
    assert text.startswith("#"), "the generated file says what wrote it"
    return yaml.safe_load(text)


def _targets(service: dict) -> dict[str, dict]:
    return {m["target"]: m for m in service["volumes"]}


class TestOneServicePerUser:
    def test_each_user_gets_a_service_named_for_them(self):
        services = _doc(_config())["services"]
        assert set(services) == {"devbox-alice", "devbox-bob", "daemon"}

    def test_the_daemon_service_is_the_shipped_files_healthchecked_one(self):
        """A name the shipped file does not define would make compose create a
        second, image-less service from the render's mounts alone."""
        shipped = yaml.safe_load(SHIPPED_COMPOSE.read_text())["services"]
        assert "healthcheck" in shipped[compose_file.DAEMON_SERVICE]
        assert compose_file.DAEMON_SERVICE in _doc(_config())["services"]

    def test_the_build_is_the_devbox_image_at_the_daemons_uid(self):
        service = _doc(_config())["services"]["devbox-alice"]
        assert service["build"]["context"] == "devbox"
        assert (SHIPPED_COMPOSE.parent / service["build"]["context"] / "Dockerfile").is_file()
        assert service["build"]["args"] == {"DEV_UID": "10001", "DEV_GID": "10001", "APT_MIRROR": None}

    def test_one_service_builds_the_image_every_devbox_runs(self):
        """ISSUE-1273: a build on every service exported one image once per user."""
        services = _doc(_config(users=("alice", "bob", "carol")))["services"]
        devboxes = {name: s for name, s in services.items() if name != "daemon"}
        builders = [name for name, s in devboxes.items() if "build" in s]
        assert builders == ["devbox-alice"], "the first user in config order builds"
        assert {s["image"] for s in devboxes.values()} == {"istota-devbox:${ISTOTA_TAG:-local}"}
        for name in ("devbox-bob", "devbox-carol"):
            assert devboxes[name]["pull_policy"] == "never", name
        assert "pull_policy" not in devboxes["devbox-alice"]

    def test_a_single_user_still_builds(self):
        service = _doc(_config(users=("bob",)))["services"]["devbox-bob"]
        assert service["build"]["context"] == "devbox"
        assert "pull_policy" not in service

    def test_compose_reads_the_shared_image_shape(self, tmp_path):
        """compose itself, not the dict: one build, one image, nothing pulled."""
        import json
        import shutil

        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "ISTOTA_TAG": "t1"}
        for name in ("HOME", "DOCKER_CONFIG"):
            if name in os.environ:
                env[name] = os.environ[name]
        if shutil.which("docker") is None or subprocess.run(
            ["docker", "compose", "version"], capture_output=True, env=env, timeout=30,
        ).returncode != 0:
            pytest.skip("the docker compose CLI is not installed")
        (tmp_path / "base.yml").write_text(yaml.safe_dump({"services": {"daemon": {
            "image": "busybox", "healthcheck": {"test": ["CMD", "true"]},
        }}, "volumes": {compose_file.STATE_VOLUME: {}}}))
        (tmp_path / "devbox.yml").write_text(
            compose_file.render_devbox_compose(_config(users=("alice", "bob"))))
        result = subprocess.run(
            ["docker", "compose", "-p", "shared-image", "-f", "base.yml", "-f", "devbox.yml",
             "config", "--format", "json"],
            cwd=tmp_path, capture_output=True, text=True, timeout=60, env=env,
        )
        assert result.returncode == 0, result.stderr
        services = json.loads(result.stdout)["services"]
        assert "build" in services["devbox-alice"] and "build" not in services["devbox-bob"]
        assert services["devbox-alice"]["image"] == services["devbox-bob"]["image"] == "istota-devbox:t1"
        assert services["devbox-bob"]["pull_policy"] == "never"

    def test_compose_reads_the_state_volume(self, tmp_path):
        import json
        import shutil

        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "ISTOTA_TAG": "t1"}
        for name in ("HOME", "DOCKER_CONFIG"):
            if name in os.environ:
                env[name] = os.environ[name]
        if shutil.which("docker") is None or subprocess.run(
            ["docker", "compose", "version"], capture_output=True, env=env, timeout=30,
        ).returncode != 0:
            pytest.skip("the docker compose CLI is not installed")
        (tmp_path / "base.yml").write_text(yaml.safe_dump({"services": {"daemon": {
            "image": "busybox", "healthcheck": {"test": ["CMD", "true"]},
        }}, "volumes": {compose_file.STATE_VOLUME: {}}}))
        (tmp_path / "devbox.yml").write_text(
            compose_file.render_devbox_compose(_config(users=("alice",)), "/srv/app/istota/data"))
        result = subprocess.run(
            ["docker", "compose", "-p", "istota", "-f", "base.yml", "-f", "devbox.yml",
             "config", "--format", "json"],
            cwd=tmp_path, capture_output=True, text=True, timeout=60, env=env,
        )
        assert result.returncode == 0, result.stderr
        doc = json.loads(result.stdout)
        repos = _targets(doc["services"]["devbox-alice"])["/data/repos/alice"]
        assert repos["volume"] == {"subpath": "repos/alice"}
        volume = doc["volumes"][repos["source"]]
        assert volume["name"] == f"istota_{repos['source']}"
        assert volume["driver_opts"]["device"] == "/srv/app/istota/data"

    def test_the_label_names_the_owner(self):
        service = _doc(_config())["services"]["devbox-bob"]
        assert service["labels"] == {"com.istota.user_id": "bob"}

    def test_the_service_keeps_its_containment(self):
        service = _doc(_config())["services"]["devbox-alice"]
        assert service["restart"] == "unless-stopped"
        assert service["init"] is True
        assert service["command"] == ["/usr/local/bin/istota-exec-run"]
        assert service["networks"] == ["devbox"]
        assert service["mem_limit"] == "4g"
        assert service["cpus"] == 2.0
        assert service["pids_limit"] == 512
        assert service["logging"]["driver"] == "json-file"
        assert service["depends_on"] == {"daemon": {"condition": "service_healthy"}}
        for key in ("cap_add", "privileged", "pid", "network_mode"):
            assert key not in service, key

    def test_no_devbox_can_get_root_or_a_capability(self):
        """Set here and not left to the machine's daemon.json (#1626). ALL covers
        NET_RAW, which Docker grants by default and which would let a packet carry
        a source address the egress rules do not match (#1349)."""
        services = _doc(_config(users=("alice", "bob", "carol")))["services"]
        devboxes = [s for name, s in services.items() if name.startswith("devbox-")]
        assert len(devboxes) == 3
        for service in devboxes:
            assert service["cap_drop"] == ["ALL"]
            assert service["security_opt"] == ["no-new-privileges:true"]

    def test_the_limits_come_from_the_config(self):
        service = _doc(_config(mem_limit="8g", cpus=4.0, pids_limit=1024))["services"]["devbox-alice"]
        assert (service["mem_limit"], service["cpus"], service["pids_limit"]) == ("8g", 4.0, 1024)

    def test_the_network_has_the_configured_subnet(self):
        doc = _doc(_config(network_subnet="172.31.0.0/24"))
        assert doc["networks"]["devbox"]["ipam"]["config"] == [{"subnet": "172.31.0.0/24"}]


class TestTheMountsAreTheBoundary:
    def test_each_devbox_mounts_only_its_own_volumes(self):
        services = _doc(_config())["services"]
        for user, other in (("alice", "bob"), ("bob", "alice")):
            sources = {m["source"] for m in services[f"devbox-{user}"]["volumes"]}
            assert sources == {
                f"devbox-home-{user}", f"devbox-exec-{user}", f"devbox-cred-{user}",
                "data",
            }
            assert not [s for s in sources if s.endswith(f"-{other}")], (
                f"devbox-{user} mounts a volume of {other}'s"
            )

    def test_the_devbox_sees_its_sockets_where_the_image_expects_them(self):
        mounts = _targets(_doc(_config())["services"]["devbox-alice"])
        assert mounts["/run/istota-cred"]["source"] == "devbox-cred-alice"
        assert mounts["/run/istota-exec"]["source"] == "devbox-exec-alice"
        assert mounts["/home/dev"]["source"] == "devbox-home-alice"
        dockerfile = (REPO / "docker" / "devbox" / "Dockerfile").read_text()
        assert "ISTOTA_CRED_SOCK=/run/istota-cred/sock" in dockerfile

    def test_the_repos_mount_is_the_users_own_subtree_at_the_same_path(self):
        repos = _targets(_doc(_config())["services"]["devbox-alice"])["/data/repos/alice"]
        assert repos["source"] == "data"
        assert repos["volume"] == {"subpath": "repos/alice"}

    def test_the_volume_is_the_one_the_shipped_file_falls_back_to(self):
        shipped = yaml.safe_load(SHIPPED_COMPOSE.read_text())
        assert compose_file.STATE_VOLUME in shipped["volumes"]
        assert shipped["services"]["daemon"]["volumes"][0] == (
            "${ISTOTA_DATA_DIR:-" + compose_file.STATE_VOLUME + "}:/data")

    def test_with_a_state_directory_the_repos_are_a_subpath_of_a_volume_over_it(self):
        """The daemon's /data is that directory on the VM, so the volume is a
        bind of it. The path below it is resolved by Docker as a subpath, which
        a link cannot take out of the directory."""
        doc = _doc(_config(), "/srv/app/istota/data")
        (state,) = [name for name in doc["volumes"] if name.startswith("devbox-state-")]
        assert doc["volumes"][state] == {
            "driver": "local",
            "driver_opts": {"type": "none", "o": "bind", "device": "/srv/app/istota/data"},
        }
        for user in ("alice", "bob"):
            repos = _targets(doc["services"][f"devbox-{user}"])[f"/data/repos/{user}"]
            assert repos == {
                "type": "volume", "source": state, "target": f"/data/repos/{user}",
                "volume": {"subpath": f"repos/{user}"},
            }

    @pytest.mark.parametrize("state_dir", [None, "/srv/app/istota/data"])
    def test_no_service_binds_a_host_path(self, state_dir):
        for name, service in _doc(_config(), state_dir)["services"].items():
            assert [m for m in service["volumes"] if m["type"] != "volume"] == [], name

    def test_the_state_volume_is_never_the_shipped_files_own(self):
        """The plain volume can hold a stack's state. Options on it would make
        compose offer to recreate it, losing what it holds."""
        doc = _doc(_config(), "/srv/app/istota/data")
        assert compose_file.STATE_VOLUME not in doc["volumes"]
        assert compose_file.STATE_VOLUME not in {
            m["source"] for s in doc["services"].values() for m in s["volumes"]}

    def test_a_volume_name_always_means_one_definition(self):
        """Docker fixes a volume's options when it makes it, so a definition
        that changes has to change the name too."""
        def state_volume(state_dir):
            (name,) = [v for v in _doc(_config(), state_dir)["volumes"] if v.startswith("devbox-state-")]
            return name

        assert state_volume("/srv/a/data") == state_volume("/srv/a/data/")
        assert state_volume("/srv/a/data") != state_volume("/srv/b/data")

    @pytest.mark.parametrize("state_dir", ["relative/data", "/srv/../etc", "/"])
    def test_a_state_directory_that_is_not_an_absolute_directory_is_refused(self, state_dir):
        with pytest.raises(compose_file.ComposeFileError, match="--state-dir"):
            compose_file.render_devbox_compose(_config(), state_dir)

    def test_the_daemon_service_mounts_every_users_sockets_under_the_config_paths(self):
        mounts = _targets(_doc(_config())["services"]["daemon"])
        assert {t: m["source"] for t, m in mounts.items()} == {
            "/data/devbox/exec/alice": "devbox-exec-alice",
            "/data/devbox/cred/alice": "devbox-cred-alice",
            "/data/devbox/exec/bob": "devbox-exec-bob",
            "/data/devbox/cred/bob": "devbox-cred-bob",
        }

    def test_the_daemon_and_the_devbox_resolve_the_same_socket(self):
        """The daemon side reaches `{exec_socket_dir}/{user}/exec.sock`, the
        devbox server listens on ISTOTA_EXEC_SOCKET; one volume joins them."""
        from istota.config import exec_socket_path

        config = _config()
        services = _doc(config)["services"]
        daemon = Path(exec_socket_path(config, "alice"))
        istota = _targets(services["daemon"])[str(daemon.parent)]
        devbox = services["devbox-alice"]
        listen = Path(devbox["environment"]["ISTOTA_EXEC_SOCKET"])
        assert _targets(devbox)[str(listen.parent)]["source"] == istota["source"]
        assert listen.name == daemon.name

    def test_nothing_mounts_the_docker_socket_or_the_host(self):
        for service in _doc(_config())["services"].values():
            for mount in service["volumes"]:
                assert mount["type"] == "volume", mount
                assert "docker.sock" not in str(mount)

    def test_without_the_proxy_there_is_no_credential_volume(self):
        config = _config()
        config.developer.devbox_proxy_enabled = False
        doc = _doc(config)
        assert not [v for v in doc["volumes"] if v.startswith("devbox-cred-")]
        assert "/run/istota-cred" not in _targets(doc["services"]["devbox-alice"])


class TestTheTransportGate:
    def test_without_the_developer_skill_there_is_no_repos_mount_or_supervisor_env(self):
        config = _config()
        config.developer.enabled = False
        service = _doc(config)["services"]["devbox-alice"]
        assert "/data/repos/alice" not in _targets(service)
        assert "environment" not in service
        volumes = _doc(config, "/srv/app/istota/data")["volumes"]
        assert not [v for v in volumes if v.startswith("devbox-state-")]

    def test_with_it_the_supervisor_is_told_where_socket_and_repos_are(self):
        env = _doc(_config())["services"]["devbox-alice"]["environment"]
        assert env["ISTOTA_EXEC_SOCKET"] == "/run/istota-exec/exec.sock"
        assert env["ISTOTA_EXEC_REPOS_ROOT"] == "/data/repos/alice"
        assert env["ISTOTA_EXEC_IDLE_TIMEOUT_SECONDS"] == "3600"
        assert (env["ISTOTA_EXEC_DISK_LIMIT"], env["ISTOTA_EXEC_DISK_MIN_FREE"]) == ("25%", "10%")

    def test_the_caches_are_the_hosts_own_subdirectories(self):
        env = _doc(_config())["services"]["devbox-alice"]["environment"]
        assert env["UV_CACHE_DIR"] == f"/data/repos/alice/.package-caches/{SANDBOX_CACHE_UV}"
        assert env["npm_config_cache"] == f"/data/repos/alice/.package-caches/{SANDBOX_CACHE_NPM}"


class TestNothingToRender:
    def test_no_users_renders_no_services(self):
        assert _doc(_config(users=()))["services"] == {}

    def test_the_devbox_off_renders_no_services(self):
        config = _config()
        config.devbox.enabled = False
        assert _doc(config)["services"] == {}


class TestRefusals:
    @pytest.mark.parametrize("user", ["", "../x", "a/b", "-x", "al ice", 7])
    def test_an_unusable_user_id(self, user):
        with pytest.raises(compose_file.ComposeFileError):
            compose_file.render_devbox_compose(_config(users=("alice", user)))

    def test_a_user_named_twice(self):
        with pytest.raises(compose_file.ComposeFileError, match="twice"):
            compose_file.render_devbox_compose(_config(users=("alice", "alice")))

    @pytest.mark.parametrize("field", ["exec", "cred", "repos"])
    def test_a_directory_outside_the_state_volume(self, field):
        config = _config()
        if field == "exec":
            config.developer.container.exec_socket_dir = "/run/istota-exec"
        elif field == "cred":
            config.developer.devbox_proxy_socket_dir = "/var/run/istota"
        else:
            config.developer.repos_dir = "/srv/repos"
        with pytest.raises(compose_file.ComposeFileError, match="not under /data"):
            compose_file.render_devbox_compose(config)


class TestTheCliVerb:
    def _run(self, tmp_path: Path, body: str, *extra: str) -> subprocess.CompletedProcess:
        config = tmp_path / "config.toml"
        config.write_text(body)
        env = dict(os.environ, ISTOTA_CONFIG_PATH=str(config))
        return subprocess.run(
            [sys.executable, "-m", "istota.cli", "-c", str(config), "devbox", "compose-file", *extra],
            capture_output=True, text=True, env=env, timeout=120,
        )

    def test_the_state_directory_reaches_the_render(self, tmp_path):
        result = self._run(tmp_path, (
            '[developer]\ndevbox_proxy_socket_dir = "/data/devbox/cred"\n'
            '[developer.container]\nexec_socket_dir = "/data/devbox/exec"\n'
            '[devbox]\nenabled = true\nusers = ["alice"]\n'
        ), "--state-dir", "relative/data")
        assert result.returncode == 1
        assert "--state-dir" in result.stderr

    def test_a_linked_repos_directory_renders_no_host_path(self, tmp_path, monkeypatch, capsys):
        """The verb creates the directory and accepts one that is there, so the
        render is what must not carry a path the link would redirect."""
        import argparse
        from pathlib import PurePosixPath

        from istota import cli

        data = tmp_path / "data"
        (data / "repos").mkdir(parents=True)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (data / "repos" / "alice").symlink_to(elsewhere)
        config = _config(users=("alice",))
        config.developer.repos_dir = f"{data}/repos"
        config.developer.devbox_proxy_socket_dir = f"{data}/devbox/cred"
        config.developer.container.exec_socket_dir = f"{data}/devbox/exec"
        monkeypatch.setattr(compose_file, "STATE_MOUNT", PurePosixPath(str(data)))
        monkeypatch.setattr(cli, "load_config", lambda *a, **k: config)
        assert cli.cmd_devbox_compose_file(argparse.Namespace(config=None, state_dir=str(data))) == 0
        doc = yaml.safe_load(capsys.readouterr().out)
        mounts = doc["services"]["devbox-alice"]["volumes"]
        assert [m["type"] for m in mounts] == ["volume"] * len(mounts)
        assert _targets(doc["services"]["devbox-alice"])[f"{data}/repos/alice"]["volume"] == {"subpath": "repos/alice"}

    def test_it_prints_the_rendered_file(self, tmp_path):
        result = self._run(tmp_path, (
            '[developer]\ndevbox_proxy_socket_dir = "/data/devbox/cred"\n'
            '[developer.container]\nexec_socket_dir = "/data/devbox/exec"\n'
            '[devbox]\nenabled = true\nusers = ["alice"]\n'
        ))
        assert result.returncode == 0, result.stderr
        doc = yaml.safe_load(result.stdout)
        assert "devbox-alice" in doc["services"]

    def test_a_refusal_exits_one_and_names_the_key(self, tmp_path):
        result = self._run(tmp_path, (
            '[developer]\ndevbox_proxy_socket_dir = "/var/run/istota"\n'
            '[developer.container]\nexec_socket_dir = "/data/devbox/exec"\n'
            '[devbox]\nenabled = true\nusers = ["alice"]\n'
        ))
        assert result.returncode == 1
        assert "devbox_proxy_socket_dir" in result.stderr
        assert result.stdout == ""


class TestTheWizardPlacesTheSocketsWhereTheRenderAcceptsThem:
    def test_a_developer_setup_renders(self):
        from istota.setup_wizard import ContainerAnswers, render_container_config

        written = tomllib.loads(render_container_config(
            ContainerAnswers(user_id="alice", developer_enabled=True, session_secret="s" * 64),
            inline_credentials=False,
        ))
        dev = written["developer"]
        config = _config()
        config.developer.devbox_proxy_socket_dir = dev["devbox_proxy_socket_dir"]
        config.developer.container.exec_socket_dir = dev["container"]["exec_socket_dir"]
        config.developer.repos_dir = dev["repos_dir"]
        assert compose_file.render_devbox_compose(config)


def test_the_cli_renders_against_a_database_init_has_not_upgraded(tmp_path, monkeypatch, capsys):
    """`istota-stack update` runs this on the new image before `istota init`;
    a pre-init database with `default_briefings` must not stop the build."""
    from istota import cli, db
    from istota.config import load_config
    from istota.lib import toml_write

    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    database = tmp_path / "framework.db"
    db.init_db(database)
    with db.get_db(database) as conn:
        conn.execute("DROP TABLE group_briefing_migrations")
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({
        "db_path": str(database),
        "default_briefings": [{"name": "daily", "cron": "0 7 * * *", "output": "email"}],
        "developer": {"enabled": True, "repos_dir": str(tmp_path / "repos")},
        "devbox": {"enabled": True, "users": ["alice"]},
    }))
    with pytest.raises(ValueError, match="requires istota init"):
        load_config(path)
    monkeypatch.setattr(compose_file, "repos_dirs_to_create", lambda config: [])
    monkeypatch.setattr(compose_file, "render_devbox_compose",
                        lambda config, state_dir: f"# users {config.devbox.users}\n")
    monkeypatch.setattr("sys.argv", ["istota", "-c", str(path), "devbox", "compose-file"])

    cli.main()

    assert capsys.readouterr().out == "# users ['alice']\n"


class TestTheDiskLimitsFromTheFile:
    def _load(self, tmp_path, body):
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text(f"[devbox]\n{body}\n")
        return load_config(path).devbox

    def test_a_size_and_off_are_kept(self, tmp_path):
        devbox = self._load(tmp_path, 'disk_limit = "20g"\ndisk_min_free = 0')
        assert (devbox.disk_limit, devbox.disk_min_free) == ("20g", "0")

    @pytest.mark.parametrize("value", ['"20"', "20", '"lots"', "true", '""', "[1]"])
    def test_what_does_not_parse_keeps_the_limit_on(self, tmp_path, value, caplog):
        assert self._load(tmp_path, f"disk_limit = {value}").disk_limit == "25%"
        assert "devbox.disk_limit" in caplog.text
