"""Tests for the memory search CLI skill."""

import json
import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


from istota.skills.memory_search import (
    build_parser,
    cmd_add_fact,
    cmd_delete_fact,
    cmd_facts,
    cmd_index_conversation,
    cmd_invalidate_fact,
    cmd_reindex,
    cmd_search,
    cmd_stats,
    cmd_timeline,
    main,
)
from tests.support.skill_cli import run_skill_main


def _init_db(db_path: Path) -> sqlite3.Connection:
    """Initialize a test database with the memory_chunks schema."""
    schema_path = Path(__file__).parent.parent / "schema.sql"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    conn.executescript(schema_path.read_text())
    return conn


def _add_args(*argv: str):
    return build_parser().parse_args(["add-fact", *argv])


class TestBuildParser:
    def test_search_command(self):
        parser = build_parser()
        args = parser.parse_args(["search", "hello world"])
        assert args.command == "search"
        assert args.query == "hello world"
        assert args.limit == 10

    def test_search_with_options(self):
        parser = build_parser()
        args = parser.parse_args(["search", "test", "--limit", "5", "--source-type", "conversation"])
        assert args.limit == 5
        assert args.source_type == "conversation"

    def test_search_with_since(self):
        parser = build_parser()
        args = parser.parse_args(["search", "test", "--since", "2026-03-25"])
        assert args.since == "2026-03-25"

    def test_search_without_since_defaults_none(self):
        parser = build_parser()
        args = parser.parse_args(["search", "test"])
        assert args.since is None

    def test_index_conversation_command(self):
        parser = build_parser()
        args = parser.parse_args(["index", "conversation", "42"])
        assert args.command == "index"
        assert args.index_command == "conversation"
        assert args.task_id == 42

    def test_index_file_command(self):
        parser = build_parser()
        args = parser.parse_args(["index", "file", "/path/to/file.md"])
        assert args.command == "index"
        assert args.index_command == "file"
        assert args.path == "/path/to/file.md"

    def test_reindex_command(self):
        parser = build_parser()
        args = parser.parse_args(["reindex", "--lookback-days", "30"])
        assert args.command == "reindex"
        assert args.lookback_days == 30

    def test_stats_command(self):
        parser = build_parser()
        args = parser.parse_args(["stats"])
        assert args.command == "stats"


