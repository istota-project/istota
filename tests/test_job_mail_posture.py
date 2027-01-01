"""The correspondent posture for a job answering mail in a connected account
(`mail_posture`): which jobs take it (`mail.job_posture.effective`), the trigger it
binds to, and the reach it runs with (`rooms.scopes.reach_for_task`).

A posture task keeps `author = "own"`, since the job is the user's own act, and
withholds everything but the correspondent allowance, `google_workspace` always,
and the room's notes. Its trigger comes from the precheck the scheduler stored on
the occurrence, never from the model, and a posture task without one does not run.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.mail import job_posture
from istota.rooms import egress
from istota.rooms import scopes as room_scopes
from istota.rooms.site_rules import SiteRules
from istota.sandbox.user_scope import ROOM_NOTES_WITHHELD
from istota.skills._loader import load_skill_index

USER = "alice"
ROOM = "jobroom1"
WATCH_GMAIL = "istota-skill email watch --account gmail --to 'enquiries+*@example.com'"
WATCH_IMAP = "istota-skill email watch --account work"
GMAIL_TRIGGER = {"kind": "gmail", "account": "gmail", "thread_id": "t1a2", "message_id": "m1a2"}
IMAP_TRIGGER = {"kind": "imap", "account": "work", "folder": "INBOX", "uidvalidity": 7, "uid": 42}
NO_OPERATOR_SKILLS = Path("/nonexistent-ops-skills-dir")


@pytest.fixture(scope="module")
def index():
    return load_skill_index(NO_OPERATOR_SKILLS)


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as c:
        yield c


def _job(conn, *, precheck=WATCH_GMAIL, send_mail="policy", mail_posture="", name="enquiries"):
    return conn.execute(
        "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, precheck, "
        "send_mail, mail_posture) VALUES (?, ?, '*/5 * * * *', 'answer enquiries', ?, ?, ?)",
        (USER, name, precheck, send_mail, mail_posture),
    ).lastrowid


def _occurrence(conn, job_id, *, trigger=GMAIL_TRIGGER, raw=None, **columns):
    """A prompt task a precheck queued: the row's text, with its trigger."""
    trigger_key = raw if raw is not None else (json.dumps(trigger) if trigger else None)
    columns.setdefault("conversation_token", ROOM)
    task_id = db.create_task(
        conn, prompt="answer enquiries", user_id=USER, source_type="scheduled",
        scheduled_job_id=job_id, trigger_key=trigger_key, **columns,
    )
    return db.get_task(conn, task_id)


def _reach(conn, task, index, **kwargs):
    return room_scopes.reach_for_task(
        conn, task, skill_index=index, own_addresses=["alice@example.com"], **kwargs,
    )


def _profile(conn, **columns):
    conn.execute("INSERT OR IGNORE INTO user_profiles (user_id) VALUES (?)", (USER,))
    for column, value in columns.items():
        conn.execute(f"UPDATE user_profiles SET {column} = ? WHERE user_id = ?", (value, USER))


# ---------------------------------------------------------------- the table


class TestTheEffectivePosture:
    """`job_posture.effective`: the field when set, derived otherwise, and never
    without a precheck."""

    @pytest.mark.parametrize("precheck,send_mail,mail_posture,expected", [
        # A connected account's watch, asking to send: the default is the posture.
        (WATCH_GMAIL, "policy", "", "correspondent"),
        (WATCH_IMAP, "policy", "", "correspondent"),
        ("istota-skill email watch --account=work", "policy", "", "correspondent"),
        # Mail it writes is held anyway: an ordinary limited job.
        (WATCH_GMAIL, "held", "", "owner"),
        # The bot mailbox has its own poller and gate; watch refuses it.
        ("istota-skill email watch --account bot", "policy", "", "owner"),
        # Not a watch.
        ("istota-skill kv get x", "policy", "", "owner"),
        ("test -s /tmp/x", "policy", "", "owner"),
        # The field decides when it is set.
        (WATCH_GMAIL, "policy", "owner", "owner"),
        (WATCH_GMAIL, "held", "correspondent", "correspondent"),
        ("test -s /tmp/x", "held", "correspondent", "correspondent"),
        # A stored value no parse wrote reads as unset.
        (WATCH_GMAIL, "policy", "bogus", "correspondent"),
        # No precheck: nothing to bind the posture to, whatever the field says.
        ("", "policy", "correspondent", "owner"),
        ("", "policy", "", "owner"),
    ])
    def test_the_table(self, precheck, send_mail, mail_posture, expected):
        assert job_posture.effective(
            precheck=precheck, send_mail=send_mail, mail_posture=mail_posture,
        ) == expected

    def test_the_default_is_what_the_field_overrides(self):
        """What the page needs to say that an explicit `owner` gave something up."""
        assert job_posture.derived(precheck=WATCH_GMAIL, send_mail="policy") == "correspondent"
        assert job_posture.derived(precheck=WATCH_GMAIL, send_mail="held") == "owner"


class TestTheTrigger:
    @pytest.mark.parametrize("trigger", [GMAIL_TRIGGER, IMAP_TRIGGER])
    def test_a_watch_trigger_parses(self, trigger):
        assert job_posture.parse_trigger(json.dumps(trigger)) == trigger

    @pytest.mark.parametrize("raw", [
        None, "", "not json", "[]", "null", "{}",
        json.dumps({**GMAIL_TRIGGER, "kind": "pop"}),
        json.dumps({**GMAIL_TRIGGER, "account": "work"}),
        json.dumps({**GMAIL_TRIGGER, "thread_id": ""}),
        json.dumps({**GMAIL_TRIGGER, "message_id": "../x"}),
        json.dumps({k: v for k, v in GMAIL_TRIGGER.items() if k != "thread_id"}),
        json.dumps({**IMAP_TRIGGER, "uid": True}),
        json.dumps({**IMAP_TRIGGER, "uid": "42"}),
        json.dumps({**IMAP_TRIGGER, "uidvalidity": 0}),
        json.dumps({**IMAP_TRIGGER, "folder": ""}),
        json.dumps({**IMAP_TRIGGER, "account": ""}),
    ])
    def test_anything_else_does_not(self, raw):
        assert job_posture.parse_trigger(raw) is None


# ---------------------------------------------------------------- the reach


