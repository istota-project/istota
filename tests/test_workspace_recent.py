"""The Files page's Recent index (`workspace/recent.py`): what counts as a
change, and what a pass over the Nextcloud mount costs."""

import errno
import os
from email.utils import formatdate

import pytest

from istota import db
from istota.config import Config, NextcloudConfig, UserConfig
from istota.nextcloud import OcsError, dav, tree_watch
from istota.workspace import recent
from istota.workspace.recent import Budget, body_below_frontmatter

from .support import tree_watch_fake

NOW = 1_800_000_000.0
DAY = 86_400.0


@pytest.fixture(autouse=True)
def _fresh_process_state():
    for state in (recent._waiting, recent._reported, recent._failing):
        state.clear()
    yield
    for state in (recent._waiting, recent._reported, recent._failing):
        state.clear()


def _index(config, user="alice"):
    with db.get_db(config.db_path) as conn:
        found = recent.recent_files(conn, user)
    return found


def _listed(config, user="alice"):
    return [(row["path"], row["changed_at"]) for row in _index(config, user)["files"]]


def _changed(config, path, user="alice"):
    return dict(_listed(config, user))[path]


# --- the body rule ---


@pytest.mark.parametrize(("before", "after"), [
    (b"---\ntags: [a]\n---\nBody\n", b"---\ntags: [a, b]\nstatus: done\n---\nBody\n"),
    (b"Body\n", b"---\ntags: [a]\n---\n\nBody\n"),
    (b"---\ntags: [a]\n---\nBody\n", b"---\n---\nBody\n"),
    # A notes app's properties: a key with a space, unindented list items.
    (b"---\nx: 1\n---\nBody\n", b"---\ndue date: 2026-01-01\ntags:\n- a\n- b\n# note\n---\nBody\n"),
    (b"---\nx: 1\n---\nBody\n", b"\xef\xbb\xbf---\r\nx: 2\r\n---\r\nBody\r\n"),
    (b"---\nx: 1\n---\nBody\n", b"---\nx: 2\n...\nBody\n"),
])
def test_an_edit_of_the_frontmatter_leaves_the_body(before, after):
    assert body_below_frontmatter(before) == body_below_frontmatter(after)


@pytest.mark.parametrize(("before", "after"), [
    (b"---\nx: 1\n---\nBody\n", b"---\nx: 1\n---\nBody two\n"),
    # Two horizontal rules, the first on the first line.
    (b"---\nSome prose\n---\nMore\n", b"---\nOther prose\n---\nMore\n"),
    # Never closed, so not frontmatter.
    (b"---\nx: 1\nBody\n", b"---\nx: 2\nBody\n"),
    # A rule further down is not a fence.
    (b"Intro\n---\nx: 1\n---\n", b"Intro\n---\nx: 2\n---\n"),
])
def test_an_edit_below_or_outside_the_frontmatter_changes_the_body(before, after):
    assert body_below_frontmatter(before) != body_below_frontmatter(after)


# --- a local workspace ---


@pytest.fixture
def local(tmp_path):
    config = Config(db_path=tmp_path / "istota.db", workspace_path=tmp_path / "workspace",
                    users={"alice": UserConfig(), "bob": UserConfig()})
    db.init_db(config.db_path)
    (config.workspace_path / "Users/alice").mkdir(parents=True)
    return config


def _write(config, path, text, at, user="alice"):
    target = config.workspace_path / "Users" / user / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    os.utime(target, (at, at))
    return target


def test_lists_files_by_when_they_changed(local):
    _write(local, "old.txt", "x", NOW - 5 * DAY)
    _write(local, "istota/exports/report.csv", "x", NOW - DAY)
    _write(local, "notes/plan.md", "x", NOW - 2 * DAY)
    assert _index(local) == {"files": [], "complete": False}
    recent.scan_user(local, "alice", now=NOW)
    assert _listed(local) == [
        ("istota/exports/report.csv", NOW - DAY),
        ("notes/plan.md", NOW - 2 * DAY),
        ("old.txt", NOW - 5 * DAY),
    ]
    assert _index(local)["complete"]
    assert _listed(local, "bob") == []


