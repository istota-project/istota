"""One blocked and one allowed site, from the admin's route to what a task gets.

`tests/test_site_rules_enforced.py` drives each way out through its own seam. Here the
shipped daemon reads the rules for a task of a user who is no admin, and its sandbox, its
WebFetch and a skill command meet them. Both brains, since WebFetch runs in the daemon on
one and in `istota_web` on the other.

**The blocked site is one that a task reaches.** It is the machine the stubs run on, whose
TLS stub the operator's `extra_hosts` lists, so the first task gets its 204: a block that
did nothing would leave it that way. The rule names the domain above it. On `claude_code`
the model's own endpoint is that machine too, and it goes on answering, since no block
covers the model provider.

**The allowed site does not exist**, as no name under `.example` does, and no stub of this
tier has a public address. So an allow shows by what the proxy does next: `host_not_allowed`
says that the name is not on the task's list, and a 502 that it is and nothing answered.

WebFetch opens no private address, and there is no browser container. Without a block each
says so in its own words, which come after the question whether the site is blocked.

A private stack for each brain: it has the web process, whose routes answer here.

Recorded with one check left out at a time, on the `native` stack. Without the proxy's
`_refuse_blocked`, its answer to the CONNECT was the checkpoint's `outbound_refused` and not
`blocked_by_admin`, so a program is held twice. Without the checkpoint's `_is_blocked`, the
fetch got as far as its own address check.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from testbed import profiles
from testbed.httpstub import FROM_CONTAINER

from ..support import email_flow
from ..support.email_people import run_istota
from ..support.stack_python import answer_as

pytestmark = pytest.mark.smoke

ADMIN = "testuser"
ALICE = "alice"

#: What the block names: the machine of the stubs is one name below it.
BLOCKED = FROM_CONTAINER.partition(".")[2]
#: And the name the allow is for, with the one above it.
ALLOWED, ABOVE_ALLOWED = "api.harbour.example", "harbour.example"

#: `browse` is offered only where a browser is configured.
CONFIG = {"browser": {"enabled": True}}
#: By brain, the stack and what the model calls the two tools.
BRAINS = {
    "native": (
        replace(profiles.BASE, name="sites-native", services=("model", "tls"), web=True, config=CONFIG),
        "Bash", "WebFetch"),
    "claude_code": (
        replace(profiles.CLAUDE_CODE, name="sites-claude-code", services=("model", "tls"),
                config={**profiles.CLAUDE_CODE.config, **CONFIG}),
        "mcp__istota__Bash", "mcp__istota_web__WebFetch"),
}

#: What each says without a block.
LOOKED_UP = f"{FROM_CONTAINER} resolves to a private or reserved address"
NO_BROWSER = "Cannot connect to browser API"


@pytest.fixture(scope="module", params=BRAINS)
def brain(request):
    return request.param


@pytest.fixture(scope="module")
def stack(stacks, brain):
    running = stacks.get(BRAINS[brain][0], fresh=True)
    try:
        run_istota(running, "user", "ensure", "--name", ALICE)
        # The daemon reads the file at its start only.
        (running.config_dir / "admins").write_text(f"{ADMIN}\n")
        running.restart()
        running.wait_healthy()
        running.mark = running.reset([])
        yield running
    finally:
        stacks.release(running)


def _probe(url: str) -> str:
    """`curl` with the proxy's own answer to the CONNECT and the site's status."""
    return (
        'echo "dbdir=$(stat -f -c %T /data/db 2>&1)"\n'
        "for url in " + f"{url} https://{ALLOWED}/" + "; do\n"
        "  curl -sk -o /dev/null -D - --max-time 20 -w 'connect=%{http_connect} status=%{http_code}\\n' "
        "\"$url\" | tr -d '\\r' | grep -iE '^(x-istota-refused|connect)' | tr '\\n' ' '\n"
        '  echo "url=$url"\n'
        "done\n"
    )


def _try(stack, brain: str) -> tuple[dict, int]:
    """What alice's next task gets, by way out, and which task that was."""
    _profile, bash, fetch = BRAINS[brain]
    site = stack.service("tls").container_url
    nonce = email_flow.new_nonce()
    stack.script([email_flow.route(nonce, [
        *({"tool_calls": [{"id": call, "name": tool, "arguments": arguments}]} for call, tool, arguments in (
            ("programs", bash, {"command": _probe(f"{site}/{nonce}")}),
            ("fetch", fetch, {"url": f"https://{FROM_CONTAINER}/{nonce}", "prompt": "What does it say?"}),
            ("browse", bash, {"command": f"istota-skill browse get https://{FROM_CONTAINER}/{nonce}"}),
        )),
        {"text": f"I tried them {nonce}."},
    ])])
    task_id = stack.submit(f"try the two sites {email_flow.marker_text(nonce)}", user_id=ALICE)
    task = stack.probe.wait_for_task(status="completed", task_id=task_id, timeout=180)
    assert task["status"] == "completed", stack.diagnostics(task)

    results = stack.endpoint.tool_results_by_id()
    lines = results["programs"].splitlines()
    assert "dbdir=tmpfs" in lines, f"the probe did not run in a sandbox:\n{results['programs']}"
    programs = {
        name: next((line for line in lines if f"url=https://{name}" in line), "")
        for name in (FROM_CONTAINER, ALLOWED)
    }
    arrived = bool(stack.service("tls").calls_matching(method="GET", contains=nonce))
    return {**results, "programs": programs, "arrived": arrived}, task_id


