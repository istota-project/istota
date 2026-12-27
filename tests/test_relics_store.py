"""A relic's file and row: saving, saved data, removal and the hourly reconcile."""

import hashlib
import os
import sqlite3
import stat
import time
from dataclasses import replace

import pytest

from istota import db, user_profiles
from istota.config import UserConfig
from istota.maintenance import removal_archive
from istota.relics import store

PAGE = b"<!doctype html><h1>Syllables</h1>"
OLD = time.time() - 3 * 3600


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


def _save(path, user="alice", slug="syllables", content=PAGE, title="Syllables", limit=50):
    return store.save(path, user, slug=slug, title=title, source_path=f"games/{slug}.html",
                      content=content, max_per_user=limit)


def _file(path, relic):
    return path.parent / "relics" / f"{relic.id}.html"


# --- saving ------------------------------------------------------------------


def test_a_relic_is_a_row_and_a_private_file(path):
    relic = _save(path)
    assert (relic.user_id, relic.slug, relic.title) == ("alice", "syllables", "Syllables")
    assert relic.source_path == "games/syllables.html"
    assert (relic.size, relic.digest) == (len(PAGE), hashlib.sha256(PAGE).hexdigest())
    assert len(relic.id) == 16 and store.valid_id(relic.id)
    assert _file(path, relic).read_bytes() == PAGE == store.read_document(path, relic.id)
    assert stat.S_IMODE(_file(path, relic).stat().st_mode) == 0o600
    assert stat.S_IMODE(_file(path, relic).parent.stat().st_mode) == 0o700


def test_the_same_name_keeps_the_address_and_the_saved_data(path):
    first = _save(path)
    store.merge_data(path, "alice", first.id, store.DataChange(set={"word": "kot"}))
    second = _save(path, content=b"<h1>More words</h1>", title="More words")
    assert (second.id, second.title, second.created_at) == (first.id, "More words", first.created_at)
    assert second.digest != first.digest
    assert store.read_document(path, first.id) == b"<h1>More words</h1>"
    assert store.read_data(path, "alice", first.id) == {"word": "kot"}
    assert [r.id for r in store.list_for_user(path, "alice")] == [first.id]


def test_two_people_may_use_one_name(path):
    assert _save(path).id != _save(path, user="bob").id


@pytest.mark.parametrize("change, reason", [
    ({"slug": "Bad Name"}, "bad_name"),
    ({"slug": ""}, "bad_name"),
    ({"slug": "../x"}, "bad_name"),
    ({"slug": "x\n"}, "bad_name"),
    ({"slug": "a" * 65}, "bad_name"),
    ({"title": " \n "}, "bad_name"),
    ({"content": b"\xff\xfe"}, "not_utf8"),
    ({"content": b"x" * (store.MAX_FILE_BYTES + 1)}, "too_large"),
])
def test_a_refused_save_leaves_the_former_version(path, change, reason):
    relic = _save(path)
    with pytest.raises(store.RelicError) as refused:
        _save(path, **change)
    assert refused.value.reason == reason
    assert store.read_document(path, relic.id) == PAGE
    assert store.list_for_user(path, "alice") == [relic]


def test_a_title_is_one_short_line(path):
    assert _save(path, title=" My\n\ttrip ").title == "My trip"
    assert len(_save(path, title="t" * 500).title) == store.MAX_TITLE_CHARS


def test_the_limit_counts_one_person_s_relics_and_never_stops_an_update(path):
    _save(path, slug="one", limit=2)
    _save(path, slug="two", limit=2)
    _save(path, user="bob", slug="three", limit=2)
    with pytest.raises(store.RelicError) as refused:
        _save(path, slug="three", limit=2)
    assert refused.value.reason == "too_many"
    assert _save(path, slug="two", content=b"new", limit=2).size == 3
    assert len(list((path.parent / "relics").iterdir())) == 3


def test_a_file_that_cannot_be_written_changes_nothing(path, monkeypatch):
    relic = _save(path)

    def full_disk(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "write_bytes_atomic", full_disk)
    with pytest.raises(OSError):
        _save(path, content=b"new", title="New")
    with pytest.raises(OSError):
        _save(path, slug="other")
    assert store.list_for_user(path, "alice") == [relic]
    assert store.read_document(path, relic.id) == PAGE


