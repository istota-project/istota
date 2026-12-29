"""What the shipped image actually contains, asserted against the built image.

Three groups, and the split is the design rather than an arrangement:

**Group A — the doctor umbrella.** `istota doctor` is the oracle: the one place
every environmental fact istota depends on is written down, so an image test can
run it instead of hand-writing thirty assertions that drift from the code.

The umbrella is not a superset of Group B, and it is worth knowing where it
stops. Measured against a control with `/app/web/build` deleted: two failures,
both from Groups B and C, and *zero* doctor checks failed — there is no
static-dir check in `--scope image`. So Group A bounds what doctor knows about,
not what the image needs.

**Group B — independent witnesses.** A self-check cannot be the only witness to
its own assumptions. The same blind spot that made the code look for
`/usr/local/bin/gh` would have made a doctor check look there too. So the facts
that matter most are also asserted directly, with the expected value written as
a **literal here** — not imported from `istota`, not parsed out of the
Dockerfile. A witness whose oracle vanishes along with its subject is not a
witness.

**Group C — the written config.** The image's own `istota setup`, run
non-interactively for three fabricated installs, one of which exists
specifically to make Group A's forge checks run rather than skip.

Two traps this file is built around, both found by reviewing an earlier draft of
the spec against the bug it was written to catch:

*The skip trap.* A setup without the developer skill leaves `repos_dir` and both
tokens empty, so the forge checks `skip` — and "no fail" there is green on the
exact pre-fix image that shipped ISSUE-263. Group A therefore names the
environment that makes the checks it cares about actually run, and asserts they
came back `ok` rather than merely not-failing. An assertion that tolerates
`skip` is not an assertion.

*The vacuity trap, found the hard way.* The statuses in `--json` are lowercase;
the text renderer uppercases them for display. The first draft of this file
filtered on `"FAIL"`, matched nothing, and passed every Group A assertion on a
correct image and equally on one with no forge binaries in it. Nothing in the
file could have caught that — only pointing the tier at
`docker/test/Dockerfile.no-forge` did. Hence
`test_the_status_vocabulary_is_what_this_file_expects`, which fails loudly if
these literals ever stop matching the product's vocabulary.

*The scope trap.* `run_in` is a volume-less `docker run`, where
`runtime.writable_dirs`, `runtime.framework_db` and `runtime.mount_liveness` are
`FAIL` against a perfectly good image — `/mnt/shared` does not exist and `/data`
holds no DB. Asserting over the whole registry would fail on a correct image,
and the tempting repair is to soften those checks, which weakens the runtime
product to make a test green. `--scope image` is what makes the right fix the
easy one.
"""

from __future__ import annotations

import json
import re
import subprocess

import pytest

from istota.sandbox import forge_cli
from tests.support import parity

from .conftest import REPO, assert_ok, run_in, sh

pytestmark = pytest.mark.image


# --- Literals. Deliberately not imported from the code under test. ------------

FORGE_LIB = "/usr/local/lib/istota_forge"

# The wire vocabulary of `doctor --json`. Lowercase — the *text* renderer
# uppercases for display and the JSON does not, and the first draft of this file
# compared against "FAIL". Nothing matched, so every Group A assertion was
# vacuously true, on a correct image and equally on one with no forge binaries
# at all. The negative control is what found it, which is the whole reason
# Stage 5's acceptance criterion demands one.
#
# `test_the_status_vocabulary_is_what_this_file_expects` below is the structural
# repair: if doctor's vocabulary ever moves again, these literals fail loudly
# instead of quietly matching nothing.
STATUS_OK, STATUS_WARN, STATUS_FAIL, STATUS_SKIP = "ok", "warn", "fail", "skip"
KNOWN_STATUSES = {STATUS_OK, STATUS_WARN, STATUS_FAIL, STATUS_SKIP}

# The declared `[project.scripts]`, written out rather than read from
# pyproject.toml: the question is whether the image puts these on PATH, and a
# list derived from the same file the build reads cannot answer it.
#
# The spec's own Group B list said `money --help` here. There is no `money`
# console script and there never was — `[project.scripts]` declares three, and
# the money CLI is reached as `istota-skill money`, which is what
# `src/istota/skills/money/skill.md` documents. Asserted below as itself.
CONSOLE_SCRIPTS = ("istota", "istota-skill", "istota-scheduler")
VENV_BIN = "/app/.venv/bin"

