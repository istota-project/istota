"""Removing a user takes the web rooms only they were in (#1373).

Those rooms lost their one member and stayed with every message and their
chunks in the search index. They are now archived and deleted; a room anybody
else is or was in, or one on another surface, stays.
"""

import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from istota import cli, db, user_profiles
from istota.config import UserConfig
from istota.maintenance import removal_archive
from istota.memory.search import index_conversation, search


@pytest.fixture(autouse=True)
def no_vec():
    with patch("istota.memory.search.enable_vec_extension", return_value=False), \
            patch("istota.memory.search.ensure_vec_table", return_value=False):
        yield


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
    user_profiles.ensure_profile(cfg.db_path, "bob")
    return cfg


def _archived(archive_dir: Path, table: str) -> list[dict]:
    conn = sqlite3.connect(archive_dir / removal_archive.ROWS_FILE)
    conn.row_factory = sqlite3.Row
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
            return []
        return [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
    finally:
        conn.close()


def _room(conn, user="alice", name="health", body="my results came back", **kwargs):
    """A web room with one finished turn, as `record_inbound` leaves it."""
    token = db.create_web_chat_room(conn, user, name, **kwargs).token
    task = db.create_task(conn, prompt=body, user_id=user, source_type="web", conversation_token=token)
    conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task,))
    db.upsert_room_participant(conn, room_token=token, surface="web", surface_ref=user,
                               kind="principal", user_id=user)
    db.add_message(conn, token, role="user", body=body, origin_surface="web", task_id=task,
                   author_user_id=user)
    db.add_message(conn, token, role="assistant", body="Noted.", origin_surface="web", task_id=task)
    return token


_ROOM_COLUMN = re.compile(r"(room_|conversation_)?token|home_room")


def _live_rows(conn, token) -> dict[str, int]:
    """Every live table with a row naming the room's token."""
    found = {}
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        for column in columns:
            if not _ROOM_COLUMN.fullmatch(column):
                continue
            n = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" = ?', (token,)).fetchone()[0]
            if n:
                found[table] = n
    return found


def test_a_web_room_only_the_user_was_in_is_archived_and_deleted(config):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
        message = conn.execute("SELECT id FROM messages WHERE room_token = ?", (token,)).fetchone()[0]
        conn.execute("INSERT INTO message_stars (message_id, user_id) VALUES (?, 'alice')", (message,))
        index_conversation(conn, f"channel:{token}", 3, "quillmoss results", "Noted.")
        conn.execute("INSERT INTO sent_emails (user_id, message_id, to_addr, subject, conversation_token) "
                     "VALUES ('alice', '<m@x>', 'clinic@example.com', 'Results', ?)", (token,))
        conn.execute("INSERT INTO speech_gate_decisions (room_token, surface, user_id, spoke, rung) "
                     "VALUES (?, 'web', 'alice', 1, 'addressed')", (token,))
        conn.execute("INSERT INTO draft_answer_decisions (user_id, room_token, surface, rung, answer) "
                     "VALUES ('alice', ?, 'web', 'exact', 'approve')", (token,))
        conn.execute("INSERT INTO location_share_cards (owner_user_id, actor_user_id, room_token, observation, map_url) "
                     "VALUES ('alice', 'alice', ?, '{}', 'm')", (token,))
        conn.execute("INSERT INTO room_read_state (room_token, surface, user_id) VALUES (?, 'web', 'alice') "
                     "ON CONFLICT DO NOTHING", (token,))
        conn.execute("INSERT INTO channel_sleep_cycle_state (conversation_token) VALUES (?)", (token,))
    folder = config.workspace_path / "Channels" / token
    folder.mkdir(parents=True)
    (folder / "CHANNEL.md").write_text("room notes\n")

    report = removal_archive.remove_user(config, "alice")

    assert report.complete, report.problems
    assert any("web_rooms" in line for line in report.done)
    with db.get_db(config.db_path) as conn:
        assert _live_rows(conn, token) == {}
        assert conn.execute("SELECT COUNT(*) FROM message_stars").fetchone()[0] == 0
        assert search(conn, f"channel:{token}", "quillmoss", vector=False) == []
    assert [m["body"] for m in _archived(report.archive, "messages")] == ["my results came back", "Noted."]
    assert [r["name"] for r in _archived(report.archive, "rooms")] == ["health"]
    for table in ("web_chat_rooms", "room_participants", "room_members", "message_stars",
                  "sent_emails", "location_share_cards", "tasks"):
        assert len(_archived(report.archive, table)) == 1, table
    assert not folder.exists()
    moved = report.archive / removal_archive.FILES_DIR / "Channels" / token / "CHANNEL.md"
    assert moved.read_text() == "room notes\n"


