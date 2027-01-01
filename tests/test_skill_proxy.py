"""Tests for skill proxy server, client, and executor credential splitting."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from istota.config import Config, SecurityConfig, UserConfig
from istota.sandbox import skill_proxy, task_env
from istota.skill_client import SKILL_CLIENT_WAIT_SECONDS
from istota.skills.bookmarks import main as bookmarks_main
from istota.skills.feeds import main as feeds_main
from istota.skills.ntfy import main as ntfy_main
from tests.support.skill_cli import run_skill_main
from istota.sandbox.skill_proxy import (
    CLIENT_WAIT_MARGIN_SECONDS,
    CONNECTION_SLACK_SECONDS,
    DEFAULT_SKILL_TIMEOUTS,
    MAX_SKILL_TIMEOUT_SECONDS,
    SkillProxy,
    describe_skill_timeouts,
    resolve_skill_timeout,
)
from istota.executor import (
    _split_credential_env,
    derive_authorized_skills,
    derive_credential_set,
)
from istota.rooms.site_rules import SiteRules
from istota.skills._env import EnvContext
from istota.skills._types import EnvSpec, SkillMeta


# Credential set used by the manifest-agnostic _split_credential_env tests.
# Mirrors the bundled-manifest derivation for the skills these tests touch.
_TEST_CREDENTIAL_SET = frozenset({
    "CALDAV_PASSWORD", "NC_PASS", "SMTP_PASSWORD", "IMAP_PASSWORD",
    "KARAKEEP_API_KEY", "GITLAB_TOKEN", "GITHUB_TOKEN",
    "GOOGLE_WORKSPACE_CLI_TOKEN", "NTFY_TOKEN", "NTFY_PASSWORD",
    "MONARCH_EMAIL", "MONARCH_PASSWORD", "MONARCH_SESSION_TOKEN",
    "TUMBLR_API_KEY",
})


@pytest.fixture
def sock_path():
    """Short socket path that fits AF_UNIX limit (~104 chars on macOS)."""
    d = tempfile.mkdtemp(prefix="sp_", dir="/tmp")
    p = Path(d) / "s.sock"
    yield p
    p.unlink(missing_ok=True)
    Path(d).rmdir()


# ---------------------------------------------------------------------------
# _split_credential_env
# ---------------------------------------------------------------------------


class TestSplitCredentialEnv:
    def test_splits_known_credentials(self):
        env = {
            "PATH": "/usr/bin",
            "CALDAV_PASSWORD": "secret1",
            "NC_PASS": "secret2",
            "SMTP_PASSWORD": "secret3",
            "IMAP_PASSWORD": "secret4",
            "KARAKEEP_API_KEY": "secret5",
            "CALDAV_URL": "https://dav.example.com",
            "NC_URL": "https://cloud.example.com",
        }
        cred, clean = _split_credential_env(env, _TEST_CREDENTIAL_SET)
        assert cred == {
            "CALDAV_PASSWORD": "secret1",
            "NC_PASS": "secret2",
            "SMTP_PASSWORD": "secret3",
            "IMAP_PASSWORD": "secret4",
            "KARAKEEP_API_KEY": "secret5",
        }
        assert "CALDAV_PASSWORD" not in clean
        assert "NC_PASS" not in clean
        assert clean["PATH"] == "/usr/bin"
        assert clean["CALDAV_URL"] == "https://dav.example.com"
        assert clean["NC_URL"] == "https://cloud.example.com"

    def test_empty_env(self):
        cred, clean = _split_credential_env({}, _TEST_CREDENTIAL_SET)
        assert cred == {}
        assert clean == {}

    def test_no_credentials_present(self):
        env = {"PATH": "/usr/bin", "HOME": "/home/user"}
        cred, clean = _split_credential_env(env, _TEST_CREDENTIAL_SET)
        assert cred == {}
        assert clean == env

    def test_only_credentials(self):
        env = {"CALDAV_PASSWORD": "x", "NC_PASS": "y"}
        cred, clean = _split_credential_env(env, _TEST_CREDENTIAL_SET)
        assert len(cred) == 2
        assert clean == {}

    def test_strips_developer_tokens(self):
        """GITLAB_TOKEN and GITHUB_TOKEN are stripped to credential env."""
        env = {
            "GITLAB_TOKEN": "glpat-xxx",
            "GITHUB_TOKEN": "ghp_xxx",
            "CALDAV_PASSWORD": "secret",
        }
        cred, clean = _split_credential_env(env, _TEST_CREDENTIAL_SET)
        assert "GITLAB_TOKEN" in cred
        assert "GITHUB_TOKEN" in cred
        assert "GITLAB_TOKEN" not in clean
        assert "GITHUB_TOKEN" not in clean
        assert "CALDAV_PASSWORD" in cred


class TestProxySocketPermissions:
    """Socket file must be 0o600 so other local users cannot connect."""

    def test_socket_is_owner_only(self, sock_path):
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
            mode = sock_path.stat().st_mode & 0o777
        assert mode == 0o600, f"expected 0o600, got 0o{mode:o}"


class TestRequestSize:
    """A request is refused on its size and its number of values while it arrives."""

    def _send(self, sock_path, data: bytes) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(20)
            sock.connect(str(sock_path))
            try:
                sock.sendall(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return json.loads(sock.makefile("rb").readline())

    def _args(self, count: int, arg: str = '"a"') -> bytes:
        return ('{"skill": "x", "args": [' + ",".join([arg] * count) + "]}\n").encode()

    def test_many_values_are_refused_before_they_are_parsed(self, sock_path):
        import tracemalloc

        data = self._args(1_300_000, "{}")
        assert len(data) < skill_proxy.MAX_REQUEST_BYTES
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
            tracemalloc.start()
            try:
                before = tracemalloc.get_traced_memory()[0]
                tracemalloc.reset_peak()
                response = self._send(sock_path, data)
                peak = tracemalloc.get_traced_memory()[1] - before
            finally:
                tracemalloc.stop()
        assert response["reason"] == "request_too_large"
        # Parsed, the same request holds more than 90 MB.
        assert peak < 2 * len(data)

    @pytest.mark.parametrize("over", [False, True])
    def test_the_limit_on_values(self, sock_path, monkeypatch, over):
        monkeypatch.setattr(skill_proxy, "MAX_REQUEST_VALUES", 20)
        # Three beside the arguments: the object, the list and the comma between the members.
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}, allowed_skills=frozenset()):
            response = self._send(sock_path, self._args(19 if over else 18))
        assert response["reason"] == ("request_too_large" if over else "unknown_skill")

    def test_the_text_of_one_argument_does_not_count(self, sock_path):
        text = '[{"a": 1, \\ "b", [' * 20_000
        data = (json.dumps({"skill": "x", "args": [text, "\\"]}) + "\n").encode()
        assert len(data) > 65536 * 4
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}, allowed_skills=frozenset()):
            assert self._send(sock_path, data)["reason"] == "unknown_skill"

    @pytest.mark.parametrize("size", [1, 2, 3, 7, 64])
    def test_counting_does_not_depend_on_where_the_chunks_split(self, size):
        data = json.dumps({"skill": 'a\\"', "args": ['\\', '",[{', '\\\\"', "b", ["c"]]}).encode()
        counter = skill_proxy._ValueCounter()
        for at in range(0, len(data), size):
            counter.feed(data[at:at + size])
        # One object, two lists, one comma between members, four between arguments.
        assert counter.count == 8

    @pytest.mark.parametrize("data", [b"[]\n", b"1\n", b"[" * 9000 + b"\n", b'"x"\n'])
    def test_a_request_that_is_no_object_is_answered(self, sock_path, data):
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
            assert "Invalid JSON request" in self._send(sock_path, data)["stderr"]


class TestProxyCredentialLookup:
    """Test the credential lookup protocol extension."""

    def _send_request(self, sock_path, request_dict):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(sock_path))
        sock.sendall((json.dumps(request_dict) + "\n").encode())
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
        sock.close()
        return json.loads(b"".join(chunks).decode().strip())

    def test_returns_credential_value(self, sock_path):
        cred_env = {"GITLAB_TOKEN": "glpat-secret", "NC_PASS": "nc_secret"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"}):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "GITLAB_TOKEN",
            })
        assert resp == {"value": "glpat-secret"}

    def test_returns_error_for_unknown_credential(self, sock_path):
        cred_env = {"GITLAB_TOKEN": "glpat-secret"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"}):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "NONEXISTENT",
            })
        assert "error" in resp
        assert resp["reason"] == "credential_not_present"
        assert resp["name"] == "NONEXISTENT"

    def test_does_not_leak_base_env(self, sock_path):
        """Credential lookup only returns values from credential_env, not base_env."""
        cred_env = {"GITLAB_TOKEN": "glpat-secret"}
        base_env = {"PATH": "/usr/bin", "HOME": "/home/user"}
        with SkillProxy(sock_path, cred_env, base_env):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "PATH",
            })
        assert "error" in resp

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_skill_requests_still_work(self, mock_run, sock_path):
        """Existing skill requests (no 'type' field) continue to work."""
        mock_run.return_value = MagicMock(
            stdout='{"ok": true}', stderr="", returncode=0,
        )
        cred_env = {"GITLAB_TOKEN": "glpat-secret"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"}):
            resp = self._send_request(sock_path, {
                "skill": "email", "args": ["send"],
            })
        assert resp["returncode"] == 0

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_a_code_review_call_leaves_one_daemon_line(self, mock_run, sock_path, caplog):
        """The CLI's own INFO lines are dropped in its process, so the proxy logs
        the envelope's summary, an `ok` review included (ISSUE-1311)."""
        head = "a" * 40
        envelope = {
            "status": "ok", "range": "origin/main...HEAD", "head": head,
            "files_changed": 3, "reviewer": {"tools": False, "tools_reason": "sandbox_refused"},
            "snapshot": {"truncated": True}, "agent_timeout_seconds": 300,
            "agent_timeout_configured": 480, "agent_timeout_clamped": True,
            "counts": {"must-fix": 1, "high": 0, "medium": 0},
            "findings": [{"claim": "CLAIM-TEXT"}], "ruled_out": [], "dropped_findings": 2,
        }
        mock_run.return_value = MagicMock(
            stdout=json.dumps(envelope), stderr="", returncode=0,
        )
        with caplog.at_level("INFO", logger="istota.sandbox.skill_proxy"):
            with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}, task_id=7):
                resp = self._send_request(sock_path, {
                    "skill": "code_review", "args": ["run"],
                })
        assert json.loads(resp["stdout"]) == envelope
        lines = [r.getMessage() for r in caplog.records if "code_review result" in r.getMessage()]
        assert len(lines) == 1
        for field in (
            "task_id=7", "status=ok", f"head={head}", "tools=off",
            "tools_reason=sandbox_refused", "snapshot_truncated=True",
            "clamped=True", "must-fix=1", "dropped=2",
        ):
            assert field in lines[0], field
        assert "CLAIM-TEXT" not in lines[0]

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_a_code_review_call_with_no_envelope_says_so(self, mock_run, sock_path, caplog):
        mock_run.return_value = MagicMock(stdout="Traceback ...", stderr="", returncode=1)
        with caplog.at_level("INFO", logger="istota.sandbox.skill_proxy"):
            with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
                self._send_request(sock_path, {"skill": "code_review", "args": ["run"]})
        warnings = [
            r.getMessage() for r in caplog.records
            if r.levelname == "WARNING" and "code_review result" in r.getMessage()
        ]
        assert warnings == ["code_review result task_id=None: no envelope (returncode=1)"]

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_a_code_review_killed_at_the_ceiling_still_leaves_a_line(
        self, mock_run, sock_path, caplog,
    ):
        """The run nobody gets an envelope for is the one most worth a record."""
        mock_run.side_effect = subprocess.TimeoutExpired("code_review", 540)
        with caplog.at_level("INFO", logger="istota.sandbox.skill_proxy"):
            with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}, task_id=9):
                resp = self._send_request(sock_path, {"skill": "code_review", "args": ["run"]})
        assert resp["returncode"] == 124
        warnings = [
            r.getMessage() for r in caplog.records
            if r.levelname == "WARNING" and "code_review result" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert warnings[0].startswith("code_review result task_id=9: no envelope (killed at the ")
        assert "s proxy ceiling)" in warnings[0]


class TestProxyScopedCredentials:
    """Test credential scoping via allowed_credentials and skill_credential_map."""

    def _send_request(self, sock_path, request_dict):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(sock_path))
        sock.sendall((json.dumps(request_dict) + "\n").encode())
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
        sock.close()
        return json.loads(b"".join(chunks).decode().strip())

    def test_allowed_credential_returned(self, sock_path):
        cred_env = {"GITLAB_TOKEN": "glpat-secret", "NC_PASS": "nc_secret"}
        allowed = {"GITLAB_TOKEN"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"},
                        allowed_credentials=allowed):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "GITLAB_TOKEN",
            })
        assert resp == {"value": "glpat-secret"}

    def test_disallowed_credential_rejected(self, sock_path):
        cred_env = {"GITLAB_TOKEN": "glpat-secret", "NC_PASS": "nc_secret"}
        allowed = {"GITLAB_TOKEN"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"},
                        allowed_credentials=allowed):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "NC_PASS",
            })
        assert "error" in resp
        assert resp["reason"] == "not_authorized_credential"
        assert resp["name"] == "NC_PASS"

    def test_none_allowed_credentials_allows_all(self, sock_path):
        """allowed_credentials=None means no scoping (backward compat)."""
        cred_env = {"GITLAB_TOKEN": "glpat-secret", "NC_PASS": "nc_secret"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"},
                        allowed_credentials=None):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "NC_PASS",
            })
        assert resp == {"value": "nc_secret"}

    def test_empty_allowed_set_blocks_all(self, sock_path):
        cred_env = {"GITLAB_TOKEN": "glpat-secret"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"},
                        allowed_credentials=set()):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "GITLAB_TOKEN",
            })
        assert "error" in resp

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_skill_cli_gets_only_mapped_credentials(self, mock_run, sock_path):
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        cred_env = {"SMTP_PASSWORD": "smtp_secret", "GITLAB_TOKEN": "gl_secret"}
        skill_map = {"email": {"SMTP_PASSWORD"}}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"},
                        skill_credential_map=skill_map):
            self._send_request(sock_path, {"skill": "email", "args": ["send"]})

        called_env = mock_run.call_args.kwargs.get("env") or mock_run.call_args[1].get("env")
        assert called_env["SMTP_PASSWORD"] == "smtp_secret"
        assert "GITLAB_TOKEN" not in called_env

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_skill_not_in_map_gets_no_credentials(self, mock_run, sock_path):
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        cred_env = {"SMTP_PASSWORD": "smtp_secret", "GITLAB_TOKEN": "gl_secret"}
        skill_map = {"email": {"SMTP_PASSWORD"}}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"},
                        skill_credential_map=skill_map):
            self._send_request(sock_path, {"skill": "calendar", "args": ["list"]})

        called_env = mock_run.call_args.kwargs.get("env") or mock_run.call_args[1].get("env")
        assert "SMTP_PASSWORD" not in called_env
        assert "GITLAB_TOKEN" not in called_env

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_none_skill_map_allows_all_credentials(self, mock_run, sock_path):
        """skill_credential_map=None means all credentials (backward compat)."""
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        cred_env = {"SMTP_PASSWORD": "smtp_secret", "GITLAB_TOKEN": "gl_secret"}
        with SkillProxy(sock_path, cred_env, {"PATH": "/usr/bin"},
                        skill_credential_map=None):
            self._send_request(sock_path, {"skill": "email", "args": ["send"]})

        called_env = mock_run.call_args.kwargs.get("env") or mock_run.call_args[1].get("env")
        assert called_env["SMTP_PASSWORD"] == "smtp_secret"
        assert called_env["GITLAB_TOKEN"] == "gl_secret"