def test_a_frontmatter_edit_keeps_the_time_and_a_body_edit_moves_it(local):
    _write(local, "plan.md", "---\nstatus: open\n---\nBody\n", NOW - 9 * DAY)
    recent.scan_user(local, "alice", now=NOW)
    _write(local, "plan.md", "---\nstatus: done\ntags: [a]\n---\nBody\n", NOW - DAY)
    recent.scan_user(local, "alice", now=NOW)
    assert _changed(local, "plan.md") == NOW - 9 * DAY
    # And again, against the version just indexed.
    _write(local, "plan.md", "Body\n", NOW - DAY / 2)
    recent.scan_user(local, "alice", now=NOW)
    assert _changed(local, "plan.md") == NOW - 9 * DAY
    _write(local, "plan.md", "---\nstatus: done\n---\nBody, longer\n", NOW - 60)
    recent.scan_user(local, "alice", now=NOW)
    assert _changed(local, "plan.md") == NOW - 60


def test_a_file_that_is_not_markdown_goes_by_its_time(local):
    _write(local, "data.yaml", "---\na: 1\n---\nx\n", NOW - 9 * DAY)
    recent.scan_user(local, "alice", now=NOW)
    _write(local, "data.yaml", "---\na: 2\n---\nx\n", NOW - DAY)
    recent.scan_user(local, "alice", now=NOW)
    assert _changed(local, "data.yaml") == NOW - DAY


def test_a_body_not_read_yet_is_read_in_a_later_pass_newest_first(local):
    for n in range(3):
        _write(local, f"n{n}.md", "---\na: 1\n---\nBody\n", NOW - (9 - n) * DAY)
    recent.scan_user(local, "alice", now=NOW, budget=Budget(folders=10, reads=1))
    for n in range(3):
        _write(local, f"n{n}.md", "---\na: 22\n---\nBody\n", NOW - n)
    recent.scan_user(local, "alice", now=NOW)
    # Only the newest had been read before the edit.
    assert _changed(local, "n2.md") == NOW - 7 * DAY
    assert _changed(local, "n0.md") == NOW


def test_a_changed_file_waits_for_its_read_rather_than_showing_as_changed(local):
    _write(local, "plan.md", "---\na: 1\n---\nBody\n", NOW - 9 * DAY)
    recent.scan_user(local, "alice", now=NOW)
    _write(local, "plan.md", "---\na: 22\n---\nBody\n", NOW - DAY)
    recent.scan_user(local, "alice", now=NOW, budget=Budget(folders=10, reads=0))
    assert _changed(local, "plan.md") == NOW - 9 * DAY
    recent.scan_user(local, "alice", now=NOW)
    assert _changed(local, "plan.md") == NOW - 9 * DAY


def test_hidden_files_links_and_package_folders_are_left_out(local, tmp_path):
    _write(local, "kept.txt", "x", NOW - DAY)
    _write(local, ".obsidian/workspace.json", "x", NOW)
    _write(local, ".lock", "x", NOW)
    _write(local, "app/node_modules/pkg/index.js", "x", NOW)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x")
    (local.workspace_path / "Users/alice/link").symlink_to(outside)
    (local.workspace_path / "Users/alice/link.txt").symlink_to(outside / "secret.txt")
    recent.scan_user(local, "alice", now=NOW)
    assert [path for path, _ in _listed(local)] == ["kept.txt"]


def test_deleted_files_and_folders_leave_the_list(local):
    import shutil

    _write(local, "a.txt", "x", NOW - DAY)
    _write(local, "deep/er/b.md", "x", NOW - DAY)
    _write(local, "deep/c.txt", "x", NOW - DAY)
    recent.scan_user(local, "alice", now=NOW)
    home = local.workspace_path / "Users/alice"
    shutil.rmtree(home / "deep")
    recent.scan_user(local, "alice", now=NOW)
    assert [path for path, _ in _listed(local)] == ["a.txt"]
    with db.get_db(local.db_path) as conn:
        folders = [r["path"] for r in conn.execute("SELECT path FROM workspace_folder_index")]
    assert folders == [""]


