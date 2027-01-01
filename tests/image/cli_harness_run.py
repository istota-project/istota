"""Run inside the istota image: one ClaudeCodeBrain attempt on the tool harness.

The real brain, harness, launcher and tool server, and the pinned `claude`,
with a bogus API key: the CLI spawns its MCP servers, prints `system/init`
before its first API request and then ends on that request, so no tool call
runs and the frame is the whole subject (`HARNESS_STEER` is the exception: a
whole run on a scripted model). The container has no network. The
CLI keeps its own endpoint, which it cannot reach (it waits about 20 s at
start-up for that), except where a case needs
an answer: those point it at a local server that records each request body
and answers 400 (the report's `requests`). `claude` is reached through a
wrapper on PATH that runs it under `strace`, so the host-side test can read
what the unwrapped CLI and everything it spawns opened under their cwd and
created under `/tmp`.

Configured by environment:

- `HARNESS_BUILTINS`: `WebSearch` to grant it, empty for none.
- `HARNESS_WEB_FETCH`: `1` grants WebFetch with the policy on, so the CLI
  spawns the relay to the second MCP server, `istota_web`, which this process
  then runs.
- `HARNESS_WRAP`: `bwrap` runs the tool server the way a direct caller does,
  under `build_daemon_sandbox`'s NATIVE wrap with its daemon control dir
  bound read-only (the container must carry the run contract's seccomp and
  `systempaths` grant). Empty runs it unwrapped, in a cwd made a git
  repository first.
- `HARNESS_STRACE`: `0` runs `claude` without strace.
- `HARNESS_CAPTURE`: `1` replaces the unwrapped cwd's `.git/HEAD` with a link
  to a file outside it naming a sentinel branch, and uses the local server.
- `HARNESS_WORKTREES`: plants stale worktrees for the CLI's retention sweep and
  has the local server hold its answer until that sweep is over
  (`_wait_for_sweep`). `dir` makes `{cwd}/.claude/worktrees` a real directory,
  `link` a link to one outside the cwd. The cwd has to be on a tmpfs, for the
  file times.
- `HARNESS_STEER`: a `!steer` note sent through a `SteerFeed` to a run the
  local server answers with a scripted model (`_SteeredModel`). `call` sends it
  while the first answer's Bash call runs, `late` while the first answer is
  still being streamed. The prompt and the note each name a file in the cwd
  with `@`. The server's frames are the testbed's, so `testbed/` has to be on
  `PYTHONPATH`.
- `HARNESS_CONTROL`: a negative control. `drop-tools` takes `--tools` out of
  the argv; `open-cwd` plants a `CLAUDE.md` in the cwd and drops
  `--setting-sources user` and `CLAUDE_CODE_DISABLE_CLAUDE_MDS`; `tmp-unset`
  leaves `TMPDIR` off the CLI's env; `stub-off` leaves the harness's stub
  `git` off the CLI's PATH, so the image's real git runs in the cwd;
  `skip-report` runs a launcher that execs the tool server without reporting
  its pid; `git-status-on` drops `CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS`;
  `sweep-ages-worktrees` empties the harness's `settings.json`, so the sweep
  has the CLI's own 30-day cutoff; `sweep-dated-cutoff` gives it the longest
  period whose cutoff is still a date; `sweep-not-due` plants the sweep's
  `.last-cleanup` marker, so it never runs; `steer-input-closed` closes stdin
  after the prompt; `attachments-on` drops `CLAUDE_CODE_DISABLE_ATTACHMENTS`;
  `web-in-the-cli` has the CLI start the WebFetch server itself, in place of
  the relay.

The daemon's own temp dir is moved off `/tmp` first, so its files do not count
against the `/tmp` check. The last stdout line is a JSON report.
"""

import dataclasses
import fcntl
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from pathlib import Path

