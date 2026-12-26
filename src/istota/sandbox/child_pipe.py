"""One request into a child's stdin and one bounded answer out of its stdout.

For the disposable parsers: `credentials/kdbx_worker` (a KeePass file),
`decode_worker` (an image) and `relics/check` (a page). The child gets an environment its caller built, its
own session, and no stderr, so nothing it says about a stranger's file reaches
a log. It is killed with its group and reaped before `exchange` returns, on
every path.
"""

from __future__ import annotations

import contextlib
import os
import selectors
import subprocess
import threading
import time
from collections.abc import Iterable

from istota.sandbox.process_group import kill_group_if_live


class ChildError(Exception):
    """The child gave no answer."""


class ChildNotStarted(ChildError):
    pass


class ChildTimeout(ChildError):
    pass


class ChildTooLarge(ChildError):
    """More output than the caller takes."""


class ChildFailed(ChildError):
    """An exit status other than 0, in `returncode`."""

    def __init__(self, returncode: int):
        super().__init__(f"exit {returncode}")
        self.returncode = returncode


def exchange(
    argv: list[str],
    feed: Iterable[bytes],
    *,
    env: dict[str, str],
    cap: int,
    timeout: float,
    pass_fds: tuple[int, ...] = (),
) -> bytes:
    """Up to `cap` bytes of `argv`'s stdout, `feed` written to its stdin."""
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=pass_fds,
            env=env,
            close_fds=True,
            start_new_session=True,
        )
    except (OSError, ValueError):
        raise ChildNotStarted("the child could not start") from None
    writer = threading.Thread(target=_write_all, args=(process.stdin, feed), daemon=True)
    try:
        try:
            writer.start()
        except RuntimeError:
            raise ChildNotStarted("no thread to feed the child") from None
        output = _read_bounded(process.stdout, cap, deadline)
        if len(output) > cap:
            raise ChildTooLarge(f"over {cap} bytes")
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise ChildTimeout("the child did not exit before the deadline") from None
        if process.returncode != 0:
            raise ChildFailed(process.returncode)
        return output
    finally:
        kill_group_if_live(process)
        process.wait()
        if writer.ident is not None:
            writer.join()
        with contextlib.suppress(OSError):
            if process.stdout is not None:
                process.stdout.close()


def _write_all(stream, feed: Iterable[bytes]) -> None:
    try:
        for chunk in feed:
            stream.write(chunk)
        stream.flush()
    except (OSError, ValueError):
        # The child has gone, or a source could not be read. Its answer, or
        # the lack of one, is what the caller sees.
        pass
    finally:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def _read_bounded(stream, cap: int, deadline: float) -> bytes:
    """Up to `cap + 1` bytes until EOF; `ChildTimeout` at `deadline`."""
    chunks: list[bytes] = []
    size = 0
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while size <= cap:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ChildTimeout("no answer before the deadline")
            if not selector.select(remaining):
                continue
            chunk = os.read(stream.fileno(), min(65536, cap + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    return b"".join(chunks)
