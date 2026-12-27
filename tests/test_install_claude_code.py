"""ISSUE-1521: Claude Code goes into the image as its platform package, without Node.

`docker/istota/install-claude-code.py` runs as root in every image build and in
the Mac app's local layer, on a file it fetches. These run it against a registry
on loopback: the archive is checked before anything is unpacked, and a version
or an answer it cannot check installs nothing.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import re
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.support.host_stubs import write_stub

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "docker" / "istota" / "install-claude-code.py"
DOCKERFILE = REPO / "docker" / "istota" / "Dockerfile"

VERSION = "2.1.400"
BINARY = '#!/bin/sh\necho "{version} (Claude Code)"\n'


@pytest.fixture
def installer(monkeypatch):
    spec = importlib.util.spec_from_file_location("install_claude_code", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(module, "RETRY_WAIT", 0)
    return module


def _tarball(version: str = VERSION, *, member: str = "package/claude", extra: tuple[tarfile.TarInfo, ...] = ()) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for info in extra:
            tar.addfile(info)
        for name, text in ((member, BINARY.format(version=version)), ("package/LICENSE.md", "the licence\n"),
                           ("package/package.json", "{}"), ("package/README.md", "read me\n")):
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(text.encode()))
    return out.getvalue()


def _sri(data: bytes, algorithm: str = "sha512") -> str:
    return f"{algorithm}-{base64.b64encode(hashlib.new(algorithm, data).digest()).decode()}"


class Registry:
    def __init__(self) -> None:
        self.answers: dict[str, object] = {}
        self.asked: list[str] = []
        registry = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                registry.asked.append(self.path)
                answer = registry.answers.get(self.path, 404)
                if isinstance(answer, list):
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
                if isinstance(answer, int):
                    self.send_response(answer)
                    self.end_headers()
                    return
                self.send_response(200)
                length = len(answer)
                if isinstance(answer, Truncated):
                    length += 100
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def publish(self, version: str, data: bytes, *, arch: str = "arm64", dist: dict | None = None,
                asked_as: str | None = None) -> None:
        package = f"/@anthropic-ai/claude-code-linux-{arch}"
        dist = {"integrity": _sri(data)} if dist is None else dist
        self.answers[f"{package}/{asked_as or version}"] = json.dumps({"version": version, "dist": dist}).encode()
        self.answers[f"{package}/-/claude-code-linux-{arch}-{version}.tgz"] = data


class Truncated(bytes):
    """An answer the connection drops before its declared length."""


@pytest.fixture
def registry():
    registry = Registry()
    yield registry
    registry.server.shutdown()
    registry.server.server_close()


@pytest.fixture
def install(installer, registry, tmp_path, monkeypatch):
    root = tmp_path / "root"
    monkeypatch.setattr(installer, "REGISTRY", registry.url)
    monkeypatch.setattr(installer, "BINARY", root / "bin" / "claude")
    monkeypatch.setattr(installer, "LICENCE", root / "doc" / "LICENSE.md")
    # Empty, because a machine can have npm in /usr/bin, and a version from
    # before the platform packages is installed globally with the npm it finds.
    commands = tmp_path / "no-commands"
    commands.mkdir()
    monkeypatch.setenv("PATH", str(commands))

    def run(version: str = VERSION, **pins: str) -> Path:
        installer.install(version, {"x64": pins.get("x64", ""), "arm64": pins.get("arm64", "")})
        return root / "bin" / "claude"

    run.root = root
    return run


class TestAPinnedVersion:
    def test_it_installs_the_binary_under_the_pinned_hash(self, install, registry):
        data = _tarball()
        registry.publish(VERSION, data)
        claude = install(arm64=f"{VERSION} {_sri(data)}")
        assert claude.read_text() == BINARY.format(version=VERSION)
        assert claude.stat().st_mode & 0o777 == 0o755
        assert (install.root / "doc" / "LICENSE.md").read_text() == "the licence\n"
        # Nothing but the binary and the licence is taken out of the package.
        assert sorted(p.name for p in install.root.rglob("*") if p.is_file()) == ["LICENSE.md", "claude"]
        # The pin decides, so the registry is not asked what the hash is.
        assert registry.asked == [f"/@anthropic-ai/claude-code-linux-arm64/-/claude-code-linux-arm64-{VERSION}.tgz"]

    def test_an_archive_that_does_not_match_is_not_installed(self, install, registry, installer):
        registry.publish(VERSION, _tarball("9.9.9"))
        with pytest.raises(installer.Refused, match="does not match"):
            install(arm64=f"{VERSION} {_sri(_tarball())}")
        assert not [path for path in install.root.rglob("*") if path.is_file()]

    def test_the_other_architecture_has_its_own_pin(self, install, registry, installer, monkeypatch):
        monkeypatch.setattr(installer.platform, "machine", lambda: "x86_64")
        data = _tarball()
        registry.publish(VERSION, data, arch="x64")
        assert install(x64=f"{VERSION} {_sri(data)}", arm64=f"{VERSION} {_sri(b'other')}").exists()

    def test_an_architecture_with_no_package_is_refused(self, install, installer, monkeypatch):
        monkeypatch.setattr(installer.platform, "machine", lambda: "riscv64")
        with pytest.raises(installer.Refused, match="riscv64"):
            install()

    @pytest.mark.parametrize("pin", [VERSION, f"{VERSION} sha1-AAAA", f"{VERSION} sha512-AAAA"])
    def test_a_pin_without_a_sha512_is_refused(self, install, registry, installer, pin):
        registry.publish(VERSION, _tarball())
        with pytest.raises(installer.Refused, match="sha512"):
            install(arm64=pin)


class TestAnotherVersion:
    """host.env's CLAUDE_CODE_VERSION names a version nobody pinned a hash for."""

    PIN = f"2.1.399 {_sri(b'another release')}"

    def test_it_is_checked_against_the_registrys_integrity(self, install, registry):
        registry.publish(VERSION, _tarball())
        assert install(arm64=self.PIN).exists()
        assert registry.asked[0] == f"/@anthropic-ai/claude-code-linux-arm64/{VERSION}"

    def test_a_mismatch_is_refused(self, install, registry, installer):
        registry.publish(VERSION, _tarball(), dist={"integrity": _sri(b"something else")})
        with pytest.raises(installer.Refused, match="does not match"):
            install(arm64=self.PIN)

    @pytest.mark.parametrize("dist", [
        {}, {"integrity": ""}, {"integrity": None}, {"shasum": "ab" * 20}, {"integrity": _sri(b"x", "sha1")},
        {"integrity": _sri(b"x", "sha256")}, {"integrity": "sha512-notbase64!"},
    ])
    def test_a_missing_or_weaker_integrity_is_refused(self, install, registry, installer, dist):
        registry.publish(VERSION, _tarball(), dist=dist)
        with pytest.raises(installer.Refused, match="sha512"):
            install(arm64=self.PIN)

    def test_an_answer_for_another_version_is_refused(self, install, registry, installer):
        registry.publish("2.1.500", _tarball("2.1.500"), asked_as=VERSION)
        with pytest.raises(installer.Refused, match="2.1.500"):
            install(arm64=self.PIN)

    def test_a_version_that_does_not_exist_is_refused_with_its_name(self, install, installer):
        with pytest.raises(installer.Refused, match="2.1.77777"):
            install("2.1.77777", arm64=self.PIN)

    def test_a_dist_tag_takes_the_version_it_names(self, install, registry):
        registry.publish(VERSION, _tarball(), asked_as="latest")
        assert install("latest", arm64=self.PIN).exists()

    @pytest.mark.parametrize("version", ["", "../../evil", "2.1.400/../x", "^2.1", "2.1.400 2.1.401"])
    def test_what_names_no_version_is_refused_before_any_request(self, install, registry, installer, version):
        with pytest.raises(installer.Refused, match="CLAUDE_CODE_VERSION"):
            install(version, arm64=self.PIN)
        assert registry.asked == []


