"""The nextcloud skill's trash verbs are an admin's (#1149).

The trash bin is the bot account's, and every user's files live in the bot's
storage, so it holds what every user deleted. Listing, restoring or emptying it
has no per-user form, so a non-admin's task is refused all three.
"""
from unittest.mock import patch

import pytest

from istota.skills.nextcloud import main
from tests.test_nextcloud_skill_room_reach import _nc_env, db_path  # noqa: F401


@pytest.fixture(autouse=True)
def admins(tmp_path, monkeypatch):
    f = tmp_path / "admins"
    f.write_text("root\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(f))


def _run(capsys, argv):
    sent = []
    code = 0
    with patch("istota.nextcloud.dav.dav_request",
               side_effect=lambda _c, m, url, **_k: sent.append((m, url))):
        try:
            main(argv)
        except SystemExit as e:
            code = e.code
    out = capsys.readouterr().out
    return out, code, sent


@pytest.mark.parametrize("argv", [
    ["files", "trash", "list"],
    ["files", "trash", "empty", "--confirmed"],
    ["files", "trash", "empty"],
    ["files", "trash", "restore", "diary.pdf.d1765400000"],
])
def test_a_non_admin_is_refused(capsys, argv):
    out, code, sent = _run(capsys, argv)
    assert code == 1 and '"reason": "admin_only"' in out, argv
    assert sent == []


def test_an_admin_restores_and_empties(capsys, monkeypatch):
    monkeypatch.setenv("ISTOTA_USER_ID", "root")
    _out, code, sent = _run(capsys, ["files", "trash", "restore", "diary.pdf.d1765400000"])
    assert code == 0
    assert sent == [("MOVE", "https://cloud.example.com/remote.php/dav/trashbin/istota/trash/diary.pdf.d1765400000")]
    _out, code, sent = _run(capsys, ["files", "trash", "empty", "--confirmed"])
    assert code == 0
    assert sent == [("DELETE", "https://cloud.example.com/remote.php/dav/trashbin/istota/trash")]


def test_an_admin_lists(capsys, monkeypatch):
    monkeypatch.setenv("ISTOTA_USER_ID", "root")
    with patch("istota.nextcloud.dav.trash_list", return_value=[{"name": "diary.pdf.d1765400000"}]):
        main(["files", "trash", "list"])
    out = capsys.readouterr().out
    assert '"count": 1' in out and "diary.pdf.d1765400000" in out