def test_an_archived_room_and_one_from_an_earlier_removal_go_too(config):
    with db.get_db(config.db_path) as conn:
        old = _room(conn, name="old")
        conn.execute("UPDATE rooms SET archived = 1 WHERE token = ?", (old,))
        # What a removal before this one left: no member, no handle.
        orphan = _room(conn, name="orphan")
        db.drop_web_room_member(conn, orphan, "alice")
    removal_archive.remove_user(config, "alice")
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, old) is None
        assert db.get_room(conn, orphan) is None


def test_a_rerun_for_a_removed_user_clears_the_rooms_an_earlier_release_left(config):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
    with patch.object(removal_archive, "archive_own_web_rooms", return_value=([], [], [])):
        assert removal_archive.remove_user(config, "alice").complete
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is not None
    report = removal_archive.remove_user(config, "alice")
    assert report.found and report.complete
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is None


# --- rooms that must survive ------------------------------------------------


def _current_member(conn, token):
    db.add_web_room_member(conn, token, "bob")


def _former_member(conn, token):
    db.add_web_room_member(conn, token, "bob")
    db.add_message(conn, token, role="user", body="bob was here", origin_surface="web", author_user_id="bob")
    db.drop_web_room_member(conn, token, "bob")


def _former_member_who_never_wrote(conn, token):
    db.add_web_room_member(conn, token, "bob")
    db.drop_web_room_member(conn, token, "bob")


def _only_a_message_by_another_user(conn, token):
    db.add_message(conn, token, role="user", body="hi", origin_surface="web", author_user_id="bob")


def _guest_message(conn, token):
    db.add_message(conn, token, role="user", body="hello", origin_surface="email",
                   author_label="vendor@example.com")


def _guest_who_left(conn, token):
    db.upsert_room_participant(conn, room_token=token, surface="talk", surface_ref="guest/x", kind="guest")
    db.sync_room_roster(conn, room_token=token, surface="talk", present=[])


def _another_users_task(conn, token):
    db.create_task(conn, prompt="hi", user_id="bob", source_type="web", conversation_token=token)


def _group_owned(conn, token):
    conn.execute("INSERT INTO groups (group_id, display_name, created_by) VALUES ('family', 'Family', 'bob')")
    db.set_room_group(conn, token, "family")
    conn.execute("UPDATE rooms SET membership_source = 'group' WHERE token = ?", (token,))


def _bound_to(surface):
    def bind(conn, token):
        assert db.add_room_binding(conn, token, surface, f"{surface}-ref")
    bind.__name__ = f"bound_to_{surface}"
    return bind


@pytest.mark.parametrize("arrange", [
    _current_member, _former_member, _former_member_who_never_wrote, _only_a_message_by_another_user,
    _guest_message, _guest_who_left, _another_users_task, _group_owned,
    _bound_to("talk"), _bound_to("whatsapp"), _bound_to("email"), _bound_to("sms"),
], ids=lambda f: f.__name__.lstrip("_"))
def test_a_room_somebody_else_was_in_or_on_another_surface_survives(config, arrange):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
        arrange(conn, token)
        index_conversation(conn, f"channel:{token}", 3, "quillmoss results", "Noted.")
        before = [r["body"] for r in conn.execute(
            "SELECT body FROM messages WHERE room_token = ? ORDER BY id", (token,))]
    folder = config.workspace_path / "Channels" / token
    folder.mkdir(parents=True)

    report = removal_archive.remove_user(config, "alice")

    assert report.complete, report.problems
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is not None
        assert "alice" not in db.list_room_members(conn, token)
        assert [r["body"] for r in conn.execute(
            "SELECT body FROM messages WHERE room_token = ? ORDER BY id", (token,))] == before
        assert search(conn, f"channel:{token}", "quillmoss", vector=False)
    assert folder.exists()
    assert _archived(report.archive, "messages") == []


def test_a_room_somebody_else_made_survives(config):
    with db.get_db(config.db_path) as conn:
        token = _room(conn, user="bob")
        db.add_web_room_member(conn, token, "alice")
        db.drop_web_room_member(conn, token, "bob")
    removal_archive.remove_user(config, "alice")
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is not None


def test_a_room_whose_history_cannot_be_told_is_kept_and_named(config, capsys):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
        # Mail from before authors were recorded: a correspondent's or their own.
        db.add_message(conn, token, role="user", body="Re: hello", origin_surface="email")
    with patch("istota.cli.load_config", return_value=config):
        cli.cmd_user_remove(type("Args", (), {"config": None, "name": "alice"})())
    kept = [line for line in capsys.readouterr().out.splitlines() if line.startswith("Kept")]
    assert len(kept) == 1 and token in kept[0]
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is not None
    # Nothing left to remove, and the room is still named.
    again = removal_archive.remove_user(config, "alice")
    assert again.found is False
    assert any(token in line for line in again.kept)


