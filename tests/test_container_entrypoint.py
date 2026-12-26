"""The istota container's unprivileged phase, run on the host against a stub CLI.

`docker/istota/entrypoint.sh` treats `config.toml` as an input: it refuses to
start without one and never writes it. Everything else it does is small and
checked here by running the real script with `istota` and `istota-scheduler`
replaced by stubs that record their argv, and with the real Python on PATH so
its one inline block (which reads the config and the user table) runs as it
does in the image. `ISTOTA_DATA_DIR` points it at a temporary state volume.

`istota-secrets`, which the drop runs before this script, is tested at the
bottom: it is what turns the compose secret files into the environment.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from istota import db, user_profiles
from istota.setup_wizard import TUNNEL_SECRETS, VPN_SECRETS
from tests.support import parity

REPO = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO / "docker" / "istota" / "entrypoint.sh"
SECRETS = REPO / "docker" / "istota" / "istota-secrets"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the entrypoint is bash")

LOCAL_CONFIG = """\
db_path = "{db}"
temp_dir = "{tmp}"

[talk]
enabled = false

[users.alice]
display_name = "Alice"
email_addresses = ["alice@example.test"]
"""

NEXTCLOUD_CONFIG = """\
db_path = "{db}"
temp_dir = "{tmp}"
workspace_path = "{ws}"
workspace_mount_path = "{ws}"

[nextcloud]
url = "https://cloud.example.test"
username = "istota"
app_password = "pw"

[talk]
enabled = true

[users.alice]
display_name = "Alice"
"""

STUB = """\
#!/bin/sh
echo "$0 $*" >> "{log}"
case "$*" in
  *provision-rooms*) exit {rooms_rc} ;;