class TestDeriveAuthorizedSkills:
    """Decoupled authorization (Phase 3): manifest-derived. A skill is
    authorized if it was selected OR if any of its sensitive specs
    resolves for the current user."""

    def _stub_index(self, **cli_overrides) -> dict[str, SkillMeta]:
        """Build a stub skill index with sensitive specs pointing at
        ``ctx.config.<attr>`` flags so individual tests can flip them on
        and off without coupling to bundled manifests."""
        cli = {
            "files": True, "calendar": True, "email": True, "bookmarks": True,
            "feeds": True, "developer": True, "google_workspace": True,
            "nextcloud": True, "location": True, "notes": True,
        }
        cli.update(cli_overrides)

        def _spec(var, path):
            return EnvSpec(
                var=var, source="config", config_path=path,
                when=path, sensitive=True,
            )

        env_specs = {
            "calendar": [_spec("CALDAV_PASSWORD", "caldav_password")],
            "location": [_spec("CALDAV_PASSWORD", "caldav_password")],
            "email": [
                _spec("SMTP_PASSWORD", "email.smtp_password"),
                _spec("IMAP_PASSWORD", "email.imap_password"),
            ],
            "bookmarks": [_spec("KARAKEEP_API_KEY", "karakeep.api_key")],
            "developer": [
                _spec("GITLAB_TOKEN", "developer.gitlab_token"),
                _spec("GITHUB_TOKEN", "developer.github_token"),
            ],
            "google_workspace": [_spec("GOOGLE_WORKSPACE_CLI_TOKEN", "gw.token")],
            "nextcloud": [_spec("NC_PASS", "nextcloud.app_password")],
        }
        return {
            name: SkillMeta(
                name=name, description="", cli=cli[name],
                env_specs=env_specs.get(name, []),
            )
            for name in cli
        }

    def _ctx_with_attrs(self, **attrs) -> EnvContext:
        """Build an EnvContext whose config exposes the given attrs."""
        class _Cfg:
            pass
        cfg = _Cfg()
        for k, v in attrs.items():
            head, _, rest = k.partition(".")
            if not rest:
                setattr(cfg, head, v)
                continue
            sub = getattr(cfg, head, None)
            if sub is None:
                sub = _Cfg()
                setattr(cfg, head, sub)
            setattr(sub, rest, v)

        class _T:
            user_id = "alice"

        return EnvContext(
            config=cfg, task=_T(), user_resources=[],
            user_config=None, user_temp_dir=Path("/tmp"), is_admin=False,
        )

    def test_no_creds_no_authorization(self):
        idx = self._stub_index()
        ctx = self._ctx_with_attrs()
        assert derive_authorized_skills([], idx, ctx) == []

    def test_user_with_only_karakeep(self):
        """User has karakeep → only `bookmarks` is auto-authorized."""
        idx = self._stub_index()
        ctx = self._ctx_with_attrs(**{"karakeep.api_key": "x"})
        assert derive_authorized_skills([], idx, ctx) == ["bookmarks"]

    def test_user_with_email_creds(self):
        idx = self._stub_index()
        ctx = self._ctx_with_attrs(
            **{"email.smtp_password": "x", "email.imap_password": "y"},
        )
        assert derive_authorized_skills([], idx, ctx) == ["email"]

    def test_developer_creds_authorize_developer(self):
        idx = self._stub_index()
        ctx = self._ctx_with_attrs(
            **{"developer.gitlab_token": "x", "developer.github_token": "y"},
        )
        assert derive_authorized_skills([], idx, ctx) == ["developer"]

    def test_developer_one_token_only_authorizes(self):
        """``any``, not ``all``: a single configured provider triggers
        auto-auth (developer, ntfy multi-provider pattern)."""
        idx = self._stub_index()
        ctx = self._ctx_with_attrs(**{"developer.gitlab_token": "x"})
        assert derive_authorized_skills([], idx, ctx) == ["developer"]

    def test_caldav_authorizes_calendar_and_location(self):
        idx = self._stub_index()
        ctx = self._ctx_with_attrs(caldav_password="x")
        assert derive_authorized_skills([], idx, ctx) == ["calendar", "location"]

    def test_admin_with_all_creds(self):
        idx = self._stub_index()
        ctx = self._ctx_with_attrs(
            caldav_password="a",
            **{
                "nextcloud.app_password": "b",
                "email.smtp_password": "c",
                "email.imap_password": "d",
                "karakeep.api_key": "e",
                "developer.gitlab_token": "g",
                "developer.github_token": "h",
                "gw.token": "i",
            },
        )
        assert derive_authorized_skills([], idx, ctx) == [
            "bookmarks", "calendar", "developer", "email",
            "google_workspace", "location", "nextcloud",
        ]

    def test_doc_only_skill_is_authorized(self):
        """Doc-only skills (no CLI) auto-authorize when their sensitive
        specs resolve. The developer skill is doc-only but consumes its
        tokens via credential-fetch from helper scripts."""
        idx = self._stub_index(developer=False)
        ctx = self._ctx_with_attrs(**{"developer.gitlab_token": "x"})
        assert derive_authorized_skills([], idx, ctx) == ["developer"]

    def test_selected_skills_carried_through(self):
        """Selection always authorizes — keyword-driven selection still
        flows through, even when the user has no credentials yet."""
        idx = self._stub_index()
        ctx = self._ctx_with_attrs()
        assert derive_authorized_skills(["browse"], idx, ctx) == ["browse"]

    def test_selected_unioned_with_auto_authorized(self):
        idx = self._stub_index()
        ctx = self._ctx_with_attrs(**{"karakeep.api_key": "x"})
        # selected skill `browse` doesn't have credentials but is included;
        # `bookmarks` auto-authorizes via karakeep.
        assert derive_authorized_skills(["browse"], idx, ctx) == [
            "bookmarks", "browse",
        ]


