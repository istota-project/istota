"""The Files page's Recent index (`workspace/recent.py`): what counts as a
change, and what a pass over the Nextcloud mount costs."""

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
    recent.scan_user(config, "alice", now=NOW + recent.SETTLE_SECONDS)
    assert _changed(config, "plan.md") == NOW - 60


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


def test_a_failed_request_keeps_what_the_pass_had_and_what_was_known(mounted, monkeypatch):
    config, fake = mounted
    fake.put("a/x.txt", "x", NOW - DAY)
    fake.put("b/y.txt", "x", NOW - DAY)
    _settle(config, fake)
    fake.put("a/x2.txt", "x", NOW)
    fake.put("b/y2.txt", "x", NOW)
    tree_watch.run_pass(config, now=60)
    working = dav.propfind

    def failing(config, path, **kwargs):
        if path.endswith("/b"):
            raise OcsError("Unavailable", 503, None, path)
        return working(config, path, **kwargs)

    monkeypatch.setattr(dav, "propfind", failing)
    recent.run_pass(config)  # never raises
    listed = {path for path, _ in _listed(config)}
    assert {"a/x.txt", "a/x2.txt", "b/y.txt"} <= listed and "b/y2.txt" not in listed
    monkeypatch.setattr(dav, "propfind", working)
    recent.run_pass(config)
    assert "b/y2.txt" in {path for path, _ in _listed(config)}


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
