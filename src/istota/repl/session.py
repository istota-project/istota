"""Interactive terminal REPL session.

A full-stack assistant turn loop: each input line becomes a ``source_type="repl"``
task with ``output_target="stream"``, executed inline via
``scheduler.run_task_inline`` (no daemon required — works on the bwrap host, on
Mac/dev, and via ``docker compose exec``). Tool/agent events stream live to the
terminal; deferred memory/kv/KG/health writes persist via the inline drain.

The stable ``repl-<user>-<uuid>`` conversation token (no colons, so it is a safe
``Channels/<token>/`` path and bwrap bind) is what gives multi-turn context:
``db.get_conversation_history``, channel memory, and sticky-skill carry-forward
all key off it once the executor's interactive gates include ``repl``.
"""

from __future__ import annotations

import re
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from .terminal import TerminalSubscriber

if TYPE_CHECKING:
    from ..config import Config

_HELP = """\
Commands:
  /exit, /quit   end the session
  /clear         start a fresh conversation (new context)
  /model <alias> set the model for subsequent turns (e.g. opus, sonnet, default)
  /effort <tier> set reasoning effort (low|medium|high|xhigh|max|default)
  /help          show this help
  !stop [ID]     cancel a task (Ctrl-C stops the one running here)
  !confirm [ID] [no|trust]
                 answer a held task (also !yes, !no)
Anything else is sent to the assistant, other !commands included.
"""

# The `!commands` the REPL runs itself, through the shared dispatch and its
# checks (#1266). Every other `!line` stays a prompt.
_REPL_COMMANDS = frozenset({"stop", "confirm"})


def _mint_token(user_id: str) -> str:
    """A conversation token `validate_conversation_token` accepts.

    A user id may hold characters a token may not (`first.last`), and the
    executor fails a task whose token is not one (#979), so they become `-`.
    """
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", user_id)
    return f"repl-{safe}-{uuid.uuid4().hex[:8]}"


def _resolve_workspace(workspace: str) -> Path | None:
    """Map the --workspace flag to a directory (or None for the temp dir).

    ``cwd`` (default) → the launch directory; ``standard`` → None (per-user temp
    dir, the daemon default); an explicit path → that path.
    """
    if workspace in ("", "cwd"):
        return Path.cwd()
    if workspace == "standard":
        return None
    return Path(workspace).expanduser()


def run_session(
    config: "Config",
    *,
    user_id: str,
    token: str | None = None,
    workspace: str = "cwd",
    model: str | None = None,
    effort: str | None = None,
    input_fn=input,
    stream=None,
) -> None:
    """Drive the interactive loop until /exit or EOF.

    ``input_fn`` / ``stream`` are injectable for testing.

    The brain built here exists only to resolve ``/model``, and it is the one
    the ``repl`` *lane* routes to rather than the base ``[brain] kind``. The
    name it produces is stored on the task, and
    ``executor._pin_origin_namespace`` reads an unpinned row's namespace off
    that row's own lane — so resolving against anything else writes a name in a
    namespace nothing will read it in, and the executor hands it to the wire
    unchecked. The same expression ISSUE-419 removed from
    ``check_scheduled_jobs``, for the same reason (ISSUE-421).
    """
    from ..brain import make_brain, resolve_brain_kind

    # The `repl` lane's brain, not the base kind — see above (ISSUE-421).
    brain = make_brain(resolve_brain_kind("repl", config.brain))
    sub = TerminalSubscriber(stream=stream)
    from ..storage import validate_conversation_token

    token = token or _mint_token(user_id)
    workspace_dir = _resolve_workspace(workspace)
    cur_model = model
    cur_effort = effort

    def _say(text: str) -> None:
        print(text, file=stream) if stream is not None else print(text)

    try:
        validate_conversation_token(token)
    except ValueError:
        _say("istota repl: --token may hold only letters, digits, - and _")
        return

    _say(f"istota repl — user={user_id} token={token}")
    _say(f"workspace={workspace_dir or '(standard temp dir)'}  (/help for commands)")

    try:
        _run_loop(
            config, user_id, brain, sub, token, workspace_dir,
            cur_model, cur_effort, input_fn, _say,
        )
    finally:
        # A confirmed-email-reply drain (or any send_notification on the Talk
        # surface) lazily starts the process-global asyncio runtime; reset it so
        # the pooled httpx client's aclose hook fires on exit, matching the
        # `istota run` / run_scheduler CLI entry points.
        from ..async_runtime import reset_async_runtime
        reset_async_runtime()


def _run_loop(
    config: "Config", user_id: str, brain, sub, token: str,
    workspace_dir: "Path | None", cur_model: str | None, cur_effort: str | None,
    input_fn, _say,
) -> None:
    from .. import db
    from ..events import EventWriter
    from ..scheduler import run_task_inline

    while True:
        try:
            line = input_fn("» ")
        except EOFError:
            _say("")
            break
        except KeyboardInterrupt:
            # Ctrl-C at the prompt (no task running) — just reprompt.
            _say("")
            continue

        line = line.strip()
        if not line:
            continue

        if line.startswith("/"):
            cmd, _, arg = line[1:].partition(" ")
            cmd = cmd.lower().strip()
            arg = arg.strip()
            if cmd in ("exit", "quit"):
                break
            if cmd == "help":
                _say(_HELP)
                continue
            if cmd == "clear":
                token = _mint_token(user_id)
                _say(f"new conversation: {token}")
                continue
            if cmd == "model":
                cur_model = None if arg in ("", "default") else arg
                _say(f"model = {cur_model or '(default)'}")
                continue
            if cmd == "effort":
                cur_effort = None if arg in ("", "default") else arg
                _say(f"effort = {cur_effort or '(default)'}")
                continue
            _say(f"unknown command: /{cmd} (/help for the list)")
            continue

        if line.startswith("!"):
            from ..commands import canonical_command_name, dispatch

            if canonical_command_name(line) in _REPL_COMMANDS:
                from ..async_runtime import run_coro

                try:
                    result = run_coro(dispatch(
                        config, user_id, token, line, surface="repl",
                    ))
                except KeyboardInterrupt:
                    _say("")
                    continue
                _say(result.text or "")
                continue

        resolved_model = brain.resolve_model_name(cur_model) if cur_model else None

        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(
                conn, prompt=line, user_id=user_id, source_type="repl",
                conversation_token=token, output_target="stream",
                model=resolved_model or None, effort=cur_effort or None,
            )
            task = db.get_task(conn, task_id)

        writer = EventWriter(task_id, str(config.db_path))
        writer.subscribe(sub)

        # Run the task in a worker thread so Ctrl-C can request a cooperative
        # cancel (db.cancel_task → the brain's cancel_check observes it) rather
        # than tearing down the interpreter mid-turn.
        def _worker() -> None:
            run_task_inline(
                config, task, event_writer=writer, workspace_dir=workspace_dir,
            )

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()
        cancelled = False
        while worker.is_alive():
            try:
                worker.join(0.2)
            except KeyboardInterrupt:
                if not cancelled:
                    cancelled = True
                    _say("cancelling… (Ctrl-C)")
                    with db.get_db(config.db_path) as conn:
                        db.cancel_task(conn, task_id)
        worker.join()
