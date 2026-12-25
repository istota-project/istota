"""Stand-ins for host binaries the `host/` scripts need and a test machine may lack.

`flock` is util-linux's, always on the Debian VM and absent on macOS. The stub
takes the same arguments `istota-stack` passes (`-n`, `-w SECONDS`, a
descriptor number) and locks the descriptor it inherited with `flock(2)`, so a
lock held by the test process, or by a second `istota-stack`, really conflicts.
A flock lock belongs to the open file description, so it outlives the stub.

`write_stub` is how a test puts any stub on PATH. macOS scans an executable
file the first time it runs, about five a second for the whole machine and no
faster with more workers, so a stub written afresh per test costs about 0.2s
where a used one costs 4ms. The scan belongs to the inode: a hard link to a
used file is not scanned again, a copy or an APFS clone is.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import sys
import tempfile
from pathlib import Path

FLOCK_STUB = """#!/usr/bin/env python3
import fcntl, sys, time
args = sys.argv[1:]
nonblock, wait = False, None
while args and args[0].startswith("-"):
    flag = args.pop(0)
    if flag == "-n":
        nonblock = True
    elif flag == "-w":
        wait = float(args.pop(0))
    else:
        sys.exit(f"flock stub: unsupported option {flag}")
fd = int(args[0])
deadline = None if wait is None else time.monotonic() + wait
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if nonblock or (deadline is not None and time.monotonic() >= deadline):
            sys.exit(1)
        time.sleep(0.05)
"""


# `nft` for host/istota-egress-hold.sh: the hold's table exists while $NFT_STATE
# does. `-f -` writes the script it was handed there (NFT_REFUSE fails it, as
# nft refuses a whole transaction), `delete table` removes it. Calls go to
# $NFT_CALLS.
NFT_STUB = """#!/bin/bash
echo "$*" >> "$NFT_CALLS"
case "$*" in
  "list table inet istota_egress_hold") [ -e "$NFT_STATE" ] ;;
  "-f -") cat > "$NFT_STATE"; [ -z "${NFT_REFUSE:-}" ] || { rm -f "$NFT_STATE"; exit 1; } ;;
  "delete table inet istota_egress_hold") rm -f "$NFT_STATE" ;;
  *) exit 2 ;;
esac
"""


SHELL_SHEBANGS = ("#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env bash")


def stub_store() -> Path:
    """Where the shared executables live between tests and between runs."""
    return Path(tempfile.gettempdir()) / f"istota-test-stubs-{os.getuid()}"


def write_stub(path: Path, text: str) -> None:
    """Put an executable script at `path`, replacing whatever is there.

    On macOS the file is a hard link to a shared, read-only one. A shell stub
    links to a launcher that sources `<path>.body`, so its text can differ per
    test; any other script is shared by its whole text. A stub that is copied,
    moved, committed or run through a symlink of another name needs a file of its own:
    write that one with `write_text`.
    """
    path.unlink(missing_ok=True)
    if sys.platform != "darwin":
        path.write_text(text)
        path.chmod(0o755)
        return
    shebang, _, body = text.partition("\n")
    shared = text
    if shebang in SHELL_SHEBANGS:
        path.with_name(path.name + ".body").write_text(body)
        shared = _launcher(shebang)
    try:
        os.link(_shared_executable(shared), path)
    except OSError:
        path.write_text(text)
        path.chmod(0o755)


def stub_text(path: Path) -> str:
    """What `write_stub` was given for `path`, for a test that changes a stub."""
    text = path.read_text()
    body = path.with_name(path.name + ".body")
    shebang = text.partition("\n")[0]
    if text == _launcher(shebang) and body.exists():
        return f"{shebang}\n{body.read_text()}"
    return text


def _launcher(shebang: str) -> str:
    return f'{shebang}\n. "$0.body"\n'


def _shared_executable(text: str) -> Path:
    store = stub_store()
    store.mkdir(mode=0o700, exist_ok=True)
    shared = store / hashlib.sha256(text.encode()).hexdigest()
    try:
        info = shared.stat()
        # APFS allows 32767 links to a file; start a new one well before that.
        if info.st_mode & 0o777 == 0o555 and info.st_nlink < 30000 and shared.read_text() == text:
            return shared
    except FileNotFoundError:
        pass
    fd, name = tempfile.mkstemp(dir=store)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(name, 0o555)
    os.replace(name, shared)
    return shared


def install_nft_stub(bindir: Path) -> None:
    write_stub(bindir / "nft", NFT_STUB)


def install_flock(bindir: Path) -> None:
    write_stub(bindir / "flock", FLOCK_STUB)


class HeldLock:
    """The stack lock, held by the test process as another `istota-stack` would."""

    def __init__(self, path: Path, verb: str):
        path.write_text(f"{verb}\n")
        self._file = open(path, "a")
        fcntl.flock(self._file.fileno(), fcntl.LOCK_EX)

    def release(self) -> None:
        if not self._file.closed:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
            self._file.close()