def test_a_home_that_cannot_be_opened_deletes_nothing(local):
    _write(local, "a.txt", "x", NOW - DAY)
    recent.scan_user(local, "alice", now=NOW)
    home = local.workspace_path / "Users/alice"
    home.rename(home.with_name("gone"))
    recent.scan_user(local, "alice", now=NOW)
    assert [path for path, _ in _listed(local)] == ["a.txt"]


def test_a_name_that_is_not_text_does_not_keep_deleted_files(local, monkeypatch):
    from dataclasses import replace

    _write(local, "a.txt", "x", NOW - DAY)
    _write(local, "gone.txt", "x", NOW - DAY)
    recent.scan_user(local, "alice", now=NOW)
    (local.workspace_path / "Users/alice/gone.txt").unlink()
    real = recent.list_dir
    # Injected: APFS refuses such a name.
    monkeypatch.setattr(
        recent, "list_dir", lambda *a, **k: replace(real(*a, **k), skipped_names=1))
    recent.scan_user(local, "alice", now=NOW)
    assert [path for path, _ in _listed(local)] == ["a.txt"]


def test_a_folder_too_large_to_list_drops_only_what_is_gone(local, monkeypatch):
    import shutil

    for n in range(6):
        _write(local, f"f{n}.txt", "x", NOW - DAY)
    _write(local, "sub/x.txt", "x", NOW - DAY)
    _write(local, "kept/y.txt", "x", NOW - DAY)
    recent.scan_user(local, "alice", now=NOW)
    home = local.workspace_path / "Users/alice"
    (home / "f3.txt").unlink()
    shutil.rmtree(home / "sub")
    monkeypatch.setattr(recent, "FOLDER_MAX_ENTRIES", 1)
    recent.scan_user(local, "alice", now=NOW)
    assert {path for path, _ in _listed(local)} == {
        "f0.txt", "f1.txt", "f2.txt", "f4.txt", "f5.txt", "kept/y.txt"}


def test_a_full_index_makes_room_for_a_newer_file(local, monkeypatch):
    monkeypatch.setattr(recent, "MAX_FILES", 3)
    for n in range(3):
        _write(local, f"old{n}.txt", "x", NOW - (100 + n) * DAY)
    recent.scan_user(local, "alice", now=NOW)
    _write(local, "new.txt", "x", NOW - 5)
    _write(local, "older.txt", "x", NOW - 300 * DAY)
    for _ in range(2):
        recent.scan_user(local, "alice", now=NOW)
        assert [path for path, _ in _listed(local)] == ["new.txt", "old0.txt", "old1.txt"]


def _unreadable(monkeypatch, name, code=errno.EIO):
    real = recent.open_regular

    def opened(root, parts, **kwargs):
        if list(parts)[-1] == name:
            raise OSError(code, "injected")
        return real(root, parts, **kwargs)

    monkeypatch.setattr(recent, "open_regular", opened)


@pytest.mark.parametrize("budget", [1, 100])
def test_a_file_that_cannot_be_read_does_not_hold_up_the_others(local, monkeypatch, budget):
    _write(local, "bad.md", "---\na: 1\n---\nBody", NOW - DAY)
    _write(local, "old.md", "---\na: 1\n---\nBody", NOW - 9 * DAY)
    _unreadable(monkeypatch, "bad.md")
    for n in range(3):
        recent.scan_user(local, "alice", now=NOW + n, budget=Budget(folders=10, reads=budget))
    _write(local, "old.md", "---\na: 22\n---\nBody", NOW)
    recent.scan_user(local, "alice", now=NOW + 60)
    assert _changed(local, "old.md") == NOW - 9 * DAY


