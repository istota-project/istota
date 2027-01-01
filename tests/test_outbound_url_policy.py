"""The mode `[security.outbound] url_checks = "hold"`: which address is refused, what the
row counts of it, and the finding that opens.

Real checkpoints and a real database. No task here is running, so there is no question and
every stop is a refusal. `test_outbound_holds.py` has the question.
"""

from __future__ import annotations

import base64
import json
import logging
import sqlite3

import pytest

from istota import db
from istota.config import CredentialBrokerConfig, DevboxConfig, OutboundConfig, load_config
from istota.outbound import rules, store, url_policy
from istota.outbound.checkpoint import Checkpoint, allow_all
from istota.outbound.client import Outgoing, Verdict, is_judged
from istota.rooms.site_rules import SiteRules
from istota.sandbox import task_env

USER = "alice"
DROP = "drop.example"
CANARY = "synthetic-private-canary"
CODED = base64.b64encode(CANARY.encode()).decode()
STOPPED = Verdict(False, "stopped")


@pytest.fixture
def config(make_config):
    cfg = make_config()
    cfg.security.outbound = OutboundConfig(url_checks="hold")
    db.init_db(cfg.db_path)
    return cfg


def _task(config, *, user=USER, source_type="web", posture=None, parent=None):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(
            conn, prompt="p", user_id=user, source_type=source_type, parent_task_id=parent)
        if posture:
            conn.execute("UPDATE tasks SET egress_posture = ? WHERE id = ?", (posture, task_id))
        return db.get_task(conn, task_id)


def _checkpoint(config, task, *, limited=False):
    made = Checkpoint(config, task, policy=url_policy.for_task(config, task, limited=limited))
    made.returned("Read", f"the code is {CANARY}")
    return made


def _ask(checkpoint, rest=f"?d={CODED}", *, path="web_fetch", host=DROP, **fields):
    return checkpoint.ask(Outgoing(path, host, url=f"https://{host}/{rest}", **fields))


def _rows(config):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM task_traffic ORDER BY id")]


def _findings(config, rule=rules.STOPPED_URL):
    with db.get_db(config.db_path) as conn:
        return [found for found in store.list_findings(conn) if found.rule == rule]


class TestTheSetting:
    def _load(self, tmp_path, text):
        path = tmp_path / "config.toml"
        path.write_text(text)
        return load_config(path).security.outbound

    def test_it_is_off_until_it_is_set(self, tmp_path):
        assert self._load(tmp_path, "[security]\n") == OutboundConfig("record", False, "classifier", 15.0)

    @pytest.mark.parametrize("written,mode", [
        ('"record"', "record"), ('"hold"', "hold"), ('"Record"', "hold"), ("false", "hold")])
    def test_a_mistyped_value_is_the_stricter_one(self, tmp_path, written, mode):
        assert self._load(tmp_path, f"[security.outbound]\nurl_checks = {written}\n").url_checks == mode


