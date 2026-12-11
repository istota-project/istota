"""The nextcloud skill's share verbs reach only the caller's own shares (#1145).

Every share the skill sees is owned by the bot account, made for whichever user
asked, so a share id or token names any user's share. For a non-admin a share
is theirs when the bot owns it and its path is one the `files` verbs would let
them reach; anything else (another user's share, a share made to the bot) is
an admin's.
"""
import json
from unittest.mock import patch

import pytest

from istota.skills.nextcloud import main
from tests.test_nextcloud_skill_room_reach import BOT, _nc_env, db_path  # noqa: F401

BOB_LINK = {"id": 77, "share_type": 3, "uid_owner": BOT, "path": "/Users/bob/diary.pdf",
            "token": "bobtoken", "url": "https://cloud.example.com/s/bobtoken"}
ALICE_LINK = {"id": 78, "share_type": 3, "uid_owner": BOT, "path": "/Users/alice/plan.pdf",
              "token": "alicetoken", "url": "https://cloud.example.com/s/alicetoken"}
ALICE_MEMORY = {"id": 79, "share_type": 3, "uid_owner": BOT,
                "path": "/Users/alice/memories/2026-12-01.md",
                "token": "memtoken", "url": "https://cloud.example.com/s/memtoken"}
TO_THE_BOT = {"id": 80, "share_type": 0, "uid_owner": "carol", "path": "/Users/alice/x",
              "token": None, "share_with": BOT}
SHARES = [BOB_LINK, ALICE_LINK, ALICE_MEMORY, TO_THE_BOT]