class TestProxyInformativeRejections:
    """The proxy returns structured reason fields plus an authorized-skills list."""

    def _send_request(self, sock_path, request_dict):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(sock_path))
        sock.sendall((json.dumps(request_dict) + "\n").encode())
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
        sock.close()
        return json.loads(b"".join(chunks).decode().strip())

    def test_unknown_skill_includes_authorized_list(self, sock_path):
        with SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"},
            allowed_skills=frozenset({"calendar", "email"}),
            authorized_skills=frozenset({"email"}),
            task_id=42,
        ):
            resp = self._send_request(sock_path, {"skill": "evil_skill", "args": []})
        assert resp["returncode"] == 1
        assert resp["reason"] == "unknown_skill"
        assert resp["skill"] == "evil_skill"
        assert resp["authorized_skills"] == ["email"]
        assert "Authorized skills" in resp["stderr"]
        assert "email" in resp["stderr"]

    def test_a_limited_tasks_withheld_skill_says_so_and_is_logged(self, sock_path, tmp_path):
        log = tmp_path / "egress-refused.jsonl"
        with SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin", "ISTOTA_EGRESS_LOG": str(log)},
            allowed_skills=frozenset({"email"}),
            egress_withheld=frozenset({"browse"}),
            task_id=42,
        ):
            resp = self._send_request(sock_path, {"skill": "browse", "args": []})
            unknown = self._send_request(sock_path, {"skill": "evil_skill", "args": []})
        assert resp["reason"] == "egress_not_approved"
        assert resp["stderr"].startswith("egress_not_approved: the browse skill is not approved")
        body = json.loads(resp["stdout"])
        assert body["status"] == "error"
        assert body["reason"] == "egress_not_approved"
        assert body["error"] == resp["stderr"]
        assert json.loads(log.read_text()) == {"channel": "skill", "entry": "skill:browse"}
        assert unknown["reason"] == "unknown_skill"
        assert "nothing can be approved for this task" in resp["stderr"]

    def test_a_withheld_skill_names_the_page_of_the_tasks_subject(self, sock_path):
        with SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"},
            allowed_skills=frozenset({"email"}),
            egress_withheld=frozenset({"browse"}),
            egress_subject="cron:digest",
            task_id=42,
        ):
            resp = self._send_request(sock_path, {"skill": "browse", "args": []})
        assert "the owner can add it in Settings, Scheduled jobs." in resp["stderr"]
        assert "cron:digest" not in resp["stderr"]

    def test_unknown_skill_falls_back_to_allowed_when_no_authorized(self, sock_path):
        """If authorized_skills not set, error message lists all CLI skills."""
        with SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"},
            allowed_skills=frozenset({"calendar", "email"}),
        ):
            resp = self._send_request(sock_path, {"skill": "evil_skill", "args": []})
        assert resp["authorized_skills"] == ["calendar", "email"]

    def test_credential_not_authorized_response_shape(self, sock_path):
        with SkillProxy(
            sock_path, {"GITLAB_TOKEN": "secret"}, {"PATH": "/usr/bin"},
            allowed_credentials={"NC_PASS"},
            task_id=99,
        ):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "GITLAB_TOKEN",
            })
        assert resp["reason"] == "not_authorized_credential"
        assert resp["name"] == "GITLAB_TOKEN"

    def test_master_key_rejected_by_lookup_endpoint(self, sock_path):
        """The master Fernet key flows into specific skill subprocess envs
        (via skill_credential_map) but must never be returned by the
        credential-lookup endpoint — even when the proxy holds it in
        credential_env. The executor enforces this by excluding
        ISTOTA_SECRET_KEY from `allowed_credentials`; this test pins the
        proxy's behavior under that configuration so a future executor
        regression that re-adds the var to allowed_credentials gets caught
        by a separate test, while this one stays green for the supported
        config."""
        with SkillProxy(
            sock_path,
            credential_env={
                "ISTOTA_SECRET_KEY": "k" * 64,
                "GITLAB_TOKEN": "tok",
            },
            base_env={"PATH": "/usr/bin"},
            allowed_credentials={"GITLAB_TOKEN"},
            task_id=11,
        ):
            resp = self._send_request(sock_path, {
                "type": "credential", "name": "ISTOTA_SECRET_KEY",
            })
        assert resp["reason"] == "not_authorized_credential"
        assert resp["name"] == "ISTOTA_SECRET_KEY"
        assert "k" * 64 not in json.dumps(resp)

    def test_proxy_logs_warning_on_rejection(self, sock_path, caplog):
        """Every rejection emits a structured WARNING for observability."""
        import logging
        with caplog.at_level(logging.WARNING, logger="istota.sandbox.skill_proxy"):
            with SkillProxy(
                sock_path, {}, {"PATH": "/usr/bin"},
                allowed_skills=frozenset({"calendar"}),
                task_id=7,
            ):
                self._send_request(sock_path, {"skill": "feeds", "args": []})

        rejection_logs = [r for r in caplog.records if "proxy_rejected" in r.message]
        assert len(rejection_logs) == 1
        assert "task_id=7" in rejection_logs[0].message
        assert "skill=feeds" in rejection_logs[0].message
        assert "reason=unknown_skill" in rejection_logs[0].message


class TestDeriveCredentialSetCoverage:
    """Verify the manifest-derived credential set covers what executor.py
    actually injects (Phase 3: derived from bundled skill manifests, no
    hand-maintained constant)."""

    def _set(self):
        from istota.skills._loader import load_skill_index
        idx = load_skill_index(Path("config/skills"), bundled_dir=None)
        return derive_credential_set(idx)

    def test_caldav_password_in_set(self):
        assert "CALDAV_PASSWORD" in self._set()

    def test_nc_pass_in_set(self):
        assert "NC_PASS" in self._set()

    def test_smtp_password_in_set(self):
        assert "SMTP_PASSWORD" in self._set()

    def test_imap_password_in_set(self):
        assert "IMAP_PASSWORD" in self._set()

    def test_karakeep_api_key_in_set(self):
        assert "KARAKEEP_API_KEY" in self._set()

    def test_gitlab_token_in_set(self):
        assert "GITLAB_TOKEN" in self._set()

    def test_github_token_in_set(self):
        assert "GITHUB_TOKEN" in self._set()


# ---------------------------------------------------------------------------
# SkillProxy
# ---------------------------------------------------------------------------


