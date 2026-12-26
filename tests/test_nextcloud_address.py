"""A user's address taken from their Nextcloud account.

It is stored in the profile when the profile is made, or it is not used, so
every process reads the same addresses.
"""

import logging
import threading

import pytest

from istota import db, scheduler, user_profiles
from istota.config import load_config
from istota.nextcloud import user_metadata
from istota.webui import auth as web_auth

ALICE, BOB = "alice@example.com", "bob@example.com"


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A config.toml, its database, and what each Nextcloud account answers."""

    class Install:
        accounts: dict = {}
        path = tmp_path / "config.toml"
        db_path = tmp_path / "istota.db"

        def write(self, **users):
            blocks = "".join(
                f'\n[users.{uid}]\nemail_addresses = {list(emails)!r}\n'
                for uid, emails in users.items()
            )
            self.path.write_text(
                f'db_path = "{self.db_path}"\n'
                f'temp_dir = "{tmp_path / "temp"}"\n'
                f'workspace_path = "{tmp_path / "workspace"}"\n'
                '[nextcloud]\nurl = "https://nc.example.com"\n'
                'username = "istota"\napp_password = "x"\n'
                "[talk]\nenabled = false\n" + blocks
            )

        def start(self):
            """One start of the daemon, as far as addresses go."""
            config = self.load()
            user_metadata.hydrate_user_configs(config)
            user_profiles.import_from_user_configs(self.db_path, config.users)
            return config

        def load(self):
            return load_config(self.path)

        def stored(self, uid):
            return user_profiles.get_profile(self.db_path, uid).email_addresses

    out = Install()
    out.accounts = {}
    (tmp_path / "temp").mkdir()
    (tmp_path / "workspace").mkdir()
    db.init_db(out.db_path)

    def info(config, uid):
        email = out.accounts.get(uid)
        return None if email is None else {"displayname": "", "email": email}

    monkeypatch.setattr(user_metadata, "fetch_user_info", info)
    monkeypatch.setattr(user_metadata, "fetch_user_timezone", lambda *a: None)
    return out


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING and "Nextcloud" in r.getMessage()]


def test_the_address_is_stored_and_every_process_reads_it(install):
    install.write(alice=[])
    install.accounts = {"alice": f" {ALICE} "}
    daemon = install.start()
    assert daemon.find_user_by_email(ALICE) == "alice"
    assert install.stored("alice") == [ALICE]
    assert install.load().find_user_by_email(ALICE) == "alice"


def test_a_user_who_has_an_address_gets_no_other(install):
    install.write(alice=["alice@work.example.com"])
    install.accounts = {"alice": ALICE}
    daemon = install.start()
    assert daemon.users["alice"].email_addresses == ["alice@work.example.com"]
    assert install.stored("alice") == ["alice@work.example.com"]


@pytest.mark.parametrize("order", [("alice", "bob"), ("bob", "alice")])
@pytest.mark.parametrize("held", [ALICE, "Alice@Example.COM"])
def test_an_address_in_another_users_block_stays_theirs(install, order, held, caplog):
    install.write(**{uid: [held] if uid == "alice" else [] for uid in order})
    install.accounts = {"alice": ALICE, "bob": ALICE}
    daemon = install.start()
    assert daemon.find_user_by_email(ALICE) == "alice"
    assert install.stored("bob") == []
    [warning] = _warnings(caplog)
    assert "alice" in warning and "bob" in warning
    assert "@" not in caplog.text


def test_an_address_in_a_stored_profile_stays_that_users(install, caplog):
    install.write(bob=[])
    user_profiles.ensure_profile(install.db_path, "alice")
    user_profiles.update_profile(install.db_path, "alice", email_addresses=[ALICE])
    install.accounts = {"bob": ALICE}
    assert install.start().find_user_by_email(ALICE) == "alice"
    assert install.stored("bob") == []
    assert len(_warnings(caplog)) == 1


def test_another_users_login_address_stays_theirs(install, caplog):
    install.write(bob=[])
    web_auth.upsert_identity(install.db_path, "alice", ALICE, create_profile=True)
    install.accounts = {"bob": ALICE}
    install.start()
    assert install.stored("bob") == []
    [warning] = _warnings(caplog)
    assert "alice" in warning and "bob" in warning


@pytest.mark.parametrize("order", [("alice", "bob"), ("bob", "alice")])
def test_an_address_two_accounts_share_goes_to_nobody(install, order, caplog):
    install.write(**{uid: [] for uid in order})
    install.accounts = {"alice": ALICE, "bob": "ALICE@example.com"}
    daemon = install.start()
    assert daemon.find_user_by_email(ALICE) is None
    assert (install.stored("alice"), install.stored("bob")) == ([], [])
    [warning] = _warnings(caplog)
    assert "alice" in warning and "bob" in warning
    assert "@" not in caplog.text


def test_the_other_account_counts_when_its_user_has_a_profile_already(install):
    install.write(bob=[BOB])
    install.start()
    install.write(bob=[BOB], alice=[])
    install.accounts = {"alice": ALICE, "bob": ALICE}
    assert install.start().find_user_by_email(ALICE) is None


def test_nothing_is_stored_while_a_user_without_address_gives_no_answer(install, caplog):
    """The address may be theirs, and what is stored stays."""
    install.write(alice=[], bob=[])
    install.accounts = {"bob": ALICE}
    assert install.start().find_user_by_email(ALICE) is None
    [warning] = _warnings(caplog)
    assert "alice" in warning and "bob" in warning
    assert "@" not in caplog.text
    install.accounts = {"alice": ALICE, "bob": ALICE}
    assert install.start().find_user_by_email(ALICE) is None


def test_no_answer_about_a_user_with_an_address_holds_nobody_back(install):
    install.write(alice=[ALICE], bob=[])
    install.accounts = {"bob": BOB}
    assert install.start().find_user_by_email(BOB) == "bob"


def test_an_account_without_an_address_is_an_answer(install):
    install.write(alice=[], bob=[])
    install.accounts = {"alice": "", "bob": BOB}
    assert install.start().find_user_by_email(BOB) == "bob"


def test_a_removed_address_does_not_come_back(install):
    install.write(alice=[])
    install.accounts = {"alice": ALICE}
    install.start()
    user_profiles.update_profile(install.db_path, "alice", email_addresses=[])
    for config in (install.start(), install.load()):
        assert config.users["alice"].email_addresses == []
    assert install.stored("alice") == []


def test_a_change_in_nextcloud_leaves_the_stored_address(install):
    install.write(alice=[])
    install.accounts = {"alice": ALICE}
    install.start()
    install.accounts = {"alice": "new@example.com"}
    assert install.start().users["alice"].email_addresses == [ALICE]
    assert install.stored("alice") == [ALICE]


def test_an_address_that_cannot_be_stored_is_not_used(install, monkeypatch):
    install.write(alice=[])
    install.accounts = {"alice": ALICE}
    config = install.load()
    install.db_path.unlink()
    user_metadata.hydrate_user_configs(config)
    assert config.users["alice"].email_addresses == []
    assert not install.db_path.exists()


def _daemon(config, tmp_path, monkeypatch):
    import istota.async_runtime as async_runtime
    import istota.status_writer as status_writer

    monkeypatch.setattr(scheduler, "DAEMON_LOCK_PATH", tmp_path / "daemon.lock")
    monkeypatch.setattr(async_runtime, "get_async_runtime", lambda: None)
    monkeypatch.setattr(scheduler, "reset_async_runtime", lambda: None)
    monkeypatch.setattr(scheduler, "run_startup_checks", lambda config: [])
    monkeypatch.setattr(status_writer, "init_status_writer", lambda *a, **k: None)
    monkeypatch.setattr(status_writer, "write_status", lambda *a, **k: None)
    monkeypatch.setattr(
        scheduler.WorkerPool, "dispatch", lambda self: scheduler.request_shutdown())
    monkeypatch.setattr(scheduler, "_shutdown_requested", False)
    thread = threading.Thread(
        target=lambda: scheduler.run_daemon(config, install_signal_handlers=False),
        daemon=True,
    )
    thread.start()
    thread.join(timeout=30)
    assert not thread.is_alive()


def _one_pass(config, tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "_run_interval_gates_once", lambda *a: None)
    monkeypatch.setattr(scheduler, "process_one_task", lambda *a, **k: None)
    scheduler.run_scheduler(config)


@pytest.mark.parametrize("run", [_daemon, _one_pass])
def test_both_scheduler_entry_points_store_it(install, tmp_path, monkeypatch, run):
    install.write(carol=[], bob=[], alice=[ALICE])
    install.accounts = {"alice": ALICE, "bob": ALICE, "carol": "carol@example.com"}
    config = install.load()
    run(config, tmp_path, monkeypatch)
    for seen in (config, install.load()):
        assert seen.find_user_by_email(ALICE) == "alice"
        assert seen.find_user_by_email("carol@example.com") == "carol"
        assert seen.users["bob"].email_addresses == []
