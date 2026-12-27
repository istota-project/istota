#!/usr/bin/env python3
"""Claude Code, installed as root by the image build and by the Mac app's local
layer, from Anthropic's own platform package: one self-contained binary, so the
image needs no Node (ISSUE-1521).

    install-claude-code.py              CLAUDE_CODE_VERSION, to /usr/local/bin/claude
    install-claude-code.py pins X.Y.Z   the Dockerfile's lines for that version

The npm tarball is checked before it is opened: against the Dockerfile's pin
(CLAUDE_CODE_PIN_AMD64 / _ARM64, "version sha512-...") when the version is the
pinned one, else against the sha512 the npm registry gives for that version. No
answer, or a weaker hash, installs nothing. The npm package holds the same
binary; its other files are a Node wrapper that finds it, and type definitions.

The images are Debian's, so this takes the glibc package and not the `-musl` one.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REGISTRY = "https://registry.npmjs.org"
PACKAGE = "@anthropic-ai/claude-code"
BINARY = Path("/usr/local/bin/claude")
LICENCE = Path("/usr/local/share/doc/claude-code/LICENSE.md")

# The npm names of the machines the package is built for, and the Dockerfile's.
ARCHES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
PIN_ARGS = {"x64": "CLAUDE_CODE_PIN_AMD64", "arm64": "CLAUDE_CODE_PIN_ARM64"}

# The first release whose npm package is the binary. Older ones are JavaScript.
FIRST_NATIVE = (2, 1, 113)

EXACT = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?")
DIST_TAG = re.compile(r"[A-Za-z][0-9A-Za-z-]*")

TRIES = 4
RETRY_WAIT = 3
TIMEOUT = 60
CHUNK = 1 << 20


class Refused(Exception):
    """Nothing was installed, and why."""


def sha512_of(integrity: object) -> bytes:
    """The digest in an npm integrity string, which has to be one sha512."""
    if isinstance(integrity, str) and integrity.startswith("sha512-"):
        try:
            digest = base64.b64decode(integrity.removeprefix("sha512-"), validate=True)
        except binascii.Error:
            digest = b""
        if len(digest) == hashlib.sha512().digest_size:
            return digest
    raise Refused(f"no sha512 to check Claude Code against: {integrity!r}")


def fetch(url: str, into) -> bytes:
    """The answer written to INTO, and its sha512. Retried while the network or
    the server is what failed."""
    problem = ""
    for attempt in range(TRIES):
        if attempt:
            time.sleep(RETRY_WAIT * attempt)
        into.seek(0)
        into.truncate()
        digest = hashlib.sha512()
        try:
            with urllib.request.urlopen(url, timeout=TIMEOUT) as answer:
                size = 0
                while chunk := answer.read(CHUNK):
                    into.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                declared = answer.headers.get("Content-Length")
        except urllib.error.HTTPError as exc:
            problem = f"HTTP {exc.code}"
            if exc.code < 500 and exc.code not in (408, 429):
                break
            continue
        except (OSError, http.client.HTTPException) as exc:
            problem = str(exc) or type(exc).__name__
            continue
        if declared is not None and size != int(declared):
            problem = f"the connection ended after {size} of {declared} bytes"
            continue
        return digest.digest()
    raise Refused(f"could not fetch {url}: {problem}")


def published(arch: str, version: str) -> tuple[str, bytes]:
    """What the registry says VERSION, or a dist tag, is: the exact version and
    the sha512 of its package."""
    name = urllib.parse.quote(version, safe="")
    with tempfile.TemporaryFile() as answer:
        fetch(f"{REGISTRY}/{PACKAGE}-linux-{arch}/{name}", answer)
        answer.seek(0)
        try:
            document = json.load(answer)
        except ValueError as exc:
            raise Refused(f"the npm registry's answer for {version} is not JSON") from exc
    if not isinstance(document, dict):
        raise Refused(f"the npm registry's answer for {version} is not a version")
    found = document.get("version")
    if not isinstance(found, str) or not EXACT.fullmatch(found) or (EXACT.fullmatch(version) and found != version):
        raise Refused(f"the npm registry answered with {found!r} for {version}")
    dist = document.get("dist")
    return found, sha512_of(dist.get("integrity") if isinstance(dist, dict) else None)


def package_for(arch: str, version: str, pin: str) -> tuple[str, bytes]:
    pinned, _, integrity = pin.partition(" ")
    if pinned and pinned == version:
        return version, sha512_of(integrity)
    print(f"no pinned hash for Claude Code {version}: taking the npm registry's", flush=True)
    return published(arch, version)


def unpack(archive, name: str, target: Path, mode: int) -> None:
    """One plain file out of the archive, put in place by a rename."""
    archive.seek(0)
    with tarfile.open(fileobj=archive, mode="r:gz") as tar:
        try:
            member = tar.getmember(name)
        except KeyError:
            member = None
        content = tar.extractfile(member) if member is not None and member.isreg() else None
        if content is None:
            raise Refused(f"the package holds no file {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, staged = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(content, out, CHUNK)
            os.chmod(staged, mode)
            os.replace(staged, target)
        except BaseException:
            os.unlink(staged)
            raise


def answers(binary: str, version: str) -> None:
    """The binary runs here and is the version it was installed as."""
    with tempfile.TemporaryDirectory() as home:
        env = {**os.environ, "HOME": home, "DISABLE_AUTOUPDATER": "1"}
        result = subprocess.run([binary, "--version"], capture_output=True, text=True, env=env, timeout=120)
    if result.returncode != 0 or result.stdout.split(" ")[0].strip() != version:
        raise Refused(f"`claude --version` answered {result.stdout or result.stderr!r}, not {version}")
    print(f"Claude Code {version} is installed", flush=True)


def native(version: str) -> bool:
    if not EXACT.fullmatch(version):
        return True
    return tuple(int(part) for part in re.split(r"[-+]", version)[0].split(".")) >= FIRST_NATIVE


def install(version: str, pins: dict[str, str]) -> None:
    if not EXACT.fullmatch(version) and not DIST_TAG.fullmatch(version):
        raise Refused(f"CLAUDE_CODE_VERSION is {version!r}, which names no Claude Code version"
                      if version else "CLAUDE_CODE_VERSION is empty")
    if not native(version):
        if shutil.which("npm") is None:
            first = ".".join(map(str, FIRST_NATIVE))
            raise Refused(
                f"Claude Code {version} runs on Node, which this image does not have. Set CLAUDE_CODE_VERSION"
                f" to {first} or later (or leave it empty for this release's own), or set INSTALL_NODE=1")
        subprocess.run(["npm", "install", "-g", f"{PACKAGE}@{version}"], check=True)
        answers("claude", version)
        return
    arch = ARCHES.get(platform.machine().lower())
    if arch is None:
        raise Refused(f"there is no Claude Code package for {platform.machine()}")
    version, expected = package_for(arch, version, pins[arch])
    with tempfile.TemporaryFile() as archive:
        url = f"{REGISTRY}/{PACKAGE}-linux-{arch}/-/claude-code-linux-{arch}-{version}.tgz"
        if fetch(url, archive) != expected:
            raise Refused(f"{url} does not match its sha512")
        unpack(archive, "package/claude", BINARY, 0o755)
        unpack(archive, "package/LICENSE.md", LICENCE, 0o644)
    answers(str(BINARY), version)


def print_pins(version: str) -> None:
    """The Dockerfile's three lines. The packages are fetched and checked, so a
    pin is only ever printed for bytes that were there to hash."""
    lines = []
    for arch, arg in PIN_ARGS.items():
        version, expected = published(arch, version)
        with tempfile.TemporaryFile() as archive:
            fetched = fetch(f"{REGISTRY}/{PACKAGE}-linux-{arch}/-/claude-code-linux-{arch}-{version}.tgz", archive)
        if fetched != expected:
            raise Refused(f"the {arch} package of {version} does not match the registry's sha512")
        lines.append(f'ARG {arg}="{version} sha512-{base64.b64encode(expected).decode()}"')
    print(f"ARG CLAUDE_CODE_VERSION={version}", *lines, sep="\n")


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 2 and argv[0] == "pins":
            print_pins(argv[1])
        elif not argv:
            install(os.environ.get("CLAUDE_CODE_VERSION", ""),
                    {arch: os.environ.get(arg, "") for arch, arg in PIN_ARGS.items()})
        else:
            print(__doc__, file=sys.stderr)
            return 64
    except (Refused, OSError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"install-claude-code: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
