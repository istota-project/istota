"""The biomarker explainer between the web process and the daemon.

The web container can build no network namespace for the `claude` CLI, so the
explainer leaves its question for the daemon and waits. What a request carries
is health information, so this file also holds how long a row may stay.
"""

import contextlib
import json
import logging
import sqlite3
import threading
from time import monotonic
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota import db, scheduler
from istota.config import Config, UserConfig
from istota.health import explain_requests, explainer
from istota.health._migrate import ensure_initialised
from istota.health.routes import get_user_context, require_auth, router
from istota.health.workspace import synthesize_health_context
from istota.lib.rate_limit import SlidingWindow
from istota.webui import daemon_requests, shutdown

ANSWER = {
    "summary": "A high Examplase value may have many causes.",
    "causes": ["Recent exercise can raise it."],
    "mitigations": ["Consider a repeat test."],
}
FIELDS = {
    "name": "Examplase", "display_name": "Examplase (serum)", "direction": "high",
    "unit": "U/L", "ref_low": 11.5, "ref_high": 47, "category": "Enzymes",
}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(explainer, "_runs", SlidingWindow(explainer.RETRY_AFTER_SECONDS, 1))
    monkeypatch.setattr(explain_requests, "_LOOK_SECONDS", 0)


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return Config(
        db_path=path, temp_dir=tmp_path / "tmp",
        users={"alice": UserConfig(), "bob": UserConfig()},
    )


@pytest.fixture
def ctx(tmp_path):
    made = synthesize_health_context("alice", tmp_path / "workspace")
    ensure_initialised(made)
    return made


@pytest.fixture
def brain(monkeypatch):
    """The model call, which only the daemon half may make. Holds the prompts."""
    prompts = []

    def call(prompt, config, user_id=""):
        prompts.append((user_id, prompt))
        return json.dumps(ANSWER)

    monkeypatch.setattr(explainer, "_call_brain", call)
    return prompts


@pytest.fixture
def daemon(config, monkeypatch):
    """Answers each request on a thread of its own, as the gate does."""
    leave = explain_requests._leave_request
    threads = []

    def leave_and_answer(*args):
        request_id = leave(*args)
        threads.append(threading.Thread(target=explain_requests.answer_pending, args=(config,)))
        threads[-1].start()
        return request_id

    monkeypatch.setattr(explain_requests, "_leave_request", leave_and_answer)
    yield
    for thread in threads:
        thread.join(10)


def _rows(config) -> list[dict]:
    with db.get_db(config.db_path) as conn:
        return db.shared_kv_list(conn, explain_requests.EXPLAIN_NAMESPACE)


def _age(config, seconds: float) -> None:
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "UPDATE shared_kv SET updated_at = datetime('now', ?) WHERE namespace = ?",
            (f"-{seconds} seconds", explain_requests.EXPLAIN_NAMESPACE),
        )


def _leave(config, user="alice", **changed) -> str:
    return daemon_requests.queue(
        config, explain_requests.EXPLAIN_NAMESPACE, user, {**FIELDS, **changed}, max_pending=99,
    )


def _result(config, request_id, user="alice"):
    return daemon_requests.request_state(
        config, explain_requests.EXPLAIN_NAMESPACE, user, request_id,
    ).get("result")


def _get(ctx, config):
    app = FastAPI()
    app.include_router(router, prefix="/istota/api/health")
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_context] = lambda: ctx
    app.state.istota_config = config
    return TestClient(app).get("/istota/api/health/biomarkers/CO2/explainer?direction=high")


