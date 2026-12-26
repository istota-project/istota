"""What `istota local-models` lists and deletes in the Hugging Face cache.

The cache may be shared with other programs, on a developer's machine above
all. So only repositories Istota downloads from are ever read or deleted from:
the registry's, those of a speech model an operator configured
(`local_models.resolved_models`), and those of `RETIRED_MODELS`. A file in one
that Istota does not know stays, and any other repository is never shown.

Deleting goes through `huggingface_hub`'s own cache scan and `DeleteCacheStrategy`,
because revisions of a repository share their blobs. A link that somebody
pointed outside the repository is deleted and its target is not. Nothing here hashes a file
or makes a request.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from istota.lib import local_models
from istota.lib.local_models import LocalModel, RetiredModel

logger = logging.getLogger("istota.maintenance.model_cache")


@dataclass(frozen=True)
class Usage:
    """Which models the settings and this machine's memory pick, by name."""

    in_use: frozenset[str]
    #: Models they can never pick, with the reason.
    never: dict[str, str]
    #: For a model in use, what happens without its files.
    takeover: dict[str, str] = field(default_factory=dict)
    #: A configured model nobody has resolved yet, so its size is not known.
    unresolved: str | None = None


class InUseError(RuntimeError):
    """The model to remove is one Istota is using."""


class DamagedCacheError(OSError):
    """The Hub client cannot read the model's repository, so cannot delete from it."""


def usage(config) -> Usage:
    from istota.skills.whisper import models as speech

    in_use, never, takeover, unresolved = set(), {}, {}, None
    off = speech.turned_off(config)
    if off is not None:
        never |= {name: off for name in known_models() if name != local_models.EMBEDDING.name}
    elif speech.why_not_wanted(config) is None and config.transcription.problem() is None:
        name = config.transcription.model
        in_use |= {name, local_models.LANGUAGE_DETECTOR.name}
        takeover[name] = "Nothing is transcribed without it. Istota downloads it again when it next starts."
        takeover[local_models.LANGUAGE_DETECTOR.name] = (
            "Without it, speech in a language the model does not know comes back as wrong text. "
            "Istota downloads it again when it next starts."
        )
        if name not in known_models():
            unresolved = name
    embedding = local_models.EMBEDDING.name
    if config.memory_search.enabled:
        in_use.add(embedding)
        takeover[embedding] = (
            "The next memory search downloads it again, and searches by keyword only if it cannot."
        )
    else:
        never[embedding] = "memory search is off"
    return Usage(frozenset(in_use), never, takeover, unresolved)


def known_models() -> dict[str, LocalModel]:
    """The registry, and the speech models outside it that were resolved here."""
    return {**local_models.resolved_models(), **local_models.LOCAL_MODELS}


def list_models(usage: Usage) -> list[dict]:
    rows = []
    if usage.unresolved:
        rows.append({
            "name": usage.unresolved, "state": "not installed", "installed": False, "wanted": True,
            "size": None, "memory_gb": None, "use": "speech to text",
        })
    for name, model in known_models().items():
        installed = local_models.local_copy(model) is not None
        wanted = name in usage.in_use
        if not installed:
            state = "not installed"
        elif wanted:
            state = "in use"
        else:
            state = "installed, not in use"
        rows.append({
            "name": name,
            "state": state,
            "installed": installed,
            "wanted": wanted,
            "size": model.size,
            "memory_gb": model.memory_gb,
            "use": model.use,
        })
    return rows


