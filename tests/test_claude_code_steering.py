"""`!steer` through `ClaudeCodeBrain.execute`, on the real tool harness.

The CLI is `tests/support/fake_claude_cli.py`, which records each message it
reads from stdin and whether it came before its `result`. Nothing here waits on
a clock: a planned call or the fake's `wait_for_steers` ends when the note has
arrived, and a poll interval of an hour leaves only the brain's own `finish` and
`stop` to move the writer.
"""

import json
import os
import shlex
import signal
import sys

import pytest

from istota import db
from istota.brain import _cli_input, claude_code
from istota.brain._cli_input import CliInput
from istota.brain._events import TextDeltaEvent
from istota.brain._steering import SteerFeed, frame_steer
from istota.brain._types import ImageInput
from istota.config import BrainConfig
from istota.executor import execute_task
from istota.webui.app import _trace_segments
from tests.test_claude_code_harness import FAKE_CLI, _Harnessed
from tests.test_cli_input import _Claim
from tests.test_executor_streaming import (
    _make_config,
    _make_task,
    _patch_executor,
    contextmanager_chain,
)

_OVERLOADED = {
    "subtype": "error_during_execution", "is_error": True,
    "result": "API Error: 529 Overloaded",
}


@pytest.fixture
def poll_fast(monkeypatch):
    monkeypatch.setattr(_cli_input, "STEER_POLL_INTERVAL_SECONDS", 0.05)


@pytest.fixture
def poll_never(monkeypatch):
    monkeypatch.setattr(_cli_input, "STEER_POLL_INTERVAL_SECONDS", 3600)


@pytest.fixture
def writers(monkeypatch):
    """Every `CliInput` the brain made."""
    made = []

    class _Recorded(CliInput):
        def __init__(self, *args):
            super().__init__(*args)
            made.append(self)

    monkeypatch.setattr(claude_code, "CliInput", _Recorded)
    return made


class _Steered(_Harnessed):
    """A harness run with a feed, and the messages each CLI process received."""

    def __init__(self, tmp_path, claim, *, plan=None, **req_kw):
        self.input_path = tmp_path / "input.jsonl"
        super().__init__(tmp_path, poll_steers=SteerFeed(claim), **req_kw)
        self.set_plan(plan or {})

    def set_plan(self, plan):
        self.plan_path.write_text(json.dumps({
            "record": str(self.record), "record_input": str(self.input_path), **plan,
        }))

    def received(self) -> list[list[tuple[str, str]]]:
        """``(text, at)`` of each message, one list per process, in order."""
        by_pid: dict[int, list[tuple[str, str]]] = {}
        for line in self.input_path.read_text().splitlines():
            message = json.loads(line)
            by_pid.setdefault(message["pid"], []).append((message["text"], message["at"]))
        return list(by_pid.values())


class TestANoteDuringACall:
    def test_it_reaches_the_cli_framed_while_the_call_runs(self, tmp_path, poll_fast):
        """The note is sent once the call has started, and the call ends only
        when the CLI has read it."""
        started = tmp_path / "call-started"
        given = []

        def claim():
            if given or not started.exists():
                return []
            given.append("only the last three months")
            return list(given)

        h = _Steered(tmp_path, claim, timeout_seconds=45)
        h.set_plan({"calls": [{"name": "Bash", "args": {"command": (
            f"touch {shlex.quote(str(started))}; "
            f"until grep -q 'three months' {shlex.quote(str(h.input_path))}; "
            "do sleep 0.05; done; echo call-finished"
        )}}]})

        result = h.run()

        assert result.success, result.result_text
        assert "call-finished" in result.result_text
        assert h.received() == [[
            ("go", "before_result"),
            (frame_steer("only the last three months"), "before_result"),
        ]]

    def test_two_notes_arrive_in_order(self, tmp_path, poll_fast):
        h = _Steered(tmp_path, _Claim("first", "second"), plan={"wait_for_steers": 2})

        result = h.run()

        assert result.success, result.result_text
        assert h.received() == [[
            ("go", "before_result"),
            (frame_steer("first"), "before_result"),
            (frame_steer("second"), "before_result"),
        ]]


