"""The web process's classifiers, asked of the daemon.

On `claude_code` a classifier is a tool-less `claude` run, and the web container
can build no network namespace for it. So the web process leaves the prompt for
the daemon and waits. The `claude` here is a stand-in for `subprocess.run` that
notes which thread started it: only the daemon's may.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest

from istota import db, executor, scheduler
from istota.config import (
    BrainConfig, Config, LoaderMap, NativeBrainConfig, SecurityConfig, SpeechGateConfig,
    UserConfig,
)
from istota.health import explain_requests, explainer
from istota.outbound import url_policy
from istota.outbound.checkpoint import Facts
from istota.outbound.client import Outgoing
from istota.sandbox import cli_proxy
from istota.webui import cli_requests, daemon_answers, daemon_requests, shutdown

from .support.web_requests import answer_waiting
from .test_draft_notices import wa_config as _wa_config
from .test_narrow_completer import _envelope

SRC = Path(cli_requests.__file__).parents[1]
wa_config = _wa_config
PROMPT = "Does the message about the Examplaria ferry need an answer?"


@pytest.fixture
def config(tmp_path):
    cfg = Config(
        db_path=tmp_path / "istota.db", temp_dir=tmp_path / "temp",
        users={"alice": UserConfig(), "bob": UserConfig()},
    )
    cfg.temp_dir.mkdir()
    db.init_db(cfg.db_path)
    return cfg


@pytest.fixture
def web_container(monkeypatch):
    """This process as the stack's web container: Linux, and bwrap can make nothing."""
    monkeypatch.setattr(cli_proxy, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
    with cli_requests.web_process():
        yield


class _Cli:
    """Stands in for the `claude` CLI and answers with ``answer(prompt)``."""

    def __init__(self):
        self.runs: list[SimpleNamespace] = []
        self.answer = lambda prompt: f"about: {prompt}"

    def __call__(self, cmd, *, input=None, timeout=None, **_kwargs):
        self.runs.append(SimpleNamespace(
            model=cmd[cmd.index("--model") + 1], prompt=input, timeout=timeout,
            thread=threading.current_thread().name,
        ))
        return subprocess.CompletedProcess(
            cmd, returncode=0, stdout=_envelope(self.answer(input)), stderr="",
        )

    def started_by_the_daemon(self) -> bool:
        return all(run.thread.startswith("web-request") for run in self.runs)


@pytest.fixture
def cli(monkeypatch):
    stand_in = _Cli()
    monkeypatch.setattr("istota.brain.claude_code.subprocess.run", stand_in)
    return stand_in


@pytest.fixture
def daemon(config, monkeypatch):
    """The daemon's half, running, with the lanes the scheduler starts."""
    monkeypatch.setattr(daemon_requests, "LOOK_SECONDS", 0.002)
    monkeypatch.setattr(daemon_answers, "LOOK_SECONDS", 0.002)
    stop = daemon_answers.start(config, scheduler.web_request_lanes())
    yield
    stop()


def _gate(config, user_id="alice"):
    return executor.build_speech_gate_completer(config, user_id=user_id, source_type="web")


def _rows(config, namespace=cli_requests.NAMESPACE) -> list[dict]:
    with db.get_db(config.db_path) as conn:
        return db.shared_kv_list(conn, namespace)


def _usage(config) -> list[tuple]:
    with db.get_db(config.db_path) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT origin, user_id, source_type, task_id, output_tokens FROM task_usage")]


def _leave(config, user="alice", **changed) -> str:
    fields = {"prompt": PROMPT, "source_type": "web", "origin": "speech_gate", **changed}
    return daemon_requests.queue(
        config, cli_requests.NAMESPACE, user, fields, max_pending=99,
    )


def _result(config, request_id, user="alice"):
    return daemon_requests.request_state(
        config, cli_requests.NAMESPACE, user, request_id,
    ).get("result")


def _age(config, seconds) -> None:
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "UPDATE shared_kv SET updated_at = datetime('now', ?)", (f"-{seconds} seconds",),
        )


