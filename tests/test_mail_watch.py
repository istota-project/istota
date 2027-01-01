"""`email watch`: the next new message in a connected account since a job's cursor.

Driven through the CLI's own `main`, with the real skill proxy answering on the
private credential channel and only Gmail (an `httpx.MockTransport`) or the IMAP
connection faked. What matters: it runs only as a scheduled job's precheck; it
reads the cursor from the reserved `_email_watch` namespace and never writes it;
a first run, an expired Gmail history and a changed UIDVALIDITY report nothing
and move the cursor to now; it stops at the first message the filters match,
with the cursor just past it and `more` when the range went further; the user's
own and the bot's mail is never a trigger; and the exit code is 0 for a match,
1 for nothing new and 2 for anything else.
"""

from __future__ import annotations

import base64
import json
import socket
import sqlite3
import threading
from unittest.mock import MagicMock

import httpx
import pytest

from istota import db
from istota.config import Config, GoogleWorkspaceConfig, UserConfig
from istota.config import EmailConfig as AppEmailConfig
from istota.mail import accounts, gmail_api, watch
from istota.mail.gmail_api import GmailError
from istota.sandbox.kv_namespaces import is_reserved_namespace
from istota.sandbox.skill_proxy import SkillProxy
from istota.skills import email as email_skill

from tests.support.gmail_headers import gmail_block, received_by_gmail

GMAIL_TOKEN = "ya29.alice-watch-token"
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
WORK_SECRET = "work-imap-pass-91c3"


def _job(conn, user_id: str, name: str) -> int:
    return conn.execute(
        "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) "
        "VALUES (?, ?, '*/5 * * * *', 'Answer enquiries')",
        (user_id, name),
    ).lastrowid


def _task(conn, user_id: str, job_id: int | None, *, phase: str = "precheck",
          status: str = "running") -> int:
    task_id = db.create_task(
        conn, user_id=user_id, prompt="", source_type="scheduled",
        scheduled_job_id=job_id, queue="background",
    )
    conn.execute("UPDATE tasks SET job_phase = ?, status = ? WHERE id = ?",
                 (phase, status, task_id))
    return task_id


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        job = _job(conn, "alice", "enquiries")
        bobs_job = _job(conn, "bob", "bobs")
        precheck = _task(conn, "alice", job)
        work, _ = accounts.ensure_account(
            conn, "alice", slug="work", label="Work", imap_host="imap.work.example",
            imap_username="alice@work.example", from_address="alice@work.example",
        )
        conn.commit()
        accounts.set_password(conn, "alice", work.id, "imap", WORK_SECRET)
        conn.commit()
    config = Config(db_path=path)
    config.email = AppEmailConfig(enabled=True, bot_email="bot@bot.example")
    config.users = {"alice": UserConfig(email_addresses=["alice@home.example"])}
    config.google_workspace = GoogleWorkspaceConfig(
        enabled=True, client_id="id", client_secret="secret", scopes=[GMAIL_MODIFY],
    )
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: config)
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setenv("ISTOTA_TASK_ID", str(precheck))
    monkeypatch.delenv("ISTOTA_CRED_FD", raising=False)
    monkeypatch.delenv("ISTOTA_TURN_AUTHOR", raising=False)
    for name in ("SMTP_HOST", "IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD", "SMTP_FROM"):
        monkeypatch.delenv(name, raising=False)
    return {"path": path, "config": config, "job": job, "bobs_job": bobs_job,
            "task": precheck}


@pytest.fixture
def channel(store, tmp_path, monkeypatch):
    """The email skill's private credential channel, answered by a real proxy."""
    proxy = SkillProxy(tmp_path / "proxy.sock", {}, {}, config=store["config"],
                       user_id="alice", task_id=store["task"])
    client, server = socket.socketpair()
    worker = threading.Thread(target=proxy._serve_credential_channel, args=(server,),
                              kwargs={"skill": "email"})
    worker.start()
    monkeypatch.setenv("ISTOTA_CRED_FD", str(client.fileno()))
    yield proxy
    client.close()
    worker.join(3)
    server.close()
    assert not worker.is_alive()


def _set_cursor(store, account: str, value: str, *, job: int | None = None) -> None:
    with db.get_db(store["path"]) as conn:
        db.kv_set(conn, "alice", watch.NAMESPACE,
                  watch.cursor_key(job or store["job"], account), value)
        conn.commit()


def _stored_cursor(store, account: str) -> str | None:
    with db.get_db(store["path"]) as conn:
        row = db.kv_get(conn, "alice", watch.NAMESPACE, watch.cursor_key(store["job"], account))
    return row["value"] if row else None