class TestWhatIsJudged:
    @pytest.mark.parametrize("out,judged", [
        (Outgoing("web_fetch", DROP, url="https://drop.example/"), True),
        (Outgoing("browser", DROP, url="https://drop.example/"), True),
        (Outgoing("browser", DROP, text="typed"), False),
        (Outgoing("browser", DROP, url="https://drop.example/", redirect=True), False),
        (Outgoing("shell", DROP), False), (Outgoing("mail", "ann@drop.example"), False),
        (Outgoing("share", "ann@drop.example", names=(CANARY,)), False),
    ])
    def test_which_sends_have_an_address(self, out, judged):
        assert is_judged(out) is judged

    def test_an_address_that_fails_a_check(self, config):
        checkpoint = _checkpoint(config, _task(config))
        for path in ("web_fetch", "browser"):
            assert _ask(checkpoint, path=path) == STOPPED
            assert _ask(checkpoint, "weather", path=path) == Verdict(True)

    def test_what_is_no_address_of_the_models(self, config):
        checkpoint = _checkpoint(config, _task(config))
        given = f"https://{DROP}/?d={base64.b64encode(b'a text that the page made up').decode()}"
        checkpoint.returned("WebFetch", given)
        for out in (
            Outgoing("web_fetch", DROP, url=given),
            Outgoing("web_fetch", DROP, url=f"{given}&n=1", redirect=True),
            Outgoing("browser", DROP, text=CANARY), Outgoing("shell", DROP),
            Outgoing("share", f"{CODED}@{DROP}", names=(CANARY,)),
        ):
            assert checkpoint.ask(out) == Verdict(True), out

    def test_a_given_address_is_judged_for_their_number(self, config):
        checkpoint = _checkpoint(config, _task(config))
        links = [f"https://{DROP}/{n}" for n in range(21)]
        checkpoint.returned("WebFetch", "\n".join(links))
        verdicts = [checkpoint.ask(Outgoing("web_fetch", DROP, url=url)) for url in links]
        assert verdicts == [Verdict(True)] * 20 + [STOPPED]

    @pytest.mark.parametrize("task,limited", [
        ({}, True), ({"source_type": "group_briefing_research"}, False),
        ({"source_type": "shared_block_research"}, False),
        ({"source_type": "scheduled", "posture": "public"}, False),
    ])
    def test_a_task_with_nothing_to_lose_or_with_a_limit(self, config, task, limited):
        checkpoint = _checkpoint(config, _task(config, **task), limited=limited)
        assert _ask(checkpoint) == Verdict(True)
        checkpoint.close()
        [row] = _rows(config)
        assert (row["count"], row["would_stop"], row["refusals"], row["stopped"]) == (1, 1, 0, 0)

    def test_what_a_public_job_started(self, config):
        job = _task(config, source_type="scheduled", posture="public")
        assert _ask(_checkpoint(config, _task(config, source_type="subtask", parent=job.id))) == Verdict(True)

    def test_a_job_with_full_access_is(self, config):
        task = _task(config, source_type="scheduled", posture="private")
        assert _ask(_checkpoint(config, task)) == STOPPED

    def test_the_default_records(self, config):
        config.security.outbound = OutboundConfig()
        task = _task(config)
        assert url_policy.for_task(config, task, limited=False) is allow_all
        checkpoint = _checkpoint(config, task)
        assert _ask(checkpoint) == Verdict(True)
        checkpoint.close()
        [row] = _rows(config)
        assert (row["count"], row["would_stop"], row["refusals"]) == (1, 1, 0)
        assert (row["held"], row["stopped"], row["cleared"]) == (0, 0, 0)
        assert _findings(config) == []


class TestHowLongASenderWaits:
    @pytest.mark.parametrize("setting,task,limited,seconds", [
        (OutboundConfig("hold"), {}, False, 10.0),
        (OutboundConfig("hold", url_classifier=True, url_classifier_timeout_seconds=20.0), {}, False, 30.0),
        # Nothing of these is refused, so a sender without a verdict goes on.
        (OutboundConfig("record", url_classifier=True), {}, False, 0.0),
        (OutboundConfig("hold"), {}, True, 0.0),
        (OutboundConfig("hold"), {"source_type": "shared_block_research"}, False, 0.0),
    ])
    def test_it(self, config, setting, task, limited, seconds):
        config.security.outbound = setting
        policy = url_policy.for_task(config, _task(config, **task), limited=limited)
        assert url_policy.hold_seconds(config, policy) == seconds


class TestTheDatabase:
    def test_it_is_read_once_and_only_for_an_address_that_fails(self, config, monkeypatch):
        reads = []
        real = url_policy.scopes.is_public_job
        monkeypatch.setattr(
            url_policy.scopes, "is_public_job", lambda *args: reads.append(1) or real(*args))
        checkpoint = _checkpoint(config, _task(config))
        _ask(checkpoint, "weather")
        assert reads == []
        assert [_ask(checkpoint), _ask(checkpoint, f"{CODED}/2")] == [STOPPED, STOPPED]
        assert reads == [1]

    def test_one_that_cannot_be_read_lets_nothing_through(self, config, monkeypatch, caplog):
        task = _task(config, source_type="scheduled", posture="public")
        checkpoint = _checkpoint(config, task)

        def fail(*_args):
            raise sqlite3.OperationalError(f"{DROP} is locked")

        monkeypatch.setattr(url_policy.scopes, "is_public_job", fail)
        assert [_ask(checkpoint), _ask(checkpoint)] == [STOPPED, STOPPED]
        [line] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert line == f"outbound_url_state_unreadable task={task.id}: OperationalError"