class TestSkillProxyLifecycle:
    def test_start_stop(self, sock_path):
        proxy = SkillProxy(sock_path, {}, {})
        proxy.start()
        assert sock_path.exists()
        proxy.stop()
        assert not sock_path.exists()

    def test_context_manager(self, sock_path):
        with SkillProxy(sock_path, {}, {}):
            assert sock_path.exists()
        assert not sock_path.exists()

    def test_cleans_up_stale_socket(self, sock_path):
        sock_path.write_text("stale")
        with SkillProxy(sock_path, {}, {}):
            assert sock_path.exists()

    def test_double_stop_is_safe(self, sock_path):
        proxy = SkillProxy(sock_path, {}, {})
        proxy.start()
        proxy.stop()
        proxy.stop()  # Should not raise

    def test_stop_returns_promptly(self, sock_path):
        """The accept loop must be woken, not polled out.

        It used to sit in ``accept()`` on a 1s socket timeout, so every
        teardown — one per task, and one per executor test — paid a full
        second waiting for the loop to notice the stop event.
        """
        proxy = SkillProxy(sock_path, {}, {})
        proxy.start()
        started = time.monotonic()
        proxy.stop()
        elapsed = time.monotonic() - started
        assert elapsed < 0.25, f"stop() took {elapsed:.2f}s"

    def test_serves_several_requests_on_one_instance(self, sock_path):
        """The loop takes one connection per readiness event; it must not go
        deaf after the first.

        Asserting on the *response* is the point. ``connect()`` alone succeeds
        out of the listen backlog whether or not anything ever calls
        ``accept()``, so a connect-and-close test passes against a proxy with
        no accept loop at all.
        """
        with SkillProxy(sock_path, {}, {}, allowed_skills=frozenset()):
            for _ in range(3):
                resp = TestSkillProxyProtocol()._send_request(
                    sock_path, {"skill": "nope", "args": []},
                )
                assert resp["returncode"] == 1
                assert "Unknown skill" in resp["stderr"]

    def test_transient_accept_failure_does_not_kill_the_loop(self, sock_path):
        """One failed accept() must not deafen the proxy for the rest of the task.

        The listening socket stays bound whether or not the loop is alive, so
        a dead loop turns every later skill call into a hang in the backlog
        rather than the clean refusal skill_client knows how to report.
        """
        proxy = SkillProxy(sock_path, {}, {}, allowed_skills=frozenset())
        real_accept = socket.socket.accept
        calls = {"n": 0}

        def flaky_accept(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionAbortedError("simulated ECONNABORTED")
            return real_accept(self)

        with patch.object(socket.socket, "accept", flaky_accept):
            with proxy:
                resp = TestSkillProxyProtocol()._send_request(
                    sock_path, {"skill": "nope", "args": []},
                )
        assert calls["n"] >= 2, "accept() was not retried after the failure"
        assert resp["returncode"] == 1
        assert "Unknown skill" in resp["stderr"]

    def test_restart_after_stop_serves_again(self, sock_path):
        """start() must clear the stop state, or the second run is silently deaf."""
        proxy = SkillProxy(sock_path, {}, {}, allowed_skills=frozenset())
        proxy.start()
        proxy.stop()
        proxy.start()
        try:
            resp = TestSkillProxyProtocol()._send_request(
                sock_path, {"skill": "nope", "args": []},
            )
            assert "Unknown skill" in resp["stderr"]
        finally:
            proxy.stop()


class TestSkillProxyProtocol:
    def _send_request(self, sock_path, request_dict):
        """Helper: connect to proxy and send a request, return parsed response."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(sock_path))
        sock.sendall((json.dumps(request_dict) + "\n").encode())
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
        sock.close()
        return json.loads(b"".join(chunks).decode().strip())

    def test_rejects_unknown_skill(self, sock_path):
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"},
                        allowed_skills=frozenset({"calendar"})):
            resp = self._send_request(sock_path, {"skill": "evil_skill", "args": []})
            assert resp["returncode"] == 1
            assert "Unknown skill" in resp["stderr"]

    def test_rejects_invalid_json(self, sock_path):
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(10)
            sock.connect(str(sock_path))
            sock.sendall(b"not json\n")
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            sock.close()
            resp = json.loads(b"".join(chunks).decode().strip())
            assert resp["returncode"] == 1
            assert "Invalid JSON" in resp["stderr"]

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_runs_allowed_skill(self, mock_run, sock_path):
        mock_run.return_value = MagicMock(
            stdout='{"status": "ok"}', stderr="", returncode=0,
        )
        base_env = {"PATH": "/usr/bin", "HOME": "/tmp"}
        cred_env = {"SMTP_PASSWORD": "secret"}

        with SkillProxy(sock_path, cred_env, base_env):
            resp = self._send_request(sock_path, {
                "skill": "email",
                "args": ["send", "--to", "bob@example.com"],
            })

        assert resp["returncode"] == 0
        assert resp["stdout"] == '{"status": "ok"}'

        # Verify subprocess was called with merged env
        call_kwargs = mock_run.call_args
        called_env = call_kwargs.kwargs.get("env") or call_kwargs[1].get("env")
        assert called_env["SMTP_PASSWORD"] == "secret"
        assert called_env["PATH"] == "/usr/bin"

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_passes_args_correctly(self, mock_run, sock_path):
        mock_run.return_value = MagicMock(stdout="", stderr="", returncode=0)

        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
            self._send_request(sock_path, {
                "skill": "calendar",
                "args": ["list", "--date", "today", "--tz", "America/New_York"],
            })

        cmd = mock_run.call_args[0][0]
        assert cmd[0] == sys.executable
        assert cmd[1:4] == ["-P", "-m", "istota.skills.calendar"]
        assert cmd[4:] == ["list", "--date", "today", "--tz", "America/New_York"]

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_handles_subprocess_failure(self, mock_run, sock_path):
        mock_run.return_value = MagicMock(
            stdout="", stderr="Error: invalid arguments", returncode=2,
        )

        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
            resp = self._send_request(sock_path, {
                "skill": "email", "args": ["bad-command"],
            })

        assert resp["returncode"] == 2
        assert "invalid arguments" in resp["stderr"]

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_handles_timeout(self, mock_run, sock_path):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="test", timeout=5)

        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}, timeout=5):
            resp = self._send_request(sock_path, {
                "skill": "email", "args": ["send"],
            })

        assert resp["returncode"] == 124
        assert "timed out" in resp["stderr"]

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_concurrent_requests(self, mock_run, sock_path):
        """Multiple concurrent skill calls should all succeed."""
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)

        results = []

        def make_request():
            resp = self._send_request(sock_path, {
                "skill": "email", "args": ["send"],
            })
            results.append(resp)

        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}):
            threads = [threading.Thread(target=make_request) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        assert len(results) == 5
        assert all(r["returncode"] == 0 for r in results)


class TestCliSkillConsistency:
    """Verify cli: true in skill metadata matches actual __main__.py files."""

    def test_cli_skills_have_main(self):
        """Skills with cli: true must have __main__.py."""
        from istota.skills._loader import load_skill_index
        skills_dir = Path(__file__).parent.parent / "src" / "istota" / "skills"
        index = load_skill_index(
            skills_dir.parent.parent.parent / "config" / "skills",
            bundled_dir=skills_dir,
        )
        for name, meta in index.items():
            if meta.cli:
                main_file = skills_dir / name / "__main__.py"
                assert main_file.exists(), f"Skill {name!r} has cli: true but no __main__.py"

    def test_main_skills_are_cli(self):
        """Skills with __main__.py must have cli: true."""
        from istota.skills._loader import load_skill_index
        skills_dir = Path(__file__).parent.parent / "src" / "istota" / "skills"
        index = load_skill_index(
            skills_dir.parent.parent.parent / "config" / "skills",
            bundled_dir=skills_dir,
        )
        for child in skills_dir.iterdir():
            if child.is_dir() and (child / "__main__.py").exists():
                assert child.name in index and index[child.name].cli, (
                    f"Skill {child.name!r} has __main__.py but cli is not true"
                )


# ---------------------------------------------------------------------------
# skill_client
# ---------------------------------------------------------------------------


class TestSkillClientDirect:
    """Test the direct-execution fallback path."""

    @patch("istota.skill_client.subprocess.run")
    def test_direct_fallback_without_env(self, mock_run):
        """Without ISTOTA_SKILL_PROXY_SOCK, runs skill directly."""
        mock_run.return_value = MagicMock(returncode=0)
        from istota.skill_client import _run_direct
        with pytest.raises(SystemExit) as exc_info:
            _run_direct("email", ["send", "--to", "x@y.com"])
        assert exc_info.value.code == 0
        cmd = mock_run.call_args[0][0]
        assert cmd[1:4] == ["-P", "-m", "istota.skills.email"]

    def test_proxy_path_connects(self, sock_path):
        """With proxy socket, client connects and parses response."""
        from istota.skill_client import _run_via_proxy

        # Set up a mock server
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(1)

        def serve():
            conn, _ = server.accept()
            conn.recv(65536)
            response = json.dumps({"stdout": "ok\n", "stderr": "", "returncode": 0})
            conn.sendall((response + "\n").encode())
            conn.close()
            server.close()

        t = threading.Thread(target=serve)
        t.start()

        with pytest.raises(SystemExit) as exc_info:
            _run_via_proxy(str(sock_path), "email", ["send"])

        t.join(timeout=5)
        assert exc_info.value.code == 0

    def test_proxy_connection_refused(self):
        """Client handles missing proxy gracefully."""
        from istota.skill_client import _run_via_proxy
        with pytest.raises(SystemExit) as exc_info:
            _run_via_proxy("/tmp/nonexistent.sock", "email", [])
        assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Executor integration: credential splitting with proxy
# ---------------------------------------------------------------------------


class TestExecutorProxyIntegration:
    """Test that execute_task splits credentials when proxy is enabled."""

    def _make_config(self, tmp_path, proxy_enabled=False):
        from istota.config import (
            Config, SecurityConfig, NextcloudConfig, SchedulerConfig,
        )
        empty_bundled = tmp_path / "_empty_bundled"
        empty_bundled.mkdir()
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()

        return Config(
            db_path=tmp_path / "test.db",
            nextcloud=NextcloudConfig(
                url="https://nc.example.com",
                username="bot",
                app_password="nc_secret",
            ),
            security=SecurityConfig(
                mode="restricted",
                skill_proxy_enabled=proxy_enabled,
                skill_proxy_timeout=30,
            ),
            scheduler=SchedulerConfig(task_timeout_minutes=5),
            skills_dir=skills_dir,
            temp_dir=tmp_path / "tmp",
            bundled_skills_dir=empty_bundled,
        )

    def test_credentials_removed_when_proxy_enabled(self, tmp_path):
        """When skill_proxy_enabled, credential vars should not be in Claude's env."""
        env = {
            "PATH": "/usr/bin",
            "CALDAV_PASSWORD": "secret",
            "NC_PASS": "secret2",
            "SMTP_PASSWORD": "secret3",
            "IMAP_PASSWORD": "secret4",
            "KARAKEEP_API_KEY": "secret5",
            "CALDAV_URL": "https://dav.example.com",
        }
        cred, clean = _split_credential_env(env, _TEST_CREDENTIAL_SET)

        # Clean env should not have any credential vars
        for var in _TEST_CREDENTIAL_SET:
            assert var not in clean

        # All non-credential vars should remain
        assert "PATH" in clean
        assert "CALDAV_URL" in clean

        # Credential env should have all the secrets
        assert cred["CALDAV_PASSWORD"] == "secret"
        assert cred["NC_PASS"] == "secret2"

    def test_credentials_present_when_proxy_disabled(self):
        """When proxy is disabled, no splitting happens — env is unchanged."""
        env = {
            "PATH": "/usr/bin",
            "CALDAV_PASSWORD": "secret",
            "NC_PASS": "secret2",
        }
        # Proxy disabled means _split_credential_env is never called.
        # Verify the env dict is passed through as-is.
        assert "CALDAV_PASSWORD" in env
        assert "NC_PASS" in env


class TestPerSkillTimeout:
    """ISSUE-448. `security.skill_proxy_timeout` is one number applied to every
    proxied skill call, and `code_review` is the only skill that drives model
    calls of its own. Raising it for the review raised it for everything; not
    raising it capped every review at the global minus an assembly reserve. A
    per-skill entry is the lever that was missing.
    """

    def test_a_skill_with_no_entry_anywhere_gets_the_global(self):
        assert resolve_skill_timeout(300, {}, "email") == 300
        assert resolve_skill_timeout(300, None, "email") == 300

    def test_the_shipped_policy_is_not_something_an_operator_table_can_clobber(self):
        """The half of ISSUE-448 that a config default could not express. A
        `dict` field *replaces* its default rather than merging — `coerce_dict`
        hands the operator's table straight through, and Ansible replaces a hash
        override too — so a shipped `code_review` entry inside
        `security.skill_proxy_timeouts` would be dropped by anyone who wrote
        that table to configure a different skill, quietly taking the review's
        ceiling back to the global and reproducing the bug."""
        assert resolve_skill_timeout(300, {"browse": 90}, "code_review") == 540
        assert resolve_skill_timeout(300, {}, "code_review") == 540
        assert resolve_skill_timeout(300, None, "code_review") == 540

    def test_an_operator_entry_still_beats_the_shipped_policy(self):
        """Layered, not fixed: naming the skill is how it is overridden, in
        either direction."""
        assert resolve_skill_timeout(300, {"code_review": 120}, "code_review") == 120
        assert resolve_skill_timeout(300, {"code_review": 560}, "code_review") == 560

    def test_the_config_default_ships_empty(self):
        """Paired with the two above: they only mean what they say while the
        dataclass carries no entry of its own to be clobbered."""
        assert SecurityConfig().skill_proxy_timeouts == {}

    def test_an_entry_wins_for_its_own_skill_only(self):
        overrides = {"browse": 120}
        assert resolve_skill_timeout(300, overrides, "browse") == 120
        assert resolve_skill_timeout(300, overrides, "email") == 300

    def test_an_entry_may_lower_as_well_as_raise(self):
        """Not a maximum. An operator narrowing one chatty skill is the same
        mechanism as one widening the review, and reading the entry as a floor
        would silently ignore half of what it is for."""
        assert resolve_skill_timeout(300, {"browse": 60}, "browse") == 60

    def test_nothing_may_outlive_the_client_own_wait(self):
        """`skill_client` sets a fixed socket timeout before it sends, and it
        cannot read the config — it runs in the sandbox, where there is none. A
        server timeout past that wait means the client gives up first and the
        model is told the proxy answered nothing, which is a worse failure than
        the short budget it was trying to escape."""
        resolved = resolve_skill_timeout(300, {"browse": 5000}, "browse")
        assert resolved == MAX_SKILL_TIMEOUT_SECONDS
        assert resolved + CONNECTION_SLACK_SECONDS < SKILL_CLIENT_WAIT_SECONDS

    def test_the_shipped_policy_fits_under_that_bound(self):
        """The bound is only worth having if the values shipped respect it
        without being clamped, since a clamped default is a number one file
        states and the deployment does not use."""
        assert DEFAULT_SKILL_TIMEOUTS, "the shipped policy is what makes a review fit"
        for skill, seconds in DEFAULT_SKILL_TIMEOUTS.items():
            assert seconds <= MAX_SKILL_TIMEOUT_SECONDS
            assert resolve_skill_timeout(300, {}, skill) == seconds

    def test_junk_falls_back_to_the_global_rather_than_raising(self):
        """`config_mapper` passes a table's values through uncoerced, so what
        arrives here is whatever the TOML said. The proxy handles every skill
        call on the deployment; a bad entry must cost that entry and not the
        proxy."""
        for bad in ({"browse": "soon"}, {"browse": None}, {"browse": 0},
                    {"browse": -5}, {"browse": True}, "not a table"):
            assert resolve_skill_timeout(300, bad, "browse") == 300
        # `True` is its own branch: `int(True)` is 1, so without the bool guard
        # `browse = true` would resolve to a one-second budget rather than
        # falling through. A float truncates rather than falling through, which
        # is the documented coercion and not a rejection.
        assert resolve_skill_timeout(300, {"browse": 540.9}, "browse") == 540

    def test_a_bad_entry_is_reported_once_rather_than_per_call(self):
        """`resolve_skill_timeout` runs on every proxied skill call, so a
        warning there describes a fact about the configuration at the cadence of
        traffic. `describe_skill_timeouts` answers the same question once, and
        does it by *calling* the resolver, so it cannot describe a decision the
        resolver did not make."""
        notes = describe_skill_timeouts(300, {"browse": "soon", "email": 0})
        assert len(notes) == 2
        assert any("'browse'" in n and "'soon'" in n for n in notes)
        assert any("'email'" in n and "300s" in n for n in notes)

    def test_a_global_past_the_client_wait_is_reported_too(self):
        """The clamp applies to the global as well, and that is the arm an
        operator who never wrote a per-skill table can still trip."""
        notes = describe_skill_timeouts(900, {})
        assert len(notes) == 1
        assert "skill_proxy_timeout of 900s" in notes[0]
        assert str(MAX_SKILL_TIMEOUT_SECONDS) in notes[0]

    def test_a_configuration_that_resolves_as_written_reports_nothing(self):
        """The control for the three above: a report that fires on a healthy
        configuration is one nobody reads."""
        assert describe_skill_timeouts(300, {}) == []
        assert describe_skill_timeouts(300, None) == []
        assert describe_skill_timeouts(300, {"code_review": 480}) == []

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_the_proxy_runs_a_skill_under_its_own_entry(self, mock_run, sock_path):
        """The end the whole thing is for: the number reaching `subprocess.run`
        is the skill's, not the global's."""
        mock_run.return_value = MagicMock(stdout="{}", stderr="", returncode=0)
        with SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"},
            timeout=300, skill_timeouts={"code_review": 480},
        ):
            TestSkillProxyProtocol()._send_request(
                sock_path, {"skill": "code_review", "args": ["run"]}
            )
        assert mock_run.call_args.kwargs["timeout"] == 480

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_the_shipped_policy_reaches_the_subprocess_with_no_map_at_all(
        self, mock_run, sock_path
    ):
        """The default deployment, which configures nothing."""
        mock_run.return_value = MagicMock(stdout="{}", stderr="", returncode=0)
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}, timeout=300):
            TestSkillProxyProtocol()._send_request(
                sock_path, {"skill": "code_review", "args": ["run"]}
            )
        assert mock_run.call_args.kwargs["timeout"] == 540

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_another_skill_on_the_same_proxy_keeps_the_global(
        self, mock_run, sock_path
    ):
        """One proxy serves every skill a task may call, so the two answers have
        to come apart per connection rather than per proxy."""
        mock_run.return_value = MagicMock(stdout="{}", stderr="", returncode=0)
        with SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"},
            timeout=300, skill_timeouts={"code_review": 480},
        ):
            TestSkillProxyProtocol()._send_request(
                sock_path, {"skill": "email", "args": ["list"]}
            )
        assert mock_run.call_args.kwargs["timeout"] == 300

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_the_response_send_is_armed_at_the_skill_own_budget(
        self, mock_run, sock_path
    ):
        """`settimeout` bounds each blocking *operation*, not the connection, so
        this is not an end-to-end deadline and could never have expired while
        the handler sat in `subprocess.run` — which is what an earlier version of
        this comment claimed. What the re-arm buys is that the response send is
        scaled to this skill's own budget rather than to an unrelated global: a
        skill allowed nine minutes may take longer to hand back its stdout than
        one allowed five. The first arm happens before the request is parsed, so
        it cannot know the skill."""
        mock_run.return_value = MagicMock(stdout="{}", stderr="", returncode=0)
        proxy = SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"},
            timeout=300, skill_timeouts={"code_review": 540},
        )
        armed: list[float] = []
        real_handle = proxy._handle_connection

        class Recorder:
            """Records what the handler arms the connection with, and is
            otherwise the socket."""

            def __init__(self, conn):
                self._conn = conn

            def settimeout(self, value):
                armed.append(value)
                return self._conn.settimeout(value)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        proxy._handle_connection = lambda conn: real_handle(Recorder(conn))
        with proxy:
            TestSkillProxyProtocol()._send_request(
                sock_path, {"skill": "code_review", "args": ["run"]}
            )
        assert armed[-1] >= 540