def run(capsys, *argv):
    """`email <argv>` through the CLI's `main`: ``(exit_code, envelope)``."""
    code = 0
    try:
        email_skill.main(list(argv))
    except SystemExit as exc:
        code = exc.code or 0
    return code, json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _gmail_message(mid, *, thread=None, sender="Dana Example <dana@example.org>",
                   to="enquiries+flat@example.com", cc="", subject="Is the flat free?",
                   labels=("INBOX", "UNREAD"), body="When can I view it?"):
    headers = [
        {"name": "From", "value": sender},
        {"name": "To", "value": to},
        {"name": "Subject", "value": subject},
        {"name": "Date", "value": "Mon, 01 Jun 2026 00:00:00 +0000"},
    ]
    if cc:
        headers.append({"name": "Cc", "value": cc})
    return {
        "id": mid, "threadId": thread or f"{mid}t", "labelIds": list(labels),
        "payload": {
            "mimeType": "multipart/mixed", "filename": "", "headers": headers,
            "parts": [
                {"mimeType": "text/plain", "filename": "",
                 "body": {"size": len(body), "data": _b64(body.encode())}},
                {"mimeType": "application/pdf", "filename": "floorplan.pdf",
                 "body": {"size": 2048, "attachmentId": "ANGjdJ8-plan"}},
            ],
        },
    }


def _record(record_id: str, *mids: str) -> dict:
    return {"id": record_id, "messagesAdded": [
        {"message": {"id": mid, "threadId": f"{mid}t", "labelIds": ["INBOX"]}}
        for mid in mids
    ]}


@pytest.fixture
def gmail(store, channel, monkeypatch):
    """Gmail on an `httpx.MockTransport`, with history pages and a profile."""
    with db.get_db(store["path"]) as conn:
        conn.execute(
            "INSERT INTO google_oauth_tokens (user_id, access_token, refresh_token, "
            "token_expiry, scopes) VALUES (?, ?, ?, ?, ?)",
            ("alice", b"x", b"x", "2099-01-01T00:00:00", json.dumps([GMAIL_MODIFY])),
        )
        conn.commit()
    minted: list[str] = []

    def access_token_for(conn, cfg, user_id):
        minted.append(user_id)
        return GMAIL_TOKEN

    monkeypatch.setattr("istota.credentials.google_tokens.access_token_for", access_token_for)
    state = {
        "now": "500", "pages": [{"history": []}], "messages": {},
        "history_status": None, "status": None, "sent": set(),
    }
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path.removeprefix("/gmail/v1/users/me/")
        if state["status"]:
            return httpx.Response(state["status"], text="detail for alice@gmail.example")
        if path == "profile":
            return httpx.Response(200, json={"emailAddress": "alice@gmail.example",
                                             "historyId": state["now"]})
        if path == "labels":
            return httpx.Response(200, json={"labels": [
                {"id": "INBOX", "name": "INBOX", "type": "system"},
                {"id": "Label_7", "name": "Flat", "type": "user"},
            ]})
        if path == "messages":
            # Gmail's search for a sent mail by its Message-ID.
            sent, _, wanted = request.url.params["q"].partition(" rfc822msgid:")
            found = sent == "in:sent" and wanted in state["sent"]
            return httpx.Response(200, json={"messages": [{"id": "18f0"}]} if found else {})
        if path == "history":
            if state["history_status"]:
                return httpx.Response(state["history_status"], json={})
            index = int(request.url.params.get("pageToken") or 0)
            page = dict(state["pages"][index])
            # As Gmail answers: only the records after startHistoryId.
            start = int(request.url.params["startHistoryId"])
            page["history"] = [r for r in page.get("history", []) if int(r["id"]) > start]
            page.setdefault("historyId", state["now"])
            if index + 1 < len(state["pages"]):
                page["nextPageToken"] = str(index + 1)
            return httpx.Response(200, json=page)
        parts = path.split("/")
        if parts[0] == "messages" and len(parts) == 2:
            message = state["messages"].get(parts[1])
            if message is None:
                return httpx.Response(404, json={})
            if request.url.params.get("format") == "metadata":
                wanted = {h.lower() for h in request.url.params.get_list("metadataHeaders")}
                headers = [h for h in message["payload"]["headers"]
                           if h["name"].lower() in wanted]
                return httpx.Response(200, json={
                    "id": message["id"], "threadId": message["threadId"],
                    "labelIds": message["labelIds"], "payload": {"headers": headers},
                })
            return httpx.Response(200, json=message)
        return httpx.Response(500)

    monkeypatch.setattr(gmail_api, "new_client",
                        lambda: httpx.Client(transport=httpx.MockTransport(handler)))

    def add(*messages):
        for message in messages:
            state["messages"][message["id"]] = message

    return {"state": state, "calls": calls, "minted": minted, "add": add}


def _paths(calls) -> list[str]:
    return [request.url.path.removeprefix("/gmail/v1/users/me/") for request in calls]


def _gmail_watch(capsys, *extra):
    code, out = run(capsys, "watch", "--account", "gmail", *extra)
    assert GMAIL_TOKEN not in json.dumps(out)
    return code, out


class TestTheCursor:
    def test_the_key_is_the_jobs_and_the_accounts(self):
        assert watch.cursor_key(7, "gmail") == "job:7:gmail"
        assert watch.cursor_key(12, "work") == "job:12:work"

    def test_the_namespace_is_one_the_model_cannot_touch(self):
        assert watch.NAMESPACE == "_email_watch"
        assert is_reserved_namespace(watch.NAMESPACE)


