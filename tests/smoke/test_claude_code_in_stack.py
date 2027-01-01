"""The `claude_code` brain on the shipped daemon and web services, with the image's `claude`.

`test_cli_credential_unreachable.py` puts a stand-in for the CLI in its place and
reads the network from there. Here the real CLI answers, held in its network
namespace, against the scripted endpoint: plain http, in another network.

**A task** through the shipped scheduler, with one tool call. That call waits while the
test reads, from the daemon's place, which network the running CLI is in.

**The web process's own model calls** (the cli-network-namespace spec, stages 6 and 9).
The web container can build no namespace, so it asks the daemon: the biomarker
explainer, and the classifier of a web message. Each request is made by the web half's
own function inside the web container, as `test_health_extract_in_stack.py` does and for
its reason, the sign-in. `run_narrow_cli` is replaced there, so an answer the web
process got by starting the CLI itself would fail.
"""

from __future__ import annotations

import json
import re

import pytest

from ..support.stack_python import CONTAINER_CONFIG, WEB_SERVICE, marked, run_python

pytestmark = [pytest.mark.smoke, pytest.mark.profile("claude-code")]

USER = "testuser"

TASK_MARK = "claude-witness-task"
#: In the user's own temp dir, which a task's sandbox binds.
RUNNING = f"/data/tmp/{USER}/claude-witness-running"
SEEN = f"/data/tmp/{USER}/claude-witness-seen"
#: `$((6*7))` is computed by the shell, so no command text can stand in for its output.
TASK_COMMAND = f"""
touch {RUNNING}
for i in $(seq 300); do [ -e {SEEN} ] && break; sleep 0.1; done
rm -f {RUNNING}
echo ran-$((6*7))
readlink /proc/self/ns/net
"""
TASK_SCRIPT = [{"when": TASK_MARK, "turns": [
    {"tool_calls": [{"id": "witness-bash", "name": "mcp__istota__Bash",
                     "arguments": {"command": TASK_COMMAND}}]},
    {"text": "the witness is done"},
]}]

EXPLAINED = {
    "summary": "A smoke-tier summary.",
    "causes": ["may be one thing", "can be another", "possibly a third"],
    "mitigations": ["consider asking", "consider retesting", "consider waiting"],
}
#: The opening of `explainer._build_prompt`.
EXPLAIN_SCRIPT = [{"when": "You are writing a brief educational alert",
                   "turns": [{"text": json.dumps(EXPLAINED)}]}]

GATE_MARK = "claude-witness-gate"
GATE_ANSWER = '{"reply": true, "reason": "smoke"}'
GATE_SCRIPT = [{"when": GATE_MARK, "turns": [{"text": GATE_ANSWER}]}]


def _asked(stack, marker: str) -> int:
    """How many requests to the model carried `marker`."""
    return sum(marker in json.dumps(body) for body in list(stack.endpoint.requests))


def _waiting(stack, namespace: str) -> list[dict]:
    return stack.probe.query("SELECT key FROM shared_kv WHERE namespace = ?", [namespace])


#: The network of the daemon container and of each running `claude`, once the task's
#: tool call is waiting.
NETWORKS = f"""
import json, os, time
deadline = time.monotonic() + 150
while not os.path.exists({RUNNING!r}) and time.monotonic() < deadline:
    time.sleep(0.2)
found = []
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        argv = open(f"/proc/{{pid}}/cmdline").read().split(chr(0))
        if os.path.basename(argv[0]) == "claude":
            found.append(os.readlink(f"/proc/{{pid}}/ns/net"))
    except OSError:
        pass
open({SEEN!r}, "w").close()
print("NETWORKS", json.dumps([os.readlink("/proc/self/ns/net"), found]))
"""


@pytest.mark.script(TASK_SCRIPT)
def test_a_task_runs_its_tools_and_answers(stack):
    task_id = stack.submit(f"run the {TASK_MARK}")
    try:
        daemon, clis = json.loads(marked(
            run_python(stack, "daemon", NETWORKS, timeout=180), "NETWORKS"))
        task = stack.probe.wait_for_task(status="completed", task_id=task_id, timeout=180)
    finally:
        stack.exec(["rm", "-f", RUNNING, SEEN])

    assert len(clis) == 1 and clis[0] != daemon, (daemon, clis, stack.diagnostics(task))
    output = stack.endpoint.tool_results_by_id().get("witness-bash", "")
    assert "ran-42" in output, stack.diagnostics(task)
    assert "the witness is done" in task["result"], task
    assert re.search(r"net:\[\d+\]", output), output
    assert daemon not in output and clis[0] not in output, output


@pytest.mark.script(EXPLAIN_SCRIPT)
def test_the_explainer_is_answered_by_the_daemon(stack):
    printed = run_python(stack, WEB_SERVICE, f"""
        import json
        from pathlib import Path
        from istota.config import load_config
        from istota.health import explain_requests
        config = load_config(Path({CONTAINER_CONFIG!r}))
        print("ANSWER", json.dumps(explain_requests.ask(config, {USER!r}, {{
            "name": "ferritin", "display_name": "Ferritin", "direction": "high",
            "unit": "ng/mL", "ref_low": 30, "ref_high": 300, "category": "iron",
        }})))
    """, timeout=180)

    answer = json.loads(marked(printed, "ANSWER"))
    assert answer is not None, stack.logs(120)
    assert {key: answer[key] for key in EXPLAINED} == EXPLAINED, answer
    assert _asked(stack, "You are writing a brief educational alert") == 1
    assert _waiting(stack, "_health_explain") == []


@pytest.mark.script(GATE_SCRIPT)
def test_the_web_process_s_classifier_is_answered_by_the_daemon(stack):
    last = stack.probe.query("SELECT COALESCE(MAX(id), 0) AS id FROM task_usage")[0]["id"]

    printed = run_python(stack, WEB_SERVICE, f"""
        import json
        from pathlib import Path
        from istota import executor
        from istota.config import load_config
        from istota.webui import cli_requests
        def never(*args, **kwargs):
            raise SystemExit("the web process started the CLI itself")
        executor.run_narrow_cli = never
        config = load_config(Path({CONTAINER_CONFIG!r}))
        ask = executor.build_speech_gate_completer(config, user_id={USER!r}, source_type="web")
        with cli_requests.web_process():
            print("WANTED", cli_requests.wanted(config))
            print("ANSWER", json.dumps(ask("Decide about the {GATE_MARK}")))
    """, timeout=90)

    assert marked(printed, "WANTED") == "True", printed
    assert json.loads(marked(printed, "ANSWER")) == GATE_ANSWER, f"{printed}\n{stack.logs(120)}"
    assert _asked(stack, GATE_MARK) == 1
    assert _waiting(stack, "_web_cli") == []
    spent = stack.probe.query(
        "SELECT origin, user_id, brain_kind FROM task_usage WHERE id > ? AND origin = ?",
        [last, "speech_gate"],
    )
    assert spent == [{"origin": "speech_gate", "user_id": USER, "brain_kind": "claude_code"}]
