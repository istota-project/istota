"""The one-time copy of `[developer]`'s Git accounts to the people who could use them."""

import logging

import pytest

from istota import db, scheduler
from istota.config import Config, DevboxConfig, DeveloperConfig, UserConfig, load_config
from istota.credentials import forge_accounts
from istota.credentials.broker import grants
from istota.credentials.broker.bindings import get_binding, sync_forge_bindings
from istota.credentials.forge_accounts import (
    ForgeAccount,
    delete_account,
    import_operator_accounts,
    load_accounts,
)
from istota.sandbox import service_http
from istota.sandbox.developer_scope import Owner
from tests.support.drift import source_of

KEY = "deadbeef" * 8
LAB = "operator-gitlab-token"
HUB = "operator-github-token"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)


@pytest.fixture
def config(tmp_path):
    """alice is the admin, dora has a devbox with the forge token, bob has neither."""
    cfg = Config(
        db_path=tmp_path / "istota.db", temp_dir=tmp_path / "temp", admin_users={"alice"},
        users={"alice": UserConfig(), "bob": UserConfig(), "dora": UserConfig()},
        devbox=DevboxConfig(enabled=True, users=["dora"], forge_users=["dora"]),
        developer=DeveloperConfig(
            enabled=True, repos_dir=str(tmp_path / "repos"),
            gitlab_url="https://Git.Example.com/", gitlab_token=LAB, gitlab_username="operator-lab",
            gitlab_default_namespace="operator-ns", gitlab_reviewer="operator-reviewer",
            github_token=HUB,
        ),
    )
    db.init_db(cfg.db_path)
    return cfg


def _import(config):
    with db.get_db(config.db_path) as conn:
        return import_operator_accounts(conn, config)


def _rows(config):
    with db.get_db(config.db_path) as conn:
        return {(row[0], row[1]) for row in conn.execute(
            "SELECT owner_id, name FROM forge_accounts WHERE owner_kind = 'user'")}


def _markers(config):
    with db.get_db(config.db_path) as conn:
        return {row["key"] for row in db.shared_kv_list(conn, "_forge_accounts")}


def _accounts(config, user):
    return load_accounts(config, Owner("user", user))


ALL = {(user, forge) for user in ("alice", "dora") for forge in ("gitlab", "github")}
MARKERS = {"imported:gitlab", "imported:github"}


class TestWhoGetsWhat:
    def test_an_admin_and_a_forge_user_get_the_whole_account_and_nobody_else(self, config):
        assert _import(config) == ["gitlab", "github"]
        assert _rows(config) == ALL
        assert _markers(config) == MARKERS
        assert _accounts(config, "alice") == _accounts(config, "dora") == {
            "gitlab": ForgeAccount(
                forge="gitlab", url="https://git.example.com", token=LAB, username="operator-lab",
                default_owner="operator-ns", reviewer="operator-reviewer"),
            "github": ForgeAccount(forge="github", url="https://github.com", token=HUB),
        }

    def test_it_can_be_used_at_once(self, config):
        _import(config)
        with db.get_db(config.db_path) as conn:
            for user in ("alice", "dora"):
                assert get_binding(conn, user, "forge.gitlab")["hosts"] == ["git.example.com"]
                grant = grants.get_grant(conn, user, "forge.gitlab")
                assert (grant["scope_mode"], grant["allow_scheduled"]) == ("all", True)
            assert get_binding(conn, "bob", "forge.gitlab") is None

    def test_only_a_forge_with_a_token_is_imported(self, config):
        config.developer.github_token = ""
        assert _import(config) == ["gitlab"]
        assert _markers(config) == {"imported:gitlab"}
        # A token set later is imported then.
        config.developer.github_token = HUB
        assert _import(config) == ["github"]
        assert _rows(config) == ALL

    def test_there_is_no_gitea_account_to_import(self, config, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text('[developer]\nenabled = true\ngitea_url = "https://git.example.com"\n'
                        f'gitea_token = "{LAB}"\n')
        config.developer = load_config(path).developer
        assert config.developer.gitea_url == "https://git.example.com"
        assert (_import(config), _rows(config), _markers(config)) == ([], set(), set())

    def test_a_single_user_install_needs_no_admins_file(self, config):
        config.admin_users = set()
        config.devbox.forge_users = []
        config.users = {"alice": UserConfig()}
        _import(config)
        assert _rows(config) == {("alice", "gitlab"), ("alice", "github")}

    def test_a_forge_user_with_no_account_here_gets_nothing(self, config):
        config.devbox.forge_users = ["gone"]
        _import(config)
        assert {user for user, _ in _rows(config)} == {"alice"}

    def test_a_number_written_without_quotes_is_a_name(self, config):
        config.developer.gitlab_reviewer = 1234567
        _import(config)
        assert _accounts(config, "alice")["gitlab"].reviewer == "1234567"


class TestOnce:
    def test_a_second_start_writes_nothing(self, config):
        _import(config)
        with db.get_db(config.db_path) as conn:
            before = conn.execute("SELECT * FROM forge_accounts").fetchall()
            changes = conn.total_changes
            assert import_operator_accounts(conn, config) == []
            assert conn.total_changes == changes
            assert conn.execute("SELECT * FROM forge_accounts").fetchall() == before

    def test_a_disconnected_account_does_not_come_back(self, config):
        _import(config)
        with db.get_db(config.db_path) as conn:
            delete_account(conn, config, Owner("user", "alice"), "gitlab", actor="alice")
        assert _import(config) == []
        assert _rows(config) == ALL - {("alice", "gitlab")}

    def test_an_admin_made_later_gets_none(self, config):
        _import(config)
        config.admin_users = {"alice", "bob"}
        _import(config)
        assert _rows(config) == ALL


class TestWhatIsLeftAlone:
    @pytest.mark.parametrize("sealed", [None, "junk"])
    def test_an_account_that_is_there_readable_or_not(self, config, sealed, monkeypatch):
        monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: [])
        with db.get_db(config.db_path) as conn:
            forge_accounts.save_account(
                conn, config, Owner("user", "alice"), "gitlab",
                {"url": "https://git.alice.example", "token": "her-own"}, actor="alice")
            if sealed:
                conn.execute("UPDATE forge_accounts SET sealed = ?", (sealed,))
        _import(config)
        hers = _accounts(config, "alice")["gitlab"]
        assert hers.token == ("" if sealed else "her-own")
        assert hers.readable is not bool(sealed)
        assert _accounts(config, "dora")["gitlab"].token == LAB

    def test_a_revoked_grant(self, config):
        """The grant of the operator's token, from an older release."""
        with db.get_db(config.db_path) as conn:
            sync_forge_bindings(conn, "alice", config.developer)
            grants.put_grant(conn, "alice", "forge.gitlab")
            grants.revoke_grant(conn, "alice", "forge.gitlab")
        _import(config)
        with db.get_db(config.db_path) as conn:
            assert grants.get_grant(conn, "alice", "forge.gitlab") is None
            assert grants.get_grant(conn, "alice", "forge.github") is not None