class TestThePostureReach:
    def test_it_keeps_the_correspondent_allowance_and_the_users_turn(self, conn, index):
        task = _occurrence(conn, _job(conn))
        reach = _reach(conn, task, index)
        allowance = room_scopes.correspondent_scopes(conn, USER, skill_index=index)
        assert reach.author == "own"
        assert reach.mail_trigger == GMAIL_TRIGGER
        assert reach.refusal is None
        assert "email" not in reach.withheld
        for scope in ("files", "memory", "google_workspace", ROOM_NOTES_WITHHELD):
            assert scope in reach.withheld
        assert reach.withheld >= room_scopes.all_scopes(index) - allowance.scopes
        assert reach.restricted and reach.isolated_browser

    def test_google_workspace_is_withheld_even_where_the_user_widened_it(self, conn, index):
        _profile(conn, correspondent_scopes='["google_workspace"]')
        widened = room_scopes.correspondent_scopes(conn, USER, skill_index=index)
        assert "google_workspace" in widened.scopes
        reach = _reach(conn, _occurrence(conn, _job(conn)), index)
        assert "google_workspace" in reach.withheld

    def test_the_jobs_egress_limit_still_applies(self, conn, index):
        job_id = _job(conn)
        row = egress.job_row_by_subject(conn, USER, "cron:enquiries")
        egress.add_grant(conn, USER, "cron:enquiries", f"mail:{egress.job_digest(row)}",
                         decided_via="cli", skill_index=index)
        reach = _reach(conn, _occurrence(conn, job_id), index)
        assert reach.egress_hosts == frozenset()
        assert reach.egress_subject == "cron:enquiries"
        assert reach.send_mail_policy is True

    @pytest.mark.parametrize("chosen,loads", [("on", True), ("off", False)])
    def test_user_md_follows_the_users_choice(self, conn, index, chosen, loads):
        _profile(conn, correspondent_user_md=chosen)
        reach = _reach(conn, _occurrence(conn, _job(conn)), index)
        assert reach.standing_memory_loads is loads
        assert "memory" in reach.withheld

    def test_the_web_tools_follow_the_allowance(self, conn, index):
        assert _reach(conn, _occurrence(conn, _job(conn)), index).web_tools_load is False
        _profile(conn, correspondent_scopes='["web"]')
        assert _reach(conn, _occurrence(conn, _job(conn, name="b")), index).web_tools_load is True

    def test_an_imap_trigger_binds_the_same_way(self, conn, index):
        task = _occurrence(conn, _job(conn, precheck=WATCH_IMAP), trigger=IMAP_TRIGGER)
        assert _reach(conn, task, index).mail_trigger == IMAP_TRIGGER

    def test_a_subtask_and_a_retry_copy_take_the_occurrences_posture(self, conn, index):
        root = _occurrence(conn, _job(conn))
        for source_type in ("subtask", "scheduled"):
            child = db.get_task(conn, db.create_task(
                conn, prompt="p", user_id=USER, source_type=source_type,
                parent_task_id=root.id, conversation_token=ROOM,
            ))
            reach = _reach(conn, child, index)
            assert reach.mail_trigger == GMAIL_TRIGGER
            assert "files" in reach.withheld

    def test_a_job_whose_row_went_keeps_the_posture_its_trigger_shows(self, conn, index):
        job_id = _job(conn)
        task = _occurrence(conn, job_id)
        conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,))
        reach = _reach(conn, task, index)
        assert reach.mail_trigger == GMAIL_TRIGGER
        assert "files" in reach.withheld


class TestWithoutATrigger:
    @pytest.mark.parametrize("raw", ["", "not json", json.dumps({"kind": "gmail"})])
    def test_a_posture_task_with_no_usable_trigger_is_refused(self, conn, index, raw):
        task = _occurrence(conn, _job(conn), raw=raw)
        if raw == "":
            conn.execute("UPDATE tasks SET trigger_key = NULL WHERE id = ?", (task.id,))
            task = db.get_task(conn, task.id)
        reach = _reach(conn, task, index)
        assert reach.refusal == job_posture.POSTURE_WITHOUT_TRIGGER
        assert reach.withheld >= room_scopes.all_scopes(index)
        assert reach.mail_trigger is None
        assert reach.standing_memory_loads is False

    def test_execute_task_refuses_it_before_the_model(self, conn, tmp_path, monkeypatch):
        from unittest.mock import Mock

        from istota import executor

        config = Config(
            db_path=tmp_path / "istota.db", temp_dir=tmp_path / "temp",
            workspace_path=tmp_path / "mount", users={USER: UserConfig(timezone="UTC")},
        )
        (tmp_path / "mount").mkdir()
        monkeypatch.setattr(executor, "make_brain", Mock(side_effect=AssertionError("refused first")))
        monkeypatch.setattr(executor, "build_prompt", Mock(side_effect=AssertionError("refused first")))
        task = _occurrence(conn, _job(conn), raw="")
        conn.execute("UPDATE tasks SET trigger_key = NULL WHERE id = ?", (task.id,))
        conn.commit()
        task = db.get_task(conn, task.id)
        ok, text, *_ = executor.execute_task(task, config, [])
        assert (ok, text) == (False, job_posture.POSTURE_WITHOUT_TRIGGER)


class TestNotThePosture:
    """Each control runs as the ordinary limited job it is."""

    def _ordinary(self, reach):
        assert reach.mail_trigger is None and reach.refusal is None
        assert "files" not in reach.withheld and "memory" not in reach.withheld

    def test_an_explicit_owner(self, conn, index):
        self._ordinary(_reach(conn, _occurrence(conn, _job(conn, mail_posture="owner")), index))

    def test_a_job_that_holds_its_mail(self, conn, index):
        self._ordinary(_reach(conn, _occurrence(conn, _job(conn, send_mail="held")), index))

    def test_a_job_with_no_precheck(self, conn, index):
        task = _occurrence(conn, _job(conn, precheck=""), trigger=None)
        self._ordinary(_reach(conn, task, index))

    def test_the_precheck_task_itself(self, conn, index):
        """`email watch` reads the account as the job's own limited task."""
        task = _occurrence(conn, _job(conn), trigger=None, job_phase=db.JOB_PHASE_PRECHECK)
        self._ordinary(_reach(conn, task, index))

    def test_a_turn_in_chat(self, conn, index):
        task = db.get_task(conn, db.create_task(
            conn, prompt="p", user_id=USER, source_type="talk", trigger_key=json.dumps(GMAIL_TRIGGER),
        ))
        self._ordinary(_reach(conn, task, index))


class TestAReadFailure:
    def test_it_withholds_everything(self, conn, index, monkeypatch):
        task = _occurrence(conn, _job(conn))

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(room_scopes, "job_mail_posture", fails)
        reach = _reach(conn, task, index)
        assert reach.withheld >= room_scopes.all_scopes(index)
        assert reach.standing_memory_loads is False

    def test_strict_raises(self, conn, index, monkeypatch):
        task = _occurrence(conn, _job(conn))

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(room_scopes, "job_mail_posture", fails)
        with pytest.raises(sqlite3.OperationalError):
            _reach(conn, task, index, strict=True)


