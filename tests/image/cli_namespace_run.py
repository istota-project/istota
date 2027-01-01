"""Run inside the istota image: a `claude` without tools, in its network namespace.

Each case is one `ClaudeCodeBrain` call through the real bwrap, launcher and proxy. The
argument says which cases:

- `reach`: `cli_reach.py` in the CLI's place, told of its proxy, not told, and as the
  control without a namespace.
- `endpoint`: the pinned CLI with a local server as its model, over https with a private CA
  and over plain http, and as the control not told of its proxy. The switch that turns its
  telemetry off is not set, as if the CLI ignored it.

`HARNESS_CONTROL=cli-in-the-daemons-network` takes `--unshare-net` out of the bwrap argv.
The last stdout line is a JSON report.
"""

import json
import logging
import os
import ssl
import sys

import cli_harness_run as harness

ANSWER = "the scripted answer"


class _Warnings(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.said: list[str] = []

    def emit(self, record):
        self.said.append(record.getMessage())


def _call(name: str, env: dict[str, str], *, path: str, namespace: bool = True) -> dict:
    """What the brain made of one call, which has a cwd of its own."""
    from istota.brain._types import BrainRequest
    from istota.brain.claude_code import ClaudeCodeBrain
    from istota.config import ClaudeCodeBrainConfig

    cwd = harness.BASE / name.replace(" ", "-")
    cwd.mkdir(parents=True)
    warnings = _Warnings()
    logging.getLogger("istota").addHandler(warnings)
    try:
        result = ClaudeCodeBrain(ClaudeCodeBrainConfig(boundary={"network": namespace})).execute(
            BrainRequest(
                prompt="Say OK.", allowed_tools=[], cwd=cwd, timeout_seconds=60, streaming=True,
                env={"PATH": path, "HOME": str(cwd), "CLAUDE_CONFIG_DIR": str(cwd),
                     "ANTHROPIC_API_KEY": "not-a-real-key", "CLAUDE_CODE_MAX_RETRIES": "0", **env}))
    finally:
        logging.getLogger("istota").removeHandler(warnings)
    return {"success": result.success, "stop_reason": result.stop_reason,
            "text": (result.result_text or "")[:600], "warnings": warnings.said}


def _reach() -> dict:
    sys.path.insert(0, os.environ["REACH_DIR"])
    import cli_reach

    bin_dir = harness.BASE / "bin"
    bin_dir.mkdir(parents=True)
    program = bin_dir / "claude"
    program.write_text(f"#!/bin/sh\nexec {sys.executable} {cli_reach.__file__}\n")
    program.chmod(0o700)
    found = {"network": os.readlink("/proc/self/ns/net")}
    with cli_reach.daemon_listeners() as listeners:
        for name, told, namespace in (
            ("told", True, True), ("not told", False, True), ("no namespace", False, False),
        ):
            found[name] = _call(name, cli_reach.settings(listeners, told=told),
                                path=f"{bin_dir}:{os.environ['PATH']}", namespace=namespace)
            reports = harness.BASE / name.replace(" ", "-") / "reports"
            found[name]["reports"] = [
                json.loads(line) for line in reports.read_text().splitlines()
            ] if reports.exists() else []
    return found


def _answer(handler, body: str) -> None:
    from testbed.services.model_endpoint import _anthropic_turn_frames, _is_title_request

    request = json.loads(body)
    if handler.path.split("?", 1)[0] != "/v1/messages" or _is_title_request(request):
        harness._refuse(handler)
        return
    handler.send_response(200)
    handler.send_header("content-type", "text/event-stream")
    handler.end_headers()
    handler.wfile.write(b"".join(_anthropic_turn_frames({"text": ANSWER}, request.get("model", ""))))


def _endpoint() -> dict:
    from istota.sandbox import cli_proxy
    from testbed.certs import generate_self_signed

    cert, key = generate_self_signed(harness.BASE / "tls")
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(cert, key)
    told_of = cli_proxy._told_of
    found = {"answer": ANSWER}
    for name, context, told in (
        ("https", tls, True), ("http", None, True), ("not told", tls, False),
    ):
        requests: list[str] = []
        cli_proxy._told_of = told_of if told else lambda env, port: dict(env)
        found[name] = _call(
            name, {"ANTHROPIC_BASE_URL": harness._model_server(requests, _answer, context),
                   "NODE_EXTRA_CA_CERTS": str(cert)}, path=os.environ["PATH"])
        found[name]["requests"] = len(requests)
    return found


def main() -> int:
    from istota.brain import claude_code
    from istota.sandbox import cli_proxy

    claude_code.API_RETRY_DELAY_SECONDS = 0
    if harness.CONTROL == "cli-in-the-daemons-network":
        in_namespace = cli_proxy._in_namespace
        cli_proxy._in_namespace = lambda *args: [
            arg for arg in in_namespace(*args) if arg != "--unshare-net"]
    print(json.dumps({"reach": _reach, "endpoint": _endpoint}[sys.argv[1]]()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
