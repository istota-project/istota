"""The writer that owns the `claude` CLI's stdin on a tool-harness run.

With `--input-format stream-json` the CLI reads one JSON user message per line
for as long as stdin is open, and takes one that arrives mid-run into the next
model request. The prompt is the first message and each `!steer` note a later
one. A text-only run is a single request with nothing to steer and keeps
`-p -`, with its prompt as plain text.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import TextIO

from ._steering import STEER_POLL_INTERVAL_SECONDS, frame_steer

logger = logging.getLogger("istota.brain.cli_input")

# How long `stop` waits for a writer blocked on a CLI that stopped reading.
STOP_WAIT_SECONDS = 5.0


def user_message_line(text: str) -> str:
    """One user message as the CLI's `stream-json` input reads it.

    The default ASCII escaping keeps any text on one line and always encodes,
    a lone surrogate included.
    """
    message = {"type": "user", "message": {"role": "user", "content": text}}
    return json.dumps(message) + "\n"


class CliInput:
    """Writes the prompt, then the notes from ``feed`` until the run is over.

    Without a feed stdin closes right after the prompt. With one it stays open
    until `finish` or `stop`, or until the pipe breaks: nothing is claimed for a
    CLI that can no longer read it.
    """

    def __init__(
        self, stdin: TextIO, prompt: str, feed: Callable[[], list[str]] | None,
    ) -> None:
        self._stdin = stdin
        self._prompt = prompt
        self._feed = feed
        # Notes written and not yet taken by `take_sent`.
        self._sent: deque[str] = deque()
        # Held for every write, claim and close.
        self._lock = threading.Lock()
        self._over = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        # Taken here and released by the thread once the prompt is out, so a
        # `finish` or `stop` that comes early cannot get ahead of it.
        self._lock.acquire()
        self._thread.start()

    def take_sent(self) -> list[str]:
        """The notes written since the last call. Never waits for the writer."""
        return [self._sent.popleft() for _ in range(len(self._sent))]

    def finish(self, claim: bool) -> None:
        """The CLI printed a result: send what is waiting, then close stdin.

        ``claim=False`` leaves a waiting note pending for the next run.
        """
        with self._lock:
            if self._over.is_set():
                return
            if claim:
                self._send_notes()
            self._close()

    def stop(self) -> None:
        """Close without claiming, and wait a bounded time for the writer to end."""
        self._over.set()
        deadline = time.monotonic() + STOP_WAIT_SECONDS
        # A writer blocked in a write holds the lock. It closes stdin itself.
        if self._lock.acquire(timeout=STOP_WAIT_SECONDS):
            try:
                self._close()
            finally:
                self._lock.release()
        self._thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def _run(self) -> None:
        try:
            self._write(self._prompt)
            if self._feed is None:
                self._close()
        finally:
            self._lock.release()
        while not self._over.wait(STEER_POLL_INTERVAL_SECONDS):
            with self._lock:
                if not self._over.is_set():
                    self._send_notes()
        with self._lock:
            self._close()

    def _send_notes(self) -> None:
        if self._feed is None:
            return
        try:
            notes = self._feed()
        except Exception:
            logger.debug("reading the steer feed raised", exc_info=True)
            return
        for note in notes:
            # Before the write, or the CLI could answer it before it is here.
            self._sent.append(note)
            if not self._write(frame_steer(note)):
                with contextlib.suppress(IndexError):
                    self._sent.pop()
                return

    def _write(self, text: str) -> bool:
        try:
            self._stdin.write(user_message_line(text))
            self._stdin.flush()
            return True
        except (OSError, ValueError):
            # The CLI exited or closed its end. ValueError is a closed file.
            self._close()
            return False

    def _close(self) -> None:
        self._over.set()
        try:
            self._stdin.close()
        except (OSError, ValueError):
            pass
