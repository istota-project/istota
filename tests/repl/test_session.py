"""Tests for the terminal REPL session + run_task_inline.

The session is driven with an injected ``input_fn`` and a fake ``execute_task``
(patched on the scheduler) so no real brain runs. These assert the wiring:
repl/stream task creation, terminal rendering via the event stream, multi-turn
token carry-forward, /clear, deferred-op drain, and the cancelled path.
"""

from __future__ import annotations

import io
import json

import pytest

from istota import db
from istota.config import (
    BrainConfig,
    Config,
    NextcloudConfig,
    SchedulerConfig,
    TalkConfig,
    UserConfig,
)
from istota.events import TaskEvent
from istota.repl import run_session
from istota.repl.terminal import TerminalSubscriber
from istota.scheduler import run_task_inline
from istota.brain.claude_code import OPUS


def _ev(kind, payload=None, seq=1):
    return TaskEvent(task_id=1, seq=seq, kind=kind, payload=payload or {}, created_at="t")


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return Config(
        db_path=path,
        nextcloud=NextcloudConfig(),
        talk=TalkConfig(enabled=False),
        scheduler=SchedulerConfig(event_log_enabled=True),
        temp_dir=tmp_path / "temp",
        users={"alice": UserConfig()},
    )


def _input_seq(lines):
    """An input_fn that yields the given lines then raises EOFError (Ctrl-D)."""
    it = iter(lines)

    def _fn(_prompt):
        try:
            return next(it)
        except StopIteration:
            raise EOFError
    return _fn


def _fake_execute(result="answer", *, success=True, deferred=None):
    """Build a fake execute_task that emits a progress event and returns result.

    ``deferred`` is an optional (filename_suffix, content) the fake writes into
    the user temp dir to exercise the deferred-op drain.
    """
    def _exec(task, config, user_resources, *, event_writer=None,
              workspace_dir=None, **kwargs):
        if event_writer is not None:
            event_writer.emit("progress_text", {"text": f"thinking about {task.prompt}"})
        if deferred is not None:
            from istota.executor import get_user_temp_dir
            d = get_user_temp_dir(config, task.user_id)
            d.mkdir(parents=True, exist_ok=True)
            suffix, content = deferred
            (d / f"task_{task.id}_{suffix}").write_text(content)
        return (success, result, None, None)
    return _exec


class TestRunSession:
    def test_creates_repl_stream_task(self, cfg, monkeypatch):
        monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("hi"))
        run_session(
            cfg, user_id="alice", input_fn=_input_seq(["hello"]),
            stream=io.StringIO(),
        )
        with db.get_db(cfg.db_path) as conn:
            tasks = db.list_tasks(conn, user_id="alice")
        assert len(tasks) == 1
        t = tasks[0]
        assert t.source_type == "repl"
        assert t.output_target == "stream"
        assert t.conversation_token.startswith("repl-alice-")
        assert t.status == "completed"

    def test_a_dotted_user_id_mints_a_valid_token(self):
        """The executor fails a task whose token is not one (#979)."""
        from istota.repl.session import _mint_token
        from istota.storage import validate_conversation_token

        token = _mint_token("first.last")
        assert token.startswith("repl-first-last-")
        validate_conversation_token(token)

    def test_terminal_renders_result(self, cfg, monkeypatch):
        monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("the answer"))
        out = io.StringIO()
        run_session(cfg, user_id="alice", input_fn=_input_seq(["q"]), stream=out)
        text = out.getvalue()
        assert "the answer" in text

    def test_two_turns_same_token(self, cfg, monkeypatch):
        monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("a"))
        run_session(
            cfg, user_id="alice", input_fn=_input_seq(["one", "two"]),
            stream=io.StringIO(),
        )
        with db.get_db(cfg.db_path) as conn:
            tasks = db.list_tasks(conn, user_id="alice")
        assert len(tasks) == 2
        assert tasks[0].conversation_token == tasks[1].conversation_token

    def test_clear_mints_new_token(self, cfg, monkeypatch):
        monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("a"))
        run_session(
            cfg, user_id="alice",
            input_fn=_input_seq(["one", "/clear", "two"]),
            stream=io.StringIO(),
        )
        with db.get_db(cfg.db_path) as conn:
            tasks = sorted(db.list_tasks(conn, user_id="alice"), key=lambda t: t.id)
        assert len(tasks) == 2
        assert tasks[0].conversation_token != tasks[1].conversation_token

    def test_exit_command_stops(self, cfg, monkeypatch):
        monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("a"))
        # /exit before any prompt → no tasks.
        run_session(
            cfg, user_id="alice", input_fn=_input_seq(["/exit", "ignored"]),
            stream=io.StringIO(),
        )
        with db.get_db(cfg.db_path) as conn:
            assert db.list_tasks(conn, user_id="alice") == []

    def test_deferred_kv_applied_between_turns(self, cfg, monkeypatch):
        kv_op = json.dumps([{"op": "set", "namespace": "repl", "key": "k", "value": 1}])
        monkeypatch.setattr(
            "istota.scheduler.execute_task",
            _fake_execute("ok", deferred=("kv_ops.json", kv_op)),
        )
        run_session(cfg, user_id="alice", input_fn=_input_seq(["go"]), stream=io.StringIO())
        with db.get_db(cfg.db_path) as conn:
            val = db.kv_get(conn, "alice", "repl", "k")
        # The deferred-op drain ran inside run_task_inline and persisted the kv set.
        assert val is not None
        assert val["value"] in (1, "1")


