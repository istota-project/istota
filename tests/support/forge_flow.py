"""What the forge scenarios share: the script, whether its commands worked, and
a user's own account.

Used by `tests/smoke/test_forge_e2e.py` (the GitLab stub) and
`tests/smoke/test_forgejo_e2e.py` (a real Forgejo). The failure markers are held
to the Bash tool's own words by `tests/test_smoke_tier.py`.
"""

from __future__ import annotations

import json

from istota.sandbox.shell_exec import SIGPIPE_EXIT, SIGPIPE_NOTE
from testbed.stack import CONTAINER_CONFIG


def script(*commands: str) -> list[dict]:
    """One scripted turn per command, then a closing answer.

    The closing turn is not optional: a turn ending in `tool_calls` asks for
    another round, and the scripted endpoint answers an unscripted round with
    an error frame rather than replaying — so a script that ended on a tool
    call would fail the task for a reason that has nothing to do with the
    forge.
    """
    turns = [
        {
            "tool_calls": [
                {
                    "id": f"call-{index}",
                    "name": "Bash",
                    "arguments": {"command": command},
                }
            ]
        }
        for index, command in enumerate(commands)
    ]
    return [*turns, {"text": "done"}]


#: What the Bash tool says when a command did not come back clean.
#:
#: Four, not one, and each is a different way for the tool to report. Three are
#: bracketed suffixes appended to the output (`session/tools/bash.py`); the
#: fourth is a whole result body returned *instead* of running anything, when
#: the spawn itself raised — which after `sandbox_wrap` means an unusable
#: bwrap, a refused namespace or a bad cwd. That one carries no bracketed
#: marker at all, and it is the failure `test_forge_e2e.py`'s header sends you to
#: `test_sandbox_in_stack.py` for, so a checker blind to it is blind to the
#: first thing to suspect.
FAILURE_MARKERS = (
    "[exit code: ",
    "[command aborted]",
    "[command timed out",
    "Failed to start command:",
)


def assert_every_command_succeeded(stack, task) -> None:
    """No Bash call in this task came back a failure.

    `assert task["status"] == "completed"` cannot say this and never could. The
    model is scripted: it ignores tool output and returns a fixed answer on its
    closing turn, so the task reaches `completed` with `success=True` whatever
    the commands did. A forge scenario therefore rests entirely on its
    service-side assertion, and without this one it fails as a bare empty list:
    the sentence explaining why went to stderr inside the sandbox and no
    further. That is the second half of ISSUE-338.

    **Exit 141 is excluded, and it is the one exit code that has to be.**
    `pipefail` is on for every command the daemon runs, so a correct
    `… | head -1` makes bash exit 141 and the tool annotates it with
    `SIGPIPE_NOTE` rather than treating it as a fault. No script here
    short-circuits a pipe today, which is exactly why this needs writing down:
    the first scenario that pipes into `head` would otherwise fail for being
    right.

    **The scan is endpoint-wide, not scoped to `task`.** `rescript` clears the
    recorded requests at every reset, so in practice the record holds this
    scenario's turns and nothing else; the residual is a poller task landing
    mid-script and taking a real tool turn. Left as is deliberately — a poller
    arriving after the script is consumed gets the exhausted-script frame and
    makes no tool calls, and one arriving before steals turn 0 and breaks the
    scenario loudly anyway. Recorded so the next reader does not reinstate the
    testbed's watermark rule here by rewriting it.

    Called *before* the service-side assertion, deliberately: a failed command
    explains an absent REST call, whereas an absent REST call explains nothing.

    Proven able to fail: reverting `test_forge_e2e.py`'s `_OPEN_MR` to
    `cd /data/repos/project` turned this red with `+ cd /data/repos/project` / `No such file or directory` /
    `[exit code: 1]` rendered in the report, where the pre-fix file failed as
    `assert 0 == 1`.
    """
    failures = [
        text
        for text in stack.endpoint.tool_results()
        if any(marker in text for marker in FAILURE_MARKERS)
        and not is_sigpipe_only(text)
    ]
    assert not failures, (
        "a command in the scenario failed, so whatever the assertions below "
        "would have measured never ran\n" + stack.diagnostics(task)
    )


def is_sigpipe_only(text: str) -> bool:
    """A result whose sole complaint is the annotated SIGPIPE exit.

    `SIGPIPE_NOTE` is what distinguishes "bash exited 141 because a reader
    closed the pipe" from a command that genuinely returned 141, and the tool
    only ever appends it to the former.
    """
    if SIGPIPE_NOTE not in text:
        return False
    others = [m for m in FAILURE_MARKERS if m != "[exit code: "]
    return f"[exit code: {SIGPIPE_EXIT}]" in text and not any(
        marker in text for marker in others
    )


#: The write a user makes in Settings > Connections, through the same function.
#: The daemon's shell has no master key, so it is read as the entrypoint reads it.
_SAVE_ACCOUNT = """
import json, sys
from pathlib import Path
from istota import db
from istota.config import load_config
from istota.credentials.forge_accounts import save_account
from istota.sandbox.developer_scope import Owner
config = load_config(Path(sys.argv[1]))
with db.get_db(config.db_path) as conn:
    save_account(conn, config, Owner("user", sys.argv[2]), sys.argv[3],
                 json.loads(sys.argv[4]), actor=sys.argv[2])
print("SAVED")
"""


def save_account(stack, user: str, forge: str, fields: dict) -> None:
    """Connect `user`'s account on `forge`. Safe to repeat."""
    saved = stack.exec([
        "sh", "-c",
        "ISTOTA_SECRET_KEY=$(cat /data/.secret_key); export ISTOTA_SECRET_KEY; "
        'exec uv run python -c "$@"',
        "sh", _SAVE_ACCOUNT, CONTAINER_CONFIG, user, forge, json.dumps(fields),
    ], timeout=120)
    assert "SAVED" in saved.stdout, stack._scrub(saved.stdout + saved.stderr)