def test_the_directory_is_under_a_mask_of_every_sandbox(config, path):
    from istota.sandbox.plan import plan_masks

    relic = _save(path)
    masks, refused = plan_masks(config, [])
    assert refused == []
    assert any(_file(path, relic).is_relative_to(mask) for mask in masks)


# --- whose it is -------------------------------------------------------------


def test_only_the_owner_finds_a_relic(path):
    relic = _save(path)
    assert store.get_for_owner(path, "alice", relic.id) == relic
    for user, relic_id in (("bob", relic.id), ("alice", "0" * 16), ("alice", "../" + relic.id), ("alice", "")):
        assert store.get_for_owner(path, user, relic_id) is None
        assert store.read_data(path, user, relic_id) is None
        assert store.merge_data(path, user, relic_id, store.DataChange(set={"a": "b"})) is None
        assert store.remove(path, user, relic_id) is False
    assert store.read_data(path, "alice", relic.id) == {}
    assert store.list_for_user(path, "bob") == []


def test_a_link_in_place_of_the_file_is_not_followed(path, tmp_path):
    relic = _save(path)
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    _file(path, relic).unlink()
    _file(path, relic).symlink_to(secret)
    assert store.read_document(path, relic.id) is None
    assert store.read_document(path, "../secret") is None


# --- saved data --------------------------------------------------------------


def test_devices_changing_different_keys_both_keep_their_change(path):
    relic = _save(path)
    merge = lambda **change: store.merge_data(path, "alice", relic.id, store.DataChange(**change))  # noqa: E731
    assert merge(set={"score": "1", "word": "kot"})
    assert merge(set={"level": "2"}, remove=("score", "never-there"))
    assert merge(set={"word": "pies"})
    assert store.read_data(path, "alice", relic.id) == {"word": "pies", "level": "2"}
    assert merge(set={"fresh": "\ud83d \u2028"}, clear=True)
    assert store.read_data(path, "alice", relic.id) == {"fresh": "\ud83d \u2028"}
    assert store.get_for_owner(path, "alice", relic.id) == replace(relic, data_version=4)


def test_the_counter_rises_with_a_change_and_stays_without_one(path):
    relic, other = _save(path), _save(path, slug="other")
    merge = lambda **change: store.merge_data(path, "alice", relic.id, store.DataChange(**change))  # noqa: E731
    assert relic.data_version == 0
    assert merge(set={"a": "1"}) == store.Merged(before=0, after=1)
    assert merge(set={"a": "1"}, remove=("never-there",)) == store.Merged(before=1, after=1)
    assert merge(set={"a": "1"}, clear=True) == store.Merged(before=1, after=1)
    assert merge(remove=("a",)) == store.Merged(before=1, after=2)
    with pytest.raises(store.RelicError):
        merge(set={"k": "x" * store.MAX_DATA_BYTES})
    assert store.get_for_owner(path, "alice", relic.id).data_version == 2
    # Another version of the page is no change to what was entered in it.
    assert _save(path, content=PAGE + b"new").data_version == 2
    assert store.get_for_owner(path, "alice", other.id).data_version == 0


@pytest.mark.parametrize("items", [
    {"k": "x" * store.MAX_DATA_BYTES},
    {f"k{n}": "" for n in range(store.MAX_DATA_KEYS + 1)},
])
def test_a_change_over_a_cap_is_refused_whole(path, items):
    relic = _save(path)
    store.merge_data(path, "alice", relic.id, store.DataChange(set={"a": "b"}))
    with pytest.raises(store.RelicError) as refused:
        store.merge_data(path, "alice", relic.id, store.DataChange(set=items))
    assert refused.value.reason == "too_large"
    assert store.read_data(path, "alice", relic.id) == {"a": "b"}


# --- removal and reconcile ---------------------------------------------------


def test_remove_takes_the_file_and_the_data(path):
    relic, other = _save(path), _save(path, slug="other")
    assert store.remove(path, "alice", relic.id) is True
    assert store.get_for_owner(path, "alice", relic.id) is None
    assert not _file(path, relic).exists() and _file(path, other).exists()
    assert store.remove(path, "alice", relic.id) is False


