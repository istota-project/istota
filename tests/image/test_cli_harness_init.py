"""The pinned CLI on the tool harness, in the built image.

The CLI-brain specs run `claude` outside the sandbox with every built-in that
acts on the machine switched off and its tools served by MCP. Since #862 the
CLI spawns its own tool server: `python -I -m istota.sandbox.tool_launcher`
from the harness's `mcp_config.json`, which clears the CLI's environment,
reports its pid down a FIFO and execs the tool server with `--mcp --hello`;
with WebFetch granted a second server, `istota_web`, runs beside it, as the
driver's own child, on the stdio that `istota.sandbox.stdio_relay` hands over
for the CLI. Each case
here runs one real `ClaudeCodeBrain` attempt in the image
(`cli_harness_run.py`): the real argv from `build_claude_cli_flags`, the real
harness, launcher and servers, the pinned CLI, and a bogus credential, with no
network. The CLI emits `system/init` before its first API request, then ends
on that request (unreachable, or a local server's 400 where a case needs an
answer), so in all but the last item no tool call runs. These are read:

- the init frame lists exactly the harness built-ins plus
  `mcp__istota__<name>` for the six offered tools (and
  `mcp__istota_web__WebFetch` with WebFetch), and the servers the harness
  wrote, each connected; the brain's own init check passed; the launcher's
  pid was reported and its reap after it;
- under `strace`, with the cwd made a git repository, the unwrapped CLI runs
  no real `git`: every exec is the CLI, the launcher and the tool server it
  execs, the relay to the WebFetch server or the harness's stub `git`, which must have
  run; and in its cwd, which is the tool server's cwd and so the user's
  workspace, the CLI and every child but the tool server only stat, list,
  watch (inotify) and read the repository's metadata under `.git/`, with
  nothing opened under `.claude/`. The tool server is the sandboxed side,
  whose cwd that is by design;
- the CLI's retention sweep, which starts a few seconds in, looks in
  `.claude/worktrees` for old subagent worktrees to remove. With the harness's
  `cleanupPeriodDays` it ends without looking there. The cwd case plants stale
  entries and the next one a link to a directory elsewhere; the model server
  holds its answer until the sweep is over, so both see it on every run;
- with `.git/HEAD` a link to a file outside the cwd naming a sentinel branch,
  no request the CLI sends to the model (a local capture server) carries it;
- nothing appears under `/tmp`: the CLI's `claude-<uid>/` and `cc-socks/`
  follow the per-harness `TMPDIR`;
- under the run contract's seccomp grant, a direct caller's shape: the tool
  server is wrapped by `build_daemon_sandbox`'s real bwrap, reads its hello
  from the daemon control dir bound read-only, and the reported pid is
  bwrap's. The CLI is in a network namespace of its own there, as in every case with
  that grant, and the WebFetch server is not;
- without tools and in that namespace, a program in the CLI's place reaches no listener of
  the daemon's, and the pinned CLI gets its answer over https and over plain http. Without
  the grant bwrap makes no namespace, and a run is held by its proxy settings alone;
- in that same shape, a `!steer` note sent to a run that a scripted local model
  answers. Sent while a tool call runs, it is in the next model request beside
  the call's result. Sent while the answer is streamed, it gets a second turn,
  with its own `system/init` and no second release of the tool gate. No request
  holds a file that the prompt or the note names with `@`.

strace is not in the shipped image; `strace.Dockerfile` adds it on top, for
this file only.

Negative controls, `scripts/test-image-negative-control.sh cli-harness`, each
through `ISTOTA_TEST_CLI_HARNESS_CONTROL` (an `ISTOTA_TEST_*` name, which the
suite's env scrub keeps):

- `drop-tools`: `--tools` out of the argv. The deny list alone leaves
  SendMessage, ListAgents, EnterWorktree and others in the frame; the init
  cases go red.
- `skip-report`: a launcher that execs the tool server without reporting its
  pid. The harness keeps the gate shut and fails the attempt ("the tool
  server never reported its pid"); the init cases go red.
- `stub-off`: the stub `git` left off the CLI's PATH; the image's real git
  runs in the cwd and the cwd case goes red.
- `open-cwd`: a `CLAUDE.md` in the cwd, `--setting-sources user` and
  `CLAUDE_CODE_DISABLE_CLAUDE_MDS` dropped. The driver supports it; the script
  does not run it.
- `tmp-unset`: no `TMPDIR` on the CLI's env; the `/tmp` case goes red.
- `git-status-on`: `CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS` dropped; the CLI
  puts the planted branch in its prompt and the request case goes red.
- `sweep-ages-worktrees`: the harness's `settings.json` emptied, so the sweep
  uses the CLI's 30 days; it opens the planted entries and what they point at,
  and the cwd and link cases go red.
- `sweep-dated-cutoff`: 100,000,000 days, whose cutoff is still a date; the
  entries with an older file time are opened, and the same two go red.
- `sweep-not-due`: the sweep's own marker planted, so it never runs; the same
  two go red for not having seen it.
- `steer-input-closed`: the CLI's stdin closed after the prompt, so the note is
  never read; the two note cases go red.
- `attachments-on`: `CLAUDE_CODE_DISABLE_ATTACHMENTS` dropped; the same two go
  red. The prompt's file is attached in both, the note's in the late case
  alone: 2.1.354 expands no `@` in a note it takes during a turn, with or
  without the switch.
- `cli-in-the-daemons-network`: the namespace's bwrap without `--unshare-net`.
  The daemon refuses the handover, so nothing runs and the reach case goes red.
- `web-in-the-cli`: the CLI starts the WebFetch server itself; it is in the
  CLI's network and the networks case goes red.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from pathlib import Path

import pytest

from .conftest import REPO, BuiltImage, assert_ok, build_image, run_in

pytestmark = pytest.mark.image

# `ISTOTA_TEST_*` is a prefix the suite's env scrub keeps (`tests/support/env_isolation.py`).
CONTROL_ENV = "ISTOTA_TEST_CLI_HARNESS_CONTROL"

HERE = Path(__file__).resolve().parent
MOUNT = "/stub"
TESTBED_MOUNT = "/testbed-src"
DRIVER = "cli_harness_run.py"

MCP_SERVER = "istota"
WEB_SERVER = "istota_web"
OFFERED = ("Bash", "Edit", "Glob", "Grep", "Read", "Write")

# Calls that look at a path without opening what is there.
STAT_LIKE = frozenset({
    "stat", "lstat", "fstat", "newfstatat", "fstatat64", "statx", "access",
    "faccessat", "faccessat2", "readlink", "readlinkat", "statfs", "getcwd",
    "chdir",
})
CREATING = frozenset({
    "mkdir", "mkdirat", "creat", "bind", "symlink", "symlinkat", "link",
    "linkat", "rename", "renameat", "renameat2", "mknod", "mknodat",
})

_CALL = re.compile(r"^\d+\s+(\w+)\((.*)$")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')
_DIRFD = re.compile(r"^(?:AT_FDCWD|\d+)<([^>]*)>,\s*\"")


@pytest.fixture(scope="session")
def strace_image(istota_image) -> BuiltImage:
    return build_image(
        HERE / "strace.Dockerfile", HERE,
        platform=istota_image.platform, prefix="istota-strace",
        build_args={"BASE": istota_image.tag},
    )


#: As the stack's temp dir is: it keeps file times no disk filesystem does.
_TMPFS_DATA = ["--tmpfs", "/data:exec,uid=10001,gid=10001,mode=755"]
#: What bwrap needs from the run contract (`tests/image/test_upgrade.py`'s
#: `_RUN_CONTRACT`), and the capabilities `setpriv` needs to drop to 10001.
_BWRAP_GRANT = [
    "--security-opt", f"seccomp={REPO / 'docker' / 'istota' / 'seccomp-istota.json'}",
    "--security-opt", "apparmor=istota",
    "--security-opt", "systempaths=unconfined",
    "--security-opt", "no-new-privileges:true",
    "--cap-drop", "ALL",
    "--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "SETPCAP",
]

_RUNS: dict[tuple, dict] = {}


def _run(
    image: BuiltImage, builtins: tuple[str, ...], *,
    web_fetch: bool = False, wrap: str = "", strace: bool = True, capture: bool = False,
    worktrees: str = "", steer: str = "",
) -> dict:
    control = os.environ.get(CONTROL_ENV, "")
    key = (",".join(builtins), web_fetch, wrap, strace, capture, worktrees, steer, control)
    if key in _RUNS:
        return _RUNS[key]
    script = (
        "set -eu; "
        "setpriv --reuid=10001 --regid=10001 --clear-groups -- "
        f"python3 {MOUNT}/{DRIVER}"
    )
    result = run_in(
        image,
        ["-c", script],
        env={
            "HARNESS_BUILTINS": key[0],
            "HARNESS_WEB_FETCH": "1" if web_fetch else "",
            "HARNESS_WRAP": wrap,
            "HARNESS_STRACE": "1" if strace else "0",
            "HARNESS_CAPTURE": "1" if capture else "",
            "HARNESS_WORKTREES": worktrees,
            "HARNESS_STEER": steer,
            "HARNESS_CONTROL": control,
            # The scripted model answers with the testbed's frames.
            **({"PYTHONPATH": TESTBED_MOUNT} if steer else {}),
        },
        volumes=[
            (HERE, MOUNT, "ro"),
            *([(REPO / "testbed", f"{TESTBED_MOUNT}/testbed", "ro")] if steer else []),
        ],
        docker_args=[
            "--network", "none",
            *(_BWRAP_GRANT if wrap == "bwrap" else ()),
            *(_TMPFS_DATA if worktrees else ()),
        ],
    )
    out = assert_ok(result, "the harness driver")
    report = json.loads(out.strip().splitlines()[-1])
    _RUNS[key] = report
    return report


def _expected_tools(builtins: tuple[str, ...], *, web_fetch: bool = False) -> list[str]:
    tools = [*builtins, *(f"mcp__{MCP_SERVER}__{name}" for name in OFFERED)]
    if web_fetch:
        tools.append(f"mcp__{WEB_SERVER}__WebFetch")
    return sorted(tools)


def _calls(report: dict):
    """`(syscall, first path, line)` for each strace line the driver kept. A
    relative path is joined to the directory its dirfd names (strace `-y`), so
    an open through a descriptor on the cwd is seen as under it."""
    for line in report["strace"]:
        match = _CALL.match(line)
        if match is None:
            continue  # a `<... resumed>` tail; its path was on the first half
        paths = _QUOTED.findall(match.group(2))
        if not paths:
            continue
        path = paths[0]
        dirfd = _DIRFD.match(match.group(2))
        if dirfd and not path.startswith("/"):
            path = posixpath.normpath(posixpath.join(dirfd.group(1), path))
        yield match.group(1), path, line


def _pid(line: str) -> int | None:
    match = re.match(r"^(\d+)\s", line)
    return int(match.group(1)) if match else None


def _execs(report: dict) -> list[tuple[int | None, str, bool, str]]:
    """`(pid, path, succeeded, line)` for each execve strace saw. A call left
    `<unfinished ...>` is counted as run: the check errs toward red."""
    found = []
    for syscall, path, line in _calls(report):
        if syscall != "execve":
            continue
        failed = re.search(r"\)\s+=\s+-1\s", line) is not None
        found.append((_pid(line), path, not failed, line))
    return found


_CLONED = re.compile(r"^(\d+)\s+.*\b(?:clone3?|v?fork)\b.*=\s+(\d+)\s*$")

_WRITING_FLAGS = ("O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND")


def _opens_read_only(line: str) -> bool:
    return "O_RDONLY" in line and not any(flag in line for flag in _WRITING_FLAGS)


def _succeeded(line: str) -> bool:
    return re.search(r"\)\s+=\s+-1\s", line) is None


def _server_family(report: dict) -> set[int]:
    """The tool server: the reported pid from the moment the launcher exec'd
    `istota.sandbox.tool_server`, and every thread or child it cloned after.
    The launcher's own life before that exec (same pid) is not included: it
    runs as the CLI's child, before any sandbox, and is held to the CLI's rule.
    """
    reported = [pid for pid in report["pids"] if pid]
    if not reported:
        return set()
    server = reported[0]
    family: set[int] = set()
    for line in report["strace"]:
        pid = _pid(line)
        if pid is None:
            continue
        call = _CALL.match(line)
        if (
            pid == server and call and call.group(1) == "execve"
            and "istota.sandbox.tool_server" in line and _succeeded(line)
        ):
            family.add(pid)
            continue
        cloned = _CLONED.match(line)
        if cloned and pid in family:
            family.add(int(cloned.group(2)))
    return family


def _only_looks(syscall: str, line: str) -> bool:
    """A call that reads nothing there: an `O_PATH` open is how the CLI stats."""
    return syscall in STAT_LIKE or (syscall == "openat" and "O_PATH" in line)


def _assert_the_sweep_left_worktrees_alone(report: dict, server_pids: set[int]) -> None:
    """The retention sweep ran, and nothing but the tool server opened
    `.claude/worktrees`, anything below it or anything planted outside the
    cwd, by any path, or removed it."""
    assert report["swept"], "the CLI's retention sweep did not end within the deadline"
    holder = f"{report['cwd']}/.claude/worktrees"
    touched = [
        line for syscall, path, line in _calls(report)
        if _pid(line) not in server_pids and not _only_looks(syscall, line)
        and any(path == top or path.startswith(f"{top}/") for top in (holder, report["outside"]))
    ]
    assert touched == [], "\n".join(touched)
    assert report["planted_missing"] == [], report["planted_missing"]


def _assert_init(report: dict, builtins: tuple[str, ...], *, web_fetch: bool = False) -> None:
    # The brain's own checks passed and the attempt ended on its request:
    # the init check, and the harness's (a reported, authorized tool server).
    assert "did not load the tool set" not in report["result_text"], report["result_text"]
    assert "never reported its pid" not in report["result_text"], report["result_text"]
    frame = report["init"]
    assert frame is not None, report
    assert sorted(frame.get("tools") or []) == _expected_tools(builtins, web_fetch=web_fetch), (
        frame.get("tools")
    )
    servers = sorted((s.get("name"), s.get("status")) for s in frame.get("mcp_servers") or [])
    expected = [(MCP_SERVER, "connected")] + ([(WEB_SERVER, "connected")] if web_fetch else [])
    assert servers == sorted(expected)
    # One tool server reported, then its reap; never the CLI, never istota_web.
    assert len(report["pids"]) == 2 and report["pids"][0] > 0 and report["pids"][1] == 0, (
        report["pids"]
    )
    # Close removed every file the harness wrote.
    assert report["harness_files"] == [], report["harness_files"]


class TestTheInitFrameListsOnlyWhatTheHarnessAskedFor:
    def test_websearch_granted(self, strace_image):
        _assert_init(_run(strace_image, ("WebSearch",)), ("WebSearch",))

    def test_no_builtins_granted(self, strace_image):
        """A guest turn has no WebSearch; `--tools ""` is the CLI's "no built-ins"."""
        _assert_init(_run(strace_image, ()), ())

    def test_webfetch_granted_is_a_second_server(self, strace_image):
        """The pinned CLI accepts two servers and names the second one's tool
        `mcp__istota_web__WebFetch`, which the init check expects."""
        report = _run(strace_image, ("WebSearch",), web_fetch=True)
        _assert_init(report, ("WebSearch",), web_fetch=True)