class TestTheOtherSeams:
    def test_no_group_material_reaches_it(self, conn, index):
        db.create_group(conn, "family", kind="family", display_name="F", created_by="operator")
        db.add_group_member(conn, "family", USER, added_by="operator")
        posture = _occurrence(conn, _job(conn), conversation_token=None)
        control = _occurrence(conn, _job(conn, name="b", mail_posture="owner"), conversation_token=None)
        assert room_scopes.task_group_ids(conn, control) == ["family"]
        assert room_scopes.task_group_ids(conn, posture) == []

    def test_the_trigger_reaches_the_proxy_and_never_the_model(self, tmp_path, monkeypatch):
        from istota.config import load_config
        from istota.executor import _task_reach
        from istota.sandbox import task_env

        (tmp_path / "db").mkdir()
        (tmp_path / "temp").mkdir()
        (tmp_path / "mount" / "Users" / USER).mkdir(parents=True)
        path = tmp_path / "config.toml"
        path.write_text(
            f'db_path = "{tmp_path / "db" / "istota.db"}"\n'
            f'temp_dir = "{tmp_path / "temp"}"\n'
            f'workspace_path = "{tmp_path / "mount"}"\n'
            f"[users.{USER}]\n"
            'email_addresses = ["alice@test.invalid"]\n'
        )
        config = load_config(path)
        db.init_db(config.db_path)
        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        monkeypatch.setenv(job_posture.TRIGGER_VAR, "planted")
        with db.get_db(config.db_path) as c:
            posture = _occurrence(c, _job(c))
            control = _occurrence(c, _job(c, name="b", mail_posture="owner"))
            c.commit()

        def runtime(task):
            reach = _task_reach(config, None, task, index)
            temp = config.temp_dir / USER
            control_dir = config.temp_dir / ".control" / USER / f"task_{task.id}"
            temp.mkdir(parents=True, exist_ok=True)
            control_dir.mkdir(parents=True, exist_ok=True)
            return task_env.build_task_runtime(
                config, task, user_temp_dir=temp, control_dir=control_dir, task_attempt=1,
                selected_skills=["email"], skill_index=index, is_admin=False, user_resources=[],
                user_config=config.users.get(USER), site_rules=SiteRules(), discovered_calendars=[],
                withheld_scopes=reach.withheld, restricted=reach.restricted,
                turn_author=reach.author, isolated_browser=reach.isolated_browser,
                egress_hosts=reach.egress_hosts, egress_withheld=reach.egress_withheld,
                send_mail_policy=reach.send_mail_policy, mail_trigger=reach.mail_trigger,
            )

        bound = runtime(posture)
        assert json.loads(bound.proxy_ctx.base_env[job_posture.TRIGGER_VAR]) == GMAIL_TRIGGER
        assert job_posture.TRIGGER_VAR not in bound.env
        assert bound.proxy_ctx.base_env["ISTOTA_TURN_AUTHOR"] == "own"
        unbound = runtime(control)
        assert job_posture.TRIGGER_VAR not in unbound.proxy_ctx.base_env
        assert job_posture.TRIGGER_VAR not in unbound.env


