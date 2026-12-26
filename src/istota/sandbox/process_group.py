"""Signal a subprocess and every descendant that shares its process group.

Killing a task's subprocess by pid alone leaves its children running. The
incident behind ISSUE-257 was a `pytest -n auto` run started by a task: the
`claude` CLI was killed on timeout, the four pytest workers it had spawned
were not, and they ran to completion on a 4-core production host. The same
holds for `!stop` and the web cancel endpoint, which are the paths a user
actually reaches for when a task is eating the machine.

The guard is the point of this module. ``os.killpg`` takes a *group*, and a
pid that does not lead its own group shares one with whoever spawned it — for
a child the daemon started without ``start_new_session``, that group is the
daemon's. Signalling it would kill the scheduler along with the task. So the
group is only ever signalled when the pid leads it, and anything else falls
back to the single process.

The fallback is what makes a *non-leader* pid safe. ClaudeCodeBrain's streaming
child is a session leader after this change, so `!stop` signals its whole
command tree, which is what a cancel wants. ClaudeCodeBrain's non-streaming child is
the writer that does *not* lead a group: it reports its pid since ISSUE-550,
and the fallback is what signals it alone rather than the daemon's group.

**A recorded ``worker_pid`` is signalled only by the process that runs the
scheduler** (ISSUE-701). The pid is a number in the scheduler's PID namespace.
On the Docker stack the web app is another container with its own namespace,
where uvicorn is PID 1, so the same number there names nothing or a web-side
process running as the same uid. `signal_task_worker` is the one entry for
cancels issued from outside the attempt (the attempt's own
`scheduler._task_cancel_watch` signals its child directly): it signals only once `run_daemon` has called `own_task_pids`
under its singleton lock, which covers the daemon and the single-process
`istota serve`. Anywhere else the cancel rests on `cancel_requested`, which the
worker's own process watches and acts on (`scheduler._task_cancel_watch`,
ISSUE-812).

stdlib-only leaf so any module can import it without a cycle. Never raises.
"""

from __future__ import annotations

import logging
import os
import selectors
import signal
import subprocess
import time
from typing import IO

__all__ = [
    "OutputLimitExceeded",
    "kill_group_if_live",
    "kill_process_group",
    "own_task_pids",
    "run_capture",
    "signal_task_worker",
    "task_pids_are_local",
]

logger = logging.getLogger(__name__)

_task_pids_are_local = False


def own_task_pids(owned: bool) -> None:
    """Record whether this process runs the scheduler that writes `worker_pid`.

    `run_daemon` sets it once it holds the daemon lock and clears it before
    releasing the lock.
    """
    global _task_pids_are_local
    _task_pids_are_local = owned


def task_pids_are_local() -> bool:
    return _task_pids_are_local


def signal_task_worker(pid: int, sig: int = signal.SIGTERM) -> str:
    """Signal a task's recorded `worker_pid`, if it is this process's to signal.

    Returns ``"elsewhere"`` without signalling when this process is not the
    scheduler, else what `kill_process_group` returns. Never raises.
    """
    if not _task_pids_are_local:
        logger.debug("signal_task_worker pid=%s skipped: not the scheduler process", pid)
        return "elsewhere"
    return kill_process_group(pid, sig)


def kill_process_group(pid: int, sig: int = signal.SIGKILL) -> str:
    """Send `sig` to `pid`'s process group, or to `pid` alone if it leads none.

    Returns what was signalled: ``"group"``, ``"process"``, or ``"gone"`` when
    the pid named nothing — a task that finished between the cancel and the
    signal is the ordinary race, not an error.

    Never raises, and that is load-bearing rather than tidy: the streaming
    brain's timeout calls this from a `threading.Timer` callback that has no
    `try`, so an exception here would kill the timer thread *after* the timeout
    flag is set — the task would report a timeout while the process it named ran
    on, which is the symptom this module exists to remove.
    """
    try:
        outcome = _signal(pid, sig)
    except Exception:
        logger.warning("kill_process_group(%r, %r) raised", pid, sig, exc_info=True)
        return "gone"
    # The only record of a kill that did not land. A `!stop` that visibly fails
    # to stop anything is otherwise indistinguishable from one that worked.
    logger.debug("kill_process_group pid=%s sig=%s outcome=%s", pid, sig, outcome)
    return outcome


def kill_group_if_live(process, sig: int = signal.SIGKILL) -> None:
    """Signal `process`'s group, unless it has already been reaped.

    `process` is anything carrying `.returncode` and `.pid` — a
    `subprocess.Popen` or an `asyncio.subprocess.Process`.

    The guard is the whole point. `Popen.kill()` goes through
    `Popen.send_signal`, which no-ops once the child is reaped; a raw pid
    carries no such check. Every caller here signals from somewhere that can
    still fire after the reap — a `threading.Timer` that outlives
    `process.wait()`, a `finally` unwinding a cancelled coroutine, a timeout
    handler running after `communicate()` returned. By then the OS may have
    handed that number to an unrelated process, whose *group* we would kill.

    `sig` defaults to SIGKILL, matching `kill_process_group` above and what all
    of today's callers pass. Never raises: `kill_process_group` swallows, and
    reading `.returncode` off a live process object cannot fail.
    """
    if process.returncode is not None:
        return
    kill_process_group(process.pid, sig)


