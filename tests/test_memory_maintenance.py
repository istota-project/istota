"""ISSUE-1079: memory retention runs once a day whatever the night's extraction
did, for every user and for every room with a memory folder or indexed rows,
and nothing about it waits on the brain."""

import os
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from istota import db
from istota.config import (
    ChannelSleepCycleConfig,
    Config,
    MemorySearchConfig,
    SleepCycleConfig,
    UserConfig,
)
from istota.memory.sleep_cycle import (
    channel_retention_tokens,
    maintain_user_memory,
    run_channel_memory_maintenance,
    run_user_memory_maintenance,
)
from istota.scheduler import check_memory_maintenance


@pytest.fixture
def config(tmp_path, db_path):
    mount = tmp_path / "mount"
    mount.mkdir()
    return Config(
        db_path=db_path,
        temp_dir=tmp_path / "temp",
        workspace_path=mount,
        memory_search=MemorySearchConfig(enabled=False),
        sleep_cycle=SleepCycleConfig(
            enabled=True, memory_retention_days=30,
            knowledge_graph_audit_retention_days=365,
        ),
        channel_sleep_cycle=ChannelSleepCycleConfig(
            enabled=True, memory_retention_days=30,
        ),
        users={"alice": UserConfig(timezone="UTC")},
    )


def _old_name(days=200):
    return (datetime.now(ZoneInfo("UTC")) - timedelta(days=days)).strftime("%Y-%m-%d") + ".md"


def _dated(directory, days):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _old_name(days)
    path.write_text("- an old memory\n")
    return path