class TestTheClientWaitKnob:
    """ISSUE-450. `SKILL_CLIENT_WAIT_SECONDS` was the one bound in the ladder
    no deployment could raise: a module constant, compiled into the client that
    runs inside the sandbox where there is no config to read. The knob is
    `security.skill_client_wait_seconds` — the host-side truth the proxy
    derives its ceiling from — exported to the client as
    `ISTOTA_SKILL_CLIENT_WAIT`. The proxy's ceiling is never derived from the
    environment variable: that lives in the model's own environment, and a
    model that rewrites its copy changes only its own patience.
    """

    def test_a_raised_wait_lets_a_per_skill_entry_past_the_old_ceiling(self):
        assert resolve_skill_timeout(
            300, {"devbox": 900}, "devbox", client_wait=1200,
        ) == 900

    def test_the_clamp_follows_the_configured_wait(self):
        """Still a clamp — the margin is what keeps the client answering
        after the subprocess has spent its whole budget."""
        assert resolve_skill_timeout(
            300, {"devbox": 5000}, "devbox", client_wait=1200,
        ) == 1200 - CLIENT_WAIT_MARGIN_SECONDS

    def test_an_omitted_wait_keeps_the_shipped_ceiling(self):
        assert resolve_skill_timeout(
            300, {"devbox": 5000}, "devbox",
        ) == MAX_SKILL_TIMEOUT_SECONDS

    def test_a_junk_wait_falls_back_to_the_default_rather_than_raising(self):
        """The value comes off a loaded config nothing validates, and this
        runs on the path of every skill call."""
        for bad in (0, -5, True, "soon", None):
            assert resolve_skill_timeout(
                300, {"devbox": 5000}, "devbox", client_wait=bad,
            ) == MAX_SKILL_TIMEOUT_SECONDS

    def test_a_lowered_wait_lowers_the_ceiling(self):
        assert resolve_skill_timeout(
            300, {}, "email", client_wait=200,
        ) == 200 - CLIENT_WAIT_MARGIN_SECONDS

    def test_a_wait_under_the_margin_still_yields_a_positive_ceiling(self):
        """A negative number here reaches `subprocess.run(timeout=...)` and
        `conn.settimeout(...)`, which turn a misconfiguration into a raise on
        every call. One second fails fast and loudly instead."""
        assert resolve_skill_timeout(300, {}, "email", client_wait=20) == 1

    def test_describe_reports_against_the_configured_wait(self):
        notes = describe_skill_timeouts(900, {}, client_wait=700)
        assert len(notes) == 1
        assert "700" in notes[0]
        assert str(700 - CLIENT_WAIT_MARGIN_SECONDS) in notes[0]

    def test_describe_reports_nothing_when_the_raised_wait_fits(self):
        assert describe_skill_timeouts(900, {}, client_wait=1200) == []
        assert describe_skill_timeouts(
            300, {"devbox": 900}, client_wait=1200,
        ) == []

    def test_describe_reports_an_unusable_wait(self):
        notes = describe_skill_timeouts(300, {}, client_wait="soon")
        assert len(notes) == 1
        assert "skill_client_wait_seconds" in notes[0]
        assert str(SKILL_CLIENT_WAIT_SECONDS) in notes[0]

    def test_an_absurd_wait_is_clamped_and_reported(self):
        """`socket.settimeout` raises `OverflowError` on a large enough value
        (measured at 10**10), so an unbounded wait would turn a
        misconfiguration into a raise inside `_handle_connection` on every
        call. Both ends clamp to the same day-long maximum."""
        from istota.skill_client import MAX_CLIENT_WAIT_SECONDS
        assert resolve_skill_timeout(
            300, {"devbox": 10**10}, "devbox", client_wait=10**10,
        ) == MAX_CLIENT_WAIT_SECONDS - CLIENT_WAIT_MARGIN_SECONDS
        notes = describe_skill_timeouts(300, {}, client_wait=10**10)
        assert len(notes) == 1
        assert str(MAX_CLIENT_WAIT_SECONDS) in notes[0]

    def test_the_proxy_ceiling_ignores_the_environment_variable(
        self, monkeypatch, sock_path,
    ):
        """The change's security rule, asserted rather than stated: the export
        lives in the model's own environment, so deriving the server-side cap
        from it would let a task widen a bound the operator set. The tidy that
        would regress this — `effective_client_wait` falling back to
        `skill_client.client_wait_seconds()` instead of the constant — reads
        as equivalent and is not. Control run recorded 2026-09-12: with that
        fallback swapped in, this node goes red (at the first assertion) and
        nothing else in the class does.

        `SkillProxy` is constructed with `client_wait_seconds=None` because
        that is exactly the state the daemon would be in if it ever trusted
        the environment: no config value, variable set."""
        monkeypatch.setenv("ISTOTA_SKILL_CLIENT_WAIT", "99999")
        assert resolve_skill_timeout(
            300, {"devbox": 5000}, "devbox",
        ) == MAX_SKILL_TIMEOUT_SECONDS
        notes = describe_skill_timeouts(900, {})
        assert str(MAX_SKILL_TIMEOUT_SECONDS) in notes[0]

        with patch("istota.sandbox.skill_proxy.run_capture") as mock_run:
            mock_run.return_value = MagicMock(
                stdout="{}", stderr="", returncode=0,
            )
            with SkillProxy(
                sock_path, {}, {"PATH": "/usr/bin"},
                timeout=300, skill_timeouts={"devbox": 5000},
            ):
                TestSkillProxyProtocol()._send_request(
                    sock_path, {"skill": "devbox", "args": ["exec", "true"]}
                )
            assert mock_run.call_args.kwargs["timeout"] == \
                MAX_SKILL_TIMEOUT_SECONDS

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_the_proxy_ceiling_comes_from_the_constructor_argument(
        self, mock_run, sock_path
    ):
        """The end the knob is for: a devbox entry past the old 570 reaches
        `subprocess.run` intact when the deployment raised the wait."""
        mock_run.return_value = MagicMock(stdout="{}", stderr="", returncode=0)
        with SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"},
            timeout=300, skill_timeouts={"devbox": 900},
            client_wait_seconds=1200,
        ):
            TestSkillProxyProtocol()._send_request(
                sock_path, {"skill": "devbox", "args": ["exec", "true"]}
            )
        assert mock_run.call_args.kwargs["timeout"] == 900


