"""Create a vault credential through the task's real proxy socket."""
from istota.credentials import kdbx_import as credential_read

import json
import socket
import tempfile
from pathlib import Path

import pytest

from tests.support.kdbx import create_database

from istota import db
from istota.credentials import generated
from istota.credentials import store as secrets_store
from istota.credentials import names as secrets_vault
from istota.mail import aliases
from istota.sandbox import credential_shim
from istota.config import Config, UserConfig
from istota.sandbox.skill_proxy import SkillProxy
from tests.support.broker import broker_off


@pytest.fixture
def sock():
    directory = Path(tempfile.mkdtemp(prefix="vault-proxy-", dir="/tmp"))
    path = directory / "s.sock"
    yield path
    path.unlink(missing_ok=True)
    directory.rmdir()


def _request(path, payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(path))
        conn.sendall(json.dumps(payload).encode() + b"\n")
        data = b""
        while b"\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                raise AssertionError("proxy closed without a reply")
            data += chunk
    return json.loads(data)


def test_create_is_available_in_the_same_task_and_never_returns_password(tmp_path, monkeypatch, sock, caplog):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "vault.kdbx"
    create_database(str(path), password="test-passphrase")
    config = broker_off(Config(
        db_path=tmp_path / "daemon" / "test.db",
        workspace_path=tmp_path / "workspace",
        users={"alice": UserConfig(vault_path=str(path), email_addresses=["alice@example.com"])},
    ))
    config.email.enabled = True
    config.email.bot_email = "bot@example.com"
    config.db_path.parent.mkdir()
    db.init_db(config.db_path)
    secrets_store.upsert_secret(config.db_path, "alice", "vault", "passphrase", "test-passphrase")
    monkeypatch.setattr("istota.notifications.store.deliver_pending", lambda *_: None)
    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_credentials={}, vault_write_limit=2) as proxy:
        reply = _request(sock, {"type": "vault_create", "slug": "acme", "url": "https://acme.example"})
        assert reply == {
            "name": "generated_acme", "username_name": "generated_acme_username",
            "url_name": "generated_acme_url", "username": "bot+alice+acme@example.com",
            "confirmation_readable": True,
        }
        assert _request(sock, {"type": "vault_credential", "name": reply["name"]})["value"] == proxy.vault_credentials[reply["name"]]
        assert proxy.vault_credentials[reply["name"]] not in json.dumps(reply)
        assert proxy.vault_credentials[reply["name"]] not in caplog.text
        read = credential_read.parse_vault(path.read_bytes(), "test-passphrase")
        assert reply["name"] not in read.generated
        assert secrets_store.get_secret(
            config.db_path, "alice", "vault_entries", reply["name"],
        ) == proxy.vault_credentials[reply["name"]]
        with db.get_db(config.db_path) as conn:
            assert db.signup_tag(conn, "alice+acme")["user_id"] == "alice"
            notice = conn.execute(
                "SELECT dedup_key, severity FROM notifications WHERE user_id = ? AND source = ?",
                ("alice", "task_alert"),
            ).fetchone()
        assert notice["dedup_key"].startswith("vault-created:generated_acme")
        assert notice["severity"] == "warning"
        assert _request(sock, {"type": "vault_create", "slug": "acme"})["reason"] != "vault_write_limit"
        assert _request(sock, {"type": "vault_create", "slug": "other"})["reason"] == "vault_write_limit"


@pytest.fixture
def catchall(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = broker_off(Config(
        db_path=tmp_path / "daemon" / "test.db", workspace_path=tmp_path / "workspace",
        users={"alice": UserConfig(email_addresses=["alice@home.example"])},
    ))
    config.email.enabled = config.email.catchall_domain = True
    config.email.bot_email = "bot@example.com"
    config.db_path.parent.mkdir()
    db.init_db(config.db_path)
    monkeypatch.setattr("istota.notifications.store.deliver_pending", lambda *_: None)
    return config


def _create(config, sock, slug="acme", **payload):
    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_write_limit=1):
        return _request(sock, {"type": "vault_create", "slug": slug, **payload})


def _aliases(config):
    with db.get_db(config.db_path) as conn:
        return aliases.list_aliases(conn, "alice")


def _nothing_was_made(config):
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM signup_tags").fetchone()[0] == 0
    assert secrets_store.get_secret(
        config.db_path, "alice", "vault_entries", "generated_acme") is None