class TestAVersionFromBeforeThePlatformPackages:
    """2.1.113 is the first release whose package is a self-contained binary;
    2.1.112 and older are JavaScript, which needs Node to run at all."""

    def test_without_npm_it_says_what_to_do(self, install, registry, installer):
        with pytest.raises(installer.Refused) as refused:
            install("2.1.112")
        message = str(refused.value)
        assert "2.1.113" in message and "INSTALL_NODE=1" in message and "CLAUDE_CODE_VERSION" in message
        assert registry.asked == []

    def test_with_npm_it_is_installed_by_npm(self, install, registry, tmp_path, monkeypatch):
        stubs = tmp_path / "stubs"
        stubs.mkdir()
        write_stub(stubs / "npm", f'#!/bin/bash\necho "$*" > {tmp_path}/npm-calls\n')
        write_stub(stubs / "claude", '#!/bin/bash\necho "2.1.112 (Claude Code)"\n')
        monkeypatch.setenv("PATH", f"{stubs}:/usr/bin:/bin")
        install("2.1.112")
        assert (tmp_path / "npm-calls").read_text() == "install -g @anthropic-ai/claude-code@2.1.112\n"
        assert registry.asked == []

    def test_the_first_native_version_needs_no_npm(self, install, registry):
        registry.publish("2.1.113", _tarball("2.1.113"))
        assert install("2.1.113").exists()


