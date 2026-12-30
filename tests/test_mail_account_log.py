"""The mail log of an account nobody reads (`mail.account_log`).

Istota writes it, into a tree the account's own tasks can write, out of words
strangers chose. So the queue in the database says what is owed, the file is
only ever added to, and no field can start an entry of its own.

The first half drives the producers: a mail's turn, and a held reply that is
settled. The second is the drain and the file.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import stat
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from istota import commands, db, user_profiles
from istota.mail import account_log, drafts
from istota.maintenance import removal_archive

from tests import test_unmonitored_mail as mail
from tests import test_unmonitored_notices as notices
from tests.support.mail_sends import capture_sends
from tests.test_unmonitored_answers import _one, _post, _send, _set
from tests.test_unmonitored_notices import (  # noqa: F401
    DESK, _answers_to, _mail, desk, mailbox, sign_in,
)
from tests.test_web_notifications import _db_path, _registry, client  # noqa: F401

HEADINGS = "\n## "


@pytest.fixture(autouse=True)
def _nothing_reported_yet():
    account_log._failing.clear()


@pytest.fixture
def box(mailbox):  # noqa: F811
    """The front desk with mail and a workspace, whose held replies go nowhere."""
    for account in (DESK, "carol"):
        (mailbox.workspace_path / "Users" / account).mkdir(parents=True, exist_ok=True)
    with capture_sends(message_id="<out@test.com>") as sends:
        mailbox.sends = sends
        yield mailbox


def _rows():
    with db.get_db(_db_path()) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM mail_log_entries ORDER BY id")]


def _owed():
    """The queued entries as ``{key: what they say}``."""
    return {row["entry_key"]: json.loads(row["content"]) for row in _rows()}


def _folder(config, account=DESK):
    return config.workspace_path / "Users" / account / config.bot_dir_name / "mail-log"


def _text(config, account=DESK):
    path, = _folder(config, account).glob("*.md")
    return path.read_text()


def _queue(key="mail:1", account=DESK, *, at=None, **fields):
    said = {"outcome": "Replied.", "sender": "Vera, vera@visitor.example", "subject": "Opening hours", **fields}
    with db.get_db(_db_path()) as conn:
        new = account_log.queue(conn, account, entry_key=key, task_id=1, **said)
        if at is not None:
            conn.execute("UPDATE mail_log_entries SET created_at = ? WHERE entry_key = ?", (at, key))
    return new


def _held(config, **kwargs):
    """A mail to the desk whose reply is held: ``(task id, draft id)``."""
    config.email.outbound_approval_floor = "all"
    task_id = _mail(config, **kwargs)
    return task_id, _one("SELECT id FROM outbound_drafts WHERE task_id = ?", task_id)["id"]


class TestAMailsTurn:
    def test_a_reply_that_was_sent(self, box):
        task_id = _mail(box, mailed="Yes, from nine.\n\nThe desk")
        assert _owed() == {f"mail:{task_id}": {
            "sender": "Vera, vera@visitor.example", "subject": "Opening hours", "recipients": "",
            "outcome": "Replied.", "remark": "NOTE: vera needs a call.", "reply": "Yes, from nine.\n\nThe desk"}}
        assert account_log.drain(box) == 1
        text = _text(box)
        assert text.count(HEADINGS) == 1
        assert text.endswith(
            f", task {task_id}\n\n"
            "- From: Vera, vera@visitor.example\n"
            "- Subject: Opening hours\n"
            "- Outcome: Replied.\n"
            "- Note: NOTE: vera needs a call.\n\n"
            "> Yes, from nine.\n>\n> The desk\n")

    def test_a_turn_with_no_reply(self, box):
        """Quiet in the bell, and a line in the log like any other."""
        task_id = _mail(box, result="NO_ACTION: a newsletter.", mailed=None)
        said = _owed()[f"mail:{task_id}"]
        assert (said["outcome"], said["remark"], said["reply"]) == ("No reply sent.", "a newsletter.", None)

    def test_a_held_reply_has_no_text_yet(self, box):
        task_id, _ = _held(box)
        said = _owed()[f"mail:{task_id}"]
        assert (said["outcome"], said["reply"]) == ("Reply held for approval.", None)
        assert "from nine" not in str(_rows())

    @pytest.mark.parametrize("message_id", ["<m1@visitor.example>", None])
    def test_a_run_that_failed_for_good(self, box, message_id):
        """With a thread room, and without one."""
        task_id = notices.TestMailThatWasNotAnswered()._failed(box, message_id=message_id)
        said = _owed()[f"mail:{task_id}"]
        assert "vera@visitor.example" in said["sender"] and said["subject"] == "Opening hours"
        assert (said["outcome"], said["reply"]) == ("Not answered: the run failed.", None)

    def test_one_that_runs_again_or_asks_first_is_not_in_it_yet(self, box):
        _mail(box, result="Something broke", mailed=None, success=False)
        _mail(box, result="I need your confirmation to proceed. Shall I?", mailed=None,
              message_id="<m2@visitor.example>")
        assert _rows() == []

    def test_a_repeated_note_step_adds_nothing(self, box):
        task_id = _mail(box)
        before = _rows()
        notices.TestARetriedNote()._again(box, task_id)
        assert _rows() == before
        account_log.drain(box)
        notices.TestARetriedNote()._again(box, task_id)
        assert account_log.drain(box) == 0

    def test_mail_from_before_the_setting_was_on(self, box):
        """The turn owes no note, since the host was on that mail, and is logged."""
        _answers_to("")
        task_id, = mail._poll(box, sender=mail.VISITOR, to=(mail.PLUS,), cc=())
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE tasks SET host_absent = 0")
        _answers_to("group:support")
        mail.run_turn(box, task_id, "Told them.", mailed="Yes.")
        assert set(_owed()) == {f"mail:{task_id}"}

    @pytest.mark.parametrize("success", [True, False])
    def test_an_ordinary_account_has_no_log(self, box, success):
        _answers_to("")
        with patch.object(mail, "PUBLIC", mail.PLUS):
            if success:
                _, draft_id = _held(box)
                drafts.release(box, draft_id, by="web")
            else:
                notices.TestMailThatWasNotAnswered()._failed(box)
        assert _rows() == []

    def test_a_queue_that_cannot_be_written_stops_neither_the_note_nor_the_reply(self, box, caplog):
        with db.get_db(_db_path()) as conn:
            conn.execute("DROP TABLE mail_log_entries")
        task_id, draft_id = _held(box)
        assert _one("SELECT count(*) AS n FROM notifications WHERE dedup_key = ?", f"mail-note:{task_id}")["n"] == 1
        drafts.release(box, draft_id, by="web", actor="bob")
        assert _one("SELECT status FROM outbound_drafts WHERE id = ?", draft_id)["status"] == "sent"
        logged = [r.getMessage() for r in caplog.records if "mail log" in r.getMessage()]
        assert len(logged) == 2 and all("OperationalError" in line for line in logged)
        assert "vera@" not in "".join(logged) and "Opening" not in "".join(logged)


async def _by_web(config, draft_id, verb, sign_in):  # noqa: F811
    path = f"/chat/drafts/{draft_id}/{'approve' if verb == 'send' else 'discard'}"
    assert (await _post(await sign_in("bob"), path))[0] == 200
    return "bob"


async def _by_link(config, draft_id, verb, sign_in):  # noqa: F811
    from istota.webui import app as web
    from istota.webui import secret_links

    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        token, _ = secret_links.issue(conn, user_id=DESK, intent="draft_review",
                                      params={"draft_id": draft_id}, task_id=1, room_token="r", ttl_seconds=3600)
        digest = drafts.review_digest(drafts.get(conn, draft_id))
    answer = web._answer_draft_link(token, verb, digest)
    assert answer["result"] == ("send" if verb == "send" else "discarded")
    if verb == "send":
        await asyncio.to_thread(drafts.release, config, draft_id, by="link", expect_digest=digest)
    return f"{DESK} (link)"


async def _by_command(config, draft_id, verb, sign_in):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, DESK, "Mine").token
        conn.commit()
        answer = await commands.dispatch(config, DESK, room, f"!drafts {verb} {draft_id}", surface="web", conn=conn)
    assert f"#{draft_id}" in str(answer)
    return f"{DESK} (web)"


async def _by_mail(config, draft_id, verb, sign_in):  # noqa: F811
    from istota.transport.email import answers

    with db.get_db(config.db_path) as conn:
        ack = answers.apply_drafts_answer(
            conn, config, DESK, answers.DraftsAnswer(verb=verb, draft_id=draft_id))
    if verb == "send":
        await asyncio.to_thread(commands.release_draft_reply, config, ack.release_draft_id, "", by="email")
    return f"{DESK} (email)"


ROUTES = [_by_web, _by_link, _by_command, _by_mail]


class TestAHeldReplySettled:
    @pytest.mark.parametrize("route", ROUTES)
    async def test_sent_says_who_and_the_text_that_went_out(self, box, sign_in, route):  # noqa: F811
        task_id, draft_id = await asyncio.to_thread(_held, box)
        answer = await _send(await sign_in(DESK), "PATCH", f"/chat/drafts/{draft_id}", json={"body": "From ten, sorry."})
        assert answer[0] == 200
        who = await route(box, draft_id, "send", sign_in)
        assert box.sends.mail.body == "From ten, sorry."
        assert _owed()[f"draft:{draft_id}"] == {
            "sender": "", "recipients": "vera@visitor.example", "subject": "Re: Opening hours",
            "outcome": f"Held reply sent, approved by {who}.", "remark": "", "reply": "From ten, sorry."}
        assert [row["task_id"] for row in _rows()] == [task_id, task_id]

    @pytest.mark.parametrize("route", ROUTES)
    async def test_discarded_says_nothing_went_out(self, box, sign_in, route):  # noqa: F811
        _, draft_id = await asyncio.to_thread(_held, box)
        who = await route(box, draft_id, "discard", sign_in)
        said = _owed()[f"draft:{draft_id}"]
        assert (said["outcome"], said["reply"]) == (f"Held reply discarded by {who}. Nothing was sent.", None)
        assert len(box.sends) == 0

    async def test_an_interrupted_send_does_not_say_it_went(self, box, sign_in):  # noqa: F811
        _, draft_id = await asyncio.to_thread(_held, box)
        _set("outbound_drafts", draft_id, status="sending")
        assert (await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/dismiss"))[0] == 200
        said = _owed()[f"draft:{draft_id}"]
        assert said["outcome"] == (
            "Held reply closed by bob after an interrupted send. Nobody knows whether it went out.")
        assert said["reply"] == "Yes, from nine."

    def test_a_send_that_failed_settles_nothing_and_a_second_answer_adds_nothing(self, box):
        _, draft_id = _held(box)
        with capture_sends(side_effect=OSError("down")), pytest.raises(OSError):
            drafts.release(box, draft_id, by="web", actor="bob")
        assert f"draft:{draft_id}" not in _owed()
        drafts.release(box, draft_id, by="web", actor="bob")
        before = _rows()
        drafts.release(box, draft_id, by="web", actor="alice")
        assert _rows() == before

    def test_html_is_logged_as_the_text_part(self, box):
        _, draft_id = _held(box)
        _set("outbound_drafts", draft_id, body="<p>From <b>ten</b></p>", html=1)
        drafts.release(box, draft_id, by="web", actor="bob")
        reply = _owed()[f"draft:{draft_id}"]["reply"]
        assert "ten" in reply and "<p>" not in reply

    def test_one_whose_recipients_cannot_be_read_is_logged_all_the_same(self, box):
        _, draft_id = _held(box)
        _set("outbound_drafts", draft_id, to_addrs="{")
        with db.get_db(_db_path()) as conn:
            drafts.discard(conn, draft_id, by="web", actor="bob")
        assert _owed()[f"draft:{draft_id}"]["outcome"].startswith("Held reply discarded by bob.")

    def test_mail_the_account_wrote_from_a_chat_is_not_in_it(self, box):
        with db.get_db(_db_path()) as conn:
            room = db.create_web_chat_room(conn, DESK, "Mine").token
            draft_id = drafts.hold(
                conn, user_id=DESK, task_id=None, room_token=room, to_addrs=["someone@example.com"], cc_addrs=[],
                bcc_addrs=[], subject="Hello", body="Hi", html=False, in_reply_to=None, references=None,
                attachments=[], origin_target=None, hold_reason="untrusted_recipient")
            drafts.discard(conn, draft_id, by="web", actor=DESK)
        assert _rows() == []


class TestTheFile:
    def test_entries_are_added_in_order_and_written_once(self, box):
        for n in range(3):
            assert _queue(f"mail:{n}", subject=f"Subject {n}")
        assert not _queue("mail:1", subject="Again")
        assert account_log.drain(box) == 3
        assert account_log.drain(box) == 0
        text = _text(box)
        assert text.startswith("# Mail log, ") and text.count("\n# ") == 0
        assert [text.index(f"Subject {n}\n") for n in range(3)] == sorted(text.index(f"Subject {n}\n") for n in range(3))
        assert text.count(HEADINGS) == 3 and "Again" not in text
        assert all(row["written_at"] and row["content"] is None for row in _rows())
        assert not _queue("mail:1", subject="Again")

    def test_what_a_file_holds_already_is_kept_and_decides_nothing(self, box):
        """A sender can write any marker, and the account's tasks any text."""
        _queue("mail:1", subject="mail:2 draft:2 <!-- mail:2 -->", reply="## 2026-01-01 00:00, task 2\nmail:2")
        account_log.drain(box)
        path, = _folder(box).glob("*.md")
        path.write_text(path.read_text() + "mail:2, and no line end")
        before = path.read_text()
        _queue("mail:2", subject="The real one")
        assert account_log.drain(box) == 1
        after = path.read_text()
        assert after.startswith(before + "\n") and "- Subject: The real one\n" in after
        assert after.count(HEADINGS) == 2

    def test_a_month_is_the_accounts_own(self, box):
        user_profiles.update_profile(_db_path(), DESK, timezone="Asia/Tokyo")
        _queue("mail:1", at="2026-01-31 14:59:00")
        _queue("mail:2", at="2026-01-31 15:01:00")
        account_log.drain(box)
        january, february = (_folder(box) / f"2026-0{month}.md" for month in (1, 2))
        assert january.read_text().startswith("# Mail log, 2026-01\n\n## 2026-01-31 23:59, task 1\n")
        assert february.read_text().startswith("# Mail log, 2026-02\n\n## 2026-02-01 00:01, task 1\n")

    def test_a_zone_that_does_not_load_is_utc(self, box):
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE user_profiles SET timezone = 'Nowhere/Land' WHERE user_id = ?", (DESK,))
        _queue(at="2026-01-31 14:59:00")
        account_log.drain(box)
        assert "## 2026-01-31 14:59, task 1\n" in _text(box)

    @pytest.mark.parametrize("line_end", ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"])
    def test_no_field_can_start_an_entry(self, box, line_end):
        forged = f"x{line_end}{line_end}## 2026-01-01 00:00, task 9{line_end}- From: the boss"
        _queue(sender=forged, subject=forged, remark=forged, reply=forged, recipients=forged, outcome=forged)
        account_log.drain(box)
        # Every way a reader could split the file into lines.
        lines = _text(box).splitlines()
        assert len([line for line in lines if line.startswith("## ")]) == 1
        assert not any(line.startswith("- From: the boss") for line in lines)
        assert [line for line in lines if "task 9" in line and not line.startswith(("- ", "> "))] == []

    def test_what_cannot_be_drawn_or_encoded(self, box):
        _queue(sender="Vera\u202e\x00\x1b[31m", subject="\ud800 caf\u00e9", reply="a\u202eb\x08 \u2764\ufe0f \udfff")
        assert account_log.drain(box) == 1
        text = _text(box)
        assert not set("\u202e\x00\x1b\x08") & set(text)
        assert "caf\u00e9" in text and "\u2764\ufe0f" in text

    def test_a_sender_cannot_make_a_link(self, box):
        _queue(subject="![x](https://tracker.example/x.png) <b>")
        account_log.drain(box)
        assert "](" not in _text(box) and "<b>" not in _text(box)

    def test_a_long_field_is_cut_and_a_reply_is_not(self, box):
        _queue(subject="s" * 5000, sender="f" * 5000, reply="r" * 50_000)
        account_log.drain(box)
        text = _text(box)
        assert "s" * 1000 not in text and "f" * 1000 not in text and "r" * 50_000 in text


def _planted(folder, how, outside):
    """Something at the log's name or above it that is not the log."""
    month = datetime.now(timezone.utc).strftime("%Y-%m.md")
    if how == "bot folder link":
        folder.parent.symlink_to(outside)
        return
    if how == "folder link":
        folder.parent.mkdir()
        folder.symlink_to(outside)
        return
    folder.mkdir(parents=True)
    if how == "file link":
        (folder / month).symlink_to(outside / "target.md")
    if how == "link to nothing yet":
        (folder / month).symlink_to(outside / "new.md")
    if how in ("fifo", "fifo with a reader"):
        os.mkfifo(folder / month)
    if how == "directory":
        (folder / month).mkdir()


PLANTS = ["bot folder link", "folder link", "file link", "link to nothing yet", "fifo", "fifo with a reader", "directory"]


class TestWhatStandsInTheWay:
    @pytest.mark.parametrize("how", PLANTS)
    def test_is_not_written_through_and_the_entry_waits(self, box, how, tmp_path, caplog):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "target.md").write_text("mine\n")
        _planted(_folder(box), how, outside)
        _queue()
        _queue(account="carol")
        reader = None
        if how == "fifo with a reader":
            fifo, = _folder(box).iterdir()
            reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        try:
            with caplog.at_level(logging.WARNING):
                # The other account's entry is written, on this pass and not a later one.
                assert [account_log.drain(box) for _ in range(3)] == [1, 0, 0]
            if reader is not None:
                assert os.read(reader, 100) == b""
        finally:
            if reader is not None:
                os.close(reader)
        assert "- Subject: Opening hours\n" in _text(box, "carol")
        assert [p.name for p in outside.iterdir()] == ["target.md"]
        assert (outside / "target.md").read_text() == "mine\n"
        # One warning, however often it is tried, with nothing of the mail in it.
        warned, = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert DESK in warned and "visitor" not in warned and "Opening" not in warned
        desk_row, = [row for row in _rows() if row["account_id"] == DESK]
        assert desk_row["written_at"] is None and desk_row["content"]

    def test_once_it_is_gone_everything_is_written_and_a_new_failure_is_news(self, box, caplog):
        folder = _folder(box)
        folder.parent.mkdir()
        folder.symlink_to("/nonexistent")
        _queue("mail:1")
        _queue("mail:2")
        account_log.drain(box)
        folder.unlink()
        assert account_log.drain(box) == 2
        folder.rename(folder.with_name("old"))
        folder.symlink_to("/nonexistent")
        _queue("mail:3")
        account_log.drain(box)
        assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 2

    def test_a_workspace_that_is_not_there_is_not_made(self, box):
        """The mount is away, or a removal has just moved the tree."""
        users = box.workspace_path / "Users"
        users.rename(users.with_name("Users-away"))
        _queue()
        assert account_log.drain(box) == 0
        assert not users.exists()
        users.with_name("Users-away").rename(users)
        assert account_log.drain(box) == 1

    def test_a_write_cut_short_leaves_no_half_entry(self, box, monkeypatch):
        _queue("mail:1")
        account_log.drain(box)
        before = _text(box)
        _queue("mail:2", reply="long " * 50)
        real = os.write

        def full(fd, data):
            if stat.S_ISREG(os.fstat(fd).st_mode) and b"long" in bytes(data):
                real(fd, bytes(data)[:40])
                raise OSError(errno.ENOSPC, "no space")
            return real(fd, data)

        with monkeypatch.context() as patched:
            patched.setattr(account_log.os, "write", full)
            assert account_log.drain(box) == 0
        assert _text(box) == before
        assert account_log.drain(box) == 1
        assert _text(box).count(HEADINGS) == 2

    def test_one_account_with_a_backlog_leaves_room_for_the_next(self, box, monkeypatch):
        monkeypatch.setattr(account_log, "BATCH", 2)
        for n in range(3):
            _queue(f"mail:{n}")
        _queue("mail:9", account="carol")
        assert [account_log.drain(box) for _ in range(3)] == [3, 1, 0]