def test_a_changed_file_that_cannot_be_read_does_not_end_the_walk(local, monkeypatch):
    _write(local, "a/bad.md", "---\na: 1\n---\nBody", NOW - 9 * DAY)
    recent.scan_user(local, "alice", now=NOW)
    _write(local, "a/bad.md", "---\na: 22\n---\nBody", NOW - 60)
    _write(local, "b/new.txt", "x", NOW - 60)
    _unreadable(monkeypatch, "bad.md")
    recent.scan_user(local, "alice", now=NOW)
    assert _changed(local, "b/new.txt") == NOW - 60
    assert _changed(local, "a/bad.md") == NOW - 9 * DAY
    # It is not waited for forever.
    recent.scan_user(local, "alice", now=NOW + recent.SETTLE_SECONDS)
    assert _changed(local, "a/bad.md") == NOW - 60


def test_a_lost_mount_ends_the_pass(local, monkeypatch):
    _write(local, "a.md", "Body", NOW - DAY)
    _unreadable(monkeypatch, "a.md", errno.ENOTCONN)
    with pytest.raises(OSError):
        recent.scan_user(local, "alice", now=NOW)
    recent.run_pass(local)  # never raises


def test_a_local_folder_that_cannot_be_listed_does_not_hold_up_the_others(local, monkeypatch):
    for name in ("a", "b", "c"):
        _write(local, f"{name}/x.md", "---\na: 1\n---\nBody", NOW - 9 * DAY)
    real = recent.list_dir

    def listed(root, parts, **kwargs):
        if parts == ["b"]:
            raise OSError(errno.EIO, "injected")
        return real(root, parts, **kwargs)

    monkeypatch.setattr(recent, "list_dir", listed)
    recent.scan_user(local, "alice", now=NOW)
    assert [path for path, _ in _listed(local)] == ["a/x.md", "c/x.md"]


def test_a_time_in_the_future_counts_as_now(local):
    _write(local, "a.txt", "x", NOW + 30 * DAY)
    recent.scan_user(local, "alice", now=NOW)
    assert _changed(local, "a.txt") == NOW


# --- the Nextcloud mount ---


@pytest.fixture
def mounted(tmp_path, monkeypatch):
    config = Config(
        db_path=tmp_path / "istota.db",
        nextcloud=NextcloudConfig(url="https://cloud.example.com", username="istota",
                                  app_password="x"),
        users={"alice": UserConfig()},
        workspace_path=tmp_path / "mount", workspace_mount_path=tmp_path / "mount",
        bot_name="istota",
    )
    db.init_db(config.db_path)
    fake = tree_watch_fake.install(monkeypatch, users=("alice",))
    for path, node in fake.nodes.items():
        if not node["is_dir"]:
            node.update(size=0, last_modified=formatdate(NOW - 30 * DAY, usegmt=True))

    def propfind(config, path, *, depth, timeout):
        try:
            entries = fake.propfind(config, path, depth)
        except FileNotFoundError as exc:
            raise OcsError("Not found", 404, None, path) from exc
        for entry in entries:
            node = fake.nodes[entry["path"]]
            entry.update(size=node.get("size"), last_modified=node.get("last_modified", ""))
        return entries

    monkeypatch.setattr(dav, "propfind", propfind)

    def put(path, text, at, *, on_mount=True):
        full = f"/Users/alice/{path}"
        folders = full.split("/")[1:-1]
        for n in range(1, len(folders) + 1):
            folder = "/" + "/".join(folders[:n])
            if folder not in fake.nodes:
                fake.mkdir(folder)
        fake.write(full)
        fake.nodes[full].update(size=len(text), last_modified=formatdate(at, usegmt=True))
        if on_mount:
            _write(config, path, text, at)

    fake.put = put
    yield config, fake
    tree_watch.reset()


def _settle(config, fake):
    tree_watch.run_pass(config, now=0)
    recent.scan_user(config, "alice", now=NOW)
    fake.calls.clear()


def test_an_unchanged_home_on_the_mount_costs_no_request(mounted):
    config, fake = mounted
    fake.put("notes/plan.md", "Body", NOW - DAY)
    _write(config, "istota/config/TASKS.md", "", NOW - 30 * DAY)
    _settle(config, fake)
    assert _index(config)["complete"]
    recent.scan_user(config, "alice", now=NOW + 60)
    assert fake.calls == []