def test_in_catch_all_mode_the_username_is_a_random_alias(catchall, sock):
    reply = _create(catchall, sock)
    [alias] = _aliases(catchall)
    assert reply["username"] == alias.alias and reply["confirmation_readable"] is True
    assert "alice" not in alias.alias and "acme" not in alias.alias
    assert (alias.purpose, alias.service, alias.status) == ("signup", "acme", "live")
    assert alias.window_opened_at
    assert secrets_store.get_secret(
        catchall.db_path, "alice", "vault_entries", "generated_acme_username") == alias.alias
    with db.get_db(catchall.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM signup_tags").fetchone()[0] == 0


def test_in_catch_all_mode_a_username_of_the_callers_gets_no_alias(catchall, sock):
    reply = _create(catchall, sock, username="alice@home.example")
    assert reply["username"] == "alice@home.example"
    assert reply["confirmation_readable"] is False
    assert _aliases(catchall) == []


def test_the_mode_follows_the_flag_and_leaves_what_it_made(catchall, sock):
    catchall.email.catchall_domain = False
    assert _create(catchall, sock)["username"] == "bot+alice+acme@example.com"
    catchall.email.catchall_domain = True
    made = _create(catchall, sock, "other")["username"]
    assert [a.alias for a in _aliases(catchall)] == [made]
    catchall.email.catchall_domain = False
    assert _create(catchall, sock, "third")["username"] == "bot+alice+third@example.com"
    assert [a.status for a in _aliases(catchall)] == ["live"]
    with db.get_db(catchall.db_path) as conn:
        assert db.signup_tag(conn, "alice+acme")["user_id"] == "alice"


@pytest.mark.parametrize("reason", ["limit", "no_free_address", "signup_exists"])
def test_an_alias_that_cannot_be_made_refuses_the_credential(
    catchall, monkeypatch, sock, reason,
):
    """Never the plus form, and never the user's own address, in its place."""
    with db.get_db(catchall.db_path) as conn:
        if reason == "limit":
            catchall.email.alias.max_aliases_per_user = 1
            aliases.mint_alias(conn, catchall, "alice", "shop")
        elif reason == "signup_exists":
            aliases.reserve_signup(conn, catchall, "alice", "acme")
        else:
            monkeypatch.setattr(aliases, "generate_local_part", lambda _length: "bot")
    before = _aliases(catchall)
    reply = _create(catchall, sock)
    assert reply["reason"] == reason and reply["error"]
    assert "username" not in reply
    assert _aliases(catchall) == before
    _nothing_was_made(catchall)


@pytest.mark.parametrize("payload", [
    {"length": 100000}, {"url": "https://acme.example/" + "a" * 70000},
])
def test_a_request_refused_before_the_write_reserves_nothing(catchall, sock, payload):
    assert _create(catchall, sock, **payload)["error"]
    assert _aliases(catchall) == []


@pytest.mark.parametrize("failure", [
    generated.GeneratedCredentialError("VaultWriteRefused", "refused"), OSError("disk"),
])
@pytest.mark.parametrize("after_the_write", [False, True])
def test_a_failed_write_leaves_no_alias(catchall, monkeypatch, sock, failure, after_the_write):
    real, seen = generated.create, []

    def broken(*args, **kwargs):
        seen.extend(alias.status for alias in _aliases(catchall))
        if after_the_write:
            real(*args, **kwargs)
        raise failure

    monkeypatch.setattr(generated, "create", broken)
    if isinstance(failure, OSError):
        with pytest.raises(AssertionError, match="without a reply"):
            _create(catchall, sock)
    else:
        assert "username" not in _create(catchall, sock)
    assert seen == ["reserved"]
    assert _aliases(catchall) == []
    _nothing_was_made(catchall)


def test_a_credential_is_not_stored_with_an_address_that_takes_no_mail(
    catchall, monkeypatch, sock,
):
    """The sweep took the reservation of a request that stalled."""
    real = generated.create

    def slow(conn, *args, **kwargs):
        conn.execute("DELETE FROM email_aliases")
        return real(conn, *args, **kwargs)

    monkeypatch.setattr(generated, "create", slow)
    assert "username" not in _create(catchall, sock)
    _nothing_was_made(catchall)


def test_a_process_that_died_between_the_two_leaves_a_reservation_that_is_cleaned_up(
    catchall, monkeypatch, sock,
):
    def died(*_args, **_kwargs):
        raise OSError("gone")

    with monkeypatch.context() as patched:
        patched.setattr(generated, "create", died)
        patched.setattr(aliases, "cancel_signup", lambda *_: None)
        with pytest.raises(AssertionError, match="without a reply"):
            _create(catchall, sock)
    [left] = _aliases(catchall)
    assert left.status == "reserved"
    assert _create(catchall, sock)["reason"] == "signup_exists"
    with db.get_db(catchall.db_path) as conn:
        conn.execute("UPDATE email_aliases SET created_at = datetime('now', '-6 minutes')")
    reply = _create(catchall, sock)
    [alias] = _aliases(catchall)
    assert reply["username"] == alias.alias != left.alias


def test_zero_budget_disables_writes(sock):
    with SkillProxy(sock, {}, {}, vault_write_limit=0):
        assert _request(sock, {"type": "vault_create", "slug": "acme"})["reason"] == "vault_write_limit"


def test_signup_address_must_not_name_another_user(tmp_path, monkeypatch, sock):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "vault.kdbx"
    create_database(str(path), password="test-passphrase")
    config = broker_off(Config(
        db_path=tmp_path / "daemon" / "test.db",
        workspace_path=tmp_path / "workspace",
        users={
            "alice": UserConfig(vault_path=str(path)),
            "alice+team": UserConfig(),
        },
    ))
    config.security.allow_unsandboxed_multi_user_vaults = True
    config.email.enabled = True
    config.email.bot_email = "bot@example.com"
    config.db_path.parent.mkdir()
    db.init_db(config.db_path)
    secrets_store.upsert_secret(config.db_path, "alice", "vault", "passphrase", "test-passphrase")

    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_write_limit=1):
        reply = _request(sock, {"type": "vault_create", "slug": "team"})
    assert reply["reason"] == "vault_write_refused"
    assert "generated_team" not in credential_read.parse_vault(path.read_bytes(), "test-passphrase").generated
    assert secrets_store.get_secret(config.db_path, "alice", "vault_entries", "generated_team") is None