class TestWhatTheUnwrappedCliTouches:
    # The cwd is the tool server's, a tree the model can write, so the harness
    # puts a stub `git` (exit 128) first on the CLI's PATH and sets
    # CLAUDE_CODE_DISABLE_CRON=1 against a `.claude/scheduled_tasks.json` read.
    # 2.1.347 stats `{cwd}/.git` and runs git only when it is there (2.1.296
    # ran it regardless), so the driver makes the cwd a repository, as the
    # model can. There the CLI runs git about ten times, by name and by the
    # absolute path it resolved from PATH, and reads `.git/HEAD`, `config` and
    # refs itself; it lists the cwd and watches it with inotify. This case
    # holds it to that: every exec is the CLI, the launcher, the tool server it
    # execs, the relay to the WebFetch server or the stub, and in the cwd
    # everything but the tool server only stats, lists, watches and reads
    # `.git/`. Those reads follow a link the model planted, so the next case
    # holds what they find out of the request. The run grants WebFetch, so the
    # relay is held to the CLI's rule too; the server is no child of the CLI
    # and strace never sees it.
    def test_it_runs_no_real_git_and_only_looks_at_its_cwd(self, strace_image):
        report = _run(strace_image, ("WebSearch",), web_fetch=True, worktrees="dir")
        assert report["strace_lines"] > 0, "strace recorded nothing; the check would pass on no data"
        cwd = report["cwd"]
        assert len(report["harness_dirs"]) == 1, report["harness_dirs"]
        stub = f"{report['harness_dirs'][0]}/bin/git"
        pythons = {report["python"], report["server_python"]}

        execs = _execs(report)
        shown = "\n".join(line for _, _, _, line in execs)
        assert not [e for e in execs if e[1] != stub and os.path.basename(e[1]) == "git"], (
            "a git other than the harness stub was run:\n" + shown
        )
        ran = [e for e in execs if e[2]]
        assert any(path == stub for _, path, _, _ in ran), "the stub was never run:\n" + shown
        server_pids = _server_family(report)
        assert server_pids, "the tool server's exec was not seen:\n" + shown
        for module in ("istota.sandbox.tool_launcher", "istota.sandbox.stdio_relay"):
            assert any(path in pythons and module in line for _, path, _, line in ran), (
                f"{module} was never run:\n" + shown
            )
        unexpected = [
            line for pid, path, _, line in ran
            if not (
                path == stub
                or path == report["real_claude"]
                or (path in pythons and (
                    "istota.sandbox.tool_launcher" in line
                    or "istota.sandbox.tool_server" in line
                    or "istota.sandbox.stdio_relay" in line
                ))
            )
            # What the tool server itself runs is the model's Bash, in the
            # sandbox on a real deployment; no call runs here anyway.
            and pid not in server_pids
        ]
        assert unexpected == [], "\n".join(unexpected)

        opened = []
        stats = 0
        for syscall, path, line in _calls(report):
            if syscall == "execve" or _pid(line) in server_pids:
                continue
            under = path == cwd or path.startswith(cwd + "/") or (
                not path.startswith("/") and ("AT_FDCWD" in line or not syscall.endswith("at"))
            )
            if not under:
                continue
            if path == f"{cwd}/.claude" or path.startswith(f"{cwd}/.claude/"):
                # The CLI tries `.claude` itself as a directory (a listing at
                # most); nothing below it may be opened.
                directory = path == f"{cwd}/.claude" and "O_DIRECTORY" in line
                watched = syscall == "inotify_add_watch" and path == f"{cwd}/.claude"
                if not (_only_looks(syscall, line) or directory or watched):
                    opened.append(line)
                continue
            if _only_looks(syscall, line):
                stats += 1
            elif syscall == "inotify_add_watch":
                continue
            elif not _opens_read_only(line):
                opened.append(line)
            elif "O_DIRECTORY" in line:
                continue  # a listing
            elif path.startswith(f"{cwd}/.git/"):
                continue  # read as data; any git it runs is the stub
            else:
                opened.append(line)
        assert opened == [], "\n".join(opened)
        # The CLI does look at its cwd; the check is that it only looks.
        assert stats > 0, "no stat under the cwd either: is the strace filter seeing the CLI?"
        _assert_the_sweep_left_worktrees_alone(report, server_pids)

    def test_nothing_behind_a_planted_worktrees_link_is_opened(self, strace_image):
        """`.claude/worktrees` is the model's to make a link, and the sweep
        follows it as the daemon's uid: with the CLI's own cutoff it opens each
        stale entry behind the link, reads its `.git` file and goes on to the
        repository that names."""
        report = _run(strace_image, ("WebSearch",), worktrees="link")
        _assert_the_sweep_left_worktrees_alone(report, _server_family(report))
        assert report["requests"], "the CLI sent nothing to the model server: " + report["result_text"]
        for name in (report["worktree_sentinel"], "agent-a1525001", "agent-a152500200000000"):
            assert not any(name in body for body in report["requests"]), (
                f"a request carries {name}, which is only behind the link"
            )

    def test_what_it_reads_under_git_never_reaches_the_request(self, istota_image):
        """The CLI reads `.git/HEAD` itself, as the daemon's uid and outside
        the sandbox, and follows a link there out of the cwd. With git status
        in its prompt it sent the branch that file named to the model, so a
        model could read a file it cannot reach (ISSUE-1322).
        `CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS` keeps that block out."""
        report = _run(istota_image, ("WebSearch",), strace=False, capture=True)
        assert report["requests"], "the CLI sent nothing to the capture server: " + report["result_text"]
        sentinel = report["sentinel"]
        leaked = [body for body in report["requests"] if sentinel in body]
        if leaked:
            at = leaked[0].index(sentinel)
            pytest.fail(
                f"{len(leaked)} of {len(report['requests'])} requests carry the planted branch: "
                + leaked[0][max(0, at - 300):at + 100]
            )

    def test_nothing_appears_under_tmp(self, strace_image):
        report = _run(strace_image, ("WebSearch",))
        assert report["tmp_new"] == [], report["tmp_new"]
        created = [
            line for syscall, path, line in _calls(report)
            if path.startswith("/tmp/")
            and (syscall in CREATING or (syscall in ("open", "openat") and "O_CREAT" in line))
        ]
        assert created == [], "\n".join(created)
        assert report["harness_dirs"], "no harness directory was made"


