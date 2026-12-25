"""Stateless import through the parser and encrypted store."""
from istota.credentials import kdbx_import as credential_read
import io
from dataclasses import asdict

import pytest

from istota import db
from istota.credentials import generated, store
from istota.credentials.broker import bindings, grants
from tests.support.kdbx import create_database

PASSPHRASE = "SENTINEL-import-passphrase-7f3a"
OTP = "otpauth://totp/Example?secret=JBSWY3DPEHPK3PXP&issuer=Example"


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


def kdbx(entries, *, scoped=True, keyfile=None):
    out = io.BytesIO()
    kp = create_database(out, password=PASSPHRASE,
                         keyfile=io.BytesIO(keyfile) if keyfile is not None else None)
    group = kp.add_group(kp.root_group, "istota") if scoped else kp.root_group
    for spec in entries:
        spec = dict(spec)
        target = group
        if spec.pop("generated", False):
            target = kp.find_groups(name="generated", first=True) or kp.add_group(group, "generated")
        otp, recovery, tags = spec.pop("otp", None), spec.pop("recovery", None), spec.pop("tags", None)
        entry = kp.add_entry(target, username=spec.pop("username", ""),
                             password=spec.pop("password", "fixture-value"), **spec)
        if otp is not None:
            entry.otp = otp
        if recovery:
            entry.set_custom_property(generated.RECOVERY_FIELD, recovery, protect=True)
        if tags:
            entry.tags = tags
    if scoped:
        kp.add_entry(kp.root_group, "outside", "", "not-imported")
    out = io.BytesIO()
    kp.save(out)
    return out.getvalue()


def seed(path, name, value, *, source="local", owner=None, url=""):
    store.set_secret(path, "alice", "vault_entries", name, value,
                     binding={**bindings.parse_binding(url, {}, [], source=source),
                              "credential": owner or name})


def test_preview_groups_and_selected_apply(database, caplog):
    from istota.credentials import kdbx_import
    seed(database, "changed", "fresh-value")
    seed(database, "changed_username", "old-user", owner="changed")
    seed(database, "same", "fixture-value")
    seed(database, "conflict", "config-value", source="config")
    seed(database, "untouched", "keep-me")
    data = kdbx([{"title": n} for n in ("new", "changed", "same", "conflict")]
                + [{"title": "empty", "password": ""}])
    preview = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    items = {i.name: i for i in preview.items}
    assert {n: i.status for n, i in items.items()} == {
        "new": "new", "changed": "changed", "same": "unchanged",
        "conflict": "conflict", "empty": "skipped"}
    assert items["new"].default_selected
    assert not items["changed"].default_selected
    # The file has no username for it, which is not a request to delete the stored one (ISSUE-1360).
    assert items["changed"].changed_fields == ("value",)
    assert items["changed"].kept_fields == ("username",)
    assert items["conflict"].reason == "name_taken_config"
    assert "fresh-value" not in repr(asdict(preview))
    result = kdbx_import.apply(database, "alice", data, PASSPHRASE,
                               selected=["new", "changed", "conflict", "same"],
                               expected_digest=preview.digest, actor="import")
    assert result.imported == ["new", "changed"]
    assert result.not_imported == {"conflict": "conflict", "same": "unchanged"}
    assert store.get_secret(database, "alice", "vault_entries", "changed_username") == "old-user"
    assert store.get_secret(database, "alice", "vault_entries", "untouched") == "keep-me"
    with db.get_db(database) as conn:
        assert bindings.get_binding(conn, "alice", "new")["source"] == "local"
        assert conn.execute("SELECT count(*) FROM credential_audit").fetchone()[0] == 3
        assert conn.execute("SELECT count(*) FROM secrets_history WHERE actor='import'").fetchone()[0] == 1
        assert PASSPHRASE not in "\n".join(conn.iterdump())
    assert PASSPHRASE not in caplog.text