class TestNothingReachesTheUsersMemory:
    """A posture task's author stays `own`, so every writer that admits a task by
    `turn_author == "own"` would learn from an answer a stranger's mail steered.
    Each asks `scopes.in_job_mail_posture` too; an owner job is the control."""

    POSTURE_ANSWER = "posture answer about the flat"
    OWNER_ANSWER = "owner answer about the flat"

    @pytest.fixture
    def config(self, tmp_path):
        cfg = Config(
            db_path=tmp_path / "app.db", temp_dir=tmp_path / "temp",
            workspace_path=None, users={USER: UserConfig(timezone="UTC")},
        )
        db.init_db(cfg.db_path)
        return cfg

    def _pair(self, conn):
        posture = _occurrence(conn, _job(conn))
        owner = _occurrence(conn, _job(conn, name="b", mail_posture="owner"))
        db.update_task_status(conn, posture.id, "completed", result=self.POSTURE_ANSWER)
        db.update_task_status(conn, owner.id, "completed", result=self.OWNER_ANSWER)
        conn.commit()
        return db.get_task(conn, posture.id), db.get_task(conn, owner.id)

    def test_the_predicate(self, conn, monkeypatch):
        posture, owner = self._pair(conn)
        chat = db.get_task(conn, db.create_task(conn, prompt="p", user_id=USER, source_type="talk"))
        assert room_scopes.in_job_mail_posture(conn, posture) is True
        assert room_scopes.in_job_mail_posture(conn, owner) is False
        assert room_scopes.in_job_mail_posture(conn, chat) is False

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(room_scopes, "job_mail_posture", fails)
        assert room_scopes.in_job_mail_posture(conn, chat) is True

    def test_the_nightly_extraction_leaves_it_out(self, config):
        from istota.memory.sleep_cycle import format_day_data

        with db.get_db(config.db_path) as c:
            tasks = list(self._pair(c))
            data = format_day_data(config, c, USER, tasks)
        assert self.OWNER_ANSWER in data
        assert self.POSTURE_ANSWER not in data

    def test_the_rooms_extraction_leaves_it_out(self, config):
        from istota.memory.sleep_cycle import format_channel_data

        with db.get_db(config.db_path) as c:
            tasks = list(self._pair(c))
            data = format_channel_data(config, c, tasks)
        assert self.OWNER_ANSWER in data
        assert self.POSTURE_ANSWER not in data

    def test_a_reindex_leaves_it_out(self, config):
        from unittest.mock import patch

        from istota.memory.search import reindex_all

        with db.get_db(config.db_path) as c:
            self._pair(c)
            with patch("istota.memory.search.ensure_vec_table", return_value=False):
                reindex_all(c, config, USER, lookback_days=1)
            blob = "\n".join(r[0] for r in c.execute("SELECT content FROM memory_chunks"))
        assert self.OWNER_ANSWER in blob
        assert self.POSTURE_ANSWER not in blob

    def test_the_index_verb_refuses_it(self, config, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import patch

        from istota.skills.memory_search import cmd_index_conversation

        with db.get_db(config.db_path) as c:
            posture, owner = self._pair(c)
        monkeypatch.setenv("ISTOTA_DB_PATH", str(config.db_path))
        monkeypatch.setenv("ISTOTA_USER_ID", USER)
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            refused = cmd_index_conversation(SimpleNamespace(task_id=posture.id))
            indexed = cmd_index_conversation(SimpleNamespace(task_id=owner.id))
        assert refused["reason"] == "not_owner_turn"
        assert indexed["status"] == "ok" and indexed["chunks_inserted"] > 0


class TestTheDeferredDrain:
    """The posture's model-writable directory keeps what a correspondent's turn
    keeps, less the bot mailbox's `email output` reply."""

    @pytest.fixture
    def config(self, tmp_path):
        cfg = Config(
            db_path=tmp_path / "app.db", temp_dir=tmp_path / "temp",
            workspace_path=tmp_path / "mount", users={USER: UserConfig(timezone="UTC")},
        )
        (tmp_path / "mount").mkdir()
        db.init_db(cfg.db_path)
        return cfg

    def _kept(self, config, **job):
        from istota.scheduler import _narrowed_turn_kept_suffixes

        with db.get_db(config.db_path) as c:
            task = _occurrence(c, _job(c, **job))
            c.commit()
        return _narrowed_turn_kept_suffixes(config, task)

    def test_the_posture_keeps_its_list(self, config):
        from istota.scheduler import JOB_POSTURE_KEPT_SUFFIXES

        kept = self._kept(config)
        assert kept is not None
        assert "email_output" not in kept and "kv_ops" not in kept
        assert "user_alerts" in kept
        assert kept <= frozenset(JOB_POSTURE_KEPT_SUFFIXES)

    def test_control_an_owner_job_replays_everything(self, config):
        assert self._kept(config, mail_posture="owner") is None


# ---------------------------------------------------------------- enforcement
#
# Stage 6: what a posture task may do once it runs. The email CLI is the first
# check and the skill proxy's channels hold if it is bypassed; both read the
# trigger from the proxy's snapshot of `TRIGGER_VAR`, never from the model. The
# CLI cases are driven through `main` with Gmail on an HTTP mock transport and
# the real proxy on the private channel (`test_email_skill_accounts`' fixtures).

from tests import test_email_skill_accounts as accounts_tests  # noqa: E402
from tests.support.gmail_headers import gmail_block, received_by_gmail  # noqa: E402

store = accounts_tests.store
channel = accounts_tests.channel
google = accounts_tests.google
imap = accounts_tests.imap
run = accounts_tests.run
GMAIL_TOKEN = accounts_tests.GMAIL_TOKEN
GMAIL_READONLY = accounts_tests.GMAIL_READONLY
GMAIL_MODIFY = accounts_tests.GMAIL_MODIFY

STRANGER = "lee@example.org"
THREAD = GMAIL_TRIGGER["thread_id"]
TRIGGER_ID = GMAIL_TRIGGER["message_id"]
JOB_SENT_ID = "m0job"


def _unstamped(message):
    """``message`` with Gmail's block removed again."""
    headers = message["payload"]["headers"]
    first = next(i for i, h in enumerate(headers) if h["name"] == "Subject")
    del headers[:first]


def _thread_messages():
    """The trigger's Gmail thread, in the order Gmail received it: the user's own
    earlier mail to somebody else, a third party's, the stranger's message, this
    job's reply, another job's, and the stranger's answer to the job."""
    message = accounts_tests._gmail_message
    thread = [
        message("m0old", thread=THREAD, subject="Flat", sender="alice@gmail.example",
                labels=("SENT",)),
        message("m0dan", thread=THREAD, subject="Re: Flat", sender="dana@example.org"),
        message(TRIGGER_ID, thread=THREAD, subject="Re: Flat", sender=f"Lee <{STRANGER}>"),
        message(JOB_SENT_ID, thread=THREAD, subject="Re: Flat", sender="alice@gmail.example",
                labels=("SENT",)),
        message("m0oth", thread=THREAD, subject="Re: Flat", sender="alice@gmail.example",
                labels=("SENT",)),
        message("m1fol", thread=THREAD, subject="Re: Flat", sender=STRANGER),
        message("m9far", thread="t9far", subject="Elsewhere", sender=STRANGER),
    ]
    for minute, m in enumerate(thread):
        m["internalDate"] = str(1780000000000 + minute * 60_000)
        if "SENT" not in m["labelIds"]:
            received_by_gmail(m)
    return thread


def _set_sender(message, sender):
    for header in message["payload"]["headers"]:
        if header["name"] == "From":
            header["value"] = sender


@pytest.fixture
def gmail_api(google, monkeypatch):
    """Gmail on a mock transport holding the trigger's thread; every request recorded."""
    import httpx

    from istota.mail import gmail_api as api

    google["grant"]([GMAIL_MODIFY])
    messages = {m["id"]: m for m in _thread_messages()}
    calls: list = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/upload/gmail/v1/users/me/messages/send":
            meta, _ = accounts_tests._uploaded(request)
            sent = {"id": "m2rep", "threadId": meta.get("threadId") or "t2new",
                    "labelIds": ["SENT"],
                    "payload": {"headers": [{"name": "Message-ID", "value": "<m2rep@x>"}]}}
            messages["m2rep"] = sent
            return httpx.Response(200, json={"id": "m2rep", "threadId": sent["threadId"]})
        path = request.url.path.removeprefix("/gmail/v1/users/me/")
        parts = path.split("/")
        if path == "profile":
            return httpx.Response(200, json={"emailAddress": "alice@gmail.example"})
        if parts[0] == "threads":
            return httpx.Response(200, json={"id": parts[1], "messages": [
                m for m in messages.values() if m["threadId"] == parts[1]
            ]})
        if parts[0] == "messages" and len(parts) == 2 and parts[1] in messages:
            return httpx.Response(200, json=messages[parts[1]])
        return httpx.Response(404, json={"error": {"message": "not found"}})

    monkeypatch.setattr(api, "new_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    return {"calls": calls, "messages": messages, **google}


@pytest.fixture
def posture(store, google, monkeypatch, tmp_path):
    """A posture occurrence in the account tests' database, and a way to start the
    email skill's private channel for it, with the trigger in the proxy's
    snapshot and in the CLI's environment (which is that snapshot)."""
    import socket
    import threading

    from istota.config import UserConfig
    from istota.credentials import google_tokens
    from istota.sandbox.host_paths import TURN_AUTHOR_VAR
    from istota.sandbox.skill_proxy import SkillProxy

    config = store["config"]
    config.users[USER] = UserConfig(email_addresses=["alice@gmail.example"],
                                    outbound_approval="off")
    config.email.outbound_approval_floor = "off"
    with db.get_db(store["path"]) as c:
        job_id = _job(c)
        other_job = _job(c, name="other")
        task = _occurrence(c, job_id)
        c.commit()
    narrowed: list = []

    def narrowed_token_for(conn, cfg, user_id, scopes):
        narrowed.append((user_id, tuple(scopes)))
        return GMAIL_TOKEN

    monkeypatch.setattr(google_tokens, "narrowed_token_for", narrowed_token_for)
    opened: list = []

    def proxy(trigger=GMAIL_TRIGGER, *, gmail_granted=True, raw=None, task_id=None):
        base_env = {TURN_AUTHOR_VAR: "own"}
        value = raw if raw is not None else (
            job_posture.trigger_env_value(trigger) if trigger is not None else None
        )
        if value is not None:
            base_env[job_posture.TRIGGER_VAR] = value
        if gmail_granted:
            base_env[job_posture.GMAIL_GRANTED_VAR] = "1"
        return SkillProxy(tmp_path / "proxy.sock", {}, base_env, config=config,
                          user_id=USER, task_id=task_id or task.id)

    def start(trigger=GMAIL_TRIGGER, **kwargs):
        served = proxy(trigger, **kwargs)
        client, server = socket.socketpair()
        worker = threading.Thread(target=served._serve_credential_channel, args=(server,),
                                  kwargs={"skill": "email"})
        worker.start()
        opened.append((client, server, worker))
        monkeypatch.setenv("ISTOTA_CRED_FD", str(client.fileno()))
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task.id))
        if job_posture.TRIGGER_VAR in served.base_env:
            monkeypatch.setenv(job_posture.TRIGGER_VAR, served.base_env[job_posture.TRIGGER_VAR])
        return served

    yield {"task": task, "job_id": job_id, "other_job": other_job, "start": start,
           "proxy": proxy, "narrowed": narrowed, "config": config, **store}
    for client, server, worker in opened:
        client.close()
        worker.join(3)
        server.close()
        assert not worker.is_alive()


