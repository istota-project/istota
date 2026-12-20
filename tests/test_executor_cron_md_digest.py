"""The task half of #1336's provenance: `execute_task` records the CRON.md it left.

A web task in its owner's private room that changed CRON.md writes the new
text's digest to `tasks.cron_md_digest`, where the chat card joins it to the
declared requests the sync filed from the same text. A Talk or WhatsApp task
does the same in a private Talk room or the owner's own WhatsApp chat, where the
one-use link joins it instead. Run through the real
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
from istota.storage import get_user_cron_path
from istota.transport.sms import sms_conversation_token
from istota.transport.whatsapp import whatsapp_conversation_token

from .support.rooms import plain_talk_room

BEFORE = "# Scheduled jobs\n"
AFTER = (
    "# Scheduled jobs\n\n```toml\n[[jobs]]\nname = \"release-watch\"\n"
    "cron = \"0 9 * * 1\"\nprompt = \"check releases\"\n```\n"
)


def _cron_path(config):
    return config.workspace_path / get_user_cron_path("alice", "istota").lstrip("/")


class _EditingBrain:
    """Stands in for whatever `make_brain` would have returned, and writes
    ``new_text`` to the task user's CRON.md when it runs (None leaves it)."""

    model_namespace = "anthropic"
    supports_steering = False
    default_model = ""
    default_effort = ""

    def __init__(self, config, new_text, during=None):
        self.config = config
        self.new_text = new_text
        self.during = during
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
            # A task's file tools write the bind-mounted file directly; only Istota's
            # own writers stamp the write.
            _cron_path(self.config).write_text(self.new_text)
        if self.during is not None:
            self.during()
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


def _private_talk(conn):
    return plain_talk_room(conn, "alice").canonical


def _shared_talk(conn):
    token = plain_talk_room(conn, "alice", name="Family").canonical
    db.add_room_member(conn, token, "bob")
    return token


def _phone_room(conn, surface):
    ref = (whatsapp_conversation_token if surface == "whatsapp" else sms_conversation_token)("alice")
    token = db.register_room(conn, None, "alice", origin=surface, name=surface).token
    db.add_room_binding(conn, token, surface, ref)
    return token


def _whatsapp_chat(conn):
    return _phone_room(conn, "whatsapp")


def _sms_chat(conn):
    return _phone_room(conn, "sms")


def _whatsapp_group(conn):
    token = db.register_room(conn, None, "alice", origin="whatsapp", name="Family").token
    db.add_room_binding(conn, token, "whatsapp", "120363000000000001@g.us")
    db.add_room_member(conn, token, "bob")
    return token


def _run(config, new_text, *, room=_private_room, source_type="web", during=None):
    """Run one task through `execute_task`; return its result and stored digest.
    ``during`` runs inside the brain call, for another writer while the task runs."""
    brain = _EditingBrain(config, new_text, during)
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

    def test_a_talk_task_in_a_web_room_records_nothing(self, config):
        _, digest = _run(config, AFTER, source_type="talk")
        assert digest is None


class TestTheLinkRooms:
    """#1336's one-use link: a Talk or WhatsApp task records the digest where a held
    mail notice may go (`private_replies.draft_review_destination`), and nowhere else."""

    def test_a_task_in_a_private_talk_room_records_the_digest(self, config):
        (success, _, _, _), digest = _run(config, AFTER, room=_private_talk, source_type="talk")
        assert success
        assert digest == content_digest(AFTER)

    def test_a_task_in_the_owners_whatsapp_chat_records_the_digest(self, config):
        (success, _, _, _), digest = _run(
            config, AFTER, room=_whatsapp_chat, source_type="whatsapp",
        )
        assert success
        assert digest == content_digest(AFTER)

    def test_a_shared_talk_room_records_nothing(self, config):
        _, digest = _run(config, AFTER, room=_shared_talk, source_type="talk")
        assert digest is None

    def test_a_whatsapp_group_records_nothing(self, config):
        _, digest = _run(config, AFTER, room=_whatsapp_group, source_type="whatsapp")
        assert digest is None

    def test_an_sms_task_in_the_owners_sms_chat_records_nothing(self, config):
        _, digest = _run(config, AFTER, room=_sms_chat, source_type="sms")
        assert digest is None

    def test_a_scheduled_task_in_a_private_talk_room_records_nothing(self, config):
        _, digest = _run(config, AFTER, room=_private_talk, source_type="scheduled")
        assert digest is None


class TestAnotherWriterVoidsTheClaim:
    """The review of #1336: a change somebody else made while the task ran must not
    be credited to the task. Istota's own writers stamp CRON.md, and any other task of
    the user running meanwhile could have written it."""

    def test_an_istota_write_during_the_task_records_nothing(self, config):
        def settings_save():
            assert storage.write_user_config_file(config, "alice", "CRON.md", AFTER + "\n")

        _, digest = _run(config, None, during=settings_save)
        assert digest is None

    def test_another_task_running_meanwhile_records_nothing(self, config):
        def scheduled_job_runs():
            with db.get_db(config.db_path) as conn:
                other = db.create_task(conn, prompt="weekly digest", user_id="alice",
                                       source_type="scheduled")
                conn.execute(
                    "UPDATE tasks SET status = 'running', started_at = datetime('now') "
                    "WHERE id = ?", (other,),
                )
                conn.commit()
            _cron_path(config).write_text(AFTER)

        _, digest = _run(config, None, during=scheduled_job_runs)
        assert digest is None

    def test_a_task_parked_for_a_confirmation_does_not_count(self, config):
        with db.get_db(config.db_path) as conn:
            parked = db.create_task(conn, prompt="send it?", user_id="alice", source_type="web")
            conn.execute(
                "UPDATE tasks SET status = 'pending_confirmation', "
                "started_at = datetime('now', '-1 hour') WHERE id = ?", (parked,),
            )
            conn.commit()
        _, digest = _run(config, AFTER)
        assert digest == content_digest(AFTER)

    def test_another_users_task_does_not_count(self, config):
        def bob_runs():
            with db.get_db(config.db_path) as conn:
                other = db.create_task(conn, prompt="x", user_id="bob", source_type="web")
                conn.execute(
                    "UPDATE tasks SET status = 'running', started_at = datetime('now') "
                    "WHERE id = ?", (other,),
                )
                conn.commit()

        _, digest = _run(config, AFTER, during=bob_runs)
        assert digest == content_digest(AFTER)

    def test_a_write_finished_before_the_task_started_does_not_count(self, config):
        """The fixture wrote CRON.md through Istota's writer just before the task."""
        assert storage.write_user_config_file(config, "alice", "CRON.md", BEFORE)
        _, digest = _run(config, AFTER)
        assert digest == content_digest(AFTER)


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

    @pytest.mark.parametrize("room,source_type", [
        (_private_talk, "talk"), (_whatsapp_chat, "whatsapp"),
    ], ids=["talk", "whatsapp"])
    def test_files_withheld_is_gated_out_in_a_link_room(self, config, room, source_type):
        with db.get_db(config.db_path) as conn:
            token = room(conn)
            task = db.get_task(conn, db.create_task(
                conn, prompt="x", user_id="alice", source_type=source_type,
                conversation_token=token,
            ))
            assert _records_cron_md_digest(conn, task, frozenset())
            assert not _records_cron_md_digest(conn, task, frozenset({"files"}))
