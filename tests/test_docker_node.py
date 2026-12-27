"""ISSUE-1217: the images that run Node run a supported line, installed from a checked source.

The daemon image installed Node 20 by piping NodeSource's `setup_20.x` into
`bash` as root, and the WhatsApp sidecar ran on `node:20-trixie-slim`. Node 20
reached end of life on 2026-04-30, so no security release reaches either
container however often it is rebuilt, and the piped script was the one
download in the daemon image that nothing pinned or checked.

Both images, and the devbox, now run Node 24. The daemon image has it only when
a build asks (ISSUE-1521): nothing in it needs Node, so it is off by default,
and the last tests here hold that. The two built on Debian install
it from NodeSource's `node_24.x` apt repository, with the signing key checked
against a pinned SHA-256 and named by `Signed-By`, and an apt preference that
keeps Debian's own older `nodejs` from winning. The sidecar and the web builder
use the official `node:24` images, pinned by digest (held by
`tests/test_docker_base_images.py`).

What these tests cannot see is whether the images build; that is the image
tier, and the sidecar's in-image Baileys import that `scripts/bump-baileys.sh`
runs.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
DOCKER = REPO / "docker"

NODE_MAJOR = "24"

# The two images that install Node from NodeSource's apt repository.
APT_NODE_DOCKERFILES = {
    "istota": DOCKER / "istota" / "Dockerfile",
    "devbox": DOCKER / "devbox" / "Dockerfile",
}

SHIPPED_DOCKERFILES = (
    DOCKER / "istota" / "Dockerfile",
    DOCKER / "devbox" / "Dockerfile",
    DOCKER / "whatsapp-baileys" / "Dockerfile",
)


def _instructions(dockerfile: Path) -> list[str]:
    """Each instruction on one line, continuations joined, comments dropped."""
    found: list[str] = []
    current = ""
    for line in dockerfile.read_text().splitlines():
        if line.lstrip().startswith("#") or (not current and not line.strip()):
            continue
        current += line.rstrip("\\").strip() + " "
        if not line.rstrip().endswith("\\"):
            found.append(current.strip())
            current = ""
    return found


def _build_args(dockerfile: Path) -> dict[str, str]:
    return dict(re.findall(r"^ARG\s+([A-Z0-9_]+)=(\S+)", dockerfile.read_text(), re.M))


def _node_run(dockerfile: Path) -> str:
    runs = [i for i in _instructions(dockerfile)
            if i.startswith("RUN ") and "apt-get install" in i and " nodejs" in i]
    assert len(runs) == 1, f"{dockerfile} installs nodejs in one RUN step: {runs}"
    return runs[0]


@pytest.mark.parametrize("path", SHIPPED_DOCKERFILES, ids=lambda p: p.parent.name)
def test_no_shipped_image_pipes_a_fetched_script_into_a_shell(path: Path) -> None:
    for instruction in _instructions(path):
        assert not re.search(r"\|\s*(sudo\s+)?(-E\s+)?(ba|da)?sh\b", instruction), (
            f"{path.relative_to(REPO)} runs a fetched script through a shell: {instruction}"
        )


@pytest.mark.parametrize("name", sorted(APT_NODE_DOCKERFILES))
def test_node_comes_from_the_pinned_nodesource_repository(name: str) -> None:
    path = APT_NODE_DOCKERFILES[name]
    args = _build_args(path)
    run = _node_run(path)

    assert args.get("NODE_MAJOR") == NODE_MAJOR
    assert re.fullmatch(r"[0-9a-f]{64}", args.get("NODESOURCE_GPG_SHA256", ""))
    assert "https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key" in run
    assert '"${NODESOURCE_GPG_SHA256}  /etc/apt/keyrings/nodesource.asc" | sha256sum -c -' in run
    assert "URIs: https://deb.nodesource.com/node_%s.x" in run and '"${NODE_MAJOR}"' in run
    assert "Signed-By: /etc/apt/keyrings/nodesource.asc" in run
    assert re.search(
        r"printf 'Package: nodejs\\nPin: origin deb\.nodesource\.com\\nPin-Priority: (\d+)\\n' "
        r"> /etc/apt/preferences\.d/\S+", run)
    priority = int(re.search(r"Pin-Priority: (\d+)", run).group(1))
    assert priority > 500, "the preference has to outrank Debian's own nodejs"
    # Debian's nodejs is an older line; the build fails rather than ship it.
    assert 'node --version | grep "^v${NODE_MAJOR}\\." >/dev/null' in run
    # The key is checked before apt is told to trust it.
    assert run.index("sha256sum -c -") < run.index("apt-get update")


def test_the_two_apt_installs_pin_the_same_line_and_key() -> None:
    pins = {
        name: {key: _build_args(path)[key] for key in ("NODE_MAJOR", "NODESOURCE_GPG_SHA256")}
        for name, path in APT_NODE_DOCKERFILES.items()
    }
    assert pins["istota"] == pins["devbox"], pins


def _node_bases(path: Path) -> list[str]:
    """Every `FROM` image that is the official node image, under any spelling."""
    found = []
    for line in path.read_text().splitlines():
        match = re.match(r"^\s*FROM\s+(.+)$", line, re.IGNORECASE)
        if not match:
            continue
        tokens = [t for t in match.group(1).split() if not t.startswith("--")]
        if not tokens:
            continue
        image = re.sub(r"^(docker\.io/)?(library/)?", "", tokens[0])
        if image.startswith("node:") or image.startswith("node@"):
            found.append(image)
    return found


@pytest.mark.parametrize("path", SHIPPED_DOCKERFILES, ids=lambda p: p.parent.name)
def test_every_node_base_image_is_the_supported_line(path: Path) -> None:
    for image in _node_bases(path):
        assert image.startswith(f"node:{NODE_MAJOR}-"), f"{path.relative_to(REPO)}: {image}"


@pytest.mark.parametrize("rel,expected", [
    ("istota", f"node:{NODE_MAJOR}-slim@sha256:"),
    ("whatsapp-baileys", f"node:{NODE_MAJOR}-trixie-slim@sha256:"),
])
def test_the_node_bases_are_found(rel: str, expected: str) -> None:
    """Vacuity guard for the test above: each image that has a node base is
    seen to have it, under whatever spelling it is written."""
    bases = _node_bases(DOCKER / rel / "Dockerfile")
    assert len(bases) == 1 and bases[0].startswith(expected), bases


def test_the_base_reader_sees_through_a_platform_flag_and_a_registry(tmp_path: Path) -> None:
    path = tmp_path / "Dockerfile"
    path.write_text("FROM --platform=$BUILDPLATFORM docker.io/library/node:20-slim AS web\n")
    assert _node_bases(path) == ["node:20-slim"]


class TestTheDaemonImagesNodeIsOptional:
    """ISSUE-1521. Claude Code was the one reason the image had Node, at about
    200 MB, and its package is now a binary of its own."""

    ISTOTA = DOCKER / "istota" / "Dockerfile"

    def test_it_is_off_unless_the_build_asks(self) -> None:
        assert _build_args(self.ISTOTA)["INSTALL_NODE"] == "0"
        assert "ENV ISTOTA_NODE_INSTALLED=${INSTALL_NODE:-0}" in _instructions(self.ISTOTA)

    @pytest.mark.parametrize("value,installs,code", [("0", False, 0), ("", False, 0), ("1", True, 0), ("yes", False, 1)])
    def test_the_step_does_nothing_without_it(self, tmp_path: Path, value: str, installs: bool, code: int) -> None:
        """The step's own guard, run by sh ahead of everything that installs."""
        guard = re.search(r"(case \"\$\{INSTALL_NODE\}\" .*? esac;)", _node_run(self.ISTOTA))
        assert guard, "the Node step does not start with its guard"
        before = _node_run(self.ISTOTA)[: guard.start()]
        assert "apt-get" not in before and "curl" not in before
        result = subprocess.run(["sh", "-c", f"{guard.group(1)} echo installing"], capture_output=True, text=True,
                                env={"PATH": "/usr/bin:/bin", "INSTALL_NODE": value})
        assert (result.returncode, "installing" in result.stdout) == (code, installs), result.stderr

    def test_nothing_else_in_the_image_uses_npm(self) -> None:
        text = self.ISTOTA.read_text()
        runtime = text[text.index(" AS system\n"):]
        assert not [i for i in _instructions(self.ISTOTA) if i.startswith("RUN ") and "npm install" in i]
        assert "node_modules" not in runtime

    def test_the_compose_build_passes_it(self) -> None:
        args = yaml.safe_load((DOCKER / "docker-compose.yml").read_text())["services"]["daemon"]["build"]["args"]
        assert "INSTALL_NODE" in args

    def test_the_tools_stage_builds_on_a_released_image(self) -> None:
        """`istota-stack local-layers` builds `--target tools` on istota:<tag>,
        so everything the two steps need is declared inside that stage."""
        instructions = _instructions(self.ISTOTA)
        start = instructions.index("FROM ${TOOLS_BASE} AS tools")
        end = instructions.index("FROM tools")
        stage = instructions[start:end]
        assert instructions.index("ARG TOOLS_BASE=system") < min(
            i for i, instruction in enumerate(instructions) if instruction.startswith("FROM "))
        for name in ("INSTALL_NODE", "APT_MIRROR", "NODE_MAJOR", "NODESOURCE_GPG_SHA256", "INSTALL_CLAUDE_CODE",
                     "CLAUDE_CODE_VERSION", "CLAUDE_CODE_PIN_AMD64", "CLAUDE_CODE_PIN_ARM64"):
            assert any(i.startswith(f"ARG {name}=") for i in stage), name
        # The released image's own entrypoint, user and files are inherited, so
        # the stage may set nothing but what it installs.
        assert {i.split()[0] for i in stage} == {"FROM", "ARG", "RUN", "ENV"}