def _record_job_sends(posture):
    with db.get_db(posture["path"]) as c:
        job_posture.record_job_send(
            c, user_id=USER, scheduled_job_id=posture["job_id"], account="gmail",
            gmail_thread_id=THREAD, gmail_message_id=JOB_SENT_ID,
        )
        job_posture.record_job_send(
            c, user_id=USER, scheduled_job_id=posture["other_job"], account="gmail",
            gmail_thread_id=THREAD, gmail_message_id="m0oth",
        )
        c.commit()


REFUSED_ON_GMAIL = [
    ["list"],
    ["search", "from:lee"],
    ["from-senders", "--senders", STRANGER],
    ["newsletters", "--sources", "example.org"],
    ["send", "--to", STRANGER, "--subject", "s", "--body", "b"],
    ["forward", TRIGGER_ID, "--to", STRANGER],
    ["mark", TRIGGER_ID, "read", "--confirmed"],
    ["delete", TRIGGER_ID, "--confirmed"],
    ["folders"],
    ["watch", "--account", "gmail"],
    ["output", "--body", "b"],
    ["signup-inbox", "--slug", "x"],
    ["alias", "list"],
    # Another message, another account, another folder.
    ["read", "m0old"],
    ["read", "m0old", "--account", "gmail"],
    ["read", TRIGGER_ID, "--account", "work"],
    ["read", TRIGGER_ID, "--account", "bot"],
    ["read", TRIGGER_ID, "--folder", "SENT"],
    ["thread", "m0old"],
    ["reply", "m0dan", "--body", "b"],
    ["reply-all", "m0old", "--body", "b"],
    ["read", TRIGGER_ID, "--scope", "all"],
    # The headers and the source name more than the message does.
    ["read", TRIGGER_ID, "--headers"],
    ["read", TRIGGER_ID, "--raw"],
]


class TestTheVerbGuard:
    """Only the trigger's own message, on the trigger's own account, is reached;
    every other verb and id is refused before anything is fetched."""

    @pytest.mark.parametrize("argv", REFUSED_ON_GMAIL, ids=lambda a: " ".join(a))
    def test_refused_before_any_fetch(self, posture, gmail_api, imap, capsys, argv):
        posture["start"]()
        code, out = run(capsys, *argv)
        assert code == 1, out
        assert out["reason"] == "posture_refused"
        assert gmail_api["calls"] == []
        assert imap["calls"] == []
        assert posture["narrowed"] == []
        assert gmail_api["minted"] == []

    def test_read_of_the_trigger_is_served_with_a_narrowed_token(self, posture, gmail_api, capsys):
        posture["start"]()
        code, out = run(capsys, "read", TRIGGER_ID)
        assert code == 0, out
        assert out["account"] == "gmail" and out["email"]["id"] == TRIGGER_ID
        assert posture["narrowed"] == [(USER, (GMAIL_MODIFY,))]
        assert gmail_api["minted"] == []

    def test_the_trigger_account_may_be_named(self, posture, gmail_api, capsys):
        posture["start"]()
        code, out = run(capsys, "read", TRIGGER_ID, "--account", "gmail")
        assert code == 0, out

    def test_accounts_is_always_answered(self, posture, gmail_api, capsys):
        posture["start"]()
        code, out = run(capsys, "accounts")
        assert code == 0, out

    def test_a_reply_to_the_trigger_goes_out_on_its_thread(self, posture, gmail_api, capsys):
        posture["start"]()
        code, out = run(capsys, "reply", TRIGGER_ID, "--body", "Viewings are on Tuesdays.")
        assert code == 0, out
        assert out["thread_id"] == THREAD

    def test_attachments_of_the_trigger_only(self, posture, monkeypatch):
        from istota.skills import email as email_skill

        monkeypatch.setenv(job_posture.TRIGGER_VAR, job_posture.trigger_env_value(GMAIL_TRIGGER))
        parser = email_skill.build_parser()
        allowed = parser.parse_args(["attachments", TRIGGER_ID, "--dest", "/tmp/x"])
        email_skill._bind_to_the_trigger(allowed)
        assert allowed.account == "gmail"
        refused = parser.parse_args(["attachments", "m0old", "--dest", "/tmp/x"])
        with pytest.raises(SystemExit):
            email_skill._bind_to_the_trigger(refused)

    def test_an_unreadable_trigger_refuses_every_verb(self, posture, gmail_api, capsys):
        posture["start"](raw="not json")
        for argv in (["accounts"], ["read", TRIGGER_ID]):
            code, out = run(capsys, *argv)
            assert (code, out["reason"]) == (1, "posture_refused")
        assert gmail_api["calls"] == []

    def test_control_an_ordinary_turn_reads_another_message(self, channel, gmail_api, capsys):
        """The same verb on an ordinary turn reaches Gmail: the guard is what refused it."""
        code, out = run(capsys, "read", "m0old", "--account", "gmail")
        assert code == 0, out
        assert gmail_api["calls"]


class TestTheVerbGuardOnImap:
    TRIGGER = {**IMAP_TRIGGER, "uidvalidity": 9}  # what the fake mailbox reports

    @pytest.mark.parametrize("argv", [
        ["read", "43"],
        ["read", "042"],
        ["read", "42", "--account", "home"],
        ["read", "42", "--account", "gmail"],
        ["read", "42", "--folder", "Archive"],
        ["read", "42", "--headers"],
        ["read", "42", "--raw"],
        ["thread", "42"],
        ["reply", "41", "--body", "b"],
        ["list", "--account", "work"],
    ], ids=lambda a: " ".join(a))
    def test_refused_before_any_fetch(self, posture, imap, capsys, argv):
        posture["start"](self.TRIGGER)
        code, out = run(capsys, *argv)
        assert (code, out["reason"]) == (1, "posture_refused"), out
        assert imap["calls"] == []

    def test_the_trigger_uid_in_its_folder_is_read(self, posture, imap, capsys):
        imap["mailbox"].fetch.return_value = [accounts_tests._message(uid="42")]
        posture["start"](self.TRIGGER)
        code, out = run(capsys, "read", "42")
        assert code == 0, out
        assert out["account"] == "work" and out["folder"] == "INBOX"

    def test_a_folder_whose_uids_restarted_is_refused(self, posture, imap, capsys):
        """UIDVALIDITY 7 at the trigger, 9 now: uid 42 may be another message."""
        posture["start"](IMAP_TRIGGER)
        code, out = run(capsys, "read", "42")
        assert (code, out["reason"]) == (1, "posture_refused"), out
        imap["mailbox"].fetch.assert_not_called()