# One import per extra the image claims to install, since the Dockerfile syncs
# `--extra all`. A deliberate list, like Group C's paths: a new extra means an
# edit here, and an extra dropped from `all` should fail rather than pass
# unnoticed. A `docs` extra used to be excluded here as a build-time tool; the
# site is Docusaurus now and there is no Python docs extra at all.
EXTRA_WITNESSES = {
    "caldav": "calendar",
    "imap_tools": "email",
    "yfinance": "markets",
    "pytesseract": "transcribe",
    "sqlite_vec": "memory-search",
    "transcribe_cpp": "whisper",
    "geopy": "location",
    "fastapi": "web",
    "weasyprint": "money",
    "feedparser": "feeds",
    "garminconnect": "garmin",
    "istota": "the project itself",
}
WEB_INDEX = "/app/web/build/index.html"
ISTOTA_SECRETS = "/usr/local/bin/istota-secrets"
ENTRYPOINT = "/entrypoint.sh"
ROOT_PHASE = "/usr/local/sbin/istota-root-phase"
ISTOTA_DROP = "/usr/local/bin/istota-drop"


def _dockerfile_arg(name: str) -> str:
    """The pinned value of a Dockerfile ARG.

    An absent or unparseable ARG is a **failure**, never a skip: this is the
    version the image claims to ship, and a test that shrugs at not finding it
    asserts nothing.
    """
    body = (REPO / "docker" / "istota" / "Dockerfile").read_text()
    match = re.search(rf"^ARG\s+{name}=(\S+)", body, re.M)
    assert match, f"{name} is not pinned in docker/istota/Dockerfile"
    return match.group(1)


# --- Group C's three setups, which Group A also consumes. ---------------------

#: Where each setup writes, inside a volume-less container.
SETUP_DATA_DIR = "/tmp/data"
SETUP_CONFIG = f"{SETUP_DATA_DIR}/config/config.toml"
SETUP_BASE = (
    f"istota setup --yes --data-dir {SETUP_DATA_DIR} --user testuser"
    " --nextcloud-url http://nextcloud:80 --nextcloud-user istota --brain claude_code"
)


def _setup(argv: str = "", **credentials: str) -> tuple[str, dict[str, str]]:
    """One non-interactive `istota setup` in the container, and its environment.

    Credentials ride in the environment under the names the daemon reads, which
    is how a `--yes` run takes them, never argv.
    """
    env = {"ISTOTA_NEXTCLOUD_APP_PASSWORD": "app-password-value", **credentials}
    return f"{SETUP_BASE} {argv}".strip(), env


# The third shape is the one with teeth. Without a token the forge checks skip,
# and a skipping check cannot fail on a broken image.
ENVIRONMENTS = {
    "developer-off": _setup(),
    "developer-no-token": _setup("--developer"),
    # The token values carry no real forge prefix on purpose: the checks that
    # consume them only ask whether a token is configured, and a fixture shaped
    # like a real credential trips the repo's own secret scanner.
    "developer-with-token": _setup(
        "--developer",
        ISTOTA_DEVELOPER_GITLAB_TOKEN="fabricated-gitlab-token-for-tests",
        ISTOTA_DEVELOPER_GITHUB_TOKEN="fabricated-github-token-for-tests",
    ),
}

# The environments whose forge checks must actually run. Named rather than
# derived: deriving it from "has a token" would make the assertion agree with
# whatever the dict happens to say, including after someone removes the token.
FORGE_ENVIRONMENTS = ("developer-with-token",)


def _then(shape: str, script: str) -> tuple[str, dict[str, str]]:
    """Run `istota setup` for `shape`, then `script`, in one container.

    One `docker run`, not two: the written file lives in the container's
    filesystem and a second `--rm` run would not see it. Setup's own output is
    discarded, so `script`'s stdout is what the caller parses.
    """
    command, env = ENVIRONMENTS[shape]
    return f"{command} >/dev/null && {script}", env


def _setup_and_doctor(image, shape: str) -> tuple[list[dict], int]:
    """Write a config with the image's own `istota setup`, then run doctor on it.

    Returns the parsed results *and* the exit code. Doctor exits 1 on any FAIL,
    which Group A asserts directly.
    """
    script, env = _then(shape, f"istota -c {SETUP_CONFIG} doctor --json --scope image")
    result = sh(image, script, env=env)
    assert result.stdout.strip(), (
        f"no doctor output\n--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}"
    )
    try:
        return json.loads(result.stdout), result.returncode
    except json.JSONDecodeError as exc:  # pragma: no cover - diagnostic path
        pytest.fail(
            f"doctor --json emitted invalid JSON ({exc})\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}",
            pytrace=False,
        )