def _on_threads(*calls) -> list:
    """Each call on a thread of its own, all at once, and what they returned."""
    answers = [None] * len(calls)

    def run(at, call):
        answers[at] = call()

    threads = [threading.Thread(target=run, args=(at, call)) for at, call in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert not any(thread.is_alive() for thread in threads)
    return answers


class TestTheRoundTrip:
    def test_the_daemon_runs_the_cli_and_the_caller_gets_its_answer(
        self, config, web_container, cli, daemon,
    ):
        assert _gate(config)(PROMPT) == f"about: {PROMPT}"
        [run] = cli.runs
        assert cli.started_by_the_daemon()
        assert run.prompt == PROMPT
        assert _rows(config) == []
        # Once, by the process that ran it, under the caller's own origin.
        assert _usage(config) == [("speech_gate", "alice", "web", None, 7)]

    @pytest.mark.parametrize("origin", ["speech_gate", "reply_answer"])
    def test_it_runs_what_the_web_process_would_have_run(self, config, web_container, cli, origin):
        config.speech_gate = SpeechGateConfig(model="smart", timeout_seconds=11.0)
        config.email.draft_reply_model = "fast"
        config.email.draft_reply_timeout_seconds = 7.0
        call = executor.web_classifier_calls(config)[origin]
        executor.run_narrow_cli(
            config, PROMPT, user_id="alice", source_type="web", origin=origin, **call,
        )
        request_id = _leave(config, origin=origin)
        answer_waiting(config, cli_requests.LANE)

        here, there = cli.runs
        assert (there.model, there.prompt) == (here.model, here.prompt)
        assert here.timeout - 1 <= there.timeout <= here.timeout
        assert _result(config, request_id) == {"text": f"about: {PROMPT}"}

    def test_two_users_at_once_each_get_their_own(self, config, web_container, cli, daemon):
        assert _on_threads(*[
            lambda user=user, n=n: _gate(config, user)(f"{user} {n}")
            for n in range(3) for user in ("alice", "bob")
        ]) == [f"about: {user} {n}" for n in range(3) for user in ("alice", "bob")]
        assert sorted(row[1] for row in _usage(config)) == ["alice"] * 3 + ["bob"] * 3

    def test_an_answer_is_handed_to_its_own_user_alone(self, config, cli):
        request_id = _leave(config)
        answer_waiting(config, cli_requests.LANE)
        assert _result(config, request_id, user="bob") is None
        assert _result(config, request_id) == {"text": f"about: {PROMPT}"}

    def test_a_cli_that_failed_is_no_answer(self, config, web_container, daemon, monkeypatch):
        monkeypatch.setattr(
            "istota.brain.claude_code.subprocess.run",
            lambda cmd, **_k: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no model"),
        )
        assert _gate(config)(PROMPT) is None
        assert _rows(config) == []


class TestWhenItIsUsed:
    def _ran_here(self, config, cli) -> None:
        assert _gate(config)(PROMPT) == f"about: {PROMPT}"
        assert [run.thread for run in cli.runs] == [threading.current_thread().name]
        assert _rows(config) == []

    @pytest.fixture(autouse=True)
    def _no_daemon(self, monkeypatch):
        monkeypatch.setattr(
            daemon_requests, "queue", lambda *a, **k: pytest.fail("left a request"),
        )

    def test_not_outside_the_web_process(self, config, cli, monkeypatch):
        monkeypatch.setattr(cli_proxy, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
        self._ran_here(config, cli)

    def test_the_check_of_an_address_is_the_daemons_own(self, config, cli, monkeypatch):
        """A checkpoint asks it, in the daemon. A request for it would be refused there."""
        monkeypatch.setattr(cli_proxy, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
        cli.answer = lambda _prompt: "SAFE"
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, prompt="p", user_id="alice", source_type="scheduled"))
        out = Outgoing("web_fetch", "ferry.example", url="https://ferry.example/timetable")
        facts = Facts("model", True, ("long_query",), (), "when does the ferry leave?")
        assert url_policy.classify(config, task, out, facts) is True
        assert len(cli.runs) == 1
        assert [row[0] for row in _usage(config)] == ["outbound_url_check"]
        assert "outbound_url_check" not in executor.web_classifier_calls(config)

    def test_not_where_the_web_process_can_make_a_namespace(
        self, config, web_container, cli, monkeypatch,
    ):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: True)
        self._ran_here(config, cli)

    def test_not_on_macos(self, config, web_container, cli, monkeypatch):
        monkeypatch.setattr(cli_proxy, "sys", SimpleNamespace(platform="darwin"))
        self._ran_here(config, cli)

    @pytest.mark.parametrize("off", ["sandbox", "network"])
    def test_not_where_the_config_asks_for_no_namespace(self, config, web_container, cli, off):
        config.brain.claude_code.boundary = LoaderMap({"sandbox": True, "network": True, off: False})
        self._ran_here(config, cli)

    def test_a_native_completer_is_untouched(self, config, web_container, cli, monkeypatch):
        config.brain = BrainConfig(
            kind="native", native=NativeBrainConfig(model="big/model", api_key="k"),
        )
        monkeypatch.setattr(
            executor, "_build_native_completer", lambda *a, **k: lambda prompt: "native",
        )
        assert _gate(config)(PROMPT) == "native"
        assert cli.runs == []

    @pytest.mark.parametrize("module", ["app", "webhook_receiver"])
    def test_both_web_apps_say_so_while_they_run(self, module, tmp_path, monkeypatch):
        import importlib

        app = importlib.import_module(f"istota.webui.{module}")
        for name in ("reload_config", "install_sighup_reload", "_reload_config", "_publish_config"):
            monkeypatch.setattr(app, name, lambda *a, **k: None, raising=False)
        monkeypatch.setattr("istota.groups.system.refresh_all_users", lambda *a, **k: None)
        monkeypatch.setattr("signal.signal", lambda *a: None)

        async def run():
            async with app.lifespan(app.app):
                return cli_requests._in_web_process

        assert asyncio.run(run()) is True
        assert cli_requests._in_web_process is False


