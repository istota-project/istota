"""Grants freeze the first attempt, including an empty first attempt."""

import pytest
from istota import db
from istota.credentials import store as secrets_store
from istota.credentials.broker import grants
from istota.credentials.broker.bindings import parse_binding


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    path = tmp_path / "data.db"
    db.init_db(path)
    secrets_store.upsert_secret(path, "alice", "vault_entries", "portal", "fixture-password",
                               binding=parse_binding("https://portal.example", {}, []))
    return path


def task(conn, **kwargs):
    return db.create_task(conn, user_id="alice", prompt="test", source_type="talk",
                         conversation_token=kwargs.pop("room", "room-a"), **kwargs)


def check(conn, task_id, **kwargs):
    return grants.check_credential_grant(conn, task_id, "alice", "portal",
                                       "portal.example", "authorization", **kwargs)


def test_narrow_defaults_and_live_policy(database):
    with db.get_db(database) as conn:
        first = task(conn)
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, first, "alice") == {}
        assert check(conn, first) == "credential_not_granted"
        grant = grants.put_grant(conn, "alice", "portal")
        assert "methods" not in grant
        assert grant["allow_scheduled"] is False
        second = task(conn)
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, second, "alice") == {"portal": 1}
        assert check(conn, second) is None
        grants.put_grant(conn, "alice", "portal", allow_scheduled=True)
        assert check(conn, second) == "credential_changed"


def test_empty_snapshot_and_retry_never_widen(database):
    with db.get_db(database) as conn:
        first = task(conn)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, first, "alice")
        grants.put_grant(conn, "alice", "portal")
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, first, "alice") == {}
        second = task(conn)
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, second, "alice") == {"portal": 1}
    secrets_store.upsert_secret(database, "alice", "vault_entries", "later", "fixture-password",
                               binding=parse_binding("https://portal.example", {}, []))
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "later")
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, second, "alice") == {"portal": 1}


def test_one_time_grant_existing_keeps_later_credentials_narrow(database):
    with db.get_db(database) as conn:
        assert grants.grant_what_exists(conn, "alice") == 1
        assert grants.get_grant(conn, "alice", "portal")["allow_scheduled"] is True
    secrets_store.upsert_secret(database, "alice", "vault_entries", "later", "fixture-password",
                               binding=parse_binding("https://portal.example", {}, []))
    with db.get_db(database) as conn:
        assert grants.grant_what_exists(conn, "alice") == 0
        assert grants.get_grant(conn, "alice", "later") is None
        assert grants.get_grant(conn, "bob", "portal") is None


@pytest.mark.parametrize("room,scheduled", [("room-b", False), (None, False), ("room-a", True)])
def test_room_and_scheduled_scope(database, room, scheduled):
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal", scope_mode="rooms", rooms=["room-a"])
        identifier = task(conn, room=room, scheduled_job_id=1 if scheduled else None)
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, identifier, "alice") == {}


def test_delete_and_recreate_does_not_revive_snapshot(database):
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
        identifier = task(conn)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, identifier, "alice")
        grants.delete_grant(conn, "alice", "portal")
        assert check(conn, identifier) == "credential_not_granted"
        grants.put_grant(conn, "alice", "portal")
        assert check(conn, identifier) == "credential_changed"
        assert grants.get_grant(conn, "alice", "portal")["policy_revision"] == 2


def test_binding_value_and_owner_revocation(database):
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
        identifier = task(conn)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, identifier, "alice")
        with pytest.raises(ValueError, match="owner"):
            grants.ensure_credential_grants(conn, identifier, "bob")
        conn.execute("UPDATE credential_bindings SET hosts='[]'")
        assert check(conn, identifier) == "credential_not_bound"
    secrets_store.delete_secret(database, "alice", "vault_entries", "portal")
    with db.get_db(database) as conn:
        assert check(conn, identifier) == "credential_not_granted"


def test_schema_upgrade_is_idempotent(database):
    with db.get_db(database) as conn:
        for table in ("credential_grants", "credential_grant_rooms", "credential_task_grants"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("ALTER TABLE tasks DROP COLUMN credential_grants_initialized")
    db.init_db(database)
    db.init_db(database)
    with db.get_db(database) as conn:
        assert conn.execute("SELECT count(*) FROM credential_task_grants").fetchone()[0] == 0


def test_concurrent_snapshot_initialization_is_one_boundary(database):
    from concurrent.futures import ThreadPoolExecutor
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
        identifier = task(conn)
    def freeze():
        with db.get_db(database) as conn:
            return grants.ensure_credential_grants(conn, identifier, "alice")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: freeze(), range(2)))
    assert results == [{"portal": 1}, {"portal": 1}]


