"""Release tags are signed, and the release workflow builds the images as a check.

`host/istota-stack update` refuses any tag that is not SSH-signed by the key in
`/srv/app/istota/allowed_signers` (parity row 13), so `scripts/release.sh` must make
exactly that kind of tag, and the release workflow must build each image on each
architecture without pushing anything anywhere.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests import test_istota_stack as stack_tests
from tests.support import rotation

fx = stack_tests.fx

REPO = Path(__file__).resolve().parent.parent
# What the Mac's istota-stack takes from a release, with a digest in its tag.
MAC_FILES = tuple(re.findall(
    r'^MAC_FILES="([^"\n]+)"$', (REPO / "host" / "mac" / "istota-stack").read_text(), re.M)[0].split())
RELEASE_SH = (REPO / "scripts" / "release.sh").read_text()
WORKFLOW = yaml.safe_load((REPO / ".github" / "workflows" / "release.yml").read_text())


def test_the_tag_is_signed_not_merely_annotated():
    tags = re.findall(r"^git tag .*$", RELEASE_SH, re.M)
    assert tags and all(" -s " in f"{line} " for line in tags), tags
    assert not any(" -a " in f"{line} " for line in tags)


def test_it_refuses_to_cut_without_an_ssh_signing_key():
    guard = RELEASE_SH.index('git config gpg.format')
    assert guard < RELEASE_SH.index("git tag -s")
    assert '!= "ssh"' in RELEASE_SH[guard:guard + 200]


def test_the_workflow_builds_every_image_on_both_architectures():
    job = WORKFLOW["jobs"]["build-images"]
    arches = {entry["arch"] for entry in job["strategy"]["matrix"]["include"]}
    assert arches == {"amd64", "arm64"}
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    for context in ("docker/istota/Dockerfile", "docker/devbox", "docker/whatsapp-baileys", "docker/browser"):
        assert context in runs, context


def test_nothing_is_pushed_or_logged_into():
    text = (REPO / ".github" / "workflows" / "release.yml").read_text()
    assert "docker push" not in text
    assert "push: true" not in text
    assert "docker/login-action" not in text and "docker login" not in text
    assert "cosign" not in text


def test_no_expression_is_interpolated_into_a_script():
    """`${{ inputs.tag }}` inside `run:` is pasted into the shell text before
    it runs, so whoever dispatches the workflow chooses a command. Every
    expression reaches a script through `env:` instead."""
    scripts = [
        step["run"]
        for job in WORKFLOW["jobs"].values()
        for step in job.get("steps", [])
        if "run" in step
    ]
    assert scripts
    offenders = [script.splitlines()[0] for script in scripts if "${{" in script]
    assert offenders == [], offenders


def test_a_tag_it_signs_verifies_with_an_install_flags(tmp_path):
    """Sign a tag with the shipped lines and check it as `host/istota-stack` does.

    The notes come out of `$(...)` with no trailing newline, and git appends the
    signature straight after the message; 0.44.0 was cut with the signature
    glued to its last bullet, which `git verify-tag` cannot find.
    """
    if not shutil.which("ssh-keygen"):
        pytest.skip("ssh-keygen not installed")
    block = re.search(r'^TITLE="Release \$TAG"\n.*?\nfi\n', RELEASE_SH, re.M | re.S)
    assert block, "the tag-signing block in scripts/release.sh has moved"

    key = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    pub = key.with_suffix(".pub").read_text().split()
    signers = tmp_path / "allowed_signers"
    signers.write_text(f"release {pub[0]} {pub[1]}\n")

    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True)

    git("init", "-q")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x")
    git("config", "user.name", "t")
    git("config", "user.email", "t@example.invalid")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", str(key))

    script = ('TAG=v9.9.9\nCODENAME="Dumbo octopus"\nNOTES="### Fixed\n\n- A last bullet."\n'
              "MAC_DIGESTS=$'istota-mac-sha256 0 a\\nistota-mac-sha256 1 b\\n'\n") + block.group(0)
    r = subprocess.run(["bash", "-c", script], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

    body = git("cat-file", "tag", "v9.9.9").stdout
    assert "\n- A last bullet.\n\nistota-mac-sha256 0 a\nistota-mac-sha256 1 b\n-----BEGIN SSH SIGNATURE-----\n" in body
    assert body.splitlines()[5] == "Release v9.9.9 (Dumbo octopus)"
    verified = git(
        "-c", "gpg.format=ssh",
        "-c", f"gpg.ssh.allowedSignersFile={signers}",
        "-c", "gpg.openpgp.program=false",
        "-c", "gpg.x509.program=false",
        "verify-tag", "v9.9.9",
    )
    assert verified.returncode == 0, verified.stderr


needs_ssh_keygen = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed")


def _stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


class TestReleaseShVerifiesBeforeItPushes:
    """`scripts/release.sh` run whole in a scratch repository whose `origin`
    is a local bare one. A tag that does not verify against
    `host/release-signing-key.pub` in the tagged commit would be refused by
    every install, so it is not pushed."""

    def _cut(self, tmp_path: Path, *, sign_with: Path, tree_key: Path, previous_key: Path | None = None,
             record: str = "", options: tuple[str, ...] = ()) -> tuple[subprocess.CompletedProcess, Path, dict]:
        """With `previous_key`, the release before (v9.9.8) carries that key
        and a later commit moves host/release-signing-key.pub to `tree_key`;
        `record` is how the rotation record goes with it: "committed",
        "untracked" or "" for none."""
        bindir = tmp_path / "bin"
        bindir.mkdir()
        # `uv lock` reconciles a real pyproject; this one has nothing to lock.
        _stub(bindir, "uv", "exit 0\n")
        (tmp_path / "home").mkdir()
        env = {
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "HOME": str(tmp_path / "home"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "LANG": "C.UTF-8",
            "ISTOTA_PUBLIC_REPO_URL": str(tmp_path / "origin.git"),
        }
        origin = tmp_path / "origin.git"
        work = tmp_path / "work"

        def git(*args: str) -> None:
            result = subprocess.run(["git", *args], cwd=work, env=env, capture_output=True, text=True)
            assert result.returncode == 0, result.stderr

        subprocess.run(["git", "init", "-q", "--bare", str(origin)], env=env, check=True)
        work.mkdir()
        git("init", "-q", "-b", "main")
        (work / "scripts").mkdir()
        for name in ("release.sh", "push-release.sh"):
            shutil.copy(REPO / "scripts" / name, work / "scripts" / name)
        (work / "host").mkdir()
        shutil.copy(REPO / "host" / "istota-stack", work / "host" / "istota-stack")
        for rel in MAC_FILES:
            (work / rel).parent.mkdir(exist_ok=True)
            shutil.copy(REPO / rel, work / rel)
        (work / "host" / "release-signing-key.pub").write_text(rotation.pub(previous_key or tree_key) + "\n")
        (work / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "9.9.8"\n')
        (work / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- A fix.\n\n"
            "[Unreleased]: https://example.invalid/compare/v9.9.8...main\n"
        )
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid"),
                           ("gpg.format", "ssh"), ("user.signingkey", str(sign_with))):
            git("config", key, value)
        git("add", "-A")
        git("commit", "-q", "-m", "start")
        if previous_key is not None:
            git("tag", "-a", "v9.9.8", "-m", "release v9.9.8")
            (work / "host" / "release-signing-key.pub").write_text(rotation.pub(tree_key) + "\n")
            if record:
                rotation.write_record(work / "host" / "release-keys", 1, previous_key, tree_key)
            git("add", "host/release-signing-key.pub")
            if record == "committed":
                git("add", "host/release-keys")
            git("commit", "-q", "-m", "rotate")
        git("remote", "add", "origin", str(origin))
        git("push", "-q", "-u", "origin", "main")
        result = subprocess.run(
            ["bash", "scripts/release.sh", "9.9.9", "--no-announcement", "--skip-catalog-check", "--skip-advisory-check",
             *options],
            cwd=work, env=env, capture_output=True, text=True, timeout=120,
        )
        return result, origin, env

    @staticmethod
    def _origin(origin: Path, env: dict, *args: str) -> list[str]:
        return subprocess.run(["git", "--git-dir", str(origin), *args],
                              env=env, capture_output=True, text=True, check=True).stdout.split("\n")

    @needs_ssh_keygen
    def test_a_tag_signed_by_the_trees_key_is_pushed(self, tmp_path):
        key = rotation.keygen(tmp_path / "release_key")
        result, origin, env = self._cut(tmp_path, sign_with=key, tree_key=key)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._origin(origin, env, "tag", "--list") == ["v9.9.9", ""]

    @needs_ssh_keygen
    def test_check_signs_nothing_and_writes_nothing(self, tmp_path):
        key = rotation.keygen(tmp_path / "release_key")
        result, origin, env = self._cut(tmp_path, sign_with=key, tree_key=key, options=("--check",))
        assert result.returncode == 0, result.stdout + result.stderr
        git = ["git", "-C", str(tmp_path / "work")]
        for args, expected in ((["log", "-1", "--format=%s"], "start\n"), (["tag", "--list"], ""),
                               (["status", "--porcelain"], "")):
            assert subprocess.run([*git, *args], env=env, capture_output=True, text=True).stdout == expected, args

    @needs_ssh_keygen
    def test_check_refuses_a_key_that_is_not_the_trees(self, tmp_path):
        result, _, _ = self._cut(tmp_path, sign_with=rotation.keygen(tmp_path / "other"),
                                 tree_key=rotation.keygen(tmp_path / "release_key"), options=("--check",))
        assert result.returncode == 1 and "host/release-signing-key.pub" in result.stderr, result.stderr

    @needs_ssh_keygen
    def test_a_cut_that_is_not_pushed_is_published_by_push_release(self, tmp_path):
        """origin pushes to two addresses, and the second is not there at first."""
        key = rotation.keygen(tmp_path / "release_key")
        result, origin, env = self._cut(tmp_path, sign_with=key, tree_key=key, options=("--no-push",))
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._origin(origin, env, "tag", "--list") == [""]
        work, mirror = tmp_path / "work", tmp_path / "mirror.git"
        for url in (origin, mirror):
            subprocess.run(["git", "remote", "set-url", "--push", "--add", "origin", str(url)], cwd=work, env=env, check=True)

        def push() -> subprocess.CompletedProcess:
            return subprocess.run(["bash", "scripts/push-release.sh", "v9.9.9"], cwd=work, env=env,
                                  capture_output=True, text=True, timeout=120)
        assert push().returncode != 0
        subprocess.run(["git", "init", "-q", "--bare", str(mirror)], env=env, check=True)
        for _ in range(2):
            result = push()
            assert result.returncode == 0, result.stdout + result.stderr
        for remote in (origin, mirror):
            assert self._origin(remote, env, "tag", "--list") == ["v9.9.9", ""]

    @needs_ssh_keygen
    def test_a_release_the_public_repository_does_not_get_is_reported(self, tmp_path):
        """origin's forge mirrors to the repository installs read, after the push."""
        key = rotation.keygen(tmp_path / "release_key")
        result, origin, env = self._cut(tmp_path, sign_with=key, tree_key=key, options=("--no-push",))
        assert result.returncode == 0, result.stdout + result.stderr
        public = tmp_path / "public.git"
        subprocess.run(["git", "init", "-q", "--bare", str(public)], env=env, check=True)
        env = {**env, "ISTOTA_PUBLIC_REPO_URL": str(public), "ISTOTA_PUBLIC_REPO_WAIT": "0"}

        def push() -> subprocess.CompletedProcess:
            return subprocess.run(["bash", "scripts/push-release.sh", "v9.9.9"], cwd=tmp_path / "work", env=env,
                                  capture_output=True, text=True, timeout=120)
        result = push()
        assert result.returncode == 1 and str(public) in result.stderr, result.stdout + result.stderr
        assert self._origin(origin, env, "tag", "--list") == ["v9.9.9", ""]
        subprocess.run(["git", "--git-dir", str(origin), "push", "-q", str(public), "v9.9.9"], env=env, check=True)
        result = push()
        assert result.returncode == 0, result.stdout + result.stderr

    @needs_ssh_keygen
    def test_the_tag_carries_the_digest_of_each_file_a_mac_takes(self, tmp_path):
        """Checked by the Mac CLI's own function, on the tag as pushed."""
        key = rotation.keygen(tmp_path / "release_key")
        result, origin, env = self._cut(tmp_path, sign_with=key, tree_key=key)
        assert result.returncode == 0, result.stdout + result.stderr
        body = "\n".join(self._origin(origin, env, "cat-file", "tag", "v9.9.9"))
        digests = dict(re.findall(r"^istota-mac-sha256 ([0-9a-f]{64}) (\S+)$", body, re.M))
        assert sorted(digests.values()) == sorted(MAC_FILES)
        for digest, name in digests.items():
            assert digest == hashlib.sha256((REPO / name).read_bytes()).hexdigest(), name

        (tmp_path / "tag").write_text(body)
        script = (REPO / "host" / "mac" / "istota-stack").read_text()
        function = script[script.index("\nverify_release_tag_object() {"):]
        function = function[:function.index("\n}\n") + 3]
        check = f"verifying_release_key() {{ printf '%s\\n' '{rotation.pub(key)}'; }}\n{function}\n"
        for tag, code in (("v9.9.9", 0), ("v9.9.8", 1)):
            verified = subprocess.run(["bash", "-c", check + f'verify_release_tag_object {tag} "$1"', "_",
                                       str(tmp_path / "tag")], env=env, capture_output=True, text=True)
            assert verified.returncode == code, (tag, verified.stderr)

    @needs_ssh_keygen
    def test_a_tag_signed_by_another_key_is_not_pushed(self, tmp_path):
        key = rotation.keygen(tmp_path / "release_key")
        other = rotation.keygen(tmp_path / "other_key")
        result, origin, env = self._cut(tmp_path, sign_with=other, tree_key=key)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "host/release-signing-key.pub" in result.stderr
        assert "not pushing" in result.stderr
        assert self._origin(origin, env, "tag", "--list") == [""]
        assert self._origin(origin, env, "log", "--format=%s", "main")[0] == "start"

    @needs_ssh_keygen
    def test_a_new_key_with_no_rotation_record_is_not_pushed(self, tmp_path):
        """The tag verifies against the tagged .pub, but no record in the
        tagged tree leads there from the previous release's key, so every
        install would refuse it."""
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        result, origin, env = self._cut(tmp_path, sign_with=b, tree_key=b, previous_key=a)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "v9.9.8" in result.stderr and "host/release-keys" in result.stderr
        assert "not pushing" in result.stderr
        assert self._origin(origin, env, "tag", "--list") == [""]

    @needs_ssh_keygen
    def test_a_new_key_with_its_rotation_record_is_pushed(self, tmp_path):
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        result, origin, env = self._cut(tmp_path, sign_with=b, tree_key=b, previous_key=a, record="committed")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._origin(origin, env, "tag", "--list") == ["v9.9.8", "v9.9.9", ""]

    @needs_ssh_keygen
    def test_an_untracked_rotation_record_is_refused_before_anything_is_committed(self, tmp_path):
        a = rotation.keygen(tmp_path / "key_a")
        b = rotation.keygen(tmp_path / "key_b")
        result, origin, env = self._cut(tmp_path, sign_with=b, tree_key=b, previous_key=a, record="untracked")
        assert result.returncode != 0, result.stdout + result.stderr
        assert "host/release-keys" in result.stderr
        log = subprocess.run(["git", "-C", str(tmp_path / "work"), "log", "-1", "--format=%s"],
                             env=env, capture_output=True, text=True, check=True).stdout.strip()
        assert log == "rotate"
        assert self._origin(origin, env, "tag", "--list") == [""]