class TestCmdSearch:
    def test_search_returns_results(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            from istota.memory.search import _insert_chunks
            _insert_chunks(conn, "alice", "conversation", "1", ["Python programming guide"], None,
                           created_at="2026-01-05 15:00:00")
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.query = "Python"
        args.limit = 10
        args.source_type = None
        args.topic = None
        args.entity = None

        with patch("istota.memory.search._search_vec", return_value=[]):
            result = cmd_search(args)

        assert result["status"] == "ok"
        assert result["count"] >= 1
        assert result["results"][0]["content"] == "Python programming guide"
        assert result["results"][0]["date"] == "2026-01-05"

    def test_search_passes_since_to_search(self, tmp_path, monkeypatch):
        """--since flag should be forwarded to memory_search.search()."""
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.query = "test"
        args.limit = 10
        args.source_type = None
        args.since = "2026-03-25"
        args.topic = None
        args.entity = None

        with patch("istota.memory.search.search") as mock_search:
            mock_search.return_value = []
            result = cmd_search(args)

        mock_search.assert_called_once()
        assert mock_search.call_args.kwargs.get("since") == "2026-03-25 00:00:00"
        assert result["status"] == "ok"

    def test_since_with_an_unpadded_hour_finds_later_chunks(self, tmp_path, monkeypatch):
        """`created_at` is stored zero-padded and compared as text (ISSUE-1193)."""
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            from istota.memory.search import _insert_chunks
            _insert_chunks(conn, "alice", "conversation", "1", ["Python programming guide"], None)
        conn.execute("UPDATE memory_chunks SET created_at = '2026-12-10 15:00:00'")
        conn.commit()
        conn.close()
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.query = "Python"
        args.limit = 10
        args.source_type = None
        args.since = "2026-12-10 9:00"
        args.topic = None
        args.entity = None

        with patch("istota.memory.search._search_vec", return_value=[]):
            result = cmd_search(args)

        assert result["status"] == "ok"
        assert result["count"] == 1

    def test_since_that_is_not_a_timestamp_is_an_error(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.query = "test"
        args.limit = 10
        args.source_type = None
        args.since = "last tuesday"
        args.topic = None
        args.entity = None

        with patch("istota.memory.search.search") as mock_search:
            result = cmd_search(args)

        mock_search.assert_not_called()
        assert result["status"] == "error"
        assert "since" in result["error"]

    def test_search_empty_results(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.query = "nonexistent"
        args.limit = 10
        args.source_type = None
        args.topic = None
        args.entity = None

        with patch("istota.memory.search._search_vec", return_value=[]):
            result = cmd_search(args)

        assert result["status"] == "ok"
        assert result["count"] == 0


class TestCmdIndexConversation:
    def test_index_existing_task(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        conn.execute(
            "INSERT INTO tasks (id, user_id, source_type, prompt, result, status, completed_at) "
            "VALUES (1, 'alice', 'talk', 'What is AI?', 'AI is cool.', 'completed', '2026-01-05 15:00:00')"
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.task_id = 1

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            result = cmd_index_conversation(args)

        assert result["status"] == "ok"
        assert result["chunks_inserted"] >= 1
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT created_at FROM memory_chunks").fetchall() == [("2026-01-05 15:00:00",)]

    def test_index_nonexistent_task(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.task_id = 999

        result = cmd_index_conversation(args)
        assert result["status"] == "error"


class TestCmdIndexFile:
    """`index file` is stamped `EGRESS`, so its bound is at the parse.

    Every refusal below drives `main` rather than `cmd_index_file`: the
    resolution moved out of the handler into `parse_and_resolve` (ISSUE-447),
    so calling the handler with a hostile path now exercises nothing at all —
    which is the shape of test this whole spec is written against.

    `EGRESS` and not `READ` because the bytes leave the task: `search` hands
    them back afterwards. So the one root is `{mount}/Users/{user}` — the
    deferred dir, the channel directory and `{mount}/Talk` are all refused,
    where before this stage the first two were admitted.
    """

    @staticmethod
    def _mount(tmp_path, monkeypatch, db_path):
        mount = tmp_path / "mount"
        for sub in ("Users/alice", "Users/bob", "Channels/tok1", "Talk"):
            (mount / sub).mkdir(parents=True)
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(mount))
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(tmp_path / "deferred"))
        (tmp_path / "deferred").mkdir(exist_ok=True)
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "tok1")
        return mount

    def test_index_file(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        mount = self._mount(tmp_path, monkeypatch, db_path)
        note = mount / "Users" / "alice" / "memory.md"
        note.write_text("Some memory content about projects")

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            run = run_skill_main(main, ["index", "file", str(note)])

        assert run.exit_code == 0, run.stdout
        assert run.envelope["status"] == "ok"
        assert run.envelope["chunks_inserted"] >= 1

    def test_index_missing_file(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        mount = self._mount(tmp_path, monkeypatch, db_path)

        run = run_skill_main(
            main, ["index", "file", str(mount / "Users" / "alice" / "nope.md")],
        )
        assert run.exit_code == 1
        assert run.envelope["status"] == "error"

    def test_refuses_path_outside_the_callers_roots(self, tmp_path, monkeypatch):
        """`index file` + `search` is a file read-back oracle if left unbounded.

        The CLI runs host-side under the skill proxy, so the path argument is
        evaluated with the daemon's filesystem access — indexing the config
        file and then retrieving it through `search` would walk past both the
        sandbox masks and the credential proxy. The other subcommands are
        scoped by their SQL; a filesystem argument needs its own bound.
        """
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        self._mount(tmp_path, monkeypatch, db_path)
        secret = tmp_path / "config.toml"
        secret.write_text('app_password = "hunter2"')

        run = run_skill_main(main, ["index", "file", str(secret)])

        assert run.exit_code == 1
        assert run.envelope["status"] == "error"
        assert run.envelope["reason"] == "host_path_refused"
        # The shared allowlist's message since ISSUE-447 put this verb on the
        # shared rule; it deliberately does not enumerate the roots.
        assert "outside allowed roots" in run.envelope["error"]

    def test_refuses_traversal_out_of_a_permitted_root(self, tmp_path, monkeypatch):
        """The bound is on the resolved path, or `../` walks straight out."""
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        mount = self._mount(tmp_path, monkeypatch, db_path)
        secret = tmp_path / "config.toml"
        secret.write_text('app_password = "hunter2"')

        run = run_skill_main(main, [
            "index", "file",
            str(mount / "Users" / "alice" / ".." / ".." / ".." / "config.toml"),
        ])

        assert run.exit_code == 1
        assert run.envelope["status"] == "error"

    def test_allows_the_users_own_mount_directory(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        mount = self._mount(tmp_path, monkeypatch, db_path)
        note = mount / "Users" / "alice" / "USER.md"
        note.write_text("Some memory content about projects")

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            run = run_skill_main(main, ["index", "file", str(note)])

        assert run.envelope["status"] == "ok", run.stdout

    def test_refuses_another_users_mount_directory(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        mount = self._mount(tmp_path, monkeypatch, db_path)
        theirs = mount / "Users" / "bob" / "USER.md"
        theirs.write_text("bob's private notes")

        run = run_skill_main(main, ["index", "file", str(theirs)])

        assert run.exit_code == 1
        assert run.envelope["status"] == "error"

    @pytest.mark.parametrize("where", ["channel", "talk"])
    def test_the_egress_stamp_drops_the_shared_roots(
        self, tmp_path, monkeypatch, where,
    ):
        """The two roots this verb used to have and no longer does.

        Stage 2 of ISSUE-447 moved `index file` onto the shared rule with its
        root set preserved exactly — deferred dir, channel directory, own
        workspace — because a consolidation that changes a boundary is the
        failure the spec exists to prevent. The `EGRESS` stamp is what
        narrows it, and this is the test that says so: indexing puts the
        content in a store `search` reads back after the task is over, so the
        *shared* roots go. The deferred dir stays — it is the user's own temp
        directory, shared with that user's other concurrent tasks and with
        nobody else, the case beside this one asserts it, and dropping it made
        the verb refuse everything on a deployment with no mount.
        """
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        mount = self._mount(tmp_path, monkeypatch, db_path)
        source = {
            "channel": mount / "Channels" / "tok1" / "note.md",
            "talk": mount / "Talk" / "note.md",
        }[where]
        source.write_text("someone else's content")

        run = run_skill_main(main, ["index", "file", str(source)])

        assert run.exit_code == 1
        assert run.envelope["reason"] == "host_path_refused"

    def test_the_tasks_own_deferred_directory_is_still_indexable(
        self, tmp_path, monkeypatch,
    ):
        """`EGRESS` drops what is *shared*, and this directory is not.

        It is one task's own scratch space, per user, writable by nothing
        else — and on a deployment with no mount it is the only root there
        is, so excluding it made this verb refuse every path on a shape where
        it used to work.
        """
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        self._mount(tmp_path, monkeypatch, db_path)
        source = tmp_path / "deferred" / "note.md"
        source.write_text("my own scratch note")

        run = run_skill_main(main, ["index", "file", str(source)])

        assert run.exit_code == 0, run.stdout
        assert run.envelope["status"] == "ok", run.stdout


class TestCmdReindex:
    def test_reindex(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        conn.execute(
            "INSERT INTO tasks (user_id, source_type, prompt, result, status, created_at) "
            "VALUES ('alice', 'talk', 'Hello', 'Hi there', 'completed', datetime('now'))"
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", "")

        args = MagicMock()
        args.lookback_days = 90

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            result = cmd_reindex(args)

        assert result["status"] == "ok"
        assert result["conversations"] >= 1


class TestCmdStats:
    def test_stats(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            from istota.memory.search import _insert_chunks
            _insert_chunks(conn, "alice", "conversation", "1", ["test chunk"], None)
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            result = cmd_stats(args)

        assert result["status"] == "ok"
        assert result["total_chunks"] == 1


class TestConversationTokenEnvVar:
    def test_search_includes_channel_when_token_set(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            from istota.memory.search import _insert_chunks
            _insert_chunks(conn, "alice", "conversation", "1", ["user data"], None)
            _insert_chunks(conn, "channel:room123", "channel_memory", "f1", ["channel decision about GraphQL"], None)
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "room123")

        args = MagicMock()
        args.query = "GraphQL"
        args.limit = 10
        args.source_type = None
        args.topic = None
        args.entity = None

        with patch("istota.memory.search._search_vec", return_value=[]):
            result = cmd_search(args)

        assert result["status"] == "ok"
        contents = [r["content"] for r in result["results"]]
        assert any("GraphQL" in c for c in contents)

    def test_search_no_channel_without_token(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            from istota.memory.search import _insert_chunks
            _insert_chunks(conn, "channel:room123", "channel_memory", "f1", ["channel only content"], None)
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # No ISTOTA_CONVERSATION_TOKEN set

        args = MagicMock()
        args.query = "channel"
        args.limit = 10
        args.source_type = None
        args.topic = None
        args.entity = None

        with patch("istota.memory.search._search_vec", return_value=[]):
            result = cmd_search(args)

        assert result["count"] == 0

    def test_stats_includes_channel_when_token_set(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            from istota.memory.search import _insert_chunks
            _insert_chunks(conn, "alice", "conversation", "1", ["user chunk"], None)
            _insert_chunks(conn, "channel:room456", "channel_memory", "f1", ["channel chunk"], None)
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "room456")

        args = MagicMock()

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            result = cmd_stats(args)

        assert result["status"] == "ok"
        assert result["total_chunks"] == 2


class TestMain:
    def test_main_search(self, tmp_path, monkeypatch, capsys):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        with patch("istota.memory.search._search_vec", return_value=[]):
            main(["search", "hello"])

        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "ok"

    def test_main_stats(self, tmp_path, monkeypatch, capsys):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            main(["stats"])

        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "ok"


class TestBuildParserKG:
    def test_facts_command(self):
        parser = build_parser()
        args = parser.parse_args(["facts"])
        assert args.command == "facts"
        assert args.subject is None
        assert args.predicate is None
        assert args.as_of is None

    def test_facts_with_filters(self):
        parser = build_parser()
        args = parser.parse_args(["facts", "--subject", "bob", "--predicate", "knows"])
        assert args.subject == "bob"
        assert args.predicate == "knows"

    def test_facts_with_as_of(self):
        parser = build_parser()
        args = parser.parse_args(["facts", "--as-of", "2025-06-15"])
        assert args.as_of == "2025-06-15"

    def test_timeline_command(self):
        parser = build_parser()
        args = parser.parse_args(["timeline", "bob"])
        assert args.command == "timeline"
        assert args.subject == "bob"

    def test_add_fact_command(self):
        parser = build_parser()
        args = parser.parse_args(["add-fact", "bob", "works_at", "acme", "--from", "2025-06-01"])
        assert args.command == "add-fact"
        assert args.subject == "bob"
        assert args.predicate == "works_at"
        assert args.object == "acme"
        assert args.valid_from == "2025-06-01"

    def test_invalidate_command(self):
        parser = build_parser()
        args = parser.parse_args(["invalidate", "42", "--ended", "2026-04-08"])
        assert args.command == "invalidate"
        assert args.fact_id == 42
        assert args.ended == "2026-04-08"

    def test_delete_fact_command(self):
        parser = build_parser()
        args = parser.parse_args(["delete-fact", "42"])
        assert args.command == "delete-fact"
        assert args.fact_id == 42


class TestCmdFacts:
    def test_empty_facts(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.subject = None
        args.predicate = None
        args.as_of = None

        result = cmd_facts(args)
        assert result["status"] == "ok"
        assert result["count"] == 0

    def test_facts_with_data(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        add_fact(conn, "alice", "bob", "knows", "python")
        add_fact(conn, "alice", "bob", "works_at", "acme")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.subject = None
        args.predicate = None
        args.as_of = None

        result = cmd_facts(args)
        assert result["count"] == 2

    def test_facts_filter_by_subject(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        add_fact(conn, "alice", "bob", "knows", "python")
        add_fact(conn, "alice", "istota", "uses_tech", "svelte")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.subject = "bob"
        args.predicate = None
        args.as_of = None

        result = cmd_facts(args)
        assert result["count"] == 1
        assert result["facts"][0]["subject"] == "bob"

    def test_facts_as_of(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        add_fact(conn, "alice", "bob", "works_at", "acme", valid_from="2025-01-01")
        add_fact(conn, "alice", "bob", "works_at", "globex", valid_from="2026-04-01")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.subject = None
        args.predicate = None
        args.as_of = "2025-06-15"

        result = cmd_facts(args)
        assert result["count"] == 1
        assert result["facts"][0]["object"] == "acme"


class TestCmdTimeline:
    def test_timeline(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        add_fact(conn, "alice", "bob", "works_at", "acme", valid_from="2025-01-01")
        add_fact(conn, "alice", "bob", "works_at", "globex", valid_from="2026-04-01")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.subject = "bob"

        result = cmd_timeline(args)
        assert result["status"] == "ok"
        assert result["count"] == 2
        assert result["subject"] == "bob"

    def test_timeline_empty(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()
        args.subject = "nobody"

        result = cmd_timeline(args)
        assert result["count"] == 0


class TestCmdAddFact:
    def test_add_fact(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # Direct path: the deferred dir must be absent, or this test
        # silently exercises the sandbox queue instead.
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        args = _add_args("bob", "knows", "python")

        result = cmd_add_fact(args)
        assert result["status"] == "ok"
        assert "fact_id" in result

    def test_add_duplicate(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        fact_id = add_fact(conn, "alice", "bob", "knows", "python")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # Direct path: the deferred dir must be absent, or this test
        # silently exercises the sandbox queue instead.
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        args = _add_args("bob", "knows", "python")

        result = cmd_add_fact(args)
        assert result == {"status": "ok", "already_stored": fact_id}


class TestCmdInvalidateFact:
    def test_invalidate(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        fact_id = add_fact(conn, "alice", "bob", "knows", "python")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # Direct path: the deferred dir must be absent, or this test
        # silently exercises the sandbox queue instead.
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        args = MagicMock()
        args.fact_id = fact_id
        args.ended = "2026-04-08"

        result = cmd_invalidate_fact(args)
        assert result["status"] == "ok"

    def test_invalidate_nonexistent(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # Direct path: the deferred dir must be absent, or this test
        # silently exercises the sandbox queue instead.
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        args = MagicMock()
        args.fact_id = 9999
        args.ended = None

        result = cmd_invalidate_fact(args)
        assert result["status"] == "error"


class TestCmdDeleteFact:
    def test_delete(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        fact_id = add_fact(conn, "alice", "bob", "knows", "python")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # Direct path: the deferred dir must be absent, or this test
        # silently exercises the sandbox queue instead.
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        args = MagicMock()
        args.fact_id = fact_id

        result = cmd_delete_fact(args)
        assert result["status"] == "ok"

    def test_delete_nonexistent(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # Direct path: the deferred dir must be absent, or this test
        # silently exercises the sandbox queue instead.
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        args = MagicMock()
        args.fact_id = 9999

        result = cmd_delete_fact(args)
        assert result["status"] == "error"


class TestKgSkillDeferred:
    """Sandbox mode: the KG write verbs queue an op instead of hitting the DB.

    This is the only way a sandboxed agent can write a knowledge-graph
    fact at all — the framework DB is not bound into the sandbox, and
    its directory is masked with an empty tmpfs. The CLI runs host-side
    through the skill proxy, which does carry ISTOTA_DB_PATH, and
    `invalidate` and `delete-fact` read it to refuse a fact they could not
    change before queueing (ISSUE-1080). Tests that delete ISTOTA_DB_PATH
    would exit(1) in `_get_conn` on a fall-through to the direct path; the
    rest are held to the queue by the exact `deferred` answer.

    The op envelopes are asserted whole because `_process_deferred_kg_ops`
    in scheduler_deferred.py reads these exact keys; a rename on either
    side is a silently dropped write.
    """

    @pytest.fixture
    def sandbox_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ISTOTA_DB_PATH", raising=False)
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(tmp_path))
        monkeypatch.setenv("ISTOTA_TASK_ID", "42")
        return tmp_path

    @pytest.fixture
    def alice_fact(self, sandbox_env, monkeypatch):
        """One current fact of alice's, in a DB the proxied CLI can read."""
        from istota.memory.knowledge_graph import add_fact, ensure_table

        db_path = sandbox_env / "istota.db"
        conn = _init_db(db_path)
        ensure_table(conn)
        fact_id = add_fact(conn, "alice", "bob", "lives_in", "lisbon")
        conn.commit()
        conn.close()
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        return fact_id

    def test_add_fact_deferred(self, sandbox_env):
        args = _add_args("bob", "knows", "python")

        result = cmd_add_fact(args)
        assert result == {"status": "ok", "deferred": True}

        ops = json.loads((sandbox_env / "task_42_kg_ops.json").read_text())
        assert ops == [{
            "op": "add_fact",
            "subject": "bob",
            "predicate": "knows",
            "object": "python",
            "valid_from": None,
            "valid_until": None,
            "replaces": [],
            "keep_both": False,
            "source_type": "user_stated",
        }]

    def test_invalidate_deferred(self, sandbox_env, alice_fact):
        args = MagicMock()
        args.fact_id = alice_fact
        args.ended = None

        result = cmd_invalidate_fact(args)
        assert result == {"status": "ok", "deferred": True}

        ops = json.loads((sandbox_env / "task_42_kg_ops.json").read_text())
        assert ops == [{"op": "invalidate", "fact_id": alice_fact, "ended": None}]

    def test_delete_fact_deferred(self, sandbox_env, alice_fact):
        args = MagicMock()
        args.fact_id = alice_fact

        result = cmd_delete_fact(args)
        assert result == {"status": "ok", "deferred": True}

        ops = json.loads((sandbox_env / "task_42_kg_ops.json").read_text())
        assert ops == [{"op": "delete", "fact_id": alice_fact}]

    def test_with_no_db_path_the_ops_queue_unchecked(self, sandbox_env):
        """The `skill_proxy_enabled = false` shape: the CLI has the model's
        env, which carries no ISTOTA_DB_PATH, so it cannot check and queues
        as it always did. The replay still refuses what matches nothing."""
        inv = MagicMock(fact_id=7, ended=None)
        assert cmd_invalidate_fact(inv) == {"status": "ok", "deferred": True}
        assert cmd_delete_fact(MagicMock(fact_id=7)) == {"status": "ok", "deferred": True}

        ops = json.loads((sandbox_env / "task_42_kg_ops.json").read_text())
        assert ops == [
            {"op": "invalidate", "fact_id": 7, "ended": None},
            {"op": "delete", "fact_id": 7},
        ]

    def test_ops_accumulate_in_one_file(self, sandbox_env, alice_fact):
        add_args = _add_args("bob", "knows", "python")
        cmd_add_fact(add_args)

        del_args = MagicMock()
        del_args.fact_id = alice_fact
        cmd_delete_fact(del_args)

        ops = json.loads((sandbox_env / "task_42_kg_ops.json").read_text())
        assert [op["op"] for op in ops] == ["add_fact", "delete"]

    def test_no_task_id_falls_through_to_direct_write(self, tmp_path, monkeypatch):
        """A deferred dir without a task id can't name an op file, so the
        write must go direct rather than being dropped."""
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(tmp_path))
        monkeypatch.delenv("ISTOTA_TASK_ID", raising=False)

        args = _add_args("bob", "knows", "python")

        result = cmd_add_fact(args)
        assert "fact_id" in result
        assert not list(tmp_path.glob("*_kg_ops.json"))

    def test_deferred_ops_replay_through_the_scheduler(self, tmp_path, monkeypatch):
        """The file the CLI writes is the file the scheduler reads.

        The envelope assertions above are hand-copied literals, so a
        rename applied to both the producer and those literals still
        leaves the consumer dropping writes — silently, since the
        unknown-op branch of `_process_deferred_kg_ops` only warns. This
        runs the real seam for all three verbs: the CLI writes, the
        scheduler replays, and the effects have to land in the DB.

        The env claims a different user than the task owns for `add-fact`,
        because `_process_deferred_kg_ops` takes identity from the task and
        never from the file. Making both "alice" would leave that
        undefended. `delete-fact` reads the fact before queueing it
        (ISSUE-1080), so that call is made as the fact's owner.
        """
        from istota import db
        from istota.config import Config
        from istota.memory.knowledge_graph import (
            add_fact as kg_add_fact, ensure_table, get_current_facts,
        )
        from istota.scheduler_deferred import _process_deferred_kg_ops

        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        with db.get_db(db_path) as conn:
            task_id = db.create_task(conn, prompt="test", user_id="alice")
            task = db.get_task(conn, task_id)
            ensure_table(conn)
            doomed_id = kg_add_fact(conn, "alice", "bob", "uses_tech", "svelte")
            conn.commit()

        user_temp = tmp_path / "temp" / "alice"
        user_temp.mkdir(parents=True)

        # The CLI half, exactly as a sandboxed agent reaches it: host-side,
        # through the skill proxy, with the DB path in its env.
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "mallory")
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(user_temp))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))

        add_args = _add_args("bob", "knows", "python")
        assert cmd_add_fact(add_args) == {"status": "ok", "deferred": True}

        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        del_args = MagicMock()
        del_args.fact_id = doomed_id
        assert cmd_delete_fact(del_args) == {"status": "ok", "deferred": True}

        assert _process_deferred_kg_ops(Config(db_path=db_path), task, user_temp) == 2

        with db.get_db(db_path) as conn:
            facts = get_current_facts(conn, "alice", subject="bob")
            # Identity comes from the task, never from the CLI's env.
            assert get_current_facts(conn, "mallory", subject="bob") == []
        assert [(f.predicate, f.object) for f in facts] == [("knows", "python")]
        assert facts[0].source_task_id == task_id

        # Replayed ops are consumed, so a retry can't double-apply them.
        assert not (user_temp / f"task_{task_id}_kg_ops.json").exists()

    def test_deferred_invalidate_replays_through_the_scheduler(self, tmp_path, monkeypatch):
        """`invalidate` carries `ended` across the seam, not just `fact_id`."""
        from istota import db
        from istota.config import Config
        from istota.memory.knowledge_graph import (
            add_fact as kg_add_fact, ensure_table, get_fact,
        )
        from istota.scheduler_deferred import _process_deferred_kg_ops

        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        with db.get_db(db_path) as conn:
            task_id = db.create_task(conn, prompt="test", user_id="alice")
            task = db.get_task(conn, task_id)
            ensure_table(conn)
            fact_id = kg_add_fact(conn, "alice", "bob", "lives_in", "lisbon")
            conn.commit()

        user_temp = tmp_path / "temp" / "alice"
        user_temp.mkdir(parents=True)

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(user_temp))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))

        args = MagicMock()
        args.fact_id = fact_id
        args.ended = "2026-04-08"
        assert cmd_invalidate_fact(args) == {"status": "ok", "deferred": True}

        assert _process_deferred_kg_ops(Config(db_path=db_path), task, user_temp) == 1

        with db.get_db(db_path) as conn:
            fact = get_fact(conn, fact_id)
        assert fact.valid_until == "2026-04-08"


class TestKgMutationsAreScopedToTheCaller:
    """ISSUE-875: a task can end or delete only its own user's facts.

    Fact ids are sequential, so an unscoped `WHERE id = ?` let any task
    reach another user's facts by counting. Both paths are covered: the
    direct CLI (identity from `ISTOTA_USER_ID`) and the deferred replay
    (identity from the task row, never the model-written file).
    """

    def _seed(self, db_path):
        from istota import db
        from istota.memory.knowledge_graph import add_fact, ensure_table

        _init_db(db_path).close()
        with db.get_db(db_path) as conn:
            ensure_table(conn)
            alice_a = add_fact(conn, "alice", "alice", "lives_in", "lisbon")
            alice_b = add_fact(conn, "alice", "alice", "knows", "python")
            bob_a = add_fact(conn, "bob", "bob", "lives_in", "porto")
            bob_b = add_fact(conn, "bob", "bob", "knows", "rust")
        return alice_a, alice_b, bob_a, bob_b

    def _assert_alice_intact(self, db_path, alice_a, alice_b):
        from istota import db
        from istota.memory.knowledge_graph import get_fact, get_fact_history

        with db.get_db(db_path) as conn:
            assert get_fact(conn, alice_a).valid_until is None
            assert get_fact(conn, alice_b) is not None
            assert {r.op for r in get_fact_history(conn, "alice")} == {"insert"}

    def test_direct_path_refuses_another_users_fact(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        alice_a, alice_b, bob_a, bob_b = self._seed(db_path)

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "bob")
        monkeypatch.setenv("ISTOTA_TASK_ID", "55")
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        inv = MagicMock()
        inv.fact_id = alice_a
        inv.ended = "2026-04-08"
        assert cmd_invalidate_fact(inv)["status"] == "error"
        dele = MagicMock()
        dele.fact_id = alice_b
        assert cmd_delete_fact(dele)["status"] == "error"
        self._assert_alice_intact(db_path, alice_a, alice_b)

        inv.fact_id = bob_a
        assert cmd_invalidate_fact(inv) == {"status": "ok", "fact_id": bob_a}
        dele.fact_id = bob_b
        assert cmd_delete_fact(dele) == {"status": "ok", "fact_id": bob_b}

        from istota import db
        from istota.memory.knowledge_graph import get_fact, get_fact_history
        with db.get_db(db_path) as conn:
            assert get_fact(conn, bob_a).valid_until == "2026-04-08"
            assert get_fact(conn, bob_b) is None
            rows = {r.op: r for r in get_fact_history(conn, "bob")}
        assert rows["invalidate"].source_task_id == 55
        assert rows["delete"].source_task_id == 55

    def test_deferred_replay_refuses_another_users_fact(self, tmp_path):
        from istota import db
        from istota.config import Config
        from istota.memory.knowledge_graph import get_fact, get_fact_history
        from istota.scheduler_deferred import _process_deferred_kg_ops

        db_path = tmp_path / "test.db"
        alice_a, alice_b, bob_a, bob_b = self._seed(db_path)
        with db.get_db(db_path) as conn:
            task_id = db.create_task(conn, prompt="test", user_id="bob")
            task = db.get_task(conn, task_id)

        user_temp = tmp_path / "temp" / "bob"
        user_temp.mkdir(parents=True)
        (user_temp / f"task_{task_id}_kg_ops.json").write_text(json.dumps([
            {"op": "invalidate", "fact_id": alice_a, "ended": "2026-04-08"},
            {"op": "delete", "fact_id": alice_b},
            {"op": "invalidate", "fact_id": bob_a, "ended": "2026-04-08"},
            {"op": "delete", "fact_id": bob_b},
        ]))

        assert _process_deferred_kg_ops(Config(db_path=db_path), task, user_temp) == 2
        self._assert_alice_intact(db_path, alice_a, alice_b)

        with db.get_db(db_path) as conn:
            assert get_fact(conn, bob_a).valid_until == "2026-04-08"
            assert get_fact(conn, bob_b) is None
            rows = {r.op: r for r in get_fact_history(conn, "bob")}
        assert rows["invalidate"].source_task_id == task_id
        assert rows["delete"].source_task_id == task_id


class TestFactHistorySince:
    """`ts` is stored zero-padded and compared as text (ISSUE-1193)."""

    def _args(self, since):
        import argparse
        return argparse.Namespace(entity=None, since=since, limit=50)

    def _seed(self, tmp_path, monkeypatch):
        from istota.memory.knowledge_graph import ensure_table

        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        ensure_table(conn)
        conn.execute(
            "INSERT INTO knowledge_facts_audit (user_id, op, ts) "
            "VALUES ('alice', 'insert', '2026-12-10 15:00:00')"
        )
        conn.commit()
        conn.close()
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

    def test_an_unpadded_hour_keeps_the_later_rows(self, tmp_path, monkeypatch):
        from istota.skills.memory_search import cmd_fact_history

        self._seed(tmp_path, monkeypatch)
        result = cmd_fact_history(self._args("2026-12-10 9:00"))
        assert result["status"] == "ok"
        assert result["count"] == 1

    def test_a_since_that_is_not_a_timestamp_is_an_error(self, tmp_path, monkeypatch):
        from istota.skills.memory_search import cmd_fact_history

        self._seed(tmp_path, monkeypatch)
        result = cmd_fact_history(self._args("2026-13-45"))
        assert result["status"] == "error"


class TestStatsIncludesKG:
    def test_stats_includes_knowledge_facts(self, tmp_path, monkeypatch):
        db_path = tmp_path / "test.db"
        conn = _init_db(db_path)
        from istota.memory.knowledge_graph import ensure_table, add_fact
        ensure_table(conn)
        add_fact(conn, "alice", "bob", "knows", "python")
        add_fact(conn, "alice", "bob", "works_at", "acme")
        conn.commit()
        conn.close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        args = MagicMock()

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            result = cmd_stats(args)

        assert result["status"] == "ok"
        assert "knowledge_facts" in result
        assert result["knowledge_facts"]["current"] == 2


class TestMainKG:
    def test_main_facts(self, tmp_path, monkeypatch, capsys):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        main(["facts"])

        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "ok"

    def test_main_add_fact(self, tmp_path, monkeypatch, capsys):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        # Direct path: the deferred dir must be absent, or this test
        # silently exercises the sandbox queue instead.
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)

        main(["add-fact", "bob", "knows", "python"])

        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "ok"
        assert "fact_id" in output

    def test_main_timeline(self, tmp_path, monkeypatch, capsys):
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()

        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        main(["timeline", "bob"])

        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "ok"


class _FrozenDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 6, 1)


class TestInvalidateAFactWithAFutureEndThroughTheCli:
    """ISSUE-1080: the fact `facts` lists is one `invalidate` can end.

    A fact with an end still ahead is listed as current, and both paths used
    to fail on it: the direct path with "not found or already invalidated",
    the sandboxed path by answering ok/deferred and then matching nothing at
    replay, which logged an INFO line the model never saw. The sandboxed CLI
    now asks the DB the same question before it queues anything, so a
    refusal reaches the model while it can still tell the user.
    """

    @pytest.fixture
    def seeded(self, tmp_path, monkeypatch):
        import istota.memory.knowledge_graph as kg
        from istota import db
        from istota.memory.knowledge_graph import add_fact, ensure_table

        monkeypatch.setattr(kg, "date", _FrozenDate)
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        with db.get_db(db_path) as conn:
            task_id = db.create_task(conn, prompt="test", user_id="alice")
            ensure_table(conn)
            interest = add_fact(conn, "alice", "alice", "interested_in", "sailing",
                                valid_from="2026-05-20")
            ended = add_fact(conn, "alice", "alice", "has_status", "on leave",
                             valid_from="2026-01-01", valid_until="2026-05-15")
            conn.commit()
        user_temp = tmp_path / "temp" / "alice"
        user_temp.mkdir(parents=True)
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        return {"db_path": db_path, "task_id": task_id, "user_temp": user_temp,
                "interest": interest, "ended": ended}

    def _sandboxed(self, monkeypatch, seeded):
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(seeded["user_temp"]))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(seeded["task_id"]))
        return seeded["user_temp"] / f"task_{seeded['task_id']}_kg_ops.json"

    def _args(self, fact_id, ended=None):
        args = MagicMock()
        args.fact_id = fact_id
        args.ended = ended
        return args

    def test_direct_path_ends_a_fact_with_a_future_end(self, seeded, monkeypatch):
        from istota import db
        from istota.memory.knowledge_graph import get_fact

        monkeypatch.delenv("ISTOTA_DEFERRED_DIR", raising=False)
        assert cmd_invalidate_fact(self._args(seeded["interest"])) == {
            "status": "ok", "fact_id": seeded["interest"]}
        with db.get_db(seeded["db_path"]) as conn:
            assert get_fact(conn, seeded["interest"]).valid_until == "2026-06-01"

    def test_sandboxed_path_queues_it_and_the_replay_ends_it(self, seeded, monkeypatch):
        from istota import db
        from istota.config import Config
        from istota.memory.knowledge_graph import get_current_facts, get_fact
        from istota.scheduler_deferred import _process_deferred_kg_ops

        ops_file = self._sandboxed(monkeypatch, seeded)
        listed = cmd_facts(MagicMock(as_of=None, subject=None, predicate=None))
        assert [f["id"] for f in listed["facts"]] == [seeded["interest"]]

        assert cmd_invalidate_fact(self._args(seeded["interest"])) == {
            "status": "ok", "deferred": True}
        assert ops_file.exists()

        with db.get_db(seeded["db_path"]) as conn:
            task = db.get_task(conn, seeded["task_id"])
        assert _process_deferred_kg_ops(
            Config(db_path=seeded["db_path"]), task, seeded["user_temp"]) == 1
        with db.get_db(seeded["db_path"]) as conn:
            assert get_fact(conn, seeded["interest"]).valid_until == "2026-06-01"
            assert get_current_facts(conn, "alice") == []

    def test_sandboxed_path_refuses_an_ended_fact_before_queueing(self, seeded, monkeypatch):
        ops_file = self._sandboxed(monkeypatch, seeded)
        result = cmd_invalidate_fact(self._args(seeded["ended"]))
        assert result["status"] == "error"
        assert "no longer current" in result["error"]
        assert not ops_file.exists()

    def test_sandboxed_path_refuses_a_bad_end_date_before_queueing(self, seeded, monkeypatch):
        ops_file = self._sandboxed(monkeypatch, seeded)
        result = cmd_invalidate_fact(self._args(seeded["interest"], ended="yesterday"))
        assert result["status"] == "error"
        assert "YYYY-MM-DD" in result["error"]
        assert not ops_file.exists()

    def test_sandboxed_path_refuses_a_missing_or_foreign_fact(self, seeded, monkeypatch):
        ops_file = self._sandboxed(monkeypatch, seeded)
        assert cmd_invalidate_fact(self._args(9999))["status"] == "error"
        assert cmd_delete_fact(MagicMock(fact_id=9999))["status"] == "error"
        monkeypatch.setenv("ISTOTA_USER_ID", "bob")
        assert cmd_invalidate_fact(self._args(seeded["interest"]))["status"] == "error"
        assert cmd_delete_fact(MagicMock(fact_id=seeded["interest"]))["status"] == "error"
        assert not ops_file.exists()

    def test_a_replay_that_matches_nothing_warns(self, seeded, caplog):
        """The fact can still change between the CLI's check and the replay
        (the same fact ended twice in one task), and that is worth a WARNING."""
        import logging

        from istota import db
        from istota.config import Config
        from istota.scheduler_deferred import _process_deferred_kg_ops

        ops_file = seeded["user_temp"] / f"task_{seeded['task_id']}_kg_ops.json"
        ops_file.write_text(json.dumps([
            {"op": "invalidate", "fact_id": seeded["interest"], "ended": None},
            {"op": "invalidate", "fact_id": seeded["interest"], "ended": None},
        ]))
        with db.get_db(seeded["db_path"]) as conn:
            task = db.get_task(conn, seeded["task_id"])
        with caplog.at_level(logging.INFO, logger="istota.scheduler"):
            assert _process_deferred_kg_ops(
                Config(db_path=seeded["db_path"]), task, seeded["user_temp"]) == 1
        unmatched = [r for r in caplog.records if "matched no current fact" in r.getMessage()]
        assert [r.levelno for r in unmatched] == [logging.WARNING]


class TestAddFactAnswersForWhatItStores:
    """ISSUE-1634: `add-fact` says what the write will do before it queues it.

    Every test goes through `main`, and those that store something through the
    scheduler's replay to the row.
    """

    TODAY = "2026-06-01"

    @pytest.fixture
    def kg(self, tmp_path, monkeypatch):
        import istota.memory.knowledge_graph as kg
        from istota import db
        from istota.config import Config
        from istota.scheduler_deferred import _process_deferred_kg_ops

        monkeypatch.setattr(kg, "date", _FrozenDate)
        db_path = tmp_path / "test.db"
        _init_db(db_path).close()
        with db.get_db(db_path) as conn:
            task_id = db.create_task(conn, prompt="test", user_id="alice")
            task = db.get_task(conn, task_id)
            kg.ensure_table(conn)
        user_temp = tmp_path / "temp" / "alice"
        user_temp.mkdir(parents=True)
        monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(user_temp))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))

        class Seam:
            ops_file = user_temp / f"task_{task_id}_kg_ops.json"

            def store(self, *triple, user="alice", **dates):
                with db.get_db(db_path) as conn:
                    fact_id = kg.add_fact(conn, user, *triple, **dates)
                    conn.execute(
                        "UPDATE knowledge_facts SET last_confirmed_at = '2026-05-02 09:00:00' "
                        "WHERE id = ?", (fact_id,))
                return fact_id

            def end(self, fact_id):
                with db.get_db(db_path) as conn:
                    assert kg.invalidate_fact(conn, "alice", fact_id)

            def fact(self, fact_id):
                with db.get_db(db_path) as conn:
                    return kg.get_fact(conn, fact_id)

            def refusal(self, *args):
                with db.get_db(db_path) as conn:
                    return kg.invalidation_refusal(conn, "alice", *args)

            def current(self):
                with db.get_db(db_path) as conn:
                    return {f.object: f for f in kg.get_current_facts(conn, "alice")}

            def add(self, *argv):
                return run_skill_main(main, ["add-fact", *argv])

            def replay(self):
                return _process_deferred_kg_ops(Config(db_path=db_path), task, user_temp)

            def queue(self, **fields):
                self.ops_file.write_text(json.dumps([{
                    "op": "add_fact", "subject": "alice", "source_type": "user_stated",
                    "valid_from": None, **fields,
                }]))

        return Seam()

    MORNING = ("alice", "prefers", "short replies in the morning")
    REWORDED = ("alice", "prefers", "long replies in the morning")

    def test_a_near_match_is_shown_and_nothing_is_queued(self, kg):
        stored = kg.store(*self.MORNING)
        run = kg.add(*self.REWORDED)
        assert run.exit_code == 1
        assert run.envelope == {
            "status": "error",
            "reason": "similar_fact",
            "error": "A similar fact is stored. Nothing was written.",
            "matches": [{
                "id": stored, "subject": "alice", "predicate": "prefers",
                "object": "short replies in the morning",
                "valid_from": None, "valid_until": None, "confirmed": "2026-05-02",
            }],
            "hint": f"To correct it: --replaces {stored}. If both are true: --keep-both.",
        }
        assert not kg.ops_file.exists()

    def test_replaces_ends_the_stored_fact(self, kg):
        stored = kg.store(*self.MORNING)
        run = kg.add(*self.REWORDED, "--replaces", str(stored))
        assert run.envelope == {"status": "ok", "deferred": True}
        assert kg.replay() == 1
        assert list(kg.current()) == ["long replies in the morning"]
        old = kg.fact(stored)
        assert old.valid_until == self.TODAY
        assert old.superseded_by == kg.current()["long replies in the morning"].id

    def test_replaces_repeats_for_several_facts_of_any_predicate(self, kg):
        ids = [kg.store("alice", "works_on", "passport renewal"),
               kg.store("alice", "has_status", "waiting for the passport office")]
        assert kg.add("alice", "completed", "passport renewal", "--from", "2026-05-30",
                      "--replaces", str(ids[0]), "--replaces", str(ids[1])).exit_code == 0
        assert kg.replay() == 1
        assert list(kg.current()) == ["passport renewal"]
        assert [kg.fact(i).valid_until for i in ids] == ["2026-05-30"] * 2

    def test_a_value_from_before_the_stored_one_is_asked_about(self, kg):
        stored = kg.store("alice", "works_at", "acme", valid_from="2026-03-01")
        new = ("alice", "works_at", "globex", "--from", "2024-01-01")
        run = kg.add(*new)
        assert run.envelope["reason"] == "similar_fact"
        assert [m["id"] for m in run.envelope["matches"]] == [stored]
        assert not kg.ops_file.exists()
        assert kg.add(*new, "--replaces", str(stored)).exit_code == 0
        assert kg.replay() == 1
        assert list(kg.current()) == ["globex"]

    def test_a_value_from_before_the_stored_one_can_be_history(self, kg):
        kg.store("alice", "works_at", "acme", valid_from="2026-03-01")
        assert kg.add("alice", "works_at", "globex", "--from", "2024-01-01",
                      "--keep-both").exit_code == 0
        assert kg.replay() == 1
        assert list(kg.current()) == ["acme"]

    def test_a_planned_value_does_not_stop_the_one_that_holds_until_then(self, kg):
        kg.store("alice", "lives_in", "porto", valid_from="2027-03-01")
        assert kg.add("alice", "lives_in", "lisbon").envelope == {"status": "ok", "deferred": True}

    def test_saying_a_fact_the_night_found_makes_it_the_users_word(self, kg):
        stored = kg.store("alice", "decided", "sell the boat")
        assert kg.add("alice", "decided", "sell the boat").envelope["already_stored"] == stored
        assert kg.replay() == 1
        assert kg.fact(stored).source_type == "user_stated"

    def test_keep_both_stores_both(self, kg):
        kg.store(*self.MORNING)
        assert kg.add(*self.REWORDED, "--keep-both").envelope == {
            "status": "ok", "deferred": True}
        assert kg.replay() == 1
        assert len(kg.current()) == 2

    def test_until_reaches_the_row(self, kg):
        assert kg.add("alice", "visiting", "porto", "--from", "2026-05-30",
                      "--until", "2026-06-09").exit_code == 0
        assert kg.replay() == 1
        fact = kg.current()["porto"]
        assert (fact.valid_from, fact.valid_until) == ("2026-05-30", "2026-06-09")

    @pytest.mark.parametrize("dates", [[], ["--from", "2026-05-20"]])
    def test_the_same_fact_is_confirmed(self, kg, dates):
        stored = kg.store("alice", "knows", "python", valid_from="2026-05-20")
        assert kg.add("alice", "knows", "python", *dates).envelope == {
            "status": "ok", "already_stored": stored}
        assert kg.replay() == 1
        assert kg.fact(stored).last_confirmed_at > "2026-05-02 09:00:00"

    @pytest.mark.parametrize("flag", [[], ["--keep-both"]])
    def test_the_same_fact_with_other_dates_is_not_called_stored(self, kg, flag):
        """`write_fact` only confirms it, so the new dates would be lost."""
        stored = kg.store("alice", "visiting", "porto", valid_from="2026-05-20")
        run = kg.add("alice", "visiting", "porto", "--from", "2026-05-28", *flag)
        assert run.exit_code == 1
        assert run.envelope["reason"] == "similar_fact"
        assert [m["id"] for m in run.envelope["matches"]] == [stored]
        assert f"--replaces {stored}" in run.envelope["hint"]
        assert "both are true" not in run.envelope["hint"]
        assert ("--keep-both" in run.envelope["error"]) is bool(flag)
        assert not kg.ops_file.exists()

    def test_replaces_changes_the_dates_of_the_same_fact(self, kg):
        stored = kg.store("alice", "visiting", "porto", valid_from="2026-05-20",
                          valid_until="2026-06-05")
        assert kg.add("alice", "visiting", "porto", "--from", "2026-05-20", "--until",
                      "2026-06-12", "--replaces", str(stored)).exit_code == 0
        assert kg.replay() == 1
        fact = kg.current()["porto"]
        assert fact.id != stored
        assert (fact.valid_from, fact.valid_until) == ("2026-05-20", "2026-06-12")

    def test_replacing_another_fact_does_not_hide_dates_that_would_be_lost(self, kg):
        porto = kg.store("alice", "visiting", "porto", valid_from="2026-05-20")
        braga = kg.store("alice", "visiting", "braga")
        run = kg.add("alice", "visiting", "porto", "--from", "2026-05-28",
                     "--replaces", str(braga))
        assert run.envelope["reason"] == "similar_fact"
        assert [m["id"] for m in run.envelope["matches"]] == [porto]
        assert not kg.ops_file.exists()

    def test_an_end_for_a_stored_fact_points_to_invalidate(self, kg):
        stored = kg.store("alice", "knows", "python")
        run = kg.add("alice", "knows", "python", "--until", "2026-05-30")
        assert run.envelope["reason"] == "similar_fact"
        assert f"invalidate {stored} --ended 2026-05-30" in run.envelope["hint"]

    def test_a_fact_that_cannot_be_replaced_is_refused_before_queueing(self, kg):
        ended = kg.store("alice", "works_on", "the garden wall")
        kg.end(ended)
        ahead = kg.store("alice", "visiting", "faro", valid_from="2026-07-01")
        foreign = kg.store("bob", "visiting", "faro", user="bob")
        for fact_id in (ended, ahead, foreign, 9999):
            run = kg.add("alice", "visiting", "porto", "--replaces", str(fact_id))
            assert run.exit_code == 1
            assert run.envelope["error"] == kg.refusal(fact_id)
            assert run.envelope["error"]
        assert not kg.ops_file.exists()

    @pytest.mark.parametrize("argv", [
        ["--from", "last week"], ["--until", "soon"], ["--until", "2026-02-31"],
        ["--from", "5/30/2026"],
    ])
    def test_a_date_that_is_no_iso_day_is_refused_by_the_parser(self, kg, argv):
        assert kg.add("alice", "visiting", "porto", *argv).exit_code == 2
        assert not kg.ops_file.exists()

    def test_an_end_before_the_start_is_refused(self, kg):
        run = kg.add("alice", "visiting", "porto", "--from", "2026-06-09", "--until", "2026-06-02")
        assert run.envelope["status"] == "error"
        assert not kg.ops_file.exists()

    def test_with_no_database_it_queues_unchecked(self, kg, monkeypatch):
        kg.store(*self.MORNING)
        monkeypatch.delenv("ISTOTA_DB_PATH")
        assert kg.add(*self.REWORDED).envelope == {"status": "ok", "deferred": True}
        assert kg.replay() == 1
        assert len(kg.current()) == 2

    def test_a_direct_write_asks_the_same(self, kg, monkeypatch):
        monkeypatch.delenv("ISTOTA_DEFERRED_DIR")
        stored = kg.store(*self.MORNING)
        assert kg.add(*self.REWORDED).envelope["reason"] == "similar_fact"
        assert list(kg.current()) == ["short replies in the morning"]
        run = kg.add(*self.REWORDED, "--replaces", str(stored))
        assert run.envelope == {
            "status": "ok", "fact_id": kg.current()["long replies in the morning"].id}

    @pytest.mark.parametrize("change", ["ended", "not started"])
    def test_a_replay_that_cannot_replace_still_stores_the_statement(self, kg, caplog, change):
        dates = {"valid_from": "2026-07-01"} if change == "not started" else {}
        stored = kg.store("alice", "works_on", "the garden wall", **dates)
        if change == "ended":
            kg.end(stored)
        kg.queue(predicate="completed", object="garden wall repairs", valid_from="2026-05-30",
                 valid_until=None, replaces=[stored], keep_both=False)
        with caplog.at_level("INFO", logger="istota.scheduler"):
            assert kg.replay() == 1
        assert "garden wall repairs" in kg.current()
        assert kg.fact(stored).superseded_by is None
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "add_fact" in warnings[0] and "garden" not in warnings[0]

    def test_an_op_from_an_older_release_keeps_both(self, kg, caplog):
        kg.store(*self.MORNING)
        kg.queue(predicate="prefers", object="long replies in the morning")
        assert kg.replay() == 1
        assert len(kg.current()) == 2
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    def test_replaces_that_is_no_list_of_ids_ends_nothing(self, kg):
        """The task can write the file itself, and "12" iterates as 1 and 2."""
        first = kg.store("alice", "knows", "python")
        kg.queue(predicate="knows", object="rust", replaces=str(first))
        assert kg.replay() == 0
        assert list(kg.current()) == ["python"]

    def test_a_replay_that_loses_dates_or_is_refused_warns(self, kg, caplog):
        """Two ops of one task: the CLI checked the second before the first landed."""
        for start in ("2026-05-20", "2026-05-28"):
            assert kg.add("alice", "visiting", "porto", "--from", start).exit_code == 0
        with caplog.at_level("INFO", logger="istota.scheduler"):
            assert kg.replay() == 2
        assert kg.current()["porto"].valid_from == "2026-05-20"
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1 and "dates" in warnings[0] and "porto" not in warnings[0]

        kg.queue(predicate="knows", object="rust", valid_from="2026-06-09",
                 valid_until="2026-06-02")
        assert kg.replay() == 0

    def test_facts_and_timeline_show_the_day_of_confirmation(self, kg):
        stored = kg.store("alice", "knows", "python")
        for argv in (["facts", "--subject", "alice"], ["timeline", "alice"]):
            (row,) = run_skill_main(main, argv).envelope["facts"]
            assert (row["id"], row["confirmed"]) == (stored, "2026-05-02")
