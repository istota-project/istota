"""A stand-in for the `claude` CLI on a tool-harness run, stdlib only.

It does what the pinned CLI does with the harness argv, as far as the brain
can see: it starts every MCP server named in `--mcp-config` with its own
environment, runs the handshake and `tools/list` on each, prints a
`system/init` frame listing the `--tools` built-ins and
`mcp__<server>__<name>` for each tool a server offered, then makes the planned
tool calls through the server, printing each as an assistant `tool_use` frame,
and ends with its answer, the call results by default: as content deltas under
`--include-partial-messages`, as an assistant frame and as a `result` frame.

Without `--mcp-config` it is a text-only run and answers with one `result`
frame. The old wrapped path, where the CLI ran tools itself, is gone.

With `--input-format stream-json` the first line of stdin is the prompt, later
lines are collected while the run goes on, and the fake exits only at the end of
stdin, as the pinned CLI does. Without it stdin is read to its end first.

What it does is read from a JSON plan named by `FAKE_CLAUDE_PLAN`, or else
`plan.json` beside this file (the smoke tier's case: the CLI's environment is
built from an allowlist and carries no variable of ours):

- `record`: a file to write the argv, cwd, pid and environment to.
- `record_input`: with stream-json input, a file each message received is
  appended to as it arrives, one JSON object per line: `pid` (this process's),
  `at` (`before_result` or `after_result`) and `text`.
- `init_extra_tools`, `init_drop_tools`, `init_server_status`,
  `init_drop_servers`, `init_extra_servers`: what to misreport in
  `system/init`.
- `calls`: `[{"name": "Bash", "args": {...}}]`, made through the first MCP
  server, or the one a call names with `"server"`.
- `host_probe`: a shell command the fake runs itself first, from the CLI's
  unwrapped view, its output put ahead of the call results.
- `run_in_cli`: on a harness run, make the planned `Bash` and `Read` calls in
  the fake's own process rather than through the MCP server, as a CLI whose own
  tools were left on would. The smoke witness's negative control
  (`scripts/test-image-negative-control.sh cli-witness`).
- `results_file`: a file to write the host probe's output (when there is one)
  and each call's result to, as a JSON list. For a caller that prints no
  result of its own: doctor reads a marker, OCR parses JSON.
- `namespaces_file`: a file to write, once every server has answered, this
  process's mount and network namespaces and those of every process in each
  server's tree, as read from outside it. A link that cannot be read is recorded
  as `ERROR: ...`, so a refusal cannot look like a namespace.

`{harness_dir}` and `{cli_pid}` in a call's arguments or the host probe are
replaced with the harness directory, read from the MCP config, and this
process's pid.
- `sleep_before_calls`, `sleep_before_result`, `sleep_after_result`: seconds.
- `wait_for_steers`: with stream-json input, how many messages after the prompt
  to wait for before the result. The end of stdin ends the wait too, so a brain
  that closes early gives a result with the messages missing, not a hang.
- `result`: the text of the result, the call results by default.
- `result_frame`: fields laid over the `result` frame, for a failed turn. No
  assistant frame is printed then, and `{"type": "other"}` makes it a turn with
  no result.
- `exit`: the exit status, 0 by default.
- `late_turn`: with stream-json input, a second turn, run after the first
  `result` when stdin held a message beyond the `wait_for_steers` ones: a new
  `system/init` and what this plan says. It takes `calls`, `result`,
  `result_frame`, `exit`, the `init_*` keys and the first two `sleep_*` ones.
  The MCP servers stay up until it is over, as the pinned CLI's do. Without this
  key a message after the `result` is read and ignored.

Run as `python3 fake_claude_cli.py <argv>` from a `claude` shim on PATH.
"""

import itertools
import json
import os
import subprocess
import sys
import threading
import time


def _emit(frame: dict) -> None:
    sys.stdout.write(json.dumps(frame) + "\n")
    sys.stdout.flush()


def _flag(argv: list[str], name: str):
    if name in argv:
        index = argv.index(name)
        if index + 1 < len(argv):
            return argv[index + 1]
    return None


def _servers(config_path: str) -> dict:
    with open(config_path) as fh:
        return json.load(fh)["mcpServers"]