ROTATE =REPO / "scripts" / "rotate-release-key.sh"
# The five copies of host/release-signing-key.pub a rotation rewrites, and the
# two that carry SUPERSEDED_SIGNING_KEYS.
KEY_COPIES = (
    "install.sh", "host/mac/istota-stack", "host/cloud-init.yaml",
    "ansible/defaults/main.yml", "docs/reference/release-signing.md",
)
SUPERSEDED_LISTS = ("install.sh", "host/mac/istota-stack")


@pytest.fixture(scope="module")
def rsa_key(tmp_path_factory) -> Path:
    """One RSA-4096 key per module: keygen at that size takes seconds. Its
    comment is not the project's, which a rotation replaces."""
    path = tmp_path_factory.mktemp("rsa") / "rsa_key"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "rsa", "-b", "4096", "-N", "", "-C", "someone@example.invalid", "-f", str(path)],
        check=True, capture_output=True,
    )
    return path


def _rotation_tree(tmp_path: Path, key: Path) -> Path:
    """The files a rotation reads and rewrites, copied out of the repository
    with the project's key replaced by `key`'s, and the script beside them."""
    tree = tmp_path / "tree"
    project = (REPO / "host" / "release-signing-key.pub").read_text().strip()
    for rel in (*KEY_COPIES, "host/release-signing-key.pub"):
        text = (REPO / rel).read_text()
        assert text.count(project) == 1, rel
        dest = tree / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text.replace(project, rotation.pub(key)))
    (tree / "scripts").mkdir()
    shutil.copy(ROTATE, tree / "scripts" / ROTATE.name)
    return tree


