"""`SteerFeed`: mid-flight notes a restarted run can be given again."""

import threading

import pytest

from istota.brain._steering import STEER_FRAME, SteerFeed, frame_steer, note_excerpt


def _claims(*batches):
    """A claim that returns each batch once, then nothing, as the table does."""
    remaining = [list(b) for b in batches]

    def claim():
        return remaining.pop(0) if remaining else []

    return claim


class TestSteerFeed:
    def test_each_note_is_handed_out_once(self):
        feed = SteerFeed(_claims(["one"], ["two", "three"]))
        assert feed() == ["one"]
        assert feed() == ["two", "three"]
        assert feed() == []

    def test_rewind_hands_out_the_delivered_notes_before_new_ones(self):
        feed = SteerFeed(_claims(["one"], ["two"], ["three"]))
        feed()
        feed()
        feed.rewind()
        assert feed() == ["one", "two", "three"]
        assert feed() == []

    def test_every_rewind_replays_from_the_start(self):
        feed = SteerFeed(_claims(["one"]))
        feed()
        for _ in range(2):
            feed.rewind()
            assert feed() == ["one"]

    def test_rewind_on_a_fresh_feed_does_nothing(self):
        feed = SteerFeed(_claims(["one"]))
        feed.rewind()
        assert feed() == ["one"]
        assert feed() == []

    def test_two_notes_with_the_same_text_are_both_kept(self):
        feed = SteerFeed(_claims(["again"], ["again"]))
        assert feed() == ["again"]
        assert feed() == ["again"]
        feed.rewind()
        assert feed() == ["again", "again"]

    def test_a_caller_mutating_its_batch_does_not_change_the_replay(self):
        feed = SteerFeed(_claims(["one", "two"]))
        feed().clear()
        feed.rewind()
        assert feed() == ["one", "two"]

    def test_a_failed_claim_loses_no_note(self):
        def failing_second():
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("database is locked")
            return ["one"] if len(calls) == 1 else []

        calls: list[int] = []
        feed = SteerFeed(failing_second)
        assert feed() == ["one"]
        feed.rewind()
        with pytest.raises(RuntimeError):
            feed()
        assert feed() == ["one"]

    def test_a_rewind_during_a_claim_replays_that_claims_notes(self):
        """The old run's poll can still be inside the claim when the next run
        starts. A rewind that did not wait would set the cursor first, and the
        old poll would then move it past a note only the dead run was given."""
        claiming = threading.Event()
        release = threading.Event()
        claimed = []

        def claim():
            if claimed:
                return []
            claimed.append(1)
            claiming.set()
            release.wait(5)
            return ["one"]

        feed = SteerFeed(claim)
        old_poll = threading.Thread(target=feed)
        old_poll.start()
        assert claiming.wait(5)
        rewinder = threading.Thread(target=feed.rewind)
        rewinder.start()
        rewinder.join(0.1)
        assert rewinder.is_alive()
        release.set()
        old_poll.join(5)
        rewinder.join(5)
        assert feed() == ["one"]


class TestFrameSteer:
    def test_the_frame_comes_before_the_text(self):
        framed = frame_steer("/clear @notes.txt")
        assert framed == STEER_FRAME.format(text="/clear @notes.txt")
        assert framed.startswith("[The user sent this while you were working.")
        assert framed.endswith("/clear @notes.txt")

    def test_braces_in_the_text_are_literal(self):
        assert frame_steer("use {text} and {0}").endswith("use {text} and {0}")


class TestReachedModel:
    def test_a_note_is_new_once_over_every_run(self):
        """A restarted run gives the model the earlier notes again, and the
        live view has already shown those."""
        feed = SteerFeed(_claims(["one", "two"], ["three"]))
        feed()
        assert feed.reached_model() is True
        feed.rewind()
        feed()
        assert [feed.reached_model() for _ in range(3)] == [False, True, True]
        feed.rewind()
        assert [feed.reached_model() for _ in range(3)] == [False, False, False]


def test_an_excerpt_is_bounded():
    assert note_excerpt(" a joke ") == "a joke"
    assert len(note_excerpt("x" * 9000)) == 500
