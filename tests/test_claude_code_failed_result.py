"""A Claude Code `result` frame that says success and carries a failed request.

The CLI ends a failed request with ``"subtype": "success", "is_error": true``
and the HTTP status in ``api_error_status``. The frames are the ones Claude Code
2.1.354 printed against a local server that returned each error (ISSUE-1530).
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.brain import BrainRequest, ClaudeCodeBrain, claude_code
from istota.brain._types import BrainResult, ImageInput
from istota.executor import execute_task
from istota.scheduler import (
    _error_event_message,
    _format_error_for_user,
    decide_retry,
    process_one_task,
    retry_flags,
)
from tests.support.rooms import plain_talk_room
from tests.test_claude_code_harness import _Harnessed
from tests.test_executor_final_answer import _FakeBrain
from tests.test_executor_streaming import _patch_executor, contextmanager_chain
from tests.test_scheduler_retry_decision import _task

_BASH = {"name": "Bash", "args": {"command": "echo ran"}}

_LONG_PROMPT = (
    "Prompt is too long. Reduce the input (large tool results or pasted content) "
    "or start a new session; this conversation cannot continue as is."
)
_TOO_LARGE = "Request too large (max 32MB). Double press esc to go back and try with a smaller file."

#: The failures a repeat cannot change, by status and text.
_PERMANENT = [
    pytest.param(400, "Prompt is too long", id="prompt-too-long"),
    pytest.param(400, _LONG_PROMPT, id="prompt-too-long-explained"),
    pytest.param(
        400, "API Error: 400 messages.0.content: something is invalid", id="invalid-request",
    ),
    pytest.param(401, "Invalid API key · Fix external API key", id="api-key"),
    pytest.param(
        404,
        "There's an issue with the selected model (claude-x). It may not exist or you "
        "may not have access to it.",
        id="model",
    ),
    pytest.param(413, _TOO_LARGE, id="too-large"),
]


def _failed(status, text):
    return {
        "subtype": "success", "is_error": True, "api_error_status": status, "result": text,
    }


@pytest.fixture
def spawns(monkeypatch):
    """The CLI starts of a run; a backoff between two of them takes no time."""
    started = []
    real_popen = claude_code.subprocess.Popen

    def popen(cmd, *args, **kw):
        if cmd[0] == "claude":
            started.append(cmd)
        return real_popen(cmd, *args, **kw)

    monkeypatch.setattr(claude_code.subprocess, "Popen", popen)
    monkeypatch.setattr(claude_code, "_interruptible_sleep", lambda _s, _req: False)
    return started


class TestTheBrainReportsAFailure:
    @pytest.mark.parametrize("calls", [
        pytest.param([], id="first-request"), pytest.param([_BASH], id="after-a-call"),
    ])
    @pytest.mark.parametrize("status, text", _PERMANENT)
    def test_a_refused_request(self, tmp_path, spawns, status, text, calls):
        h = _Harnessed(tmp_path, plan={
            "calls": calls, "result_frame": _failed(status, text), "exit": 1,
        })

        result = h.run()

        assert not result.success
        assert result.stop_reason == "error"
        assert result.result_text == text
        assert result.permanent_api_status == status
        assert len(spawns) == 1

    @pytest.mark.parametrize("status, text, stop_reason", [
        (400, "Credit balance is too low", "usage_limit"),
        (429, "You've hit your session limit · resets 1:10am (UTC)", "usage_limit"),
        (529, "API Error: 529 Overloaded. This is a server-side issue.", "transient_api_error"),
        (500, "API Error: 500 Internal server error", "transient_api_error"),
        # A text with no wording the classifier knows is an error, and its
        # status still says that a repeat can succeed.
        (529, "The service is busy", "error"),
    ])
    def test_an_unavailable_provider_is_not_permanent(
        self, tmp_path, spawns, status, text, stop_reason,
    ):
        h = _Harnessed(tmp_path, plan={
            "calls": [_BASH], "result_frame": _failed(status, text), "exit": 1,
        })

        result = h.run()

        assert (result.success, result.stop_reason) == (False, stop_reason)
        assert result.permanent_api_status is None
        # The call ran, so the CLI is not started again inside the brain.
        assert result.work_committed
        assert len(spawns) == 1

    def test_an_answer_that_quotes_an_error_is_an_answer(self, tmp_path):
        answer = "The job failed with: Prompt is too long"
        h = _Harnessed(tmp_path, plan={
            "result_frame": {"is_error": False, "result": answer},
        })

        result = h.run()

        assert result.success, result.result_text
        assert (result.result_text, result.permanent_api_status) == (answer, None)

    def test_a_failure_with_no_text_says_something(self, tmp_path):
        h = _Harnessed(tmp_path, plan={"result_frame": _failed(400, ""), "exit": 1})

        result = h.run()

        assert not result.success
        assert result.result_text == "Unknown error"

    @pytest.mark.parametrize("frame", [
        {"api_error_status": "400"}, {"api_error_status": True}, {"api_error_status": [400]}, {},
    ])
    def test_a_status_that_is_no_number_is_not_known(self, tmp_path, frame):
        h = _Harnessed(tmp_path, plan={"result_frame": {
            "is_error": True, "result": "Prompt is too long", **frame,
        }})

        result = h.run()

        assert (result.success, result.permanent_api_status) == (False, None)

    @pytest.mark.parametrize("as_array", [False, True])
    @pytest.mark.parametrize("returncode", [0, 1])
    def test_the_non_streaming_path_carries_the_status(self, tmp_path, returncode, as_array):
        """A text-only task with no event log runs there."""
        frame = {"type": "result", **_failed(400, "Prompt is too long")}
        done = claude_code.subprocess.CompletedProcess(
            ["claude"], returncode, stdout=json.dumps([frame] if as_array else frame), stderr="",
        )
        req = BrainRequest(
            prompt="go", allowed_tools=[], cwd=tmp_path, env={}, timeout_seconds=60,
            streaming=False,
        )
        with patch("istota.brain.claude_code.subprocess.run", return_value=done):
            result = ClaudeCodeBrain().execute(req)

        assert (result.success, result.stop_reason) == (False, "error")
        assert result.permanent_api_status == 400


class TestTheImageReissue:
    """An image reaches this CLI through a `Read`, so a request too large
    because of one is always refused after a call."""

    def _run(self, tmp_path, *, calls, status=413, text=_TOO_LARGE):
        image = tmp_path / "photo.png"
        image.write_bytes(b"not read here")
        h = _Harnessed(
            tmp_path, images=[ImageInput(image, "image/png", "photo.png")],
            plan={"calls": calls, "result_frame": _failed(status, text), "exit": 1},
        )
        return h.run()

    _READ = {"name": "Read", "args": {"file_path": "/nowhere/photo.png"}}

    @pytest.mark.parametrize("status, text", [
        (413, _TOO_LARGE),
        (400, "Image was too large. Double press esc to go back and try again with a smaller image."),
    ])
    def test_a_run_that_only_read_is_issued_again_once(self, tmp_path, spawns, status, text):
        result = self._run(tmp_path, calls=[self._READ], status=status, text=text)

        assert len(spawns) == 2
        assert not result.success

    @pytest.mark.parametrize("calls", [[_BASH], [_READ, _BASH], [_BASH, _READ]])
    def test_a_run_that_did_anything_else_is_not(self, tmp_path, spawns, calls):
        result = self._run(tmp_path, calls=calls)

        assert len(spawns) == 1
        assert result.work_committed
        assert (result.stop_reason, result.permanent_api_status) == ("error", 413)

    def test_a_call_the_parser_did_not_show_counts(self, tmp_path, spawns, monkeypatch):
        """A frame that reports context management hides its tool calls."""
        real = claude_code.make_stream_parser

        def hiding():
            parse = real()

            def one(line):
                event = parse(line)
                hidden = isinstance(event, claude_code.ToolUseEvent) and event.tool_name == "Bash"
                return claude_code.ContextManagementEvent() if hidden else event

            return one

        monkeypatch.setattr(claude_code, "make_stream_parser", hiding)

        result = self._run(tmp_path, calls=[_BASH, self._READ])

        assert result.work_committed
        assert len(spawns) == 1

    def test_a_run_that_was_already_started_again_is_not(self, tmp_path, monkeypatch):
        """What the first start did is not in the second one's flag."""
        results = [
            BrainResult(False, "API Error: 529 Overloaded", stop_reason="transient_api_error"),
            BrainResult(False, _TOO_LARGE, stop_reason="error", permanent_api_status=413),
        ]
        monkeypatch.setattr(claude_code, "_interruptible_sleep", lambda _s, _req: False)
        monkeypatch.setattr(
            ClaudeCodeBrain, "_execute_streaming_once",
            staticmethod(lambda *a, **kw: results.pop(0)),
        )

        result = self._run(tmp_path, calls=[])

        assert result.work_committed
        assert (result.permanent_api_status, results) == (413, [])

    def test_a_long_prompt_is_not_the_images_fault(self, tmp_path, spawns):
        self._run(tmp_path, calls=[self._READ], status=400, text="Prompt is too long")

        assert len(spawns) == 1

    def test_a_second_call_in_one_frame_counts(self):
        """The parser returns one event per line, the first call's."""
        line = json.dumps({"type": "assistant", "message": {"id": "m", "content": [
            {"type": "tool_use", "id": "a", "name": "mcp__istota__Read", "input": {}},
            {"type": "tool_use", "id": "b", "name": "mcp__istota__Bash", "input": {}},
        ]}})

        event = claude_code.make_stream_parser()(line)

        assert (event.tool_name, event.frame_tools) == ("Read", ("Read", "Bash"))
        assert not claude_code._only_reads(event)