def test_reconcile_removes_files_nobody_owns_and_leaves_the_rest(path):
    relic = _save(path)
    folder = path.parent / "relics"
    gone = "0" * 16
    names = [f"{gone}.html", f"{gone}.{'a' * 64}.shared.html", f".{gone}.html.ab12", f".{relic.id}.html.ab12"]
    kept = [f"{relic.id}.html", "notes.txt"]
    for name in [*names, *kept]:
        (folder / name).write_bytes(PAGE)
        os.utime(folder / name, (OLD, OLD))
    # A save that has renamed its file and not committed its row yet.
    fresh = folder / f"{'1' * 16}.html"
    fresh.write_bytes(PAGE)
    assert store.reconcile(path) == store.Reconciled(removed=4)
    assert sorted(p.name for p in folder.iterdir()) == sorted([*kept, fresh.name])
    assert store.reconcile(path) == store.Reconciled()


def test_reconcile_makes_the_row_say_what_the_file_holds(path):
    relic = _save(path)
    # A crash between the rename and the commit: same length, other content.
    changed = PAGE.replace(b"Syllables", b"Selballys")
    _file(path, relic).write_bytes(changed)
    assert store.reconcile(path) == store.Reconciled(corrected=1)
    after = store.get_for_owner(path, "alice", relic.id)
    assert (after.size, after.digest) == (len(changed), hashlib.sha256(changed).hexdigest())


def test_a_missing_file_is_said_and_its_row_kept(path):
    relic = _save(path)
    assert relic.missing is False
    _file(path, relic).unlink()
    assert store.reconcile(path) == store.Reconciled(missing=1)
    [listed] = store.list_for_user(path, "alice")
    assert listed.missing and listed.source_path == "games/syllables.html"
    assert store.read_document(path, relic.id) is None
    assert _save(path).missing is False


def test_reconcile_with_nothing_saved_makes_nothing(path, tmp_path):
    assert store.reconcile(path) == store.Reconciled()
    assert not (path.parent / "relics").exists()
    assert store.reconcile(tmp_path / "none.db") == store.Reconciled()
    assert not (tmp_path / "none.db").exists()


# --- the table on an older install, and a removed user -------------------------


def test_an_older_database_gets_the_table(path):
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE relics")
    db.init_db(path)
    assert _save(path).slug == "syllables"


def test_an_older_table_gets_the_counter_and_keeps_its_rows(path):
    relic = _save(path)
    store.merge_data(path, "alice", relic.id, store.DataChange(set={"word": "kot"}))
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE relics DROP COLUMN data_version")
    db.init_db(path)
    assert store.read_data(path, "alice", relic.id) == {"word": "kot"}
    assert store.merge_data(path, "alice", relic.id, store.DataChange(set={"word": "pies"})) == store.Merged(0, 1)


def test_a_removed_user_s_files_are_deleted_and_the_rows_archived(config, path):
    relic, bobs = _save(path), _save(path, user="bob")
    store.merge_data(path, "alice", relic.id, store.DataChange(set={"word": "kot"}))
    report = removal_archive.remove_user(config, "alice")
    assert report.complete, report.problems
    user_profiles.ensure_profile(path, "alice")
    assert store.list_for_user(path, "alice") == []
    assert not _file(path, relic).exists() and _file(path, bobs).exists()
    with sqlite3.connect(report.archive / removal_archive.ROWS_FILE) as conn:
        assert conn.execute("SELECT id, slug, data FROM relics").fetchall() == [
            (relic.id, "syllables", '{"word": "kot"}')]
    assert "relics: 1" in report.deleted


def test_a_removal_whose_files_would_not_go_is_finished_by_the_next(config, path, monkeypatch):
    relic = _save(path)

    def busy(*args):
        raise OSError(16, "Device or resource busy")

    with monkeypatch.context() as patched:
        patched.setattr(store, "delete_files", busy)
        report = removal_archive.remove_user(config, "alice")
        assert not report.complete and any("relic" in problem for problem in report.problems)
    assert _file(path, relic).exists()
    assert removal_archive.remove_user(config, "alice").complete
    assert not _file(path, relic).exists()
