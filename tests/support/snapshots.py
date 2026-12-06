"""Both forms of a ``db_backup`` snapshot, for tests that read or plant one.

A run uploads ``<rel>.gz``; a snapshot from before #988 is a plain ``<rel>``,
and retention keeps those for a week. ``compressed`` gives the compressed form
whichever one a run left, so a test written against it reads the same before
and after the writer changed.
"""

from __future__ import annotations

import gzip
import shutil
from pathlib import Path


def compressed(dated: Path, rel: str) -> Path:
    """``dated/<rel>.gz``, compressing a plain ``dated/<rel>`` into it first."""
    plain = dated / rel
    packed = plain.with_name(plain.name + ".gz")
    if plain.is_file():
        with open(plain, "rb") as src, gzip.open(packed, "wb") as dst:
            shutil.copyfileobj(src, dst)
        plain.unlink()
    assert packed.is_file(), f"no snapshot of {rel} in {dated}"
    return packed


def compress_tree(dated: Path) -> list[Path]:
    """Every plain ``*.db`` under ``dated`` compressed in place."""
    return [compressed(dated, str(p.relative_to(dated))) for p in sorted(dated.rglob("*.db"))]


def plain(dated: Path, rel: str) -> Path:
    """``dated/<rel>`` as a plain file, decompressing ``<rel>.gz`` into it."""
    target = dated / rel
    packed = target.with_name(target.name + ".gz")
    if packed.is_file():
        with gzip.open(packed, "rb") as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
        packed.unlink()
    assert target.is_file(), f"no snapshot of {rel} in {dated}"
    return target


def encrypted(dated: Path, rel: str, passphrase: str) -> Path:
    """``dated/<rel>.gz.age``, made from whichever form of ``rel`` is there,
    sealed as a run with a master key seals it."""
    import pyrage.passphrase

    packed = compressed(dated, rel)
    sealed = packed.with_name(packed.name + ".age")
    sealed.write_bytes(pyrage.passphrase.encrypt(packed.read_bytes(), passphrase))
    packed.unlink()
    return sealed


def encrypt_tree(dated: Path, passphrase: str) -> list[Path]:
    """Every snapshot under ``dated``, plain or ``.gz``, sealed in place."""
    rels = sorted(
        {str(p.relative_to(dated)).removesuffix(".gz") for p in dated.rglob("*.db*")
         if p.name.endswith((".db", ".db.gz"))}
    )
    return [encrypted(dated, rel, passphrase) for rel in rels]


def read_copy(snapshot: Path, out: Path) -> Path:
    """A plain copy of ``snapshot`` (either form) at ``out``, the original kept."""
    if snapshot.name.endswith(".gz"):
        with gzip.open(snapshot, "rb") as src, open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
    else:
        shutil.copyfile(snapshot, out)
    return out
