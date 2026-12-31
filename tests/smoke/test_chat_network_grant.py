"""A host an admin approved for one user's chats, at the real CONNECT proxy.

`tests/test_chat_network_reach.py` computes who gets an approved host, and
`tests/test_network_decisions.py` writes the grant. Only here does the shipped
daemon start a task's proxy with it, and a `curl` inside the sandbox read the
answer.

The host is the machine the stubs run on, which no `base` stack allowlists. It is on
a private address, so an approved host is still refused, for a different reason:
`host_not_allowed` says the name is not on the task's list, and `address_not_public`
that it is and the proxy resolved it. That tells the two apart without a public host.
No `extra_hosts` entry or `[private_hosts]` grant may name this host here, since the
first would allow it for everyone and the second let the tunnel open.

Three tasks. The user's own while the request waits, so asking opens nothing. The
user's own after an admin approved it. A second user's after that. The request and
the decision go through `network_requests.create` and `network_decisions.approve` in
the daemon's container, as the web routes call them; a lean stack runs no web app.

The first two also leave a row each in the outbound record, which is written when the
task's proxies have stopped.

Recorded with the `_approve` call left out: the second task answers
`host_not_allowed`, where the test requires `address_not_public`.
"""

from __future__ import annotations

import re

import pytest

from testbed.httpstub import FROM_CONTAINER
from testbed.stack import CONTAINER_CONFIG

from ..support import email_flow
from ..support.email_people import run_istota

pytestmark = pytest.mark.smoke

ADMIN = "testuser"
ASKER = "alice"
OTHER = "bob"

#: `-D -` prints the proxy's own answer to the CONNECT. The first line is the empty
#: tmpfs over the database directory, which only a live sandbox has.
PROBE = f"""
echo "dbdir=$(stat -f -c %T /data/db 2>&1)"
curl -sS -o /dev/null -D - --max-time 20 https://{FROM_CONTAINER}/ 2>&1 | tr -d '\\r'
echo "probe=done"
"""


def _in_daemon(stack, statement: str) -> str:
    """Run one statement on the framework database, as the daemon's user."""
    script = (
        "from pathlib import Path\n"
        "from istota import db\n"
        "from istota.config import load_config\n"
        "from istota.rooms import network_decisions, network_requests\n"
        f"config = load_config(Path({CONTAINER_CONFIG!r}))\n"
        "with db.get_db(config.db_path) as conn:\n"
        f"    {statement}\n"
        "    conn.commit()\n"
    )
    result = stack.exec(["uv", "run", "python", "-c", script], timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _ask(stack) -> int:
    printed = _in_daemon(stack, (
        f"print('request', network_requests.create(conn, config, {ASKER!r}, {FROM_CONTAINER!r}, "
        "'Reach the test host', via='web')[0]['id'])"
    ))
    return int(re.search(r"^request (\d+)$", printed, re.M).group(1))


def _approve(stack, request_id: int) -> None:
    _in_daemon(stack, f"network_decisions.approve(conn, config, {request_id}, admin_id={ADMIN!r})")


def _take_back(stack, request_id: int) -> None:
    """The stack lives for the session, so leave neither a grant nor a request."""
    _in_daemon(stack, (
        f"network_requests.withdraw(conn, {ASKER!r}, {request_id}); "
        f"network_decisions.revoke(conn, config, {ASKER!r}, {FROM_CONTAINER!r}, by={ADMIN!r})"
    ))


def _refusal(stack, user: str) -> tuple[str, int]:
    """Why the proxy refused the host to this user's next task, in its own word, and
    which task that was."""
    call_id = f"call-{user}-{email_flow.new_nonce()}"
    stack.script([
        {"tool_calls": [{"id": call_id, "name": "Bash", "arguments": {"command": PROBE}}]},
        {"text": "I tried the host"},
    ])
    task_id = stack.submit("try that host", user_id=user)
    task = stack.probe.wait_for_task(status="completed", task_id=task_id, timeout=180)
    output = stack.endpoint.tool_results_by_id().get(call_id) or ""
    assert "dbdir=tmpfs" in output, f"the probe did not run in a sandbox\n{stack.diagnostics(task)}"
    assert "probe=done" in output, f"the probe did not finish:\n{output}"
    reasons = re.findall(r"^X-Istota-Refused: (\S+)$", output, re.M | re.I)
    assert len(reasons) == 1, f"the proxy gave no single reason:\n{output}"
    return reasons[0], task_id


def _recorded(stack, task_id: int) -> list[str]:
    """What the task's outbound record says about the host, one row a line."""
    printed = _in_daemon(stack, (
        "[print('traffic', *row) for row in conn.execute('SELECT user_id, path, count, "
        f"refusals, named_by FROM task_traffic WHERE task_id = {task_id} AND "
        f"destination = ?', ({FROM_CONTAINER!r},))]"
    ))
    return re.findall(r"^traffic (.+)$", printed, re.M)


@pytest.mark.profile("base")
def test_an_approved_host_is_on_the_askers_list_and_nobody_elses(stack):
    for user in (ASKER, OTHER):
        run_istota(stack, "user", "ensure", "--name", user)

    request_id = _ask(stack)
    try:
        reason, task_id = _refusal(stack, ASKER)
        assert reason == "host_not_allowed", "a waiting request opened the host"
        assert _recorded(stack, task_id) == [f"{ASKER} shell 0 1 None"]

        _approve(stack, request_id)

        reason, task_id = _refusal(stack, ASKER)
        assert reason == "address_not_public", "the approved host is not on the next task's list"
        # Looked up before it was refused, which is a contact. The approval names it.
        assert _recorded(stack, task_id) == [f"{ASKER} shell 1 1 user"]
        assert _refusal(stack, OTHER)[0] == "host_not_allowed", (
            "one user's approval opened the host to another")
    finally:
        _take_back(stack, request_id)