class TestGroupATheDoctorUmbrella:
    """`istota doctor --scope image` is clean, in environments that make it fire."""

    @pytest.mark.parametrize("shape", sorted(ENVIRONMENTS))
    def test_the_status_vocabulary_is_what_this_file_expects(self, istota_image, shape):
        """Every status literal below has to match something, or it asserts nothing.

        This is the guard that would have caught the lowercase/uppercase slip
        immediately instead of leaving four vacuous tests behind a green run.
        It compares the whole observed vocabulary against the expected one, so a
        status this file does not know about is a failure rather than a filter
        that silently selects nothing.
        """
        results, _ = _setup_and_doctor(istota_image, shape)

        observed = {r["status"] for r in results}
        assert observed, "doctor reported no checks at all"
        assert observed <= KNOWN_STATUSES, (
            f"doctor --json used a status this file does not know about: "
            f"{sorted(observed - KNOWN_STATUSES)}. Every filter below is now "
            "matching nothing and passing for it."
        )

    @pytest.mark.parametrize("shape", sorted(ENVIRONMENTS))
    def test_no_check_fails(self, istota_image, shape):
        results, exit_code = _setup_and_doctor(istota_image, shape)

        failed = [r for r in results if r["status"] == STATUS_FAIL]
        assert not failed, "\n".join(
            f"{r['name']}: {r['detail']} — {r['remedy']}" for r in failed
        )
        # The exit code too, not just the payload. They are separate claims: a
        # doctor that reported every check `ok` and still exited 1 would be a
        # real defect in the product an operator scripts against, and the
        # payload assertion alone cannot see it.
        assert exit_code == 0, f"doctor exited {exit_code} with no failing check"

    @pytest.mark.parametrize("shape", sorted(ENVIRONMENTS))
    def test_the_run_produced_checks_at_all(self, istota_image, shape):
        # Guard on the umbrella. A `--scope image` that filtered everything out
        # would make the assertion above vacuously true, and the failure mode
        # looks identical to a healthy image.
        results, _ = _setup_and_doctor(istota_image, shape)

        assert len(results) >= 5, f"only {len(results)} checks ran: {results}"

    @pytest.mark.parametrize("shape", FORGE_ENVIRONMENTS)
    def test_the_forge_checks_ran_and_passed(self, istota_image, shape):
        # The whole reason this environment exists. Without a token these
        # checks skip, and "no FAIL" is then green on the pre-fix image
        # that shipped ISSUE-263.
        #
        # Asserted positively — every forge check reported `ok` — rather than as
        # "did not skip". Verified against the negative control: on an image
        # with /usr/local/lib/istota_forge removed, this reports `fail` on both.
        results, _ = _setup_and_doctor(istota_image, shape)
        # `tea` waits for a connected Gitea/Forgejo account, which no shape has.
        forge = [r for r in results if r["name"].startswith("developer.forge_binaries")
                 and r["name"] != "developer.forge_binaries.tea"]

        assert forge, "no developer.forge_binaries check ran at all"
        not_ok = [r for r in forge if r["status"] != STATUS_OK]
        assert not not_ok, (
            "the forge checks did not come back clean in the environment built "
            "to make them run: "
            + "\n".join(f"{r['name']}: {r['status']} — {r['detail']}" for r in not_ok)
        )

    @pytest.mark.parametrize("shape", sorted(ENVIRONMENTS))
    def test_every_warning_carries_a_remedy(self, istota_image, shape):
        # A WARN an operator cannot act on is a line of noise that trains them
        # to ignore the next one.
        results, _ = _setup_and_doctor(istota_image, shape)
        mute = [r for r in results if r["status"] == STATUS_WARN and not r["remedy"]]

        assert not mute, [r["name"] for r in mute]