class TestAtTheResult:
    def test_a_waiting_note_is_claimed_once_more_and_stdin_closed(self, tmp_path, poll_never):
        """The fake exits only at the end of stdin, so a return is the close."""
        claim = _Claim("late")
        h = _Steered(tmp_path, claim, plan={"result": "the answer"})

        result = h.run()

        assert result.success, result.result_text
        assert result.result_text == "the answer"
        assert claim.calls == 1
        assert h.received() == [[
            ("go", "before_result"), (frame_steer("late"), "after_result"),
        ]]

    @pytest.mark.parametrize("plan, stop_reason", [
        pytest.param(
            {"result_frame": {
                "subtype": "error_during_execution", "is_error": True,
                "result": "API Error: 400 bad request",
            }}, "error", id="failed-turn",
        ),
        pytest.param(
            {"result": "You've hit your session limit · resets 1:10am (UTC)"},
            "usage_limit", id="limit-banner",
        ),
        pytest.param(
            {"result": "API Error: 400 Bad Request"}, "error", id="error-banner",
        ),
    ])
    def test_a_turn_that_failed_claims_nothing(self, tmp_path, poll_never, plan, stop_reason):
        """The note stays pending for whatever runs next."""
        claim = _Claim("late")
        h = _Steered(tmp_path, claim, plan=plan)

        result = h.run()

        assert not result.success
        assert result.stop_reason == stop_reason
        assert claim.calls == 0
        assert h.received() == [[("go", "before_result")]]


class TestANewProcessGetsTheNotesAgain:
    def test_a_retry_after_a_transient_error(self, tmp_path, poll_fast, monkeypatch):
        claim = _Claim("first")
        h = _Steered(tmp_path, claim, plan={"wait_for_steers": 1, "result_frame": _OVERLOADED})

        def between_attempts(_seconds, _req):
            claim.notes = ["second"]
            h.set_plan({"wait_for_steers": 2, "result": "done"})
            return False

        monkeypatch.setattr(claude_code, "_interruptible_sleep", between_attempts)

        result = h.run()

        assert result.success, result.result_text
        assert h.received() == [
            [("go", "before_result"), (frame_steer("first"), "before_result")],
            [
                ("go", "before_result"),
                (frame_steer("first"), "before_result"),
                (frame_steer("second"), "before_result"),
            ],
        ]

    def test_the_image_reissue(self, tmp_path, poll_fast):
        image = tmp_path / "photo.png"
        image.write_bytes(b"not read here")
        h = _Steered(
            tmp_path, _Claim("note"), images=[ImageInput(image, "image/png", "photo.png")],
            plan={"wait_for_steers": 1, "result_frame": {
                **_OVERLOADED, "result": "API Error: 413 request too large",
            }},
        )

        h.run()

        runs = h.received()
        assert len(runs) == 2
        assert [run[1:] for run in runs] == [[(frame_steer("note"), "before_result")]] * 2


def _late(turn, **first):
    """A plan whose answer is "the answer" and whose late note gets ``turn``."""
    return {"result": "the answer", **first, "late_turn": turn}