class TestStopAndConfirmGoThroughTheCommandDispatch:
    """`!stop` and `!confirm` are commands in the REPL too (#1266).

    Before, every line that was not a `/` command became a task, so typing
    `!confirm` sent the words to the model and left the held question open.
    The other `!commands` stay prompts, by decision.
    """

    def _held(self, cfg, user_id="alice"):
        with db.get_db(cfg.db_path) as conn:
            tid = db.create_task(
                conn, prompt="send the mail", user_id=user_id,
                source_type="talk", conversation_token="room1",
            )
            db.set_task_confirmation(conn, tid, "Shall I send it?")
        return tid

    def _running(self, cfg, user_id="alice"):
        with db.get_db(cfg.db_path) as conn:
            tid = db.create_task(
                conn, prompt="long job", user_id=user_id,
                source_type="scheduled", conversation_token="",
            )
            db.update_task_status(conn, tid, "running")
        return tid

    def _session(self, cfg, monkeypatch, lines):
        prompts = []

        def _exec(task, config, user_resources, **kwargs):
            prompts.append(task.prompt)
            return (True, "model answer", None, None)

        monkeypatch.setattr("istota.scheduler.execute_task", _exec)
        out = io.StringIO()
        run_session(cfg, user_id="alice", input_fn=_input_seq(lines), stream=out)
        with db.get_db(cfg.db_path) as conn:
            repl_tasks = [
                t for t in db.list_tasks(conn, user_id="alice")
                if t.source_type == "repl"
            ]
        return out.getvalue(), prompts, repl_tasks

    def _task(self, cfg, tid):
        with db.get_db(cfg.db_path) as conn:
            return db.get_task(conn, tid)

    def _cancel_requested(self, cfg, tid):
        with db.get_db(cfg.db_path) as conn:
            row = conn.execute(
                "SELECT cancel_requested FROM tasks WHERE id = ?", (tid,),
            ).fetchone()
        return bool(row["cancel_requested"])

    def test_confirm_approves_a_held_task_without_a_model_turn(self, cfg, monkeypatch):
        tid = self._held(cfg)
        out, prompts, repl_tasks = self._session(cfg, monkeypatch, [f"!confirm {tid}"])
        assert prompts == [] and repl_tasks == []
        assert f"Confirmed #{tid}" in out
        assert self._task(cfg, tid).status == "pending"

    def test_no_declines_a_held_task(self, cfg, monkeypatch):
        tid = self._held(cfg)
        out, prompts, _ = self._session(cfg, monkeypatch, ["!no"])
        assert prompts == []
        assert f"Declined #{tid}" in out
        assert self._task(cfg, tid).status == "cancelled"

    def test_stop_by_id_cancels_a_running_task(self, cfg, monkeypatch):
        tid = self._running(cfg)
        out, prompts, repl_tasks = self._session(cfg, monkeypatch, [f"!stop {tid}"])
        assert prompts == [] and repl_tasks == []
        assert f"Cancelling task #{tid}" in out
        assert self._cancel_requested(cfg, tid)

    def test_stop_keeps_the_ownership_check(self, cfg, monkeypatch):
        """Two users and no admins file: nobody is an admin (#745)."""
        cfg.users["bob"] = UserConfig()
        tid = self._running(cfg, user_id="bob")
        out, prompts, _ = self._session(cfg, monkeypatch, [f"!stop {tid}"])
        assert prompts == []
        assert f"Task #{tid} isn't yours to stop." in out
        assert not self._cancel_requested(cfg, tid)

    def test_bare_stop_in_an_idle_session_lists_rather_than_cancels(self, cfg, monkeypatch):
        tid = self._running(cfg)
        out, _, _ = self._session(cfg, monkeypatch, ["!stop"])
        assert "No active task in this room" in out
        assert f"#{tid}" in out
        assert not self._cancel_requested(cfg, tid)

    def test_other_commands_still_reach_the_model(self, cfg, monkeypatch):
        _, prompts, repl_tasks = self._session(cfg, monkeypatch, ["!help"])
        assert prompts == ["!help"]
        assert len(repl_tasks) == 1