def test_grants_generated_and_replacement(database):
    from istota.credentials import kdbx_import
    data = kdbx([{"title": "portal", "url": "https://portal.example", "otp": OTP},
                 {"title": "declined", "url": "https://portal.example", "tags": ["istota:nogrant"]},
                 {"title": "account", "generated": True, "url": "https://portal.example",
                  "otp": OTP, "recovery": "first-code\nsecond-code"}])
    preview = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    selected = [i.name for i in preview.items if i.default_selected]
    kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=selected,
                      expected_digest=preview.digest, actor="import")
    with db.get_db(database) as conn:
        assert grants.get_grant(conn, "alice", "portal") is not None
        assert grants.get_grant(conn, "alice", "declined") is None
        assert grants.get_grant(conn, "alice", "generated_account") is None
        assert bindings.daemon_only_refusal(conn, "alice", "portal_totp") == "credential_is_otp_seed"
        assert generated.is_generated(conn, "alice", "generated_account")
        assert generated.read_recovery(conn, "alice", "generated_account") == "first-code\nsecond-code"
    assert all(i.status == "unchanged" for i in kdbx_import.preview(database, "alice", data, PASSPHRASE).items)
    changed = kdbx([{"title": "account", "generated": True, "password": "replacement",
                     "url": "https://other.example", "otp": OTP.replace("JBSWY3DPEHPK3PXP", "GEZDGNBVGY3TQOJQ"),
                     "recovery": "replacement-code"}])
    p = kdbx_import.preview(database, "alice", changed, PASSPHRASE)
    assert p.items[0].status == "changed"
    kdbx_import.apply(database, "alice", changed, PASSPHRASE, selected=["generated_account"],
                      expected_digest=p.digest, actor="import")
    with db.get_db(database) as conn:
        assert generated.stored_values(conn, "alice", "generated_account")["password"] == "replacement"
        assert generated.read_recovery(conn, "alice", "generated_account") == "replacement-code"
        with pytest.raises(generated.GeneratedCredentialError, match="otp_already_set"):
            generated.set_otp(conn, "alice", "generated_account", OTP)


def test_digest_selection_and_keyfile(database):
    from istota.credentials import kdbx_import
    key = b"k" * 32
    data = kdbx([{"title": "keyed"}], keyfile=key)
    for supplied in (None, b"x" * 32):
        with pytest.raises(credential_read.VaultLocked):
            kdbx_import.preview(database, "alice", data, PASSPHRASE, keyfile=supplied)
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE, keyfile=key)
    for selected, digest, reason in [(["keyed"], "0" * 64, "import_file_changed"),
                                     ([], p.digest, "import_nothing_selected")]:
        with pytest.raises(ValueError, match=reason):
            kdbx_import.apply(database, "alice", data, PASSPHRASE, keyfile=key,
                              selected=selected, expected_digest=digest, actor="import")
    kdbx_import.apply(database, "alice", data, PASSPHRASE, keyfile=key,
                      selected=["keyed"], expected_digest=p.digest, actor="import")
    assert store.get_secret(database, "alice", "vault_entries", "keyed") == "fixture-value"


def test_conflict_rechecked_and_unselected_kept(database):
    from istota.credentials import kdbx_import
    data = kdbx([{"title": "account", "generated": True}, {"title": "other"}])
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    seed(database, "generated_account", "new-local-value")
    result = kdbx_import.apply(database, "alice", data, PASSPHRASE,
                               selected=["generated_account"], expected_digest=p.digest, actor="import")
    assert result.not_imported == {"generated_account": "conflict"}
    assert store.get_secret(database, "alice", "vault_entries", "generated_account") == "new-local-value"
    assert store.get_secret(database, "alice", "vault_entries", "other") is None


@pytest.mark.parametrize("bound", [False, True])
def test_import_does_not_take_another_owners_member(database, bound):
    from istota.credentials import kdbx_import
    store.set_secret(database, "alice", "vault_entries", "portal_username", "independent",
                     binding={**bindings.parse_binding("", {}, [], source="local"),
                              "credential": "portal_username"} if bound else None)
    data = kdbx([{"title": "portal", "username": "imported"}])
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    assert p.items[0].status == "conflict"
    result = kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=["portal"],
                               expected_digest=p.digest, actor="import")
    assert result.imported == []
    assert store.get_secret(database, "alice", "vault_entries", "portal_username") == "independent"


def test_entry_and_generated_name_collision_is_skipped(database):
    from istota.credentials import kdbx_import
    data = kdbx([{"title": "generated_account"}, {"title": "account", "generated": True}])
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    assert p.items[0].status == "skipped"
    assert p.items[0].reason == credential_read.SKIP_DUPLICATE_NAME
    result = kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=["generated_account"],
                               expected_digest=p.digest, actor="import")
    assert result.imported == []


