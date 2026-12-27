"""`CliInput`: the writer that owns the CLI's stdin on a harness run."""

import json
import os
import threading

import pytest

from istota.brain import _cli_input
from istota.brain._cli_input import CliInput, user_message_line
from istota.brain._steering import SteerFeed, frame_steer

# A failsafe on events that do arrive, not a margin under test.
_WAIT = 30
_NEVER = 3600


class _Stdin:
    """Records writes and the first close, and lets a test wait for either."""

    def __init__(self):
        self.lines: list[str] = []
        self.closed = threading.Event()
        self.changed = threading.Condition()

    def write(self, data):
        if self.closed.is_set():
            raise ValueError("I/O operation on closed file.")
        with self.changed:
            self.lines.append(data)
            self.changed.notify_all()
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed.set()

    def texts(self) -> list[str]:
        return [json.loads(line)["message"]["content"] for line in self.lines]

    def wait_for_lines(self, count):
        with self.changed:
            assert self.changed.wait_for(lambda: len(self.lines) >= count, timeout=_WAIT)


class _BrokenStdin(_Stdin):
    """Takes ``accepts`` lines and then behaves as a pipe nobody reads."""

    def __init__(self, error=BrokenPipeError, accepts=0):
        super().__init__()
        self.error = error
        self.accepts = accepts

    def write(self, data):
        if len(self.lines) >= self.accepts:
            raise self.error("gone")
        return super().write(data)

    def close(self):
        super().close()
        raise self.error("gone")


class _Claim:
    """A claim fed by the test, counting how often it was asked."""

    def __init__(self, *notes):
        self.notes = list(notes)
        self.calls = 0
        self.asked = threading.Event()

    def __call__(self):
        self.calls += 1
        taken, self.notes = self.notes, []
        self.asked.set()
        return taken


@pytest.fixture
def poll_fast(monkeypatch):
    monkeypatch.setattr(_cli_input, "STEER_POLL_INTERVAL_SECONDS", 0.01)


@pytest.fixture
def poll_never(monkeypatch):
    """Only an explicit `finish` or `stop` can move the writer."""
    monkeypatch.setattr(_cli_input, "STEER_POLL_INTERVAL_SECONDS", _NEVER)


def _ended(cli_input) -> bool:
    cli_input._thread.join(timeout=_WAIT)
    return not cli_input._thread.is_alive()


class TestTheMessageLine:
    def test_it_is_one_user_message(self):
        line = user_message_line("hello")
        assert line.endswith("\n")
        assert json.loads(line) == {
            "type": "user", "message": {"role": "user", "content": "hello"},
        }

    @pytest.mark.parametrize("text", [
        "two\nlines\r\nand \"quotes\" \\ back",
        "line separator \u2028 and next line \x85",
        "a lone surrogate \ud83d in the middle",
        "/clear\n@note.txt",
        "",
    ])
    def test_any_text_stays_on_one_ascii_line(self, text):
        line = user_message_line(text)
        assert line.splitlines() == [line[:-1]]
        line.encode("ascii")
        assert json.loads(line)["message"]["content"] == text


class TestWithoutAFeed:
    def test_the_prompt_is_written_and_stdin_closed(self):
        stdin = _Stdin()
        cli_input = CliInput(stdin, "go", None)
        cli_input.start()
        assert stdin.closed.wait(_WAIT)
        assert stdin.texts() == ["go"]
        assert _ended(cli_input)

    def test_finish_and_stop_after_it_are_quiet(self):
        stdin = _Stdin()
        cli_input = CliInput(stdin, "go", None)
        cli_input.start()
        cli_input.finish(True)
        cli_input.stop()
        assert stdin.texts() == ["go"]

    def test_a_prompt_larger_than_the_pipe_buffer_does_not_block_start(self):
        read_fd, write_fd = os.pipe()
        prompt = "x" * 300_000
        cli_input = CliInput(os.fdopen(write_fd, "w"), prompt, None)
        cli_input.start()
        # `start` returned although nobody has read yet; the pipe holds 64 KB.
        with os.fdopen(read_fd) as reader:
            received = reader.read()
        assert json.loads(received)["message"]["content"] == prompt
        assert _ended(cli_input)


class TestWithAFeed:
    def test_the_prompt_goes_out_before_the_first_poll(self, poll_fast):
        stdin = _Stdin()
        written_at_poll = []

        def claim():
            written_at_poll.append(len(stdin.lines))
            polled.set()
            return []

        polled = threading.Event()
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        assert polled.wait(_WAIT)
        cli_input.stop()
        assert written_at_poll[0] == 1
        assert stdin.texts() == ["go"]

    def test_stdin_stays_open_after_the_prompt(self, poll_never):
        stdin = _Stdin()
        cli_input = CliInput(stdin, "go", SteerFeed(_Claim()))
        cli_input.start()
        stdin.wait_for_lines(1)
        assert not stdin.closed.is_set()
        assert cli_input._thread.is_alive()
        cli_input.stop()

    def test_notes_are_framed_and_sent_in_order_one_line_each(self, poll_fast):
        stdin = _Stdin()
        cli_input = CliInput(stdin, "go", SteerFeed(_Claim("first", "second\nline")))
        cli_input.start()
        stdin.wait_for_lines(3)
        cli_input.stop()
        assert stdin.texts() == ["go", frame_steer("first"), frame_steer("second\nline")]

    def test_a_note_that_arrives_later_is_sent(self, poll_fast):
        stdin = _Stdin()
        claim = _Claim()
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        assert claim.asked.wait(_WAIT)
        claim.notes = ["late"]
        stdin.wait_for_lines(2)
        cli_input.stop()
        assert stdin.texts() == ["go", frame_steer("late")]

    def test_take_sent_gives_each_written_note_once(self, poll_fast):
        stdin = _Stdin()
        writer = CliInput(stdin, "the prompt", SteerFeed(_Claim("one", "two")))
        writer.start()
        stdin.wait_for_lines(3)
        writer.stop()
        assert writer.take_sent() == ["one", "two"]
        assert writer.take_sent() == []

    def test_take_sent_leaves_out_a_note_that_was_not_written(self, poll_fast):
        stdin = _BrokenStdin(accepts=2)
        writer = CliInput(stdin, "the prompt", SteerFeed(_Claim("one", "two")))
        writer.start()
        assert _ended(writer)
        assert writer.take_sent() == ["one"]

    def test_a_feed_that_raises_is_polled_again(self, poll_fast):
        stdin = _Stdin()
        outcomes = [RuntimeError("boom"), ["after"]]

        def claim():
            outcome = outcomes.pop(0) if outcomes else []
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        stdin.wait_for_lines(2)
        cli_input.stop()
        assert stdin.texts() == ["go", frame_steer("after")]