def test_a_change_on_the_mount_lists_only_the_folders_above_it(mounted):
    config, fake = mounted
    fake.put("notes/deep/plan.md", "---\na: 1\n---\nBody", NOW - 9 * DAY)
    fake.put("other/x.txt", "x", NOW - 9 * DAY)
    _settle(config, fake)
    fake.put("notes/deep/plan.md", "---\na: 22\n---\nBody", NOW - DAY)
    fake.put("notes/deep/new.txt", "x", NOW - DAY)
    tree_watch.run_pass(config, now=60)
    fake.calls.clear()
    recent.scan_user(config, "alice", now=NOW)
    assert fake.calls == [
        ("/Users/alice", 1), ("/Users/alice/notes", 1), ("/Users/alice/notes/deep", 1)]
    assert _changed(config, "notes/deep/plan.md") == NOW - 9 * DAY
    assert _changed(config, "notes/deep/new.txt") == NOW - DAY


def test_without_the_tree_watcher_a_pass_asks_for_the_home_itself(mounted):
    config, fake = mounted
    _settle(config, fake)
    tree_watch.reset()
    recent.scan_user(config, "alice", now=NOW)
    assert fake.calls[0] == ("/Users/alice", 0)
    fake.remove("/Users/alice")
    recent.scan_user(config, "alice", now=NOW)


def test_a_mount_behind_nextcloud_is_asked_again(mounted):
    """The listing names a version the mount does not serve yet, so its body
    must not be judged by the old bytes."""
    config, fake = mounted
    fake.put("plan.md", "---\na: 1\n---\nBody", NOW - 9 * DAY)
    _settle(config, fake)
    fake.put("plan.md", "---\na: 1\n---\nBody, rewritten", NOW - 60, on_mount=False)
    tree_watch.run_pass(config, now=60)
    recent.scan_user(config, "alice", now=NOW)
    assert _changed(config, "plan.md") == NOW - 9 * DAY
    _write(config, "plan.md", "---\na: 1\n---\nBody, rewritten", NOW - 60)
    recent.scan_user(config, "alice", now=NOW + 60)
    assert _changed(config, "plan.md") == NOW - 60


def test_a_mount_that_never_catches_up_is_not_waited_for_forever(mounted):
    config, fake = mounted
    fake.put("plan.md", "Body", NOW - 9 * DAY)
    _settle(config, fake)
    fake.put("plan.md", "Body, rewritten", NOW - 60, on_mount=False)
    tree_watch.run_pass(config, now=60)
    recent.scan_user(config, "alice", now=NOW)
    recent.scan_user(config, "alice", now=NOW + recent.SETTLE_SECONDS - 1)
    assert _changed(config, "plan.md") == NOW - 9 * DAY
    recent.scan_user(config, "alice", now=NOW + recent.SETTLE_SECONDS)
    assert _changed(config, "plan.md") == NOW - 60


def test_an_edit_synced_late_waits_for_the_mount_as_well(mounted):
    """An app that was offline uploads with the time of the edit, so the wait
    runs from when the change was seen."""
    config, fake = mounted
    fake.put("plan.md", "---\na: 1\n---\nBody", NOW - 9 * DAY)
    _settle(config, fake)
    edited = "---\na: 22\n---\nBody"
    fake.put("plan.md", edited, NOW - 5 * 3600, on_mount=False)
    tree_watch.run_pass(config, now=60)
    recent.scan_user(config, "alice", now=NOW)
    _write(config, "plan.md", edited, NOW - 5 * 3600)
    recent.scan_user(config, "alice", now=NOW + 60)
    assert _changed(config, "plan.md") == NOW - 9 * DAY


def test_a_first_pass_over_budget_is_taken_up_by_the_next(mounted):
    config, fake = mounted
    for n in range(6):
        fake.put(f"d{n}/a.txt", "x", NOW - DAY)
    tree_watch.run_pass(config, now=0)
    for passes in range(1, 20):
        recent.scan_user(config, "alice", now=NOW, budget=Budget(folders=3, reads=5))
        if _index(config)["complete"]:
            break
    assert 2 < passes < 19
    assert len(_listed(config)) == 7


