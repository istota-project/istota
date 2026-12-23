"""ISSUE-559: a `/chat/files` link the endpoint would refuse must not reach the
transcript as a broken image.

A browse screenshot taken without `-o` lands in the task's temp directory, which
`/chat/files` refuses to serve. A reply that embedded it anyway finished
`completed` and rendered a `?` icon. The answer is now checked against the
endpoint's own rule when it is stored.
"""

from urllib.parse import quote

import pytest
from unittest.mock import patch

from istota import db
from istota.webui.chat_files import ChatFileError, check_chat_file_links, resolve_chat_file
from istota.config import (
    Config,
    EmailConfig,
    NextcloudConfig,
    SchedulerConfig,
    TalkConfig,
    UserConfig,
)
from istota.scheduler import process_one_task


def _url(path: str, fragment: str = "") -> str:
    return f"/istota/api/chat/files?path={quote(path, safe='')}{fragment}"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


@pytest.fixture
def config(db_path, tmp_path):
    mount = tmp_path / "mount"
    (mount / "Users" / "testuser" / "istota" / "exports").mkdir(parents=True)
    return Config(
        db_path=db_path,
        nextcloud=NextcloudConfig(
            url="https://nc.example.com", username="istota", app_password="s",
        ),
        talk=TalkConfig(enabled=True, bot_username="istota"),
        email=EmailConfig(enabled=False),
        scheduler=SchedulerConfig(),
        workspace_path=mount,
        temp_dir=tmp_path / "temp",
        users={"testuser": UserConfig(display_name="Alice")},
    )


@pytest.fixture
def scratch_png(tmp_path):
    shots = tmp_path / "temp" / "testuser" / "screenshots"
    shots.mkdir(parents=True)
    png = shots / "screenshot-20260928-190717.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
    return png


@pytest.fixture
def workspace_png(config):
    png = config.workspace_path / "Users" / "testuser" / "istota" / "exports" / "ok.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
    return png


class TestCheckChatFileLinks:
    def test_image_outside_the_workspace_becomes_a_visible_note(
        self, config, scratch_png, caplog,
    ):
        text = f"Here it is:\n\n![Date picker]({_url(str(scratch_png), '#w=1425&h=805')})\n"
        out = check_chat_file_links(config, "testuser", text, task_id=7)
        assert "/api/chat/files" not in out
        assert "Date picker (image unavailable: outside your workspace)" in out
        assert "Here it is:" in out
        assert any("task 7" in r.getMessage() for r in caplog.records)

    def test_an_image_in_the_workspace_is_left_alone(self, config, workspace_png):
        text = f"![ok]({_url('/Users/testuser/istota/exports/ok.png', '#w=10&h=10')})"
        assert check_chat_file_links(config, "testuser", text) == text

    def test_a_missing_file_and_a_plain_link_are_both_rewritten(self, config):
        text = (
            f"[report.csv]({_url('/Users/testuser/istota/report.csv')}) and "
            f"![]({_url('/Users/testuser/istota/gone.png')})"
        )
        out = check_chat_file_links(config, "testuser", text)
        assert out == (
            "report.csv (file unavailable: file not found) and "
            "(image unavailable: file not found)"
        )

    def test_another_users_workspace_is_refused(self, config, tmp_path):
        other = config.workspace_path / "Users" / "bob" / "x.png"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"\x89PNG\r\n\x1a\n")
        text = f"![x]({_url('/Users/bob/x.png')})"
        assert "image unavailable: outside your workspace" in check_chat_file_links(
            config, "testuser", text,
        )

    def test_no_workspace_mount_leaves_the_text_unchanged(self, config, scratch_png):
        config.workspace_path = None
        text = f"![x]({_url('/Users/testuser/istota/gone.png')})"
        assert check_chat_file_links(config, "testuser", text) == text

    @pytest.mark.parametrize("wrap", [
        "```md\n{link}\n```",
        "~~~\n{link}\n~~~",
        "Write `{link}` to embed.",
        "Write ``{link}`` to embed.",
        "```\nunclosed\n{link}\n",
    ])
    def test_a_link_shown_as_code_is_left_alone(self, config, wrap):
        """markdown renders these as text, so nothing there was ever broken."""
        text = wrap.format(link=f"![x]({_url('/Users/testuser/istota/nope.png')})")
        assert check_chat_file_links(config, "testuser", text) == text

    def test_code_elsewhere_does_not_shield_a_real_link(self, config):
        text = (
            "Run `ls` first.\n\n```\ncode\n```\n\n"
            f"![x]({_url('/Users/testuser/istota/nope.png')})"
        )
        assert "(image unavailable: file not found)" in check_chat_file_links(
            config, "testuser", text,
        )

    def test_a_backslash_escaped_destination_is_read_as_the_browser_reads_it(
        self, config,
    ):
        shot = config.workspace_path / "Users" / "testuser" / "istota" / "exports" / "my_shot.png"
        shot.write_bytes(b"\x89PNG\r\n\x1a\n")
        text = "![s](/istota/api/chat/files?path=/Users/testuser/istota/exports/my\\_shot.png)"
        assert check_chat_file_links(config, "testuser", text) == text

    def test_an_absolute_url_is_not_judged(self, config):
        text = f"![x](https://other.example{_url('/Users/testuser/istota/nope.png')})"
        assert check_chat_file_links(config, "testuser", text) == text

    def test_many_unclosed_backticks_stay_linear(self, config):
        import time
        text = ("`" * 3 + "x ") * 20000 + f"![x]({_url('/Users/testuser/istota/nope.png')})"
        started = time.monotonic()
        check_chat_file_links(config, "testuser", text)
        assert time.monotonic() - started < 2.0

    def test_the_endpoint_and_the_check_share_one_rule(self, config, scratch_png):
        with pytest.raises(ChatFileError) as caught:
            resolve_chat_file(config, "testuser", str(scratch_png))
        assert caught.value.status == 403