class TestGroupBTheForgeBinaries:
    """The assertion that fails on the pre-fix image.

    `/usr/local/lib/istota_forge/gh` is a literal here. Importing the path from
    `istota` would mean the test and the bug share an oracle: the code looked in
    the wrong place, so a check derived from the code would look there too.
    """

    @pytest.mark.parametrize("binary", ["gh", "glab", "tea"])
    def test_the_binary_exists_and_is_executable(self, istota_image, binary):
        path = f"{FORGE_LIB}/{binary}"
        result = sh(istota_image, f"test -x {path} && echo PRESENT")

        assert_ok(result, f"{path} is not an executable file")
        assert "PRESENT" in result.stdout

    @pytest.mark.parametrize("binary", ["gh", "glab", "tea"])
    def test_the_binary_actually_runs(self, istota_image, binary):
        # `dpkg-deb | tar` has no pipefail under dash, so a truncated extract
        # leaves a file that exists, is executable, and is not a program.
        assert_ok(
            sh(istota_image, f"{FORGE_LIB}/{binary} --version"),
            f"{FORGE_LIB}/{binary} --version",
        )

    @pytest.mark.parametrize(
        "binary,arg",
        [("gh", "GH_VERSION"), ("glab", "GLAB_VERSION"), ("tea", "TEA_VERSION")],
    )
    def test_the_version_matches_the_pin(self, istota_image, binary, arg):
        # Marginal on its own — the Dockerfile already runs both --version calls
        # inside the build behind sha256-pinned downloads, so an image that
        # builds satisfies most of this. Kept because a version bump that edits
        # the ARG without the checksum is cheap to catch here.
        pinned = _dockerfile_arg(arg)
        out = assert_ok(
            sh(istota_image, f"{FORGE_LIB}/{binary} --version"), f"{binary} --version"
        )

        assert pinned in out, f"expected {pinned} in {out!r}"

    @pytest.mark.parametrize("binary", ["gh", "glab", "tea"])
    def test_nothing_resolves_the_binary_by_name(self, istota_image, binary):
        # Honest note: this passes trivially on an image that installs neither
        # binary, so it guards against a *future* regression — someone
        # `apt install`s gh and puts a real one on PATH, where the model's shell
        # would reach it before the per-task policy wrapper.
        #
        # The sentinel is not decoration. `docker run` against a tag that does
        # not exist returns 125 with empty stdout, and an assertion that only
        # requires stdout to be *empty* passes on a container that never
        # started. Measured: four tests in this file passed against a
        # nonexistent image before the sentinels went in.
        result = sh(istota_image, f"command -v {binary} || true; echo READY")
        found = result.stdout.replace("READY", "").strip()

        assert "READY" in result.stdout, (
            f"the container never ran\n{result.stdout}\n{result.stderr}"
        )
        assert not found, (
            f"{binary} resolves on the default PATH to {found!r}; "
            "the policy wrapper is supposed to be the only one a task can reach"
        )

    @pytest.mark.parametrize("binary", ["gh", "glab", "tea"])
    def test_the_binary_is_not_installed_as_a_package(self, istota_image, binary):
        # Same character and same limitation as the previous test: `dpkg -i`
        # would drop a real binary at /usr/bin, resolvable by name.
        #
        # One package per call, and asserted on the exit code. The first version
        # ran `dpkg-query -W gh glab 2>&1` and looked for "no packages found" in
        # the merged stream — which is present as long as *either* is missing,
        # so it passed on an image where someone had apt-installed gh. That is
        # the same vacuity as the lowercase-status bug: a filter matching for a
        # reason unrelated to the property.
        result = sh(istota_image, f"dpkg-query -W {binary}; echo EXIT=$?")

        assert "EXIT=" in result.stdout, (
            f"the container never ran\n{result.stdout}\n{result.stderr}"
        )
        assert "EXIT=0" not in result.stdout, (
            f"{binary} is installed as a Debian package; dpkg would put a real "
            f"one on PATH and the policy wrapper stops being what a task reaches"
            f"\n{result.stdout}\n{result.stderr}"
        )

    def test_every_alias_of_a_refused_tea_command_is_refused_too(self, istota_image):
        """A version bump that adds an alias to a refused group or verb would
        open it, since the policy matches the words as typed."""
        rules = {tuple(r) for r in forge_cli.build_policy("gitea")["path_rules"]}
        parents = sorted({rule[:i] for rule in rules for i in range(len(rule))})
        script = "\n".join(
            f"echo '@@ {' '.join(parent)}'; {FORGE_LIB}/tea {' '.join(parent)} --help || exit 1"
            for parent in parents
        )
        out = assert_ok(sh(istota_image, script), "tea --help")
        names = {}
        for part in out.split("@@ ")[1:]:
            path, _, text = part.partition("\n")
            names[tuple(path.split())] = _tea_commands(text)
        assert set(names) == set(parents)

        unlisted, open_aliases = set(), set()
        for rule in rules:
            for i, word in enumerate(rule):
                same = next((n for n in names[rule[:i]] if word in n), None)
                if same is None:
                    unlisted.add(rule)
                    continue
                for alias in same:
                    spelled = (*rule[:i], alias, *rule[i + 1:])
                    if not any(spelled[:n] in rules for n in range(1, len(spelled) + 1)):
                        open_aliases.add(" ".join(spelled))

        # `man` is the one hidden command. Anything else here is a help text
        # this cannot read, or a rule for a command tea does not have.
        assert unlisted == {("man",)}
        assert not open_aliases, f"not refused: {sorted(open_aliases)}"


def _tea_commands(help_text: str) -> list[list[str]]:
    """Each command under COMMANDS as its name and aliases."""
    block = help_text.split("COMMANDS:\n", 1)[1].split("OPTIONS:\n", 1)[0]
    rows = re.findall(r"^ +(\S+(?:, \S+)*)  +\S", block, re.MULTILINE)
    return [row.split(", ") for row in rows]


