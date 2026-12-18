"""Per-thread grants on the Gmail account (#1325 4e).

A Gmail thread is keyed ``gmail:gmail:<threadId>``. `reply`, `reply-all` and
`forward` on the Gmail account read grants on the original's thread; a fresh
`send` naming the one address the user wrote grants it on the thread Gmail
started, through a deferred `mail_grants` file the scheduler re-verifies
against the send seam's own record; releasing a held Gmail draft grants its To
and Cc on the thread Gmail sent it on.

Driven through the email CLI's `main` with Gmail on an HTTP mock transport and
the real skill proxy on the private channel (the fixtures of
`test_email_skill_accounts`), the scheduler's drain, and `drafts.release`.
"""

from __future__ import annotations

import json

import pytest

from istota import db
from istota.config import UserConfig
from istota.mail import drafts, thread_grants
from istota.scheduler import (
    CORRESPONDENT_KEPT_SUFFIXES,
    JOB_POSTURE_KEPT_SUFFIXES,
    WEAK_TURN_KEPT_SUFFIXES,
    _drain_deferred_ops,
)
from istota.scheduler_deferred import _KNOWN_DEFERRED_SUFFIXES, _process_deferred_mail_grants
from tests import test_email_skill_accounts as accounts_tests
from tests.test_email_skill_accounts import SENT_MESSAGE_ID, run

# The account tests' fixtures, bound here so pytest finds them by name.
store = accounts_tests.store
channel = accounts_tests.channel
google = accounts_tests.google
gmail = accounts_tests.gmail

VENDOR = "dana@example.org"  # the sender of the fixture's message 18c0ffee01
COPIED = "erin@example.net"  # its Cc
STRANGER = "lee@example.org"
ORIGINAL_THREAD = "18c0beef01"
ORIGINAL_KEY = f"gmail:gmail:{ORIGINAL_THREAD}"
NEW_THREAD_KEY = "gmail:gmail:18c0new001"  # the thread the fixture gives a fresh send


@pytest.fixture
def config(store, tmp_path):
    cfg = store["config"]
    cfg.temp_dir = tmp_path / "temp"
    cfg.skills_dir = tmp_path / "skills"
    cfg.skills_dir.mkdir()
    cfg.users["alice"] = UserConfig(email_addresses=["alice@gmail.example"])
    cfg.email.outbound_approval_floor = "outside_threads"
    return cfg


@pytest.fixture
def deferred(config):
    """The per-user deferred directory the drain reads."""
    path = config.temp_dir / "alice"
    path.mkdir(parents=True)
    return path


def _web_turn(config, prompt, monkeypatch, deferred, **fields):
    """A running turn in alice's own private web room, as the CLI's env names it."""
    with db.get_db(config.db_path) as conn:
        room = db.register_room(conn, None, "alice", origin="web").token
        task_id = db.create_task(conn, prompt=prompt, user_id="alice", source_type="web",
                                 conversation_token=room, **fields)
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
        task = db.get_task(conn, task_id)
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task.id))
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(deferred))
    return task


def _finish(config, task):
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task.id,))
        return db.get_task(conn, task.id)


def _grants(config):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT thread_key, address, source, task_id FROM email_thread_grants "
            "ORDER BY id").fetchall()]


def _grant(config, address, *, thread_key=ORIGINAL_KEY, source="draft_release"):
    with db.get_db(config.db_path) as conn:
        thread_grants.grant(conn, user_id="alice", thread_key=thread_key, address=address,
                            source=source, task_id=None)


def _uploads(gmail):
    return [c for c in gmail["calls"] if c.url.path.startswith("/upload/")]


def _gmail_cli(capsys, *argv):
    return run(capsys, *argv, "--account", "gmail")


def _mail_grants_file(deferred, task):
    return deferred / f"task_{task.id}_mail_grants.json"


def _entries(deferred, task):
    path = _mail_grants_file(deferred, task)
    return json.loads(path.read_text()) if path.exists() else []


class TestTheKey:
    def test_a_gmail_thread_id_is_keyed_under_the_account(self):
        assert thread_grants.gmail_thread_key(ORIGINAL_THREAD) == ORIGINAL_KEY
        assert thread_grants.is_gmail_thread_key(ORIGINAL_KEY)

    @pytest.mark.parametrize("thread_id", [
        None, "", "18c0/beef", "18c0:beef", "a" * 65, " 18c0beef01", 1234,
    ])
    def test_anything_that_is_not_a_gmail_id_has_no_key(self, thread_id):
        assert thread_grants.gmail_thread_key(thread_id) is None

    @pytest.mark.parametrize("key", [
        "rm_thread_one", "gmail:work:18c0beef01", "gmail:gmail:", "gmail:gmail:18c0/beef",
        None,
    ])
    def test_a_room_token_or_another_account_is_no_gmail_key(self, key):
        assert not thread_grants.is_gmail_thread_key(key)