class TestGmailFirstRun:
    def test_no_cursor_reports_nothing_and_starts_from_now(self, store, gmail, capsys):
        gmail["add"](_gmail_message("18a1"))
        code, out = _gmail_watch(capsys)
        assert code == 1, out
        assert out["status"] == "none"
        assert out["cursor"] == "500" and out["more"] is False
        assert out["reset"] == "first_run"
        assert "history" not in _paths(gmail["calls"])

    def test_it_never_writes_the_cursor(self, store, gmail, capsys):
        _gmail_watch(capsys)
        assert _stored_cursor(store, "gmail") is None
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1")]}]
        gmail["add"](_gmail_message("18a1"))
        code, out = _gmail_watch(capsys)
        assert code == 0 and out["cursor"] == "101"
        assert _stored_cursor(store, "gmail") == "100"


class TestGmailNewMail:
    def test_a_new_message_is_the_trigger(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1")]}]
        gmail["add"](_gmail_message("18a1", thread="18a0", cc="erin@example.net"))
        code, out = _gmail_watch(capsys)
        assert code == 0, out
        assert out["status"] == "new" and out["account"] == "gmail"
        assert out["trigger"] == {"kind": "gmail", "account": "gmail",
                                  "thread_id": "18a0", "message_id": "18a1"}
        assert out["cursor"] == "101" and out["more"] is False
        message = out["message"]
        assert message["id"] == "18a1"
        assert message["from"] == "dana@example.org"
        assert message["to"] == ["enquiries+flat@example.com"]
        assert message["cc"] == ["erin@example.net"]
        assert message["subject"] == "Is the flat free?"
        assert message["date"] == "Mon, 01 Jun 2026 00:00:00 +0000"
        assert message["attachments"] == [
            {"filename": "floorplan.pdf", "size": 2048, "content_type": "application/pdf"},
        ]
        assert "When can I view it?" in message["body"]
        assert message["body"].startswith("[UNTRUSTED EMAIL CONTENT")

    def test_history_is_read_from_the_cursor_on_the_inbox_label(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        _gmail_watch(capsys)
        [history] = [c for c in gmail["calls"] if c.url.path.endswith("/history")]
        assert history.url.params["startHistoryId"] == "100"
        assert history.url.params.get_list("historyTypes") == ["messageAdded"]
        assert history.url.params["labelId"] == "INBOX"
        assert history.headers["authorization"] == f"Bearer {GMAIL_TOKEN}"

    def test_folder_is_a_label_name(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        _gmail_watch(capsys, "--folder", "Flat")
        [history] = [c for c in gmail["calls"] if c.url.path.endswith("/history")]
        assert history.url.params["labelId"] == "Label_7"

    def test_nothing_new_moves_the_cursor_to_now(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        code, out = _gmail_watch(capsys)
        assert code == 1, out
        assert out == {"status": "none", "account": "gmail", "cursor": "500", "more": False}

    def test_sent_and_own_and_the_bots_mail_are_skipped(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [
            _record("101", "18a1"), _record("102", "18a2"),
            _record("103", "18a3"), _record("104", "18a4"),
        ]}]
        gmail["add"](
            _gmail_message("18a1", labels=("INBOX", "SENT")),
            _gmail_message("18a2", sender="Istota <bot+alice@bot.example>"),
            _gmail_message("18a3", sender="alice@home.example"),
            _gmail_message("18a4"),
        )
        code, out = _gmail_watch(capsys)
        assert code == 0, out
        assert out["trigger"]["message_id"] == "18a4"
        assert out["cursor"] == "104" and out["more"] is False

    def test_a_message_gone_before_it_is_read_is_passed_over(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1"), _record("102", "18a2")]}]
        gmail["add"](_gmail_message("18a2"))
        code, out = _gmail_watch(capsys)
        assert code == 0 and out["trigger"]["message_id"] == "18a2"

    def test_the_body_is_capped_as_the_bot_mailbox_caps_it(self, store, gmail, capsys):
        store["config"].scheduler.email_max_body_chars = 40
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1")]}]
        gmail["add"](_gmail_message("18a1", body="x" * 500))
        code, out = _gmail_watch(capsys)
        assert code == 0
        assert "x" * 41 not in out["message"]["body"]
        assert "truncated at 40 characters" in out["message"]["body"]


class TestWhetherGmailVerifiedTheSender:
    """The trigger is reported whoever wrote it, marked with what Gmail's own
    check said of the `From` it carries (#1378)."""

    def _watched(self, store, gmail, capsys, message):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1")]}]
        gmail["add"](message)
        code, out = _gmail_watch(capsys)
        assert code == 0, out
        return out["message"]

    def test_a_pass_for_the_from_domain_is_verified(self, store, gmail, capsys):
        message = received_by_gmail(_gmail_message("18a1"))
        assert self._watched(store, gmail, capsys, message)["sender_verified"] is True

    def test_a_sender_written_stamp_is_not(self, store, gmail, capsys):
        message = _gmail_message("18a1")
        message["payload"]["headers"].insert(0, gmail_block("example.org")[-1])
        assert self._watched(store, gmail, capsys, message)["sender_verified"] is False


class TestGmailOneTrigger:
    def test_it_stops_at_the_first_match_and_says_there_is_more(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1"), _record("102", "18a2")]}]
        gmail["add"](_gmail_message("18a1"), _gmail_message("18a2"))
        code, out = _gmail_watch(capsys)
        assert code == 0
        assert out["trigger"]["message_id"] == "18a1"
        assert out["cursor"] == "101" and out["more"] is True
        assert "messages/18a2" not in _paths(gmail["calls"])

    def test_the_next_run_from_that_cursor_reports_the_next(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "101")
        gmail["state"]["pages"] = [{"history": [_record("102", "18a2")]}]
        gmail["add"](_gmail_message("18a2"))
        code, out = _gmail_watch(capsys)
        assert out["trigger"]["message_id"] == "18a2" and out["more"] is False

    def test_it_pages_until_a_match(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [
            {"history": [_record("101", "18a1")]},
            {"history": [_record("102", "18a2")]},
            {"history": [_record("103", "18a3")]},
        ]
        gmail["add"](_gmail_message("18a1", subject="Newsletter"),
                     _gmail_message("18a2"), _gmail_message("18a3"))
        code, out = _gmail_watch(capsys, "--subject", "flat")
        assert code == 0
        assert out["trigger"]["message_id"] == "18a2"
        assert out["cursor"] == "102" and out["more"] is True
        tokens = [c.url.params.get("pageToken") for c in gmail["calls"]
                  if c.url.path.endswith("/history")]
        assert tokens == [None, "1"]

    def test_a_later_match_in_a_long_page_is_more(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1")]},
                                   {"history": [_record("102", "18a2")]}]
        gmail["add"](_gmail_message("18a1"), _gmail_message("18a2"))
        code, out = _gmail_watch(capsys)
        assert out["cursor"] == "101" and out["more"] is True


class TestGmailOneRecordManyMessages:
    """A history record can add several messages. The cursor resumes inside
    it, so each matching one triggers once, in order, and none is lost."""

    def _drain(self, store, capsys, *argv, limit=5):
        """Run the precheck as the scheduler would, writing each next cursor."""
        triggers = []
        for _ in range(limit):
            code, out = _gmail_watch(capsys, *argv)
            if code == 1:
                return triggers, out
            assert code == 0, out
            triggers.append(out["trigger"]["message_id"])
            _set_cursor(store, "gmail", out["cursor"])
        raise AssertionError(f"still reporting after {limit} runs: {triggers}")

    def test_two_matches_in_one_record_trigger_in_order_then_nothing(
        self, store, gmail, capsys,
    ):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1", "18a2")]}]
        gmail["add"](_gmail_message("18a1"), _gmail_message("18a2"))
        code, out = _gmail_watch(capsys)
        assert code == 0 and out["trigger"]["message_id"] == "18a1"
        assert out["more"] is True
        _set_cursor(store, "gmail", out["cursor"])
        triggers, last = self._drain(store, capsys)
        assert triggers == ["18a2"]
        assert last["status"] == "none" and last["cursor"] == "500"

    def test_a_skipped_message_between_two_matches_in_a_record(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [
            _record("101", "18a0"), _record("102", "18a1", "18a2", "18a3"), _record("103", "18a4"),
        ]}]
        gmail["add"](
            _gmail_message("18a0", subject="Newsletter"), _gmail_message("18a1"),
            _gmail_message("18a2", subject="Newsletter"), _gmail_message("18a3"),
            _gmail_message("18a4"),
        )
        triggers, last = self._drain(store, capsys, "--subject", "flat")
        assert triggers == ["18a1", "18a3", "18a4"]
        assert last["cursor"] == "500"

    def test_the_last_message_of_a_record_leaves_a_plain_history_id(
        self, store, gmail, capsys,
    ):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1", "18a2")]}]
        gmail["add"](_gmail_message("18a1", subject="Newsletter"), _gmail_message("18a2"))
        code, out = _gmail_watch(capsys, "--subject", "flat")
        assert out["trigger"]["message_id"] == "18a2"
        assert out["cursor"] == "101" and out["more"] is False

    def test_a_plain_history_id_cursor_still_reads(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "101")
        gmail["state"]["pages"] = [{"history": [_record("102", "18a2")]}]
        gmail["add"](_gmail_message("18a2"))
        code, out = _gmail_watch(capsys)
        assert code == 0 and out["trigger"]["message_id"] == "18a2"

    @pytest.mark.parametrize("cursor", ["100+", "100+18a1,", "100+18a/1", "x+18a1"])
    def test_a_malformed_resume_cursor_resets(self, store, gmail, capsys, cursor):
        _set_cursor(store, "gmail", cursor)
        code, out = _gmail_watch(capsys)
        assert code == 1 and out["reset"] == "unreadable_cursor"


class TestGmailExpiredHistory:
    def test_a_404_resets_to_now_and_reports_nothing(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["history_status"] = 404
        code, out = _gmail_watch(capsys)
        assert code == 1, out
        assert out["status"] == "none" and out["cursor"] == "500"
        assert out["reset"] == "expired" and out["more"] is False

    def test_a_cursor_that_is_not_a_history_id_resets(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "9:51")
        code, out = _gmail_watch(capsys)
        assert code == 1 and out["cursor"] == "500" and out["reset"] == "unreadable_cursor"
        assert "history" not in _paths(gmail["calls"])

    def test_any_other_failure_is_an_error(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["history_status"] = 500
        code, out = _gmail_watch(capsys)
        assert code == 2
        assert out["status"] == "error" and out["reason"] == "gmail_unavailable"
        assert "alice@gmail.example" not in json.dumps(out)


class TestFilters:
    def _three(self, gmail):
        gmail["state"]["pages"] = [{"history": [
            _record("101", "18a1"), _record("102", "18a2"), _record("103", "18a3"),
        ]}]
        gmail["add"](
            _gmail_message("18a1", sender="news@shop.example", to="alice@gmail.example",
                           subject="Sale"),
            _gmail_message("18a2", sender="Dana <dana@example.org>",
                           to="alice@gmail.example", subject="Lunch"),
            _gmail_message("18a3", sender="Erin <erin@example.net>",
                           to="Enquiries <Enquiries+Flat@Example.com>",
                           subject="Re: The FLAT on Elm St"),
        )

    @pytest.mark.parametrize("argv, expected", [
        ((), "18a1"),
        (("--from", "*@example.net"), "18a3"),
        (("--from", "nobody@*", "--from", "dana@*"), "18a2"),
        (("--to", "enquiries+*@example.com"), "18a3"),
        (("--subject", "flat"), "18a3"),
        (("--from", "*@example.org", "--subject", "lunch"), "18a2"),
    ])
    def test_filters_pick_the_trigger(self, store, gmail, capsys, argv, expected):
        _set_cursor(store, "gmail", "100")
        self._three(gmail)
        code, out = _gmail_watch(capsys, *argv)
        assert code == 0, out
        assert out["trigger"]["message_id"] == expected

    def test_across_flags_every_filter_must_match(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        self._three(gmail)
        code, out = _gmail_watch(capsys, "--from", "*@example.org", "--subject", "flat")
        assert code == 1
        assert out["status"] == "none" and out["cursor"] == "500"

    def test_to_matches_cc_too(self, store, gmail, capsys):
        _set_cursor(store, "gmail", "100")
        gmail["state"]["pages"] = [{"history": [_record("101", "18a1")]}]
        gmail["add"](_gmail_message("18a1", to="alice@gmail.example",
                                    cc="enquiries+flat@example.com"))
        code, out = _gmail_watch(capsys, "--to", "enquiries+*@example.com")
        assert code == 0

    def test_a_control_character_in_a_filter_is_refused(self, store, gmail, capsys):
        code, out = _gmail_watch(capsys, "--subject", "flat\r\nx")
        assert code == 2 and out["status"] == "error"
        assert gmail["calls"] == [] and gmail["minted"] == []


class TestOnlyAsAPrecheck:
    def _refused(self, capsys, gmail):
        code, out = _gmail_watch(capsys)
        assert code == 2, out
        assert out["reason"] == "watch_needs_job"
        assert gmail["calls"] == [] and gmail["minted"] == []

    def test_no_task_is_refused(self, store, gmail, capsys, monkeypatch):
        monkeypatch.delenv("ISTOTA_TASK_ID")
        self._refused(capsys, gmail)

    def test_a_chat_turn_is_refused(self, store, gmail, capsys, monkeypatch):
        with db.get_db(store["path"]) as conn:
            task = db.create_task(conn, user_id="alice", prompt="watch my mail",
                                  source_type="talk")
            conn.commit()
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task))
        self._refused(capsys, gmail)

    def test_the_jobs_prompt_task_is_refused(self, store, gmail, capsys, monkeypatch):
        with db.get_db(store["path"]) as conn:
            task = _task(conn, "alice", store["job"], phase="")
            conn.commit()
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task))
        self._refused(capsys, gmail)

    def test_a_precheck_that_is_not_running_is_refused(self, store, gmail, capsys, monkeypatch):
        with db.get_db(store["path"]) as conn:
            task = _task(conn, "alice", store["job"], status="completed")
            conn.commit()
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task))
        self._refused(capsys, gmail)

    def test_another_users_precheck_is_refused(self, store, gmail, capsys, monkeypatch):
        with db.get_db(store["path"]) as conn:
            task = _task(conn, "bob", store["bobs_job"])
            conn.commit()
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task))
        self._refused(capsys, gmail)

    def test_a_precheck_naming_another_users_job_is_refused(
        self, store, gmail, capsys, monkeypatch,
    ):
        with db.get_db(store["path"]) as conn:
            task = _task(conn, "alice", store["bobs_job"])
            conn.commit()
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task))
        self._refused(capsys, gmail)

    def test_a_database_without_the_phase_column_has_no_precheck(self, tmp_path):
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, user_id TEXT, "
                     "status TEXT, scheduled_job_id INTEGER)")
        conn.execute("INSERT INTO tasks VALUES (1, 'alice', 'running', 3)")
        assert watch.precheck_job_id(conn, 1, "alice") is None

    def test_each_job_reads_its_own_cursor(self, store, gmail, capsys, monkeypatch):
        with db.get_db(store["path"]) as conn:
            other = _job(conn, "alice", "other")
            task = _task(conn, "alice", other)
            conn.commit()
        _set_cursor(store, "gmail", "100")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task))
        code, out = _gmail_watch(capsys)
        assert out["reset"] == "first_run"


