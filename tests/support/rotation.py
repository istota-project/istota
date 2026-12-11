"""Release key rotation records for tests, with real keys and real signatures.

A record is `host/release-keys/NNNN.rotation`: four lines naming the outgoing
key's fingerprint and the incoming key, signed by both with `ssh-keygen -Y
sign` in the istota-key-rotation namespace. `tests/test_release_key_rotation.py`
and the first-boot runs in `tests/test_host_units.py` both write them here;
`chain` checks a tree's records, the project's own and the ones
`scripts/rotate-release-key.sh` writes.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

NAMESPACE = "istota-key-rotation"


def keygen(path: Path, comment: str = "istota-releases") -> Path:
    """An unencrypted ed25519 key at `path`, its public half beside it."""
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)],
        check=True, capture_output=True,
    )
    return path


def pub(key: Path) -> str:
    return key.with_suffix(".pub").read_text().strip()


def fp(key: Path) -> str:
    out = subprocess.run(
        ["ssh-keygen", "-l", "-E", "sha256", "-f", str(key.with_suffix(".pub"))],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.split()[1]


def sign(path: Path, key: Path, target: Path) -> None:
    sig = path.with_name(path.name + ".sig")
    sig.unlink(missing_ok=True)
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", NAMESPACE, str(path)],
        check=True, capture_output=True,
    )
    sig.rename(target)


def write_record(
    directory: Path, seq: int, from_key: Path, to_key: Path, *, text: str | None = None,
    sign_from: Path | None = None, sign_to: Path | None = None, unsigned: tuple[str, ...] = (),
) -> Path:
    """Write NNNN.rotation into `directory` and sign it with both keys."""
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{seq:04d}.rotation"
    record = directory / name
    record.write_text(
        text if text is not None
        else f"istota-release-key-rotation 1\nsequence {seq}\nfrom {fp(from_key)}\nto {pub(to_key)}\n"
    )
    for which, key in (("from", sign_from or from_key), ("to", sign_to or to_key)):
        if which not in unsigned:
            sign(record, key, directory / f"{name}.{which}.sig")
    return record


def deployed_checkout(src: Path, *pairs: tuple[Path, Path]) -> Path:
    """A repository at `src` whose HEAD's tree holds one signed record per
    (from, to) pair, numbered from 1: the deployed checkout istota-stack
    reads retired keys from. An existing repository gets a commit on HEAD."""
    env = {"PATH": os.environ["PATH"], "HOME": str(src.parent), "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "r", "GIT_AUTHOR_EMAIL": "r@example.invalid",
           "GIT_COMMITTER_NAME": "r", "GIT_COMMITTER_EMAIL": "r@example.invalid"}

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(src), *args], env=env, check=True, capture_output=True)

    if not (src / ".git").exists():
        src.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "-b", "main")
    for seq, (from_key, to_key) in enumerate(pairs, start=1):
        write_record(src / "host" / "release-keys", seq, from_key, to_key)
    git("add", "-A", "host/release-keys")
    git("commit", "-q", "-m", "records")
    return src


def line_fp(line: str) -> str:
    """The fingerprint of a key given as one public key line."""
    out = subprocess.run(
        ["ssh-keygen", "-l", "-E", "sha256", "-f", "-"],
        input=line + "\n", capture_output=True, text=True, check=True,
    )
    return out.stdout.split()[1]


def _verified(record: Path, key: str, principal: str, sig: Path) -> bool:
    with tempfile.TemporaryDirectory() as scratch:
        signers = Path(scratch) / "signers"
        signers.write_text(f'{principal} namespaces="{NAMESPACE}" {key}\n')
        with record.open("rb") as data:
            result = subprocess.run(
                ["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", principal,
                 "-n", NAMESPACE, "-s", str(sig)],
                stdin=data, capture_output=True,
            )
    return result.returncode == 0


def chain(directory: Path, first_key: str) -> tuple[list[str], str]:
    """Follow the records in `directory` (host/release-keys/) from
    `first_key`, checking each as strictly as an install's walk: sequences
    contiguous from 1, the exact four-line form, `from` the key before it,
    both signatures good. Returns the `from` fingerprints in sequence order
    and the key the chain ends at."""
    names = sorted(p.name for p in directory.glob("[0-9][0-9][0-9][0-9].rotation")) if directory.is_dir() else []
    froms: list[str] = []
    current = first_key
    for index, name in enumerate(names, start=1):
        assert name == f"{index:04d}.rotation", names
        record = directory / name
        text = record.read_text()
        lines = text.split("\n")
        assert len(lines) == 5 and lines[4] == "", f"{name} is not four LF-terminated lines"
        version, sequence, from_line, to_line = lines[:4]
        assert version == "istota-release-key-rotation 1", name
        assert sequence == f"sequence {index}", name
        assert from_line == f"from {line_fp(current)}", f"{name} does not follow from the key before it"
        assert to_line.startswith("to ") and to_line == to_line.rstrip(), name
        new = to_line[3:]
        assert _verified(record, current, "rotation-from", directory / f"{name}.from.sig"), f"{name}.from.sig"
        assert _verified(record, new, "rotation-to", directory / f"{name}.to.sig"), f"{name}.to.sig"
        froms.append(line_fp(current))
        current = new
    return froms, current