class TestGroupBTheRuntime:
    @pytest.mark.parametrize(
        "command",
        [
            "bwrap --version",
            "claude --version",
            "sqlite3 --version",
            "uv --version",
            "gitleaks git --help",
            "gws --version",
            "git --version",
            "tesseract --version",
            "pdftotext -v",
            "pdftoppm -v",
        ],
    )
    def test_the_tool_is_present_and_runs(self, istota_image, command):
        assert_ok(sh(istota_image, command), command)

    def test_claude_code_is_the_pinned_binary_and_runs_without_node(self, istota_image):
        # ISSUE-1521. An ELF file, since the npm package's own `claude` is a
        # link to a program too, and `--version` alone passes on either.
        result = sh(istota_image, (
            "claude --version && head -c 4 /usr/local/bin/claude | od -An -c && test ! -L /usr/local/bin/claude"
        ))
        out = assert_ok(result, "Claude Code in the image")
        assert out.split()[0] == _dockerfile_arg("CLAUDE_CODE_VERSION")
        assert "177   E   L   F" in out, out

    @pytest.mark.parametrize("tool", ["node", "npm", "npx"])
    def test_there_is_no_node_unless_the_build_asks(self, istota_image, tool):
        result = sh(istota_image, f"command -v {tool} || true; ls -d /usr/include/node /usr/lib/node_modules 2>/dev/null; "
                                  "echo READY=$ISTOTA_NODE_INSTALLED")
        assert result.stdout.strip() == "READY=0", f"{result.stdout}\n{result.stderr}"

    @pytest.mark.parametrize("script", CONSOLE_SCRIPTS)
    def test_the_console_script_resolves_on_the_default_path(self, istota_image, script):
        # This pins the purpose of the Dockerfile's `ENV PATH` line: a console
        # script resolves on the default PATH. No `uv run`, no profile, on purpose.
        #
        # `command -v` rather than `--help`: `istota-skill` is a dispatcher that
        # takes a skill name, so it exits 1 on `--help` while resolving
        # perfectly well. The question here is resolution, and conflating it
        # with an exit code makes the test fail for the wrong reason.
        result = sh(istota_image, f"command -v {script}")
        resolved = assert_ok(result, f"command -v {script}").strip()

        assert resolved == f"{VENV_BIN}/{script}", (
            f"{script} resolves to {resolved!r}, not the venv the image installs"
        )

    @pytest.mark.parametrize("script", ["istota", "istota-scheduler"])
    def test_the_console_script_handles_help(self, istota_image, script):
        # Resolution alone would pass on a dangling symlink or a script whose
        # shebang points at a python that is not there. These two take `--help`
        # and must exit 0 — the loose "not 127" form was applied to all three
        # when only `istota-skill` needs it, and would have passed an
        # import-time crash in istota-scheduler.
        assert_ok(sh(istota_image, f"{script} --help"), f"{script} --help")

    def test_the_skill_dispatcher_starts_and_prints_usage(self, istota_image):
        # `istota-skill` takes a skill name, so `--help` is not a valid
        # invocation and exits 1. What must hold is that it ran at all: a
        # dangling entry point exits 127 with nothing on stdout.
        result = sh(istota_image, "istota-skill 2>&1; echo EXIT=$?")

        assert "EXIT=127" not in result.stdout, "istota-skill did not start"
        assert "Usage: istota-skill" in result.stdout, result.stdout

    def test_the_money_cli_is_reachable_through_the_skill_dispatcher(self, istota_image):
        # There is no `money` binary; this is the entry point skill.md documents
        # and the one a task actually uses. It is here because the money extra
        # is a heavy install the image claims to make — an `istota[all]` sync
        # that quietly dropped it would surface first as a failing task.
        assert_ok(
            sh(istota_image, "istota-skill money --help"), "istota-skill money --help"
        )

    def test_the_web_build_is_present_and_not_empty(self, istota_image):
        # The web-builder stage can succeed and copy nothing; adapter-static
        # writing no index.html looks identical to a healthy build from here.
        result = sh(istota_image, f"test -s {WEB_INDEX} && wc -c < {WEB_INDEX}")

        assert_ok(result, f"{WEB_INDEX} is missing or empty")
        assert int(result.stdout.strip()) > 0

    def test_the_share_map_render_bundle_loads_where_the_daemon_looks(self, istota_image):
        # Through the daemon's own loader: ISTOTA_WEB_RENDER_DIR, the manifest,
        # and the digest it holds the file to. A missing COPY or ENV, or a
        # manifest written before the file changed, all read as no map.
        result = sh(istota_image, (
            "python -c \"from istota.browser.document_render import load_bundle; "
            "import sys; got = load_bundle('share-map'); "
            "sys.exit(0 if got and 'istotaRender' in got[0] else 1)\""
        ))
        assert_ok(result, "the share-map render bundle is missing or not the manifest's")

    def test_the_baileys_pin_is_readable_where_doctor_looks(self, istota_image):
        # whatsapp.baileys_release and the bridge's library_version arm read the
        # pin through shipped_library_version; without the manifest both skip.
        manifest = REPO / "docker" / "whatsapp-baileys" / "package.json"
        pinned = json.loads(manifest.read_text())["dependencies"]["@whiskeysockets/baileys"]
        result = sh(istota_image, (
            "python -c \"from istota.transport.whatsapp.baileys_bridge import "
            "shipped_library_version; print(shipped_library_version())\""
        ))
        assert_ok(result, "shipped_library_version() in the image")
        assert result.stdout.strip() == pinned

    @pytest.mark.parametrize("module", sorted(EXTRA_WITNESSES))
    def test_the_module_imports(self, istota_image, module):
        # The Dockerfile runs `uv sync --frozen --no-dev --extra all`, so an
        # extra that silently stopped resolving surfaces first as a failing
        # task. One import per extra rather than the two the first version had.
        extra = EXTRA_WITNESSES[module]
        assert_ok(
            sh(istota_image, f"python -c 'import {module}'"),
            f"import {module} (the [{extra}] extra)",
        )

    def test_the_vector_extension_loads(self, istota_image):
        # ISSUE-1096: `import sqlite_vec` above passed on arm64 while the
        # library inside it was 32-bit, so memory search ran BM25 only. Ask the
        # loader memory search itself uses, on a fresh connection.
        result = sh(istota_image, (
            "python -c \"import sqlite3, sys; "
            "from istota.memory.search import enable_vec_extension; "
            "conn = sqlite3.connect(':memory:'); ok = enable_vec_extension(conn); "
            "print(conn.execute('select vec_version()').fetchone()[0] if ok else 'not loaded'); "
            "sys.exit(0 if ok else 1)\""
        ))
        assert_ok(result, "enable_vec_extension() in the image")

    def test_memory_search_has_its_vector_half(self, istota_image):
        result = sh(istota_image, (
            "python -c \"from istota.memory.search import vector_search_status; "
            "print(*vector_search_status())\""
        ))
        assert_ok(result, "vector_search_status() in the image")
        assert result.stdout.split()[0] == "loaded", result.stdout

    def test_the_embedding_runtime_loads_and_prints_nothing(self, istota_image):
        # The real libraries over a file that is no model, so nothing is
        # downloaded: the load has to get as far as reading it. On stderr only
        # istota's own warning, since each memory_search call is a new process
        # whose stderr the model reads (onnxruntime warns at import on a CPU it
        # does not know, as an arm64 VM on a Mac is).
        result = sh(istota_image, (
            "cat > /tmp/probe.py <<'EOF'\n"
            "import sys\n"
            "from pathlib import Path\n"
            "from tokenizers import Tokenizer, models\n"
            "from istota.memory import search\n"
            "Tokenizer(models.WordLevel({'[UNK]': 0}, '[UNK]')).save('/tmp/tokenizer.json')\n"
            "Path('/tmp/model.onnx').write_bytes(b'not a model')\n"
            "search.local_models.fetch_model = lambda model: {\n"
            "    'tokenizer.json': Path('/tmp/tokenizer.json'),\n"
            "    'onnx/model.onnx': Path('/tmp/model.onnx'),\n"
            "}\n"
            "try:\n"
            "    search._load_model()\n"
            "except Exception as e:\n"
            "    print(type(e).__name__)\n"
            "EOF\n"
            "python /tmp/probe.py"
        ))
        assert_ok(result, "loading the embedding runtime in the image")
        assert result.stdout.strip() == "InvalidProtobuf", result.stdout
        assert result.stderr == ""

    def test_the_speech_runtime_loads_its_cpu_backend(self, istota_image):
        # Its wheel brings a Vulkan backend that needs a library the image has
        # not got; the CPU one must load without it, and say no more than that.
        result = sh(istota_image, (
            "python -c \"import av; from istota.skills.whisper import engine; "
            "print(engine.load_runtime().backend_available('cpu'))\""
        ))
        assert_ok(result, "loading transcribe-cpp in the image")
        assert result.stdout.strip() == "True", result.stdout
        (line,) = result.stderr.splitlines()
        assert line.startswith("load_backend: loaded CPU backend from "), result.stderr

    def test_a_voice_message_before_the_model_is_there(self, istota_image):
        # The daemon's own child, and an answer it can put in the prompt.
        result = sh(istota_image, (
            "touch /tmp/voice.ogg && python -c \"import json; "
            "from istota.skills.whisper.out_of_process import transcribe_audio_out_of_process as transcribe; "
            "print(json.dumps(transcribe('/tmp/voice.ogg', 'cohere-2b', deferred_dir='/tmp')))\""
        ))
        assert_ok(result, "running the transcription child in the image")
        assert json.loads(result.stdout)["reason"] == "not_downloaded", result.stdout

    @pytest.mark.parametrize(
        "module", ["torch", "transformers", "sentence_transformers", "faster_whisper", "ctranslate2"],
    )
    def test_the_torch_stack_is_not_in_the_image(self, istota_image, module):
        result = sh(istota_image, f"python -c 'import {module}'")
        assert result.returncode != 0
        assert "ModuleNotFoundError" in result.stderr, result.stderr

    def test_the_ssl_module_is_openssl_3_5_or_later(self, istota_image):
        # Python 3.12 cannot set TLS groups, so the daemon's outbound key
        # exchange is OpenSSL's default; from 3.5 that puts the hybrid
        # X25519MLKEM768 first. A base image on an older OpenSSL drops it.
        result = sh(istota_image, (
            "python -c \"import ssl; print(ssl.OPENSSL_VERSION); "
            "print(*ssl.OPENSSL_VERSION_INFO[:2])\""
        ))
        assert_ok(result, "ssl.OPENSSL_VERSION in the image")
        name, numbers = result.stdout.strip().splitlines()
        major, minor = (int(part) for part in numbers.split())
        assert name.startswith("OpenSSL "), name
        assert (major, minor) >= (3, 5), name

    @pytest.mark.parametrize("script", [ENTRYPOINT, ROOT_PHASE, ISTOTA_SECRETS])
    def test_the_shell_script_parses(self, istota_image, script):
        # `bash -n`, not `sh -n`: both files are #!/bin/bash, /bin/sh in this
        # image is dash, and dash would check the wrong grammar — giving a
        # different verdict here than the same check run on a macOS host.
        assert_ok(sh(istota_image, f"bash -n {script}"), f"bash -n {script}")

    @pytest.mark.parametrize("script", [ENTRYPOINT, ROOT_PHASE, ISTOTA_DROP, ISTOTA_SECRETS])
    def test_the_shell_script_is_executable(self, istota_image, script):
        assert_ok(sh(istota_image, f"test -x {script}"), f"{script} is not executable")