class TestNotTheBotMailbox:
    @pytest.mark.parametrize("slug", ["bot"])
    def test_the_bot_mailbox_is_refused(self, store, capsys, slug):
        code, out = run(capsys, "watch", "--account", slug)
        assert code == 2
        assert out["reason"] == "watch_not_for_bot"

    def test_an_account_is_required(self, store, capsys):
        with pytest.raises(SystemExit) as raised:
            email_skill.main(["watch"])
        assert raised.value.code == 2


class TestHistoryList:
    @pytest.fixture
    def requests(self, monkeypatch):
        calls: list[httpx.Request] = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"historyId": "9"})

        monkeypatch.setattr(gmail_api, "new_client",
                            lambda: httpx.Client(transport=httpx.MockTransport(handler)))
        return calls

    def test_the_request(self, requests):
        answer = gmail_api.history_list("tok", "123", label_id="INBOX", page_token="abc")
        assert answer == {"historyId": "9"}
        [request] = requests
        assert request.url.path == "/gmail/v1/users/me/history"
        assert request.url.params["startHistoryId"] == "123"
        assert request.url.params.get_list("historyTypes") == ["messageAdded"]
        assert request.url.params["labelId"] == "INBOX"
        assert request.url.params["pageToken"] == "abc"

    @pytest.mark.parametrize("start", ["", "12a", "1/../2", "-1"])
    def test_a_history_id_that_is_not_one_sends_nothing(self, requests, start):
        with pytest.raises(GmailError):
            gmail_api.history_list("tok", start)
        assert requests == []

    def test_a_label_that_is_not_one_sends_nothing(self, requests):
        with pytest.raises(GmailError):
            gmail_api.history_list("tok", "123", label_id="INBOX&x=1")
        assert requests == []


