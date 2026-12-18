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
                user_config=config.users.get(USER), discovered_calendars=[],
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
