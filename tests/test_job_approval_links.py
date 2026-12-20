"""A scheduled job's declared requests, posted with a one-use approval link (#1336).

When a task in the owner's private Talk room or their own WhatsApp chat writes a
CRON.md change that files declared requests, `rooms.job_approval_links.post_pending`
posts one notice into that room with a `job_approval` secret link. Web, SMS and
shared rooms get none. The sync and the task end both call it, so either order posts
the notice once, and a changed set supersedes the old link. A decision made anywhere
else spends a live link the decision left stale.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from istota import db, storage
from istota.brain import BrainRequest, BrainResult
from istota.cli import cmd_egress
from istota.config import SecurityConfig, SiteConfig, WebConfig
from istota.context import build_talk_context
from istota.cron_loader import CronJob, content_digest, sync_cron_jobs_to_db
from istota.executor import execute_task
from istota.rooms import egress, job_approval_links, private_replies
from istota.scheduler import _sync_cron_files
from istota.storage import get_user_cron_path
from istota.webui import secret_links

from .support.rooms import plain_talk_room
from .support.talk_double import FakeTalkClient, talk_bot_client
from .test_private_replies import (
    PARTICIPANTS_ALICE, _config as _base_config, _phone_room, _shared_talk, _whatsapp_group,
    sent as _sent_fixture,
)

sent = _sent_fixture
USER = "alice"
NAME = "release-watch"
SUBJECT = f"cron:{NAME}"
HOSTS = ("github.com", "pypi.org", "skill:browse")
D1 = content_digest("first text")
D2 = content_digest("second text")
TOKEN_RE = re.compile(r"/istota/secret\?token=([A-Za-z0-9_-]+)")
PAGE_HOST = "page-chose.example.net"


def _config(tmp_path, *, hostname="istota.example.test"):
    config = _base_config(tmp_path)
    config.site = SiteConfig(hostname=hostname)
    config.web = WebConfig(enabled=True)
    return config


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture(autouse=True)
def pushes_run_inline():
    with patch("istota.async_runtime.run_coro",
               side_effect=lambda coro, timeout=None: asyncio.run(coro)):
        yield


@pytest.fixture
def talk(config, monkeypatch):
    double = FakeTalkClient(config.db_path)
    participants = AsyncMock(return_value=PARTICIPANTS_ALICE)
    monkeypatch.setattr("istota.nextcloud.talk.TalkClient.get_participants", participants)
    with patch("istota.transport.talk.get_talk_client", talk_bot_client(double)):
        yield double


def _job(**fields) -> CronJob:
    fields.setdefault("name", NAME)
    fields.setdefault("cron", "0 9 * * 1")
    fields.setdefault("prompt", "check releases")
    fields.setdefault("reach", "full")
    fields.setdefault("egress", HOSTS)
    return CronJob(**fields)


def _file(config, digest=D1, **fields):
    """The sync filing a job's declared requests from a CRON.md whose digest is ``digest``."""
    with db.get_db(config.db_path) as conn:
        sync_cron_jobs_to_db(conn, USER, [_job(**fields)], file_digest=digest)


def _task(config, room, source_type, digest=D1):
    """A task that left CRON.md at ``digest``, as `executor.record_cron_md_digest` records it."""
    with db.get_db(config.db_path) as conn:
        token = room(conn)
        task_id = db.create_task(conn, "add a weekly job", USER, source_type=source_type,
                                 conversation_token=token)
        db.record_task_cron_md_digest(conn, task_id, digest)
    return task_id, token


def _post(config):
    with db.get_db(config.db_path) as conn:
        return job_approval_links.post_pending(config, conn, USER)