# ---------------------------------------------------------------------------
# IMAP
# ---------------------------------------------------------------------------


def _imap_message(uid, *, sender="dana@example.org", to=("enquiries@work.example",),
                  subject="Is the flat free?", text="When can I view it?"):
    msg = MagicMock()
    msg.uid = str(uid)
    msg.subject = subject
    msg.from_ = sender
    msg.to = to
    msg.cc = ()
    msg.date_str = "Mon, 01 Jun 2026 00:00:00 +0000"
    msg.text = text
    msg.html = ""
    msg.flags = []
    msg.attachments = []
    msg.headers = {}
    msg.from_values = None
    msg.to_values = ()
    msg.cc_values = ()
    msg.obj = None
    return msg


@pytest.fixture
def imap(store, channel, monkeypatch):
    """One fake mailbox: `uids` answers a UID range, `fetch` the UIDs it names."""
    state = {"uidvalidity": 9, "uidnext": 51, "messages": {}, "fetches": [], "searches": [],
             "unparsed": {"headers": set(), "full": set()}}
    mailbox = MagicMock()
    mailbox.__enter__ = MagicMock(return_value=mailbox)
    mailbox.__exit__ = MagicMock(return_value=False)

    def untagged():
        return {"UIDVALIDITY": [str(state["uidvalidity"]).encode()],
                "UIDNEXT": [str(state["uidnext"]).encode()]}

    type(mailbox.client).untagged_responses = property(lambda self: untagged())

    def uids(criteria, *args, **kwargs):
        text = str(criteria)
        state["searches"].append(text)
        start = int(text.split("UID ", 1)[1].split(":", 1)[0])
        found = sorted(u for u in state["messages"] if u >= start)
        # RFC 3501: `n:*` always includes the highest UID, even below n.
        if not found and state["messages"]:
            found = [max(state["messages"])]
        return [str(u) for u in found]

    def fetch(criteria, **kwargs):
        text = str(criteria)
        state["fetches"].append((text, kwargs))
        wanted = [int(u) for u in text.split("UID ", 1)[1].strip(")").split(",")]
        # What imap-tools' fetch hands back, through the skill's tolerant class,
        # for a message it could not parse.
        broken = state["unparsed"]["headers" if kwargs.get("headers_only") else "full"]
        return [
            email_skill._UnparsedMessage([(f"{u} (UID {u} FLAGS ())".encode(), b"")],
                                         ValueError("a parse failure"))
            if u in broken else state["messages"][u]
            for u in wanted if u in state["messages"]
        ]

    mailbox.uids.side_effect = uids
    mailbox.fetch.side_effect = fetch
    calls = []

    def open_imap(config, **kwargs):
        calls.append(config)
        return mailbox

    monkeypatch.setattr("istota.mail.connect.open_imap", open_imap)

    def add(*messages):
        for message in messages:
            state["messages"][int(message.uid)] = message

    return {"state": state, "mailbox": mailbox, "calls": calls, "add": add}