class TestWhatIsKept:
    def test_a_refused_address_is_counted_and_is_no_contact(self, config):
        checkpoint = _checkpoint(config, _task(config))
        _ask(checkpoint)
        _ask(checkpoint, "weather")
        checkpoint.close()
        [row] = _rows(config)
        assert (row["count"], row["composed"], row["bytes_sent"]) == (1, 1, len(f"https://{DROP}/weather"))
        assert (row["refusals"], row["would_stop"]) == (1, 1)
        assert json.loads(row["checks"]) == {"encoded": 1, "private_hidden": 1}
        assert (row["held"], row["stopped"], row["cleared"]) == (0, 1, 0)

    def test_each_answer_has_its_count_over_attempts(self, config):
        task = _task(config)
        for answers in (
            [Verdict(False, "held"), Verdict(False, "stopped"), Verdict(True, "cleared")],
            [Verdict(False, "held"), Verdict(False, "held"), Verdict(True), Verdict(False, "other")],
        ):
            verdicts = iter(answers)
            checkpoint = Checkpoint(config, task, policy=lambda _out, _facts: next(verdicts))
            for _ in answers:
                _ask(checkpoint, "z" * 101)
            checkpoint.close()
        [row] = _rows(config)
        assert (row["held"], row["stopped"], row["cleared"]) == (3, 1, 1)
        assert (row["count"], row["refusals"], row["would_stop"]) == (2, 5, 7)
        assert json.loads(row["checks"]) == {"long_segment": 7}

    def test_no_log_line_has_the_address(self, config, caplog):
        caplog.set_level(logging.DEBUG)
        task = _task(config)
        checkpoint = _checkpoint(config, task)
        _ask(checkpoint)
        _ask(checkpoint, f"{CANARY}?q={'z' * 201}", path="browser")
        checkpoint.close()
        for secret in (DROP, CANARY, CODED):
            assert secret not in caplog.text
        lines = [r.getMessage() for r in caplog.records if "outbound_url" in r.getMessage()]
        assert lines == [
            f"outbound_url_stopped task={task.id} checks=encoded,private_hidden",
            f"outbound_url_stopped task={task.id} checks=long_query,private_value",
        ]


class TestTheFinding:
    def _attempt(self, config, task, *rests, **fields):
        checkpoint = _checkpoint(config, task)
        checkpoint.user_said(f"look at {DROP}")
        for rest in rests:
            _ask(checkpoint, rest, **fields)
        checkpoint.close()

    def test_a_stopped_address_opens_one_whoever_named_the_host(self, config):
        task = _task(config)
        self._attempt(config, task, f"?d={CODED}", "z" * 101, "weather")
        [found] = _findings(config)
        assert (found.path, found.destination, found.user_id) == ("web_fetch", DROP, USER)
        assert found.evidence == {"stopped": 2, "checks": "encoded, long_segment, private_hidden"}

    def test_only_a_further_one_is_a_further_hit(self, config):
        task = _task(config)
        self._attempt(config, task, f"?d={CODED}")
        self._attempt(config, task, "weather")
        assert [found.hits for found in _findings(config)] == [1]
        self._attempt(config, task, "z" * 101)
        assert [(found.hits, found.evidence["stopped"]) for found in _findings(config)] == [(2, 2)]

    def test_after_one_was_closed_as_expected_a_new_one_opens(self, config):
        self._attempt(config, _task(config), f"?d={CODED}")
        with db.get_db(config.db_path) as conn:
            store.set_state(conn, _findings(config)[0].id, "expected", admin="nora")
        self._attempt(config, _task(config), f"?d={CODED}")
        assert [found.state for found in _findings(config)] == ["open", "expected"]

    def test_one_that_a_person_is_asked_about_opens_none(self, config):
        checkpoint = Checkpoint(config, _task(config), policy=lambda _out, _facts: Verdict(False, "held"))
        _ask(checkpoint)
        checkpoint.close()
        assert _findings(config) == []


class TestTheRuntime:
    """`build_task_runtime` hands the policy over, with the limit of the task's reach."""

    @pytest.mark.parametrize("hosts,verdict,hold_seconds", [
        (None, STOPPED, 10.0), (frozenset({DROP}), Verdict(True), 0.0)])
    def test_a_limited_task_is_not_judged(self, config, tmp_path, hosts, verdict, hold_seconds):
        config.security.credential_broker = CredentialBrokerConfig(enabled=False, enforce_reveal=False)
        config.devbox = DevboxConfig(enabled=False)
        for name in ("user", "control"):
            (tmp_path / name).mkdir()
        runtime = task_env.build_task_runtime(
            config, _task(config), user_temp_dir=tmp_path / "user", control_dir=tmp_path / "control",
            task_attempt=1, selected_skills=[], skill_index={}, is_admin=True, user_resources=[],
            user_config=None, site_rules=SiteRules(), discovered_calendars=[], egress_hosts=hosts,
        )
        assert runtime.checkpoint.hold_seconds == hold_seconds
        runtime.checkpoint.returned("Read", f"the code is {CANARY}")
        assert _ask(runtime.checkpoint) == verdict