class TestTheThreadFilter:
    """#1325 decision 7: a stranger who threads into an old conversation sees
    their own messages and this job's, never the user's other mail there."""

    def test_only_the_senders_messages_and_this_jobs(self, posture, gmail_api, capsys):
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert code == 0, out
        assert sorted(m["id"] for m in out["messages"]) == sorted([TRIGGER_ID, "m1fol", JOB_SENT_ID])

    def test_before_the_job_has_replied_only_the_trigger(self, posture, gmail_api, capsys):
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert code == 0, out
        assert [m["id"] for m in out["messages"]] == [TRIGGER_ID]

    @pytest.mark.parametrize("replied", [False, True])
    def test_a_sender_spoofing_a_participant_sees_none_of_their_earlier_mail(
        self, posture, gmail_api, capsys, replied,
    ):
        """`From` is the sender's to write. Mail threaded in under dana's address
        must not put dana's earlier message on the thread in front of the job."""
        _set_sender(gmail_api["messages"][TRIGGER_ID], "Dana <dana@example.org>")
        if replied:
            _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert code == 0, out
        ids = [m["id"] for m in out["messages"]]
        assert "m0dan" not in ids
        assert ids == ([TRIGGER_ID, JOB_SENT_ID] if replied else [TRIGGER_ID])

    def test_the_senders_later_mail_needs_gmails_clock_not_their_date(
        self, posture, gmail_api, capsys,
    ):
        """A `Date` header after the job's reply does not make an earlier message
        a later one; Gmail's own receive time decides."""
        early = gmail_api["messages"]["m0dan"]
        _set_sender(early, STRANGER)
        for header in early["payload"]["headers"]:
            if header["name"] == "Date":
                header["value"] = "Fri, 01 Jan 2100 00:00:00 +0000"
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert sorted(m["id"] for m in out["messages"]) == sorted([TRIGGER_ID, JOB_SENT_ID, "m1fol"])

    # `From` alone is the sender's to write (#1378): a later message counts as the
    # sender's only when Gmail itself recorded a DMARC pass for that domain.

    @pytest.mark.parametrize("results", [
        pytest.param("spf=pass smtp.mailfrom=x@evil.example;       dmarc=fail (p=REJECT "
                     "sp=REJECT dis=NONE) header.from=example.org", id="dmarc-fail"),
        pytest.param("dkim=pass header.i=@evil.example header.s=s1 header.b=aB1;       "
                     "spf=pass (google.com: domain of x@evil.example designates 192.0.2.9 as "
                     "permitted sender) smtp.mailfrom=x@evil.example", id="passes-for-another-domain"),
        pytest.param("dkim=pass header.i=@evil.example;       dmarc=pass (p=NONE) "
                     "header.from=evil.example", id="dmarc-of-another-domain"),
        pytest.param("dmarc=pass (p=NONE)", id="pass-tied-to-no-domain"),
    ])
    def test_a_later_message_gmail_did_not_verify_is_left_out(
        self, posture, gmail_api, capsys, results,
    ):
        forged = gmail_api["messages"]["m1fol"]
        _unstamped(forged)
        received_by_gmail(forged, "evil.example", results)
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert code == 0, out
        assert [m["id"] for m in out["messages"]] == [TRIGGER_ID, JOB_SENT_ID]
        assert out["left_out"] == 1
        assert "Gmail" in out["incomplete"]

    def test_a_verified_message_that_came_with_an_arc_chain_is_shown(
        self, posture, gmail_api, capsys,
    ):
        later = gmail_api["messages"]["m1fol"]
        _unstamped(later)
        received_by_gmail(later, results=(
            "dkim=pass header.i=@example.org header.s=s1 header.b=aB1;       arc=pass (i=1 "
            "spf=pass spfdomain=example.org dkim=pass dkdomain=example.org dmarc=pass "
            "fromdomain=example.org);       dmarc=pass (p=NONE) header.from=example.org"
        ))
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert "m1fol" in [m["id"] for m in out["messages"]]

    @pytest.mark.parametrize("shape", [
        "below-a-fail", "no-stamp-of-gmails", "fetched-from-another-mailbox",
        "no-header-at-all",
    ])
    def test_a_forged_stamp_does_not_verify(self, posture, gmail_api, capsys, shape):
        """The sender can copy Gmail's block word for word. What they cannot do is
        put it above what a server wrote on receipt."""
        forged = gmail_api["messages"]["m1fol"]
        _unstamped(forged)
        if shape == "no-stamp-of-gmails":
            forged["payload"]["headers"][:0] = [gmail_block("example.org")[-1]]
        elif shape != "no-header-at-all":
            received_by_gmail(forged)
        if shape == "below-a-fail":
            received_by_gmail(forged, "evil.example",
                               "dmarc=fail (p=NONE) header.from=example.org")
        elif shape == "fetched-from-another-mailbox":
            forged["payload"]["headers"][:0] = [
                {"name": "Received", "value": "by 2002:a05:1:2:: with POP3 id p1"},
                {"name": "Received", "value": "from evil.example (evil.example [192.0.2.9]) "
                                              "by mx.other.example with ESMTP id z9"},
            ]
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert code == 0, out
        assert [m["id"] for m in out["messages"]] == [TRIGGER_ID, JOB_SENT_ID]
        assert out["left_out"] == 1

    def test_a_from_naming_two_people_does_not_verify(self, posture, gmail_api, capsys):
        """Gmail's verdict names one domain, not which of the two it read."""
        _set_sender(gmail_api["messages"]["m1fol"], f"{STRANGER}, x@evil.example")
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert "m1fol" not in [m["id"] for m in out["messages"]]
        assert out["left_out"] == 1

    def test_an_unverified_trigger_is_shown_none_of_the_senders_later_mail(
        self, posture, gmail_api, capsys,
    ):
        """The other way round: mail under Lee's address that Gmail did not verify
        starts the job, and Lee's genuine mail stays out of the turn answering it."""
        trigger = gmail_api["messages"][TRIGGER_ID]
        _unstamped(trigger)
        received_by_gmail(trigger, "evil.example", "dmarc=fail (p=NONE) header.from=example.org")
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert code == 0, out
        assert [m["id"] for m in out["messages"]] == [TRIGGER_ID, JOB_SENT_ID]
        assert out["left_out"] == 1
        assert "the message you are answering" in out["incomplete"]
        assert out["sender_verified"] is False

    def test_nothing_left_out_says_nothing(self, posture, gmail_api, capsys):
        """Dana's and the user's mail on the thread is not counted: that it is
        there is not the sender's to learn."""
        _record_job_sends(posture)
        posture["start"]()
        code, out = run(capsys, "thread", TRIGGER_ID)
        assert "m1fol" in [m["id"] for m in out["messages"]]
        assert "left_out" not in out and "incomplete" not in out
        assert out["sender_verified"] is True

    def test_control_an_owner_turn_sees_the_whole_thread(self, channel, gmail_api, capsys):
        code, out = run(capsys, "thread", TRIGGER_ID, "--account", "gmail")
        assert code == 0, out
        assert len(out["messages"]) == 6


