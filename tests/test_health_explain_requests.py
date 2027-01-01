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

from istota import db
from istota.config import Config, UserConfig
from istota.health import explain_requests, explainer
from istota.health._migrate import ensure_initialised
from istota.health.routes import get_user_context, require_auth, router
from istota.health.workspace import synthesize_health_context
from istota.lib.rate_limit import SlidingWindow
from istota.webui import daemon_requests, shutdown

from .support.web_requests import answer_at_once, answer_waiting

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
    monkeypatch.setattr(daemon_requests, "LOOK_SECONDS", 0)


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
    """Answers each request on a thread of its own, as the daemon does."""
    leave = daemon_requests.queue
    threads = []

    def leave_and_answer(*args, **kwargs):
        request_id = leave(*args, **kwargs)
        threads.append(threading.Thread(target=_answer, args=(config,)))
        threads[-1].start()
        return request_id

    monkeypatch.setattr(daemon_requests, "queue", leave_and_answer)
    yield
    for thread in threads:
        thread.join(10)


def _answer(config) -> None:
    answer_waiting(config, explain_requests.LANE)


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


def _work_waiting(config) -> bool:
    with db.get_db(config.db_path) as conn:
        return daemon_requests.work_waiting(
            conn, explain_requests.EXPLAIN_NAMESPACE, keep=explain_requests.KEEP_SECONDS)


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
            _answer(config)

        monkeypatch.setattr(
            daemon_requests, "time", SimpleNamespace(monotonic=monotonic, sleep=between_looks),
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
        monkeypatch.setattr(daemon_requests, "time", SimpleNamespace(
            monotonic=monotonic, sleep=lambda _s: pytest.fail("waited while stopping")))
        assert explain_requests.ask(config, "alice", FIELDS) is None
        assert _rows(config) == []

    def test_an_answer_that_beat_the_deadline_is_the_answer(self, config, monkeypatch):
        """The daemon answered between the last look and taking the request back."""
        monkeypatch.setattr(explain_requests, "WAIT_SECONDS", 0)
        monkeypatch.setattr(explainer, "_call_brain", lambda *a, **k: json.dumps(ANSWER))
        leave = daemon_requests.queue

        def leave_and_answer(*args, **kwargs):
            request_id = leave(*args, **kwargs)
            _answer(config)
            return request_id

        monkeypatch.setattr(daemon_requests, "queue", leave_and_answer)
        assert explain_requests.ask(config, "alice", FIELDS) == ANSWER
        assert _rows(config) == []

    def test_a_user_may_not_fill_the_queue(self, ctx, config, monkeypatch, caplog):
        monkeypatch.setattr(explain_requests, "WAIT_SECONDS", 0)
        for _ in range(explain_requests.MAX_PENDING_PER_USER):
            _leave(config)
        assert _get(ctx, config).json()["source"] == "fallback"
        assert len(_rows(config)) == explain_requests.MAX_PENDING_PER_USER
        # Another user's requests are no reason to refuse.
        explain_requests.ask(config, "bob", FIELDS)
        assert "health_explain_unanswered user=bob" in caplog.text

    def test_a_database_that_cannot_be_written_is_the_general_text(
        self, ctx, config, monkeypatch,
    ):
        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        with monkeypatch.context() as patched:
            patched.setattr(daemon_requests, "queue", locked)
            assert _get(ctx, config).json()["source"] == "fallback"
        monkeypatch.setattr(explainer, "_call_brain", lambda *a, **k: json.dumps(ANSWER))
        answer_at_once(monkeypatch, explain_requests.LANE)
        assert _get(ctx, config).json()["source"] == "generated"

    def test_a_look_that_fails_takes_the_request_back(self, config, monkeypatch):
        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(daemon_requests, "_read_state", locked)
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


class TestWhenTheNextVisitMayAsk:
    """The hour's hold (#1433) is for an answer that was no good, not for no answer."""

    def _explain(self, ctx, config, name="Examplase"):
        return explainer.get_or_generate(ctx, config=config, **{**FIELDS, "name": name})["source"]

    def test_a_third_marker_at_once_is_asked_the_next_time(self, ctx, config, brain, monkeypatch):
        sources = []
        waiting = [
            threading.Thread(target=lambda name=name: sources.append(self._explain(ctx, config, name)))
            for name in ("Examplase", "Samplin")
        ]
        for thread in waiting:
            thread.start()
        deadline = monotonic() + 10
        while len(_rows(config)) < len(waiting):
            assert monotonic() < deadline

        assert self._explain(ctx, config, "Mockerol") == "fallback"

        _answer(config)
        for thread in waiting:
            thread.join(10)
        assert sources == ["generated", "generated"]
        answer_at_once(monkeypatch, explain_requests.LANE)
        assert self._explain(ctx, config, "Mockerol") == "generated"

    def test_a_daemon_restarted_while_the_model_ran(self, ctx, config, monkeypatch):
        def restarted(*args, **kwargs):
            daemon_requests.answer_left_over(config, explain_requests.EXPLAIN_NAMESPACE)
            return json.dumps(ANSWER)

        monkeypatch.setattr(explainer, "_call_brain", restarted)
        answer_at_once(monkeypatch, explain_requests.LANE)
        assert self._explain(ctx, config) == "fallback"
        monkeypatch.setattr(explainer, "_call_brain", lambda *a, **k: json.dumps(ANSWER))
        assert self._explain(ctx, config) == "generated"

    def test_a_daemon_that_is_down_is_given_up_early(self, ctx, config, brain, monkeypatch):
        assert explain_requests.TAKE_SECONDS <= 10
        monkeypatch.setattr(explain_requests, "TAKE_SECONDS", 0.02)
        assert self._explain(ctx, config) == "fallback"
        assert _rows(config) == []
        answer_at_once(monkeypatch, explain_requests.LANE)
        assert self._explain(ctx, config) == "generated"

    @pytest.mark.parametrize("begun, again", [(True, "fallback"), (False, "generated")])
    def test_a_model_still_running_at_the_end_was_asked(
        self, ctx, config, brain, monkeypatch, begun, again,
    ):
        """And one whose turn had not come was not."""
        leave = daemon_requests.queue

        def leave_and_take(*args, **kwargs):
            request_id = leave(*args, **kwargs)
            with db.get_db(config.db_path) as conn:
                daemon_requests.take(
                    conn, explain_requests.EXPLAIN_NAMESPACE, within=5, keep=60)
                if begun:
                    assert daemon_requests.begin(
                        conn, explain_requests.EXPLAIN_NAMESPACE, request_id)
            return request_id

        with monkeypatch.context() as patched:
            patched.setattr(daemon_requests, "queue", leave_and_take)
            patched.setattr(explain_requests, "WAIT_SECONDS", 0)
            assert self._explain(ctx, config) == "fallback"
        answer_at_once(monkeypatch, explain_requests.LANE)
        assert self._explain(ctx, config) == again


class TestTheDaemonHalf:
    @pytest.mark.parametrize("changed", [
        {"name": None}, {"name": ""}, {"display_name": 7}, {"direction": "weird"},
        {"unit": ["U/L"]}, {"ref_low": "11"}, {"ref_high": True}, {"category": {}},
    ])
    def test_a_field_of_the_wrong_type_runs_nothing(self, config, brain, changed):
        request_id = _leave(config, **changed)
        _answer(config)
        assert brain == []
        assert _result(config, request_id) == {}

    def test_fields_that_may_be_missing_are(self, config, brain):
        request_id = _leave(config, unit=None, ref_low=None, ref_high=None, category=None)
        _answer(config)
        assert _result(config, request_id) == ANSWER

    @pytest.mark.parametrize("raw", [None, "", "not json", '{"summary": "ok"}'])
    def test_a_model_that_gave_nothing_usable_is_an_empty_answer(self, config, monkeypatch, raw):
        monkeypatch.setattr(explainer, "_call_brain", lambda *a, **k: raw)
        request_id = _leave(config)
        _answer(config)
        assert _result(config, request_id) == {}

    def test_another_users_answer_is_not_handed_out(self, config, brain):
        request_id = _leave(config)
        _answer(config)
        assert _result(config, request_id, user="bob") is None
        assert _result(config, request_id) == ANSWER


class TestHowLongARowStays:
    def test_an_answer_to_a_request_taken_back_is_not_written(self, config, monkeypatch):
        request_id = _leave(config)

        def call(*args, **kwargs):
            assert daemon_requests.withdraw(
                config, explain_requests.EXPLAIN_NAMESPACE, request_id)
            return json.dumps(ANSWER)

        monkeypatch.setattr(explainer, "_call_brain", call)
        _answer(config)
        assert _rows(config) == []

    @pytest.mark.parametrize("answered", [False, True])
    def test_a_row_whose_web_process_died_is_cleared_with_no_run(
        self, config, brain, monkeypatch, answered,
    ):
        _leave(config)
        if answered:
            _answer(config)
            brain.clear()
        _age(config, explain_requests.KEEP_SECONDS + 2)

        assert _work_waiting(config)
        _answer(config)

        assert _rows(config) == []
        assert brain == []
        assert not _work_waiting(config)

    def test_a_fresh_answer_is_left_for_its_reader(self, config, brain):
        request_id = _leave(config)
        _answer(config)
        assert not _work_waiting(config)
        _answer(config)
        assert _result(config, request_id) == ANSWER

    def test_what_was_asked_is_not_stored_while_the_model_runs(self, config, monkeypatch):
        stored = []

        def call(*args, **kwargs):
            stored.extend(_rows(config))
            return json.dumps(ANSWER)

        monkeypatch.setattr(explainer, "_call_brain", call)
        _leave(config)
        _answer(config)
        [row] = stored
        assert "Examplase" not in row["value"] and "U/L" not in row["value"]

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
            _answer(config)
        _leave(config, unit=["U/L"])
        _answer(config)
        for _ in range(explain_requests.MAX_PENDING_PER_USER):
            _leave(config)
        explain_requests.ask(config, "alice", FIELDS)

        # Every way out logged something, so the check below has lines to read.
        assert "health_explain_unanswered" in caplog.text
        assert "health_explain_too_many" in caplog.text
        assert "health_explain_request_refused" in caplog.text
        assert "web_request_failed" in caplog.text
        for said in ("Examplase", "11.5", "U/L", "Enzymes", "Recent exercise"):
            assert said not in caplog.text
