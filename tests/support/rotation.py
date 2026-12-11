"""Release key rotation records for tests, with real keys and real signatures.

A record is `host/release-keys/NNNN.rotation`: four lines naming the outgoing
key's fingerprint and the incoming key, signed by both with `ssh-keygen -Y
sign` in the istota-key-rotation namespace. `tests/test_release_key_rotation.py`
and the first-boot runs in `tests/test_host_units.py` both write them here.
"""

from __future__ import annotations

import subprocess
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
