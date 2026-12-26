"""The daemon's side of the speech model download.

Nothing downloads the model during a message: it is 1.4 GB. So the daemon does
it once at each start, on a thread of its own that only waits for a child
process (`fetch`). The child holds the Hub client's memory, and can be killed in
the middle of a transfer; what it has downloaded is taken up by the next try.

Stdlib and light modules only, like `out_of_process`: nothing here loads the
engine into the daemon.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator

from istota.sandbox.child_env import clean_env
from istota.sandbox.process_group import kill_group_if_live
from istota.skills.whisper import models
from istota.skills.whisper.out_of_process import CHILD_ENV

logger = logging.getLogger("istota.whisper.background_fetch")

#: The wait after a failed try doubles from the first to the longest. The tries
#: have no limit, so an install that is offline for a day needs no restart.
RETRY_FIRST_DELAY = 60.0
RETRY_MAX_DELAY = 6 * 3600.0

#: One try is given up after this long. A slow line needs hours for 1.4 GB.
TRY_TIMEOUT = 6 * 3600.0

#: How often a waiting try looks whether the daemon is stopping.
_POLL_SECONDS = 1.0


def start(config) -> Callable[[], None]:
    """Fetch the configured model on a thread, and return what stops it.

    Stopping kills the child and waits for the thread for a moment. An install
    that transcribes nothing starts neither.
    """
    if (reason := models.why_not_wanted(config)) is not None:
        logger.info("No speech model is downloaded: %s", reason)
        return lambda: None
    if (problem := config.transcription.problem()) is not None:
        logger.warning("No speech model is downloaded. %s", problem)
        return lambda: None
    stopping = threading.Event()
    thread = threading.Thread(
        target=keep_trying, args=(config.transcription.model, stopping), name="speech-model-fetch", daemon=True,
    )
    thread.start()

    def stop() -> None:
        stopping.set()
        thread.join(timeout=5 * _POLL_SECONDS)

    return stop


def keep_trying(model: str, stopping: threading.Event) -> None:
    """Fetch `model` until a try works or the daemon stops."""
    for delay in _retry_delays():
        problem = fetch_once(model, stopping)
        if stopping.is_set():
            return
        if problem is None:
            logger.info("The speech model %s is ready", model)
            return
        logger.warning(
            "The speech model %s is not downloaded, so nothing is transcribed. Next try in %.0f minutes. %s",
            model, delay / 60, problem,
        )
        if stopping.wait(delay):
            return


#: The Hub's own transfer protocol starts an interrupted file again from nothing;
#: over plain HTTP the next try goes on where the last one stopped.
_PLAIN_HTTP = {"HF_HUB_DISABLE_XET": "1"}


def _retry_delays() -> Iterator[float]:
    delay = RETRY_FIRST_DELAY
    while True:
        yield delay
        delay = min(delay * 2, RETRY_MAX_DELAY)


def fetch_once(model: str, stopping: threading.Event) -> str | None:
    """One try in a child process: why it failed, or None. Never raises."""
    try:
        child = subprocess.Popen(
            [sys.executable, "-P", "-m", "istota.skills.whisper.fetch", model],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", env=clean_env(CHILD_ENV) | _PLAIN_HTTP, start_new_session=True,
        )
    except OSError as e:
        return f"The download could not be started: {e}"
    waited = 0.0
    while True:
        try:
            _, stderr = child.communicate(timeout=_POLL_SECONDS)
            break
        except subprocess.TimeoutExpired:
            waited += _POLL_SECONDS
        if stopping.is_set() or waited >= TRY_TIMEOUT:
            kill_group_if_live(child)
            child.communicate()
            return "It took too long"
    if child.returncode == 0:
        return None
    lines = (stderr or "").strip().splitlines()
    return lines[-1][:500] if lines else f"The download ended with status {child.returncode}"