class TestTheRetryDecision:
    @pytest.mark.parametrize("status, text", _PERMANENT)
    def test_a_permanent_failure_is_not_retried(self, status, text):
        task = _task()
        task.permanent_api_status = status

        flags = retry_flags(task, text, success=False)

        assert flags["is_permanent"] and not flags["is_policy"]
        assert decide_retry(task, text, **flags).reason == "permanent"

    @pytest.mark.parametrize("status, text", _PERMANENT[:1])
    def test_the_text_alone_does_not_decide_it(self, status, text):
        task = _task()

        assert decide_retry(task, text, **retry_flags(task, text, success=False)).will_retry

    def test_a_refusal_by_policy_still_goes_to_the_policy_arm(self):
        task = _task()
        task.permanent_api_status = 400
        text = "API Error: 400 Output blocked by content filtering policy"

        assert decide_retry(task, text, **retry_flags(task, text, success=False)).reason == "policy"

    def test_a_task_stopped_while_it_failed_is_only_cancelled(self):
        task = _task()
        task.permanent_api_status = 400

        flags = retry_flags(task, "Cancelled by user", success=False)

        assert flags["is_cancelled"] and not flags["is_permanent"]


class TestWhatTheUserIsTold:
    @pytest.mark.parametrize("status, text, expected", [
        (400, "Prompt is too long", "too much"),
        (400, _LONG_PROMPT, "too much"),
        (413, _TOO_LARGE, "too much"),
        (401, "Invalid API key · Fix external API key", "human intervention"),
        (404, "There's an issue with the selected model (claude-x).", "model"),
        (400, "API Error: 400 messages.0.content: something is invalid", "won't help"),
        (400, "API Error: 400 input length and `max_tokens` exceed context limit", "too much"),
    ])
    def test_it_names_the_cause_and_not_the_raw_text(self, status, text, expected):
        for message in (
            _format_error_for_user(text, api_status=status),
            _error_event_message(text, api_status=status),
        ):
            assert expected in message
            assert "ry again" not in message
            assert "safety filter" not in message
            assert text not in message

    def test_a_policy_refusal_keeps_its_wording(self):
        text = "API Error: 400 Output blocked by content filtering policy"

        assert "safety filter" in _format_error_for_user(text, api_status=400)
        assert _error_event_message(text, api_status=400) == text


