"""The nextcloud skill honours a shared room's reach (multiplayer Stage 16).

Two routes the executor's seams did not reach, because the skill acts with the
bot's own credentials over Nextcloud's APIs rather than through the sandbox:

- `talk send` (and every other write into a conversation) let a private,
  full-reach task post into a Talk room other people read, around the held
  `room post` path and the delivery gate.
- the WebDAV verbs read the caller's whole workspace, so a `nextcloud` grant
  reached the files and the memory the room withholds.
"""
import asyncio
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.skills.nextcloud import main
from tests.support.share_attempt import share_attempt
from tests.support.skill_cli import run_skill_main

BOT = "istota"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


@pytest.fixture(autouse=True)
def _nc_env(monkeypatch, db_path):
    monkeypatch.setenv("NC_URL", "https://cloud.example.com")
    monkeypatch.setenv("NC_USER", BOT)
    monkeypatch.setenv("NC_PASS", "secret")
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setenv("ISTOTA_BOT_DIR_NAME", "istota")
    monkeypatch.setenv("ISTOTA_DB_PATH", str(db_path))
    monkeypatch.setenv("ISTOTA_TASK_ID", "9")
    monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "dm-alice")
    monkeypatch.delenv("ISTOTA_WITHHELD_SCOPES", raising=False)


def _people(*actors):
    return [{"actorType": kind, "actorId": actor} for kind, actor in actors]


ROSTERS = {
    "grp": _people(("users", "alice"), ("users", "bob"), ("users", BOT)),
    "dm-alice": _people(("users", "alice"), ("users", BOT)),
    "dm-bob": _people(("users", "bob"), ("users", BOT)),
    "with-guest": _people(("users", "alice"), ("guests", "abc"), ("users", BOT)),
    "tk-promoted": _people(("users", "alice"), ("users", "bob"), ("users", BOT)),
}


class FakeTalk:
    def __init__(self, fail=False):
        self.fail = fail
        self.writes = []

    async def get_participants(self, token):
        if self.fail:
            raise OSError("unreachable")
        return ROSTERS[token]

    async def send_message(self, token, message, reply_to=None):
        self.writes.append(("send", token))
        return {"id": 5}

    async def rename_conversation(self, token, name):
        self.writes.append(("rename", token))

    async def share_file(self, token, path):
        self.writes.append(("share", token))
        return {"id": 6}

    async def create_conversation(self, name, room_type):
        self.writes.append(("create", room_type))
        return {"token": "new1"}

    async def add_participant(self, token, uid, source="users"):
        self.writes.append(("invite", token))


def _run(capsys, argv, talk=None):
    talk = talk or FakeTalk()
    code = 0
    with patch("istota.skills.nextcloud._talk_run",
               side_effect=lambda factory: asyncio.run(factory(talk))):
        try:
            main(argv)
        except SystemExit as e:
            code = e.code
    out = capsys.readouterr().out
    return (json.loads(out) if out.strip() else None), code, talk