def test_scheduled_ancestor_and_live_header_refusal(database):
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
        parent = task(conn, scheduled_job_id=1)
        child = task(conn, parent_task_id=parent)
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, child, "alice") == {}
        grants.put_grant(conn, "alice", "portal", allow_scheduled=True)
        allowed = task(conn, parent_task_id=parent)
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, allowed, "alice") == {"portal": 2}
        assert grants.check_credential_grant(conn, allowed, "alice", "portal", "portal.example",
                                              "proxy-authorization") == "credential_header_not_allowed"


def test_task_retention_explicitly_removes_snapshots(database):
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
        identifier = task(conn)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, identifier, "alice")
        conn.execute("UPDATE tasks SET status='completed', completed_at='2000-01-01' WHERE id=?", (identifier,))
        assert db.cleanup_old_tasks(conn, retention_days=1) == 1
        assert conn.execute("SELECT count(*) FROM credential_task_grants").fetchone()[0] == 0


def test_forge_uses_live_config_on_every_check(database):
    from istota.config import Config, DeveloperConfig
    from istota.credentials.broker.bindings import sync_forge_bindings
    developer = DeveloperConfig(enabled=True, github_token="fixture-token")
    config = Config(developer=developer)
    with db.get_db(database) as conn:
        sync_forge_bindings(conn, "alice", developer)
        grants.put_grant(conn, "alice", "forge.github")
        identifier = task(conn)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, identifier, "alice")
        args = (conn, identifier, "alice", "forge.github", "api.github.com", "authorization")
        assert grants.check_credential_grant(*args, config=config) is None
        developer.github_token = ""
        assert grants.check_credential_grant(*args, config=config) == "credential_not_bound"


def test_deleted_credential_cannot_inherit_a_previous_grant(database):
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
        identifier = task(conn)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, identifier, "alice")
    secrets_store.delete_secret(database, "alice", "vault_entries", "portal")
    secrets_store.upsert_secret(database, "alice", "vault_entries", "portal", "replacement-password",
                               binding=parse_binding("https://portal.example", {}, []))
    with db.get_db(database) as conn:
        assert grants.get_grant(conn, "alice", "portal") is None
        assert check(conn, identifier) == "credential_not_granted"


def test_room_deletion_removes_task_snapshot(database):
    with db.get_db(database) as conn:
        room = db.create_web_chat_room(conn, "alice", "Personal")
        grants.put_grant(conn, "alice", "portal")
        identifier = task(conn, room=room.token)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, identifier, "alice")
        assert db.delete_web_chat_room(conn, room.id, "alice")
        assert conn.execute("SELECT count(*) FROM credential_task_grants").fetchone()[0] == 0


def test_live_forge_check_rechecks_admin_and_enabled(database):
    from istota.config import Config, DeveloperConfig
    from istota.credentials.broker.bindings import sync_forge_bindings
    config = Config(developer=DeveloperConfig(enabled=True, github_token="fixture-token"),
                    admin_users={"alice"})
    with db.get_db(database) as conn:
        sync_forge_bindings(conn, "alice", config.developer)
        grants.put_grant(conn, "alice", "forge.github")
        identifier = task(conn)
    with db.get_db(database) as conn:
        grants.ensure_credential_grants(conn, identifier, "alice")
        args = (conn, identifier, "alice", "forge.github", "api.github.com", "authorization")
        assert grants.check_credential_grant(*args, config=config) is None
        config.admin_users = {"bob"}
        assert grants.check_credential_grant(*args, config=config) == "credential_not_granted"
        config.admin_users = {"alice"}
        config.developer.enabled = False
        assert grants.check_credential_grant(*args, config=config) == "credential_not_granted"


@pytest.mark.parametrize("withheld,expected", [
    (frozenset(), {"portal": 1}),
    (frozenset({"calendar"}), {}),
    (frozenset({"files", "memory"}), {}),
])
def test_a_shared_rooms_withheld_scopes_keep_vault_grants_out(database, withheld, expected):
    """Multiplayer Stage 9: a restricted shared-room task gets none of the
    sender's vault credentials, brokered placeholders included."""
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
        identifier = task(conn)
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(
            conn, identifier, "alice", withheld_scopes=withheld,
        ) == expected
        if not expected:
            assert check(conn, identifier) == "credential_not_granted"


