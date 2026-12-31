"""Removing a user archives their data and leaves nothing under the id.

A removal moves the person's records into a dated archive under the state
root (`{db_path.parent}/removed/<id>-<date>/`), outside every user's reach,
and deletes what is derived from them. An account re-created under the same
id must find none of it (#1196, #1252, #1253, #1251).
"""

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from istota import cli, db, user_profiles
from istota.config import UserConfig
from istota.maintenance import removal_archive
from istota.memory.knowledge_graph import add_fact, ensure_table, get_current_facts
from istota.memory.search import index_conversation, search


def _archived(archive_dir: Path, table: str) -> list[dict]:
    path = archive_dir / removal_archive.ROWS_FILE
    if not path.exists():
        return []
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,),
        ).fetchone()
        if not exists:
            return []
        return [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
    finally:
        conn.close()


def _only_archive(db_path: Path, user_id: str) -> Path:
    dirs = [p for p in removal_archive.archive_root(db_path).iterdir()
            if p.name.startswith(f"{user_id}-")]
    assert len(dirs) == 1, dirs
    return dirs[0]


@pytest.fixture
def no_vec():
    with patch("istota.memory.search.enable_vec_extension", return_value=False), \
            patch("istota.memory.search.ensure_vec_table", return_value=False):
        yield


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    # A workspace with no mount field is an ordinary directory, so the files
    # step needs no `ismount` evidence.
    return make_config(
        db_path=tmp_path / "state" / "istota.db",
        workspace_mount_path=None,
        users={"alice": UserConfig(), "bob": UserConfig()},
    )


# --- #1196: memory ----------------------------------------------------------


def test_removing_a_user_takes_their_memory(tmp_path, no_vec):
    path = tmp_path / "istota.db"
    db.init_db(path)
    user_profiles.ensure_profile(path, "alice")
    with db.get_db(path) as conn:
        index_conversation(conn, "alice", 41, "my therapist is dr quillmoss", "Noted.")
        ensure_table(conn)
        add_fact(conn, "alice", "alice", "lives_in", "porto", valid_from="2024-01-01")
        add_fact(conn, "alice", "alice", "lives_in", "lisbon")
        db.kv_set(conn, "alice", "_memory_audit", "2026-01-01T00:00:00Z-000", '{"op": "x"}')
        db.kv_set(conn, "alice", "_memory_curation", "last_seen", '{"size": 1}')
        conn.execute("INSERT INTO sleep_cycle_state (user_id, last_processed_task_id, facts_reviewed_at) "
                     "VALUES ('alice', 41, '2026-01-02')")
    assert user_profiles.delete_profile(path, "alice") is True

    user_profiles.ensure_profile(path, "alice")  # a new person, same id
    with db.get_db(path) as conn:
        recalled = [r.content for r in search(conn, "alice", "quillmoss", vector=False)]
        facts = [f.object for f in get_current_facts(conn, "alice")]
        audit = db.kv_list(conn, "alice", "_memory_audit")
        state = conn.execute("SELECT 1 FROM sleep_cycle_state WHERE user_id = 'alice'").fetchone()
    assert recalled == []
    assert facts == []
    assert audit == []
    assert state is None

    archive = _only_archive(path, "alice")
    replaced, current = _archived(archive, "knowledge_facts")
    assert (replaced["object"], current["object"]) == ("porto", "lisbon")
    assert replaced["superseded_by"] == current["id"]
    assert _archived(archive, "knowledge_facts_audit")
    assert {r["namespace"] for r in _archived(archive, "istota_kv")} == {"_memory_audit", "_memory_curation"}
    [state] = _archived(archive, "sleep_cycle_state")
    assert (state["last_processed_task_id"], state["facts_reviewed_at"]) == (41, "2026-01-02")
    # The search index is derived from what is archived, so it is not kept.
    assert _archived(archive, "memory_chunks") == []


def test_another_users_memory_and_a_rooms_copy_stay(tmp_path, no_vec):
    path = tmp_path / "istota.db"
    db.init_db(path)
    user_profiles.ensure_profile(path, "alice")
    with db.get_db(path) as conn:
        index_conversation(conn, "bob", 7, "bob's quillmoss note", "ok")
        index_conversation(conn, "channel:room1", 8, "room quillmoss line", "ok")
        ensure_table(conn)
        add_fact(conn, "bob", "bob", "lives_in", "porto")
    user_profiles.delete_profile(path, "alice")
    with db.get_db(path) as conn:
        assert search(conn, "bob", "quillmoss", vector=False)
        assert search(conn, "channel:room1", "quillmoss", vector=False)
        assert [f.object for f in get_current_facts(conn, "bob")] == ["porto"]


def test_remove_user_archives_the_users_files_and_reports_where(config, capsys):
    db.init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    user_root = config.workspace_root("alice")
    (user_root / "istota" / "config").mkdir(parents=True)
    (user_root / "istota" / "config" / "USER.md").write_text("# alice\n- sees dr quillmoss\n")
    (user_root / "memories").mkdir()
    (user_root / "memories" / "2026-12-01.md").write_text("a dated note\n")
    (user_root / "outside-link").symlink_to(config.db_path)
    bob_root = config.workspace_root("bob")
    bob_root.mkdir(parents=True)
    (bob_root / "keep.txt").write_text("bob's")

    args = type("Args", (), {"config": None, "name": "alice"})()
    with patch("istota.cli.load_config", return_value=config):
        cli.cmd_user_remove(args)
    out = capsys.readouterr().out

    archive = _only_archive(config.db_path, "alice")
    assert str(archive) in out
    assert not user_root.exists()
    assert (bob_root / "keep.txt").read_text() == "bob's"
    files = archive / removal_archive.FILES_DIR / "Users" / "alice"
    assert (files / "istota" / "config" / "USER.md").read_text().endswith("quillmoss\n")
    assert (files / "memories" / "2026-12-01.md").read_text() == "a dated note\n"
    # A link is never followed into what it names.
    assert not (files / "outside-link").exists() or (files / "outside-link").is_symlink()
    manifest = json.loads((archive / removal_archive.MANIFEST_FILE).read_text())
    assert manifest["user_id"] == "alice"
    assert manifest["completed_at"]
    assert oct(archive.stat().st_mode & 0o777) == "0o700"


def test_a_failed_files_step_leaves_the_archive_open_and_a_rerun_finishes_it(config, monkeypatch):
    db.init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    with db.get_db(config.db_path) as conn:
        ensure_table(conn)
        add_fact(conn, "alice", "alice", "lives_in", "lisbon")
    user_root = config.workspace_root("alice")
    user_root.mkdir(parents=True)
    (user_root / "note.md").write_text("hers")

    real = removal_archive.archive_tree

    def broken(*args, **kwargs):
        raise OSError("the mount went away")

    monkeypatch.setattr(removal_archive, "archive_tree", broken)
    first = removal_archive.remove_user(config, "alice")
    assert first.complete is False
    assert (user_root / "note.md").exists()

    monkeypatch.setattr(removal_archive, "archive_tree", real)
    second = removal_archive.remove_user(config, "alice")
    assert second.complete is True
    assert second.archive == first.archive  # resumed, not a second archive
    archive = _only_archive(config.db_path, "alice")
    assert (archive / removal_archive.FILES_DIR / "Users" / "alice" / "note.md").read_text() == "hers"
    assert [f["object"] for f in _archived(archive, "knowledge_facts")] == ["lisbon"]
    assert not user_root.exists()


def test_an_unmounted_workspace_leaves_the_files_and_says_so(make_config, tmp_path):
    mount = tmp_path / "mount"
    (tmp_path / "state").mkdir()
    cfg = make_config(db_path=tmp_path / "state" / "istota.db",
                      workspace_path=mount, workspace_mount_path=mount)
    db.init_db(cfg.db_path)
    user_profiles.ensure_profile(cfg.db_path, "alice")
    (mount / "Users" / "alice").mkdir(parents=True)
    (mount / "Users" / "alice" / "note.md").write_text("hers")

    report = removal_archive.remove_user(cfg, "alice")

    assert report.complete is False
    assert any("left in place" in problem for problem in report.problems)
    assert (mount / "Users" / "alice" / "note.md").exists()


def test_a_completed_archive_is_not_reused_by_a_later_removal(config):
    db.init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    first = removal_archive.remove_user(config, "alice")
    user_profiles.ensure_profile(config.db_path, "alice")
    with db.get_db(config.db_path) as conn:
        ensure_table(conn)
        add_fact(conn, "alice", "alice", "likes", "tea")
    second = removal_archive.remove_user(config, "alice")
    assert first.complete and second.complete
    assert first.archive != second.archive
    assert [f["object"] for f in _archived(second.archive, "knowledge_facts")] == ["tea"]
    assert _archived(first.archive, "knowledge_facts") == []


@pytest.mark.parametrize("user_id", ["..", "a/b", "", "."])
def test_an_unscopable_id_opens_no_archive(tmp_path, user_id):
    with pytest.raises(ValueError):
        removal_archive.open_archive(tmp_path / "istota.db", user_id)


def test_a_tree_on_another_filesystem_is_copied_checked_and_removed(config, monkeypatch):
    db.init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    user_root = config.workspace_root("alice")
    (user_root / "deep" / "er").mkdir(parents=True)
    (user_root / "deep" / "er" / "note.md").write_text("hers")
    (user_root / "elsewhere").symlink_to(config.db_path.parent)
    real_rename = removal_archive.os.rename

    def cross_device(src, dst, *args, **kwargs):
        if Path(src) == user_root:
            raise OSError(removal_archive.errno.EXDEV, "cross-device link")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(removal_archive.os, "rename", cross_device)
    report = removal_archive.remove_user(config, "alice")

    assert report.complete, report.problems
    files = report.archive / removal_archive.FILES_DIR / "Users" / "alice"
    assert (files / "deep" / "er" / "note.md").read_text() == "hers"
    assert not (files / "elsewhere").exists()  # a link is not followed or copied
    assert not user_root.exists()
    assert config.db_path.exists()  # what the link named is untouched
    assert any("elsewhere" in line for line in report.done)


@pytest.mark.requires_dac
def test_a_copy_that_fails_partway_is_a_problem_not_a_traceback(config, monkeypatch):
    db.init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    user_root = config.workspace_root("alice")
    (user_root / "deep").mkdir(parents=True)
    unreadable = user_root / "deep" / "note.md"
    unreadable.write_text("hers")
    unreadable.chmod(0)
    real_rename = removal_archive.os.rename

    def cross_device(src, dst, *args, **kwargs):
        if Path(src) == user_root:
            raise OSError(removal_archive.errno.EXDEV, "cross-device link")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(removal_archive.os, "rename", cross_device)
    try:
        report = removal_archive.remove_user(config, "alice")
    finally:
        unreadable.chmod(0o644)
    assert report.complete is False
    assert any("left in place" in problem for problem in report.problems)
    assert unreadable.read_text() == "hers"


def test_a_host_folder_without_its_marker_is_not_read_as_empty(make_config, tmp_path, monkeypatch):
    from istota.lib import workspace_marker

    mount = tmp_path / "mount"
    (tmp_path / "state").mkdir()
    cfg = make_config(db_path=tmp_path / "state" / "istota.db",
                      workspace_path=mount, workspace_mount_path=mount)
    db.init_db(cfg.db_path)
    user_profiles.ensure_profile(cfg.db_path, "alice")
    monkeypatch.setenv(workspace_marker.REQUIRED_ENV, "1")
    monkeypatch.setenv(workspace_marker.FSTYPE_ENV, "virtiofs")
    monkeypatch.setattr(workspace_marker.os.path, "ismount", lambda path: True)

    report = removal_archive.remove_user(cfg, "alice")

    assert report.complete is False
    assert any(workspace_marker.MARKER_NAME in problem for problem in report.problems)


def test_a_rerun_after_the_id_was_recreated_opens_a_new_archive(config, monkeypatch):
    db.init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    monkeypatch.setattr(removal_archive, "_archive_user_files",
                        lambda c, a, u, report: report.problems.append("mount down"))
    first = removal_archive.remove_user(config, "alice")
    assert first.complete is False
    user_profiles.ensure_profile(config.db_path, "alice")  # re-created before the rerun
    second = removal_archive.remove_user(config, "alice")
    assert second.archive != first.archive
