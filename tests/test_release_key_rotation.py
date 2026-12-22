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
from tests.support import rotation

fx = stack_tests.fx
Fixture = stack_tests.Fixture
_git = stack_tests._git

pytestmark = pytest.mark.skipif(
    shutil.which("ssh-keygen") is None or shutil.which("git") is None,
    reason="needs ssh-keygen and git",
)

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


_pub = rotation.pub
_fp = rotation.fp


def _record(
    fx: Fixture, seq: int, from_key: Path, to_key: Path, *, text: str | None = None,
    sign_from: Path | None = None, sign_to: Path | None = None, unsigned: tuple[str, ...] = (),
) -> Path:
    """Stage NNNN.rotation and its two signatures in origin's next commit."""
    record = rotation.write_record(
        fx.origin / "host" / "release-keys", seq, from_key, to_key, text=text,
        sign_from=sign_from, sign_to=sign_to, unsigned=unsigned,
    )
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

    def test_a_stop_after_the_history_lines_of_two_rotations(self, fx, rsa_key):
        """allowed_signers holds A, the history A -> B -> C and host.env C: the
        walk starts from the key the history ends on, not only from A's
        immediate successor."""
        a, b, c = fx.release_key, rsa_key, fx.other_key
        _record(fx, 1, a, b)
        _record(fx, 2, b, c)
        _release(fx, "v1", c)
        _write_history(fx, ("1", a, b, "rotation"), ("2", b, c, "rotation"))
        _host_env_key(fx, c)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, c)
        assert len(_history(fx)) == 2


def _write_history(fx: Fixture, *lines: tuple[str, Path, Path, str]) -> None:
    (fx.stack / "release-key-history").write_text("".join(
        f"{seq} {_fp(old)} {_fp(new)} 2027-01-01T00:00:00Z {source}\n" for seq, old, new, source in lines))


def _host_env_key(fx: Fixture, key: Path) -> None:
    path = fx.stack / "host.env"
    kept = [line for line in path.read_text().splitlines() if not line.startswith("RELEASE_SIGNING_KEY=")]
    path.write_text("\n".join([*kept, f"RELEASE_SIGNING_KEY={_pub(key)}"]) + "\n")


def _assert_names_trust_signer(result) -> None:
    assert "istota-stack trust-signer" in result.stderr, result.stderr
    assert "--unsigned" not in result.stderr, "a retired key's refusal must not suggest skipping the check"