class TestSideBySide:
    def test_requests_are_answered_beside_each_other_up_to_the_bound(
        self, config, web_container, cli, daemon,
    ):
        bound = cli_requests.LANE.at_once
        running, release = [], threading.Event()

        def answer(prompt):
            running.append(prompt)
            assert release.wait(15)
            return prompt

        def let_go_when_all_are_in_line():
            _until(lambda: len(running) == bound)
            _until(lambda: sum(r["key"].startswith("taken:") for r in _rows(config)) == bound * 2)
            time.sleep(0.05)
            seen = len(running)
            release.set()
            return seen

        cli.answer = answer
        prompts = [f"message {n}" for n in range(bound * 2)]
        assert _on_threads(let_go_when_all_are_in_line, *[
            lambda prompt=prompt: _gate(config)(prompt) for prompt in prompts
        ]) == [bound, *prompts]

    def test_a_slow_explainer_holds_up_neither_another_nor_a_classifier(
        self, config, web_container, cli, daemon, monkeypatch,
    ):
        slow = threading.Event()
        answer = {"summary": "s", "causes": ["c"], "mitigations": ["m"]}

        def explain(prompt, _config, user_id=""):
            if user_id == "alice":
                assert slow.wait(15)
            return json.dumps(answer)

        monkeypatch.setattr(explainer, "_call_brain", explain)
        fields = {"name": "Examplase", "display_name": "Examplase", "direction": "high"}
        first = threading.Thread(target=explain_requests.ask, args=(config, "alice", fields))
        first.start()
        try:
            assert explain_requests.ask(config, "bob", fields) == answer
            assert _gate(config)(PROMPT) == f"about: {PROMPT}"
            assert first.is_alive()
        finally:
            slow.set()
            first.join(15)