def _rotate(tree: Path, from_key: str, to_key: str) -> subprocess.CompletedProcess:
    # No SSH_AUTH_SOCK: a key reaches the script as a file, never through the
    # developer's own agent.
    env = {"PATH": os.environ["PATH"], "HOME": str(tree.parent), "LANG": "C.UTF-8"}
    return subprocess.run(
        ["bash", str(tree / "scripts" / ROTATE.name), "--from-key", from_key, "--to-key", to_key],
        cwd=tree, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
    )


def _snapshot(tree: Path) -> dict[str, bytes]:
    return {str(p.relative_to(tree)): p.read_bytes() for p in sorted(tree.rglob("*")) if p.is_file()}


def _superseded(tree: Path, rel: str) -> str:
    (value,) = re.findall(r"^SUPERSEDED_SIGNING_KEYS='([^'\n]*)'$", (tree / rel).read_text(), re.MULTILINE)
    return value


def _released_line(key: Path) -> str:
    kind, blob = rotation.pub(key).split()[:2]
    return f"{kind} {blob} istota-releases"


@needs_ssh_keygen
class TestRotateReleaseKey:
    def test_a_rotation_rewrites_every_copy_and_an_install_follows_it(self, fx, rsa_key):
        """A to B, B RSA-4096: the record, the key and its five copies, both
        superseded lists; then the real `istota-stack update` of a B-signed
        tag carrying the records, on an install trusting A."""
        a, b = fx.release_key, rsa_key
        tree = _rotation_tree(fx.root, a)
        result = _rotate(tree, str(a), str(b))
        assert result.returncode == 0, result.stdout + result.stderr

        new = _released_line(b)
        assert rotation.line_fp(new) in result.stdout
        assert (tree / "host" / "release-signing-key.pub").read_text() == new + "\n"
        for rel in KEY_COPIES:
            text = (tree / rel).read_text()
            assert text.count(new) == 1, rel
            assert rotation.pub(a) not in text, rel
        froms, head = rotation.chain(tree / "host" / "release-keys", rotation.pub(a))
        assert froms == [rotation.fp(a)] and head == new
        for rel in SUPERSEDED_LISTS:
            assert _superseded(tree, rel) == rotation.fp(a), rel
        assert sorted(p.name for p in (tree / "host" / "release-keys").iterdir()) == [
            "0001.rotation", "0001.rotation.from.sig", "0001.rotation.to.sig",
        ]

        shutil.copytree(tree / "host" / "release-keys", fx.origin / "host" / "release-keys")
        stack_tests._git(fx.origin, "add", "-A", "host/release-keys", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=b)
        update = fx.run("update", "v1")
        assert update.returncode == 0, update.stdout + update.stderr
        assert (fx.stack / "allowed_signers").read_text() == f'releases namespaces="git,istota-images" {new}\n'
        assert f"release key rotated: {rotation.fp(a)} -> {rotation.line_fp(new)} (record 1)" in update.stderr

    def test_a_second_rotation_continues_the_chain(self, tmp_path):
        a = rotation.keygen(tmp_path / "a")
        b = rotation.keygen(tmp_path / "b")
        c = rotation.keygen(tmp_path / "c")
        tree = _rotation_tree(tmp_path, a)
        first = _rotate(tree, str(a), str(b))
        assert first.returncode == 0, first.stdout + first.stderr
        # The agent form: the outgoing key named by its public half.
        second = _rotate(tree, str(b.with_suffix(".pub")), str(c))
        assert second.returncode == 0, second.stdout + second.stderr
        froms, head = rotation.chain(tree / "host" / "release-keys", rotation.pub(a))
        assert froms == [rotation.fp(a), rotation.fp(b)] and head == _released_line(c)
        for rel in SUPERSEDED_LISTS:
            assert _superseded(tree, rel) == f"{rotation.fp(a)} {rotation.fp(b)}", rel
        assert (tree / "host" / "release-signing-key.pub").read_text() == _released_line(c) + "\n"

    def test_it_refuses_an_outgoing_key_that_is_not_the_current_one(self, tmp_path):
        a = rotation.keygen(tmp_path / "a")
        b = rotation.keygen(tmp_path / "b")
        stranger = rotation.keygen(tmp_path / "stranger")
        tree = _rotation_tree(tmp_path, a)
        before = _snapshot(tree)
        result = _rotate(tree, str(stranger), str(b))
        assert result.returncode != 0
        assert "host/release-signing-key.pub" in result.stderr
        assert _snapshot(tree) == before

    def test_it_writes_nothing_when_the_incoming_key_cannot_sign(self, tmp_path):
        """No private half and no agent: the proof the new key is held fails."""
        a = rotation.keygen(tmp_path / "a")
        b = rotation.keygen(tmp_path / "b")
        b.unlink()
        tree = _rotation_tree(tmp_path, a)
        before = _snapshot(tree)
        result = _rotate(tree, str(a), str(b.with_suffix(".pub")))
        assert result.returncode != 0
        assert _snapshot(tree) == before

    def test_it_refuses_a_rotation_to_the_same_key(self, tmp_path):
        a = rotation.keygen(tmp_path / "a")
        tree = _rotation_tree(tmp_path, a)
        before = _snapshot(tree)
        result = _rotate(tree, str(a), str(a.with_suffix(".pub")))
        assert result.returncode != 0
        assert _snapshot(tree) == before
