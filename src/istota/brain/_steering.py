"""Mid-flight steering (`!steer`), the half every brain shares.

A note is claimed from `task_steers` once and marked consumed, but a run can be
started again from the original prompt: an in-brain retry, or a reroute to the
other brain. `SteerFeed` remembers what it handed out so the new run gets it too.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

# How a note is framed when injected as a user turn. The explicit wording tells
# the model the message is *additive* — a live nudge, not a correction that
# invalidates work already in progress — so it adjusts course without discarding
# what it has done or losing the thread.
STEER_FRAME = (
    "[The user sent this while you were working. Adjust course as needed; "
    "you don't have to abandon work already in progress.] {text}"
)

#: The `execution_trace` entry and `task_events` kind of a note, where the model
#: got it.
STEER_TRACE_TYPE = "steer"

NOTE_EXCERPT_CHARS = 500

# How often a brain reads the feed, matching the cancel-poll cadence.
STEER_POLL_INTERVAL_SECONDS = 2.0


def frame_steer(text: str) -> str:
    return STEER_FRAME.format(text=text)


def is_steer_frame(text: str) -> bool:
    """Whether a user turn holds a note. Anywhere in it, since the CLI can put several
    messages in one turn."""
    return STEER_FRAME.partition("{text}")[0].rstrip() in text


def note_excerpt(text: str) -> str:
    """A note as the turn holds it, live and from the trace alike.

    The web client finds the note's own row by this text (`isExcerptOf` in
    `web/src/lib/stores/segments.ts`), so change the two together.
    """
    text = text.strip()
    if len(text) <= NOTE_EXCERPT_CHARS:
        return text
    return text[: NOTE_EXCERPT_CHARS - 1] + "…"


class SteerFeed:
    """The notes for one task attempt, over every run that attempt takes.

    ``claim`` returns the notes that arrived since its last call. The lock is
    held across it, so a `rewind` waits for a poll the previous run left behind
    instead of having its cursor moved by one.
    """

    def __init__(self, claim: Callable[[], list[str]]) -> None:
        self._claim = claim
        self._lock = threading.Lock()
        self._delivered: list[str] = []
        self._cursor = 0
        # Notes the model of this run got, and the most any run's got. Both are
        # touched by the thread that runs the brain and no other.
        self._reached = 0
        self._announced = 0

    def __call__(self) -> list[str]:
        """Notes not yet given to the current run: replayed ones first, then new."""
        with self._lock:
            self._delivered.extend(self._claim())
            notes = self._delivered[self._cursor:]
            self._cursor = len(self._delivered)
            return notes

    def reached_model(self) -> bool:
        """The next note, in order, went into a model request of this run.

        True the first time over all runs. A restarted run gets the earlier
        notes again, and the live view has shown those already.
        """
        self._reached += 1
        first = self._reached > self._announced
        self._announced = max(self._announced, self._reached)
        return first

    def rewind(self) -> None:
        """A new run starts from the original prompt: hand out every note again."""
        with self._lock:
            self._cursor = 0
        self._reached = 0