class TestTheWait:
    @pytest.fixture
    def looks(self, config, web_container, cli, monkeypatch):
        """Between two looks: this is no event loop's thread, a writer gets the
        database at once, and no reader is left on it. Then the daemon answers."""
        seen = []

        def between_looks(_seconds):
            with pytest.raises(RuntimeError):
                asyncio.get_running_loop()
            with contextlib.closing(sqlite3.connect(config.db_path, timeout=0)) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS written_while_waiting (x)")
                conn.execute("INSERT INTO written_while_waiting VALUES (1)")
                conn.commit()
                seen.append(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])
            answer_waiting(config, cli_requests.LANE)

        monkeypatch.setattr(
            daemon_requests, "time", SimpleNamespace(monotonic=monotonic, sleep=between_looks),
        )
        yield seen
        assert seen == [0] * len(cli.runs) != []

    async def test_a_web_message_through_its_route(self, config, looks, cli, monkeypatch):
        cli.answer = lambda prompt: '{"speak": true, "reason": "asks the bot"}'
        status, body, stored = await _post_to_a_shared_room(config, monkeypatch)
        assert (status, _rung(config)) == (200, "classifier"), body
        assert body["task_id"] is not None, body
        assert stored == ["when does the ferry leave?"]
        assert _usage(config)[0][:3] == ("speech_gate", "alice", "web")

    def test_an_sms_answer_through_its_route(self, config, looks, cli, monkeypatch):
        from istota.config import SmsConfig
        from .test_sms_core import SERVICE_NUMBER, USER_NUMBER
        from .test_sms_question_replies import _asked, _status

        config.sms = SmsConfig(
            enabled=True, provider="twilio", service_numbers=[SERVICE_NUMBER],
            default_sender_number=SERVICE_NUMBER, max_segments=2,
        )
        config.users["alice"].sms_phone_number = USER_NUMBER
        parked, _room = _asked(config)
        cli.answer = lambda prompt: '{"answer": "decline"}'

        assert _post_sms(config, monkeypatch, "nie, zostaw").status_code == 200
        assert _status(config, parked) == "cancelled"
        assert _usage(config)[0][:3] == ("reply_answer", "alice", "sms")


class TestAWhatsAppBatch:
    @pytest.fixture
    def config(self, wa_config):
        return wa_config

    @pytest.fixture
    def room(self, config):
        from .test_private_replies import _phone_room

        with db.get_db(config.db_path) as conn:
            return _phone_room(conn)

    def test_the_answer_comes_from_the_daemon(
        self, config, room, web_container, cli, daemon,
    ):
        from .test_whatsapp_question_replies import _apply, _asked, _task_status, _text

        parked = _asked(config)
        cli.answer = lambda prompt: '{"answer": "approve"}'
        (result,) = _apply(config, _text("tak, rezerwuj"))
        assert result.disposition == "confirmation_answer"
        assert _task_status(config, parked) == "pending"
        assert len(cli.runs) == 1 and cli.started_by_the_daemon()


async def _post_to_a_shared_room(config, monkeypatch):
    """Alice's unaddressed message in a room with Bob, through the real route."""
    from httpx import ASGITransport, AsyncClient

    import istota.webui.app as web_app
    from .test_room_authority import ORIGIN, _config as _web_config
    from .test_room_authority import _handle, _login, _shared_web_room
    from unittest.mock import MagicMock

    config.speech_gate.mode = "classifier"
    # A friendly room would name no task in its answer.
    config.speech_gate.disposition = "reserved"
    signed_in = _web_config(config.db_path.parent)
    config.site, config.nextcloud, config.web = (
        signed_in.site, signed_in.nextcloud, signed_in.web)
    monkeypatch.setattr(web_app, "_config", config)
    monkeypatch.setattr(web_app.app.state, "istota_config", config, raising=False)
    monkeypatch.setattr(web_app, "_oauth", MagicMock())
    token, _room_id = _shared_web_room(config)
    async with AsyncClient(
        transport=ASGITransport(app=web_app.app), base_url="https://example.com",
    ) as client:
        cookies = await _login(client, "alice")
        room = await _handle(client, cookies, token)
        resp = await client.post(
            f"/istota/api/chat/rooms/{room}/messages",
            json={"text": "when does the ferry leave?"}, cookies=cookies, headers=ORIGIN,
        )
    with db.get_db(config.db_path) as conn:
        stored = [row["body"] for row in conn.execute(
            "SELECT body FROM messages WHERE room_token = ? AND role = 'user'", (token,))]
    return resp.status_code, resp.json(), stored


