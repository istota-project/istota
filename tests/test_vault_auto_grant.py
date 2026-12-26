"""ISSUE-590: a KeePass entry the sync sees for the first time is granted.

The grant is made once per entry. A grant the user narrows or deletes stays
as they left it, an entry tagged ``istota:nogrant`` or found under
``generated/`` is never granted by the sync (a task's ``vault_create`` grants
its own entry to its conversation, ISSUE-684), and an entry stored before auto-grant existed
is left with whatever grant it had. Nothing is granted from a file with no
``istota`` group, and an entry deleted and restored keeps the decision made
the first time.
"""

import pytest

from istota import db, doctor
from istota.credentials import store as secrets_store
from istota.config import Config
from istota.credentials.broker import grants
from istota.credentials.broker.bindings import parse_binding
from tests.test_kdbx_import_read import _new_db


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    path = tmp_path / "data.db"
    db.init_db(path)
    return path


def _vault(tmp_path):
    kp, path = _new_db(tmp_path)
    return kp, path, kp.add_group(kp.root_group, "istota")


def _sync(database, path):
    from istota.credentials import kdbx_import
    from tests.test_kdbx_import_read import PASSPHRASE
    data = path.read_bytes()
    preview = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    selected = [i.name for i in preview.items if i.status in ("new", "changed")]
    if selected:
        return kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=selected,
                                 expected_digest=preview.digest, actor="import")


def _grant(database, name):
    with db.get_db(database) as conn:
        return grants.get_grant(conn, "alice", name)


