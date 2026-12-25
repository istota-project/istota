"""Sealing and opening age passphrase files in a disposable child process.

`db_backup` seals each snapshot and config copy with age's scrypt passphrase
recipient, and every restore path opens them. pyrage holds the GIL for the
whole scrypt derivation, which age sizes at logN 20 (1 GiB, up to two
seconds), so in the scheduler's process one seal stalled the dispatch loop,
the worker threads and every NativeBrain loop beside the backup thread, and
left the allocation in the daemon. Here the derivation and the buffers live in
a child that exits.

The shape is `credentials/kdbx_worker.py`'s: this module run as
`python -I -m` with a cleared environment and its own `SIGALRM` at the
deadline, the secret down stdin (never argv or the environment), and the
parent reaping the child on every path. It does not share that module's
launcher: there one bounded JSON request and answer are held in memory behind
an installation-wide no-wait slot, while a snapshot is hundreds of MiB and is
streamed, and a nightly backup that found the slot taken would fail a database
rather than wait for it.

The protocol: stdin is the passphrase on one line, then the input until EOF;
stdout is the output. The exit status is the answer: 0 done, `EXIT_REFUSED`
when age will not open the input (another passphrase, a truncated or damaged
file), `EXIT_TOO_COSTLY` when it finds the key derivation too expensive for
this machine, anything else a failure. age judges that by timing the machine
on each open, and answers it with the error type of a wrong passphrase, so a
busy host can refuse a good file: the child asks again a few times. pyrage takes bytes, so the child holds the
input and the output with the scrypt buffer; the parent streams both and holds
neither. No memory cap: the work factor alone is 1 GiB and the input has no
fixed size, so a cap would be a guess that fails a real backup.

Nothing here logs the passphrase or the data, and the child writes nothing to
stderr.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import threading
import time
from typing import BinaryIO, Callable

#: The child's own alarm. A snapshot read off an rclone mount can take minutes.
TIMEOUT_SECONDS = 3600
SEAL = "seal"
OPEN = "open"
_MODES = (SEAL, OPEN)
EXIT_REQUEST = 2
EXIT_REFUSED = 3
EXIT_FAILED = 4
EXIT_TOO_COSTLY = 5
_COSTLY_TRIES = 5
_COSTLY_WAIT_SECONDS = 3.0
_PASSPHRASE_MAX = 1024
_CHUNK = 1024 * 1024


class AgeWorkerError(Exception):
    """The child did not produce an answer. Never carries the passphrase."""


class AgeRefused(AgeWorkerError):
    """age would not open the input: another passphrase, or a damaged file."""


class AgeTooCostly(AgeWorkerError):
    """age timed this machine as too slow to open the file, whatever the key."""


def default_command(mode: str, timeout: int = TIMEOUT_SECONDS) -> list[str]:
    """This module as a child of this interpreter, isolated from the working
    directory and user site, with its alarm at ``timeout``."""
    return [
        sys.executable, "-I", "-m", "istota.maintenance.age_worker",
        mode, "--deadline", str(max(1, int(timeout))),
    ]


def _child_env() -> dict[str, str]:
    # The daemon's environment holds the master key and every credential; the
    # child needs none of them.
    return {"PATH": os.defpath, "LANG": "C.UTF-8"}


def _write(stream, data: bytes) -> bool:
    try:
        stream.write(data)
        return True
    except (OSError, ValueError):
        return False


def _feed(stdin, head: bytes, source: BinaryIO, source_errors: list) -> None:
    """The passphrase line, then ``source`` to EOF. A child that stopped
    reading ends the feed; a failed read of ``source`` is kept for the caller,
    since the child then fails on a short input that is not the real cause."""
    try:
        if not _write(stdin, head):
            return
        while True:
            try:
                chunk = source.read(_CHUNK)
            except OSError as exc:
                source_errors.append(exc)
                return
            if not chunk or not _write(stdin, chunk):
                return
    finally:
        with contextlib.suppress(OSError, ValueError):
            stdin.close()


def run(
    mode: str, passphrase: str, source: BinaryIO, sink: Callable[[BinaryIO], None], *,
    timeout: int = TIMEOUT_SECONDS, command: list[str] | None = None,
) -> None:
    """Seal or open ``source`` in a child, handing its output to ``sink``.

    ``sink`` reads the child's stdout to EOF. Raises `AgeRefused` when age will
    not open the input, `AgeWorkerError` for any other failure of the child
    (it could not start, crashed, was killed, or answered with a status this
    protocol does not have), the `OSError` a read of ``source`` raised, and
    whatever ``sink`` raised, after the child is killed. The child is reaped
    before this returns or raises.
    """
    if mode not in _MODES:
        raise ValueError(f"unknown mode {mode!r}")
    if not passphrase or "\n" in passphrase or "\r" in passphrase or len(passphrase) > _PASSPHRASE_MAX:
        raise ValueError("the passphrase must be one non-empty line")
    try:
        process = subprocess.Popen(
            command or default_command(mode, timeout),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_child_env(),
            close_fds=True,
        )
    except (OSError, ValueError):
        raise AgeWorkerError("the age worker could not start") from None
    source_errors: list[OSError] = []
    writer = threading.Thread(
        target=_feed, args=(process.stdin, passphrase.encode("utf-8") + b"\n", source, source_errors),
        daemon=True,
    )
    try:
        writer.start()
        try:
            sink(process.stdout)
            # Whatever the sink left unread, so a child still writing can exit.
            while process.stdout.read(_CHUNK):
                pass
        except BaseException:
            process.kill()
            raise
        returncode = process.wait()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        writer.join()
        with contextlib.suppress(OSError):
            process.stdout.close()
    if source_errors:
        raise source_errors[0]
    if returncode == EXIT_REFUSED:
        raise AgeRefused("age refused the input")
    if returncode == EXIT_TOO_COSTLY:
        raise AgeTooCostly("this machine is too busy or too slow to open it; try again when it is idle")
    if returncode != 0:
        if returncode < 0:
            raise AgeWorkerError(f"the age worker was killed by signal {-returncode}")
        raise AgeWorkerError(f"the age worker failed with status {returncode}")


def run_bytes(mode: str, passphrase: str, data: bytes, **kwargs) -> bytes:
    """`run` over bytes in memory, for the config copies (a few KiB)."""
    output = io.BytesIO()

    def _collect(stream: BinaryIO) -> None:
        while chunk := stream.read(_CHUNK):
            output.write(chunk)

    run(mode, passphrase, io.BytesIO(data), _collect, **kwargs)
    return output.getvalue()


# --- the child ----------------------------------------------------------------


def _answer(mode: str, passphrase: str, data: bytes) -> tuple[int, bytes]:
    try:
        import pyrage
        import pyrage.passphrase
    except ImportError:
        return EXIT_FAILED, b""
    if mode == SEAL:
        try:
            return 0, pyrage.passphrase.encrypt(data, passphrase)
        except Exception:  # noqa: BLE001 - the status is the whole answer
            return EXIT_FAILED, b""
    for attempt in range(_COSTLY_TRIES):
        if attempt:
            time.sleep(_COSTLY_WAIT_SECONDS)
        try:
            return 0, pyrage.passphrase.decrypt(data, passphrase)
        except pyrage.DecryptError as exc:
            # The type is shared with a wrong passphrase; only the text differs.
            if "Excessive work" not in str(exc):
                return EXIT_REFUSED, b""
        except Exception:  # noqa: BLE001 - the status is the whole answer
            return EXIT_FAILED, b""
    return EXIT_TOO_COSTLY, b""


def main(argv: list[str] | None = None) -> int:
    import signal

    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in _MODES:
        return EXIT_REQUEST
    mode, rest = args[0], args[1:]
    deadline = TIMEOUT_SECONDS
    if len(rest) == 2 and rest[0] == "--deadline" and rest[1].isdigit():
        deadline = max(1, int(rest[1]))
    elif rest:
        return EXIT_REQUEST
    # Default SIGALRM disposition ends the process even inside scrypt's C code.
    signal.alarm(deadline)
    stdin = sys.stdin.buffer
    line = stdin.readline(_PASSPHRASE_MAX + 2)
    if not line.endswith(b"\n") or len(line) < 2:
        return EXIT_REQUEST
    try:
        passphrase = line[:-1].decode("utf-8")
    except UnicodeDecodeError:
        return EXIT_REQUEST
    status, output = _answer(mode, passphrase, stdin.read())
    if status != 0:
        return status
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