class TestNotYet:
    """Nothing is written and no marker is set, so the next start tries again."""

    def _then(self, config, undo):
        assert _import(config) == []
        assert (_rows(config), _markers(config)) == (set(), set())
        undo()
        assert _import(config) == ["gitlab", "github"]

    def test_no_master_key(self, config, monkeypatch):
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        self._then(config, lambda: monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY))

    def test_nobody_to_give_it_to(self, config):
        """An empty admins file with several users is nobody, not everybody."""
        config.admin_users, config.devbox.forge_users = set(), []
        self._then(config, lambda: setattr(config, "admin_users", {"alice"}))

    def test_development_is_off(self, config):
        config.developer.enabled, config.devbox.forge_users = False, []
        self._then(config, lambda: setattr(config.developer, "enabled", True))

    def test_development_is_off_and_a_devbox_uses_the_token(self, config):
        config.developer.enabled = False
        assert _import(config) == ["gitlab", "github"]
        assert ("dora", "gitlab") in _rows(config)

    @pytest.mark.parametrize("url", ["http://git.example.com", "", "https://bad_host.example"])
    def test_an_address_the_broker_cannot_bind(self, config, caplog, url):
        config.developer.gitlab_url = url
        assert _import(config) == ["github"]
        assert _markers(config) == {"imported:github"}
        assert {forge for _, forge in _rows(config)} == {"github"}
        (line,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert "developer.gitlab_url" in line and LAB not in line
        assert not url or url not in line


class TestTheLog:
    def test_one_line_for_each_forge_and_no_value(self, config, caplog):
        with caplog.at_level(logging.DEBUG):
            _import(config)
        lines = [r.getMessage() for r in caplog.records if r.name == forge_accounts.logger.name]
        assert lines == [
            "forge_accounts_imported forge=gitlab users=alice,dora",
            "forge_accounts_imported forge=github users=alice,dora",
        ]

    def test_a_failure_is_rolled_back_logged_and_tried_again(self, config, caplog, monkeypatch):
        real = forge_accounts._write

        def fails(conn, owner, name, value, actor):
            if (owner.id, name) == ("dora", "gitlab"):
                raise RuntimeError(f"could not store {value['token']}")
            real(conn, owner, name, value, actor)

        monkeypatch.setattr(forge_accounts, "_write", fails)
        scheduler._import_forge_accounts(config)
        # alice's row was written before the failure, and the other forge has its own transaction.
        assert _rows(config) == {("alice", "github"), ("dora", "github")}
        assert _markers(config) == {"imported:github"}
        with db.get_db(config.db_path) as conn:
            assert get_binding(conn, "alice", "forge.gitlab") is None
        (error,) = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert "gitlab" in error.getMessage() and "RuntimeError" in error.getMessage()
        assert LAB not in caplog.text
        monkeypatch.setattr(forge_accounts, "_write", real)
        scheduler._import_forge_accounts(config)
        assert _rows(config) == ALL

    def test_a_database_that_cannot_be_opened_does_not_stop_the_daemon(self, config, caplog, monkeypatch):
        def broken(*_args, **_kwargs):
            raise OSError("no such device")

        monkeypatch.setattr(scheduler.db, "get_db", broken)
        scheduler._import_forge_accounts(config)
        assert [r.levelname for r in caplog.records] == ["ERROR"]


def test_the_daemon_imports_before_anything_reads_an_account():
    """After the users are complete, since an empty admins file is judged by how many there are."""
    source = source_of(scheduler.run_daemon)
    call = source.index("_import_forge_accounts(config)")
    assert source.index("_apply_user_profiles(config)") < call
    for reader in ("start_devbox_proxy(config)", "WorkerPool(config)", "_talk_poll_loop, args"):
        assert call < source.index(reader), reader