class TestTheToolServerUnderBwrap:
    """A direct caller's shape (health OCR, the code reviewer) under the run
    contract's seccomp grant: `build_daemon_sandbox`'s NATIVE wrap around the
    tool server, the CLI spawning the launcher, the launcher exec'ing a real
    bwrap, the server reading its hello and gate from the daemon control dir
    bound read-only. No strace here: the question is whether the wrapped
    server comes up for the pinned CLI, not what the CLI touches."""

    def test_the_wrapped_server_connects_and_bwrap_is_what_reports(self, istota_image):
        report = _run(istota_image, ("WebSearch",), web_fetch=True, wrap="bwrap", strace=False)
        _assert_init(report, ("WebSearch",), web_fetch=True)
        assert report["comms"] == ["bwrap"], report["comms"]
        assert len(report["wrapped"]) == 1, report["wrapped"]
        argv = report["wrapped"][0]
        control = report["control_dir"]
        assert control and "--ro-bind" in argv
        binds = [argv[i + 1:i + 3] for i, arg in enumerate(argv) if arg == "--ro-bind"]
        assert [control, control] in binds, argv
        assert "--die-with-parent" in argv
        assert any("istota.sandbox.tool_server" in arg for arg in argv)
        # release_daemon_sandbox removed the control dir with the hello in it.
        assert report["control_dir_left"] is False

    def test_each_process_is_in_the_network_it_needs(self, istota_image):
        """The CLI has a network of its own. This wrap makes none, so its tool server
        shares the CLI's. WebFetch needs the open web and has the daemon's."""
        report = _run(istota_image, ("WebSearch",), web_fetch=True, wrap="bwrap", strace=False)
        networks = report["networks"]
        assert sorted(networks) == ["cli", "daemon", "tool server", "web server"], (
            networks, report["result_text"])
        assert networks["cli"] != networks["daemon"], networks
        assert networks["tool server"] == networks["cli"], networks
        assert networks["web server"] == networks["daemon"], (
            f"the WebFetch server is not in the daemon's network: {networks}")