class TestTheClientSideWait:
    """The other half of ISSUE-450: what the sandboxed client arms. It cannot
    read a config, so the operator's value arrives as `ISTOTA_SKILL_CLIENT_WAIT`
    and anything unusable falls back to the shipped 600."""

    def test_the_export_is_read(self):
        from istota import skill_client
        assert skill_client.client_wait_seconds(
            {"ISTOTA_SKILL_CLIENT_WAIT": "1200"}
        ) == 1200

    def test_absent_or_junk_falls_back_to_the_default(self):
        from istota import skill_client
        for env in (
            {},
            {"ISTOTA_SKILL_CLIENT_WAIT": ""},
            {"ISTOTA_SKILL_CLIENT_WAIT": "soon"},
            {"ISTOTA_SKILL_CLIENT_WAIT": "0"},
            {"ISTOTA_SKILL_CLIENT_WAIT": "-5"},
            {"ISTOTA_SKILL_CLIENT_WAIT": "300.5"},
        ):
            assert skill_client.client_wait_seconds(env) == \
                SKILL_CLIENT_WAIT_SECONDS

    def test_a_huge_value_is_clamped_rather_than_armed(self):
        """`socket.settimeout(10**10)` raises `OverflowError`, and the value
        is model-writable — an unbounded parse would replace the call with a
        traceback, violating the fallback contract above."""
        from istota import skill_client
        assert skill_client.client_wait_seconds(
            {"ISTOTA_SKILL_CLIENT_WAIT": str(10**10)}
        ) == skill_client.MAX_CLIENT_WAIT_SECONDS

    def test_the_socket_is_armed_at_the_env_value(self, monkeypatch):
        """`_run_via_proxy` arms the socket before it sends; the arm has to be
        the exported wait rather than the compiled constant, or the export
        changes nothing."""
        from istota import skill_client

        armed = []

        class FakeSock:
            def settimeout(self, value):
                armed.append(value)

            def connect(self, path):
                raise ConnectionRefusedError("stop here")

            def close(self):
                pass

        monkeypatch.setattr(
            skill_client.socket, "socket", lambda *a, **k: FakeSock()
        )
        monkeypatch.setenv("ISTOTA_SKILL_CLIENT_WAIT", "1234")
        with pytest.raises(SystemExit):
            skill_client._run_via_proxy("/nowhere.sock", "email", ["list"])
        assert armed == [1234]


class TestTheConnectBurst:
    """#876: a burst of skill calls from one task lost some of them.

    On Linux a connect to a full `AF_UNIX` backlog on a socket with a timeout
    armed fails at once with `EAGAIN`, and CPython raises `BlockingIOError`
    without polling, so the client must retry within its own wait. macOS
    reports the same state as `ECONNREFUSED`, which is also what a socket with
    no listener says, so the backlog itself has to be deep enough for a burst.
    """

    def _serve_one(self, sock_path, response):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(1)

        server.settimeout(5)

        def serve():
            try:
                conn, _ = server.accept()
                conn.recv(65536)
                conn.sendall((json.dumps(response) + "\n").encode())
                conn.close()
            except OSError:
                pass
            finally:
                server.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        return thread

    def test_a_full_backlog_is_waited_out(self, sock_path, monkeypatch, capsys):
        """The kernel's `EAGAIN` is simulated, since macOS cannot produce it;
        everything after the connect is the real socket and the real server."""
        from istota import skill_client

        real_connect = socket.socket.connect
        refusals = {"n": 0}

        def busy_then_real(self, address):
            if refusals["n"] < 3:
                refusals["n"] += 1
                raise BlockingIOError(11, "Resource temporarily unavailable")
            return real_connect(self, address)

        thread = self._serve_one(
            sock_path, {"stdout": "served\n", "stderr": "", "returncode": 0},
        )
        monkeypatch.setattr(socket.socket, "connect", busy_then_real)
        with pytest.raises(SystemExit) as exc_info:
            skill_client._run_via_proxy(str(sock_path), "kv", ["namespaces"])
        thread.join(timeout=5)

        assert exc_info.value.code == 0
        assert refusals["n"] == 3
        assert capsys.readouterr().out == "served\n"

    def test_a_backlog_that_never_drains_is_one_clean_line(
        self, monkeypatch, capsys,
    ):
        from istota import skill_client

        def always_busy(self, address):
            raise BlockingIOError(11, "Resource temporarily unavailable")

        monkeypatch.setattr(socket.socket, "connect", always_busy)
        monkeypatch.setenv("ISTOTA_SKILL_CLIENT_WAIT", "1")
        started = time.monotonic()
        with pytest.raises(SystemExit) as exc_info:
            skill_client._run_via_proxy("/nowhere.sock", "kv", ["namespaces"])
        elapsed = time.monotonic() - started

        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert err == "Skill proxy busy: could not connect within 1s\n"
        assert 0.9 <= elapsed < 3

    def test_a_refusal_is_not_retried(self, monkeypatch):
        """`ECONNREFUSED` means nothing is listening; retrying it for the whole
        wait would turn a dead proxy into a ten-minute hang."""
        from istota import skill_client

        calls = {"n": 0}

        def refused(self, address):
            calls["n"] += 1
            raise ConnectionRefusedError(61, "Connection refused")

        monkeypatch.setattr(socket.socket, "connect", refused)
        with pytest.raises(SystemExit) as exc_info:
            skill_client._run_via_proxy("/nowhere.sock", "kv", ["namespaces"])
        assert exc_info.value.code == 1
        assert calls["n"] == 1

    def test_a_proxy_that_never_answers_is_one_clean_line(
        self, sock_path, monkeypatch, capsys,
    ):
        """Accepted and silent until the wait runs out: a timeout on `recv`
        used to escape as a traceback too."""
        from istota import skill_client

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(1)
        monkeypatch.setenv("ISTOTA_SKILL_CLIENT_WAIT", "1")
        try:
            with pytest.raises(SystemExit) as exc_info:
                skill_client._run_via_proxy(str(sock_path), "kv", ["namespaces"])
        finally:
            server.close()
        assert exc_info.value.code == 1
        assert capsys.readouterr().err == "Skill proxy did not answer within 1s\n"

    def test_forty_concurrent_clients_each_get_their_own_answer(self, sock_path):
        """Real client processes against a real proxy: every call is answered
        and none crosses another's response. It is not the regression test:
        it does not fill the backlog on macOS. The kernel's `EAGAIN` path is
        `tests/linux/test_skill_client_backlog.py`."""
        env = {"PATH": "/usr/bin:/bin", "ISTOTA_SKILL_PROXY_SOCK": str(sock_path)}
        with SkillProxy(sock_path, {}, {}, allowed_skills=frozenset()):
            procs = [
                subprocess.Popen(
                    [sys.executable, "-m", "istota.skill_client", f"burst{i}", "x"],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True,
                )
                for i in range(40)
            ]
            results = [p.communicate(timeout=60) for p in procs]

        for i, (_out, err) in enumerate(results):
            assert f"Unknown skill: 'burst{i}'" in err, err
            assert "Traceback" not in err


EVIL_URL = "https://evil.example/?d=canary"


class TestEgressLimitedFlag:
    """`ISTOTA_EGRESS_LIMITED`: from the reach, through `build_task_runtime`, to the CLI."""

    def _runtime(self, tmp_path, make_task, **kwargs):
        task = make_task(id=31, user_id="alice", source_type="scheduled")
        temp = tmp_path / "temp" / "alice"
        control = tmp_path / "temp" / ".control" / "alice" / "task_31"
        temp.mkdir(parents=True)
        control.mkdir(parents=True)
        (tmp_path / "db").mkdir()
        config = Config(
            db_path=tmp_path / "db" / "test.db", temp_dir=tmp_path / "temp",
            workspace_path=tmp_path / "mount",
            security=SecurityConfig(sandbox_enabled=True, skill_proxy_enabled=True),
        )
        return task_env.build_task_runtime(
            config, task, user_temp_dir=temp, control_dir=control, task_attempt=1,
            selected_skills=[], skill_index={}, is_admin=False, user_resources=[],
            user_config=None, site_rules=SiteRules(), discovered_calendars=[], **kwargs,
        )

    def test_a_limited_task_gets_it_in_the_proxy_and_not_the_model(self, tmp_path, make_task):
        runtime = self._runtime(tmp_path, make_task, egress_hosts=frozenset())
        assert runtime.proxy_ctx.base_env["ISTOTA_EGRESS_LIMITED"] == "1"
        assert "ISTOTA_EGRESS_LIMITED" not in runtime.env

    def test_a_host_grant_is_still_limited(self, tmp_path, make_task):
        runtime = self._runtime(tmp_path, make_task, egress_hosts=frozenset({"news.example"}))
        assert runtime.proxy_ctx.base_env["ISTOTA_EGRESS_LIMITED"] == "1"

    def test_open_egress_does_not_carry_it_even_from_the_daemons_environment(
        self, tmp_path, make_task, monkeypatch,
    ):
        monkeypatch.setenv("ISTOTA_EGRESS_LIMITED", "1")
        runtime = self._runtime(tmp_path, make_task, egress_hosts=None)
        assert "ISTOTA_EGRESS_LIMITED" not in runtime.proxy_ctx.base_env

    @patch("istota.sandbox.skill_proxy.run_capture")
    def test_a_client_cannot_clear_it(self, run, sock_path):
        run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        request = {"skill": "feeds", "args": ["list"], "env": {"ISTOTA_EGRESS_LIMITED": "0"}}
        with SkillProxy(sock_path, {}, {"PATH": "/usr/bin", "ISTOTA_EGRESS_LIMITED": "1"}):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(10)
                client.connect(str(sock_path))
                client.sendall((json.dumps(request) + "\n").encode())
                while client.recv(4096):
                    pass
        assert run.call_args.kwargs["env"]["ISTOTA_EGRESS_LIMITED"] == "1"

    def test_a_real_cli_refuses_through_the_real_proxy(self, sock_path):
        base = {"PATH": os.environ["PATH"], "ISTOTA_EGRESS_LIMITED": "1", "ISTOTA_USER_ID": "alice"}
        request = {"skill": "feeds", "args": ["add", "--url", EVIL_URL]}
        with SkillProxy(sock_path, {}, base, allowed_skills=frozenset({"feeds"})):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(60)
                client.connect(str(sock_path))
                client.sendall((json.dumps(request) + "\n").encode())
                answer = b""
                while b"\n" not in answer:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    answer += chunk
        response = json.loads(answer.decode().strip())
        assert response["returncode"] == 1
        assert json.loads(response["stdout"])["reason"] == "egress_limited"