class TestTheModelPinIsResolvedInTheReplLane:
    """`/model` resolves through the brain the `repl` lane routes to (ISSUE-421).

    The session stores an already-resolved id in `tasks.model`, and
    `executor._pin_origin_namespace` reads an unpinned row's namespace off the
    task's own lane. So the producer has to resolve in that same lane or the
    executor reads a name in a namespace nothing wrote it in and hands it
    straight to the wire. This used to be `make_brain(config.brain)` — the base
    kind — which is literally the expression ISSUE-419 removed from
    `check_scheduled_jobs` for the same reason.
    """

    def _model_after(self, cfg, monkeypatch, alias):
        monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("hi"))
        run_session(
            cfg, user_id="alice",
            input_fn=_input_seq([f"/model {alias}", "hello"]),
            stream=io.StringIO(),
        )
        with db.get_db(cfg.db_path) as conn:
            tasks = db.list_tasks(conn, user_id="alice")
        assert len(tasks) == 1
        return tasks[0].model

    def test_a_routed_repl_lane_resolves_in_the_routed_brains_namespace(
        self, cfg, monkeypatch,
    ):
        """`smart` is an anthropic alias and native has no answer for it.

        The deployment routes `repl` to native, so the stored pin must be
        native's answer — nothing, here — and not `claude-opus-5`, which is
        what the base kind resolves and what native's wire would reject.
        """
        cfg.brain = BrainConfig(
            kind="claude_code", source_type_overrides={"repl": "native"},
        )
        assert self._model_after(cfg, monkeypatch, "smart") is None

    def test_an_unrouted_deployment_still_resolves_in_the_base_kind(
        self, cfg, monkeypatch,
    ):
        """The control: with no routing the lane *is* the base kind.

        Without this the assertion above is equally satisfied by a session that
        stopped resolving aliases at all.
        """
        cfg.brain = BrainConfig(kind="claude_code")
        assert self._model_after(cfg, monkeypatch, "smart") == OPUS