@parity.witness(5)
class TestTheDropToTheDaemonsUser:
    """The image half of row 5: a fixed uid, and the one drop every path takes.

    `istota-drop` is what the root phase ends with and what the healthcheck and
    every `docker exec` go through. Run here as the plain `docker run` root it
    would be handed, it has to come out as uid 10001 with every capability set
    empty, including the bounding set, which `--user 10001:10001` alone leaves
    full (Stage 1 measured it).
    """

    def test_the_istota_user_is_10001(self, istota_image):
        out = assert_ok(sh(istota_image, "id istota"), "id istota")

        assert "uid=10001(istota)" in out and "gid=10001(istota)" in out, out

    def test_the_drop_leaves_uid_10001_and_no_capabilities(self, istota_image):
        out = assert_ok(
            run_in(istota_image, ["cat", "/proc/self/status"], entrypoint=ISTOTA_DROP),
            "istota-drop cat /proc/self/status",
        )
        status = dict(
            (name.strip(), value.strip())
            for name, _, value in (line.partition(":") for line in out.splitlines())
        )

        assert status["Uid"].split() == ["10001"] * 4, status["Uid"]
        for capset in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
            assert status[capset] == "0000000000000000", f"{capset}={status[capset]}"

    def test_the_image_starts_in_the_root_phase_with_no_user_line(self, istota_image):
        inspected = subprocess.run(
            ["docker", "image", "inspect", "--format",
             "{{json .Config.User}} {{json .Config.Entrypoint}}", istota_image.tag],
            capture_output=True, text=True, timeout=60,
        )
        assert inspected.returncode == 0, inspected.stderr
        user, entrypoint = inspected.stdout.split(" ", 1)

        assert json.loads(user) == ""
        assert json.loads(entrypoint) == [ROOT_PHASE, ENTRYPOINT]

    def test_uv_run_does_not_try_to_sync_the_read_only_venv(self, istota_image):
        # The root filesystem is read-only in the run contract. Without
        # UV_NO_SYNC an incidental `uv run` tries to install the dev group.
        assert_ok(
            sh(istota_image, "env | grep -x UV_NO_SYNC=1"),
            "UV_NO_SYNC in the image environment",
        )