class TestARetiredKeyIsNotTrusted:
    """A key this machine moved away from verifies nothing here, whatever
    allowed_signers holds: old files put back, or a chain that ends on one."""

    @pytest.fixture
    def put_back(self, fx):
        """host.env and allowed_signers both name a key trust-signer replaced."""
        _write_history(fx, ("-", fx.release_key, fx.other_key, "trust-signer"))
        _host_env_key(fx, fx.release_key)
        return _state(fx), fx.env_text(), fx.head()

    @pytest.mark.parametrize("args", [("update", "v0.1.0"), ("update",)], ids=["named", "newest"])
    def test_its_release_is_refused(self, fx, put_back, args):
        _release(fx, "v0.1.0", fx.release_key)
        result = fx.run(*args)
        _assert_refused(fx, result, *put_back)
        assert _fp(fx.release_key) in result.stderr
        _assert_names_trust_signer(result)

    @pytest.mark.parametrize("source", ["rotation", "provision"])
    def test_whatever_retired_it(self, fx, put_back, source):
        _write_history(fx, ("1" if source == "rotation" else "-", fx.release_key, fx.other_key, source))
        _release(fx, "v1", fx.release_key)
        before = (_state(fx), *put_back[1:])
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *before)
        _assert_names_trust_signer(result)

    def test_its_bundle_and_its_images_are_refused(self, fx, put_back):
        _release(fx, "v1", fx.release_key)
        bundle = fx.root / "istota-v1.bundle"
        _git(fx.origin, "bundle", "create", str(bundle), "refs/tags/v1", env=fx.env)
        release = images_tests._release_images(fx, "v1", key=fx.release_key)
        result = fx.run("update", "v1", "--bundle", str(bundle), "--images", str(release),
                        STUB_LOAD_IDS=images_tests._load_ids(images_tests._images("v1")))
        _assert_refused(fx, result, *put_back)
        _assert_names_trust_signer(result)
        assert images_tests._loads(fx) == []

    def test_the_current_keys_release_waits_for_trust_signer(self, fx, put_back):
        _release(fx, "v1", fx.other_key)
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *put_back)
        _assert_names_trust_signer(result)
        assert fx.run("trust-signer", _pub(fx.other_key)).returncode == 0
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()

    def test_unsigned_still_installs(self, fx, put_back):
        _release(fx, "v1", fx.release_key)
        result = fx.run("update", "--unsigned", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()

    def test_a_key_put_back_with_force_is_trusted_again(self, fx, put_back):
        assert fx.run("trust-signer", _pub(fx.other_key)).returncode == 0
        assert fx.run("trust-signer", "--force", _pub(fx.release_key)).returncode == 0
        _release(fx, "v1", fx.release_key)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("signers", ["holds-it", "missing"])
    def test_force_brings_it_back_from_old_files(self, fx, put_back, signers):
        """allowed_signers already holds the key, or nothing, so there is no
        change of key to record; the history still has to say it is current."""
        if signers == "missing":
            (fx.stack / "allowed_signers").unlink()
        result = fx.run("trust-signer", "--force", _pub(fx.release_key))
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"retired={_fp(fx.release_key)}" not in fx.run("release-key").stdout.splitlines()
        assert _history(fx)[-1].startswith(f"- {_fp(fx.other_key)} {_fp(fx.release_key)} ")
        _release(fx, "v1", fx.release_key)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_the_newest_release_already_running_is_refused_too(self, fx):
        """Old files put back on a machine that needs no update: it is told to
        set the key, not to wait for a release the retired key signs."""
        _release(fx, "v0.1.0", fx.release_key)
        assert fx.run("update", "v0.1.0").returncode == 0
        _write_history(fx, ("-", fx.release_key, fx.other_key, "trust-signer"))
        fx.calls.unlink()
        before = _state(fx), fx.env_text(), fx.head()
        result = fx.run("update")
        _assert_refused(fx, result, *before)
        _assert_names_trust_signer(result)
        assert "still runs v0.1.0" in result.stderr
        assert "When a release signed by that key is out" not in result.stderr

    def test_a_second_line_in_allowed_signers_does_not_bring_it_back(self, fx, put_back):
        signers = fx.stack / "allowed_signers"
        signers.write_text(_signers_line(fx.other_key) + _signers_line(fx.release_key))
        _release(fx, "v1", fx.release_key)
        before = (_state(fx), *put_back[1:])
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *before)
        _assert_names_trust_signer(result)
        # Its images neither, under a tag the current key signed.
        _release(fx, "v2", fx.other_key)
        release = images_tests._release_images(fx, "v2", key=fx.release_key)
        result = fx.run("update", "v2", "--images", str(release),
                        STUB_LOAD_IDS=images_tests._load_ids(images_tests._images("v2")))
        _assert_refused(fx, result, *before)
        _assert_names_trust_signer(result)
        assert images_tests._loads(fx) == []

    def test_a_rotation_to_the_key_that_replaced_it_is_followed(self, fx, put_back):
        """The project rotated A -> B after the operator had trusted B by hand
        and a restore put A back."""
        _record(fx, 1, fx.release_key, fx.other_key)
        _release(fx, "v1", fx.other_key)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, fx.other_key)

    def test_a_rotation_it_signed_to_any_other_key_is_refused(self, fx, put_back, rsa_key):
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *put_back)
        _assert_names_trust_signer(result)

    def test_a_rotation_that_ends_on_it_is_refused(self, fx, rsa_key):
        _write_history(fx, ("-", rsa_key, fx.release_key, "trust-signer"))
        _record(fx, 1, fx.release_key, rsa_key)
        _release(fx, "v1", rsa_key)
        before = _state(fx), fx.env_text(), fx.head()
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *before)
        _assert_names_trust_signer(result)

    def test_a_key_the_deployed_release_rotated_away_from_is_refused(self, fx, rsa_key):
        """Installed unsigned, so no history: the checkout's records retire B."""
        a, b, c = fx.release_key, rsa_key, fx.other_key
        _record(fx, 1, a, b)
        _release(fx, "v1", b)
        _record(fx, 2, b, c)
        _release(fx, "v2", c)
        assert fx.run("update", "--unsigned", "v2").returncode == 0
        fx.calls.unlink()
        before = _state(fx), fx.env_text(), fx.head()
        result = fx.run("update", "v1")
        _assert_refused(fx, result, *before)
        _assert_names_trust_signer(result)
        # The records lead on from A to C as before.
        result = fx.run("update", "v2")
        assert result.returncode == 0, result.stdout + result.stderr
        _assert_rotated_to(fx, c)

    def test_a_rollback_with_no_recorded_object_is_refused(self, fx):
        _release(fx, "v1", fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        env = fx.stack / ".env"
        env.write_text(re.sub(r"(?m)^ISTOTA_PREVIOUS_TAG_OBJECT=.*$", "ISTOTA_PREVIOUS_TAG_OBJECT=", env.read_text()))
        _write_history(fx, ("-", fx.release_key, fx.other_key, "trust-signer"))
        fx.calls.unlink()
        before = _state(fx), fx.env_text(), fx.head()
        result = fx.run("rollback")
        _assert_refused(fx, result, *before)
        _assert_names_trust_signer(result)
