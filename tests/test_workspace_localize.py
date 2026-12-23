"""`maintenance/workspace_localize`: moving a mounted workspace onto local disk.

Real trees in `tmp_path` and a real framework database. The copy reads the
source with `O_NOFOLLOW` at every level, so the cases plant the things it must
not follow or copy (a symlink, a FIFO) rather than describing them.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota import apply
from istota.config import Config, NextcloudConfig, UserConfig
from istota.maintenance import workspace_localize as wl
from istota.memory.search import _insert_chunks

REPO = Path(__file__).resolve().parent.parent


def _init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript((REPO / "schema.sql").read_text())
    return conn


def _chunk(conn, user_id: str, source_type: str, source_id: str, text: str) -> None:
    with patch("istota.memory.search.ensure_vec_table", return_value=False):
        inserted = _insert_chunks(
            conn, user_id, source_type, source_id, [text], {"file_path": source_id},
        )
    assert inserted == 1


def _sources(conn) -> set[tuple[str, str]]:
    return set(conn.execute("SELECT user_id, source_id FROM memory_chunks").fetchall())


class TestForgetRoot:
    """The delete half of the memory-index move. `index_file` keys a row on the
    file's resolved path and a reindex only replaces the rows under the path it
    indexes now, so rows under the old root outlive the move without this."""

    @pytest.fixture
    def conn(self, tmp_path):
        conn = _init_db(tmp_path / "istota.db")
        _chunk(conn, "alice", "memory_file", "/mnt/shared/Users/alice/memories/a.md", "alpha old")
        _chunk(conn, "alice", "user_memory", "/mnt/shared/Users/alice/istota/config/USER.md", "user old")
        _chunk(conn, "alice", "memory_file", "/data/workspace/Users/alice/memories/a.md", "alpha new")
        _chunk(conn, "alice", "conversation", "42", "a conversation")
        _chunk(conn, "channel:room1", "channel_memory_durable", "/mnt/shared/Channels/room1/CHANNEL.md", "room old")
        _chunk(conn, "bob", "memory_file", "/mnt/shared/Users/bob/memories/b.md", "bob old")
        _chunk(conn, "alice", "memory_file", "/mnt/shared-elsewhere/notes.md", "a sibling root")
        yield conn
        conn.close()

    def test_rows_under_the_old_root_are_removed(self, conn):
        removed = wl.forget_root(conn, "/mnt/shared", ["alice", "channel:room1"])
        assert removed == 3
        remaining = _sources(conn)
        assert ("alice", "/mnt/shared/Users/alice/memories/a.md") not in remaining
        assert ("alice", "/mnt/shared/Users/alice/istota/config/USER.md") not in remaining
        assert ("channel:room1", "/mnt/shared/Channels/room1/CHANNEL.md") not in remaining

    def test_rows_under_the_new_root_and_conversations_are_kept(self, conn):
        wl.forget_root(conn, "/mnt/shared", ["alice", "channel:room1"])
        remaining = _sources(conn)
        assert ("alice", "/data/workspace/Users/alice/memories/a.md") in remaining
        assert ("alice", "42") in remaining

    def test_another_users_rows_are_kept(self, conn):
        wl.forget_root(conn, "/mnt/shared", ["alice"])
        assert ("bob", "/mnt/shared/Users/bob/memories/b.md") in _sources(conn)

    def test_a_sibling_root_sharing_the_prefix_is_kept(self, conn):
        """`/mnt/shared-elsewhere` starts with `/mnt/shared`; the match is on a
        path boundary."""
        wl.forget_root(conn, "/mnt/shared/", ["alice"])
        assert ("alice", "/mnt/shared-elsewhere/notes.md") in _sources(conn)

    def test_the_search_index_follows_the_rows(self, conn):
        wl.forget_root(conn, "/mnt/shared", ["alice", "channel:room1"])
        hits = conn.execute(
            "SELECT rowid FROM memory_chunks_fts WHERE memory_chunks_fts MATCH 'old'"
        ).fetchall()
        assert len(hits) == 1  # bob's

    @pytest.mark.parametrize("root", ["", "/", "relative/path"])
    def test_a_root_that_names_everything_is_refused(self, conn, root):
        with pytest.raises(ValueError):
            wl.forget_root(conn, root, ["alice"])
        assert len(_sources(conn)) == 7


# --- the copy -------------------------------------------------------------------

BOT_DIR = "istota"
OLD_MTIME = 1_700_000_000


def _put(root: Path, rel: str, text: str = "x", *, mode: int = 0o644) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    os.utime(path, (OLD_MTIME, OLD_MTIME))
    return path


@pytest.fixture
def mount(tmp_path) -> Path:
    """A bot's Nextcloud files: the workspace's own entries and three that are not."""
    root = tmp_path / "mount"
    _put(root, f"Users/alice/{BOT_DIR}/config/USER.md", "# alice\n", mode=0o600)
    _put(root, "Users/alice/memories/2026-01-01.md", "a dated memory\n")
    _put(root, "Users/bob/inbox/photo.jpg", "jpeg bytes")
    _put(root, "Channels/room1/CHANNEL.md", "room notes\n")
    _put(root, "Groups/g1/GROUP.md", "group notes\n")
    _put(root, "PERSONA.md", "persona\n")
    _put(root, "Talk/shared.png", "a Talk file")
    _put(root, "Backups/db/snapshots/x.db", "a snapshot")
    _put(root, "shared-by-carol/doc.md", "a folder a user shared")
    return root


def _tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): p.read_text()
        for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()
    }


class TestCopy:
    def test_the_workspace_entries_are_copied_and_nothing_else(self, mount, tmp_path):
        dest = tmp_path / "local"
        report = wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        assert report.exit_code() == wl.EXIT_OK, report.to_dict()
        assert _tree(dest) == {
            f"Users/alice/{BOT_DIR}/config/USER.md": "# alice\n",
            "Users/alice/memories/2026-01-01.md": "a dated memory\n",
            "Users/bob/inbox/photo.jpg": "jpeg bytes",
            "Channels/room1/CHANNEL.md": "room notes\n",
            "Groups/g1/GROUP.md": "group notes\n",
            "PERSONA.md": "persona\n",
        }
        assert report.entries["Users"].files == 3
        assert report.entries["PERSONA.md"].bytes == len("persona\n")

    def test_mtimes_are_kept_and_modes_are_the_workspaces(self, mount, tmp_path):
        dest = tmp_path / "local"
        wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        user_md = dest / f"Users/alice/{BOT_DIR}/config/USER.md"
        assert user_md.stat().st_mtime == OLD_MTIME
        assert user_md.stat().st_mode & 0o777 == 0o644
        assert (dest / "Users/alice").stat().st_mode & 0o777 == 0o755

    def test_a_symlink_and_a_fifo_are_skipped_and_reported(self, mount, tmp_path):
        outside = _put(tmp_path, "outside/secret.txt", "not the workspace's")
        (mount / "Users/alice/memories/link.md").symlink_to(outside)
        (mount / "Users/alice/escape").symlink_to(outside.parent)
        os.mkfifo(mount / "Channels/room1/pipe")
        dest = tmp_path / "local"
        report = wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        assert report.exit_code() == wl.EXIT_SKIPPED
        assert sorted(report.skipped) == [
            ("Channels/room1/pipe", "fifo"),
            ("Users/alice/escape", "symlink"),
            ("Users/alice/memories/link.md", "symlink"),
        ]
        assert not (dest / "Users/alice/memories/link.md").exists()
        assert not (dest / "Users/alice/escape").exists()
        assert not (dest / "Channels/room1/pipe").exists()
        assert "not the workspace's" not in _tree(dest).values()

    def test_a_symlinked_top_level_entry_is_skipped(self, mount, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        _put(elsewhere, "g2/GROUP.md", "someone else's")
        shutil.rmtree(mount / "Groups")
        (mount / "Groups").symlink_to(elsewhere)
        report = wl.copy_workspace(mount, tmp_path / "local", bot_dir_name=BOT_DIR)
        assert ("Groups", "symlink") in report.skipped
        assert not (tmp_path / "local/Groups").exists()

    def test_a_destination_with_files_is_refused_without_resume(self, mount, tmp_path):
        dest = tmp_path / "local"
        _put(dest, "Users/alice/already.md", "here first")
        with pytest.raises(wl.LocalizeRefused, match="--resume"):
            wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        assert _tree(dest) == {"Users/alice/already.md": "here first"}

    def test_an_empty_destination_directory_is_accepted(self, mount, tmp_path):
        dest = tmp_path / "local"
        dest.mkdir()
        assert wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR).exit_code() == wl.EXIT_OK

    def test_overlapping_trees_are_refused(self, mount):
        with pytest.raises(wl.LocalizeRefused, match="overlap"):
            wl.copy_workspace(mount, mount / "Users" / "local", bot_dir_name=BOT_DIR)

    def test_resume_keeps_what_matches_and_copies_the_rest(self, mount, tmp_path):
        dest = tmp_path / "local"
        wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        _put(mount, "Users/alice/memories/2026-01-02.md", "a new day\n")
        _put(mount, "Channels/room1/CHANNEL.md", "room notes, longer now\n")
        report = wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR, resume=True)
        assert report.exit_code() == wl.EXIT_OK
        assert (dest / "Users/alice/memories/2026-01-02.md").read_text() == "a new day\n"
        assert (dest / "Channels/room1/CHANNEL.md").read_text() == "room notes, longer now\n"
        assert report.entries["Users"].unchanged == 3
        assert report.entries["Users"].files == 1
        assert report.entries["Channels"].files == 1

    def test_a_dry_run_writes_nothing(self, mount, tmp_path):
        before = _tree(mount)
        dest = tmp_path / "local"
        report = wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR, dry_run=True)
        assert not dest.exists()
        assert _tree(mount) == before
        assert report.entries["Users"].files == 3
        assert report.dry_run

    @pytest.mark.requires_dac
    def test_an_unreadable_file_stops_the_copy_with_the_path(self, mount, tmp_path):
        (mount / "Groups/g1/GROUP.md").chmod(0)
        report = wl.copy_workspace(mount, tmp_path / "local", bot_dir_name=BOT_DIR)
        assert report.exit_code() == wl.EXIT_IO
        assert report.error.startswith("Groups/g1/GROUP.md: ")


class TestNotes:
    def test_moved_md_is_written_to_the_source_only(self, mount, tmp_path):
        dest = tmp_path / "local"
        wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        notes = wl.write_notes(mount, bot_dir_name=BOT_DIR, text="moved\n")
        assert (mount / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").read_text() == "moved\n"
        assert not (dest / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").exists()
        # bob has no bot folder, so no note and no folder made for one.
        assert notes.done == ["alice"]
        assert not (mount / f"Users/bob/{BOT_DIR}").exists()

    def test_a_resumed_copy_does_not_carry_the_note(self, mount, tmp_path):
        dest = tmp_path / "local"
        wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        wl.write_notes(mount, bot_dir_name=BOT_DIR, text=wl.note_text("Istota", datetime(2026, 10, 12)))
        wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR, resume=True)
        assert not (dest / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").exists()

    def test_a_users_own_moved_md_is_kept_and_reported(self, mount):
        """ISSUE-722: the note was opened `O_TRUNC` and replaced the user's file."""
        own = _put(mount, f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}", "my own notes on moving house\n")
        notes = wl.write_notes(mount, bot_dir_name=BOT_DIR, text="moved\n")
        assert own.read_text() == "my own notes on moving house\n"
        assert notes.done == []
        assert [user for user, _ in notes.failures] == ["alice"]
        assert "already" in notes.failures[0][1]

    def test_an_earlier_moves_note_is_replaced(self, mount):
        wl.write_notes(mount, bot_dir_name=BOT_DIR, text=wl.note_text("Istota", datetime(2026, 1, 1)))
        notes = wl.write_notes(mount, bot_dir_name=BOT_DIR, text=wl.note_text("Istota", datetime(2026, 10, 12)))
        assert notes.done == ["alice"] and notes.failures == []
        bot = mount / f"Users/alice/{BOT_DIR}"
        assert "2026-10-12" in (bot / wl.NOTE_NAME).read_text()
        assert sorted(p.name for p in bot.iterdir()) == ["MOVED.md", "config"]

    def test_a_source_with_no_users_is_a_failure(self, tmp_path):
        empty = tmp_path / "not-mounted"
        empty.mkdir()
        assert wl.remove_notes(empty, bot_dir_name=BOT_DIR).failures
        assert wl.write_notes(empty, bot_dir_name=BOT_DIR, text="moved\n").failures

    def test_a_users_own_moved_md_is_copied(self, mount, tmp_path):
        """ISSUE-722: the copy left out any `MOVED.md` in a bot folder, the user's
        own included, without saying so."""
        _put(mount, f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}", "my own notes on moving house\n")
        dest = tmp_path / "local"
        report = wl.copy_workspace(mount, dest, bot_dir_name=BOT_DIR)
        assert report.exit_code() == wl.EXIT_OK
        assert (dest / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").read_text() == "my own notes on moving house\n"

    def test_remove_takes_our_notes_and_leaves_a_users_own(self, mount):
        _put(mount, f"Users/carol/{BOT_DIR}/{wl.NOTE_NAME}", "carol's own\n")
        wl.write_notes(mount, bot_dir_name=BOT_DIR, text=wl.note_text("Istota", datetime(2026, 10, 12)))
        notes = wl.remove_notes(mount, bot_dir_name=BOT_DIR)
        assert not (mount / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").exists()
        assert (mount / f"Users/carol/{BOT_DIR}/{wl.NOTE_NAME}").read_text() == "carol's own\n"
        assert notes.done == ["alice"]
        assert [user for user, _ in notes.failures] == ["carol"]

    def test_a_symlinked_bot_folder_gets_no_note(self, mount, tmp_path):
        target = tmp_path / "target"
        target.mkdir()
        _put(mount, "Users/carol/placeholder", "")
        (mount / f"Users/carol/{BOT_DIR}").symlink_to(target)
        notes = wl.write_notes(mount, bot_dir_name=BOT_DIR, text="moved\n")
        assert list(target.iterdir()) == []
        assert [user for user, _ in notes.failures] == ["carol"]

    def test_the_note_says_where_the_files_went(self):
        text = wl.note_text("Istota", datetime(2026, 10, 12, tzinfo=timezone.utc))
        assert "web UI" in text and "2026-10-12" in text and "does not reach Istota" in text
        assert wl.is_our_note(text.encode())
        assert not wl.is_our_note(b"my own notes\n")
        assert not wl.is_our_note(text.encode() + b"and something I added\n")


# --- the config -------------------------------------------------------------------

WIZARD_CONFIG = """\
# Istota configuration, written once by `istota setup` and yours to edit.
# Nothing regenerates it.

bot_name = "Istota"
workspace_path = "/mnt/shared"
workspace_mount_path = "/mnt/shared"

[nextcloud]
url = "https://cloud.example.test"
username = "istota"
dav_prefix = "Shared Files"
auto_share_bot_dir = true

[talk]
enabled = true
"""


class TestLocalizeConfig:
    def test_the_old_name_of_the_mount_key_is_dropped_too(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(WIZARD_CONFIG.replace("workspace_mount_path", "nextcloud_mount_path"))
        assert wl.localize_config(path, "/data/workspace") is True
        document = tomllib.loads(path.read_text())
        assert document["workspace_path"] == "/data/workspace"
        assert "nextcloud_mount_path" not in document
        assert "workspace_mount_path" not in document

    def test_the_wizards_config_is_pointed_at_the_local_tree(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(WIZARD_CONFIG)
        path.chmod(0o600)
        assert wl.localize_config(path, "/data/workspace") is True
        document = tomllib.loads(path.read_text())
        assert document["workspace_path"] == "/data/workspace"
        assert "workspace_mount_path" not in document
        assert document["nextcloud"]["auto_share_bot_dir"] is False
        assert document["nextcloud"]["dav_prefix"] == "Shared Files"
        assert document["talk"] == {"enabled": True}
        assert path.read_text().startswith("# Istota configuration, written once")
        assert path.stat().st_mode & 0o777 == 0o600

    def test_the_previous_file_is_kept_once(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(WIZARD_CONFIG)
        wl.localize_config(path, "/data/workspace")
        backup = tmp_path / "config.toml.pre-localize"
        assert backup.read_text() == WIZARD_CONFIG
        assert wl.localize_config(path, "/data/workspace") is False
        assert backup.read_text() == WIZARD_CONFIG

    def test_a_config_written_by_apply_is_refused_and_left_alone(self, tmp_path):
        text = apply.CONFIG_HEADER + WIZARD_CONFIG.split("\n\n", 1)[1]
        path = tmp_path / "config.toml"
        path.write_text(text)
        with pytest.raises(wl.LocalizeRefused, match="the plan owns it"):
            wl.localize_config(path, "/data/workspace")
        assert path.read_text() == text
        assert not (tmp_path / "config.toml.pre-localize").exists()

    def _changed_from_the_web(self, tmp_path, *, header, diff="-a\n+b", status="applied"):
        """A config as one change on Admin > Configuration left it."""
        db_path = tmp_path / "istota.db"
        body = f'db_path = "{db_path}"\n' + WIZARD_CONFIG.split("\n\n", 1)[1]
        path = tmp_path / "config.toml"
        path.write_text(header + body.replace('username = "istota"', 'username = "istota"\napp_password = "pw"'))
        conn = _init_db(db_path)
        conn.execute(
            "INSERT INTO config_change_requests (status, admin_id, base_digest, document_toml, "
            "changed_sections_json, secret_names_json, diff_text, created_at) "
            "VALUES (?, 'alice', 'd', ?, '[]', '[]', ?, '2026-12-01T00:00:00Z')",
            (status, body.replace('username = "istota"', 'username = "istota"\napp_password = "<unchanged>"'), diff),
        )
        conn.commit()
        conn.close()
        return path

    @staticmethod
    def _marker(path, managed, source):
        apply.write_managed(path.parent, {"config": (managed, source)})

    def test_a_web_changes_own_header_moves(self, tmp_path):
        path = self._changed_from_the_web(tmp_path, header=apply.WEB_CONFIG_HEADER)
        self._marker(path, False, "web")
        assert wl.localize_config(path, "/data/workspace") is True
        assert path.read_text().startswith(apply.WEB_CONFIG_HEADER)

    @pytest.mark.parametrize("status", ["applied", "failed"])
    def test_a_web_change_from_before_1371_moves_and_loses_the_plans_header(self, tmp_path, status):
        path = self._changed_from_the_web(tmp_path, header=apply.CONFIG_HEADER, status=status)
        self._marker(path, False, "web")
        assert wl.localize_config(path, "/data/workspace") is True
        text = path.read_text()
        assert text.startswith(apply.WEB_CONFIG_HEADER) and wl.APPLY_HEADER_MARK not in text
        assert tomllib.loads(text)["nextcloud"]["app_password"] == "pw"

    def test_a_plan_that_wrote_after_the_web_change_still_owns_the_file(self, tmp_path):
        """A snapshot plan leaves the marker saying `web`."""
        path = self._changed_from_the_web(tmp_path, header=apply.CONFIG_HEADER)
        self._marker(path, False, "web")
        path.write_text(path.read_text().replace('bot_name = "Istota"', 'bot_name = "Other"'))
        with pytest.raises(wl.LocalizeRefused, match="delete the comment lines"):
            wl.localize_config(path, "/data/workspace")

    def test_a_web_change_of_only_a_credential_does_not_claim_a_plans_file(self, tmp_path):
        path = self._changed_from_the_web(tmp_path, header=apply.CONFIG_HEADER, diff="")
        self._marker(path, False, "web")
        with pytest.raises(wl.LocalizeRefused, match="the plan owns it"):
            wl.localize_config(path, "/data/workspace")

    @pytest.mark.parametrize("managed,source", [(True, "plan"), (False, "ansible"), (False, "plan")])
    def test_a_plan_that_changed_nothing_still_owns_the_file(self, tmp_path, managed, source):
        """Such an apply leaves the header alone and writes only the marker."""
        path = self._changed_from_the_web(tmp_path, header=apply.WEB_CONFIG_HEADER)
        self._marker(path, managed, source)
        with pytest.raises(wl.LocalizeRefused, match="the plan owns it"):
            wl.localize_config(path, "/data/workspace")

    def test_deleting_the_comment_lines_is_the_way_out_without_a_plan(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(WIZARD_CONFIG.split("\n\n", 1)[1])
        self._marker(path, False, "plan")
        assert wl.localize_config(path, "/data/workspace") is True

    def test_a_config_without_nextcloud_is_refused(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text('workspace_path = "/data/workspace"\n')
        with pytest.raises(wl.LocalizeRefused, match="no mount to move from"):
            wl.localize_config(path, "/data/workspace")

    def test_a_symlinked_config_is_refused(self, tmp_path):
        real = tmp_path / "real.toml"
        real.write_text(WIZARD_CONFIG)
        (tmp_path / "config.toml").symlink_to(real)
        with pytest.raises(OSError):
            wl.localize_config(tmp_path / "config.toml", "/data/workspace")
        assert real.read_text() == WIZARD_CONFIG


# --- the reindex -------------------------------------------------------------------


class TestReindexMovedWorkspace:
    @pytest.fixture
    def moved(self, tmp_path):
        local = tmp_path / "local"
        _put(local, f"Users/alice/{BOT_DIR}/config/USER.md", "alice likes tea\n")
        _put(local, "Users/alice/memories/2026-01-01.md", "a dated memory about kites\n")
        _put(local, f"Users/alice/{BOT_DIR}/playbooks/deploy.md", "# Deploy\n\nrun the deploy script\n")
        _put(local, "Channels/room1/CHANNEL.md", "room notes about boats\n")
        config = Config(
            db_path=tmp_path / "istota.db",
            temp_dir=tmp_path / "temp",
            workspace_path=local,
            nextcloud=NextcloudConfig(url="https://cloud.example.test", username="istota"),
            users={"alice": UserConfig()},
        )
        conn = _init_db(config.db_path)
        _chunk(conn, "alice", "user_memory", f"/mnt/shared/Users/alice/{BOT_DIR}/config/USER.md", "stale tea")
        _chunk(conn, "alice", "playbook", f"/mnt/shared/Users/alice/{BOT_DIR}/playbooks/deploy.md", "stale deploy")
        _chunk(conn, "channel:room1", "channel_memory_durable", "/mnt/shared/Channels/room1/CHANNEL.md", "stale boats")
        yield config, conn, local
        conn.close()

    def test_rows_move_from_the_old_root_to_the_new(self, moved):
        config, conn, local = moved
        assert config.bot_dir_name == BOT_DIR
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
                patch("istota.memory.search.embed_batch", return_value=None):
            stats = wl.reindex_moved_workspace(conn, config, "/mnt/shared")
        sources = _sources(conn)
        assert not [s for s in sources if s[1].startswith("/mnt/shared/")], sources
        real = os.path.realpath(local)
        assert ("alice", f"{real}/Users/alice/{BOT_DIR}/config/USER.md") in sources
        assert ("alice", f"{real}/Users/alice/memories/2026-01-01.md") in sources
        assert ("alice", f"{real}/Users/alice/{BOT_DIR}/playbooks/deploy.md") in sources
        assert ("channel:room1", f"{real}/Channels/room1/CHANNEL.md") in sources
        # The forget runs before the reindex and takes all three (#1192).
        assert stats["removed"] == 3

    def test_a_file_whose_text_did_not_change_keeps_its_rows(self, tmp_path):
        """The old root's rows hold the same text as the files: indexing the
        new root first inserted nothing (rows are unique per content hash),
        and the forget after it left the files with no rows (#1192)."""
        from istota.memory.search import chunk_text
        from istota.memory.sleep_cycle import _playbook_indexed_text

        local = tmp_path / "local"
        playbook = "# Deploy\n\nrun the deploy script\n"
        _put(local, f"Users/alice/{BOT_DIR}/config/USER.md", "alice likes tea\n")
        _put(local, f"Users/alice/{BOT_DIR}/playbooks/deploy.md", playbook)
        config = Config(
            db_path=tmp_path / "istota.db",
            temp_dir=tmp_path / "temp",
            workspace_path=local,
            nextcloud=NextcloudConfig(url="https://cloud.example.test", username="istota"),
            users={"alice": UserConfig()},
        )
        conn = _init_db(config.db_path)
        old = f"/mnt/shared/Users/alice/{BOT_DIR}"
        _chunk(conn, "alice", "user_memory", f"{old}/config/USER.md", "alice likes tea")
        _chunk(
            conn, "alice", "playbook", f"{old}/playbooks/deploy.md",
            chunk_text(_playbook_indexed_text(playbook))[0],
        )
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
                patch("istota.memory.search.embed_batch", return_value=None):
            wl.reindex_moved_workspace(conn, config, "/mnt/shared")
        types = {source_type for _user, source_type in conn.execute(
            "SELECT user_id, source_type FROM memory_chunks WHERE user_id = 'alice'"
        )}
        conn.close()
        assert {"user_memory", "playbook"} <= types

    def test_an_old_root_holding_the_workspace_is_refused(self, moved):
        config, conn, local = moved
        before = _sources(conn)
        with pytest.raises(wl.LocalizeRefused):
            wl.reindex_moved_workspace(conn, config, str(local.parent))
        assert _sources(conn) == before

    # Going back to the mount (#1428): the workspace is `local`, mounted or not.

    @pytest.fixture
    def back(self, moved, monkeypatch):
        config, conn, mount = moved
        config.workspace_mount_path = mount
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "fuse.rclone")
        _chunk(conn, "alice", "memory_file", "/data/workspace/Users/alice/memories/a.md", "the copy")
        up = {"mounted": True}
        monkeypatch.setattr("istota.lib.workspace_marker.os.path.ismount", lambda _p: up["mounted"])
        monkeypatch.setattr("istota.memory.search.ensure_vec_table", lambda *a, **k: False)
        monkeypatch.setattr("istota.memory.search.embed_batch", lambda *a, **k: None)
        return config, conn, up

    def test_a_mount_that_is_down_loses_no_rows(self, back):
        config, conn, up = back
        up["mounted"] = False
        before = _sources(conn)
        with pytest.raises(wl.LocalizeRefused, match="is not mounted.*nothing was deleted"):
            wl.reindex_moved_workspace(conn, config, "/data/workspace")
        assert _sources(conn) == before
        up["mounted"] = True
        stats = wl.reindex_moved_workspace(conn, config, "/data/workspace")
        assert stats["removed"] == 1 and stats["files_skipped"] is None
        assert ("alice", "/data/workspace/Users/alice/memories/a.md") not in _sources(conn)

    def test_a_mount_that_goes_down_on_the_way_is_said(self, back, capsys, monkeypatch):
        from istota import cli

        config, conn, up = back
        conn.commit()
        real = wl.forget_root

        def forget_then_unmount(*args):
            removed = real(*args)
            up["mounted"] = False
            return removed

        monkeypatch.setattr(wl, "forget_root", forget_then_unmount)
        monkeypatch.setattr(cli, "load_config", lambda *_: config)
        args = SimpleNamespace(config=None, forget_root="/data/workspace")
        assert cli.cmd_workspace_reindex(args) == wl.EXIT_IO
        out = capsys.readouterr()
        assert "is not mounted" in out.err and "again" in out.err
        assert out.out == ""
        up["mounted"] = True
        monkeypatch.setattr(wl, "forget_root", real)
        assert cli.cmd_workspace_reindex(args) == 0
        assert [s for _u, s in _sources(conn) if s.endswith("memories/2026-01-01.md")]

    @pytest.mark.parametrize("during", [
        "istota.memory.search.reindex_dated_files", "istota.memory.sleep_cycle.reindex_playbook_files",
    ])
    def test_a_mount_that_goes_down_under_the_last_user_is_said(self, back, monkeypatch, during):
        """The skip is only known before a user's files are read."""
        import importlib

        config, conn, up = back
        module, _, name = during.rpartition(".")
        real = getattr(importlib.import_module(module), name)

        def unmount_first(*args, **kwargs):
            up["mounted"] = False
            return real(*args, **kwargs)

        monkeypatch.setattr(during, unmount_first)
        stats = wl.reindex_moved_workspace(conn, config, "/data/workspace")
        assert "is not mounted" in stats["files_skipped"]

    @pytest.mark.parametrize("call", ["is_dir", "iterdir"])
    def test_a_mount_that_dies_on_the_way_is_said(self, back, capsys, monkeypatch, call):
        """Its mountpoint stays and every call on it raises (#1429)."""
        from istota import cli

        config, conn, _up = back
        conn.commit()
        channels = config.workspace_path / "Channels"
        dead = {"mount": False}
        real_forget, real_call = wl.forget_root, getattr(Path, call)

        def forget_then_die(*args):
            removed = real_forget(*args)
            dead["mount"] = True
            return removed

        def call_on_the_mount(self, *args, **kwargs):
            if dead["mount"] and self == channels:
                raise OSError(errno.ENOTCONN, os.strerror(errno.ENOTCONN), str(self))
            return real_call(self, *args, **kwargs)

        monkeypatch.setattr(wl, "forget_root", forget_then_die)
        monkeypatch.setattr(Path, call, call_on_the_mount)
        monkeypatch.setattr(cli, "load_config", lambda *_: config)
        args = SimpleNamespace(config=None, forget_root="/data/workspace")
        assert cli.cmd_workspace_reindex(args) == wl.EXIT_IO
        out = capsys.readouterr()
        assert "could not be read" in out.err and "Run it again" in out.err
        assert "is mounted" not in out.err  # the same words serve a local workspace
        assert out.out == ""
        assert ("alice", "/data/workspace/Users/alice/memories/a.md") not in _sources(conn)

        monkeypatch.setattr(wl, "forget_root", real_forget)
        dead["mount"] = False
        assert cli.cmd_workspace_reindex(args) == 0
        assert [s for _u, s in _sources(conn) if s.endswith("memories/2026-01-01.md")]


# --- the CLI, through `istota.cli.main` -----------------------------------------------


class TestTheCli:
    """`istota workspace localize` and `localize-config` as the stack runs them."""

    @pytest.fixture
    def install(self, mount, tmp_path):
        config = tmp_path / "config" / "config.toml"
        config.parent.mkdir()
        config.write_text(
            f'db_path = "{tmp_path / "db" / "istota.db"}"\n'
            f'temp_dir = "{tmp_path / "tmp"}"\n'
            f'workspace_path = "{mount}"\n'
            f'nextcloud_mount_path = "{mount}"\n\n'
            "[nextcloud]\n"
            'url = "https://cloud.example.test"\n'
            'username = "istota"\n'
            'app_password = "pw"\n'
        )
        return config

    def _istota(self, config: Path, *args: str):
        import subprocess
        import sys

        env = {k: v for k, v in os.environ.items() if not k.startswith("ISTOTA_")}
        return subprocess.run(
            [sys.executable, "-c", "from istota.cli import main; main()", "-c", str(config), *args],
            capture_output=True, text=True, env=env, timeout=120,
        )

    def test_a_copy_without_the_scheduler_stopped_is_refused(self, install, mount, tmp_path):
        result = self._istota(install, "workspace", "localize", "--from", str(mount), "--to", str(tmp_path / "local"))
        assert result.returncode == wl.EXIT_REFUSED, result.stdout + result.stderr
        assert "--scheduler-stopped" in result.stderr
        assert not (tmp_path / "local").exists()

    def test_a_from_that_is_not_the_configured_workspace_is_refused(self, install, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        result = self._istota(install, "workspace", "localize", "--from", str(other),
                              "--to", str(tmp_path / "local"), "--scheduler-stopped")
        assert result.returncode == wl.EXIT_REFUSED, result.stdout + result.stderr
        assert "not the configured workspace" in result.stderr

    def test_the_copy_reports_then_the_config_moves_then_the_note(self, install, mount, tmp_path):
        dest = tmp_path / "local"
        report = tmp_path / "report.json"
        result = self._istota(install, "workspace", "localize", "--from", str(mount), "--to", str(dest),
                              "--scheduler-stopped", "--report", str(report))
        assert result.returncode == wl.EXIT_OK, result.stdout + result.stderr
        assert (dest / "PERSONA.md").read_text() == "persona\n"
        # ISSUE-722: the copy writes no note; the move is not final yet.
        assert not (mount / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").exists()
        assert json.loads(report.read_text())["entries"]["Users"]["files"] == 3

        # While the config still names the mount, the note is refused.
        result = self._istota(install, "workspace", "moved-note", "--from", str(mount))
        assert result.returncode == wl.EXIT_REFUSED, result.stdout + result.stderr
        assert "is the configured workspace" in result.stderr
        assert not (mount / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").exists()

        result = self._istota(install, "workspace", "localize-config", "--workspace", str(dest))
        assert result.returncode == 0, result.stdout + result.stderr
        document = tomllib.loads(install.read_text())
        assert document["workspace_path"] == str(dest)
        # The fixture spells the mount by its old name, as an install set up
        # before the rename does.
        assert "nextcloud_mount_path" not in document
        assert "workspace_mount_path" not in document
        assert (install.parent / "config.toml.pre-localize").exists()

        result = self._istota(install, "workspace", "moved-note", "--from", str(mount))
        assert result.returncode == 0, result.stdout + result.stderr
        assert wl.is_our_note((mount / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").read_bytes())

        # Going back: the note comes off again.
        result = self._istota(install, "workspace", "moved-note", "--from", str(mount), "--remove")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (mount / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").exists()

        # The copy refuses once the config no longer says mount.
        result = self._istota(install, "workspace", "localize", "--from", str(mount), "--to", str(dest),
                              "--scheduler-stopped", "--resume")
        assert result.returncode == wl.EXIT_REFUSED
        assert "not mount mode" in result.stderr

    def test_a_reindex_with_the_mount_down_is_refused(self, install, tmp_path):
        """It cleared the index and exited 0 (#1428)."""
        install.write_text(install.read_text() + "\n[users.alice]\n")
        (tmp_path / "db").mkdir()
        conn = _init_db(tmp_path / "db" / "istota.db")
        _chunk(conn, "alice", "memory_file", "/data/workspace/Users/alice/memories/a.md", "kites")
        conn.commit()
        result = self._istota(install, "workspace", "reindex", "--forget-root", "/data/workspace")
        assert result.returncode == wl.EXIT_REFUSED, result.stdout + result.stderr
        assert "REFUSE" in result.stderr and "nothing was deleted" in result.stderr
        assert "reindexed" not in result.stdout
        assert _sources(conn) == {("alice", "/data/workspace/Users/alice/memories/a.md")}
        conn.close()

    def test_the_check_answers_without_writing(self, install):
        before = install.read_text()
        result = self._istota(install, "workspace", "localize-config", "--check")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "can be moved" in result.stdout
        install.write_text(apply.CONFIG_HEADER + before)
        result = self._istota(install, "workspace", "localize-config", "--check")
        assert result.returncode == wl.EXIT_REFUSED
        assert "the plan owns it" in result.stderr
        assert install.read_text() == apply.CONFIG_HEADER + before
        assert not (install.parent / "config.toml.pre-localize").exists()

    def test_skipped_entries_exit_2(self, install, mount, tmp_path):
        os.mkfifo(mount / "Groups/g1/pipe")
        result = self._istota(install, "workspace", "localize", "--from", str(mount), "--to", str(tmp_path / "local"),
                              "--scheduler-stopped", "--report", str(tmp_path / "r.json"))
        assert result.returncode == wl.EXIT_SKIPPED, result.stdout + result.stderr
        assert "skipped Groups/g1/pipe: fifo" in result.stdout
        assert not (mount / f"Users/alice/{BOT_DIR}/{wl.NOTE_NAME}").exists()

    def test_the_check_refuses_a_destination_with_files_and_writes_nothing(self, install, mount, tmp_path):
        """ISSUE-722: the empty-destination check ran only inside the copy, after
        `istota-stack` had stopped the stack. `--check` asks it first."""
        dest = tmp_path / "local"
        _put(dest, "Users/alice/left-over.md", "from an earlier local install")
        result = self._istota(install, "workspace", "localize", "--from", str(mount), "--to", str(dest), "--check")
        assert result.returncode == wl.EXIT_REFUSED, result.stdout + result.stderr
        assert "--resume" in result.stderr
        assert _tree(dest) == {"Users/alice/left-over.md": "from an earlier local install"}
        assert not (tmp_path / "workspace-localize-report.json").exists()

        result = self._istota(install, "workspace", "localize", "--from", str(mount), "--to", str(dest),
                              "--check", "--resume")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _tree(dest) == {"Users/alice/left-over.md": "from an earlier local install"}

    def test_the_check_passes_an_empty_destination(self, install, mount, tmp_path):
        result = self._istota(install, "workspace", "localize", "--from", str(mount),
                              "--to", str(tmp_path / "local"), "--check")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (tmp_path / "local").exists()
