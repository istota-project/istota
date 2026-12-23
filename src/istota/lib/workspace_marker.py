"""What vouches for a workspace mount: the type the host declares, and a host folder's marker.

``workspace_mount_path`` says the workspace is a mount. Something has to say
what should be mounted there, because a bind of a plain host directory is a
mount point too: ``ISTOTA_WORKSPACE_FSTYPE``, which `istota-stack` derives
from host.env's ``STORAGE`` (``fuse.rclone``, ``virtiofs``), or for full
Nextcloud integration rclone's type when nothing says. A mount path with
neither is undeclared and refused. That is the state the vm tier once left a
VM in, host.env ``STORAGE=local`` and a host folder's config, in which the
daemon wrote a workspace into the empty directory the rclone mount later
needed.

On the local VM the workspace is a folder on the Mac shared in with virtiofs.
A folder renamed, deleted or on an unplugged volume does not take the mount
with it: Lima recreates a missing folder empty at the next start, and the
guest sees an empty directory of the same filesystem type, so neither
``ismount`` nor the type tells the two apart. ``.istota-workspace``, written
into the folder when it is created, does.

``ISTOTA_WORKSPACE_MARKER_REQUIRED=1`` says this install has one. `istota-stack`
sets it from host.env's ``STORAGE=host-folder`` and compose passes it to the
daemon and web; an rclone mount has no marker and nothing asks it for one.
Its readers: the entrypoint's preflight, doctor's ``runtime.mount_liveness``,
and ``mount_problem``, which the backup's mount guard and the operator persona
sync ask before writing into the workspace.

stdlib-only leaf, imports nothing from istota, never raises.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping

MARKER_NAME = ".istota-workspace"
REQUIRED_ENV = "ISTOTA_WORKSPACE_MARKER_REQUIRED"
FSTYPE_ENV = "ISTOTA_WORKSPACE_FSTYPE"
RCLONE_FSTYPE = "fuse.rclone"


def expected_fstype(nextcloud: bool, environ: Mapping[str, str] | None = None) -> str:
    """The filesystem type the workspace mount must be, or "" when nothing says."""
    env = os.environ if environ is None else environ
    declared = env.get(FSTYPE_ENV, "").strip()
    if declared:
        return declared
    return RCLONE_FSTYPE if nextcloud else ""


def undeclared_mount(
    mount_path: str | os.PathLike | None, nextcloud: bool,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether the config names a workspace mount that nothing says the type of."""
    return mount_path is not None and not expected_fstype(nextcloud, environ)


def marker_required(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the host says the workspace must carry the marker."""
    env = os.environ if environ is None else environ
    return env.get(REQUIRED_ENV, "").strip() == "1"


def storage_mode(nextcloud: bool, environ: Mapping[str, str] | None = None) -> str:
    """Where the workspace lives: "host-folder", "nextcloud" or "local".

    Read from what istota-stack derives from host.env's STORAGE. Only the Mac
    installer writes host-folder, so it also tells a Lima VM from a server.
    """
    if marker_required(environ):
        return "host-folder"
    if expected_fstype(nextcloud, environ) == RCLONE_FSTYPE:
        return "nextcloud"
    return "local"


def marker_present(root: str | os.PathLike) -> bool:
    """Whether ``root`` holds the marker as a regular file.

    Not followed through a link: a link in the folder is resolved by whichever
    side reads it, and one the Mac made names a path the VM cannot see.
    """
    try:
        st = os.lstat(os.path.join(os.fspath(root), MARKER_NAME))
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(st.st_mode)


def mount_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """What a child process needs to answer `mount_problem` as this one does. Without
    it a host folder reads as undeclared there."""
    env = os.environ if environ is None else environ
    return {name: env[name] for name in (FSTYPE_ENV, REQUIRED_ENV) if name in env}


def mount_problem(
    resolved_mount: str | os.PathLike, nextcloud: bool,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Why the workspace mount cannot be written to now, or None.

    Undeclared: nothing says what is mounted there, and a bind of a plain host
    directory passes ``ismount`` (the entrypoint's rule). Not mounted: the
    mountpoint reverts to local disk (ISSUE-480). A host folder without its
    marker: an empty stand-in for a folder that went away, which anything
    written there would vanish with when the folder comes back (row L1).

    ``resolved_mount`` is resolved by the caller: ``ismount`` is False for a
    symlink, so a symlinked mount path would read as permanently down.
    """
    if undeclared_mount(resolved_mount, nextcloud, environ):
        return f"nothing says what is mounted at {resolved_mount} ({FSTYPE_ENV} is empty)"
    if not os.path.ismount(os.fspath(resolved_mount)):
        return f"{resolved_mount} is not mounted"
    if marker_required(environ) and not marker_present(resolved_mount):
        return f"{resolved_mount} has no {MARKER_NAME}"
    return None