@pytest.mark.parametrize("stored", [False, True])
def test_stale_pending_signup_tag_recovers_from_the_store(
    tmp_path, monkeypatch, sock, stored,
):
    """A reservation a killed task left pending is reclaimed after five
    minutes, unless the credential it was for was stored."""
    from istota.credentials import generated

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = broker_off(Config(
        db_path=tmp_path / "daemon" / "test.db",
        workspace_path=tmp_path / "workspace",
        users={"alice": UserConfig()},
    ))
    config.email.enabled = True
    config.email.bot_email = "bot@example.com"
    config.db_path.parent.mkdir()
    db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        assert db.reserve_signup_tag(conn, "alice", "acme")
        conn.execute(
            "UPDATE signup_tags SET reserved_at = datetime('now', '-10 minutes') WHERE tag = ?",
            ("alice+acme",),
        )
        if stored:
            generated.create(conn, "alice", name="generated_acme", username="bot+alice+acme@example.com",
                             password="saved-password", url="")

    monkeypatch.setattr("istota.notifications.store.deliver_pending", lambda *_: None)
    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_write_limit=1):
        reply = _request(sock, {"type": "vault_create", "slug": "acme"})
    with db.get_db(config.db_path) as conn:
        tag = db.signup_tag(conn, "alice+acme")
    assert tag is not None
    assert ("name" in reply) is (not stored)
    assert secrets_store.get_secret(config.db_path, "alice", "vault_entries", "generated_acme")


def test_recent_pending_signup_tag_remains_busy(tmp_path, monkeypatch, sock):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "vault.kdbx"
    create_database(str(path), password="test-passphrase")
    config = broker_off(Config(
        db_path=tmp_path / "daemon" / "test.db",
        workspace_path=tmp_path / "workspace",
        users={"alice": UserConfig(vault_path=str(path))},
    ))
    config.email.enabled = True
    config.email.bot_email = "bot@example.com"
    config.db_path.parent.mkdir()
    db.init_db(config.db_path)
    secrets_store.upsert_secret(config.db_path, "alice", "vault", "passphrase", "test-passphrase")
    with db.get_db(config.db_path) as conn:
        assert db.reserve_signup_tag(conn, "alice", "acme")

    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_write_limit=1):
        reply = _request(sock, {"type": "vault_create", "slug": "acme"})
    assert reply["reason"] == "VaultWriteRefused"
    with db.get_db(config.db_path) as conn:
        assert conn.execute(
            "SELECT opened_at FROM signup_tags WHERE tag = ?", ("alice+acme",),
        ).fetchone()[0] is None
    assert "generated_acme" not in credential_read.parse_vault(path.read_bytes(), "test-passphrase").generated
    assert secrets_store.get_secret(config.db_path, "alice", "vault_entries", "generated_acme") is None


def test_shim_new_sends_only_policy_and_names(monkeypatch, capsys):
    seen = []

    def answer(payload, **kwargs):
        seen.append(payload)
        assert kwargs["timeout"] == credential_shim.CREATE_TIMEOUT_SECONDS
        return {
            "name": "generated_acme", "username_name": "generated_acme_username",
            "url_name": "generated_acme_url", "username": "alice@example.com",
        }

    monkeypatch.setattr(credential_shim, "_request", answer)
    assert credential_shim.main(["new", "acme", "--url", "https://acme.example", "--length", "18", "--no-symbols"]) == 0
    assert seen == [{"type": "vault_create", "slug": "acme", "url": "https://acme.example", "length": 18, "symbols": False}]
    assert json.loads(capsys.readouterr().out)["name"] == "generated_acme"


