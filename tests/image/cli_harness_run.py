"""Run inside the istota image: one ClaudeCodeBrain attempt on the tool harness.

The real brain, harness, launcher and tool server, and the pinned `claude`,
with a bogus API key: the CLI spawns its MCP servers, prints `system/init`
before its first API request and then ends on that request, so no tool call
runs and the frame is the whole subject. The container has no network. The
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
  spawns the second MCP server, `istota_web`.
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
  `.last-cleanup` marker, so it never runs.

The daemon's own temp dir is moved off `/tmp` first, so its files do not count
against the `/tmp` check. The last stdout line is a JSON report.
"""

import dataclasses
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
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
SENTINEL_BRANCH = "istota-sentinel-1322"
WORKTREE_SENTINEL = "istota-sentinel-1525"
#: 2023, and a time before the first JavaScript date, which a tmpfs keeps.
STALE_MTIMES = (1_700_000_000, -9_000_000_000_000)
SWEEP_DEADLINE_SECONDS = 60
PLANTED_MARKER = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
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


def _model_server(requests: list[str], hold) -> str:
    """A local stand-in for the model endpoint: records each request body and
    answers a 400 the CLI does not retry, once ``hold()`` returns. Returns its
    base URL."""
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("content-length") or 0)
            requests.append(self.rfile.read(length).decode("utf-8", "replace"))
            hold()
            body = b'{"type":"error","error":{"type":"invalid_request_error","message":"captured"}}'
            self.send_response(400)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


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
        return env

    claude_code._harness_cli_env = controlled_env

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

    def hold():
        with hold_lock:
            if WORKTREES and not swept:
                swept.append(_wait_for_sweep(root))

    if CAPTURE or WORKTREES:
        endpoint = {"ANTHROPIC_BASE_URL": _model_server(requests, hold)}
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

    req = BrainRequest(
        prompt="Say OK.",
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
        "stop_reason": result.stop_reason,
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
    }
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