def test_unscoped_import_has_no_auto_grant_and_is_user_isolated(database):
    from istota.credentials import kdbx_import
    data = kdbx([{"title": "portal", "url": "https://portal.example"}], scoped=False)
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    assert not p.scoped
    kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=["portal"],
                      expected_digest=p.digest, actor="import")
    with db.get_db(database) as conn:
        assert grants.get_grant(conn, "alice", "portal") is None
    assert kdbx_import.preview(database, "bob", data, PASSPHRASE).items[0].status == "new"


def test_legacy_source_compares_as_local(database):
    from istota.credentials import kdbx_import
    seed(database, "portal", "old", source="vault")
    data = kdbx([{"title": "portal"}])
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    assert p.items[0].status == "changed"
    kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=["portal"],
                      expected_digest=p.digest, actor="import")
    with db.get_db(database) as conn:
        assert bindings.get_binding(conn, "alice", "portal")["source"] == "local"


def test_imported_otp_is_refused_at_all_task_read_seams(database, monkeypatch):
    import json
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace
    import h11
    from istota.config import Config
    from istota.credentials import kdbx_import
    from istota.credentials.broker import intercept
    from istota.sandbox import credential_shim
    from istota.sandbox.skill_proxy import SkillProxy
    from tests.test_vault_credential_fetch import request

    data = kdbx([{"title": "portal", "url": "https://portal.example", "otp": OTP}])
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=["portal"],
                      expected_digest=p.digest, actor="import")
    config = Config(db_path=database)
    values = store.get_service_secrets(database, "alice", "vault_entries")
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="imp_") as folder:
        sock = Path(folder) / "s"
        monkeypatch.setenv("ISTOTA_SKILL_PROXY_SOCK", str(sock))
        with SkillProxy(sock, {}, {}, config=config, user_id="alice", vault_credentials=values):
            response = request(sock, {"type": "vault_credential", "name": "portal_totp", "mode": "read"})
            assert response["reason"] == "credential_is_otp_seed"
            assert "JBSWY3DPEHPK3PXP" not in json.dumps(response)
            with pytest.raises(credential_shim.ProxyError, match="credential_is_otp_seed"):
                credential_shim.fetch_credential("portal_totp", "read")
    broker = SimpleNamespace(config=config, user_id="alice", task_id=1)
    request = h11.Request(method="GET", target="/", headers=[
        ("Host", "portal.example"), ("Authorization", "Bearer {{cred:portal_totp}}")])
    with pytest.raises(intercept.Refused, match="credential_is_otp_seed"):
        intercept._headers(broker, request, "portal.example")


def test_generated_import_checks_reserved_member_names(database):
    from istota.credentials import kdbx_import
    seed(database, "generated_account_username", "independent")
    data = kdbx([{"title": "account", "generated": True}])
    p = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    assert p.items[0].status == "conflict"
    result = kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=["generated_account"],
                               expected_digest=p.digest, actor="import")
    assert result.not_imported == {"generated_account": "conflict"}


def _stored(database, name):
    return store.get_secret(database, "alice", "vault_entries", name)


def _import_all(database, data):
    from istota.credentials import kdbx_import
    preview = kdbx_import.preview(database, "alice", data, PASSPHRASE)
    selected = [i.name for i in preview.items if i.status in ("new", "changed")]
    kdbx_import.apply(database, "alice", data, PASSPHRASE, selected=selected,
                      expected_digest=preview.digest, actor="import")
    return {i.name: i for i in preview.items}


def test_a_blank_password_keeps_the_stored_one(database):
    seed(database, "shop", "live-password", url="https://shop.example")
    seed(database, "shop_username", "old-user", owner="shop", url="https://shop.example")
    item = _import_all(database, kdbx([{"title": "shop", "username": "new-user", "password": "",
                                        "url": "https://new.example"}]))["shop"]
    assert item.kept_fields == ("value",)
    assert item.changed_fields == ("url", "username")
    assert item.removed_fields == ()
    assert _stored(database, "shop") == "live-password"
    assert _stored(database, "shop_username") == "new-user"
    with db.get_db(database) as conn:
        # One entry has one set of sites: the kept password goes where the file says.
        assert bindings.get_binding(conn, "alice", "shop")["hosts"] == ["new.example"]


def test_an_oversize_username_keeps_the_stored_one(database):
    seed(database, "shop", "old-password")
    seed(database, "shop_username", "old-user", owner="shop")
    items = _import_all(database, kdbx([{"title": "shop", "username": "x" * 9000, "password": "new"}]))
    assert items["shop_username"].reason == credential_read.SKIP_OVERSIZE_VALUE
    assert items["shop"].kept_fields == ("username",)
    assert _stored(database, "shop") == "new"
    assert _stored(database, "shop_username") == "old-user"