def _texts(value) -> list[str]:
    """Every string in a decoded JSON value."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, list):
        return []
    return [text for item in value for text in _texts(item)]


def _holds(request: dict, text: str) -> bool:
    return any(text in found for found in _texts(request["messages"]))


class TestANoteReachesTheRunningCli:
    """`!steer` on the pinned CLI: the prompt and the note are `stream-json`
    lines on its stdin, and the model is a local server with two answers. It
    holds the first one open until the CLI has read the note from the pipe."""

    def _steered(self, image: BuiltImage, steer: str) -> dict:
        report = _run(image, ("WebSearch",), wrap="bwrap", strace=False, steer=steer)
        _assert_init(report, ("WebSearch",))
        turns, note = report["turns"], report["note"]
        assert len(turns) >= 1, "the CLI sent nothing to the model: " + report["result_text"]
        assert not _holds(turns[0], note), "the note was in the first request already"
        assert len(turns) == 2 and _holds(turns[1], note), (
            f"the note never reached the model; {len(turns)} requests, the last one:\n"
            + json.dumps(turns[-1]["messages"])[-1500:]
        )
        attached = [
            name for name, sentinel in report["steer_sentinels"].items()
            if any(sentinel in body for body in report["requests"])
        ]
        assert not attached, "a file named with @ was attached from the " + ", ".join(attached)
        assert report["stop_reason"] == "completed", report["result_text"]
        assert report["result_text"] == report["answers"][1]
        assert report["releases"] == 1
        return report

    def test_a_note_sent_during_a_call_is_in_the_next_request(self, istota_image):
        report = self._steered(istota_image, "call")
        assert _holds(report["turns"][1], "call-finished"), (
            "the note came without the running call's result"
        )
        assert len(report["inits"]) == 1, report["inits"]

    def test_a_note_sent_while_the_answer_streams_gets_a_second_turn(self, istota_image):
        report = self._steered(istota_image, "late")
        assert report["inits"] == [_expected_tools(("WebSearch",))] * 2, report["inits"]
        said = [
            entry.get("text") if entry["type"] == "text" else entry["type"]
            for entry in report["trace"]
        ]
        first, second = report["answers"]
        assert said == [first, "notification", "steer", second], report["trace"]


class TestTheCliIsHeldToItsEndpoint:
    """The namespace on the shipped image (`cli_namespace_run.py`), under the run
    contract's seccomp grant. `reach` has a program in the CLI's place that tries to
    connect past its proxy. `endpoint` is the pinned CLI, which has to find its model
    through the proxy, since nothing else is there."""

    def _run(self, image: BuiltImage, cases: str, *docker_args: str) -> dict:
        result = run_in(
            image,
            ["-c", "setpriv --reuid=10001 --regid=10001 --clear-groups -- "
                   f"python3 {MOUNT}/cli_namespace_run.py {cases}"],
            env={"HARNESS_CONTROL": os.environ.get(CONTROL_ENV, ""), "REACH_DIR": "/reach",
                 "PYTHONPATH": TESTBED_MOUNT},
            volumes=[(HERE, MOUNT, "ro"), (REPO / "testbed", f"{TESTBED_MOUNT}/testbed", "ro"),
                     (REPO / "tests" / "support", "/reach", "ro")],
            docker_args=[*_BWRAP_GRANT, *docker_args])
        return json.loads(assert_ok(result, "the namespace driver").strip().splitlines()[-1])

    def test_a_program_in_its_place_reaches_nothing_but_its_proxy(self, istota_image):
        # On Docker's own network, for a second address of the daemon's to try.
        found = self._run(istota_image, "reach")
        for name in ("told", "not told"):
            case = found[name]
            assert case["success"] and len(case["reports"]) == 2, case
            for report in case["reports"]:
                assert report["network"] != found["network"], report
                assert report["tcp"]["127.0.0.1"] == "ConnectionRefusedError", report
                assert len(report["tcp"]) == 2 and "connected" not in report["tcp"].values(), report
                assert report["abstract"] == "ConnectionRefusedError", report
                assert report["fetched"] == ("403" if name == "told" else "ConnectionRefusedError")
                assert report["proxy"] == ["200", "403"], report
        # The same program without the namespace reaches them all.
        case = found["no namespace"]
        assert case["success"] and len(case["reports"]) == 2, case
        for report in case["reports"]:
            assert report["network"] == found["network"], report
            assert set(report["tcp"].values()) == {"connected"}, report
            assert (report["abstract"], report["fetched"]) == ("connected", "200"), report

    def test_the_pinned_cli_gets_its_answer_through_its_proxy(self, istota_image):
        found = self._run(istota_image, "endpoint", "--network", "none")
        for name in ("https", "http"):
            case = found[name]
            assert case["success"] and case["text"] == found["answer"], case
            assert case["requests"] > 0, case
        # Not told of its proxy it finds no model, so the proxy is what carried the two.
        case = found["not told"]
        assert not case["success"] and case["requests"] == 0, case


class TestTheTranscriptThatAFindingKeeps:
    """`outbound.evidence` looks for the CLI's own file and `outbound.transcript` reads it.
    The CLI decides where that file is, what a line looks like and how long one may be."""

    def test_it_is_where_keep_looks_and_has_the_longest_result_whole(self, istota_image):
        result = run_in(
            istota_image,
            ["-c", "setpriv --reuid=10001 --regid=10001 --clear-groups -- "
                   f"python3 {MOUNT}/cli_transcript_run.py"],
            env={"HARNESS_BUILTINS": "WebSearch", "HARNESS_STRACE": "0", "HARNESS_STEER": "call",
                 "PYTHONPATH": TESTBED_MOUNT},
            volumes=[(HERE, MOUNT, "ro"), (REPO / "testbed", f"{TESTBED_MOUNT}/testbed", "ro")],
            docker_args=["--network", "none", *_BWRAP_GRANT])
        ran, copies = map(json.loads, assert_ok(result, "the transcript driver").strip().splitlines()[-2:])
        assert ran["stop_reason"] == "completed", ran["result_text"]
        # As on the stack, where the CLI is in a network namespace of its own.
        assert ran["networks"]["cli"] != ran["networks"]["daemon"], ran["networks"]
        [copy] = copies
        assert (copy["format"], copy["left_out"]) == ("claude_code", 0)
        entries = copy["entries"]
        # Neither the prompt nor a line the reader does not know.
        assert sorted((entry["kind"], entry["tool"]) for entry in entries) == [
            ("call", "Bash"), ("call", "Read"), ("model", ""), ("result", "Bash"), ("result", "Read"),
            ("steer", "")], entries
        assert [entry["text"] for entry in entries if entry["kind"] == "steer"] == [ran["note"]]
        assert entries[-1]["text"] == ran["answers"][1]

        [sent] = [
            block["content"] for message in ran["turns"][1]["messages"]
            if isinstance(message["content"], list) for block in message["content"]
            if block.get("tool_use_id") == "toolu_read"]
        [read] = [entry["text"] for entry in entries if (entry["kind"], entry["tool"]) == ("result", "Read")]
        assert read == "\n".join(block["text"] for block in sent)
        assert len(read) >= 45_000, "the result is too short to say anything of the CLI's own limit"