def _imap_watch(capsys, *extra):
    code, out = run(capsys, "watch", "--account", "work", *extra)
    assert WORK_SECRET not in json.dumps(out)
    return code, out


class TestImap:
    def test_first_run_starts_from_now(self, store, imap, capsys):
        imap["add"](_imap_message(50))
        code, out = _imap_watch(capsys)
        assert code == 1, out
        assert out["status"] == "none" and out["cursor"] == "9:51"
        assert out["reset"] == "first_run"
        assert imap["state"]["fetches"] == []

    def test_a_new_message_is_the_trigger(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(50), _imap_message(51, sender="alice@work.example"),
                    _imap_message(52))
        code, out = _imap_watch(capsys)
        assert code == 0, out
        assert out["trigger"] == {"kind": "imap", "account": "work", "folder": "INBOX",
                                  "uidvalidity": 9, "uid": 52}
        assert out["cursor"] == "9:53" and out["more"] is False
        assert out["message"]["id"] == "52"
        assert out["message"]["from"] == "dana@example.org"
        assert "When can I view it?" in out["message"]["body"]
        # No server is known to be the one that stamped an IMAP account's mail.
        assert "sender_verified" not in out["message"]
        # Headers first, and never marking anything read.
        headers_fetch = imap["state"]["fetches"][0]
        assert headers_fetch[1].get("headers_only") is True
        assert all(kwargs.get("mark_seen") is False for _, kwargs in imap["state"]["fetches"])
        assert _stored_cursor(store, "work") == "9:51"

    def test_a_read_account_is_examined(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        _imap_watch(capsys)
        imap["mailbox"].folder.set.assert_called_with("INBOX", readonly=True)

    def test_one_trigger_and_more(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(51), _imap_message(52))
        code, out = _imap_watch(capsys)
        assert out["trigger"]["uid"] == 51
        assert out["cursor"] == "9:52" and out["more"] is True

    def test_caught_up_keeps_the_cursor(self, store, imap, capsys):
        # `51:*` answers the highest UID, 50, which is not new.
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(50))
        code, out = _imap_watch(capsys)
        assert code == 1
        assert out["cursor"] == "9:51" and out["more"] is False

    def test_nothing_matching_moves_past_what_was_seen(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(51, subject="Lunch"), _imap_message(52, subject="Sale"))
        code, out = _imap_watch(capsys, "--subject", "flat")
        assert code == 1
        assert out["cursor"] == "9:53"

    def test_a_changed_uidvalidity_resets(self, store, imap, capsys):
        _set_cursor(store, "work", "8:40")
        imap["add"](_imap_message(52))
        code, out = _imap_watch(capsys)
        assert code == 1
        assert out["cursor"] == "9:51" and out["reset"] == "uidvalidity"
        assert imap["state"]["fetches"] == []

    def test_the_bots_and_the_users_own_addresses_are_skipped(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(51, sender="bot@bot.example"),
                    _imap_message(52, sender="ALICE@home.example"))
        code, out = _imap_watch(capsys)
        assert code == 1 and out["cursor"] == "9:53"

    def test_to_filters_over_folded_addresses(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(51), _imap_message(52, to=("Enquiries+Flat@Work.Example",)))
        code, out = _imap_watch(capsys, "--to", "enquiries+*@work.example")
        assert out["trigger"]["uid"] == 52


