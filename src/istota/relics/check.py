"""`document.unloadable_refs` in a child process, so that it can be ended.

It reads with `html.parser`, whose time grows with the square of some input
(many tags that never close), and the file is the agent's, possibly steered by
what somebody else wrote. The parent kills the child at the deadline, and the
child's own alarm ends it if the parent has gone. On Linux its memory is capped
too. A file whose check does not finish is refused, never passed.
"""

from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass

from istota.sandbox import child_pipe
from istota.sandbox.child_env import clean_env

TIMEOUT_SECONDS = 15.0
#: How much of the list goes back to the agent, which sees the rest once these are fixed.
MAX_LISTED = 40
MAX_ITEM_CHARS = 300

_ADDRESS_SPACE_BYTES = 1024 * 1024 * 1024
_ANSWER_MAX_BYTES = 256 * 1024


class CheckError(Exception):
    """No answer. ``reason`` is ``too_complex`` past the deadline, else ``check_failed``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Unloadable:
    """The first `MAX_LISTED` of what will not load, and how many ``more`` there are."""

    found: tuple[str, ...] = ()
    more: int = 0


def unloadable(content: bytes) -> Unloadable:
    """What `document.unloadable_refs` finds in ``content``, which is UTF-8."""
    timeout = TIMEOUT_SECONDS
    try:
        raw = child_pipe.exchange(
            _command(timeout), (content,), env=clean_env(), cap=_ANSWER_MAX_BYTES, timeout=timeout,
        )
        answer = json.loads(raw)
        return Unloadable(tuple(answer["found"]), answer["more"])
    except child_pipe.ChildTimeout:
        raise CheckError("too_complex") from None
    except (child_pipe.ChildError, ValueError, KeyError, TypeError):
        raise CheckError("check_failed") from None


def _command(timeout: float) -> list[str]:
    return [sys.executable, "-I", "-m", "istota.relics.check", str(max(1, math.ceil(timeout)))]


# --- the child ---------------------------------------------------------------


def main() -> int:
    import signal

    # The default action ends the process even inside one long match.
    signal.alarm(int(sys.argv[1]))
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (_ADDRESS_SPACE_BYTES, _ADDRESS_SPACE_BYTES))
    from istota.relics.document import unloadable_refs

    found = unloadable_refs(sys.stdin.buffer.read().decode("utf-8"))
    answer = {"found": [item[:MAX_ITEM_CHARS] for item in found[:MAX_LISTED]],
              "more": max(0, len(found) - MAX_LISTED)}
    sys.stdout.write(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