esac
exit 0
"""

SCHEDULER_STUB = """\
#!/bin/sh
echo "scheduler $*" >> "{log}"
echo "secret_key=${{ISTOTA_SECRET_KEY:+set}}" >> "{log}"
echo "web_token_key=${{ISTOTA_WEB_TOKEN_KEY:+set}}" >> "{log}"
echo "admins=$ISTOTA_ADMINS_FILE" >> "{log}"
"""


class Volume:
    def __init__(self, tmp_path: Path, config: str | None, *, admins: str = "alice\n",
                 rooms_rc: int = 0):
        self.root = tmp_path / "data"
        (self.root / "config").mkdir(parents=True)
        (self.root / "db").mkdir()
        self.db = self.root / "db" / "istota.db"
        self.log = tmp_path / "calls.log"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.config = self.root / "config" / "config.toml"
        self.workspace = tmp_path / "workspace"
        self.mountinfo = tmp_path / "mountinfo"
        self.mount_table("ext4")
        if config is not None:
            self.config.write_text(
                config.format(db=self.db, tmp=tmp_path / "t", ws=self.workspace)
            )
        (self.root / "config" / "admins").write_text(admins)
        for name, body in (
            ("istota", STUB.format(log=self.log, rooms_rc=rooms_rc)),
            ("istota-scheduler", SCHEDULER_STUB.format(log=self.log)),
        ):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        # `istota init` is stubbed, so the schema the inline block reads comes
        # from here, made the way `init` makes it.
        db.init_db(self.db)

    def run(self, **env: str) -> subprocess.CompletedProcess:
        environment = {
            "PATH": f"{self.bin}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin",
            "HOME": str(self.home),
            "ISTOTA_DATA_DIR": str(self.root),
            # A host's mount table is not the container's; each test that
            # cares writes its own.
            "ISTOTA_MOUNTINFO": str(self.mountinfo),
            **env,
        }
        return subprocess.run(
            ["bash", str(ENTRYPOINT)], capture_output=True, text=True,
            env=environment, timeout=120,
        )

    def mount_table(self, workspace_fstype: str | None) -> None:
        """A mountinfo with an overlay root and, optionally, the workspace."""
        lines = ["21 1 0:20 / / ro,relatime - overlay overlay rw"]
        if workspace_fstype is not None:
            mountpoint = str(self.workspace).replace(" ", "\\040")
            lines.append(
                f"33 21 0:31 / {mountpoint} rw,nosuid,nodev - {workspace_fstype} remote: rw"
            )
        self.mountinfo.write_text("\n".join(lines) + "\n")

    def calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [line.split(" ", 1)[1] if line.startswith("/") else line
                for line in self.log.read_text().splitlines()]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestTheConfigIsAnInput:
    def test_no_config_is_a_refusal_that_writes_nothing(self, tmp_path):
        volume = Volume(tmp_path, None)

        result = volume.run()

        assert result.returncode == 78, result.stdout + result.stderr
        assert "istota setup" in result.stderr
        assert volume.calls() == []
        assert not (volume.root / ".secret_key").exists()

    def test_the_config_is_never_modified(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)
        before = _digest(volume.config)

        result = volume.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert _digest(volume.config) == before
        assert sorted(p.name for p in volume.config.parent.iterdir()) == ["admins", "config.toml"]


class TestTheBoot:
    def test_a_fresh_volume_gets_keys_init_and_the_first_admin(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)

        result = volume.run()

        assert result.returncode == 0, result.stdout + result.stderr
        key = volume.root / ".secret_key"
        assert stat.S_IMODE(key.stat().st_mode) == 0o600
        assert len(key.read_text()) == 64
        assert stat.S_IMODE((volume.root / ".web_token_key").stat().st_mode) == 0o600
        calls = volume.calls()
        assert calls[0].endswith(f"-c {volume.config} init")
        # The first admin's row exists, seeded from their [users.alice] block:
        # a row owns every field once it exists, so an unseeded one would
        # drop the address the config gives them.
        profile = user_profiles.get_profile(volume.db, "alice")
        assert profile is not None
        assert profile.display_name == "Alice"
        assert profile.email_addresses == ["alice@example.test"]
        assert not any("provision-rooms" in c for c in calls)
        assert f"scheduler --daemon -c {volume.config}" in calls
        # The scheduler gets the master key and never the web-only one.
        assert "secret_key=set" in calls
        assert "web_token_key=" in calls
        assert f"admins={volume.root}/config/admins" in calls

    def test_an_existing_user_table_is_left_alone(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)
        user_profiles.ensure_profile(volume.db, "bob", display_name="Bob")

        result = volume.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert user_profiles.get_profile(volume.db, "alice") is None

    def test_an_existing_master_key_is_kept(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)
        (volume.root / ".secret_key").write_text("k" * 64)

        assert volume.run().returncode == 0

        assert (volume.root / ".secret_key").read_text() == "k" * 64

    def test_an_empty_master_key_file_is_a_refusal_not_a_new_key(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)
        (volume.root / ".secret_key").write_text("")

        result = volume.run()

        assert result.returncode == 78
        assert (volume.root / ".secret_key").read_text() == ""
        assert volume.calls() == []

    def test_a_key_from_the_environment_is_used_and_no_file_is_made(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)

        assert volume.run(ISTOTA_SECRET_KEY="e" * 64).returncode == 0

        assert not (volume.root / ".secret_key").exists()

    def test_nobody_in_the_admins_file_warns_and_ensures_nobody(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG, admins="# nobody yet\n")

        result = volume.run()

        assert result.returncode == 0
        assert "names nobody" in result.stdout
        assert user_profiles.list_profiles(volume.db) == {}


class TestTalkRooms:
    def test_a_configured_nextcloud_provisions_the_first_admins_rooms(self, tmp_path):
        volume = Volume(tmp_path, NEXTCLOUD_CONFIG)
        volume.mount_table("fuse.rclone")

        assert volume.run().returncode == 0

        calls = volume.calls()
        assert any(c.endswith("nextcloud provision-rooms --user alice") for c in calls)
        # Told on every boot, not only after a failure: a run that exits 0 can
        # still have left an invite outstanding.
        assert f"scheduler --daemon -c {volume.config} --talk-rooms-for=alice" in calls

    def test_a_failed_provisioning_does_not_stop_the_daemon(self, tmp_path):
        volume = Volume(tmp_path, NEXTCLOUD_CONFIG, rooms_rc=1)
        volume.mount_table("fuse.rclone")

        result = volume.run()

        assert result.returncode == 0
        assert "provisioning for alice failed" in result.stdout
        assert (
            f"scheduler --daemon -c {volume.config} --talk-rooms-for=alice" in volume.calls()
        )


FULL_INTEGRATION_CONFIG = """\
db_path = "{db}"
temp_dir = "{tmp}"
workspace_path = "{ws}"
workspace_mount_path = "{ws}"