def _rung(config) -> str:
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT rung FROM speech_gate_decisions ORDER BY id DESC LIMIT 1").fetchone()[0]


def _post_sms(config, monkeypatch, text):
    from fastapi.testclient import TestClient
    from istota.transport.sms.providers._types import (
        SmsProviderAdapter, SmsSendResult, SmsWebhookResult,
    )
    from istota.webui import webhook_receiver
    from .test_sms_core import SmsProviderRegistry, _inbound

    adapter = SmsProviderAdapter(
        name="twilio", send=lambda req: SmsSendResult("opaque-1", "accepted", 1),
        parse_webhook=lambda request: SmsWebhookResult(_inbound(text=text), 200, None, b""),
    )
    monkeypatch.setattr(webhook_receiver, "_config", config)
    monkeypatch.setattr(webhook_receiver, "_sms_providers", SmsProviderRegistry(
        active_name="twilio", adapters={"twilio": adapter}))
    # Not as a context manager: that would run the lifespan and load a config.
    return TestClient(webhook_receiver.app).post("/webhooks/sms/twilio", content=b"x")


class TestADaemonThatDoesNotAnswer:
    async def test_the_message_is_recorded_unanswered(
        self, config, web_container, cli, monkeypatch, caplog,
    ):
        monkeypatch.setattr(cli_requests, "TAKE_SECONDS", 0.02)
        started = monotonic()
        status, body, stored = await _post_to_a_shared_room(config, monkeypatch)
        assert status == 200 and body.get("task_id") is None
        assert stored == ["when does the ferry leave?"]
        assert _rung(config) == "failed"
        # Long before the classifier's own limit, which is for a daemon at work.
        assert monotonic() - started < config.speech_gate.timeout_seconds / 2
        assert _rows(config) == [] and cli.runs == []
        assert "web_cli_unanswered user=alice" in caplog.text

    def test_a_request_it_took_may_use_the_classifiers_time(
        self, config, web_container, cli, monkeypatch,
    ):
        """Taken and not answered is a model at work, so the short limit is off."""
        monkeypatch.setattr(cli_requests, "TAKE_SECONDS", 0)
        looks = []

        def between_looks(_seconds):
            looks.append(1)
            if len(looks) == 3:
                for request in taken:
                    daemon_answers.answer(config, cli_requests.LANE, request, monotonic())

        leave, taken = daemon_requests.queue, []

        def leave_and_take(*args, **kwargs):
            request_id = leave(*args, **kwargs)
            with db.get_db(config.db_path) as conn:
                taken.extend(daemon_requests.take(
                    conn, cli_requests.NAMESPACE, within=5, keep=60))
            return request_id

        monkeypatch.setattr(daemon_requests, "queue", leave_and_take)
        monkeypatch.setattr(
            daemon_requests, "time", SimpleNamespace(monotonic=monotonic, sleep=between_looks),
        )
        assert _gate(config)(PROMPT) == f"about: {PROMPT}"
        assert len(looks) == 3

    def test_a_model_that_never_ends_is_given_up(self, config, web_container, cli, monkeypatch):
        config.speech_gate.timeout_seconds = 0
        monkeypatch.setattr(cli_requests, "_MARGIN_SECONDS", 0.02)
        monkeypatch.setattr(daemon_requests, "LOOK_SECONDS", 0)
        leave = daemon_requests.queue

        def leave_and_take(*args, **kwargs):
            request_id = leave(*args, **kwargs)
            with db.get_db(config.db_path) as conn:
                assert daemon_requests.take(conn, cli_requests.NAMESPACE, within=5, keep=60)
            return request_id

        monkeypatch.setattr(daemon_requests, "queue", leave_and_take)
        assert _gate(config)(PROMPT) is None
        assert _rows(config) == []

    @pytest.mark.parametrize("locked", ["before", "while waiting"])
    def test_a_locked_database_is_no_answer_and_no_long_wait(
        self, config, web_container, cli, monkeypatch, locked,
    ):
        monkeypatch.setattr(cli_requests, "_BUSY_MS", 10)
        monkeypatch.setattr(cli_requests, "TAKE_SECONDS", 0.02)
        with contextlib.closing(sqlite3.connect(config.db_path, check_same_thread=False)) as writer:
            def lock(*_args):
                if not writer.in_transaction:
                    writer.execute("BEGIN IMMEDIATE")

            if locked == "before":
                lock()
            else:
                monkeypatch.setattr(daemon_requests, "time", SimpleNamespace(
                    monotonic=monotonic, sleep=lock))
            started = monotonic()
            assert _gate(config)(PROMPT) is None
            assert monotonic() - started < 5
            writer.rollback()
        # Nothing could take the second one back, so the daemon does.
        assert len(_rows(config)) == (locked != "before")
        _age(config, cli_requests.LANE.take_within + 2)
        answer_waiting(config, cli_requests.LANE)
        assert _rows(config) == [] and cli.runs == []

    def test_a_stopping_web_process_does_not_wait(
        self, config, web_container, cli, monkeypatch,
    ):
        monkeypatch.setattr(shutdown, "_shutting_down", True)
        monkeypatch.setattr(daemon_requests, "time", SimpleNamespace(
            monotonic=monotonic, sleep=lambda _s: pytest.fail("waited while stopping")))
        assert _gate(config)(PROMPT) is None
        assert _rows(config) == []

    def test_one_user_may_not_fill_the_queue(self, config, web_container, cli, monkeypatch):
        monkeypatch.setattr(cli_requests, "TAKE_SECONDS", 0)
        for _ in range(cli_requests.MAX_PENDING_PER_USER):
            _leave(config)
        assert _gate(config)(PROMPT) is None
        assert len(_rows(config)) == cli_requests.MAX_PENDING_PER_USER