def remove_model(name: str, usage: Usage, *, force: bool = False) -> dict:
    """Delete one model's files. Raises KeyError for a name Istota does not know
    and `InUseError` for a model in use without `force`.

    For a model outside the registry it also forgets the commit its id stood
    for, so that the next download takes the newest one.
    """
    model = known_models()[name]
    result = {"name": name, "removed": False, "freed": 0, "takeover": usage.takeover.get(name, "")}
    scan = _scan(model)
    revision = _revision(scan, model.revision)
    if name in usage.in_use and not force and local_models.local_copy(model) is not None:
        raise InUseError(f"{name} is in use. {result['takeover']}".strip())
    if not force and (other := _in_use_under_another_id(model, usage)) is not None:
        raise InUseError(f"{name} is the same file as {other}, which is in use.")
    strategy = _delete_model(scan, revision, model) if revision is not None else None
    if strategy is not None and not _execute(strategy):
        raise OSError(f"{name} could not be deleted completely")
    local_models.forget_resolved(name)
    if strategy is None:
        return result
    return {**result, "removed": True, "freed": strategy.expected_freed_size}


def _in_use_under_another_id(model: LocalModel, usage: Usage) -> str | None:
    """`file.gguf` and `file.gguf@<commit>` can name one file on the disk."""
    paths = {file.path for file in model.files}
    for other in known_models().values():
        if other.name == model.name or other.name not in usage.in_use:
            continue
        same_place = (other.repo, other.revision) == (model.repo, model.revision)
        if same_place and paths & {file.path for file in other.files}:
            return other.name
    return None


def prune(usage: Usage, *, apply: bool = False) -> list[dict]:
    """What Istota's repositories hold that nothing uses.

    Deletable: a retired model, a revision other than the pinned one, files an
    earlier release loaded, and a model the settings can never pick. A model that is
    only not in use is listed as such and kept: somebody downloaded it, and
    `remove_model` is how it goes.
    """
    items = []
    known = known_models()
    # Two models can share a repository, each at its own commit.
    pinned = {(model.repo, model.revision) for model in known.values()}
    for model in (*known.values(), *local_models.RETIRED_MODELS):
        for item in _unused(model, usage, pinned):
            if apply and item["deletable"]:
                item["deleted"] = _apply(model, item)
            items.append(item)
    return items


def _unused(model: LocalModel | RetiredModel, usage: Usage, pinned: set[tuple[str, str]]) -> list[dict]:
    try:
        scan = _scan(model)
    except DamagedCacheError as e:
        return [_item(model, "damaged", False, str(e), 0)]
    if scan is None:
        return []
    (repo,) = scan.repos
    items = []
    for revision in sorted(repo.revisions, key=lambda r: r.commit_hash):
        if isinstance(model, RetiredModel):
            items.append(_item(
                model, "retired", True, "Istota no longer uses this model",
                _delete_revision(scan, revision).expected_freed_size, revision.commit_hash,
            ))
            continue
        if revision.commit_hash != model.revision:
            # A repository outside the registry is an operator's choice, and may
            # hold revisions another program downloaded.
            if model.name not in local_models.LOCAL_MODELS or (model.repo, revision.commit_hash) in pinned:
                continue
            items.append(_item(
                model, "revision", True, f"revision {revision.commit_hash[:12]}, which Istota does not use",
                _delete_revision(scan, revision).expected_freed_size, revision.commit_hash,
            ))
            continue
        if superseded := _delete_files(scan, revision, set(model.superseded)):
            items.append(_item(
                model, "superseded", True, "files of an earlier release", superseded.expected_freed_size,
            ))
        if model.name in usage.in_use or local_models.local_copy(model) is None:
            continue
        reason = usage.never.get(model.name)
        items.append(_item(
            model, "model", reason is not None,
            reason or "installed, not in use", model.size,
        ))
    return items


def _item(model: LocalModel | RetiredModel, kind: str, deletable: bool, why: str, size: int, revision: str | None = None) -> dict:
    return {
        "name": model.name, "kind": kind, "deletable": deletable, "why": why, "size": size,
        "revision": revision or getattr(model, "revision", ""),
    }


def _apply(model: LocalModel | RetiredModel, item: dict) -> bool:
    """Delete one item. Scans again, since an earlier item of the same
    repository may have held the last other link to a blob."""
    scan = _scan(model)
    revision = _revision(scan, item["revision"])
    if revision is None:
        return False
    if isinstance(model, RetiredModel):
        strategy = _delete_revision(scan, revision)
    elif item["kind"] == "superseded":
        strategy = _delete_files(scan, revision, set(model.superseded))
    elif item["kind"] == "model":
        strategy = _delete_model(scan, revision, model)
    else:
        strategy = _delete_revision(scan, revision)
    return strategy is None or _execute(strategy)