def test_a_new_entry_with_a_url_is_granted(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    grant = _grant(database, "nebula")
    assert grant is not None
    assert grant["scope_mode"] == "all"
    assert grant["allow_scheduled"] is True
    # The field rows share the entry's grant rather than getting their own.
    assert _grant(database, "nebula_username") == grant


def test_an_entry_without_a_url_is_granted_once_it_gets_one(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password")
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None
    entry.url = "https://nebula.example"
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is not None


def test_a_deleted_or_narrowed_grant_does_not_come_back(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    other = kp.add_entry(group, "pulsar", "alice", "fixture-password", url="https://pulsar.example")
    kp.save()
    _sync(database, path)
    with db.get_db(database) as conn:
        grants.delete_grant(conn, "alice", "nebula")
        narrowed = grants.put_grant(conn, "alice", "pulsar", scope_mode="rooms", rooms=["room-a"])
    entry.password = "changed-password"
    other.password = "changed-password"
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None
    assert _grant(database, "pulsar") == narrowed


def test_a_nogrant_tag_keeps_the_entry_ungranted_until_it_is_removed(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    entry.tags = ["istota:nogrant"]
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None
    entry.tags = []
    entry.password = "updated-value"
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is not None


def test_an_entry_the_sync_finds_under_generated_is_not_granted(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    generated = kp.add_group(group, "Generated")
    kp.add_entry(generated, "signup", "alice", "fixture-password", url="https://signup.example")
    kp.save()
    _sync(database, path)
    assert _grant(database, "generated_signup") is None


def test_an_entry_stored_before_auto_grant_is_left_alone(tmp_path, database):
    binding = parse_binding("https://nebula.example", {}, [])
    secrets_store.upsert_secret(database, "alice", "vault_entries", "nebula", "fixture-password",
                                binding=dict(binding, credential="nebula"))
    kp, path, group = _vault(tmp_path)
    kp.add_entry(group, "nebula", "", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None


def test_an_entry_removed_and_added_again_keeps_its_first_decision(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    with db.get_db(database) as conn:
        grants.delete_grant(conn, "alice", "nebula")
    kp.delete_entry(entry)
    kp.save()
    _sync(database, path)
    kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None


def test_restoring_an_old_copy_of_the_file_does_not_widen_a_narrowed_grant(tmp_path, database):
    # A task can delete and rewrite the file, though it cannot open it.
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    with db.get_db(database) as conn:
        grants.put_grant(conn, "alice", "nebula", scope_mode="rooms", rooms=["room-a"])
    kept = path.read_bytes()
    kp.delete_entry(entry)
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula")["rooms"] == ["room-a"]
    path.write_bytes(kept)
    _sync(database, path)
    assert _grant(database, "nebula")["rooms"] == ["room-a"]


def test_a_file_with_no_istota_group_grants_nothing_until_it_is_scoped(tmp_path, database):
    kp, path = _new_db(tmp_path)
    entry = kp.add_entry(kp.root_group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None
    group = kp.add_group(kp.root_group, "istota")
    kp.move_entry(entry, group)
    entry.password = "changed-after-scoping"
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is not None


def test_a_readable_entry_with_no_site_gets_access_and_an_unreadable_one_does_not(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    readable = kp.add_entry(group, "nebula", "", "fixture-password")
    readable.tags = ["istota:reveal"]
    kp.add_entry(group, "pulsar", "", "fixture-password")
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is not None
    assert _grant(database, "pulsar") is None


def test_grant_existing_skips_an_opted_out_entry(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    entry.tags = ["istota:nogrant"]
    kp.save()
    _sync(database, path)
    with db.get_db(database) as conn:
        assert grants.grant_what_exists(conn, "alice") == 0
    assert _grant(database, "nebula") is None


def test_doctor_counts_neither_auto_granted_nor_opted_out_entries(tmp_path, database, monkeypatch):
    config = Config(db_path=database, temp_dir=tmp_path / "temp")
    config.security.credential_broker.enabled = True
    config.security.network.enabled = True
    monkeypatch.setattr(doctor, "_deployment_sandboxing", lambda *args: (True, ""))
    kp, path, group = _vault(tmp_path)
    kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    opted_out = kp.add_entry(group, "pulsar", "alice", "fixture-password", url="https://pulsar.example")
    opted_out.tags = ["istota:nogrant"]
    kp.save()
    _sync(database, path)
    results = {r.name: r for r in doctor.check_credential_broker(config, False)}
    bindings = results["security.credential_broker.bindings"]
    assert bindings.status == doctor.OK, bindings.detail


def _unscoped_then_scoped(tmp_path, database, decide):
    """An entry first seen by an unscoped read, decided on, then imported scoped (ISSUE-1198)."""
    kp, path = _new_db(tmp_path)
    entry = kp.add_entry(kp.root_group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None
    decide()
    group = kp.add_group(kp.root_group, "istota")
    kp.move_entry(entry, group)
    entry.password = "rotated-password"
    kp.save()
    _sync(database, path)
    return _grant(database, "nebula")


def _settings(database, action, name="", payload=None):
    from istota.webui import app as web

    original = web._config
    web._config = Config(db_path=database)
    try:
        return web._credential_settings("alice", action, name, payload)
    finally:
        web._config = original


def test_a_grant_existing_grant_revoked_stays_revoked_after_a_scoped_import(tmp_path, database):
    def decide():
        with db.get_db(database) as conn:
            assert grants.grant_what_exists(conn, "alice") == 1
        with db.get_db(database) as conn:
            grants.delete_grant(conn, "alice", "nebula")

    assert _unscoped_then_scoped(tmp_path, database, decide) is None


def test_a_settings_grant_revoked_in_settings_stays_revoked_after_a_scoped_import(tmp_path, database):
    def decide():
        _settings(database, "save", "nebula", {"scope_mode": "rooms", "rooms": []})
        assert _grant(database, "nebula") is not None
        _settings(database, "delete", "nebula")

    assert _unscoped_then_scoped(tmp_path, database, decide) is None


def test_a_settings_revoke_settles_a_grant_left_pending_by_an_older_release(tmp_path, database):
    def decide():
        with db.get_db(database) as conn:
            grants.put_grant(conn, "alice", "nebula")
            db.kv_set(conn, "alice", grants.NAMESPACE, "auto:nebula", grants.AUTO_GRANT_PENDING)
        _settings(database, "delete", "nebula")

    assert _unscoped_then_scoped(tmp_path, database, decide) is None


def test_a_settings_revoke_of_an_ungranted_entry_decides_nothing(tmp_path, database):
    def decide():
        _settings(database, "delete", "nebula")
        with db.get_db(database) as conn:
            assert grants.auto_grant_marker(conn, "alice", "nebula") == grants.AUTO_GRANT_PENDING

    assert _unscoped_then_scoped(tmp_path, database, decide) is not None


def test_a_hand_grant_keeps_a_declined_marker_for_the_export_and_doctor(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    entry.tags = ["istota:nogrant"]
    kp.save()
    _sync(database, path)
    _settings(database, "save", "nebula", {"scope_mode": "rooms", "rooms": []})
    _settings(database, "delete", "nebula")
    with db.get_db(database) as conn:
        assert grants.auto_grant_marker(conn, "alice", "nebula") == grants.AUTO_GRANT_DECLINED
    entry.password = "rotated-password"
    kp.save()
    _sync(database, path)
    assert _grant(database, "nebula") is None


def _preview(database, path):
    from istota.credentials import kdbx_import
    from tests.test_kdbx_import_read import PASSPHRASE
    return {i.name: i for i in kdbx_import.preview(database, "alice", path.read_bytes(), PASSPHRASE).items}


def _shop_left_without_access(tmp_path, database):
    """A credential typed in Settings with no access, after the baseline was taken (ISSUE-1359)."""
    from istota.credentials import local

    kp, path, group = _vault(tmp_path)
    kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    with db.get_db(database) as conn:
        local.create(conn, "alice", local.LocalCredential(
            name="shop", value="typed-value", url="https://shop.example"))
    assert _grant(database, "shop") is None
    return kp, path, group


def test_a_changed_entry_does_not_grant_a_credential_the_user_left_without_access(tmp_path, database):
    kp, path, group = _shop_left_without_access(tmp_path, database)
    shop = kp.add_entry(group, "shop", "", "new-password", url="https://shop.example")
    kp.save()
    item = _preview(database, path)["shop"]
    assert (item.status, item.gets_access) == ("changed", False)
    assert _sync(database, path).granted == []
    assert _grant(database, "shop") is None
    # The first import must not leave a marker that the second one acts on.
    shop.password = "newer-password"
    kp.save()
    _sync(database, path)
    assert _grant(database, "shop") is None


def test_an_unscoped_change_does_not_leave_a_marker_a_scoped_one_acts_on(tmp_path, database):
    from istota.credentials import local

    kp, path = _new_db(tmp_path)
    kp.add_entry(kp.root_group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    with db.get_db(database) as conn:
        local.create(conn, "alice", local.LocalCredential(
            name="shop", value="typed-value", url="https://shop.example"))
    shop = kp.add_entry(kp.root_group, "shop", "", "new-password", url="https://shop.example")
    kp.save()
    _sync(database, path)
    kp.move_entry(shop, kp.add_group(kp.root_group, "istota"))
    shop.password = "newer-password"
    kp.save()
    _sync(database, path)
    assert _grant(database, "shop") is None


def test_the_preview_and_the_result_name_every_entry_that_gets_access(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.add_entry(group, "siteless", "alice", "fixture-password")
    tagged = kp.add_entry(group, "pulsar", "alice", "fixture-password", url="https://pulsar.example")
    tagged.tags = ["istota:nogrant"]
    kp.save()
    assert {n for n, i in _preview(database, path).items() if i.gets_access} == {"nebula"}
    assert _sync(database, path).granted == ["nebula"]
    tagged.tags = []
    tagged.password = "updated-value"
    kp.save()
    assert {n for n, i in _preview(database, path).items() if i.gets_access} == {"pulsar"}
    assert _sync(database, path).granted == ["pulsar"]


def test_a_grant_the_user_revoked_is_not_named_as_new_access(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    entry = kp.add_entry(group, "nebula", "alice", "fixture-password", url="https://nebula.example")
    kp.save()
    _sync(database, path)
    _settings(database, "delete", "nebula")
    entry.password = "rotated-password"
    kp.save()
    assert _preview(database, path)["nebula"].gets_access is False
    assert _sync(database, path).granted == []


def test_a_tag_on_a_changed_entry_leaves_no_marker_that_its_removal_acts_on(tmp_path, database):
    kp, path, group = _shop_left_without_access(tmp_path, database)
    shop = kp.add_entry(group, "shop", "", "new-password", url="https://shop.example")
    shop.tags = ["istota:nogrant"]
    kp.save()
    _sync(database, path)
    shop.tags = []
    shop.password = "newer-password"
    kp.save()
    assert _preview(database, path)["shop"].gets_access is False
    assert _sync(database, path).granted == []
    assert _grant(database, "shop") is None


def test_the_preview_and_the_import_agree_where_two_entries_make_one_name(tmp_path, database):
    kp, path, group = _vault(tmp_path)
    first = kp.add_entry(group, "shop", "", "fixture-password", url="https://old.example")
    first.set_custom_property("pin", "1234")
    first.tags = ["istota:nogrant"]
    kp.save()
    _sync(database, path)
    first.password, first.url, first.tags = "one", "", []
    first.set_custom_property("pin", "")
    twin = kp.add_entry(group, "Shop", "", "two")
    twin.set_custom_property("pin", "")
    twin.set_custom_property("zone", "eu")
    kp.save()
    item = _preview(database, path)["shop"]
    assert item.status == "changed"
    assert _sync(database, path).granted == (["shop"] if item.gets_access else [])
    assert (_grant(database, "shop") is not None) == item.gets_access