@pytest.fixture(autouse=True)
def admins(tmp_path, monkeypatch):
    f = tmp_path / "admins"
    f.write_text("root\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(f))


def _by_id(path):
    share_id = int(path.rsplit("/", 1)[1])
    return [s for s in SHARES if s["id"] == share_id]


def _run(capsys, argv):
    sent = []

    def ocs_get(_config, path, **_kw):
        return _by_id(path) if path.rsplit("/", 1)[1].isdigit() else list(SHARES)

    def ocs_request(_config, method, path, **_kw):
        sent.append((method, path))

    def ocs_put(_config, path, **_kw):
        sent.append(("PUT", path))
        return _by_id(path)[0]

    def ocs_delete(_config, path, **_kw):
        sent.append(("DELETE", path))
        return True

    code = 0
    with patch("istota.skills.nextcloud.ocs_list_shares", return_value=list(SHARES)), \
         patch("istota.nextcloud.compat.ocs_delete", side_effect=ocs_delete), \
         patch("istota.nextcloud.shares.ocs_get", side_effect=ocs_get), \
         patch("istota.nextcloud.shares.ocs_put", side_effect=ocs_put), \
         patch("istota.nextcloud.shares.ocs_request", side_effect=ocs_request):
        try:
            main(argv)
        except SystemExit as e:
            code = e.code
    out = capsys.readouterr().out
    return (json.loads(out) if out.strip() else None), code, sent


def _ids(out):
    return [s["id"] for s in out]


class TestList:
    def test_another_users_public_link_is_hidden(self, capsys):
        out, code, _ = _run(capsys, ["share", "list"])
        assert code == 0
        assert "bobtoken" not in json.dumps(out)
        assert _ids(out) == [78, 79]

    def test_shares_made_to_the_bot_are_an_admins(self, capsys):
        out, _code, _ = _run(capsys, ["share", "list", "--shared-with-me"])
        assert _ids(out) == [78, 79]

    def test_an_admin_sees_every_share(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_USER_ID", "root")
        out, _code, _ = _run(capsys, ["share", "list"])
        assert _ids(out) == [77, 78, 79, 80]

    def test_withheld_memory_hides_the_callers_own_memory_share(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "memory")
        out, _code, _ = _run(capsys, ["share", "list"])
        assert _ids(out) == [78]


class TestById:
    @pytest.mark.parametrize("argv", [
        ["share", "get", "77"],
        ["share", "update", "77", "--permissions", "15"],
        ["share", "delete", "77"],
        ["share", "revoke", "77"],
        ["share", "get", "80"],
        ["share", "revoke", "80"],
    ])
    def test_another_users_share_is_refused(self, capsys, argv):
        out, code, sent = _run(capsys, argv)
        assert code == 1 and out["reason"] == "not_your_share", argv
        assert "bobtoken" not in json.dumps(out)
        assert sent == []

    def test_revoke_by_token_does_not_find_another_users_link(self, capsys):
        out, code, sent = _run(capsys, ["share", "revoke", "--token", "bobtoken"])
        assert code == 1 and sent == []

    def test_the_callers_own_share_is_open(self, capsys):
        out, code, _ = _run(capsys, ["share", "get", "78"])
        assert code == 0 and out["token"] == "alicetoken"
        _out, code, sent = _run(capsys, ["share", "revoke", "78"])
        assert code == 0 and sent == [("DELETE", "/apps/files_sharing/api/v1/shares/78")]
        _out, code, sent = _run(capsys, ["share", "revoke", "--token", "alicetoken"])
        assert code == 0 and sent == [("DELETE", "/apps/files_sharing/api/v1/shares/78")]
        _out, code, sent = _run(capsys, ["share", "update", "78", "--permissions", "1"])
        assert code == 0 and sent == [("PUT", "/apps/files_sharing/api/v1/shares/78")]
        _out, code, sent = _run(capsys, ["share", "delete", "78"])
        assert code == 0 and sent == [("DELETE", "/apps/files_sharing/api/v1/shares/78")]

    def test_withheld_memory_refuses_a_share_inside_it(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "memory")
        out, code, sent = _run(capsys, ["share", "revoke", "79"])
        assert code == 1 and out["reason"] == "not_your_share" and sent == []

    def test_an_admin_reaches_any_share(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_USER_ID", "root")
        _out, code, sent = _run(capsys, ["share", "revoke", "77"])
        assert code == 0 and sent == [("DELETE", "/apps/files_sharing/api/v1/shares/77")]


class TestUnderADavPrefix:
    """The rows come back prefixed and are judged once `relabel` has mapped them."""

    PREFIX = "/Shared Files"
    RAW = [
        {**ALICE_LINK, "path": PREFIX + "/Users/alice/plan.pdf"},
        {**BOB_LINK, "path": PREFIX + "/Users/bob/diary.pdf"},
        {"id": 81, "share_type": 10, "uid_owner": BOT, "path": "/Talk/dm-alice/2026-12-11/r.pdf",
         "token": None},
    ]

    def _run(self, capsys, argv):
        def ocs_get(_config, path, **_kw):
            tail = path.rsplit("/", 1)[1]
            return [r for r in self.RAW if str(r["id"]) == tail] if tail.isdigit() else list(self.RAW)

        code = 0
        with patch("istota.nextcloud.compat.ocs_get", side_effect=ocs_get), \
             patch("istota.nextcloud.shares.ocs_get", side_effect=ocs_get):
            try:
                main(argv)
            except SystemExit as e:
                code = e.code
        return json.loads(capsys.readouterr().out), code

    def test_only_the_callers_prefixed_share_is_listed_and_readable(self, capsys, monkeypatch):
        monkeypatch.setenv("NC_DAV_PREFIX", "Shared Files")
        out, _code = self._run(capsys, ["share", "list"])
        assert [(s["id"], s["path"]) for s in out] == [(78, "/Users/alice/plan.pdf")]
        out, code = self._run(capsys, ["share", "get", "78"])
        assert code == 0 and out["path"] == "/Users/alice/plan.pdf"
        for share_id in ("77", "81"):
            out, code = self._run(capsys, ["share", "get", share_id])
            assert code == 1 and out["reason"] == "not_your_share", share_id
