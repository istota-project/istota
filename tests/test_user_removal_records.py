"""Removing a user archives their records outside memory (#1252).

Module databases, KV values, held mail, the small per-user state tables and
the private SMS, WhatsApp and email rooms all stayed under the id, so an
account re-created under it read the previous person's health and money
records, saw their held mail with a Send button, and its first text re-entered
the previous person's private room.
"""

import sqlite3
from pathlib import Path

import pytest

from istota import db, user_profiles
from istota.config import UserConfig
from istota.health import db as health_db
from istota.mail import drafts, thread_grants
from istota.maintenance import removal_archive
from istota.transport.ingest import record_phone_turn
from istota.transport.sms import sms_conversation_token


def _archived(archive_dir: Path, table: str) -> list[dict]:
    path = archive_dir / removal_archive.ROWS_FILE
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
            return []
        return [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
    finally:
        conn.close()


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db",
        workspace_mount_path=None,
        users={"alice": UserConfig(), "bob": UserConfig()},
    )
    db.init_db(cfg.db_path)
    user_profiles.ensure_profile(cfg.db_path, "alice")
    return cfg


def _hold_bot_box_draft(conn, user="alice") -> int:
    return drafts.hold(
        conn, user_id=user, task_id=None, room_token=None,
        to_addrs=["someone@example.com"], cc_addrs=[], bcc_addrs=[],
        subject="Results", body="My lab results are attached.", html=False,
        in_reply_to=None, references=None, attachments=[], origin_target=None,
        hold_reason="untrusted_recipient",
    )


def test_removed_user_kv_and_module_data_pass_to_a_recreated_account(config):
    with db.get_db(config.db_path) as conn:
        db.kv_set(conn, "alice", "notes", "therapist", '"dr quillmoss, thursdays"')
    health_path = config.module_db_path("alice", "health")
    health_path.parent.mkdir(parents=True, exist_ok=True)
    health_db.init_db(health_path)
    with health_db.connect(health_path) as hconn:
        health_db.insert_stat(hconn, metric="weight", value=81.5, unit="kg")
        hconn.commit()

    report = removal_archive.remove_user(config, "alice")
    user_profiles.ensure_profile(config.db_path, "alice")  # a new person, same id

    with db.get_db(config.db_path) as conn:
        kv = db.kv_get(conn, "alice", "notes", "therapist")
    assert kv is None
    assert not health_path.exists()
    assert report.complete, report.problems
    archived_health = report.archive / removal_archive.MODULES_DIR / "alice" / "health.db"
    with health_db.connect(archived_health) as hconn:
        assert [(s.metric, s.value) for s in health_db.list_stats(hconn)] == [("weight", 81.5)]
    assert [r["key"] for r in _archived(report.archive, "istota_kv")] == ["therapist"]


def test_a_held_mail_in_the_bot_box_is_discarded_not_left_to_send(config):
    with db.get_db(config.db_path) as conn:
        held = _hold_bot_box_draft(conn)
        bobs = _hold_bot_box_draft(conn, user="bob")

    report = removal_archive.remove_user(config, "alice")
    user_profiles.ensure_profile(config.db_path, "alice")

    with db.get_db(config.db_path) as conn:
        assert drafts.open_for_user(conn, "alice").drafts == []
        assert drafts.get(conn, held) is None
        assert drafts.get(conn, bobs).status == drafts.STATUS_PENDING
    rows = _archived(report.archive, "outbound_drafts")
    assert [(r["id"], r["status"]) for r in rows] == [(held, drafts.STATUS_DISCARDED)]


