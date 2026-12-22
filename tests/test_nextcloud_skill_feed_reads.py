"""The nextcloud skill's notify and activity verbs show the caller only their own (#1111).

Both read the bot account's feeds, which hold every user's Talk messages, file
changes and shares. From a task an entry is shown when the caller could read
what it is about: a Talk entry by #1106's conversation rule, a file entry by
the `files` verbs' path scope, and anything else only to an admin.
"""
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.skills.nextcloud import main
from tests.support.rooms import plain_talk_room, switch_bot
from tests.test_nextcloud_skill_room_reach import _nc_env, db_path  # noqa: F401


def _note(nid, app, object_type, object_id, message="m"):
    return {"notification_id": nid, "app": app, "object_type": object_type,
            "object_id": object_id, "subject": "s", "message": message}


NOTIFICATIONS = [
    _note(1, "spreed", "chat", "dm-alice/10", "for alice"),
    _note(2, "spreed", "chat", "dm-bob/11", "bob's private message"),
    _note(3, "spreed", "room", "grp"),
    _note(4, "files_sharing", "share", "77", "carol shared a folder"),
    _note(5, "updatenotification", "core", "31.0.1"),
]


def _activity(aid, app, object_type, object_name, objects=None):
    entry = {"activity_id": aid, "app": app, "type": app, "object_type": object_type,
             "object_name": object_name, "subject": "s", "message": ""}
    if objects is not None:
        entry["objects"] = objects
    return entry


ACTIVITY = [
    _activity(1, "files", "files", "/Users/alice/notes.md"),
    _activity(2, "files", "files", "/Users/bob/diary.md"),
    _activity(3, "files", "files", "/Users/alice/a.md",
              objects={"8": "/Users/alice/a.md", "9": "/Users/bob/b.md"}),
    _activity(4, "spreed", "room", "17"),
    _activity(5, "files_sharing", "files", "/Users/alice/shared"),
    _activity(6, "files", "files", "/Users/alice/memories/2026-11-30.md"),
]


@pytest.fixture(autouse=True)
def rooms(db_path, tmp_path, monkeypatch):  # noqa: F811
    with db.get_db(db_path) as conn:
        plain_talk_room(conn, "alice", token="dm-alice", name="dm-alice")
        plain_talk_room(conn, "bob", token="dm-bob", name="dm-bob")
        grp = plain_talk_room(conn, "alice", token="grp", name="grp")
        db.add_room_member(conn, grp.canonical, "bob", acknowledged=True)
    admins = tmp_path / "admins"
    admins.write_text("root\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(admins))


def _run(capsys, argv, dismissed=None):
    dismissed = [] if dismissed is None else dismissed
    code = 0
    with patch("istota.skills.nextcloud.notify_mod.dismiss",
               side_effect=lambda _c, nid: dismissed.append(nid) or {"status": "ok", "dismissed": nid}), \
         patch("istota.skills.nextcloud.notify_mod.dismiss_all",
               side_effect=lambda _c, **_kw: dismissed.append("all") or {"status": "ok", "dismissed": "all"}), \
         patch("istota.skills.nextcloud.caps_mod.fetch_capabilities", return_value={}), \
         patch("istota.skills.nextcloud.notify_mod.list_notifications",
               side_effect=lambda _c, limit=25: NOTIFICATIONS[:limit] if limit > 0 else list(NOTIFICATIONS)), \
         patch("istota.skills.nextcloud.notify_mod.get_notification",
               side_effect=lambda _c, nid: next(n for n in NOTIFICATIONS if n["notification_id"] == nid)), \
         patch("istota.skills.nextcloud.notify_mod.list_activity",
               side_effect=lambda _c, limit=25, **_kw: ACTIVITY[:limit]):
        try:
            main(argv)
        except SystemExit as e:
            code = e.code
    out = capsys.readouterr().out
    return (json.loads(out) if out.strip() else None), code


def test_notifications_show_only_the_callers_conversations(capsys):
    out, _ = _run(capsys, ["notify", "list"])
    assert [n["id"] for n in out["notifications"]] == [1, 3]
    assert out["count"] == 2
    assert "bob's private message" not in json.dumps(out)


def test_a_notification_about_another_users_conversation_is_refused(capsys):
    out, code = _run(capsys, ["notify", "get", "2"])
    assert code == 1 and out["reason"] == "not_your_notification"
    assert "bob's private message" not in json.dumps(out)


def test_the_callers_own_notification_is_read(capsys):
    out, code = _run(capsys, ["notify", "get", "1"])
    assert code in (0, None) and out["notification"]["id"] == 1


def test_activity_shows_only_the_callers_files(capsys):
    out, _ = _run(capsys, ["activity", "list"])
    assert [a["id"] for a in out["activity"]] == [1, 5, 6]


def test_activity_inside_withheld_memory_is_left_out(capsys, monkeypatch):
    monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "memory")
    out, _ = _run(capsys, ["activity", "list"])
    assert [a["id"] for a in out["activity"]] == [1, 5]