class TestWritesIntoAConversation:
    def test_a_post_into_a_room_others_read_is_refused(self, capsys):
        out, _code, talk = _run(capsys, ["talk", "send", "grp", "the calendar says"])
        assert out["reason"] == "shared_room"
        assert "room post" in out["error"]
        assert talk.writes == []

    def test_a_post_into_another_users_one_to_one_is_refused(self, capsys):
        out, _code, talk = _run(capsys, ["talk", "send", "dm-bob", "hi"])
        assert out["reason"] == "shared_room" and talk.writes == []

    def test_a_guest_counts_as_someone_else(self, capsys):
        out, _code, talk = _run(capsys, ["talk", "send", "with-guest", "hi"])
        assert out["reason"] == "shared_room" and talk.writes == []

    def test_the_callers_own_conversation_is_open(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "elsewhere")
        out, _code, talk = _run(capsys, ["talk", "send", "dm-alice", "hi"])
        assert out["status"] == "ok" and talk.writes == [("send", "dm-alice")]

    def test_the_room_the_task_was_asked_in_is_open(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "grp")
        out, _code, talk = _run(capsys, ["talk", "send", "grp", "hi"])
        assert out["status"] == "ok" and talk.writes == [("send", "grp")]

    def test_including_by_another_surfaces_ref(self, capsys, monkeypatch, db_path):
        with db.get_db(db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "plans")
            db.add_room_binding(conn, room.token, "talk", "tk-promoted")
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", room.token)
        out, _code, talk = _run(capsys, ["talk", "send", "tk-promoted", "hi"])
        assert out["status"] == "ok"

    def test_changing_a_shared_room_is_never_exempt(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "grp")
        out, _code, talk = _run(capsys, ["talk", "rename", "grp", "--name", "Mine now"])
        assert out["reason"] == "shared_room" and talk.writes == []

    def test_create_post_invite_cannot_widen_an_audience(self, capsys):
        """The roster is judged as it stands, so the invite is what has to be
        refused: otherwise a private conversation is filled, then opened."""
        out, _code, talk = _run(capsys, ["talk", "send", "dm-alice", "USER.md says"])
        out, _code, talk = _run(capsys, ["talk", "invite", "dm-alice", "bob"])
        assert out["reason"] == "shared_room"
        out, _code, _ = _run(capsys, ["talk", "create", "--name", "x", "--invite", "bob"])
        assert out["reason"] == "shared_room"

    def test_an_unreadable_roster_refuses(self, capsys):
        out, _code, talk = _run(capsys, ["talk", "send", "dm-bob", "hi"],
                                talk=FakeTalk(fail=True))
        assert out["reason"] == "audience_unavailable" and talk.writes == []

    def test_outside_a_task_nothing_is_checked(self, capsys, monkeypatch):
        monkeypatch.delenv("ISTOTA_TASK_ID")
        out, _code, talk = _run(capsys, ["talk", "send", "grp", "hi"])
        assert talk.writes == [("send", "grp")]


class TestATalkShare:
    """`share create --type talk` posts into a conversation as `talk share-file` does."""

    FILE = "/Users/alice/istota/report.pdf"

    def _share(self, capsys, *argv, talk=None):
        made = []

        def _made(_config, _path, *, data, **_kwargs):
            made.append((data["shareType"], data["shareWith"], data["path"]))
            return {"id": 42}

        with patch("istota.nextcloud.compat.ocs_post", side_effect=_made), \
                patch("istota.nextcloud.shares.ocs_post", side_effect=_made):
            out, _code, _talk = _run(
                capsys, ["share", "create", "--path", self.FILE, *argv], talk=talk)
        return out, made

    @pytest.mark.parametrize("token", ["grp", "dm-bob", "with-guest"])
    @pytest.mark.parametrize("extra", [[], ["--note", "hello"]])
    def test_a_conversation_others_read_is_refused(self, capsys, token, extra):
        out, made = self._share(capsys, "--type", "talk", "--with", token, *extra)
        assert out["reason"] == "shared_room" and made == []

    def test_an_unreadable_roster_refuses(self, capsys):
        out, made = self._share(
            capsys, "--type", "talk", "--with", "grp", talk=FakeTalk(fail=True))
        assert out["reason"] == "audience_unavailable" and made == []

    @pytest.mark.parametrize("own, token", [("grp", "grp"), ("elsewhere", "dm-alice")])
    def test_the_tasks_room_and_the_callers_own_are_open(self, capsys, monkeypatch, own, token):
        monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", own)
        out, made = self._share(capsys, "--type", "talk", "--with", token)
        assert out["id"] == 42 and made == [(10, token, self.FILE)]

    def test_another_type_asks_no_roster(self, capsys):
        out, made = self._share(
            capsys, "--type", "user", "--with", "bob", talk=FakeTalk(fail=True))
        assert out["id"] == 42 and made == [(0, "bob", self.FILE)]