class TestASecondTurn:
    """A note that arrives as the answer is finished: the CLI prints the
    result, then a second `system/init` and a second turn."""

    def test_both_turns_reach_the_trace_with_a_boundary(self, tmp_path, poll_never):
        h = _Steered(tmp_path, _Claim("late"), plan=_late(
            {"calls": [{"name": "Bash", "args": {"command": "echo hi"}}], "result": "the follow-up"},
        ))

        result = h.run()

        assert result.success, result.result_text
        assert result.result_text == "the follow-up"
        trace = json.loads(result.execution_trace)
        assert [entry["type"] for entry in trace] == ["text", "notification", "tool", "text"]
        assert [e["text"] for e in trace if e["type"] == "text"] == ["the answer", "the follow-up"]
        assert h.received() == [[
            ("go", "before_result"), (frame_steer("late"), "after_result"),
        ]]

    def test_the_init_is_checked_twice_and_the_calls_released_once(
        self, tmp_path, poll_never, monkeypatch, caplog,
    ):
        """No call in the first turn, so the second one's still needs the
        release the first `system/init` earned."""
        checked, released = [], []
        real_check = claude_code._HarnessRun.init_problem
        real_release = claude_code.release_calls
        monkeypatch.setattr(
            claude_code._HarnessRun, "init_problem",
            lambda self, event: checked.append(event) or real_check(self, event),
        )
        monkeypatch.setattr(
            claude_code, "release_calls",
            lambda handle: released.append(handle) or real_release(handle),
        )
        h = _Steered(tmp_path, _Claim("late"), plan=_late(
            {"calls": [{"name": "Bash", "args": {"command": "echo second-call"}}]},
        ))

        result = h.run()

        assert "second-call" in result.result_text
        assert (len(checked), len(released)) == (2, 1)
        assert "call gate" not in caplog.text

    def test_a_second_init_with_the_wrong_tools_fails_the_attempt(self, tmp_path, poll_never):
        h = _Steered(tmp_path, _Claim("late"), plan=_late(
            {"init_extra_tools": ["CronCreate"], "sleep_before_result": 30},
        ))

        result = h.run()

        assert result.stop_reason == "error"
        assert "unexpected tools ['CronCreate']" in result.result_text

    def test_a_tool_server_killed_in_it_is_noticed(self, tmp_path, poll_never):
        """The first `result` tells the harness that the server's exit is the
        normal end. Killed from the read loop, so the second turn has begun."""
        h = _Steered(tmp_path, _Claim("late"), plan=_late({"sleep_before_result": 60}))

        def kill_the_server(event):
            if event == TextDeltaEvent("\n\n"):
                os.kill(h.pids[0], signal.SIGKILL)

        h.req.on_progress = kill_the_server

        result = h.run()

        assert result.stop_reason == "error"
        assert "the tool server exited" in result.result_text

    def test_the_live_text_is_separated(self, tmp_path, poll_never):
        events = []
        h = _Steered(
            tmp_path, _Claim("late"), on_progress=events.append,
            plan=_late({"result": "the follow-up"}),
        )

        h.run()

        live = "".join(e.text for e in events if isinstance(e, TextDeltaEvent))
        assert live == "the answer\n\nthe follow-up"

    def test_a_first_turn_with_no_text_leaves_no_boundary(self, tmp_path, poll_never):
        events = []
        h = _Steered(
            tmp_path, _Claim("late"), on_progress=events.append,
            plan=_late({"result": "the follow-up"}, result=""),
        )

        result = h.run()

        assert result.result_text == "the follow-up"
        assert [e["type"] for e in json.loads(result.execution_trace)] == ["text"]
        assert TextDeltaEvent("\n\n") not in events

    def test_the_usage_covers_both_turns(self, tmp_path, poll_never):
        """Cost and tokens are cumulative in the second frame. Turns and wall
        time are that turn's alone."""
        def frame(**fields):
            return {"modelUsage": {"claude-fake": {
                "inputTokens": fields["tokens"], "outputTokens": 1, "costUSD": fields["cost"],
            }}, "total_cost_usd": fields["cost"], "num_turns": fields["turns"],
                "duration_ms": fields["ms"], "duration_api_ms": fields["api_ms"]}

        h = _Steered(tmp_path, _Claim("late"), plan=_late(
            {"result_frame": frame(tokens=30, cost=0.03, turns=2, ms=500, api_ms=900)},
            result_frame=frame(tokens=10, cost=0.01, turns=3, ms=1000, api_ms=700),
        ))

        usage = h.run().usage

        assert (usage.turns, usage.duration_ms) == (5, 1500)
        assert (usage.billed_input_tokens, usage.cost_usd) == (30, 0.03)
        assert usage.duration_api_ms == 900


class TestNoWriterOutlivesItsCli:
    """A writer left behind would claim a note for a CLI that is gone."""

    def _assert_over(self, writers, claim):
        assert len(writers) == 1
        assert not writers[0]._thread.is_alive()
        assert writers[0]._stdin.closed
        assert claim.calls == 0

    def test_a_cancel(self, tmp_path, poll_never, writers):
        claim = _Claim("pending")
        h = _Steered(tmp_path, claim, plan={
            "calls": [{"name": "Bash", "args": {"command": "true"}}],
            "sleep_before_result": 30,
        })
        h.cancel.set()

        assert h.run().stop_reason == "cancelled"
        self._assert_over(writers, claim)

    def test_a_failed_init_check(self, tmp_path, poll_never, writers):
        claim = _Claim("pending")
        h = _Steered(tmp_path, claim, plan={"init_extra_tools": ["CronCreate"]})

        assert "unexpected tools" in h.run().result_text
        self._assert_over(writers, claim)

    def test_a_timeout(self, tmp_path, poll_never, writers):
        claim = _Claim("pending")
        h = _Steered(tmp_path, claim, plan={"sleep_before_result": 30}, timeout_seconds=2)

        assert h.run().stop_reason == "timeout"
        self._assert_over(writers, claim)

    def test_a_cli_that_dies_with_no_result(self, tmp_path, poll_never, writers):
        claim = _Claim("pending")
        h = _Steered(tmp_path, claim, plan={
            "calls": [{"name": "Bash", "args": {"command": "kill -9 {cli_pid}"}}],
        })

        assert h.run().stop_reason == "oom"
        self._assert_over(writers, claim)

    def test_a_dead_tool_server(self, tmp_path, poll_never, writers):
        claim = _Claim("pending")
        # The fake closes its servers and then prints no result.
        h = _Steered(tmp_path, claim, plan={"result_frame": {"type": "other"}})

        assert "the tool server exited" in h.run().result_text
        self._assert_over(writers, claim)

    @pytest.mark.parametrize("name", ["set_cli_root", "make_stream_parser", "init_problem"])
    def test_an_exception(self, tmp_path, poll_never, writers, monkeypatch, name):
        """Before the read loop as well as in it."""
        def boom(*_args):
            raise RuntimeError("boom")

        target = claude_code._HarnessRun if name == "init_problem" else claude_code
        monkeypatch.setattr(target, name, boom)
        claim = _Claim("pending")
        h = _Steered(tmp_path, claim)

        result = h.run()

        assert result.stop_reason == "error"
        assert "boom" in result.result_text
        self._assert_over(writers, claim)