class TestFinish:
    def test_it_claims_once_more_and_closes(self, poll_never):
        stdin = _Stdin()
        claim = _Claim("last")
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        cli_input.finish(True)
        assert stdin.texts() == ["go", frame_steer("last")]
        assert stdin.closed.is_set()
        assert claim.calls == 1
        assert _ended(cli_input)

    def test_without_the_claim_a_waiting_note_is_left_alone(self, poll_never):
        stdin = _Stdin()
        claim = _Claim("pending")
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        cli_input.finish(False)
        assert stdin.texts() == ["go"]
        assert stdin.closed.is_set()
        assert claim.calls == 0
        assert _ended(cli_input)

    def test_a_second_call_claims_nothing(self, poll_never):
        stdin = _Stdin()
        claim = _Claim("one")
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        cli_input.finish(True)
        claim.notes = ["two"]
        cli_input.finish(True)
        assert claim.calls == 1
        assert claim.notes == ["two"]

    def test_a_feed_that_raises_still_closes(self, poll_never):
        def claim():
            raise RuntimeError("boom")

        stdin = _Stdin()
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        cli_input.finish(True)
        assert stdin.closed.is_set()

    def test_it_waits_for_a_prompt_still_being_written(self, poll_never):
        """Nothing goes to the CLI ahead of the prompt, and no close cuts it off."""
        writing, let_go = threading.Event(), threading.Event()

        class Slow(_Stdin):
            def write(self, data):
                if not self.lines:
                    writing.set()
                    assert let_go.wait(_WAIT)
                return super().write(data)

        stdin = Slow()
        claim = _Claim("note")
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        assert writing.wait(_WAIT)
        finishing = threading.Thread(target=cli_input.finish, args=(True,), daemon=True)
        finishing.start()
        assert claim.calls == 0
        let_go.set()
        finishing.join(timeout=_WAIT)
        assert not finishing.is_alive()
        assert stdin.texts() == ["go", frame_steer("note")]


class TestStop:
    def test_it_closes_without_claiming_and_ends_the_thread(self, poll_never):
        stdin = _Stdin()
        claim = _Claim("pending")
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        cli_input.stop()
        assert not cli_input._thread.is_alive()
        assert stdin.closed.is_set()
        assert stdin.texts() == ["go"]
        assert claim.calls == 0

    def test_nothing_is_claimed_by_a_finish_after_it(self, poll_never):
        stdin = _Stdin()
        claim = _Claim("pending")
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        cli_input.stop()
        cli_input.finish(True)
        assert claim.calls == 0

    def test_a_blocked_write_does_not_hold_it_and_claims_nothing_after(
        self, poll_never, monkeypatch,
    ):
        monkeypatch.setattr(_cli_input, "STOP_WAIT_SECONDS", 0.05)
        writing, let_go = threading.Event(), threading.Event()

        class Blocked(_Stdin):
            def write(self, data):
                writing.set()
                assert let_go.wait(_WAIT)
                return super().write(data)

        stdin = Blocked()
        claim = _Claim("pending")
        cli_input = CliInput(stdin, "go", SteerFeed(claim))
        cli_input.start()
        assert writing.wait(_WAIT)
        cli_input.stop()
        assert cli_input._thread.is_alive()
        let_go.set()
        assert _ended(cli_input)
        assert claim.calls == 0
        assert stdin.closed.is_set()


class TestABrokenPipe:
    @pytest.mark.parametrize("error", [BrokenPipeError, OSError, ValueError])
    def test_the_prompt_failing_is_quiet_and_claims_nothing(self, poll_fast, error):
        claim = _Claim("pending")
        cli_input = CliInput(_BrokenStdin(error), "go", SteerFeed(claim))
        cli_input.start()
        assert _ended(cli_input)
        cli_input.finish(True)
        cli_input.stop()
        assert claim.calls == 0

    def test_a_note_failing_ends_the_polling_and_is_replayed(self, poll_fast):
        """The CLI is gone, so a later note stays pending for whatever runs next."""
        claim = _Claim("one", "two")
        feed = SteerFeed(claim)
        cli_input = CliInput(_BrokenStdin(accepts=1), "go", feed)
        cli_input.start()
        assert _ended(cli_input)
        assert claim.calls == 1
        feed.rewind()
        assert feed() == ["one", "two"]