class TestRunTaskInline:
    def test_completed_status_and_drain(self, cfg, monkeypatch):
        monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("done"))
        with db.get_db(cfg.db_path) as conn:
            tid = db.create_task(
                conn, prompt="x", user_id="alice", source_type="repl",
                conversation_token="repl-alice-aaaa", output_target="stream",
            )
            task = db.get_task(conn, tid)
        from istota.events import EventWriter
        writer = EventWriter(tid, str(cfg.db_path), enabled=True)
        success, result = run_task_inline(cfg, task, event_writer=writer)
        assert success is True
        assert result == "done"
        with db.get_db(cfg.db_path) as conn:
            assert db.get_task(conn, tid).status == "completed"
            events = [e["kind"] for e in db.get_task_events(conn, tid)]
        assert "result" in events and "done" in events

    def test_done_event_carries_model(self, cfg, monkeypatch):
        """The model the executor records on the task surfaces in the done event."""
        def _exec(task, config, user_resources, *, event_writer=None, **kwargs):
            task.model_used = "claude-opus-4-8"  # mimic executor recording
            return (True, "done", None, None)
        monkeypatch.setattr("istota.scheduler.execute_task", _exec)
        with db.get_db(cfg.db_path) as conn:
            tid = db.create_task(
                conn, prompt="x", user_id="alice", source_type="repl",
                conversation_token="repl-alice-bbbb", output_target="stream",
            )
            task = db.get_task(conn, tid)
        from istota.events import EventWriter
        writer = EventWriter(tid, str(cfg.db_path), enabled=True)
        run_task_inline(cfg, task, event_writer=writer)
        with db.get_db(cfg.db_path) as conn:
            done = next(
                e for e in db.get_task_events(conn, tid) if e["kind"] == "done"
            )
        assert done["payload"]["model"] == "claude-opus-4-8"

    def test_cancelled_status(self, cfg, monkeypatch):
        monkeypatch.setattr(
            "istota.scheduler.execute_task",
            _fake_execute("Cancelled by user", success=False),
        )
        with db.get_db(cfg.db_path) as conn:
            tid = db.create_task(
                conn, prompt="x", user_id="alice", source_type="repl",
                conversation_token="repl-alice-bbbb", output_target="stream",
            )
            task = db.get_task(conn, tid)
        from istota.events import EventWriter
        writer = EventWriter(tid, str(cfg.db_path), enabled=True)
        success, result = run_task_inline(cfg, task, event_writer=writer)
        assert success is False
        with db.get_db(cfg.db_path) as conn:
            assert db.get_task(conn, tid).status == "cancelled"
            events = [e["kind"] for e in db.get_task_events(conn, tid)]
        assert "cancelled" in events

    def test_text_delta_rows_pruned_on_stream_surface(self, cfg, monkeypatch):
        # repl is a stream surface: the in-process TerminalSubscriber renders
        # deltas live, so the persisted text_delta rows are pruned once the
        # terminal event fires — only lifecycle rows survive.
        def _exec(task, config, user_resources, *, event_writer=None,
                  workspace_dir=None, **kwargs):
            if event_writer is not None:
                event_writer.emit("text_delta", {"text": "par"})
                event_writer.emit("text_delta", {"text": "tial"})
            return (True, "partial", None, None)

        monkeypatch.setattr("istota.scheduler.execute_task", _exec)
        with db.get_db(cfg.db_path) as conn:
            tid = db.create_task(
                conn, prompt="x", user_id="alice", source_type="repl",
                conversation_token="repl-alice-cccc", output_target="stream",
            )
            task = db.get_task(conn, tid)
        from istota.events import EventWriter
        writer = EventWriter(tid, str(cfg.db_path), enabled=True)
        run_task_inline(cfg, task, event_writer=writer)
        with db.get_db(cfg.db_path) as conn:
            kinds = [e["kind"] for e in db.get_task_events(conn, tid)]
        assert "text_delta" not in kinds
        assert "result" in kinds and "done" in kinds


class TestTerminalSubscriberStreaming:
    """Stage 6 — the repl TerminalSubscriber renders text_delta events live
    (inline, appended to the in-flight line) and reconciles on result."""

    def _sub(self):
        out = io.StringIO()
        return TerminalSubscriber(color=False, stream=out), out

    def test_deltas_appended_inline(self):
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "Hel"}, seq=1))
        sub.on_event(_ev("text_delta", {"text": "lo"}, seq=2))
        # Written inline with no intervening newline.
        assert out.getvalue() == "Hello"

    def test_result_matching_stream_not_reprinted(self):
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "Hello world"}, seq=1))
        sub.on_event(_ev("result", {"text": "Hello world"}, seq=2))
        # The answer streamed live; result only terminates the line — the body
        # is not printed twice.
        assert out.getvalue().count("Hello world") == 1

    def test_result_diverging_from_stream_reprinted(self):
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "draft answer"}, seq=1))
        # CM-aware composition rewrote the final answer → the corrected text is
        # printed (so the user sees the authoritative version).
        sub.on_event(_ev("result", {"text": "corrected answer"}, seq=2))
        assert "corrected answer" in out.getvalue()

    def test_tool_start_breaks_inflight_delta_line(self):
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "looking"}, seq=1))
        sub.on_event(_ev("tool_start", {"description": "📄 Reading x"}, seq=2))
        # The open delta line is terminated before the tool line, so they don't
        # run together on one line.
        lines = out.getvalue().splitlines()
        assert lines[0] == "looking"
        assert "Reading x" in lines[1]

    def test_intermediate_narration_not_reprinted_with_final_answer(self):
        # A tool-using turn streams lead-in narration, runs a tool, then the
        # final turn streams the answer. The narration is dropped from the
        # reconcile buffer on tool_start, so when result matches the final
        # turn's streamed text it is NOT re-printed (no double answer, no green
        # reprint of the accumulated narration + answer blob).
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "Let me check the file."}, seq=1))
        sub.on_event(_ev("tool_start", {"description": "📄 Reading x"}, seq=2))
        sub.on_event(_ev("tool_end", {"tool_name": "Read", "success": True}, seq=3))
        sub.on_event(_ev("text_delta", {"text": "The file says hello."}, seq=4))
        sub.on_event(_ev("result", {"text": "The file says hello."}, seq=5))
        text = out.getvalue()
        # The answer appears exactly once (streamed inline, not reprinted).
        assert text.count("The file says hello.") == 1
        # The narration was shown inline once but is not concatenated onto the
        # answer line.
        assert "Let me check the file.The file says hello." not in text