def _rows(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _notices(config):
    return _rows(config, "SELECT * FROM messages WHERE delivery_reference LIKE "
                         "'private-job_approval:%' ORDER BY id")


def _links(config):
    return _rows(config, "SELECT * FROM secret_links WHERE intent = 'job_approval' ORDER BY id")


def _digest(config):
    with db.get_db(config.db_path) as conn:
        return egress.job_approval_digest(conn, USER, SUBJECT)


def _whatsapp(conn):
    return _phone_room(conn, "whatsapp")


def _talk_room(conn):
    return plain_talk_room(conn, USER).canonical


def _web_room(conn):
    return db.create_web_chat_room(conn, USER, "general").token


def _sms(conn):
    return _phone_room(conn, "sms")


class TestThePost:
    def test_the_owners_whatsapp_chat_gets_one_notice(self, config, sent):
        _file(config)
        task_id, room = _task(config, _whatsapp, "whatsapp")

        assert _post(config) == 1

        (link,) = _links(config)
        (row,) = _notices(config)
        assert row["delivery_reference"] == f"private-job_approval:{link['id']}"
        assert row["room_token"] == room and row["origin_surface"] == "whatsapp"
        assert row["role"] == "system"
        assert [request.text for request in sent] == [row["body"]]
        assert row["body"].startswith(
            '"release-watch" asks for network access before it runs: '
            "github.com, full access, pypi.org, skill:browse. Review it and approve or deny it "
            "here: https://istota.example.test/istota/secret?token=")
        assert row["body"].endswith("A reply here does not approve it.")
        assert link["task_id"] == task_id and link["room_token"] == room
        assert link["used_at"] is None
        lasts = (secret_links.expiry(link["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
        assert abs(lasts - config.secret_links.job_link_ttl_seconds) < 120, "a day, not the 15-minute credential TTL"
        with db.get_db(config.db_path) as conn:
            live = secret_links.live_job_approval(conn, user_id=USER, subject=SUBJECT)
        assert live.params == {"subject": SUBJECT, "set_digest": _digest(config)}

    def test_a_private_talk_room_gets_one_notice(self, config, talk):
        _file(config)
        _task_id, room = _task(config, _talk_room, "talk")

        assert _post(config) == 1

        (link,) = _links(config)
        reference = f"private-job_approval:{link['id']}"
        assert talk.sent_id_for(reference) is not None
        (row,) = _notices(config)
        assert row["room_token"] == room and row["delivery_reference"] == reference

    @pytest.mark.parametrize("room, source_type", [
        (_web_room, "web"),
        (_sms, "sms"),
        (_shared_talk, "talk"),
        (_whatsapp_group, "whatsapp"),
    ])
    def test_no_notice_anywhere_else(self, config, sent, room, source_type):
        _file(config)
        _task(config, room, source_type)
        assert _post(config) == 0
        assert _notices(config) == [] and _links(config) == [] and sent == []

    def test_a_second_call_posts_nothing(self, config, sent):
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        assert _post(config) == 1
        assert _post(config) == 0
        assert len(_notices(config)) == 1 and len(_links(config)) == 1 and len(sent) == 1

    def test_a_changed_set_supersedes_the_link(self, config, sent):
        _file(config)
        _task_id, room = _task(config, _whatsapp, "whatsapp")
        assert _post(config) == 1
        first_digest = _digest(config)

        _file(config, digest=D2, egress=(*HOSTS, "api.example.com"))
        _task(config, lambda conn: room, "whatsapp", digest=D2)
        assert _post(config) == 1

        old, new = _links(config)
        assert old["outcome"] == "superseded"
        assert new["used_at"] is None
        with db.get_db(config.db_path) as conn:
            live = secret_links.live_job_approval(conn, user_id=USER, subject=SUBJECT)
        assert live.id == new["id"]
        assert live.params["set_digest"] == _digest(config) != first_digest
        assert len(_notices(config)) == 2
        assert "api.example.com" in sent[-1].text

    def test_a_push_that_reached_nobody_spends_its_link(self, config, sent):
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_opt_out(conn, USER, True)
        assert _post(config) == 0
        assert sent == []
        (link,) = _links(config)
        assert link["outcome"] == "failed"

    def test_an_expired_link_is_not_posted_again_for_the_same_set(self, config, sent):
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        assert _post(config) == 1
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at = '2000-01-01T00:00:00+00:00'")
        assert _post(config) == 0, "a request left waiting is not posted on every later sync"
        assert len(sent) == 1 and len(_links(config)) == 1

    def test_a_push_that_reached_nobody_is_tried_again(self, config, sent):
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_opt_out(conn, USER, True)
        assert _post(config) == 0
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_opt_out(conn, USER, False)
        assert _post(config) == 1
        failed, live = _links(config)
        assert failed["outcome"] == "failed" and live["used_at"] is None

    def test_no_web_address_posts_nothing(self, tmp_path, sent):
        config = _config(tmp_path, hostname="")
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        assert _post(config) == 0
        assert _links(config) == [] and _notices(config) == []

    def test_a_decided_job_posts_nothing(self, config, sent):
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        with db.get_db(config.db_path) as conn:
            for entry in egress.open_declared(conn, USER, SUBJECT):
                egress.dismiss_refused(conn, USER, SUBJECT, entry)
        assert _post(config) == 0
        assert _links(config) == []

    def test_a_connection_holding_a_transaction_is_left_alone(self, config, sent, caplog):
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE tasks SET prompt = prompt")
            with caplog.at_level(logging.WARNING):
                assert job_approval_links.post_pending(config, conn, USER) == 0
            assert conn.in_transaction, "the caller's transaction is not rolled back"
            conn.rollback()
        assert "job_approval_link_failed user=alice: RuntimeError" in caplog.text
        assert _links(config) == []


class TestTheNoticeText:
    def test_the_name_is_flattened_spelled_out_and_capped(self, config, sent):
        name = "watch​this\n" + "x" * 300
        _file(config, name=name)
        _task(config, _whatsapp, "whatsapp")
        assert _post(config) == 1
        body = _notices(config)[0]["body"]
        job = body.split('"')[1]
        assert job.startswith("watch\\u{200b}this ")
        assert len(job) == job_approval_links.NOTICE_NAME_CHARS
        assert "\n" not in body and "​" not in body

    def test_a_long_list_is_cut_and_counted(self, config, sent):
        hosts = tuple(f"h{n}.example.com" for n in range(9))
        _file(config, egress=hosts, reach="private")
        _task(config, _whatsapp, "whatsapp")
        assert _post(config) == 1
        body = _notices(config)[0]["body"]
        shown = ", ".join(sorted(hosts)[:job_approval_links.NOTICE_ENTRIES_SHOWN])
        assert f"runs: {shown} (+3 more). Review" in body

    def test_a_runtime_refusal_is_not_named(self, config, sent):
        _file(config)
        with db.get_db(config.db_path) as conn:
            egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        _task(config, _whatsapp, "whatsapp")
        assert _post(config) == 1
        assert PAGE_HOST not in _notices(config)[0]["body"]

    def test_no_name_link_or_token_reaches_the_log(self, config, sent, caplog):
        _file(config)
        _task(config, _whatsapp, "whatsapp")
        with caplog.at_level(logging.DEBUG):
            _post(config)
        (token,) = TOKEN_RE.findall(_notices(config)[0]["body"])
        assert token not in caplog.text
        assert NAME not in caplog.text and "github.com" not in caplog.text


class TestTheNoticeStaysOutOfReach:
    def test_it_is_not_talk_history(self):
        raw = [
            {"id": 1, "actorId": "alice", "actorType": "users", "message": "add a job",
             "messageType": "comment", "timestamp": 1000, "messageParameters": {}},
            {"id": 2, "actorId": "istota", "actorType": "users",
             "message": '"x" asks for network access ... https://x/istota/secret?token=abc',
             "messageType": "comment", "timestamp": 1001, "messageParameters": {},
             "referenceId": "private-job_approval:3"},
        ]
        assert [m.message_id for m in build_talk_context(raw, "istota", {})] == [1]

    def test_a_quote_reads_as_fixed_text(self, config, sent):
        _file(config)
        _task_id, room = _task(config, _whatsapp, "whatsapp")
        _post(config)
        (row,) = _notices(config)
        assert private_replies.reply_snapshot(row["body"], row["delivery_reference"]) \
            == "the job approval notice"
        with db.get_db(config.db_path) as conn:
            quoted = private_replies.quoted_private_reply(
                conn, user_id=USER, quoted_id="BOT1", room_token=room)
        assert quoted == (row["id"], "the job approval notice")

    def test_a_push_preview_shows_fixed_text(self):
        from istota.push import dispatch

        row = {"room_token": "r", "room_name": "WhatsApp", "room_id": None,
               "created_at": "2026-12-20T10:00:00Z",
               "body": '"x" asks ... https://x/istota/secret?token=abc',
               "delivery_reference": "private-job_approval:3"}
        (alert,) = list(dispatch._chat_pushes([row], 1, True, 0))
        assert "token=" not in repr(alert)
        assert dispatch.JOB_APPROVAL_PUSH_BODY in repr(alert)


# ---------------------------------------------------------------------------
# Order independence, through the real sync and the real task end
# ---------------------------------------------------------------------------

BEFORE = "# Scheduled jobs\n"
AFTER = (
    "# Scheduled jobs\n\n```toml\n[[jobs]]\nname = \"release-watch\"\n"
    "cron = \"0 9 * * 1\"\nprompt = \"check releases\"\nreach = \"full\"\n"
    "egress = [\"github.com\"]\n```\n"
)


class _EditingBrain:
    """Writes ``AFTER`` to the user's CRON.md as a task's file tools would, then runs
    ``during``."""

    model_namespace = "anthropic"
    supports_steering = False
    default_model = ""
    default_effort = ""

    def __init__(self, config, during=None):
        self.config = config
        self.during = during

    def resolve_model_name(self, name):
        return name

    def resolve_alias(self, alias):
        return None

    def validate_alias_override(self, name, target):
        return []

    def execute(self, req: BrainRequest) -> BrainResult:
        path = self.config.workspace_path / get_user_cron_path(USER, "istota").lstrip("/")
        path.write_text(AFTER)
        if self.during is not None:
            self.during()
        return BrainResult(success=True, result_text="ok", stop_reason="completed")


@pytest.fixture
def task_config(config, tmp_path):
    skills_dir = tmp_path / "config" / "skills"
    skills_dir.mkdir(parents=True)
    (tmp_path / "temp" / USER).mkdir(parents=True)
    config.skills_dir = skills_dir
    config.bundled_skills_dir = tmp_path / "_empty_bundled"
    config.workspace_path = tmp_path / "workspace"
    config.security = SecurityConfig(skill_proxy_enabled=False)
    assert storage.write_user_config_file(config, USER, "CRON.md", BEFORE)
    return config


@pytest.fixture
def quiet_bell():
    with patch("istota.notifications.store.deliver_pending"):
        yield


def _sync(config):
    with db.get_db(config.db_path) as conn:
        _sync_cron_files(conn, config)


def _run_task(config, during=None):
    brain = _EditingBrain(config, during)
    with db.get_db(config.db_path) as conn:
        room = _whatsapp(conn)
        task_id = db.create_task(conn, prompt="add a weekly job", user_id=USER,
                                 source_type="whatsapp", conversation_token=room)
        task = db.get_task(conn, task_id)
        conn.commit()
        with patch("istota.executor.make_brain", return_value=brain):
            outcome = execute_task(task, config, [], conn=conn)
    assert outcome[0], outcome
    return task_id


def _notice_texts(sent):
    return [r.text for r in sent if "asks for network access" in r.text]


class TestEitherOrder:
    def test_the_sync_first_then_the_task_end(self, task_config, sent, quiet_bell):
        # The sync runs while the task is still going: no task holds the digest yet.
        task_id = _run_task(task_config, during=lambda: _sync(task_config))
        (row,) = _notices(task_config)
        (link,) = _links(task_config)
        assert link["task_id"] == task_id
        assert len(_notice_texts(sent)) == 1 and _notice_texts(sent)[0] == row["body"]

    def test_the_task_end_first_then_the_sync(self, task_config, sent, quiet_bell):
        task_id = _run_task(task_config)
        assert _notices(task_config) == [], "nothing is filed until the sync reads the file"
        _sync(task_config)
        (link,) = _links(task_config)
        assert link["task_id"] == task_id
        assert len(_notice_texts(sent)) == 1


# ---------------------------------------------------------------------------
# A decision made elsewhere spends a stale link
# ---------------------------------------------------------------------------

def _live(config):
    with db.get_db(config.db_path) as conn:
        return secret_links.live_job_approval(conn, user_id=USER, subject=SUBJECT)


def _issue(config):
    """A live link for the job's current set, as `post_pending` issues one."""
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, "add a weekly job", USER, source_type="whatsapp")
        _token, link = secret_links.issue(
            conn, user_id=USER, intent="job_approval",
            params={"subject": SUBJECT, "set_digest": egress.job_approval_digest(
                conn, USER, SUBJECT)},
            task_id=task_id, room_token="room", ttl_seconds=900,
        )
        conn.commit()
    return link.id


def _outcome(config, link_id):
    return _rows(config, "SELECT outcome FROM secret_links WHERE id = ?", (link_id,))[0]["outcome"]


class TestRevokeForSubject:
    def test_a_decision_spends_the_link(self, config):
        _file(config)
        link_id = _issue(config)
        with db.get_db(config.db_path) as conn:
            egress.dismiss_refused(conn, USER, SUBJECT, "github.com")
            job_approval_links.revoke_for_subject(config, conn, USER, SUBJECT)
            conn.commit()
        assert _outcome(config, link_id) == "superseded"
        assert _live(config) is None

    def test_a_change_that_leaves_the_set_keeps_the_link(self, config):
        _file(config)
        link_id = _issue(config)
        with db.get_db(config.db_path) as conn:
            job_approval_links.revoke_for_subject(config, conn, USER, SUBJECT)
            conn.commit()
        assert _outcome(config, link_id) is None
        assert _live(config).id == link_id

    def test_another_subject_is_left_alone(self, config):
        _file(config)
        link_id = _issue(config)
        with db.get_db(config.db_path) as conn:
            egress.dismiss_refused(conn, USER, SUBJECT, "github.com")
            job_approval_links.revoke_for_subject(config, conn, USER, "assignment:7")
            job_approval_links.revoke_for_subject(config, conn, "bob", SUBJECT)
            conn.commit()
        assert _live(config).id == link_id

    def test_the_operator_cli_spends_it(self, config, capsys):
        _file(config)
        link_id = _issue(config)
        path = config.db_path.parent / "cfg.toml"
        path.write_text(f'db_path = "{config.db_path}"\n')
        cmd_egress(argparse.Namespace(
            config=str(path), egress_action="grant", user=USER, subject=SUBJECT,
            entry="github.com", json=False, digest=None,
        ))
        assert "state=changed" in capsys.readouterr().out
        assert _outcome(config, link_id) == "superseded"


class TestThroughTheSettingsRoute:
    """`egress_routes._write`, behind every `/settings/network/*` write."""

    @pytest.fixture
    def config(self, tmp_path):
        from tests.test_web_app import _make_config

        return _make_config(tmp_path)

    @pytest.fixture
    async def signed(self, client, config):  # noqa: F811
        from tests.test_egress_routes import login

        await login(client, USER)
        return client

    async def test_approve_all_spends_the_link(self, signed, config):  # noqa: F811
        from tests.test_egress_routes import ORIGIN

        _file(config, reach="private", egress=("github.com", "pypi.org"))
        link_id = _issue(config)
        response = await signed.post(
            "/istota/api/settings/network/declared",
            json={"subject": SUBJECT, "decision": "approve", "entries": ["github.com", "pypi.org"],
                  "digest": ""},
            headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _outcome(config, link_id) == "superseded"

    async def test_an_unrelated_grant_keeps_the_link(self, signed, config):  # noqa: F811
        from tests.test_egress_routes import ORIGIN

        _file(config, reach="private")
        link_id = _issue(config)
        response = await signed.post(
            "/istota/api/settings/network/grants",
            json={"subject": SUBJECT, "entry": "other.example.com"},
            headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _live(config).id == link_id


from tests.test_web_app import app, client  # noqa: E402, F401 -- the web app's fixtures
