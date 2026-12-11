"""`istota-stack update` follows a signed release key rotation (the release key rotation spec).

A release carries `host/release-keys/NNNN.rotation` records: the outgoing key
names its successor, and both keys sign the record in the
`istota-key-rotation` namespace. `update` walks the records in the tag's own
tree from the key `allowed_signers` holds, verifies the tag against the key the
walk reached, and only then adopts it: `host.env` first, the history file
second, `allowed_signers` last. A record not signed by the key the install
holds changes nothing, a stopped walk is not itself a refusal, and every
refusal leaves the three files byte for byte as they were.

Keys and signed tags are real (`ssh-keygen`, `git tag -s` with
`gpg.format=ssh`); the repository, the stack directory and the docker stub are
`tests/test_istota_stack.py`'s. One key in each rotation is RSA-4096, the
interim key the spec moves to, so its path runs end to end.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests import test_istota_stack as stack_tests
from tests import test_istota_stack_images as images_tests

fx = stack_tests.fx
Fixture = stack_tests.Fixture
_git = stack_tests._git

pytestmark = pytest.mark.skipif(
    shutil.which("ssh-keygen") is None or shutil.which("git") is None,
    reason="needs ssh-keygen and git",
)

NAMESPACE = "istota-key-rotation"
FILES = ("allowed_signers", "host.env", "release-key-history")
STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"


@pytest.fixture(scope="module")
def rsa_key(tmp_path_factory) -> Path:
    """One RSA-4096 key per module: keygen at that size takes seconds."""
    path = tmp_path_factory.mktemp("rsa") / "rsa_key"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "rsa", "-b", "4096", "-N", "", "-C", "istota-releases", "-f", str(path)],
        check=True, capture_output=True,
    )
    return path


def _pub(key: Path) -> str:
    return key.with_suffix(".pub").read_text().strip()


def _fp(key: Path) -> str:
    out = subprocess.run(
        ["ssh-keygen", "-l", "-E", "sha256", "-f", str(key.with_suffix(".pub"))],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.split()[1]


def _sign(path: Path, key: Path, target: Path) -> None:
    sig = path.with_name(path.name + ".sig")
    sig.unlink(missing_ok=True)
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", NAMESPACE, str(path)],
        check=True, capture_output=True,
    )
    sig.rename(target)


def _record(
    fx: Fixture, seq: int, from_key: Path, to_key: Path, *, text: str | None = None,
    sign_from: Path | None = None, sign_to: Path | None = None, unsigned: tuple[str, ...] = (),
) -> Path:
    """Stage NNNN.rotation and its two signatures in origin's next commit."""
    directory = fx.origin / "host" / "release-keys"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{seq:04d}.rotation"
    record = directory / name
    record.write_text(
        text if text is not None
        else f"istota-release-key-rotation 1\nsequence {seq}\nfrom {_fp(from_key)}\nto {_pub(to_key)}\n"
    )
    for which, key in (("from", sign_from or from_key), ("to", sign_to or to_key)):
        if which not in unsigned:
            _sign(record, key, directory / f"{name}.{which}.sig")
    _git(fx.origin, "add", "-A", "host/release-keys", env=fx.env)
    return record


def _release(fx: Fixture, tag: str, key: Path) -> None:
    fx.commit(tag)
    fx.tag(tag, key=key)


def _state(fx: Fixture) -> tuple[bytes | None, ...]:
    return tuple(
        (fx.stack / name).read_bytes() if (fx.stack / name).exists() else None
        for name in FILES
    )


def _signers_line(key: Path) -> str:
    return f'releases namespaces="git,istota-images" {_pub(key)}\n'


def _history(fx: Fixture) -> list[str]:
    path = fx.stack / "release-key-history"
    return path.read_text().splitlines() if path.exists() else []


def _assert_rotated_to(fx: Fixture, key: Path) -> None:
    assert (fx.stack / "allowed_signers").read_text() == _signers_line(key)
    host_env = (fx.stack / "host.env").read_text().splitlines()
    assert f"RELEASE_SIGNING_KEY={_pub(key)}" in host_env
    assert "INGRESS=local" in host_env and "CLAUDE_CODE_VERSION=2.1.296" in host_env


