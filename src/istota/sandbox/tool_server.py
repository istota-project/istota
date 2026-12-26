"""The tool server: one per task attempt, inside the sandbox, for either brain.

Two front ends over the same tools, one per process:

- ``--fd N``: the daemon spawns it through ``build_bwrap_cmd(...,
  profile=NATIVE)``, places it in the task cgroup from ``preexec_fn``, sends a
  ``hello`` frame and ``call`` frames over the inherited socketpair end on fd
  ``N``, and reads ``update`` and ``result`` frames back. The native brain's
  path; see ``session/tools/remote.py`` for the daemon's half and for why the
  transport is an inherited descriptor.
- ``--mcp --hello PATH``: MCP over stdio (``sandbox/mcp_stdio.py``), for the
  ``claude`` CLI to spawn as its MCP server. The hello comes from a file the
  daemon wrote in the task's control dir, since stdin carries MCP, and may name
  a ``gate`` FIFO that holds the first ``tools/call`` until the daemon writes a
  byte. Nothing but JSON-RPC reaches the MCP stream: it is moved off fds 0 and
  1 at start, which become /dev/null and stderr for every child. stdin EOF
  ends the process; in practice the CLI SIGINTs bwrap and
  ``--die-with-parent`` takes the server with it.

Either way it builds one ``ToolEnv`` from the hello and binds the core tools to
it.

Every call runs through one ``ToolDispatcher`` (``session/tools/dispatch.py``),
built from the hello by ``build_dispatcher``: the subset the hello's ``tools``
names, argument preparation, the readers-writer lock and the hello's
``text_cap``. That policy has this one call site, whichever brain is calling.

Three things about the environment it runs in are worth stating here, because
each is a decision rather than a consequence.

**It never wraps anything in bubblewrap.** It is already inside the one
namespace the attempt gets. A nested wrap would not merely be redundant: the
outer sandbox passes ``--unshare-user --disable-userns`` where bwrap supports
them, which switches off the nested user namespace a second bwrap needs, so
every ``Bash`` call would fail rather than anything being weakened. The
``ToolEnv`` it builds therefore carries no wrap, and ``bash.py`` no longer has
a field to read one from.

**It never places anything in a cgroup.** Membership is inherited at ``fork``,
so every command it runs is already in the task cgroup by being forked from
here — and ``cgroup.procs`` is under a path no sandbox binds, so trying would
fail anyway.

**It merges the proxy variables into the environment it hands its children.**
``build_bwrap_cmd``'s network-bridge wrapper starts the bridge and execs ``env
HTTPS_PROXY=… HTTP_PROXY=… NO_PROXY= "$@"``, so those land in *this* process's
environment, while the ``subprocess_env`` in the ``hello`` frame was built by
the daemon, which has no bridge and no port. Without the merge every
network-using build inside a task would fail with an error pointing nowhere
near this file. ``NO_PROXY`` is deliberately the **empty string** in that
wrapper — it blanks an inherited exemption list — so the merge tests presence,
never truthiness, and the wrapper's value wins a collision because inside
``--unshare-net`` the bridge on loopback is the only proxy anything can reach.

Nothing here raises past ``main``. A failure at any point sends ``fatal`` and
exits non-zero, which the daemon turns into a failed attempt; frame *contents*
are never logged, because they carry the model's tool arguments and the tool
output.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import stat
import sys
import traceback
from pathlib import Path
from typing import Any

from istota.sandbox import tool_server_protocol as proto

# Set on this process by `build_bwrap_cmd`'s bridge wrapper, needed by the
# children this process forks. `NO_PROXY=` is set to empty on purpose there, so
# membership is what counts and a falsy value must still be carried.
_PROXY_ENV_VARS = (
    "HTTPS_PROXY", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO",
    "NODE_EXTRA_CA_CERTS",
)


def merge_proxy_env(
    subprocess_env: dict[str, str] | None,
    process_env: dict[str, str] | None = None,
) -> dict[str, str] | None:
    """Fold the wrapper's proxy and trust variables into Bash children.

    ``None`` in and nothing to merge → ``None`` out, which is ``ToolEnv``'s
    "inherit the parent environment" and therefore already correct. ``None`` in
    with proxy variables present becomes a dict of *this* process's whole
    environment plus them, since anything less would silently narrow what a
    direct (non-task) caller's Bash children inherit.

    **This process's value wins a collision, not the daemon's**, and the
    asymmetry is about reachability rather than about precedence in the
    abstract. The only thing that puts a proxy variable in *this* environment
    is ``build_bwrap_cmd``'s bridge wrapper, which ``exec env``s it onto the
    process bwrap runs; and inside ``--unshare-net`` the bridge on loopback is
    the only proxy any child can reach. A daemon-side value — an operator's
    ``passthrough_env_vars = ["HTTPS_PROXY"]`` naming a corporate proxy, say —
    is a host address with no route from in here, so preferring it would point
    every build at something unreachable and fail it with an error naming
    neither this file nor the wrapper. Where there is no bridge the wrapper set
    nothing, ``found`` is empty, and the daemon's value passes through
    untouched, which is the case that setting was written for.
    """
    env = os.environ if process_env is None else process_env
    found = {k: env[k] for k in _PROXY_ENV_VARS if k in env}
    if not found:
        return subprocess_env
    if subprocess_env is None:
        merged = dict(env)
    else:
        merged = dict(subprocess_env)
    merged.update(found)
    return merged


def build_env(hello: dict[str, Any], process_env: dict[str, str] | None = None):
    """The ``hello`` frame → the ``ToolEnv`` the core tools are bound to.

    Importable on its own, and tested that way: it is the whole translation
    between what the daemon knows about a task and what the tools enforce, and
    a test that asserts a request's roots reach the tools should not need a
    subprocess to say so.
    """
    from istota.session.tools import ToolEnv

    def _roots(key: str) -> tuple[Path, ...] | None:
        value = hello.get(key)
        if value is None:
            return None
        return tuple(Path(p) for p in value)

    # Read off a default `ToolEnv` rather than restated as literals here. The
    # daemon's `_hello_payload` takes them from the same place and says why:
    # a second set of numbers is a silent second default the day one of them
    # changes. `is None` rather than `or`, because `0` is a legitimate value
    # for the two caps that read it as "no cap".
    defaults = ToolEnv(cwd=Path(hello["cwd"]))

    def _cap(key: str, fallback: int) -> int:
        value = hello.get(key)
        return fallback if value is None else int(value)

    deferred = hello.get("deferred_dir")
    return ToolEnv(
        cwd=Path(hello["cwd"]),
        subprocess_env=merge_proxy_env(hello.get("subprocess_env"), process_env),
        bash_timeout_seconds=_cap("bash_timeout_seconds", defaults.bash_timeout_seconds),
        bash_max_timeout_seconds=(
            None if hello.get("bash_max_timeout_seconds") is None
            else int(hello["bash_max_timeout_seconds"])
        ),
        max_output_bytes=_cap("max_output_bytes", defaults.max_output_bytes),
        max_read_lines=_cap("max_read_lines", defaults.max_read_lines),
        max_read_bytes=_cap("max_read_bytes", defaults.max_read_bytes),
        read_roots=_roots("read_roots"),
        write_roots=_roots("write_roots"),
        write_denied_roots=tuple(_roots("write_denied_roots") or ()),
        deferred_dir=Path(deferred) if deferred else None,
        bash_spill_full_output=bool(hello.get("bash_spill_full_output", True)),
        # WebFetch stays in the daemon: it makes a network request with no
        # credentials and its whole hardening is about resolved IPs, none of
        # which a namespace helps with. `build_default_tools` omits it when
        # this is None, which is what keeps it out of the server.
        web_fetch=None,
    )


def build_dispatcher(hello: dict[str, Any], process_env: dict[str, str] | None = None):
    """The ``hello`` frame → the ``ToolDispatcher`` every call runs through.

    ``tools`` absent offers them all; a list offers those it names, so ``[]``
    offers none rather than widening to all. ``text_cap`` absent is no cap.
    A field of the wrong shape is a ``ProtocolError``: the hello is the
    daemon's, and guessing at what it meant could offer a tool it withheld.
    """
    from istota.session.tools import build_default_tools
    from istota.session.tools.dispatch import ToolDispatcher

    offered = hello.get("tools")
    if offered is not None and (
        not isinstance(offered, list) or not all(isinstance(n, str) for n in offered)
    ):
        raise proto.ProtocolError("hello field 'tools' must be a list of tool names")
    text_cap = hello.get("text_cap")
    if text_cap is not None and (
        isinstance(text_cap, bool) or not isinstance(text_cap, int) or text_cap <= 0
    ):
        raise proto.ProtocolError("hello field 'text_cap' must be a positive integer")

    tools = {t.schema.name: t for t in build_default_tools(build_env(hello, process_env))}
    return ToolDispatcher(
        tools,
        offered=tools.keys() if offered is None else offered,
        text_cap=text_cap,
    )


class _Server:
    """One connection, its dispatcher, and the calls running on it."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._dispatcher: Any = None
        self._aborts: dict[str, asyncio.Event] = {}
        self._running: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()

    async def _send(self, message: dict) -> None:
        assert self._writer is not None
        async with self._write_lock:
            self._writer.write(proto.encode(message))
            await self._writer.drain()

    async def run(self) -> int:
        self._reader, self._writer = await asyncio.open_connection(sock=self._sock)
        decoder = proto.FrameDecoder()
        try:
            while not self._stop.is_set():
                data = await self._reader.read(65536)
                if not data:
                    # The daemon went away. Its own kill paths cover the
                    # process tree; exiting here is what makes `--unshare-pid`
                    # take the rest of the namespace with us.
                    decoder.close()
                    return 0
                for message in decoder.feed(data):
                    await self._handle(message)
        except proto.ProtocolError as exc:
            await self._fatal(f"protocol error: {exc}")
            return 2
        except Exception as exc:  # noqa: BLE001 — nothing may escape to a traceback
            await self._fatal(f"{type(exc).__name__}: {exc}")
            return 2
        finally:
            await self._drain_running()
        return 0

    async def _fatal(self, message: str) -> None:
        # Best-effort: the socket may already be gone, which is often *why*
        # this is being sent.
        try:
            await self._send({"type": proto.MSG_FATAL, "message": message})
        except Exception:  # noqa: BLE001
            pass

    async def _drain_running(self) -> None:
        for task in list(self._running.values()):
            task.cancel()
        for task in list(self._running.values()):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._running.clear()

    async def _handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == proto.MSG_HELLO:
            await self._on_hello(message)
            return
        if kind == proto.MSG_CALL:
            if self._dispatcher is None:
                # The `hello`-first rule, which was enforced nowhere: with no
                # tools bound every name resolves to None and the caller was
                # told "Unknown tool: Read", which sends the reader looking at
                # the tool table rather than at the handshake.
                raise proto.ProtocolError("a call arrived before hello")
            self._on_call(message)
            return
        if kind == proto.MSG_ABORT:
            event = self._aborts.get(str(message.get("id")))
            if event is not None:
                event.set()
            return
        if kind == proto.MSG_SHUTDOWN:
            self._stop.set()
            return
        raise proto.ProtocolError(f"the daemon sent {kind!r}, which a server does not take")

    async def _on_hello(self, message: dict) -> None:
        if self._dispatcher is not None:
            raise proto.ProtocolError("a second hello frame")
        got = message.get("protocol")
        if got not in proto.SUPPORTED_PROTOCOLS:
            raise proto.ProtocolError(
                f"the daemon speaks protocol {got!r}, this server speaks "
                f"{sorted(proto.SUPPORTED_PROTOCOLS)}"
            )
        self._dispatcher = build_dispatcher(message)
        await self._send({
            "type": proto.MSG_READY,
            "protocol": proto.PROTOCOL_VERSION,
            "tools": sorted(self._dispatcher.tool_names),
        })

    def _on_call(self, message: dict) -> None:
        call_id = str(message.get("id"))
        # The abort event is registered **here**, synchronously, not inside the
        # coroutine below. `decoder.feed` returns a list, so an `abort` frame
        # arriving in the same read as its `call` is handled on the next line
        # with no await in between — and `_handle` drops an abort for an id it
        # cannot find. Registering in the coroutine leaves that window open,
        # and the daemon closes it routinely: `call()` starts its abort watcher
        # straight after sending, so an abort already set (the loop's own,
        # which the failure path sets) produces exactly that frame ordering.
        abort = asyncio.Event()
        self._aborts[call_id] = abort
        # A task per call rather than an await: the daemon's loop dispatches a
        # whole batch of parallel-mode tools at once, and serializing them here
        # would silently undo `execution_mode="parallel"` for every one of
        # them while every schema assertion stayed green.
        self._running[call_id] = asyncio.ensure_future(
            self._run_call(call_id, message, abort)
        )

    async def _run_call(self, call_id: str, message: dict, abort: asyncio.Event) -> None:
        name = str(message.get("tool"))
        args = message.get("args")
        try:
            async def _on_update(text: str) -> None:
                await self._send({"type": proto.MSG_UPDATE, "id": call_id, "text": text})

            # The dispatcher answers an unknown or withheld tool, arguments
            # that are not an object, and a tool that raises, each as an error
            # result rather than something that reaches the loop.
            result = await self._dispatcher.call(call_id, name, args, _on_update, abort)
            await self._result(call_id, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            await self._fatal(f"tool dispatch failed: {type(exc).__name__}: {exc}")
        finally:
            self._aborts.pop(call_id, None)
            self._running.pop(call_id, None)

    async def _result(self, call_id: str, result) -> None:
        """Send one `result` frame, or an error result if it will not fit.

        The codec refuses a frame over `MAX_FRAME_BYTES`, and that refusal must
        be **this call's** problem rather than the attempt's: falling through
        to the outer handler would send `fatal` and fail the whole task over
        one oversized `Grep` in content mode. The daemon's `call()` already
        handles the mirror case this way and says so — "the server is healthy;
        this call is not" — and the asymmetry was the bug.
        """
        from istota.session.tools.remote import content_to_wire

        frame = {
            "type": proto.MSG_RESULT,
            "id": call_id,
            "content": content_to_wire(result.content),
            "is_error": bool(result.is_error),
            "terminate": bool(result.terminate),
        }
        try:
            await self._send(frame)
            return
        except proto.ProtocolError as exc:
            replacement = _error(f"The result could not be returned: {exc}")
        await self._send({
            "type": proto.MSG_RESULT,
            "id": call_id,
            "content": content_to_wire(replacement.content),
            "is_error": True,
            "terminate": False,
        })


def _error(text: str):
    from istota.agent.tools import ToolResult
    from istota.llm.types import TextContent

    return ToolResult(content=[TextContent(text=text)], is_error=True)


class _StartError(Exception):
    """Something the MCP front end could not set up before serving."""


def read_hello_file(path: str) -> dict[str, Any]:
    """The hello the daemon wrote for ``--mcp``, read once.

    ``O_NOFOLLOW`` and a regular-file check on the descriptor: the file is in
    the task's control dir, which the daemon writes and the sandbox binds
    read-only, so anything else there is not the daemon's hello.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as exc:
        raise _StartError(f"cannot open the hello file: {exc.strerror or exc}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _StartError("the hello file is not a regular file")
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > proto.MAX_FRAME_BYTES:
                raise _StartError("the hello file is larger than a frame")
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        hello = json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError):
        raise _StartError("the hello file is not JSON") from None
    if not isinstance(hello, dict):
        raise _StartError("the hello file is not a JSON object")
    got = hello.get("protocol")
    if got not in proto.SUPPORTED_PROTOCOLS:
        raise _StartError(
            f"the hello speaks protocol {got!r}, this server speaks "
            f"{sorted(proto.SUPPORTED_PROTOCOLS)}"
        )
    return hello


def _open_gate(path: Any) -> int:
    """The gate FIFO's read end, opened before the first ``tools/list`` is
    answered, so the daemon's non-blocking write finds a reader.

    ``O_RDWR`` rather than ``O_RDONLY``: this process then counts as a writer
    too, so the FIFO never reads as end-of-file while the daemon has not
    opened it yet, and the read waits for a byte rather than spinning on EOF.
    """
    if not isinstance(path, str) or not path:
        raise _StartError("hello field 'gate' must be a path")
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise _StartError(f"cannot open the gate: {exc.strerror or exc}") from None
    if not stat.S_ISFIFO(os.fstat(fd).st_mode):
        os.close(fd)
        raise _StartError("the gate is not a FIFO")
    return fd


def _take_stdio() -> tuple[int, int]:
    """Move the MCP stream off fds 0 and 1, and put /dev/null and stderr there.

    Bash children inherit this process's fd 0. Under ``--fd`` that is
    /dev/null; under ``--mcp`` it is the CLI's stream, and on the pinned CLI a
    bidirectional socket, so a ``cat`` would swallow requests and a child could
    write replies of its own. Pointing fd 1 at stderr also keeps any stray
    write off the MCP stream.
    """
    mcp_in = os.dup(0)
    mcp_out = os.dup(1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(2, 1)
    return mcp_in, mcp_out


class _McpServer:
    """The ``--mcp`` front end: one dispatcher behind ``serve_stdio``.

    The gate holds every ``tools/call`` until one byte arrives on the hello's
    ``gate`` FIFO, which the daemon writes once the brain's init check has
    passed. It is read once; later calls do not wait. ``initialize``,
    ``tools/list`` and ``ping`` are never held, because the CLI needs them to
    build ``system/init``. A hello naming no gate holds nothing.
    """

    def __init__(self, dispatcher: Any, gate_fd: int | None) -> None:
        self._dispatcher = dispatcher
        self._gate_fd = gate_fd
        self._released = asyncio.Event()
        self._aborts: dict[str, asyncio.Event] = {}
        if gate_fd is None:
            self._released.set()

    def _watch_gate(self) -> None:
        if self._gate_fd is None:
            return
        asyncio.get_running_loop().add_reader(self._gate_fd, self._on_gate_readable)

    def _close_gate(self) -> None:
        if self._gate_fd is None:
            return
        fd, self._gate_fd = self._gate_fd, None
        asyncio.get_running_loop().remove_reader(fd)
        os.close(fd)

    def _on_gate_readable(self) -> None:
        if self._gate_fd is None:
            return
        try:
            data = os.read(self._gate_fd, 1)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            # Fail closed: a gate that cannot be read never opens.
            self._close_gate()
            return
        if not data:
            self._close_gate()
            return
        self._close_gate()
        self._released.set()

    async def _wait_for_gate(self, abort: asyncio.Event) -> bool:
        if self._released.is_set():
            return True
        released = asyncio.ensure_future(self._released.wait())
        aborted = asyncio.ensure_future(abort.wait())
        try:
            await asyncio.wait({released, aborted}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            released.cancel()
            aborted.cancel()
        return self._released.is_set()

    async def call(self, call_id: str, name: str, args: dict) -> dict:
        from istota.session.tools.remote import content_to_wire

        abort = asyncio.Event()
        self._aborts[call_id] = abort
        try:
            if not await self._wait_for_gate(abort):
                result = _error("The call was cancelled before tools were released.")
            else:
                # No update sink: part 1 decided not to forward Bash's
                # partial output to the CLI.
                result = await self._dispatcher.call(call_id, name, args, None, abort)
        finally:
            self._aborts.pop(call_id, None)
        return {"content": content_to_wire(result.content), "is_error": bool(result.is_error)}

    def abort(self, call_id: str) -> None:
        event = self._aborts.get(call_id)
        if event is not None:
            event.set()

    async def run(self, mcp_in: int, mcp_out: int) -> int:
        from istota.sandbox.mcp_stdio import serve_stdio, stdio_streams

        reader, writer = await stdio_streams(
            os.fdopen(mcp_in, "rb", buffering=0), os.fdopen(mcp_out, "wb", buffering=0),
        )
        self._watch_gate()
        try:
            return await serve_stdio(
                reader, writer,
                tools=self._dispatcher.mcp_tool_list(),
                call=self.call,
                abort=self.abort,
                server_version=_server_version(),
            )
        finally:
            self._close_gate()


def _server_version() -> str:
    try:
        from importlib.metadata import version

        return version("istota")
    except Exception:  # noqa: BLE001 — a missing dist-info is not a failure
        return "0"


def serve_mcp(dispatcher: Any, gate: Any = None, *, label: str = "tool server") -> int:
    """Serve ``dispatcher`` as an MCP server on this process's stdio until
    stdin ends, holding every ``tools/call`` behind ``gate`` (a FIFO path) when
    one is named. Returns the exit status.

    The ``--mcp`` front end, and the CLI harness's WebFetch server
    (``brain/_web_fetch_mcp.py``), which serves its one tool the same way.
    """
    mcp_in, mcp_out = _take_stdio()
    gate_fd = None
    try:
        if gate is not None:
            gate_fd = _open_gate(gate)
    except _StartError as exc:
        print(f"{label}: {exc}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(_McpServer(dispatcher, gate_fd).run(mcp_in, mcp_out))
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 2


def _main_mcp(hello_path: str) -> int:
    try:
        hello = read_hello_file(hello_path)
        dispatcher = build_dispatcher(hello)
    except (_StartError, proto.ProtocolError) as exc:
        print(f"tool server: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"tool server: cannot start: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return serve_mcp(dispatcher, hello.get("gate"))


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="istota.sandbox.tool_server", add_help=True)
    front = parser.add_mutually_exclusive_group(required=True)
    front.add_argument(
        "--fd",
        type=int,
        help="inherited socketpair descriptor to serve on",
    )
    front.add_argument(
        "--mcp",
        action="store_true",
        help="serve MCP over stdio; needs --hello",
    )
    parser.add_argument(
        "--hello",
        help="the hello, as a JSON file the daemon wrote (with --mcp only)",
    )
    args = parser.parse_args(argv)
    if args.mcp and not args.hello:
        parser.error("--mcp needs --hello")
    if args.hello and not args.mcp:
        parser.error("--hello is for --mcp only")
    return args


def _kill_background_jobs() -> None:
    # Not imported: a server that never loaded the module started no job, and
    # this also runs from a signal handler.
    jobs = sys.modules.get("istota.session.tools.bash_jobs")
    if jobs is not None:
        jobs.kill_all_jobs()


def _die_by_signal(signum: int, frame: Any) -> None:
    """Kill the jobs, then die of ``signum`` as if nothing had caught it.

    A job leads its own session, so a signal to this process does not reach it.
    The death stays a signal's because the daemon classifies on that: a deploy
    restart that read as an exit would fail the task rather than requeue it
    (`remote._TERMINATED_PREFIX`).
    """
    _kill_background_jobs()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    signal.signal(signal.SIGTERM, _die_by_signal)
    signal.signal(signal.SIGHUP, _die_by_signal)
    try:
        return _serve(args)
    finally:
        _kill_background_jobs()


def _serve(args: argparse.Namespace) -> int:
    if args.mcp:
        return _main_mcp(args.hello)
    try:
        sock = socket.socket(fileno=args.fd)
    except OSError as exc:
        # Before any socket exists, so there is nowhere to send `fatal`.
        # stderr is drained by the daemon and shown in the failure message.
        print(f"tool server: fd {args.fd} is not usable: {exc}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(_Server(sock).run())
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