def test_create_never_writes_a_configured_file(tmp_path, monkeypatch, sock):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "vault.kdbx"
    create_database(str(path), password="test-passphrase")
    before = path.read_bytes()
    config = Config(db_path=tmp_path / "test.db", workspace_path=tmp_path / "workspace",
                    users={"alice": UserConfig(vault_path=str(path), email_addresses=["alice@example.com"])})
    db.init_db(config.db_path)
    secrets_store.set_secret(config.db_path, "alice", "vault", "passphrase", "test-passphrase")
    monkeypatch.setattr("istota.notifications.store.deliver_pending", lambda *_: None)
    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_write_limit=1) as proxy:
        reply = _request(sock, {"type": "vault_create", "slug": "acme"})
        assert reply["name"] == "generated_acme"
        assert secrets_store.get_secret(config.db_path, "alice", "vault_entries", reply["name"]) == proxy.vault_credentials[reply["name"]]
    assert path.read_bytes() == before
    with db.get_db(config.db_path) as conn:
        assert not db.kv_list(conn, "alice", "_generated_credentials")


def test_generated_count_comes_from_the_group_not_a_flat_name(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "vault.kdbx"
    kp = create_database(str(path), password="test-passphrase")
    kp.add_entry(kp.root_group, "generated_acme", "alice@example.com", "old-value")
    kp.save()
    read = credential_read.parse_vault(path.read_bytes(), "test-passphrase")
    assert read.generated_count == 0
    config = broker_off(Config(
        db_path=tmp_path / "daemon" / "test.db",
        workspace_path=tmp_path / "workspace",
        users={"alice": UserConfig(vault_path=str(path))},
    ))
    config.db_path.parent.mkdir()
    db.init_db(config.db_path)
    secrets_store.upsert_secret(config.db_path, "alice", "vault", "passphrase", "test-passphrase")

    group = kp.add_group(kp.root_group, "generated")
    kp.add_entry(group, "other", "alice@example.com", "new-value")
    kp.save()
    assert credential_read.parse_vault(path.read_bytes(), "test-passphrase").generated_count == 1


def test_multi_user_vault_create_requires_opt_in(tmp_path, monkeypatch, sock):
    config = Config(db_path=tmp_path / "test.db", users={
        "alice": UserConfig(vault_path="vault.kdbx"), "bob": UserConfig(),
    })
    db.init_db(config.db_path)
    monkeypatch.setattr("istota.executor._bwrap_available", lambda: False)
    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_write_limit=1):
        reply = _request(sock, {"type": "vault_create", "slug": "acme"})
    assert reply["reason"] == "vault_isolation_required"
    assert "allow_unsandboxed_multi_user_vaults" in reply["error"]


@pytest.mark.parametrize("source", ["local", "vault"])
@pytest.mark.parametrize("taken", ["generated_acme", "generated_acme_url"])
def test_a_name_held_by_any_stored_row_is_refused(tmp_path, monkeypatch, sock, taken, source):
    """A generated name never shares a row with another credential, whoever wrote it."""
    from istota.credentials.broker.bindings import parse_binding

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "vault.kdbx"
    create_database(str(path), password="test-passphrase")
    before = path.read_bytes()
    config = broker_off(Config(
        db_path=tmp_path / "daemon" / "test.db",
        workspace_path=tmp_path / "workspace",
        users={"alice": UserConfig(vault_path=str(path), email_addresses=["alice@example.com"])},
    ))
    config.db_path.parent.mkdir()
    db.init_db(config.db_path)
    secrets_store.upsert_secret(config.db_path, "alice", "vault", "passphrase", "test-passphrase")
    secrets_store.set_secret(
        config.db_path, "alice", secrets_vault.VAULT_ENTRY_SERVICE, taken, "typed-in-istota",
        binding=parse_binding("acme.example", {}, [], source=source),
    )

    with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_write_limit=1):
        reply = _request(sock, {"type": "vault_create", "slug": "acme"})

    assert reply["reason"] == "VaultWriteRefused"
    assert "already exists" in reply["error"] and taken in reply["error"]
    assert path.read_bytes() == before
    assert secrets_store.get_secret(
        config.db_path, "alice", secrets_vault.VAULT_ENTRY_SERVICE, taken,
    ) == "typed-in-istota"