class TestWhoReceivesIt:
    """What is asked at the outbound checkpoint, and what a refusal here tells it."""

    @pytest.fixture
    def attempt(self, make_config, db_path, monkeypatch):
        with share_attempt(make_config(db_path=db_path), monkeypatch, "make a group chat") as attempt:
            yield attempt

    FILE = ["--path", "/Users/alice/a.txt"]

    @pytest.mark.parametrize("argv,rows", [
        # Who reads it was checked, so a post is always cleared.
        (["talk", "send", "dm-alice", "hi"], {"room/dm-alice": (1, 0, "user")}),
        (["talk", "share-file", "dm-alice", *FILE], {"room/dm-alice": (1, 0, "user")}),
        (["talk", "create", "--name", "x", "--type", "public"], {"public": (1, 0, None)}),
        (["talk", "create", "--name", "x", "--invite", "alice"], {}),
        (["talk", "invite", "dm-alice", "alice"], {}),
        (["talk", "rename", "dm-alice", "--name", "x"], {}),
    ])
    def test_what_is_given(self, capsys, attempt, argv, rows):
        out, code, talk = _run(capsys, argv)
        assert code == 0, out
        assert talk.writes
        assert attempt.rows() == rows

    @pytest.mark.parametrize("argv,rows", [
        (["talk", "send", "grp", "hi"], {"room/grp": (0, 1, None)}),
        (["talk", "share-file", "dm-bob", *FILE], {"room/dm-bob": (0, 1, None)}),
        (["talk", "invite", "dm-alice", "bob"], {"user/bob": (0, 1, None)}),
        (["talk", "invite", "dm-alice", "family", "--source", "groups"], {"group/family": (0, 1, None)}),
        (["talk", "invite", "dm-alice", "Eve@evil.example", "--source", "emails"],
         {"eve@evil.example": (0, 1, None)}),
        # A group or a mail user may have the caller's own name.
        (["talk", "invite", "dm-alice", "alice", "--source", "groups"], {"group/alice": (0, 1, None)}),
        (["talk", "invite", "dm-alice", "alice", "--source", "emails"], {"alice": (0, 1, None)}),
        (["talk", "create", "--name", "x", "--type", "public", "--invite", "alice", "--invite", "bob"],
         {"user/bob": (0, 1, None)}),
    ])
    def test_who_the_command_itself_refuses(self, capsys, attempt, argv, rows):
        out, _code, talk = _run(capsys, argv)
        assert out["reason"] == "shared_room" and talk.writes == []
        assert attempt.rows() == rows

    def test_a_roster_nobody_could_read_says_nothing_about_who(self, capsys, attempt):
        out, _code, _talk = _run(capsys, ["talk", "send", "grp", "hi"], talk=FakeTalk(fail=True))
        assert out["reason"] == "audience_unavailable"
        assert attempt.rows() == {}

    @pytest.mark.parametrize("argv,hidden", [
        (["talk", "send", "dm-alice", "hi"], "dm-alice"),
        (["talk", "share-file", "dm-alice", *FILE], "dm-alice"),
        (["talk", "create", "--name", "x", "--type", "public"], None),
    ])
    def test_a_refusal_writes_nothing(self, capsys, caplog, attempt, argv, hidden):
        attempt.refuse()
        talk = FakeTalk()
        with patch("istota.skills.nextcloud._talk_run",
                   side_effect=lambda factory: asyncio.run(factory(talk))):
            result = run_skill_main(main, argv)
        assert (result.exit_code, result.envelope["reason"]) == (1, "outbound_refused")
        assert talk.writes == []
        assert hidden is None or hidden not in result.stdout + capsys.readouterr().err + caplog.text

    def test_a_dead_socket_stops_nothing(self, capsys, attempt):
        attempt.lose_the_socket()
        _out, code, talk = _run(capsys, ["talk", "send", "dm-alice", "hi"])
        assert code == 0 and talk.writes == [("send", "dm-alice")]