class TestARotationIsFollowed:
    def test_an_install_on_the_old_key_moves_to_the_new_one(self, fx, rsa_key):
        a, b = fx.release_key, rsa_key
        _record(fx, 1, a, b)
        _release(fx, "v1", b)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, b)
        [line] = _history(fx)
        assert re.fullmatch(rf"1 {re.escape(_fp(a))} {re.escape(_fp(b))} {STAMP} rotation", line), line
        assert f"release key rotated: {_fp(a)} -> {_fp(b)} (record 1)" in result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert fx.head() == _git(fx.origin, "rev-parse", "v1^{commit}", env=fx.env)

    def test_two_rotations_are_followed_in_one_update(self, fx, rsa_key):
        a, b, c = fx.release_key, rsa_key, fx.other_key
        _record(fx, 1, a, b)
        _record(fx, 2, b, c)
        _release(fx, "v1", c)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, c)
        first, second = _history(fx)
        assert first.startswith(f"1 {_fp(a)} {_fp(b)} ") and first.endswith(" rotation")
        assert second.startswith(f"2 {_fp(b)} {_fp(c)} ") and second.endswith(" rotation")

    def test_a_record_for_another_key_is_skipped(self, fx, tmp_path):
        """A fork's chain, or one this install is not on: the tag verifies
        against the key the install already holds."""
        stranger = stack_tests._keygen(tmp_path / "stranger")
        _record(fx, 1, fx.other_key, stranger)
        _release(fx, "v1", fx.release_key)
        before = _state(fx)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _state(fx) == before
        assert "ISTOTA_TAG=v1\n" in fx.env_text()

    def test_an_install_already_on_the_new_key_changes_nothing(self, fx, rsa_key):
        """A new VM from a backup whose host.env says B, with no history."""
        (fx.stack / "allowed_signers").write_text(_signers_line(rsa_key))
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        before = _state(fx)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _state(fx) == before

    def test_an_adopted_record_is_not_followed_again(self, fx, rsa_key):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        assert fx.run("update", "v1").returncode == 0
        after_first = _state(fx)
        _release(fx, "v2", rsa_key)
        result = fx.run("update", "v2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _state(fx) == after_first
        assert "ISTOTA_TAG=v2\n" in fx.env_text()

    def test_the_records_come_from_a_bundle(self, fx, rsa_key):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        bundle = fx.root / "istota-v1.bundle"
        _git(fx.origin, "bundle", "create", str(bundle), "refs/tags/v1", env=fx.env)
        _git(fx.src, "remote", "set-url", "origin", str(fx.root / "no-such-origin"), env=fx.env)
        result = fx.run("update", "v1", "--bundle", str(bundle))
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, rsa_key)


def _assert_refused(fx: Fixture, result, before: tuple, env_before: str, head_before: str) -> None:
    assert result.returncode == 65, result.stdout + result.stderr
    assert _state(fx) == before, "a refused update changed allowed_signers, host.env or the history"
    assert fx.env_text() == env_before
    assert fx.head() == head_before
    assert [c for c in fx.docker_calls() if " build" in c or " up " in f"{c} "] == []