def _backdate_chunks(conn, user_id, days):
    when = (datetime.now(ZoneInfo("UTC")) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE memory_chunks SET created_at = ? WHERE user_id = ?", (when, user_id))
    conn.commit()


def _chunk_count(conn, user_id):
    return conn.execute(
        "SELECT COUNT(*) FROM memory_chunks WHERE user_id = ?", (user_id,),
    ).fetchone()[0]


@pytest.fixture
def no_vec():
    with patch("istota.memory.search.enable_vec_extension", return_value=False), \
            patch("istota.memory.search.ensure_vec_table", return_value=False):
        yield


class TestUserRetention:
    def test_a_quiet_user_s_old_dated_file_is_pruned(self, config):
        memories = config.workspace_path / "Users" / "alice" / "memories"
        old = _dated(memories, 200)
        recent = _dated(memories, 5)

        check_memory_maintenance(config)

        assert not old.exists()
        assert recent.exists()

    def test_it_runs_with_the_sleep_cycle_off_and_the_brain_down(self, config):
        """No model call, so neither the extraction switch nor the
        availability breaker has a say in it."""
        from istota.brain._fallback import open_primary_breaker

        config.sleep_cycle.enabled = False
        open_primary_breaker(config.brain.kind, 900, "usage_limit")
        old = _dated(config.workspace_path / "Users" / "alice" / "memories", 200)

        check_memory_maintenance(config)

        assert not old.exists()

    def test_old_ephemeral_chunks_go_and_recent_ones_stay(self, config, no_vec):
        from istota.memory.search import index_conversation

        with db.get_db(config.db_path) as conn:
            index_conversation(conn, "alice", 9001, "the quokkafern code is 9", "Noted.")
            _backdate_chunks(conn, "alice", 200)
            index_conversation(conn, "alice", 9002, "the heronlark delivery is Tuesday", "Ok.")

        check_memory_maintenance(config)

        with db.get_db(config.db_path) as conn:
            ids = {r[0] for r in conn.execute(
                "SELECT source_id FROM memory_chunks WHERE user_id = 'alice'"
            )}
        assert ids == {"9002"}

    def test_each_knob_reaches_its_cleanup(self, config, db_path):
        config.playbooks.enabled = True
        config.playbooks.retention_days = 90
        with patch("istota.memory.knowledge_graph.cleanup_old_audit_rows", return_value=0) as audit, \
                patch("istota.memory.sleep_cycle.cleanup_old_playbooks", return_value=0) as playbooks, \
                patch("istota.memory.search.cleanup_old_chunks", return_value=0) as chunks:
            with db.get_db(db_path) as conn:
                maintain_user_memory(config, conn, "alice")

        assert audit.call_args.args[1:] == ("alice", 365)
        assert playbooks.call_args.args[1:] == ("alice", 90)
        assert chunks.call_args.args[1:] == ("alice", 30)

    def test_zero_keeps_everything(self, config, db_path):
        config.sleep_cycle.memory_retention_days = 0
        config.sleep_cycle.knowledge_graph_audit_retention_days = 0
        old = _dated(config.workspace_path / "Users" / "alice" / "memories", 200)
        with patch("istota.memory.knowledge_graph.cleanup_old_audit_rows") as audit, \
                patch("istota.memory.search.cleanup_old_chunks") as chunks:
            with db.get_db(db_path) as conn:
                maintain_user_memory(config, conn, "alice")

        assert old.exists()
        audit.assert_not_called()
        chunks.assert_not_called()

    def test_one_user_failing_does_not_cost_the_next(self, config, db_path):
        config.users = {"alice": UserConfig(timezone="UTC"), "bob": UserConfig(timezone="UTC")}
        old = _dated(config.workspace_path / "Users" / "bob" / "memories", 200)
        real = maintain_user_memory

        def flaky(cfg, conn, user_id):
            if user_id == "alice":
                raise RuntimeError("boom")
            real(cfg, conn, user_id)

        with patch("istota.memory.sleep_cycle.maintain_user_memory", side_effect=flaky):
            with db.get_db(db_path) as conn:
                run_user_memory_maintenance(conn, config)

        assert not old.exists()


class TestChannelRetention:
    def test_an_idle_room_s_old_dated_file_is_pruned(self, config):
        memories = config.workspace_path / "Channels" / "room123" / "memories"
        old = _dated(memories, 200)
        recent = _dated(memories, 5)

        check_memory_maintenance(config)

        assert not old.exists()
        assert recent.exists()

    def test_a_room_with_rows_and_no_folder_is_pruned(self, config, no_vec):
        """A room whose nights all came back with nothing has indexed turns
        and no memories folder."""
        from istota.memory.search import index_conversation

        with db.get_db(config.db_path) as conn:
            index_conversation(conn, "channel:quietroom", 9101, "the locker is fenwhistle", "Ok.")
            _backdate_chunks(conn, "channel:quietroom", 200)

        check_memory_maintenance(config)

        with db.get_db(config.db_path) as conn:
            assert _chunk_count(conn, "channel:quietroom") == 0

    def test_a_linked_room_dir_is_not_followed(self, config, tmp_path):
        outside = tmp_path / "outside"
        victim = _dated(outside / "memories", 200)
        channels = config.workspace_path / "Channels"
        channels.mkdir()
        (channels / "linked").symlink_to(outside, target_is_directory=True)

        with db.get_db(config.db_path) as conn:
            assert "linked" not in channel_retention_tokens(config, conn)
        check_memory_maintenance(config)

        assert victim.exists()

    def test_a_durable_row_stays(self, config, db_path, no_vec):
        from istota.memory.search import _insert_chunks

        with db.get_db(db_path) as conn:
            _insert_chunks(
                conn, "channel:room123", "channel_memory_durable",
                "/m/Channels/room123/CHANNEL.md", ["- the spare key is under the heronstone"],
            )
            _backdate_chunks(conn, "channel:room123", 400)
            run_channel_memory_maintenance(conn, config)
            assert _chunk_count(conn, "channel:room123") == 1


class TestChannelMdIsReindexedDaily:
    """ISSUE-1095: CHANNEL.md was re-indexed only at the end of a room's
    extraction, which a quiet room never reaches, so a removed line kept
    matching search and recall."""

    @pytest.fixture
    def search_config(self, config, no_vec):
        config.memory_search = MemorySearchConfig(enabled=True, auto_index_memory_files=True)
        config.sleep_cycle.enabled = False
        config.channel_sleep_cycle.enabled = False
        return config

    @staticmethod
    def _durable(conn, token):
        return [r[0] for r in conn.execute(
            "SELECT content FROM memory_chunks "
            "WHERE user_id = ? AND source_type = 'channel_memory_durable'",
            (f"channel:{token}",),
        )]

    def test_an_edit_in_a_quiet_room_reaches_the_index(self, search_config):
        from istota.memory.sleep_cycle import _reindex_channel_durable

        room = search_config.workspace_path / "Channels" / "room123"
        room.mkdir(parents=True)
        md = room / "CHANNEL.md"
        md.write_text("- the wifi password is lanternmoss\n- bins go out tuesday\n")
        with db.get_db(search_config.db_path) as conn:
            _reindex_channel_durable(search_config, conn, "room123")
        md.write_text("- bins go out tuesday\n")

        check_memory_maintenance(search_config)

        with db.get_db(search_config.db_path) as conn:
            durable = self._durable(conn, "room123")
        assert durable and not any("lanternmoss" in text for text in durable)

    def test_a_deleted_channel_md_in_a_room_with_no_folder_leaves_the_index(
        self, search_config,
    ):
        from istota.memory.sleep_cycle import _reindex_channel_durable

        room = search_config.workspace_path / "Channels" / "room456"
        room.mkdir(parents=True)
        (room / "CHANNEL.md").write_text("- spare key under the heronstone planter\n")
        with db.get_db(search_config.db_path) as conn:
            _reindex_channel_durable(search_config, conn, "room456")
        (room / "CHANNEL.md").unlink()
        room.rmdir()

        check_memory_maintenance(search_config)

        with db.get_db(search_config.db_path) as conn:
            assert self._durable(conn, "room456") == []


class TestUserMdIsReindexedDaily:
    """ISSUE-1186: USER.md was re-indexed only by a curation night or a hand-run
    reindex, so a line the memory CLI removed kept matching search for good."""

    @pytest.fixture
    def search_config(self, config, no_vec):
        config.memory_search = MemorySearchConfig(enabled=True, auto_index_memory_files=True)
        config.sleep_cycle.enabled = False
        config.channel_sleep_cycle.enabled = False
        return config

    @staticmethod
    def _user_md(config):
        path = config.workspace_path / "Users/alice" / config.bot_dir_name / "config/USER.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _hits(config, word):
        from istota.memory.search import search

        with db.get_db(config.db_path) as conn:
            return [r.content for r in search(conn, "alice", word, vector=False)]

    def test_a_removed_bullet_leaves_the_index(self, search_config):
        from istota.memory.search import reindex_all

        user_md = self._user_md(search_config)
        user_md.write_text("## Home\n- alarm code is zebraquartz 4471\n- bins go out tuesday\n")
        with db.get_db(search_config.db_path) as conn:
            reindex_all(conn, search_config, "alice")
        user_md.write_text("## Home\n- bins go out tuesday\n- the gate sticks in frostwillow weather\n")

        check_memory_maintenance(search_config)

        assert self._hits(search_config, "zebraquartz") == []
        assert len(self._hits(search_config, "frostwillow")) == 1

    def test_a_deleted_user_md_leaves_the_index(self, search_config):
        from istota.memory.search import reindex_all

        user_md = self._user_md(search_config)
        user_md.write_text("## Home\n- alarm code is zebraquartz 4471\n")
        with db.get_db(search_config.db_path) as conn:
            reindex_all(conn, search_config, "alice")
        user_md.unlink()

        check_memory_maintenance(search_config)

        assert self._hits(search_config, "zebraquartz") == []

    def test_off_when_memory_files_are_not_auto_indexed(self, search_config):
        from istota.memory.search import reindex_all

        user_md = self._user_md(search_config)
        user_md.write_text("## Home\n- alarm code is zebraquartz 4471\n")
        with db.get_db(search_config.db_path) as conn:
            reindex_all(conn, search_config, "alice")
        user_md.write_text("## Home\n- bins go out tuesday\n")
        search_config.memory_search.auto_index_memory_files = False

        check_memory_maintenance(search_config)

        assert len(self._hits(search_config, "zebraquartz")) == 1


class TestPlaybooksAreReindexedDaily:
    """ISSUE-1192: recall serves playbooks from memory_chunks, and nothing
    re-read the files, so a playbook deleted or corrected by hand kept being
    recalled with its old steps."""

    PB = {
        "title": "Publish the newsletter", "triggers": ["newsletter", "mailout"],
        "steps": "1. Run `publish --list oldlist-quillmoss`", "ref": "7",
    }

    @pytest.fixture
    def pb_config(self, config, no_vec):
        from istota.config import PlaybooksConfig

        config.memory_search = MemorySearchConfig(enabled=True, auto_index_memory_files=True)
        config.playbooks = PlaybooksConfig(enabled=True)
        config.sleep_cycle.enabled = False
        config.channel_sleep_cycle.enabled = False
        return config

    def _write(self, config):
        from istota.memory.sleep_cycle import _process_extracted_playbooks

        with db.get_db(config.db_path) as conn:
            _process_extracted_playbooks(config, conn, "alice", [self.PB], "2026-12-01", 7)
        return (config.workspace_path / "Users/alice" / config.bot_dir_name
                / "playbooks/publish-the-newsletter.md")

    @staticmethod
    def _hits(config, word):
        from istota.memory.search import search

        with db.get_db(config.db_path) as conn:
            return [
                r.content for r in search(
                    conn, "alice", word, source_types=["playbook"], vector=False,
                )
            ]

    @staticmethod
    def _row_ids(config):
        with db.get_db(config.db_path) as conn:
            return [r[0] for r in conn.execute(
                "SELECT id FROM memory_chunks WHERE user_id = 'alice' "
                "AND source_type = 'playbook' ORDER BY id"
            )]

    def test_a_deleted_playbook_leaves_recall(self, pb_config):
        path = self._write(pb_config)
        path.unlink()

        check_memory_maintenance(pb_config)

        assert self._hits(pb_config, "quillmoss") == []

    def test_a_pinned_correction_reaches_recall(self, pb_config):
        path = self._write(pb_config)
        path.write_text(
            "---\ntitle: Publish the newsletter\ntriggers: [newsletter]\npinned: true\n---\n\n"
            "# Publish the newsletter\n\n1. Run `publish --list newlist-sablewren`\n"
        )

        check_memory_maintenance(pb_config)

        assert self._hits(pb_config, "quillmoss") == []
        assert len(self._hits(pb_config, "sablewren")) == 1

    def test_an_unchanged_playbook_is_left_as_indexed(self, pb_config):
        self._write(pb_config)
        before = self._row_ids(pb_config)

        check_memory_maintenance(pb_config)

        assert self._row_ids(pb_config) == before
        # The triggers stay searchable: the file's text is read back into the
        # shape the sleep cycle indexed, not reduced to its body.
        assert len(self._hits(pb_config, "mailout")) == 1

    def test_a_deleted_playbooks_folder_leaves_recall(self, pb_config):
        path = self._write(pb_config)
        path.unlink()
        path.parent.rmdir()

        check_memory_maintenance(pb_config)

        assert self._hits(pb_config, "quillmoss") == []

    @pytest.mark.requires_dac
    def test_an_unreadable_playbook_keeps_its_rows(self, pb_config):
        path = self._write(pb_config)
        path.chmod(0)
        try:
            check_memory_maintenance(pb_config)
        finally:
            path.chmod(0o644)

        assert len(self._hits(pb_config, "quillmoss")) == 1

    def test_a_renamed_playbook_keeps_its_rows(self, pb_config):
        path = self._write(pb_config)
        path.rename(path.with_name("newsletter.md"))

        check_memory_maintenance(pb_config)

        with db.get_db(pb_config.db_path) as conn:
            sources = {r[0] for r in conn.execute(
                "SELECT source_id FROM memory_chunks WHERE source_type = 'playbook'"
            )}
        assert [os.path.basename(s) for s in sources] == ["newsletter.md"]

    def test_a_deleted_playbook_leaves_recall_with_indexing_off(self, pb_config):
        path = self._write(pb_config)
        path.unlink()
        pb_config.memory_search.auto_index_memory_files = False

        check_memory_maintenance(pb_config)

        assert self._hits(pb_config, "quillmoss") == []

    def test_a_bot_folder_that_is_not_there_deletes_nothing(self, pb_config):
        import shutil

        path = self._write(pb_config)
        shutil.rmtree(path.parent.parent)

        check_memory_maintenance(pb_config)

        assert len(self._hits(pb_config, "quillmoss")) == 1


class TestRetentionLeftTheExtractionPath:
    @patch("istota.memory.sleep_cycle._run_sleep_cycle_brain")
    def test_a_writing_night_prunes_nothing_itself(self, mock_run, config, db_path):
        """The night's extraction no longer carries retention; the daily pass
        is its one caller."""
        from istota.memory.sleep_cycle import process_user_sleep_cycle

        mock_run.return_value = (True, "- A memory (2026-01-28)\n")
        old = _dated(config.workspace_path / "Users" / "alice" / "memories", 200)
        with db.get_db(db_path) as conn:
            t = db.create_task(conn, prompt="Tell me about Alpha", user_id="alice")
            db.update_task_status(conn, t, "running")
            db.update_task_status(conn, t, "completed", result="Going well.")
            assert process_user_sleep_cycle(config, conn, "alice") is True

        assert old.exists()