class TestTheDownload:
    PATH = f"/@anthropic-ai/claude-code-linux-arm64/-/claude-code-linux-arm64-{VERSION}.tgz"

    @pytest.mark.parametrize("first", [503, Truncated(b"cut short")])
    def test_a_connection_that_fails_is_tried_again(self, install, registry, first):
        data = _tarball()
        registry.publish(VERSION, data)
        registry.answers[self.PATH] = [first, data]
        assert install(arm64=f"{VERSION} {_sri(data)}").exists()

    def test_it_gives_up_in_the_end(self, install, registry, installer):
        registry.answers[self.PATH] = 503
        with pytest.raises(installer.Refused, match="503"):
            install(arm64=f"{VERSION} {_sri(_tarball())}")
        assert len(registry.asked) == installer.TRIES


class TestTheArchive:
    def test_a_package_with_no_binary_is_refused(self, install, registry, installer):
        data = _tarball(member="package/cli.js")
        registry.publish(VERSION, data)
        with pytest.raises(installer.Refused, match="package/claude"):
            install(arm64=f"{VERSION} {_sri(data)}")

    def test_a_link_named_as_the_binary_is_refused(self, install, registry, installer):
        link = tarfile.TarInfo("package/claude")
        link.type = tarfile.SYMTYPE
        link.linkname = "/bin/sh"
        data = _tarball(member="package/other", extra=(link,))
        registry.publish(VERSION, data)
        with pytest.raises(installer.Refused, match="package/claude"):
            install(arm64=f"{VERSION} {_sri(data)}")

    def test_a_binary_that_answers_another_version_fails_the_build(self, install, registry, installer):
        data = _tarball("2.1.1")
        registry.publish(VERSION, data)
        with pytest.raises(installer.Refused, match="2.1.1 "):
            install(arm64=f"{VERSION} {_sri(data)}")


def _build_args() -> dict[str, str]:
    return dict(re.findall(r'^ARG\s+([A-Z0-9_]+)="?([^"\n]*)"?$', DOCKERFILE.read_text(), re.M))


class TestTheDockerfilesPins:
    """The default version and its two hashes move together: a default whose hash
    was left behind would be checked against the registry's word alone."""

    @pytest.mark.parametrize("name", ["CLAUDE_CODE_PIN_AMD64", "CLAUDE_CODE_PIN_ARM64"])
    def test_each_pin_is_the_default_versions_sha512(self, name, installer):
        args = _build_args()
        version, integrity = args[name].split()
        assert version == args["CLAUDE_CODE_VERSION"]
        assert len(installer.sha512_of(integrity)) == 64

    def test_the_two_architectures_differ(self):
        args = _build_args()
        assert args["CLAUDE_CODE_PIN_AMD64"] != args["CLAUDE_CODE_PIN_ARM64"]

    def test_the_pins_verb_prints_the_dockerfiles_lines(self, installer, registry, monkeypatch, capsys):
        """How the pin moves: `python3 docker/istota/install-claude-code.py pins X.Y.Z`."""
        monkeypatch.setattr(installer, "REGISTRY", registry.url)
        for arch in ("x64", "arm64"):
            registry.publish(VERSION, arch.encode(), arch=arch)
        assert installer.main(["pins", VERSION]) == 0
        assert capsys.readouterr().out.splitlines() == [
            f"ARG CLAUDE_CODE_VERSION={VERSION}",
            f'ARG CLAUDE_CODE_PIN_AMD64="{VERSION} {_sri(b"x64")}"',
            f'ARG CLAUDE_CODE_PIN_ARM64="{VERSION} {_sri(b"arm64")}"',
        ]

    def test_a_refusal_is_one_line_and_exit_1(self, installer, monkeypatch, capsys):
        monkeypatch.setenv("CLAUDE_CODE_VERSION", "")
        assert installer.main([]) == 1
        assert "CLAUDE_CODE_VERSION" in capsys.readouterr().err