class TestTheRoundTrip:
    def test_the_route_returns_what_the_daemon_generated(self, ctx, config, brain, daemon):
        resp = _get(ctx, config)

        assert resp.status_code == 200
        assert resp.json()["source"] == "generated"
        assert {key: resp.json()[key] for key in ANSWER} == ANSWER
        [(user, prompt)] = brain
        assert user == "alice"
        assert "CO2" in prompt and "**high**" in prompt
        assert _rows(config) == []
        assert _get(ctx, config).json()["source"] == "cache"

    def test_the_wait_holds_no_transaction(self, ctx, config, brain, monkeypatch):
        """Between two looks a writer gets both databases, and no reader is left
        on either, which a checkpoint would report as busy."""
        looked = []

        def between_looks(_seconds):
            for path in (config.db_path, ctx.db_path):
                with contextlib.closing(sqlite3.connect(path, timeout=0)) as conn:
                    conn.execute("CREATE TABLE written_while_waiting (x)")
                    looked.append(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
            explain_requests.answer_pending(config)

        monkeypatch.setattr(
            explain_requests, "time", SimpleNamespace(monotonic=monotonic, sleep=between_looks),
        )
        assert _get(ctx, config).json()["source"] == "generated"
        assert looked == [0, 0]


class TestTheWebHalf:
    @pytest.fixture(autouse=True)
    def _no_model_here(self, monkeypatch):
        monkeypatch.setattr(
            "istota.brain.make_brain", lambda *a, **k: pytest.fail("the web half built a brain"),
        )

    def test_no_daemon_is_the_general_text_and_leaves_no_row(self, ctx, config, monkeypatch, caplog):
        monkeypatch.setattr(explain_requests, "WAIT_SECONDS", 0.05)
        assert _get(ctx, config).json()["source"] == "fallback"
        assert _rows(config) == []
        assert "health_explain_unanswered user=alice" in caplog.text

    def test_a_stopping_web_process_does_not_wait(self, config, monkeypatch):
        monkeypatch.setattr(shutdown, "_shutting_down", True)
        monkeypatch.setattr(
            daemon_requests, "request_state", lambda *a: pytest.fail("looked while stopping"),
        )
        assert explain_requests.ask(config, "alice", FIELDS) is None
        assert _rows(config) == []

    def test_an_answer_that_beat_the_deadline_is_the_answer(self, config, monkeypatch):
        """The daemon answered between the last look and taking the request back."""
        monkeypatch.setattr(explain_requests, "WAIT_SECONDS", 0)
        monkeypatch.setattr(explainer, "_call_brain", lambda *a, **k: json.dumps(ANSWER))
        leave = explain_requests._leave_request

        def leave_and_answer(*args):
            request_id = leave(*args)
            explain_requests.answer_pending(config)
            return request_id

        monkeypatch.setattr(explain_requests, "_leave_request", leave_and_answer)
        assert explain_requests.ask(config, "alice", FIELDS) == ANSWER
        assert _rows(config) == []

    def test_a_user_may_not_fill_the_queue(self, ctx, config):
        for _ in range(explain_requests.MAX_PENDING_PER_USER):
            _leave(config)
        assert _get(ctx, config).json()["source"] == "fallback"
        assert len(_rows(config)) == explain_requests.MAX_PENDING_PER_USER
        # Another user's requests are no reason to refuse.
        assert explain_requests._leave_request(config, "bob", FIELDS)

    def test_a_database_that_cannot_be_written_is_the_general_text(
        self, ctx, config, monkeypatch,
    ):
        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(daemon_requests, "queue", locked)
        assert _get(ctx, config).json()["source"] == "fallback"

    def test_a_look_that_fails_takes_the_request_back(self, config, monkeypatch):
        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(daemon_requests, "request_state", locked)
        assert explain_requests.ask(config, "alice", FIELDS) is None
        assert _rows(config) == []

    @pytest.mark.parametrize("answer", [
        "text", [], {}, {**ANSWER, "summary": 4}, {**ANSWER, "causes": []},
    ])
    def test_an_unusable_answer_is_not_stored(self, ctx, config, monkeypatch, answer):
        monkeypatch.setattr(explain_requests, "ask", lambda *a: answer)
        assert _get(ctx, config).json()["source"] == "fallback"
        monkeypatch.setattr(explain_requests, "ask", lambda *a: pytest.fail("asked again"))
        assert _get(ctx, config).json()["source"] == "fallback"


class TestTheDaemonHalf:
    @pytest.mark.parametrize("changed", [
        {"name": None}, {"name": ""}, {"display_name": 7}, {"direction": "weird"},
        {"unit": ["U/L"]}, {"ref_low": "11"}, {"ref_high": True}, {"category": {}},
    ])
    def test_a_field_of_the_wrong_type_runs_nothing(self, config, brain, changed):
        request_id = _leave(config, **changed)
        explain_requests.answer_pending(config)
        assert brain == []
        assert _result(config, request_id) == {}

    def test_fields_that_may_be_missing_are(self, config, brain):
        request_id = _leave(config, unit=None, ref_low=None, ref_high=None, category=None)
        explain_requests.answer_pending(config)
        assert _result(config, request_id) == ANSWER

    @pytest.mark.parametrize("raw", [None, "", "not json", '{"summary": "ok"}'])
    def test_a_model_that_gave_nothing_usable_is_an_empty_answer(self, config, monkeypatch, raw):
        monkeypatch.setattr(explainer, "_call_brain", lambda *a, **k: raw)
        request_id = _leave(config)
        explain_requests.answer_pending(config)
        assert _result(config, request_id) == {}

    def test_another_users_answer_is_not_handed_out(self, config, brain):
        request_id = _leave(config)
        explain_requests.answer_pending(config)
        assert _result(config, request_id, user="bob") is None
        assert _result(config, request_id) == ANSWER

    def test_the_gate_spawns_only_when_there_is_work(self, config, monkeypatch):
        spawned = []
        monkeypatch.setattr(
            scheduler, "_spawn_background_check", lambda name, *a, **k: spawned.append(name),
        )
        scheduler.poll_health_explain_requests(config, {})
        assert spawned == []
        _leave(config)
        scheduler.poll_health_explain_requests(config, {})
        assert spawned == ["health-explain-request"]


class TestHowLongARowStays:
    def test_an_answer_to_a_request_taken_back_is_not_written(self, config, monkeypatch):
        request_id = _leave(config)

        def call(*args, **kwargs):
            daemon_requests.withdraw(config, explain_requests.EXPLAIN_NAMESPACE, request_id)
            return json.dumps(ANSWER)

        monkeypatch.setattr(explainer, "_call_brain", call)
        explain_requests.answer_pending(config)
        assert _rows(config) == []

    @pytest.mark.parametrize("answered", [False, True])
    def test_a_row_whose_web_process_died_is_cleared_with_no_run(
        self, config, brain, monkeypatch, answered,
    ):
        _leave(config)
        if answered:
            explain_requests.answer_pending(config)
            brain.clear()
        _age(config, explain_requests.KEEP_SECONDS + 2)

        assert explain_requests.work_waiting(config)
        explain_requests.answer_pending(config)

        assert _rows(config) == []
        assert brain == []
        assert not explain_requests.work_waiting(config)

    def test_a_fresh_answer_is_left_for_its_reader(self, config, brain):
        request_id = _leave(config)
        explain_requests.answer_pending(config)
        assert not explain_requests.work_waiting(config)
        explain_requests.answer_pending(config)
        assert _result(config, request_id) == ANSWER

    def test_a_request_that_grew_old_behind_another_is_not_run(self, config, monkeypatch):
        """The user of the second one has been shown the general text already."""
        runs = []

        def call(prompt, _config, user_id=""):
            runs.append(user_id)
            _age(config, explain_requests.KEEP_SECONDS + 2)
            return json.dumps(ANSWER)

        monkeypatch.setattr(explainer, "_call_brain", call)
        _leave(config)
        _leave(config, user="bob")
        explain_requests.answer_pending(config)
        assert len(runs) == 1
        assert [r for r in _rows(config) if r["key"].startswith("request:")] == []

    def test_no_log_line_names_the_marker_or_its_range(self, config, monkeypatch, caplog):
        caplog.set_level(logging.DEBUG)
        monkeypatch.setattr(explain_requests, "WAIT_SECONDS", 0.02)
        explain_requests.ask(config, "alice", FIELDS)

        for outcome in (json.dumps(ANSWER), "not json", RuntimeError("no model")):
            def call(*args, _outcome=outcome, **kwargs):
                if isinstance(_outcome, Exception):
                    raise _outcome
                return _outcome

            monkeypatch.setattr(explainer, "_call_brain", call)
            _leave(config)
            explain_requests.answer_pending(config)
        _leave(config, unit=["U/L"])
        explain_requests.answer_pending(config)
        for _ in range(explain_requests.MAX_PENDING_PER_USER):
            _leave(config)
        explain_requests.ask(config, "alice", FIELDS)

        # Every way out logged something, so the check below has lines to read.
        assert "health_explain_unanswered" in caplog.text
        assert "health_explain_too_many" in caplog.text
        assert "health_explain_request_refused" in caplog.text
        assert "daemon_request_failed" in caplog.text
        for said in ("Examplase", "11.5", "U/L", "Enzymes", "Recent exercise"):
            assert said not in caplog.text