def _execute(strategy) -> bool:
    """Delete, and say whether all of it went: the client logs a file it may
    not delete and carries on."""
    strategy.execute()
    left = [
        path for path in (*strategy.repos, *strategy.snapshots, *strategy.refs, *strategy.blobs)
        if os.path.lexists(path)
    ]
    if left:
        logger.warning("Could not delete %s", ", ".join(map(str, left)))
    return not left


def _scan(model: LocalModel | RetiredModel):
    """The Hub client's view of the cache, narrowed to this model's repository,
    or None when that is not there. Raises `DamagedCacheError` when it is there
    and the client leaves it out of its scan.

    Narrowed because `delete_revisions` finds a revision by its hash alone, in
    any repository, and a fork shares its parent's commits.
    """
    from huggingface_hub import CacheNotFound, constants, scan_cache_dir

    try:
        info = scan_cache_dir(constants.HF_HUB_CACHE)
    except CacheNotFound:
        return None
    for repo in info.repos:
        if repo.repo_type == "model" and repo.repo_id == model.repo:
            return dataclasses.replace(info, repos=frozenset({repo}))
    folder = Path(constants.HF_HUB_CACHE) / f"models--{model.repo.replace('/', '--')}"
    if folder.exists():
        raise DamagedCacheError(f"its files are incomplete or damaged. Delete {folder} by hand")
    return None


def _revision(scan, commit: str):
    if scan is None:
        return None
    (repo,) = scan.repos
    return next((r for r in repo.revisions if r.commit_hash == commit), None)


def _named(revision, paths: set[str]) -> set:
    """The revision's cached files that `paths` names."""
    return {
        file for file in revision.files
        if file.file_path.relative_to(revision.snapshot_path).as_posix() in paths
    }


def _own(repo, file) -> bool:
    return file.blob_path.parent == repo.repo_path / "blobs"


def _delete_revision(scan, revision):
    """The strategy that deletes a whole revision, or the repository with its last."""
    (repo,) = scan.repos
    strategy = scan.delete_revisions(revision.commit_hash)
    foreign = {file.blob_path: file.size_on_disk for file in revision.files if not _own(repo, file)}
    counted = foreign if strategy.repos else foreign.keys() & strategy.blobs
    return dataclasses.replace(
        strategy, blobs=strategy.blobs - foreign.keys(),
        expected_freed_size=strategy.expected_freed_size - sum(foreign[blob] for blob in counted),
    )


def _delete_model(scan, revision, model: LocalModel):
    """The strategy that deletes a model, or None when none of it is there. The
    revision goes whole when it holds nothing else, and an interrupted download
    leaves one with no file in it."""
    paths = {file.path for file in model.files}
    if _named(revision, paths) == set(revision.files):
        return _delete_revision(scan, revision)
    return _delete_files(scan, revision, paths)


def _delete_files(scan, revision, paths: set[str]):
    """The strategy that deletes only these files of a revision, or None when it
    has none of them. Never the revision: a download may be filling it."""
    from huggingface_hub.utils import DeleteCacheStrategy

    doomed = _named(revision, paths)
    if not doomed:
        return None
    (repo,) = scan.repos
    kept = {
        file.blob_path for other in repo.revisions for file in other.files
        if other is not revision or file not in doomed
    }
    blobs = {
        file.blob_path: file.size_on_disk for file in doomed
        if file.blob_path not in kept and _own(repo, file)
    }
    return DeleteCacheStrategy(
        expected_freed_size=sum(blobs.values()),
        blobs=frozenset(blobs), refs=frozenset(), repos=frozenset(),
        # A single link is deleted as a snapshot directory is, before the blobs.
        snapshots=frozenset(file.file_path for file in doomed),
    )