class TestGroupCTheWrittenConfig:
    """`istota setup` runs in the container and writes a loadable config.

    The path assertions are an explicit short list, not a sweep. An earlier
    draft said "every filesystem path the resulting Config names either exists
    or is created on demand", which has no oracle: Config names a couple of
    dozen paths, almost none exist in a volume-less container, and "created on
    demand" becomes a hand-maintained allowlist unlinked from the code that
    creates them. A path field added later would then land in neither list and
    be silently unchecked, while the test kept passing over a shrinking
    fraction. Adding one here is a deliberate edit.

    The spec named four: both forge paths, the `claude` binary, and
    `web/build/index.html`. Only three of those are reachable this way, and the
    difference is worth recording rather than quietly dropping. The forge pair
    is genuinely config-named. The static dir is not a config field but is
    resolved by `resolve_static_dir()`, which is what the web service calls, so
    it is asserted through that. The `claude` binary is neither — `check_model_cli`
    resolves it with `shutil.which("claude")` to match `ClaudeCodeBrain`'s own
    spawn, so there is no config value to read and Group B's `claude --version`
    is the whole of that coverage.
    """

    @pytest.mark.parametrize("shape", sorted(ENVIRONMENTS))
    def test_setup_writes_the_files(self, istota_image, shape):
        script, env = _then(
            shape,
            f"test -s {SETUP_CONFIG} && test -s {SETUP_DATA_DIR}/.secret_key"
            f" && grep -qx testuser {SETUP_DATA_DIR}/config/admins",
        )

        assert_ok(sh(istota_image, script, env=env), f"istota setup under {shape}")

    def test_the_image_selects_the_container_half(self, istota_image):
        """`ISTOTA_SETUP_SHAPE=container` in the image is what makes a bare
        `istota setup` write the container's config rather than a standalone
        install's under the root user's home."""
        assert_ok(
            sh(istota_image, "env | grep -x ISTOTA_SETUP_SHAPE=container"),
            "ISTOTA_SETUP_SHAPE in the image environment",
        )

    @pytest.mark.parametrize("shape", sorted(ENVIRONMENTS))
    def test_load_config_accepts_the_result(self, istota_image, shape):
        # load_config takes a Path, not a str — it calls `.exists()` on it.
        script, env = _then(
            shape,
            "python -c 'from pathlib import Path; from istota.config import load_config; "
            f'c = load_config(Path("{SETUP_CONFIG}")); print(sorted(c.users))\'',
        )
        result = sh(istota_image, script, env=env)

        assert_ok(result, f"load_config on the config setup wrote under {shape}")
        assert "testuser" in result.stdout

    def test_the_forge_paths_the_config_names_exist(self, istota_image):
        """Where ISSUE-263 lived — and the raw value, not just the resolved one.

        `resolve_real_bin` rewrites the *code default* `/usr/local/bin/gh` to
        the shipped path (`src/istota/sandbox/forge_bin.py`), which is deliberate and is
        what `30bb7c83` added for upgraded containers. It also means an
        assertion that only checks the resolver's output is blind to exactly one
        value: `/usr/local/bin/gh`, which is the value ISSUE-263 shipped.
        Measured — a control image whose config named that path passed the
        whole tier.

        So both are asserted. The raw path is what the config actually says; the
        resolved path is what a task actually execs.
        """
        script, env = _then(
            "developer-with-token",
            "python -c 'from pathlib import Path; from istota.config import load_config; "
            "from istota.sandbox.forge_bin import resolve_real_bin; "
            f'c = load_config(Path("{SETUP_CONFIG}")).developer; '
            'print(c.gh_bin_path, resolve_real_bin(c.gh_bin_path, "gh")); '
            'print(c.glab_bin_path, resolve_real_bin(c.glab_bin_path, "glab"))\'',
        )
        result = sh(istota_image, script, env=env)
        assert_ok(result, "resolving the configured forge paths")

        lines = result.stdout.split()
        assert len(lines) == 4, result.stdout
        for raw, resolved in ((lines[0], lines[1]), (lines[2], lines[3])):
            assert_ok(
                sh(istota_image, f"test -x {raw}"),
                f"the path the config names, {raw}, is not an executable. This is "
                f"the ISSUE-263 shape: resolution would rescue it to {resolved}, "
                "but the config is still naming something that is not there",
            )
            assert_ok(sh(istota_image, f"test -x {resolved}"), f"resolved path {resolved}")

    def test_the_web_root_the_daemon_would_serve_exists(self, istota_image):
        # Resolved by `resolve_static_dir()` — the same call the web service
        # makes — rather than against the literal Group B already checks. A
        # packaged layout that moved the build output would leave the literal
        # green and 404 the whole UI.
        script = (
            "python -c 'from istota.webui.static_dir import resolve_static_dir; "
            "print(resolve_static_dir())'"
        )
        resolved = assert_ok(
            sh(istota_image, script), "resolving the web static dir"
        ).strip()

        assert resolved, "resolve_static_dir() returned nothing"
        assert_ok(
            sh(istota_image, f"test -s {resolved}/index.html"),
            f"{resolved}/index.html, as resolve_static_dir() names it",
        )
