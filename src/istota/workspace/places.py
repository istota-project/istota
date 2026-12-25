"""The file roots and connections a user can see in Workspace."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from istota import db
from istota.config import Config
from istota.credentials.google_scopes import levels_from_scopes
from istota.credentials.google_tokens import usable_scopes
from istota.groups.policy import is_group_admin
from istota.groups.system import ALL_USERS
from istota.sandbox.host_paths import linked_resource_parts
from istota.sandbox.user_scope import scoped_user_dir
from istota.sharing import sources as shared_sources


@dataclass(frozen=True)
class Place:
    id: str
    kind: str
    label: str
    root: Path | None
    browsable: bool
    view_root: str | None
    conversation_token: str | None = None
    # A linked place is opened by walking `walk` from `anchor`, the workspace
    # root, with no link followed (ISSUE-782); every other place from `root`.
    anchor: Path | None = None
    walk: tuple[str, ...] = ()
    # A share's provider host, last recorded access and whether its root is a
    # file or a folder (None until read); it has no root here, being remote.
    remote_host: str | None = None
    remote_access: str | None = None
    remote_kind: str | None = None
    # Whether the web user may upload, create folders and delete here.
    writable: bool = False


def place_anchor(place: Place) -> tuple[Path, tuple[str, ...]]:
    """The trusted directory a place is opened from, and the parts below it."""
    if place.anchor is not None:
        return place.anchor, place.walk
    if place.root is None:
        raise ValueError(f"place {place.id} has no root")
    return place.root, ()


def user_resources_for(
    config: Config, conn: sqlite3.Connection | None, user_id: str,
    *, resources: list[db.UserResource] | None = None,
) -> list[db.UserResource]:
    """Append config resources to DB rows, or to a caller's task snapshot."""
    if resources is None:
        resources = db.get_user_resources(conn, user_id) if conn is not None else []
    result = list(resources)
    user = config.get_user(user_id)
    if user:
        for resource in user.resources:
            result.append(db.UserResource(
                id=0, user_id=user_id, resource_type=resource.type,
                resource_path=resource.path, display_name=resource.name or None,
                permissions=resource.permissions,
            ))
    return result


def list_places(config: Config, conn: sqlite3.Connection, user_id: str) -> list[Place]:
    """Derive roots from current resources and membership on every request."""
    places: list[Place] = []
    home = config.workspace_root(user_id)
    if config.has_workspace:
        workspace = config.workspace_path.resolve()
        if home is not None:
            places.append(Place("home", "home", "My files", home, True, f"/Users/{user_id}",
                                writable=True))
        for resource in user_resources_for(config, conn, user_id):
            if resource.resource_type not in {"folder", "shared_file"} or not resource.resource_path:
                continue
            parts = linked_resource_parts(workspace, resource.resource_path)
            # Home already covers a resource spelled inside it, whatever it holds.
            if parts is None or (home is not None and parts[:2] == ("Users", user_id)):
                continue
            root = workspace.joinpath(*parts)
            place_id = f"linked:{resource.id}"
            if resource.id == 0:
                digest = hashlib.sha256(resource.resource_path.encode()).hexdigest()[:12]
                place_id = f"linked:cfg:{digest}"
            places.append(Place(place_id, "linked", (resource.display_name or root.name)[:120],
                                root, True, "/" + "/".join(parts),
                                anchor=workspace, walk=parts))
        for room in db.list_member_rooms(conn, user_id, include_dismissed=True):
            root = scoped_user_dir(workspace / "Channels", room.token)
            if root is not None and root.is_dir():
                places.append(Place(f"room:{room.token}", "room", (room.name or "Room")[:120],
                                    root, True, f"/Channels/{room.token}", room.token))
        for group_id in db.list_user_groups(conn, user_id):
            root = scoped_user_dir(workspace / "Groups", group_id)
            if root is not None and root.is_dir():
                group = db.get_group(conn, group_id)
                label = group["display_name"] or group_id
                # Walked from the workspace root like a linked place, so a link
                # at `Groups` or `Groups/<id>` refuses rather than redirects.
                places.append(Place(f"group:{group_id}", "group", label[:120],
                                    root, True, f"/Groups/{group_id}",
                                    anchor=workspace, walk=("Groups", group_id),
                                    writable=_group_writable(config, user_id, group)))
    if config.google_workspace.enabled:
        scopes = usable_scopes(conn, config, user_id)
        if scopes is not None and levels_from_scopes(scopes).get("drive") in {"readonly", "full"}:
            places.append(Place("drive", "drive", "Google Drive", None, True, None))
    if config.nextcloud_enabled:
        places.append(Place("nextcloud", "nextcloud", "Nextcloud", None, True, None))
    # An accepted OCM share is browsed over the sharer's WebDAV
    # (`webui.share_files`); the Files page lists them under one index rather
    # than in the sidebar, and `share:<id>` stays the id tasks know it by.
    for source in shared_sources.sources_for_user(conn, user_id, kinds=("ocm_share",)):
        kind = source.extras.get("root_kind")
        places.append(Place(f"share:{source.id}", "share", share_label(source)[:120],
                            None, True, None,
                            remote_host=source.remote_host, remote_access=source.access,
                            remote_kind=kind if kind in ("file", "folder") else None))
    return places


def _group_writable(config: Config, user_id: str, group: dict) -> bool:
    """Every current member writes an ordinary group's folder; the All users
    folder only an admin, since its briefings are installation-wide."""
    if group["system_key"] == ALL_USERS:
        return is_group_admin(config, user_id)
    return True


def share_label(source) -> str:
    """A share's name, the sharer's own words on one line, or its host when there are none."""
    name = source.extras.get("name")
    label = " ".join(name.split()) if isinstance(name, str) else ""
    return label or source.remote_host


def share_index_shown(config: Config, places: list[Place]) -> bool:
    """Whether the Files page offers its index of shares from other servers."""
    receiving = bool(config.sharing.ocm.enabled and config.site.link_hostname)
    return receiving or any(place.kind == "share" for place in places)