class TestMailJobSends:
    def test_a_jobs_gmail_send_is_recorded(self, posture, gmail_api, capsys):
        posture["start"]()
        code, out = run(capsys, "reply", TRIGGER_ID, "--body", "Viewings are on Tuesdays.")
        assert code == 0, out
        with db.get_db(posture["path"]) as c:
            rows = [tuple(r) for r in c.execute(
                "SELECT user_id, scheduled_job_id, account, gmail_thread_id, gmail_message_id "
                "FROM mail_job_sends")]
        assert rows == [(USER, posture["job_id"], "gmail", THREAD, "m2rep")]

    def test_a_send_of_a_task_with_no_job_records_nothing(self, posture, gmail_api, capsys):
        from istota.mail import send as mail_send

        with db.get_db(posture["path"]) as c:
            chat = db.create_task(c, prompt="p", user_id=USER, source_type="talk")
            c.commit()
        sender = mail_send.Sender(backend="gmail_api", kind="gmail", email_config=None,
                                  from_addr="alice@gmail.example", gmail_token=GMAIL_TOKEN)
        mail = mail_send.OutboundMail(to=(STRANGER,), subject="s", body="b",
                                      gmail_thread_id=THREAD)
        sent = mail_send.deliver(posture["config"], user_id=USER, sender=sender, mail=mail,
                                 origin="user", limited=False, task_id=chat)
        assert sent.gmail_message_id == "m2rep"
        with db.get_db(posture["path"]) as c:
            assert c.execute("SELECT COUNT(*) FROM mail_job_sends").fetchone()[0] == 0

    def test_old_records_are_pruned(self, conn):
        job_posture.record_job_send(conn, user_id=USER, scheduled_job_id=1, account="gmail",
                                    gmail_thread_id=THREAD, gmail_message_id="m1",
                                    sent_at="2000-01-01T00:00:00Z")
        job_posture.record_job_send(conn, user_id=USER, scheduled_job_id=1, account="gmail",
                                    gmail_thread_id=THREAD, gmail_message_id="m2")
        assert job_posture.prune_job_sends(conn, 30) == 1
        assert job_posture.job_sent_message_ids(
            conn, user_id=USER, scheduled_job_id=1, account="gmail", gmail_thread_id=THREAD,
        ) == {"m2"}

    def test_the_cleanup_pass_prunes_them_with_usage(self, tmp_path):
        from istota.config import EmailConfig as AppEmailConfig
        from istota.config import SchedulerConfig
        from istota.scheduler import run_cleanup_checks

        config = Config(db_path=tmp_path / "c.db", email=AppEmailConfig(enabled=False),
                        scheduler=SchedulerConfig(usage_retention_days=30),
                        temp_dir=tmp_path / "temp")
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as c:
            job_posture.record_job_send(c, user_id=USER, scheduled_job_id=1, account="gmail",
                                        gmail_thread_id=THREAD, gmail_message_id="m1",
                                        sent_at="2000-01-01T00:00:00Z")
        run_cleanup_checks(config)
        with db.get_db(config.db_path) as c:
            assert c.execute("SELECT COUNT(*) FROM mail_job_sends").fetchone()[0] == 0


def _ask(proxy, payload):
    import socket
    import threading

    client, server = socket.socketpair()
    worker = threading.Thread(target=proxy._serve_credential_channel, args=(server,),
                              kwargs={"skill": "email"})
    worker.start()
    try:
        client.settimeout(3)
        client.sendall(json.dumps(payload).encode() + b"\n")
        return json.loads(client.makefile("rb").readline())
    finally:
        client.close()
        worker.join(3)
        server.close()


class TestTheChannels:
    """The proxy reads the posture from its own snapshot and holds if the CLI is
    bypassed: no other account, and Gmail only with the job's grant, narrowed."""

    def _gmail(self, purpose="read"):
        return {"type": "gmail_token", "purpose": purpose}

    def test_a_read_token_carries_the_gmail_scope_the_grant_holds(self, posture, google):
        google["grant"]([GMAIL_READONLY])
        assert _ask(posture["proxy"](), self._gmail()) == {"token": GMAIL_TOKEN}
        assert posture["narrowed"] == [(USER, (GMAIL_READONLY,))]
        assert google["minted"] == []

    def test_a_send_token_carries_gmail_modify_only(self, posture, google):
        google["grant"]([GMAIL_MODIFY, accounts_tests.DRIVE_READONLY])
        assert _ask(posture["proxy"](), self._gmail("send")) == {"token": GMAIL_TOKEN}
        assert posture["narrowed"] == [(USER, (GMAIL_MODIFY,))]

    def test_without_the_jobs_grant_gmail_is_refused(self, posture, google):
        google["grant"]([GMAIL_MODIFY])
        reply = _ask(posture["proxy"](gmail_granted=False), self._gmail())
        assert reply == {"ok": False, "reason": "gmail_not_granted_to_task"}
        assert posture["narrowed"] == []

    def test_an_imap_trigger_gets_no_gmail_token(self, posture, google):
        google["grant"]([GMAIL_MODIFY])
        reply = _ask(posture["proxy"](IMAP_TRIGGER), self._gmail())
        assert reply == {"ok": False, "reason": "posture_refused"}

    def test_an_unreadable_trigger_gets_nothing(self, posture, google):
        google["grant"]([GMAIL_MODIFY])
        reply = _ask(posture["proxy"](raw="{}"), self._gmail())
        assert reply == {"ok": False, "reason": "posture_refused"}
        reply = _ask(posture["proxy"](raw="{}"), {
            "type": "mail_account", "account_id": posture["work"], "purpose": "read"})
        assert reply == {"ok": False, "reason": "posture_refused"}

    def test_google_refusing_the_narrowing_refuses_the_call(self, posture, google, monkeypatch):
        from istota.credentials import google_tokens

        google["grant"]([GMAIL_MODIFY])

        def refuses(*args, **kwargs):
            raise google_tokens.NarrowingRefused(google_tokens.NARROWING_REFUSED)

        monkeypatch.setattr(google_tokens, "narrowed_token_for", refuses)
        reply = _ask(posture["proxy"](), self._gmail())
        assert reply == {"ok": False, "reason": "gmail_narrowing_refused"}
        assert google["minted"] == []

    def test_control_a_non_posture_task_keeps_every_refusal(self, posture, google):
        from istota.sandbox.host_paths import WITHHELD_SCOPES_VAR
        from istota.sandbox.skill_proxy import SkillProxy

        google["grant"]([GMAIL_MODIFY])
        withheld = SkillProxy(posture["path"].parent / "p.sock", {},
                              {WITHHELD_SCOPES_VAR: "google_workspace"},
                              config=posture["config"], user_id=USER, task_id=posture["task"].id)
        reply = _ask(withheld, self._gmail())
        assert reply == {"ok": False, "reason": "gmail_not_granted_to_task"}
        # The grant marker without a trigger is nothing.
        marker_only = SkillProxy(posture["path"].parent / "q.sock", {},
                                 {WITHHELD_SCOPES_VAR: "google_workspace",
                                  job_posture.GMAIL_GRANTED_VAR: "1"},
                                 config=posture["config"], user_id=USER,
                                 task_id=posture["task"].id)
        assert _ask(marker_only, self._gmail())["reason"] == "gmail_not_granted_to_task"
        assert posture["narrowed"] == []

    def test_a_mail_account_on_a_gmail_trigger_is_refused(self, posture):
        posture["config"].mail_accounts = accounts_tests.MailAccountsConfig(enabled=True)
        reply = _ask(posture["proxy"](), {
            "type": "mail_account", "account_id": posture["work"], "purpose": "read"})
        assert reply == {"ok": False, "reason": "posture_refused"}

    def test_only_the_imap_triggers_own_account(self, posture):
        posture["config"].mail_accounts = accounts_tests.MailAccountsConfig(enabled=True)
        proxy = posture["proxy"](IMAP_TRIGGER)
        reply = _ask(proxy, {"type": "mail_account", "account_id": posture["home"],
                             "purpose": "read"})
        assert reply == {"ok": False, "reason": "posture_refused"}
        served = _ask(proxy, {"type": "mail_account", "account_id": posture["work"],
                              "purpose": "read"})
        assert "imap" in served


