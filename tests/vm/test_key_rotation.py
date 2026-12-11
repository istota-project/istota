"""A release key rotation followed by `istota-stack update`, and a rollback across it, on a real VM.

`tests/test_release_key_rotation.py` holds the walk against a fixture
repository and a stand-in `docker`. Here the VM, on the session's release
signed by the tier's ed25519 key (A), updates to `lima.rotated_ref`: the same
tree plus a rotation record from A to the tier's RSA-4096 key (B), signed by
both, in a tag signed by B. The case reads the result off the VM:

- the update finished with no operator step, and the stack runs the new tag;
- `allowed_signers` and `host.env` name B, and `release-key-history` holds the
  one rotation line, so `istota-stack release-key` lists A as retired;
- the update's own `provision.sh` run kept B;
- `istota-stack rollback` returns to the A-signed release by the tag object
  `update` pinned, without trusting A again.

The VM is put back on A at the end: the three key files are copied back as they
were before the case, since a history line left behind would make the next
session's walk skip the record it needs.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

import pytest

from tests.support import rotation as rotation_support

from . import lima

pytestmark = pytest.mark.vm

ENV = f"{lima.STACK}/.env"
KEY_FILES = ("allowed_signers", "host.env", "release-key-history")
SAVED = f"{lima.SCRATCH}/key-rotation-saved"


@dataclass
class Rotation:
    release: str
    ref: str
    seq: int
    old_key: str
    new_key: str
    returncode: int
    output: str


def _signers_line(key: str) -> str:
    return f'releases namespaces="git,istota-images" {key}\n'


def _provisioned(vm: lima.Vm) -> bool:
    return vm.out(f"{lima.STACK}/src/host/provision.sh --digest") == vm.read(f"{lima.STACK}/.provisioned").strip()


def _save(vm: lima.Vm) -> None:
    lines = [f"rm -rf {SAVED}", f"install -d -m 0700 {SAVED}"]
    for name in KEY_FILES:
        lines.append(f"if [ -e {lima.STACK}/{name} ]; then cp -p {lima.STACK}/{name} {SAVED}/{name}; fi")
    vm.run("\n".join(lines))


def _put_back(vm: lima.Vm, release: str) -> None:
    if lima.env_value(vm, ENV, "ISTOTA_TAG") != release:
        vm.run(f"{lima.STACK_COMMAND} rollback", check=False, timeout=1800)
    lines = []
    for name in KEY_FILES:
        lines.append(f"if [ -e {SAVED}/{name} ]; then cp -p {SAVED}/{name} {lima.STACK}/{name}; "
                     f"else rm -f {lima.STACK}/{name}; fi")
    vm.run("\n".join(lines))
    if lima.env_value(vm, ENV, "ISTOTA_TAG") != release:
        vm.run(f"{lima.STACK_COMMAND} update {shlex.quote(release)}", timeout=lima.BUILD_TIMEOUT)
    if not _provisioned(vm):
        vm.run(f"{lima.STACK}/src/host/provision.sh", timeout=1800)
    lima.wait_healthy(vm)


@pytest.fixture(scope="module")
def rotation(local_stack, release):
    vm = local_stack
    assert lima.env_value(vm, ENV, "ISTOTA_TAG") == release.tag
    assert vm.read(f"{lima.STACK}/allowed_signers") == _signers_line(release.signing_key), \
        "the VM does not trust the session's release key, so the case cannot start from it"
    assert lima.env_value(vm, ENV, "ISTOTA_TAG_OBJECT"), \
        "the release was installed with no tag object pinned, so the rollback could not follow one"
    ref, seq = lima.rotated_ref(release)
    _save(vm)
    try:
        result = vm.run(f"{lima.STACK_COMMAND} update {shlex.quote(ref)}", check=False, timeout=lima.BUILD_TIMEOUT)
        yield Rotation(release.tag, ref, seq, release.signing_key, release.next_signing_key,
                       result.returncode, result.stdout + result.stderr)
    finally:
        _put_back(vm, release.tag)
        vm.run(f"rm -rf {SAVED}")


def _describe(rotation: Rotation) -> str:
    return f"exit {rotation.returncode}\n{rotation.output[-6000:]}"


def _history(vm: lima.Vm) -> list[str]:
    return vm.read(f"{lima.STACK}/release-key-history").splitlines()


def _assert_trusts_the_new_key(vm: lima.Vm, rotation: Rotation) -> None:
    assert vm.read(f"{lima.STACK}/allowed_signers") == _signers_line(rotation.new_key)
    assert lima.env_value(vm, f"{lima.STACK}/host.env", "RELEASE_SIGNING_KEY") == rotation.new_key
    old_fp, new_fp = rotation_support.line_fp(rotation.old_key), rotation_support.line_fp(rotation.new_key)
    [line] = _history(vm)
    assert re.fullmatch(
        rf"{rotation.seq} {re.escape(old_fp)} {re.escape(new_fp)} "
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z rotation", line), line


class TestAnUpdateFollowsTheRotation:
    def test_the_update_finished(self, rotation):
        assert rotation.returncode == 0, _describe(rotation)
        new_fp = rotation_support.line_fp(rotation.new_key)
        assert f"-> {new_fp} (record {rotation.seq})" in rotation.output, _describe(rotation)

    def test_the_vm_trusts_the_new_key(self, local_stack, rotation):
        assert rotation.returncode == 0, _describe(rotation)
        _assert_trusts_the_new_key(local_stack, rotation)

    def test_release_key_lists_the_old_key_as_retired(self, local_stack, rotation):
        assert rotation.returncode == 0, _describe(rotation)
        out = local_stack.out(f"{lima.STACK_COMMAND} release-key").splitlines()
        assert f"key={rotation.new_key}" in out
        assert f"sequence={rotation.seq}" in out
        assert f"retired={rotation_support.line_fp(rotation.old_key)}" in out

    def test_the_stack_runs_the_rotated_tag(self, local_stack, rotation):
        vm = local_stack
        assert rotation.returncode == 0, _describe(rotation)
        assert lima.env_value(vm, ENV, "ISTOTA_TAG") == rotation.ref
        assert lima.env_value(vm, ENV, "ISTOTA_TAG_UNSIGNED") == ""
        assert lima.env_value(vm, ENV, "ISTOTA_PREVIOUS_TAG") == rotation.release
        lima.wait_healthy(vm)
        for service in ("daemon", "web"):
            assert lima.running_image(vm, service) == f"{lima.IMAGE}:{rotation.ref}", service

    def test_the_updates_provision_kept_the_new_key(self, local_stack, rotation):
        """The update reprovisions from the new checkout; provision.sh reads
        host.env and the history and must leave allowed_signers on B."""
        vm = local_stack
        assert rotation.returncode == 0, _describe(rotation)
        assert _provisioned(vm)
        _assert_trusts_the_new_key(vm, rotation)


@pytest.fixture(scope="module")
def rollback(local_stack, rotation):
    """The rollback, once the update's own cases have read the VM on the new key."""
    result = local_stack.run(f"{lima.STACK_COMMAND} rollback", check=False, timeout=1800)
    return result.returncode, result.stdout + result.stderr


class TestARollbackAcrossTheRotation:
    def test_the_rollback_returns_to_the_old_keys_release_by_its_pin(self, local_stack, rotation, rollback):
        vm = local_stack
        returncode, output = rollback
        assert returncode == 0, output[-6000:]
        assert f"{rotation.release} was verified when it was installed" in output, output[-6000:]
        assert lima.env_value(vm, ENV, "ISTOTA_TAG") == rotation.release
        assert lima.env_value(vm, ENV, "ISTOTA_PREVIOUS_TAG") == rotation.ref
        lima.wait_healthy(vm)
        for service in ("daemon", "web"):
            assert lima.running_image(vm, service) == f"{lima.IMAGE}:{rotation.release}", service

    def test_the_rollback_does_not_trust_the_old_key_again(self, local_stack, rotation, rollback):
        returncode, output = rollback
        assert returncode == 0, output[-6000:]
        _assert_trusts_the_new_key(local_stack, rotation)