class _Mcp:
    def __init__(self, name: str, server: dict):
        self.name = name
        # The real CLI passes its whole environment, whatever `env` says.
        self.proc = subprocess.Popen(
            [server["command"], *server["args"]],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self._next = 0

    def request(self, method: str, params=None) -> dict:
        self._next += 1
        message = {"jsonrpc": "2.0", "id": self._next, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return {"error": {"message": "server closed"}}
            reply = json.loads(line)
            if reply.get("id") == self._next:
                return reply

    def notify(self, method: str) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()


class _MessageInput:
    """The prompt and the messages after it, from stream-json stdin."""

    def __init__(self, record_path):
        self._record_path = record_path
        self.result_printed = False
        self._changed = threading.Condition()
        self._later = 0
        self._ended = False
        self.prompt = self._receive(sys.stdin.readline())
        self._thread = threading.Thread(target=self._collect, daemon=True)
        self._thread.start()

    def _receive(self, line: str) -> str:
        message = json.loads(line)
        if message["type"] != "user" or message["message"]["role"] != "user":
            raise ValueError(f"not a user message: {line[:200]!r}")
        text = message["message"]["content"]
        if self._record_path:
            at = "after_result" if self.result_printed else "before_result"
            with open(self._record_path, "a") as fh:
                fh.write(json.dumps({"pid": os.getpid(), "at": at, "text": text}) + "\n")
        return text

    def _collect(self) -> None:
        try:
            for line in sys.stdin:
                self._receive(line)
                with self._changed:
                    self._later += 1
                    self._changed.notify_all()
        finally:
            with self._changed:
                self._ended = True
                self._changed.notify_all()

    def wait_for_later(self, count: int) -> None:
        with self._changed:
            self._changed.wait_for(lambda: self._later >= count or self._ended)

    def wait_for_end(self) -> int:
        """How many messages came after the prompt, once stdin is closed."""
        self._thread.join()
        return self._later


def _plan_path() -> str:
    named = os.environ.get("FAKE_CLAUDE_PLAN")
    if named:
        return named
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "plan.json")


def _namespaces(pid) -> dict:
    links = {}
    for name in ("mnt", "net"):
        try:
            links[name] = os.readlink(f"/proc/{pid}/ns/{name}")
        except OSError as exc:
            links[name] = f"ERROR: {exc.strerror}"
    return links


def _process_tree(root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as fh:
                # The name in field 2 may hold spaces and parentheses.
                parent = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(parent, []).append(int(entry))
    tree = []
    pending = [root]
    while pending:
        pid = pending.pop()
        tree.append(pid)
        pending.extend(children.get(pid, []))
    return tree


def _describe_process(pid: int) -> dict:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            argv = [part.decode(errors="replace") for part in fh.read().split(b"\0") if part]
    except OSError:
        argv = []
    return {"pid": pid, "argv": argv, **_namespaces(pid)}


def _write_namespaces(path: str, servers: list) -> None:
    report = {
        "cli": _namespaces("self"),
        "servers": {
            mcp.name: [_describe_process(pid) for pid in _process_tree(mcp.proc.pid)]
            for mcp in servers
        },
    }
    with open(path, "w") as fh:
        json.dump(report, fh)


def _without_mcp(argv: list[str], plan: dict) -> int:
    """A run with no `--mcp-config`: text-only.

    `--output-format json` (the non-streaming path) prints the frames as one
    array at the end, as the pinned CLI does with `--verbose`; otherwise one
    frame per line."""
    frames = [{"type": "result", "subtype": "success", "result": "done"}]
    if _flag(argv, "--output-format") == "json":
        sys.stdout.write(json.dumps(frames) + "\n")
        sys.stdout.flush()
    else:
        for frame in frames:
            _emit(frame)
    return 0


def main(argv: list[str]) -> int:
    with open(_plan_path()) as fh:
        plan = json.load(fh)
    messages = None
    if _flag(argv, "--input-format") == "stream-json":
        messages = _MessageInput(plan.get("record_input"))
    else:
        sys.stdin.read()

    if plan.get("record"):
        with open(plan["record"], "w") as fh:
            json.dump({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid(),
                       "env": dict(os.environ)}, fh)

    tools_flag = _flag(argv, "--tools")
    builtins = [t for t in (tools_flag or "").split(",") if t]
    config_path = _flag(argv, "--mcp-config")
    if config_path is None:
        return _without_mcp(argv, plan)
    servers = [_Mcp(name, entry) for name, entry in _servers(config_path).items()]
    by_name = {mcp.name: mcp for mcp in servers}
    places = {"{harness_dir}": os.path.dirname(config_path), "{cli_pid}": str(os.getpid())}

    def subst(value):
        if isinstance(value, str):
            for key, real in places.items():
                value = value.replace(key, real)
            return value
        if isinstance(value, dict):
            return {k: subst(v) for k, v in value.items()}
        if isinstance(value, list):
            return [subst(v) for v in value]
        return value
    offered = list(builtins)
    loaded = []
    for mcp in servers:
        status = "connected"
        init = mcp.request("initialize", {"protocolVersion": "2025-11-25"})
        if "result" in init:
            mcp.notify("notifications/initialized")
            listed = mcp.request("tools/list").get("result", {}).get("tools", [])
            offered += [f"mcp__{mcp.name}__{tool['name']}" for tool in listed]
        else:
            status = "failed"
        loaded.append((mcp.name, status))
    if plan.get("namespaces_file"):
        _write_namespaces(plan["namespaces_file"], servers)

    # Unique in the process, since the brain drops a repeated id as a replay.
    ids = itertools.count()

    def emit_init(turn: dict) -> None:
        statuses = [
            {"name": name, "status": turn.get("init_server_status", status), "source": "dynamic"}
            for name, status in loaded if name not in turn.get("init_drop_servers", [])
        ]
        for name in turn.get("init_extra_servers", []):
            statuses.append({"name": name, "status": "connected", "source": "dynamic"})
        tools = offered + turn.get("init_extra_tools", [])
        _emit({
            "type": "system", "subtype": "init", "model": "claude-fake",
            "tools": [t for t in tools if t not in turn.get("init_drop_tools", [])],
            "mcp_servers": statuses,
        })

    def run_call(call: dict) -> str:
        number = next(ids)
        text = call_tool(call, number)
        _emit({"type": "user", "parent_tool_use_id": None, "message": {
            "role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"toolu_{number}", "content": text}],
        }})
        return text

    def call_tool(call: dict, number: int) -> str:
        args = subst(call.get("args", {}))
        mcp = by_name[call["server"]] if "server" in call else servers[0]
        _emit({"type": "assistant", "message": {"id": f"msg_{number}", "content": [{
            "type": "tool_use", "id": f"toolu_{number}",
            "name": f"mcp__{mcp.name}__{call['name']}", "input": args,
        }]}})
        if plan.get("run_in_cli") and call["name"] == "Bash":
            ran = subprocess.run(["/bin/sh", "-c", args.get("command", "")],
                                 capture_output=True, text=True)
            return ran.stdout + ran.stderr
        if plan.get("run_in_cli") and call["name"] == "Read":
            try:
                with open(args["file_path"], errors="replace") as fh:
                    return fh.read()
            except OSError as exc:
                return f"ERROR: {exc}"
        reply = mcp.request("tools/call", {"name": call["name"], "arguments": args})
        result = reply.get("result") or {}
        text = "".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")
        if result.get("isError") or "error" in reply:
            text = "ERROR: " + (text or json.dumps(reply.get("error")))
        return text

    def emit_answer(turn: dict, texts: list[str]) -> None:
        answer = turn.get("result", "\n".join(texts) or "done")
        if answer and "result_frame" not in turn:
            if "--include-partial-messages" in argv:
                _emit({"type": "stream_event", "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": answer},
                }})
            _emit({"type": "assistant", "message": {
                "id": f"msg_{next(ids)}", "content": [{"type": "text", "text": answer}],
            }})
        _emit({"type": "result", "subtype": "success", "result": answer,
               **turn.get("result_frame", {})})

    def close_servers() -> None:
        for mcp in servers:
            mcp.close()

    emit_init(plan)
    time.sleep(plan.get("sleep_before_calls", 0))
    texts = []
    if plan.get("host_probe"):
        # The same probe the model's Bash runs, from the CLI's own (host) view.
        probe = subprocess.run(["/bin/sh", "-c", subst(plan["host_probe"])],
                               capture_output=True, text=True)
        texts.append("HOST:\n" + probe.stdout)
    texts += [run_call(call) for call in plan.get("calls", [])]
    if plan.get("results_file"):
        with open(plan["results_file"], "w") as fh:
            json.dump(texts, fh)
    steers = plan.get("wait_for_steers", 0)
    if messages is not None:
        messages.wait_for_later(steers)
    time.sleep(plan.get("sleep_before_result", 0))
    late = plan.get("late_turn") if messages is not None else None
    if late is None:
        close_servers()

    if messages is not None:
        messages.result_printed = True
    emit_answer(plan, texts)
    time.sleep(plan.get("sleep_after_result", 0))
    arrived = messages.wait_for_end() if messages is not None else 0
    if late is None or arrived <= steers:
        close_servers()
        return int(plan.get("exit", 0))
    emit_init(late)
    time.sleep(late.get("sleep_before_calls", 0))
    texts = [run_call(call) for call in late.get("calls", [])]
    time.sleep(late.get("sleep_before_result", 0))
    close_servers()
    emit_answer(late, texts)
    return int(late.get("exit", 0))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