def test_the_small_per_user_tables_go_into_the_archive(config):
    with db.get_db(config.db_path) as conn:
        db.add_trusted_sender(conn, "alice", "friend@example.com")
        conn.execute("INSERT INTO email_sender_flags (user_id, sender, task_id, reason) "
                     "VALUES ('alice', 'x@example.com', 9, 'other')")
        conn.execute("INSERT INTO workspace_pins (user_id, provider, ref, name) "
                     "VALUES ('alice', 'workspace', 'Users/alice/a.md', 'a.md')")
        conn.execute("INSERT INTO workspace_file_index (user_id, path, size, modified_at, changed_at) "
                     "VALUES ('alice', 'a.md', 1, 0, 0)")
        conn.execute("INSERT INTO reading_prefs (user_id, font) VALUES ('alice', 'serif')")
        conn.execute("INSERT INTO heartbeat_state (user_id, check_name) VALUES ('alice', 'disk')")
        conn.execute("INSERT INTO reminder_state (user_id, queue, content_hash) VALUES ('alice', '[]', 'h')")
        conn.execute("INSERT INTO heartbeat_state (user_id, check_name) VALUES ('bob', 'disk')")
        for user in ("alice", "bob"):
            thread_grants.grant(conn, user_id=user, thread_key="rm_thread", task_id=None,
                                address="vendor@example.com", source="draft_release")
        thread_grants.record_own_send(conn, user_id="alice", task_id=9,
                                      message_id="<m@example.com>", address="vendor@example.com")

    report = removal_archive.remove_user(config, "alice")

    with db.get_db(config.db_path) as conn:
        for table in ("trusted_email_senders", "email_sender_flags", "workspace_pins", "reading_prefs",
                      "heartbeat_state", "reminder_state", "email_thread_grants",
                      "email_own_sends"):
            left = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = 'alice'").fetchone()[0]
            assert left == 0, table
            assert len(_archived(report.archive, table)) == 1, table
        assert conn.execute("SELECT COUNT(*) FROM workspace_file_index").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM heartbeat_state WHERE user_id = 'bob'").fetchone()[0] == 1
        assert thread_grants.is_live(conn, config, user_id="bob", thread_key="rm_thread",
                                     address="vendor@example.com")


def test_a_recent_files_pass_during_the_move_leaves_no_file_names(config, monkeypatch):
    from istota.workspace import recent

    home = config.workspace_root("alice")
    home.mkdir(parents=True, exist_ok=True)
    (home / "private.txt").write_text("x")
    real = removal_archive.archive_tree

    def during_a_pass(archive, root, *args, **kwargs):
        if root == home:
            recent.scan_user(config, "alice")
        return real(archive, root, *args, **kwargs)

    monkeypatch.setattr(removal_archive, "archive_tree", during_a_pass)
    report = removal_archive.remove_user(config, "alice")
    assert report.complete, report.problems
    with db.get_db(config.db_path) as conn:
        for table in ("workspace_file_index", "workspace_folder_index"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_a_recreated_accounts_first_text_finds_no_old_room(config):
    ref = sms_conversation_token("alice")
    with db.get_db(config.db_path) as conn:
        old = record_phone_turn(conn, config, surface="sms", surface_ref=ref, user_id="alice",
                                text="my test results came back", channel_name="SMS",
                                record_only=True).room_token
    channel = config.workspace_path / "Channels" / old
    channel.mkdir(parents=True)
    (channel / "CHANNEL.md").write_text("room notes\n")

    report = removal_archive.remove_user(config, "alice")
    assert report.complete, report.problems
    user_profiles.ensure_profile(config.db_path, "alice")

    with db.get_db(config.db_path) as conn:
        new = record_phone_turn(conn, config, surface="sms", surface_ref=ref, user_id="alice",
                                text="hello", channel_name="SMS", record_only=True).room_token
        bodies = [r["body"] for r in conn.execute(
            "SELECT body FROM messages WHERE room_token IN (?, ?)", (new, old))]
        refs = db.room_ref_tokens(conn, new, include_surface_refs=False)
    assert new != old
    assert bodies == ["hello"]
    assert ref not in refs  # the alias is a tombstone
    assert not channel.exists()
    archived = [r["body"] for r in _archived(report.archive, "messages")]
    assert archived == ["my test results came back"]
    files = report.archive / removal_archive.FILES_DIR / "Channels" / old / "CHANNEL.md"
    assert files.read_text() == "room notes\n"


def test_a_present_participant_elsewhere_stays_counted_without_the_id(config):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "bob", "talk group")
        conn.execute(
            "INSERT INTO room_participants (room_token, surface, surface_ref, user_id, kind) "
            "VALUES (?, 'talk', 'alice', 'alice', 'principal')", (room.token,))
        conn.execute(
            "INSERT INTO room_participants (room_token, surface, surface_ref, user_id, kind, left_at) "
            "VALUES (?, 'talk', 'alice-old', 'alice', 'principal', datetime('now'))", (room.token,))

    report = removal_archive.remove_user(config, "alice")

    with db.get_db(config.db_path) as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT surface_ref, user_id, kind, left_at FROM room_participants WHERE room_token = ?",
            (room.token,))]
    # Still on the Talk roster, so still a reader of the room; no longer the account.
    assert rows == [{"surface_ref": "alice", "user_id": None, "kind": "guest", "left_at": None}]
    assert {r["surface_ref"] for r in _archived(report.archive, "room_participants")} == {"alice", "alice-old"}