@patch("istota.scheduler.asyncio.run", return_value=None)
@patch("istota.scheduler.run_coro", side_effect=asyncio.run)
@pytest.mark.parametrize("permanent, status, attempts", [(400, "failed", 0), (None, "pending", 1)])
def test_the_status_reaches_the_scheduler(
    _run_coro, _arun, db_path, tmp_path, fake_talk, permanent, status, attempts,
):
    """Through the real executor and the real scheduler: the task fails at its
    first attempt, with a message and no alert, or is queued for the next."""
    from tests.test_scheduler import TestProcessOneTask

    config = TestProcessOneTask()._make_config(db_path, tmp_path)
    config.security.sandbox_enabled = False
    with db.get_db(db_path) as conn:
        room = plain_talk_room(conn, "testuser", token="room1")
        task_id = db.create_task(
            conn, prompt="investigate", user_id="testuser",
            source_type="talk", conversation_token=room.canonical,
        )
    failed = BrainResult(
        False, "Prompt is too long", stop_reason="error", permanent_api_status=permanent,
    )
    patches = _patch_executor() + [
        patch("istota.executor.make_brain", return_value=_FakeBrain(failed)),
    ]
    with (
        contextmanager_chain(patches),
        patch("istota.scheduler._post_policy_refusal_alert") as alert,
    ):
        process_one_task(config)

    with db.get_db(db_path) as conn:
        task = db.get_task(conn, task_id)
    assert (task.status, task.attempt_count) == (status, attempts), task.error
    assert task.error == "Prompt is too long"
    alert.assert_not_called()
    posted = [
        c.args["message"] for c in fake_talk.calls_to(room.talk_ref, method="send_message")
    ]
    assert any("too much" in message for message in posted) is (status == "failed")


def test_a_fallback_that_fails_for_good_leaves_the_primary_its_retry(tmp_path):
    """The status says a repeat of the *fallback's* request is useless. The next
    attempt asks the primary again."""
    from tests.test_executor_streaming import _make_config, _make_task

    config = _make_config(tmp_path)
    config.security.sandbox_enabled = False
    config.brain.kind = "native"
    config.brain.fallback = "claude_code"
    down = BrainResult(False, "HTTP 529: overloaded", stop_reason="transient_api_error")
    refused = BrainResult(
        False, "Invalid API key", stop_reason="error", permanent_api_status=401,
    )
    task = _make_task(source_type="talk")
    patches = _patch_executor() + [
        patch("istota.executor.make_brain", return_value=_FakeBrain(down)),
        patch("istota.executor._run_fallback", return_value=(refused, None, "")),
    ]
    with contextmanager_chain(patches):
        success, result, _actions, _trace = execute_task(task, config, [])

    assert (success, result) == (False, "Invalid API key")
    assert decide_retry(task, result, **retry_flags(task, result, success=False)).will_retry
