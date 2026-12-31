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


class TestDatedMemoriesAreReindexedDaily:
    """ISSUE-1406: nothing compared a dated memory's rows with its file, so the
    text of one deleted or corrected by hand kept matching search, and a full
    reindex did not take it out either."""

    USER_DIR = "Users/alice/memories"
    ROOM = "room789"
    ROOM_DIR = f"Channels/{ROOM}/memories"

    @pytest.fixture
    def search_config(self, config, no_vec):
        config.memory_search = MemorySearchConfig(enabled=True, auto_index_memory_files=True)
        config.sleep_cycle.enabled = False
        config.sleep_cycle.memory_retention_days = 0
        config.channel_sleep_cycle.enabled = False
        config.channel_sleep_cycle.memory_retention_days = 0
        return config

    @staticmethod
    def _write(config, directory, name, text):
        path = config.workspace_path / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    @staticmethod
    def _reindex(config):
        from istota.memory.search import reindex_all

        with db.get_db(config.db_path) as conn:
            return reindex_all(conn, config, "alice")

    @staticmethod
    def _hits(config, namespace, word):
        from istota.memory.search import search

        with db.get_db(config.db_path) as conn:
            return [r.content for r in search(conn, namespace, word, vector=False)]

    @pytest.fixture(params=["user", "room"])
    def place(self, request):
        if request.param == "user":
            return "alice", self.USER_DIR
        return f"channel:{self.ROOM}", self.ROOM_DIR

    @pytest.fixture(params=["nightly", "reindex_all"])
    def refresh(self, request):
        return check_memory_maintenance if request.param == "nightly" else self._reindex

    def test_a_deleted_file_leaves_the_index(self, search_config, place, refresh):
        namespace, directory = place
        gone = self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._write(search_config, directory, "2026-12-02.md", "- bins go out frostwillow\n")
        self._reindex(search_config)
        assert len(self._hits(search_config, namespace, "zebraquartz")) == 1
        gone.unlink()

        refresh(search_config)

        assert self._hits(search_config, namespace, "zebraquartz") == []
        assert len(self._hits(search_config, namespace, "frostwillow")) == 1

    @pytest.mark.parametrize("text", ["- alarm code changed heronlark\n", "", " \n"])
    def test_an_edited_or_emptied_file_loses_its_old_text(self, search_config, place, refresh, text):
        namespace, directory = place
        path = self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        path.write_text(text)

        refresh(search_config)

        assert self._hits(search_config, namespace, "zebraquartz") == []
        assert len(self._hits(search_config, namespace, "heronlark")) == (1 if text.strip() else 0)

    def test_a_deleted_folder_leaves_the_index(self, search_config, place, refresh):
        namespace, directory = place
        path = self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        path.unlink()
        path.parent.rmdir()

        refresh(search_config)

        assert self._hits(search_config, namespace, "zebraquartz") == []

    def test_a_deleted_file_goes_with_indexing_off(self, search_config, place):
        namespace, directory = place
        path = self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        kept = self._write(search_config, directory, "2026-12-02.md", "- bins frostwillow\n")
        self._reindex(search_config)
        path.unlink()
        kept.write_text("- bins heronlark\n")
        search_config.memory_search.auto_index_memory_files = False

        check_memory_maintenance(search_config)

        assert self._hits(search_config, namespace, "zebraquartz") == []
        assert self._hits(search_config, namespace, "heronlark") == []

    def test_an_unchanged_file_is_left_as_indexed(self, search_config, place):
        namespace, directory = place
        self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        # The same text twice is one row, which must not mean a re-index a day.
        self._write(search_config, directory, "2026-12-02.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)

        def rows():
            with db.get_db(search_config.db_path) as conn:
                return conn.execute(
                    "SELECT id, source_id FROM memory_chunks WHERE user_id = ?", (namespace,),
                ).fetchall()

        before = [tuple(r) for r in rows()]
        check_memory_maintenance(search_config)
        assert before and [tuple(r) for r in rows()] == before

    def test_a_renamed_file_keeps_its_text(self, search_config, place, refresh):
        namespace, directory = place
        path = self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        path.rename(path.with_name("2026-12-03.md"))

        refresh(search_config)

        assert len(self._hits(search_config, namespace, "zebraquartz")) == 1

    def test_an_unreadable_file_keeps_its_rows(self, search_config, place, refresh):
        namespace, directory = place
        path = self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        path.write_bytes(b"\xff\xfe not text")

        refresh(search_config)

        assert len(self._hits(search_config, namespace, "zebraquartz")) == 1

    def test_a_file_the_listing_left_out_keeps_its_rows(self, search_config, place, refresh, monkeypatch):
        """Half a listing is not a deletion: each missing name is asked for."""
        import contextlib

        namespace, directory = place
        self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._write(search_config, directory, "2026-12-02.md", "- bins frostwillow\n")
        self._reindex(search_config)
        real = os.scandir

        @contextlib.contextmanager
        def short(target):
            with real(target) as entries:
                yield [e for e in entries if e.name != "2026-12-01.md"]

        monkeypatch.setattr("istota.memory.search.os.scandir", short)
        refresh(search_config)

        assert len(self._hits(search_config, namespace, "zebraquartz")) == 1

    def test_a_linked_memories_folder_deletes_nothing(self, search_config, place, refresh, tmp_path):
        namespace, directory = place
        path = self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        path.parent.rename(tmp_path / "moved")
        (search_config.workspace_path / directory).symlink_to(elsewhere)

        refresh(search_config)

        assert len(self._hits(search_config, namespace, "zebraquartz")) == 1

    def test_an_empty_workspace_deletes_nothing(self, search_config, place, refresh, tmp_path):
        namespace, directory = place
        self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        search_config.workspace_path.rename(tmp_path / "away")
        search_config.workspace_path.mkdir()

        refresh(search_config)

        assert len(self._hits(search_config, namespace, "zebraquartz")) == 1

    def test_a_mount_that_went_away_deletes_nothing(self, search_config, refresh, tmp_path, monkeypatch):
        """The mountpoint of a mount that is gone is a local folder, in which
        the daemon may have made the users' folders anew."""
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "fuse.rclone")
        user_md = f"Users/alice/{search_config.bot_dir_name}/config"
        room = f"Channels/{self.ROOM}"
        self._write(search_config, self.USER_DIR, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._write(search_config, self.ROOM_DIR, "2026-12-01.md", "- the key heronlark\n")
        self._write(search_config, user_md, "USER.md", "- likes frostwillow\n")
        self._write(search_config, room, "CHANNEL.md", "- notes lanternmoss\n")
        self._reindex(search_config)
        search_config.workspace_mount_path = search_config.workspace_path
        search_config.workspace_path.rename(tmp_path / "away")
        for directory in (self.USER_DIR, self.ROOM_DIR, user_md):
            (search_config.workspace_path / directory).mkdir(parents=True)

        refresh(search_config)

        assert len(self._hits(search_config, "alice", "zebraquartz")) == 1
        assert len(self._hits(search_config, "alice", "frostwillow")) == 1
        assert len(self._hits(search_config, f"channel:{self.ROOM}", "heronlark")) == 1
        assert len(self._hits(search_config, f"channel:{self.ROOM}", "lanternmoss")) == 1

    def test_a_deleted_file_goes_while_the_mount_is_there(self, search_config, refresh, monkeypatch):
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "fuse.rclone")
        monkeypatch.setattr("istota.lib.workspace_marker.os.path.ismount", lambda p: True)
        path = self._write(search_config, self.USER_DIR, "2026-12-01.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        search_config.workspace_mount_path = search_config.workspace_path
        path.unlink()

        refresh(search_config)

        assert self._hits(search_config, "alice", "zebraquartz") == []

    def test_a_file_indexed_by_hand_is_not_a_dated_memory(self, search_config, refresh):
        """`memory_search index file` records the same type for any file."""
        from istota.memory.search import index_file

        note = self._write(search_config, "Users/alice", "recipe.md", "- soup with zebraquartz\n")
        with db.get_db(search_config.db_path) as conn:
            index_file(conn, "alice", str(note), note.read_text())
        self._write(search_config, self.USER_DIR, "2026-12-01.md", "- bins\n")

        refresh(search_config)

        assert len(self._hits(search_config, "alice", "zebraquartz")) == 1

    def test_a_reindexed_file_keeps_what_the_night_attached(self, search_config):
        """A topic and an episode's end belong to the chunk's text, so a chunk
        an edit did not touch keeps them."""
        from istota.memory.search import chunk_text, index_file

        text = "\n\n".join(f"- {'wordy ' * 300}item{i}" for i in range(3))
        path = self._write(search_config, self.USER_DIR, "2026-12-01.md", text)
        chunks = chunk_text(text)
        assert len(chunks) > 1
        with db.get_db(search_config.db_path) as conn:
            index_file(
                conn, "alice", str(path), text,
                topic_per_chunk=["work"] * len(chunks),
                valid_until_per_chunk=["2026-12-05"] * len(chunks),
            )
        path.write_text(text + " zebraquartz")

        check_memory_maintenance(search_config)

        with db.get_db(search_config.db_path) as conn:
            rows = conn.execute(
                "SELECT content, topic, valid_until FROM memory_chunks WHERE user_id = 'alice' "
                "ORDER BY chunk_index",
            ).fetchall()
        assert "zebraquartz" in rows[-1][0]
        assert tuple(rows[0])[1:] == ("work", "2026-12-05")

    def test_a_room_whose_folder_is_still_under_an_old_name_keeps_its_rows(self, search_config):
        """The folder of a renamed room moves after its rows do."""
        from istota.memory.search import index_file

        with db.get_db(search_config.db_path) as conn:
            room = db.register_room(conn, None, "alice", origin="web", name="r").token
            conn.execute(
                "INSERT INTO room_token_migration VALUES ('oldname', ?, datetime('now'))", (room,),
            )
            index_file(
                conn, f"channel:{room}",
                str(search_config.workspace_path / f"Channels/{room}/memories/2026-12-01.md"),
                "- alarm code zebraquartz\n", "channel_memory",
            )
        self._write(search_config, "Channels/oldname/memories", "2026-12-01.md", "- alarm code zebraquartz\n")

        check_memory_maintenance(search_config)

        assert len(self._hits(search_config, f"channel:{room}", "zebraquartz")) == 1

    def test_rows_under_an_old_name_go_once_the_folder_has_moved(self, search_config, refresh):
        """Recall reads a room's old names too, so what they hold has to follow
        the files as well."""
        from istota.memory.search import index_file

        with db.get_db(search_config.db_path) as conn:
            room = db.register_room(conn, None, "alice", origin="web", name="r").token
            conn.execute(
                "INSERT INTO room_token_migration VALUES ('oldname', ?, datetime('now'))", (room,),
            )
            old = search_config.workspace_path / "Channels/oldname"
            index_file(conn, "channel:oldname", str(old / "memories/2026-12-01.md"),
                       "- alarm code zebraquartz\n", "channel_memory")
            index_file(conn, "channel:oldname", str(old / "CHANNEL.md"),
                       "- door code quillmoss\n", "channel_memory_durable")
        self._write(search_config, f"Channels/{room}/memories", "2026-12-01.md", "- alarm heronlark\n")
        self._write(search_config, f"Channels/{room}", "CHANNEL.md", "- door frostwillow\n")

        refresh(search_config)

        assert self._hits(search_config, "channel:oldname", "zebraquartz") == []
        assert self._hits(search_config, "channel:oldname", "quillmoss") == []
        assert len(self._hits(search_config, f"channel:{room}", "heronlark")) == 1

    def test_text_two_files_share_stays_when_one_is_edited(self, search_config, place, refresh):
        """One row holds it, under the file indexed first."""
        namespace, directory = place
        later = self._write(search_config, directory, "2026-12-02.md", "- alarm code zebraquartz\n")
        self._reindex(search_config)
        self._write(search_config, directory, "2026-12-01.md", "- alarm code zebraquartz\n")
        later.write_text("- alarm code changed\n")

        refresh(search_config)

        assert len(self._hits(search_config, namespace, "zebraquartz")) == 1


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


class TestRetentionByTheDayOfTheText:
    """#1634: a dated memory's row has the date of its file, and retention
    deletes by it, so the two have to go together."""

    USER_DIR = "Users/alice/memories"
    ROOM_DIR = "Channels/room789/memories"

    @pytest.fixture
    def indexed(self, config, no_vec):
        config.memory_search = MemorySearchConfig(enabled=True, auto_index_memory_files=True)
        return config

    @pytest.fixture
    def index_calls(self):
        from istota.memory import search

        with patch.object(search, "index_file", wraps=search.index_file) as calls:
            yield calls

    @staticmethod
    def _at(monkeypatch, when):
        """The clock of the passes and of the deletes behind them."""
        import istota.memory.search as search
        import istota.memory.sleep_cycle as sleep_cycle

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return when.astimezone(tz) if tz else when.replace(tzinfo=None)

        monkeypatch.setattr(sleep_cycle, "datetime", Clock)
        monkeypatch.setattr(search, "datetime", Clock)

    @staticmethod
    def _write(config, directory, name):
        path = config.workspace_path / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"- a note of {name}\n")
        return path

    @staticmethod
    def _rows(config, namespace):
        with db.get_db(config.db_path) as conn:
            return {
                os.path.basename(r[0]): (r[1], r[2]) for r in conn.execute(
                    "SELECT source_id, id, created_at FROM memory_chunks WHERE user_id = ?", (namespace,))
            }

    @staticmethod
    def _maintain(config):
        with db.get_db(config.db_path) as conn:
            run_user_memory_maintenance(conn, config)
            run_channel_memory_maintenance(conn, config)

    @pytest.mark.parametrize("zone", ["Etc/GMT+12", "America/Los_Angeles", "UTC", "Pacific/Kiritimati"])
    @pytest.mark.parametrize("hour", [0, 13, 23])
    def test_rows_and_files_go_on_the_same_day(self, indexed, index_calls, monkeypatch, zone, hour):
        """Whatever the user's zone: files go by their calendar and rows by UTC."""
        indexed.users["alice"].timezone = zone
        for days in range(27, 34):
            name = (datetime(2026, 12, 10) - timedelta(days=days)).strftime("%Y-%m-%d.md")
            self._write(indexed, self.USER_DIR, name)
            self._write(indexed, self.ROOM_DIR, name)

        for day in (10, 11, 12, 13):
            self._at(monkeypatch, datetime(2026, 12, day, hour, 30, tzinfo=ZoneInfo("UTC")))
            before = {n: self._rows(indexed, n) for n in ("alice", "channel:room789")}
            index_calls.reset_mock()
            self._maintain(indexed)
            for namespace, directory in (("alice", self.USER_DIR), ("channel:room789", self.ROOM_DIR)):
                kept = {p.name for p in (indexed.workspace_path / directory).iterdir()}
                rows = self._rows(indexed, namespace)
                assert set(rows) == kept
                if day > 10:
                    assert kept < set(before[namespace])
                    assert rows == {n: before[namespace][n] for n in kept}
            if day > 10:
                assert index_calls.call_count == 0

    def test_the_repair_takes_no_row_before_its_file(self, indexed, index_calls, monkeypatch):
        """A year of files indexed again in one go, as a workspace move does."""
        self._at(monkeypatch, datetime(2026, 12, 10, 13, 30, tzinfo=ZoneInfo("UTC")))
        kept = {(datetime(2026, 12, 10) - timedelta(days=d)).strftime("%Y-%m-%d.md") for d in (1, 15, 29, 30)}
        for name in kept | {"2026-01-05.md"}:
            self._write(indexed, self.USER_DIR, name)
        with db.get_db(indexed.db_path) as conn:
            from istota.memory.search import reindex_dated_files
            reindex_dated_files(conn, "alice", "memory_file", indexed.workspace_root("alice"), ("memories",))
            conn.execute("UPDATE memory_chunks SET created_at = '2026-12-10 09:00:00'")
        ids = {name: row[0] for name, row in self._rows(indexed, "alice").items()}
        index_calls.reset_mock()

        for _ in range(3):
            self._maintain(indexed)
            rows = self._rows(indexed, "alice")
            assert {n: r[0] for n, r in rows.items()} == {n: ids[n] for n in kept}
            assert rows["2026-11-10.md"][1] == "2026-11-10 00:00:00"
            assert rows["2026-12-09.md"][1] == "2026-12-10 09:00:00"
        assert index_calls.call_count == 0

    def test_a_shared_turn_is_left_alone_by_the_repair(self, indexed):
        from istota.memory.search import index_conversation

        self._write(indexed, self.USER_DIR, _old_name(5))
        with db.get_db(indexed.db_path) as conn:
            index_conversation(conn, "alice", 7, "which canal", "the long one",
                               room_namespace="channel:room789", created_at="2026-12-01 10:00:00")
            before = tuple(conn.execute("SELECT * FROM memory_chunks").fetchone())
        indexed.sleep_cycle.memory_retention_days = 0
        indexed.channel_sleep_cycle.memory_retention_days = 0
        self._maintain(indexed)
        with db.get_db(indexed.db_path) as conn:
            assert tuple(conn.execute(
                "SELECT * FROM memory_chunks WHERE source_id = '7'").fetchone()) == before