def _decide(stack, verb: str, host: str, rule: str, *, by: str = ADMIN) -> int:
    path, note = ("/admin/network/sites", {"note": ""}) if verb == "add" else (
        "/admin/network/sites/remove", {})
    status, _answer = answer_as(
        stack, "network_request_routes", by, "POST", path,
        {"host": host, "rule": rule, "user_id": "", **note})
    return status


def _sites(stack) -> dict[tuple[str, str], str | None]:
    """The admin page's list: what a rule is for, and the block that is over it."""
    status, page = answer_as(stack, "network_request_routes", ADMIN, "GET", "/admin/network")
    assert status == 200, page
    return {(site["host"], site["rule"]): site["blocked_by"] for site in page["sites"]}


def _blocked_counts(stack, task_id: int) -> dict[tuple[str, str], tuple[int, int, int]]:
    return {
        (row["path"], row["destination"].partition(":")[0]):
            (row["count"], row["blocked"], row["unlisted"])
        for row in stack.probe.query(
            "SELECT path, destination, count, blocked, unlisted FROM task_traffic WHERE task_id = ?",
            [task_id])
    }


def _assert_open(seen: dict) -> None:
    assert "status=204" in seen["programs"][FROM_CONTAINER] and seen["arrived"], seen
    assert LOOKED_UP in seen["fetch"], seen["fetch"]
    assert NO_BROWSER in seen["browse"], seen["browse"]


def test_a_block_closes_what_was_open_and_an_allow_joins_the_list(stack, brain):
    before, _task = _try(stack, brain)
    _assert_open(before)
    assert "host_not_allowed" in before["programs"][ALLOWED], before["programs"]

    assert _decide(stack, "add", BLOCKED, "block", by=ALICE) == 403
    assert _decide(stack, "add", BLOCKED, "block") == 200
    assert _decide(stack, "add", ALLOWED, "allow") == 200
    assert _sites(stack) == {(BLOCKED, "block"): None, (ALLOWED, "allow"): None}

    seen, task_id = _try(stack, brain)
    # `NetworkProxy._refuse_blocked`, before the operator's `extra_hosts`.
    assert "blocked_by_admin" in seen["programs"][FROM_CONTAINER] and not seen["arrived"], seen
    assert "connect=502" in seen["programs"][ALLOWED], seen["programs"]
    # `Checkpoint._is_blocked`, by the sockets of the fetch and of the skill command.
    assert "outbound_blocked: " in seen["fetch"] and LOOKED_UP not in seen["fetch"], seen["fetch"]
    assert "outbound_blocked: " in seen["browse"] and NO_BROWSER not in seen["browse"], seen["browse"]
    counts = _blocked_counts(stack, task_id)
    assert {path: counts.get((path, FROM_CONTAINER)) for path in ("shell", "web_fetch", "browser")} == {
        "shell": (0, 1, 0), "web_fetch": (0, 1, 0), "browser": (0, 1, 0)}, counts
    assert counts[("shell", ALLOWED)] == (1, 0, 0), counts

    # A block wins over the allow, and takes nothing away.
    assert _decide(stack, "add", ABOVE_ALLOWED, "block") == 200
    assert _decide(stack, "remove", BLOCKED, "block") == 200
    assert _sites(stack) == {(ABOVE_ALLOWED, "block"): None, (ALLOWED, "allow"): ABOVE_ALLOWED}

    seen, _task = _try(stack, brain)
    _assert_open(seen)
    assert "blocked_by_admin" in seen["programs"][ALLOWED], seen["programs"]

    assert _decide(stack, "remove", ABOVE_ALLOWED, "block") == 200
    after, _task = _try(stack, brain)
    _assert_open(after)
    assert "connect=502" in after["programs"][ALLOWED], after["programs"]
