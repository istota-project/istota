"""The `sensitive_actions` CLI: `ask`, a declared request for the user's approval.

`ask ACTION` appends `{"action": ACTION}` to `task_<id>_confirmation_ask.json`
in the task's deferred directory. The daemon reads and removes that file right
after the attempt and parks the task in `pending_confirmation` on it, whatever
the answer's wording (`scheduler.consume_declared_ask`).

The marker can only add a park. It answers nothing and skips nothing, so who
wrote it does not matter: a model writing the file with its own tools gets the
same park, which is why the verb checks no turn and reads nothing.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from istota.sandbox import deferred
from istota.skills._cli import error_envelope, parse_and_resolve, run_skill_cli
from istota.skills._turn_access import calling_task_id

MAX_ACTION_CHARS = 500

DEFERRED_SUFFIX = "confirmation_ask"

RECORDED_NEXT = (
    "Finish your answer by showing the user exactly what you will do and asking "
    "for their yes. Do not take the action in this turn."
)


def cmd_ask(args) -> dict:
    action = " ".join(args.action.split())
    if not action:
        return error_envelope("the action is empty", reason="empty_action")
    if len(action) > MAX_ACTION_CHARS:
        return error_envelope(
            f"the action is over {MAX_ACTION_CHARS} characters; describe it in one line",
            reason="action_too_long",
        )

    deferred_dir = os.environ.get("ISTOTA_DEFERRED_DIR", "")
    # Validated, since the id is spliced into the marker's filename.
    task_id = calling_task_id()
    if not deferred_dir or task_id is None:
        return {
            "status": "not_recorded",
            "reason": "no_task",
            "next": "Ask the user in your answer.",
        }

    path = Path(deferred_dir) / f"task_{task_id}_{DEFERRED_SUFFIX}.json"
    try:
        deferred.append_json(path, [{"action": action}])
    except (OSError, ValueError):
        return error_envelope("could not record the ask")
    return {"status": "recorded", "next": RECORDED_NEXT}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.sensitive_actions",
        description="Declare that this answer asks the user to approve an action",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_ask = sub.add_parser(
        "ask", help="Record that this answer asks for approval before acting",
    )
    p_ask.add_argument(
        "action", help="One line saying what you will do once the user says yes",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parse_and_resolve(parser, argv)
    run_skill_cli({"ask": cmd_ask}, args)
