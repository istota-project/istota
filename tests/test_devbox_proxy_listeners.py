"""The credential proxy's identity is the listener, fixed when it is bound.

The one deployment shape runs the proxy inside the istota container, which has
no Docker socket and no host PID namespace, so the `docker inspect` plus cgroup
comparison the bare-metal proxy made on every connection cannot work there.
What replaces it is placement: user U's socket lives in the volume
`devbox-cred-U`, which only U's devbox and the istota container mount, and no
task sandbox binds any credential socket directory. So a listener answers as
the user it was bound for, whoever connects, and never as anyone else.

These tests connect from the test process itself, a peer in no container at
all. Under the old check every one of them was refused `forbidden`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import stat
import tempfile
import threading
import time
from pathlib import Path

import pytest

from istota import db, permissions
from istota.config import Config, DevboxConfig, DeveloperConfig, load_config
from istota.credentials import forge_accounts
from istota.devbox import proxy
from istota.sandbox.developer_scope import Owner


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)


def _config(
    sock_dir: Path, users: list[str], *, forge_users: list[str] | None = None, **developer,
) -> Config:
    return Config(
        db_path=sock_dir / "istota.db",
        developer=DeveloperConfig(devbox_proxy_socket_dir=str(sock_dir), **developer),
        devbox=DevboxConfig(enabled=True, users=list(users), forge_users=list(forge_users or [])),
    )


def _connect(config, user, forge, token, url=None):
    """A stored account, written past the checks and the DNS lookup of a save."""
    account = {"url": url or f"https://{forge}.com", "token": token}
    if not config.db_path.exists():
        db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        forge_accounts._write(conn, Owner("user", user), forge, account, user)


def _disconnect(config, user, forge):
    with db.get_db(config.db_path) as conn:
        forge_accounts.delete_account(conn, config, Owner("user", user), forge, actor=user)


@pytest.fixture
def sock_dir():
    # Under /tmp, not pytest's tmp_path: a macOS tmp_path is long enough to
    # push a socket path past sun_path's 104 bytes.
    with tempfile.TemporaryDirectory(prefix="dbcred_", dir="/tmp") as directory:
        yield Path(directory)


async def _ask(path: Path, payload: dict) -> dict:
    reader, writer = await asyncio.open_unix_connection(str(path))
    try:
        writer.write((json.dumps(payload) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=5)
        return json.loads(line)
    finally:
        writer.close()


async def _wait_for(path: Path) -> None:
    for _ in range(200):
        if path.exists():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{path} never appeared")


class TestTheSingleUserListener:
    """The `--user` entry point the bare-metal unit still runs."""

    async def test_a_peer_outside_any_container_is_served_as_the_listeners_user(
        self, sock_dir
    ):
        path = sock_dir / "alice" / "sock"
        server = asyncio.create_task(
            proxy.serve("alice", _config(sock_dir, ["alice"]), socket_path=path)
        )
        try:
            await _wait_for(path)
            reply = await _ask(path, {"action": "ping"})
            assert reply.get("ok") is True, reply
            assert reply["user_id"] == "alice"
        finally:
            server.cancel()
            with pytest.raises(asyncio.CancelledError):
                await server

    async def test_a_claimed_user_in_the_request_changes_nothing(self, sock_dir):
        path = sock_dir / "alice" / "sock"
        server = asyncio.create_task(
            proxy.serve("alice", _config(sock_dir, ["alice"]), socket_path=path)
        )
        try:
            await _wait_for(path)
            reply = await _ask(path, {"action": "ping", "user_id": "bob"})
            assert reply["user_id"] == "alice"
        finally:
            server.cancel()
            with pytest.raises(asyncio.CancelledError):
                await server


class TestOneListenerPerUser:
    """`start_listeners`: what the daemon runs in the istota container."""

    async def test_each_configured_user_gets_a_socket_that_answers_as_them(
        self, sock_dir
    ):
        listeners = await proxy.start_listeners(_config(sock_dir, ["alice", "bob"]))
        try:
            for user in ("alice", "bob"):
                path = sock_dir / user / "sock"
                assert path.exists(), f"no listener for {user}"
                reply = await _ask(path, {"action": "ping"})
                assert reply["user_id"] == user, reply
        finally:
            await proxy.stop_listeners(listeners)

    async def test_a_user_not_listed_gets_no_socket(self, sock_dir):
        listeners = await proxy.start_listeners(_config(sock_dir, ["alice"]))
        try:
            assert (sock_dir / "alice" / "sock").exists()
            assert not (sock_dir / "bob").exists()
        finally:
            await proxy.stop_listeners(listeners)

    async def test_the_socket_is_not_world_reachable(self, sock_dir):
        listeners = await proxy.start_listeners(_config(sock_dir, ["alice"]))
        try:
            mode = stat.S_IMODE((sock_dir / "alice" / "sock").stat().st_mode)
            assert mode & 0o007 == 0, oct(mode)
            parent = stat.S_IMODE((sock_dir / "alice").stat().st_mode)
            assert parent & 0o007 == 0, oct(parent)
        finally:
            await proxy.stop_listeners(listeners)

    async def test_stopping_removes_every_socket(self, sock_dir):
        listeners = await proxy.start_listeners(_config(sock_dir, ["alice", "bob"]))
        await proxy.stop_listeners(listeners)
        assert not (sock_dir / "alice" / "sock").exists()
        assert not (sock_dir / "bob" / "sock").exists()

    async def test_a_user_id_that_would_leave_the_socket_directory_is_refused(
        self, sock_dir
    ):
        listeners = await proxy.start_listeners(
            _config(sock_dir, ["alice", "../escape", ""])
        )
        try:
            assert (sock_dir / "alice" / "sock").exists()
            assert not (sock_dir.parent / "escape").exists()
            assert [listener.user_id for listener in listeners] == ["alice"]
        finally:
            await proxy.stop_listeners(listeners)

    async def test_a_devbox_gets_no_forge_credential_by_default(self, sock_dir):
        """A hand-written socket request is what a build script would send (#887)."""
        listeners = await proxy.start_listeners(
            _config(sock_dir, ["alice"], github_token="gh-operator", gitlab_token="gl-operator")
        )
        sock = sock_dir / "alice" / "sock"
        try:
            for provider in ("github", "gitlab", "gitea"):
                reply = await _ask(sock, {"action": "forge_token", "provider": provider})
                assert reply["ok"] is False
                assert reply["error"] == "forge_not_granted"
                assert "forge_users" in reply["message"]
                assert "token" not in reply
            reply = await _ask(
                sock,
                {"action": "git_credential", "op": "get",
                 "input": "protocol=https\nhost=github.com\n\n"},
            )
            assert reply["error"] == "forge_not_granted"
            assert "gh-operator" not in json.dumps(reply)
            ping = await _ask(sock, {"action": "ping"})
            assert ping["providers"] == []
        finally:
            await proxy.stop_listeners(listeners)

    async def test_an_unlisted_users_own_account_stays_out_of_their_devbox(self, sock_dir):
        config = _config(sock_dir, ["alice", "bob"], forge_users=["alice"], github_token="gh-operator")
        for user in ("alice", "bob"):
            _connect(config, user, "github", f"{user}-token")
        listeners = await proxy.start_listeners(config)
        try:
            alice = await _ask(sock_dir / "alice" / "sock", GITHUB)
            assert (alice["ok"], alice["token"]) == (True, "alice-token")
            bob = await _ask(sock_dir / "bob" / "sock", GITHUB)
            assert (bob["ok"], bob["error"]) == (False, "forge_not_granted")
        finally:
            await proxy.stop_listeners(listeners)

    def test_the_config_loader_reads_forge_users(self, tmp_path):
        toml = tmp_path / "config.toml"
        toml.write_text('[devbox]\nenabled = true\nusers = ["alice", "bob"]\nforge_users = ["bob"]\n')
        assert load_config(toml).devbox.forge_users == ["bob"]
        assert DevboxConfig().forge_users == []


GITHUB = {"action": "forge_token", "provider": "github"}
GITLAB = {"action": "forge_token", "provider": "gitlab"}
GITEA = {"action": "forge_token", "provider": "gitea"}


def _credential(host):
    return {"action": "git_credential", "op": "get", "input": f"protocol=https\nhost={host}\n\n"}


@pytest.fixture
async def alice(sock_dir):
    """alice, in `forge_users`: her config and a function that asks her listener."""
    config = _config(
        sock_dir, ["alice"], forge_users=["alice"], gitlab_token="gl-operator",
        gitlab_url="https://git.operator.example", github_token="gh-operator",
    )
    listeners = await proxy.start_listeners(config)

    async def ask(request):
        return await _ask(sock_dir / "alice" / "sock", request)

    yield config, ask
    await proxy.stop_listeners(listeners)


class TestTheUsersOwnAccount:
    """A listed user's devbox has that user's accounts, read for each connection."""

    async def test_no_account_is_no_token_and_never_the_operators(self, alice):
        config, ask = alice
        db.init_db(config.db_path)
        # `git.shared.example` is the operator's address for the forge with no account.
        config.developer.gitea_url = "https://git.shared.example"
        hosts = ("github.com", "git.operator.example", "git.shared.example")
        for request in (GITHUB, GITLAB, GITEA, *map(_credential, hosts)):
            reply = await ask(request)
            assert (reply["ok"], reply["error"]) == (False, "no_token")
            assert "operator" not in reply["message"]
            assert "Settings > Connections" in reply["message"]
        assert (await ask({"action": "ping"}))["providers"] == []

    @pytest.mark.parametrize("request_for", [GITLAB, GITEA], ids=["gitlab", "gitea"])
    async def test_the_token_comes_with_the_accounts_own_address(self, alice, request_for):
        config, ask = alice
        _connect(config, "alice", request_for["provider"], "alice-token", "https://git.alice.example:8443")
        reply = await ask(request_for)
        assert (reply["token"], reply["url"]) == ("alice-token", "https://git.alice.example:8443")
        assert "password=alice-token\n" in (await ask(_credential("git.alice.example:8443")))["stdout"]
        refused = await ask(_credential("git.operator.example"))
        assert (refused["ok"], refused["error"]) == (False, "no_token")

    async def test_it_needs_neither_admin_nor_the_develop_permission(self, alice):
        config, ask = alice
        config.admin_users = {"somebody-else"}
        _connect(config, "alice", "github", "alice-token")
        assert not config.is_admin("alice")
        assert (await ask(GITHUB))["token"] == "alice-token"

    async def test_a_change_needs_no_restart(self, alice):
        config, ask = alice
        _connect(config, "alice", "github", "first")
        assert (await ask(GITHUB))["token"] == "first"
        _connect(config, "alice", "github", "second")
        assert (await ask(GITHUB))["token"] == "second"
        _disconnect(config, "alice", "github")
        assert (await ask(GITHUB))["error"] == "no_token"

    async def test_another_users_account_is_not_theirs(self, alice):
        config, ask = alice
        _connect(config, "bob", "github", "bob-token")
        assert (await ask(GITHUB))["error"] == "no_token"

    @pytest.mark.parametrize("damage", ["row", "table", "file"])
    async def test_what_cannot_be_read_is_no_token_and_one_line(self, alice, caplog, damage):
        config, ask = alice
        _connect(config, "alice", "github", "alice-token")
        if damage == "file":
            config.db_path.write_bytes(b"not a database, " * 400)
        else:
            with db.get_db(config.db_path) as conn:
                conn.execute("UPDATE forge_accounts SET sealed = 'spoiled'" if damage == "row"
                             else "DROP TABLE forge_accounts")
        with caplog.at_level(logging.WARNING):
            assert (await ask(GITHUB))["error"] == "no_token"
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 1 and "alice" in lines[0]
        assert "alice-token" not in caplog.text and "spoiled" not in caplog.text
        assert (await ask({"action": "ping"}))["ok"] is True

    async def test_a_read_that_hangs_gives_its_connections_back(self, alice, monkeypatch, caplog):
        config, ask = alice
        _connect(config, "alice", "github", "alice-token")
        release = threading.Event()
        real = proxy.build_context
        monkeypatch.setattr(proxy, "build_context", lambda *args: release.wait(20) and real(*args))
        monkeypatch.setattr(proxy, "CONTEXT_TIMEOUT_SECONDS", 0.2)
        try:
            started = time.monotonic()
            replies = await asyncio.gather(*(ask(GITHUB) for _ in range(10)))
            assert time.monotonic() - started < 3
            assert {reply["error"] for reply in replies} == {"no_token"}
            assert "alice-token" not in caplog.text
        finally:
            release.set()
        monkeypatch.setattr(proxy, "build_context", real)
        assert (await ask(GITHUB))["token"] == "alice-token"

    async def test_the_start_names_who_may_have_one_and_reads_nothing(self, sock_dir, caplog, monkeypatch):
        monkeypatch.setattr(proxy, "build_context", lambda *args: pytest.fail("read at start"))
        with caplog.at_level(logging.INFO, logger="istota.devbox.proxy"):
            listeners = await proxy.start_listeners(
                _config(sock_dir, ["alice", "bob"], forge_users=["alice"]))
            await proxy.stop_listeners(listeners)
        lines = [r.getMessage() for r in caplog.records if "listening" in r.getMessage()]
        assert ["forge_accounts=own" in line for line in lines] == [True, False]

    async def test_the_single_user_entry_point_reads_them_too(self, sock_dir):
        config = _config(sock_dir, [], forge_users=["alice"])
        path = sock_dir / "alice" / "sock"
        server = asyncio.create_task(proxy.serve("alice", config, socket_path=path))
        try:
            await _wait_for(path)
            _connect(config, "alice", "github", "alice-token")
            assert (await _ask(path, GITHUB))["token"] == "alice-token"
        finally:
            server.cancel()
            with pytest.raises(asyncio.CancelledError):
                await server


IDENTITY = {"action": "commit_identity"}


class TestTheCommitIdentity:
    """The name and email for commits, for whoever a task of theirs would give them to."""

    @pytest.fixture
    async def box(self, sock_dir):
        """alice is no admin, may develop and has no forge grant. bob has all of hers too."""
        config = _config(sock_dir, ["alice", "bob"], enabled=True, repos_dir=str(sock_dir / "repos"))
        config.admin_users = {"somebody-else"}
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            for user in ("alice", "bob"):
                permissions.grant(conn, "user", user, "develop", by="somebody-else")
                forge_accounts.save_identity(
                    conn, Owner("user", user), f"{user} O'Neil", f"{user}@example.com", actor=user)
        listeners = await proxy.start_listeners(config)

        async def ask(user="alice", /, **fields):
            reply = await _ask(sock_dir / user / "sock", IDENTITY | fields)
            assert reply.pop("ok") is True, reply
            return reply

        yield config, ask
        await proxy.stop_listeners(listeners)

    async def test_it_is_the_sockets_own_user_without_a_forge_grant(self, box, monkeypatch, caplog):
        _, ask = box
        monkeypatch.setattr(proxy, "build_context", lambda *args: pytest.fail("tokens were read"))
        with caplog.at_level(logging.INFO):
            for user in ("alice", "bob"):
                reply = await ask(user, user="mallory", user_id="alice", owner="alice")
                assert reply == {"name": f"{user} O'Neil", "email": f"{user}@example.com"}
        audited = [r.getMessage() for r in caplog.records if "action=commit_identity" in r.getMessage()]
        assert ["result=ok" in line for line in audited] == [True, True]
        assert "O'Neil" not in caplog.text and "@example.com" not in caplog.text

    @pytest.mark.parametrize("why", [
        "not set", "may not develop", "forge grant alone", "development off", "row", "table", "file",
    ])
    async def test_otherwise_there_is_none(self, box, why, caplog):
        config, ask = box
        assert (await ask())["name"]
        if why == "forge grant alone":
            config.devbox.forge_users.append("alice")
        if why == "development off":
            config.developer.enabled = False
        if why == "file":
            config.db_path.write_bytes(b"not a database, " * 400)
        else:
            with db.get_db(config.db_path) as conn:
                if why == "not set":
                    forge_accounts.delete_identity(conn, Owner("user", "alice"))
                elif why in ("may not develop", "forge grant alone"):
                    permissions.revoke(conn, "user", "alice", "develop")
                elif why == "row":
                    conn.execute("UPDATE forge_accounts SET sealed = 'spoiled'")
                elif why == "table":
                    conn.execute("DROP TABLE forge_accounts")
        assert await ask() == {"name": "", "email": ""}
        assert "O'Neil" not in caplog.text and "@example.com" not in caplog.text

    async def test_a_read_that_hangs_is_none(self, box, monkeypatch):
        _, ask = box
        release = threading.Event()
        monkeypatch.setattr(proxy, "read_commit_identity", lambda *args: release.wait(20))
        monkeypatch.setattr(proxy, "CONTEXT_TIMEOUT_SECONDS", 0.05)
        try:
            assert await ask() == {"name": "", "email": ""}
        finally:
            release.set()


class TestTheDaemonDecidesWhetherToRunThem:
    def test_no_listeners_without_users(self, sock_dir):
        assert proxy.wanted_users(_config(sock_dir, [])) == []

    def test_no_listeners_with_the_devbox_off(self, sock_dir):
        config = _config(sock_dir, ["alice"])
        config.devbox.enabled = False
        assert proxy.wanted_users(config) == []

    def test_no_listeners_with_the_proxy_off(self, sock_dir):
        config = _config(sock_dir, ["alice"])
        config.developer.devbox_proxy_enabled = False
        assert proxy.wanted_users(config) == []

    def test_the_listed_users_otherwise(self, sock_dir):
        assert proxy.wanted_users(_config(sock_dir, ["alice", "bob"])) == ["alice", "bob"]