def _signal(pid: int, sig: int) -> str:
    # os.kill(0, sig) signals our own process group and os.kill(-1, sig)
    # signals every process we may signal. A cleared or absent worker_pid must
    # never reach either.
    if pid <= 0:
        return "gone"

    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        pgid = None

    if pgid == pid:
        try:
            os.killpg(pgid, sig)
            return "group"
        except (ProcessLookupError, PermissionError, OSError):
            pass  # raced, or not ours — try the process on its own below

    try:
        os.kill(pid, sig)
        return "process"
    except (ProcessLookupError, PermissionError, OSError):
        return "gone"


class OutputLimitExceeded(subprocess.SubprocessError):
    """A child wrote more than its caller agreed to hold in memory."""

    def __init__(self, limit: int):
        super().__init__(f"output exceeded {limit} bytes")
        self.limit = limit


def _pipes(proc: subprocess.Popen) -> tuple[IO[bytes], IO[bytes]]:
    if proc.stdout is None or proc.stderr is None:
        raise ValueError("the process was not started with both pipes")
    return proc.stdout, proc.stderr


def _read_bounded(proc: subprocess.Popen, timeout: float, limit: int) -> tuple[bytes, bytes]:
    """Drain both pipes and reap ``proc``, under one deadline and one byte cap."""
    deadline = time.monotonic() + timeout
    stdout, stderr = _pipes(proc)
    chunks: dict[IO[bytes], list[bytes]] = {stdout: [], stderr: []}
    total = 0
    with selectors.DefaultSelector() as selector:
        for stream in chunks:
            selector.register(stream, selectors.EVENT_READ, stream)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                total += len(chunk)
                if total > limit:
                    raise OutputLimitExceeded(limit)
                chunks[key.data].append(chunk)
    try:
        proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        raise subprocess.TimeoutExpired(proc.args, timeout) from None
    return b"".join(chunks[stdout]), b"".join(chunks[stderr])


def _run_capture_bounded(
    proc: subprocess.Popen, timeout: float, limit: int,
) -> subprocess.CompletedProcess:
    stdout, stderr = _pipes(proc)
    try:
        out, err = _read_bounded(proc, timeout, limit)
    except subprocess.SubprocessError:
        kill_group_if_live(proc)
        # Not a drain: a descendant that left the group can still feed these.
        stdout.close()
        stderr.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        raise
    stdout.close()
    stderr.close()
    return subprocess.CompletedProcess(
        proc.args, proc.returncode,
        out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace"),
    )


def run_capture(
    cmd, *, timeout: float, cwd: str | None = None, env: dict, preexec_fn=None,
    pass_fds=(), max_output_bytes: int | None = None, on_spawn=None,
) -> subprocess.CompletedProcess:
    """Run a subprocess capturing stdout/stderr, killing the whole process
    *group* on timeout.

    ``subprocess.run(timeout=…)`` only SIGKILLs the direct child, then calls
    ``communicate()`` again to reap it — which blocks indefinitely when an
    orphaned grandchild inherited the stdout/stderr pipe. A CRON ``command:``
    that backgrounds a child (or a skill CLI that shells out) therefore wedges
    its worker past the timeout, and because the per-task heartbeat thread keeps
    pinging, the stuck-running reaper never reclaims it — the location-alert task
    held its only background slot for 6+ hours that way. ``start_new_session``
    puts the child in its own process group so the timeout can ``os.killpg`` the
    whole tree, releasing the pipe. Re-raises ``TimeoutExpired`` so callers
    handle the deadline exactly as before; otherwise returns a CompletedProcess
    so call sites keep using ``.returncode`` / ``.stdout`` / ``.stderr``.

    ``max_output_bytes`` bounds what stdout and stderr together may hold in this
    process; a child past it loses its group and the call raises
    `OutputLimitExceeded`. Set it wherever the child's output is somebody else's
    to choose (#890). ``on_spawn`` receives the `Popen` before anything is read,
    so a caller can kill the group when the work it belongs to ends.
    """
    # Always an argv list, never `shell=True`. A caller wanting a shell builds
    # one with `shell_exec.shell_argv`, which sets `pipefail`; reintroducing
    # `shell=True` here would quietly reintroduce the status bug it fixes.
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env, text=max_output_bytes is None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, preexec_fn=preexec_fn, pass_fds=pass_fds,
    )
    if on_spawn is not None:
        on_spawn(proc)
    if max_output_bytes is not None:
        return _run_capture_bounded(proc, timeout, max_output_bytes)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # `start_new_session=True` above, so the child leads its own group and
        # the shared helper takes the group path; the single-process fallback
        # covers a group that is already gone.
        #
        # The helper's reaped guard is dead code *here* and must not be leaned
        # on: `communicate(timeout=…)` raises from inside `_communicate`,
        # before its trailing `wait()`, so `returncode` is still None. A
        # `proc.poll()` added between the two — the natural thing to reach for
        # when adding a log line — would set it and silently turn this kill
        # into a no-op, orphaning the group. That is the ISSUE-257 shape.
        kill_group_if_live(proc)
        # The group is dead now, so this drains the pipes and reaps without
        # blocking; bound it anyway so a pathological case can't hang the worker.
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