class TestTheStoredAnswerIsChecked:
    def test_a_web_answer_embedding_a_scratch_capture_is_stored_rewritten(
        self, db_path, config, scratch_png,
    ):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "webroom", "testuser", origin="web")
            db.add_room_binding(conn, "webroom", "web", "webroom")
            task_id = db.create_task(
                conn, prompt="show me", user_id="testuser",
                source_type="web", conversation_token="webroom",
                output_target="web",
            )
        answer = f"Still open:\n\n![Date picker]({_url(str(scratch_png))})"

        with patch(
            "istota.scheduler.execute_task",
            return_value=(True, answer, None, None),
        ):
            outcome = process_one_task(config)
        assert outcome is not None and outcome[1] is True

        with db.get_db(db_path) as conn:
            msg_id = db.get_turn_message_id(conn, "webroom", task_id, "assistant")
            body = conn.execute(
                "SELECT body FROM messages WHERE id = ?", (msg_id,),
            ).fetchone()[0]
            events = db.get_task_events(conn, task_id, 0)
            task = db.get_task(conn, task_id)

        expected = "Still open:\n\nDate picker (image unavailable: outside your workspace)"
        assert body == expected
        assert task.result == expected
        result_events = [e for e in events if e["kind"] == "result"]
        assert result_events and result_events[-1]["payload"]["text"] == expected


def test_multiple_links_read_membership_once(config, monkeypatch, workspace_png):
    calls = []
    original = db.list_member_rooms

    def list_member_rooms(*args, **kwargs):
        calls.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "list_member_rooms", list_member_rooms)
    link = f"[file]({_url('/Users/testuser/istota/exports/ok.png')})"
    answer = f"{link} and {link}"
    assert check_chat_file_links(config, "testuser", answer) == answer
    assert calls == ["testuser"]


def test_longest_root_confines_a_nested_linked_folder(config):
    root = config.workspace_path / "linked"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (root / "outside.txt").write_text("outside the nested place")
    (nested / "escape.txt").symlink_to(root / "outside.txt")
    with db.get_db(config.db_path) as conn:
        db.add_user_resource(conn, "testuser", "folder", "linked")
        db.add_user_resource(conn, "testuser", "folder", "linked/nested")
    with pytest.raises(ChatFileError) as caught:
        resolve_chat_file(config, "testuser", "/linked/nested/escape.txt")
    assert caught.value.status == 403


def test_a_link_is_named_as_a_link_not_as_outside_the_workspace(config, workspace_png):
    """ISSUE-776: the no-follow walk refuses a link that points back inside
    the workspace, so "outside your workspace" would be untrue in the answer."""
    (workspace_png.parent / "alias.png").symlink_to(workspace_png)
    text = f"![shot]({_url('/Users/testuser/istota/exports/alias.png')})"
    out = check_chat_file_links(config, "testuser", text)
    assert out == "shot (image unavailable: a link, which is not followed)"
    # Control: a path outside every root keeps its own reason.
    outside = f"![x]({_url('/Users/bob/x.png')})"
    assert check_chat_file_links(config, "testuser", outside) == (
        "x (image unavailable: outside your workspace)"
    )


