"""The browsers a relic's owner let in: their rows, and what each of them may open."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from istota import db, user_profiles
from istota.config import UserConfig
from istota.lib.tokens import hash_token
from istota.maintenance import removal_archive
from istota.relics import store
from istota.webui import auth

PAGE = b"<!doctype html><h1>Syllables</h1>"


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db", workspace_mount_path=None,
        users={"alice": UserConfig(), "bob": UserConfig()},
    )
    db.init_db(cfg.db_path)
    for user in ("alice", "bob"):
        user_profiles.ensure_profile(cfg.db_path, user)
    return cfg


@pytest.fixture
def path(config):
    return config.db_path


@pytest.fixture
def relic(path):
    return _save(path)


def _save(path, user="alice", slug="syllables"):
    return store.save(path, user, slug=slug, title="Syllables", source_path=f"games/{slug}.html",
                      content=PAGE, max_per_user=50)


def allow(path, relic, label="Safari on iPhone"):
    with db.get_db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return store.allow_device(conn, relic.user_id, relic.id, label)


def _rows(path):
    with db.get_db(path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM relic_devices ORDER BY id")]


def _age(path, column, days):
    with db.get_db(path) as conn:
        conn.execute(f"UPDATE relic_devices SET {column} = datetime('now', ?)", (f"-{days} days",))


# --- a device ----------------------------------------------------------------


def test_only_digests_are_stored(path, relic):
    cookie = allow(path, relic)
    key = store.device_for_cookie(path, relic.id, cookie).launch_key
    [row] = _rows(path)
    assert len(cookie) >= 40 and len(key) >= 40 and cookie != key
    assert (row["cookie_hash"], row["launch_hash"]) == (hash_token(cookie), hash_token(key))
    assert not any(secret in str(value) for value in row.values() for secret in (cookie, key))
    assert (row["relic_id"], row["user_id"], row["label"]) == (relic.id, "alice", "Safari on iPhone")


def test_a_device_opens_its_relic_and_no_other(path, relic):
    other = _save(path, slug="other")
    cookie = allow(path, relic)
    device = store.device_for_cookie(path, relic.id, cookie)
    assert (device.relic_id, device.user_id) == (relic.id, "alice")
    assert store.device_for_cookie(path, other.id, cookie) is None
    for value in ("", "x", cookie + "x", cookie[:-1], cookie.swapcase(), "ż" * 43, "x" * 100_000):
        assert store.device_for_cookie(path, relic.id, value) is None


def test_the_launch_key_is_as_good_as_the_cookie_and_stays_the_same(path, relic):
    """An icon with a storage of its own keeps the key as its cookie, and its manifest names the same key."""
    cookie = allow(path, relic)
    device = store.device_for_cookie(path, relic.id, cookie)
    launched = store.device_for_launch_key(path, relic.id, device.launch_key)
    assert launched.id == device.id
    assert store.device_for_cookie(path, relic.id, device.launch_key).launch_key == device.launch_key
    # What the address holds is the key alone: the cookie is no key.
    assert store.device_for_launch_key(path, relic.id, cookie) is None


def test_neither_secret_is_in_a_device_s_text(path, relic):
    cookie = allow(path, relic)
    device = store.device_for_cookie(path, relic.id, cookie)
    assert device.launch_key not in repr(device) and cookie not in repr(device)


def test_the_last_use_is_kept_to_the_minute(path, relic):
    cookie = allow(path, relic)
    assert _rows(path)[0]["last_used_at"] is None
    store.device_for_cookie(path, relic.id, cookie)
    first = _rows(path)[0]["last_used_at"]
    assert first is not None
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_devices SET last_used_at = datetime('now', '-30 seconds')")
    recent = _rows(path)[0]["last_used_at"]
    store.device_for_cookie(path, relic.id, cookie)
    assert _rows(path)[0]["last_used_at"] == recent
    _age(path, "last_used_at", 1)
    store.device_for_cookie(path, relic.id, cookie)
    assert _rows(path)[0]["last_used_at"] >= first


def test_a_device_still_opens_while_the_database_is_being_written(path, relic):
    cookie = allow(path, relic)
    writer = sqlite3.connect(path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        assert store.device_for_cookie(path, relic.id, cookie) is not None
    finally:
        writer.rollback()
        writer.close()


# --- when it ends --------------------------------------------------------------


def test_a_removed_device_is_out_at_once(path, relic):
    cookie, kept = allow(path, relic), allow(path, relic)
    [other, device] = store.list_devices(path, "alice", relic.id)
    assert store.remove_device(path, "bob", relic.id, device.id) is False
    assert store.remove_device(path, "alice", relic.id, 999) is False
    key = store.device_for_cookie(path, relic.id, cookie).launch_key
    assert store.remove_device(path, "alice", relic.id, device.id) is True
    assert store.device_for_cookie(path, relic.id, cookie) is None
    assert store.device_for_launch_key(path, relic.id, key) is None
    assert store.device_for_cookie(path, relic.id, kept).id == other.id


@pytest.mark.parametrize("column", ["created_at", "last_used_at"])
def test_a_device_not_used_for_400_days_is_out(path, relic, column):
    cookie = allow(path, relic)
    if column == "last_used_at":
        _age(path, "created_at", 900)
    _age(path, column, 399)
    assert store.device_for_cookie(path, relic.id, cookie) is not None
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_devices SET last_used_at = NULL")
    _age(path, "created_at", 401)
    if column == "last_used_at":
        _age(path, column, 401)
    assert store.device_for_cookie(path, relic.id, cookie) is None


@pytest.mark.parametrize("signed_in_by_email", [True, False])
def test_sign_out_everywhere_ends_devices(path, relic, signed_in_by_email):
    if signed_in_by_email:
        auth.upsert_identity(path, "alice", "alice@example.com")
    cookie = allow(path, relic)
    assert store.device_for_cookie(path, relic.id, cookie) is not None
    with db.get_db(path) as conn:
        auth.retire_sessions_in(conn, "alice")
    assert store.device_for_cookie(path, relic.id, cookie) is None
    assert store.device_for_cookie(path, relic.id, allow(path, relic)) is not None


def test_a_new_password_ends_devices_and_a_disabled_login_has_none(path, relic):
    auth.upsert_identity(path, "alice", "alice@example.com")
    cookie = allow(path, relic)
    with db.get_db(path) as conn:
        conn.execute("UPDATE web_auth_identities SET credential_epoch = credential_epoch + 1")
    assert store.device_for_cookie(path, relic.id, cookie) is None
    cookie = allow(path, relic)
    with db.get_db(path) as conn:
        conn.execute("UPDATE web_auth_identities SET disabled = 1")
    assert store.device_for_cookie(path, relic.id, cookie) is None
    with pytest.raises(store.RelicError) as refused:
        allow(path, relic)
    assert refused.value.reason == "not_found"


# --- how many ------------------------------------------------------------------


def test_a_relic_has_at_most_ten_devices(path, relic):
    cookies = [allow(path, relic, f"Browser {n}") for n in range(store.MAX_DEVICES)]
    with pytest.raises(store.RelicError) as refused:
        allow(path, relic)
    assert refused.value.reason == "too_many_devices"
    assert [store.device_for_cookie(path, relic.id, cookie) is None for cookie in cookies] == [False] * 10
    assert len(_rows(path)) == store.MAX_DEVICES == 10
    # Another relic has ten of its own, and one taken off makes room.
    allow(path, _save(path, slug="other"))
    store.remove_device(path, "alice", relic.id, store.list_devices(path, "alice", relic.id)[0].id)
    allow(path, relic)


def test_a_device_that_ended_takes_no_place(path, relic):
    for _ in range(store.MAX_DEVICES):
        allow(path, relic)
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_devices SET created_at = datetime('now', '-401 days') WHERE id = 1")
        conn.execute("UPDATE relic_devices SET epoch = epoch + 1 WHERE id = 2")
    assert len(store.list_devices(path, "alice", relic.id)) == 8
    allow(path, relic)
    assert len(_rows(path)) == 9


def test_two_taps_at_once_do_not_pass_the_limit(path, relic):
    for _ in range(store.MAX_DEVICES - 1):
        allow(path, relic)

    def tap(_):
        try:
            return allow(path, relic)
        except store.RelicError as exc:
            return exc.reason

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(tap, range(4)))
    assert answers.count("too_many_devices") == 3 and len(_rows(path)) == store.MAX_DEVICES


def test_only_the_owner_s_relic_can_be_opened_to_a_device(path, relic):
    with db.get_db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for user, relic_id in (("bob", relic.id), ("alice", "f" * 16)):
            with pytest.raises(store.RelicError) as refused:
                store.allow_device(conn, user, relic_id, "x")
            assert refused.value.reason == "not_found"
    assert _rows(path) == []


def test_the_list_is_the_owner_s_newest_first(path, relic):
    allow(path, relic, "Safari on iPad")
    cookie = allow(path, relic, "Chrome on Android")
    store.device_for_cookie(path, relic.id, cookie)
    second, first = store.list_devices(path, "alice", relic.id)
    assert (first.label, second.label) == ("Safari on iPad", "Chrome on Android")
    assert first.last_used_at is None and second.last_used_at
    assert first.launch_key == second.launch_key == ""
    assert store.list_devices(path, "bob", relic.id) == []


# --- foreign keys are off, so every deletion takes the devices itself -----------


def test_removing_a_relic_takes_its_devices(path, relic):
    cookie, other = allow(path, relic), _save(path, slug="other")
    kept = allow(path, other)
    store.remove(path, "alice", relic.id)
    assert [row["relic_id"] for row in _rows(path)] == [other.id]
    assert store.device_for_cookie(path, relic.id, cookie) is None
    assert store.device_for_cookie(path, other.id, kept) is not None


def test_a_device_whose_relic_is_gone_opens_nothing_and_is_swept(path, relic):
    cookie = allow(path, relic)
    kept = _save(path, slug="other")
    allow(path, kept)
    with db.get_db(path) as conn:
        conn.execute("DELETE FROM relics WHERE id = ?", (relic.id,))
    assert store.device_for_cookie(path, relic.id, cookie) is None
    store.reconcile(path)
    assert [row["relic_id"] for row in _rows(path)] == [kept.id]


def test_reconcile_sweeps_devices_that_ended(path, relic):
    for _ in range(3):
        allow(path, relic)
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_devices SET created_at = datetime('now', '-401 days') WHERE id = 1")
        conn.execute("UPDATE relic_devices SET epoch = epoch + 1 WHERE id = 2")
    store.reconcile(path)
    assert [row["id"] for row in _rows(path)] == [3]


def test_a_removed_user_s_devices_go_and_are_not_archived(config, path, relic):
    allow(path, relic)
    bobs = _save(path, user="bob")
    allow(path, bobs)
    # Left by a deletion that forgot it: the user's, and of a relic already gone.
    with db.get_db(path) as conn:
        conn.execute("INSERT INTO relic_devices (relic_id, user_id, cookie_hash, launch_hash, label, epoch) "
                     "VALUES ('gone', 'alice', 'a', 'b', 'x', 0)")
    report = removal_archive.remove_user(config, "alice")
    assert report.complete, report.problems
    assert [row["user_id"] for row in _rows(path)] == ["bob"]
    with sqlite3.connect(report.archive / removal_archive.ROWS_FILE) as conn:
        assert conn.execute("SELECT count(*) FROM relics").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name = 'relic_devices'").fetchone()[0] == 0


def test_an_older_database_gets_the_table(path, relic):
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE relic_devices")
    db.init_db(path)
    assert store.device_for_cookie(path, relic.id, allow(path, relic)) is not None
