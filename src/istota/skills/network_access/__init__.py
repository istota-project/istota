"""`istota-skill network_access`: ask an administrator to let the user's chats reach a host.

Runs host-side through the skill proxy. Both verbs refuse unless the calling task is the
user's own chat turn, read from the task's row and never from the command line. `request`
also refuses until the user said yes to the exact host (`network_requests.confirmed_host`),
since a page or a mail can make a task name any host. It files a question to the admins and
grants nothing: this module may not import what does (`tests/test_egress_grants.py`).
"""

from __future__ import annotations

import argparse
import logging
from typing import TYPE_CHECKING

from istota import db
from istota.rooms import network_requests, site_rules
from istota.rooms import scopes as room_scopes
from istota.skills._cli import error_envelope, parse_and_resolve, run_skill_cli
from istota.skills._turn_access import calling_task_id
from istota.skills.skills import _load_context
from istota.webui import secret_links

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.skills.network_access")

_MESSAGES = {
    "not_owner_turn": "Only the user can ask for network access, in a chat turn of their own.",
    "scheduled_turn": (
        "A task that nobody started from a chat cannot ask for network access. The user "
        "approves the hosts of a job or an assignment on its page in Settings."
    ),
    "incognito": (
        "Nothing is sent from an incognito room. The user can ask in another chat, or in "
        "Settings, Credentials."
    ),
    "not_confirmed": (
        "The user has not said yes to this host. Run `istota-skill sensitive_actions ask` with "
        "an action that names it, ask them, and run this again after their yes."
    ),
    "yes_is_spent": (
        "The user's yes to this host was already used, and that request is closed. If they "
        "still want the host, ask them again with `istota-skill sensitive_actions ask`."
    ),
    "no_admin": (
        "Istota has no administrator who could decide this. The operator can add the host to "
        "`[security.network] extra_hosts`."
    ),
    "store_failed": "The requests could not be read or saved.",
}

_NEXT = (
    "Tell the user that an administrator decides, that the answer comes as a notification, and "
    "that after an approval the host works from their next message."
)

_MAX_LISTED = 50


class Refusal(Exception):
    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or _MESSAGES[reason])
        self.reason = reason


def _on_exception(exc: BaseException) -> dict:
    if isinstance(exc, Refusal):
        return error_envelope(str(exc), reason=exc.reason)
    if isinstance(exc, network_requests.RequestRefused):
        return error_envelope(_MESSAGES.get(exc.reason, str(exc)), reason=exc.reason)
    logger.error("network_access failed: %s", type(exc).__name__)
    return error_envelope(_MESSAGES["store_failed"], reason="store_failed")


def _caller() -> tuple[Config, str, int]:
    """The configuration, the user and their task, once this task may ask."""
    task_id = calling_task_id()
    if task_id is None:
        raise Refusal("not_owner_turn")
    ctx = _load_context()
    config, user_id = ctx["config"], ctx["user_id"]
    refused = secret_links.turn_refusal(config, user_id, task_id)
    if refused is not None:
        raise Refusal(refused.reason)
    # A text message is the user's own turn and still cannot prove who sent it.
    if "network_access" in ctx["withheld"]:
        raise Refusal("not_owner_turn")
    # `turn_refusal` passes an assignment wake and a TASKS.md line, which nobody is there for
    # and which an approval would not reach.
    with db.get_db(config.db_path) as conn:
        if not room_scopes.descends_from_chat(conn, db.get_task(conn, task_id)):
            raise Refusal("scheduled_turn")
    return config, user_id, task_id


def cmd_request(args: argparse.Namespace) -> dict:
    config, user_id, task_id = _caller()
    host = network_requests.public_host(args.host)
    with db.get_db(config.db_path) as conn:
        network_requests.begin(conn)
        task = db.get_task(conn, task_id)
        if not network_requests.confirmed_host(task, host):
            raise Refusal("not_confirmed")
        if network_requests.yes_is_spent(conn, task, host):
            raise Refusal("not_confirmed", _MESSAGES["yes_is_spent"])
        _row, new = network_requests.create(
            conn, config, user_id, host, args.reason, via="chat", task_id=task_id)
    return {"status": "requested" if new else "already_requested", "host": host, "next": _NEXT}


def cmd_list(args: argparse.Namespace) -> dict:
    config, user_id, _task_id = _caller()
    with db.get_db(config.db_path) as conn:
        approved = network_requests.approved_hosts(conn, user_id)
        requests = network_requests.list_for_user(conn, user_id)
        rules = site_rules.read(conn, user_id)
    known = {*approved, *(row["host"] for row in requests)}
    return {
        "status": "ok",
        "approved": [host for host in approved if not rules.blocks(host)],
        "approved_for_everyone": sorted(host for host in rules.allowed if not rules.blocks(host)),
        # Only what the user has to do with, as on their own page.
        "blocked_by_admin": sorted(host for host in known if rules.blocks(host)),
        # An admin's own decision is a row too, and nothing the user asked for.
        "requests": [
            {key: row[key] for key in ("host", "status", "created_at", "decided_at", "note")}
            for row in requests if row["created_via"] != "admin"
        ][:_MAX_LISTED],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.network_access",
        description="Ask an administrator to let the user's chats reach a public host",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    request = sub.add_parser("request", help="Ask for one host, after the user said yes to it")
    request.add_argument("host", help="The exact host, such as api.example.com; port 443")
    request.add_argument("--reason", required=True, help="One line for the administrator: what it is for")
    sub.add_parser("list", help="The hosts the user's chats may reach or not, and what they asked for")
    return parser


def main(argv=None):
    args = parse_and_resolve(build_parser(), argv)
    run_skill_cli({"request": cmd_request, "list": cmd_list}, args, on_exception=_on_exception)