def test_a_filtered_activity_list_still_fills_its_limit(capsys):
    out, _ = _run(capsys, ["activity", "list", "--limit", "2"])
    assert [a["id"] for a in out["activity"]] == [1, 5]


def test_an_admin_sees_the_bots_own_notices_but_not_other_users_conversations(capsys, monkeypatch):
    monkeypatch.setenv("ISTOTA_USER_ID", "root")
    monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "elsewhere")
    out, _ = _run(capsys, ["notify", "list"])
    assert [n["id"] for n in out["notifications"]] == [4, 5]
    out, _ = _run(capsys, ["activity", "list"])
    assert [a["id"] for a in out["activity"]] == [1, 2, 3, 5, 6]


def test_outside_a_task_nothing_is_checked(capsys, monkeypatch):
    monkeypatch.delenv("ISTOTA_TASK_ID")
    out, _ = _run(capsys, ["notify", "list"])
    assert out["count"] == len(NOTIFICATIONS)
    out, _ = _run(capsys, ["activity", "list"])
    assert len(out["activity"]) == len(ACTIVITY)


def test_with_a_dav_prefix_only_paths_inside_the_storage_root_count(capsys, monkeypatch):
    # On the Docker shape the workspace is mounted under a prefix; a share to
    # the bot named `Users` sits outside it and names no user's files.
    monkeypatch.setenv("NC_DAV_PREFIX", "Shared Files")
    entries = [
        _activity(1, "files", "files", "/Shared Files/Users/alice/notes.md"),
        _activity(2, "files", "files", "/Users/alice/notes.md"),
        _activity(3, "files", "files", "/Shared Files/Users/bob/diary.md"),
    ]
    with patch("istota.skills.nextcloud.notify_mod.list_activity", return_value=entries):
        try:
            main(["activity", "list"])
        except SystemExit:
            pass
    out = json.loads(capsys.readouterr().out)
    assert [a["id"] for a in out["activity"]] == [1]


def test_another_users_notification_is_not_dismissed(capsys):
    dismissed = []
    out, code = _run(capsys, ["notify", "dismiss", "2"], dismissed)
    assert code == 1 and out["reason"] == "not_your_notification"
    assert dismissed == []
    out, _ = _run(capsys, ["notify", "dismiss", "1"], dismissed)
    assert dismissed == [1]


def test_dismiss_all_from_a_task_clears_only_the_callers(capsys):
    dismissed = []
    out, _ = _run(capsys, ["notify", "dismiss-all"], dismissed)
    assert dismissed == [1, 3] and out["dismissed"] == [1, 3]


def test_a_room_withholding_files_hides_the_bots_notices_from_an_admin(capsys, monkeypatch):
    monkeypatch.setenv("ISTOTA_USER_ID", "root")
    monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "elsewhere")
    monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "files")
    out, _ = _run(capsys, ["notify", "list"])
    assert out["count"] == 0


def test_an_activity_filter_cannot_walk_to_another_endpoint(capsys):
    out, code = _run(capsys, ["activity", "list", "--type", "../../../../spreed/api/v4/room"])
    assert code == 1 and out["reason"] == "bad_activity_filter"


def test_a_notification_from_a_switched_off_room_is_not_shown(capsys, db_path):  # noqa: F811
    # A Talk notification quotes the message (#1366).
    with db.get_db(db_path) as conn:
        switch_bot(conn, "grp", "off")
    out, _ = _run(capsys, ["notify", "list"])
    assert [n["id"] for n in out["notifications"]] == [1]
    out, code = _run(capsys, ["notify", "get", "3"])
    assert code == 1 and out["reason"] == "not_your_notification"
    assert "switched off" in out["error"]
    # A dismissal shows no text, so the entry can still be cleared.
    out, _ = _run(capsys, ["notify", "dismiss-all"])
    assert out["dismissed"] == [1, 3]
