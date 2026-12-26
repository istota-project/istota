"""What `istota local-models` lists and deletes in the Hugging Face cache.

The cache may be shared with other programs, on a developer's machine above
all. So only the repositories in `lib/local_models.LOCAL_MODELS` are ever read
or deleted from, a file in one of them that Istota does not know stays, and a
repository outside the registry is never shown.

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
from istota.lib.local_models import LocalModel

logger = logging.getLogger("istota.maintenance.model_cache")


@dataclass(frozen=True)
class Usage:
    """Which models the settings and this machine's memory pick, by name."""

    in_use: frozenset[str]
    #: Models they can never pick, with the reason.
    never: dict[str, str]
    #: For a model in use, what happens without its files.
    takeover: dict[str, str] = field(default_factory=dict)


class InUseError(RuntimeError):
    """The model to remove is one Istota is using."""


class DamagedCacheError(OSError):
    """The Hub client cannot read the model's repository, so cannot delete from it."""


def usage(config) -> Usage:
    """The machine's whole memory decides, not what is free this minute, so the
    answer is the same from one run to the next."""
    from istota.skills.whisper import models as speech

    in_use, never = speech.usage()
    takeover = {name: speech.takeover(name) for name in in_use}
    embedding = local_models.EMBEDDING.name
    if config.memory_search.enabled:
        in_use = in_use | {embedding}
        takeover[embedding] = (
            "The next memory search downloads it again, and searches by keyword only if it cannot."
        )
    else:
        never = {**never, embedding: "memory search is off"}
    return Usage(frozenset(in_use), never, takeover)


def list_models(usage: Usage) -> list[dict]:
    rows = []
    for name, model in local_models.LOCAL_MODELS.items():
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
    """Delete one model's files. Raises KeyError for a name outside the
    registry and `InUseError` for a model in use without `force`."""
    model = local_models.LOCAL_MODELS[name]
    result = {"name": name, "removed": False, "freed": 0, "takeover": usage.takeover.get(name, "")}
    scan = _scan(model)
    revision = _revision(scan, model.revision)
    if revision is None:
        return result
    if name in usage.in_use and not force and local_models.local_copy(model) is not None:
        raise InUseError(f"{name} is in use. {result['takeover']}".strip())
    strategy = _delete_model(scan, revision, model)
    if strategy is None:
        return result
    if not _execute(strategy):
        raise OSError(f"{name} could not be deleted completely")
    return {**result, "removed": True, "freed": strategy.expected_freed_size}


def prune(usage: Usage, *, apply: bool = False) -> list[dict]:
    """What the registry's repositories hold that nothing uses.

    Deletable: a revision other than the pinned one, files an earlier release
    loaded, and a model the settings and memory can never pick. A model that is
    only not in use is listed as such and kept: somebody downloaded it, and
    `remove_model` is how it goes.
    """
    items = []
    for model in local_models.LOCAL_MODELS.values():
        for item in _unused(model, usage):
            if apply and item["deletable"]:
                item["deleted"] = _apply(model, item)
            items.append(item)
    return items


def _unused(model: LocalModel, usage: Usage) -> list[dict]:
    try:
        scan = _scan(model)
    except DamagedCacheError as e:
        return [_item(model, "damaged", False, str(e), 0)]
    if scan is None:
        return []
    (repo,) = scan.repos
    items = []
    for revision in sorted(repo.revisions, key=lambda r: r.commit_hash):
        if revision.commit_hash != model.revision:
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


def _item(model: LocalModel, kind: str, deletable: bool, why: str, size: int, revision: str | None = None) -> dict:
    return {
        "name": model.name, "kind": kind, "deletable": deletable, "why": why, "size": size,
        "revision": revision or model.revision,
    }


def _apply(model: LocalModel, item: dict) -> bool:
    """Delete one item. Scans again, since an earlier item of the same
    repository may have held the last other link to a blob."""
    scan = _scan(model)
    revision = _revision(scan, item["revision"])
    if revision is None:
        return False
    if item["kind"] == "superseded":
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


def _scan(model: LocalModel):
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
    return file.blob_path.is_relative_to(repo.repo_path.resolve())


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
