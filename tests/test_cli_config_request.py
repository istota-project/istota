"""`istota config-request take|finish|mark`: the host applier's half of the
web config editor, and the seam between the files `take` writes and the two
writers that read them (`istota apply` and `istota-stack put-files`)."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from istota import apply, db, user_profiles
from istota.apply import CheckResult
from istota.config import Config
from istota.config_editor import edits, handoff, requests
from istota.config_editor.secrets import SENTINEL
from istota.lib import toml_write
from istota.setup_wizard import SECRET_NAMES
from istota.webui import auth as web_auth

REPO = Path(__file__).resolve().parents[1]
STACK_SCRIPT = REPO / "host" / "istota-stack"

OLD_HEADER = "header-old-value-3"
NEW_MAP_KEY = "map-key-new-value-4"
NEW_IMAP = "imap-new-value-5"


class Install:
    def __init__(self, root: Path):
        self.root = root
        self.db_path = root / "db" / "istota.db"
        self.config_path = root / "config" / "config.toml"
        self.admins_path = root / "config" / "admins"
        self.out = root / "out"
        self.env = {
            **os.environ,
            "ISTOTA_SECRET_KEY": "k" * 64,
            "ISTOTA_ADMINS_FILE": str(self.admins_path),
        }
        self.env.pop("ISTOTA_CONFIG_PATH", None)
        for name in SECRET_NAMES:
            self.env.pop(name.upper(), None)

    def run(self, *argv: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "istota.cli", "-c", str(self.config_path), *argv],
            capture_output=True, text=True, env={**self.env, **(env or {})}, timeout=120,
            cwd=self.root,
        )

    def digest(self) -> str:
        return hashlib.sha256(self.config_path.read_bytes()).hexdigest()

    def submit(self, change_set: dict) -> int:
        async def run_check(document, **kwargs):
            return CheckResult()

        found = asyncio.run(edits.preview(
            self.config_path.read_text(), change_set,
            config=Config(admin_users={"alice"}, db_path=self.db_path),
            acting_admin="alice", run_check=run_check, environ={},
        ))
        assert not found.blocked, found.errors
        with db.get_db(self.db_path) as conn:
            return requests.create(conn, found, admin_id="alice", base_digest=self.digest())


@pytest.fixture
def install(tmp_path, monkeypatch) -> Install:
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "k" * 64)
    for name in SECRET_NAMES:
        monkeypatch.delenv(name.upper(), raising=False)
    found = Install(tmp_path)
    found.db_path.parent.mkdir()
    found.config_path.parent.mkdir()
    found.out.mkdir()
    db.init_db(found.db_path)
    found.config_path.write_text(
        f'db_path = "{found.db_path}"\n\n'
        '[email]\nimap_host = "imap.old.example.org"\n\n'
        f'[brain.native.extra_headers]\nX-Key = "{OLD_HEADER}"\n'
    )
    found.admins_path.write_text("alice\n")
    for user_id in ("alice", "bob"):
        user_profiles.ensure_profile(found.db_path, user_id)
        web_auth.upsert_identity(found.db_path, user_id, f"{user_id}@example.org")
    return found


CHANGE = {
    "ops": [{"op": "set", "path": ["email", "imap_host"], "value": "imap.example.org"}],
    "secrets": {
        "istota_email_imap_password": NEW_IMAP,
        "istota_caldav_password": "",
        # A redacted field with no secrets file, carried as an inline credential.
        "web.map.api_key": NEW_MAP_KEY,
    },
    "admins": ["alice", "bob"],
}


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestTake:
    def test_take_writes_the_three_files_and_prints_the_id(self, install):
        request_id = install.submit(CHANGE)
        result = install.run("config-request", "take", "--out", str(install.out))
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{request_id}\n"
        for name in ("plan.json", "files.json", "claude-code"):
            assert _mode(install.out / name) == 0o400, name

        plan = json.loads((install.out / "plan.json").read_text())
        assert plan["meta"] == {"managed": False, "source": "web", "request": request_id}
        assert plan["config"]["email"] == {"imap_host": "imap.example.org"}
        assert plan["config"]["brain"]["native"]["extra_headers"] == {"X-Key": OLD_HEADER}
        assert plan["config"]["web"]["map"]["api_key"] == NEW_MAP_KEY

        files = json.loads((install.out / "files.json").read_text())
        assert files == {
            "secrets": {"istota_email_imap_password": NEW_IMAP, "istota_caldav_password": ""},
            "admins": "alice\nbob\n",
            "managed": {"source": "web", "secrets": False, "admins": False},
        }
        assert (install.out / "claude-code").read_text() == "1\n"

        with db.get_db(install.db_path) as conn:
            row = conn.execute("SELECT * FROM config_change_requests WHERE id = ?", (request_id,)).fetchone()
        assert row["status"] == "taken" and row["secrets_sealed"] is None
        stored = " ".join(str(row[key]) for key in row.keys())
        assert NEW_IMAP not in stored and NEW_MAP_KEY not in stored and OLD_HEADER not in stored

        again = install.run("config-request", "take", "--out", str(install.out))
        assert again.returncode == 0 and again.stdout == ""

    def test_the_written_plan_is_one_istota_apply_accepts(self, install):
        install.submit(CHANGE)
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        plan = str(install.out / "plan.json")

        checked = install.run("apply", "--check", "--json", "-f", plan)
        assert checked.returncode == 0, checked.stdout + checked.stderr
        assert json.loads(checked.stdout)["error"] is None

        dry = install.run("apply", "--dry-run", "-f", plan)
        assert dry.returncode == 2, dry.stdout + dry.stderr
        assert NEW_MAP_KEY not in dry.stdout + dry.stderr

    def test_the_change_does_not_say_a_plan_wrote_the_config(self, install):
        """#1371: the header said an edit would be replaced by a plan nobody has."""
        request_id = install.submit(CHANGE)
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        applied = install.run("apply", "-f", str(install.out / "plan.json"))
        assert applied.returncode == 2, applied.stdout + applied.stderr
        assert install.config_path.read_text().startswith(apply.WEB_CONFIG_HEADER)
        (install.out / "output").write_text("")
        finished = install.run("config-request", "finish", "--id", str(request_id), "--status", "applied",
                               "--output-file", str(install.out / "output"))
        assert finished.returncode == 0, finished.stderr
        # The record the localize check reads for a file with the older header.
        document = tomllib.loads(install.config_path.read_text())
        with db.get_db(install.db_path) as conn:
            assert requests.wrote_config(conn, document)
            document["email"]["imap_host"] = "elsewhere.example.org"
            assert not requests.wrote_config(conn, document)

    def test_the_written_files_are_a_request_put_files_accepts(self, install, tmp_path):
        install.submit(CHANGE)
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        script = re.search(r"^PUT_FILES_PY='\n(.*?)\n'$", STACK_SCRIPT.read_text(), re.S | re.M).group(1)
        secrets_dir, config_dir = tmp_path / "secrets", tmp_path / "stack-config"
        secrets_dir.mkdir()
        config_dir.mkdir()
        result = subprocess.run(
            [sys.executable, "-I", "-c", script, str(secrets_dir), str(config_dir), "1"],
            input=(install.out / "files.json").read_text(), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 2, result.stdout + result.stderr
        assert "would write istota_email_imap_password" in result.stdout
        assert "would write config/admins" in result.stdout
        assert NEW_IMAP not in result.stdout + result.stderr

    def test_the_model_listing_key_ends_as_a_0400_file_put_files_writes(self, install, tmp_path):
        """#859: the web process never mounts the file, and does not need to,
        since put-files writes it on the host as the daemon's user."""
        listing = "listing-key-from-the-page-6"
        install.submit({"secrets": {"istota_anthropic_listing_key": listing}})
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        assert listing not in (install.out / "plan.json").read_text()
        files = json.loads((install.out / "files.json").read_text())
        assert files["secrets"] == {"istota_anthropic_listing_key": listing}

        script = re.search(r"^PUT_FILES_PY='\n(.*?)\n'$", STACK_SCRIPT.read_text(), re.S | re.M).group(1)
        secrets_dir, config_dir = tmp_path / "secrets", tmp_path / "stack-config"
        secrets_dir.mkdir()
        config_dir.mkdir()
        result = subprocess.run(
            [sys.executable, "-I", "-c", script, str(secrets_dir), str(config_dir), "0"],
            input=(install.out / "files.json").read_text(), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 2, result.stdout + result.stderr
        written = secrets_dir / "istota_anthropic_listing_key"
        assert written.read_text() == listing
        assert _mode(written) == 0o400
        assert written.stat().st_uid == os.geteuid()
        assert listing not in result.stdout + result.stderr

    def test_a_servarr_key_goes_to_its_secrets_file_and_not_the_plan(self, install):
        arr_key = "arr-key-for-the-file"
        install.submit({
            "ops": [{"op": "set", "path": ["servarr", "apps", "radarr", "url"], "value": "https://radarr.example.org"}],
            "secrets": {"istota_servarr_radarr_api_key": arr_key},
        })
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        plan = (install.out / "plan.json").read_text()
        assert arr_key not in plan
        assert json.loads(plan)["config"]["servarr"]["apps"]["radarr"] == {"url": "https://radarr.example.org"}
        files = json.loads((install.out / "files.json").read_text())
        assert files["secrets"] == {"istota_servarr_radarr_api_key": arr_key}

    def test_the_native_headers_go_to_their_secrets_file_and_not_the_plan(self, install):
        headers = '{"X-Tenant": "header-for-the-file-5"}'
        install.submit({"secrets": {"istota_brain_native_extra_headers": headers}})
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        plan = (install.out / "plan.json").read_text()
        assert "header-for-the-file-5" not in plan
        files = json.loads((install.out / "files.json").read_text())
        assert files["secrets"] == {"istota_brain_native_extra_headers": headers}

    def test_a_request_changing_no_file_names_nothing(self, install):
        install.submit({"ops": [{"op": "set", "path": ["email", "imap_host"], "value": "imap.example.org"}]})
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        assert json.loads((install.out / "files.json").read_text()) == {}

    def test_a_changed_file_refuses_the_request_and_prints_nothing(self, install):
        request_id = install.submit(CHANGE)
        install.config_path.write_text(install.config_path.read_text() + "\n[scheduler]\npoll_interval = 7\n")
        result = install.run("config-request", "take", "--out", str(install.out))
        assert result.returncode == 0 and result.stdout == ""
        assert not (install.out / "plan.json").exists()
        with db.get_db(install.db_path) as conn:
            assert requests.get(conn, request_id)["status"] == "refused"

    def test_a_credential_removed_since_the_request_refuses_it(self, install):
        request_id = install.submit({"ops": [{"op": "set", "path": ["email", "imap_host"], "value": "x.example.org"}]})
        # The stored document keeps X-Key as a sentinel. A host edit that removed
        # it and kept the digest is impossible, so stand in for the file the
        # request was made against by rewriting the digest too.
        install.config_path.write_text(f'db_path = "{install.db_path}"\n')
        with db.get_db(install.db_path) as conn:
            conn.execute(
                "UPDATE config_change_requests SET base_digest = ? WHERE id = ?", (install.digest(), request_id),
            )
        result = install.run("config-request", "take", "--out", str(install.out))
        assert result.returncode == 0 and result.stdout == ""
        assert "no stored value to keep at brain.native.extra_headers.X-Key" in result.stderr
        with db.get_db(install.db_path) as conn:
            assert requests.get(conn, request_id)["status"] == "refused"


    def test_a_plan_claiming_a_resource_since_refuses_the_request(self, install):
        request_id = install.submit(CHANGE)
        (install.config_path.parent / "managed.json").write_text(
            json.dumps({"secrets": {"managed": True, "source": "ansible", "at": "2026-10-12T00:00:00Z"}})
        )
        result = install.run("config-request", "take", "--out", str(install.out))
        assert result.returncode == 0 and result.stdout == ""
        assert not (install.out / "plan.json").exists()
        with db.get_db(install.db_path) as conn:
            row = requests.get(conn, request_id)
        assert row["status"] == "refused"
        assert row["output_text"] == "a plan now manages secrets; change it there"


MOVED_TOKEN = "twilio-token-to-move-8c"


class TestMove:
    def test_a_moved_table_goes_from_the_live_file_to_its_secret_file_as_json(self, install):
        request_id = install.submit({"move_to_file": ["brain.native.extra_headers"]})
        result = install.run("config-request", "take", "--out", str(install.out))
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{request_id}\n"
        plan_text = (install.out / "plan.json").read_text()
        assert OLD_HEADER not in plan_text
        assert "brain" not in json.loads(plan_text)["config"]
        files = json.loads((install.out / "files.json").read_text())
        assert set(files["secrets"]) == {"istota_brain_native_extra_headers"}
        assert json.loads(files["secrets"]["istota_brain_native_extra_headers"]) == {"X-Key": OLD_HEADER}
        assert files["managed"] == {"source": "web", "secrets": False}
        with db.get_db(install.db_path) as conn:
            row = conn.execute("SELECT * FROM config_change_requests WHERE id = ?", (request_id,)).fetchone()
        assert OLD_HEADER not in " ".join(str(row[key]) for key in row.keys())

    def test_a_moved_string_goes_to_its_secret_file_as_it_is(self, install):
        install.config_path.write_text(
            install.config_path.read_text() + f'\n[sms.twilio]\nauth_token = "{MOVED_TOKEN}"\n'
        )
        install.submit({"move_to_file": ["sms.twilio.auth_token"]})
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        assert MOVED_TOKEN not in (install.out / "plan.json").read_text()
        files = json.loads((install.out / "files.json").read_text())
        assert files["secrets"] == {"istota_sms_twilio_auth_token": MOVED_TOKEN}
        # finish keeps no line of the host's output holding the moved value.
        kept = handoff.redact_output(f"ok\nwrote {MOVED_TOKEN}\n", install.out)
        assert MOVED_TOKEN not in kept and "ok" in kept

    def test_a_flat_whatsapp_credential_moves_and_leaves_no_copy(self, install):
        install.config_path.write_text(
            install.config_path.read_text()
            + f'\n[whatsapp]\nenabled = false\naccess_token = "{MOVED_TOKEN}"\n'
        )
        taken = self._taken(install, {"move_to_file": ["whatsapp.cloud.access_token"]})
        current = tomllib.loads(install.config_path.read_text())
        plan, files, _ = handoff.build(taken, current)
        assert MOVED_TOKEN not in json.dumps(plan)
        assert plan["config"]["whatsapp"] == {"enabled": False}
        assert files["secrets"] == {"istota_whatsapp_access_token": MOVED_TOKEN}

    def test_a_secret_file_set_since_the_preview_refuses_the_move(self, install):
        install.config_path.write_text(
            install.config_path.read_text()
            + f'\n[whatsapp]\nenabled = false\naccess_token = "{MOVED_TOKEN}"\n'
        )
        taken = self._taken(install, {"move_to_file": ["whatsapp.cloud.access_token"]})
        current = tomllib.loads(install.config_path.read_text())
        rotated = "whatsapp-token-rotated-on-host-5d"
        with pytest.raises(handoff.HandoffError, match=r"whatsapp\.cloud\.access_token") as raised:
            handoff.build(taken, current, environ={"ISTOTA_WHATSAPP_ACCESS_TOKEN": rotated})
        assert "istota_whatsapp_access_token" in str(raised.value)
        assert MOVED_TOKEN not in str(raised.value)
        assert rotated not in str(raised.value)

    def test_the_take_refuses_a_move_over_a_secret_file_set_since(self, install):
        install.config_path.write_text(
            install.config_path.read_text() + f'\n[sms.twilio]\nauth_token = "{MOVED_TOKEN}"\n'
        )
        request_id = install.submit({"move_to_file": ["sms.twilio.auth_token"]})
        rotated = "twilio-token-rotated-on-host-5d"
        result = install.run(
            "config-request", "take", "--out", str(install.out),
            env={"ISTOTA_SMS_TWILIO_AUTH_TOKEN": rotated},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        assert not (install.out / "files.json").exists()
        with db.get_db(install.db_path) as conn:
            row = conn.execute("SELECT * FROM config_change_requests WHERE id = ?", (request_id,)).fetchone()
        assert row["status"] == "refused"
        stored = " ".join(str(row[key]) for key in row.keys())
        assert MOVED_TOKEN not in stored and rotated not in stored

    def test_the_build_removes_a_flat_copy_the_stored_document_still_holds(self, install):
        install.config_path.write_text(
            install.config_path.read_text()
            + f'\n[whatsapp]\nenabled = false\naccess_token = "{MOVED_TOKEN}"\n'
        )
        taken = self._taken(install, {"move_to_file": ["whatsapp.cloud.access_token"]})
        current = tomllib.loads(install.config_path.read_text())
        stored = tomllib.loads(taken.document_toml)
        stored["whatsapp"]["access_token"] = SENTINEL
        stale = dataclasses.replace(taken, document_toml=toml_write.dumps(stored))
        plan, _, _ = handoff.build(stale, current)
        assert MOVED_TOKEN not in json.dumps(plan)

    def _taken(self, install, change_set):
        install.submit(change_set)
        with db.get_db(install.db_path) as conn:
            return requests.take(conn, install.digest())

    def test_a_path_emptied_since_refuses_the_build_by_name(self, install):
        taken = self._taken(install, {"move_to_file": ["brain.native.extra_headers"]})
        for current in ({"email": {"imap_host": "imap.old.example.org"}},
                        {"brain": {"native": {"extra_headers": {}}}}):
            with pytest.raises(handoff.HandoffError, match=r"brain\.native\.extra_headers") as raised:
                handoff.build(taken, current)
            assert OLD_HEADER not in str(raised.value)

    def test_a_header_table_its_file_cannot_carry_refuses_the_build(self, install):
        taken = self._taken(install, {"move_to_file": ["brain.native.extra_headers"]})
        current = {"brain": {"native": {"extra_headers": {"X-Count": 7}}}}
        with pytest.raises(handoff.HandoffError, match=r"brain\.native\.extra_headers"):
            handoff.build(taken, current)

    def test_a_label_that_is_not_a_credential_with_a_file_refuses_the_build(self, install):
        taken = self._taken(install, {"move_to_file": ["brain.native.extra_headers"]})
        forged = dataclasses.replace(taken, moves=["email.imap_host"])
        with pytest.raises(handoff.HandoffError):
            handoff.build(forged, {"email": {"imap_host": "imap.old.example.org"}})


class TestBuild:
    def test_a_current_file_that_does_not_parse_refuses_the_build(self, install):
        install.submit({"ops": [{"op": "set", "path": ["email", "imap_host"], "value": "x.example.org"}]})
        with db.get_db(install.db_path) as conn:
            taken = requests.take(conn, install.digest())
        with pytest.raises(handoff.HandoffError, match=r"fix it on the host with `istota-stack apply`"):
            handoff.build(taken, None)


def _push_pem(path: Path) -> str:
    from istota.push import envelope

    envelope.write_signing_key(path, force=True)
    return path.read_text(encoding="ascii")


def _push_key_id(pem: str) -> str:
    from istota.push import envelope

    return envelope.key_id(envelope.parse_signing_key(pem.encode()).public_key().public_bytes_raw())


class TestThePushSigningKey:
    """#947: a restored push key travels sealed with the request and leaves
    take as `push-key.pem` and `push-key-force`, for the host applier to pipe
    into `istota push import-key`. Take checks the live key is still the one
    the preview saw, and that the key's path is the default."""

    @pytest.fixture
    def push(self, install, tmp_path):
        key = install.config_path.parent / "push" / "signing.pem"
        install.config_path.write_text(
            install.config_path.read_text()
            + f'\n[push]\ncontent = "private"\nsigning_key_path = "{key}"\n'
        )
        backed_up = _push_pem(tmp_path / "backed-up.pem")
        return key, backed_up

    def _take(self, install):
        return install.run("config-request", "take", "--out", str(install.out))

    def _status(self, install, request_id):
        with db.get_db(install.db_path) as conn:
            return requests.get(conn, request_id)

    def test_a_new_key_is_handed_over_on_its_own_with_no_force(self, install, push):
        key, pem = push
        request_id = install.submit({"push_key": {"value": pem, "replaces": None}})
        with db.get_db(install.db_path) as conn:
            row = conn.execute("SELECT * FROM config_change_requests WHERE id = ?", (request_id,)).fetchone()
        assert all(pem.splitlines()[1] not in str(row[name]) for name in row.keys())
        result = self._take(install)
        assert result.returncode == 0 and result.stdout == f"{request_id}\n", result.stderr
        assert (install.out / handoff.PUSH_KEY_FILE).read_text() == pem
        assert (install.out / handoff.PUSH_KEY_FORCE_FILE).read_text() == "0\n"
        assert _mode(install.out / handoff.PUSH_KEY_FILE) == 0o400
        assert _mode(install.out / handoff.PUSH_KEY_FORCE_FILE) == 0o400
        for name in ("plan.json", "files.json"):
            assert pem.splitlines()[1] not in (install.out / name).read_text()
        assert not key.exists()

    def test_the_key_the_preview_saw_is_replaced_with_force(self, install, push):
        key, pem = push
        live = _push_pem(key)
        install.submit({"push_key": {"value": pem, "replaces": _push_key_id(live)}})
        assert self._take(install).returncode == 0
        assert (install.out / handoff.PUSH_KEY_FILE).read_text() == pem
        assert (install.out / handoff.PUSH_KEY_FORCE_FILE).read_text() == "1\n"

    def test_a_public_half_left_without_its_key_is_replaced_with_force(self, install, push, tmp_path):
        """Without --force `import-key` refuses an existing `.pub`, and it would
        refuse only after the config was written (the review of #947)."""
        key, pem = push
        key.parent.mkdir()
        _push_pem(tmp_path / "gone.pem")
        (tmp_path / "gone.pem.pub").rename(key.parent / "signing.pem.pub")
        install.submit({"push_key": {"value": pem, "replaces": None}})
        assert self._take(install).returncode == 0
        assert (install.out / handoff.PUSH_KEY_FORCE_FILE).read_text() == "1\n"

    def test_a_key_written_since_the_preview_refuses_the_request(self, install, push):
        key, pem = push
        request_id = install.submit({"push_key": {"value": pem, "replaces": None}})
        _push_pem(key)
        result = self._take(install)
        assert result.returncode == 0 and result.stdout == ""
        row = self._status(install, request_id)
        assert row["status"] == "refused"
        assert "push signing key" in row["output_text"]
        assert not (install.out / handoff.PUSH_KEY_FILE).exists()

    def test_a_key_replaced_since_the_preview_refuses_the_request(self, install, push, tmp_path):
        key, pem = push
        seen = _push_pem(key)
        request_id = install.submit({"push_key": {"value": pem, "replaces": _push_key_id(seen)}})
        _push_pem(key)
        assert self._take(install).stdout == ""
        assert self._status(install, request_id)["status"] == "refused"

    def test_the_key_already_in_place_is_not_handed_over(self, install, push):
        key, pem = push
        request_id = install.submit({
            "ops": [{"op": "set", "path": ["email", "imap_host"], "value": "x.example.org"}],
            "push_key": {"value": pem, "replaces": None},
        })
        key.parent.mkdir(exist_ok=True)
        key.write_text(pem)
        assert self._take(install).stdout == f"{request_id}\n"
        assert not (install.out / handoff.PUSH_KEY_FILE).exists()
        assert not (install.out / handoff.PUSH_KEY_FORCE_FILE).exists()

    def test_a_path_that_is_not_the_default_refuses_the_request(self, install, push, tmp_path):
        _, pem = push
        request_id = install.submit({
            "ops": [{"op": "set", "path": ["push", "signing_key_path"], "value": str(tmp_path / "k.pem")}],
            "push_key": {"value": pem, "replaces": None},
        })
        assert self._take(install).stdout == ""
        row = self._status(install, request_id)
        assert row["status"] == "refused"
        assert "istota-stack push-key import" in row["output_text"]

    def test_finish_removes_every_line_of_the_key(self, install, push):
        _, pem = push
        request_id = install.submit({"push_key": {"value": pem, "replaces": None}})
        assert self._take(install).returncode == 0
        output = install.out / "output"
        output.write_text("$ istota push import-key\n" + pem + "Key ID: abc\n")
        result = install.run("config-request", "finish", "--id", str(request_id), "--status", "applied",
                             "--output-file", str(output))
        assert result.returncode == 0, result.stderr
        text = self._status(install, request_id)["output_text"]
        for line in pem.strip().splitlines()[1:-1]:
            assert line not in text
        assert "Key ID: abc" in text


class TestFinishAndMark:
    def test_finish_stores_the_output_without_a_credential_line(self, install):
        request_id = install.submit(CHANGE)
        assert install.run("config-request", "take", "--out", str(install.out)).returncode == 0
        assert install.run("config-request", "mark", "--id", str(request_id), "--status", "building").returncode == 0
        output = install.out / "output"
        output.write_text(f"apply: wrote config.toml\nleaked {NEW_IMAP}\nleaked {OLD_HEADER}\ndone\n")
        result = install.run(
            "config-request", "finish", "--id", str(request_id), "--status", "applied",
            "--output-file", str(output),
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        with db.get_db(install.db_path) as conn:
            row = requests.get(conn, request_id)
            notified = conn.execute(
                "SELECT user_id FROM notifications WHERE source = 'admin_config_change'"
            ).fetchall()
        assert row["status"] == "applied"
        assert row["output_text"] == "\n".join([
            "apply: wrote config.toml", handoff.REMOVED_LINE, handoff.REMOVED_LINE, "done",
        ])
        assert [item["user_id"] for item in notified] == ["bob"]

    def test_finish_on_a_request_not_taken_fails(self, install):
        request_id = install.submit(CHANGE)
        result = install.run(
            "config-request", "finish", "--id", str(request_id), "--status", "applied",
            "--output-file", str(install.out / "output"),
        )
        assert result.returncode == 1


class TestClaudeCodeRule:
    """`handoff.needs_claude_code` restates `istota-stack`'s rule, which reads the
    file on the host; both are run on the same documents."""

    DOCUMENTS = [
        {},
        {"brain": {"kind": "native"}},
        {"brain": {"kind": "native", "fallback": "claude_code"}},
        {"brain": {"kind": "native", "source_type_overrides": {"cron": "claude_code"}}},
        {"brain": {"kind": "native", "room_selectable": ["claude_code"]}},
        {"brain": {"kind": "native", "room_selectable": ["native"]}},
        {"brain": {"kind": "tmux_claude"}},
        {"brain": {"kind": "native", "source_type_overrides": {"cron": "tmux_claude"}}},
    ]

    def test_the_two_copies_agree(self, tmp_path):
        from istota.lib import toml_write

        body = re.search(
            r"^needs_claude_code\(\) \{.*?<<'PY'\n(.*?)\nPY\n", STACK_SCRIPT.read_text(), re.S | re.M,
        ).group(1)
        for index, document in enumerate(self.DOCUMENTS):
            path = tmp_path / f"config-{index}.toml"
            path.write_text(toml_write.dumps(document))
            shell = subprocess.run(
                [sys.executable, "-I", "-c", body, str(path)], capture_output=True, text=True, timeout=30,
            )
            assert shell.returncode == 0, shell.stderr
            assert shell.stdout.strip() == ("1" if handoff.needs_claude_code(document) else "0"), document

    def test_the_retired_tmux_kind_still_needs_claude_code(self):
        """A config naming `tmux_claude` loads as `claude_code`, so the image it
        runs in has to carry the CLI."""
        assert handoff.needs_claude_code({"brain": {"kind": "tmux_claude"}})