def test_a_task_with_no_row_is_granted_nothing(database):
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "portal")
    with db.get_db(database) as conn:
        assert grants.ensure_credential_grants(conn, 9999, "alice") == {}
        assert conn.execute("SELECT COUNT(*) FROM credential_task_grants").fetchone()[0] == 0


def test_a_row_owned_by_another_user_still_raises(database):
    with db.get_db(database) as conn:
        first = task(conn)
    with db.get_db(database) as conn:
        with pytest.raises(ValueError, match="owner mismatch"):
            grants.ensure_credential_grants(conn, first, "mallory")


FORGE_TOKENS = {"gitlab": "bobs-gitlab-token", "github": "bobs-github-token"}


@pytest.fixture
def forge_config(database, monkeypatch):
    from istota.config import Config, DeveloperConfig
    from istota.sandbox import service_http
    monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: [])
    return Config(db_path=database, admin_users={"alice"},
                  developer=DeveloperConfig(enabled=True, gitlab_token="operator-token"))


def connect_forge(conn, config, forge="gitlab", *, kind="user", **fields):
    from istota.credentials.forge_accounts import Owner, save_account
    save_account(conn, config, Owner(kind, "bob"), forge,
                 {"url": f"https://{forge}.example", "token": FORGE_TOKENS[forge], **fields}, actor="bob")


def disconnect_forge(conn, config, forge="gitlab"):
    from istota.credentials.forge_accounts import Owner, delete_account
    assert delete_account(conn, config, Owner("user", "bob"), forge, actor="bob")


def bound(conn, name="forge.gitlab"):
    from istota.credentials.broker.bindings import get_binding
    binding = get_binding(conn, "bob", name)
    return binding and binding["hosts"]


class TestTheGrantOnConnectingAForge:
    def test_it_covers_every_room_and_scheduled_work_once(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config)
            grant = grants.get_grant(conn, "bob", "forge.gitlab")
            assert (grant["scope_mode"], grant["allow_scheduled"], grant["allow_http"]) == ("all", True, False)
            assert bound(conn) == ["gitlab.example"]
            # A second save is a new token for the tasks that hold this grant.
            connect_forge(conn, forge_config, token="another-token")
            assert grants.get_grant(conn, "bob", "forge.gitlab")["policy_revision"] == grant["policy_revision"]

    def test_a_revoke_holds(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config)
            grants.revoke_grant(conn, "bob", "forge.gitlab")
            connect_forge(conn, forge_config)
            disconnect_forge(conn, forge_config)
            connect_forge(conn, forge_config)
            assert grants.get_grant(conn, "bob", "forge.gitlab") is None
            assert bound(conn) == ["gitlab.example"]

    @pytest.mark.parametrize("marker,granted", [
        (grants.AUTO_GRANT_DECLINED, False), (grants.AUTO_GRANT_DONE, False),
        (grants.AUTO_GRANT_PENDING, True), (grants.AUTO_GRANT_PREEXISTING, True),
    ])
    def test_the_marker_decides(self, database, forge_config, marker, granted):
        with db.get_db(database) as conn:
            db.kv_set(conn, "bob", grants.NAMESPACE, grants.AUTO_GRANT_PREFIX + "forge.gitlab", marker)
            connect_forge(conn, forge_config)
            assert (grants.get_grant(conn, "bob", "forge.gitlab") is not None) is granted

    def test_a_narrowed_grant_is_not_widened(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config)
            grants.put_grant(conn, "bob", "forge.gitlab", scope_mode="rooms", rooms=["room-a"])
            connect_forge(conn, forge_config, url="https://moved.example")
            assert grants.get_grant(conn, "bob", "forge.gitlab")["rooms"] == ["room-a"]
            assert bound(conn) == ["moved.example"]

    def test_a_disconnect_unbinds_and_leaves_the_grant(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config)
            disconnect_forge(conn, forge_config)
            assert bound(conn) is None
            assert grants.get_grant(conn, "bob", "forge.gitlab") is not None
            # With no site it is in no new task's snapshot.
            identifier = db.create_task(conn, user_id="bob", prompt="test", source_type="talk",
                                        conversation_token="room-a")
            assert grants.ensure_credential_grants(conn, identifier, "bob") == {}

    def test_the_other_forge_keeps_its_binding_and_its_revoke(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config, "github", url="https://github.com")
            grants.revoke_grant(conn, "bob", "forge.github")
            connect_forge(conn, forge_config)
            assert bound(conn, "forge.github") == ["api.github.com", "github.com"]
            disconnect_forge(conn, forge_config)
            assert bound(conn, "forge.github") == ["api.github.com", "github.com"]
            assert grants.get_grant(conn, "bob", "forge.github") is None

    def test_the_other_forge_is_left_alone_when_its_row_cannot_be_read(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config, "github", url="https://github.com")
            conn.execute("UPDATE forge_accounts SET sealed='junk' WHERE name='github'")
            connect_forge(conn, forge_config)
            assert bound(conn, "forge.github") == ["api.github.com", "github.com"]

    @pytest.mark.parametrize("broker_on", [True, False])
    def test_it_comes_before_the_one_time_grant_and_takes_nothing_from_it(
            self, database, forge_config, broker_on):
        """With the broker off as well: one that is turned on later may have had its one time."""
        forge_config.security.credential_broker.enabled = broker_on
        secrets_store.upsert_secret(database, "bob", "vault_entries", "portal", "fixture-password",
                                    binding=parse_binding("https://portal.example", {}, []))
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config)
            assert grants.get_grant(conn, "bob", "forge.gitlab") is not None
            assert grants.get_grant(conn, "bob", "portal") is None
            grants.revoke_grant(conn, "bob", "forge.gitlab")
            assert grants.grant_what_exists(conn, "bob") == 1
            assert grants.get_grant(conn, "bob", "portal") is not None
            assert grants.get_grant(conn, "bob", "forge.gitlab") is None

    def test_a_groups_account_is_nobodys_credential(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config, kind="group")
            for table in ("credential_bindings", "credential_grants"):
                assert conn.execute(f"SELECT count(*) FROM {table} WHERE user_id='bob'").fetchone()[0] == 0

    def test_the_row_the_binding_and_the_grant_are_one_write(self, database, forge_config):
        with db.get_db(database) as conn:
            connect_forge(conn, forge_config)
            conn.rollback()
            assert bound(conn) is None
            assert grants.get_grant(conn, "bob", "forge.gitlab") is None
            assert conn.execute("SELECT count(*) FROM forge_accounts").fetchone()[0] == 0


