"""The task half of #1336's provenance: `execute_task` records the CRON.md it left.

A web task in its owner's private room that changed CRON.md writes the new
text's digest to `tasks.cron_md_digest`, where the chat card joins it to the
declared requests the sync filed from the same text. Run through the real
`execute_task` with only the brain replaced; the brain double edits a real
CRON.md under the test workspace, as a task's file tools would.
"""

import logging
from unittest.mock import patch

import pytest

from istota import db, storage
from istota.brain import BrainRequest, BrainResult
from istota.config import Config, SecurityConfig
from istota.cron_loader import content_digest
from istota.executor import _records_cron_md_digest, execute_task

BEFORE = "# Scheduled jobs\n"
AFTER = (
    "# Scheduled jobs\n\n```toml\n[[jobs]]\nname = \"release-watch\"\n"
    "cron = \"0 9 * * 1\"\nprompt = \"check releases\"\n```\n"
)


class _EditingBrain:
    """Stands in for whatever `make_brain` would have returned, and writes
    ``new_text`` to the task user's CRON.md when it runs (None leaves it)."""

    model_namespace = "anthropic"
    supports_steering = False
    default_model = ""
    default_effort = ""

    def __init__(self, config, new_text):
        self.config = config
        self.new_text = new_text
        self.ran = False

    def resolve_model_name(self, name):
        return name

    def resolve_alias(self, alias):
        return None

    def validate_alias_override(self, name, target):
        return []

    def execute(self, req: BrainRequest) -> BrainResult:
        self.ran = True
        if self.new_text is not None:
            assert storage.write_user_config_file(self.config, "alice", "CRON.md", self.new_text)
        return BrainResult(success=True, result_text="ok", stop_reason="completed")


@pytest.fixture
def config(tmp_path):
    db_path = tmp_path / "test.db"
    db.init_db(db_path)
    skills_dir = tmp_path / "config" / "skills"
    skills_dir.mkdir(parents=True)
    (tmp_path / "temp" / "alice").mkdir(parents=True)
    config = Config(
        db_path=db_path,
        skills_dir=skills_dir,
        bundled_skills_dir=tmp_path / "_empty_bundled",
        temp_dir=tmp_path / "temp",
        workspace_path=tmp_path / "workspace",
        security=SecurityConfig(skill_proxy_enabled=False),
    )
    assert storage.write_user_config_file(config, "alice", "CRON.md", BEFORE)
    return config


def _private_room(conn):
    return db.create_web_chat_room(conn, "alice", "general").token


def _shared_room(conn):
    token = db.create_web_chat_room(conn, "alice", "Family").token
    db.add_web_room_member(conn, token, "bob")
    return token


def _run(config, new_text, *, room=_private_room, source_type="web"):
    """Run one task through `execute_task`; return its result and stored digest."""
    brain = _EditingBrain(config, new_text)
    with db.get_db(config.db_path) as conn:
        token = room(conn)
        task_id = db.create_task(
            conn, prompt="add a weekly job", user_id="alice",
            source_type=source_type, conversation_token=token,
        )
        task = db.get_task(conn, task_id)
        # The scheduler holds no transaction across a task; the digest write
        # takes its own connection.
        conn.commit()
        with patch("istota.executor.make_brain", return_value=brain):
            outcome = execute_task(task, config, [], conn=conn)
    assert brain.ran, "the brain was never called"
    with db.get_db(config.db_path) as conn:
        digest = conn.execute(
            "SELECT cron_md_digest FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()[0]
    return outcome, digest


class TestTheTaskRecordsWhatItLeft:
    def test_a_web_task_that_changes_cron_md_records_the_new_digest(self, config):
        (success, result, _, _), digest = _run(config, AFTER)
        assert success and result == "ok"
        # The sync's digest of the same text, so the two sides join.
        assert digest == content_digest(AFTER)

    def test_a_task_that_leaves_it_unchanged_records_nothing(self, config):
        _, digest = _run(config, None)
        assert digest is None

    def test_writing_the_same_text_back_records_nothing(self, config):
        _, digest = _run(config, BEFORE)
        assert digest is None

    def test_a_task_in_a_shared_room_records_nothing(self, config):
        _, digest = _run(config, AFTER, room=_shared_room)
        assert digest is None

    def test_a_non_web_task_records_nothing(self, config):
        _, digest = _run(config, AFTER, source_type="talk")
        assert digest is None


class TestAFailedReadDecidesNothing:
    @pytest.mark.parametrize("failing_call", [1, 2], ids=["before", "after"])
    def test_a_raising_read_leaves_the_task_and_names_no_path(
        self, config, caplog, failing_call,
    ):
        real = storage.read_user_config_file
        calls = []
        secret_path = str(config.workspace_path / "Users" / "alice")

        def _read(cfg, user_id, filename):
            calls.append(filename)
            if len(calls) == failing_call:
                raise OSError(f"cannot read {secret_path}/CRON.md")
            return real(cfg, user_id, filename)

        caplog.set_level(logging.WARNING, logger="istota.executor")
        with patch("istota.executor.read_user_config_file", side_effect=_read):
            (success, result, _, _), digest = _run(config, AFTER)
        assert success and result == "ok"
        assert digest is None
        lines = [r.getMessage() for r in caplog.records if "cron_md_digest_failed" in r.getMessage()]
        assert lines and all(line.endswith(": OSError") for line in lines)
        assert not any(secret_path in line or "CRON.md" in line for line in lines)


class TestTheGate:
    """The one predicate the sibling spec widens; `files` withheld is gated out
    before any read, whatever the room."""

    def test_files_withheld_is_gated_out_in_a_private_room(self, config):
        with db.get_db(config.db_path) as conn:
            token = _private_room(conn)
            task = db.get_task(conn, db.create_task(
                conn, prompt="x", user_id="alice", source_type="web", conversation_token=token,
            ))
            assert _records_cron_md_digest(conn, task, frozenset())
            assert not _records_cron_md_digest(conn, task, frozenset({"files"}))