class TestTheGmailGrantSignal:
    """The posture withholds `google_workspace` always, so the job's own
    `skill:google_workspace` grant reaches the channel by its own marker."""

    def test_a_limited_job_without_the_grant(self, conn, index):
        assert _reach(conn, _occurrence(conn, _job(conn)), index).posture_gmail is False

    def test_a_limited_job_with_the_grant(self, conn, index):
        job_id = _job(conn)
        egress.add_grant(conn, USER, "cron:enquiries", "skill:google_workspace",
                         decided_via="cli", skill_index=index)
        reach = _reach(conn, _occurrence(conn, job_id), index)
        assert reach.posture_gmail is True
        assert "google_workspace" in reach.withheld

    def test_an_open_job(self, conn, index):
        job_id = _job(conn)
        row = egress.job_row_by_subject(conn, USER, "cron:enquiries")
        egress.add_grant(conn, USER, "cron:enquiries", f"open:{egress.job_digest(row)}",
                         decided_via="cli", skill_index=index)
        assert _reach(conn, _occurrence(conn, job_id), index).posture_gmail is True

    def test_an_open_job_answering_a_stranger_gets_no_host_grants(self, conn, index):
        """#1335 widened a Full job's CONNECT list with its grants. A stranger's mail
        drives this one with open WebFetch, so an endpoint grant would hand it the LAN. A
        site an admin allowed for everyone is none of its either."""
        conn.execute("INSERT INTO site_rules (host, rule, set_by, set_at) "
                     "VALUES ('img.example.com', 'allow', 'carol', 'x')")
        job_id = _job(conn)
        row = egress.job_row_by_subject(conn, USER, "cron:enquiries")
        egress.add_grant(conn, USER, "cron:enquiries", "news.example.com",
                         decided_via="cli", skill_index=index)
        egress.add_grant(conn, USER, "cron:enquiries", f"open:{egress.job_digest(row)}",
                         decided_via="cli", skill_index=index)
        reach = _reach(conn, _occurrence(conn, job_id), index)
        assert reach.mail_trigger is not None
        assert reach.egress_hosts is None
        assert reach.granted_hosts == frozenset()
        assert reach.egress_subject is None

    def test_never_outside_the_posture(self, conn, index):
        egress.add_grant(conn, USER, "cron:enquiries", "skill:google_workspace",
                         decided_via="cli", skill_index=index)
        task = _occurrence(conn, _job(conn, mail_posture="owner"))
        assert _reach(conn, task, index).posture_gmail is False


# ---------------------------------------------------------------- the narrowed token


class TestTheNarrowedToken:
    """`google_tokens.narrowed_token_for`: one refresh asking for a subset of the
    grant, handed out and never stored, so gws keeps the user's wider token."""

    @pytest.fixture
    def tokens(self, tmp_path, monkeypatch):
        from istota.config import GoogleWorkspaceConfig

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
        config = Config(db_path=tmp_path / "t.db", google_workspace=GoogleWorkspaceConfig(
            enabled=True, client_id="id", client_secret="secret",
            scopes=[GMAIL_MODIFY, accounts_tests.DRIVE_READONLY],
        ))
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as c:
            db.upsert_google_token(c, USER, "wide-token", "refresh-token", "2099-01-01T00:00:00",
                                   json.dumps([GMAIL_MODIFY, accounts_tests.DRIVE_READONLY]))
            c.commit()
        return config

    def _post(self, monkeypatch, response):
        import httpx

        posted = []

        def post(url, data=None, timeout=None):
            posted.append(data)
            return response if isinstance(response, httpx.Response) else response(data)

        monkeypatch.setattr("httpx.post", post)
        return posted

    def _row(self, config):
        with db.get_db(config.db_path) as c:
            return db.get_google_token(c, USER)

    def test_minted_with_the_subset_and_not_stored(self, tokens, monkeypatch):
        import httpx

        from istota.credentials import google_tokens

        before = self._row(tokens)
        posted = self._post(monkeypatch, httpx.Response(200, json={
            "access_token": "narrow-token", "expires_in": 3600, "scope": GMAIL_MODIFY}))
        with db.get_db(tokens.db_path) as c:
            assert google_tokens.narrowed_token_for(c, tokens, USER, [GMAIL_MODIFY]) == "narrow-token"
        assert posted[0]["scope"] == GMAIL_MODIFY
        assert self._row(tokens) == before

    def test_invalid_scope_raises_and_leaves_the_row(self, tokens, monkeypatch):
        import httpx

        from istota.credentials import google_tokens

        before = self._row(tokens)
        self._post(monkeypatch, httpx.Response(400, json={"error": "invalid_scope"}))
        with db.get_db(tokens.db_path) as c:
            with pytest.raises(google_tokens.NarrowingRefused):
                google_tokens.narrowed_token_for(c, tokens, USER, [GMAIL_MODIFY])
        assert self._row(tokens) == before

    def test_an_answer_wider_than_asked_is_refused(self, tokens, monkeypatch):
        import httpx

        from istota.credentials import google_tokens

        self._post(monkeypatch, httpx.Response(200, json={
            "access_token": "wide", "expires_in": 3600,
            "scope": f"{GMAIL_MODIFY} {accounts_tests.DRIVE_READONLY}"}))
        with db.get_db(tokens.db_path) as c:
            with pytest.raises(google_tokens.NarrowingRefused):
                google_tokens.narrowed_token_for(c, tokens, USER, [GMAIL_MODIFY])

    def test_a_scope_outside_the_grant_asks_google_nothing(self, tokens, monkeypatch):
        from istota.credentials import google_tokens

        posted = self._post(monkeypatch, lambda data: pytest.fail("asked Google"))
        with db.get_db(tokens.db_path) as c:
            assert google_tokens.narrowed_token_for(c, tokens, USER, [GMAIL_READONLY]) is None
            assert google_tokens.narrowed_token_for(c, tokens, USER, []) is None
        assert posted == []