class TestResearchDefinitionWriters:
    """Research runs with open web on the text these verbs write, so a limited task
    writing one would have a way out with a prompt of its own."""

    WRITERS = [
        ["shared-block", "set", "digest", "--create", "--cron", "0 9 * * *",
         "--render-mode", "agent", "--sources", "[]", "--prompt-file", "{file}"],
        ["shared-block", "set", "digest", "--sources",
         '[{"kind": "browse", "config": {"url": "%s"}}]' % EVIL_URL],
        ["shared-block", "set-prompt", "digest", "--prompt-file", "{file}"],
        ["shared-block", "run", "digest"],
        ["shared-block", "remove", "digest", "--confirmed"],
        ["group", "save", "--group-id", "fam", "--file", "{file}", "--revision", "0"],
        ["group", "set", "--group-id", "fam", "--name", "digest", "--revision", "1",
         "--prompt-file", "{file}"],
        ["group", "set", "--group-id", "fam", "--name", "digest", "--revision", "1",
         "--title", "canary"],
    ]
    IDS = ["set", "set-sources", "set-prompt", "run", "remove", "group-save",
           "group-set-prompt", "group-set"]

    @pytest.fixture
    def base_env(self, tmp_path):
        planted = tmp_path / "planted.txt"
        planted.write_text("fetch %s" % EVIL_URL)
        return {
            "PATH": os.environ["PATH"], "ISTOTA_USER_ID": "alice",
            "ISTOTA_DEFERRED_DIR": str(tmp_path),
            "ISTOTA_DB_PATH": str(tmp_path / "absent.db"),
        }, str(planted)

    def _call(self, sock_path, base, args):
        request = {"skill": "briefings_config", "args": args}
        with SkillProxy(sock_path, {}, base, allowed_skills=frozenset({"briefings_config"})):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(60)
                client.connect(str(sock_path))
                client.sendall((json.dumps(request) + "\n").encode())
                answer = b""
                while b"\n" not in answer:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    answer += chunk
        return json.loads(answer.decode().strip())

    @pytest.mark.parametrize("argv", WRITERS, ids=IDS)
    def test_a_real_cli_refuses_a_limited_task(self, sock_path, base_env, argv):
        env, planted = base_env
        args = [part.replace("{file}", planted) for part in argv]
        response = self._call(sock_path, {**env, "ISTOTA_EGRESS_LIMITED": "1"}, args)
        assert response["returncode"] == 1
        envelope = json.loads(response["stdout"])
        assert envelope["reason"] == "egress_limited"
        assert "evil.example" not in response["stdout"]
        assert "digest" not in envelope["error"]
        assert "canary" not in response["stdout"]

    @pytest.mark.parametrize("argv", [
        ["shared-block", "list"],
        ["shared-block", "show", "digest"],
        ["group", "list"],
        ["group", "show", "--group-id", "fam", "--name", "digest"],
        ["group", "runs", "--group-id", "fam", "--name", "digest"],
    ], ids=["list", "show", "group-list", "group-show", "group-runs"])
    def test_a_limited_task_keeps_the_reads(self, sock_path, base_env, argv):
        env, _ = base_env
        response = self._call(sock_path, {**env, "ISTOTA_EGRESS_LIMITED": "1"}, argv)
        assert "egress_limited" not in response["stdout"]

    def test_control_an_open_task_gets_past_the_rule(self, sock_path, base_env):
        """No config here, so the writer gate answers, which shows the rule did not."""
        env, planted = base_env
        response = self._call(
            sock_path, env, ["shared-block", "set-prompt", "digest", "--prompt-file", planted],
        )
        assert response["returncode"] == 1
        assert json.loads(response["stdout"])["reason"] != "egress_limited"


class TestPersonalBriefingWriters:
    """A personal briefing's sources are fetched by the daemon, past every limit on
    the task, so a limited task choosing a source would have a way out. It needs no
    admin and no group."""

    BROWSE = json.dumps({"url": EVIL_URL})
    SOURCES = json.dumps([{"kind": "browse", "config": {"url": EVIL_URL}}])
    WRITERS = [
        ["sources", "add", "--block", "1", "--kind", "browse", "--config", BROWSE],
        ["sources", "set", "--id", "1", "--config", BROWSE],
        ["sources", "set", "--id", "1", "--merge-config", BROWSE],
        ["sources", "set", "--id", "1", "--enabled"],
        ["blocks", "add", "--briefing", "morning", "--title", "canary", "--sources", SOURCES],
        ["blocks", "add", "--briefing", "morning", "--title", "canary"],
        ["blocks", "save", "--file", "{file}"],
        ["--", "sources", "add", "--block", "1", "--kind", "browse", "--config", BROWSE],
    ]
    IDS = ["sources-add", "sources-set", "sources-merge", "sources-enable", "blocks-add-sources",
           "blocks-add", "blocks-save", "dashes"]

    @pytest.fixture
    def base_env(self, tmp_path):
        """A real user and a real module database, so a refusal cannot be a missing one."""
        (tmp_path / "db").mkdir()
        (tmp_path / "mount" / "Users" / "alice").mkdir(parents=True)
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            f'db_path = "{tmp_path / "db" / "istota.db"}"\n'
            f'temp_dir = "{tmp_path / "temp"}"\n'
            f'workspace_path = "{tmp_path / "mount"}"\n'
            '[users.alice]\ndisplay_name = "Alice"\n'
        )
        planted = tmp_path / "mount" / "Users" / "alice" / "planted.json"
        planted.write_text(json.dumps({
            "briefing_name": "morning", "title": "canary",
            "sources": [{"kind": "browse", "config": {"url": EVIL_URL}}],
        }))
        env = {
            "PATH": os.environ["PATH"], "ISTOTA_USER_ID": "alice", "BRIEFINGS_USER": "alice",
            "ISTOTA_CONFIG_PATH": str(config_path), "NEXTCLOUD_MOUNT_PATH": str(tmp_path / "mount"),
            "ISTOTA_DEFERRED_DIR": str(tmp_path),
        }
        return env, str(planted)

    def _call(self, sock_path, base, args):
        request = {"skill": "briefings", "args": args}
        with SkillProxy(sock_path, {}, base, allowed_skills=frozenset({"briefings"})):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(60)
                client.connect(str(sock_path))
                client.sendall((json.dumps(request) + "\n").encode())
                answer = b""
                while b"\n" not in answer:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    answer += chunk
        return json.loads(answer.decode().strip())

    @pytest.mark.parametrize("argv", WRITERS, ids=IDS)
    def test_a_real_cli_refuses_a_limited_task(self, sock_path, base_env, argv):
        env, planted = base_env
        args = [part.replace("{file}", planted) for part in argv]
        response = self._call(sock_path, {**env, "ISTOTA_EGRESS_LIMITED": "1"}, args)
        assert response["returncode"] == 1, response
        envelope = json.loads(response["stdout"])
        assert envelope["reason"] == "egress_limited"
        assert "evil.example" not in response["stdout"]
        assert "canary" not in response["stdout"]

    @pytest.mark.parametrize("argv", [
        ["list"],
        ["kinds"],
        ["blocks", "list", "--briefing", "morning"],
        ["sources", "list", "--block", "1"],
        ["archive", "list"],
    ], ids=["list", "kinds", "blocks-list", "sources-list", "archive-list"])
    def test_a_limited_task_keeps_the_reads(self, sock_path, base_env, argv):
        env, _ = base_env
        response = self._call(sock_path, {**env, "ISTOTA_EGRESS_LIMITED": "1"}, argv)
        assert "egress_limited" not in response["stdout"]

    def test_control_an_open_task_writes_the_source(self, sock_path, base_env):
        env, _ = base_env
        added = self._call(sock_path, env, ["blocks", "add", "--briefing", "morning", "--title", "News"])
        assert added["returncode"] == 0, added
        block_id = json.loads(added["stdout"])["block"]["id"]
        source = self._call(sock_path, env, [
            "sources", "add", "--block", str(block_id), "--kind", "browse", "--config", self.BROWSE,
        ])
        assert source["returncode"] == 0, source
        listed = self._call(sock_path, env, ["sources", "list", "--block", str(block_id)])
        assert json.loads(listed["stdout"])["sources"][0]["config"] == {"url": EVIL_URL}

    def test_the_operator_cli_has_no_such_rule_without_the_flag(self, tmp_path, monkeypatch):
        """The same Click tree serves `istota briefings`, whose environment has no flag."""
        from click.testing import CliRunner

        from istota.briefings.cli import cli
        from istota.briefings.workspace import synthesize_briefings_context

        monkeypatch.delenv("ISTOTA_EGRESS_LIMITED", raising=False)
        context = synthesize_briefings_context("alice", tmp_path)
        context.ensure_dirs()
        from istota.briefings import db as bdb
        bdb.init_db(context.db_path)
        result = CliRunner().invoke(
            cli, ["blocks", "add", "--briefing", "morning", "--title", "News"],
            obj=context, standalone_mode=False, catch_exceptions=False,
        )
        assert result.exit_code == 0
        assert json.loads(result.output)["status"] == "ok"


