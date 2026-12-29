"""A real Forgejo, with the project and the accounts a scenario works against.

Real rather than a stub like `gitlab.py`, because what goes wrong is how `tea`
reads this server's answers, and a stub would answer as we read the API.
`compose/forgejo.yml` runs it. The daemon reaches it as `forgejo`, on https,
since an account is https only.

The accounts and tokens are made once per stack with the server's own command
line. `reset` replaces the project, and with it every branch, pull request, issue
and commit status.
"""

from __future__ import annotations

import base64
import json
import secrets
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import certs
from ..httpstub import LOOPBACK
from .gitlab import CONTAINER_REPOS_DIR, DEVELOPER_CONFIG, FORGE_PROJECT

SERVICE_NAME = "forgejo"
CONTAINER_PORT = 3000

#: The administrator the harness acts as, and a reviewer a pull request can name.
ADMIN = "forge-admin"

#: What the connect form tells a user to choose.
TOKEN_SCOPES = "write:repository,write:issue"

NETWORK_TIMEOUT = 30.0


class ForgejoError(RuntimeError):
    """The server refused a request of the harness."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class ForgejoService:
    """`Service` over the server the profile's overlay runs."""

    name = SERVICE_NAME

    #: As on the GitLab stub: where the daemon clones to.
    container_state_paths: tuple[str, ...] = (CONTAINER_REPOS_DIR,)

    def __init__(self, cert_file: Path, key_file: Path, *, project: str = FORGE_PROJECT) -> None:
        self.cert_file = cert_file
        self.key_file = key_file
        self.project = project
        self.owner, self.project_name = project.split("/")
        #: Label to token, all of them the server's. `Stack._scrub` reads it.
        self.credentials: dict[str, str] = {}
        self._port: int | None = None

    @property
    def container_url(self) -> str:
        return f"https://{SERVICE_NAME}:{CONTAINER_PORT}"

    @property
    def token(self) -> str:
        """The account's token, with the scopes the connect form names."""
        return self.credentials["account"]

    @property
    def wide_token(self) -> str:
        """Another of the same account, which may also delete the project.

        Forgejo refuses that to `token`, so a scenario about the wrapper's own
        refusal would prove nothing with it.
        """
        return self.credentials["wide account"]

    def config(self) -> dict:
        """The developer skill on, and the operator's `gitea_url`.

        No token, since a file cannot name one: a scenario saves the account.
        """
        return {"developer": {**DEVELOPER_CONFIG, "gitea_url": self.container_url}}

    def compose_env(self) -> dict[str, str]:
        return {
            "ISTOTA_TESTBED_FORGE_CERT": str(self.cert_file),
            "ISTOTA_TESTBED_FORGEJO_KEY": str(self.key_file),
        }

    def bind_stack(self, stack) -> None:
        """Learn the published port, and make the accounts and the project."""
        self._port = stack.published_port(SERVICE_NAME, CONTAINER_PORT)

        def admin(*argv: str) -> str:
            result = stack.exec(["forgejo", "admin", "user", *argv], service=SERVICE_NAME)
            if result.returncode != 0:
                # Not stdout, which can hold a password or a token.
                raise ForgejoError(f"forgejo admin user {argv[0]} exited {result.returncode}: {result.stderr}")
            return result.stdout.strip()

        for user, flags in ((ADMIN, ["--admin"]), (self.owner, [])):
            admin("create", "--username", user, "--email", f"{user}@example.com",
                  "--random-password", "--must-change-password=false", *flags)
        for label, user, scopes in (
            ("admin", ADMIN, "all"),
            ("account", self.owner, TOKEN_SCOPES),
            ("wide account", self.owner, f"{TOKEN_SCOPES},write:user"),
        ):
            self.credentials[label] = admin(
                "generate-access-token", "--username", user, "--token-name", secrets.token_hex(4),
                "--scopes", scopes, "--raw")
        self.reset()

    def api(self, method: str, path: str, body: dict | None = None, *, token: str = ""):
        """One API call as the administrator, or with `token`. Raises on any refusal."""
        if self._port is None:
            raise ForgejoError("Forgejo has no published port yet; StackPool binds it once the stack is up")
        request = urllib.request.Request(
            f"https://{LOOPBACK}:{self._port}/api/v1{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"token {token or self.credentials['admin']}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        context = ssl.create_default_context(cafile=str(self.cert_file))
        try:
            with urllib.request.urlopen(request, context=context, timeout=NETWORK_TIMEOUT) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as error:
            said = error.read(500).decode("utf-8", "replace")
            raise ForgejoError(f"{method} {path} answered {error.code}: {said}", error.code) from None

    def repo(self, method: str, path: str = "", body: dict | None = None, *, token: str = ""):
        """`api`, below the project."""
        return self.api(method, f"/repos/{self.project}{path}", body, token=token)

    def commit_file(self, path: str, text: str, *, branch: str = "main") -> None:
        """Commit a file to `branch`, which is cut from `main` if it is new."""
        body = {"content": base64.b64encode(text.encode()).decode(), "message": f"Add {path}", "branch": "main"}
        if branch != "main":
            body["new_branch"] = branch
        self.repo("POST", f"/contents/{path}", body)

    def wait_for_run(self, sha: str, *, timeout: float = 30.0) -> tuple[int, dict]:
        """The Actions run for a commit and its first job, once the server has made them.

        It does so from a queue, a moment after the commit.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for made in self.repo("GET", "/actions/runs")["workflow_runs"]:
                jobs = self.repo("GET", f"/actions/runs/{made['id']}/jobs")
                if made["commit_sha"] == sha and jobs:
                    return made["id"], jobs[0]
            time.sleep(0.2)
        raise ForgejoError(f"no Actions run for {sha[:8]} within {timeout:.0f}s")

    def reset(self) -> None:
        """Replace the project. A no-op before the stack is up."""
        if self._port is None:
            return
        try:
            self.repo("DELETE")
        except ForgejoError as error:
            if error.status != 404:
                raise
        # Private, so that a clone that works is one that carried the token.
        self.api("POST", f"/admin/users/{self.owner}/repos", {
            "name": self.project_name, "private": True, "auto_init": True, "default_branch": "main",
        })
        self.repo("PUT", f"/collaborators/{ADMIN}", {"permission": "write"})

    def describe(self) -> str:
        """The project's branches and pull requests, for `Stack.diagnostics`."""
        if self._port is None:
            return "  no published port (the stack never came up)"
        try:
            branches = [branch["name"] for branch in self.repo("GET", "/branches")]
            pulls = [
                f"#{pull['number']} {pull['head']['ref']} -> {pull['base']['ref']} {pull['state']}"
                f" merged={pull['merged']}" for pull in self.repo("GET", "/pulls?state=all")
            ]
        except Exception as error:  # noqa: BLE001 - a diagnostic never raises
            return f"  unreadable ({type(error).__name__}: {error})"
        return f"  branches: {branches}\n  pull requests: {pulls}"

    def close(self) -> None:
        """Nothing to release: compose owns the container."""
        self._port = None


def serve(cert_dir: Path) -> ForgejoService:
    """Make the certificate the overlay binds. Starts nothing."""
    cert_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cert_file, key_file = certs.generate_self_signed(
        cert_dir, sans=(SERVICE_NAME, "localhost", LOOPBACK))
    # The server is uid 1000 in its container and reads the key through a bind
    # mount. The directory is what keeps it from other accounts here.
    cert_dir.chmod(0o700)
    key_file.chmod(0o644)
    return ForgejoService(cert_file, key_file)