class TestHowLongAPromptStays:
    def test_it_is_gone_from_the_database_while_the_model_runs(
        self, config, web_container, cli, daemon,
    ):
        stored = []
        cli.answer = lambda prompt: stored.extend(_rows(config)) or "ok"
        assert _gate(config)(PROMPT) == "ok"
        assert [row["key"].split(":")[0] for row in stored] == ["taken"]
        assert PROMPT not in stored[0]["value"]

    def test_one_nobody_waits_for_is_cleared_and_not_run(self, config, cli):
        """The web process was killed while the daemon was down."""
        _leave(config)
        _age(config, cli_requests.LANE.take_within + 2)
        answer_waiting(config, cli_requests.LANE)
        assert _rows(config) == [] and cli.runs == []

    @pytest.mark.parametrize("state", ["taken", "answered"])
    def test_what_a_killed_web_process_left_is_cleared(self, config, cli, daemon, state):
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, cli_requests.NAMESPACE, f"{state}:0123", "{}", "test")
        _age(config, cli_requests.LANE.keep(config) + 2)
        _until(lambda: _rows(config) == [])

    def test_a_request_a_dead_daemon_had_taken_is_answered_at_once(self, config, cli):
        request_id = _leave(config)
        with db.get_db(config.db_path) as conn:
            daemon_requests.take(conn, cli_requests.NAMESPACE, within=5, keep=60)
        daemon_requests.answer_left_over(config, cli_requests.NAMESPACE)
        assert daemon_requests.request_state(
            config, cli_requests.NAMESPACE, "alice", request_id,
        ) == {"state": "answered", "result": None}
        assert cli.runs == []

    def test_one_taken_back_while_it_waited_its_turn_is_not_run(self, config, cli):
        request_id = _leave(config)
        with db.get_db(config.db_path) as conn:
            [request] = daemon_requests.take(conn, cli_requests.NAMESPACE, within=5, keep=60)
        assert daemon_requests.withdraw(config, cli_requests.NAMESPACE, request_id)
        daemon_answers.answer(config, cli_requests.LANE, request, monotonic())
        assert cli.runs == [] and _rows(config) == []

    def test_the_time_it_waited_its_turn_is_off_the_models_time(self, config, cli):
        config.speech_gate.timeout_seconds = 20
        request_id = _leave(config)
        with db.get_db(config.db_path) as conn:
            [request] = daemon_requests.take(conn, cli_requests.NAMESPACE, within=5, keep=60)
        daemon_answers.answer(config, cli_requests.LANE, request, monotonic() - 12)
        assert 6 <= cli.runs[0].timeout <= 8
        _leave(config)
        with db.get_db(config.db_path) as conn:
            [late] = daemon_requests.take(conn, cli_requests.NAMESPACE, within=5, keep=60)
        daemon_answers.answer(config, cli_requests.LANE, late, monotonic() - 19.5)
        assert len(cli.runs) == 1
        assert _result(config, late["id"]) == {}
        assert _result(config, request_id)

    def test_so_is_the_time_it_lay_untaken(self, config, cli, daemon, monkeypatch):
        config.speech_gate.timeout_seconds = 20
        asked_at = datetime.now(timezone.utc) - timedelta(seconds=12)
        with monkeypatch.context() as patched:
            patched.setattr(daemon_requests, "_now", lambda: asked_at.isoformat())
            _leave(config)
        _until(lambda: cli.runs)
        assert cli.runs[0].timeout <= 8

    def test_a_request_says_when_it_was_left_to_better_than_a_second(self, config):
        before = datetime.now(timezone.utc)
        _leave(config)
        after = datetime.now(timezone.utc)
        at = datetime.fromisoformat(json.loads(_rows(config)[0]["value"])["at"])
        assert before - timedelta(milliseconds=1) <= at <= after

    def test_no_log_line_holds_it(self, config, web_container, cli, monkeypatch, caplog):
        caplog.set_level(logging.DEBUG)
        monkeypatch.setattr(cli_requests, "TAKE_SECONDS", 0)
        _gate(config)(PROMPT)

        def quotes_the_prompt(prompt):
            raise ValueError(prompt)

        monkeypatch.setattr(executor, "run_narrow_cli", lambda c, prompt, **k: quotes_the_prompt(prompt))
        _leave(config)
        _leave(config, origin="somewhere else")
        answer_waiting(config, cli_requests.LANE)
        for _ in range(cli_requests.MAX_PENDING_PER_USER):
            _leave(config)
        _gate(config)(PROMPT)
        # Every way out said something, so the check below has lines to read.
        for said in ("web_cli_unanswered", "web_cli_too_many", "web_request_failed",
                     "web_cli_request_refused"):
            assert said in caplog.text
        assert "ferry" not in caplog.text