class TestTheWebdavVerbs:
    def test_memory_withheld_refuses_the_memory_directories(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "memory")
        with patch("istota.skills.nextcloud.dav_mod.stat", return_value={"ok": 1}) as stat:
            for path in ("/Users/alice/istota/config/USER.md",
                         "/Users/alice/memories/2026-09-30.md",
                         "memories/../memories/x.md",
                         "//Users/alice/memories/x.md",
                         "/Users/alice/istota/playbooks"):
                out, code, _ = _run(capsys, ["files", "stat", path])
                assert code == 1 and "memory" in out["error"], path
            stat.assert_not_called()
            out, _code, _ = _run(capsys, ["files", "stat", "/Users/alice/notes.md"])
            assert out == {"ok": 1}

    def test_a_share_of_a_directory_holding_memory_is_refused(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "memory")
        with patch("istota.skills.nextcloud.ocs_create_public_link") as link:
            out, code, _ = _run(capsys, ["share", "link", "/Users/alice"])
        assert code == 1 and "memory" in out["error"]
        link.assert_not_called()

    def test_files_withheld_closes_the_file_and_share_verbs(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "files,memory")
        with patch("istota.skills.nextcloud.dav_mod") as dav:
            for argv in (["files", "stat", "/Users/alice/notes.md"],
                         ["files", "trash", "list"], ["share", "list"]):
                out, code, _ = _run(capsys, argv)
                assert code == 1 and out["reason"] == "files_withheld", argv
        assert dav.mock_calls == []

    LISTING = [
        {"path": "/Users/alice/notes.md"},
        {"path": "/Users/alice/memories"},
        {"path": "/Users/alice/memories/2026-09-30.md"},
        {"path": "/Users/alice/istota/config"},
        {"path": "/Users/alice/istota/config/USER.md"},
        {"path": "/Users/alice/istota/playbooks/plan.md"},
        {"path": "/Users/alice/istota/scripts/run.sh"},
    ]
    KEPT = ["/Users/alice/notes.md", "/Users/alice/memories",
            "/Users/alice/istota/config", "/Users/alice/istota/scripts/run.sh"]

    def test_a_deep_listing_shows_no_names_inside_withheld_memory(self, capsys, monkeypatch):
        """The sandbox shows the memory directories as empty mountpoints, so a
        listing shows the directories and nothing inside them."""
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "memory")
        with patch("istota.skills.nextcloud.dav_mod.list_dir", return_value=list(self.LISTING)):
            out, _code, _ = _run(capsys, ["files", "list", "/Users/alice", "--depth", "3"])
        assert [e["path"] for e in out["entries"]] == self.KEPT
        assert out["count"] == len(self.KEPT)

    def test_a_search_shows_no_names_inside_withheld_memory(self, capsys, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "memory")
        with patch("istota.skills.nextcloud.dav_mod.search", return_value=list(self.LISTING)):
            out, _code, _ = _run(capsys, ["files", "search", "--scope", "/Users/alice", "--name", "*.md"])
        assert [e["path"] for e in out["results"]] == self.KEPT
        assert out["count"] == len(self.KEPT)

    def test_control_memory_granted_lists_everything(self, capsys):
        with patch("istota.skills.nextcloud.dav_mod.list_dir", return_value=list(self.LISTING)):
            out, _code, _ = _run(capsys, ["files", "list", "/Users/alice", "--depth", "3"])
        assert len(out["entries"]) == len(self.LISTING)

    def test_a_private_room_reaches_everything(self, capsys):
        with patch("istota.skills.nextcloud.dav_mod.stat", return_value={"ok": 1}):
            out, _code, _ = _run(capsys, ["files", "stat", "/Users/alice/istota/config/USER.md"])
        assert out == {"ok": 1}