class TestTheMountSpelling:
    """ISSUE-1422: every path a task sees begins with the workspace mount, so a
    link may too. It names the same file and is stored under its workspace path."""

    def _check(self, config, path, fragment=""):
        return check_chat_file_links(config, "testuser", f"[f]({_url(path, fragment)})")

    def test_an_own_file_is_stored_under_its_workspace_path(self, config, workspace_png):
        text = f"![ok]({_url(str(workspace_png), '#w=10&h=20')}) and [f]({_url(str(workspace_png))})"
        plain = "/Users/testuser/istota/exports/ok.png"
        assert check_chat_file_links(config, "testuser", text) == (
            f"![ok]({_url(plain, '#w=10&h=20')}) and [f]({_url(plain)})"
        )

    def test_a_rewritten_name_keeps_its_characters(self, config):
        name = "Q3 (final) 100%20 \u017c_x.csv"
        target = config.workspace_path / "Users/testuser" / name
        target.write_text("x")
        assert self._check(config, str(target)) == f"[f]({_url('/Users/testuser/' + name)})"

    def test_the_other_name_of_a_linked_mount_is_the_same_mount(
        self, config, workspace_png, tmp_path,
    ):
        """The sandbox binds the resolved mount; the environment names it as configured."""
        alias = tmp_path / "alias"
        alias.symlink_to(config.workspace_path)
        config.workspace_path = alias
        stored = f"[f]({_url('/Users/testuser/istota/exports/ok.png')})"
        assert self._check(config, str(workspace_png)) == stored
        assert self._check(config, str(alias / "Users/testuser/istota/exports/ok.png")) == stored

    @pytest.mark.parametrize("path,reason", [
        ("{mount}/Users/bob/x.txt", "outside your workspace"),
        ("{mount}/Users/bob/absent.txt", "outside your workspace"),
        ("{mount}/Users/testuser/../bob/x.txt", "outside your workspace"),
        ("{mount}/../mount-other/Users/testuser/x.txt", "outside your workspace"),
        ("{mount}-other/Users/testuser/x.txt", "outside your workspace"),
        ("{mount}{mount}/Users/testuser/real.txt", "outside your workspace"),
        ("/{mount}/Users/testuser/real.txt", "outside your workspace"),
        ("{mount}", "outside your workspace"),
        ("{mount}/", "outside your workspace"),
        ("{mount}/Talk/x.txt", "outside your workspace"),
        ("{mount}/Users/testuser", "not a file"),
        ("{mount}/Users/testuser/absent.txt", "file not found"),
        ("{mount}/Users/testuser/link.txt", "a link, which is not followed"),
        ("{mount}/Users/testuser/linkdir/x.txt", "a link, which is not followed"),
        # A relative path is under the home, whatever it climbs to.
        ("../..{mount}/Users/testuser/real.txt", "outside your workspace"),
        ("{relative_mount}/Users/testuser/real.txt", "file not found"),
    ])
    def test_nothing_else_is_reached_through_it(self, config, path, reason):
        mount = config.workspace_path
        for relative in ("Users/bob/x.txt", "Users/testuser/real.txt", "Talk/x.txt"):
            (mount / relative).parent.mkdir(parents=True, exist_ok=True)
            (mount / relative).write_text("x")
        sibling = mount.parent / "mount-other/Users/testuser"
        sibling.mkdir(parents=True)
        (sibling / "x.txt").write_text("x")
        (mount / "Users/testuser/link.txt").symlink_to(mount / "Users/bob/x.txt")
        (mount / "Users/testuser/linkdir").symlink_to(mount / "Users/bob")
        spelled = path.format(mount=mount, relative_mount=str(mount).lstrip("/"))
        assert self._check(config, spelled) == f"f (file unavailable: {reason})"

    def test_a_workspace_path_that_begins_like_the_mount_keeps_its_meaning(self, config):
        """As written wins: a place spelled like the mount is not re-read."""
        inner = config.workspace_path.joinpath(*config.workspace_path.parts[1:])
        inner.mkdir(parents=True)
        (inner / "note.txt").write_text("the linked one")
        with db.get_db(config.db_path) as conn:
            db.add_user_resource(conn, "testuser", "folder", str(config.workspace_path))
        path = f"{config.workspace_path}/note.txt"
        assert resolve_chat_file(config, "testuser", path) == inner.resolve() / "note.txt"
        assert self._check(config, path) == f"[f]({_url(path)})"

    def test_a_pin_still_takes_only_a_workspace_path(self, config, workspace_png):
        """A pin stores its reference as sent, so it has one spelling."""
        from istota.webui.chat_files import servable_roots
        from istota.workspace.listing import ListingError
        from istota.workspace.pins import workspace_pin_kind

        with db.get_db(config.db_path) as conn:
            roots = servable_roots(config, conn, "testuser")
        assert workspace_pin_kind(
            config, "testuser", "/Users/testuser/istota/exports/ok.png", roots,
        ) is False
        with pytest.raises(ListingError):
            workspace_pin_kind(config, "testuser", str(workspace_png), roots)