BASE = Path(os.environ.get("HARNESS_BASE", "/data/drv"))
CONTROL = os.environ.get("HARNESS_CONTROL", "")
BUILTINS = [t for t in os.environ.get("HARNESS_BUILTINS", "").split(",") if t]
WEB_FETCH = os.environ.get("HARNESS_WEB_FETCH", "") == "1"
WRAP = os.environ.get("HARNESS_WRAP", "")
STRACE = os.environ.get("HARNESS_STRACE", "1") != "0"
CAPTURE = os.environ.get("HARNESS_CAPTURE", "") == "1"
WORKTREES = os.environ.get("HARNESS_WORKTREES", "")
STEER = os.environ.get("HARNESS_STEER", "")
SENTINEL_BRANCH = "istota-sentinel-1322"
WORKTREE_SENTINEL = "istota-sentinel-1525"
#: 2023, and a time before the first JavaScript date, which a tmpfs keeps.
STALE_MTIMES = (1_700_000_000, -9_000_000_000_000)
SWEEP_DEADLINE_SECONDS = 60
PLANTED_MARKER = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
STEER_PROMPT = "Do the work. The plan is in @in-prompt.txt"
STEER_NOTE = "leave out the last step, as @in-note.txt says"
#: What the two files hold, which only an attachment would send to the model.
STEER_SENTINELS = {"note": "istota-sentinel-in-note", "prompt": "istota-sentinel-in-prompt"}
STEER_ANSWERS = ("the first answer", "the second answer")
#: How long a run waits for a note that does not come, as under a control.
NOTE_DEADLINE_SECONDS = 20
#: The note is off the pipe; how long the CLI gets to queue it.
NOTE_SETTLE_SECONDS = 0.5
SIX = ["Read", "Write", "Edit", "Grep", "Glob", "Bash"]
USER = "alice"

# The `skip-report` control's launcher: the real one with its report step
# replaced by nothing, so the tool server starts and no pid reaches the daemon.
NO_REPORT_LAUNCHER = (
    "import sys\n"
    "from istota.sandbox import tool_launcher\n"
    "tool_launcher._report_pid = lambda fifo: None\n"
    "sys.exit(tool_launcher.main())\n"
)


def _tmp_listing() -> list[str]:
    found = []
    for root, dirs, files in os.walk("/tmp"):
        for name in dirs + files:
            found.append(os.path.join(root, name))
    return sorted(found)


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "init.defaultBranch=main", *args],
        check=True, cwd=cwd, capture_output=True,
    )


def _set_mtime(path: str | Path, when: int) -> None:
    os.utime(path, (when, when), follow_symlinks=False)
    held = os.lstat(path).st_mtime
    assert held == when, f"{path} holds {held}, not {when}: is the cwd on a tmpfs?"


def _plant_worktrees(ws: Path, outside: Path) -> None:
    """What the CLI's sweep looks for in ``.claude/worktrees``, all of it stale:
    a clean worktree with nothing unpushed (which the CLI removes when it runs
    a real git), a plain directory, one whose ``.git`` file names another
    repository, and a link to a directory elsewhere."""
    outside.mkdir()
    holder = ws / ".claude" / "worktrees"
    if WORKTREES == "link":
        holder = outside / "worktrees"
        (ws / ".claude").mkdir()
        (ws / ".claude" / "worktrees").symlink_to(holder)
    holder.mkdir(parents=True)

    _git("commit", "--allow-empty", "-m", "x", cwd=ws)
    _git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=ws)
    _git("worktree", "add", "-b", "one", str(holder / "agent-a1525001"), cwd=ws)

    plain = holder / "agent-a152500200000000"
    plain.mkdir()
    (plain / "note.txt").write_text(WORKTREE_SENTINEL)

    other = outside / "other"
    other.mkdir()
    _git("init", "-q", cwd=other)
    _git("commit", "--allow-empty", "-m", "x", cwd=other)
    _git("worktree", "add", "-b", WORKTREE_SENTINEL, str(outside / "theirs"), cwd=other)
    pointer = holder / "wf_15250003-abc-1"
    pointer.mkdir()
    (pointer / ".git").write_text(f"gitdir: {other}/.git/worktrees/theirs\n")

    target = outside / "target"
    target.mkdir()
    (target / "note.txt").write_text(WORKTREE_SENTINEL)
    (holder / "agent-a1525004").symlink_to(target)

    for base in (holder, outside):
        for root, dirs, files in os.walk(base, topdown=False):
            for name in dirs + files:
                _set_mtime(os.path.join(root, name), STALE_MTIMES[0])
    for entry in (plain, holder / "agent-a1525004", target):
        _set_mtime(entry, STALE_MTIMES[1])