@pytest.fixture
def steered_task(tmp_path, monkeypatch):
    """Run a `claude_code` task with one pending note through `execute_task`."""
    def run(plan, note, source_type="cli"):
        input_path = tmp_path / "input.jsonl"
        plan_path = tmp_path / "plan.json"
        plan_path.write_text(json.dumps({"record_input": str(input_path), **plan}))
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        shim = bin_dir / "claude"
        shim.write_text(
            f'#!/bin/sh\nexport FAKE_CLAUDE_PLAN="{plan_path}"\n'
            f'exec "{sys.executable}" "{FAKE_CLI}" "$@"\n'
        )
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")

        config = _make_config(tmp_path)
        config.brain = BrainConfig(kind="claude_code")
        config.security.sandbox_enabled = False
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(
                conn, prompt="test prompt", user_id="testuser", source_type=source_type,
            )
            db.add_task_steer(conn, task_id, note, "testuser", "web")
            assert db.count_pending_steers(conn, task_id) == 1

        with contextmanager_chain(_patch_executor()):
            success, answer, actions, trace = execute_task(
                _make_task(id=task_id, source_type=source_type), config, [],
            )
        assert success, answer

        received = [json.loads(line) for line in input_path.read_text().splitlines()]
        with db.get_db(config.db_path) as conn:
            rows = conn.execute(
                "SELECT status FROM task_steers WHERE task_id = ?", (task_id,)
            ).fetchall()
        assert [row["status"] for row in rows] == ["consumed"]
        return answer, actions, trace, [(m["text"], m["at"]) for m in received[1:]]

    return run


class TestThroughTheExecutor:
    def test_a_note_in_the_database_is_consumed_by_a_claude_code_task(
        self, steered_task, poll_fast,
    ):
        answer, _actions, _trace, notes = steered_task(
            {"wait_for_steers": 1, "result": "the answer"}, "only the last three months",
        )

        assert answer == "the answer"
        assert notes == [(frame_steer("only the last three months"), "before_result")]

    _TWO_TURNS = {
        "calls": [{"name": "Bash", "args": {"command": "echo first"}}],
        "result": "Spending rose in March.",
        "late_turn": {
            "calls": [{"name": "Bash", "args": {"command": "echo second"}}],
            "result": "In euros that is 400.",
        },
    }

    def test_an_interactive_task_gets_both_turns_once_each(self, steered_task, poll_never):
        answer, actions, trace, notes = steered_task(self._TWO_TURNS, "in euros please")

        assert notes == [(frame_steer("in euros please"), "after_result")]
        assert answer == "Spending rose in March.\n\nIn euros that is 400."
        # What the web page shows for the stored turn: the joined answer once,
        # below the calls of both turns.
        segments = _trace_segments(trace, actions, answer)
        assert [s["kind"] for s in segments] == ["tool", "tool", "text"]
        assert segments[-1]["text"] == answer

    def test_an_automated_task_gets_the_last_result_alone(self, steered_task, poll_never):
        answer, _actions, trace, _notes = steered_task(
            self._TWO_TURNS, "in euros please", source_type="scheduled",
        )

        assert answer == "In euros that is 400."
        assert {"type": "notification"} in json.loads(trace)