class TestARefusedRotationChangesNothing:
    @pytest.fixture
    def before(self, fx):
        return _state(fx), fx.env_text(), fx.head()

    def test_a_missing_to_signature(self, fx, rsa_key, before):
        _record(fx, 1, fx.release_key, rsa_key, unsigned=("to",))
        _release(fx, "v1", rsa_key)
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *before)
        assert "0001.rotation.to.sig" in result.stderr, "the walk's stop reason was not printed"

    def test_a_from_signature_by_another_key(self, fx, rsa_key, before):
        _record(fx, 1, fx.release_key, rsa_key, sign_from=fx.other_key)
        _release(fx, "v1", rsa_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_a_to_signature_by_another_key(self, fx, rsa_key, before):
        _record(fx, 1, fx.release_key, rsa_key, sign_to=fx.other_key)
        _release(fx, "v1", rsa_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_a_to_line_with_options(self, fx, rsa_key, before):
        text = (f"istota-release-key-rotation 1\nsequence 1\nfrom {_fp(fx.release_key)}\n"
                f"to cert-authority {_pub(rsa_key)}\n")
        _record(fx, 1, fx.release_key, rsa_key, text=text)
        _release(fx, "v1", rsa_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_a_version_two_record(self, fx, rsa_key, before):
        text = (f"istota-release-key-rotation 2\nsequence 1\nfrom {_fp(fx.release_key)}\n"
                f"to {_pub(rsa_key)}\nroot SHA256:{'A' * 43}\n")
        _record(fx, 1, fx.release_key, rsa_key, text=text)
        _release(fx, "v1", rsa_key)
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *before)
        assert "newer istota-stack" in result.stderr

    @pytest.mark.parametrize("text", [
        "istota-release-key-rotation 1\nsequence 1\nfrom {fp}\nto {pub}",
        "istota-release-key-rotation 1\nsequence 1\nfrom {fp}\nto {pub} \n",
        "istota-release-key-rotation 1\r\nsequence 1\nfrom {fp}\nto {pub}\n",
        "istota-release-key-rotation 1\nsequence 1\n\nfrom {fp}\nto {pub}\n",
        "istota-release-key-rotation 1\nsequence 01\nfrom {fp}\nto {pub}\n",
        "istota-release-key-rotation 1\nsequence 2\nfrom {fp}\nto {pub}\n",
    ], ids=["no-final-newline", "trailing-space", "crlf", "blank-line", "leading-zero", "wrong-sequence"])
    def test_a_record_that_does_not_parse(self, fx, rsa_key, before, text):
        _record(fx, 1, fx.release_key, rsa_key,
                text=text.format(fp=_fp(fx.release_key), pub=_pub(rsa_key)))
        _release(fx, "v1", rsa_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_a_sequence_gap(self, fx, rsa_key, before):
        """Record 1 is good; the walk stops at the gap before record 3, and
        nothing record 1 reached is adopted, since the tag needs record 3."""
        _record(fx, 1, fx.release_key, rsa_key)
        _record(fx, 3, rsa_key, fx.other_key)
        _release(fx, "v1", fx.other_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_a_tag_signed_by_a_third_key(self, fx, rsa_key, tmp_path, before):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", stack_tests._keygen(tmp_path / "third"))
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_a_tag_signed_by_the_old_key_carrying_a_record_to_the_new(self, fx, rsa_key, before):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", fx.release_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_an_oversized_record(self, fx, rsa_key, before):
        record = _record(fx, 1, fx.release_key, rsa_key)
        record.write_text(record.read_text() + "#" * 17000 + "\n")
        _git(fx.origin, "add", "-A", "host/release-keys", env=fx.env)
        _release(fx, "v1", rsa_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)

    def test_a_record_that_is_a_link(self, fx, rsa_key, before):
        record = _record(fx, 1, fx.release_key, rsa_key)
        real = record.with_name("record-body")
        record.rename(real)
        record.symlink_to(real.name)
        _git(fx.origin, "add", "-A", "host/release-keys", env=fx.env)
        _release(fx, "v1", rsa_key)
        _assert_refused(fx, fx.run("update", "v1"), *before)


class TestUnsignedNeverWalks:
    def test_the_history_is_untouched_with_records_present(self, fx, rsa_key):
        history = fx.stack / "release-key-history"
        history.write_text(f"- {_fp(fx.other_key)} {_fp(fx.release_key)} 2027-01-01T00:00:00Z trust-signer\n")
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        before = _state(fx)
        result = fx.run("update", "--unsigned", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _state(fx) == before
        assert "release key rotated" not in result.stdout + result.stderr


class TestImagesAfterARotation:
    """`--images` checks the manifest against the key the walk adopted."""

    def _images(self, fx: Fixture, key: Path) -> Path:
        return images_tests._release_images(fx, "v1", key=key)

    def test_a_manifest_signed_by_the_new_key_loads(self, fx, rsa_key):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        release = self._images(fx, rsa_key)
        result = fx.run("update", "v1", "--images", str(release),
                        STUB_LOAD_IDS=images_tests._load_ids(images_tests._images("v1")))
        assert result.returncode == 0, result.stdout + result.stderr
        assert images_tests._loads(fx) == [f"load -i {release / 'images-v1.tar'}"]
        _assert_rotated_to(fx, rsa_key)

    def test_a_manifest_signed_by_the_old_key_is_refused(self, fx, rsa_key):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        release = self._images(fx, fx.release_key)
        result = fx.run("update", "v1", "--images", str(release),
                        STUB_LOAD_IDS=images_tests._load_ids(images_tests._images("v1")))
        assert result.returncode == 65, result.stdout + result.stderr
        assert "not signed by the key" in result.stderr
        assert images_tests._loads(fx) == []


MV_STUB = """#!/bin/bash
# Fails the rename onto allowed_signers while STUB_MV_FAIL_SIGNERS is set: a
# crash after the history line, before allowed_signers.
if [ -n "${STUB_MV_FAIL_SIGNERS:-}" ]; then
  case "${!#}" in */allowed_signers) exit 1 ;; esac
fi
exec REAL_MV "$@"
"""


class TestAnInterruptedAdoptionIsFinished:
    """Adoption writes host.env, then the history, then allowed_signers. A
    stop at each point leaves a state the next update completes from."""

    @pytest.fixture
    def rotation(self, fx, rsa_key):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        return fx.release_key, rsa_key

    @pytest.mark.requires_dac
    def test_a_stop_before_host_env(self, fx, rotation):
        a, b = rotation
        before = _state(fx)
        (fx.stack / ".stack.lock").touch()
        fx.stack.chmod(0o555)
        try:
            stopped = fx.run("update", "v1")
        finally:
            fx.stack.chmod(0o755)
        assert stopped.returncode == 1, stopped.stdout + stopped.stderr
        assert _state(fx) == before
        assert "ISTOTA_TAG=v0\n" in fx.env_text()

        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, b)
        assert len(_history(fx)) == 1

    @pytest.mark.requires_dac
    def test_a_stop_after_host_env(self, fx, rotation):
        a, b = rotation
        history = fx.stack / "release-key-history"
        history.write_text("")
        history.chmod(0o444)
        stopped = fx.run("update", "v1")
        assert stopped.returncode == 1, stopped.stdout + stopped.stderr
        assert f"RELEASE_SIGNING_KEY={_pub(b)}" in (fx.stack / "host.env").read_text().splitlines()
        assert (fx.stack / "allowed_signers").read_text() != _signers_line(b)
        assert history.read_text() == ""

        history.chmod(0o644)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, b)
        assert len(_history(fx)) == 1

    def test_a_stop_after_the_history_line(self, fx, rotation):
        """The case that needs the walk to start from host.env: allowed_signers
        still holds A, which the history already retires."""
        a, b = rotation
        stub = Path(fx.env["PATH"].split(":")[0]) / "mv"
        stub.write_text(MV_STUB.replace("REAL_MV", shutil.which("mv")))
        stub.chmod(0o755)
        stopped = fx.run("update", "v1", STUB_MV_FAIL_SIGNERS="1")
        assert stopped.returncode == 1, stopped.stdout + stopped.stderr
        assert f"RELEASE_SIGNING_KEY={_pub(b)}" in (fx.stack / "host.env").read_text().splitlines()
        assert len(_history(fx)) == 1
        assert "ISTOTA_TAG=v0\n" in fx.env_text()
        signers = (fx.stack / "allowed_signers").read_text()
        assert _pub(a) in signers and _pub(b) not in signers

        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, b)
        assert len(_history(fx)) == 1, "the record was adopted twice"
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