def _mint(conn, config, surface, text="hi"):
    from istota.transport.routing import private_phone_ref

    return record_phone_turn(conn, config, surface=surface, surface_ref=private_phone_ref(surface, "alice"),
                             user_id="alice", text=text, channel_name=surface.upper(),
                             record_only=True).room_token


@pytest.mark.parametrize("surface", ["whatsapp", "email"])
def test_the_whatsapp_and_email_rooms_go_too(config, surface):
    with db.get_db(config.db_path) as conn:
        old = _mint(conn, config, surface, "a private line")
    removal_archive.remove_user(config, "alice")
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, old) is None


def test_a_room_with_a_running_task_is_kept_until_a_rerun(config):
    with db.get_db(config.db_path) as conn:
        token = _mint(conn, config, "sms")
        task = db.create_task(conn, prompt="working", user_id="alice", source_type="sms",
                              conversation_token=token)
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task,))

    first = removal_archive.remove_user(config, "alice")

    assert first.complete is False
    assert any(token in problem for problem in first.problems)
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is not None
        assert conn.execute("SELECT cancel_requested FROM tasks WHERE id = ?", (task,)).fetchone()[0] == 1
        conn.execute("UPDATE tasks SET status = 'cancelled' WHERE id = ?", (task,))

    second = removal_archive.remove_user(config, "alice")

    assert second.complete, second.problems
    assert second.archive == first.archive
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is None


def test_a_phone_room_another_member_was_added_to_goes_too(config):
    # The person's own thread with the bot, archived; unbinding would not do,
    # since the next mint resolves the alias to the old room.
    with db.get_db(config.db_path) as conn:
        token = _mint(conn, config, "sms", "shared line")
        db.add_room_member(conn, token, "bob", acknowledged=True)
        for user in ("alice", "bob"):
            conn.execute("INSERT INTO sent_emails (user_id, message_id, to_addr, conversation_token) "
                         "VALUES (?, ?, 'x@example.com', ?)", (user, f"<{user}@x>", token))

    report = removal_archive.remove_user(config, "alice")
    user_profiles.ensure_profile(config.db_path, "alice")

    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is None
        new = _mint(conn, config, "sms", "hello")
        # Bob's own mail still matches its replies.
        assert [tuple(r) for r in conn.execute(
            "SELECT user_id, message_id, conversation_token FROM sent_emails ORDER BY id")] == [
                (db.REMOVED_MAIL_OWNER, "<alice@x>", None), ("bob", "<bob@x>", token)]
    assert new != token
    assert {r["user_id"] for r in _archived(report.archive, "room_members")} == {"alice", "bob"}


def test_module_databases_on_another_filesystem_are_backed_up(config, monkeypatch):
    health_path = config.module_db_path("alice", "health")
    health_path.parent.mkdir(parents=True, exist_ok=True)
    health_db.init_db(health_path)
    with health_db.connect(health_path) as hconn:
        health_db.insert_stat(hconn, metric="weight", value=81.5, unit="kg")
        hconn.commit()
    real_rename = removal_archive.os.rename

    def cross_device(src, dst, *args, **kwargs):
        if Path(src) == health_path.parent:
            raise OSError(removal_archive.errno.EXDEV, "cross-device link")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(removal_archive.os, "rename", cross_device)
    report = removal_archive.remove_user(config, "alice")

    assert report.complete, report.problems
    assert not health_path.parent.exists()
    archived = report.archive / removal_archive.MODULES_DIR / "alice" / "health.db"
    with health_db.connect(archived) as hconn:
        assert [(s.metric, s.value) for s in health_db.list_stats(hconn)] == [("weight", 81.5)]