def test_a_web_turn_from_before_authors_were_recorded_is_the_owners(config):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
        db.add_message(conn, token, role="user", body="an old turn", origin_surface="web")
    removal_archive.remove_user(config, "alice")
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is None


# --- interruption -----------------------------------------------------------


def test_nothing_is_deleted_when_the_archive_cannot_be_written(config):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
    real = removal_archive.archive_rows

    def full_disk(conn, archive, table, *args, **kwargs):
        if table == "messages":
            raise OSError(28, "No space left on device")
        return real(conn, archive, table, *args, **kwargs)

    with patch.object(removal_archive, "archive_rows", full_disk), pytest.raises(OSError):
        removal_archive.remove_user(config, "alice")
    with db.get_db(config.db_path) as conn:
        assert len(_messages(conn, token)) == 2
        assert db.is_room_member(conn, token, "alice")

    report = removal_archive.remove_user(config, "alice")
    assert report.complete
    assert len(_archived(report.archive, "messages")) == 2


def _messages(conn, token):
    return conn.execute("SELECT id FROM messages WHERE room_token = ?", (token,)).fetchall()


def test_a_rolled_back_run_moves_no_folder_of_a_room_that_is_then_kept(config):
    # The refs are in the manifest before the commit. The room outlived the
    # rollback and gained a reader, so its folder is not the archive's.
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
    folder = config.workspace_path / "Channels" / token
    folder.mkdir(parents=True)
    with patch("istota.rooms.account_removal.leave_every_room", side_effect=sqlite3.OperationalError("disk")), \
            pytest.raises(sqlite3.OperationalError):
        removal_archive.remove_user(config, "alice")
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is not None
        db.add_web_room_member(conn, token, "bob")

    report = removal_archive.remove_user(config, "alice")

    assert report.complete, report.problems
    assert folder.exists()
    with db.get_db(config.db_path) as conn:
        assert len(_messages(conn, token)) == 2


def test_the_folder_is_moved_by_the_rerun_when_the_first_stopped_after_the_commit(config, monkeypatch):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
    folder = config.workspace_path / "Channels" / token
    folder.mkdir(parents=True)
    (folder / "CHANNEL.md").write_text("notes")
    with patch.object(removal_archive, "_archive_user_files", side_effect=KeyboardInterrupt), \
            pytest.raises(KeyboardInterrupt):
        removal_archive.remove_user(config, "alice")
    assert folder.exists()
    report = removal_archive.remove_user(config, "alice")
    assert report.complete
    assert not folder.exists()


def test_a_web_room_with_a_running_task_is_kept_until_a_rerun(config):
    with db.get_db(config.db_path) as conn:
        token = _room(conn)
        task = db.create_task(conn, prompt="working", user_id="alice", source_type="web",
                              conversation_token=token)
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task,))
        conn.execute("INSERT INTO message_stars (message_id, user_id) VALUES (?, 'alice')",
                     (_messages(conn, token)[0][0],))
    first = removal_archive.remove_user(config, "alice")
    assert first.complete is False
    assert any(token in problem for problem in first.problems)
    with db.get_db(config.db_path) as conn:
        assert len(_messages(conn, token)) == 2
        conn.execute("UPDATE tasks SET status = 'cancelled' WHERE id = ?", (task,))
    second = removal_archive.remove_user(config, "alice")
    assert second.complete, second.problems
    assert second.archive == first.archive
    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, token) is None
    # The user's own state went with the first run's leave.
    for table, n in (("messages", 2), ("message_stars", 1), ("web_chat_rooms", 1), ("room_members", 1)):
        assert len(_archived(second.archive, table)) == n, table


def test_every_table_keyed_on_a_room_is_accounted_for(config):
    """A new room-keyed table has to be archived and deleted with the room, or
    named here with why the removal does not need to."""
    elsewhere = {
        "secret_links",        # deleted with the user's credentials' links
        "outbound_drafts",     # archived by user id (`archive_records`)
        "notifications",       # deleted by user id
        "group_room_requests",  # a group-owned room's, which is never deleted here
        "credential_grant_rooms",  # deleted by user id
        "briefing_configs", "scheduled_jobs", "assignments",  # archived or deleted by user id
        "talk_messages", "talk_poll_state",  # a Talk ref's; no Talk room is deleted here
        "push_devices",  # the device's token, not a room's
        # The user's own rows, archived by user id (`archive_records`).
        "sent_emails", "speech_gate_decisions", "draft_answer_decisions",
        "location_share_cards", "location_share_grants",
    }
    with db.get_db(config.db_path) as conn:
        tables = {t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
                  if any(_ROOM_COLUMN.fullmatch(r[1]) for r in conn.execute(f'PRAGMA table_info("{t}")'))}
    handled = {t for t, *_ in removal_archive.ROOM_TABLES}
    assert tables - handled - elsewhere == set()