class TestRepliesReadTheThread:
    """Under `outside_threads` a reply on the Gmail account clears a recipient
    holding a live grant on the original's thread, and nobody else."""

    def test_a_granted_recipient_gets_the_reply_and_the_grant_is_touched(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Answer Dana.", monkeypatch, deferred)
        _grant(config, VENDOR)
        code, out = _gmail_cli(capsys, "reply", "18c0ffee01", "--body", "Yes.")
        assert code == 0, out
        assert out["status"] == "ok"
        assert len(_uploads(gmail)) == 1
        with db.get_db(config.db_path) as conn:
            [view] = thread_grants.for_thread(conn, config, user_id="alice",
                                              thread_key=ORIGINAL_KEY)
        assert view.last_used_at is not None

    def test_an_ungranted_recipient_is_held(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Answer Dana.", monkeypatch, deferred)
        _grant(config, STRANGER)
        code, out = _gmail_cli(capsys, "reply", "18c0ffee01", "--body", "Yes.")
        assert code == 0, out
        assert out["status"] == "held"
        assert out["held_recipients"] == [VENDOR]
        assert _uploads(gmail) == []

    def test_a_grant_on_another_gmail_thread_does_not_clear(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Answer Dana.", monkeypatch, deferred)
        _grant(config, VENDOR, thread_key="gmail:gmail:18c0other1")
        code, out = _gmail_cli(capsys, "reply", "18c0ffee01", "--body", "Yes.")
        assert out["status"] == "held"
        assert _uploads(gmail) == []

    def test_reply_all_with_an_ungranted_cc_is_held_whole(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Answer everyone.", monkeypatch, deferred)
        _grant(config, VENDOR)
        code, out = _gmail_cli(capsys, "reply-all", "18c0ffee01", "--body", "Yes.")
        assert out["status"] == "held"
        assert out["held_recipients"] == [COPIED]
        assert _uploads(gmail) == []

    def test_a_forward_on_the_thread_reads_its_grants(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Forward it to Lee.", monkeypatch, deferred)
        _grant(config, STRANGER)
        code, out = _gmail_cli(capsys, "forward", "18c0ffee01", "--to", STRANGER)
        assert code == 0, out
        assert out["status"] == "ok"
        assert len(_uploads(gmail)) == 1

    def test_a_fresh_send_reads_no_thread(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        # The prompt names nobody, so only a grant could clear the send.
        _web_turn(config, "Write to the person from before.", monkeypatch, deferred)
        _grant(config, STRANGER)
        code, out = _gmail_cli(capsys, "send", "--to", STRANGER, "--subject", "Hi",
                               "--body", "Hello.")
        assert out["status"] == "held"
        assert _uploads(gmail) == []

    def test_under_off_a_reply_touches_no_grant(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        config.email.outbound_approval_floor = "off"
        _web_turn(config, "Answer Dana.", monkeypatch, deferred)
        _grant(config, VENDOR)
        code, out = _gmail_cli(capsys, "reply", "18c0ffee01", "--body", "Yes.")
        assert out["status"] == "ok"
        with db.get_db(config.db_path) as conn:
            [view] = thread_grants.for_thread(conn, config, user_id="alice",
                                              thread_key=ORIGINAL_KEY)
        assert view.last_used_at is None


class TestOwnSend:
    """A fresh Gmail send to the one address the user named grants it on the
    thread Gmail started, after the scheduler checks the seam's own record."""

    def _send(self, capsys, to=STRANGER):
        return _gmail_cli(capsys, "send", "--to", to, "--subject", "Thursday",
                          "--body", "Does Thursday work?")

    def test_the_send_writes_a_mail_grants_entry_and_the_drain_grants_it(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        task = _web_turn(config, f"Email {STRANGER} and ask about Thursday.",
                         monkeypatch, deferred)
        code, out = self._send(capsys)
        assert code == 0, out
        assert out["status"] == "ok"
        assert _entries(deferred, task) == [{
            "thread_key": NEW_THREAD_KEY, "address": STRANGER, "source": "own_send",
            "message_id": SENT_MESSAGE_ID,
        }]
        # The send itself writes no grant.
        assert _grants(config) == []

        _drain_deferred_ops(config, _finish(config, task), "")

        assert _grants(config) == [{"thread_key": NEW_THREAD_KEY, "address": STRANGER,
                                    "source": "own_send", "task_id": task.id}]
        assert not _mail_grants_file(deferred, task).exists()

    def test_the_grant_then_clears_a_reply_on_that_thread(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        task = _web_turn(config, f"Email {STRANGER} and ask about Thursday.",
                         monkeypatch, deferred)
        self._send(capsys)
        _process_deferred_mail_grants(config, _finish(config, task), deferred)

        from istota.mail.outbound_policy import recipients_require_hold

        with db.get_db(config.db_path) as conn:
            assert recipients_require_hold(config, conn, "alice", [STRANGER],
                                           thread_key=NEW_THREAD_KEY) is None
            assert recipients_require_hold(config, conn, "alice", [STRANGER],
                                           thread_key=ORIGINAL_KEY) is not None

    def test_a_send_that_named_nobody_writes_no_entry(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        config.email.outbound_approval_floor = "off"
        task = _web_turn(config, "Write to the usual person.", monkeypatch, deferred)
        code, out = self._send(capsys)
        assert out["status"] == "ok"
        assert _entries(deferred, task) == []


class TestTheFileIsNotTheAuthority:
    """The `mail_grants` file is the task's own. Nothing on it grants unless the
    send seam recorded that very send for that task, on that thread, to that
    address, and the address is still the one the task row names."""

    def _sent(self, config, monkeypatch, deferred, capsys):
        task = _web_turn(config, f"Email {STRANGER} and ask about Thursday.",
                         monkeypatch, deferred)
        code, out = _gmail_cli(capsys, "send", "--to", STRANGER, "--subject", "Thursday",
                               "--body", "Does Thursday work?")
        assert out["status"] == "ok", out
        (entry,) = _entries(deferred, task)
        return task, entry

    def _rewrite(self, deferred, task, entries):
        _mail_grants_file(deferred, task).write_text(json.dumps(entries))

    def test_a_forged_entry_with_no_send_grants_nothing(self, config, store, deferred, monkeypatch):
        task = _web_turn(config, f"Email {STRANGER} and ask about Thursday.",
                         monkeypatch, deferred)
        self._rewrite(deferred, task, [{
            "thread_key": ORIGINAL_KEY, "address": STRANGER, "source": "own_send",
            "message_id": "<forged@mail.gmail.com>",
        }])
        _process_deferred_mail_grants(config, _finish(config, task), deferred)
        assert _grants(config) == []

    def test_a_real_send_moved_onto_another_thread_grants_nothing(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        task, entry = self._sent(config, monkeypatch, deferred, capsys)
        self._rewrite(deferred, task, [{**entry, "thread_key": ORIGINAL_KEY}])
        _process_deferred_mail_grants(config, _finish(config, task), deferred)
        assert _grants(config) == []

    def test_a_real_send_naming_another_address_grants_nothing(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        task, entry = self._sent(config, monkeypatch, deferred, capsys)
        self._rewrite(deferred, task, [{**entry, "address": VENDOR}])
        _process_deferred_mail_grants(config, _finish(config, task), deferred)
        assert _grants(config) == []

    @pytest.mark.parametrize("source", ["draft_release", "inbound_admit", None])
    def test_an_entry_claiming_another_source_grants_nothing(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys, source,
    ):
        task, entry = self._sent(config, monkeypatch, deferred, capsys)
        self._rewrite(deferred, task, [{**entry, "source": source}])
        _process_deferred_mail_grants(config, _finish(config, task), deferred)
        assert _grants(config) == []

    def test_a_bot_box_room_key_grants_nothing(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        task, entry = self._sent(config, monkeypatch, deferred, capsys)
        self._rewrite(deferred, task, [{**entry, "thread_key": "rm_thread_one"}])
        _process_deferred_mail_grants(config, _finish(config, task), deferred)
        assert _grants(config) == []

    def test_another_tasks_send_grants_nothing(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        first, entry = self._sent(config, monkeypatch, deferred, capsys)
        second = _web_turn(config, f"Email {STRANGER} again.", monkeypatch, deferred)
        self._rewrite(deferred, second, [entry])
        _process_deferred_mail_grants(config, _finish(config, second), deferred)
        assert _grants(config) == []

    def test_without_a_gmail_connection_nothing_is_granted(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        task, _ = self._sent(config, monkeypatch, deferred, capsys)
        with db.get_db(config.db_path) as conn:
            conn.execute("DELETE FROM google_oauth_tokens")
            conn.commit()
        _process_deferred_mail_grants(config, _finish(config, task), deferred)
        assert _grants(config) == []

    def test_a_scheduled_jobs_send_grants_nothing(self, config, store, deferred, monkeypatch):
        """No grant from a job's own sends (spec 5's decision), even with a
        record of the send in place."""
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, prompt=f"Email {STRANGER} the report.",
                                     user_id="alice", source_type="scheduled")
            thread_grants.record_own_send(conn, user_id="alice", task_id=task_id,
                                          message_id=SENT_MESSAGE_ID, address=STRANGER,
                                          thread_key=NEW_THREAD_KEY)
            conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
            task = db.get_task(conn, task_id)
        self._rewrite(deferred, task, [{
            "thread_key": NEW_THREAD_KEY, "address": STRANGER, "source": "own_send",
            "message_id": SENT_MESSAGE_ID,
        }])
        _process_deferred_mail_grants(config, task, deferred)
        assert _grants(config) == []

    def test_a_gmail_sends_record_grants_nothing_on_a_bot_box_room(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        """The sent-mail replay mints a room for whatever Message-ID its file
        names; a Gmail send's record must not let that room be granted."""
        from istota.scheduler_deferred import _process_deferred_sent_emails

        task, entry = self._sent(config, monkeypatch, deferred, capsys)
        (deferred / f"task_{task.id}_sent_emails.json").write_text(json.dumps([{
            "message_id": entry["message_id"], "to_addr": STRANGER, "to": [STRANGER],
            "cc": [], "subject": "Thursday", "own_send_address": STRANGER,
        }]))
        _process_deferred_sent_emails(config, _finish(config, task), deferred)
        assert _grants(config) == []

    def test_a_malformed_file_grants_nothing_and_is_removed(
        self, config, store, deferred, monkeypatch,
    ):
        task = _web_turn(config, f"Email {STRANGER}.", monkeypatch, deferred)
        self._rewrite(deferred, task, ["not an entry", {"thread_key": 7}])
        _process_deferred_mail_grants(config, _finish(config, task), deferred)
        assert _grants(config) == []
        assert not _mail_grants_file(deferred, task).exists()


class TestTheDrain:
    def test_the_suffix_is_known(self):
        assert "mail_grants" in _KNOWN_DEFERRED_SUFFIXES

    def test_a_correspondents_or_weak_turn_never_keeps_it(self):
        assert "mail_grants" not in CORRESPONDENT_KEPT_SUFFIXES
        assert "mail_grants" not in WEAK_TURN_KEPT_SUFFIXES

    def test_the_job_posture_keeps_it(self):
        assert "mail_grants" in JOB_POSTURE_KEPT_SUFFIXES
        assert JOB_POSTURE_KEPT_SUFFIXES["mail_grants"] is None


class TestDraftRelease:
    """Approving a held Gmail draft is a human act on its thread: To and Cc are
    granted on the thread Gmail sent it on."""

    def test_a_released_forward_grants_to_and_cc_on_its_thread_not_bcc(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Forward it.", monkeypatch, deferred)
        code, out = _gmail_cli(capsys, "forward", "18c0ffee01", "--to", STRANGER,
                               "--cc", COPIED, "--bcc", "hidden@example.org")
        assert out["status"] == "held", out

        drafts.release(config, out["draft_id"])

        assert len(_uploads(gmail)) == 1
        assert sorted((g["thread_key"], g["address"], g["source"]) for g in _grants(config)) == [
            (ORIGINAL_KEY, COPIED, "draft_release"),
            (ORIGINAL_KEY, STRANGER, "draft_release"),
        ]

    def test_the_next_reply_on_that_thread_goes_out(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Answer Dana.", monkeypatch, deferred)
        _, out = _gmail_cli(capsys, "reply", "18c0ffee01", "--body", "Yes.")
        assert out["status"] == "held"
        drafts.release(config, out["draft_id"])
        gmail["calls"].clear()

        _, out = _gmail_cli(capsys, "reply", "18c0ffee01", "--body", "And Friday?")

        assert out["status"] == "ok", out
        assert len(_uploads(gmail)) == 1

    def test_a_gmail_release_writes_no_bot_box_provenance(
        self, config, store, channel, gmail, deferred, monkeypatch, capsys,
    ):
        _web_turn(config, "Answer Dana.", monkeypatch, deferred)
        _, out = _gmail_cli(capsys, "reply", "18c0ffee01", "--body", "Yes.")
        drafts.release(config, out["draft_id"])
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM email_own_sends").fetchone()[0] == 0