class TestBrainFallbackNotice:
    """ISSUE-278 — the repl is a stream surface too, so the reroute has to be
    visible there and not only in web chat. It renders the executor's own
    sentence verbatim; composing a second one here is how two surfaces end up
    telling the user different things."""

    def _sub(self):
        out = io.StringIO()
        return TerminalSubscriber(color=False, stream=out), out

    def test_notice_printed(self):
        sub, out = self._sub()
        sub.on_event(_ev("brain_fallback", {
            "primary": "claude_code",
            "reason": "transient_api_error",
            "fallback": "native",
            "model": "",
            "dropped_pin": "claude-opus-5",
            "text": "`claude_code` is unavailable. Continuing on `native`.",
        }))
        printed = out.getvalue()
        assert "`claude_code` is unavailable. Continuing on `native`." in printed

    def test_notice_terminates_an_open_delta_line(self):
        # A fallback can land mid-answer (the primary streamed before failing).
        # The notice must not run onto the end of that line.
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "partial"}, seq=1))
        sub.on_event(_ev("brain_fallback", {"text": "switched"}, seq=2))
        assert out.getvalue().startswith("partial\n")

    def test_empty_text_prints_nothing(self):
        sub, out = self._sub()
        sub.on_event(_ev("brain_fallback", {"primary": "claude_code"}))
        assert out.getvalue() == ""

    def test_a_steer_note_is_printed_and_ends_the_text_run(self):
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "a first answer"}, seq=1))
        sub.on_event(_ev("steer", {"text": "a joke too"}, seq=2))
        sub.on_event(_ev("text_delta", {"text": "the real answer"}, seq=3))
        sub.on_event(_ev("result", {"text": "the real answer"}, seq=4))
        assert "Your note: a joke too\n" in out.getvalue()
        assert out.getvalue().count("the real answer") == 1

    def test_answer_printed_once_when_the_fallback_lands_mid_answer(self):
        # The primary streamed some words and then failed. `result` reconciles
        # against what streamed; without dropping the failed brain's text at the
        # boundary the comparison never matches and the whole answer is printed
        # a second time underneath.
        sub, out = self._sub()
        sub.on_event(_ev("text_delta", {"text": "primary partial"}, seq=1))
        sub.on_event(_ev("brain_fallback", {"text": "switched"}, seq=2))
        sub.on_event(_ev("text_delta", {"text": "the real answer"}, seq=3))
        sub.on_event(_ev("result", {"text": "the real answer"}, seq=4))
        assert out.getvalue().count("the real answer") == 1


def test_a_token_that_is_not_one_is_refused_before_any_task(cfg, monkeypatch):
    monkeypatch.setattr("istota.scheduler.execute_task", _fake_execute("hi"))
    out = io.StringIO()
    run_session(cfg, user_id="alice", token="../Users", input_fn=_input_seq(["hello"]), stream=out)
    assert "--token" in out.getvalue()
    with db.get_db(cfg.db_path) as conn:
        assert db.list_tasks(conn, user_id="alice") == []