[nextcloud]
url = "https://cloud.example.test"
username = "istota"

[talk]
enabled = false
"""

# Nextcloud for Talk and the skill, with the workspace on local disk: the URL
# and no `workspace_mount_path`.
LOCAL_WORKSPACE_NEXTCLOUD_CONFIG = FULL_INTEGRATION_CONFIG.replace(
    'workspace_mount_path = "{ws}"\n', "")

BUNDLED_NEXTCLOUD_CONFIG = """\
db_path = "{db}"
temp_dir = "{tmp}"
workspace_path = "{ws}"
workspace_mount_path = "{ws}"

[nextcloud]
url = "http://nextcloud"
username = "istota"
"""

SITE_CONFIG = LOCAL_CONFIG + """
[site]
hostname = "istota.example.test"
"""


def _resolves(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
    except OSError:
        return False
    return True


class TestTheBundledNextcloudIsGone:
    """A config `docker/init.sh` wrote still names the compose Nextcloud."""

    def test_a_config_naming_it_is_refused_with_both_ways_out(self, tmp_path):
        if _resolves("nextcloud"):
            pytest.skip("a host named nextcloud resolves here")
        volume = Volume(tmp_path, BUNDLED_NEXTCLOUD_CONFIG)

        result = volume.run()

        assert result.returncode == 78, result.stdout + result.stderr
        assert "http://nextcloud" in result.stderr
        assert "compose project of its own" in result.stderr
        assert "local storage" in result.stderr
        assert "docs/how-to/install/move-the-bundled-nextcloud.md" in result.stderr
        assert volume.calls() == []
        assert not (volume.root / ".secret_key").exists()

    def test_another_nextcloud_is_not_this_refusal(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table("fuse.rclone")

        result = volume.run()

        assert result.returncode == 0, result.stdout + result.stderr


class TestTheExternalStoreMustBeMounted:
    """Full integration never writes into an unmounted workspace (row 9)."""

    def test_a_workspace_that_is_not_the_rclone_mount_is_refused(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table("ext4")

        result = volume.run()

        assert result.returncode == 78, result.stdout + result.stderr
        assert str(volume.workspace) in result.stderr
        assert "fuse.rclone" in result.stderr
        assert "mount-nextcloud" in result.stderr
        assert volume.calls() == []

    def test_a_workspace_with_no_mount_of_its_own_is_refused(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table(None)

        result = volume.run()

        assert result.returncode == 78, result.stdout + result.stderr
        assert "overlay" in result.stderr

    def test_the_rclone_mount_passes(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table("fuse.rclone")

        result = volume.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert any(c.startswith("scheduler --daemon") for c in volume.calls())

    def test_local_storage_needs_no_mount(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG.replace(
            'temp_dir = "{tmp}"', 'temp_dir = "{tmp}"\nworkspace_path = "{ws}"'))
        volume.mount_table(None)

        assert volume.run().returncode == 0

    def test_the_testbed_volume_passes_as_a_mount_point_of_any_type(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table("ext4")

        result = volume.run(ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE="1")

        assert result.returncode == 0, result.stdout + result.stderr

    def test_the_testbed_concession_still_needs_a_mount_point(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table(None)

        result = volume.run(ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE="1")

        assert result.returncode == 78, result.stdout + result.stderr


HOST_FOLDER_CONFIG = """\
db_path = "{db}"
temp_dir = "{tmp}"
workspace_path = "{ws}"
workspace_mount_path = "{ws}"