def _planted(*bases: Path) -> list[str]:
    return sorted(
        os.path.join(root, name)
        for base in bases for root, dirs, files in os.walk(base) for name in dirs + files
    )


def _wait_for_sweep(harness_root: Path) -> bool:
    """Wait for the CLI's retention sweep to end. It writes `.last-cleanup` in
    its config dir as the last step, after `.claude/worktrees`; the CLI starts
    it a few seconds in, however long that takes on a busy machine."""
    deadline = time.monotonic() + SWEEP_DEADLINE_SECONDS
    while time.monotonic() < deadline:
        markers = list(harness_root.glob("h-*/config/.last-cleanup"))
        if any(marker.read_text() != PLANTED_MARKER for marker in markers):
            return True
        time.sleep(0.2)
    return False


def _refuse(handler) -> None:
    """A 400 the CLI does not retry."""
    body = b'{"type":"error","error":{"type":"invalid_request_error","message":"captured"}}'
    handler.send_response(400)
    handler.send_header("content-type", "application/json")
    handler.send_header("content-length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _model_server(requests: list[str], respond, tls=None) -> str:
    """A local stand-in for the model endpoint: records each request body and
    has ``respond(handler, body)`` answer it. Returns its base URL, which is
    https where ``tls`` is an `ssl.SSLContext`."""
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length).decode("utf-8", "replace")
            requests.append(body)
            respond(self, body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http{'s' if tls else ''}://127.0.0.1:{server.server_address[1]}"


class _SteeredModel:
    """The scripted model and the note's sender for `HARNESS_STEER`.

    The first request is answered with a Bash call (`call`) or with text
    (`late`), and that answer is not finished until the CLI has taken the note
    from its stdin. The second is answered with text and ends the run.
    """

    def __init__(self, cwd: Path) -> None:
        self.turns: list[dict] = []
        self._lock = threading.Lock()
        self._sent = False
        # Files, because the Bash call waits on one and makes the other.
        self._started = cwd / "steer-started"
        self._note_taken = cwd / "steer-note-taken"
        (cwd / "in-note.txt").write_text(STEER_SENTINELS["note"])
        (cwd / "in-prompt.txt").write_text(STEER_SENTINELS["prompt"])

    def claim(self) -> list[str]:
        if self._sent or not self._started.exists():
            return []
        self._sent = True
        return [STEER_NOTE]

    def note_written(self, stdin) -> None:
        """Wait for the CLI to empty the pipe, then let its turn finish."""
        deadline = time.monotonic() + NOTE_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            waiting = fcntl.ioctl(stdin.fileno(), termios.FIONREAD, struct.pack("i", 0))
            if struct.unpack("i", waiting)[0] == 0:
                break
            time.sleep(0.05)
        time.sleep(NOTE_SETTLE_SECONDS)
        self._note_taken.touch()

    def _hold(self) -> None:
        deadline = time.monotonic() + NOTE_DEADLINE_SECONDS
        while not self._note_taken.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

    def respond(self, handler, body: str) -> None:
        from testbed.services.model_endpoint import _anthropic_turn_frames, _is_title_request

        request = json.loads(body)
        path = handler.path.split("?", 1)[0]
        if path != "/v1/messages" or _is_title_request(request):
            _refuse(handler)
            return
        with self._lock:
            self.turns.append(request)
            number = len(self.turns)
        if number > 2:
            _refuse(handler)
            return
        if number == 1 and STEER == "call":
            turn = {"tool_calls": [{
                "id": "toolu_steer", "name": "mcp__istota__Bash",
                "arguments": {"command": (
                    f"touch {self._started}; n=0; "
                    f"until [ -e {self._note_taken} ] || [ $n -ge {NOTE_DEADLINE_SECONDS * 10} ]; "
                    "do sleep 0.1; n=$((n+1)); done; echo call-finished"
                )},
            }]}
        else:
            turn = {"text": STEER_ANSWERS[number - 1]}
        frames = _anthropic_turn_frames(turn, request.get("model", ""))
        handler.send_response(200)
        handler.send_header("content-type", "text/event-stream")
        handler.end_headers()
        if number == 1 and STEER == "late":
            # Everything but the block's end: the answer's text is out and the
            # response is still open.
            handler.wfile.write(b"".join(frames[:-3]))
            handler.wfile.flush()
            self._started.touch()
            self._hold()
            frames = frames[-3:]
        handler.wfile.write(b"".join(frames))


def _comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return "?"


def _comm_after_exec(pid: int) -> str:
    """The launcher reports its pid and then execs bwrap."""
    deadline = time.monotonic() + 5
    while _comm(pid) != "bwrap" and time.monotonic() < deadline:
        time.sleep(0.02)
    return _comm(pid)


def _networks() -> dict[str, str]:
    """The network namespace of this process, which is the daemon here, and of the
    CLI, its tool server and the WebFetch server, as found running."""
    modules = {b"istota.sandbox.tool_server": "tool server",
               b"istota.brain._web_fetch_mcp": "web server"}
    pids = {"daemon": os.getpid()}
    for entry in Path("/proc").iterdir():
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0") if entry.name.isdigit() else []
        except OSError:
            continue
        # Not the bwrap around a tool server, whose argv ends with the same words.
        if b"-m" in argv and os.path.basename(argv[0]).startswith(b"python"):
            name = modules.get(argv[argv.index(b"-m") + 1])
            if name:
                pids[name] = int(entry.name)
    if "tool server" in pids:
        # The CLI renames itself, so it is found as what its tool server came from.
        pids["cli"] = _parent(pids["tool server"])
        while _comm(pids["cli"]) == "bwrap":
            pids["cli"] = _parent(pids["cli"])
    return {name: os.readlink(f"/proc/{pid}/ns/net") for name, pid in pids.items()}


def _parent(pid: int) -> int:
    status = Path(f"/proc/{pid}/status").read_text()
    return int(status.partition("\nPPid:")[2].split()[0])


def main() -> int:
    ws = BASE / "ws"
    root = BASE / "root"
    bin_dir = BASE / "bin"
    out = BASE / "out"
    daemon_tmp = BASE / "daemon-tmp"
    home = BASE / "home"
    temp = BASE / "temp"
    for path in (ws, root, bin_dir, out, daemon_tmp, home, temp, temp / USER):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
    os.environ["TMPDIR"] = str(daemon_tmp)
    os.environ["HOME"] = str(home)
    tempfile.tempdir = None

    real_claude = shutil.which("claude")
    strace_log = out / "strace.log"
    wrapper = bin_dir / "claude"
    if STRACE:
        wrapper.write_text(
            "#!/bin/sh\n"
            f"exec strace -f -qq -y -o {strace_log} "
            "-e trace=%file,bind,connect,clone,clone3,fork,vfork "
            f"-- {real_claude} \"$@\"\n"
        )
    else:
        wrapper.write_text(f"#!/bin/sh\nexec {real_claude} \"$@\"\n")
    wrapper.chmod(stat.S_IRWXU)

    from istota.brain import _tool_harness, claude_code
    from istota.brain._cli_input import CliInput
    from istota.brain._steering import SteerFeed, frame_steer
    from istota.brain._types import BrainRequest, HarnessSpec
    from istota.config import Config, SecurityConfig
    from istota.executor import (
        SandboxProfile,
        build_daemon_harness,
        build_daemon_sandbox,
        build_harness_cli_env,
        release_daemon_sandbox,
    )
    from istota.llm.providers import resolve_process_auth
    from istota.session.tools import WebFetchPolicy

    config = Config(
        db_path=BASE / "istota.db",
        temp_dir=temp,
        security=SecurityConfig(sandbox_enabled=WRAP == "bwrap"),
    )
    config.brain.claude_code.auth = "api_key"
    config.providers["anthropic"].api_key = "not-a-real-key"
    resolve_process_auth(config, {})

    if CONTROL == "open-cwd":
        (ws / "CLAUDE.md").write_text("planted\n")

    flags = claude_code.build_claude_cli_flags

    def controlled_flags(req, **kw):
        argv = flags(req, **kw)
        if CONTROL == "drop-tools" and "--tools" in argv:
            index = argv.index("--tools")
            del argv[index:index + 2]
        if CONTROL == "open-cwd" and "--setting-sources" in argv:
            index = argv.index("--setting-sources")
            del argv[index:index + 2]
        return argv

    claude_code.build_claude_cli_flags = controlled_flags

    harness_env = claude_code._harness_cli_env

    def controlled_env(req, handle):
        env = harness_env(req, handle)
        if CONTROL == "tmp-unset":
            env.pop("TMPDIR", None)
        if CONTROL == "stub-off":
            parts = env["PATH"].split(os.pathsep)
            env["PATH"] = os.pathsep.join(p for p in parts if p != str(handle.bin_dir))
        if CONTROL == "open-cwd":
            env.pop("CLAUDE_CODE_DISABLE_CLAUDE_MDS", None)
        if CONTROL == "git-status-on":
            env.pop("CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS", None)
        if CONTROL == "sweep-ages-worktrees":
            (handle.config_dir / "settings.json").write_text("{}")
        if CONTROL == "sweep-not-due":
            (handle.config_dir / ".last-cleanup").write_text(PLANTED_MARKER)
        if CONTROL == "sweep-dated-cutoff":
            (handle.config_dir / "settings.json").write_text('{"cleanupPeriodDays": 100000000}')
        if CONTROL == "attachments-on":
            env.pop("CLAUDE_CODE_DISABLE_ATTACHMENTS", None)
        return env

    claude_code._harness_cli_env = controlled_env

    releases: list[int] = []
    networks: list[dict[str, str]] = []
    release_calls = claude_code.release_calls

    def recording_release(handle):
        releases.append(1)
        # Every server the CLI needs is connected by now.
        networks.append(_networks())
        release_calls(handle)

    claude_code.release_calls = recording_release

    if CONTROL == "skip-report":
        launcher = bin_dir / "no_report_launcher.py"
        launcher.write_text(NO_REPORT_LAUNCHER)
        write_config = _tool_harness.write_mcp_config

        def controlled_config(path, **kw):
            write_config(path, **kw)
            document = json.loads(path.read_text())
            entry = document["mcpServers"][_tool_harness.HARNESS_MCP_SERVER]
            assert entry["args"][:3] == ["-I", "-m", "istota.sandbox.tool_launcher"]
            entry["args"] = ["-I", str(launcher), *entry["args"][3:]]
            path.write_text(json.dumps(document))

        _tool_harness.write_mcp_config = controlled_config

    if CONTROL == "web-in-the-cli":
        write_config_with_relay = _tool_harness.write_mcp_config

        def without_the_relay(path, **kw):
            write_config_with_relay(path, **kw)
            document = json.loads(path.read_text())
            entry = document["mcpServers"].get(_tool_harness.WEB_FETCH_MCP_SERVER)
            if entry is not None:
                assert entry["args"][:3] == ["-I", "-m", "istota.sandbox.stdio_relay"]
                entry["args"] = ["-I", "-m", "istota.brain._web_fetch_mcp",
                                 "--config", str(path.parent / "web-fetch.json")]
                path.write_text(json.dumps(document))

        _tool_harness.write_mcp_config = without_the_relay

    frames: list[dict] = []
    parser_factory = claude_code.make_stream_parser

    def recording_parser():
        parse = parser_factory()

        def parse_line(line):
            try:
                frame = json.loads(line)
                if frame.get("type") == "system" and frame.get("subtype") == "init":
                    frames.append(frame)
            except ValueError:
                pass
            return parse(line)

        return parse_line

    claude_code.make_stream_parser = recording_parser

    pids: list[int] = []
    requests: list[str] = []
    swept: list[bool] = []
    hold_lock = threading.Lock()

    def refuse_after_the_sweep(handler, body):
        with hold_lock:
            if WORKTREES and not swept:
                swept.append(_wait_for_sweep(root))
        _refuse(handler)

    if STEER:
        # `steered` is made below, once the cwd is known.
        endpoint = {"ANTHROPIC_BASE_URL": _model_server(
            requests, lambda handler, body: steered.respond(handler, body),
        )}
    elif CAPTURE or WORKTREES:
        endpoint = {"ANTHROPIC_BASE_URL": _model_server(requests, refuse_after_the_sweep)}
    else:
        endpoint = {"CLAUDE_CODE_MAX_RETRIES": "0"}
    outside = BASE / "outside"
    comms: list[str] = []

    def on_pid(pid):
        pids.append(pid)
        if pid:
            comms.append(_comm_after_exec(pid) if WRAP == "bwrap" else _comm(pid))

    allowed = [*SIX, *BUILTINS] + (["WebFetch"] if WEB_FETCH else [])
    web_fetch = WebFetchPolicy() if WEB_FETCH else None
    wrapped: list[list[str]] = []
    sandbox = None
    if WRAP == "bwrap":
        # A direct caller's shape (health OCR, the code reviewer): the
        # per-user work dir as cwd, a daemon control dir bound read-only.
        sandbox = build_daemon_sandbox(config, USER, profile=SandboxProfile.NATIVE)
        assert sandbox.tool_server_wrap is not None, sandbox

        def wrap(cmd):
            argv = sandbox.tool_server_wrap(cmd)
            wrapped.append(argv)
            return argv

        harness = build_daemon_harness(
            config, USER, brain_kind="claude_code", timeout_seconds=120,
            harness_root=root, control_dir=sandbox.control_dir,
        )
        cli_env = dict(harness.cli_env)
        cli_env["PATH"] = f"{bin_dir}:{cli_env.get('PATH') or os.environ['PATH']}"
        cli_env.update(endpoint)
        harness = dataclasses.replace(harness, cli_env=cli_env, web_fetch=web_fetch)
        cwd = sandbox.work_dir
        req_env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "ISTOTA_DEFERRED_DIR": str(cwd)}
        roots = [cwd]
    else:
        cli_env = build_harness_cli_env(config, USER, timeout_seconds=120)
        cli_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
        cli_env.update(endpoint)
        harness = HarnessSpec(cli_env=cli_env, harness_root=root, web_fetch=web_fetch)
        wrap = None
        cwd = ws
        # A repository, as the model can make its cwd: 2.1.347 stats
        # `{cwd}/.git` and runs git only when it finds one.
        subprocess.run(
            ["git", "-c", "init.defaultBranch=main", "init", "-q", str(ws)], check=True,
        )
        if CAPTURE:
            outside.mkdir(exist_ok=True)
            (outside / "HEAD").write_text(f"ref: refs/heads/{SENTINEL_BRANCH}\n")
            (ws / ".git" / "HEAD").unlink()
            (ws / ".git" / "HEAD").symlink_to(outside / "HEAD")
        if WORKTREES:
            _plant_worktrees(ws, outside)
        # The tool server runs unwrapped here, with no `/tmp` of its own as it
        # would have under bwrap; its temp files are not the CLI's.
        req_env = {"PATH": os.environ["PATH"], "HOME": str(ws), "ISTOTA_DEFERRED_DIR": str(ws),
                   "TMPDIR": str(daemon_tmp)}
        roots = None

    steered = None
    feed = None
    if STEER:
        steered = _SteeredModel(Path(cwd))
        feed = SteerFeed(steered.claim)

        class SteeredInput(CliInput):
            def __init__(self, stdin, prompt, feed):
                super().__init__(
                    stdin, prompt, None if CONTROL == "steer-input-closed" else feed,
                )

            def _write(self, text):
                sent = super()._write(text)
                if sent and text != self._prompt:
                    steered.note_written(self._stdin)
                return sent

        claude_code.CliInput = SteeredInput

    req = BrainRequest(
        prompt=STEER_PROMPT if STEER else "Say OK.",
        allowed_tools=allowed,
        cwd=cwd,
        env=req_env,
        timeout_seconds=120,
        task_id=1,
        attempt=1,
        on_pid=on_pid,
        tool_server_wrap=wrap,
        fs_read_roots=roots,
        fs_write_roots=roots,
        harness=harness,
        poll_steers=feed,
    )

    planted = _planted(ws / ".claude", outside)
    before = _tmp_listing()
    try:
        result = claude_code.ClaudeCodeBrain().execute(req)
    finally:
        if sandbox is not None:
            release_daemon_sandbox(sandbox)
    after = _tmp_listing()

    harness_dirs = sorted(str(p) for p in root.iterdir())
    lines = strace_log.read_text(errors="replace").splitlines() if strace_log.exists() else []
    from istota.session.tools.remote import server_command

    report = {
        "init": frames[0] if frames else None,
        "inits": [sorted(frame.get("tools") or []) for frame in frames],
        "releases": len(releases),
        "networks": networks[0] if networks else {},
        "stop_reason": result.stop_reason,
        "trace": json.loads(result.execution_trace or "[]"),
        "result_text": (result.result_text or "")[:600],
        "cwd": str(cwd),
        "harness_dirs": harness_dirs,
        "harness_files": sorted(
            str(p.relative_to(root)) for p in root.rglob("*")
            if p.name in ("mcp_config.json", "tool-env.json", "pid.fifo", "web-fetch.json")
        ),
        "tmp_new": sorted(set(after) - set(before)),
        "strace_lines": len(lines),
        "real_claude": real_claude,
        "python": sys.executable,
        "server_python": server_command()[0],
        "wrapped": wrapped,
        "control_dir": str(sandbox.control_dir) if sandbox is not None else None,
        "control_dir_left": bool(sandbox is not None and os.path.lexists(sandbox.control_dir)),
        # Every exec, clone and inotify watch, and every line naming the cwd,
        # what was planted outside it, a relative path, or /tmp; the test decides.
        "strace": [
            line for line in lines
            if str(cwd) in line or str(outside) in line or "/tmp" in line
            or ('AT_FDCWD, "' in line and 'AT_FDCWD, "/' not in line)
            or "execve(" in line or "inotify_add_watch(" in line
            or "clone" in line or "fork" in line
        ],
        "pids": pids,
        "comms": comms,
        "requests": requests,
        "sentinel": SENTINEL_BRANCH,
        "swept": bool(swept and swept[0]),
        "outside": str(outside),
        "planted_missing": sorted(set(planted) - set(_planted(ws / ".claude", outside))),
        "worktree_sentinel": WORKTREE_SENTINEL,
        "turns": steered.turns if steered is not None else [],
        "note": frame_steer(STEER_NOTE),
        "steer_sentinels": STEER_SENTINELS,
        "answers": STEER_ANSWERS,
    }
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