class TestTheCheckOfAUsersOwnForge:
    @pytest.fixture
    def check_own(self, database, forge_config):
        """The live check for a task of bob's that started with his account."""
        from istota import permissions
        from istota.credentials.forge_accounts import Owner, load_accounts, with_forge_accounts
        with db.get_db(database) as conn:
            permissions.grant(conn, "user", "bob", "develop", by="alice")
            connect_forge(conn, forge_config)
            identifier = db.create_task(conn, user_id="bob", prompt="test", source_type="talk",
                                        conversation_token="room-a")
            grants.ensure_credential_grants(conn, identifier, "bob")
        started = with_forge_accounts(forge_config, load_accounts(forge_config, Owner("user", "bob")))

        def check_own(conn, *, config=started, own_accounts=True, host="gitlab.example"):
            return grants.check_credential_grant(
                conn, identifier, "bob", "forge.gitlab", host, "authorization",
                config=config, own_accounts=own_accounts)
        return check_own

    def test_the_permission_is_asked_live(self, database, check_own):
        from istota import permissions
        with db.get_db(database) as conn:
            assert check_own(conn) is None
            assert check_own(conn, host="elsewhere.example") == "credential_not_bound"
            permissions.revoke(conn, "user", "bob", "develop")
            assert check_own(conn) == "credential_not_granted"

    def test_an_account_the_task_did_not_start_with_is_refused(self, database, forge_config, check_own):
        from istota.credentials.forge_accounts import with_forge_accounts
        with db.get_db(database) as conn:
            assert check_own(conn, config=with_forge_accounts(forge_config, {})) == "credential_changed"
            assert check_own(conn, config=None) == "credential_not_granted"

    def test_the_operators_account_stays_with_admins(self, database, forge_config, check_own):
        with db.get_db(database) as conn:
            assert check_own(conn, config=forge_config, own_accounts=False) == "credential_not_granted"


def test_the_brokers_forge_names_are_the_forges_one_can_connect():
    from istota.credentials.broker.bindings import FORGE_CREDENTIALS
    from istota.credentials.forge_accounts import CONNECTABLE
    assert FORGE_CREDENTIALS == {"forge." + forge: forge for forge in CONNECTABLE}