[talk]
enabled = false
"""

#: What `istota-stack` passes for STORAGE=host-folder.
HOST_FOLDER_ENV = {"ISTOTA_WORKSPACE_FSTYPE": "virtiofs", "ISTOTA_WORKSPACE_MARKER_REQUIRED": "1"}


class TestTheHostFolderIsTheWorkspace:
    """The local VM's workspace is a Mac folder shared in with virtiofs.

    The unit half of row L1; the vm tier's `tests/vm/test_host_folder.py` is
    its witness.

    A folder renamed, deleted or on an unplugged volume leaves an empty
    directory of the same type in its place (Lima recreates a missing one at
    start), so the marker at its root is what tells the two apart.
    """

    def _volume(self, tmp_path, *, marker: bool = True, fstype: str | None = "virtiofs",
                config: str = HOST_FOLDER_CONFIG) -> Volume:
        volume = Volume(tmp_path, config)
        volume.workspace.mkdir()
        if marker:
            (volume.workspace / ".istota-workspace").write_text("")
        volume.mount_table(fstype)
        return volume

    def test_the_folder_with_its_marker_passes(self, tmp_path):
        volume = self._volume(tmp_path)

        result = volume.run(**HOST_FOLDER_ENV)

        assert result.returncode == 0, result.stdout + result.stderr
        assert any(c.startswith("scheduler --daemon") for c in volume.calls())

    def test_a_folder_without_its_marker_is_refused_by_name(self, tmp_path):
        volume = self._volume(tmp_path, marker=False)

        result = volume.run(**HOST_FOLDER_ENV)

        assert result.returncode == 78, result.stdout + result.stderr
        assert str(volume.workspace) in result.stderr
        assert ".istota-workspace" in result.stderr
        assert volume.calls() == []
        assert not (volume.root / ".secret_key").exists()

    def test_a_directory_named_like_the_marker_is_not_the_marker(self, tmp_path):
        volume = self._volume(tmp_path, marker=False)
        (volume.workspace / ".istota-workspace").mkdir()

        assert volume.run(**HOST_FOLDER_ENV).returncode == 78

    def test_a_workspace_on_another_filesystem_type_is_refused(self, tmp_path):
        volume = self._volume(tmp_path, fstype="ext4")

        result = volume.run(**HOST_FOLDER_ENV)

        assert result.returncode == 78, result.stdout + result.stderr
        assert "virtiofs" in result.stderr
        assert str(volume.workspace) in result.stderr

    def test_a_workspace_with_no_mount_of_its_own_is_refused(self, tmp_path):
        volume = self._volume(tmp_path, fstype=None)

        result = volume.run(**HOST_FOLDER_ENV)

        assert result.returncode == 78, result.stdout + result.stderr
        assert "overlay" in result.stderr

    def test_a_config_that_does_not_use_the_folder_is_refused(self, tmp_path):
        """host.env says the workspace is the shared folder and the config
        writes to the state volume: the user's folder would go unused."""
        volume = self._volume(tmp_path, config=LOCAL_CONFIG)

        result = volume.run(**HOST_FOLDER_ENV)

        assert result.returncode == 78, result.stdout + result.stderr
        assert "workspace_mount_path" in result.stderr
        assert "--storage host-folder" in result.stderr

    def test_a_mount_nothing_vouches_for_is_refused_by_name(self, tmp_path):
        """The vm tier's stray workspace: config.toml still named the folder's
        mount and host.env said STORAGE=local, so istota-stack passed no type.
        /mnt/shared was then a plain directory on the VM, the daemon wrote a
        workspace into it, and the rclone mount later refused that directory."""
        volume = self._volume(tmp_path, marker=False, fstype="ext4")

        result = volume.run()

        assert result.returncode == 78, result.stdout + result.stderr
        assert str(volume.workspace) in result.stderr
        assert "ISTOTA_WORKSPACE_FSTYPE" in result.stderr
        assert volume.calls() == []
        assert not (volume.root / ".secret_key").exists()

    def test_a_marker_does_not_vouch_for_an_undeclared_mount(self, tmp_path):
        volume = self._volume(tmp_path, fstype="virtiofs")

        assert volume.run().returncode == 78

    def test_a_mount_whose_type_is_declared_needs_no_marker(self, tmp_path):
        """A developer's own mount: declaring its type is what vouches for it."""
        volume = self._volume(tmp_path, marker=False, fstype="ext4")

        assert volume.run(ISTOTA_WORKSPACE_FSTYPE="ext4").returncode == 0

    def test_the_rclone_refusal_is_unchanged_with_the_type_passed(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table("ext4")

        result = volume.run(ISTOTA_WORKSPACE_FSTYPE="fuse.rclone")

        assert result.returncode == 78, result.stdout + result.stderr
        assert "fuse.rclone" in result.stderr
        assert "mount-nextcloud" in result.stderr

    def test_the_rclone_mount_needs_no_marker(self, tmp_path):
        volume = Volume(tmp_path, FULL_INTEGRATION_CONFIG)
        volume.mount_table("fuse.rclone")

        assert volume.run(ISTOTA_WORKSPACE_FSTYPE="fuse.rclone").returncode == 0


class TestALocalWorkspaceBesideNextcloud:
    """A URL without `workspace_mount_path` is a local workspace, and only a
    workspace that is in fact the rclone mount is refused for saying so."""

    @pytest.mark.parametrize("fstype", [None, "ext4"], ids=["no-mount", "own-mount"])
    def test_a_local_workspace_with_a_url_boots(self, tmp_path, fstype):
        volume = Volume(tmp_path, LOCAL_WORKSPACE_NEXTCLOUD_CONFIG)
        volume.mount_table(fstype)

        result = volume.run()

        assert result.returncode == 0, result.stdout + result.stderr
        assert any(c.startswith("scheduler --daemon") for c in volume.calls())

    def test_the_rclone_mount_without_the_key_is_refused(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_WORKSPACE_NEXTCLOUD_CONFIG)
        volume.mount_table("fuse.rclone")

        result = volume.run()

        assert result.returncode == 78, result.stdout + result.stderr
        assert "workspace_mount_path" in result.stderr
        assert str(volume.workspace) in result.stderr
        assert volume.calls() == []

    def test_the_testbed_concession_does_not_excuse_the_missing_key(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_WORKSPACE_NEXTCLOUD_CONFIG)
        volume.mount_table("fuse.rclone")

        result = volume.run(ISTOTA_TESTBED_SHARED_VOLUME_WORKSPACE="1")

        assert result.returncode == 78, result.stdout + result.stderr

    def test_a_declared_type_asks_nothing_of_a_config_with_no_mount(self, tmp_path):
        """host.env still saying STORAGE=nextcloud beside a local workspace: the
        type istota-stack passes is a mount's, and this config names none."""
        volume = Volume(tmp_path, LOCAL_WORKSPACE_NEXTCLOUD_CONFIG)
        volume.mount_table("ext4")

        result = volume.run(ISTOTA_WORKSPACE_FSTYPE="fuse.rclone")

        assert result.returncode == 0, result.stdout + result.stderr


class TestThePublicName:
    """`DOMAIN` and `[site] hostname` drifting is a login that fails its origin check."""

    @pytest.mark.parametrize("ingress", ["direct", "proxied"])
    def test_a_mismatch_behind_tls_is_refused(self, tmp_path, ingress):
        volume = Volume(tmp_path, SITE_CONFIG)

        result = volume.run(INGRESS=ingress, DOMAIN="other.example.test")

        assert result.returncode == 78, result.stdout + result.stderr
        assert "other.example.test" in result.stderr
        assert "istota.example.test" in result.stderr
        assert volume.calls() == []

    @pytest.mark.parametrize("ingress", ["direct", "proxied"])
    def test_the_same_name_passes(self, tmp_path, ingress):
        volume = Volume(tmp_path, SITE_CONFIG)

        result = volume.run(INGRESS=ingress, DOMAIN="istota.example.test")

        assert result.returncode == 0, result.stdout + result.stderr

    def test_local_ingress_is_not_checked(self, tmp_path):
        volume = Volume(tmp_path, SITE_CONFIG)

        assert volume.run(INGRESS="local", DOMAIN="localhost").returncode == 0


PUBLIC_ADDRESS_CONFIG = LOCAL_CONFIG + """
[site]
hostname = "localhost:8181"
public_hostname = "istota.example.com"
"""


class TestAPublicAddressOnlyUnderLocalIngress:
    """nginx renders its listener for `local` alone, and refuses the name under the
    other two; this is the same answer with the reason where an operator looks."""

    @pytest.mark.parametrize("ingress", ["direct", "proxied"])
    def test_any_other_ingress_is_refused(self, tmp_path, ingress):
        volume = Volume(tmp_path, PUBLIC_ADDRESS_CONFIG)

        # The name matches, so nothing else refuses this.
        result = volume.run(INGRESS=ingress, DOMAIN="localhost")

        assert result.returncode == 78, result.stdout + result.stderr
        assert "public_hostname" in result.stderr
        assert volume.calls() == []

    @pytest.mark.parametrize("env", [{"INGRESS": "local"}, {}])
    def test_local_ingress_starts(self, tmp_path, env):
        volume = Volume(tmp_path, PUBLIC_ADDRESS_CONFIG)

        result = volume.run(**env)

        assert result.returncode == 0, result.stdout + result.stderr


LOCAL_CODE_CONFIG = LOCAL_CONFIG + """
[web]
auth = ["local_code", "email"]

[site]
hostname = "localhost:8181"
"""


@parity.witness("M1")
class TestLocalLoginCodesOnlyUnderLocalIngress:
    """M1's ingress half: a login code is a password-free login, safe only on a
    stack nginx publishes on the Mac's loopback. The web service waits on this
    daemon being healthy, so the refusal keeps both down."""

    @pytest.mark.parametrize("ingress", ["direct", "proxied"])
    def test_any_other_ingress_is_refused(self, tmp_path, ingress):
        volume = Volume(tmp_path, LOCAL_CODE_CONFIG)

        result = volume.run(INGRESS=ingress, DOMAIN="localhost:8181")

        assert result.returncode == 78, result.stdout + result.stderr
        assert "local_code" in result.stderr
        assert volume.calls() == []

    @pytest.mark.parametrize("env", [{"INGRESS": "local"}, {}])
    def test_local_ingress_starts(self, tmp_path, env):
        volume = Volume(tmp_path, LOCAL_CODE_CONFIG)

        result = volume.run(**env)

        assert result.returncode == 0, result.stdout + result.stderr


class TestClaudeCode:
    """The credentials file is the `cli-auth sync-credentials-file` verb's,
    which follows `[brain.claude_code] auth` (tests/test_cli_auth.py). The
    entrypoint only calls it, before the scheduler starts."""

    def test_the_entrypoint_calls_the_verb_before_the_scheduler(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)

        result = volume.run(CLAUDE_CODE_OAUTH_TOKEN="tok-not-printed")

        assert result.returncode == 0, result.stdout + result.stderr
        calls = volume.calls()
        sync = [i for i, c in enumerate(calls) if "cli-auth sync-credentials-file" in c]
        scheduler = [i for i, c in enumerate(calls) if c.startswith("scheduler")]
        assert sync and scheduler and sync[0] < scheduler[0]
        assert "tok-not-printed" not in result.stdout + result.stderr

    def test_it_no_longer_writes_the_file_itself(self, tmp_path):
        volume = Volume(tmp_path, LOCAL_CONFIG)

        volume.run(CLAUDE_CODE_OAUTH_TOKEN="tok-not-printed")

        # `istota` is a stub here, so a file would have come from the shell.
        assert not (volume.home / ".claude" / ".credentials.json").exists()
        assert ".credentials.json" not in ENTRYPOINT.read_text()


def test_the_entrypoint_is_under_the_spec_target():
    # The one-deployment-shape spec's target for this file: under 250 lines,
    # from 788. The bash room provisioning and the config render are gone.
    assert len(ENTRYPOINT.read_text().splitlines()) < 250


class TestIstotaSecrets:
    def _run(self, directory: Path, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SECRETS), "env"], capture_output=True, text=True, timeout=30,
            env={
                "PATH": "/usr/bin:/bin", "ISTOTA_SECRETS_DIR": str(directory),
                "ISTOTA_SECRET_KEY_FILE": str(directory / "absent-key"), **env,
            },
        )

    def test_the_master_key_comes_from_the_state_volume(self, tmp_path):
        """A CLI call through `docker compose exec` reads stored credentials
        the way the daemon does, so it needs the same key."""
        key = tmp_path / "secret_key"
        key.write_text("k" * 64)

        result = self._run(tmp_path, ISTOTA_SECRET_KEY_FILE=str(key))

        assert "ISTOTA_SECRET_KEY=" + "k" * 64 in result.stdout.splitlines()

    def test_a_key_already_in_the_environment_wins(self, tmp_path):
        key = tmp_path / "secret_key"
        key.write_text("k" * 64)

        result = self._run(tmp_path, ISTOTA_SECRET_KEY_FILE=str(key), ISTOTA_SECRET_KEY="e" * 64)

        assert "ISTOTA_SECRET_KEY=" + "e" * 64 in result.stdout.splitlines()

    def test_each_file_becomes_its_uppercase_variable(self, tmp_path):
        (tmp_path / "istota_nextcloud_app_password").write_text("pw with spaces\n")
        (tmp_path / "claude_code_oauth_token").write_text("tok")

        result = self._run(tmp_path)

        assert result.returncode == 0, result.stderr
        seen = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        assert seen["ISTOTA_NEXTCLOUD_APP_PASSWORD"] == "pw with spaces"
        assert seen["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"

    def test_the_model_listing_key_is_never_exported(self, tmp_path):
        """Read as a file by the discovery fetch alone, so no process's
        environment holds it (setup_wizard.DAEMON_ONLY_SECRETS)."""
        (tmp_path / "istota_anthropic_listing_key").write_text("LISTING-SENTINEL")
        (tmp_path / "istota_nextcloud_app_password").write_text("pw")

        result = self._run(tmp_path)

        assert result.returncode == 0, result.stderr
        assert "LISTING-SENTINEL" not in result.stdout
        assert "ISTOTA_NEXTCLOUD_APP_PASSWORD=pw" in result.stdout.splitlines()

    def test_the_vnc_password_is_never_exported(self, tmp_path):
        """`web` mounts it for the console relay, which reads the file; no
        process's environment holds it (setup_wizard.CONSOLE_SECRETS, #1268)."""
        (tmp_path / "istota_browser_vnc_password").write_text("VNC-SENTINEL")
        (tmp_path / "istota_nextcloud_app_password").write_text("pw")

        result = self._run(tmp_path)

        assert result.returncode == 0, result.stderr
        assert "VNC-SENTINEL" not in result.stdout
        assert "ISTOTA_NEXTCLOUD_APP_PASSWORD=pw" in result.stdout.splitlines()

    @pytest.mark.parametrize("name", sorted(VPN_SECRETS.keys() | TUNNEL_SECRETS))
    def test_a_vpn_key_or_tunnel_token_is_never_exported(self, tmp_path, name):
        """Only the `vpn` and `cloudflared` services mount them; one that arrived
        here by mistake still reaches no process's environment."""
        (tmp_path / name).write_text("KEY-SENTINEL")
        (tmp_path / "istota_nextcloud_app_password").write_text("pw")

        result = self._run(tmp_path)

        assert result.returncode == 0, result.stderr
        assert "KEY-SENTINEL" not in result.stdout
        assert "ISTOTA_NEXTCLOUD_APP_PASSWORD=pw" in result.stdout.splitlines()

    def test_an_empty_file_exports_nothing(self, tmp_path):
        (tmp_path / "anthropic_api_key").write_text("")

        result = self._run(tmp_path)

        assert "ANTHROPIC_API_KEY=" not in result.stdout

    def test_a_name_that_is_not_a_plain_lowercase_word_is_ignored(self, tmp_path):
        (tmp_path / "Path").write_text("/evil")
        (tmp_path / "ld-preload").write_text("/evil.so")

        result = self._run(tmp_path)

        assert result.returncode == 0
        assert "/evil" not in result.stdout

    def test_no_directory_runs_the_command_unchanged(self, tmp_path):
        assert self._run(tmp_path / "absent").returncode == 0

    @pytest.mark.requires_dac
    def test_an_unreadable_file_is_a_refusal(self, tmp_path):
        path = tmp_path / "istota_email_imap_password"
        path.write_text("x")
        path.chmod(0)

        result = self._run(tmp_path)

        assert result.returncode == 78
        assert "chown 10001:10001" in result.stderr


def test_legacy_defaults_reach_init_before_preflight_loads_database_overlays(tmp_path):
    config = LOCAL_CONFIG + '\n[[default_briefings]]\nname = "daily"\ncron = "0 7 * * *"\noutput = "email"\n'
    volume = Volume(tmp_path, config)
    with db.get_db(volume.db) as conn:
        conn.execute("DROP TABLE group_briefing_migrations")
    (volume.bin / "istota").write_text(f"#!{sys.executable}\nfrom istota.cli import main\nmain()\n")
    result = volume.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert "scheduler --daemon" in "\n".join(volume.calls())
    with db.get_db(volume.db) as conn:
        assert conn.execute("SELECT name FROM briefing_configs WHERE user_id='alice'").fetchone()[0] == "daily"
