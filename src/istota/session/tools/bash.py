"""Bash tool.

Runs a shell command via ``asyncio.create_subprocess_exec`` so it can stream
partial output (``on_update``), honor the ``abort`` event (kill on cancel), and
enforce a wall-clock timeout — none of which a blocking ``subprocess.run`` gives
cleanly.

It wraps nothing. This code runs in ``istota.sandbox.tool_server``, which is itself the
process bubblewrap wrapped once for the whole attempt, so the command inherits
the namespace and the task cgroup by being forked from here rather than by
each call rebuilding either. See ``session/tools/__init__.py`` for the shape
that replaced, and why.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import tempfile
import time
from pathlib import Path

from istota.agent.coercion import coerce_arguments
from istota.agent.tools import AgentTool, ToolResult
from istota.llm.types import TextContent, ToolParameter, ToolSchema
from istota.sandbox.process_group import kill_group_if_live
from istota.sandbox.shell_exec import SIGPIPE_EXIT, SIGPIPE_NOTE, shell_argv

from .env import ToolEnv

# Read the pipe in chunks rather than by line. ``StreamReader.readline`` raises
# ValueError once a single line exceeds the reader's 64 KiB limit (minified JS,
# base64, ``jq -c``); chunked reads have no per-line ceiling and stream just as
# incrementally (NB-6).
_READ_CHUNK_BYTES = 65536

_START_FAILED_PREFIX = "Failed to start command: "
_ABORTED_SUFFIX = "\n[command aborted]"
_TIMED_OUT_MARKER = "\n[command timed out after "
_EXIT_CODE_RE = re.compile(r"\n\[exit code: (\d+)\][^\n]*\Z")


def bash_result_failed(text: str) -> bool:
    """True when a Bash result's text reports a failed command.

    Bash never sets ``is_error`` on a non-zero exit, since a no-match ``grep``
    is not a tool failure, so a caller counting failures reads the status
    suffix this module writes. SIGPIPE's 141 is not a failure (see
    ``shell_exec.SIGPIPE_NOTE``).
    """
    text = text or ""
    if text.startswith(_START_FAILED_PREFIX):
        return True
    last_line = text[text.rfind("\n"):]
    if last_line == _ABORTED_SUFFIX or last_line.startswith(_TIMED_OUT_MARKER):
        return True
    match = _EXIT_CODE_RE.search(text)
    return match is not None and int(match.group(1)) != SIGPIPE_EXIT


_DEFAULT_TIMEOUT_SECONDS = ToolEnv.__dataclass_fields__["bash_timeout_seconds"].default

# Module-level for the reason the file schemas are: `session/tools/remote.py`
# binds a proxy Bash by the same name, and the model is shown *that* one. One
# constant, two bindings. See `files.py`'s note.
BASH_SCHEMA = ToolSchema(
    name="Bash",
    description=(
        "Run a bash command in the working directory. Runs under "
        "`set -o pipefail`, so a pipeline reports the first failing stage "
        "rather than the last command — note that a non-final `grep` with "
        "no match fails the pipeline. Output (stdout+stderr) is captured "
        "and capped. Provide a short `description` for progress display. "
        f"A command is stopped after {_DEFAULT_TIMEOUT_SECONDS} seconds unless you "
        "pass `timeout` in milliseconds, which may go up to the task's own time "
        "limit: pass one for a build or a test run. Set `run_in_background` for a long "
        "build or a server: the call returns a job id at once, BashOutput reads "
        "the job and KillShell stops it, and it is killed when this task attempt "
        "ends, so it cannot serve a later task. A background job has no timeout "
        "unless you pass one."
    ),
    parameters=[
        ToolParameter(name="command", type="string", description="The command to run."),
        ToolParameter(name="description", type="string", description="5-10 word description."),
        ToolParameter(name="timeout", type="integer", description="Timeout in milliseconds.", required=False),
        ToolParameter(
            name="exclude_from_context",
            type="boolean",
            description=(
                "If true, keep the (possibly large/noisy) output out of the "
                "model's context — it still streams to the user. Use for "
                "commands whose output you don't need to reason over."
            ),
            required=False,
        ),
        ToolParameter(
            name="run_in_background",
            type="boolean",
            description="Start the command as a background job and return its id at once.",
            required=False,
        ),
    ],
)


def prepare_bash_arguments(args: dict) -> dict:
    """Coerce arg types, then fill a missing ``description`` with an empty one.

    The schema lists it as required so the model writes one, but it is only a
    progress label, and the required-key check would refuse the whole call.
    """
    out = coerce_arguments(args, BASH_SCHEMA)
    if out.get("description") is None:
        out["description"] = ""
    return out


async def spawn_shell(env: ToolEnv, command: str, *, stdin=None):
    """Start ``command`` the way every Bash call does, foreground or background."""
    # `pipefail` on, because the result this tool returns ends in
    # `[exit code: N]` and the model reads that as whether the command
    # worked. Without it a pipeline reported its last stage, so
    # `pytest … | tail -3` came back clean on a suite that failed. The bare
    # name rather than a probed absolute path: this process runs *inside*
    # the namespace, where bubblewrap binds `/usr` and need not reproduce
    # the host's `/bin` symlink, so PATH resolution in here is what has
    # always worked.
    cmd = shell_argv(command, bash="bash")

    # No sandbox wrap and no cgroup placement, and both absences are the
    # point of this seam rather than an omission (ISSUE-389). The process
    # running this code is `istota.sandbox.tool_server`, already inside the one
    # bwrap namespace the attempt gets and already a member of the task
    # cgroup — and membership is inherited at fork, so every command below
    # is contained by being forked from here. Re-wrapping would nest
    # bubblewrap inside a namespace built with `--unshare-user
    # --disable-userns`, which fails every Bash call rather than confining
    # anything; re-placing would open `cgroup.procs`, a path no sandbox
    # binds. `tests/linux/test_tool_server_lifecycle.py` is where the
    # inheritance is asserted against the kernel rather than assumed.
    return await asyncio.create_subprocess_exec(
        *cmd,
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=str(env.cwd),
        env=env.subprocess_env,
        # Own process group so a timeout/abort/cancel can SIGKILL the
        # whole tree — a command that backgrounds children otherwise
        # survives a bare child kill (NB-7).
        start_new_session=True,
    )


def make_bash_tool(env: ToolEnv, jobs=None) -> AgentTool:
    """``jobs`` is the attempt's ``bash_jobs.BackgroundJobs``. Untyped because that
    module imports this one; with none, ``run_in_background`` is refused."""
    schema = BASH_SCHEMA

    async def _execute(call_id, args, on_update, abort):
        command = args["command"]
        exclude_from_context = bool(args.get("exclude_from_context"))
        timeout_ms = args.get("timeout")
        timeout_s = (int(timeout_ms) / 1000.0) if timeout_ms else float(env.bash_timeout_seconds)
        if env.bash_max_timeout_seconds is not None:
            timeout_s = min(timeout_s, float(env.bash_max_timeout_seconds))

        if args.get("run_in_background"):
            if jobs is None:
                return ToolResult(
                    content=[TextContent(text="Background jobs are not available here.")],
                    is_error=True,
                )
            return await jobs.start(command, timeout_ms)

        try:
            proc = await spawn_shell(env, command)
        except (OSError, ValueError) as exc:
            return ToolResult(content=[TextContent(text=f"{_START_FAILED_PREFIX}{exc}")])

        out = bytearray()
        total_bytes = 0
        truncated = False
        deadline = time.monotonic() + timeout_s
        status = "ok"

        # Spill the full output to a task-scoped file when it exceeds the cap, so
        # the tail isn't silently lost — the model can Read it back. Best-effort:
        # any spill error degrades to cap-only truncation. Skipped when the caller
        # already excluded the output from context (they don't want it).
        spill = _SpillWriter(env) if (env.bash_spill_full_output and not exclude_from_context) else None

        # try/finally so *every* exit path — normal, timeout, abort, and a hard
        # task cancellation (CancelledError, a BaseException the loop's
        # `except Exception` won't catch) — kills and reaps the process group
        # instead of leaking a live subprocess holding its pipe (NB-6/NB-11).
        try:
            while True:
                if abort is not None and abort.is_set():
                    status = "aborted"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status = "timeout"
                    break
                try:
                    chunk = await asyncio.wait_for(
                        proc.stdout.read(_READ_CHUNK_BYTES), timeout=min(remaining, 0.5)
                    )
                except asyncio.TimeoutError:
                    if proc.returncode is not None:
                        break
                    continue
                if not chunk:
                    break  # EOF
                total_bytes += len(chunk)
                room = env.max_output_bytes - len(out)
                if room > 0:
                    out.extend(chunk[:room])
                    if len(out) >= env.max_output_bytes:
                        truncated = True
                        # Seed the spill with the buffered head + this chunk's
                        # overflow, then subsequent chunks stream straight to it.
                        if spill is not None:
                            spill.start(bytes(out))
                            spill.write(chunk[room:])
                elif spill is not None:
                    spill.write(chunk)
                if on_update is not None:
                    await on_update(chunk.decode("utf-8", "replace"))

            if status == "ok":
                # Reap so returncode is available for the exit-code suffix.
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=5)
        finally:
            if spill is not None:
                spill.close()
            # ``start_new_session=True`` gave the child its own group, so
            # killing the group takes down any backgrounded grandchildren (and
            # a bwrap wrapper) that a bare ``proc.kill()`` would leave running
            # (NB-7). Synchronous (no await) so it still fires while a
            # CancelledError is unwinding the coroutine.
            kill_group_if_live(proc)
            await _reap(proc)

        text = out.decode("utf-8", "replace")
        if truncated:
            spill_path = spill.path if spill is not None else None
            if spill_path is not None:
                text += (
                    f"\n… [output truncated at {env.max_output_bytes} bytes; "
                    f"full output: {spill_path}]"
                )
            else:
                text += f"\n… [output truncated at {env.max_output_bytes} bytes]"

        # Failure markers are kept separate so they can ride along even when the
        # body is excluded from context — a failed/aborted/timed-out command the
        # model can't see the status of would be reasoned about as a success.
        status_suffix = ""
        if status == "aborted":
            status_suffix = _ABORTED_SUFFIX
        elif status == "timeout":
            status_suffix = f"{_TIMED_OUT_MARKER}{timeout_s:.0f}s]"
        elif proc.returncode == SIGPIPE_EXIT:
            # `pipefail`'s one recognisable cost. A bare 141 reads as a failure;
            # `yes | head -1` is a correct command that now reports one.
            status_suffix = f"\n[exit code: {SIGPIPE_EXIT}] {SIGPIPE_NOTE}"
        elif proc.returncode not in (0, None):
            status_suffix = f"\n[exit code: {proc.returncode}]"
        text += status_suffix

        if not text.strip():
            text = "(no output)"

        # The full output already streamed to the progress surface via
        # ``on_update``. When the caller asked to exclude it from context, the
        # model sees only a short stub so noisy output doesn't bloat the window —
        # but the status suffix is appended so a failure still surfaces.
        if exclude_from_context:
            # Report the true byte count (NB-20), not the truncation-capped
            # buffer length — the point of the stub is to tell the model how
            # much output it isn't seeing.
            stub = (
                f"[output shown to user; {total_bytes} bytes omitted from context]"
                + status_suffix
            )
            return ToolResult(content=[TextContent(text=stub)])
        return ToolResult(content=[TextContent(text=text)])

    return AgentTool(
        schema=schema,
        execute=_execute,
        execution_mode="sequential",
        prepare_arguments=prepare_bash_arguments,
    )


class _SpillWriter:
    """Lazily-opened file for the full over-cap Bash output.

    Best-effort: any open/write failure nulls ``path`` so the caller degrades to
    cap-only truncation. The file is opened on the first ``start`` (i.e. the
    first time output crosses the cap), so a small command never touches disk.
    """

    def __init__(self, env: ToolEnv):
        self._base = env.deferred_dir or Path(tempfile.gettempdir())
        self._fh = None
        self.path: Path | None = None

    def start(self, head: bytes) -> None:
        if self._fh is not None or self.path is not None:
            return
        try:
            self._base.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix="bash_output_", suffix=".txt", dir=str(self._base))
            self._fh = os.fdopen(fd, "w+b")
            self.path = Path(name)
            self._fh.write(head)
        except OSError:
            self._fail()

    def write(self, data: bytes) -> None:
        if self._fh is None:
            return
        try:
            self._fh.write(data)
        except OSError:
            self._fail()

    def read_at(self, offset: int, size: int) -> bytes:
        """From the open descriptor, so a swapped name changes nothing."""
        if self._fh is None:
            return b""
        try:
            self._fh.flush()
            return os.pread(self._fh.fileno(), size, offset)
        except OSError:
            return b""

    def _fail(self) -> None:
        if self._fh is not None:
            with contextlib.suppress(OSError):
                self._fh.close()
        self._fh = None
        self.path = None

    def close(self) -> None:
        if self._fh is not None:
            with contextlib.suppress(OSError):
                self._fh.close()
            self._fh = None


async def _reap(proc) -> None:
    # Best-effort: the SIGKILL already fired synchronously, so even if this await
    # is interrupted (CancelledError) the OS/asyncio child watcher still reaps
    # the dead process — this just avoids a "pending task destroyed" warning.
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        pass