class TestWhatTheDaemonWillRun:
    @pytest.mark.parametrize("changed", [
        {"origin": "money_classifier"}, {"origin": None}, {"origin": ["speech_gate"]},
        {"prompt": ""}, {"prompt": {"text": "x"}}, {"source_type": 4}, {"user": ""},
    ])
    def test_a_request_it_does_not_know_runs_nothing(self, config, cli, changed):
        request_id = _leave(config, **changed)
        answer_waiting(config, cli_requests.LANE)
        assert cli.runs == []
        assert _result(config, request_id, user=changed.get("user", "alice")) == {}

    def test_a_request_cannot_pick_the_model(self, config, cli):
        _leave(config)
        _leave(config, model="opus", timeout=900, label="x", brain_kind="native")
        answer_waiting(config, cli_requests.LANE)
        plain, asked = cli.runs
        assert (asked.model, asked.timeout) == (plain.model, plain.timeout)


class TestTheDaemonStartsIt:
    def test_the_scheduler_answers_and_stops(self, config, web_container, cli, monkeypatch):
        """Through the real `run_daemon`, one pass of it."""
        from .test_background_checks import _run_daemon_isolated

        config.security = SecurityConfig(sandbox_enabled=False)
        config.talk.enabled = False
        config.scheduler.host_pressure_enabled = False
        config.workspace_path = config.db_path.parent / "workspace"
        answers = []

        def dispatch(_pool):
            if not answers:
                answers.append(_gate(config)(PROMPT))
            scheduler.request_shutdown()

        thread = _run_daemon_isolated(config, monkeypatch, dispatch)
        thread.join(20)
        assert answers == [f"about: {PROMPT}"]
        assert cli.started_by_the_daemon()
        _until(lambda: not any(
            t.name.startswith("web-request") for t in threading.enumerate()))

    def test_a_database_that_is_not_there_is_not_made(self, tmp_path, monkeypatch):
        monkeypatch.setattr(daemon_answers, "LOOK_SECONDS", 0.001)
        config = Config(db_path=tmp_path / "missing.db")
        stop = daemon_answers.start(config, scheduler.web_request_lanes())
        time.sleep(0.02)
        stop()
        assert not config.db_path.exists()

    def test_a_look_that_fails_is_not_the_last(self, config, cli, daemon, monkeypatch):
        take, failures = daemon_requests.take, []

        def fails_once(*args, **kwargs):
            if not failures:
                failures.append(1)
                raise sqlite3.OperationalError("database is locked")
            return take(*args, **kwargs)

        monkeypatch.setattr(daemon_requests, "take", fails_once)
        request_id = _leave(config)
        _until(lambda: cli.runs)
        _until(lambda: _result(config, request_id))
        assert failures == [1]