class TestImapUnreadable:
    """A message imap-tools cannot parse is reported with a fixed body, so it is
    neither skipped for good nor left to hold the job at its UID."""

    def test_an_unreadable_body_is_reported_with_its_headers(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(52), _imap_message(53))
        imap["state"]["unparsed"]["full"].add(52)
        code, out = _imap_watch(capsys)
        assert code == 0, out
        assert out["trigger"]["uid"] == 52
        assert out["cursor"] == "9:53" and out["more"] is True
        assert out["message"]["from"] == "dana@example.org"
        assert out["message"]["subject"] == "Is the flat free?"
        assert email_skill.UNREADABLE_BODY in out["message"]["body"]
        assert "When can I view it?" not in out["message"]["body"]

    def test_a_message_with_nothing_readable_is_reported_past_the_filters(
        self, store, imap, capsys,
    ):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(52, subject="Lunch"))
        imap["state"]["unparsed"]["headers"].add(52)
        imap["state"]["unparsed"]["full"].add(52)
        code, out = _imap_watch(capsys, "--subject", "flat")
        assert code == 0, out
        assert out["trigger"]["uid"] == 52 and out["cursor"] == "9:53"
        assert out["message"]["from"] == ""
        assert email_skill.UNREADABLE_BODY in out["message"]["body"]

    def test_one_unreadable_header_keeps_the_others(self, store, imap, capsys):
        from unittest.mock import PropertyMock

        _set_cursor(store, "work", "9:51")
        message = _imap_message(52)
        type(message).subject = PropertyMock(side_effect=UnicodeDecodeError(
            "utf-8", b"\xff", 0, 1, "invalid start byte"))
        imap["add"](message)
        code, out = _imap_watch(capsys)
        assert code == 0, out
        assert out["trigger"]["uid"] == 52
        assert out["message"]["from"] == "dana@example.org"
        assert out["message"]["subject"] == ""
        assert email_skill.UNREADABLE_BODY in out["message"]["body"]

    def test_control_the_users_own_unreadable_mail_is_still_skipped(self, store, imap, capsys):
        _set_cursor(store, "work", "9:51")
        imap["add"](_imap_message(52, sender="alice@work.example"))
        imap["state"]["unparsed"]["full"].add(52)
        code, out = _imap_watch(capsys)
        assert code == 1 and out["cursor"] == "9:53"