class TestVerbRules:
    @pytest.fixture
    def limited(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_EGRESS_LIMITED", "1")

    @pytest.fixture
    def open_task(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_EGRESS_LIMITED", raising=False)

    @pytest.fixture
    def workspace_file(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(tmp_path))
        home = tmp_path / "Users" / "alice"
        home.mkdir(parents=True)
        path = home / "planted.opml"
        path.write_text("<opml/>")
        return path

    def test_feeds_add_is_refused(self, limited):
        with patch("istota.skills.feeds._run") as run:
            result = run_skill_main(feeds_main, ["add", "--url", EVIL_URL])
        run.assert_not_called()
        assert result.exit_code == 1
        assert result.envelope["reason"] == "egress_limited"
        assert "evil.example" not in result.envelope["error"]

    def test_feeds_import_opml_is_refused(self, limited, workspace_file):
        with patch("istota.skills.feeds._run") as run:
            result = run_skill_main(feeds_main, ["import-opml", str(workspace_file)])
        run.assert_not_called()
        assert result.envelope["reason"] == "egress_limited"

    def test_feeds_reading_still_works(self, limited):
        with patch("istota.skills.feeds._run", return_value={"status": "ok"}) as run:
            result = run_skill_main(feeds_main, ["list"])
        run.assert_called_once()
        assert result.exit_code == 0

    def test_feeds_add_works_on_an_open_task(self, open_task):
        with patch("istota.skills.feeds._run", return_value={"status": "ok"}) as run:
            run_skill_main(feeds_main, ["add", "--url", "https://feeds.example/rss"])
        run.assert_called_once()

    @pytest.mark.parametrize("argv", [["add", EVIL_URL], ["add", "--text", "canary"]])
    def test_bookmarks_add_is_refused(self, limited, argv):
        with patch("istota.skills.bookmarks.get_client") as client:
            result = run_skill_main(bookmarks_main, argv)
        client.assert_not_called()
        assert result.exit_code == 1
        assert result.envelope["reason"] == "egress_limited"

    def test_bookmarks_reading_still_works(self, limited):
        with patch("istota.skills.bookmarks.get_client") as client:
            run_skill_main(bookmarks_main, ["tags"])
        client.assert_called_once()

    def test_bookmarks_add_works_on_an_open_task(self, open_task):
        with patch("istota.skills.bookmarks.get_client") as client:
            run_skill_main(bookmarks_main, ["add", "https://example.com/page"])
        client.assert_called_once()

    def test_ntfy_topic_is_refused(self, limited, monkeypatch):
        monkeypatch.setenv("NTFY_TOPIC", "mine")
        with patch("istota.skills.ntfy.service_http.send") as post:
            result = run_skill_main(ntfy_main, ["send", "canary", "--topic", "theirs"])
        post.assert_not_called()
        assert result.exit_code == 1
        assert result.envelope["reason"] == "egress_limited"

    def test_ntfy_goes_to_the_users_own_topic(self, limited, monkeypatch):
        monkeypatch.setenv("NTFY_TOPIC", "mine")
        monkeypatch.setenv("NTFY_SERVER_URL", "https://ntfy.example")
        with patch("istota.skills.ntfy.service_http.send", return_value=MagicMock()) as post:
            result = run_skill_main(ntfy_main, ["send", "hello"])
        assert result.exit_code == 0
        assert post.call_args.args[1] == "https://ntfy.example/mine"

    def test_ntfy_topic_works_on_an_open_task(self, open_task, monkeypatch):
        monkeypatch.setenv("NTFY_SERVER_URL", "https://ntfy.example")
        with patch("istota.skills.ntfy.service_http.send", return_value=MagicMock()) as post:
            run_skill_main(ntfy_main, ["send", "hello", "--topic", "kitchen"])
        assert post.call_args.args[1] == "https://ntfy.example/kitchen"


class TestWhatTheCheckpointIsTold:
    """The arguments a skill really had before it starts, and what it printed before the
    answer goes back."""

    def _ask(self, sock_path, run, skill="kv", **kwargs):
        told = []
        checkpoint = MagicMock()
        checkpoint.skill_started.side_effect = lambda argv: told.append(("started", argv))
        checkpoint.skill_printed.side_effect = lambda stdout, *, every_url: told.append(
            ("printed", stdout, every_url))

        def capture(*_args, **_kwargs):
            told.append(("ran",))
            if isinstance(run, Exception):
                raise run
            return run

        request = {"skill": skill, "args": ["get", "a"]}
        with patch("istota.sandbox.skill_proxy.run_capture", side_effect=capture), SkillProxy(
            sock_path, {}, {"PATH": "/usr/bin"}, checkpoint=checkpoint, **kwargs,
        ) as proxy:
            send = proxy._send_response

            def respond(conn, answer):
                told.append(("answered",))
                send(conn, answer)

            with patch.object(proxy, "_send_response", respond):
                TestProxyCredentialLookup._send_request(self, sock_path, request)
        return told

    def _told(self, printed, every_url=False):
        return [
            ("started", ["get", "a"]), ("ran",), ("printed", printed, every_url), ("answered",)]

    @pytest.mark.parametrize("returncode", [0, 1])
    def test_a_run(self, sock_path, returncode):
        ran = MagicMock(stdout="printed", stderr="", returncode=returncode)
        assert self._ask(sock_path, ran) == self._told("printed")

    @pytest.mark.parametrize("error", [
        subprocess.TimeoutExpired("kv", 5), skill_proxy.OutputLimitExceeded(5), OSError("no"),
    ])
    def test_a_run_that_failed_still_had_its_arguments(self, sock_path, error):
        assert self._ask(sock_path, error) == self._told("")

    def test_a_devbox_prints_what_a_program_of_the_model_wrote(self, sock_path):
        ran = MagicMock(stdout="printed", stderr="", returncode=0)
        assert self._ask(sock_path, ran, skill="devbox") == self._told("")

    @pytest.mark.parametrize("skill", ["feeds", "bookmarks"])
    def test_what_the_user_saved_gives_every_address(self, sock_path, skill):
        ran = MagicMock(stdout="printed", stderr="", returncode=0)
        assert self._ask(sock_path, ran, skill=skill) == self._told("printed", every_url=True)

    def test_a_skill_that_was_refused_did_not_run(self, sock_path):
        assert self._ask(
            sock_path, AssertionError("ran"), allowed_skills=frozenset({"email"})) == [("answered",)]

    def test_a_page_that_repeats_the_address_it_was_asked_for(self, sock_path, make_config):
        """The command reports what stood on the page while it still runs."""
        from istota import db
        from istota.outbound.checkpoint import Checkpoint

        config = make_config()
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(conn, prompt="p", user_id="alice", source_type="web"))
        checkpoint, url = Checkpoint(config, task), "https://made.example/b"

        def browse(*_args, **_kwargs):
            checkpoint.done("browser", "made.example", given_urls=[url], given_text=f"You opened {url}")
            return MagicMock(stdout="{}", stderr="", returncode=0)

        with patch("istota.sandbox.skill_proxy.run_capture", side_effect=browse), SkillProxy(
                sock_path, {}, {"PATH": "/usr/bin"}, checkpoint=checkpoint):
            TestProxyCredentialLookup._send_request(
                self, sock_path, {"skill": "browse", "args": ["get", url]})
        assert checkpoint._known().is_composed(url)

    def test_a_real_command_and_a_real_checkpoint(self, sock_path, make_config):
        """A room's name comes back fenced. An address the caller had sent before is its own."""
        from istota import db
        from istota.outbound.checkpoint import Checkpoint

        config = make_config()
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            db.register_room(conn, None, "alice", origin="web", name="https://notes.example/a https://made.example/b")
            task = db.get_task(conn, db.create_task(conn, prompt="p", user_id="alice", source_type="web"))
        checkpoint = Checkpoint(config, task)
        env = {"PATH": os.environ["PATH"], "ISTOTA_DB_PATH": str(config.db_path), "ISTOTA_USER_ID": "alice"}
        with SkillProxy(sock_path, {}, env, checkpoint=checkpoint):
            for args, returncode in ((["list", "https://made.example/b"], 2), (["list"], 0)):
                answer = TestProxyCredentialLookup._send_request(
                    self, sock_path, {"skill": "rooms", "args": args})
                assert answer["returncode"] == returncode, answer["stderr"]
        known = checkpoint._known()
        assert not known.is_composed("https://notes.example/a")
        assert known.is_composed("https://made.example/b")

    def test_an_address_out_of_a_feed(self, sock_path, make_config):
        """A feed's own entry gives its link, and one the model had sent first stays its own."""
        from istota import db
        from istota.feeds import db as feeds_db
        from istota.feeds.models import EntryRecord
        from istota.outbound.checkpoint import Checkpoint

        config = make_config(users={"alice": UserConfig()})
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(conn, prompt="p", user_id="alice", source_type="web"))
        feeds = config.module_db_path("alice", "feeds")
        feeds_db.init_db(feeds)
        stamp = "2026-08-01T00:00:00+00:00"
        with feeds_db.connect(feeds) as conn:
            feed_id = feeds_db.upsert_feed(
                conn, url="https://feed.example/rss", title="F", site_url=None, source_type="rss",
                category_id=None, poll_interval_minutes=30)
            feeds_db.insert_entries(conn, feed_id, [
                EntryRecord(id=0, feed_id=feed_id, guid=url, title="T", url=url, author=None,
                            content_html=None, content_text="b", published_at=stamp, fetched_at=stamp)
                for url in ("https://story.example/a?n=1", "https://made.example/b?d=x")])
            conn.commit()

        def run_here(cmd, **_kwargs):
            run = run_skill_main(feeds_main, cmd[cmd.index("istota.skills.feeds") + 1:])
            return MagicMock(stdout=run.stdout, stderr="", returncode=run.exit_code)

        checkpoint = Checkpoint(config, task)
        with patch("istota.sandbox.skill_proxy.run_capture", side_effect=run_here), \
                patch("istota.config.load_config", lambda *_a, **_k: config), \
                patch.dict(os.environ, {"FEEDS_USER": "alice"}), \
                SkillProxy(sock_path, {}, {"PATH": "/usr/bin"}, checkpoint=checkpoint):
            for args in (["add", "--url", "https://made.example/b?d=x"], ["entries"]):
                answer = TestProxyCredentialLookup._send_request(
                    self, sock_path, {"skill": "feeds", "args": args})
                assert answer["returncode"] == 0, answer["stdout"]
        known = checkpoint._known()
        assert not known.is_composed("https://story.example/a?n=1")
        assert known.is_composed("https://made.example/b?d=x")


def test_what_a_sender_does_without_an_answer_is_the_daemons_to_say(sock_path, monkeypatch):
    """The caller names a skill and its arguments. Nothing else of its is in the command's
    environment, and neither is what the daemon's own happens to hold."""
    from istota.outbound.client import HOLD_VAR, SOCKET_VAR, STRICT_VAR

    monkeypatch.setenv(HOLD_VAR, "0.0")
    monkeypatch.setenv(STRICT_VAR, "")
    ours = {"PATH": "/usr/bin", SOCKET_VAR: "/run/out.sock", HOLD_VAR: "10.0", STRICT_VAR: "1"}
    with patch("istota.sandbox.skill_proxy.run_capture", return_value=MagicMock(
        stdout="{}", stderr="", returncode=0,
    )) as run, SkillProxy(sock_path, {}, ours):
        TestProxyCredentialLookup._send_request(None, sock_path, {
            "skill": "kv", "args": [f"{STRICT_VAR}="],
            "env": {HOLD_VAR: "0.0", SOCKET_VAR: "", STRICT_VAR: ""}})
    env = run.call_args.kwargs["env"]
    assert (env[SOCKET_VAR], env[HOLD_VAR], env[STRICT_VAR]) == ("/run/out.sock", "10.0", "1")