def _until(done) -> None:
    deadline = monotonic() + 15
    while not done():
        assert monotonic() < deadline
        time.sleep(0.005)


#: Every function that hands a prompt to a brain, and why the web process never
#: starts the `claude` CLI through it.
PROMPT_SENDERS = {
    "context.py:_claude_cli_triage": "the classifiers ask the daemon; the rest is a task's",
    "executor.py:execute_task": "a task",
    "health/_brain_call.py:call_health_brain": "answered by the daemon (extract, explain)",
    "memory/sleep_cycle.py:_run_sleep_cycle_brain": "a scheduler gate",
    "briefings/shared_blocks.py:_run_section_brain": "a scheduler gate",
    "doctor.py:check_model_execution": "a doctor run, which the web process asks the daemon for",
    "skills/code_review/__init__.py:cmd_run": "a skill's own process",
}
#: And every function that asks for a classifier, with the origins it may name.
CLASSIFIERS = {
    "executor.py:build_speech_gate_completer", "rooms/offers.py:classify_reply",
    # In the daemon alone, so they need no entry in `web_classifier_calls`.
    "scheduler.py:classify_confirmation", "money/kv_requests.py:narrow_completer",
    "i18n/translate.py:_ask", "outbound/url_policy.py:classify",
    "mail/stranger_triage.py:sort_mail",
}


def _functions_calling(*names: str) -> set[str]:
    found = set()
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if any(name in text for name in names):
            _walk(ast.parse(text), str(path.relative_to(SRC)), None, names, found)
    return found


def _walk(node, where, function, names, found) -> None:
    """The outermost function around each call, since a closure has no name to look up."""
    for child in ast.iter_child_nodes(node):
        inside = function
        if function is None and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = child.name
        if isinstance(child, ast.Call):
            called = getattr(child.func, "attr", getattr(child.func, "id", None))
            if called in names:
                found.add(f"{where}:{function}")
        _walk(child, where, inside, names, found)


class TestNothingElseStartsTheCli:
    """A new launch has to be looked at: the web process may not make it itself."""

    def test_every_prompt_sender_is_known(self):
        assert _functions_calling("BrainRequest") == set(PROMPT_SENDERS)

    def test_the_cli_half_has_no_other_caller(self):
        assert _functions_calling("_claude_cli_triage") == {
            "executor.py:run_narrow_cli", "context.py:_run_triage",
        }
        assert _functions_calling("_run_triage") == {
            "context.py:_triage_older_messages", "context.py:_triage_older_talk_messages",
        }
        assert _functions_calling("run_narrow_cli") == {
            "executor.py:build_narrow_completer", "webui/cli_requests.py:_run",
        }

    def test_every_classifier_is_known(self):
        assert _functions_calling("build_narrow_completer") == CLASSIFIERS

    def test_only_the_brain_names_the_program(self):
        """Nothing else builds a `claude` command; the two `which` lookups send no prompt."""
        naming = set()
        for path in sorted(SRC.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(text)) if '"claude"' in text else ():
                if isinstance(node, ast.List) and any(
                    isinstance(item, ast.Constant) and item.value == "claude" for item in node.elts
                ):
                    naming.add(str(path.relative_to(SRC)))
        assert naming == {"brain/claude_code.py"}