class TestTheCursorIsForgottenOnReEnable:
    """A job switched back on, or let out of a suspension, starts as a first run:
    a cursor left from before would have it answer the whole backlog. A deleted
    job leaves none behind. Every verb reaches `watch.forget_job_cursors`."""

    @pytest.fixture
    def setup(self, tmp_path):
        path = tmp_path / "jobs.db"
        db.init_db(path)
        config = Config(db_path=path, workspace_path=tmp_path / "mount",
                        users={"alice": UserConfig()})
        (tmp_path / "mount").mkdir()
        with db.get_db(path) as conn:
            job = _job(conn, "alice", "enquiries")
            other = _job(conn, "alice", "other")
            for job_id in (job, other):
                for slug in ("work", "gmail"):
                    db.kv_set(conn, "alice", watch.NAMESPACE, watch.cursor_key(job_id, slug), "7:43")
            db.kv_set(conn, "alice", "notes", watch.cursor_key(job, "work"), "kept")
            conn.commit()
        return {"config": config, "path": path, "job": job, "other": other}

    def _cursors(self, setup, job_id):
        with db.get_db(setup["path"]) as conn:
            return [
                slug for slug in ("work", "gmail")
                if db.kv_get(conn, "alice", watch.NAMESPACE, watch.cursor_key(job_id, slug))
            ]

    def _forgotten(self, setup):
        assert self._cursors(setup, setup["job"]) == []
        assert self._cursors(setup, setup["other"]) == ["work", "gmail"]
        with db.get_db(setup["path"]) as conn:
            assert db.kv_get(conn, "alice", "notes", watch.cursor_key(setup["job"], "work"))

    def _set(self, setup, **columns):
        with db.get_db(setup["path"]) as conn:
            for column, value in columns.items():
                conn.execute(f"UPDATE scheduled_jobs SET {column} = ? WHERE id = ?",
                             (value, setup["job"]))
            conn.commit()

    @pytest.mark.parametrize("state", [
        {"enabled": 0}, {"auto_disabled_at": "2026-01-01 00:00:00"},
    ])
    def test_the_shared_verb(self, setup, state):
        from istota.cron_loader import set_job_enabled

        self._set(setup, **state)
        with db.get_db(setup["path"]) as conn:
            set_job_enabled(setup["config"], conn, db.get_scheduled_job(conn, setup["job"]),
                            True, by="web")
        self._forgotten(setup)

    def test_control_enabling_a_job_that_is_running_keeps_its_place(self, setup):
        from istota.cron_loader import set_job_enabled

        with db.get_db(setup["path"]) as conn:
            set_job_enabled(setup["config"], conn, db.get_scheduled_job(conn, setup["job"]),
                            True, by="web")
        assert self._cursors(setup, setup["job"]) == ["work", "gmail"]

    def test_cron_enable(self, setup):
        import asyncio

        from istota.commands import CommandContext, cmd_cron

        self._set(setup, enabled=0)
        with db.get_db(setup["path"]) as conn:
            ctx = CommandContext(config=setup["config"], conn=conn, user_id="alice",
                                 conversation_token="room1", args="enable enquiries",
                                 surface="web")
            assert "Enabled" in asyncio.run(cmd_cron(ctx))
        self._forgotten(setup)

    def test_the_job_page(self, setup):
        from istota.webui.job_routes import _set_enabled

        self._set(setup, enabled=0)
        _set_enabled(setup["config"], "alice", str(setup["job"]), True)
        self._forgotten(setup)

    def test_cron_md_switching_it_back_on(self, setup):
        from istota.cron_loader import CronJob, sync_cron_jobs_to_db

        self._set(setup, enabled=0, cron_expression="*/5 * * * *", prompt="Answer enquiries")
        with db.get_db(setup["path"]) as conn:
            sync_cron_jobs_to_db(conn, "alice", [
                CronJob(name="enquiries", cron="*/5 * * * *", prompt="Answer enquiries"),
                CronJob(name="other", cron="*/5 * * * *", prompt="Answer enquiries"),
            ])
        self._forgotten(setup)

    def test_cron_md_lifting_a_suspension(self, setup):
        from istota.cron_loader import CronJob, sync_cron_jobs_to_db

        self._set(setup, auto_disabled_at="2026-01-01 00:00:00")
        with db.get_db(setup["path"]) as conn:
            sync_cron_jobs_to_db(conn, "alice", [
                CronJob(name="enquiries", cron="*/5 * * * *", prompt="Answer enquiries, briefly"),
                CronJob(name="other", cron="*/5 * * * *", prompt="Answer enquiries"),
            ])
            assert db.get_scheduled_job(conn, setup["job"]).auto_disabled_at is None
        self._forgotten(setup)

    def test_cron_md_dropping_the_job(self, setup):
        from istota.cron_loader import CronJob, sync_cron_jobs_to_db

        with db.get_db(setup["path"]) as conn:
            sync_cron_jobs_to_db(conn, "alice", [
                CronJob(name="other", cron="*/5 * * * *", prompt="Answer enquiries"),
            ])
        self._forgotten(setup)

    def test_deleting_the_row(self, setup):
        with db.get_db(setup["path"]) as conn:
            db.delete_scheduled_job(conn, setup["job"])
            conn.commit()
        self._forgotten(setup)