def _refuse(monkeypatch, folder, status):
    """`dav.propfind` that fails for one folder. Returns the working one."""
    working = dav.propfind

    def failing(config, path, **kwargs):
        if path.endswith(folder):
            raise OcsError("Unavailable", status, None, path)
        return working(config, path, **kwargs)

    monkeypatch.setattr(dav, "propfind", failing)
    return working


@pytest.mark.parametrize("status", [503, None])
def test_a_folder_that_cannot_be_listed_does_not_hold_up_the_others(
    mounted, monkeypatch, caplog, status,
):
    config, fake = mounted
    for name in ("a", "b", "c"):
        fake.put(f"{name}/x.md", "---\na: 1\n---\nBody", NOW - 9 * DAY)
    working = _refuse(monkeypatch, "/b", status)
    _settle(config, fake)
    recent.scan_user(config, "alice", now=NOW)
    assert _index(config)["complete"]
    assert {"a/x.md", "c/x.md"} <= {path for path, _ in _listed(config)}
    # Asked again now and then, not on every pass, and reported once.
    assert fake.calls == []
    recent.scan_user(config, "alice", now=NOW + recent.RETRY_SECONDS)
    assert [r.getMessage() for r in caplog.records if "'b'" in r.getMessage()] != []
    assert len([r for r in caplog.records if "'b'" in r.getMessage()]) == 1
    # The rule still holds for the others.
    fake.put("a/x.md", "---\na: 22\n---\nBody", NOW - DAY)
    tree_watch.run_pass(config, now=60)
    recent.scan_user(config, "alice", now=NOW + 1)
    assert _changed(config, "a/x.md") == NOW - 9 * DAY
    monkeypatch.setattr(dav, "propfind", working)
    recent.scan_user(config, "alice", now=NOW + 1 + recent.RETRY_SECONDS)
    assert _changed(config, "b/x.md") == NOW - 9 * DAY


def test_a_folder_that_fails_later_keeps_what_was_known_of_it(mounted, monkeypatch):
    config, fake = mounted
    fake.put("b/y.txt", "x", NOW - DAY)
    _settle(config, fake)
    fake.put("b/y2.txt", "x", NOW)
    tree_watch.run_pass(config, now=60)
    _refuse(monkeypatch, "/b", 503)
    recent.scan_user(config, "alice", now=NOW)
    assert "b/y.txt" in dict(_listed(config))


def test_a_server_that_does_not_answer_ends_the_pass(mounted, monkeypatch):
    config, fake = mounted
    for name in ("a", "b", "c"):
        fake.put(f"{name}/x.txt", "x", NOW - DAY)
    tree_watch.run_pass(config, now=0)
    working, asked = dav.propfind, []

    def down_from_b(config, path, **kwargs):
        asked.append(path)
        if "/Users/alice/b" in asked:
            raise OcsError("Timed out", None, None, path)
        return working(config, path, **kwargs)

    monkeypatch.setattr(dav, "propfind", down_from_b)
    with pytest.raises(OcsError):
        recent.scan_user(config, "alice", now=NOW)
    assert "/Users/alice/c" not in asked
    assert "a/x.txt" in dict(_listed(config))


# --- removal ---


def test_forgetting_a_user_leaves_the_others(local):
    (local.workspace_path / "Users/bob").mkdir()
    _write(local, "a.txt", "x", NOW)
    _write(local, "b.txt", "x", NOW, user="bob")
    recent.run_pass(local)
    with db.get_db(local.db_path) as conn:
        assert recent.forget_user(conn, "alice") == 1
    assert _index(local) == {"files": [], "complete": False}
    assert _listed(local, "bob")


def test_a_pass_that_ends_after_the_home_has_gone_writes_nothing(local):
    """`istota user remove` moves the home while a pass may be under way."""
    _write(local, "private.txt", "x", NOW)
    home = local.workspace_path / "Users/alice"
    index = recent._Index()
    index.files["private.txt"] = recent.FileRow(1, NOW, NOW, "")
    index.touched_files.add("private.txt")
    home.rename(home.with_name("moved"))
    recent._store(local, "alice", home, index)
    assert _listed(local) == []
