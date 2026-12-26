"""Which file a Talk message posted, by its Nextcloud id.

The bot's ``Talk/`` folder is flat and holds the files of every conversation,
and a file posted from elsewhere keeps its own place, so a name says nothing
about which file was meant. The message's file id does. `ref` is how a task row
carries it (``Talk/id:<file id>/<name>``: the last component is still the name,
which is what every reader of a row shows), and `find` turns the id into a path
in the bot's files.

A file is accepted in two places: the bot's ``Talk/`` folder, where Nextcloud
puts what a conversation shares with the bot, and the task user's own folder in
the workspace, which holds what Istota shares with that user.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from . import dav
from ._http import dav_prefix

if TYPE_CHECKING:
    from istota.config import Config

_REF = re.compile(r"Talk/id:([0-9]{1,19})/([^/]+)")


@dataclass(frozen=True)
class PostedFile:
    #: From the root of the bot's Nextcloud files, without a leading slash.
    remote_path: str
    #: The same file below the workspace mount; None when the mount, which
    #: holds `dav_prefix` alone, does not reach it.
    workspace_path: str | None
    size: int | None


def ref(file_id: object, name: str) -> str:
    """The stored form of one posted file. ``name`` is a safe single component."""
    text = str(file_id or "")
    return f"Talk/id:{text}/{name}" if re.fullmatch(r"[0-9]{1,19}", text) else f"Talk/{name}"


def parse_ref(stored: str) -> tuple[int | None, str]:
    """``(file id, name)``; no id for a reference that carries none."""
    match = _REF.fullmatch(stored)
    if match is None:
        return None, stored.rsplit("/", 1)[-1]
    return int(match[1]), match[2]


def find(config: "Config", file_id: int, user_id: str) -> PostedFile | None:
    """Where the file with this id is, or None when it is in neither place.

    One request. Raises `OcsError` when Nextcloud does not answer it.
    """
    # Answered from the root of the bot's files, which `dav_prefix` hides.
    account = replace(config, nextcloud=replace(config.nextcloud, dav_prefix=""))
    prefix = dav_prefix(config)
    root = f"{prefix}/" if prefix else ""
    own = f"{root}Users/{user_id}/" if user_id else None
    found: PostedFile | None = None
    for entry in dav.search(account, scope="/", file_id=file_id):
        path = entry["path"].lstrip("/")
        if entry["is_dir"] or entry["fileid"] != str(file_id) or ".." in path.split("/"):
            continue
        in_talk = path.startswith("Talk/")
        if not in_talk and not (own and path.startswith(own)):
            continue
        posted = PostedFile(
            remote_path=path,
            workspace_path=path[len(root):] if path.startswith(root) else None,
            size=entry["size"],
        )
        if in_talk:
            return posted
        found = found or posted
    return found


__all__ = ["PostedFile", "find", "parse_ref", "ref"]