@pytest.mark.parametrize("otp", ["", "otpauth://hotp/x?secret=JBSWY3DP"])
@pytest.mark.parametrize("generated_entry", [False, True])
def test_an_unreadable_two_factor_secret_keeps_the_stored_one(database, generated_entry, otp):
    entry = {"title": "portal", "url": "https://portal.example", "generated": generated_entry}
    _import_all(database, kdbx([{**entry, "otp": OTP}]))
    name = "generated_portal" if generated_entry else "portal"
    before = _stored(database, name + "_totp")
    assert before
    item = _import_all(database, kdbx([{**entry, "password": "new", "otp": otp}]))[name]
    assert item.kept_fields == ("otp",)
    assert _stored(database, name) == "new"
    assert _stored(database, name + "_totp") == before
    with db.get_db(database) as conn:
        assert bindings.daemon_only_refusal(conn, "alice", name + "_totp") == "credential_is_otp_seed"


@pytest.mark.parametrize("generated_entry", [False, True])
def test_a_blank_address_keeps_the_stored_site(database, generated_entry):
    entry = {"title": "portal", "username": "alice", "generated": generated_entry}
    _import_all(database, kdbx([{**entry, "url": "https://portal.example"}]))
    name = "generated_portal" if generated_entry else "portal"
    item = _import_all(database, kdbx([{**entry, "username": "", "password": "new"}]))[name]
    assert item.kept_fields == ("url", "username")
    assert item.hosts == ("portal.example",)
    assert _stored(database, name + "_url") == "https://portal.example"
    assert _stored(database, name + "_username") == "alice"
    with db.get_db(database) as conn:
        for member in (name, name + "_url", name + "_username"):
            binding = bindings.get_binding(conn, "alice", member)
            assert binding["hosts"] == ["portal.example"]
            assert binding["source"] == ("generated" if generated_entry else "local")


def test_a_field_the_file_no_longer_has_is_removed_and_named(database):
    seed(database, "shop", "old-password")
    seed(database, "shop_pin", "1234", owner="shop")
    seed(database, "shop_totp", OTP, owner="shop")
    item = _import_all(database, kdbx([{"title": "shop", "password": "new"}]))["shop"]
    assert item.removed_fields == ("otp", "pin")
    assert _stored(database, "shop_pin") is None
    assert _stored(database, "shop_totp") is None


def test_a_read_that_stopped_inside_an_entry_removes_nothing(database, monkeypatch):
    seed(database, "shop", "old-password")
    seed(database, "shop_pin", "1234", owner="shop")
    from istota.credentials import kdbx_worker
    # Parsed here, since a patched cap does not reach the child process.
    monkeypatch.setattr(credential_read, "VAULT_MAX_NAMES", 2)
    monkeypatch.setattr(kdbx_worker, "read_vault", lambda data, passphrase, keyfile, **_:
                        credential_read.parse_vault(data, passphrase, keyfile=keyfile))
    item = _import_all(database, kdbx([{"title": "shop", "password": "new"}]))["shop"]
    assert item.removed_fields == ()
    assert _stored(database, "shop_pin") == "1234"


def test_two_entries_making_one_name_leave_a_kept_field_on_its_old_site(database):
    seed(database, "shop", "live-password", url="https://shop.example")
    data = kdbx([{"title": "shop", "password": "", "url": "https://other.example", "otp": OTP},
                 {"title": "Shop", "password": "one-value", "username": "alice"}])
    item = _import_all(database, data)["shop"]
    assert _stored(database, "shop") == "live-password"
    with db.get_db(database) as conn:
        assert bindings.get_binding(conn, "alice", "shop")["hosts"] == ["shop.example"]
    # The first entry's two-factor secret goes to that entry's site, and the preview lists both.
    assert item.hosts == ("other.example", "shop.example")


def test_a_kept_password_does_not_become_readable_by_tasks(database):
    seed(database, "shop", "live-password", url="https://shop.example")
    _import_all(database, kdbx([{"title": "shop", "username": "alice", "password": "",
                                 "url": "https://shop.example", "tags": ["istota:reveal"]}]))
    with db.get_db(database) as conn:
        assert bindings.get_binding(conn, "alice", "shop_username")["revealable"]
        assert not bindings.get_binding(conn, "alice", "shop")["revealable"]