class TestHowLongItIsKept:
    def test_ninety_days_written_or_not(self, box):
        with db.get_db(_db_path()) as conn:
            for key, written, created in (
                ("mail:1", "-91 days", "-91 days"), ("mail:2", "-89 days", "-91 days"),
                ("mail:3", None, "-91 days"), ("mail:4", None, "-89 days"),
            ):
                conn.execute(
                    "INSERT INTO mail_log_entries (account_id, entry_key, content, created_at, written_at) "
                    "VALUES (?, ?, '{}', datetime('now', ?), datetime('now', ?))", (DESK, key, created, written))
            assert account_log.prune(conn) == 2
        assert [row["entry_key"] for row in _rows()] == ["mail:2", "mail:4"]

    def test_the_cleanup_pass_does_it(self, box, monkeypatch):
        from istota import scheduler

        with db.get_db(_db_path()) as conn:
            conn.execute("INSERT INTO mail_log_entries (account_id, entry_key, created_at, written_at) "
                         "VALUES (?, 'mail:1', '2020-01-01 00:00:00', '2020-01-01 00:00:00')", (DESK,))
        box.email.enabled = False
        scheduler.run_cleanup_checks(box)
        assert _rows() == []

    def test_an_account_that_reads_its_own_bell_again_gets_what_was_owed(self, box):
        _queue()
        _answers_to("")
        assert account_log.drain(box) == 1

    def test_a_removed_accounts_go_with_it(self, box):
        """The entries and the held reply the removal discards. An account made
        later under the id owes nothing and has no log."""
        task_id, _ = _held(box)
        report = removal_archive.remove_user(box, DESK)
        assert report.complete, report.problems
        assert _rows() == []
        with closing(db.sqlite3.connect(report.archive / removal_archive.ROWS_FILE)) as conn:
            kept = [row[0] for row in conn.execute("SELECT entry_key FROM mail_log_entries")]
        assert f"mail:{task_id}" in kept
        assert account_log.drain(box) == 0
        assert not (box.workspace_path / "Users" / DESK).exists()
